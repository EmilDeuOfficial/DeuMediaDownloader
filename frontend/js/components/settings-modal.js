import { h } from "../dom.js";
import { api } from "../bridge.js";
import { T } from "../i18n.js";
import { app } from "../state.js";
import { icon } from "../icons.js";
import { SETTINGS_SCHEMA, UNINSTALL_ROWS, RATE_OPTIONS } from "../settings-schema.js";
import { createDropdown } from "./dropdown.js";
import { alertModal, confirmModal } from "./modal.js";
import { trapFocus } from "../focus-trap.js";
import { animateOut } from "../motion.js";

// Schema driven settings dialog (Settings tab + Uninstall tab) for one service.
export function openSettings(serviceId) {
  const schema = SETTINGS_SCHEMA[serviceId];
  const { config, options } = app.get();
  const controls = new Map(); // key -> {get, setEnabled?}
  let pickedLanguage = () => app.get().lang;
  const title = T(schema.titleKey);

  // ------------------------------------------------------------------ fields
  function optionPairs(name) {
    return name === "rate" ? RATE_OPTIONS : options[name] || [];
  }

  function current(field) {
    const value = config[field.key];
    return value === undefined ? field.default : value;
  }

  function buildField(field) {
    switch (field.type) {
      case "link":
        return h(
          "a",
          { class: "sm-link", href: "#", onClick: (ev) => { ev.preventDefault(); api.open_url(field.url || (options.wiki || {})[field.wiki]).catch(() => {}); } },
          icon("link"),
          h("span", {}, T(field.labelKey)),
        );

      case "readonly":
        return h(
          "div",
          { class: "sm-field" },
          h("div", { class: "sm-hint" }, T(field.labelKey)),
          h("input", { class: "entry sm-entry", type: "text", readOnly: true, value: field.value }),
        );

      case "note":
        return h("div", { class: "sm-note" }, T(field.textKey));

      case "account": {
        // Spotify login used by the recording mode: name, Premium/Free status, log in/out.
        let recStatus = { logged_in: false, name: "", premium: false };
        let loggingIn = false;
        let loginCancelled = false;
        const name = h("span", { class: "sm-account-name" });
        const status = h("span", { class: "sm-account-status" });
        const btn = h("button", { class: "btn neutral", type: "button", style: { minWidth: "110px" } });
        btn.addEventListener("click", () => {
          if (loggingIn) cancelLogin();
          else if (recStatus.logged_in) doLogout();
          else doLogin();
        });

        function paint() {
          if (loggingIn) {
            btn.textContent = T("cancel_btn");
            name.textContent = "";
            status.textContent = T("rec_status_waiting");
            return;
          }
          btn.textContent = T(recStatus.logged_in ? "rec_logout" : "rec_login");
          name.textContent = recStatus.logged_in ? recStatus.name : "";
          status.textContent = !recStatus.logged_in
            ? T("rec_status_out")
            : recStatus.premium == null   // Spotify does not tell every app the kind of account
              ? T("rec_status_in")
              : T(recStatus.premium ? "rec_status_premium" : "rec_status_free");
        }

        async function refresh() {
          try {
            recStatus = await api.record_status();
          } catch (err) {
            console.error(err);
          }
          paint();
        }

        async function doLogin() {
          loggingIn = true;
          loginCancelled = false;
          paint();
          try {
            await saveCredentials();
            recStatus = await api.record_login();
          } catch (err) {
            if (!loginCancelled) await alertModal(T("mb_login_title"), err.message, "error");
          } finally {
            loggingIn = false;
            paint();
          }
        }

        // Credentials typed into this dialog but not saved yet: the login has to use them.
        async function saveCredentials() {
          const saved = app.get().config;
          const partial = {};
          for (const key of ["spotify_client_id", "spotify_client_secret"]) {
            const value = controls.get(key)?.get();
            if (value !== undefined && value !== (saved[key] || "")) partial[key] = value;
          }
          if (!Object.keys(partial).length) return;
          await api.save_settings(serviceId, partial);
          app.set({ config: { ...saved, ...partial } });
        }

        async function cancelLogin() {
          loginCancelled = true;
          try {
            await api.record_cancel_login();
          } catch (err) {
            console.error(err);
          }
        }

        async function doLogout() {
          btn.disabled = true;
          try {
            recStatus = await api.record_logout();
          } catch (err) {
            console.error(err);
          } finally {
            btn.disabled = false;
            paint();
          }
        }

        paint();
        refresh();
        return h("div", { class: "sm-account" }, h("div", { class: "sm-account-info" }, name, status), btn);
      }

      case "text": {
        const input = h("input", {
          class: "entry sm-entry",
          type: field.secret ? "password" : "text",
          value: current(field) || "",
          placeholder: field.placeholderKey ? T(field.placeholderKey) : "",
          spellcheck: false,
          autocomplete: "off",
        });
        controls.set(field.key, {
          get: () => input.value.trim(),
          setEnabled: (on) => { input.disabled = !on; },
        });
        return h("div", { class: "sm-field" }, h("div", { class: "sm-label" }, T(field.labelKey)), input);
      }

      case "toggle": {
        const input = h("input", { type: "checkbox", checked: !!current(field) });
        controls.set(field.key, { get: () => input.checked, input });
        return h(
          "div",
          { class: "sm-toggle" },
          h("div", { class: "sm-toggle-text" }, h("div", { class: "sm-label" }, T(field.labelKey)), h("div", { class: "sm-desc" }, T(field.descKey))),
          h("label", { class: "switch" }, input, h("span", { class: "switch-track" })),
        );
      }

      case "slider": {
        const value = h("span", { class: "sm-slider-value" }, String(current(field)));
        const input = h("input", { type: "range", min: field.min, max: field.max, step: 1, value: current(field), class: "sm-slider" });
        const ticks = [];
        for (let n = field.min; n <= field.max; n++) ticks.push(h("span", {}, String(n)));
        // The track is filled up to the thumb through --f (0..1); the active tick is highlighted.
        const sync = () => {
          const n = Number(input.value);
          input.style.setProperty("--f", String((n - field.min) / (field.max - field.min)));
          value.textContent = String(n);
          ticks.forEach((tick, i) => tick.classList.toggle("active", field.min + i === n));
        };
        input.addEventListener("input", sync);
        sync();
        controls.set(field.key, { get: () => Number(input.value) });
        return h(
          "div",
          { class: "sm-row" },
          field.labelKey ? h("span", { class: "sm-label" }, T(field.labelKey)) : null,
          h("div", { class: "slider-wrap" }, input, h("div", { class: "slider-ticks" }, ticks)),
          value,
        );
      }

      case "language": {
        const pairs = options.languages || [];
        const names = pairs.map(([, name]) => name);
        const active = Math.max(0, pairs.findIndex(([code]) => code === app.get().lang));
        const dd = createDropdown({ values: names, value: names[active], width: 200 });
        pickedLanguage = () => pairs[Math.max(0, names.indexOf(dd.getValue()))]?.[0];
        return h("div", { class: "sm-row" }, dd.el);
      }

      case "select": {
        const pairs = optionPairs(field.options);
        const labels = pairs.map(([, key]) => T(key));
        const idx = Math.max(0, pairs.findIndex(([v]) => v === current(field)));
        const dd = createDropdown({ values: labels, value: labels[idx], width: field.width });
        controls.set(field.key, { get: () => pairs[Math.max(0, labels.indexOf(dd.getValue()))][0] });
        return h("div", { class: "sm-row" }, field.labelKey ? h("span", { class: "sm-label" }, T(field.labelKey)) : null, dd.el);
      }

      case "file": {
        const input = h("input", { class: "entry sm-entry", type: "text", readOnly: true, value: current(field) || "", placeholder: T(field.placeholderKey) });
        controls.set(field.key, { get: () => input.value });
        const browse = async () => {
          try {
            const path = await api.pick_file("cookies");
            if (path) input.value = path;
          } catch (err) {
            alertModal(title, err.message, "error");
          }
        };
        return h(
          "div",
          { class: "sm-field" },
          h("div", { class: "sm-label" }, T(field.labelKey)),
          h("div", { class: "sm-desc" }, T(field.descKey)),
          h(
            "div",
            { class: "sm-file-row" },
            input,
            h("button", { class: "btn neutral", type: "button", onClick: browse }, T("browse")),
            h("button", { class: "btn neutral", type: "button", onClick: () => { input.value = ""; } }, T(field.clearKey)),
          ),
        );
      }

      default:
        return h("div", {}, `Unknown field type: ${field.type}`);
    }
  }

  function buildSection(section) {
    const card = h("div", { class: "sm-card" });
    if (section.inside) card.append(h("div", { class: "sm-card-title" }, T(section.titleKey)));
    for (const field of section.fields) card.append(buildField(field));
    return h("div", { class: "sm-section" }, section.inside ? null : h("div", { class: "sm-section-title" }, T(section.titleKey)), card);
  }

  const settingsPane = h("div", { class: "sm-scroll" }, schema.sections.map(buildSection));

  // enabledBy: a field is only editable while another toggle is on
  for (const section of schema.sections) {
    for (const field of section.fields) {
      if (!field.enabledBy) continue;
      const master = controls.get(field.enabledBy);
      const slave = controls.get(field.key);
      const sync = () => slave.setEnabled(master.get());
      master.input.addEventListener("change", sync);
      sync();
    }
  }

  // --------------------------------------------------------------- uninstall
  async function runUninstall(row) {
    if (!(await confirmModal(title, T(row.confirmKey)))) return;
    try {
      await api[row.action]();
    } catch (err) {
      await alertModal(title, err.message, "error");
      return;
    }
    if (row.doneKey) await alertModal(title, T(row.doneKey), "info");
    close();
  }

  const uninstallPane = h(
    "div",
    { class: "sm-scroll" },
    h("div", { class: "sm-danger-title" }, T("uninstall_section")),
    UNINSTALL_ROWS.filter((row) => !row.onlyIf || app.get()[row.onlyIf]).map((row) =>
      h(
        "div",
        { class: `sm-uninstall${row.danger ? " danger" : ""}` },
        h("span", { class: "sm-uninstall-icon" }, icon(row.icon)),
        h("div", { class: "sm-uninstall-text" }, h("div", { class: "sm-label bold" }, T(row.titleKey)), h("div", { class: "sm-desc" }, T(row.descKey))),
        h("button", { class: `btn ${row.danger ? "danger" : "neutral"} small-wide`, type: "button", onClick: () => runUninstall(row) }, T(row.titleKey)),
      ),
    ),
  );

  // ------------------------------------------------------------------- shell
  async function save() {
    const partial = {};
    for (const [key, control] of controls) partial[key] = control.get();
    const language = pickedLanguage();
    const switchLanguage = language && language !== app.get().lang;
    try {
      await api.save_settings(serviceId, partial);
      if (switchLanguage) await api.set_language(language);
    } catch (err) {
      await alertModal(title, err.message, "error");
      return;
    }
    app.set({ config: { ...app.get().config, ...partial } });
    close();
    if (switchLanguage) document.dispatchEvent(new CustomEvent("app:reload"));
  }

  const tabSettings = h("button", { class: "seg-btn wide active", type: "button", onClick: () => selectTab("settings") }, T("tab_settings"));
  const tabUninstall = h("button", { class: "seg-btn wide", type: "button", onClick: () => selectTab("uninstall") }, T("tab_uninstall"));
  const actions = h(
    "div",
    { class: "sm-actions" },
    h("button", { class: "btn accent", type: "button", onClick: save }, T("save_btn")),
    h("button", { class: "btn neutral", type: "button", onClick: () => close() }, T("cancel_btn")),
  );

  function selectTab(name) {
    const isSettings = name === "settings";
    tabSettings.classList.toggle("active", isSettings);
    tabUninstall.classList.toggle("active", !isSettings);
    settingsPane.hidden = !isSettings;
    actions.hidden = !isSettings;
    uninstallPane.hidden = isSettings;
  }
  uninstallPane.hidden = true;

  const dialog = h(
    "div",
    { class: "settings-modal", role: "dialog", "aria-modal": "true", style: { height: `min(${schema.height}px, calc(100vh - 24px))` } },
    h(
      "div",
      { class: "sm-head" },
      h("span", { class: "sm-head-icon" }, icon("gear")),
      h("span", { class: "sm-head-title" }, title),
      h("span", { class: "tb-spacer" }),
      h("button", { class: "tb-btn danger", type: "button", "aria-label": T("tip_close"), title: T("tip_close"), onClick: () => close() }, icon("close")),
    ),
    h("div", { class: "sm-body" }, h("div", { class: "segmented sm-tabs" }, tabSettings, tabUninstall), settingsPane, uninstallPane, actions),
  );
  const overlay = h("div", { class: "modal-overlay", dataset: { service: serviceId } }, dialog);

  function onKey(ev) {
    if (ev.key !== "Escape") return;
    const overlays = document.querySelectorAll(".modal-overlay:not(.leaving)");
    if (overlays[overlays.length - 1] === overlay) close();
  }

  let releaseFocus = () => {};
  function close() {
    document.removeEventListener("keydown", onKey, true);
    releaseFocus();
    animateOut(overlay);
  }

  document.addEventListener("keydown", onKey, true);
  document.body.append(overlay);
  releaseFocus = trapFocus(overlay, () => {
    const all = document.querySelectorAll(".modal-overlay:not(.leaving)");
    return all[all.length - 1] === overlay;
  });
  dialog.tabIndex = -1;
  dialog.focus();
}
