import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO, StringIO
from xml.sax.saxutils import escape as xml_escape

from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from rest_framework import status
from core.authentication import StaffTokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import (
    Order,
    OrderItem,
    Product,
    ResortConfiguration,
    SalesDocument,
    SalesDocumentLine,
)
from .models import (
    ExternalOrderActivity,
    ExternalOrderDelivery,
    ExternalOrderDeliveryLine,
    ExternalOrderIngredient,
    InventoryLocation,
    InventoryStockBalance,
    InventoryStockMovement,
    Recipe,
)
from .permissions import MANAGER, PURCHASING_ROLES, STOREKEEPER, PurchasingRolePermission
from .services import (
    create_journal_entry,
    post_inventory_movement,
    purchasing_settings,
    recipe_cost_components,
    recipe_quantity_in_item_units,
)


CENT = Decimal("0.01")
MONEY = Decimal("1")
ZERO = Decimal("0.00")


def _decimal(value, field, *, minimum=Decimal("0"), maximum=None):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({field: "Enter a valid number."})
    if not result.is_finite() or result < minimum:
        raise ValidationError({field: f"Enter a value of at least {minimum}."})
    if maximum is not None and result > maximum:
        raise ValidationError({field: f"Enter a value no greater than {maximum}."})
    return result


def _integer(value, field, *, minimum=0, maximum=None):
    if isinstance(value, bool):
        raise ValidationError({field: "Enter a whole number."})
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "Enter a whole number."})
    if str(value).strip() not in (str(result), f"{result}.0"):
        raise ValidationError({field: "Enter a whole number."})
    if result < minimum or maximum is not None and result > maximum:
        raise ValidationError({field: "Value is outside the permitted range."})
    return result


def _parse_optional_date(value, field):
    if not value:
        return None
    result = parse_date(str(value))
    if result is None:
        raise ValidationError({field: "Use YYYY-MM-DD format."})
    return result


def _activity(order, actor, action, details=None):
    return ExternalOrderActivity.objects.create(
        order=order, actor=actor, action=action, details=details or {}
    )


def _available_by_ingredient(order, ingredient_rows, lock_balances=False):
    requirements = {}
    for row in ingredient_rows:
        key = (row.item_id, row.location_id)
        requirements[key] = requirements.get(key, Decimal("0")) + row.required_quantity
    result = {}
    for item_location, required in requirements.items():
        item_id, location_id = item_location
        balances = InventoryStockBalance.objects.filter(
            item_id=item_id, location_id=location_id
        )
        if lock_balances:
            balances = balances.select_for_update()
        balance = balances.first()
        on_hand = balance.quantity_on_hand if balance else Decimal("0")
        reserved = (
            ExternalOrderIngredient.objects.filter(
                item_id=item_id,
                location_id=location_id,
                reserved_quantity__gt=0,
            )
            .exclude(order_id=order.pk)
            .aggregate(total=Sum("reserved_quantity"))["total"]
            or Decimal("0")
        )
        available = max(on_hand - reserved, Decimal("0"))
        result[item_location] = {
            "required": required,
            "on_hand": on_hand,
            "reserved": reserved,
            "available": available,
            "sufficient": available >= required,
        }
    return result


def _external_order_payload(order):
    ingredient_rows = list(
        order.external_ingredients.select_related("item", "location", "movement")
    )
    availability = _available_by_ingredient(order, ingredient_rows)
    ingredients = []
    for row in ingredient_rows:
        availability_row = availability[(row.item_id, row.location_id)]
        ingredients.append(
            {
                "id": row.pk,
                "order_item_id": row.order_item_id,
                "item_id": row.item_id,
                "item": row.item.name,
                "sku": row.item.sku,
                "unit": row.item.unit_of_measure,
                "location_id": row.location_id,
                "location": row.location.name,
                "required_quantity": str(row.required_quantity),
                "available_quantity": str(availability_row["available"]),
                "on_hand_quantity": str(availability_row["on_hand"]),
                "reserved_quantity": str(row.reserved_quantity),
                "consumed_quantity": str(row.consumed_quantity),
                "unit_cost_ugx": str(row.unit_cost_ugx),
                "total_cost_ugx": str(row.total_cost_ugx),
                "sufficient": availability_row["sufficient"],
                "movement_reference": row.movement.reference if row.movement_id else "",
            }
        )

    order_items = list(order.items.select_related("product").all())
    line_payloads = []
    for line in order_items:
        delivered = sum(
            delivery_line.quantity
            for delivery_line in ExternalOrderDeliveryLine.objects.filter(
                order_item=line
            ).select_related("delivery")
        )
        line_payloads.append(
            {
                "id": line.pk,
                "product_id": line.product_id,
                "product_name": line.product_name,
                "quantity": line.quantity,
                "delivered_quantity": delivered,
                "remaining_quantity": max(line.quantity - delivered, 0),
                "unit_price_ugx": line.unit_price_ugx,
                "line_total_ugx": line.line_total_ugx,
                "special_instructions": line.preparation_instructions,
                "ingredient_cost_ugx": line.ingredient_cost_ugx,
                "preparation_cost_ugx": line.preparation_cost_ugx,
                "ingredients": [
                    ingredient
                    for ingredient in ingredients
                    if ingredient["order_item_id"] == line.pk
                ],
            }
        )

    invoice = getattr(order, "external_invoice", None)
    paid = order.payments.filter(status="verified").aggregate(
        total=Sum("amount_ugx")
    )["total"] or 0
    insufficient = [
        ingredient
        for ingredient in ingredients
        if not ingredient["sufficient"]
    ]
    deliveries = []
    for delivery in order.external_deliveries.prefetch_related("items__order_item"):
        deliveries.append(
            {
                "id": delivery.pk,
                "reference": delivery.reference,
                "status": delivery.status,
                "delivery_date": delivery.delivery_date.isoformat(),
                "delivery_person": delivery.delivery_person,
                "received_by": delivery.received_by,
                "notes": delivery.notes,
                "created_at": delivery.created_at.isoformat(),
                "items": [
                    {
                        "order_item_id": line.order_item_id,
                        "product_name": line.order_item.product_name,
                        "quantity": line.quantity,
                    }
                    for line in delivery.items.all()
                ],
            }
        )
    return {
        "id": order.pk,
        "reference": order.number,
        "status": order.status,
        "order_date": order.order_date.isoformat(),
        "required_delivery_date": (
            order.required_delivery_date.isoformat()
            if order.required_delivery_date
            else ""
        ),
        "payment_due_date": (
            order.payment_due_date.isoformat() if order.payment_due_date else ""
        ),
        "business_name": order.business_name,
        "contact_person": order.contact_person,
        "phone": order.phone,
        "delivery_address": order.delivery_address,
        "delivery_notes": order.delivery_notes,
        "special_instructions": order.note,
        "inventory_location_id": order.inventory_location_id,
        "inventory_location": (
            order.inventory_location.name if order.inventory_location_id else ""
        ),
        "subtotal_ugx": sum(line["line_total_ugx"] for line in line_payloads),
        "discount_ugx": order.discount_ugx,
        "tax_rate_percent": str(order.tax_rate_percent),
        "tax_ugx": order.tax_ugx,
        "delivery_charge_ugx": order.delivery_charge_ugx,
        "total_ugx": order.total_ugx,
        "amount_paid_ugx": paid,
        "balance_ugx": max(order.total_ugx - paid, 0),
        "can_prepare_completely": not insufficient,
        "insufficient_ingredients": insufficient,
        "items": line_payloads,
        "ingredients": ingredients,
        "deliveries": deliveries,
        "invoice": (
            {
                "id": invoice.pk,
                "number": invoice.number,
                "due_date": invoice.due_date.isoformat() if invoice.due_date else "",
                "total_ugx": invoice.total_ugx,
                "amount_paid_ugx": paid,
                "balance_ugx": max(invoice.total_ugx - paid, 0),
            }
            if invoice
            else None
        ),
        "activity": [
            {
                "action": activity.action,
                "details": activity.details,
                "actor": activity.actor.get_full_name() or activity.actor.username,
                "created_at": activity.created_at.isoformat(),
            }
            for activity in order.external_activity.select_related("actor")
        ],
        "created_at": order.created_at.isoformat(),
    }


def _get_external_order(pk, *, lock=False):
    queryset = Order.objects.filter(order_type=Order.OrderType.EXTERNAL_BUSINESS)
    if lock:
        queryset = queryset.select_for_update()
    return get_object_or_404(queryset, pk=pk)


def _calculate_invoice(order, actor):
    settings_obj = purchasing_settings()
    if not settings_obj.sales_revenue_account_id:
        raise ValidationError(
            {"accounting": "Configure a sales revenue account in Purchasing settings."}
        )
    if not settings_obj.accounts_receivable_account_id:
        raise ValidationError(
            {"accounting": "Configure an accounts receivable account in Purchasing settings."}
        )
    if order.tax_ugx and not settings_obj.sales_tax_liability_account_id:
        raise ValidationError(
            {"accounting": "Configure a sales tax liability account in Purchasing settings."}
        )

    invoice, created = SalesDocument.objects.get_or_create(
        external_order=order,
        defaults={
            "category": SalesDocument.Category.MENU,
            "document_type": SalesDocument.DocumentType.INVOICE,
            "customer_name": order.business_name,
            "customer_phone": order.phone,
            "service": "External food order",
            "location": order.delivery_address[:120],
            "document_date": order.order_date,
            "due_date": order.payment_due_date,
            "note": order.delivery_notes[:500],
            "payment_method": "other",
            "amount_paid_ugx": 0,
            "total_ugx": order.total_ugx,
            "subtotal_ugx": sum(
                item.line_total_ugx for item in order.items.all()
            ),
            "discount_ugx": order.discount_ugx,
            "tax_ugx": order.tax_ugx,
            "delivery_charge_ugx": order.delivery_charge_ugx,
            "created_by": actor,
        },
    )
    if created:
        SalesDocumentLine.objects.bulk_create(
            [
                SalesDocumentLine(
                    document=invoice,
                    product=item.product,
                    description=item.product_name,
                    quantity=item.quantity,
                    unit_cost_ugx=item.unit_price_ugx,
                    line_total_ugx=item.line_total_ugx,
                )
                for item in order.items.select_related("product").all()
            ]
        )
        subtotal = invoice.subtotal_ugx
        revenue = subtotal - invoice.discount_ugx + invoice.delivery_charge_ugx
        entries = [
            (
                settings_obj.accounts_receivable_account,
                order.total_ugx,
                0,
                "External order receivable",
            ),
            (
                settings_obj.sales_revenue_account,
                0,
                revenue,
                "External food sales",
            ),
        ]
        if invoice.tax_ugx:
            entries.append(
                (
                    settings_obj.sales_tax_liability_account,
                    0,
                    invoice.tax_ugx,
                    "External order sales tax",
                )
            )
        create_journal_entry(
            source_type="external_order_sale",
            source_id=str(order.pk),
            entry_date=order.order_date,
            memo=f"Sales invoice for {order.number}",
            actor=actor,
            entries=entries,
        )
        cogs_account = settings_obj.cogs_account
        if cogs_account:
            cogs_total = sum(
                (
                    row.consumed_quantity * row.unit_cost_ugx
                    for row in order.external_ingredients.all()
                ),
                Decimal("0"),
            ).quantize(CENT, rounding=ROUND_HALF_UP)
            if cogs_total:
                create_journal_entry(
                    source_type="external_order_cogs",
                    source_id=str(order.pk),
                    entry_date=order.order_date,
                    memo=f"Cost of goods sold for {order.number}",
                    actor=actor,
                    entries=[
                        (cogs_account, cogs_total, ZERO, "External food preparation COGS"),
                        (
                            settings_obj.inventory_account,
                            ZERO,
                            cogs_total,
                            "External order inventory consumption",
                        ),
                    ],
                )
        _activity(order, actor, "invoice_created", {"invoice": invoice.number})
    return invoice


class ExternalOrderMenu(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    def get(self, request):
        products = Product.objects.filter(is_available=True).prefetch_related(
            "inventory_recipe__ingredients__item"
        )
        rows = []
        for product in products:
            try:
                recipe = product.inventory_recipe
            except Recipe.DoesNotExist:
                continue
            if not recipe.is_active or not recipe.ingredients.exists():
                continue
            _, ingredient_cost, prep_cost, total_cost = recipe_cost_components(recipe)
            rows.append(
                {
                    "id": product.pk,
                    "name": product.name,
                    "price_ugx": product.price_ugx,
                    "recipe": recipe.name or product.name,
                    "ingredient_cost_ugx": str(ingredient_cost),
                    "preparation_cost_ugx": str(prep_cost),
                    "estimated_cost_ugx": str(total_cost),
                    "image_url": product.image_url,
                }
            )
        locations = [
            {"id": location.pk, "name": location.name, "code": location.code}
            for location in InventoryLocation.objects.filter(is_active=True)
        ]
        return Response({"products": rows, "locations": locations})


class ExternalOrders(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    def get(self, request):
        orders = Order.objects.filter(
            order_type=Order.OrderType.EXTERNAL_BUSINESS,
            archived_at__isnull=True,
        ).select_related("inventory_location").prefetch_related(
            "items", "payments", "external_ingredients", "external_deliveries"
        )
        status_filter = request.query_params.get("status", "")
        if status_filter and status_filter != "all":
            if status_filter not in Order.Status.values:
                raise ValidationError({"status": "Unknown order status."})
            orders = orders.filter(status=status_filter)
        query = request.query_params.get("q", "").strip()
        if query:
            orders = orders.filter(
                Q(number__icontains=query)
                | Q(business_name__icontains=query)
                | Q(contact_person__icontains=query)
                | Q(phone__icontains=query)
            )
        start = _parse_optional_date(request.query_params.get("start"), "start")
        end = _parse_optional_date(request.query_params.get("end"), "end")
        if start and end and start > end:
            raise ValidationError({"start": "The start date must be on or before the end date."})
        if start:
            orders = orders.filter(order_date__gte=start)
        if end:
            orders = orders.filter(order_date__lte=end)
        return Response([_external_order_payload(order) for order in orders[:200]])

    @transaction.atomic
    def post(self, request):
        data = request.data
        required_fields = (
            "business_name",
            "contact_person",
            "phone",
            "delivery_address",
        )
        errors = {
            field: "This field is required."
            for field in required_fields
            if not str(data.get(field, "")).strip()
        }
        if errors:
            raise ValidationError(errors)
        lines = data.get("items")
        if not isinstance(lines, list) or not lines:
            raise ValidationError({"items": "Add at least one menu item."})
        location_id = data.get("inventory_location_id")
        location = get_object_or_404(
            InventoryLocation.objects.filter(is_active=True), pk=location_id
        )
        order_date = _parse_optional_date(data.get("order_date"), "order_date") or timezone.localdate()
        required_delivery_date = _parse_optional_date(
            data.get("required_delivery_date"), "required_delivery_date"
        )
        payment_due_date = _parse_optional_date(
            data.get("payment_due_date"), "payment_due_date"
        )
        discount = _integer(data.get("discount_ugx", 0), "discount_ugx")
        tax_rate = _decimal(
            data.get("tax_rate_percent", 0),
            "tax_rate_percent",
            maximum=Decimal("100"),
        )
        delivery_charge = _integer(
            data.get("delivery_charge_ugx", 0), "delivery_charge_ugx"
        )

        product_lines = []
        seen_product_ids = set()
        subtotal = 0
        for index, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValidationError({"items": "Each line must be an object."})
            product_id = _integer(line.get("product_id"), f"items.{index}.product_id", minimum=1)
            if product_id in seen_product_ids:
                raise ValidationError({"items": "A menu item may only appear once."})
            seen_product_ids.add(product_id)
            product = get_object_or_404(
                Product.objects.filter(is_available=True), pk=product_id
            )
            try:
                recipe = Recipe.objects.prefetch_related(
                    "ingredients__item"
                ).get(product=product, is_active=True)
            except Recipe.DoesNotExist as error:
                raise ValidationError(
                    {"items": f"{product.name} needs an active recipe before it can be ordered."}
                ) from error
            recipe_ingredients = list(recipe.ingredients.all())
            if not recipe_ingredients:
                raise ValidationError(
                    {"items": f"{product.name} has no recipe ingredients configured."}
                )
            quantity = _integer(line.get("quantity"), f"items.{index}.quantity", minimum=1, maximum=99)
            unit_price = _integer(
                line.get("unit_price_ugx", product.price_ugx),
                f"items.{index}.unit_price_ugx",
                minimum=1,
            )
            line_total = unit_price * quantity
            subtotal += line_total
            _, ingredient_cost, prep_cost, _ = recipe_cost_components(recipe)
            line_ingredients = []
            for ingredient in recipe_ingredients:
                if not ingredient.item.is_active:
                    raise ValidationError(
                        {"items": f"{ingredient.item.name} is inactive and cannot be reserved."}
                    )
                base_quantity = (
                    recipe_quantity_in_item_units(
                        ingredient.quantity,
                        ingredient.unit_of_measure,
                        ingredient.item.unit_of_measure,
                    )
                    / recipe.serving_size
                    * quantity
                )
                consumption_quantity = base_quantity
                waste_quantity = (
                    consumption_quantity
                    * recipe.wastage_percent
                    / Decimal("100")
                    + consumption_quantity
                    * ingredient.wastage_percent
                    / Decimal("100")
                )
                consumption_quantity = consumption_quantity.quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                waste_quantity = waste_quantity.quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                total_required = consumption_quantity + waste_quantity
                balance = InventoryStockBalance.objects.filter(
                    item=ingredient.item, location=location
                ).first()
                unit_cost = (
                    balance.average_unit_cost_ugx
                    if balance
                    else ingredient.item.average_unit_cost_ugx
                )
                line_ingredients.append(
                    {
                        "item": ingredient.item,
                        "required": total_required,
                        "consumption": consumption_quantity,
                        "wastage": waste_quantity,
                        "unit_cost": unit_cost,
                        "snapshot": {
                            "recipe": recipe.name or product.name,
                            "recipe_product": product.name,
                            "source_quantity": str(ingredient.quantity),
                            "source_unit": ingredient.unit_of_measure,
                            "consumption_quantity": str(consumption_quantity),
                            "wastage_quantity": str(waste_quantity),
                            "inventory_unit": ingredient.item.unit_of_measure,
                            "recipe_serving_size": str(recipe.serving_size),
                            "recipe_wastage_percent": str(recipe.wastage_percent),
                            "ingredient_wastage_percent": str(ingredient.wastage_percent),
                        },
                    }
                )
            product_lines.append(
                {
                    "product": product,
                    "recipe": recipe,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "line_total": line_total,
                    "ingredient_cost": int(
                        (ingredient_cost * quantity).quantize(MONEY, rounding=ROUND_HALF_UP)
                    ),
                    "preparation_cost": int(
                        (prep_cost * quantity).quantize(MONEY, rounding=ROUND_HALF_UP)
                    ),
                    "instructions": str(line.get("special_instructions", "")).strip(),
                    "ingredients": line_ingredients,
                }
            )
        if discount > subtotal:
            raise ValidationError({"discount_ugx": "Discount cannot exceed the subtotal."})
        taxable = Decimal(subtotal - discount)
        tax_amount = int(
            (taxable * tax_rate / Decimal("100")).quantize(
                MONEY, rounding=ROUND_HALF_UP
            )
        )
        total = subtotal - discount + tax_amount + delivery_charge

        order = Order.objects.create(
            order_type=Order.OrderType.EXTERNAL_BUSINESS,
            status=Order.Status.NEW,
            location="External delivery",
            guest_name=str(data["contact_person"]).strip()[:120],
            phone=str(data["phone"]).strip()[:40],
            email=str(data.get("email", "")).strip(),
            business_name=str(data["business_name"]).strip()[:160],
            contact_person=str(data["contact_person"]).strip()[:120],
            delivery_address=str(data["delivery_address"]).strip(),
            delivery_notes=str(data.get("delivery_notes", "")).strip(),
            note=str(data.get("special_instructions", "")).strip(),
            order_date=order_date,
            required_delivery_date=required_delivery_date,
            payment_due_date=payment_due_date,
            inventory_location=location,
            discount_ugx=discount,
            tax_rate_percent=tax_rate,
            tax_ugx=tax_amount,
            delivery_charge_ugx=delivery_charge,
            total_ugx=total,
        )
        for line in product_lines:
            order_item = OrderItem.objects.create(
                order=order,
                product=line["product"],
                product_name=line["product"].name,
                unit_price_ugx=line["unit_price"],
                quantity=line["quantity"],
                line_total_ugx=line["line_total"],
                preparation_instructions=line["instructions"],
                ingredient_cost_ugx=line["ingredient_cost"],
                preparation_cost_ugx=line["preparation_cost"],
            )
            for ingredient in line["ingredients"]:
                total_cost = (
                    ingredient["required"] * ingredient["unit_cost"]
                ).quantize(CENT, rounding=ROUND_HALF_UP)
                ExternalOrderIngredient.objects.create(
                    order=order,
                    order_item=order_item,
                    item=ingredient["item"],
                    location=location,
                    required_quantity=ingredient["required"],
                    unit_cost_ugx=ingredient["unit_cost"],
                    total_cost_ugx=total_cost,
                    recipe_snapshot=ingredient["snapshot"],
                )
        _activity(
            order,
            request.user,
            "created",
            {"business_name": order.business_name, "item_count": len(product_lines)},
        )
        return Response(
            _external_order_payload(order),
            status=status.HTTP_201_CREATED,
        )


class ExternalOrderDetail(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    def get(self, request, pk):
        order = _get_external_order(pk)
        return Response(_external_order_payload(order))


class ExternalOrderAction(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    @transaction.atomic
    def post(self, request, pk, action):
        order = _get_external_order(pk, lock=True)
        rows = list(
            ExternalOrderIngredient.objects.select_for_update()
            .filter(order=order)
            .select_related("item", "location", "order_item")
        )
        if action == "confirm":
            if order.status != Order.Status.NEW:
                raise ValidationError({"status": "Only pending orders can be confirmed."})
            availability = _available_by_ingredient(
                order, rows, lock_balances=True
            )
            insufficient = [
                {
                    "item": row.item.name,
                    "required": str(availability[(row.item_id, row.location_id)]["required"]),
                    "available": str(availability[(row.item_id, row.location_id)]["available"]),
                }
                for row in rows
                if not availability[(row.item_id, row.location_id)]["sufficient"]
            ]
            if insufficient:
                raise ValidationError(
                    {
                        "detail": "Replenish insufficient ingredients before confirming.",
                        "insufficient_ingredients": insufficient,
                    }
                )
            for row in rows:
                row.reserved_quantity = row.required_quantity
                row.save(update_fields=["reserved_quantity"])
            order.status = Order.Status.ACCEPTED
            order.save(update_fields=["status", "updated_at"])
            _activity(order, request.user, "confirmed", {"reserved_lines": len(rows)})
        elif action == "prepare":
            if order.status != Order.Status.ACCEPTED:
                raise ValidationError({"status": "Confirm the order before preparation."})
            for row in rows:
                if row.reserved_quantity < row.required_quantity:
                    raise ValidationError(
                        {"detail": f"Ingredient reservation is missing for {row.item.name}."}
                    )
            for row in rows:
                snapshot = row.recipe_snapshot
                consumption = Decimal(snapshot["consumption_quantity"])
                wastage = Decimal(snapshot["wastage_quantity"])
                balance = InventoryStockBalance.objects.filter(
                    item=row.item, location=row.location
                ).first()
                unit_cost = (
                    balance.average_unit_cost_ugx
                    if balance
                    else row.item.average_unit_cost_ugx
                )
                if consumption:
                    row.movement = post_inventory_movement(
                        item=row.item,
                        location=row.location,
                        movement_type=InventoryStockMovement.MovementType.SALES,
                        quantity_out=consumption,
                        unit_cost_ugx=unit_cost,
                        reason=f"External order ingredient consumption: {order.number}",
                        actor=request.user,
                        source_type="external_order",
                        source_id=str(order.pk),
                        idempotency_key=f"external-order:{order.pk}:{row.pk}:consumption",
                        consumed_product=row.order_item.product,
                        department="external_business",
                    )
                if wastage:
                    post_inventory_movement(
                        item=row.item,
                        location=row.location,
                        movement_type=InventoryStockMovement.MovementType.WASTAGE,
                        quantity_out=wastage,
                        unit_cost_ugx=unit_cost,
                        reason=f"Planned recipe wastage for external order {order.number}",
                        actor=request.user,
                        source_type="external_order",
                        source_id=str(order.pk),
                        idempotency_key=f"external-order:{order.pk}:{row.pk}:wastage",
                        consumed_product=row.order_item.product,
                        department="external_business",
                    )
                row.unit_cost_ugx = unit_cost
                row.total_cost_ugx = (
                    (consumption + wastage) * unit_cost
                ).quantize(CENT, rounding=ROUND_HALF_UP)
                row.consumed_quantity = consumption + wastage
                row.reserved_quantity = Decimal("0")
                row.save(
                    update_fields=[
                        "movement",
                        "unit_cost_ugx",
                        "total_cost_ugx",
                        "consumed_quantity",
                        "reserved_quantity",
                    ]
                )
            for item in order.items.all():
                item.ingredient_cost_ugx = int(
                    sum(
                        (row.total_cost_ugx for row in rows if row.order_item_id == item.pk),
                        Decimal("0"),
                    ).quantize(MONEY, rounding=ROUND_HALF_UP)
                )
                item.save(update_fields=["ingredient_cost_ugx"])
            order.status = Order.Status.PREPARING
            order.save(update_fields=["status", "updated_at"])
            _activity(order, request.user, "preparation_started")
        elif action == "ready":
            if order.status != Order.Status.PREPARING:
                raise ValidationError({"status": "Only preparing orders can be marked ready."})
            _calculate_invoice(order, request.user)
            order.status = Order.Status.READY
            order.save(update_fields=["status", "updated_at"])
            _activity(order, request.user, "ready")
        elif action == "cancel":
            if order.status in (Order.Status.COMPLETED, Order.Status.CANCELLED):
                raise ValidationError({"status": "This order can no longer be cancelled."})
            reason = str(request.data.get("reason", "")).strip()
            if not reason:
                raise ValidationError({"reason": "A cancellation reason is required."})
            order.cancellation_reason = reason
            order.status = Order.Status.CANCELLED
            order.save(update_fields=["cancellation_reason", "status", "updated_at"])
            for row in rows:
                row.reserved_quantity = Decimal("0")
                row.save(update_fields=["reserved_quantity"])
            movements = InventoryStockMovement.objects.filter(
                source_type__in=("external_order", "order"),
                source_id=str(order.pk),
                quantity_out__gt=0,
                reversal_of__isnull=True,
            ).select_related("item", "location", "consumed_product", "batch")
            was_prepared = any(
                movement.movement_type
                in (
                    InventoryStockMovement.MovementType.SALES,
                    InventoryStockMovement.MovementType.WASTAGE,
                )
                for movement in movements
            )
            for movement in movements:
                if movement.reversal_movements.exists():
                    continue
                post_inventory_movement(
                    item=movement.item,
                    location=movement.location,
                    movement_type=InventoryStockMovement.MovementType.REVERSAL,
                    quantity_in=movement.quantity_out,
                    unit_cost_ugx=movement.unit_cost_ugx,
                    reason=f"Cancellation reversal for external order {order.number}",
                    actor=request.user,
                    source_type="external_order_cancellation",
                    source_id=str(order.pk),
                    idempotency_key=f"external-order:{order.pk}:{movement.pk}:reversal",
                    batch=movement.batch,
                    consumed_product=movement.consumed_product,
                    department="external_business",
                    reversal_of=movement,
                )
                if was_prepared:
                    post_inventory_movement(
                        item=movement.item,
                        location=movement.location,
                        movement_type=InventoryStockMovement.MovementType.WASTAGE,
                        quantity_out=movement.quantity_out,
                        unit_cost_ugx=movement.unit_cost_ugx,
                        reason=f"Prepared food wasted after cancellation of {order.number}",
                        actor=request.user,
                        source_type="external_order_cancellation",
                        source_id=str(order.pk),
                        idempotency_key=f"external-order:{order.pk}:{movement.pk}:wastage",
                        consumed_product=movement.consumed_product,
                        department="external_business",
                    )
            _activity(order, request.user, "cancelled", {"reason": reason})
        else:
            raise ValidationError({"action": "Unknown external order action."})
        return Response(_external_order_payload(order))


class ExternalOrderDeliveryCreate(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = (MANAGER, STOREKEEPER)

    @transaction.atomic
    def post(self, request, pk):
        order = _get_external_order(pk, lock=True)
        if order.status not in (
            Order.Status.READY,
            Order.Status.PARTIALLY_DELIVERED,
        ):
            raise ValidationError({"status": "Food must be ready before dispatch."})
        items = request.data.get("items")
        if not isinstance(items, list) or not items:
            raise ValidationError({"items": "Add at least one item to dispatch."})
        if not str(request.data.get("delivery_person", "")).strip():
            raise ValidationError({"delivery_person": "Delivery person is required."})
        dispatched = {}
        for line in items:
            order_item = get_object_or_404(
                OrderItem.objects.select_for_update().filter(order=order),
                pk=line.get("order_item_id"),
            )
            quantity = _integer(line.get("quantity"), "quantity", minimum=1, maximum=999)
            already_dispatched = sum(
                ExternalOrderDeliveryLine.objects.filter(
                    order_item=order_item
                ).values_list("quantity", flat=True)
            )
            if quantity > order_item.quantity - already_dispatched:
                raise ValidationError(
                    {
                        "items": (
                            f"Dispatch quantity for {order_item.product_name} exceeds "
                            "the quantity not yet dispatched."
                        )
                    }
                )
            dispatched[order_item.pk] = (order_item, quantity)
        delivery = ExternalOrderDelivery.objects.create(
            order=order,
            delivery_date=_parse_optional_date(
                request.data.get("delivery_date"), "delivery_date"
            )
            or timezone.localdate(),
            delivery_person=str(request.data["delivery_person"]).strip(),
            received_by=str(request.data.get("received_by", "")).strip(),
            notes=str(request.data.get("notes", "")).strip(),
            created_by=request.user,
        )
        ExternalOrderDeliveryLine.objects.bulk_create(
            [
                ExternalOrderDeliveryLine(
                    delivery=delivery, order_item=order_item, quantity=quantity
                )
                for order_item, quantity in dispatched.values()
            ]
        )
        order.status = Order.Status.PARTIALLY_DELIVERED
        order.save(update_fields=["status", "updated_at"])
        _activity(
            order,
            request.user,
            "dispatched",
            {"delivery": delivery.reference, "delivery_person": delivery.delivery_person},
        )
        return Response(
            _external_order_payload(order),
            status=status.HTTP_201_CREATED,
        )


class ExternalOrderDeliveryConfirm(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = (MANAGER, STOREKEEPER)

    @transaction.atomic
    def post(self, request, pk, delivery_id):
        order = _get_external_order(pk, lock=True)
        delivery = get_object_or_404(
            ExternalOrderDelivery.objects.select_for_update().filter(order=order),
            pk=delivery_id,
        )
        if delivery.status == ExternalOrderDelivery.Status.DELIVERED:
            raise ValidationError({"status": "This delivery has already been confirmed."})
        received_by = str(request.data.get("received_by", "")).strip()
        if not received_by:
            raise ValidationError({"received_by": "Receiving person's name is required."})
        delivery.received_by = received_by
        delivery.status = ExternalOrderDelivery.Status.DELIVERED
        delivery.save(update_fields=["received_by", "status"])
        dispatched_by_line = {
            row["order_item_id"]: row["quantity"]
            for row in ExternalOrderDeliveryLine.objects.filter(
                order_item__order=order
            )
            .values("order_item_id")
            .annotate(quantity=Sum("quantity"))
        }
        all_delivered = all(
            dispatched_by_line.get(item.pk, 0) >= item.quantity
            for item in order.items.all()
        )
        order.status = (
            Order.Status.COMPLETED
            if all_delivered
            else Order.Status.PARTIALLY_DELIVERED
        )
        order.save(update_fields=["status", "updated_at"])
        _activity(
            order,
            request.user,
            "delivery_confirmed",
            {"delivery": delivery.reference, "received_by": received_by},
        )
        return Response(_external_order_payload(order))


class ExternalOrderInvoiceDownload(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    def get(self, request, pk):
        order = _get_external_order(pk)
        invoice = get_object_or_404(SalesDocument, external_order=order)
        response_buffer = BytesIO()
        document = SimpleDocTemplate(
            response_buffer,
            pagesize=A4,
            rightMargin=18 * mm,
            leftMargin=18 * mm,
            topMargin=16 * mm,
            bottomMargin=16 * mm,
        )
        styles = getSampleStyleSheet()
        configuration = ResortConfiguration.objects.filter(pk=1).first()
        business_name = (
            configuration.business_name
            if configuration
            else "Kalitusi Nature Resort"
        )
        story = [
            Paragraph(xml_escape(business_name), styles["Title"]),
            *(
                [
                    Paragraph(xml_escape(configuration.business_address), styles["Normal"])
                ]
                if configuration and configuration.business_address
                else []
            ),
            *(
                [
                    Paragraph(xml_escape(configuration.business_phone), styles["Normal"])
                ]
                if configuration and configuration.business_phone
                else []
            ),
            *(
                [
                    Paragraph(xml_escape(configuration.business_email), styles["Normal"])
                ]
                if configuration and configuration.business_email
                else []
            ),
            *(
                [
                    Paragraph(xml_escape(configuration.website), styles["Normal"])
                ]
                if configuration and configuration.website
                else []
            ),
            Paragraph("Sales Invoice", styles["Heading2"]),
            Paragraph(f"Invoice: {invoice.number}", styles["Normal"]),
            Paragraph(f"Order: {order.number}", styles["Normal"]),
            Paragraph(f"Customer: {order.business_name}", styles["Normal"]),
            Paragraph(f"Contact: {order.contact_person} · {order.phone}", styles["Normal"]),
            Paragraph(f"Delivery address: {order.delivery_address}", styles["Normal"]),
            Paragraph(f"Invoice date: {invoice.document_date}", styles["Normal"]),
            Paragraph(f"Due date: {invoice.due_date or 'On delivery'}", styles["Normal"]),
            Spacer(1, 8 * mm),
        ]
        table_data = [["Food item", "Qty", "Unit price (UGX)", "Total (UGX)"]]
        for line in invoice.items.all():
            table_data.append(
                [
                    line.description,
                    str(line.quantity),
                    f"{line.unit_cost_ugx:,}",
                    f"{line.line_total_ugx:,}",
                ]
            )
        table_data.extend(
            [
                ["Subtotal", "", "", f"{invoice.subtotal_ugx:,}"],
                ["Discount", "", "", f"-{invoice.discount_ugx:,}"],
                ["Tax", "", "", f"{invoice.tax_ugx:,}"],
                ["Delivery", "", "", f"{invoice.delivery_charge_ugx:,}"],
                ["Total due", "", "", f"{invoice.total_ugx:,}"],
                ["Paid", "", "", f"{order.payments.filter(status='verified').aggregate(total=Sum('amount_ugx'))['total'] or 0:,}"],
                ["Balance", "", "", f"{max(invoice.total_ugx - (order.payments.filter(status='verified').aggregate(total=Sum('amount_ugx'))['total'] or 0), 0):,}"],
            ]
        )
        table = Table(table_data, repeatRows=1, colWidths=[85 * mm, 18 * mm, 38 * mm, 38 * mm])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#174c3c")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#dce4df")),
                    ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        story.append(table)
        document.build(story)
        response_buffer.seek(0)
        return FileResponse(
            response_buffer,
            as_attachment=True,
            filename=f"{invoice.number}.pdf",
            content_type="application/pdf",
        )


class ExternalOrderReport(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES

    def get(self, request):
        start = _parse_optional_date(request.query_params.get("start"), "start")
        end = _parse_optional_date(request.query_params.get("end"), "end")
        if start and end and start > end:
            raise ValidationError(
                {"start": "The start date must be on or before the end date."}
            )
        orders = Order.objects.filter(
            order_type=Order.OrderType.EXTERNAL_BUSINESS,
            archived_at__isnull=True,
        ).prefetch_related("items", "payments")
        if start:
            orders = orders.filter(order_date__gte=start)
        if end:
            orders = orders.filter(order_date__lte=end)
        query = request.query_params.get("q", "").strip()
        if query:
            orders = orders.filter(
                Q(business_name__icontains=query)
                | Q(number__icontains=query)
                | Q(items__product_name__icontains=query)
            ).distinct()
        rows = []
        by_item = {}
        by_customer = {}
        ingredient_usage = {}
        payment_rows = []
        for order in orders:
            paid = order.payments.filter(status="verified").aggregate(
                total=Sum("amount_ugx")
            )["total"] or 0
            ingredient_cost = sum(
                item.ingredient_cost_ugx + item.preparation_cost_ugx
                for item in order.items.all()
            )
            food_sales = (
                sum(item.line_total_ugx for item in order.items.all())
                - order.discount_ugx
                + order.delivery_charge_ugx
            )
            rows.append(
                {
                    "order": order.number,
                    "date": order.order_date.isoformat(),
                    "customer": order.business_name,
                    "items": ", ".join(
                        f"{item.quantity} × {item.product_name}"
                        for item in order.items.all()
                    ),
                    "sales_ugx": order.total_ugx,
                    "ingredient_and_preparation_cost_ugx": ingredient_cost,
                    "gross_profit_ugx": food_sales - ingredient_cost,
                    "paid_ugx": paid,
                    "outstanding_ugx": max(order.total_ugx - paid, 0),
                    "status": order.status,
                }
            )
            customer_row = by_customer.setdefault(
                order.business_name,
                {"customer": order.business_name, "orders": 0, "sales_ugx": 0, "paid_ugx": 0},
            )
            customer_row["orders"] += 1
            customer_row["sales_ugx"] += order.total_ugx
            customer_row["paid_ugx"] += paid
            for item in order.items.all():
                item_row = by_item.setdefault(
                    item.product_name,
                    {
                        "product": item.product_name,
                        "quantity": 0,
                        "sales_ugx": 0,
                        "cost_ugx": 0,
                        "gross_profit_ugx": 0,
                    },
                )
                item_cost = item.ingredient_cost_ugx + item.preparation_cost_ugx
                item_row["quantity"] += item.quantity
                item_row["sales_ugx"] += item.line_total_ugx
                item_row["cost_ugx"] += item_cost
                item_row["gross_profit_ugx"] += item.line_total_ugx - item_cost
                for ingredient in ExternalOrderIngredient.objects.filter(
                    order_item=item
                ).select_related("item"):
                    usage = ingredient_usage.setdefault(
                        ingredient.item.name,
                        {
                            "ingredient": ingredient.item.name,
                            "unit": ingredient.item.unit_of_measure,
                            "quantity": Decimal("0"),
                            "cost_ugx": Decimal("0"),
                        },
                    )
                    usage["quantity"] += ingredient.consumed_quantity
                    usage["cost_ugx"] += (
                        ingredient.consumed_quantity * ingredient.unit_cost_ugx
                    )
            for payment in order.payments.filter(status="verified"):
                payment_rows.append(
                    {
                        "order": order.number,
                        "customer": order.business_name,
                        "date": payment.verified_at.date().isoformat(),
                        "method": payment.get_method_display(),
                        "reference": payment.transaction_reference,
                        "amount_ugx": payment.amount_ugx,
                    }
                )
        summary = {
            "orders": len(rows),
            "sales_ugx": sum(row["sales_ugx"] for row in rows),
            "cost_ugx": sum(
                row["ingredient_and_preparation_cost_ugx"] for row in rows
            ),
            "gross_profit_ugx": sum(row["gross_profit_ugx"] for row in rows),
            "paid_ugx": sum(row["paid_ugx"] for row in rows),
            "outstanding_ugx": sum(row["outstanding_ugx"] for row in rows),
        }
        breakdowns = {
            "sales_by_item": list(by_item.values()),
            "sales_by_customer": list(by_customer.values()),
            "ingredient_consumption": [
                {
                    **usage,
                    "quantity": str(usage["quantity"]),
                    "cost_ugx": str(usage["cost_ugx"]),
                }
                for usage in ingredient_usage.values()
            ],
            "outstanding_invoices": [
                row for row in rows if row["outstanding_ugx"] > 0
            ],
            "payments_received": payment_rows,
        }
        export_format = request.query_params.get("export")
        if export_format == "csv":
            output = StringIO()
            writer = csv.DictWriter(output, fieldnames=list(rows[0]) if rows else [
                "order", "date", "customer", "items", "sales_ugx",
                "ingredient_and_preparation_cost_ugx", "gross_profit_ugx",
                "paid_ugx", "outstanding_ugx", "status",
            ])
            writer.writeheader()
            writer.writerows(rows)
            response = HttpResponse(output.getvalue(), content_type="text/csv")
            response["Content-Disposition"] = 'attachment; filename="external-order-report.csv"'
            return response
        if export_format == "xlsx":
            return _xlsx_report(rows, summary, breakdowns)
        if export_format == "pdf":
            return _pdf_report(rows, summary, start, end)
        return Response(
            {
                "period": {
                    "start": start.isoformat() if start else "",
                    "end": end.isoformat() if end else "",
                },
                "summary": summary,
                "rows": rows,
                "breakdowns": breakdowns,
            }
        )


def _xlsx_report(rows, summary, breakdowns):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "External orders"
    headers = list(rows[0]) if rows else [
        "order", "date", "customer", "items", "sales_ugx",
        "ingredient_and_preparation_cost_ugx", "gross_profit_ugx",
        "paid_ugx", "outstanding_ugx", "status",
    ]
    sheet.append(headers)
    for row in rows:
        sheet.append([row.get(header, "") for header in headers])
    summary_sheet = workbook.create_sheet("Summary")
    summary_sheet.append(["Metric", "UGX / count"])
    for key, value in summary.items():
        summary_sheet.append([key, value])
    for title, breakdown_rows in breakdowns.items():
        sheet = workbook.create_sheet(title[:31])
        headers = list(breakdown_rows[0]) if breakdown_rows else []
        if headers:
            sheet.append(headers)
            for row in breakdown_rows:
                sheet.append([row.get(header, "") for header in headers])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return FileResponse(
        output,
        as_attachment=True,
        filename="external-order-report.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _pdf_report(rows, summary, start, end):
    output = BytesIO()
    document = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    story = [
        Paragraph("External Business Food Sales", styles["Title"]),
        Paragraph(
            f"Period: {start or 'All'} to {end or 'All'}",
            styles["Normal"],
        ),
        Paragraph(
            f"Orders: {summary['orders']} · Sales: UGX {summary['sales_ugx']:,} · "
            f"Cost: UGX {summary['cost_ugx']:,} · Profit: UGX {summary['gross_profit_ugx']:,}",
            styles["Normal"],
        ),
        Spacer(1, 6 * mm),
    ]
    data = [["Order", "Date", "Customer", "Sales", "Cost", "Profit", "Balance"]]
    data.extend(
        [
            row["order"],
            row["date"],
            row["customer"],
            f"{row['sales_ugx']:,}",
            f"{row['ingredient_and_preparation_cost_ugx']:,}",
            f"{row['gross_profit_ugx']:,}",
            f"{row['outstanding_ugx']:,}",
        ]
        for row in rows
    )
    table = Table(data, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#174c3c")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#dce4df")),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(table)
    document.build(story)
    output.seek(0)
    return FileResponse(
        output,
        as_attachment=True,
        filename="external-order-report.pdf",
        content_type="application/pdf",
    )
