"""Regression tests for selecting and toggling a nursing side."""

from datetime import datetime, timezone
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from google.api_core.exceptions import FailedPrecondition
from google.cloud.firestore import AsyncClient
from google.cloud.firestore_v1._helpers import WriteOption

from huckleberry_api import HuckleberryAPI
from huckleberry_api.firebase_types import FeedSide

NOW = 1_800_000_000.0
REVISION = datetime.fromtimestamp(NOW, tz=timezone.utc)


@pytest.fixture
def feed():
    return {
        "timer": {
            "active": True,
            "paused": False,
            "activeSide": "left",
            "lastSide": "none",
            "feedStartTime": NOW - 120,
            "timerStartTime": NOW - 20,
            "leftDuration": 10,
            "rightDuration": 5,
            "uuid": "synthetic-session",
        }
    }


@pytest.fixture
def reference(feed):
    reference = Mock()

    async def get(*, timeout: float):
        return Mock(exists=True, update_time=REVISION, to_dict=lambda: feed)

    async def update(fields: dict, *, option: WriteOption, retry: object):
        assert option == AsyncClient.write_option(last_update_time=REVISION)
        assert retry is None
        feed["timer"].update({key.removeprefix("timer."): value for key, value in fields.items()})

    reference.get = AsyncMock(side_effect=get)
    reference.update = AsyncMock(side_effect=update)
    return reference


@pytest.fixture
def api(websession, monkeypatch, reference):
    api = HuckleberryAPI(email="test", password="unused", timezone="UTC", websession=websession)
    client = Mock(write_option=AsyncClient.write_option)
    client.collection.return_value.document.return_value = reference
    monkeypatch.setattr(api, "_get_firestore_client", AsyncMock(return_value=client))
    monkeypatch.setattr("huckleberry_api._feeding.time.time", lambda: NOW)
    return api


@pytest.mark.parametrize(
    ("old_side", "new_side", "left_duration", "right_duration"),
    [("left", "right", 30, 5), ("right", "left", 10, 25)],
)
async def test_explicit_switch_accumulates_once(
    api, feed, reference, old_side, new_side, left_duration, right_duration
):
    timer = feed["timer"]
    timer["activeSide"] = old_side

    await api.switch_nursing_side("child", side=new_side)
    await api.switch_nursing_side("child", side=new_side)

    reference.update.assert_awaited_once()
    assert timer["activeSide"] == new_side
    assert timer["timerStartTime"] == NOW
    assert timer["leftDuration"] == left_duration
    assert timer["rightDuration"] == right_duration


async def test_select_running_side_preserves_segment(api, feed, reference):
    before = feed["timer"].copy()

    await api.switch_nursing_side("child", side="left")

    reference.update.assert_not_awaited()
    assert feed["timer"] == before


async def test_omitted_side_toggles_both_ways(api, feed, reference):
    await api.switch_nursing_side("child")
    assert feed["timer"]["activeSide"] == "right"
    await api.switch_nursing_side("child")
    assert feed["timer"]["activeSide"] == "left"
    assert reference.update.await_count == 2


@pytest.mark.parametrize(("side", "target"), [("left", "left"), ("right", "right"), (None, "right")])
async def test_switch_resumes_paused_timer_without_charging_paused_time(api, feed, reference, side, target):
    timer = feed["timer"]
    timer.update(paused=True, lastSide="left")
    del timer["activeSide"]

    await api.switch_nursing_side("child", side=side)

    reference.update.assert_awaited_once()
    assert timer["activeSide"] == target
    assert timer["paused"] is False
    assert timer["timerStartTime"] == NOW
    assert timer["leftDuration"] == 10
    assert timer["rightDuration"] == 5


@pytest.mark.parametrize("state", ["missing_document", "missing_timer", "inactive"])
async def test_switch_inactive_session_does_not_write(api, feed, reference, state):
    if state == "missing_document":
        reference.get.side_effect = None
        reference.get.return_value = Mock(exists=False)
    elif state == "missing_timer":
        del feed["timer"]
    else:
        feed["timer"]["active"] = False

    await api.switch_nursing_side("child", side="right")

    reference.update.assert_not_awaited()


@pytest.mark.parametrize("side", ["none", "invalid"])
async def test_invalid_target_is_rejected_before_reading(api, reference, side):
    with pytest.raises(ValueError, match="side must be"):
        await api.switch_nursing_side("child", side=cast(FeedSide, side))

    reference.get.assert_not_awaited()
    reference.update.assert_not_awaited()


async def test_switch_rejects_intervening_timer_change(api, feed, reference):
    new_revision = datetime.fromtimestamp(NOW + 1, tz=timezone.utc)

    async def update_after_phone_pause(fields: dict, *, option: WriteOption, retry: object):
        feed["timer"].update(paused=True, lastSide="left")
        del feed["timer"]["activeSide"]
        assert option == AsyncClient.write_option(last_update_time=REVISION)
        assert retry is None
        if option != AsyncClient.write_option(last_update_time=new_revision):
            raise FailedPrecondition("feed changed")

    reference.update.side_effect = update_after_phone_pause
    with pytest.raises(FailedPrecondition, match="feed changed"):
        await api.switch_nursing_side("child", side="right")

    reference.get.assert_awaited_once()
    reference.update.assert_awaited_once()
    assert feed["timer"]["paused"] is True
    assert "activeSide" not in feed["timer"]
