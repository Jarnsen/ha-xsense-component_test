# Moving to Wheemer/ha-xsense

Choose the path that matches your setup. Having cameras alone does not require
export/import. It is only needed if you customized X-Sense and want supported
customizations restored after deleting its Home Assistant config entry. Recording files and media caches are stored
separately on disk and are not included in the export; switching the HACS package
does not delete them. If you delete the config entry, the new entry rebuilds its
recording index; the export does not restore that index or guarantee every
existing cached clip is reattached. A full Home Assistant backup is still prudent.

## If you have not customized X-Sense

1. In HACS/Marketplace, remove the old Jarnsen repository's downloaded X-Sense
   package. Do **not** delete the X-Sense entry under **Settings > Devices &
   services**.
2. Add [Wheemer/ha-xsense](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Wheemer&repository=ha-xsense&category=integration) as a custom Integration repository.
3. Download the current release and restart Home Assistant. Keep the existing
   X-Sense config entry; its account, options, and entity registry remain attached
   to that entry. Check that devices and entities load.

## If you customized X-Sense

Examples include changed integration options, custom entity/device names, areas,
labels, disabled/hidden entities, YAML customizations, and automations that refer
to X-Sense devices or entities.

1. Make a full Home Assistant backup. Open the **Move X-Sense to its new
   repository** Repair. In **X-Sense Migration**, select each account and choose
   **Export**. Confirm the JSON file downloaded, keep it private, and repeat for
   every account.
2. Only after exporting, delete the old X-Sense entry and remove its Marketplace
   installation. Keep automations and YAML/package configuration files.
3. Install Wheemer/ha-xsense and sign in using the same X-Sense account. Wait for
   discovery, then open **Configure > Backup** in X-Sense.
4. Import the saved file, check the preview, and restore.

Custom entity IDs, registry customizations, integration settings and supported
automation references are restored by the destination importer. YAML customizations
remain in Home Assistant and are checked before import. Missing devices, ID
conflicts, changed automations and embedded internal IDs require review rather
than being overwritten. Scripts, dashboards and templates with internal device
IDs require manual review. Passwords, recordings and history are not exported.

Export includes registered disabled automations. Related package or other
non-editable YAML automations require manual review before export; keep their
source files. Restoration is not atomic: acknowledged changes can be rolled back,
but a request whose reply is lost must be checked before retrying.

The Repair does not disable working devices or alarms. Do not uninstall until
you have your export and full Home Assistant backup.
