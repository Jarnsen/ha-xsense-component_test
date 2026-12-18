"""Admin-only migration endpoints using Home Assistant registry APIs."""

from __future__ import annotations

import asyncio
import hashlib
from copy import deepcopy
from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import (
    HomeAssistantView,
    StaticPathConfig,
    require_admin,
)
from homeassistant.config import AUTOMATION_CONFIG_PATH, async_hass_config_yaml, find_annotation
from homeassistant.core_config import DATA_CUSTOMIZE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import instance_id
from homeassistant.util.yaml import load_yaml

from .migration import (
    FORMAT,
    VERSION,
    MigrationError,
    settings,
)
from .migration_mode import EXPORT_ONLY, async_migration_notice

ENTITY_EXPORT_FIELDS = (
    "name", "icon", "area_id", "labels", "aliases", "device_class",
    "disabled_by", "hidden_by", "categories",
)
DEVICE_EXPORT_FIELDS = ("name_by_user", "area_id", "labels", "disabled_by")


def _json_value(value):
    if isinstance(value, (set, frozenset, tuple)):
        return sorted(value)
    return getattr(value, "value", value)


def _fields(item, fields):
    result = {name: _json_value(getattr(item, name, None)) for name in fields}
    # Parent/config-entry disablement is derived by Core. Restore the parent
    # preference rather than treating its effect as an entity customization.
    if result.get("disabled_by") in ("device", "config_entry"):
        result["disabled_by"] = None
    if "aliases" in result:
        computed = getattr(er, "COMPUTED_NAME", object())
        result["aliases"] = [None if value is computed else value for value in item.aliases]
    if "categories" in result:
        result["categories"] = dict(result["categories"] or {})
    return result


async def snapshot(hass, entry):
    """Snapshot one account without including its password or runtime tokens."""
    from .config_flow import _effective_options, _normalized_options

    instance = await instance_id.async_get(hass)
    for _attempt in range(3):
        original_options = deepcopy(_effective_options(entry))
        normalized = await hass.async_add_executor_job(_normalized_options, original_options)
        if original_options == _effective_options(entry):
            break
    else:
        raise MigrationError("Settings are changing; retry the export after configuration finishes")
    # No awaits below: metadata and registry customizations share one snapshot.
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    email = str(entry.data.get("email", "")).strip().casefold()
    if not email:
        raise MigrationError("The account has no stable login identity")
    exported_options = settings(normalized)
    exported_options.setdefault("local_mqtt_only", {})
    exported_options.setdefault("local_mqtt_stations", [])
    exported_options.setdefault("backup_panel_enabled", False)
    return {
        "format": FORMAT, "version": VERSION, "instance": instance, "title": entry.title,
        "account": hashlib.sha256(email.encode()).hexdigest(),
        # Validate exports made before the account fingerprint was decoupled
        # from the HA instance. Importers use this only for legacy files.
        "legacy_account": hashlib.sha256(f"{instance}:{email}".encode()).hexdigest(),
        "settings": exported_options,
        "preferences": {"pref_disable_new_entities": entry.pref_disable_new_entities,
                        "pref_disable_polling": entry.pref_disable_polling},
        "yaml_customizations": {
            item.entity_id: dict(hass.data[DATA_CUSTOMIZE].get(item.entity_id))
            for item in entities if DATA_CUSTOMIZE in hass.data
        },
        "entities": [dict(
            _fields(item, ENTITY_EXPORT_FIELDS), id=item.id, entity_id=item.entity_id,
            unique_id=item.unique_id, device_id=item.device_id,
            options={key: dict(value) for key, value in item.options.items()},
        ) for item in entities if item.platform == "xsense"],
        "devices": [dict(
            _fields(item, DEVICE_EXPORT_FIELDS), id=item.id,
            identifiers=sorted(item.identifiers),
        ) for item in devices],
    }


def _references(value, identifiers):
    """Include blueprint inputs and template references without rewriting them."""
    if isinstance(value, str):
        return any(identifier in value for identifier in identifiers)
    if isinstance(value, dict):
        return any(_references(key, identifiers) or _references(item, identifiers)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_references(item, identifiers) for item in value)
    return False


def _read_editable_automations(path):
    """Read the same file as Core's automation editor, once rather than per ID."""
    if not Path(path).is_file():
        return []
    loaded = load_yaml(path)
    if loaded is None:
        return []
    expected = Path(path).resolve()

    def local_nodes(value):
        if not isinstance(value, (dict, list)):
            return True
        annotation = find_annotation(value, [])
        if annotation and Path(annotation[0]).resolve() != expected:
            return False
        if isinstance(value, dict):
            for key, item in value.items():
                annotation = find_annotation(value, [key])
                if annotation and Path(annotation[0]).resolve() != expected:
                    return False
                if not local_nodes(item):
                    return False
            return True
        return all(local_nodes(item) for item in value)

    # Core's editor rewrites the entire file, not just the selected automation.
    # Any external include makes the whole file YAML-managed for this restore.
    return loaded if local_nodes(loaded) else []


def _automation_exports(config, editable, identifiers):
    if not isinstance(editable, list):
        raise MigrationError("The automation editor configuration is not a list")
    saved = {}
    for item in editable:
        if not isinstance(item, dict):
            raise MigrationError("An automation configuration is invalid")
        if identifier := item.get("id"):
            identifier = str(identifier)
            if identifier in saved:
                raise MigrationError("Duplicate automation IDs require review before export")
            saved[identifier] = item
    # Core merges packages and resolves includes before this point. Registry-only
    # stale entries are not configurations and must not prevent a valid export.
    candidates = list(editable)
    for key, value in config.items():
        if key.split(" ", 1)[0] == "automation":
            candidates.extend(value if isinstance(value, list) else [value])
    exported = {}
    yaml_exports = []
    for item in candidates:
        if not _references(item, identifiers):
            continue
        identifier = str(item.get("id", "")) if isinstance(item, dict) else ""
        if not identifier or saved.get(identifier) != item:
            if item not in yaml_exports:
                yaml_exports.append(deepcopy(item))
            continue
        exported[identifier] = {"id": identifier, "config": deepcopy(item)}
    return {"automations": list(exported.values()), "yaml_automations": yaml_exports}


async def export_snapshot(hass, entry):
    """Collect configuration without downloading registries or N YAML rereads."""
    try:
        config = await async_hass_config_yaml(hass)
        editable = await hass.async_add_executor_job(
            _read_editable_automations, hass.config.path(AUTOMATION_CONFIG_PATH)
        )
        source = await snapshot(hass, entry)
        identifiers = [item["id"] for item in source["devices"]]
        identifiers.extend(value for item in source["entities"]
                           for value in (item["id"], item["entity_id"]))
        source.update(await hass.async_add_executor_job(
            _automation_exports, config, editable, identifiers
        ))
        return source
    except (HomeAssistantError, OSError, ValueError) as error:
        if isinstance(error, MigrationError):
            raise
        raise MigrationError("Home Assistant configuration could not be read; check its YAML configuration") from error


class MigrationView(HomeAssistantView):
    """Export, preview, and restore account options; registry edits use WS APIs."""

    url = "/api/xsense/migration"
    name = "api:xsense:migration"

    def __init__(self, hass):
        self.hass = hass

    def _entry(self, identifier):
        entry = self.hass.config_entries.async_get_entry(identifier)
        if entry is None or entry.domain != "xsense":
            raise MigrationError("Select an X-Sense account")
        return entry

    @require_admin
    async def get(self, request):
        if identifier := request.query.get("entry_id"):
            try:
                return self.json(await export_snapshot(self.hass, self._entry(identifier)))
            except MigrationError as error:
                return self.json_message(str(error), 400)
        return self.json({"export_only": EXPORT_ONLY, "entries": [
            {"id": entry.entry_id, "title": entry.title,
             "account_label": str(entry.data.get("email", "")).strip() or entry.title}
            for entry in self.hass.config_entries.async_entries("xsense")
        ]})

async def async_register_migration(hass):
    """Register an admin migration panel without changing the live account."""
    async_migration_notice(hass)
    hass.http.register_view(MigrationView(hass))
    await hass.http.async_register_static_paths([
        StaticPathConfig("/xsense_migration_static", str(Path(__file__).parent / "frontend"), False),
    ])
    await async_refresh_backup_panel(hass)


async def async_refresh_backup_panel(hass):
    """Keep the direct route available; the option controls sidebar visibility."""
    data = hass.data.setdefault("xsense_backup", {})
    async with data.setdefault("lock", asyncio.Lock()):
        visible = EXPORT_ONLY or any(
            entry.options.get("backup_panel_enabled", False)
            for entry in hass.config_entries.async_entries("xsense")
        )
        if data.get("visible") == visible:
            return
        route = "xsense-migration" if EXPORT_ONLY else "xsense-backup"
        if "visible" in data:
            frontend.async_remove_panel(hass, route)
        await panel_custom.async_register_panel(
            hass=hass, frontend_url_path=route,
            webcomponent_name="xsense-migration-panel",
            sidebar_title=("X-Sense Migration" if EXPORT_ONLY else "X-Sense Backup") if visible else None,
            sidebar_icon="mdi:backup-restore",
            module_url="/xsense_migration_static/migration-panel.js",
            embed_iframe=False, require_admin=True,
        )
        data["visible"] = visible
