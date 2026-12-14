import { api, startEvents } from "./bridge.js";
import { setStrings } from "./i18n.js";
import { app } from "./state.js";
import { SERVICES, SERVICE_ORDER } from "./services.js";
import { createLauncher } from "./views/launcher.js";
import { createToolView } from "./views/tool-view.js";
import { installResizeHandles, setResizable } from "./components/resize-handles.js";
import { openSettings } from "./components/settings-modal.js";
import { openUpdate } from "./components/update-modal.js";
import { updates } from "./updates.js";
import { replay } from "./motion.js";
import { alertModal } from "./components/modal.js";
import { installDropTarget } from "./link-intake.js";

// No browser context menu (Reload, Inspect, ...) except where copy/paste is useful.
document.addEventListener("contextmenu", (ev) => {
  if (!ev.target.closest("input, textarea, .log-box, .modal-body")) ev.preventDefault();
});

// This is an app window, not a web page: no reload or browser zoom by keyboard.
document.addEventListener(
  "keydown",
  (ev) => {
    const key = ev.key.toLowerCase();
    if (key === "f5" || (ev.ctrlKey && ["r", "+", "-", "=", "0"].includes(key))) ev.preventDefault();
  },
  true,
);

const root = document.getElementById("app");
const views = {};
let current = null;

async function navigate(name) {
  try {
    await api.set_view(name);
  } catch (err) {
    console.error("set_view failed", err);
  }
  current = name;
  for (const [id, view] of Object.entries(views)) view.el.hidden = id !== name;
  replay(views[name].el, "view-enter");
  setResizable(name !== "launcher");
  // Api.set_view restores a maximized window, so no view may keep showing "restore".
  for (const view of Object.values(views)) view.setMaximized?.(false);
  views[name].refresh?.();
  views[name].focus?.();
}

// A new language needs new views: reload the page and come back to the same place. Downloads
// run in Python and are listed again by bootstrap().
const RESUME_KEY = "resume";
document.addEventListener("app:reload", () => {
  const urls = Object.fromEntries(Object.entries(views).map(([id, view]) => [id, view.getUrl?.() || ""]));
  sessionStorage.setItem(RESUME_KEY, JSON.stringify({ view: current, urls }));
  location.reload();
});

function takeResume() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(RESUME_KEY)) || {};
    sessionStorage.removeItem(RESUME_KEY);
    return saved;
  } catch {
    return {};
  }
}

async function boot() {
  const data = await api.bootstrap();
  const resume = takeResume();
  setStrings(data.strings);
  document.documentElement.lang = data.lang;
  app.set({
    appName: data.app_name,
    version: data.version,
    lang: data.lang,
    ffmpegOk: data.ffmpeg_ok,
    ffmpegBySetup: !!data.ffmpeg_by_setup,
    config: data.config,
    options: data.options,
  });

  views.launcher = createLauncher({
    appTitle: data.strings.launcher_title || data.app_name,
    onChoose: (id) => navigate(id),
    onMinimize: () => api.minimize().catch(() => {}),
    onClose: () => api.close().catch(() => {}),
  });

  for (const id of SERVICE_ORDER) {
    const view = createToolView(SERVICES[id], {
      onBack: () => navigate("launcher"),
      onSettings: openSettings,
      onUpdate: openUpdate,
    });
    const serviceIds = SERVICES[id].record ? [id, SERVICES[id].record.id] : [id];
    view.restoreTasks(serviceIds.flatMap((sid) => (data.tasks && data.tasks[sid]) || []));
    views[id] = view;
  }

  for (const view of Object.values(views)) {
    view.el.hidden = true;
    root.append(view.el);
  }
  installResizeHandles();
  startEvents();
  await navigate(views[resume.view] ? resume.view : "launcher");
  for (const [id, url] of Object.entries(resume.urls || {})) if (url) views[id]?.setUrl?.(url);
  views[current].focus?.();
  // A link dropped on a downloader goes into its URL field; the launcher takes no drops.
  installDropTarget({
    isActive: () => current !== null && current !== "launcher",
    onLink: (url) => views[current]?.setUrl?.(url),
  });
  updates.check({ quiet: true });
  if (data.config_warning) await alertModal(data.strings.config_title, data.config_warning, "error");
}

boot().catch((err) => {
  console.error("boot failed", err);
  root.textContent = `Failed to start: ${err.message}`;
});
