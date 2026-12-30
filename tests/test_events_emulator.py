"""Emulator-backed tests for exact feed and diaper history edits."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest
import pytest_asyncio
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from huckleberry_api import HuckleberryAPI

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def emulator_api(websession: aiohttp.ClientSession) -> AsyncIterator[HuckleberryAPI]:
    """API wired to the Firestore emulator without touching Firebase Auth."""
    if not os.getenv("FIRESTORE_EMULATOR_HOST"):
        pytest.skip("FIRESTORE_EMULATOR_HOST is not set")

    api = HuckleberryAPI(
        email="emulator@example.invalid", password="unused", timezone="Europe/London", websession=websession
    )
    api.id_token = "emulator-token"
    api.refresh_token = "emulator-refresh"
    api.user_uid = "emulator-user"
    api.token_expires_at = time.time() + 3600
    client = firestore.AsyncClient(project="simpleintervals", credentials=AnonymousCredentials())
    api._firestore_client = client
    api._firestore_client_loop = asyncio.get_running_loop()
    try:
        yield api
    finally:
        client.close()


def _child() -> str:
    return f"test-{uuid.uuid4().hex}"


async def _feed_doc(api: HuckleberryAPI, child_uid: str) -> dict[str, object]:
    client = await api._get_firestore_client()
    snapshot = await client.collection("feed").document(child_uid).get()
    return snapshot.to_dict() or {}


async def _diaper_doc(api: HuckleberryAPI, child_uid: str) -> dict[str, object]:
    client = await api._get_firestore_client()
    snapshot = await client.collection("diaper").document(child_uid).get()
    return snapshot.to_dict() or {}


async def test_delete_latest_bottle_repairs_prefs(emulator_api: HuckleberryAPI) -> None:
    """Deleting the newest bottle falls back to the previous bottle."""
    child_uid = _child()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(hours=2)
    second = now - timedelta(hours=1)

    await emulator_api.log_bottle(child_uid, start_time=first, amount=100, units="ml", bottle_type="Formula")
    await emulator_api.log_bottle(child_uid, start_time=second, amount=140, units="ml", bottle_type="Breast Milk")

    refs = await emulator_api.list_event_refs(child_uid, first - timedelta(minutes=1), now, "feed")
    bottle_refs = [ref for ref in refs if ref.data["mode"] == "bottle"]
    assert len(bottle_refs) == 2

    deleted = await emulator_api.delete_event(bottle_refs[-1])
    assert deleted["amount"] == 140
    prefs = (await _feed_doc(emulator_api, child_uid))["prefs"]
    assert prefs["lastBottle"]["start"] == first.timestamp()
    assert prefs["lastBottle"]["bottleAmount"] == 100
    assert prefs["bottleAmount"] == 100


async def test_update_bottle_preserves_unknown_fields_and_repairs_prefs(emulator_api: HuckleberryAPI) -> None:
    """A patch preserves existing app-only fields but rejects new unknown ones."""
    child_uid = _child()
    start = datetime.now(timezone.utc).replace(microsecond=0)
    await emulator_api.log_bottle(child_uid, start_time=start, amount=90, units="ml", bottle_type="Formula")

    refs = await emulator_api.list_event_refs(
        child_uid, start - timedelta(minutes=1), start + timedelta(minutes=1), "feed"
    )
    client = await emulator_api._get_firestore_client()
    stored_ref = client.collection("feed").document(child_uid).collection("intervals").document(refs[0].document_id)
    await stored_ref.update({"appOnlyField": "kept"})
    bottle_ref = await emulator_api.get_event_ref(child_uid, "feed", refs[0].document_id)

    before, after = await emulator_api.update_event(
        bottle_ref,
        {"amount": 120, "notes": "edited"},
    )

    assert before["amount"] == 90
    assert after["amount"] == 120
    stored_data = (await stored_ref.get()).to_dict()
    assert stored_data["amount"] == 120
    assert stored_data["notes"] == "edited"
    assert stored_data["appOnlyField"] == "kept"
    prefs = (await _feed_doc(emulator_api, child_uid))["prefs"]
    assert prefs["lastBottle"]["bottleAmount"] == 120


async def test_delete_nursing_clears_nursing_prefs_but_keeps_bottle(emulator_api: HuckleberryAPI) -> None:
    """Deleting nursing does not disturb a newer bottle summary."""
    child_uid = _child()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    nursing_start = now - timedelta(hours=2)
    bottle_start = now - timedelta(hours=1)

    await emulator_api.log_nursing(child_uid, start_time=nursing_start, end_time=nursing_start + timedelta(minutes=10))
    await emulator_api.log_bottle(child_uid, start_time=bottle_start, amount=80, units="ml")

    refs = await emulator_api.list_event_refs(child_uid, nursing_start - timedelta(minutes=1), now, "feed")
    nursing_ref = next(ref for ref in refs if ref.data["mode"] == "breast")
    await emulator_api.delete_event(nursing_ref)

    prefs = (await _feed_doc(emulator_api, child_uid))["prefs"]
    assert "lastNursing" not in prefs
    assert "lastSide" not in prefs
    assert prefs["lastBottle"]["start"] == bottle_start.timestamp()


async def test_delete_latest_diaper_repairs_prefs(emulator_api: HuckleberryAPI) -> None:
    """Deleting the newest diaper falls back to the previous diaper."""
    child_uid = _child()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(hours=2)
    second = now - timedelta(hours=1)

    await emulator_api.log_diaper(child_uid, start_time=first, mode="pee")
    await emulator_api.log_diaper(child_uid, start_time=second, mode="poo", color="brown")

    refs = await emulator_api.list_event_refs(child_uid, first - timedelta(minutes=1), now, "diaper")
    assert len(refs) == 2
    deleted = await emulator_api.delete_event(refs[-1])
    assert deleted["mode"] == "poo"

    prefs = (await _diaper_doc(emulator_api, child_uid))["prefs"]
    assert prefs["lastDiaper"]["start"] == first.timestamp()
    assert prefs["lastDiaper"]["mode"] == "pee"


async def test_update_rejects_unknown_or_incompatible_fields(emulator_api: HuckleberryAPI) -> None:
    """Unknown fields and fields from another mode never reach Firestore."""
    child_uid = _child()
    start = datetime.now(timezone.utc).replace(microsecond=0)
    await emulator_api.log_bottle(child_uid, start_time=start, amount=90, units="ml")
    refs = await emulator_api.list_event_refs(
        child_uid, start - timedelta(minutes=1), start + timedelta(minutes=1), "feed"
    )
    ref = refs[0]

    with pytest.raises(Exception):
        await emulator_api.update_event(ref, {"ammount": 120})
    with pytest.raises(Exception):
        await emulator_api.update_event(ref, {"leftDuration": 600})
    with pytest.raises(Exception):
        await emulator_api.update_event(ref, {"amount": -10})

    client = await emulator_api._get_firestore_client()
    stored = await client.collection("feed").document(child_uid).collection("intervals").document(ref.document_id).get()
    assert stored.to_dict()["amount"] == 90
    assert "ammount" not in stored.to_dict()


async def test_all_tracker_event_edit_repairs_prefs(emulator_api: HuckleberryAPI) -> None:
    """Every remaining tracker event can be updated/deleted with prefs fallback."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(hours=2)
    second = now - timedelta(hours=1)
    client = await emulator_api._get_firestore_client()
    cases = [
        (
            "sleep",
            "sleep",
            "intervals",
            "lastSleep",
            {"duration": 3600, "offset": 0},
            {"duration": 1800},
        ),
        (
            "pump",
            "pump",
            "intervals",
            "lastPump",
            {
                "entryMode": "leftright",
                "leftAmount": 100,
                "rightAmount": 110,
                "units": "ml",
                "offset": 0,
                "duration": 900,
            },
            {"leftAmount": 150},
        ),
        (
            "activity",
            "activities",
            "intervals",
            "lastBath",
            {"mode": "bath", "offset": 0, "duration": 600},
            {"notes": "edited"},
        ),
        (
            "growth",
            "health",
            "data",
            "lastGrowthEntry",
            {"mode": "growth", "offset": 0, "weight": 5.2, "weightUnits": "kg"},
            {"weight": 5.3},
        ),
        (
            "temperature",
            "health",
            "data",
            "lastTemperature",
            {"mode": "temperature", "offset": 0, "amount": 37.0, "units": "C"},
            {"amount": 37.2},
        ),
    ]

    for name, collection, subcollection, pref_key, base, update in cases:
        child_uid = _child()
        old = {"start": first.timestamp(), **base}
        new = {"start": second.timestamp(), **base}
        path = client.collection(collection).document(child_uid).collection(subcollection)
        await path.document("old").set(old)
        await path.document("new").set(new)

        refs = await emulator_api.list_event_refs(child_uid, first - timedelta(minutes=1), now, collection)
        assert len(refs) == 2, name
        old_ref = next(ref for ref in refs if ref.document_id == "old")
        new_ref = next(ref for ref in refs if ref.document_id == "new")

        await emulator_api.update_event(old_ref, update)
        stored = await path.document("old").get()
        for key, value in update.items():
            assert stored.to_dict()[key] == value, (name, key)

        await emulator_api.delete_event(new_ref)
        parent = await client.collection(collection).document(child_uid).get()
        prefs = parent.to_dict()["prefs"]
        assert prefs[pref_key]["start"] == first.timestamp(), name

        await emulator_api.delete_event(old_ref)
        parent = await client.collection(collection).document(child_uid).get()
        assert pref_key not in parent.to_dict()["prefs"], name


async def test_medication_delete_and_update(emulator_api: HuckleberryAPI) -> None:
    """Medication edits repair both lastMedication and the medicine type lastTake."""
    child_uid = _child()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(hours=2)
    second = now - timedelta(hours=1)
    client = await emulator_api._get_firestore_client()
    await client.collection("health").document(child_uid).set({"prefs": {}})

    medicine = await emulator_api.create_medicine_type(child_uid, "Vitamin D")
    await emulator_api.log_medicine(
        child_uid,
        start_time=first,
        medicine_type=medicine,
        amount=1.0,
        units="ml",
        notes="first",
    )
    await emulator_api.log_medicine(
        child_uid,
        start_time=second,
        medicine_type=medicine,
        amount=2.0,
        units="ml",
        notes="second",
    )

    refs = await emulator_api.list_event_refs(child_uid, first - timedelta(minutes=1), now, "health")
    assert len(refs) == 2
    assert all(ref.data["mode"] == "medication" for ref in refs)

    await emulator_api.delete_event(refs[-1])
    health_doc = await client.collection("health").document(child_uid).get()
    assert health_doc.to_dict()["prefs"]["lastMedication"]["start"] == first.timestamp()

    medicine_doc = await (
        client.collection("health").document(child_uid).collection("types").document(medicine.id_).get()
    )
    assert medicine_doc.to_dict()["lastTake"]["amount"] == 1.0

    await emulator_api.update_event(refs[0], {"amount": 1.5, "notes": "edited"})
    health_doc = await client.collection("health").document(child_uid).get()
    assert health_doc.to_dict()["prefs"]["lastMedication"]["amount"] == 1.5
    medicine_doc = await (
        client.collection("health").document(child_uid).collection("types").document(medicine.id_).get()
    )
    assert medicine_doc.to_dict()["lastTake"]["amount"] == 1.5

    await emulator_api.delete_event(refs[0])
    health_doc = await client.collection("health").document(child_uid).get()
    assert "lastMedication" not in health_doc.to_dict()["prefs"]
    medicine_doc = await (
        client.collection("health").document(child_uid).collection("types").document(medicine.id_).get()
    )
    assert "lastTake" not in medicine_doc.to_dict()


async def test_multi_entry_delete_and_update(emulator_api: HuckleberryAPI) -> None:
    """Multi-entry containers are addressable and remain structurally valid."""
    child_uid = _child()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(hours=2)
    second = now - timedelta(hours=1)
    client = await emulator_api._get_firestore_client()
    intervals_ref = client.collection("feed").document(child_uid).collection("intervals")
    await intervals_ref.document("multi-bottles").set(
        {
            "multi": True,
            "data": {
                "old": {
                    "mode": "bottle",
                    "start": first.timestamp(),
                    "bottleType": "Formula",
                    "amount": 60,
                    "units": "ml",
                    "offset": 0,
                },
                "new": {
                    "mode": "bottle",
                    "start": second.timestamp(),
                    "bottleType": "Breast Milk",
                    "amount": 70,
                    "units": "ml",
                    "offset": 0,
                },
            },
        }
    )

    refs = await emulator_api.list_event_refs(child_uid, first - timedelta(minutes=1), now, "feed")
    assert len(refs) == 2
    old_ref = next(ref for ref in refs if ref.entry_key == "old")
    new_ref = next(ref for ref in refs if ref.entry_key == "new")

    await emulator_api.delete_event(new_ref)
    prefs = (await _feed_doc(emulator_api, child_uid))["prefs"]
    assert prefs["lastBottle"]["start"] == first.timestamp()

    await emulator_api.update_event(old_ref, {"amount": 75, "notes": "multi edit"})
    stored = await intervals_ref.document("multi-bottles").get()
    stored_data = stored.to_dict()
    assert stored_data["data"]["old"]["amount"] == 75
    assert stored_data["data"]["old"]["notes"] == "multi edit"
    assert "new" not in stored_data["data"]
