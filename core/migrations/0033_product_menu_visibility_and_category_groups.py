from django.db import migrations, models
from django.utils.text import slugify


def create_category(
    category_model,
    database,
    name,
    parent=None,
    sort_order=0,
    is_visible=True,
):
    manager = category_model.objects.using(database)
    category = manager.filter(name__iexact=name).first()
    if category is not None:
        updates = []
        if category.parent_id != (parent.pk if parent else None):
            category.parent = parent
            updates.append("parent")
        if category.name != name:
            category.name = name
            updates.append("name")
        if updates:
            category.save(update_fields=updates)
        return category

    base_slug = slugify(name) or "category"
    slug = base_slug
    suffix = 2
    while manager.filter(slug=slug).exists():
        slug = f"{base_slug}-{suffix}"
        suffix += 1
    return manager.create(
        name=name,
        slug=slug,
        parent=parent,
        sort_order=sort_order,
        is_visible=is_visible,
    )


def group_existing_categories(apps, schema_editor):
    Category = apps.get_model("core", "Category")
    database = schema_editor.connection.alias

    groups = [
        ("Menu", 0, True),
        ("Farm Products", 1, False),
        ("Bar", 2, True),
        ("Outside Catering", 3, False),
        ("Others", 4, False),
    ]
    group_categories = {}
    for name, sort_order, is_visible in groups:
        group_categories[name] = create_category(
            Category,
            database,
            name,
            sort_order=sort_order,
            is_visible=is_visible,
        )

    beverages = create_category(
        Category,
        database,
        "Beverages",
        parent=group_categories["Bar"],
        sort_order=0,
    )

    reserved_ids = {
        category.pk
        for category in group_categories.values()
    }
    reserved_ids.add(beverages.pk)
    roots = list(
        Category.objects.using(database)
        .filter(parent__isnull=True)
        .exclude(pk__in=reserved_ids)
    )
    for category in roots:
        category.parent_id = group_categories["Menu"].pk
        category.save(update_fields=("parent",))


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0032_staffnotificationschedule_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="product",
            name="is_menu_visible",
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(group_existing_categories, migrations.RunPython.noop),
    ]
