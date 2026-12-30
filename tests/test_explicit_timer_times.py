"""Unit tests for explicit start/end times across every live timer."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any

import aiohttp
import pytest
import pytest_asyncio
from google.api_core.exceptions import AlreadyExists, FailedPrecondition, NotFound, PermissionDenied, ServiceUnavailable
from google.cloud.firestore import AsyncClient, DELETE_FIELD
from google.cloud.firestore_v1._helpers import WriteOption

from huckleberry_api import HuckleberryAPI

NOW = 1_800_000_000.0
CHILD = "child"


def _event(seconds_ago: float) -> datetime:
    return datetime.fromtimestamp(NOW - seconds_ago, tz=dt_timezone.utc)


class _Snapshot:
    def __init__(self, data: dict[str, Any] | None, update_time: datetime) -> None:
        self._data = copy.deepcopy(data)
        self.update_time = update_time

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return self._data


def _set_path(target: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    if value is DELETE_FIELD:
        node.pop(parts[-1], None)
    else:
        node[parts[-1]] = copy.deepcopy(value)


def _merge(target: dict[str, Any], data: dict[str, Any]) -> None:
    for key, value in data.items():
        existing = target.get(key)
        if isinstance(value, dict) and isinstance(existing, dict):
            _merge(existing, value)
        else:
            target[key] = copy.deepcopy(value)


class _Document:
    def __init__(self, store: _Store, path: str) -> None:
        self._store = store
        self._path = path

    async def get(self, *args: Any, **kwargs: Any) -> _Snapshot:
        return _Snapshot(self._store.documents.get(self._path), self._store.update_time(self._path))

    async def set(self, data: dict[str, Any], merge: bool = False) -> None:
        self._set(data, merge)

    def _set(self, data: dict[str, Any], merge: bool = False) -> None:
        self._store.record_write("set", self._path, data)
        if merge:
            _merge(self._store.documents.setdefault(self._path, {}), data)
        else:
            self._store.documents[self._path] = copy.deepcopy(data)

    async def update(self, data: dict[str, Any], option: WriteOption | None = None, *, retry: object = None) -> None:
        self._check_update(option)
        self._update(data)

    def _check_update(self, option: WriteOption | None) -> None:
        exists = self._path in self._store.documents
        if option is not None and (
            not exists or option != self._store.write_option(last_update_time=self._store.update_time(self._path))
        ):
            raise FailedPrecondition("document revision changed")
        if not exists:
            raise NotFound("document does not exist")

    def _update(self, data: dict[str, Any]) -> None:
        self._store.record_write("update", self._path, data)
        target = self._store.documents[self._path]
        for dotted, value in data.items():
            _set_path(target, dotted, value)

    def collection(self, name: str) -> _Collection:
        return _Collection(self._store, f"{self._path}/{name}")


class _Collection:
    def __init__(self, store: _Store, path: str) -> None:
        self._store = store
        self._path = path

    def document(self, document_id: str) -> _Document:
        return _Document(self._store, f"{self._path}/{document_id}")


class _Batch:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.creates: list[tuple[_Document, dict[str, Any]]] = []
        self.updates: list[tuple[_Document, dict[str, Any], WriteOption | None]] = []

    def create(self, reference: _Document, data: dict[str, Any]) -> None:
        self.creates.append((reference, data))

    def update(self, reference: _Document, data: dict[str, Any], option: WriteOption | None = None) -> None:
        self.updates.append((reference, data, option))

    async def commit(self, *, retry: object = False) -> None:
        assert retry is None
        # Check every precondition before applying any write, with no suspension.
        for reference, _ in self.creates:
            if reference._path in self.store.documents:
                raise AlreadyExists("history document already exists")
        for reference, _, option in self.updates:
            reference._check_update(option)
        for reference, data in self.creates:
            reference._set(data)
        for reference, data, _ in self.updates:
            reference._update(data)


class _Store:
    write_option = staticmethod(AsyncClient.write_option)

    def __init__(self, documents: dict[str, dict[str, Any]] | None = None) -> None:
        self.documents = copy.deepcopy(documents or {})
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self._versions: dict[str, int] = {}

    def update_time(self, path: str) -> datetime:
        return datetime.fromtimestamp(NOW + self._versions.get(path, 0), tz=dt_timezone.utc)

    def record_write(self, method: str, path: str, data: dict[str, Any]) -> None:
        self.writes.append((method, path, data))
        self._versions[path] = len(self.writes)

    def batch(self) -> _Batch:
        return _Batch(self)

    def collection(self, name: str) -> _Collection:
        return _Collection(self, name)

    def writes_to(self, path: str) -> list[tuple[str, str, dict[str, Any]]]:
        return [write for write in self.writes if write[1] == path]

    def writes_under(self, prefix: str) -> list[tuple[str, str, dict[str, Any]]]:
        return [write for write in self.writes if write[1].startswith(f"{prefix}/")]


@pytest_asyncio.fixture
async def fixed_now(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setattr("huckleberry_api._sleep.time.time", lambda: NOW)
    return NOW


@pytest_asyncio.fixture
async def store(websession: aiohttp.ClientSession, fixed_now: float) -> _Store:
    return _Store()


@pytest_asyncio.fixture
async def api(websession: aiohttp.ClientSession, store: _Store, monkeypatch: pytest.MonkeyPatch) -> HuckleberryAPI:
    api_instance = HuckleberryAPI(email="test@example.com", password="unused", timezone="UTC", websession=websession)

    async def fake_client() -> _Store:
        return store

    async def fake_offset() -> float:
        return 0.0

    monkeypatch.setattr(api_instance, "_get_firestore_client", fake_client)
    monkeypatch.setattr(api_instance, "_get_timezone_offset_minutes", fake_offset)
    return api_instance


class TestSleepExplicitTimes:
    async def test_start_with_time_uses_requested_start(self, api: HuckleberryAPI, store: _Store) -> None:
        start_time = _event(900)

        await api.start_sleep(CHILD, start_time=start_time)

        timer = store.writes_to(f"sleep/{CHILD}")[0][2]["timer"]
        assert timer["timerStartTime"] == pytest.approx(start_time.timestamp() * 1000)
        assert timer["local_timestamp"] == pytest.approx(NOW)

    async def test_start_while_active_moves_start_without_restarting(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": False,
                "timerStartTime": (NOW - 1200) * 1000,
                "uuid": "keepme",
                "timestamp": {"seconds": NOW - 1200},
                "local_timestamp": NOW - 1200,
            }
        }
        start_time = _event(1500)

        await api.start_sleep(CHILD, start_time=start_time)

        assert len(store.writes) == 1
        kind, path, payload = store.writes[0]
        assert (kind, path) == ("update", f"sleep/{CHILD}")
        assert payload["timer.timerStartTime"] == pytest.approx(start_time.timestamp() * 1000)
        assert "timer.timerStartTime" in payload
        # The running session keeps its identity and active state; only its start moves.
        stored = store.documents[f"sleep/{CHILD}"]["timer"]
        assert stored["active"] is True
        assert stored["timerStartTime"] == pytest.approx(start_time.timestamp() * 1000)
        assert stored["uuid"] == "keepme"

    async def test_start_while_active_without_time_is_noop(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "timerStartTime": NOW * 1000, "uuid": "keepme"}
        }

        await api.start_sleep(CHILD)

        assert store.writes == []

    async def test_complete_with_start_and_end_overrides(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "timerStartTime": (NOW - 900) * 1000, "uuid": "keepme"}
        }
        start_time = _event(1800)
        end_time = _event(600)

        await api.complete_sleep(CHILD, start_time=start_time, end_time=end_time)

        interval = store.writes_under(f"sleep/{CHILD}/intervals")[0][2]
        assert interval["start"] == int(start_time.timestamp())
        assert interval["duration"] == 1200

    async def test_start_while_paused_rejects_start_after_paused_end(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": True,
                "timerStartTime": (NOW - 1800) * 1000,
                "timerEndTime": (NOW - 900) * 1000,
                "uuid": "keepme",
            }
        }

        with pytest.raises(ValueError, match="paused sleep end"):
            await api.start_sleep(CHILD, start_time=_event(600))

        assert store.writes == []

    async def test_complete_paused_timer_uses_explicit_end(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": True,
                "timerStartTime": (NOW - 1800) * 1000,
                "timerEndTime": (NOW - 900) * 1000,
                "uuid": "keepme",
            }
        }

        await api.complete_sleep(CHILD, end_time=_event(600))

        interval = store.writes_under(f"sleep/{CHILD}/intervals")[0][2]
        # The explicit end wins over the paused timer's stored end.
        assert interval["duration"] == 1200

    async def test_complete_rejects_end_before_start_without_writing(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"sleep/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "timerStartTime": (NOW - 300) * 1000, "uuid": "keepme"}
        }

        with pytest.raises(ValueError, match="end_time"):
            await api.complete_sleep(CHILD, end_time=_event(600))

        assert store.writes == []

    async def test_complete_once_and_keep_payload(self, api: HuckleberryAPI, store: _Store) -> None:
        await api.start_sleep(CHILD, start_time=_event(120))
        path = f"sleep/{CHILD}"
        original_uuid = store.documents[path]["timer"]["uuid"]
        original_details = store.documents[path]["timer"]["details"]
        await api.complete_sleep(CHILD)
        await api.complete_sleep(CHILD)

        [(_, interval_path, history)] = store.writes_under(f"{path}/intervals")
        assert len(interval_path.rsplit("/", 1)[1]) == 16
        root = store.documents[path]
        timer = root["timer"]
        summary = root["prefs"]["lastSleep"]
        assert timer["active"] is False
        assert history["start"] == summary["start"] == NOW - 120
        assert summary["duration"] == 120
        assert history["duration"] == 120
        assert timer["paused"] is False
        assert timer["timerStartTime"] is None
        assert timer["uuid"] == original_uuid
        assert history["details"] == original_details

    async def test_concurrent_completions_create_one_interval(
        self, api: HuckleberryAPI, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await api.start_sleep(CHILD, start_time=_event(120))
        other_client = copy.copy(api)
        barrier = asyncio.Barrier(2)
        commit = _Batch.commit

        async def commit_together(batch: _Batch, *, retry: object = False) -> None:
            await barrier.wait()
            await commit(batch, retry=retry)

        monkeypatch.setattr(_Batch, "commit", commit_together)
        async with asyncio.timeout(5):
            results = await asyncio.gather(
                api.complete_sleep(CHILD), other_client.complete_sleep(CHILD), return_exceptions=True
            )

        assert results.count(None) == 1
        assert sum(isinstance(result, FailedPrecondition) for result in results) == 1
        assert len(store.writes_under(f"sleep/{CHILD}/intervals")) == 1
        assert not store.documents[f"sleep/{CHILD}"]["timer"]["active"]

    async def test_completion_rejects_intervening_timer_edit(
        self, api: HuckleberryAPI, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await api.start_sleep(CHILD, start_time=_event(120))
        reference = store.collection("sleep").document(CHILD)
        commit = _Batch.commit

        async def commit_after_edit(batch: _Batch, *, retry: object = False) -> None:
            await reference.update({"timer.paused": True, "timer.timerEndTime": (NOW - 10) * 1000})
            await commit(batch, retry=retry)

        monkeypatch.setattr(_Batch, "commit", commit_after_edit)
        with pytest.raises(FailedPrecondition, match="document revision changed"):
            await api.complete_sleep(CHILD)

        assert not store.writes_under(f"sleep/{CHILD}/intervals")
        assert store.documents[f"sleep/{CHILD}"]["timer"]["active"]
        assert store.documents[f"sleep/{CHILD}"]["timer"]["paused"]

    async def test_rejected_completion_batch_leaves_timer_and_history_unchanged(
        self, api: HuckleberryAPI, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await api.start_sleep(CHILD, start_time=_event(120))
        before = copy.deepcopy(store.documents)

        async def reject(batch: _Batch, *, retry: object = False) -> None:
            assert retry is None
            assert len(batch.creates) == len(batch.updates) == 1
            raise PermissionDenied("commit rejected")

        monkeypatch.setattr(_Batch, "commit", reject)
        with pytest.raises(PermissionDenied, match="commit rejected"):
            await api.complete_sleep(CHILD)

        assert store.documents == before

    async def test_completion_with_lost_ack_does_not_replay(
        self, api: HuckleberryAPI, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await api.start_sleep(CHILD, start_time=_event(120))
        commit = _Batch.commit

        async def lose_ack(batch: _Batch, *, retry: object = False) -> None:
            await commit(batch, retry=retry)
            raise ServiceUnavailable("acknowledgement lost")

        monkeypatch.setattr(_Batch, "commit", lose_ack)
        with pytest.raises(ServiceUnavailable, match="acknowledgement lost"):
            await api.complete_sleep(CHILD)

        assert len(store.writes_under(f"sleep/{CHILD}/intervals")) == 1
        assert not store.documents[f"sleep/{CHILD}"]["timer"]["active"]
        # Read the now-inactive timer on a later call. No second commit is attempted.
        await api.complete_sleep(CHILD)
        assert len(store.writes_under(f"sleep/{CHILD}/intervals")) == 1

    async def test_unusable_sleep_timer_cleanup_rejects_intervening_edit(
        self, api: HuckleberryAPI, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = f"sleep/{CHILD}"
        store.documents[path] = {"timer": {"active": True, "paused": False, "uuid": "old"}}
        get = _Document.get

        async def get_before_replacement(reference: _Document, *args: Any, **kwargs: Any) -> _Snapshot:
            snapshot = await get(reference, *args, **kwargs)
            await reference.update({"timer.uuid": "replacement", "timer.timerStartTime": NOW * 1000})
            return snapshot

        monkeypatch.setattr(_Document, "get", get_before_replacement)
        with pytest.raises(FailedPrecondition, match="document revision changed"):
            await api.complete_sleep(CHILD)

        assert store.documents[path]["timer"]["uuid"] == "replacement"
        assert not store.writes_under(f"{path}/intervals")


class TestNursingExplicitTimes:
    async def test_start_with_time_sets_session_and_segment_start(self, api: HuckleberryAPI, store: _Store) -> None:
        start_time = _event(420)

        await api.start_nursing(CHILD, "left", start_time=start_time)

        timer = store.writes_to(f"feed/{CHILD}")[0][2]["timer"]
        assert timer["feedStartTime"] == pytest.approx(start_time.timestamp())
        assert timer["timerStartTime"] == pytest.approx(start_time.timestamp())

    async def test_start_while_active_shifts_start_and_segment(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"feed/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": False,
                "feedStartTime": NOW - 600,
                "timerStartTime": NOW - 120,
                "leftDuration": 360.0,
                "rightDuration": 0.0,
                "activeSide": "left",
                "uuid": "keepme",
            }
        }
        start_time = _event(900)

        await api.start_nursing(CHILD, start_time=start_time)

        payload = store.writes_to(f"feed/{CHILD}")[0][2]
        assert payload["timer.feedStartTime"] == pytest.approx(start_time.timestamp())
        # The whole timeline shifts by the same delta, so the segment keeps its width.
        assert payload["timer.timerStartTime"] == pytest.approx(start_time.timestamp() + 480)

    async def test_start_while_active_keeps_segment_start_when_shift_passes_now(
        self, api: HuckleberryAPI, store: _Store
    ) -> None:
        store.documents[f"feed/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": False,
                "feedStartTime": NOW - 600,
                "timerStartTime": NOW - 120,
                "leftDuration": 360.0,
                "rightDuration": 0.0,
                "activeSide": "left",
                "uuid": "keepme",
            }
        }
        start_time = _event(300)

        await api.start_nursing(CHILD, start_time=start_time)

        payload = store.writes_to(f"feed/{CHILD}")[0][2]
        assert payload["timer.feedStartTime"] == pytest.approx(start_time.timestamp())
        # The running segment cannot move past now, so it keeps its original start.
        assert payload["timer.timerStartTime"] == pytest.approx(NOW - 120)

    async def test_complete_reconciles_durations_with_corrected_start(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"feed/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": False,
                "feedStartTime": NOW - 600,
                "timerStartTime": NOW - 120,
                "leftDuration": 360.0,
                "rightDuration": 0.0,
                "activeSide": "left",
                "uuid": "keepme",
            }
        }

        await api.start_nursing(CHILD, start_time=_event(300))
        await api.complete_nursing(CHILD)

        interval = store.writes_under(f"feed/{CHILD}/intervals")[0][2]
        assert interval["start"] == pytest.approx(NOW - 300)
        # 480s would exceed the corrected 300s session, so the side is trimmed.
        assert interval["leftDuration"] == pytest.approx(300.0)
        assert interval["rightDuration"] == pytest.approx(0.0)

    async def test_start_while_paused_can_shift_session_start(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"feed/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": True,
                "feedStartTime": NOW - 600,
                "timerStartTime": NOW - 120,
                "leftDuration": 360.0,
                "rightDuration": 0.0,
                "lastSide": "left",
                "uuid": "keepme",
            }
        }
        start_time = _event(300)

        await api.start_nursing(CHILD, start_time=start_time)

        payload = store.writes_to(f"feed/{CHILD}")[0][2]
        assert payload["timer.feedStartTime"] == pytest.approx(start_time.timestamp())
        # A paused segment is not running, so a future retained start is harmless.
        assert payload["timer.timerStartTime"] == pytest.approx(start_time.timestamp() + 480)

    async def test_complete_with_end_time_uses_segment_end(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"feed/{CHILD}"] = {
            "timer": {
                "active": True,
                "paused": False,
                "feedStartTime": NOW - 900,
                "timerStartTime": NOW - 600,
                "leftDuration": 120.0,
                "rightDuration": 0.0,
                "activeSide": "left",
                "lastSide": "left",
                "uuid": "keepme",
            }
        }
        end_time = _event(300)

        await api.complete_nursing(CHILD, end_time=end_time)

        interval = store.writes_under(f"feed/{CHILD}/intervals")[0][2]
        assert interval["start"] == pytest.approx(NOW - 900)
        # 120s accumulated + 300s from the current segment.
        assert interval["leftDuration"] == pytest.approx(420.0)


class TestPumpExplicitTimes:
    async def test_start_with_time_uses_requested_start(self, api: HuckleberryAPI, store: _Store) -> None:
        start_time = _event(300)

        await api.start_pump(CHILD, start_time=start_time)

        timer = store.writes_to(f"pump/{CHILD}")[0][2]["timer"]
        assert timer["startTime"] == pytest.approx(start_time.timestamp() * 1000)

    async def test_start_while_active_moves_start(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"pump/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "startTime": (NOW - 900) * 1000, "uuid": "keepme"}
        }
        start_time = _event(1200)

        await api.start_pump(CHILD, start_time=start_time)

        assert len(store.writes) == 1
        kind, path, payload = store.writes[0]
        assert (kind, path) == ("update", f"pump/{CHILD}")
        assert payload["timer.startTime"] == pytest.approx(start_time.timestamp() * 1000)
        stored = store.documents[f"pump/{CHILD}"]["timer"]
        assert stored["active"] is True
        assert stored["startTime"] == pytest.approx(start_time.timestamp() * 1000)
        assert stored["uuid"] == "keepme"

    async def test_complete_with_start_and_end_overrides(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"pump/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "startTime": (NOW - 900) * 1000, "uuid": "keepme"}
        }
        start_time = _event(1200)
        end_time = _event(600)

        await api.complete_pump(CHILD, start_time=start_time, end_time=end_time, total_amount=100)

        interval = store.writes_under(f"pump/{CHILD}/intervals")[0][2]
        assert interval["start"] == pytest.approx(start_time.timestamp())
        assert interval["duration"] == pytest.approx(600)

    async def test_complete_rejects_end_before_start_without_writing(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"pump/{CHILD}"] = {
            "timer": {"active": True, "paused": False, "startTime": (NOW - 300) * 1000, "uuid": "keepme"}
        }

        with pytest.raises(ValueError, match="end_time"):
            await api.complete_pump(CHILD, end_time=_event(600), total_amount=100)

        assert store.writes == []


class TestActivityExplicitTimes:
    async def test_start_with_time_uses_requested_start(self, api: HuckleberryAPI, store: _Store) -> None:
        start_time = _event(300)

        await api.start_activity(CHILD, "bath", start_time=start_time)

        timer = store.writes_to(f"activities/{CHILD}")[0][2]["timer"]["bath"]
        assert timer["startTime"] == pytest.approx(start_time.timestamp() * 1000)

    async def test_start_while_active_moves_start(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"activities/{CHILD}"] = {
            "timer": {"bath": {"active": True, "paused": False, "startTime": (NOW - 900) * 1000, "uuid": "keepme"}}
        }
        start_time = _event(1200)

        await api.start_activity(CHILD, "bath", start_time=start_time)

        assert len(store.writes) == 1
        kind, path, payload = store.writes[0]
        assert (kind, path) == ("update", f"activities/{CHILD}")
        assert payload["timer.bath.startTime"] == pytest.approx(start_time.timestamp() * 1000)
        stored = store.documents[f"activities/{CHILD}"]["timer"]["bath"]
        assert stored["active"] is True
        assert stored["startTime"] == pytest.approx(start_time.timestamp() * 1000)
        assert stored["uuid"] == "keepme"

    async def test_complete_with_end_time_derives_duration(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"activities/{CHILD}"] = {
            "timer": {"bath": {"active": True, "paused": False, "startTime": (NOW - 900) * 1000, "uuid": "keepme"}}
        }
        end_time = _event(300)

        await api.complete_activity(CHILD, "bath", end_time=end_time)

        interval = store.writes_under(f"activities/{CHILD}/intervals")[0][2]
        assert interval["start"] == pytest.approx(NOW - 900)
        assert interval["duration"] == pytest.approx(600)

    async def test_complete_rejects_end_and_duration_together(self, api: HuckleberryAPI, store: _Store) -> None:
        store.documents[f"activities/{CHILD}"] = {
            "timer": {"bath": {"active": True, "paused": False, "startTime": (NOW - 900) * 1000, "uuid": "keepme"}}
        }

        with pytest.raises(ValueError, match="either end_time or duration"):
            await api.complete_activity(CHILD, "bath", end_time=_event(300), duration=120)

        assert store.writes == []
