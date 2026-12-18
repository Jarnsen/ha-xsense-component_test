"""YAML automations are exported for validation, never as editor writes."""

from copy import deepcopy

import pytest

from custom_components.xsense.migration import VERSION
from custom_components.xsense.migration_http import _automation_exports, _read_editable_automations
from homeassistant.util.yaml import load_yaml


@pytest.mark.parametrize("automation", [
    {"alias": "No ID", "triggers": [{"entity_id": "sensor.saved"}]},
    {"id": "package", "use_blueprint": {"input": {"device": "old-device"}}},
    {"id": "package", "actions": [{"entity_id": "old-registry"}]},
    {"id": "template", "conditions": [{"value_template": "{{ states('sensor.saved') }}"}]},
    {"id": "mapping", "variables": {"old-device": "selected"}},
])
def test_yaml_exports_never_require_an_editor_id_or_modify_configuration(automation):
    config = {"automation package": [automation]}
    before = deepcopy(config)
    result = _automation_exports(config, [], ["sensor.saved", "old-device", "old-registry"])
    assert result == {"automations": [], "yaml_automations": [automation]}
    assert config == before
    assert result["yaml_automations"][0] is not automation
    assert VERSION == 2  # Old importers must reject files with new safety metadata.


def test_editor_automations_stay_separate_from_related_packages():
    editor = {"id": "editable", "actions": [{"entity_id": "sensor.saved"}]}
    package = {"id": "package", "actions": [{"entity_id": "sensor.saved"}]}
    result = _automation_exports({"automation": [editor], "automation extra": [package]},
                                 [editor], ["sensor.saved"])
    assert result["automations"] == [{"id": "editable", "config": editor}]
    assert result["yaml_automations"] == [package]


def test_unrelated_yaml_and_duplicate_merged_records_are_not_exported_twice():
    package = {"actions": [{"entity_id": "sensor.saved"}]}
    result = _automation_exports({"automation": [package, package, {"entity_id": "light.other"}]},
                                 [], ["sensor.saved"])
    assert result == {"automations": [], "yaml_automations": [package]}


@pytest.mark.parametrize("kind", ["root", "mixed", "actions", "directory"])
def test_includes_never_become_automation_editor_writes(tmp_path, kind):
    included = tmp_path / "included.yaml"
    included.write_text("- id: external\n  actions:\n    - entity_id: sensor.saved\n")
    external_item = tmp_path / "item.yaml"
    external_item.write_text("id: external\nactions:\n  - entity_id: sensor.saved\n")
    actions = tmp_path / "actions.yaml"
    actions.write_text("- entity_id: sensor.saved\n")
    directory = tmp_path / "automation_parts"
    directory.mkdir()
    (directory / "a.yaml").write_text(included.read_text())
    root = tmp_path / "automations.yaml"
    root.write_text({
        "root": "!include included.yaml\n",
        "mixed": "- !include item.yaml\n- id: local\n  actions:\n    - entity_id: sensor.saved\n",
        "actions": "- id: local\n  actions: !include actions.yaml\n",
        "directory": "!include_dir_merge_list automation_parts\n",
    }[kind])
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.yaml")}
    editable = _read_editable_automations(root)
    assert editable == []
    result = _automation_exports({"automation": load_yaml(root)}, editable, ["sensor.saved"])
    assert result["automations"] == []
    assert result["yaml_automations"]
    assert all(path.read_bytes() == content for path, content in before.items())


def test_plain_automation_editor_file_remains_editable(tmp_path):
    root = tmp_path / "automations.yaml"
    root.write_text("- id: editable\n  actions:\n    - entity_id: sensor.saved\n")
    editable = _read_editable_automations(root)
    result = _automation_exports({"automation": load_yaml(root)}, editable, ["sensor.saved"])
    assert [item["id"] for item in result["automations"]] == ["editable"]
    assert result["yaml_automations"] == []


def test_empty_automation_file_does_not_block_export(tmp_path):
    root = tmp_path / "automations.yaml"
    root.write_text("")
    assert _read_editable_automations(root) == []
