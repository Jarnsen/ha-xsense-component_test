"""Support for xsense binary sensors."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from homeassistant import config_entries
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, NON_ENTITY_DIAGNOSTIC_BINARY_SENSOR_KEYS
from .coordinator import XSenseDataUpdateCoordinator
from .entity import (
    XSenseEntity,
    coordinator_stations,
    device_station_id,
    setup_dynamic_entities,
)
from .local_transport import (
    SBS50AlarmDiscovery,
    SBS50LocalOnlyAlarm,
    local_availability_topic,
    local_state_mapping,
    supports_local_alarm_discovery,
    supports_local_only_discovery,
)
from .local_transport import local_state_topic as _local_xs0b_topic
from .python_xsense.async_xsense import is_camera_entity
from .python_xsense.device import Device
from .python_xsense.entity import Entity
from .python_xsense.entity_map import EntityType, entities
from .python_xsense.station import Station

_LOGGER = logging.getLogger(__name__)

@dataclass(kw_only=True, frozen=True)
class XSenseBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes XSense binary-sensor entity."""

    exists_fn: Callable[[Entity], bool] = lambda _: True
    value_fn: Callable[[Entity], bool | None]


ALARM_DEVICE_CLASS_BY_TYPE = {
    "SC": BinarySensorDeviceClass.SMOKE,
    "XP": BinarySensorDeviceClass.SMOKE,
    "XS": BinarySensorDeviceClass.SMOKE,
    "XC": BinarySensorDeviceClass.CO,
    "SWS": BinarySensorDeviceClass.MOISTURE,
    "SDS": BinarySensorDeviceClass.DOOR,
    "SMS": BinarySensorDeviceClass.MOTION,
    "SMA": BinarySensorDeviceClass.OPENING,
    "XH": BinarySensorDeviceClass.HEAT,
}

LIFE_END_STATUS_DEVICE_TYPES = frozenset(
    {
        "CB0T-3B", "CB0T-4B", "LP/R-SCA(VL)-0G", "W/R-SCA(VL)-0G",
        # CO, combo, and smoke detector models from the APK device map.
        "CB0Z-3S",
        "LP/N-SA-0B",
        "LP/N-SCA-0A",
        "SC01-MN",
        "SC01-MR",
        "SC06-WX",
        "SC07-MR",
        "SC07-WX",
        "SC07-iA",
        "SD11-MR",
        "SD19-MN",
        "SK0Z-3S",
        "XC01-M",
        "XC04-WX",
        "XC0C-MR",
        "XC0C-iA",
        "XC0C-iR",
        "XC0M-iR",
        "XP02S-MR",
        "XP0A-MR",
        "XP0A-iR",
        "XP0H-MR",
        "XP0H-iR",
        "XP0J-iA",
        "XP0P-MR",
        "XP0S-iA",
        "XP0T-iA",
        "XP0V-iA",
        "XP0W-iA",
        "XR0A-iR",
        "XS01-M",
        "XS01-WX",
        "XS03-WX",
        "XS03-iWX",
        "XS0AA-iA",
        "XS0AB-iA",
        "XS0B-MR",
        "XS0B-iR",
        "XS0D-MR",
        "XS0E-iR",
        "XS0F-PMA",
        "XS0R-iA",
        "XS0X-MN",
    }
)

ALARM_STATUS_DEVICE_TYPES = frozenset(
    {
        "CB0T-3B", "CB0T-4B", "LP/R-SCA(VL)-0G", "W/R-SCA(VL)-0G",
        "CB0Z-3S",
        "LP/N-SA-0B",
        "LP/N-SCA-0A",
        "SAL100",
        "SAL51",
        "SBS50",
        "SC01-MN",
        "SC01-MR",
        "SC06-WX",
        "SC07-MR",
        "SC07-WX",
        "SC07-iA",
        "SD11-MR",
        "SD19-MN",
        "SDA51",
        "SDS0A",
        "SK0Z-3S",
        "SKP0A",
        "SMA0A",
        "SMA51",
        "SMS0A",
        "STH0A",
        "STH0B",
        "STH51",
        "SWS0A",
        "SWS51",
        "XC01-M",
        "XC04-WX",
        "XC0C-MR",
        "XC0C-iA",
        "XC0C-iR",
        "XC0M-iR",
        "XH02-M",
        "XP02S-MR",
        "XP0A-MR",
        "XP0A-iR",
        "XP0H-MR",
        "XP0H-iR",
        "XP0J-iA",
        "XP0P-MR",
        "XP0S-iA",
        "XP0T-iA",
        "XP0V-iA",
        "XP0W-iA",
        "XR0A-iR",
        "XS01-M",
        "XS01-WX",
        "XS03-WX",
        "XS03-iWX",
        "XS0AA-iA",
        "XS0AB-iA",
        "XS0B-MR",
        "XS0B-iR",
        "XS0D-MR",
        "XS0E-iR",
        "XS0F-PMA",
        "XS0R-iA",
        "XS0X-MN",
    }
)

MUTE_STATUS_DEVICE_TYPES = frozenset(
    {
        "CB0T-3B", "CB0T-4B", "LP/R-SCA(VL)-0G", "W/R-SCA(VL)-0G",
        "CB0Z-3S",
        "LP/N-SA-0B",
        "LP/N-SCA-0A",
        "SAL100",
        "SAL51",
        "SC01-MN",
        "SC01-MR",
        "SC06-WX",
        "SC07-MR",
        "SC07-WX",
        "SC07-iA",
        "SD11-MR",
        "SD19-MN",
        "SK0Z-3S",
        "SWS0A",
        "SWS51",
        "XC01-M",
        "XC04-WX",
        "XC0C-MR",
        "XC0C-iA",
        "XC0C-iR",
        "XC0M-iR",
        "XH02-M",
        "XP02S-MR",
        "XP0A-MR",
        "XP0A-iR",
        "XP0H-MR",
        "XP0H-iR",
        "XP0J-iA",
        "XP0P-MR",
        "XP0S-iA",
        "XP0T-iA",
        "XP0V-iA",
        "XP0W-iA",
        "XS01-M",
        "XS01-WX",
        "XS03-WX",
        "XS03-iWX",
        "XS0AA-iA",
        "XS0AB-iA",
        "XS0B-MR",
        "XS0B-iR",
        "XS0D-MR",
        "XS0E-iR",
        "XS0F-PMA",
        "XS0R-iA",
        "XS0X-MN",
    }
)

# APK 1400 handlers C0876k, C0877l, O, and P use muteStatus 1-3 for
# silenced alarms and 4+ for alarms that are still sounding.
CODED_MUTE_STATUS_DEVICE_TYPES = frozenset(
    {
        "CB0T-3B", "CB0T-4B", "LP/R-SCA(VL)-0G", "W/R-SCA(VL)-0G",
        "CB0Z-3S",
        "LP/N-SCA-0A",
        "SC01-MN",
        "SC01-MR",
        "SC06-WX",
        "SC07-MR",
        "SC07-WX",
        "SC07-iA",
        "XP0A-MR",
        "XP0A-iR",
        "XP0H-MR",
        "XP0H-iR",
        "XP0J-iA",
        "XP0P-MR",
        "XP0S-iA",
        "XP0T-iA",
        "XP0V-iA",
        "XP0W-iA",
    }
)

# The remaining detector handlers expose an alarm as silenced only while the
# alarm is active and muteStatus is 0.
ZERO_CODE_MUTE_STATUS_DEVICE_TYPES = MUTE_STATUS_DEVICE_TYPES.difference(
    CODED_MUTE_STATUS_DEVICE_TYPES,
)

COMMAND_ONLY_MUTE_STATUS_DEVICE_TYPES = frozenset({"SMA0A", "SMA51"})


def alarm_device_class(entity: Entity) -> BinarySensorDeviceClass | None:
    """Return the Home Assistant device class for an XSense alarm state."""
    if entities.get(entity.type, {}).get("type") == EntityType.COMBI:
        # The normalized aggregate flag cannot distinguish smoke from CO.
        return None
    for model_prefix, device_class in ALARM_DEVICE_CLASS_BY_TYPE.items():
        if entity.type.startswith(model_prefix):
            return device_class
    return None


def has_alarm_status(entity: Entity) -> bool:
    """Return if an XSense entity should expose an alarm status sensor."""
    if entity.type == "XCG0A-iA":
        return False
    return "alarmStatus" in entity.data or entity.type in ALARM_STATUS_DEVICE_TYPES


def has_mute_status(entity: Entity) -> bool:
    """Return if an X-Sense entity should expose mute status."""
    if entity.type in COMMAND_ONLY_MUTE_STATUS_DEVICE_TYPES:
        return False
    return (
        "muteStatus" in entity.data
        or "mute" in entity.data
        or entity.type in MUTE_STATUS_DEVICE_TYPES
    )


def mute_status(entity: Entity) -> bool | None:
    """Return the model-specific silence state used by APK 1400."""
    raw_value = entity.data.get("muteStatus")

    model = str(getattr(entity, "type", "") or "")
    if raw_value not in (None, "") and model in MUTE_STATUS_DEVICE_TYPES:
        alarm_active = boolean_state(entity.data.get("alarmStatus"))
        if alarm_active is False:
            return False
        if alarm_active is None:
            return None

        code = status_code(raw_value)
        if code is None:
            return None
        if model in CODED_MUTE_STATUS_DEVICE_TYPES:
            return 1 <= code <= 3
        if model in ZERO_CODE_MUTE_STATUS_DEVICE_TYPES:
            return code == 0

    fallback = entity.data.get("mute")
    if fallback in (None, ""):
        fallback = raw_value
    return boolean_state(fallback)


def status_code(value) -> int | None:
    """Return an integer APK status code without applying boolean semantics."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def alarm_silence_status(
    entity: Entity, alarm_key: str, mute_key: str
) -> bool | None:
    """Return APK silence/remind-later state for a specific active alarm."""
    alarm_active = boolean_state(entity.data.get(alarm_key))
    if alarm_active is False:
        return False
    if alarm_active is None:
        return None
    code = status_code(entity.data.get(mute_key))
    return code in {1, 2} if code is not None else None


def has_life_end_status(entity: Entity) -> bool:
    """Return if an X-Sense detector can report end-of-life status."""
    model = str(getattr(entity, "type", "") or "").strip()
    data = getattr(entity, "data", {}) or {}
    return "isLifeEnd" in data or model in LIFE_END_STATUS_DEVICE_TYPES


def life_end_status(entity: Entity) -> bool | None:
    """Return the APK end-of-life state for a supported detector."""
    data = getattr(entity, "data", {}) or {}
    if "isLifeEnd" in data:
        return boolean_state(data["isLifeEnd"])

    model = str(getattr(entity, "type", "") or "").strip()
    if model in LIFE_END_STATUS_DEVICE_TYPES:
        return False
    return None


def alarm_status(entity: Entity) -> bool | None:
    """Return the reported alarm status, or unknown before the first report."""
    if "alarmStatus" not in entity.data:
        return None
    return boolean_state(entity.data["alarmStatus"])


def boolean_state(value) -> bool | None:
    """Return the normalized state for explicit X-Sense boolean payload values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "on"}:
            return True
        if normalized in {"0", "false", "off"}:
            return False
    return None


def data_bool(key: str) -> Callable[[Entity], bool | None]:
    """Return a value function for a boolean X-Sense data key."""
    return lambda entity: boolean_state(entity.data.get(key))


def has_data(key: str) -> Callable[[Entity], bool]:
    """Return an exists function for a X-Sense data key."""
    return lambda entity: key in entity.data


def has_camera_data(key: str) -> Callable[[Entity], bool]:
    """Return an exists function for an IPC camera data key."""
    return lambda entity: is_camera_entity(entity) and key in entity.data


def has_motion_detection(entity: Entity) -> bool:
    """Return if an entity can expose regular motion detection state."""
    if is_camera_entity(entity):
        return True
    return "isMoved" in entity.data


def motion_detection_value(entity: Entity) -> bool | None:
    """Return motion state, defaulting supported cameras to idle before events."""
    if is_camera_entity(entity):
        return boolean_state(entity.data.get("cameraMotionDetected", False))
    return boolean_state(entity.data.get("isMoved"))


def _xcg0a_alarm(entity: Entity, *, gas: bool) -> bool | None:
    """Decode APK 7358's independent gas and CO home card indicators."""
    alarm = status_code(entity.data.get("alarmStatus"))
    mute = status_code(entity.data.get("muteStatus"))
    if alarm is None:
        return None
    if alarm == 5:
        return True
    return (alarm == 4 and mute in {0, 7, 8}) if gas else (alarm == 2 and mute in {0, 5})


def _xcg_low_co_warning(entity: Entity) -> bool | None:
    """Mirror the app's low-CO warning indicator, not its setting."""
    warning = status_code(entity.data.get("warnLong"))
    if warning not in {0, 1}:
        return None
    alarm = status_code(entity.data.get("alarmStatus"))
    mute = status_code(entity.data.get("muteStatus"))
    # Unlike the gas-presence indicator, the APK excludes silenced gas here.
    active_alarm = alarm == 5 or (alarm, mute) in {
        (2, 0), (2, 5), (4, 0), (4, 8), (1, 4), (3, 6),
    }
    return warning == 1 and entity.online is True and not active_alarm


_ALL_SENSORS: tuple[XSenseBinarySensorEntityDescription, ...] = (
    XSenseBinarySensorEntityDescription(
        key="low_co_warning",
        translation_key="low_co_warning",
        icon="mdi:molecule-co",
        exists_fn=lambda entity: entity.type == "XCG0A-iA" and "warnLong" in entity.data,
        value_fn=_xcg_low_co_warning,
    ),
    XSenseBinarySensorEntityDescription(
        key="gas_alarm_status",
        device_class=BinarySensorDeviceClass.GAS,
        exists_fn=lambda entity: entity.type == "XCG0A-iA",
        value_fn=lambda entity: _xcg0a_alarm(entity, gas=True),
    ),
    XSenseBinarySensorEntityDescription(
        key="smoke_alarm_status",
        device_class=BinarySensorDeviceClass.SMOKE,
        exists_fn=lambda entity: supports_local_alarm_discovery(entity, "smoke_alarm_status"),
        value_fn=lambda _: None,
    ),
    XSenseBinarySensorEntityDescription(
        key="co_alarm_status",
        device_class=BinarySensorDeviceClass.CO,
        exists_fn=lambda entity: entity.type == "XCG0A-iA"
        or supports_local_alarm_discovery(entity, "co_alarm_status"),
        value_fn=lambda entity: _xcg0a_alarm(entity, gas=False) if entity.type == "XCG0A-iA" else None,
    ),
    XSenseBinarySensorEntityDescription(
        key="alarm_status",
        translation_key="alarm_status",
        icon="mdi:alarm-light",
        exists_fn=has_alarm_status,
        value_fn=alarm_status,
    ),
    XSenseBinarySensorEntityDescription(
        key="mute_status",
        translation_key="mute_status",
        icon="mdi:alarm-light-off",
        exists_fn=has_mute_status,
        value_fn=mute_status,
    ),
    XSenseBinarySensorEntityDescription(
        key="activate",
        translation_key="activate",
        icon="mdi:bell-ring",
        exists_fn=lambda entity: "activate" in entity.data,
        value_fn=lambda entity: boolean_state(entity.data.get("activate")),
    ),
    XSenseBinarySensorEntityDescription(
        key="ac_break",
        translation_key="ac_break",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_data("acBreak"),
        value_fn=data_bool("acBreak"),
    ),
    XSenseBinarySensorEntityDescription(
        key="battery_end_of_use",
        translation_key="battery_end_of_use",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_data("bEndUse"),
        value_fn=data_bool("bEndUse"),
    ),
    XSenseBinarySensorEntityDescription(
        key="is_life_end",
        translation_key="is_life_end",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_life_end_status,
        value_fn=life_end_status,
    ),
    XSenseBinarySensorEntityDescription(
        key="armed",
        translation_key="armed",
        icon="mdi:shield-check",
        exists_fn=has_data("isArmed"),
        value_fn=data_bool("isArmed"),
    ),
    XSenseBinarySensorEntityDescription(
        key="moved",
        translation_key="moved",
        device_class=BinarySensorDeviceClass.MOTION,
        exists_fn=has_motion_detection,
        value_fn=motion_detection_value,
    ),
    XSenseBinarySensorEntityDescription(
        key="usb_charge",
        translation_key="usb_charge",
        device_class=BinarySensorDeviceClass.PLUG,
        exists_fn=has_data("usbCharge"),
        value_fn=data_bool("usbCharge"),
    ),
    XSenseBinarySensorEntityDescription(
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        exists_fn=has_data("isCharging"),
        value_fn=data_bool("isCharging"),
    ),
    XSenseBinarySensorEntityDescription(
        key="camera_sleeping",
        translation_key="camera_sleeping",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:power-sleep",
        exists_fn=lambda entity: (
            is_camera_entity(entity)
            and "deviceStatus" in entity.data
            and entity.data.get("supportSleep") is True
        ),
        value_fn=lambda entity: (
            entity.data.get("deviceStatus") == 3
            if entity.data.get("deviceStatus") is not None
            else None
        ),
    ),
    XSenseBinarySensorEntityDescription(
        key="base_removed",
        translation_key="base_removed",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_data("baseRemove"),
        value_fn=data_bool("baseRemove"),
    ),
    XSenseBinarySensorEntityDescription(
        key="activated",
        translation_key="activated",
        icon="mdi:bell-ring",
        exists_fn=has_data("isActivate"),
        value_fn=data_bool("isActivate"),
    ),
    XSenseBinarySensorEntityDescription(
        key="fire_drill_active",
        translation_key="fire_drill_active",
        icon="mdi:fire-alert",
        exists_fn=has_data("isFireDrill"),
        value_fn=data_bool("isFireDrill"),
    ),
    XSenseBinarySensorEntityDescription(
        key="alarm_active",
        translation_key="alarm_active",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_data("isAlarm"),
        value_fn=data_bool("isAlarm"),
    ),
    XSenseBinarySensorEntityDescription(
        key="initiative_alarm",
        translation_key="initiative_alarm",
        icon="mdi:alarm-light",
        exists_fn=has_data("initiativeAlarm"),
        value_fn=data_bool("initiativeAlarm"),
    ),
    XSenseBinarySensorEntityDescription(
        key="test_active",
        translation_key="test_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:check-circle-outline",
        exists_fn=has_data("test"),
        value_fn=data_bool("test"),
    ),
    XSenseBinarySensorEntityDescription(
        key="mute",
        translation_key="mute",
        icon="mdi:volume-off",
        exists_fn=has_data("mute"),
        value_fn=data_bool("mute"),
    ),
    XSenseBinarySensorEntityDescription(
        key="alarm_sound_enabled",
        translation_key="alarm_sound_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:volume-high",
        exists_fn=has_data("alarmSound"),
        value_fn=data_bool("alarmSound"),
    ),
    XSenseBinarySensorEntityDescription(
        key="app_tip_enabled",
        translation_key="app_tip_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:message-badge-outline",
        exists_fn=has_data("appTip"),
        value_fn=data_bool("appTip"),
    ),
    XSenseBinarySensorEntityDescription(
        key="schedule_tip_enabled",
        translation_key="schedule_tip_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:calendar-alert",
        exists_fn=has_data("scheduleTip"),
        value_fn=data_bool("scheduleTip"),
    ),
    XSenseBinarySensorEntityDescription(
        key="mailbox_schedule_active",
        translation_key="mailbox_schedule_active",
        icon="mdi:calendar-clock",
        exists_fn=lambda entity: (
            getattr(entity, "entity_type", None) == EntityType.MAILBOX
            and "scheduleStatus" in entity.data
        ),
        value_fn=data_bool("scheduleStatus"),
    ),
    XSenseBinarySensorEntityDescription(
        key="water_alarm_status",
        translation_key="water_alarm_status",
        device_class=BinarySensorDeviceClass.MOISTURE,
        exists_fn=has_data("waterAlarmStatus"),
        value_fn=data_bool("waterAlarmStatus"),
    ),
    XSenseBinarySensorEntityDescription(
        key="water_mute_status",
        translation_key="water_mute_status",
        icon="mdi:water-off",
        exists_fn=has_data("waterMuteStatus"),
        value_fn=lambda entity: alarm_silence_status(
            entity, "waterAlarmStatus", "waterMuteStatus"
        ),
    ),
    XSenseBinarySensorEntityDescription(
        key="temperature_alarm_status",
        translation_key="temperature_alarm_status",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=has_data("tempAlarmStatus"),
        value_fn=data_bool("tempAlarmStatus"),
    ),
    XSenseBinarySensorEntityDescription(
        key="temperature_mute_status",
        translation_key="temperature_mute_status",
        icon="mdi:thermometer-off",
        exists_fn=has_data("tempMuteStatus"),
        value_fn=lambda entity: alarm_silence_status(
            entity, "tempAlarmStatus", "tempMuteStatus"
        ),
    ),
    XSenseBinarySensorEntityDescription(
        key="timezone_enabled",
        translation_key="timezone_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-clock-outline",
        exists_fn=has_data("timeZoneEnabled"),
        value_fn=data_bool("timeZoneEnabled"),
    ),
    XSenseBinarySensorEntityDescription(
        key="timezone_valid",
        translation_key="timezone_valid",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock-check-outline",
        exists_fn=has_data("timeZoneValid"),
        value_fn=data_bool("timeZoneValid"),
    ),
    XSenseBinarySensorEntityDescription(
        key="door",
        translation_key="door",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda device: boolean_state(device.data.get("isOpen")),
        exists_fn=lambda device: "isOpen" in device.data,
    ),
)

SENSORS = tuple(
    description
    for description in _ALL_SENSORS
    if description.key not in NON_ENTITY_DIAGNOSTIC_BINARY_SENSOR_KEYS
)

MQTTSensor = XSenseBinarySensorEntityDescription(
    key="connected",
    translation_key="connected",
    entity_category=EntityCategory.DIAGNOSTIC,
    icon="mdi:connection",
    exists_fn=lambda entity: isinstance(entity, Station),
    value_fn=lambda entity: False,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the xsense binary sensor entry."""
    coordinator: XSenseDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    def local_capability(device, key: str) -> bool:
        return local_state_mapping(device.type, key) is not None or supports_local_only_discovery(device, key)

    def _entities(should_add, discovery_devices) -> list[Device]:
        devices: list[Device] = []
        for station in coordinator_stations(coordinator).values():
            devices.extend(
                XSenseBinarySensorEntity(coordinator, station, description)
                for description in SENSORS
                if should_add(station, description.key, description.exists_fn)
            )
            if should_add(station, MQTTSensor.key):
                devices.append(XSenseMQTTConnectedEntity(coordinator, station, MQTTSensor))

        for dev in discovery_devices.values():
            local_only = getattr(dev, "local_mqtt_only", False)
            devices.extend(
                XSenseBinarySensorEntity(
                    coordinator, dev, description, station_id=device_station_id(dev)
                )
                for description in SENSORS
                if (
                    should_add(dev, description.key, local_capability, description.key)
                    if local_only
                    else should_add(dev, description.key, description.exists_fn)
                )
            )
        return devices

    setup_dynamic_entities(entry, coordinator, async_add_entities, _entities, include_local_only=True)


def _local_report_status(payload) -> str | None:
    try:
        report = json.loads(payload)
    except (ValueError, TypeError):
        return None
    status = report.get("status") if isinstance(report, dict) else None
    return status if isinstance(status, str) else None


class XSenseBinarySensorEntity(XSenseEntity, BinarySensorEntity):
    """Binary sensors for xsense."""

    entity_description: XSenseBinarySensorEntityDescription
    _mqtt_child_state_only = True
    _mqtt_parent_availability_independent = True
    _accepts_local_only = True
    _local_only = False
    _local_online: bool | None = None
    _local_availability_topic: str | None = None
    _local_discovery: SBS50AlarmDiscovery | None = None
    _local_only_discovery: SBS50LocalOnlyAlarm | None = None

    def __init__(
        self,
        coordinator: XSenseDataUpdateCoordinator,
        entity: Entity,
        entity_description: XSenseBinarySensorEntityDescription,
        station_id: str | None = None,
    ) -> None:
        """Set up the instance."""
        self._station_id = station_id
        self.entity_description = entity_description
        self._attr_available = False  # This overrides the default
        self._local_only = getattr(entity, "local_mqtt_only", False)
        self._local_state: bool | None = None
        self._local_alarm_at: datetime | None = None
        self._local_topic: str | None = None

        super().__init__(coordinator, entity, station_id)

    def _mqtt_unreported_observation_is_current(self, current: Entity, station_fields: Collection[str]) -> bool:
        key = self.entity_description.key
        if self._station_id is None:
            if key != "alarm_status" or "alarmStatus" in station_fields:
                return False
        elif key != "is_life_end":
            return False
        if self._local_state is not None:
            return False
        value = self.entity_description.value_fn(current)
        expected = STATE_UNKNOWN if value is None else STATE_ON if value else STATE_OFF
        return self._mqtt_observation_state_is_published(expected)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        device = self._current_entity()
        key = self.entity_description.key
        topic = _local_xs0b_topic(device, key)
        local_only = (
            SBS50LocalOnlyAlarm(device, key)
            if self._local_only and supports_local_only_discovery(device, key)
            else None
        )
        discovery = SBS50AlarmDiscovery.for_entity(device, key) if not self._local_only else None
        discovery_route = local_only or discovery
        if topic is None and discovery_route is None:
            return
        from homeassistant.components import mqtt

        availability_topic = local_availability_topic(device) if self._local_only else None
        subscriptions = []
        subscribe_task = None
        subscribing = False
        removed = False

        async def subscribe() -> None:
            nonlocal subscribing
            if removed or subscribing or subscriptions:
                return
            subscribing = True
            pending = []
            self._local_topic = topic
            self._local_availability_topic = availability_topic
            self._local_discovery = discovery
            self._local_only_discovery = local_only
            try:
                if availability_topic is not None:
                    pending.append(await mqtt.async_subscribe(
                        self.hass, availability_topic, self._local_availability_message, qos=1
                    ))
                if discovery_route is not None:
                    pending.append(await mqtt.async_subscribe(
                        self.hass, discovery_route.prefix + "+/+", self._local_discovered_message, qos=1
                    ))
                elif topic is not None:
                    pending.append(await mqtt.async_subscribe(self.hass, topic, self._local_message, qos=1))
                if not removed:
                    subscriptions.extend(pending)
            except HomeAssistantError:
                _LOGGER.debug("SBS50 local MQTT subscription unavailable: entity=%s", self.entity_description.key)
            finally:
                subscribing = False
                if not subscriptions:
                    for remove in pending:
                        remove()
                    self._local_topic = self._local_availability_topic = None
                    self._local_connection(False)
                    self._local_discovery = None
                    self._local_only_discovery = None

        @callback
        def on_connection(connected: bool) -> None:
            nonlocal subscribe_task
            if not connected:
                self._local_connection(False)
            elif not removed and not subscriptions and (
                subscribe_task is None or subscribe_task.done()
            ):
                subscribe_task = self.hass.async_create_task(subscribe(), "X-Sense local MQTT subscription")

        @callback
        def remove_subscription() -> None:
            nonlocal removed
            removed = True
            remove_listener()
            self._local_topic = None
            self._local_availability_topic = None
            self._local_online = None
            self._local_state = None
            self._local_alarm_at = None
            self._local_discovery = None
            self._local_only_discovery = None
            for unsubscribe in subscriptions:
                unsubscribe()
            subscriptions.clear()

        remove_listener = mqtt.async_subscribe_connection_status(self.hass, on_connection)
        self.async_on_remove(remove_subscription)
        if "mqtt" in self.hass.config.components:
            await subscribe()

    @callback
    def _local_connection(self, connected: bool) -> None:
        if not connected:
            changed = self._local_state is not None
            self._local_state = None
            self._local_alarm_at = None
            self._local_online = None
            if self._local_discovery is not None:
                self._local_discovery.reset()
            if (local_only := self._local_only_discovery) is not None:
                changed |= local_only.value is not None
                local_only.reset()
            if changed:
                _LOGGER.debug("SBS50 local MQTT disconnected: entity=%s", self.entity_description.key)
                self.async_write_ha_state()

    @callback
    def _local_discovered_message(self, message) -> None:
        # One subscription lets the broker deliver state as soon as config arrives.
        if (local_only := self._local_only_discovery) is not None:
            if local_only.matches(self._current_entity()):
                previous = local_only.value
                local_only.update(message.topic, message.payload, retain=message.retain)
                if previous is not local_only.value:
                    self.async_write_ha_state()
        elif message.topic.endswith("/config"):
            self._local_discovery_message(message)
        elif message.topic.endswith("/state"):
            self._local_discovered_state(message)

    @callback
    def _local_discovery_message(self, message) -> None:
        discovery = self._local_discovery
        if (
            discovery is not None
            and discovery.matches(self._current_entity())
            and discovery.update(message.topic, message.payload)
            and self._local_state is not None
        ):
            self._local_state = None
            self._local_alarm_at = None
            self.async_write_ha_state()

    @callback
    def _local_discovered_state(self, message) -> None:
        discovery = self._local_discovery
        if discovery is None or message.retain or not discovery.matches(self._current_entity()):
            return
        state = discovery.state(message.topic, message.payload)
        if state is None:
            return
        if self.entity_description.key == "alarm_status":
            self._local_alarm_at = datetime.now(UTC) if state else None
        if state is self._local_state:
            return
        previous, was_available = self.is_on, self.available
        self._local_state = state
        if previous != self.is_on or was_available != self.available:
            self.async_write_ha_state()

    @callback
    def _local_availability_message(self, message) -> None:
        if (
            message.topic != self._local_availability_topic
            or message.topic != local_availability_topic(self._current_entity())
        ):
            return
        status = _local_report_status(message.payload)
        if status not in ("Online", "Offline"):
            return
        was_available = self.available
        self._local_online = status == "Online"
        if not self._local_online and not message.retain and self._local_state is False:
            self._local_state = None
        if was_available != self.available:
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if (local_only := self._local_only_discovery) is not None:
            if not local_only.matches(self._current_entity()):
                local_only.reset()
        elif self._local_discovery is not None:
            if not self._local_discovery.matches(self._current_entity()):
                self._local_discovery.reset()
                self._local_state = None
                self._local_alarm_at = None
        elif self._local_only and self._local_topic is not None:
            device = self._current_entity()
            if self._local_topic != _local_xs0b_topic(device, self.entity_description.key):
                self._local_state = None
                self._local_online = None
                self._local_alarm_at = None
        if self._local_alarm_at is not None:
            device = self._current_entity()
            discovery = self._local_discovery
            if (
                isinstance(device, Device)
                and not getattr(device, "local_mqtt_only", False)
                and (
                    discovery.matches(device) and discovery.route is not None
                    if discovery is not None
                    else self._local_topic == _local_xs0b_topic(device, self.entity_description.key)
                )
                and (clear := device.cloud_alarm_clear_time) is not None
                and self._local_alarm_at < clear <= datetime.now(UTC)
                and self.entity_description.value_fn(device) is False
            ):
                self._local_state = None
                self._local_alarm_at = None
                _LOGGER.debug("SBS50 newer cloud alarm clear recovered local state: model=%s", device.type)
        super()._handle_coordinator_update()

    @callback
    def _local_message(self, message) -> None:
        device = self._current_entity()
        if (
            not isinstance(device, Device)
            or (message.retain and not self._local_only)
            or self._local_topic != message.topic
            or message.topic != _local_xs0b_topic(
                device, self.entity_description.key
            )
        ):
            return
        mapping = local_state_mapping(device.type, self.entity_description.key)
        if mapping is None:
            return
        _, on, off = mapping
        status = _local_report_status(message.payload)
        if status not in (on, off):
            _LOGGER.debug(
                "Ignored SBS50 local MQTT status outside the verified mapping: model=%s field=%s",
                device.type, self.entity_description.key,
            )
            return
        previous = self.is_on
        self._local_state = status == on
        self._local_alarm_at = (
            datetime.now(UTC)
            if self._local_state and self.entity_description.key == "alarm_status"
            else None
        )
        if previous != self.is_on and (not self._local_only or self.available):
            _LOGGER.debug(
                "SBS50 local MQTT state changed: model=%s field=%s active=%s",
                device.type, self.entity_description.key, self._local_state,
            )
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        """Return the state of the sensor."""
        device = self._current_entity()
        if device is None:
            return None

        if getattr(device, "local_mqtt_only", False):
            if (local_only := self._local_only_discovery) is not None:
                return local_only.value if local_only.matches(device) else None
            if self._local_topic is not None and self._local_topic == _local_xs0b_topic(
                device, self.entity_description.key
            ):
                return self._local_state
            return None

        cloud_state = self.entity_description.value_fn(device)
        if cloud_state is True or self._local_state is None:
            return cloud_state
        if (discovery := self._local_discovery) is not None:
            return self._local_state if discovery.matches(device) and discovery.route is not None else cloud_state
        if self._local_topic != _local_xs0b_topic(device, self.entity_description.key):
            return cloud_state
        return self._local_state

    @property
    def available(self) -> bool:
        if self._local_only:
            if self._local_only_discovery is not None:
                return self.is_on is not None
            return (
                self._local_topic is not None
                and self._local_state is not None
                and self._local_topic == _local_xs0b_topic(
                    self._current_entity(), self.entity_description.key
                )
                and (self._local_availability_topic is None or self._local_online is True)
            )
        if self.entity_description.key in (
            "alarm_status",
            "smoke_alarm_status",
            "co_alarm_status",
        ):
            if not self._current_entity_is_online():
                return False
        if self.entity_description.key in ("smoke_alarm_status", "co_alarm_status"):
            device = self._current_entity()
            if getattr(device, "type", None) == "XP0A-MR":
                return self.is_on is not None and super().available
        return super().available

    @property
    def device_class(self) -> BinarySensorDeviceClass | None:
        """Return the device class of the binary sensor."""
        if self.entity_description.key != "alarm_status":
            return self.entity_description.device_class

        entity = self._current_entity()
        if entity is None:
            return None

        return alarm_device_class(entity)


class XSenseMQTTConnectedEntity(XSenseBinarySensorEntity):
    """Binary sensors for MQTT connectivity."""

    _mqtt_child_state_only = False

    @property
    def is_on(self) -> bool | None:
        """Return the state of the sensor."""

        device = self._current_entity()
        if device is None:
            return None

        if device.online is None:
            return None

        return device.online is True
