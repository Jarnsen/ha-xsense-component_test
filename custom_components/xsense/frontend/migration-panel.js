/* Migration uses the authenticated frontend APIs, never Marketplace storage. */
export function stable(value) {
  if (Array.isArray(value)) return `[${value.map(stable).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map(k => `${JSON.stringify(k)}:${stable(value[k])}`).join(",")}}`;
  return JSON.stringify(value);
}

export function references(value, ids) {
  if (typeof value === "string") return ids.some(id => value.includes(id));
  if (Array.isArray(value)) return value.some(item => references(item, ids));
  if (value && typeof value === "object") return Object.values(value).some(item => references(item, ids));
  return false;
}

export async function collectAutomations(hass, ids) {
  // Disabled registry entries may have no state object at all.
  const registry = await hass.callWS({type: "config/entity_registry/list"});
  const candidates = new Map();
  for (const entry of registry) {
    if (entry.entity_id.startsWith("automation.")) candidates.set(entry.entity_id, entry.unique_id);
  }
  for (const state of Object.values(hass.states)) {
    if (state.entity_id.startsWith("automation.") && state.attributes.id) {
      candidates.set(state.entity_id, state.attributes.id);
    } else if (state.entity_id.startsWith("automation.") && !candidates.has(state.entity_id)) {
      candidates.set(state.entity_id, null);
    }
  }
  const exported = [], seen = new Set();
  for (const [entity, id] of candidates) {
    if (!id) throw new Error(`Automation ${entity} has no editable ID. Export cannot verify its references.`);
    if (seen.has(id)) continue;
    seen.add(id);
    let config;
    try {
      config = await hass.callApi("GET", `config/automation/config/${encodeURIComponent(id)}`);
    } catch (error) {
      // Package/YAML automations are not editable through the config endpoint.
      // Inspect loaded raw config before deciding whether they affect this export.
      let raw;
      try { raw = await hass.callWS({type:"automation/config",entity_id:entity}); }
      catch { throw error; }
      if (!raw?.config) throw error;
      if (references(raw.config, ids)) {
        throw new Error(`Automation ${entity} is YAML/package-managed and references X-Sense. Review it before migrating; it cannot be restored through the automation editor API.`);
      }
      continue;
    }
    if (references(config, ids)) exported.push({id, config});
  }
  return exported;
}

export async function applyPlan(hass, plan, restoreSettings) {
  // Preflight every automation before making any change. Config endpoints do
  // not provide compare-and-swap, so check again immediately before each save.
  const check = async item => {
    const current = await hass.callApi("GET", `config/automation/config/${encodeURIComponent(item.id)}`);
    if (stable(current) === stable(item.after)) return false;
    if (stable(current) !== stable(item.before)) throw new Error(`Automation ${item.id} changed since export. Import stopped.`);
    return true;
  };
  for (const item of plan.automations) await check(item);
  const undo = [];
  try {
    for (const operation of plan.operations) {
      await hass.callWS(operation.apply);
      undo.push(() => hass.callWS(operation.undo));
    }
    for (const item of plan.automations) {
      if (!await check(item)) continue;
      await hass.callApi("POST", `config/automation/config/${encodeURIComponent(item.id)}`, item.after);
      undo.push(async () => {
        const current = await hass.callApi("GET", `config/automation/config/${encodeURIComponent(item.id)}`);
        if (stable(current) !== stable(item.after)) throw new Error(`Automation ${item.id} changed during rollback`);
        await hass.callApi("POST", `config/automation/config/${encodeURIComponent(item.id)}`, item.before);
      });
    }
    await restoreSettings();
  } catch (error) {
    const failures = [];
    for (const restore of undo.reverse()) {
      try { await restore(); } catch (failure) { failures.push(String(failure)); }
    }
    throw new Error(`${error.message}${failures.length ? `; rollback incomplete: ${failures.join("; ")}. Keep the export.` : "; acknowledged registry and automation changes rolled back."} The failed request may have reached Home Assistant. Check its state before retrying.`);
  }
}

class XSenseMigrationPanel extends HTMLElement {
  set hass(value) {
    this._hass = value;
    if (!this.started && this.isConnected) { this.started = true; this.initialize(); }
  }
  connectedCallback() {
    if (this._hass && !this.started) { this.started = true; this.initialize(); }
  }
  async initialize() {
    this.attachShadow({mode: "open"});
    this.shadowRoot.innerHTML = `<style>
      :host{display:block;padding:24px;color:var(--primary-text-color);font-family:var(--paper-font-body1_-_font-family, sans-serif)}
      main{max-width:780px;margin:auto}h1{font-size:24px}button,select,input{font:inherit;margin:8px 8px 8px 0;padding:8px;max-width:100%}
      pre{white-space:pre-wrap;overflow-wrap:anywhere}button:disabled{opacity:.5}
    </style><main><h1>X-Sense Backup</h1>
      <p id="migration" hidden>Keep a full Home Assistant backup and this export before removing the old integration. Keep your automations. Sign in with the same X-Sense account after installing Wheemer/ha-xsense.</p>
      <p>The export contains private device and automation configuration. It does not contain your X-Sense login password. Do not upload it to a public issue.</p>
      <label>Account <select id="account"></select></label><br>
      <button id="export">Export</button>
      <section id="import"><label>Backup file <input id="file" type="file" accept="application/json,.json"></label>
      <button id="preview" disabled>Check import</button><button id="apply" disabled>Restore</button></section>
      <pre id="status" role="status"></pre></main>`;
    this.shadowRoot.getElementById("export").onclick = () => this.run(() => this.export());
    this.shadowRoot.getElementById("preview").onclick = () => this.run(() => this.preview());
    this.shadowRoot.getElementById("apply").onclick = () => this.run(() => this.apply());
    this.shadowRoot.getElementById("file").onchange = () => {
      this.plan = null;
      this.shadowRoot.getElementById("preview").disabled = false;
      this.shadowRoot.getElementById("apply").disabled = true;
    };
    this.shadowRoot.getElementById("account").onchange = () => {
      this.plan = null;
      this.shadowRoot.getElementById("apply").disabled = true;
    };
    await this.run(async () => {
      const metadata = await this._hass.callApi("GET", "xsense/migration");
      if (metadata.export_only) this.shadowRoot.querySelector("h1").textContent = "X-Sense Migration";
      this.shadowRoot.getElementById("migration").hidden = !metadata.export_only;
      this.shadowRoot.getElementById("import").hidden = metadata.export_only;
      for (const entry of metadata.entries) {
        const option = document.createElement("option");
        option.value = entry.id; option.textContent = entry.title;
        this.shadowRoot.getElementById("account").append(option);
      }
    });
  }
  get entry() { return this.shadowRoot.getElementById("account").value; }
  status(text) { this.shadowRoot.getElementById("status").textContent = text; }
  async run(action) {
    if (this.busy) return;
    this.busy = true;
    try { await action(); } catch (error) { this.status(error.message || String(error)); }
    finally { this.busy = false; }
  }
  async export() {
    this.status("Reading configuration...");
    const source = await this._hass.callApi("GET", `xsense/migration?entry_id=${encodeURIComponent(this.entry)}`);
    const ids = [...source.devices.map(item => item.id), ...source.entities.flatMap(item => [item.id, item.entity_id])];
    source.automations = await collectAutomations(this._hass, ids);
    // Scripts and dashboards may contain device IDs too; do not claim those
    // references were migrated. Entity-ID references remain valid after restore.
    source.created_at = new Date().toISOString();
    const blob = new Blob([JSON.stringify(source, null, 2)], {type: "application/json"});
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a"); anchor.href = url; anchor.download = "xsense-backup.json";
    anchor.click(); setTimeout(() => URL.revokeObjectURL(url), 10000);
    this.status(`Exported ${source.devices.length} devices, ${source.entities.length} entities and ${source.automations.length} automations. Verify the downloaded file before uninstalling. Scripts, dashboards and templates with internal device IDs need manual review; recorded history and credentials are not exported.`);
  }
  async preview() {
    const file = this.shadowRoot.getElementById("file").files[0];
    if (!file || file.size > 8 * 1024 * 1024) throw new Error("Choose an export smaller than 8 MiB");
    this.source = JSON.parse(await file.text());
    this.plan = await this._hass.callApi("POST", "xsense/migration", {action:"preview", entry_id:this.entry, source:this.source});
    this.shadowRoot.getElementById("apply").disabled = false;
    this.status(`Matched ${this.source.devices.length} devices and ${this.source.entities.length} entities. ${this.plan.automations.length} automation configurations checked for reference changes. Close other configuration editors before restoring.`);
  }
  async apply() {
    if (!this.plan || !confirm("Restore X-Sense entity IDs, settings and automation references from this export?")) return;
    const entry = this.entry;
    const plan = await this._hass.callApi("POST", "xsense/migration", {action:"preview", entry_id:entry, source:this.source});
    await applyPlan(this._hass, plan, () => this._hass.callApi("POST", "xsense/migration", {action:"settings", entry_id:entry, source:this.source}));
    this.plan = null;
    this.shadowRoot.getElementById("apply").disabled = true;
    this.status("Import completed. Check your devices and automations, then reload X-Sense. Keep the export and Home Assistant backup.");
  }
}
if (globalThis.customElements && !customElements.get("xsense-migration-panel")) {
  customElements.define("xsense-migration-panel", XSenseMigrationPanel);
}
