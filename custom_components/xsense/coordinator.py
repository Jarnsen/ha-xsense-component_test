"""DataUpdateCoordinator for the XSense integration."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from time import perf_counter
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.logging import catch_log_exception

from .callback_timing import CallbackTiming, StateWriteProbe
from .const import (
    CAMERA_AI_HISTORY_SCAN_INTERVAL,
    CAMERA_AI_SERVICE_AVAILABLE,
    CAMERA_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    POLL_INTERVAL_MIN,
)
from .identity_store import MQTTDiscoveryValidation
from .local_transport import local_device_key, restore_local_devices
from .mqtt import DEFAULT_ENCODING, DEFAULT_SUBSCRIBE_QOS, XSenseMQTT
from .python_xsense import (
    AsyncXSense,
    House,
    camera_for_identifier,
    cameras_share_identity,
)
from .python_xsense.async_xsense import camera_addx_serial, is_camera_entity
from .python_xsense.base import (
    _child_state_identifiers,
    _child_state_items,
    _merge_top_level_child_state,
    _state_child_device,
)
from .python_xsense.event_parser import (
    camera_ai_history_event_key as _camera_ai_history_event_key,
)
from .python_xsense.event_parser import (
    camera_event_record_event_key as _camera_event_record_event_key,
)
from .python_xsense.event_parser import (
    camera_event_record_station_data as _camera_event_record_station_data,
)
from .python_xsense.event_parser import (
    camera_event_records as _camera_event_records,
)
from .python_xsense.event_parser import (
    is_presence_topic as _is_presence_topic,
)
from .python_xsense.event_parser import (
    is_self_test_topic as _is_self_test_topic,
)
from .python_xsense.event_parser import (
    mqtt_identifier_candidates as _mqtt_identifier_candidates,
)
from .python_xsense.event_parser import (
    mqtt_reported_data as _mqtt_reported_data,
)
from .python_xsense.event_parser import (
    mqtt_topic_kind as _mqtt_topic_kind,
)
from .python_xsense.event_parser import (
    normalize_self_test_report as _normalize_self_test_report,
)
from .python_xsense.event_parser import (
    self_test_report_payload as _self_test_report_payload,
)
from .python_xsense.exceptions import (
    APIFailure,
    AuthFailed,
    NotFoundError,
    SessionExpired,
)
from .python_xsense.mapping import bool_state
from .python_xsense.station import Station

_IGNORED_TOPIC_SUFFIXES = ("/update/accepted", "/update/documents", "/update/rejected")
_LOCAL_MQTT_SETTINGS_REPORT = "/shadow/name/2nd_haparamup/update"
_LOCAL_MQTT_LINK_REPORT = "/shadow/name/2nd_halinkup/update"
_LOCAL_MQTT_CONFIRM_TIMEOUT = 60
_MAINPAGE_ROUTING_FIELDS = frozenset({"stationSN", "stationSn", "devs"})
_STATION_NETWORK_FIELDS = frozenset({"wifiRSSI", "wifiRssi", "ssid", "ip", "wifi_sw"})
_SCOPED_STATION_FIELDS = _STATION_NETWORK_FIELDS | {"stationSN", "stationSn"}
_FLAT_AVAILABILITY_FIELDS = _SCOPED_STATION_FIELDS | {"online", "onLine", "safeMode", "devs"}
_FLAT_AVAILABILITY_CHILD_FIELDS = frozenset({"alarmStatus", "batInfo"})
_SBS50_MODE_ONLY_FIELDS = frozenset({
    "stationSN", "stationSn", "safeMode", "safeModeAim", "forceReason", "exitDelay",
})

KEYPAD_CODE_EVENT_TYPE = "xsense_keypad_code"
SELF_TEST_EVENT_TYPE = "xsense_self_test"
INTRUSION_EVENT_TYPE = "xsense_intrusion_triggered"
_INTRUSION_DEVICE_TYPES = {"SDS0A", "SMS0A"}

# Match the motion-history request horizon. Cutoffs follow each source's
# observed event time, not the polling clock (AI history has no time filter).
_HISTORY_DEDUP_WINDOW = timedelta(days=1)
_HISTORY_FUTURE_TOLERANCE = timedelta(minutes=5)


def _history_timestamp(value: Any) -> datetime | None:
    """Read the compact timestamps produced by the history adapters."""
    value = str(value or "")
    if len(value) != 14 or not value.isascii() or not value.isdigit():
        return None
    try:
        return datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


class _HistoryDedupWindow:
    """Expire timed keys only behind a permanent per-source replay barrier.

    This bounds the event-time span, not cardinality. Unknown timestamps stay
    in the original seen set: deleting those identities would allow replay.
    Source watermarks survive empty polls, discovery changes and reconnects.
    """

    def __init__(self, seen: set[str]) -> None:
        self.seen = seen
        self.watermarks: dict[tuple[str, ...], datetime] = {}
        self.times: dict[str, tuple[tuple[str, ...], datetime]] = {}

    def advance(self, rows: list[tuple[tuple[str, ...], Any]]) -> None:
        """Establish all batch cutoffs before accepting any row in the batch."""
        ceiling = datetime.now(UTC) + _HISTORY_FUTURE_TOLERANCE
        for source, value in rows:
            timestamp = _history_timestamp(value)
            if timestamp is None or timestamp > ceiling:
                continue
            previous = self.watermarks.get(source)
            if previous is None or timestamp > previous:
                self.watermarks[source] = timestamp
        for key, (source, timestamp) in list(self.times.items()):
            if timestamp < self.watermarks[source] - _HISTORY_DEDUP_WINDOW:
                self.seen.discard(key)
                del self.times[key]

    def expired(self, source: tuple[str, ...], value: Any) -> bool:
        """Reject old rows even after their exact keys have been forgotten."""
        timestamp = _history_timestamp(value)
        watermark = self.watermarks.get(source)
        return (
            timestamp is not None
            and watermark is not None
            and timestamp < watermark - _HISTORY_DEDUP_WINDOW
        )

    def remember(self, key: str, source: tuple[str, ...], value: Any) -> None:
        """Keep unknown/future times pinned rather than evicting unsafely."""
        pinned = key in self.seen and key not in self.times
        self.seen.add(key)
        timestamp = _history_timestamp(value)
        if (
            pinned
            or timestamp is None
            or source not in self.watermarks
            or timestamp > datetime.now(UTC) + _HISTORY_FUTURE_TOLERANCE
        ):
            self.times.pop(key, None)
        else:
            self.times[key] = (source, timestamp)


async def _async_init_and_login(xsense: AsyncXSense, email: str, password: str) -> None:
    """Initialize the X-Sense client and log in."""
    await xsense.init()
    await xsense.login(email, password)


class XSenseDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """A XSense Data Update Coordinator."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the XSense hub."""
        LOGGER.debug("XSenseDataUpdateCoordinator:__init__")
        self.entry = entry
        self._local_only_devices = restore_local_devices(getattr(entry, "options", {}))
        self.xsense: AsyncXSense = None
        self._initialized: bool = False
        self._camera_initialized: bool = False
        self.active_intrusion_sensors: dict[str, set[str]] = {}
        self._mqtt_mode_revisions: dict[str, int] = {}
        self._last_camera_update_attempt: datetime | None = None
        self._camera_station_cache: dict[str, Any] = {}
        self._camera_ai_history_seen: set[str] = set()
        self._camera_ai_history_initialized: set[str] = set()
        self._camera_event_history_seen: set[str] = set()
        self._camera_event_history_initialized = False
        self._camera_ai_history_window = _HistoryDedupWindow(self._camera_ai_history_seen)
        self._camera_event_history_window = _HistoryDedupWindow(
            self._camera_event_history_seen
        )
        self._camera_ai_history_current: dict[str, str] = {}
        self._camera_event_snapshots: dict[str, tuple[str, bytes]] = {}
        self._camera_event_snapshot_tasks: dict[
            str, tuple[str, asyncio.Task[bytes | None]]
        ] = {}
        self._camera_ai_service_houses: dict[str, set[str]] = {}
        self._camera_ai_history_unsub = None
        self._camera_ai_history_lock = asyncio.Lock()
        self._startup_refresh_complete = False
        self._deferred_refresh_unsub = None
        self._shutting_down = False
        self._operation_tasks: dict[asyncio.Task, int] = {}
        self._connect_lock = asyncio.Lock()
        self._mqtt_retirement_tasks: dict[int, asyncio.Task] = {}
        self._camera_event_delivery_locks: dict[str, asyncio.Lock] = {}
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            always_update=True,
        )
        self.mqtt_servers: dict[str, XSenseMQTT] = {}
        self._pending_local_mqtt_reports: dict[str, Callable[[dict], None]] = {}
        self._sbs0a_pending_settings: set[tuple[str, str]] = set()
        self._pending_paired_schedules: set[tuple[str, str, str]] = set()

    async def async_local_mqtt_configuration(
        self, station: Station,
    ) -> tuple[bool, tuple[str, int] | None] | None:
        """Return the saved enable flag and endpoint, never the broker login."""
        async with self._async_operation():
            if self.xsense is None:
                return None
            async with asyncio.timeout(10):
                response = await self.xsense.get_local_mqtt_settings(station)
            state = response.get("state") if isinstance(response, dict) else None
            reported = state.get("reported") if isinstance(state, dict) else None
            if not isinstance(reported, dict):
                return None
            enabled = reported.get("haEnable")
            if enabled == "0":
                return False, None
            if enabled != "1":
                return None
            host = reported.get("haIp")
            port = reported.get("haMqttPort")
            if (
                not isinstance(host, str)
                or not isinstance(port, str)
                or not port.isascii()
                or not port.isdecimal()
                or len(port) > 5
            ):
                return True, None
            try:
                address = IPv4Address(host)
                port_number = int(port)
            except ValueError:
                return True, None
            if not 1 <= port_number <= 65535:
                return True, None
            return True, (str(address), port_number)

    async def async_configure_local_mqtt(
        self, station: Station, *, enabled: bool, host: str, port: int,
        username: str, password: str,
    ) -> None:
        """Wait for the station's save report, not just the AWS write result."""
        async with self._async_operation():
            xsense = self.xsense
            mqtt = self.mqtt_server(station.house.mqtt_server)
            if xsense is None or mqtt is None or not mqtt.connected:
                raise HomeAssistantError("SBS50 settings require a connected X-Sense cloud session")

            topic = f"$aws/things/{station.shadow_name}{_LOCAL_MQTT_SETTINGS_REPORT}"
            pending = self._pending_local_mqtt_reports
            if topic in pending:
                raise HomeAssistantError("An SBS50 MQTT settings change is already pending")
            confirmed = asyncio.Event()
            submitted = None
            unsubscribe = None
            expected = {
                "haEnable": "1" if enabled else "0", "haIp": host,
                "haMqttPort": str(port), "haUserName": username, "haPassword": password,
            }

            def on_report(report: dict) -> None:
                if submitted is None or report.get("stationSN") != station.sn:
                    return
                timestamp = report.get("time")
                if (
                    isinstance(timestamp, str) and len(timestamp) == 14
                    and timestamp.isdecimal() and timestamp < submitted
                ):
                    return
                if any(str(report[key]) != value for key, value in expected.items() if key in report):
                    return
                if not expected.keys() <= report.keys() and not (
                    timestamp == submitted and expected.keys() & report.keys()
                ):
                    return
                confirmed.set()

            @callback
            def on_shadow(_message) -> None:
                """The cloud dispatcher delivers raw shadow updates by topic."""

            pending[topic] = on_report
            try:
                async with asyncio.timeout(_LOCAL_MQTT_CONFIRM_TIMEOUT):
                    unsubscribe = await mqtt.async_subscribe(
                        f"$aws/things/{station.shadow_name}/shadow/name/+/update",
                        on_shadow, DEFAULT_SUBSCRIBE_QOS, encoding=DEFAULT_ENCODING,
                    )
                    if not mqtt.connected:
                        raise HomeAssistantError("X-Sense cloud MQTT disconnected before saving settings")
                    submitted = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
                    result = await xsense.configure_local_mqtt(
                        station, enabled=enabled, host=host, port=port,
                        username=username, password=password, request_time=submitted,
                    )
                    if isinstance(result, dict) and result.get("code"):
                        raise HomeAssistantError("SBS50 rejected the broker configuration")
                    await confirmed.wait()
            except TimeoutError as err:
                raise HomeAssistantError("SBS50 did not confirm the broker settings") from err
            finally:
                pending.pop(topic, None)
                if unsubscribe is not None:
                    unsubscribe()

    async def async_set_paired_night_schedule(self, device, enabled, zone, schedule):
        """Wait for the same house, station, child, and request confirmation."""
        station = device.station
        house = station.house
        identity = (house.house_id, station.entity_id, device.entity_id)
        mqtt = self.mqtt_server(house.mqtt_server)
        if mqtt is None or not mqtt.connected:
            raise HomeAssistantError("Paired night schedules require X-Sense MQTT")
        if identity in self._pending_paired_schedules:
            raise HomeAssistantError("A night schedule change is already pending")
        self._pending_paired_schedules.add(identity)
        reports = asyncio.Queue(maxsize=16)
        submitted = False
        unsubscribe = None

        @callback
        def on_report(message):
            if not submitted or getattr(message, "retain", False):
                return
            try:
                payload = json.loads(message.payload)
                if not isinstance(payload, dict) or payload.get("eventType") != "nightMode":
                    return
                report = payload.get("eventData")
                if isinstance(report, str):
                    report = json.loads(report)
            except (TypeError, ValueError):
                return
            if (
                isinstance(report, dict)
                and str(report.get("stationId")) == station.entity_id
                and str(report.get("deviceId")) == device.entity_id
                and isinstance(report.get("requestId"), str)
            ):
                if reports.full():
                    reports.get_nowait()
                reports.put_nowait(report["requestId"])

        try:
            async with asyncio.timeout(60):
                unsubscribe = await mqtt.async_subscribe(
                    f"@xsense/events/house/{house.house_id}", on_report,
                    DEFAULT_SUBSCRIBE_QOS, encoding=DEFAULT_ENCODING,
                )
                submitted = True
                request_id = await self.xsense.request_paired_night_schedule(
                    device, enabled, zone, schedule
                )
                while await reports.get() != request_id:
                    pass
            device.set_data({"pairedNightMode": {**schedule, "isEnable": str(int(enabled))}})
            self.async_update_listeners()
        except TimeoutError as err:
            raise HomeAssistantError("Detector did not confirm the night schedule") from err
        finally:
            self._pending_paired_schedules.discard(identity)
            if unsubscribe is not None:
                unsubscribe()

    async def async_set_sbs0a_setting(self, station, key: str, value: int) -> None:
        """Require both config acceptance and the hub's own reported value."""
        allowed = {
            "voiceVol": range(101),
            "alarmVol": range(101),
            "alarmTone": range(1, 4),
            "ledBrt": (2, 4, 6, 8),
            "idleLedOff": (0, 1),
            "languageIndex": range(1, 5),
        }
        if station.type != "SBS0A" or not station.sn or value not in allowed.get(key, ()):
            raise HomeAssistantError("Invalid SBS0A setting")
        house = station.house
        identity = (house.house_id, station.sn)
        mqtt = self.mqtt_server(house.mqtt_server)
        if mqtt is None or not mqtt.connected:
            raise HomeAssistantError("SBS0A settings require a connected X-Sense MQTT session")
        if identity in self._sbs0a_pending_settings:
            raise HomeAssistantError("An SBS0A setting change is already pending")

        self._sbs0a_pending_settings.add(identity)
        reported_match = asyncio.Event()
        publishing = False
        wire_value = str(value)
        topic = f"$aws/things/{station.shadow_name}/shadow/name/2nd_info_{station.sn}/update"
        unsubscribe = None

        @callback
        def on_report(message) -> None:
            if not publishing or getattr(message, "retain", False):
                return
            try:
                payload = json.loads(message.payload)
            except (ValueError, TypeError):
                return
            state = payload.get("state") if isinstance(payload, dict) else None
            reported = state.get("reported") if isinstance(state, dict) else None
            if not isinstance(reported, dict) or reported.get("stationSN") != station.sn:
                return
            if str(reported.get(key)) == wire_value:
                reported_match.set()
            else:
                reported_match.clear()

        try:
            async with asyncio.timeout(60):
                unsubscribe = await mqtt.async_subscribe(
                    topic, on_report, DEFAULT_SUBSCRIBE_QOS, encoding=DEFAULT_ENCODING
                )
                publishing = True
                await self.xsense.do_thing(
                    station,
                    f"2nd_cfg_{station.sn}",
                    {"state": {"desired": {
                        "shadow": "infoBase", "stationSN": station.sn, key: wire_value,
                    }}},
                )
                while not reported_match.is_set():
                    await reported_match.wait()
            station.set_data({key: wire_value})
            self.async_update_listeners()
        except TimeoutError as err:
            raise HomeAssistantError("SBS0A did not confirm the setting change") from err
        finally:
            self._sbs0a_pending_settings.discard(identity)
            if unsubscribe is not None:
                unsubscribe()

    def mqtt_server(self, host: str):
        """Get mqtt server instance for specific host."""
        return self.mqtt_servers.get(host)

    def clear_camera_event_snapshot(self, camera: Any) -> None:
        """Discard the derived event frame for one camera."""
        if serial := camera_addx_serial(camera):
            self._camera_event_snapshots.pop(serial, None)

    def store_camera_event_snapshot(
        self, camera: Any, event_time: Any, image: bytes
    ) -> bool:
        """Store one derived event frame for the matching camera event."""
        serial = camera_addx_serial(camera)
        timestamp = str(event_time or "")
        current = camera
        if getattr(self, "xsense", None) is not None:
            current = camera_for_identifier(_camera_entities(self), serial) or camera
        if str(getattr(current, "data", {}).get("eventTime") or "") != timestamp:
            return False
        if serial and timestamp and image:
            self._camera_event_snapshots[serial] = (timestamp, image)
            return True
        return False

    def camera_event_snapshot(self, camera: Any) -> bytes | None:
        """Return the derived frame only while it matches the current event."""
        serial = camera_addx_serial(camera)
        if not serial:
            return None
        snapshot = self._camera_event_snapshots.get(serial)
        if snapshot is None:
            return None
        event_time, image = snapshot
        if event_time != str(getattr(camera, "data", {}).get("eventTime") or ""):
            return None
        return image

    async def async_camera_event_snapshot(self, camera: Any) -> bytes | None:
        """Return the current event frame, extracting it once when necessary."""
        if image := self.camera_event_snapshot(camera):
            return image

        serial = camera_addx_serial(camera)
        data = getattr(camera, "data", {})
        event_time = str(data.get("eventTime") or "") if isinstance(data, dict) else ""
        playback = data.get("playback") if isinstance(data, dict) else None
        if not serial or not event_time or not isinstance(playback, dict):
            return None

        tasks = self._camera_event_snapshot_tasks
        pending = tasks.get(serial)
        if pending is not None and pending[0] != event_time:
            if not pending[1].done():
                pending[1].cancel()
            tasks.pop(serial, None)
            pending = None

        if pending is None:
            from .recordings_media import async_extract_camera_event_snapshot

            task = self._async_create_entry_task(
                async_extract_camera_event_snapshot(self.hass, playback),
                f"X-Sense camera event snapshot {serial}",
            )
            pending = (event_time, task)
            tasks[serial] = pending

        try:
            image = await asyncio.shield(pending[1])
        except asyncio.CancelledError:
            if pending[1].cancelled():
                return None
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug(
                "X-Sense camera event snapshot task failed: %s",
                {"error_type": type(exc).__name__},
            )
            return None

        current_time = str(getattr(camera, "data", {}).get("eventTime") or "")
        if image and current_time == event_time:
            self.store_camera_event_snapshot(camera, event_time, image)
        return self.camera_event_snapshot(camera)

    def _async_create_entry_task(self, coro, name: str):
        """Create a task owned by this config entry when supported."""
        create_task = getattr(getattr(self, "entry", None), "async_create_task", None)
        if callable(create_task):
            return create_task(self.hass, coro, name)
        hass_create_task = getattr(self.hass, "create_task", None)
        if callable(hass_create_task):
            return hass_create_task(coro)
        return self.hass.async_create_task(coro)

    @asynccontextmanager
    async def _async_operation(self):
        """Keep client work owned until shutdown has cancelled and joined it."""
        if getattr(self, "_shutting_down", False):
            raise asyncio.CancelledError
        tasks = self.__dict__.setdefault("_operation_tasks", {})
        task = asyncio.current_task()
        tasks[task] = tasks.get(task, 0) + 1
        try:
            yield
        finally:
            if tasks[task] == 1:
                del tasks[task]
            else:
                tasks[task] -= 1

    async def _async_disconnect_mqtt(self) -> None:
        """Retire clients whose credential helper belongs to the old session."""
        tasks = self.__dict__.setdefault("_mqtt_retirement_tasks", {})
        for mqtt in self.mqtt_servers.values():
            if id(mqtt) not in tasks:
                tasks[id(mqtt)] = asyncio.create_task(
                    self._async_retire_mqtt_client(mqtt),
                    name="X-Sense MQTT retirement",
                )
        self.mqtt_servers.clear()
        retiring = dict(tasks)
        if not retiring:
            return
        # Cancelling a reconnect must not cancel or orphan socket retirement.
        # Shutdown joins these same tasks even after the active map is empty.
        results = await asyncio.shield(
            asyncio.gather(*retiring.values(), return_exceptions=True)
        )
        for key, result in zip(retiring, results, strict=True):
            tasks.pop(key, None)
            if isinstance(result, BaseException):
                LOGGER.warning("Could not disconnect XSense MQTT client: %s", result)

    async def _async_retire_mqtt_client(self, mqtt: XSenseMQTT) -> None:
        """Own both drain and disconnect before a retirement caller can be cancelled."""
        drain = getattr(mqtt, "async_drain_messages", None)
        if drain is not None:
            await drain(stop_receiving=True)
        mqtt.on_data = None
        await mqtt.async_disconnect(disconnect_paho_client=True)

    async def async_drain_mqtt_messages(self, *, stop_receiving: bool = False) -> None:
        """Wait for in-flight and queued delivery without blocking the event loop."""
        drained = set()
        while pending := [mqtt for mqtt in self.mqtt_servers.values() if id(mqtt) not in drained]:
            for mqtt in pending:
                drain = getattr(mqtt, "async_drain_messages", None)
                if drain is not None:
                    await drain(stop_receiving=stop_receiving)
                drained.add(id(mqtt))

    async def async_shutdown(self) -> None:
        """Join one shutdown operation without letting a cancelled caller abandon it."""
        shutdown = self.__dict__.get("_shutdown_task")
        requesters = self.__dict__.setdefault("_shutdown_requesters", set())
        if "_shutdown_requester_changed" not in self.__dict__:
            self._shutdown_requester_changed = asyncio.Event()
        if shutdown is None or not shutdown.done():
            requesters.add(asyncio.current_task())
            self._shutdown_requester_changed.set()
        if shutdown is None:
            shutdown = self._shutdown_task = asyncio.create_task(
                self._async_shutdown_running(), name="X-Sense coordinator shutdown"
            )
            shutdown.add_done_callback(lambda _task: requesters.clear())
        cancelled = False
        while not shutdown.done():
            try:
                await asyncio.shield(shutdown)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:  # noqa: BLE001 - Retrieve the shutdown result below.
                break
        if cancelled:
            if not shutdown.cancelled():
                shutdown.exception()
            raise asyncio.CancelledError
        shutdown.result()

    async def _async_shutdown_running(self) -> None:
        """Disconnect all MQTT clients owned by this coordinator."""
        if self._shutting_down:
            return
        await self.async_drain_mqtt_messages(stop_receiving=True)
        if self._shutting_down:
            return
        self._shutting_down = True
        if probe := getattr(self, "_mqtt_state_write_probe", None):
            probe.close()
            self._mqtt_state_write_probe = None
        await super().async_shutdown()

        requesters = self.__dict__.get("_shutdown_requesters", ())
        tasks = [
            task for task in self._operation_tasks
            if task is not asyncio.current_task() and task not in requesters
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            changed = self._shutdown_requester_changed
            # A cancelled operation may join shutdown from its finally block.
            # Stop joining that operation before it waits for this worker.
            while True:
                changed.clear()
                pending = {task for task in tasks if not task.done() and task not in requesters}
                if not pending:
                    break
                notification = asyncio.create_task(changed.wait())
                try:
                    await asyncio.wait((*pending, notification), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    notification.cancel()
                    await asyncio.gather(notification, return_exceptions=True)
            await asyncio.gather(*(task for task in tasks if task.done()), return_exceptions=True)

        if self._deferred_refresh_unsub is not None:
            self._deferred_refresh_unsub()
            self._deferred_refresh_unsub = None

        if self._camera_ai_history_unsub is not None:
            self._camera_ai_history_unsub()
            self._camera_ai_history_unsub = None

        snapshot_tasks = [task for _, task in self._camera_event_snapshot_tasks.values()]
        self._camera_event_snapshot_tasks.clear()
        for task in snapshot_tasks:
            if not task.done():
                task.cancel()
        if snapshot_tasks:
            await asyncio.gather(*snapshot_tasks, return_exceptions=True)

        await self._async_disconnect_mqtt()

        xsense = self.xsense
        self.xsense = None
        if xsense is not None:
            await xsense.close()

    def async_start_camera_ai_history_polling(self, *, immediate: bool = True) -> None:
        """Start the lightweight camera AI-history poller."""
        if getattr(self, "_shutting_down", False):
            return
        if self._camera_ai_history_unsub is not None:
            LOGGER.debug("X-Sense camera history polling already started")
            return

        self._camera_ai_history_unsub = async_track_time_interval(
            self.hass,
            self._async_poll_camera_ai_history,
            timedelta(seconds=CAMERA_AI_HISTORY_SCAN_INTERVAL),
        )
        LOGGER.debug(
            "X-Sense camera history polling started: interval_s=%s",
            CAMERA_AI_HISTORY_SCAN_INTERVAL,
        )
        if immediate:
            self._async_create_entry_task(
                self._async_poll_camera_ai_history(None),
                "X-Sense camera AI history poll",
            )

    def async_schedule_deferred_refresh(self) -> None:
        """Schedule live cloud/MQTT refresh work after HA startup."""
        if getattr(self, "_shutting_down", False):
            return
        if self._deferred_refresh_unsub is not None:
            return

        @callback
        def _schedule_refresh(_event_or_now) -> None:
            if getattr(self, "_shutting_down", False):
                return
            self._deferred_refresh_unsub = None
            self._deferred_refresh_unsub = async_call_later(
                self.hass, 30, _request_refresh
            )

        @callback
        def _request_refresh(_now) -> None:
            if getattr(self, "_shutting_down", False):
                return
            self._deferred_refresh_unsub = None
            self._async_create_entry_task(
                self.async_request_refresh(),
                "X-Sense deferred refresh",
            )

        if getattr(self.hass, "is_running", False):
            _schedule_refresh(None)
        else:
            self._deferred_refresh_unsub = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _schedule_refresh,
            )

    async def _async_poll_camera_ai_history(self, _now) -> None:
        """Poll camera AI history outside the heavy coordinator refresh."""
        async with self._async_operation():
            await self._async_poll_camera_ai_history_running()

    async def _async_poll_camera_ai_history_running(self) -> None:
        try:
            updated = await self._update_camera_ai_history()
        except (SessionExpired, AuthFailed):
            LOGGER.debug("X-Sense camera history poll requested auth refresh")
            await self.async_request_refresh()
            return
        except Exception as ex:  # noqa: BLE001
            LOGGER.warning("Could not poll X-Sense camera history: %s", ex)
            return
        LOGGER.debug("X-Sense camera history poll finished: updated=%s", updated)
        if updated:
            self.async_update_listeners()

    async def _connect(self) -> None:
        async with self._async_operation():
            lock = self.__dict__.setdefault("_connect_lock", asyncio.Lock())
            async with lock:
                await self._connect_running()

    async def _connect_running(self) -> None:
        email = self.entry.data[CONF_EMAIL]
        password = self.entry.data[CONF_PASSWORD]

        await self._async_disconnect_mqtt()
        old_client, self.xsense = self.xsense, None
        if old_client is not None:
            await old_client.close()

        xsense = AsyncXSense(
            async_get_clientsession(self.hass), language=self.hass.config.language
        )
        for device in getattr(self, "_local_only_devices", {}).values():
            xsense.cloud_excluded_children.setdefault(device.station.sn.casefold(), {})[
                device.sn.casefold()
            ] = device.entity_id

        try:
            await _async_init_and_login(xsense, email, password)
        except AuthFailed as ex:
            await xsense.close()
            raise ConfigEntryAuthFailed(f"Login failed: {ex!s}") from ex
        except APIFailure as ex:
            await xsense.close()
            raise UpdateFailed(f"XSense API Issue: {ex}") from ex
        except BaseException:
            await xsense.close()
            raise

        if getattr(self, "_shutting_down", False):
            await xsense.close()
            raise asyncio.CancelledError

        self.xsense = xsense
        self._initialized = False
        self._camera_initialized = False
        self._last_camera_update_attempt = None
        self._camera_station_cache = {}

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._async_operation():
            return await self._async_update_data_running()

    async def _async_update_data_running(self) -> dict[str, Any]:
        try:
            return await self._async_update_data_once()
        except (aiohttp.ClientError, TimeoutError, OSError) as ex:
            LOGGER.debug(
                "Transient X-Sense transport failure; retrying coordinator refresh once: %s",
                ex,
            )
            await asyncio.sleep(1)
            try:
                return await self._async_update_data_once()
            except (aiohttp.ClientError, TimeoutError, OSError) as retry_ex:
                raise UpdateFailed(
                    f"X-Sense cloud connection failed after one retry: {retry_ex}"
                ) from retry_ex

    async def _async_update_data_once(self) -> dict[str, Any]:
        """Refresh X-Sense data once.

        Home Assistant's shared aiohttp connector and Paho already perform
        address-family fallback. This additional retry prevents a single
        transient DNS or connect failure from making every entity unavailable.
        """
        if self.xsense is None:
            await self._connect()
        startup_refresh = not self._startup_refresh_complete
        devices = await self.get_devices(
            include_camera_history=not startup_refresh,
            include_camera_update=True,
            include_state_update=True,
        )
        self._startup_refresh_complete = True

        if startup_refresh:
            LOGGER.debug("X-Sense startup refresh skipped MQTT live update request")
            return devices

        if self.xsense and self.xsense.houses:
            for h in self.xsense.houses.values():
                mqtt = self.mqtt_server(h.mqtt_server)
                if not mqtt:
                    mqtt = self.setup_mqtt(h)
                    await mqtt.async_connect()
                elif not mqtt.connected:
                    mqtt.async_ensure_reconnect()

                await self.assure_subscriptions(h)

                if mqtt.connected:
                    await self.request_device_updates(mqtt, h)

        return devices

    async def get_all_devices(self, retry=False):
        """Retrieve all devices as a dict."""
        devices = {}
        try:
            await self.xsense.load_all()
            for h in self.xsense.houses.values():
                for s in h.stations.values():
                    await self.xsense.get_state(s)
                    devices.update(s.devices.items())
        except (SessionExpired, AuthFailed) as ex:
            if not retry:
                await self._connect()
                return await self.get_all_devices(retry=True)
            raise ConfigEntryAuthFailed(
                "Could not update, session no longer valid"
            ) from ex
        except APIFailure as ex:
            raise UpdateFailed(f"XSense API Issue: {ex}") from ex
        else:
            return devices

    def _get_station_by_id(self, identifier: str):
        if not self.xsense:
            return None
        for h in self.xsense.houses.values():
            if s := h.get_station_by_sn(identifier):
                if is_camera_entity(s):
                    return camera_for_identifier(_camera_entities(self), identifier)
                return s
        return None

    def _get_station_by_shadow_name(self, shadow_name: str):
        """Return the station matching an AWS IoT shadow thing name."""
        if not self.xsense:
            return None
        for h in self.xsense.houses.values():
            for s in h.stations.values():
                if s.shadow_name == shadow_name:
                    return s
        return None

    def _get_station_by_device_sn(self, device_sn: str | None):
        """Return the station containing the device serial number."""
        if not self.xsense or not device_sn:
            return None
        for h in self.xsense.houses.values():
            for s in h.stations.values():
                if s.sn == device_sn or s.get_device_by_sn(device_sn):
                    return s
        return None

    async def get_stations(self, retry=False):
        """Retrieve all stations."""
        stations = []
        try:
            await self.xsense.load_all()
            for h in self.xsense.houses.values():
                for s in h.stations.values():
                    await self.xsense.get_station_state(s)
                    await self.xsense.get_state(s)
                    stations.append(s)
        except (SessionExpired, AuthFailed) as ex:
            if not retry:
                await self._connect()
                return await self.get_stations(retry=True)
            raise ConfigEntryAuthFailed(
                "Could not update, session no longer valid"
            ) from ex
        except APIFailure as ex:
            raise UpdateFailed(f"XSense API Issue: {ex}") from ex
        else:
            return stations

    async def get_devices(
        self,
        retry=False,
        include_camera_history=True,
        include_camera_update=True,
        include_state_update=True,
    ):
        """Retrieve all devices from the xsense account.

        The expensive load_all() call is only needed on initial setup or after
        reconnect. Regular refreshes keep device state current without repeating
        the full discovery chain.
        """
        stations = {}
        devices = {}

        try:
            if not self._initialized:
                await self.xsense.load_all()
                self._initialized = True
                LOGGER.debug("Initial XSense discovery complete")

            camera_data_refreshed = False
            if include_camera_update:
                camera_data_refreshed = await self._update_cameras()
            else:
                LOGGER.debug("X-Sense camera metadata skipped during startup refresh")
            if camera_data_refreshed:
                self._cache_camera_stations()
            if include_camera_history:
                await self._update_camera_ai_history()
            else:
                LOGGER.debug("X-Sense camera history skipped during startup refresh")

            for h in self.xsense.houses.values():
                stations.update(h.stations.items())
                if include_state_update:
                    with suppress(NotFoundError):
                        await self.xsense.get_house_state(h)
                for s in h.stations.values():
                    if include_state_update and not is_camera_entity(s):
                        await self.xsense.get_station_state(s)
                        await self._async_refresh_station_state(s)
                    if include_state_update and s.type == "SBS50":
                        await self._update_safe_mode(s)
                        if s.online is False:
                            await self._async_reconcile_station_online(s)
                    devices.update(s.devices.items())
            if not include_state_update:
                LOGGER.debug("X-Sense device state polling skipped during startup refresh")

            self._merge_cached_camera_stations(stations)
            _deduplicate_camera_devices(stations, devices)
            LOGGER.debug(
                "X-Sense coordinator refresh summary: stations=%s devices=%s camera_initialized=%s camera_cache=%s mqtt_servers=%s mqtt_connected=%s",
                len(stations),
                len(devices),
                self._camera_initialized,
                len(self._camera_station_cache),
                len(self.mqtt_servers),
                sum(1 for mqtt in self.mqtt_servers.values() if mqtt.connected),
            )

        except (SessionExpired, AuthFailed) as ex:
            if not retry:
                self._initialized = False
                await self._connect()
                return await self.get_devices(
                    retry=True,
                    include_camera_history=include_camera_history,
                    include_camera_update=include_camera_update,
                    include_state_update=include_state_update,
                )
            raise ConfigEntryAuthFailed(
                "Could not update, session no longer valid"
            ) from ex
        except APIFailure as ex:
            raise UpdateFailed(f"XSense API Issue: {ex}") from ex
        else:
            if local_devices := getattr(self, "_local_only_devices", {}):
                from .entity import _serial_identity

                for device_id, local in local_devices.items():
                    if device_id in devices and _serial_identity(devices[device_id]) != _serial_identity(local):
                        # Keep both original IDs for registry identity and API calls.
                        device_id = f"local-mqtt:{local_device_key(local)}"
                    devices[device_id] = local
            return {
                "stations": stations,
                "devices": devices,
            }

    async def _update_cameras(self) -> bool:
        """Fetch camera metadata from the Android app IPC/ADDX APIs when present.

        Return True only when the camera API was actually refreshed. Normal
        coordinator refreshes may skip this expensive path, but cached ADDX
        camera stations still need to stay in coordinator data so Home Assistant
        does not mark their entities unavailable.
        """
        now = datetime.now(UTC)
        if (
            self._camera_initialized
            and self._last_camera_update_attempt is not None
            and now - self._last_camera_update_attempt
            < timedelta(seconds=CAMERA_SCAN_INTERVAL)
        ):
            return False

        self._last_camera_update_attempt = now
        try:
            await self.xsense.update_camera_data()
        except APIFailure as ex:
            if _is_addx_account_kicked_error(ex) and await self._retry_camera_update_after_kick():
                self._camera_initialized = True
                LOGGER.debug("X-Sense camera metadata refresh completed after session recovery")
                return True
            self._camera_initialized = False
            self._last_camera_update_attempt = None
            if _is_no_camera_ipc_registration_error(ex) and not (
                _camera_entities(self) or self._camera_station_cache
            ):
                LOGGER.debug("X-Sense camera metadata skipped: no IPC camera account")
                return False
            LOGGER.warning("Could not update X-Sense camera data: %s", ex)
            return False
        else:
            self._camera_initialized = True
            LOGGER.debug("X-Sense camera metadata refresh completed")
            return True

    async def _retry_camera_update_after_kick(self) -> bool:
        """Retry camera metadata once after the ADDX account session is kicked."""
        if self.xsense is None:
            return False
        if hasattr(self.xsense, "_addx_session"):
            self.xsense._addx_session = None
        try:
            await self.xsense.update_camera_data()
        except APIFailure as ex:
            LOGGER.warning("Could not recover X-Sense camera session after kick: %s", ex)
            return False
        return True

    async def _update_camera_ai_history(self) -> bool:
        """Poll APK AI-notification history for camera events missed by MQTT."""
        async with self._camera_ai_history_lock:
            return await self._update_camera_ai_history_locked()

    async def _update_camera_ai_history_locked(self) -> bool:
        """Poll APK AI-notification history while holding the history lock."""
        cameras = _camera_entities(self)
        if not self.xsense:
            LOGGER.debug("X-Sense camera history poll skipped: no client")
            return False
        if not cameras:
            LOGGER.debug("X-Sense camera history poll skipped: no cameras")
            return False

        updated = False
        try:
            services = await self.xsense.get_ai_service_list()
        except APIFailure as ex:
            LOGGER.debug("Could not update X-Sense camera AI history: %s", ex)
            services = []
            service_list_available = False
        else:
            service_list_available = True

        if service_list_available:
            self._camera_ai_service_houses = _camera_ai_service_house_map(services)

        server_ids = [
            str(service.get("serverId"))
            for service in services
            if isinstance(service, dict) and service.get("serverId")
        ]
        if service_list_available:
            _set_camera_ai_service_available(cameras, bool(server_ids))
        if not server_ids:
            LOGGER.debug(
                "X-Sense camera AI history poll skipped: no services %s",
                {
                    "service_count": len(services) if isinstance(services, list) else None,
                    "service_shapes": [
                        sorted(str(key) for key in service)
                        for service in services
                        if isinstance(service, dict)
                    ][:5],
                },
            )
        else:
            updated = await self._update_camera_ai_service_history(server_ids)

        return await self._update_camera_event_history(cameras) or updated

    async def _update_camera_ai_service_history(self, server_ids: list[str]) -> bool:
        """Poll APK AI service history for camera events."""
        initialized = self.__dict__.setdefault("_camera_ai_history_initialized", set())
        window = self.__dict__.setdefault(
            "_camera_ai_history_window", _HistoryDedupWindow(self._camera_ai_history_seen)
        )
        applied = 0
        baselined = 0
        skipped = 0
        for server_id in server_ids:
            first_poll = server_id not in initialized
            try:
                history = await self.xsense.get_ai_service_history(server_id)
            except APIFailure as ex:
                LOGGER.debug(
                    "Could not update X-Sense camera AI history service: %s",
                    ex,
                )
                continue

            alarm_items = history.get("alarmItems")
            if not isinstance(alarm_items, list):
                continue
            initialized.add(server_id)
            prepared = []
            for alarm_item in sorted(
                (item for item in alarm_items if isinstance(item, dict)),
                key=_camera_ai_history_sort_key,
            ):
                payload = dict(alarm_item)
                payload.setdefault("serverId", server_id)
                if create_time := alarm_item.get("createTime"):
                    payload.setdefault("eventTime", create_time)
                station_data = _mqtt_reported_data(payload)
                station = _camera_station_for_ai_server(self, server_id)
                if station is None and isinstance(station_data, dict):
                    station = _camera_station_for_event_data(self, station_data, payload)
                if (
                    station is None
                    or not isinstance(station_data, dict)
                    or not station_data
                ):
                    continue
                source = (server_id, camera_addx_serial(station) or station.entity_id)
                prepared.append((alarm_item, station_data, source))
            window.advance(
                [(source, data.get("eventTime")) for _, data, source in prepared]
            )
            for alarm_item, station_data, source in prepared:
                event_key = _camera_ai_history_event_key(server_id, alarm_item)
                timestamp = station_data.get("eventTime")
                if window.expired(source, timestamp):
                    skipped += 1
                    continue
                if first_poll:
                    window.remember(event_key, source, timestamp)
                    baselined += 1
                    continue
                if event_key in self._camera_ai_history_seen:
                    # Revisit only the current event so newly ready media can
                    # retry preparation without replaying older history rows.
                    if self._apply_camera_ai_history_item(server_id, alarm_item, seen=True):
                        applied += 1
                    skipped += 1
                    continue
                window.remember(event_key, source, timestamp)
                if self._apply_camera_ai_history_item(server_id, alarm_item):
                    applied += 1

        LOGGER.debug(
            "X-Sense camera AI history poll: services=%s seen=%s applied=%s baselined=%s skipped=%s",
            len(server_ids),
            len(self._camera_ai_history_seen),
            applied,
            baselined,
            skipped,
        )
        return applied > 0

    async def _update_camera_event_history(self, cameras: list[Any]) -> bool:
        """Poll the APK event-filtered camera library for motion records."""
        now = int(datetime.now(UTC).timestamp())
        try:
            history = await self.xsense.get_camera_event_record_history_for_cameras(
                cameras,
                now - 86400,
                now,
            )
        except APIFailure as ex:
            LOGGER.debug("Could not update X-Sense camera event history: %s", ex)
            return False

        first_poll = not self._camera_event_history_initialized
        self._camera_event_history_initialized = True
        window = self.__dict__.setdefault(
            "_camera_event_history_window",
            _HistoryDedupWindow(self._camera_event_history_seen),
        )
        applied = 0
        baselined = 0
        skipped = 0
        active_cameras: list[Any] = []
        baseline_changed = False
        records = sorted(
            _camera_event_records(history), key=_camera_event_record_sort_key
        )
        prepared = []
        for record in records:
            station_data = _camera_event_record_station_data(record)
            station = (
                _camera_station_for_event_data(self, station_data, record)
                if station_data
                else None
            )
            if station is None:
                continue
            source = (camera_addx_serial(station) or station.entity_id,)
            prepared.append((record, station_data, station, source))
        window.advance(
            [(source, data.get("eventTime")) for _, data, _, source in prepared]
        )
        for record, station_data, station, source in prepared:
            event_key = _camera_event_record_event_key(record)
            timestamp = station_data.get("eventTime")
            if window.expired(source, timestamp):
                skipped += 1
                continue
            already_seen = event_key in self._camera_event_history_seen
            window.remember(event_key, source, timestamp)
            if first_poll:
                baselined += 1
                if _camera_event_time_relation(station, station_data) < 0:
                    continue
                station_data["cameraMotionDetected"] = False
                station_data["cameraEventBaseline"] = True
                self.xsense.parse_get_state(station, station_data)
                baseline_changed = True
                continue
            time_relation = _camera_event_time_relation(station, station_data)
            if already_seen and time_relation != 0:
                skipped += 1
                continue
            if time_relation < 0:
                skipped += 1
                continue
            if time_relation == 0:
                changed = any(
                    station.data.get(key) != value
                    for key, value in station_data.items()
                    if key not in {"cameraMotionDetected", "cameraEventBaseline"}
                )
                # Preserve the pulse until the loop below observes and clears
                # it; enrichment must not hide that state transition.
                station_data["cameraMotionDetected"] = station.data.get("cameraMotionDetected") is True
                station_data["cameraEventBaseline"] = False
                if changed or not already_seen:
                    self.xsense.parse_get_state(station, station_data)
                self._async_publish_camera_event(station)
                applied += int(changed or not already_seen)
                continue
            station_data["cameraMotionDetected"] = True
            station_data["cameraEventBaseline"] = False
            self.xsense.parse_get_state(station, station_data)
            self._async_publish_camera_event(station)
            active_cameras.append(station)
            applied += 1

        state_changed = False
        for camera in cameras:
            detected = any(
                camera is active or cameras_share_identity(camera, active)
                for active in active_cameras
            )
            previous = (
                getattr(camera, "data", {}).get("cameraMotionDetected") is True
            )
            if previous == detected:
                continue
            camera.set_data({"cameraMotionDetected": detected})
            state_changed = True
        LOGGER.debug(
            "X-Sense camera event history poll: cameras=%s records=%s "
            "seen=%s applied=%s baselined=%s skipped=%s first_poll=%s",
            len(cameras),
            len(records),
            len(self._camera_event_history_seen),
            applied,
            baselined,
            skipped,
            first_poll,
        )
        return applied > 0 or state_changed or baseline_changed

    def _apply_camera_ai_history_item(
        self, server_id: str, alarm_item: dict[str, Any], *, seen: bool = False
    ) -> bool:
        """Apply one APK AI-history alarm item to the matching camera entity."""
        payload = dict(alarm_item)
        payload.setdefault("serverId", server_id)
        if create_time := alarm_item.get("createTime"):
            payload.setdefault("eventTime", create_time)
        station_data = _mqtt_reported_data(payload)
        if not isinstance(station_data, dict) or not station_data:
            return False

        event_time = station_data.get("eventTime")
        timestamp = _history_timestamp(event_time)
        ceiling = datetime.now(UTC) + _HISTORY_FUTURE_TOLERANCE
        # Keep bad history identities pinned, but never let their timestamps
        # reach camera state and block subsequent legitimate events.
        if event_time not in (None, "") and (
            timestamp is None or timestamp > ceiling
        ):
            return False

        station = _camera_station_for_ai_server(self, server_id)
        if station is None:
            station = _camera_station_for_event_data(self, station_data, payload)
        if station is None:
            LOGGER.debug(
                "No X-Sense camera found for AI history event: %s",
                {
                    "server_id_present": bool(server_id),
                    "payload_keys": sorted(str(key) for key in payload),
                    "station_data_keys": sorted(str(key) for key in station_data),
                },
            )
            return False

        current = self.__dict__.setdefault("_camera_ai_history_current", {})
        camera_id = camera_addx_serial(station) or station.entity_id
        event_key = _camera_ai_history_event_key(server_id, alarm_item)
        relation = _camera_event_time_relation(station, station_data)
        if timestamp is not None:
            current_time = _history_timestamp(station.data.get("eventTime"))
            if current_time is None or current_time > ceiling:
                relation = 1
            if relation < 0:
                return False
        if seen and (
            not station_data.get("eventTime")
            or relation != 0
            or current.get(camera_id) != event_key
        ):
            return False
        changed = any(station.data.get(key) != value for key, value in station_data.items())

        LOGGER.debug(
            "X-Sense camera AI history event routed: %s",
            {
                "station_type": station.type,
                "station_data_keys": sorted(str(key) for key in station_data),
                "has_ai_detection": "lastAiDetection" in station_data,
                "has_motion_event_time": "eventTime" in station_data,
            },
        )
        if changed or not seen:
            self.xsense.parse_get_state(station, station_data)
        current[camera_id] = event_key
        self._async_publish_camera_event(station)
        return changed or not seen

    def _async_publish_camera_event(self, station) -> None:
        """Deliver each history row before the next row replaces camera state."""
        if getattr(self, "_shutting_down", False) or not getattr(self, "_listeners", None):
            return
        self._camera_event_entity = station
        try:
            self.async_update_listeners()
        finally:
            self._camera_event_entity = None

    def _cache_camera_stations(self) -> None:
        """Remember ADDX camera stations between camera API refreshes."""
        refreshed_cache: dict[str, Any] = {}
        for house in self.xsense.houses.values():
            for station in house.stations.values():
                if not is_camera_entity(station):
                    continue
                previous = next(
                    (
                        cached
                        for cached in self._camera_station_cache.values()
                        if cached is station
                        or cameras_share_identity(cached, station)
                    ),
                    None,
                )
                if previous is not None:
                    _preserve_camera_event_image(previous, station)
                duplicate = next(
                    (
                        cached
                        for cached in refreshed_cache.values()
                        if cameras_share_identity(cached, station)
                    ),
                    None,
                )
                if duplicate is None:
                    refreshed_cache[station.entity_id] = station
                else:
                    _merge_camera_metadata(station, duplicate)
        self._camera_station_cache = refreshed_cache

    def _merge_cached_camera_stations(self, stations: dict[str, Any]) -> None:
        """Keep ADDX-only cameras present when the camera API refresh is skipped."""
        canonical_cameras: list[Any] = []
        for station_id, station in list(stations.items()):
            if not is_camera_entity(station):
                continue
            existing = next(
                (
                    camera
                    for camera in canonical_cameras
                    if cameras_share_identity(camera, station)
                ),
                None,
            )
            if existing is None:
                canonical_cameras.append(station)
                continue
            _merge_camera_metadata(station, existing)
            stations.pop(station_id, None)

        for cached_id, cached in self._camera_station_cache.items():
            existing = next(
                (
                    camera
                    for camera in canonical_cameras
                    if camera is cached or cameras_share_identity(camera, cached)
                ),
                None,
            )
            if existing is None:
                stations[cached_id] = cached
                canonical_cameras.append(cached)
                continue
            if existing is not cached:
                _merge_camera_metadata(cached, existing)

    async def _async_refresh_station_state(self, station) -> None:
        """Reconcile active alarms against the fresh SBS50 main-page shadow."""
        active = self.active_intrusion_sensors
        snapshot = active.get(station.sn) if station.type == "SBS50" else None
        reported = await self.xsense.get_state(station)
        # An alarm notice received while polling is newer than this snapshot.
        if not snapshot or active.get(station.sn) is not snapshot:
            return
        if isinstance(reported, dict):
            fields = reported.copy()
            children = _merge_top_level_child_state(
                station, fields, fields.pop("devs", {}) or {}
            )
        elif isinstance(reported, list):
            children = reported
        else:
            return
        cleared = set()
        for key, report in _child_state_items(children):
            if not isinstance(report, dict):
                continue
            status = report.get("status")
            alarm_status = report.get("alarmStatus")
            if isinstance(status, dict):
                alarm_status = status.get("a", status.get("alarmStatus", alarm_status))
            if alarm_status not in (0, "0"):
                continue
            if device := _state_child_device(station, key, report):
                cleared.add(device.sn)
        if cleared:
            if remaining := snapshot - cleared:
                active[station.sn] = remaining
            else:
                active.pop(station.sn, None)

    async def _async_reconcile_station_online(self, station) -> None:
        """Recover a missed connect from the APK's server status query."""
        presence = getattr(station, "_xsense_presence_revision", None)
        try:
            online = await self.xsense.get_station_online_status(station)
        except (APIFailure, aiohttp.ClientError, TimeoutError, OSError):
            LOGGER.debug("Could not reconcile X-Sense base-station online status")
            return
        if (
            online is True
            and station.online is False
            and getattr(station, "_xsense_presence_revision", None) is presence
        ):
            station._set_online(True)

    async def _update_safe_mode(self, station) -> None:
        """Fetch safeMode from the 2nd_safemode AWS IoT shadow as a fallback."""
        active = self.active_intrusion_sensors
        snapshot = active.get(station.sn)
        mode_revision = self._mqtt_mode_revisions.get(station.sn, 0)
        try:
            res = await self.xsense.get_thing(station, "2nd_safemode")
            if self._mqtt_mode_revisions.get(station.sn, 0) != mode_revision:
                return
            reported = res.get("state", {}).get("reported", {})
            safe_mode = reported.get("safeMode")

            if safe_mode is not None:
                _apply_safe_mode(station, safe_mode)
                if (
                    safe_mode == "Disarmed"
                    and snapshot is not None
                    and active.get(station.sn) is snapshot
                ):
                    active.pop(station.sn, None)
                LOGGER.debug(
                    "HTTP poll: station %s safeMode = %s", station.sn, safe_mode
                )
            else:
                LOGGER.warning(
                    "Station %s has no safeMode in 2nd_safemode shadow: %s",
                    station.sn,
                    res,
                )
        except Exception as ex:  # noqa: BLE001
            LOGGER.warning(
                "Could not fetch 2nd_safemode for station %s: %s",
                station.sn,
                ex,
            )

    def setup_mqtt(self, h: House) -> XSenseMQTT:
        """Create and configure MQTT object for specific house."""
        if getattr(self, "_shutting_down", False):
            raise asyncio.CancelledError
        if not self.mqtt_server(h.mqtt_server):
            mqtt = XSenseMQTT(self.hass, self.entry, h.mqtt)
            mqtt.async_get_signer = self.xsense.get_mqtt_signer
            mqtt.on_data = self.async_event_received
            mqtt.init_client()
            self.mqtt_servers[h.mqtt_server] = mqtt

        return self.mqtt_servers[h.mqtt_server]

    def async_event_received(self, topic: str, data_str: bytes) -> None:
        """Measure one delivery without changing its synchronous ordering."""
        probe = getattr(self, "_mqtt_state_write_probe", None)
        if LOGGER.isEnabledFor(logging.DEBUG) and not getattr(self, "_shutting_down", False):
            if probe is None or not probe.is_running():
                try:
                    probe = self._mqtt_state_write_probe = StateWriteProbe()
                except RuntimeError:
                    probe = None
        elif probe is not None:
            probe.close()
            self._mqtt_state_write_probe = probe = None
        timing = CallbackTiming(state_write_probe=probe)
        previous = getattr(self, "_mqtt_callback_timing", None)
        self._mqtt_callback_timing = timing
        started = perf_counter()
        try:
            self._async_process_mqtt_event(topic, data_str)
        finally:
            self._mqtt_callback_timing = previous
            duration = perf_counter() - started
            if timing.slowest_sensor_state_write is not None:
                self._record_mqtt_sensor_write_details(timing, duration, started + duration)
            slowest = getattr(self, "_mqtt_slowest_dispatch_work", None)
            keep_slowest = slowest is None or duration > slowest["total_seconds"]
            extrema = None
            keep_fast = keep_slow = False
            if timing.reported_child_count is not None:
                extrema = self.__dict__.setdefault("_mqtt_rssi_child_dispatch_work", {})
                fastest_child = extrema.get("fastest")
                slowest_child = extrema.get("slowest")
                keep_fast = fastest_child is None or duration < fastest_child["total_seconds"]
                keep_slow = slowest_child is None or duration > slowest_child["total_seconds"]
            log_sample = False
            if duration >= 0.1 and LOGGER.isEnabledFor(logging.DEBUG):
                now = perf_counter()
                if now >= getattr(self, "_mqtt_next_work_log", 0.0):
                    self._mqtt_next_work_log = now + 60.0
                    log_sample = True
            if keep_slowest or keep_fast or keep_slow or log_sample:
                sample = timing.snapshot(duration)
            if keep_slowest:
                self._mqtt_slowest_dispatch_work = sample
            if extrema is not None:
                if keep_fast:
                    extrema["fastest"] = sample
                if keep_slow:
                    extrema["slowest"] = sample
            if log_sample:
                LOGGER.debug("X-Sense slow MQTT dispatch work: %s", sample)

    def _record_mqtt_sensor_write_details(
        self, timing: CallbackTiming, dispatch_seconds: float, now: float
    ) -> None:
        slowest = timing.slowest_sensor_state_write
        if slowest is None:
            return
        traced = timing.slowest_traced_sensor_state_write
        for sample, attr in (
            (slowest, "_mqtt_slowest_sensor_state_write"),
            (traced, "_mqtt_slowest_traced_sensor_state_write"),
        ):
            if sample is None:
                continue
            sample["dispatch_seconds"] = round(dispatch_seconds, 6)
            previous = getattr(self, attr, None)
            if previous is None or sample["wall_seconds"] > previous["wall_seconds"]:
                setattr(self, attr, sample)

        if timing.state_write_probe is None or not LOGGER.isEnabledFor(logging.DEBUG):
            return
        previous_log = getattr(self, "_mqtt_logged_sensor_write", None)
        if (
            previous_log is None or now >= previous_log[0]
            or slowest["wall_seconds"] >= 1.5 * previous_log[1]
            or (traced is not None and not previous_log[2])
        ):
            self._mqtt_logged_sensor_write = (now + 60., slowest["wall_seconds"], traced is not None)
            LOGGER.debug("X-Sense slow MQTT sensor state write: %s", slowest)
            if traced is not None and traced is not slowest:
                LOGGER.debug("X-Sense slow MQTT sensor state write with stack: %s", traced)

    def _async_process_mqtt_event(self, topic: str, data_str: bytes) -> None:
        """Handle incoming data from MQTT.

        AWS IoT shadow updates are delivered on update plus accepted/documents
        topics. Only the update topic should mutate local state.
        """
        if getattr(self, "_shutting_down", False):
            return
        if any(topic.endswith(suffix) for suffix in _IGNORED_TOPIC_SUFFIXES):
            LOGGER.debug("Ignoring duplicate MQTT shadow topic: %s", topic)
            return

        if topic.startswith("$aws/things/") and topic.endswith(
            (_LOCAL_MQTT_SETTINGS_REPORT, _LOCAL_MQTT_LINK_REPORT)
        ):
            # These reports are not telemetry and may contain broker credentials.
            handle = getattr(self, "_pending_local_mqtt_reports", {}).get(topic)
            if handle is not None:
                try:
                    payload = json.loads(data_str)
                except ValueError:
                    return
                state = payload.get("state") if isinstance(payload, dict) else None
                reported = state.get("reported") if isinstance(state, dict) else None
                if isinstance(reported, dict):
                    handle(reported)
            return

        try:
            data = json.loads(data_str.decode("utf8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as ex:
            LOGGER.warning("Could not parse MQTT message: %s", ex)
            return

        if not isinstance(data, dict):
            return
        state = data.get("state")
        station_data = _mqtt_reported_data(data)
        if (
            not station_data
            and topic.startswith("$aws/things/")
            and "/shadow/name/" in topic
            and topic.endswith("/update")
            and isinstance(state, dict)
        ):
            # Command echoes and empty shadow reports contain no state to apply.
            return
        if (
            topic.startswith("$aws/things/")
            and topic.endswith("/shadow/name/2nd_mainpage/update")
            and isinstance(state, dict)
            and isinstance(state.get("reported"), dict)
            and isinstance(station_data, dict)
            and station_data.keys() <= _MAINPAGE_ROUTING_FIELDS
            and not station_data.get("devs")
        ):
            return
        if (
            isinstance(station_data, dict)
            and len(station_data) == 3
            and "devs" in station_data
            and ("stationSN" in station_data or "stationSn" in station_data)
            and ("wifiRSSI" in station_data or "wifiRssi" in station_data)
            and isinstance(children := station_data["devs"], (dict, list))
            and (timing := getattr(self, "_mqtt_callback_timing", None)) is not None
        ):
            timing.reported_child_count = len(children)
        intrusion_notice = (
            topic.startswith("@xsense/events/safealarm/")
            and isinstance(data.get("eventData"), (dict, str))
            and "state" not in data
            and isinstance(station_data, dict)
        )
        if intrusion_notice:
            self._async_handle_intrusion_notice(topic, data, station_data)

        station_sn = None
        device_sn = None
        if isinstance(station_data, dict):
            station_sn = _mqtt_target_station_sn(station_data)
            device_sn = _mqtt_target_device_sn(station_data)

        topic_kind = _mqtt_topic_kind(topic)
        station = None
        if topic_kind == "ai_plan":
            server_id = data.get("serverId")
            if server_id in (None, "") and isinstance(station_data, dict):
                server_id = station_data.get("serverId")
            station = _camera_station_for_ai_server(self, server_id)
            if station is None:
                station = _camera_station_for_identifiers(
                    self,
                    [device_sn, *_mqtt_identifier_candidates(station_data, data)],
                )
        if station is None:
            station = self._get_station_by_id(station_sn)
        if station is None:
            station = _station_for_device_identifier(self, device_sn)
        identifier_candidates = []
        debug_routing = LOGGER.isEnabledFor(logging.DEBUG)
        if station is None or debug_routing:
            identifier_candidates = _mqtt_identifier_candidates(
                station_data if isinstance(station_data, dict) else None, data
            )
        if station is None:
            for identifier in identifier_candidates:
                station = self._get_station_by_id(identifier)
                if station is None:
                    station = _station_for_device_identifier(self, identifier)
                if station is None:
                    station = _camera_station_for_identifiers(self, [identifier])
                if station is not None:
                    break

        if station is None and _is_presence_topic(topic):
            station = self._get_station_by_shadow_name(data.get("clientId"))

        if station is None and isinstance(topic, str):
            parts = topic.split("/")
            if len(parts) > 2:
                station = self._get_station_by_shadow_name(parts[2])

        if station is None:
            if debug_routing:
                LOGGER.debug(
                    "No X-Sense station found for MQTT event: %s",
                    _mqtt_event_debug_context(topic, data, station_data, identifier_candidates),
                )
            return

        if getattr(station, "cloud_excluded_children", None) and not intrusion_notice:
            if isinstance(station_data, dict) and any(
                station.cloud_excludes_child(identifier)
                for identifier in (device_sn, station_data.get("deviceId"))
            ):
                return
            shadow = topic.partition("/shadow/name/")[2].removesuffix("/update")
            for prefix in ("2nd_info_", "2nd_cfg_"):
                if shadow.startswith(prefix) and station.cloud_excludes_child(shadow[len(prefix):]):
                    return

        if debug_routing:
            LOGGER.debug(
                "X-Sense MQTT event routed: %s",
                _mqtt_event_debug_context(topic, data, station_data, identifier_candidates),
            )

        if _is_presence_topic(topic):
            event_type = data.get("eventType")
            if event_type in ("connected", "disconnected"):
                # The APK discards older presence notifications per client.
                client_id = data.get("clientId")
                timestamp = data.get("timestamp")
                if isinstance(client_id, str) and client_id and type(timestamp) is int:
                    timestamps = self.__dict__.setdefault("_mqtt_presence_timestamps", {})
                    if timestamp < timestamps.get(client_id, timestamp):
                        return
                    timestamps[client_id] = timestamp
                station._xsense_presence_revision = object()
                online = event_type == "connected"
                is_sbs50 = getattr(station, "type", None) == "SBS50"
                unchanged = (
                    is_sbs50
                    and station.online is online
                    and getattr(station, "_online_from_explicit_flag", False)
                )
                station._set_online(online)
                # A new presence revision still invalidates an older in-flight poll.
                if not unchanged:
                    self._async_notify_mqtt_station(station)
            return

        if isinstance(station_data, list):
            child_write_scope = _mqtt_child_write_scope(station, station_data)
            self.xsense.parse_get_state(station, station_data)
            previous_scope = getattr(self, "_mqtt_child_write_scope", None)
            self._mqtt_child_write_scope = child_write_scope
            try:
                self._async_notify_mqtt_station(station)
            finally:
                self._mqtt_child_write_scope = previous_scope
            return

        mode_result = None
        if topic.endswith("/shadow/name/2nd_modeconfirm/update"):
            mode_result = "confirmation"
        elif topic.endswith("/shadow/name/2nd_safemode/update") and station_data.get("safeMode"):
            mode_result = "mode"
        if mode_result is not None:
            self._alarm_mode_station = station
            station._xsense_mode_result = {**station_data, "kind": mode_result}
            try:
                self.xsense.parse_get_state(station, station_data, mode_result=mode_result)
                if mode_result == "mode" and station.type == "SBS50":
                    revisions = self._mqtt_mode_revisions
                    revisions[station.sn] = revisions.get(station.sn, 0) + 1
                    if station_data.get("safeMode") == "Disarmed":
                        self.active_intrusion_sensors.pop(station.sn, None)
                # The parser can also interpret top-level objects as keyed child data.
                self._async_notify_mqtt_station(
                    station,
                    station_only=(
                        station_data.keys() <= _SBS50_MODE_ONLY_FIELDS
                        and not any(isinstance(value, dict) for value in station_data.values())
                    ),
                )
            finally:
                del station._xsense_mode_result
                self._alarm_mode_station = None
            return

        is_safemode_topic = "/shadow/name/2nd_safemode/update" in topic
        if is_safemode_topic and "safeMode" in station_data:
            safe_mode = station_data["safeMode"]
            _apply_safe_mode(station, safe_mode)
            LOGGER.debug(
                "MQTT: station %s safeMode -> %s (topic: %s)",
                station.sn,
                safe_mode,
                topic,
            )

        if _is_self_test_topic(topic):
            _normalize_self_test_report(station_data)
            self_test_report = _self_test_report_payload(station_data)
            _fire_self_test_event(
                getattr(self, "hass", None),
                topic=topic,
                station=station,
                report=self_test_report,
            )
            if debug_routing:
                self_test_device_sn = _mqtt_target_device_sn(self_test_report)
                LOGGER.debug(
                    "X-Sense self-test report normalized: %s",
                    _mqtt_event_debug_context(
                        topic, data, station_data, identifier_candidates
                    )
                    | {
                        "has_last_self_test": self_test_report.get("lastSelfTest")
                        not in (None, ""),
                        "has_last_self_test_time": self_test_report.get("lastSelfTestTime")
                        not in (None, ""),
                        "target_is_station": self_test_device_sn in (None, "", station.sn),
                        "target_device_present": self_test_device_sn not in (None, ""),
                    },
                )

        if _is_keypad_notice_topic(topic):
            _fire_keypad_code_events(self.hass, station_data)

        target_device_sn = _mqtt_target_device_sn(station_data)
        target_device = None
        refresh_parent_availability = False
        skip_published_availability = None
        availability_observations = None
        if target_device_sn and target_device_sn != station.sn:
            get_device_by_sn = getattr(station, "get_device_by_sn", None)
            if callable(get_device_by_sn):
                target_device = get_device_by_sn(target_device_sn)
        if (
            target_device_sn
            and target_device_sn != station.sn
            and target_device
        ):
            # This parser branch applies every field to this child, not the
            # station. Use that same target for discovery and state writes.
            station_data.pop("devs", None)
            child_write_scope = _mqtt_child_write_scope(
                station, {"devs": {target_device_sn: station_data}}
            )
            self.xsense.parse_get_state(
                station,
                {
                    "devs": {
                        target_device_sn: station_data,
                    },
                },
            )
        else:
            stations = (getattr(self, "data", None) or {}).get("stations", {})
            published = stations.get(getattr(station, "entity_id", None)) is station
            if published and getattr(station, "type", None) == "SBS50":
                reported_online = bool_state(station_data.get("online", station_data.get("onLine")))
                refresh_parent_availability = reported_online is not None
                explicit = getattr(station, "_online_from_explicit_flag", False)
                if reported_online is True and station.online is True and explicit:
                    skip_published_availability = True
                elif refresh_parent_availability and (
                    (reported_online is False) != (station.online is False and explicit)
                ):
                    # Keep writes for controls that recover, even if HA still
                    # shows an available state from before the disconnect.
                    skip_published_availability = False
            child_write_scope = _mqtt_child_write_scope(
                station, station_data, published=published,
                allow_parent_availability=refresh_parent_availability,
            )
            children = station_data.pop("devs", {}) or {}
            if isinstance(children, (dict, list)):
                station_data["devs"] = children
            if (
                refresh_parent_availability and child_write_scope is not None
                and station_data.keys() <= _FLAT_AVAILABILITY_FIELDS
                and isinstance(children, dict)
                and all(
                    isinstance(row, dict) and row.keys() <= _FLAT_AVAILABILITY_CHILD_FIELDS
                    for row in children.values()
                )
            ):
                availability_observations = (child_write_scope, station_data.keys())
            self.xsense.parse_get_state(station, station_data)

        previous_scope = getattr(self, "_mqtt_child_write_scope", None)
        previous_rssi_station = getattr(self, "_mqtt_rssi_write_station", None)
        previous_availability_scope = getattr(self, "_mqtt_parent_availability_scope", None)
        previous_availability_dedup = getattr(self, "_mqtt_parent_availability_dedup", None)
        previous_availability_observations = getattr(self, "_mqtt_availability_observations", None)
        self._mqtt_child_write_scope = child_write_scope
        self._mqtt_parent_availability_scope = child_write_scope if refresh_parent_availability else None
        self._mqtt_availability_observations = availability_observations
        self._mqtt_parent_availability_dedup = (
            (child_write_scope, skip_published_availability)
            if child_write_scope is not None and skip_published_availability is not None
            else None
        )
        self._mqtt_rssi_write_station = (
            station if child_write_scope is not None and (not child_write_scope or refresh_parent_availability) else None
        )
        try:
            self._async_notify_mqtt_station(station)
        finally:
            self._mqtt_child_write_scope = previous_scope
            self._mqtt_rssi_write_station = previous_rssi_station
            self._mqtt_parent_availability_scope = previous_availability_scope
            self._mqtt_parent_availability_dedup = previous_availability_dedup
            self._mqtt_availability_observations = previous_availability_observations

    def _async_notify_mqtt_station(self, station, *, station_only: bool = False) -> None:
        """Notify listeners while limiting opted-in SBS50 writes to one station."""
        previous = getattr(self, "_mqtt_write_station", None)
        sbs50 = getattr(station, "type", None) == "SBS50"
        self._mqtt_write_station = station if sbs50 else None
        station_only = station_only and sbs50
        if station_only:
            previous_scope = getattr(self, "_mqtt_child_write_scope", None)
            previous_station = getattr(self, "_mqtt_rssi_write_station", None)
            self._mqtt_child_write_scope = frozenset()
            self._mqtt_rssi_write_station = station
        previous_validation = self.__dict__.get("_mqtt_discovery_validation")
        self._mqtt_discovery_validation = MQTTDiscoveryValidation()
        try:
            self.async_update_listeners()
        finally:
            if previous_validation is None:
                self.__dict__.pop("_mqtt_discovery_validation", None)
            else:
                self._mqtt_discovery_validation = previous_validation
            self._mqtt_write_station = previous
            if station_only:
                self._mqtt_child_write_scope = previous_scope
                self._mqtt_rssi_write_station = previous_station

    def _async_handle_intrusion_notice(self, topic: str, envelope: dict, report: dict) -> None:
        """Track SBS50 alarms and clears per sensor, independently of armed mode."""
        house_id = topic.removeprefix("@xsense/events/safealarm/")
        device_type = report.get("deviceType")
        alarm = str(report.get("isAlarm"))
        if (
            alarm not in ("0", "1")
            or not isinstance(device_type, str)
            or device_type not in _INTRUSION_DEVICE_TYPES
            or envelope.get("eventType") in ("preAlarm", "sosAlarm")
            or str(report.get("trainAlarmed")) == "1"
        ):
            return
        house = self.xsense.houses.get(house_id)
        if house is None or report.get("houseId") not in (None, "", house_id):
            return
        station_sn = report.get("stationSn")
        station_id = report.get("stationId")
        if not isinstance(station_sn, str) or not station_sn:
            return
        station = next(
            (
                item
                for item in house.stations.values()
                if item.type == "SBS50"
                and item.sn == station_sn
                and (not station_id or item.entity_id == station_id)
            ),
            None,
        )
        if station is None:
            return
        identifier = report.get("deviceSn")
        if not isinstance(identifier, str) or not identifier:
            return
        device = station.get_device_by_sn(identifier)
        if (
            device is None
            or device.type != device_type
            or report.get("deviceId") not in (None, "", device.entity_id)
        ):
            return
        active = self.active_intrusion_sensors
        was_triggered = station.sn in active
        if alarm == "1":
            active[station.sn] = active.get(station.sn, set()) | {device.sn}
        elif remaining := active.get(station.sn, set()) - {device.sn}:
            active[station.sn] = remaining
        else:
            active.pop(station.sn, None)
        if was_triggered != (station.sn in active):
            # Only the panel consumes the intrusion map. The child shadow
            # update later in delivery still publishes its actual alarm state.
            self._async_notify_mqtt_station(station, station_only=True)
        if alarm == "0":
            return

        event_id = report.get("eventId")
        alarm_time = report.get("alarmTime")
        self.hass.bus.async_fire(
            INTRUSION_EVENT_TYPE,
            {
                "station_id": station.entity_id,
                "station_serial": station.sn,
                "device_id": device.entity_id,
                "device_serial": device.sn,
                "device_name": device.name,
                "device_type": device.type,
                "alarm_time": alarm_time if isinstance(alarm_time, str) else None,
                "event_id": event_id if isinstance(event_id, str) else None,
            },
        )

    async def assure_subscriptions(self, h: House) -> None:
        """Assure there are subscriptions for all relevant topics.

        The wildcard `shadow/name/+/update` covers all shadow updates, including
        2nd_safemode, without creating duplicate per-shadow subscriptions.
        """
        await self.assure_subscription(h.mqtt_server, f"@xsense/events/+/{h.house_id}")
        if user_id := getattr(self.xsense, "user_id_code", None) or getattr(
            self.xsense, "userid", None
        ):
            await self.assure_subscription(
                h.mqtt_server, f"@xsense/events/aiplan/{user_id}"
            )
        await self.assure_subscription(
            h.mqtt_server, f"$aws/things/{h.house_id}/shadow/name/+/update"
        )

        for station in h.stations.values():
            await self.assure_subscription(
                h.mqtt_server, f"$aws/things/{station.shadow_name}/shadow/name/+/update"
            )
            await self.assure_subscription(
                h.mqtt_server, f"$aws/events/presence/+/{station.shadow_name}"
            )

    async def assure_subscription(self, server: str, topic: str) -> None:
        """Assure there is a subscription for a single topic on given server."""
        mqtt = self.mqtt_server(server)
        if not mqtt:
            LOGGER.error(f"Unknown mqtt server {server}")
            return

        if not mqtt.is_subscribed(topic):
            await self.subscribe_topic(mqtt, topic, self.async_event_received)

    async def subscribe_topic(self, mqtt, topic, msg_callback):
        """Call subscribe function of MQTT client."""
        await mqtt.async_subscribe(
            topic,
            catch_log_exception(
                msg_callback,
                lambda msg: (
                    f"Exception in {msg_callback.__name__} when handling msg on "
                    f"'{msg.topic}': '{msg.payload}'"
                ),
            ),
            DEFAULT_SUBSCRIBE_QOS,
            DEFAULT_ENCODING,
        )

    async def request_device_updates(self, mqtt, house):
        """Ask MQTT server for updates for all realtime devices."""
        for s in house.stations.values():
            updatable_devices = [
                dev.sn
                for dev in s.devices.values()
                if dev.type in ["STH51", "STH0A", "STH0B"]
            ]

            if not updatable_devices:
                continue

            msg = {
                "state": {
                    "desired": {
                        "shadow": "appTempData",
                        "deviceSN": updatable_devices,
                        "source": "1",
                        "report": "1",
                        "reportDst": "1",
                        "timeoutM": str(POLL_INTERVAL_MIN),
                        "userId": self.xsense.userid,
                        "time": datetime.now(UTC).strftime("%Y%m%d%H%M%S"),
                        "stationSN": s.sn,
                    }
                }
            }
            await mqtt.async_publish(
                f"$aws/things/{s.shadow_name}/shadow/name/2nd_apptempdata/update",
                json.dumps(msg, ensure_ascii=False, separators=(",", ":")),
                0,
                False,
            )


def _mqtt_child_write_scope(station, report, *, published=False, allow_parent_availability=False):
    """Narrow child writes only for known children or station-only network data."""
    from .entity import _serial_identity

    if is_camera_entity(station):
        return None
    if isinstance(report, dict):
        children = report.get("devs", ())
        if not isinstance(children, (dict, list)) and "devs" in report:
            return None
        fields = report
        for key, value in report.items():
            if key != "devs" and isinstance(value, dict):
                # Only the alternate top-level child layout needs a mutable copy.
                fields = report.copy()
                fields.pop("devs", None)
                children = _merge_top_level_child_state(station, fields, children)
                break
        # Network diagnostics do not alter child state, unlike online flags
        # and parent alarm context.
        for key in fields:
            if key == "devs" or key in _SCOPED_STATION_FIELDS:
                continue
            if allow_parent_availability and key in ("online", "onLine"):
                continue
            # Only compare against the station already visible to listeners.
            if (
                key == "safeMode" and published and getattr(station, "type", None) == "SBS50"
                and (mode := fields[key]) and mode == station.safe_mode
            ):
                continue
            return None
        if not children and (allow_parent_availability or not _STATION_NETWORK_FIELDS.isdisjoint(fields)):
            return frozenset()
    elif isinstance(report, list):
        children = report
    else:
        return None
    if not children or (isinstance(children, list) and any(not isinstance(row, dict) for row in children)):
        return None
    identities = set()
    for key, state in _child_state_items(children):
        if not isinstance(state, dict):
            return None
        child = _state_child_device(station, key, state)
        if child is None and getattr(station, "cloud_excluded_children", None) and any(
            station.cloud_excludes_child(identifier)
            for identifier in (*_child_state_identifiers(key, state), state.get("deviceId"))
        ):
            continue
        if child is None or is_camera_entity(child):
            return None
        identity = _serial_identity(child)
        if identity is None:
            return None
        identities.add(identity)
    return frozenset(identities)


def _apply_safe_mode(station, safe_mode: str) -> None:
    """Store safeMode consistently for HTTP polling and MQTT updates."""
    station.safe_mode = safe_mode
    station._data["safeMode"] = safe_mode


def _mqtt_target_device_sn(data: dict[str, Any]) -> str | None:
    """Return the child device serial from APK MQTT payload variants."""
    for key in (
        "deviceSN",
        "deviceSn",
        "_deviceSN",
        "_deviceSn",
        "devSerialNumber",
        "serialNumber",
        "sn",
    ):
        value = data.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _mqtt_target_station_sn(data: dict[str, Any]) -> str | None:
    """Return the station serial from APK MQTT payload variants."""
    for key in (
        "stationSN",
        "stationSn",
        "_stationSN",
        "_stationSn",
        "stationSerialNumber",
    ):
        value = data.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _mqtt_event_debug_context(
    topic: str,
    data: dict[str, Any],
    station_data: dict[str, Any] | list[Any],
    identifiers: list[str],
) -> dict[str, Any]:
    """Return a redacted debug context for MQTT event routing."""
    if isinstance(station_data, dict):
        station_data_keys: list[str] | None = sorted(str(key) for key in station_data)
    else:
        station_data_keys = None
    return {
        "topic_kind": _mqtt_topic_kind(topic),
        "payload_keys": sorted(str(key) for key in data),
        "station_data_keys": station_data_keys,
        "identifier_count": len(identifiers),
        "has_event_data": "eventData" in data,
    }


def _camera_entities(coordinator: XSenseDataUpdateCoordinator) -> list[Any]:
    """Return camera entities known to the coordinator."""
    if not coordinator.xsense:
        return []
    cameras: list[Any] = []
    for house in coordinator.xsense.houses.values():
        for station in house.stations.values():
            if not is_camera_entity(station):
                continue
            if any(cameras_share_identity(station, camera) for camera in cameras):
                continue
            cameras.append(station)
    return cameras


def _deduplicate_camera_devices(
    stations: dict[str, Any], devices: dict[str, Any]
) -> None:
    """Remove only duplicate camera representations from the device collection."""
    canonical = [station for station in stations.values() if is_camera_entity(station)]
    for device_id, device in list(devices.items()):
        if not is_camera_entity(device):
            continue
        if any(
            device is camera or cameras_share_identity(device, camera)
            for camera in canonical
        ):
            devices.pop(device_id, None)
            continue
        canonical.append(device)


def _merge_camera_metadata(source: Any, target: Any) -> None:
    """Merge a duplicate camera record without replacing its stable HA identity."""
    source_data = getattr(source, "data", None)
    target_data = getattr(target, "data", None)
    if not isinstance(source_data, dict) or not isinstance(target_data, dict):
        return
    _preserve_camera_event_image(source, target)
    merged = {
        key: value
        for key, value in source_data.items()
        if key != "cameraMotionDetected"
    }
    merged.update(target_data)
    set_data = getattr(target, "set_data", None)
    if callable(set_data):
        set_data(merged)
    else:
        target_data.update(merged)


def _camera_event_record_sort_key(record: dict[str, Any]) -> tuple[bool, str]:
    """Return an order-independent APK event timestamp key."""
    event_time = _camera_event_record_station_data(record).get("eventTime")
    return (event_time not in (None, ""), str(event_time or ""))


def _camera_ai_history_sort_key(item: dict[str, Any]) -> tuple[bool, str]:
    """Return an order-independent APK AI event timestamp key."""
    event_time = item.get("createTime")
    if event_time in (None, ""):
        station_data = _mqtt_reported_data(item)
        event_time = (
            station_data.get("eventTime") if isinstance(station_data, dict) else None
        )
    return (event_time not in (None, ""), str(event_time or ""))


def _camera_event_time_relation(station: Any, station_data: dict[str, Any]) -> int:
    """Compare an event record with the newest event already held by a camera."""
    current = str(getattr(station, "data", {}).get("eventTime") or "")
    incoming = str(station_data.get("eventTime") or "")
    if not current or incoming > current:
        return 1
    if incoming == current:
        return 0
    return -1


_CAMERA_EVENT_IMAGE_KEYS = (
    "lastEventImageUrl",
    "lastEventPackageImageUrl",
    "lastEventImageTime",
)


def _preserve_camera_event_image(previous: Any, refreshed: Any) -> None:
    """Carry the latest motion image across ADDX metadata object replacement."""
    previous_data = getattr(previous, "data", None)
    refreshed_data = getattr(refreshed, "data", None)
    if not isinstance(previous_data, dict) or not isinstance(refreshed_data, dict):
        return

    previous_time = _camera_image_timestamp(previous_data.get("lastEventImageTime"))
    refreshed_time = _camera_image_timestamp(refreshed_data.get("lastEventImageTime"))
    if refreshed_data.get("lastEventImageUrl") and (
        previous_time is None
        or (refreshed_time is not None and refreshed_time >= previous_time)
    ):
        return

    preserved = {
        key: previous_data[key]
        for key in _CAMERA_EVENT_IMAGE_KEYS
        if previous_data.get(key) not in (None, "")
    }
    if not preserved:
        return
    set_data = getattr(refreshed, "set_data", None)
    if callable(set_data):
        set_data(preserved)
    else:
        refreshed_data.update(preserved)


def _camera_image_timestamp(value: Any) -> int | None:
    """Normalize camera image timestamps for freshness comparisons."""
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return None
    if timestamp > 10_000_000_000:
        timestamp //= 1000
    return timestamp


def _is_no_camera_ipc_registration_error(error: Exception) -> bool:
    """Return if IPC registration failed because the account has no camera user."""
    text = str(error)
    return (
        "IPC code C10101" in text
        and "C1000001/500" in text
        and "userName is invalid" in text
    )


def _is_addx_account_kicked_error(error: Exception) -> bool:
    """Return if ADDX reported that the camera account session was kicked."""
    text = str(error)
    return "-1024/ACCOUNT_GET_KICKED" in text


def _set_camera_ai_service_available(cameras: list[Any], available: bool) -> None:
    """Store whether the APK reports AI-notification service support."""
    for camera in cameras:
        data = getattr(camera, "data", None)
        if isinstance(data, dict):
            data[CAMERA_AI_SERVICE_AVAILABLE] = available


def _camera_station_for_event_data(
    coordinator: XSenseDataUpdateCoordinator,
    station_data: dict[str, Any],
    payload: dict[str, Any],
):
    """Return the camera station matched by APK event identifiers."""
    identifiers = _mqtt_identifier_candidates(station_data, payload)
    return _camera_station_for_identifiers(coordinator, identifiers)


def _station_for_device_identifier(
    coordinator: XSenseDataUpdateCoordinator,
    identifier: Any,
):
    """Resolve a child identifier without accepting an ambiguous camera label."""
    station = coordinator._get_station_by_device_sn(identifier)
    if station is None or not is_camera_entity(station):
        return station
    return camera_for_identifier(_camera_entities(coordinator), identifier)


def _camera_station_for_identifiers(
    coordinator: XSenseDataUpdateCoordinator,
    identifiers: list[Any],
):
    """Return the camera matching X-Sense station, IPC, or ADDX identifiers."""
    for identifier in identifiers:
        if identifier in (None, ""):
            continue
        station = coordinator._get_station_by_id(str(identifier))
        if station is not None and is_camera_entity(station):
            return station
        if camera := camera_for_identifier(_camera_entities(coordinator), identifier):
            return camera
    return None


def _camera_station_for_ai_server(
    coordinator: XSenseDataUpdateCoordinator, server_id: Any
):
    """Return the unique camera in the APK AI service's Home."""
    if server_id in (None, ""):
        return None
    house_ids = getattr(coordinator, "_camera_ai_service_houses", {}).get(
        str(server_id)
    )
    if not house_ids:
        return None
    if isinstance(house_ids, str):
        house_ids = {house_ids}

    matches = []
    for camera in _camera_entities(coordinator):
        camera_house = getattr(camera, "house", None)
        data = getattr(camera, "data", {}) or {}
        camera_house_ids = {
            str(value)
            for value in (
                getattr(camera_house, "house_id", None),
                data.get("addxHouseId"),
                data.get("addxLocationId"),
            )
            if value not in (None, "")
        }
        if camera_house_ids & set(house_ids):
            matches.append(camera)
    return matches[0] if len(matches) == 1 else None


def _camera_ai_service_house_map(
    services: Any,
) -> dict[str, set[str]]:
    """Return APK AI service Home coverage, including nested plan Homes."""
    result: dict[str, set[str]] = {}
    if not isinstance(services, list):
        return result
    for service in services:
        if not isinstance(service, dict) or service.get("serverId") in (None, ""):
            continue
        house_ids = {
            str(value)
            for value in (service.get("houseId"),)
            if value not in (None, "")
        }
        ai_plan = service.get("aiPlan")
        if isinstance(ai_plan, dict):
            plan_house_ids = ai_plan.get("houseIds")
            if isinstance(plan_house_ids, list):
                house_ids.update(
                    str(value)
                    for value in plan_house_ids
                    if value not in (None, "")
                )
        if house_ids:
            result[str(service["serverId"])] = house_ids
    return result


def _is_keypad_notice_topic(topic: str) -> bool:
    """Return if an MQTT update is an X-Sense keypad notice topic."""
    return "/shadow/name/2nd_safenotice/update" in topic


def _fire_keypad_code_events(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Fire HA bus events for submitted SKP0A keypad codes."""
    notices = data.get("notices")
    if not isinstance(notices, list):
        return

    for notice in notices:
        if not isinstance(notice, dict) or notice.get("type") != "SKP0A":
            continue
        event_param = notice.get("eventParam")
        if not isinstance(event_param, dict):
            event_param = {}
        keypad_code = event_param.get("pword")
        if keypad_code in (None, ""):
            LOGGER.debug(
                "X-Sense keypad notice skipped without code: device=%s aim=%s",
                notice.get("deviceSN"),
                event_param.get("safeModeAim"),
            )
            continue
        mode_button = event_param.get("safeModeAim")
        payload = {
            "station_sn": data.get("stationSN"),
            "device_sn": notice.get("deviceSN"),
            "keypad_code": str(keypad_code),
            "safe_mode": data.get("safeMode"),
            "safe_mode_aim": mode_button,
            "mode_button": mode_button,
            "submit_button": mode_button,
            "event_id": notice.get("eventId"),
            "event_time": notice.get("eventTime"),
            "alarm_cancel": event_param.get("alarmCancel"),
        }
        hass.bus.async_fire(KEYPAD_CODE_EVENT_TYPE, payload)
        LOGGER.info(
            "X-Sense keypad code event: device=%s safeMode=%s aim=%s code_present=%s",
            notice.get("deviceSN"),
            data.get("safeMode"),
            event_param.get("safeModeAim"),
            keypad_code not in (None, ""),
        )


def _fire_self_test_event(
    hass: HomeAssistant,
    *,
    topic: str,
    station,
    report: dict[str, Any],
) -> None:
    """Fire a HA bus event for a physical/app-reported self-test result."""
    if hass is None:
        return
    result = report.get("lastSelfTest")
    event_time = report.get("lastSelfTestTime")
    if result in (None, "") and event_time in (None, ""):
        return

    device_sn = _mqtt_target_device_sn(report) or getattr(station, "sn", None)
    result_text = _self_test_event_result(result)
    payload = {
        "station_sn": report.get("stationSN") or getattr(station, "sn", None),
        "device_sn": device_sn,
        "device_type": getattr(station.get_device_by_sn(device_sn), "type", None)
        if device_sn and hasattr(station, "get_device_by_sn")
        else getattr(station, "type", None),
        "result": result_text,
        "result_code": result,
        "success": result_text == "success" if result_text is not None else None,
        "event_time": event_time,
        "topic": topic,
    }
    hass.bus.async_fire(SELF_TEST_EVENT_TYPE, payload)
    LOGGER.info(
        "X-Sense self-test event: device=%s result=%s time=%s",
        device_sn,
        result_text,
        event_time,
    )


def _self_test_event_result(result: Any) -> str | None:
    """Return a readable event result for normalized self-test report codes."""
    if result in (None, ""):
        return None
    return "success" if str(result).strip().lower() == "0" else "failed"
