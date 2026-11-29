# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""`notify()` — the one entry point every module uses to ask a human for attention."""

import hashlib
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from django_notifications.enums import DeliveryKind, DeliveryStatus, Severity
from django_notifications.models import Channel, Delivery, Notification
from django_notifications.settings import NOTIFICATIONS_DEDUP_WINDOW_S


def notify(
    *,
    channel_idx: str,
    recipient_role: str,
    severity: str,
    subject_ref: str,
    title: str,
    body: str = "",
    dedup_window_s: int = NOTIFICATIONS_DEDUP_WINDOW_S,
    recipient_user_id: int | None = None,
    escalate: bool = True,
) -> Notification:
    """Create an unread in-app notification, or count a repeat of an unread one inside the dedup window.

    `recipient_user_id` addresses one staff user (null = everyone with the role); `escalate=False` keeps the
    notification in the bell only. Raises `Channel.DoesNotExist` for an unknown channel and `ValueError` for an
    unknown severity or user.
    """
    fields = {
        "recipient_role": recipient_role,
        "severity": Severity(severity).value,
        "subject_ref": subject_ref,
        "title": title,
        "body": body,
        "recipient_user_id": _existing_user_id(recipient_user_id),
        "escalate": escalate,
    }
    return _create_or_count(channel_idx, fields, dedup_window_s)


def _existing_user_id(user_id: int | None) -> int | None:
    if user_id is not None and not get_user_model().objects.filter(pk=user_id).exists():
        raise ValueError(f"Unknown recipient user: {user_id}")
    return user_id


def _dedup_key(subject_ref: str, title: str, user_id: int | None) -> str:
    """Role-wide keys stay as before 0.3.0; a personal key adds the user, so two people never share a row."""
    raw = f"{subject_ref}|{title}" if user_id is None else f"{subject_ref}|{title}|user:{user_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:64]


def _create_or_count(channel_idx: str, fields: dict, window_s: int) -> Notification:
    dedup_key = _dedup_key(fields["subject_ref"], fields["title"], fields["recipient_user_id"])
    with transaction.atomic():
        # Locking the channel row serialises concurrent notify() calls, so a first occurrence
        # cannot be inserted twice (there is no existing notification row to lock yet).
        channel = Channel.objects.select_for_update().get(idx=channel_idx)
        mine = channel.notifications.filter(recipient_user_id=fields["recipient_user_id"])
        repeat = _recent_unread(mine, dedup_key, window_s)
        if repeat is not None:
            return _count_repeat(repeat)
        notification = Notification.objects.create(channel=channel, dedup_key=dedup_key, **fields)
        Delivery.objects.create(
            notification=notification, kind=DeliveryKind.IN_APP, status=DeliveryStatus.SENT, sent_at=timezone.now()
        )
    return notification


def _recent_unread(rows: QuerySet[Notification], dedup_key: str, window_s: int) -> Notification | None:
    since = timezone.now() - timedelta(seconds=window_s)
    candidates = rows.filter(dedup_key=dedup_key, read_at__isnull=True, created_at__gte=since)
    return candidates.order_by("-created_at").first()


def _count_repeat(notification: Notification) -> Notification:
    Notification.objects.filter(pk=notification.pk).update(count=F("count") + 1, modified_at=timezone.now())
    notification.refresh_from_db()
    return notification
