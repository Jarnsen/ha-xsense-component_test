"""Export reads actual configuration once; stale registry records are not configs."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.xsense import migration_http as module


@pytest.mark.asyncio
async def test_export_fingerprint_is_normalized_email_only(monkeypatch):
    from hashlib import sha256

    entry = SimpleNamespace(entry_id="entry", title="X-Sense",
                            data={"email": "  Person@Example.COM "}, options={},
                            pref_disable_new_entities=False, pref_disable_polling=False)
    monkeypatch.setattr(module.instance_id, "async_get", AsyncMock(return_value="volatile-ha-id"))
    monkeypatch.setattr(module.er, "async_get", lambda hass: None)
    monkeypatch.setattr(module.dr, "async_get", lambda hass: None)
    monkeypatch.setattr(module.er, "async_entries_for_config_entry", lambda *args: [])
    monkeypatch.setattr(module.dr, "async_entries_for_config_entry", lambda *args: [])

    async def execute(function, *args):
        return function(*args)

    result = await module.snapshot(SimpleNamespace(data={}, async_add_executor_job=execute), entry)
    assert result["account"] == sha256(b"person@example.com").hexdigest()
    assert result["legacy_account"] == sha256(b"volatile-ha-id:person@example.com").hexdigest()


@pytest.mark.asyncio
async def test_account_label_uses_email_without_changing_title():
    entry = SimpleNamespace(entry_id="account", title="X-Sense Account",
                            data={"email": "person@example.com", "password": "never-export"})
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda domain: [entry]))
    class Request(dict):
        query = {}
    response = await module.MigrationView(hass).get(Request(hass_user=SimpleNamespace(is_admin=True)))
    data = json.loads(response.text)
    assert data["entries"] == [{"id": "account", "title": "X-Sense Account",
                                "account_label": "person@example.com"}]
    assert "never-export" not in response.text


def test_saved_disabled_and_blueprint_automations_are_included_once():
    items = [{"id": "disabled", "triggers": [{"entity_id": "sensor.smoke"}]},
             {"id": "blueprint", "use_blueprint": {"input": {"device": "old-device"}}}]
    result = module._automation_exports({"automation": items}, items, ["sensor.smoke", "old-device"])
    assert [item["id"] for item in result["automations"]] == ["disabled", "blueprint"]
    assert result["yaml_automations"] == []


def test_unrelated_package_is_not_fatal_but_related_package_is_not_omitted():
    config = {"automation package": [{"id": "package", "actions": [{"entity_id": "light.kitchen"}]}]}
    assert module._automation_exports(config, [], ["sensor.smoke"]) == {"automations": [], "yaml_automations": []}
    config["automation package"][0]["actions"][0]["entity_id"] = "sensor.smoke"
    result = module._automation_exports(config, [], ["sensor.smoke"])
    assert result["automations"] == []
    assert result["yaml_automations"] == config["automation package"]


@pytest.mark.asyncio
async def test_export_ignores_stale_automation_states_and_reads_yaml_once(monkeypatch):
    items = [{"id": str(i), "triggers": [{"entity_id": "light.kitchen"}]} for i in range(400)]
    items.append({"id": "smoke", "triggers": [{"entity_id": "sensor.smoke"}]})
    loader = AsyncMock(return_value={"automation": items})
    monkeypatch.setattr(module, "async_hass_config_yaml", loader)
    reads = []
    def read(path):
        reads.append(path)
        return items
    monkeypatch.setattr(module, "_read_editable_automations", read)
    monkeypatch.setattr(module, "snapshot", AsyncMock(return_value={
        "devices": [{"id": "device"}], "entities": [{"id": "registry", "entity_id": "sensor.smoke"}]}))
    async def execute(function, *args):
        return function(*args)
    hass = SimpleNamespace(config=SimpleNamespace(path=lambda name:name), async_add_executor_job=execute)
    result = await module.export_snapshot(hass, object())
    assert [item["id"] for item in result["automations"]] == ["smoke"]
    loader.assert_awaited_once()
    assert reads == ["automations.yaml"]
