"""Versioned export metadata; never edits Marketplace storage."""

from __future__ import annotations

from copy import deepcopy

FORMAT = "xsense-migration"
VERSION = 1
OPTION_KEYS = frozenset({
    "backup_panel_enabled",
    "recording_cache_mode", "recording_media_sync_enabled",
    "recording_media_sync_hours", "recording_media_storage_path",
    "recording_cache_retention_days", "recording_cache_max_size_mb",
    "recording_notification_quality", "recording_media_days_order",
    "recording_media_clips_order", "local_mqtt_only", "local_mqtt_stations",
})


class MigrationError(ValueError):
    """The migration cannot proceed without risking existing configuration."""


def settings(options):
    """Export explicitly supported options only, never account credentials."""
    return deepcopy({key: value for key, value in options.items() if key in OPTION_KEYS})
