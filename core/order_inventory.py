from decimal import Decimal

from rest_framework.exceptions import ValidationError

from .models import Order, Product


def deduct_order_inventory_once(order, actor, *, force_stage=False):
    from purchasing.models import (
        InventoryLocation,
        InventoryStockBalance,
        InventoryStockMovement,
        PurchasingItem,
        StockDeduction,
    )
    from purchasing.services import (
        post_inventory_movement,
        recipe_quantity_in_item_units,
    )

    if order.status not in (
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.COMPLETED,
    ):
        return
    _, created = StockDeduction.objects.get_or_create(
        order=order,
        status_at_deduction=order.status,
    )
    if not created:
        return
    location, _ = InventoryLocation.objects.get_or_create(
        code="MAIN",
        defaults={"name": "Main Store", "location_type": "store"},
    )
    stage_status = {
        "confirmed": Order.Status.ACCEPTED,
        "prepared": Order.Status.PREPARING,
        "completed": Order.Status.COMPLETED,
    }

    for order_item in order.items.select_related("product").all():
        product = order_item.product
        if not product or (
            not product.track_stock and not product.recipe_enabled
        ):
            continue
        expected_stage = stage_status.get(product.stock_deduction_stage)
        if not force_stage and expected_stage != order.status:
            continue
        if (
            product.product_type == Product.ProductType.COMPOSITE
            or product.recipe_enabled
        ):
            recipe = getattr(product, "inventory_recipe", None)
            if (
                not recipe
                or not recipe.is_active
                or not recipe.ingredients.exists()
            ):
                raise ValidationError(
                    {
                        "inventory": (
                            f"An active recipe with ingredients is required for "
                            f"{product.name} before its order can advance."
                        )
                    }
                )
            for ingredient in recipe.ingredients.select_related("item"):
                quantity = recipe_quantity_in_item_units(
                    ingredient.quantity / recipe.serving_size,
                    ingredient.unit_of_measure,
                    ingredient.item.unit_of_measure,
                ) * Decimal(order_item.quantity)
                wastage_factor = (
                    (Decimal("1") + recipe.wastage_percent / Decimal("100"))
                    * (Decimal("1") + ingredient.wastage_percent / Decimal("100"))
                    - Decimal("1")
                )
                wastage_quantity = quantity * wastage_factor
                balance = InventoryStockBalance.objects.filter(
                    item=ingredient.item, location=location
                ).first()
                unit_cost = (
                    balance.average_unit_cost_ugx
                    if balance
                    else ingredient.item.average_unit_cost_ugx
                )
                post_inventory_movement(
                    item=ingredient.item,
                    location=location,
                    movement_type=(
                        InventoryStockMovement.MovementType.ACCOMMODATION
                        if order.order_type == Order.OrderType.LODGE
                        else InventoryStockMovement.MovementType.SALES
                    ),
                    quantity_out=quantity,
                    unit_cost_ugx=unit_cost,
                    reason=f"Recipe consumption for order {order.number}",
                    actor=actor,
                    source_type="order",
                    source_id=str(order.id),
                    idempotency_key=f"order:{order.id}:{order_item.id}:{ingredient.item_id}:consumption",
                    consumed_product=product,
                    department=order.order_type,
                )
                if wastage_quantity:
                    post_inventory_movement(
                        item=ingredient.item,
                        location=location,
                        movement_type=InventoryStockMovement.MovementType.WASTAGE,
                        quantity_out=wastage_quantity,
                        unit_cost_ugx=unit_cost,
                        reason=f"Planned recipe wastage for order {order.number}",
                        actor=actor,
                        source_type="order",
                        source_id=str(order.id),
                        idempotency_key=f"order:{order.id}:{order_item.id}:{ingredient.item_id}:wastage",
                        consumed_product=product,
                        department=order.order_type,
                    )
        else:
            purchasing_item = PurchasingItem.objects.filter(
                linked_menu_product=product
            ).first()
            if purchasing_item:
                balance = InventoryStockBalance.objects.filter(
                    item=purchasing_item, location=location
                ).first()
                post_inventory_movement(
                    item=purchasing_item,
                    location=location,
                    movement_type=(
                        InventoryStockMovement.MovementType.ACCOMMODATION
                        if order.order_type == Order.OrderType.LODGE
                        else InventoryStockMovement.MovementType.SALES
                    ),
                    quantity_out=Decimal(order_item.quantity),
                    unit_cost_ugx=(
                        balance.average_unit_cost_ugx
                        if balance
                        else purchasing_item.average_unit_cost_ugx
                    ),
                    reason=f"Direct sale for order {order.number}",
                    actor=actor,
                    source_type="order",
                    source_id=str(order.id),
                    idempotency_key=f"order:{order.id}:{order_item.id}:{purchasing_item.id}",
                    consumed_product=product,
                    department=order.order_type,
                )
            elif force_stage and product.track_stock:
                raise ValidationError(
                    {
                        "inventory": (
                            f"Link {product.name} to a stock item before selling it at the counter."
                        )
                    }
                )
