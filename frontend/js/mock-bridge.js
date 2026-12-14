// Browser-only stand-in for the Python Api (used with ?mock=1).
// Mirrors the {ok, data} contract and emits the same events as services.py.

const LABELS = {
  QUEUED: "Queued",
  SEARCHING: "Searching\u2026",
  DOWNLOADING: "Downloading\u2026",
  RECORDING: "Recording\u2026",
  CONVERTING: "Converting\u2026",
  EMBEDDING: "Embedding\u2026",
  DONE: "Done",
  ERROR: "Error",
};

const SAMPLE_NAMES = {
  spotify: ["Daft Punk - Get Lucky", "Queen - Bohemian Rhapsody", "Radiohead - Karma Police (Remastered edition with a very long title)"],
  spotify_record: ["Daft Punk - Get Lucky", "Queen - Bohemian Rhapsody"],
  youtube: ["Lo-fi beats to relax and study to", "Rick Astley - Never Gonna Give You Up", "A very long video title that needs to be cut off at some point because it is too long"],
  tiktok: ["cooluser - dance challenge #fyp", "chef - 60 second pasta", "cat - zoomies"],
  soundcloud: ["Forss - Flickermood", "Forss - Soulhack", "Forss - Funk for Nerds"],
  instagram: ["chef - Pasta in 60 seconds #food", "chef - 2024-01-31", "cat - zoomies"],
};

// A link like these is a playlist, profile or channel: the app lists its entries first (?mock=1 only).
const LIST_URL = /playlist|\/sets\/|list=|\/@[^/]+\/?$|profile|channel/i;
const pending = new Map();

let config = {};
let bootstrapData = null;
const tasks = { spotify: [], spotify_record: [], youtube: [], tiktok: [], soundcloud: [], instagram: [] };
let recordLoggedIn = false;
let counter = 0;
let maximized = false;

const emit = (name, payload) => window.__bridge.emit(name, payload);
const ok = (data = null) => ({ ok: true, data });
const fail = (error, extra = {}) => ({ ok: false, error, ...extra });

// Same idea as errors.short_error() in Python: a few words for the queue, full text stays elsewhere.
function mockShortError(error) {
  const strings = (bootstrapData && bootstrapData.strings) || {};
  const http = /HTTP Error (\d{3})/i.exec(error);
  if (http) return (strings.err_short_http || "HTTP error {}").replace("{}", http[1]);
  return error.length > 45 ? error.slice(0, 45) + "\u2026" : error;
}

function statusText(status) {
  const strings = bootstrapData && bootstrapData.strings;
  return (strings && strings["status_" + status.toLowerCase()]) || LABELS[status] || status;
}

// File extension of a format name like "OGG Vorbis (192 kbps)" (the real one comes from Python).
function mockExt(fmt) {
  const base = String(fmt || "").split(" ")[0].toLowerCase();
  return base === "aac" ? "m4a" : base;
}

function view(task) {
  const label =
    task.status === "ERROR" && task.error
      ? `${statusText("ERROR")}: ${mockShortError(task.error)}`
      : statusText(task.status);
  const { stop, resume, step, ...plain } = task;
  return { ...plain, label, can_pause: task.service !== "spotify_record" };
}

// Fake download: SEARCHING/DOWNLOADING/CONVERTING/... with pause and cancel honoured
// between steps and while the progress bar moves (like the real worker).
function simulate(task, failing) {
  const steps = {
    spotify: ["SEARCHING", "DOWNLOADING", "CONVERTING", "EMBEDDING"],
    spotify_record: ["RECORDING", "CONVERTING", "EMBEDDING"],
  }[task.service] || ["DOWNLOADING", "CONVERTING"];
  task.step = 0;

  const setStatus = (status) => {
    task.status = status;
    emit("task_status", view(task));
    emit("log", { service: task.service, msg: `${statusText(status)}: ${task.name}` });
  };
  const halted = () => {
    if (task.stop === "cancel") {
      task.progress = 0;
      setStatus("CANCELLED");
      return true;
    }
    if (task.stop === "pause") {
      setStatus("PAUSED");
      return true;
    }
    return false;
  };
  const tick = () => {
    if (task.stop && halted()) return;
    if (task.step < steps.length) {
      const status = steps[task.step];
      setStatus(status);
      if (status === "DOWNLOADING" || status === "RECORDING" || status === "CONVERTING") {
        // like the real worker: the download fills the bar up to where the conversion starts
        const until = status === "CONVERTING" ? 1 : steps.includes("CONVERTING") ? 0.6 : 1;
        let p = task.progress || 0;
        const timer = setInterval(() => {
          if (task.stop) {
            clearInterval(timer);
            halted();
            return;
          }
          p = Math.min(until, p + (status === "RECORDING" ? 0.008 : status === "CONVERTING" ? 0.012 : 0.03) + Math.random() * 0.02);
          task.progress = p;
          emit("task_progress", { service: task.service, id: task.id, progress: p });
          if (p >= until) {
            clearInterval(timer);
            task.step++;
            setTimeout(tick, 250);
          }
        }, 120);
        return;
      }
      task.step++;
      setTimeout(tick, 900);
      return;
    }
    if (failing) {
      task.error = "HTTP Error 403: Forbidden (mock error to check how long messages are shortened)";
      task.progress = 0;
      task.status = "ERROR";
      emit("task_status", view(task));
      emit("log", { service: task.service, msg: `${statusText("ERROR")}: ${task.name} - ${task.error}` });
    } else {
      task.progress = 1;
      task.status = "DONE";
      emit("task_status", view(task));
      emit("log", { service: task.service, msg: `${statusText("DONE")}: ${task.name}` });
    }
  };
  task.resume = () => {
    task.stop = null;
    setStatus("QUEUED");
    setTimeout(tick, 300);
  };
  setTimeout(tick, 400);
}

function queueNames(service, names, fmt, failThird) {
  const strings = bootstrapData.strings;
  emit("log", { service, msg: strings[service.startsWith("spotify") ? "queued_n_tracks" : "queued_n_videos"].replace("{}", names.length).replace("{}", fmt) });
  names.forEach((name, idx) => {
    const task = { id: `mock-${++counter}`, service, name: name.length > 60 ? name.slice(0, 57) + "\u2026" : name, format: fmt, ext: mockExt(fmt), status: "QUEUED", progress: 0, error: "", url: `https://example.com/${service}/${counter}` };
    tasks[service].push(task);
    emit("task_added", view(task));
    emit("log", { service, msg: strings.log_queued.replace("{}", name) });
    simulate(task, failThird && idx === 2);
  });
}

const findTask = (service, id) => (tasks[service] || []).find((t) => t.id === id);

// App update (?update=none: up to date, ?update=error: the check fails, ?update=installfail:
// the install fails half way; without it a newer version is offered).
const MOCK_NOTES = [
  "## DeuMediaDownloader v9.9 - Mock release",
  "",
  "### Neu",
  "- **Updates in der App**: Ein Klick auf das Update-Symbol in der Titelleiste lädt die neue Version und installiert sie.",
  "- Die App startet danach von selbst neu.",
  "",
  "### Fix",
  "- Kleine Fehler in der Warteschlange behoben, siehe [Wiki](https://github.com/EmilDeuOfficial/DeuMediaDownloader/wiki).",
  "",
  "### Download",
  "| Datei | Beschreibung |",
  "|-------|-------------|",
  "| DeuMediaDownloader_Setup.exe | Windows-Installer |",
].join("\n");
let updateCancelled = false;
const updateMode = () => new URLSearchParams(location.search).get("update");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export const mockApi = {
  async check_app_update() {
    await wait(700);
    const strings = bootstrapData.strings;
    const current = bootstrapData.version;
    if (updateMode() === "error") return fail(strings.upd_err_network, { title: strings.upd_title });
    if (updateMode() === "none") return ok({ available: false, current, version: current, notes: "", page: "", name: "", size: 0 });
    return ok({ available: true, current, version: "9.9", notes: MOCK_NOTES, page: "https://github.com/EmilDeuOfficial/DeuMediaDownloader/releases", name: "", size: 50634244 });
  },
  async install_app_update() {
    const strings = bootstrapData.strings;
    updateCancelled = false;
    for (let p = 0; p <= 100; p += 4) {
      if (updateCancelled) return fail(strings.upd_err_cancelled, { title: strings.upd_title });
      if (updateMode() === "installfail" && p >= 60) return fail(strings.upd_err_download, { title: strings.upd_title });
      emit("update_progress", { progress: p / 100 });
      await wait(90);
    }
    await wait(1200);
    return ok();
  },
  async cancel_app_update() {
    updateCancelled = true;
    return ok();
  },
  async bootstrap() {
    if (!bootstrapData) {
      const lang = sessionStorage.getItem("mockLang") || new URLSearchParams(location.search).get("lang");
      const res = await fetch(lang === "de" ? "mock/bootstrap.de.json" : "mock/bootstrap.json");
      bootstrapData = await res.json();
      config = { ...bootstrapData.config };
    }
    return ok({ ...bootstrapData, config: { ...config }, tasks: Object.fromEntries(Object.entries(tasks).map(([k, v]) => [k, v.map(view)])) });
  },
  async set_language(code) {
    sessionStorage.setItem("mockLang", code);
    return ok(code);
  },
  async save_config(partial) {
    config = { ...config, ...partial };
    return ok({ ...config });
  },
  async save_settings(service, partial) {
    config = { ...config, ...partial };
    setTimeout(() => emit("log", { service, msg: "(mock) settings applied" }), 100);
    return ok({ ...config });
  },
  async submit(service, url, outDir, fmt) {
    const strings = bootstrapData.strings;
    if (!(url || "").trim()) return fail(strings[`mb_no_url_${service}`], { title: strings.mb_no_url_title });
    if (!(outDir || "").trim()) return fail(strings.mb_no_outdir, { title: strings.mb_no_outdir_title });
    if (service === "spotify_record" && !recordLoggedIn) {
      setTimeout(() => emit("resolve_error", { service, message: strings.err_rec_login, kind: "login" }), 200);
      return ok();
    }
    if (/fail/i.test(url)) {
      setTimeout(() => {
        emit("log", { service, msg: strings.err_resolving.replace("{}", "mock resolve failure") });
        emit("resolve_error", { service, message: "mock resolve failure", kind: "error" });
      }, 400);
      return ok();
    }
    setTimeout(() => {
      emit("log", { service, msg: "(mock) fetching info" });
      if (LIST_URL.test(url)) {
        const base = SAMPLE_NAMES[service];
        const names = Array.from({ length: 24 }, (_, i) => `${base[i % base.length]} (${i + 1})`);
        const token = `mock-list-${++counter}`;
        pending.set(token, { names, fmt });
        emit("resolve_choice", { service, token, entries: names.map((title, index) => ({ index, title })) });
        return;
      }
      queueNames(service, SAMPLE_NAMES[service], fmt, /err/i.test(url));
      emit("resolve_done", { service });
    }, 600);
    return ok();
  },
  async choose_items(service, token, indices) {
    const offer = pending.get(token);
    if (!offer) return fail(bootstrapData.strings.sel_expired, { title: bootstrapData.strings.sel_title });
    pending.delete(token);
    queueNames(service, indices.map((i) => offer.names[i]), offer.fmt, false);
    emit("resolve_done", { service });
    return ok(true);
  },
  async discard_items(service, token) {
    const known = pending.delete(token);
    emit("resolve_done", { service });
    return ok(known);
  },
  async paste() {
    return ok(new URLSearchParams(location.search).get("clip") || "");
  },
  async pause_task(service, id) {
    const t = findTask(service, id);
    if (!t || service === "spotify_record" || !["QUEUED", "SEARCHING", "DOWNLOADING"].includes(t.status)) return ok(false);
    t.stop = "pause";
    if (t.status === "QUEUED") {
      t.status = "PAUSED";
      emit("task_status", view(t));
    }
    return ok(true);
  },
  async resume_task(service, id) {
    const t = findTask(service, id);
    if (!t || t.status !== "PAUSED") return ok(false);
    t.resume();
    return ok(true);
  },
  async reveal_task(service, id) {
    const t = findTask(service, id);
    if (!t || t.status !== "DONE") return ok(false);
    emit("log", { service, msg: `(mock) Explorer: ${t.name}.${t.ext}` });
    return ok(true);
  },
  async copy_text(text) {
    window.__mockClipboard = text;
    return ok(true);
  },
  async cancel_task(service, id) {
    const t = findTask(service, id);
    if (!t || !["QUEUED", "SEARCHING", "DOWNLOADING", "RECORDING", "CONVERTING", "PAUSED"].includes(t.status)) return ok(false);
    t.stop = "cancel";
    if (t.status === "QUEUED" || t.status === "PAUSED") {
      t.progress = 0;
      t.status = "CANCELLED";
      emit("task_status", view(t));
    }
    return ok(true);
  },
  async clear_done(service) {
    const removed = tasks[service].filter((t) => ["DONE", "ERROR", "CANCELLED"].includes(t.status)).map((t) => t.id);
    tasks[service] = tasks[service].filter((t) => !removed.includes(t.id));
    return ok(removed);
  },
  async record_status() {
    return ok({ logged_in: recordLoggedIn, name: recordLoggedIn ? "Demo User" : "", premium: true });
  },
  async record_login() {
    await new Promise((resolve) => setTimeout(resolve, 800));
    // ?login=badclient: the credentials are wrong
    if (new URLSearchParams(location.search).get("login") === "badclient") {
      return fail(bootstrapData.strings.err_sp_client_id.replace("{}", "https://example.com"), { kind: "api" });
    }
    recordLoggedIn = true;
    return ok({ logged_in: true, name: "Demo User", premium: true });
  },
  async record_cancel_login() {
    return ok();
  },
  async record_logout() {
    recordLoggedIn = false;
    return ok({ logged_in: false, name: "", premium: false });
  },
  async pick_folder(initial) {
    return ok(initial ? initial + "/picked" : "C:/Users/Demo/Music/Picked");
  },
  async pick_file() {
    return ok("C:/Users/Demo/cookies.txt");
  },
  async open_folder() { return ok(); },
  async open_url(url) { window.open(url, "_blank", "noopener"); return ok(); },
  async minimize() { return ok(); },
  async toggle_maximize() { maximized = !maximized; return ok(maximized); },
  async close() { return ok(); },
  async set_view() { maximized = false; return ok(); },
  async save_geometry() { return ok(); },
  async clear_data() { return ok(); },
  async uninstall_ffmpeg() { return ok(); },
  async uninstall_app() { return ok(); },
};
