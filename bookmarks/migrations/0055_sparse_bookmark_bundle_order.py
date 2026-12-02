from django.db import migrations, models

BUNDLE_ORDER_STEP = 1000


def renumber_bundle_orders(apps, schema_editor):
    BookmarkBundle = apps.get_model("bookmarks", "BookmarkBundle")
    db_alias = schema_editor.connection.alias
    owner_ids = list(
        BookmarkBundle.objects.using(db_alias)
        .values_list("owner_id", flat=True)
        .distinct()
    )

    for owner_id in owner_ids:
        bundles = list(
            BookmarkBundle.objects.using(db_alias)
            .filter(owner_id=owner_id)
            .order_by("order", "date_created", "id")
        )
        for index, bundle in enumerate(bundles):
            bundle.order = index * BUNDLE_ORDER_STEP
        BookmarkBundle.objects.using(db_alias).bulk_update(bundles, ["order"])


class Migration(migrations.Migration):
    dependencies = [
        ("bookmarks", "0054_bookmarkbundle_filter_shared_and_more"),
    ]

    operations = [
        migrations.RunPython(renumber_bundle_orders, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="bookmarkbundle",
            constraint=models.UniqueConstraint(
                fields=("owner", "order"),
                name="unique_bookmark_bundle_order_per_owner",
            ),
        ),
    ]
