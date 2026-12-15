"""The upstream migration version remains a read-only exporter."""

from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.xsense import migration_http, migration_mode


def test_upstream_view_exposes_no_import_endpoint():
    view = migration_http.MigrationView(SimpleNamespace())
    assert not hasattr(view, "post")
    assert migration_mode.EXPORT_ONLY is True


def test_upstream_repair_is_persistent_and_does_not_disable_devices(monkeypatch):
    create = Mock()
    monkeypatch.setattr(migration_mode.ir, "async_create_issue", create)
    hass = SimpleNamespace()
    migration_mode.async_migration_notice(hass)
    args, kwargs = create.call_args
    assert args == (hass, "xsense", "repository_migration")
    assert kwargs["is_persistent"] is True
    assert kwargs["severity"] == migration_mode.ir.IssueSeverity.WARNING
    assert kwargs["translation_placeholders"]["migration_url"] == "/xsense-migration"
