"""Support for xsense sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from homeassistant import config_entries
from homeassistant import const as ha_const
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import DOMAIN, NON_ENTITY_DIAGNOSTIC_SENSOR_KEYS, STATE_SIGNAL
from .entity import (
    XSenseEntity,
    coordinator_stations,
    device_station_id,
    setup_dynamic_entities,
)
from .python_xsense.async_xsense import is_camera_entity
from .python_xsense.device import Device
from .python_xsense.entity import Entity
from .python_xsense.entity_map import EntityType, entities
from .python_xsense.mapping import bool_state

UNIT_PARTS_PER_MILLION = getattr(
    getattr(ha_const, "UnitOfRatio", None), "PARTS_PER_MILLION", "ppm"
)


if TYPE_CHECKING:
    from collections.abc import Collection

    from .coordinator import XSenseDataUpdateCoordinator


# These models report physical self-tests but have no remote self-test command.
SELF_TEST_REPORT_ONLY_MODELS = {"SC06-WX", "XS01-WX", "XS0B-iR"}

# These scalar observations have no dependency on station availability or on
# the alarm and battery values in a flat child availability report.
_AVAILABILITY_STATION_SENSOR_FIELDS = {
    "wifi_rssi": ("wifiRSSI", "wifiRssi"),
    "wifi_ssid": ("ssid",),
    "wifi_sw": ("wifi_sw",),
    "ip": ("ip",),
    "zone_name": ("zoneName",),
    "safe_mode": ("safeMode",),
}
_AVAILABILITY_CHILD_SCALAR_SENSORS = frozenset({
    "co", "co_level", "rf_level", "standard", "silence_time", "location", "last_self_test",
})
_AVAILABILITY_CHILD_TIMESTAMP_SENSORS = frozenset({"time", "last_self_test_time"})


@dataclass(kw_only=True, frozen=True)
class XSenseSensorEntityDescription(SensorEntityDescription):
    """Describes XSense sensor entity."""

    exists_fn: Callable[[Entity], bool] = lambda _: True
    value_fn: Callable[[Entity], StateType | datetime]


def battery_percentage(device: Entity) -> int | None:
    """Return the X-Sense battery level as a whole Home Assistant percentage."""
    value = device.data.get("batInfo")
    if value is None:
        return None
    try:
        level = int(value)
    except (TypeError, ValueError):
        return None
    return min(max(round((level * 100) / 3), 0), 100)


def rf_level(device: Entity) -> str | None:
    """Return the X-Sense RF signal level."""
    value = device.data.get("rfLevel")
    if value is None:
        return None
    try:
        return STATE_SIGNAL[int(value)]
    except (IndexError, ValueError):
        return None


def data_value(key: str) -> Callable[[Entity], StateType]:
    """Return a value function for a X-Sense data key."""
    return lambda entity: entity.data.get(key)


def optional_data_value(key: str) -> Callable[[Entity], StateType]:
    """Return an optional value function for late-reporting X-Sense data."""
    return lambda entity: entity.data.get(key)


def sbs50_station(entity: Entity) -> bool:
    """Return whether this entity is an SBS50 base station."""
    return entity.type == "SBS50"


def co_device(entity: Entity) -> bool:
    """Return whether this entity is a CO-capable detector."""
    entity_def = entities.get(entity.type) or {}
    return entity_def.get("type") in {
        EntityType.CO,
        EntityType.COMBI,
    } or entity.type.startswith("XC")


def radon_device(entity: Entity) -> bool:
    """Return whether this entity is the APK XR0A-iR radon station."""
    return entity.type == "XR0A-iR"


def co_alarm_standard(entity: Entity) -> str | None:
    """Return the CO alarm standard label used by the X-Sense app."""
    value = entity.data.get("standard")
    if value in (None, ""):
        return None
    return "EN 50291" if str(value) == "0" else "UL 2034"


def has_device_status(entity: Entity) -> bool:
    """Return whether the APK presents a combined current device status."""
    entity_def = entities.get(entity.type) or {}
    return "isLifeEnd" in entity.data or entity_def.get("type") in {
        EntityType.CO,
        EntityType.COMBI,
        EntityType.SMOKE,
    }


def apk_device_status(entity: Entity) -> str:
    """Return the APK current-status value using its exact precedence."""
    if bool_state(entity.data.get("isLifeEnd")) is True:
        return "end_of_life"
    if str(entity.data.get("sensorStatus", "")).strip() == "1":
        return "malfunction"
    try:
        if int(entity.data["batInfo"]) <= 1:
            return "low_battery"
    except (KeyError, TypeError, ValueError):
        pass
    return "normal"


def has_data_or_sbs50(key: str) -> Callable[[Entity], bool]:
    """Create SBS50 base entities even before late shadow keys arrive."""
    return lambda entity: key in entity.data or sbs50_station(entity)


def has_sbs50_management_data(entity: Entity) -> bool:
    """Expose SBS50-only management diagnostics without leaking them to detectors."""
    return sbs50_station(entity)


def timestamp_value(value) -> datetime | None:
    """Return an aware datetime for X-Sense timestamp payload values."""
    if value in (None, ""):
        return None

    text = str(value)
    if text.isdigit():
        try:
            if len(text) == 14:
                return datetime.strptime(text, "%Y%m%d%H%M%S").replace(
                    tzinfo=UTC
                )
            if len(text) == 13:
                return datetime.fromtimestamp(int(text) / 1000, tz=UTC)
            if len(text) == 10:
                return datetime.fromtimestamp(int(text), tz=UTC)
        except (OSError, ValueError):
            return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OSError, ValueError):
            return None

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def data_timestamp(key: str) -> Callable[[Entity], datetime | None]:
    """Return a value function for a X-Sense timestamp data key."""
    return lambda entity: timestamp_value(entity.data.get(key))


def optional_data_timestamp(key: str) -> Callable[[Entity], datetime | None]:
    """Return an optional timestamp value function for late-reporting fields."""
    return lambda entity: timestamp_value(entity.data.get(key))


def self_test_result(entity: Entity) -> str | None:
    """Return a readable self-test result from the X-Sense selftestup report."""
    value = entity.data.get("lastSelfTest")
    if value in (None, ""):
        return "not_run"
    if str(value).strip().lower() in {"0", "success", "successful", "ok", "pass"}:
        return "success"
    return "failed"


def has_data(key: str) -> Callable[[Entity], bool]:
    """Return an exists function for a X-Sense data key."""
    return lambda entity: key in entity.data


def has_camera_data(key: str) -> Callable[[Entity], bool]:
    """Return an exists function for an IPC camera data key."""
    return lambda entity: is_camera_entity(entity) and key in entity.data


def has_report_time(entity: Entity) -> bool:
    """Return whether a report timestamp should be exposed as a sensor."""
    return "time" in entity.data and entity.entity_type is not EntityType.BASESTATION


def has_self_test_report(entity: Entity) -> bool:
    """Return whether the entity can report an app-style self-test result."""
    entity_def = entities.get(entity.type, {})
    return (
        entity.type in SELF_TEST_REPORT_ONLY_MODELS
        or "lastSelfTest" in entity.data
        or any(
            action.get("action") == "test"
            for action in entity_def.get("actions", [])
        )
    )


_ALL_SENSORS: tuple[XSenseSensorEntityDescription, ...] = (
    XSenseSensorEntityDescription(
        key="device_status",
        translation_key="device_status",
        device_class=SensorDeviceClass.ENUM,
        options=("normal", "low_battery", "malfunction", "end_of_life"),
        icon="mdi:shield-outline",
        exists_fn=has_device_status,
        value_fn=apk_device_status,
    ),
    XSenseSensorEntityDescription(
        key="wifi_rssi",
        translation_key="wifi_rssi",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        exists_fn=has_data_or_sbs50("wifiRSSI"),
        value_fn=optional_data_value("wifiRSSI"),
    ),
    XSenseSensorEntityDescription(
        key="wifi_ssid",
        translation_key="wifi_ssid",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:access-point-network",
        exists_fn=has_data_or_sbs50("ssid"),
        value_fn=optional_data_value("ssid"),
    ),
    XSenseSensorEntityDescription(
        key="wifi_sw",
        translation_key="wifi_sw",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:chip",
        exists_fn=lambda device: "wifi_sw" in device.data,
        value_fn=optional_data_value("wifi_sw"),
    ),
    XSenseSensorEntityDescription(
        key="ip",
        translation_key="ip_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:ip-network-outline",
        exists_fn=has_data_or_sbs50("ip"),
        value_fn=optional_data_value("ip"),
    ),
    XSenseSensorEntityDescription(
        key="co",
        translation_key="co_reading",
        native_unit_of_measurement=UNIT_PARTS_PER_MILLION,
        device_class=SensorDeviceClass.CO,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=optional_data_value("coPpm"),
        exists_fn=lambda device: "coPpm" in device.data or co_device(device),
    ),
    XSenseSensorEntityDescription(
        key="co_peak",
        translation_key="peak_co_level",
        native_unit_of_measurement=UNIT_PARTS_PER_MILLION,
        device_class=SensorDeviceClass.CO,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=data_value("coPpmPeak"),
        exists_fn=has_data("coPpmPeak"),
    ),
    XSenseSensorEntityDescription(
        key="co_level",
        translation_key="co_level",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:molecule-co",
        value_fn=optional_data_value("coLevel"),
        exists_fn=lambda device: "coLevel" in device.data or co_device(device),
    ),
    XSenseSensorEntityDescription(
        key="co_peak_time",
        translation_key="peak_co_level_time",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock-alert-outline",
        value_fn=data_value("coPpmPeakTime"),
        exists_fn=has_data("coPpmPeakTime"),
    ),
    XSenseSensorEntityDescription(
        key="radon",
        translation_key="radon",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:radioactive",
        value_fn=optional_data_value("longTermValue"),
        exists_fn=lambda device: radon_device(device)
        or "longTermValue" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_long_term_day",
        translation_key="radon_long_term_day",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:calendar-range",
        value_fn=optional_data_value("longTermDay"),
        exists_fn=lambda device: radon_device(device)
        or "longTermDay" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_1_day",
        translation_key="radon_1_day",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:radioactive",
        value_fn=optional_data_value("day1Value"),
        exists_fn=lambda device: radon_device(device)
        or "day1Value" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_7_day",
        translation_key="radon_7_day",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:radioactive",
        value_fn=optional_data_value("day7Value"),
        exists_fn=lambda device: radon_device(device)
        or "day7Value" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_30_day",
        translation_key="radon_30_day",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:radioactive",
        value_fn=optional_data_value("day30Value"),
        exists_fn=lambda device: radon_device(device)
        or "day30Value" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_90_day",
        translation_key="radon_90_day",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:radioactive",
        value_fn=optional_data_value("day90Value"),
        exists_fn=lambda device: radon_device(device)
        or "day90Value" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_peak",
        translation_key="radon_peak",
        native_unit_of_measurement="Bq/m³",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:radioactive",
        value_fn=optional_data_value("radonPeak"),
        exists_fn=lambda device: radon_device(device)
        or "radonPeak" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="radon_peak_time",
        translation_key="radon_peak_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=optional_data_timestamp("radonPeakTime"),
        exists_fn=lambda device: radon_device(device)
        or "radonPeakTime" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=optional_data_value("temperature"),
        exists_fn=lambda device: "temperature" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=optional_data_value("humidity"),
        exists_fn=lambda device: "humidity" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
        value_fn=battery_percentage,
        exists_fn=lambda device: "batInfo" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="camera_battery",
        translation_key="camera_battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
        value_fn=data_value("batteryLevel"),
        exists_fn=has_camera_data("batteryLevel"),
    ),
    XSenseSensorEntityDescription(
        key="rf_level",
        translation_key="rf_level",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=STATE_SIGNAL,
        value_fn=rf_level,
        exists_fn=lambda device: "rfLevel" in device.data,
    ),
    XSenseSensorEntityDescription(
        key="wifi_rssi_level",
        translation_key="wifi_rssi_level",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:wifi",
        value_fn=data_value("wifiRssiLevel"),
        exists_fn=has_data("wifiRssiLevel"),
    ),
    XSenseSensorEntityDescription(
        key="camera_signal_strength",
        translation_key="camera_signal_strength",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_value("signalStrength"),
        exists_fn=has_camera_data("signalStrength"),
    ),
    XSenseSensorEntityDescription(
        key="camera_status_code",
        translation_key="camera_status_code",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:camera-metering-center",
        value_fn=data_value("cameraStatusCode"),
        exists_fn=has_camera_data("cameraStatusCode"),
    ),
    XSenseSensorEntityDescription(
        key="camera_firmware_version",
        translation_key="camera_firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:chip",
        value_fn=data_value("firmwareVersion"),
        exists_fn=has_camera_data("firmwareVersion"),
    ),
    XSenseSensorEntityDescription(
        key="camera_firmware_status",
        translation_key="camera_firmware_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:update",
        value_fn=data_value("firmwareStatus"),
        exists_fn=has_camera_data("firmwareStatus"),
    ),
    XSenseSensorEntityDescription(
        key="camera_network_name",
        translation_key="camera_network_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:wifi",
        value_fn=data_value("networkName"),
        exists_fn=has_camera_data("networkName"),
    ),
    XSenseSensorEntityDescription(
        key="camera_wifi_channel",
        translation_key="camera_wifi_channel",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:wifi-cog",
        value_fn=data_value("wifiChannel"),
        exists_fn=has_camera_data("wifiChannel"),
    ),
    XSenseSensorEntityDescription(
        key="camera_wired_mac_address",
        translation_key="camera_wired_mac_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:ethernet",
        value_fn=data_value("wiredMacAddress"),
        exists_fn=has_camera_data("wiredMacAddress"),
    ),
    XSenseSensorEntityDescription(
        key="camera_sd_card_status",
        translation_key="camera_sd_card_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:sd",
        value_fn=data_value("sdCardFormatStatus"),
        exists_fn=has_camera_data("sdCardFormatStatus"),
    ),
    XSenseSensorEntityDescription(
        key="camera_sd_card_total",
        translation_key="camera_sd_card_total",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:sd",
        value_fn=data_value("sdCardTotal"),
        exists_fn=has_camera_data("sdCardTotal"),
    ),
    XSenseSensorEntityDescription(
        key="camera_sd_card_used",
        translation_key="camera_sd_card_used",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:sd",
        value_fn=data_value("sdCardUsed"),
        exists_fn=has_camera_data("sdCardUsed"),
    ),
    XSenseSensorEntityDescription(
        key="camera_activated_time",
        translation_key="camera_activated_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("activatedTime"),
        exists_fn=has_camera_data("activatedTime"),
    ),
    XSenseSensorEntityDescription(
        key="camera_offline_time",
        translation_key="camera_offline_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("offlineTime"),
        exists_fn=has_camera_data("offlineTime"),
    ),
    XSenseSensorEntityDescription(
        key="camera_thumbnail_time",
        translation_key="camera_thumbnail_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("thumbImgTime"),
        exists_fn=has_camera_data("thumbImgTime"),
    ),
    XSenseSensorEntityDescription(
        key="camera_dormancy_wake_time",
        translation_key="camera_dormancy_wake_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("deviceDormancyWakeTime"),
        exists_fn=has_camera_data("deviceDormancyWakeTime"),
    ),
    XSenseSensorEntityDescription(
        key="camera_dormancy_message",
        translation_key="camera_dormancy_message",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:sleep",
        value_fn=data_value("deviceDormancyMessage"),
        exists_fn=has_camera_data("deviceDormancyMessage"),
    ),
    XSenseSensorEntityDescription(
        key="camera_time_zone_area",
        translation_key="camera_time_zone_area",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-clock-outline",
        value_fn=data_value("timeZoneArea"),
        exists_fn=has_camera_data("timeZoneArea"),
    ),
    XSenseSensorEntityDescription(
        key="smoke_edition",
        translation_key="smoke_edition",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:smoke-detector-variant",
        value_fn=data_value("smokeEdition"),
        exists_fn=has_data("smokeEdition"),
    ),
    XSenseSensorEntityDescription(
        key="standard",
        translation_key="standard",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:certificate-outline",
        value_fn=co_alarm_standard,
        exists_fn=has_data("standard"),
    ),
    XSenseSensorEntityDescription(
        key="check_type",
        translation_key="check_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:checkbox-marked-circle-outline",
        value_fn=data_value("checkType"),
        exists_fn=has_data("checkType"),
    ),
    XSenseSensorEntityDescription(
        key="pir_interval",
        translation_key="pir_interval",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:timer-outline",
        value_fn=data_value("pirInterval"),
        exists_fn=has_data("pirInterval"),
    ),
    XSenseSensorEntityDescription(
        key="pir_sensitivity",
        translation_key="pir_sensitivity",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:tune-variant",
        value_fn=data_value("pirSensitivity"),
        exists_fn=has_data("pirSensitivity"),
    ),
    XSenseSensorEntityDescription(
        key="silence_time",
        translation_key="silence_time",
        icon="mdi:alarm-light-off",
        value_fn=data_value("silenceTime"),
        exists_fn=has_data("silenceTime"),
    ),
    XSenseSensorEntityDescription(
        key="temperature_mute_time",
        translation_key="temperature_mute_time",
        icon="mdi:thermometer-off",
        value_fn=data_value("tempMuteTime"),
        exists_fn=has_data("tempMuteTime"),
    ),
    XSenseSensorEntityDescription(
        key="water_mute_time",
        translation_key="water_mute_time",
        icon="mdi:water-off",
        value_fn=data_value("waterMuteTime"),
        exists_fn=has_data("waterMuteTime"),
    ),
    XSenseSensorEntityDescription(
        key="short_warning",
        translation_key="short_warning",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert-outline",
        value_fn=data_value("warnShort"),
        exists_fn=has_data("warnShort"),
    ),
    XSenseSensorEntityDescription(
        key="short_warning_co",
        translation_key="short_warning_co",
        native_unit_of_measurement=UNIT_PARTS_PER_MILLION,
        device_class=SensorDeviceClass.CO,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=data_value("warnShortCoPpm"),
        exists_fn=has_data("warnShortCoPpm"),
    ),
    XSenseSensorEntityDescription(
        key="long_warning",
        translation_key="long_warning",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert",
        value_fn=data_value("warnLong"),
        exists_fn=has_data("warnLong"),
    ),
    XSenseSensorEntityDescription(
        key="long_warning_co",
        translation_key="long_warning_co",
        native_unit_of_measurement=UNIT_PARTS_PER_MILLION,
        device_class=SensorDeviceClass.CO,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=data_value("warnLongCoPpm"),
        exists_fn=has_data("warnLongCoPpm"),
    ),
    XSenseSensorEntityDescription(
        key="alarm_occur",
        translation_key="alarm_occur",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alarm-light",
        value_fn=data_value("alarmOccur"),
        exists_fn=has_data("alarmOccur"),
    ),
    XSenseSensorEntityDescription(
        key="alarm_source",
        translation_key="alarm_source",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:source-branch",
        value_fn=data_value("alarmSource"),
        exists_fn=has_data("alarmSource"),
    ),
    XSenseSensorEntityDescription(
        key="re_alarm",
        translation_key="re_alarm",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alarm-light-outline",
        value_fn=data_value("reAlarm"),
        exists_fn=has_data("reAlarm"),
    ),
    XSenseSensorEntityDescription(
        key="time",
        translation_key="time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("time"),
        exists_fn=has_report_time,
    ),
    XSenseSensorEntityDescription(
        key="utc_time",
        translation_key="utc_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("utcTime"),
        exists_fn=has_data("utcTime"),
    ),
    XSenseSensorEntityDescription(
        key="test_time",
        translation_key="test_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=data_timestamp("testTime"),
        exists_fn=has_data("testTime"),
    ),
    XSenseSensorEntityDescription(
        key="last_self_test",
        translation_key="last_self_test",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:check-circle-outline",
        value_fn=self_test_result,
        exists_fn=has_self_test_report,
    ),
    XSenseSensorEntityDescription(
        key="last_self_test_time",
        translation_key="last_self_test_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=optional_data_timestamp("lastSelfTestTime"),
        exists_fn=has_self_test_report,
    ),
    XSenseSensorEntityDescription(
        key="timezone",
        translation_key="timezone",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-clock-outline",
        value_fn=data_value("timeZone"),
        exists_fn=has_data("timeZone"),
    ),
    XSenseSensorEntityDescription(
        key="zone_name",
        translation_key="zone_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-clock-outline",
        value_fn=optional_data_value("zoneName"),
        exists_fn=has_sbs50_management_data,
    ),
    XSenseSensorEntityDescription(
        key="location",
        translation_key="location",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-marker-outline",
        value_fn=data_value("location"),
        exists_fn=has_data("location"),
    ),
    XSenseSensorEntityDescription(
        key="color",
        translation_key="color",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:palette",
        value_fn=data_value("color"),
        exists_fn=has_data("color"),
    ),
    XSenseSensorEntityDescription(
        key="light_event",
        translation_key="light_event",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:lightbulb-alert-outline",
        value_fn=data_value("onEvent"),
        exists_fn=has_data("onEvent"),
    ),
    XSenseSensorEntityDescription(
        key="device_type",
        translation_key="device_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:shape-outline",
        value_fn=data_value("devType"),
        exists_fn=has_data("devType"),
    ),
    XSenseSensorEntityDescription(
        key="reported_device_type",
        translation_key="reported_device_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:shape-outline",
        value_fn=data_value("deviceType"),
        exists_fn=has_data("deviceType"),
    ),
    XSenseSensorEntityDescription(
        key="category",
        translation_key="category",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:shape",
        value_fn=data_value("category"),
        exists_fn=has_data("category"),
    ),
    XSenseSensorEntityDescription(
        key="safe_mode",
        translation_key="safe_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:shield-home",
        value_fn=optional_data_value("safeMode"),
        exists_fn=has_sbs50_management_data,
    ),
)

SENSORS = tuple(
    description
    for description in _ALL_SENSORS
    if description.key not in NON_ENTITY_DIAGNOSTIC_SENSOR_KEYS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the xsense sensor entry."""
    coordinator: XSenseDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    def _entities(should_add, discovery_devices) -> list[Device]:
        devices: list[Device] = []
        for station in coordinator_stations(coordinator).values():
            devices.extend(
                XSenseSensorEntity(coordinator, station, description)
                for description in SENSORS
                if should_add(station, description.key, description.exists_fn)
            )
        for dev in discovery_devices.values():
            devices.extend(
                XSenseSensorEntity(
                    coordinator, dev, description, station_id=device_station_id(dev)
                )
                for description in SENSORS
                if should_add(dev, description.key, description.exists_fn)
            )
        return devices

    setup_dynamic_entities(entry, coordinator, async_add_entities, _entities)


class XSenseSensorEntity(XSenseEntity, SensorEntity):
    """Representation of a xsense device."""

    entity_description: XSenseSensorEntityDescription
    _mqtt_child_state_only = True
    _mqtt_parent_availability_independent = True

    @property
    def available(self) -> bool:
        """Mark device_status unavailable when the device or station is offline."""
        if self.entity_description.key == "device_status":
            return self._current_entity_is_online()
        return super().available

    def __init__(
        self,
        coordinator: XSenseDataUpdateCoordinator,
        entity: Entity,
        entity_description: XSenseSensorEntityDescription,
        station_id: str | None = None,
    ) -> None:
        """Set up the instance."""
        self._station_id = station_id
        self.entity_description = entity_description
        self._attr_available = False  # This overrides the default

        super().__init__(coordinator, entity, station_id)

    @callback
    def _async_write_ha_state(self) -> None:
        """Measure the actual HA write during an opt-in MQTT debug capture."""
        timing = getattr(self.coordinator, "_mqtt_callback_timing", None)
        if timing is None or (probe := timing.state_write_probe) is None:
            super()._async_write_ha_state()
            return
        before = self.hass.states.get(self.entity_id) if self.hass is not None and self.entity_id else None
        reported = before.last_reported if before is not None else None
        scope = probe.begin()
        try:
            super()._async_write_ha_state()
        finally:
            if (sample := probe.finish(scope, self.entity_description.key)) is not None:
                after = self.hass.states.get(self.entity_id) if self.hass is not None and self.entity_id else None
                result = "no_state_update"
                if after is not None:
                    if after is not before:
                        result = "attributes_changed" if before is not None and before.state == after.state else "state_changed"
                    elif after.last_reported != reported:
                        result = "state_reported"
                sample["write_result"] = result
                timing.record_sensor_state_write(sample)

    def _mqtt_unreported_observation_is_current(self, current: Entity, station_fields: Collection[str]) -> bool:
        key = self.entity_description.key
        if self._station_id is None:
            fields = _AVAILABILITY_STATION_SENSOR_FIELDS.get(key)
            if fields is None or any(field in station_fields for field in fields):
                return False
        elif key not in _AVAILABILITY_CHILD_SCALAR_SENSORS and key not in _AVAILABILITY_CHILD_TIMESTAMP_SENSORS:
            return False
        value = self.entity_description.value_fn(current)
        if value is None:
            return self._mqtt_observation_state_is_published(ha_const.STATE_UNKNOWN)
        if key in _AVAILABILITY_CHILD_TIMESTAMP_SENSORS:
            return isinstance(value, datetime) and value.tzinfo is not None and (
                self._mqtt_observation_state_is_published(value.astimezone(UTC).isoformat(timespec="seconds"))
            )
        return type(value) in (str, int, float) and self._mqtt_observation_state_is_published(str(value))

    @property
    def native_value(self) -> str | int | float | datetime | None:
        """Return the state of the sensor."""
        device = self._current_entity()
        if device is None:
            return None

        return self.entity_description.value_fn(device)
