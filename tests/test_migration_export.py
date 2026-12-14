"""The upstream migration version remains a read-only exporter."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.xsense import migration_http, migration_mode


@pytest.mark.asyncio
async def test_upstream_import_endpoint_rejects_all_writes():
    view = migration_http.MigrationView(SimpleNamespace())
    response = await view.post({"hass_user": SimpleNamespace(is_admin=True)})
    assert response.status == 403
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
