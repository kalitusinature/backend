from django.db.models import Case, IntegerField, Value, When

from .models import Category, Product


def category_tree_metadata():
    rows = list(Category.objects.values_list("id", "parent_id", "slug"))
    parent_by_id = {category_id: parent_id for category_id, parent_id, _ in rows}
    slug_by_id = {category_id: slug for category_id, _, slug in rows}
    paths = {}
    for category_id in slug_by_id:
        parts = []
        current_id = category_id
        visited = set()
        while current_id in slug_by_id and current_id not in visited:
            visited.add(current_id)
            parts.append(slug_by_id[current_id])
            current_id = parent_by_id[current_id]
        paths[category_id] = "/" + "/".join(reversed(parts))
    return {"parent_by_id": parent_by_id, "paths": paths}


def category_product_counts(parent_by_id):
    product_categories = {}
    for product_id, category_id in Product.objects.values_list("pk", "category_id"):
        product_categories.setdefault(product_id, set()).add(category_id)
    for product_id, category_id in Product.categories.through.objects.values_list(
        "menu_item_id", "category_id"
    ):
        product_categories.setdefault(product_id, set()).add(category_id)

    counts = {}
    for category_ids in product_categories.values():
        ancestors = set()
        for category_id in category_ids:
            current_id = category_id
            visited = set()
            while current_id in parent_by_id and current_id not in visited:
                visited.add(current_id)
                ancestors.add(current_id)
                current_id = parent_by_id[current_id]
        for category_id in ancestors:
            counts[category_id] = counts.get(category_id, 0) + 1
    return counts


def category_descendant_ids(category_id, include_self=True):
    rows = list(Category.objects.values_list("id", "parent_id"))
    children_by_parent = {}
    for row_id, parent_id in rows:
        children_by_parent.setdefault(parent_id, []).append(row_id)

    descendants = {category_id} if include_self else set()
    pending = list(children_by_parent.get(category_id, ()))
    while pending:
        current_id = pending.pop()
        if current_id in descendants:
            continue
        descendants.add(current_id)
        pending.extend(children_by_parent.get(current_id, ()))
    return descendants


def farm_category_ids():
    farm_category = Category.objects.filter(slug="farm-products").first()
    if farm_category is None:
        farm_category = Category.objects.filter(
            name__iexact="Farm Products",
            parent__isnull=True,
        ).first()
    if farm_category is None:
        return set()
    return category_descendant_ids(farm_category.pk)


def visible_category_ids():
    rows = list(Category.objects.values_list("id", "parent_id", "is_visible"))
    categories = {
        category_id: (parent_id, is_visible)
        for category_id, parent_id, is_visible in rows
    }
    visible_ids = set()

    for category_id in categories:
        current_id = category_id
        visited = set()
        is_visible = True
        while current_id is not None:
            if current_id in visited:
                is_visible = False
                break
            visited.add(current_id)
            category = categories.get(current_id)
            if category is None or not category[1]:
                is_visible = False
                break
            current_id = category[0]
        if is_visible:
            visible_ids.add(category_id)
    return visible_ids


def ordered_category_ids(category_ids):
    rows = list(
        Category.objects.filter(pk__in=category_ids)
        .order_by("sort_order", "name", "pk")
        .values_list("id", "parent_id")
    )
    rows_by_parent = {}
    for category_id, parent_id in rows:
        rows_by_parent.setdefault(parent_id, []).append(category_id)

    ordered_ids = []
    pending = list(reversed(rows_by_parent.get(None, ())))
    while pending:
        category_id = pending.pop()
        ordered_ids.append(category_id)
        pending.extend(reversed(rows_by_parent.get(category_id, ())))
    return ordered_ids


def visible_categories_queryset():
    category_ids = ordered_category_ids(visible_category_ids())
    if not category_ids:
        return Category.objects.none()
    ordering = Case(
        *[
            When(pk=category_id, then=Value(order))
            for order, category_id in enumerate(category_ids)
        ],
        output_field=IntegerField(),
    )
    return (
        Category.objects.filter(pk__in=category_ids)
        .select_related("parent")
        .order_by(ordering)
    )


def visible_category_from_path(path):
    slugs = [part for part in path.strip("/").split("/") if part]
    if not slugs:
        return None

    if len(slugs) == 1:
        category = Category.objects.filter(slug=slugs[0]).first()
        if category is None:
            return None
    else:
        parent_id = None
        category = None
        for slug in slugs:
            category = Category.objects.filter(
                parent_id=parent_id,
                slug=slug,
            ).first()
            if category is None:
                return None
            parent_id = category.pk

    if category.pk not in visible_category_ids():
        return None
    return category
