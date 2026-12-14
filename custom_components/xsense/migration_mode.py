"""Read-only exporter and migration repair for the original repository."""

from homeassistant.helpers import issue_registry as ir

EXPORT_ONLY = True


def async_migration_notice(hass):
    """Keep the migration notice visible without interfering with alarms."""
    ir.async_create_issue(
        hass, "xsense", "repository_migration", is_fixable=False,
        is_persistent=True, severity=ir.IssueSeverity.WARNING,
        translation_key="repository_migration",
        translation_placeholders={"migration_url": "/xsense-migration"},
        learn_more_url="https://github.com/Wheemer/ha-xsense",
    )
