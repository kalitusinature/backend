from django.db.models import Case, IntegerField, Value, When

from .models import Category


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
