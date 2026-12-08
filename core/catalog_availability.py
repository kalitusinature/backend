from decimal import Decimal


def inventory_item_quantity(item, main_location_id):
    if main_location_id:
        balance = next(
            (
                row
                for row in item.inventory_balances.all()
                if row.location_id == main_location_id
            ),
            None,
        )
        if balance:
            return balance.quantity_on_hand
    return item.quantity_on_hand


def product_availability(product, main_location_id):
    if not product.is_available:
        return False, "disabled"
    if not product.allow_sales:
        return False, "not_for_sale"
    if product.recipe_enabled:
        from purchasing.services import recipe_quantity_in_item_units

        recipe = getattr(product, "inventory_recipe", None)
        if recipe is None:
            return False, "recipe_missing"

        ingredients = list(recipe.ingredients.all())
        if not recipe.auto_unavailable_when_insufficient:
            return True, "recipe_managed"
        if not ingredients:
            return False, "recipe_unconfigured"
        for ingredient in ingredients:
            required = (
                recipe_quantity_in_item_units(
                    ingredient.quantity,
                    ingredient.unit_of_measure,
                    ingredient.item.unit_of_measure,
                )
                / recipe.serving_size
                * (Decimal("1") + recipe.wastage_percent / Decimal("100"))
                * (
                    Decimal("1")
                    + ingredient.wastage_percent / Decimal("100")
                )
            )
            if (
                inventory_item_quantity(ingredient.item, main_location_id)
                < required
            ):
                return False, "out_of_stock"
        return True, "in_stock"
    if not product.track_stock:
        return True, "untracked"

    stock_items = list(product.purchasing_items.all())
    if not stock_items:
        return False, "stock_unlinked"
    has_stock = any(
        inventory_item_quantity(item, main_location_id) > 0
        for item in stock_items
    )
    return has_stock, "in_stock" if has_stock else "out_of_stock"
