"""Exact feed and diaper history references, deletion, and updates."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from google.api_core.exceptions import GoogleAPICallError
from google.cloud import firestore
from pydantic import TypeAdapter, ValidationError

from ._client import HuckleberryBase
from ._common import _LOGGER
from .firebase_types import FirebaseActivityIntervalData
from .firebase_types import FirebaseActivityMultiContainer
from .firebase_types import FirebaseDiaperData
from .firebase_types import FirebaseDiaperMultiContainer
from .firebase_types import FirebaseFeedIntervalData
from .firebase_types import FirebaseFeedMultiContainer
from .firebase_types import FirebaseHealthMultiContainer
from .firebase_types import FirebaseLastActivityData
from .firebase_types import FirebaseLastBottleData
from .firebase_types import FirebaseLastDiaperData
from .firebase_types import FirebaseLastGrowthData
from .firebase_types import FirebaseLastMedicationData
from .firebase_types import FirebaseLastNursingData
from .firebase_types import FirebaseLastPottyData
from .firebase_types import FirebaseLastPumpData
from .firebase_types import FirebaseLastSideData
from .firebase_types import FirebaseLastSleepData
from .firebase_types import FirebaseLastSolidData
from .firebase_types import FirebaseLastTemperatureData
from .firebase_types import FirebaseMedicationTypeLastTake
from .firebase_types import FirebasePumpIntervalData
from .firebase_types import FirebasePumpMultiContainer
from .firebase_types import FirebaseSleepIntervalData
from .firebase_types import FirebaseSleepMultiContainer
from .firebase_types import HealthDataEntry
from .firebase_types import to_firebase_dict


EventCollection = Literal["feed", "diaper", "health", "sleep", "pump", "activities"]

_DEFAULT_COLLECTIONS: tuple[EventCollection, ...] = ("feed", "diaper")
_FEED_ADAPTER = TypeAdapter(FirebaseFeedIntervalData)
_DIAPER_ADAPTER = TypeAdapter(FirebaseDiaperData)
_HEALTH_ADAPTER = TypeAdapter(HealthDataEntry)
_SLEEP_ADAPTER = TypeAdapter(FirebaseSleepIntervalData)
_PUMP_ADAPTER = TypeAdapter(FirebasePumpIntervalData)
_ACTIVITY_ADAPTER = TypeAdapter(FirebaseActivityIntervalData)


class EventReferenceError(ValueError):
    """Raised when an event reference is malformed or no longer exists."""


@dataclass(frozen=True, slots=True)
class EventReference:
    """Stable locator for one saved tracker event.

    A regular interval is addressed by ``document_id`` alone. A row stored in a
    ``multi: true`` container is addressed by ``document_id`` plus ``entry_key``.
    """

    collection: EventCollection
    child_uid: str
    document_id: str
    entry_key: str | None
    start: float
    data: dict[str, Any]


class EventsMixin(HuckleberryBase):
    """Read, update, and delete exact feed and diaper history events."""

    async def list_event_refs(
        self,
        child_uid: str,
        start_time: datetime,
        end_time: datetime,
        collection: EventCollection | None = None,
    ) -> list[EventReference]:
        """List tracker events with the identifiers needed to edit them."""
        collections: tuple[EventCollection, ...] = (collection,) if collection else _DEFAULT_COLLECTIONS
        events: list[EventReference] = []
        for collection_name in collections:
            events.extend(await self._list_collection_event_refs(child_uid, start_time, end_time, collection_name))
        return sorted(events, key=lambda event: event.start)

    async def get_event_ref(
        self,
        child_uid: str,
        collection: EventCollection,
        document_id: str,
        entry_key: str | None = None,
    ) -> EventReference:
        """Resolve one exact tracker event by its stored identifiers."""
        placeholder = EventReference(
            collection=collection,
            child_uid=child_uid,
            document_id=document_id,
            entry_key=entry_key,
            start=0.0,
            data={},
        )
        _, _, data = await self._load_event(placeholder)
        return EventReference(
            collection=collection,
            child_uid=child_uid,
            document_id=document_id,
            entry_key=entry_key,
            start=float(data["start"]),
            data=data,
        )

    async def delete_event(self, event: EventReference) -> dict[str, Any]:
        """Delete one exact tracker entry and repair its prefs."""
        doc_ref, container, data = await self._load_event(event)
        current_time = time.time()

        try:
            if event.entry_key is None:
                await doc_ref.delete()
            else:
                assert container is not None
                remaining = dict(container.get("data") or {})
                remaining.pop(event.entry_key, None)
                if remaining:
                    await doc_ref.update({"data": remaining, "lastUpdated": current_time})
                else:
                    await doc_ref.delete()
        except GoogleAPICallError as err:
            _LOGGER.error("Failed to delete %s event %s: %s", event.collection, event.document_id, err)
            raise

        await self._repair_prefs(event.child_uid, event.collection)
        _LOGGER.info(
            "Deleted %s event %s%s for child %s",
            event.collection,
            event.document_id,
            f":{event.entry_key}" if event.entry_key else "",
            event.child_uid,
        )
        return data

    async def update_event(
        self, event: EventReference, updates: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Patch one exact tracker entry and repair its prefs.

        ``updates`` is a Firebase-shaped field patch. Unknown fields already on the
        stored row are preserved; only the supplied keys are replaced.
        """
        doc_ref, container, data = await self._load_event(event)
        if "multi" in updates or "data" in updates:
            raise EventReferenceError("Cannot replace the multi-entry container through update_event")
        merged = {**data, **updates}
        merged["lastUpdated"] = time.time()
        self._validate_event(event.collection, data, merged, updates)

        try:
            if event.entry_key is None:
                await doc_ref.set(merged)
            else:
                assert container is not None
                entries = dict(container.get("data") or {})
                entries[event.entry_key] = merged
                await doc_ref.update({"data": entries, "lastUpdated": merged["lastUpdated"]})
        except GoogleAPICallError as err:
            _LOGGER.error("Failed to update %s event %s: %s", event.collection, event.document_id, err)
            raise

        await self._repair_prefs(event.child_uid, event.collection)
        _LOGGER.info(
            "Updated %s event %s%s for child %s",
            event.collection,
            event.document_id,
            f":{event.entry_key}" if event.entry_key else "",
            event.child_uid,
        )
        return data, merged

    async def _list_collection_event_refs(
        self,
        child_uid: str,
        start_time: datetime,
        end_time: datetime,
        collection: EventCollection,
    ) -> list[EventReference]:
        start_timestamp, end_timestamp = start_time.timestamp(), end_time.timestamp()
        client = await self._get_firestore_client()
        events_ref = (
            client.collection(collection).document(child_uid).collection(self._events_subcollection(collection))
        )
        events: list[EventReference] = []

        try:
            regular_docs = (
                events_ref.where(filter=firestore.FieldFilter("start", ">=", start_timestamp))
                .where(filter=firestore.FieldFilter("start", "<", end_timestamp))
                .order_by("start")
                .stream()
            )
            async for doc in regular_docs:
                data = doc.to_dict()
                if not data or data.get("multi"):
                    continue
                events.append(
                    EventReference(
                        collection=collection,
                        child_uid=child_uid,
                        document_id=doc.id,
                        entry_key=None,
                        start=float(data["start"]),
                        data=data,
                    )
                )

            multi_docs = events_ref.where(filter=firestore.FieldFilter("multi", "==", True)).stream()
            async for doc in multi_docs:
                data = doc.to_dict()
                if not data:
                    continue
                container = self._multi_container(collection, data)
                raw_entries = data.get("data") or {}
                for entry_key, entry in container.data.items():
                    entry_data = dict(raw_entries[entry_key])
                    entry_start = float(entry.start)
                    if not (start_timestamp <= entry_start < end_timestamp):
                        continue
                    events.append(
                        EventReference(
                            collection=collection,
                            child_uid=child_uid,
                            document_id=doc.id,
                            entry_key=entry_key,
                            start=entry_start,
                            data=entry_data,
                        )
                    )
        except (GoogleAPICallError, ValidationError, KeyError, TypeError, ValueError) as err:
            _LOGGER.error("Error listing %s event references: %s", collection, err)
            raise

        return events

    async def _load_event(
        self, event: EventReference
    ) -> tuple[firestore.AsyncDocumentReference, dict[str, Any] | None, dict[str, Any]]:
        if event.collection not in ("feed", "diaper", "health", "sleep", "pump", "activities"):
            raise EventReferenceError(f"Unsupported event collection: {event.collection}")
        if event.child_uid == "" or event.document_id == "":
            raise EventReferenceError("Event child UID and document ID are required")

        client = await self._get_firestore_client()
        doc_ref = (
            client.collection(event.collection)
            .document(event.child_uid)
            .collection(self._events_subcollection(event.collection))
            .document(event.document_id)
        )
        snapshot = await doc_ref.get()
        if not snapshot.exists:
            raise EventReferenceError(f"{event.collection} event {event.document_id} does not exist")

        container = snapshot.to_dict() or {}
        if event.entry_key is None:
            if container.get("multi"):
                raise EventReferenceError("Multi-entry documents require an entry_key")
            return doc_ref, None, container

        if not container.get("multi"):
            raise EventReferenceError("entry_key was supplied for a regular event document")
        multi = self._multi_container(event.collection, container)
        if event.entry_key not in multi.data:
            raise EventReferenceError(f"Entry {event.entry_key!r} no longer exists")
        raw_entries = container.get("data") or {}
        return doc_ref, container, dict(raw_entries[event.entry_key])

    def _events_subcollection(self, collection: EventCollection) -> str:
        return "data" if collection == "health" else "intervals"

    def _multi_container(
        self, collection: EventCollection, data: dict[str, Any]
    ) -> (
        FirebaseFeedMultiContainer
        | FirebaseDiaperMultiContainer
        | FirebaseHealthMultiContainer
        | FirebaseSleepMultiContainer
        | FirebasePumpMultiContainer
        | FirebaseActivityMultiContainer
    ):
        if collection == "feed":
            return FirebaseFeedMultiContainer.model_validate(data)
        if collection == "health":
            return FirebaseHealthMultiContainer.model_validate(data)
        if collection == "sleep":
            return FirebaseSleepMultiContainer.model_validate(data)
        if collection == "pump":
            return FirebasePumpMultiContainer.model_validate(data)
        if collection == "activities":
            return FirebaseActivityMultiContainer.model_validate(data)
        return FirebaseDiaperMultiContainer.model_validate(data)

    def _validate_event(
        self,
        collection: EventCollection,
        before: dict[str, Any],
        merged: dict[str, Any],
        updates: Mapping[str, Any],
    ) -> None:
        if collection == "feed":
            if merged.get("mode") != before.get("mode"):
                raise EventReferenceError("Feed event mode cannot be changed")
            model = _FEED_ADAPTER.validate_python(merged)
        elif collection == "health":
            if merged.get("mode") != before.get("mode"):
                raise EventReferenceError("Health event mode cannot be changed")
            model = _HEALTH_ADAPTER.validate_python(merged)
        elif collection == "sleep":
            model = _SLEEP_ADAPTER.validate_python(merged)
        elif collection == "pump":
            model = _PUMP_ADAPTER.validate_python(merged)
        elif collection == "activities":
            if merged.get("mode") != before.get("mode"):
                raise EventReferenceError("Activity mode cannot be changed")
            model = _ACTIVITY_ADAPTER.validate_python(merged)
        else:
            model = _DIAPER_ADAPTER.validate_python(merged)

        forbidden = {"_id", "id_", "multi", "data"} & set(updates)
        if forbidden:
            raise EventReferenceError(f"Fields are not editable: {sorted(forbidden)}")

        allowed: set[str] = set()
        for name, field in model.__class__.model_fields.items():
            allowed.add(name)
            if field.alias:
                allowed.add(field.alias)
        unknown = set(updates) - allowed
        if unknown:
            raise EventReferenceError(f"Unknown or mode-incompatible fields for {collection}: {sorted(unknown)}")

        non_negative = {
            "start",
            "duration",
            "amount",
            "bottleAmount",
            "leftDuration",
            "rightDuration",
            "leftAmount",
            "rightAmount",
            "weight",
            "height",
            "head",
        }
        for field in non_negative & set(updates):
            value = updates[field]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
                raise EventReferenceError(f"{field} must be non-negative")
        quantity = updates.get("quantity")
        if isinstance(quantity, dict):
            for field in ("pee", "poo"):
                value = quantity.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
                    raise EventReferenceError(f"quantity.{field} must be non-negative")

    async def _repair_prefs(self, child_uid: str, collection: EventCollection) -> None:
        if collection == "feed":
            await self._repair_feed_prefs(child_uid)
        elif collection == "health":
            await self._repair_health_prefs(child_uid)
        elif collection == "sleep":
            await self._repair_sleep_prefs(child_uid)
        elif collection == "pump":
            await self._repair_pump_prefs(child_uid)
        elif collection == "activities":
            await self._repair_activity_prefs(child_uid)
        else:
            await self._repair_diaper_prefs(child_uid)

    async def _all_raw_events(self, child_uid: str, collection: EventCollection) -> list[dict[str, Any]]:
        client = await self._get_firestore_client()
        events_ref = (
            client.collection(collection).document(child_uid).collection(self._events_subcollection(collection))
        )
        events: list[dict[str, Any]] = []
        async for doc in events_ref.stream():
            data = doc.to_dict()
            if not data:
                continue
            if data.get("multi"):
                container = self._multi_container(collection, data)
                raw_entries = data.get("data") or {}
                for entry_key in container.data:
                    events.append(dict(raw_entries[entry_key]))
                continue
            events.append(data)
        return events

    async def _repair_feed_prefs(self, child_uid: str) -> None:
        events = await self._all_raw_events(child_uid, "feed")
        bottles = [event for event in events if event.get("mode") == "bottle"]
        nursings = [event for event in events if event.get("mode") == "breast"]
        solids = [event for event in events if event.get("mode") == "solids"]
        latest_bottle = max(bottles, key=lambda event: float(event["start"]), default=None)
        latest_nursing = max(nursings, key=lambda event: float(event["start"]), default=None)
        latest_solid = max(solids, key=lambda event: float(event["start"]), default=None)

        prefs: dict[str, Any] = {}
        if latest_bottle is None:
            prefs["lastBottle"] = firestore.DELETE_FIELD
            prefs["bottleType"] = firestore.DELETE_FIELD
            prefs["bottleAmount"] = firestore.DELETE_FIELD
            prefs["bottleUnits"] = firestore.DELETE_FIELD
        else:
            last_bottle = FirebaseLastBottleData(
                mode="bottle",
                start=latest_bottle["start"],
                bottleType=latest_bottle.get("bottleType"),
                bottleAmount=latest_bottle.get("amount"),
                bottleUnits=latest_bottle.get("units"),
                offset=latest_bottle.get("offset"),
            )
            prefs["lastBottle"] = to_firebase_dict(last_bottle)
            prefs["bottleType"] = latest_bottle.get("bottleType", firestore.DELETE_FIELD)
            prefs["bottleAmount"] = latest_bottle.get("amount", firestore.DELETE_FIELD)
            prefs["bottleUnits"] = latest_bottle.get("units", firestore.DELETE_FIELD)

        if latest_nursing is None:
            prefs["lastNursing"] = firestore.DELETE_FIELD
            prefs["lastSide"] = firestore.DELETE_FIELD
        else:
            left_duration = latest_nursing.get("leftDuration")
            right_duration = latest_nursing.get("rightDuration")
            duration = latest_nursing.get("duration")
            if (
                duration is None
                and isinstance(left_duration, (int, float))
                and isinstance(right_duration, (int, float))
            ):
                duration = left_duration + right_duration
            last_nursing = FirebaseLastNursingData(
                mode="breast",
                start=latest_nursing["start"],
                duration=duration,
                leftDuration=left_duration,
                rightDuration=right_duration,
                offset=latest_nursing.get("offset"),
            )
            prefs["lastNursing"] = to_firebase_dict(last_nursing)
            last_side = latest_nursing.get("lastSide")
            if last_side in ("left", "right", "none"):
                prefs["lastSide"] = to_firebase_dict(
                    FirebaseLastSideData(start=latest_nursing["start"], lastSide=last_side)
                )
            else:
                prefs["lastSide"] = firestore.DELETE_FIELD

        if latest_solid is None:
            prefs["lastSolid"] = firestore.DELETE_FIELD
        else:
            prefs["lastSolid"] = to_firebase_dict(
                FirebaseLastSolidData(
                    mode="solids",
                    start=latest_solid["start"],
                    foods=latest_solid.get("foods"),
                    reactions=latest_solid.get("reactions"),
                    notes=latest_solid.get("notes"),
                    offset=latest_solid.get("offset"),
                )
            )

        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("feed").document(child_uid).set({"prefs": prefs}, merge=True)

    async def _repair_health_prefs(self, child_uid: str) -> None:
        start = datetime.fromtimestamp(0, tz=timezone.utc)
        end = datetime.now(timezone.utc) + timedelta(days=1)
        refs = await self._list_collection_event_refs(child_uid, start, end, "health")
        by_mode: dict[str, list[EventReference]] = {}
        for ref in refs:
            mode = ref.data.get("mode")
            if isinstance(mode, str):
                by_mode.setdefault(mode, []).append(ref)

        prefs: dict[str, Any] = {}
        growth = self._latest_ref(by_mode.get("growth", []))
        if growth is None:
            prefs["lastGrowthEntry"] = firestore.DELETE_FIELD
        else:
            d = growth.data
            prefs["lastGrowthEntry"] = to_firebase_dict(
                FirebaseLastGrowthData(
                    _id=growth.document_id,
                    type="health",
                    mode="growth",
                    start=d["start"],
                    lastUpdated=d.get("lastUpdated"),
                    offset=d.get("offset"),
                    weight=d.get("weight"),
                    weightUnits=d.get("weightUnits"),
                    height=d.get("height"),
                    heightUnits=d.get("heightUnits"),
                    head=d.get("head"),
                    headUnits=d.get("headUnits"),
                    multientry_key=growth.entry_key,
                )
            )

        medication = self._latest_ref(by_mode.get("medication", []))
        if medication is None:
            prefs["lastMedication"] = firestore.DELETE_FIELD
        else:
            d = medication.data
            prefs["lastMedication"] = to_firebase_dict(
                FirebaseLastMedicationData(
                    _id=medication.document_id,
                    type="health",
                    mode="medication",
                    start=d["start"],
                    lastUpdated=d.get("lastUpdated") or d["start"],
                    offset=d.get("offset"),
                    medication_id=d.get("medication_id", ""),
                    medication_name=d.get("medication_name", ""),
                    amount=d.get("amount", 0.0),
                    units=d.get("units"),
                    notes=d.get("notes") or "",
                    multientry_key=medication.entry_key,
                )
            )

        temperature = self._latest_ref(by_mode.get("temperature", []))
        if temperature is None:
            prefs["lastTemperature"] = firestore.DELETE_FIELD
        else:
            d = temperature.data
            prefs["lastTemperature"] = to_firebase_dict(
                FirebaseLastTemperatureData(
                    _id=temperature.document_id,
                    type="health",
                    mode="temperature",
                    start=d["start"],
                    lastUpdated=d.get("lastUpdated") or d["start"],
                    offset=d.get("offset"),
                    amount=d.get("amount", 0.0),
                    units=d.get("units", "C"),
                    multientry_key=temperature.entry_key,
                )
            )

        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("health").document(child_uid).set({"prefs": prefs}, merge=True)

        latest_by_medicine: dict[str, EventReference] = {}
        for ref in by_mode.get("medication", []):
            medicine_id = ref.data.get("medication_id")
            if not isinstance(medicine_id, str) or not medicine_id:
                continue
            current = latest_by_medicine.get(medicine_id)
            if current is None or ref.start > current.start:
                latest_by_medicine[medicine_id] = ref

        types_ref = client.collection("health").document(child_uid).collection("types")
        async for type_doc in types_ref.stream():
            latest_for_type = latest_by_medicine.get(type_doc.id)
            if latest_for_type is None:
                await type_doc.reference.update({"lastTake": firestore.DELETE_FIELD})
                continue
            data = latest_for_type.data
            await type_doc.reference.update(
                {
                    "lastTake": to_firebase_dict(
                        FirebaseMedicationTypeLastTake(
                            amount=data.get("amount"),
                            reminderType="at",
                            units=data.get("units"),
                        )
                    )
                }
            )

    def _latest_ref(self, refs: list[EventReference]) -> EventReference | None:
        return max(refs, key=lambda ref: ref.start, default=None)

    async def _repair_sleep_prefs(self, child_uid: str) -> None:
        events = await self._all_raw_events(child_uid, "sleep")
        latest = max(events, key=lambda event: float(event["start"]), default=None)
        prefs: dict[str, Any] = {}
        if latest is None:
            prefs["lastSleep"] = firestore.DELETE_FIELD
        else:
            prefs["lastSleep"] = to_firebase_dict(
                FirebaseLastSleepData(
                    start=latest["start"],
                    duration=latest.get("duration"),
                    offset=latest.get("offset"),
                )
            )
        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("sleep").document(child_uid).set({"prefs": prefs}, merge=True)

    async def _repair_pump_prefs(self, child_uid: str) -> None:
        events = await self._all_raw_events(child_uid, "pump")
        latest = max(events, key=lambda event: float(event["start"]), default=None)
        prefs: dict[str, Any] = {}
        if latest is None:
            prefs["lastPump"] = firestore.DELETE_FIELD
        else:
            prefs["lastPump"] = to_firebase_dict(
                FirebaseLastPumpData(
                    start=latest["start"],
                    duration=latest.get("duration"),
                    entryMode=latest.get("entryMode"),
                    leftAmount=latest.get("leftAmount"),
                    rightAmount=latest.get("rightAmount"),
                    units=latest.get("units"),
                    offset=latest.get("offset"),
                )
            )
        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("pump").document(child_uid).set({"prefs": prefs}, merge=True)

    async def _repair_activity_prefs(self, child_uid: str) -> None:
        events = await self._all_raw_events(child_uid, "activities")
        by_mode: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            mode = event.get("mode")
            if isinstance(mode, str):
                by_mode.setdefault(mode, []).append(event)
        pref_fields = {
            "bath": "lastBath",
            "brushTeeth": "lastBrushTeeth",
            "indoorPlay": "lastIndoorPlay",
            "outdoorPlay": "lastOutdoorPlay",
            "screenTime": "lastScreenTime",
            "skinToSkin": "lastSkinToSkin",
            "storyTime": "lastStoryTime",
            "tummyTime": "lastTummyTime",
        }
        prefs: dict[str, Any] = {}
        for mode, field_name in pref_fields.items():
            latest = max(by_mode.get(mode, []), key=lambda event: float(event["start"]), default=None)
            if latest is None:
                prefs[field_name] = firestore.DELETE_FIELD
            else:
                prefs[field_name] = to_firebase_dict(
                    FirebaseLastActivityData(
                        start=latest["start"],
                        offset=latest.get("offset"),
                        duration=latest.get("duration"),
                        end_offset=latest.get("end_offset"),
                    )
                )
        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("activities").document(child_uid).set({"prefs": prefs}, merge=True)

    async def _repair_diaper_prefs(self, child_uid: str) -> None:
        events = await self._all_raw_events(child_uid, "diaper")
        diapers = [event for event in events if not event.get("isPotty")]
        potties = [event for event in events if event.get("isPotty")]
        latest_diaper = max(diapers, key=lambda event: float(event["start"]), default=None)
        latest_potty = max(potties, key=lambda event: float(event["start"]), default=None)

        prefs: dict[str, Any] = {}
        if latest_diaper is None:
            prefs["lastDiaper"] = firestore.DELETE_FIELD
        else:
            prefs["lastDiaper"] = to_firebase_dict(
                FirebaseLastDiaperData(
                    start=latest_diaper["start"],
                    mode=latest_diaper.get("mode"),
                    offset=latest_diaper.get("offset"),
                )
            )

        if latest_potty is None:
            prefs["lastPotty"] = firestore.DELETE_FIELD
        else:
            prefs["lastPotty"] = to_firebase_dict(
                FirebaseLastPottyData(
                    start=latest_potty["start"],
                    mode=latest_potty.get("mode"),
                    offset=latest_potty.get("offset"),
                )
            )

        current_time = time.time()
        prefs["timestamp"] = {"seconds": current_time}
        prefs["local_timestamp"] = current_time
        client = await self._get_firestore_client()
        await client.collection("diaper").document(child_uid).set({"prefs": prefs}, merge=True)
