"""APK 1420 local MQTT provisioning contract."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.components import mqtt as ha_mqtt
from homeassistant.config_entries import ConfigEntryState, OptionsFlowManager
from homeassistant.exceptions import HomeAssistantError
from test_audit_repairs import make_coordinator, make_station

from custom_components.xsense import coordinator as coordinator_module
from custom_components.xsense.config_flow import XSenseOptionsFlow
from custom_components.xsense.mqtt import XSenseMQTT
from custom_components.xsense.python_xsense import AsyncXSense
from custom_components.xsense.python_xsense.device import Device
from custom_components.xsense.python_xsense.exceptions import XSenseError


@pytest.mark.asyncio
async def test_local_mqtt_apk_payload():
    client = AsyncXSense.__new__(AsyncXSense)
    client.user_id_code = "account-code"
    client.do_thing = AsyncMock()
    station = SimpleNamespace(type="SBS50", sn="station")
    await client.configure_local_mqtt(
        station, enabled=True, host="192.168.1.10", port=1883,
        username="broker-user", password="secret",
    )
    target, topic, body = client.do_thing.call_args.args
    assert target is station
    assert topic == "2nd_haparam"
    desired = body["state"]["desired"]
    assert desired == {
        "shadow": "appHaParam", "stationSN": "station", "deviceSN": "station",
        "userId": "account-code", "userParam": "source=1", "haEnable": "1",
        "haIp": "192.168.1.10", "haMqttPort": "1883",
        "haUserName": "broker-user", "haPassword": "secret", "time": desired["time"],
    }
    assert len(desired["time"]) == 14


@pytest.mark.asyncio
async def test_local_mqtt_distinct_readback_shadows():
    client = AsyncXSense.__new__(AsyncXSense)
    client.get_thing = AsyncMock()
    station = SimpleNamespace(type="SBS50")
    await client.get_local_mqtt_settings(station)
    client.get_thing.assert_awaited_with(station, "2nd_haparamup")
    await client.get_local_mqtt_status(station)
    client.get_thing.assert_awaited_with(station, "2nd_halinkup")


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"enabled": "1"}, {"host": "broker.local"}, {"host": "::1"}, {"host": 123},
    {"port": 0}, {"port": 65536}, {"port": True},
    {"username": None}, {"password": None},
])
async def test_local_mqtt_invalid_input_never_writes(changes):
    client = AsyncXSense.__new__(AsyncXSense)
    client.user_id_code = "account-code"
    client.do_thing = AsyncMock()
    values = {"enabled": True, "host": "192.168.1.10", "port": 1883,
              "username": "user", "password": "secret"}
    values.update(changes)
    with pytest.raises(XSenseError):
        await client.configure_local_mqtt(SimpleNamespace(type="SBS50", sn="s"), **values)
    client.do_thing.assert_not_called()


@pytest.mark.asyncio
async def test_local_mqtt_other_models_rejected():
    client = AsyncXSense.__new__(AsyncXSense)
    client.get_thing = AsyncMock()
    client.do_thing = AsyncMock()
    station = SimpleNamespace(type="SSC0A", sn="camera")
    with pytest.raises(XSenseError):
        await client.get_local_mqtt_settings(station)
    with pytest.raises(XSenseError):
        await client.get_local_mqtt_status(station)
    with pytest.raises(XSenseError):
        await client.configure_local_mqtt(station, enabled=True, host="192.168.1.2",
                                         port=1883, username="u", password="p")
    client.get_thing.assert_not_called()
    client.do_thing.assert_not_called()


@pytest.fixture(autouse=True)
def connected_home_assistant_mqtt(monkeypatch):
    monkeypatch.setattr(ha_mqtt, "is_connected", lambda _hass: True)


def make_flow(*, enabled=False, station_endpoint=None):
    entry = SimpleNamespace(entry_id="local", options={"existing": "kept"})
    client = SimpleNamespace(configure_local_mqtt=AsyncMock())
    station = SimpleNamespace(type="SBS50", sn="s", name="Base")
    coordinator = SimpleNamespace(async_configure_local_mqtt=client.configure_local_mqtt,
                                  async_local_mqtt_configuration=AsyncMock(return_value=(
                                      (enabled, station_endpoint) if enabled is not None else None
                                  )),
                                  data={"stations": {"s": station}, "devices": {}})
    flow = XSenseOptionsFlow(entry)
    flow.hass = SimpleNamespace(data={"xsense": {"local": coordinator}})
    return flow, entry, client, coordinator


@pytest.mark.asyncio
async def test_local_mqtt_form_and_success_do_not_store_credentials():
    flow, entry, client, _ = make_flow()
    form = await flow.async_step_local_mqtt()
    assert form["data_schema"]({"station": "s"}) == {"station": "s", "change_broker": False}
    form = await flow.async_step_local_mqtt({"station": "s"})
    assert form["step_id"] == "local_mqtt_broker"
    values = form["data_schema"]({
        "host": "192.168.1.2", "port": 1883, "username": "user", "password": "secret"})
    result = await flow.async_step_local_mqtt_broker(values)
    assert result["step_id"] == "local_mqtt_done"
    assert "secret" not in repr(result)
    assert entry.options == {"existing": "kept"}
    assert client.configure_local_mqtt.await_args.kwargs["enabled"] is True
    assert (await flow.async_step_local_mqtt_done({}))["type"] == "abort"


@pytest.mark.asyncio
async def test_local_mqtt_matching_broker_skips_form_without_reading_credentials():
    flow, entry, client, coordinator = make_flow(enabled=True, station_endpoint=("192.168.1.9", 1883))

    class NonsecretSettings(dict):
        def get(self, key, default=None):
            assert key not in {"username", "password"}
            return super().get(key, default)

    set_ha_broker(flow, data=NonsecretSettings(broker="192.168.1.9", port=1883, password="secret"))
    result = await flow.async_step_local_mqtt({"station": "s"})
    assert result["reason"] == "local_mqtt_existing"
    coordinator.async_local_mqtt_configuration.assert_awaited_once_with(coordinator.data["stations"]["s"])
    client.configure_local_mqtt.assert_not_awaited()
    assert entry.options == {"existing": "kept"}


def set_ha_broker(flow, *, data):
    flow.hass.config_entries = SimpleNamespace(async_entries=Mock(return_value=[
        SimpleNamespace(state=ConfigEntryState.LOADED, data=data, options={}),
    ]))


async def open_options_step(flow, entry, step):
    manager = OptionsFlowManager(flow.hass)
    manager.async_create_flow = AsyncMock(return_value=flow)
    initial = await manager.async_init(entry.entry_id, context={"source": "init"})
    flow_id = initial["flow_id"]
    result = await manager.async_configure(flow_id, {"next_step_id": step})
    return manager, flow_id, result


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_endpoint", [("192.168.1.9", 1883), None])
@pytest.mark.parametrize("choice", ["local_mqtt_existing", "local_mqtt_broker"])
async def test_options_manager_accepts_unverifiable_broker_menu(saved_endpoint, choice):
    flow, entry, client, _ = make_flow(enabled=True, station_endpoint=saved_endpoint)
    set_ha_broker(flow, data={"broker": "core-mosquitto", "port": 1883})
    manager, flow_id, form = await open_options_step(flow, entry, "local_mqtt")
    assert form["step_id"] == "local_mqtt"
    menu = await manager.async_configure(flow_id, {"station": "s"})
    assert menu["step_id"] == "local_mqtt_path"
    assert menu["menu_options"] == ["local_mqtt_existing", "local_mqtt_broker"]
    assert (await manager.async_configure(flow_id))["step_id"] == "local_mqtt_path"
    result = await manager.async_configure(flow_id, {"next_step_id": choice})
    if choice == "local_mqtt_existing":
        assert result["reason"] == "local_mqtt_existing"
    else:
        assert result["step_id"] == "local_mqtt_broker"
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
async def test_options_manager_explicit_reconfigure_does_not_read_saved_broker():
    flow, entry, client, coordinator = make_flow(enabled=True, station_endpoint=("192.168.1.9", 1883))
    set_ha_broker(flow, data={"broker": "192.168.1.9", "port": 1883})
    manager, flow_id, _ = await open_options_step(flow, entry, "local_mqtt")
    broker = await manager.async_configure(flow_id, {"station": "s", "change_broker": True})
    assert broker["step_id"] == "local_mqtt_broker"
    coordinator.async_local_mqtt_configuration.assert_not_awaited()
    client.configure_local_mqtt.assert_not_awaited()

    values = {"host": "192.168.1.9", "port": 1883, "username": "broker", "password": "test-only"}
    result = await manager.async_configure(flow_id, values)
    assert result["step_id"] == "local_mqtt_done"
    client.configure_local_mqtt.assert_awaited_once()
    assert (await manager.async_configure(flow_id, {}))["reason"] == "local_mqtt_configured"
    assert entry.options == {"existing": "kept"}
    assert "test-only" not in repr(result)


@pytest.mark.asyncio
async def test_options_manager_broker_disconnect_before_submit_does_not_save(monkeypatch):
    flow, entry, client, _ = make_flow(enabled=False)
    manager, flow_id, _ = await open_options_step(flow, entry, "local_mqtt")
    broker = await manager.async_configure(flow_id, {"station": "s"})
    assert broker["step_id"] == "local_mqtt_broker"
    monkeypatch.setattr(ha_mqtt, "is_connected", lambda _hass: False)
    values = {"host": "192.168.1.9", "port": 1883, "username": "broker", "password": "test-only"}
    result = await manager.async_configure(flow_id, values)
    assert result["reason"] == "local_mqtt_unavailable"
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
async def test_options_manager_matching_broker_never_opens_credentials_form():
    flow, entry, client, _ = make_flow(enabled=True, station_endpoint=("192.168.1.9", 1883))
    set_ha_broker(flow, data={"broker": "192.168.1.9", "port": 1883})
    manager, flow_id, _ = await open_options_step(flow, entry, "local_mqtt")
    result = await manager.async_configure(flow_id, {"station": "s"})
    assert result["reason"] == "local_mqtt_existing"
    assert entry.options == {"existing": "kept"}
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["XC01-M", "XP0A-MR"])
async def test_options_manager_can_enable_and_disable_detector_transport(model):
    flow, entry, client, coordinator = make_flow()
    entry.data = {}
    station = make_station("1234ABCD")
    device = Device(station, deviceId="detector", deviceSn="00000001", deviceType=model)
    coordinator.data["devices"] = {"detector": device}
    flow.hass.config_entries = SimpleNamespace(
        async_get_entry=lambda _: entry,
        async_get_known_entry=lambda _: entry,
        async_update_entry=lambda current, *, options: setattr(current, "options", options) or True,
    )
    for enabled in (True, False):
        manager, flow_id, detector_form = await open_options_step(flow, entry, "local_mqtt_device")
        assert detector_form["step_id"] == "local_mqtt_device"
        transport = await manager.async_configure(flow_id, {"device": "1234abcd:00000001"})
        assert transport["step_id"] == "local_mqtt_transport"
        result = await manager.async_configure(flow_id, {"local_only": enabled})
        assert result["type"] == "create_entry"
        saved = entry.options["local_mqtt_only"]
        if enabled:
            assert saved["1234abcd:00000001"]["model"] == model
        else:
            assert saved == {}
        assert entry.options["existing"] == "kept"
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_broker", [("192.168.1.30", 1883), ("192.168.1.9", 1884)])
async def test_local_mqtt_different_saved_address_or_port_opens_broker_form(saved_broker):
    flow, _, client, _ = make_flow(enabled=True, station_endpoint=saved_broker)
    set_ha_broker(flow, data={"broker": "192.168.1.9", "port": 1883})
    form = await flow.async_step_local_mqtt({"station": "s"})
    assert form["step_id"] == "local_mqtt_broker"
    assert _broker_form_suggestions(form) == {"host": "192.168.1.9", "port": 1883}
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("ha_host", "saved_broker"), [
    ("core-mosquitto", ("192.168.1.9", 1883)),
    ("192.168.1.9", None),
])
async def test_local_mqtt_enabled_with_unverifiable_endpoint_requires_confirmation(ha_host, saved_broker):
    flow, _, client, _ = make_flow(enabled=True, station_endpoint=saved_broker)
    set_ha_broker(flow, data={"broker": ha_host, "port": 1883})
    response = await flow.async_step_local_mqtt({"station": "s"})
    assert response["menu_options"] == ["local_mqtt_existing", "local_mqtt_broker"]
    assert (await flow.async_step_local_mqtt_existing())["reason"] == "local_mqtt_existing"
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_mqtt_unknown_offers_choice_without_showing_credentials():
    flow, _, client, _ = make_flow(enabled=None)
    result = await flow.async_step_local_mqtt({"station": "s"})
    assert result["menu_options"] == ["local_mqtt_existing", "local_mqtt_broker"]
    assert (await flow.async_step_local_mqtt_existing())["reason"] == "local_mqtt_existing"
    client.configure_local_mqtt.assert_not_awaited()


def _broker_form_suggestions(form):
    return {
        key.schema: key.description["suggested_value"]
        for key in form["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reconfigure", [False, True])
async def test_local_mqtt_prefills_just_the_lan_endpoint(reconfigure):
    flow, _, client, _ = make_flow(enabled=reconfigure)

    class NonsecretSettings(dict):
        def get(self, key, default=None):
            assert key not in {"username", "password"}
            return super().get(key, default)

    flow.hass.config_entries = SimpleNamespace(async_entries=Mock(return_value=[
        SimpleNamespace(
            state=ConfigEntryState.LOADED,
            data=NonsecretSettings(broker="192.168.1.9", port=1883, username="private", password="secret"),
            options=NonsecretSettings(port=1885),
        ),
    ]))
    form = await flow.async_step_local_mqtt({"station": "s", "change_broker": reconfigure})
    assert form["step_id"] == "local_mqtt_broker"
    assert _broker_form_suggestions(form) == {"host": "192.168.1.9", "port": 1885}
    flow.hass.config_entries.async_entries.assert_called_once_with("mqtt")
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "options"), [
    ("core-mosquitto", {}),
    ("127.0.0.1", {}),
    ("8.8.8.8", {}),
    ("192.0.2.10", {}),
    ("fe80::1", {}),
    ("192.168.1.9", {"transport": "websockets"}),
    ("192.168.1.9", {"certificate": "auto"}),
])
async def test_local_mqtt_does_not_suggest_unusable_endpoints(host, options):
    flow, _, _, _ = make_flow()
    flow.hass.config_entries = SimpleNamespace(async_entries=Mock(return_value=[
        SimpleNamespace(
            state=ConfigEntryState.LOADED, data={"broker": host, "port": 1884}, options=options,
        ),
    ]))
    form = await flow.async_step_local_mqtt({"station": "s"})
    assert form["step_id"] == "local_mqtt_broker"
    assert _broker_form_suggestions(form) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["core-mosquitto", "mqtt://192.168.1.2", "2001:db8::1"])
async def test_local_mqtt_non_ipv4_address_fails_before_station_write(host):
    flow, _, client, _ = make_flow()
    await flow.async_step_local_mqtt({"station": "s"})
    form = await flow.async_step_local_mqtt_broker({
        "host": host, "port": 1883, "username": "broker", "password": "secret",
    })
    assert form["errors"] == {"host": "local_mqtt_invalid_host"}
    assert _broker_form_suggestions(form) == {"host": host, "port": 1883}
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_mqtt_disconnected_does_not_read_or_write_station(monkeypatch):
    flow, _, client, coordinator = make_flow()
    monkeypatch.setattr(ha_mqtt, "is_connected", lambda _hass: False)
    result = await flow.async_step_local_mqtt({"station": "s"})
    assert result["errors"] == {"base": "local_mqtt_unavailable"}
    coordinator.async_local_mqtt_configuration.assert_not_awaited()
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_mqtt_replaced_station_cannot_receive_broker_credentials():
    flow, _, client, coordinator = make_flow()
    await flow.async_step_local_mqtt({"station": "s"})
    coordinator.data["stations"]["s"] = SimpleNamespace(type="SBS50", sn="other", name="Replacement")
    result = await flow.async_step_local_mqtt_broker({
        "host": "192.168.1.2", "port": 1883, "username": "user", "password": "secret",
    })
    assert result["step_id"] == "local_mqtt"
    client.configure_local_mqtt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [XSenseError("secret"), TimeoutError("secret"), aiohttp.ClientError("secret"), HomeAssistantError("secret")])
async def test_local_mqtt_failed_write_stays_in_form_without_secrets(failure, caplog):
    flow, entry, client, _ = make_flow()
    client.configure_local_mqtt.side_effect = failure
    caplog.set_level("DEBUG")
    await flow.async_step_local_mqtt({"station": "s"})
    result = await flow.async_step_local_mqtt_broker({
        "host": "192.168.1.2", "port": 1883, "username": "user", "password": "secret"})
    assert result["errors"] == {"base": "local_mqtt_failed"}
    assert _broker_form_suggestions(result) == {"host": "192.168.1.2", "port": 1883}
    assert "secret" not in repr(result)
    assert "SBS50 broker provisioning did not complete" in caplog.text
    assert "secret" not in caplog.text
    assert entry.options == {"existing": "kept"}


@pytest.mark.asyncio
async def test_local_mqtt_removed_station_does_not_write():
    flow, _, client, _ = make_flow()
    result = await flow.async_step_local_mqtt({"station": "removed"})
    assert result["errors"] == {"station": "local_mqtt_failed"}
    client.configure_local_mqtt.assert_not_called()


@pytest.mark.asyncio
async def test_local_mqtt_menu_preserves_recording_options():
    flow, _, _, coordinator = make_flow()
    coordinator.data["devices"]["camera"] = SimpleNamespace(type="SSC0A")
    menu = await flow.async_step_init()
    assert menu["menu_options"] == ["recordings", "local_mqtt"]
    assert (await flow.async_step_recordings())["step_id"] == "init"


@pytest.mark.asyncio
async def test_local_mqtt_missing_inventory_aborts():
    flow, _, _, coordinator = make_flow()
    coordinator.data["stations"].clear()
    assert (await flow.async_step_local_mqtt())["reason"] == "no_options"


@pytest.mark.asyncio
async def test_local_mqtt_old_firmware_never_writes():
    client = AsyncXSense.__new__(AsyncXSense)
    client.do_thing = AsyncMock()
    with pytest.raises(XSenseError, match="firmware"):
        await client.configure_local_mqtt(
            SimpleNamespace(type="SBS50", data={"sw": "v1.6.9"}),
            enabled=True, host="192.168.1.2", port=1883, username="u", password="p",
        )
    client.do_thing.assert_not_called()


@pytest.mark.asyncio
async def test_local_mqtt_requires_account_identity():
    client = AsyncXSense.__new__(AsyncXSense)
    client.user_id_code = None
    client.do_thing = AsyncMock()
    with pytest.raises(XSenseError, match="user ID"):
        await client.configure_local_mqtt(
            SimpleNamespace(type="SBS50", sn="s"), enabled=True,
            host="192.168.1.2", port=1883, username="u", password="p",
        )
    client.do_thing.assert_not_called()


@pytest.mark.asyncio
async def test_local_mqtt_reload_during_configuration_returns_form():
    flow, _, client, _ = make_flow()
    await flow.async_step_local_mqtt({"station": "s"})
    original = flow._local_mqtt_stations()
    flow._local_mqtt_stations = lambda: original
    flow.hass.data["xsense"].clear()
    result = await flow.async_step_local_mqtt_broker({
        "host": "192.168.1.2", "port": 1883, "username": "user", "password": "secret"})
    assert result["errors"] == {"base": "local_mqtt_failed"}
    client.configure_local_mqtt.assert_not_called()


def make_provisioning_coordinator():
    station = make_station("1234ABCD")
    coordinator = make_coordinator(station)
    coordinator.mqtt_servers[station.house.mqtt_server] = SimpleNamespace(
        connected=True, async_subscribe=AsyncMock(return_value=Mock()),
    )
    coordinator._pending_local_mqtt_reports = {}
    coordinator._async_notify_mqtt_station = Mock()
    return coordinator, station


_BROKER_SETTINGS = {
    "enabled": True, "host": "192.168.1.2", "port": 1883,
    "username": "broker", "password": "test-secret",
}


@pytest.mark.parametrize(("report", "expected"), [
    ({
        "haEnable": "1", "haIp": "192.168.1.9", "haMqttPort": "1883", "haPassword": "must-not-escape",
    }, (True, ("192.168.1.9", 1883))),
    ({"haEnable": "1", "haIp": "192.168.1.9", "haMqttPort": "1_883"}, (True, None)),
    ({"haEnable": "1", "haIp": "broker.local", "haMqttPort": "1883"}, (True, None)),
    ({"haEnable": "1", "haIp": "192.168.1.9", "haMqttPort": "65536"}, (True, None)),
    ({"haEnable": "0"}, (False, None)),
    ({"linkStatus": "0"}, None),
    (None, None),
])
async def test_local_mqtt_setup_read_returns_only_the_enable_flag_and_endpoint(report, expected):
    coordinator, station = make_provisioning_coordinator()
    coordinator.xsense.get_local_mqtt_settings = AsyncMock(
        return_value={"state": {"reported": report}}
    )
    coordinator.xsense.configure_local_mqtt = AsyncMock()

    assert await coordinator.async_local_mqtt_configuration(station) == expected
    coordinator.xsense.get_local_mqtt_settings.assert_awaited_once_with(station)
    coordinator.xsense.configure_local_mqtt.assert_not_awaited()


async def test_local_mqtt_waits_for_matching_station_receipt_and_isolates_reports():
    coordinator, station = make_provisioning_coordinator()
    posted = asyncio.Event()
    async def send(*_args, **_kwargs):
        posted.set()
        return {}
    coordinator.xsense.configure_local_mqtt = AsyncMock(side_effect=send)
    transport = XSenseMQTT(
        SimpleNamespace(loop=asyncio.get_running_loop()),
        SimpleNamespace(title="Local MQTT test"), SimpleNamespace(client=Mock()),
    )
    transport.on_data = coordinator.async_event_received
    pending = asyncio.create_task(coordinator.async_configure_local_mqtt(station, **_BROKER_SETTINGS))
    station.set_data({"alarmStatus": "1"})
    station.has_alarm = True
    initial = station.data.copy()
    topic = f"$aws/things/{station.shadow_name}/shadow/name"
    def report(shadow, *, retain=False, **values):
        transport._async_mqtt_on_message(
            None, None, SimpleNamespace(
                topic=f"{topic}/{shadow}/update",
                payload=json.dumps({"state": {"reported": values}}).encode(), retain=retain,
            ),
        )

    try:
        await asyncio.wait_for(posted.wait(), 1)
        report("2nd_haparamup", retain=True, stationSN=station.sn, haEnable="1")
        await asyncio.sleep(0)
        assert not pending.done()
        for shadow, values in (
            ("2nd_halinkup", {"stationSN": station.sn, "linkStatus": "0"}),
            ("2nd_haparamup", {"stationSN": "other"}),
            ("2nd_haparamup", {"stationSN": station.sn}),
            ("2nd_haparamup", {"stationSN": station.sn, "time": "20200101000000"}),
            ("2nd_haparamup", {"stationSN": station.sn, "haEnable": "0"}),
        ):
            report(shadow, **values)
            await asyncio.sleep(0)
            assert not pending.done()
        report("2nd_haparamup", stationSN=station.sn, haEnable="1",
               time=coordinator.xsense.configure_local_mqtt.await_args.kwargs["request_time"],
               haPassword=_BROKER_SETTINGS["password"])
        await asyncio.wait_for(pending, 1)
        assert station.data == initial
        assert station.has_alarm is True
        coordinator._async_notify_mqtt_station.assert_not_called()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert not coordinator._pending_local_mqtt_reports


@pytest.mark.parametrize("code", [None, 403])
async def test_local_mqtt_cleans_up_timeout_or_rejected_write(monkeypatch, code):
    coordinator, station = make_provisioning_coordinator()
    monkeypatch.setattr(coordinator_module, "_LOCAL_MQTT_CONFIRM_TIMEOUT", 0.02)
    coordinator.xsense.configure_local_mqtt = AsyncMock(return_value={"code": code})
    with pytest.raises(HomeAssistantError, match="did not confirm|rejected"):
        await coordinator.async_configure_local_mqtt(station, **_BROKER_SETTINGS)
    assert not coordinator._pending_local_mqtt_reports


async def test_local_mqtt_offline_does_not_send_unconfirmable_write():
    coordinator, station = make_provisioning_coordinator()
    coordinator.xsense.configure_local_mqtt = AsyncMock()
    coordinator.mqtt_servers.clear()
    with pytest.raises(HomeAssistantError, match="connected X-Sense cloud session"):
        await coordinator.async_configure_local_mqtt(station, **_BROKER_SETTINGS)
    coordinator.xsense.configure_local_mqtt.assert_not_awaited()


async def test_local_mqtt_does_not_write_before_report_subscription_is_ready():
    coordinator, station = make_provisioning_coordinator()
    mqtt = coordinator.mqtt_servers[station.house.mqtt_server]
    mqtt.async_subscribe.side_effect = HomeAssistantError("MQTT SUBACK rejected")
    coordinator.xsense.configure_local_mqtt = AsyncMock()
    with pytest.raises(HomeAssistantError, match="SUBACK rejected"):
        await coordinator.async_configure_local_mqtt(station, **_BROKER_SETTINGS)
    coordinator.xsense.configure_local_mqtt.assert_not_awaited()
    assert not coordinator._pending_local_mqtt_reports
