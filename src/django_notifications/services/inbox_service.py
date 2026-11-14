# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Reading side of notifications for the admin API: list, count, detail, mark read.

Every read is scoped to the requesting user: role-wide rows (`recipient_user` null) plus the user's own rows.
"""

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Q, QuerySet
from django.utils import timezone

from django_notifications.models import Channel, Notification


def get_channel(channel_idx: str) -> Channel:
    return Channel.objects.get(idx=channel_idx)


def _visible(channel: Channel, user: AbstractBaseUser) -> QuerySet[Notification]:
    """Role-wide rows and the user's own — never another user's."""
    mine = Q(recipient_user__isnull=True) | Q(recipient_user_id=user.pk)
    return Notification.objects.filter(mine, channel=channel)


def list_notifications(
    channel: Channel, user: AbstractBaseUser, *, unread: bool = False, role: str | None = None
) -> QuerySet[Notification]:
    """Newest first."""
    qs = _visible(channel, user)
    if unread:
        qs = qs.filter(read_at__isnull=True)
    if role:
        qs = qs.filter(recipient_role=role)
    return qs.order_by("-created_at", "-pk")


def unread_count(channel: Channel, user: AbstractBaseUser) -> int:
    return _visible(channel, user).filter(read_at__isnull=True).count()


def get_notification(channel: Channel, user: AbstractBaseUser, pk: int) -> Notification:
    """Raises `Notification.DoesNotExist` for a missing row, another channel's or another user's."""
    return _visible(channel, user).prefetch_related("deliveries").get(pk=pk)


def mark_read(notification: Notification) -> Notification:
    """Idempotent — an already read notification keeps its original `read_at`."""
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at", "modified_at"])
    return notification


def mark_all_read(channel: Channel, user: AbstractBaseUser, *, role: str | None = None) -> int:
    """Mark every unread notification the user sees (optionally one role) read; returns how many."""
    qs = list_notifications(channel, user, unread=True, role=role).order_by()
    now = timezone.now()
    return qs.update(read_at=now, modified_at=now)
