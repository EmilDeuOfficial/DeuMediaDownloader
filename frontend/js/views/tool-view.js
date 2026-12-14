import { h, debounce } from "../dom.js";
import { api, on } from "../bridge.js";
import { T } from "../i18n.js";
import { app, saveConfig } from "../state.js";
import { AUDIO_DEFAULT, VIDEO_DEFAULT, RECORD_DEFAULT } from "../services.js";
import { createToolBar } from "../components/titlebar.js";
import { createDropdown } from "../components/dropdown.js";
import { createQueueItem } from "../components/queue-item.js";
import { createLogPanel } from "../components/log-panel.js";
import { alertModal, showModal } from "../components/modal.js";
import { chooseEntries } from "../components/selection-modal.js";
import { setResizable } from "../components/resize-handles.js";
import { icon } from "../icons.js";
import { initialSelection, resolveQuality, qualityText, groupsForMode } from "../formats.js";
import { animateOut, replay } from "../motion.js";

const label = (text, cls = "") => h("span", { class: `field-label ${cls}`.trim() }, text);

// One generic downloader screen. `service` is a descriptor from services.js.
export function createToolView(service, { onBack, onSettings, onUpdate }) {
  const cfgKeys = service.cfg;
  const cfg = () => app.get().config;
  const options = () => app.get().options;

  // Spotify has two modes with one backend service each: a YouTube download and a recording.
  const ids = service.record ? [service.id, service.record.id] : [service.id];
  let mode = service.record && cfg()[cfgKeys.mode] === "record" ? "record" : "download";
  const activeId = () => (mode === "record" ? service.record.id : service.id);
  const actionKey = () => (mode === "record" ? "record" : "download");

  // ---- state helpers ------------------------------------------------------
  // The user picks a format and a quality; the downloaders and the config use the flat name
  // of that pair (for example "MP3 (320 kbps)"), which is what selection.quality.name is.
  const groupsFor = (kind) =>
    kind === "Audio" ? groupsForMode(options().audio_groups, mode === "record") : options().video_groups;
  const configKey = (kind) => {
    if (service.mediaToggle) return kind === "Audio" ? cfgKeys.formatAudio : cfgKeys.formatVideo;
    return mode === "record" ? service.record.cfg.format : cfgKeys.format;
  };
  const defaultName = (kind) => (mode === "record" ? RECORD_DEFAULT : kind === "Audio" ? AUDIO_DEFAULT : VIDEO_DEFAULT);

  let mediaType = service.mediaToggle ? cfg()[cfgKeys.mediaType] || cfgKeys.mediaDefault : "Audio";
  if (mediaType !== "Audio" && mediaType !== "Video") mediaType = cfgKeys.mediaDefault || "Audio";

  let selection = null;
  const loadSelection = (kind) => {
    selection = initialSelection(groupsFor(kind), cfg()[configKey(kind)], defaultName(kind));
  };
  loadSelection(mediaType);
  const currentName = () => selection.quality.name;
  const qualityTexts = () => selection.group.qualities.map((q) => qualityText(q, T));

  function persistSelection() {
    const patch = { [configKey(mediaType)]: currentName() };
    if (service.mediaToggle) patch[cfgKeys.mediaType] = mediaType;
    saveConfig(patch);
  }

  // ---- header -------------------------------------------------------------
  let maximized = false;
  const bar = createToolBar({
    title: app.get().appName,
    service: service.id,
    onBack,
    onSettings: () => onSettings(service.id),
    onUpdate,
    onMinimize: () => api.minimize().catch(() => {}),
    onMaximize: toggleMaximize,
    onClose: () => api.close().catch(() => {}),
  });

  async function toggleMaximize() {
    try {
      maximized = await api.toggle_maximize();   // the backend knows the real window state
      bar.setMaximized(maximized);
      setResizable(!maximized);
    } catch (err) {
      console.error(err);
    }
  }

  // ---- URL panel ----------------------------------------------------------
  const urlInput = h("input", {
    class: "entry url-entry",
    type: "text",
    placeholder: T(service.urlPlaceholderKey),
    "aria-label": T(service.urlLabelKey),
    spellcheck: false,
    autocomplete: "off",
  });
  urlInput.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") start();
  });

  const inputPanel = h(
    "section",
    { class: "panel input-panel" },
    h("div", { class: "input-label" }, T(service.urlLabelKey)),
    h(
      "div",
      { class: "input-row" },
      urlInput,
      h("button", { class: "btn neutral", type: "button", style: { minWidth: "72px" }, onClick: paste }, T("paste")),
      h("button", { class: "btn neutral", type: "button", style: { minWidth: "66px" }, onClick: () => { urlInput.value = ""; urlInput.focus(); } }, T("clear")),
    ),
  );

  async function paste() {
    try {
      const text = await api.paste();
      if (text) urlInput.value = text;
    } catch (err) {
      console.error(err);
    }
  }

  // ---- options panel ------------------------------------------------------
  const persistOutDir = debounce((value) => saveConfig({ [cfgKeys.outDir]: value }), 300);
  const outInput = h("input", {
    class: "entry out-entry",
    type: "text",
    value: cfg()[cfgKeys.outDir] || "",
    "aria-label": T("save_to"),
    spellcheck: false,
  });
  outInput.addEventListener("input", () => persistOutDir(outInput.value));

  const formatDropdown = createDropdown({
    values: groupsFor(mediaType).map((g) => g.format),
    value: selection.group.format,
    width: "100%",
    onChange(format) {
      const group = groupsFor(mediaType).find((g) => g.format === format);
      selection = { group, quality: resolveQuality(group, selection.quality.label) };
      syncQuality();
      persistSelection();
    },
  });

  const qualityDropdown = createDropdown({
    values: qualityTexts(),
    value: qualityText(selection.quality, T),
    width: "100%",
    onChange(text) {
      const quality = selection.group.qualities.find((q) => qualityText(q, T) === text);
      if (quality) selection = { group: selection.group, quality };
      persistSelection();
    },
  });

  // Quality list follows the format; a format with one quality (Lossless) cannot be changed.
  function syncQuality() {
    qualityDropdown.setValues(qualityTexts(), qualityText(selection.quality, T));
    qualityDropdown.setDisabled(selection.group.qualities.length < 2);
  }
  syncQuality();

  const browseBtn = h("button", { class: "btn neutral browse", type: "button", onClick: browse }, T("browse"));
  const dlBtn = h("button", { class: "btn accent download", type: "button", onClick: start }, T(actionKey()).trim());
  const actions = h("div", { class: "a-actions" }, browseBtn);
  const outWrap = h("div", { class: "a-out" }, outInput);
  // The main button sits right of both rows, vertically centred in the card.
  const optionsPanelOf = (...rows) =>
    h("section", { class: "panel options-panel" }, h("div", { class: "opt-grid" }, rows), h("div", { class: "opt-cta" }, dlBtn));

  async function browse() {
    try {
      const dir = await api.pick_folder(outInput.value);
      if (dir) {
        outInput.value = dir;
        saveConfig({ [cfgKeys.outDir]: dir });
      }
    } catch (err) {
      console.error(err);
    }
  }

  const formatCell = h("div", { class: "a-dd" }, formatDropdown.el);
  const qualityCell = h("div", { class: "a-dd" }, qualityDropdown.el);

  let audioBtn = null;
  let videoBtn = null;
  let optionsPanel;
  if (service.mediaToggle) {
    audioBtn = h("button", { class: "seg-btn", type: "button", onClick: () => setMediaType("Audio") }, icon("note"), T("audio_btn"));
    videoBtn = h("button", { class: "seg-btn", type: "button", onClick: () => setMediaType("Video") }, icon("play"), T("video_btn"));
    optionsPanel = optionsPanelOf(
      label(T("type")),
      h(
        "div",
        { class: "opt-selectors" },
        h("div", { class: "segmented" }, audioBtn, videoBtn),
        label(T("format")),
        formatCell,
        label(T("quality")),
        qualityCell,
      ),
      label(T("save_to")),
      h("div", { class: "opt-path" }, outWrap, actions),
    );
    paintMediaType();
  } else {
    optionsPanel = optionsPanelOf(
      label(T("format")),
      h("div", { class: "opt-selectors" }, formatCell, label(T("quality")), qualityCell),
      label(T("save_to")),
      h("div", { class: "opt-path" }, outWrap, actions),
    );
  }

  function paintMediaType() {
    audioBtn.classList.toggle("active", mediaType === "Audio");
    videoBtn.classList.toggle("active", mediaType === "Video");
  }

  function setMediaType(kind) {
    mediaType = kind;
    paintMediaType();
    loadSelection(kind);
    formatDropdown.setValues(groupsFor(kind).map((g) => g.format), selection.group.format);
    syncQuality();
    saveConfig({ [cfgKeys.mediaType]: kind });
  }

  // ---- mode switch (Spotify only) ------------------------------------------
  // Account status and login/logout live in Settings now; this only covers the quick login
  // prompt offered when a recording is started while logged out (see the resolve_error handler
  // below). The login page opens in the default browser; this call returns when done there.
  async function recordLogin() {
    try {
      await api.record_login();
    } catch (err) {
      if (err.kind === "api") offerSettings(T("mb_login_title"), err.message);
      else await alertModal(T("mb_login_title"), err.message, "error");
    }
  }

  // A problem the user solves in the settings (wrong or missing Spotify credentials).
  async function offerSettings(title, message) {
    const openSettings = await showModal({
      title,
      message,
      kind: "error",
      cancelValue: false,
      buttons: [
        { label: T("btn_ok"), value: false, kind: "neutral" },
        { label: T("tip_settings"), value: true, kind: "accent" },
      ],
    });
    if (openSettings) onSettings(service.id);
  }

  let downloadModeBtn = null;
  let recordModeBtn = null;
  let modePanel = null;
  let modeHint = null;
  if (service.record) {
    downloadModeBtn = h("button", { class: "seg-btn", type: "button", onClick: () => setMode("download") }, T("mode_download"));
    recordModeBtn = h("button", { class: "seg-btn", type: "button", onClick: () => setMode("record") }, T("mode_record"));
    modeHint = h("span", { class: "mode-hint" });
    modePanel = h("section", { class: "panel mode-panel" }, h("div", { class: "segmented" }, downloadModeBtn, recordModeBtn), modeHint);
  }

  function paintMode() {
    downloadModeBtn.classList.toggle("active", mode === "download");
    recordModeBtn.classList.toggle("active", mode === "record");
    modeHint.textContent = T(mode === "record" ? "mode_record_hint" : "mode_download_hint");
    replay(modeHint, "swap");
  }

  function setMode(next) {
    if (next === mode) return;
    mode = next;
    paintMode();
    loadSelection(mediaType);
    formatDropdown.setValues(groupsFor(mediaType).map((g) => g.format), selection.group.format);
    syncQuality();
    if (!dlBtn.disabled) dlBtn.textContent = T(actionKey()).trim();
    saveConfig({ [cfgKeys.mode]: mode });
  }

  if (service.record) paintMode();

  // ---- queue panel --------------------------------------------------------
  const items = new Map();
  const taskService = new Map();   // task id -> backend service of that task
  const queueEmpty = h("div", { class: "queue-empty" }, T("queue_empty"));
  const queueList = h("div", { class: "queue-list" }, queueEmpty);
  const countLabel = h("span", { class: "queue-count" });
  const queuePanel = h(
    "section",
    { class: "panel queue-panel" },
    h(
      "div",
      { class: "panel-head" },
      h("span", { class: "panel-title" }, T("download_queue")),
      countLabel,
      h("span", { class: "tb-spacer" }),
      h("button", { class: "btn neutral small", type: "button", style: { minWidth: "90px" }, title: T("tip_clear_done"), onClick: clearDone }, T("clear_done")),
    ),
    queueList,
  );

  function updateCount() {
    const n = items.size;
    countLabel.textContent = n ? T(n === 1 ? "queue_count_one" : "queue_count_many", n) : "";
    queueEmpty.hidden = n > 0;
  }

  function addTask(task) {
    if (items.has(task.id)) return;
    const item = createQueueItem(task, service.queueGlyph, {
      onPause: (id) => control(api.pause_task, id),
      onResume: (id) => control(api.resume_task, id),
      onCancel: (id) => control(api.cancel_task, id),
      onReveal: (id) => control(api.reveal_task, id),
      onCopyLink: copyLink,
    });
    items.set(task.id, item);
    taskService.set(task.id, task.service || service.id);
    queueList.append(item.el);
    updateCount();
  }

  async function copyLink(url) {
    try {
      if (await api.copy_text(url)) log.append(T("log_link_copied"));
    } catch (err) {
      console.error(err);
    }
  }

  async function control(method, taskId) {
    try {
      await method(taskService.get(taskId) || service.id, taskId);
    } catch (err) {
      console.error(err);
    }
  }

  async function clearDone() {
    try {
      const removed = (await Promise.all(ids.map((sid) => api.clear_done(sid)))).flat();
      for (const id of removed) {
        const item = items.get(id);
        if (item) animateOut(item.el);
        items.delete(id);
        taskService.delete(id);
      }
      updateCount();
    } catch (err) {
      console.error(err);
    }
  }

  // ---- log panel ----------------------------------------------------------
  const log = createLogPanel();

  // ---- download flow ------------------------------------------------------
  function setBusy(busy) {
    dlBtn.disabled = busy;
    dlBtn.textContent = (busy ? T("loading") : T(actionKey())).trim();
  }

  // The link stays in the field until its entries are queued: a login, an error or a closed
  // playlist list must not cost the user the link.
  let submittedUrl = "";
  function finishSubmit() {
    setBusy(false);
    if (submittedUrl && urlInput.value === submittedUrl) urlInput.value = "";
    submittedUrl = "";
  }

  async function start() {
    if (dlBtn.disabled) return;
    setBusy(true);
    try {
      submittedUrl = urlInput.value;
      await api.submit(activeId(), urlInput.value, outInput.value, currentName());
    } catch (err) {
      setBusy(false);
      await alertModal(err.title || T("mb_error_title"), err.message, "warning");
    }
  }

  // ---- events (filtered to this service) ----------------------------------
  const mine = (fn) => (payload) => {
    if (payload && ids.includes(payload.service)) fn(payload);
  };
  on("log", mine((p) => log.append(p.msg)));
  on("task_added", mine(addTask));
  on("task_status", mine((task) => items.get(task.id)?.update(task)));
  on("task_progress", mine((p) => items.get(p.id)?.update({ progress: p.progress })));
  on("resolve_done", mine(finishSubmit));
  // A playlist, profile or channel: the user picks the entries, then they are queued.
  on("resolve_choice", mine(async (p) => {
    let picked = null;
    try {
      picked = await chooseEntries({ service: p.service, entries: p.entries });
      if (picked && picked.length) {
        await api.choose_items(p.service, p.token, picked);
      } else {
        submittedUrl = "";   // nothing was queued: keep the link
        await api.discard_items(p.service, p.token);
      }
    } catch (err) {
      setBusy(false);
      alertModal(err.title || T("mb_error_title"), err.message, "warning");
    }
  }));
  on("resolve_error", mine((p) => {
    setBusy(false);
    if (el.hidden) return;
    if (p.kind === "api") {
      offerSettings(T("mb_api_title"), p.message);
    } else if (p.kind === "login") {
      // Recording without a Spotify login: offer to log in right away.
      showModal({
        title: T("mb_login_title"),
        message: T("mb_login_msg"),
        kind: "warning",
        cancelValue: false,
        buttons: [
          { label: T("btn_no"), value: false, kind: "neutral" },
          { label: T("rec_login"), value: true, kind: "accent" },
        ],
      }).then((doLogin) => doLogin && recordLogin());
    } else {
      alertModal(T("mb_error_title"), p.message, "error");
    }
  }));

  // ---- assemble -----------------------------------------------------------
  const el = h(
    "div",
    { class: "view tool-view", dataset: { service: service.id } },
    bar.el,
    h("div", { class: "tool-body" }, modePanel, inputPanel, optionsPanel, queuePanel, log.el),
  );

  return {
    el,
    restoreTasks(tasks) {
      for (const task of tasks || []) addTask(task);
    },
    setMaximized(value) {
      maximized = value;
      bar.setMaximized(value);
    },
    focus() {
      urlInput.focus();
    },
    getUrl: () => urlInput.value,
    /** Put a link into the URL field (dropped on the window). */
    setUrl(url) {
      urlInput.value = url;
      urlInput.focus();
    },
    /** Called when the view becomes visible again: pick up config changed elsewhere (settings). */
    refresh() {
      outInput.value = cfg()[cfgKeys.outDir] || "";
    },
  };
}
