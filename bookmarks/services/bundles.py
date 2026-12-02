from django.db import transaction
from django.db.models import Max

from bookmarks.models import BookmarkBundle, User

BUNDLE_ORDER_STEP = 1000


def _lock_owner(user: User):
    # Serialize bundle mutations for the same owner. Without this, concurrent
    # moves can calculate new orders from the same snapshot and overwrite each
    # other even though only a single bundle should change.
    User.objects.select_for_update().get(pk=user.pk)


def _reindex_bundles(bundles: list[BookmarkBundle]):
    # First move all orders above the current maximum so that the second update
    # can assign the final orders without temporarily colliding with old values.
    max_order = max(bundle.order for bundle in bundles)
    temporary_start = max_order + BUNDLE_ORDER_STEP
    for index, bundle in enumerate(bundles):
        bundle.order = temporary_start + index * BUNDLE_ORDER_STEP
    BookmarkBundle.objects.bulk_update(bundles, ["order"])

    for index, bundle in enumerate(bundles):
        bundle.order = index * BUNDLE_ORDER_STEP
    BookmarkBundle.objects.bulk_update(bundles, ["order"])


def create_bundle(bundle: BookmarkBundle, current_user: User):
    bundle.owner = current_user
    with transaction.atomic():
        _lock_owner(current_user)

        if bundle.order is None:
            max_order = BookmarkBundle.objects.filter(owner=current_user).aggregate(
                Max("order")
            )["order__max"]
            bundle.order = 0 if max_order is None else max_order + BUNDLE_ORDER_STEP

        bundle.save()
    return bundle


def move_bundle(bundle_to_move: BookmarkBundle, new_order: int):
    with transaction.atomic():
        _lock_owner(bundle_to_move.owner)
        user_bundles = list(
            BookmarkBundle.objects.select_for_update()
            .filter(owner=bundle_to_move.owner)
            .order_by("order", "id")
        )

        current_index = user_bundles.index(bundle_to_move)
        if new_order == current_index:
            return

        user_bundles.remove(bundle_to_move)
        user_bundles.insert(new_order, bundle_to_move)
        new_index = user_bundles.index(bundle_to_move)

        if new_index == 0:
            bundle_to_move.order = user_bundles[1].order - BUNDLE_ORDER_STEP
        elif new_index == len(user_bundles) - 1:
            bundle_to_move.order = user_bundles[-2].order + BUNDLE_ORDER_STEP
        else:
            previous_bundle = user_bundles[new_index - 1]
            next_bundle = user_bundles[new_index + 1]
            if next_bundle.order - previous_bundle.order <= 1:
                _reindex_bundles(user_bundles)
                return
            bundle_to_move.order = (previous_bundle.order + next_bundle.order) // 2

        bundle_to_move.save(update_fields=["order"])


def delete_bundle(bundle: BookmarkBundle):
    with transaction.atomic():
        _lock_owner(bundle.owner)
        bundle.delete()
