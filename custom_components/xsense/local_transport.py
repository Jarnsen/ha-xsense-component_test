"""Verified SBS50 MQTT topics and persisted per-detector transport choices."""

import json
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from .python_xsense.device import Device
from .python_xsense.station import Station

CONF_LOCAL_MQTT_ONLY = "local_mqtt_only"
_SMOKE_MODELS = frozenset({"XS0B-MR", "XS01-M"})
_SERIAL = re.compile(r"[0-9A-Fa-f]{8}")
_DISCOVERY_CLASSES = {
    ("XC01-M", "alarm_status"): "carbon_monoxide",
    ("XP0A-MR", "smoke_alarm_status"): "smoke",
    ("XP0A-MR", "co_alarm_status"): "carbon_monoxide",
}
_DISCOVERY_ONLY_CHANNELS = {
    "XC01-M": ("alarm_status",),
    "XP0A-MR": ("smoke_alarm_status", "co_alarm_status"),
}
_STATUS_TEMPLATE = re.compile(r"\{\{\s*value_json\.status\s*\}\}")
_MAX_EARLY_STATE_TOPICS = 32
_MAX_EARLY_STATE_PAYLOAD = 2048


def supports_local_alarm_discovery(device: Any, key: str) -> bool:
    return (getattr(device, "type", None), key) in _DISCOVERY_CLASSES and _sbs50_node(device) is not None

def supports_local_only_discovery(device: Any, key: str) -> bool:
    channels = _DISCOVERY_ONLY_CHANNELS.get(getattr(device, "type", None))
    return channels is not None and (key == "alarm_status" or key in channels) and _sbs50_node(device) is not None



def _sbs50_node(device: Any) -> str | None:
    if not isinstance(device, Device) or getattr(device.station, "type", None) != "SBS50":
        return None
    station_sn, child_sn = device.station.sn, device.sn
    if not all(isinstance(sn, str) and _SERIAL.fullmatch(sn) for sn in (station_sn, child_sn)):
        return None
    return f"SBS50{station_sn}_{child_sn}"


@dataclass(frozen=True, slots=True)
class _AlarmRoute:
    topic: str
    on: str
    off: str
    json_status: bool


class SBS50AlarmDiscovery:
    """Read one alarm channel from the station's single-component discovery."""

    def __init__(self, node: str, model: str, device_class: str) -> None:
        self.node = node
        self.model = model
        self.device_class = device_class
        self.prefix = f"homeassistant/binary_sensor/{node}/"
        self._routes: dict[str, _AlarmRoute] = {}

    @classmethod
    def for_entity(cls, device: Any, key: str) -> "SBS50AlarmDiscovery | None":
        if (node := _sbs50_node(device)) is None:
            return None
        if (device_class := _DISCOVERY_CLASSES.get((device.type, key))) is None:
            return None
        return cls(node, device.type, device_class)

    def matches(self, device: Any) -> bool:
        return _sbs50_node(device) == self.node and device.type == self.model

    @property
    def route(self) -> _AlarmRoute | None:
        return next(iter(self._routes.values())) if len(self._routes) == 1 else None

    def reset(self) -> None:
        self._routes.clear()

    def update(self, topic: str, payload: str) -> bool:
        """Invalidate cached state if discovery changes, conflicts, or is deleted."""
        if not topic.startswith(self.prefix) or not topic.endswith("/config"):
            return False
        object_id = topic[len(self.prefix):-len("/config")]
        if not object_id.startswith(f"{self.node}_") or not re.fullmatch(r"[A-Za-z0-9_-]+", object_id):
            return False
        previous = self.route
        route = self._parse(object_id, payload)
        if route is None:
            self._routes.pop(object_id, None)
        else:
            self._routes[object_id] = route
        return self.route != previous

    def _parse(self, object_id: str, payload: str) -> _AlarmRoute | None:
        try:
            config = json.loads(payload)
        except (TypeError, ValueError):
            return None
        if not isinstance(config, dict) or config.get("device_class") != self.device_class:
            return None
        if config.keys() & {"availability", "availability_topic", "expire_after", "off_delay"}:
            return None
        device = config.get("device")
        if not isinstance(device, dict) or device.get("model") != self.model:
            return None
        identifiers = device.get("identifiers")
        if identifiers != [self.node] and identifiers != self.node:
            return None
        # Never subscribe outside this station/child or share one alarm's topic
        # with a different discovery object.
        state_topic = f"{self.prefix}{object_id}/state"
        if config.get("unique_id") != object_id or config.get("state_topic") != state_topic:
            return None
        on, off = config.get("payload_on"), config.get("payload_off")
        if not isinstance(on, str) or not isinstance(off, str) or not on.strip() or not off.strip() or on == off:
            return None
        template = config.get("value_template")
        if template is not None and (
            not isinstance(template, str) or not _STATUS_TEMPLATE.fullmatch(template.strip())
        ):
            return None
        return _AlarmRoute(state_topic, on, off, template is not None)

    def state(self, topic: str, payload: str) -> bool | None:
        route = self.route
        if route is None or topic != route.topic:
            return None
        if route.json_status:
            try:
                report = json.loads(payload)
            except (TypeError, ValueError):
                return None
            payload = report.get("status") if isinstance(report, dict) else None
        if payload == route.on:
            return True
        if payload == route.off:
            return False
        return None


class SBS50LocalOnlyAlarm:
    """Keep local-only alarm state separate from cloud readings and broker health."""

    def __init__(self, device: Device, key: str) -> None:
        node = _sbs50_node(device)
        assert node is not None
        self.connectivity = SBS50AlarmDiscovery(node, device.type, "connectivity")
        self.prefix = self.connectivity.prefix
        keys = _DISCOVERY_ONLY_CHANNELS[device.type] if key == "alarm_status" else (key,)
        self.channels = [SBS50AlarmDiscovery(node, device.type, _DISCOVERY_CLASSES[device.type, key]) for key in keys]
        self._states: dict[SBS50AlarmDiscovery, bool] = {}
        self._early_state: dict[str, tuple[str | None, bool]] = {}
        self._online = False

    def matches(self, device: Any) -> bool:
        return self.connectivity.matches(device)

    @property
    def value(self) -> bool | None:
        if not self._online:
            return None
        if True in self._states.values():
            return True
        return False if len(self._states) == len(self.channels) else None

    def reset(self) -> None:
        self._set_online(False)
        self.connectivity.reset()
        for channel in self.channels:
            channel.reset()

    def _set_online(self, online: bool) -> None:
        self._online = online
        if not online:
            self._states.clear()
            self._early_state.clear()

    def update(self, topic: str, payload: str, *, retain: bool) -> None:
        if not topic.startswith(self.prefix):
            return
        if topic.endswith("/config"):
            state_topic = f"{topic.removesuffix('/config')}/state"
            early, early_retained = self._early_state.pop(state_topic, (None, True))
            previous = self.connectivity.route
            if self.connectivity.update(topic, payload):
                if previous is not None:
                    self._set_online(False)
                    early = None
                elif early is not None and not early_retained:
                    online = self.connectivity.state(state_topic, early)
                    if online is not None:
                        self._set_online(online)
            for channel in self.channels:
                if channel.update(topic, payload):
                    self._states.pop(channel, None)
                    if early is not None and channel.state(state_topic, early) is True:
                        self._states[channel] = True
            return
        if not topic.endswith("/state"):
            return
        if (online := self.connectivity.state(topic, payload)) is not None:
            if not retain:
                self._set_online(online)
            return
        for channel in self.channels:
            route = channel.route
            if route is None or route.topic != topic:
                continue
            if (state := channel.state(topic, payload)) is None:
                return
            if not retain and (self._online or state):
                self._states[channel] = state
            elif retain and state:
                # Restored evidence of alarm may raise an alert after a live
                # online report, but retained state may never clear an alarm.
                self._states.setdefault(channel, True)
            return
        if self.connectivity.route is not None and all(channel.route is not None for channel in self.channels):
            return
        if retain and (topic in self._early_state or len(payload) > _MAX_EARLY_STATE_PAYLOAD):
            return
        # Keep the latest live packet ahead of discovery; it can replace a
        # retained packet, but a later retained replay cannot replace it.
        if topic not in self._early_state and len(self._early_state) >= _MAX_EARLY_STATE_TOPICS:
            del self._early_state[next(iter(self._early_state))]
        self._early_state[topic] = (
            payload if len(payload) <= _MAX_EARLY_STATE_PAYLOAD else None,
            retain,
        )


def local_state_mapping(model: str, key: str) -> tuple[str, str, str] | None:
    """Return only the topics and payloads verified against captured packets."""
    if model == "XH02-M" and key == "alarm_status":
        return "heatalarm", "Detected", "Cleared"
    if model in _SMOKE_MODELS:
        if key == "alarm_status":
            return "smokealarm", "Detected", "Cleared"
        if key == "is_life_end":
            return "lifeend", "EOL", "Normal"
    return None


def local_availability_topic(device: Any) -> str | None:
    """Use only the detector connectivity topics verified for these models."""
    if local_device_key(device) is None or local_state_mapping(device.type, "alarm_status") is None:
        return None
    node = f"SBS50{device.station.sn}_{device.sn}"
    return f"homeassistant/binary_sensor/{node}/{node}_online/state"


def local_device_key(device: Any) -> str | None:
    """Identify an eligible detector and its station, not a cloud object ID."""
    if not isinstance(device, Device) or getattr(device.station, "type", None) != "SBS50":
        return None
    station_sn, child_sn = device.station.sn, device.sn
    if (
        (local_state_mapping(device.type, "alarm_status") is None and device.type not in _DISCOVERY_ONLY_CHANNELS)
        or not isinstance(station_sn, str) or not _SERIAL.fullmatch(station_sn)
        or not isinstance(child_sn, str) or not _SERIAL.fullmatch(child_sn)
    ):
        return None
    return f"{station_sn.casefold()}:{child_sn.casefold()}"


def local_state_topic(device: Any, key: str) -> str | None:
    if local_device_key(device) is None or (mapping := local_state_mapping(device.type, key)) is None:
        return None
    node = f"SBS50{device.station.sn}_{device.sn}"
    return f"homeassistant/binary_sensor/{node}/{node}_{mapping[0]}/state"


def local_device_record(device: Device) -> dict[str, str | None]:
    """Persist identity only. Do not save cloud state, broker settings or secrets."""
    return {
        "station_sn": device.station.sn,
        "station_id": str(device.station.entity_id or device.station.sn),
        "station_name": device.station.name or "SBS50",
        "device_sn": device.sn,
        "device_id": str(device.entity_id or device.sn),
        "device_name": device.name or device.type,
        "model": device.type,
        "house_id": getattr(device.station.house, "house_id", None),
    }


def restore_local_devices(options) -> dict[str, Device]:
    """Rebuild local-only inventory without making an X-Sense API request."""
    stored = options.get(CONF_LOCAL_MQTT_ONLY, {})
    if not isinstance(stored, dict):
        return {}
    devices = {}
    fields = ("station_sn", "station_id", "station_name", "device_sn",
              "device_id", "device_name", "model")
    for key, record in stored.items():
        if not isinstance(record, dict) or any(
            not isinstance(record.get(field), str) or not record[field] for field in fields
        ):
            continue
        house = SimpleNamespace(house_id=record.get("house_id"))
        station = Station(house, stationSn=record["station_sn"], stationId=record["station_id"],
                          stationName=record["station_name"], category="SBS50")
        device = Device(station, deviceSn=record["device_sn"], deviceId=record["device_id"],
                        deviceName=record["device_name"], deviceType=record["model"])
        if local_device_key(device) != key:
            continue
        device.local_mqtt_only = True
        lookup_id = device.entity_id if device.entity_id not in devices else f"local-mqtt:{key}"
        devices[lookup_id] = device
    return devices
