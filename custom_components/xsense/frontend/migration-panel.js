/* Export-only migration panel for the original integration. */
export function errorText(error) {
  for (const value of [error?.body?.message, error?.error?.message, error?.message,
    error?.body?.error, error?.error, error?.statusText]) {
    if (typeof value === "string" && value.trim()) return value;
  }
  if (typeof error === "string" && error.trim()) return error;
  return error?.status_code || error?.status
    ? `Home Assistant returned HTTP ${error.status_code || error.status}`
    : "Home Assistant did not return a readable error. Check its logs for details.";
}

export async function readRequest(action, stage, timeoutMs = 30000) {
  let timer;
  try {
    return await Promise.race([
      Promise.resolve().then(action),
      new Promise((_, reject) => {
        timer = setTimeout(
          () => reject(new Error("The request timed out. No export was downloaded.")),
          timeoutMs,
        );
      }),
    ]);
  } catch (error) {
    throw new Error(`${stage}: ${errorText(error)}`);
  } finally {
    clearTimeout(timer);
  }
}

export async function exportData(hass, entry) {
  const source = await readRequest(
    () => hass.callApi("GET", `xsense/migration?entry_id=${encodeURIComponent(entry)}`),
    "Reading X-Sense backup",
  );
  if (source?.format !== "xsense-migration" || !Array.isArray(source.devices)
      || !Array.isArray(source.entities) || !Array.isArray(source.automations)) {
    throw new Error("The exporter returned an incomplete backup. No file was downloaded.");
  }
  return {...source, created_at: new Date().toISOString()};
}

class XSenseMigrationPanel extends HTMLElement {
  set hass(value) {
    this._hass = value;
    if (!this.started && this.isConnected) {
      this.started = true;
      this.initialize();
    }
  }

  connectedCallback() {
    if (this._hass && !this.started) {
      this.started = true;
      this.initialize();
    }
  }

  async initialize() {
    this.attachShadow({mode: "open"});
    this.shadowRoot.innerHTML = `<style>
      :host{display:block;color:var(--primary-text-color);background:var(--primary-background-color);min-height:100%;font-family:var(--ha-font-family-body,Roboto,sans-serif)}
      *{box-sizing:border-box}[hidden]{display:none!important}
      header{height:64px;display:flex;align-items:center;gap:16px;padding:0 24px;border-bottom:1px solid var(--divider-color)}
      h1{font-size:20px;font-weight:500;margin:0;line-height:1.4}
      main{max-width:800px;margin:0 auto;padding:24px}
      section{padding:24px 0;border-bottom:1px solid var(--divider-color)}
      h2{font-size:18px;font-weight:500;margin:0 0 16px}
      p{font-size:14px;line-height:1.6;margin:8px 0;color:var(--secondary-text-color)}
      .actions{display:flex;flex-wrap:wrap;gap:12px;margin-top:20px;align-items:center}
      #account{display:block;width:100%;max-width:480px;height:56px;padding:0 16px;border:1px solid var(--divider-color);border-radius:4px;background:var(--card-background-color,var(--primary-background-color));color:var(--primary-text-color);font:inherit;font-size:16px}
      #account:focus-visible{outline:2px solid var(--primary-color);outline-offset:2px}
      ha-button{max-width:100%}
      button{height:40px;padding:0 20px;border:1px solid var(--primary-color);border-radius:20px;background:transparent;color:var(--primary-color);font:inherit;font-size:14px;cursor:pointer}
      button[appearance=accent]{background:var(--primary-color);color:var(--text-primary-color,#fff)}
      button:disabled{opacity:.45;cursor:default}
      button:focus-visible{outline:2px solid var(--primary-color);outline-offset:3px}
      #status{white-space:pre-wrap;overflow-wrap:anywhere;padding:16px 0;font-size:14px;line-height:1.6}
      #status.error{color:var(--error-color)}
      #account-title{color:var(--primary-text-color);font-weight:500;overflow-wrap:anywhere}
      @media(max-width:600px){header{padding:0 16px}main{padding:16px}section{padding:20px 0}}
    </style>
    <header><ha-menu-button></ha-menu-button><h1>X-Sense Migration</h1></header>
    <main>
      <section><h2>X-Sense account</h2><p id="account-title"></p><select id="account" aria-label="X-Sense account" hidden></select></section>
      <section><h2>Export</h2>
        <p>Keep this export and a full Home Assistant backup before removing the old integration. Keep your automations and configuration files.</p>
        <p>Backup files contain private device settings and automation configurations. Do not share them publicly.</p>
        <div class="actions"><ha-button id="export" appearance="accent" disabled>Export backup</ha-button></div>
      </section>
      <div id="status" role="status" aria-live="polite"></div>
    </main>`;
    if (!customElements.get("ha-button")) {
      for (const original of this.shadowRoot.querySelectorAll("ha-button")) {
        const button = document.createElement("button");
        for (const attribute of original.attributes) button.setAttribute(attribute.name, attribute.value);
        button.type = "button";
        button.textContent = original.textContent;
        original.replaceWith(button);
      }
    }
    this.form = this.shadowRoot.getElementById("account");
    this.shadowRoot.querySelector("ha-menu-button").hass = this._hass;
    this.form.addEventListener("change", event => {
      if (!this.busy) this.selectedEntry = event.target.value;
    });
    this.shadowRoot.getElementById("export").onclick = () => this.run(() => this.export());
    await this.run(async () => {
      this.status("Loading accounts...");
      const metadata = await readRequest(
        () => this._hass.callApi("GET", "xsense/migration"),
        "Loading accounts",
      );
      if (!metadata.export_only) throw new Error("This version does not provide migration export.");
      if (!Array.isArray(metadata.entries) || !metadata.entries.length) {
        throw new Error("No X-Sense account is configured.");
      }
      this.entries = metadata.entries;
      this.selectedEntry = this.entries[0].id;
      const title = this.shadowRoot.getElementById("account-title");
      title.textContent = this.entries[0].account_label || this.entries[0].title;
      if (this.entries.length > 1) {
        for (const entry of this.entries) {
          this.form.add(new Option(entry.account_label || entry.title, entry.id));
        }
        this.form.value = this.selectedEntry;
        this.form.hidden = false;
        title.hidden = true;
      }
      this.ready = true;
      this.status("");
    });
  }

  get entry() {
    return this.selectedEntry;
  }

  status(text, error = false) {
    const status = this.shadowRoot.getElementById("status");
    status.textContent = text;
    status.classList.toggle("error", error);
    status.setAttribute("role", error ? "alert" : "status");
  }

  async run(action) {
    if (this.busy) return;
    this.busy = true;
    const button = this.shadowRoot.getElementById("export");
    button.disabled = true;
    button.loading = true;
    try {
      await action();
    } catch (error) {
      this.status(errorText(error), true);
    } finally {
      this.busy = false;
      button.disabled = !this.ready;
      button.loading = false;
    }
  }

  async export() {
    this.status("Reading X-Sense settings and saved automation references...");
    const source = await exportData(this._hass, this.entry);
    const blob = new Blob([JSON.stringify(source, null, 2)], {type: "application/json"});
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "xsense-backup.json";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    this.status(`Exported ${source.devices.length} devices, ${source.entities.length} entities and ${source.automations.length + (source.yaml_automations?.length || 0)} automations. Keep the file private. Scripts and dashboards with internal device IDs need manual review.`);
  }
}

if (globalThis.customElements && !customElements.get("xsense-migration-panel")) {
  customElements.define("xsense-migration-panel", XSenseMigrationPanel);
}
