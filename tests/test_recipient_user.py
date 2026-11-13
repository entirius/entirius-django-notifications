# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Notifications addressed to one staff user, and notifications kept out of the escalation ladder."""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django_notifications.enums import Severity
from django_notifications.models import Delivery, Notification
from django_notifications.services.escalation_service import run_escalation
from django_notifications.services.notify_service import notify
from tests.conftest import CHANNEL_IDX, api_url
from tests.factories import EscalationRuleFactory


def _staff(username: str):
    return get_user_model().objects.create_user(username=username, is_staff=True)


def _api(user) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


def _raise(subject_ref: str, user=None, **kwargs) -> Notification:
    return notify(
        channel_idx=CHANNEL_IDX,
        recipient_role="sales",
        severity=kwargs.pop("severity", "high"),
        subject_ref=subject_ref,
        title=kwargs.pop("title", "Call back"),
        recipient_user_id=user.pk if user else None,
        **kwargs,
    )


@pytest.fixture
def ann(db):
    return _staff("ann")


@pytest.fixture
def bob(db):
    return _staff("bob")


@pytest.fixture
def inbox(channel, ann, bob):
    """One row for Ann, one for Bob, one role-wide."""
    return {"ann": _raise("lead:1", ann), "bob": _raise("lead:2", bob), "all": _raise("lead:3")}


def _refs(client: APIClient) -> list[str]:
    return sorted(item["subject_ref"] for item in client.get(api_url("notifications/")).json()["results"])


def test_each_user_sees_own_and_role_wide_rows(inbox, ann, bob):
    assert _refs(_api(ann)) == ["lead:1", "lead:3"]
    assert _refs(_api(bob)) == ["lead:2", "lead:3"]


def test_unread_count_is_per_user(inbox, ann, bob):
    assert _api(ann).get(api_url("notifications/unread-count/")).json() == {"unread": 2}
    _api(bob).post(api_url(f"notifications/{inbox['bob'].pk}/read/"))
    assert _api(bob).get(api_url("notifications/unread-count/")).json() == {"unread": 1}
    assert _api(ann).get(api_url("notifications/unread-count/")).json() == {"unread": 2}


def test_mark_all_read_touches_only_visible_rows(inbox, ann):
    assert _api(ann).post(api_url("notifications/read-all/"), {}, format="json").json() == {"updated": 2}
    inbox["bob"].refresh_from_db()
    inbox["all"].refresh_from_db()
    assert inbox["bob"].read_at is None
    assert inbox["all"].read_at is not None


@pytest.mark.parametrize("path", ["notifications/{pk}/", "notifications/{pk}/read/"])
def test_another_users_row_is_404(inbox, ann, path):
    client = _api(ann)
    url = api_url(path.format(pk=inbox["bob"].pk))
    response = client.post(url) if path.endswith("read/") else client.get(url)
    assert response.status_code == 404
    inbox["bob"].refresh_from_db()
    assert inbox["bob"].read_at is None


def test_response_carries_recipient_user_and_escalate(inbox, ann):
    body = _api(ann).get(api_url(f"notifications/{inbox['ann'].pk}/")).json()
    assert (body["recipient_user_id"], body["escalate"]) == (ann.pk, True)
    role_wide = _api(ann).get(api_url(f"notifications/{inbox['all'].pk}/")).json()
    assert role_wide["recipient_user_id"] is None


def test_dedup_counts_a_repeat_for_the_same_user(channel, ann):
    first = _raise("lead:1", ann)
    again = _raise("lead:1", ann)
    assert again.pk == first.pk
    assert again.count == 2


def test_dedup_keeps_two_users_and_role_wide_apart(channel, ann, bob):
    rows = {_raise("lead:1", ann).pk, _raise("lead:1", bob).pk, _raise("lead:1").pk}
    assert len(rows) == 3
    assert _raise("lead:1").count == 2


def test_role_wide_title_never_absorbs_a_personal_row(channel, ann):
    role_wide = _raise("lead:1", title=f"Call back|user:{ann.pk}")
    personal = _raise("lead:1", ann)
    assert personal.pk != role_wide.pk
    assert personal.recipient_user_id == ann.pk


def test_unknown_user_raises_value_error(channel):
    with pytest.raises(ValueError, match="Unknown recipient user"):
        notify(
            channel_idx=CHANNEL_IDX,
            recipient_role="sales",
            severity="high",
            subject_ref="lead:1",
            title="Call back",
            recipient_user_id=987654,
        )
    assert not Notification.objects.exists()


def test_deleted_user_row_becomes_role_wide(channel, ann, bob):
    notification = _raise("lead:1", ann)
    ann.delete()
    notification.refresh_from_db()
    assert notification.recipient_user_id is None
    assert _refs(_api(bob)) == ["lead:1"]


@pytest.mark.parametrize("severity", [s.value for s in Severity])
def test_escalate_false_is_never_escalated(channel, ann, severity, django_capture_on_commit_callbacks):
    EscalationRuleFactory(channel=channel, severity=severity, after_minutes=0)
    quiet = _raise("lead:1", ann, severity=severity, escalate=False)
    loud = _raise("lead:2", ann, severity=severity)
    with django_capture_on_commit_callbacks():
        created = run_escalation(now=quiet.created_at + timedelta(days=1))
    assert created == 1
    assert list(Delivery.objects.exclude(kind="in_app").values_list("notification_id", flat=True)) == [loud.pk]
