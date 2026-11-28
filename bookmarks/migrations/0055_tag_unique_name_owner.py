from django.db import migrations, models
from django.db.models import Count, Min
from django.db.models.functions import Lower


def merge_duplicate_tags(apps, schema_editor):
    Tag = apps.get_model("bookmarks", "Tag")
    Bookmark = apps.get_model("bookmarks", "Bookmark")
    BookmarkTag = Bookmark.tags.through

    duplicate_groups = (
        Tag.objects.annotate(normalized_name=Lower("name"))
        .values("owner_id", "normalized_name")
        .annotate(tag_count=Count("id"), canonical_id=Min("id"))
        .filter(tag_count__gt=1)
    )

    for group in duplicate_groups.iterator():
        duplicate_tag_ids = list(
            Tag.objects.filter(owner_id=group["owner_id"])
            .annotate(normalized_name=Lower("name"))
            .filter(normalized_name=group["normalized_name"])
            .exclude(id=group["canonical_id"])
            .values_list("id", flat=True)
        )

        bookmark_ids = list(
            BookmarkTag.objects.filter(tag_id__in=duplicate_tag_ids)
            .values_list("bookmark_id", flat=True)
            .distinct()
        )
        existing_bookmark_ids = set(
            BookmarkTag.objects.filter(tag_id=group["canonical_id"]).values_list(
                "bookmark_id", flat=True
            )
        )

        BookmarkTag.objects.filter(tag_id__in=duplicate_tag_ids).delete()
        BookmarkTag.objects.bulk_create(
            [
                BookmarkTag(bookmark_id=bookmark_id, tag_id=group["canonical_id"])
                for bookmark_id in bookmark_ids
                if bookmark_id not in existing_bookmark_ids
            ],
            ignore_conflicts=True,
        )
        Tag.objects.filter(id__in=duplicate_tag_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("bookmarks", "0054_bookmarkbundle_filter_shared_and_more"),
    ]

    operations = [
        migrations.RunPython(merge_duplicate_tags, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="tag",
            constraint=models.UniqueConstraint(
                Lower("name"),
                "owner",
                name="unique_tag_owner_name_ci",
            ),
        ),
    ]
