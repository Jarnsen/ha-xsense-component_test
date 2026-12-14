# Moving to Wheemer/ha-xsense

The migration Repair opens **X-Sense Migration**. This upstream version exports
settings only; it cannot import or modify Marketplace ownership.

1. Make a full Home Assistant backup.
2. Open the Repair link, select the X-Sense account, and choose **Export**.
3. Confirm the JSON file downloaded. Keep it private, and repeat for every account.
4. Remove the old integration and its Marketplace installation. Keep automations,
   scripts, dashboards, and YAML configuration files.
5. Install Wheemer/ha-xsense and sign in using the same X-Sense account.
6. Wait for discovery, then open **Configure > Backup** in X-Sense.
7. Import the saved file, check the preview, and restore.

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
