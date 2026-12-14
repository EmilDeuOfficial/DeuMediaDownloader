"""The object exposed to JavaScript as window.pywebview.api.

Every public method returns {"ok": True, "data": ...} or {"ok": False, "error": str}
(plus "title" for user-facing validation errors) and never raises. All attributes are
private because pywebview walks the public attributes of the exposed object.
"""
import functools
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import app_update
from . import clipboard
from . import updater
from . import config
from .config import (
    APP_NAME,
    APP_VERSION,
    AUDIO_FORMATS,
    AUDIO_GROUPS,
    DEFAULT_CONFIG,
    IG_FILENAME_TEMPLATES,
    SC_FILENAME_TEMPLATES,
    SP_FILENAME_TEMPLATES,
    T,
    TT_COOKIE_BROWSERS,
    TT_FILENAME_TEMPLATES,
    VIDEO_FORMATS,
    VIDEO_GROUPS,
    WIKI_PAGES,
    YT_FILENAME_TEMPLATES,
    active_strings,
    current_language,
)

log = logging.getLogger(__name__)

LAUNCHER_SIZE = (900, 330)
TOOL_DEFAULT_SIZE = (820, 720)
TOOL_MIN_SIZE = (700, 600)
GEOMETRY_KEYS = {
    "spotify": "sp_win_geo",
    "youtube": "yt_win_geo",
    "tiktok": "tt_win_geo",
    "soundcloud": "sc_win_geo",
    "instagram": "ig_win_geo",
    "launcher": "launcher_pos",
}
_APP_ID = "{8F3A2B1C-4D5E-6F7A-8B9C-0D1E2F3A4B5C}_is1"
# Written by installer.iss for each tool the setup installed itself.
_SETUP_STATE_KEY = r"Software\DeuMediaDownloader"


def installed_by_setup(value_name: str) -> bool:
    """True if the setup installed this tool (see installer.iss), so removing it is safe."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SETUP_STATE_KEY) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return value == 1
    except OSError:
        return False


class ApiError(Exception):
    def __init__(self, message: str, title: str = ""):
        super().__init__(message)
        self.title = title


def _safe(fn: Callable) -> Callable:
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return {"ok": True, "data": fn(self, *args, **kwargs)}
        except ApiError as exc:
            res = {"ok": False, "error": str(exc)}
            if exc.title:
                res["title"] = exc.title
            return res
        except Exception as exc:
            res = {"ok": False, "error": str(exc) or exc.__class__.__name__}
            if getattr(exc, "kind", ""):
                res["kind"] = exc.kind
            return res
    return wrapper


def format_geometry(w: int, h: int, x: int, y: int) -> str:
    return f"{int(w)}x{int(h)}+{int(x)}+{int(y)}"


_GEO_RE = re.compile(r"^\s*(?:(\d+)x(\d+))?(?:([+-])(-?\d+)([+-])(-?\d+))?\s*$")


def parse_geometry(text: str) -> Tuple[Optional[int], Optional[int], Optional[int], Optional[int]]:
    """Parse a Tk-style geometry string ("WxH+X+Y", "+X+Y", "WxH"). Unknown parts are None."""
    m = _GEO_RE.match(text or "")
    if not m:
        return None, None, None, None

    def signed(sign: Optional[str], num: Optional[str]) -> Optional[int]:
        if num is None:
            return None
        value = int(num)
        return -value if sign == "-" and value > 0 else value

    w = int(m.group(1)) if m.group(1) else None
    h = int(m.group(2)) if m.group(2) else None
    return w, h, signed(m.group(3), m.group(4)), signed(m.group(5), m.group(6))


def _default_spawn(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


class Api:
    def __init__(self, emitter: Any, runtimes: Dict[str, Any], ffmpeg_ok: bool,
                 spawn: Optional[Callable[[Callable[[], None]], None]] = None,
                 session: Any = None, app_updater: Optional[app_update.AppUpdater] = None):
        self._em = emitter
        self._rt = runtimes
        self._ffmpeg_ok = ffmpeg_ok
        self._spawn = spawn or _default_spawn
        self._session = session
        self._app_updater = app_updater or app_update.AppUpdater()
        self._window: Any = None
        self._view: Optional[str] = None
        self._maximized = False
        self._normal_geo = ""
        self._started = False
        self._data_cleared = False

    # ------------------------------------------------------------- plumbing
    def attach_window(self, window: Any) -> None:
        self._window = window
        events = getattr(window, "events", None)
        if events is not None:
            events.closing += self._on_closing

    def _on_closing(self) -> None:
        self._save_geometry(self._view)
        self._close_session()

    def _close_session(self) -> None:
        """The hidden Spotify player window would keep the app running after the main window closes."""
        if self._session is not None:
            self._session.close()

    def _load(self) -> dict:
        if self._data_cleared:
            return dict(DEFAULT_CONFIG)
        return config.load_config()

    def _store(self, cfg: dict) -> None:
        if not self._data_cleared:
            config.save_config(cfg)

    def _runtime(self, service: str) -> Any:
        rt = self._rt.get(service)
        if rt is None:
            raise ApiError(f"Unknown service: {service}")
        return rt

    def _screen_size(self) -> Tuple[int, int]:
        try:
            import webview
            s = webview.screens[0]
            return int(s.width), int(s.height)
        except Exception as exc:
            log.debug("Screen size unknown, assuming 1920x1080: %s", exc)
            return 1920, 1080

    # ------------------------------------------------------------ bootstrap
    @_safe
    def bootstrap(self) -> dict:
        cfg = self._load()
        if not self._started:
            self._started = True
            for rt in self._rt.values():
                self._spawn(lambda rt=rt: rt.configure(cfg))
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "lang": current_language(),
            "strings": active_strings(),
            "config": cfg,
            "config_warning": config.take_load_problem(),
            "ffmpeg_ok": self._ffmpeg_ok,
            "ffmpeg_by_setup": installed_by_setup("FFmpegInstalledBySetup"),
            "ytdlp_version": updater.active_versions().get("yt-dlp", ""),
            "options": {
                "audio_formats": list(AUDIO_FORMATS),
                "video_formats": list(VIDEO_FORMATS),
                "audio_groups": AUDIO_GROUPS,
                "video_groups": VIDEO_GROUPS,
                "sp_templates": [[k, v] for k, v in SP_FILENAME_TEMPLATES.items()],
                "yt_templates": [[k, v] for k, v in YT_FILENAME_TEMPLATES.items()],
                "tt_templates": [[k, v] for k, v in TT_FILENAME_TEMPLATES.items()],
                "sc_templates": [[k, v] for k, v in SC_FILENAME_TEMPLATES.items()],
                "ig_templates": [[k, v] for k, v in IG_FILENAME_TEMPLATES.items()],
                "cookie_browsers": [[k, v] for k, v in TT_COOKIE_BROWSERS.items()],
                "wiki": dict(WIKI_PAGES),
                "languages": [[k, v] for k, v in config.LANGUAGES.items()],
            },
            "tasks": {sid: rt.tasks() for sid, rt in self._rt.items()},
        }

    # --------------------------------------------------------------- config
    @_safe
    def set_language(self, code: str) -> str:
        """Switch the language; the page reloads itself afterwards to show it everywhere."""
        config.set_language(code)
        return current_language()

    @_safe
    def save_config(self, partial: dict) -> dict:
        cfg = self._load()
        cfg.update(partial)
        self._store(cfg)
        return cfg

    @_safe
    def save_settings(self, service: str, partial: dict) -> dict:
        rt = self._runtime(service)
        cfg = self._load()
        cfg.update(partial)
        self._store(cfg)
        self._spawn(lambda: rt.configure(cfg))
        if service == "spotify" and "spotify_record" in self._rt:
            self._spawn(lambda: self._rt["spotify_record"].configure(cfg))   # same credentials
        return cfg

    # ------------------------------------------------------------ downloads
    @_safe
    def submit(self, service: str, url: str, out_dir: str, fmt: str) -> None:
        rt = self._runtime(service)
        url = (url or "").strip()
        out_dir = (out_dir or "").strip()
        if not url:
            raise ApiError(T(f"mb_no_url_{service}"), T("mb_no_url_title"))
        if not out_dir:
            raise ApiError(T("mb_no_outdir"), T("mb_no_outdir_title"))
        rt.submit(url, out_dir, fmt)

    @_safe
    def choose_items(self, service: str, token: str, indices: list) -> bool:
        """Queue the entries the user ticked in the list that submit() offered."""
        if not self._runtime(service).choose(token, [i for i in indices or [] if isinstance(i, int)]):
            raise ApiError(T("sel_expired"), T("sel_title"))
        return True

    @_safe
    def discard_items(self, service: str, token: str) -> bool:
        """The user closed the list without choosing."""
        return self._runtime(service).discard(token)

    @_safe
    def clear_done(self, service: str) -> list:
        return self._runtime(service).clear_done()

    @_safe
    def pause_task(self, service: str, task_id: str) -> bool:
        return self._runtime(service).pause(task_id)

    @_safe
    def resume_task(self, service: str, task_id: str) -> bool:
        return self._runtime(service).resume(task_id)

    @_safe
    def cancel_task(self, service: str, task_id: str) -> bool:
        return self._runtime(service).cancel(task_id)

    @_safe
    def reveal_task(self, service: str, task_id: str) -> bool:
        """Open Explorer with the finished file of a task selected. Only files the app itself
        downloaded can be shown, the page never passes a path."""
        path = self._runtime(service).output_file(task_id)
        if not path:
            return False
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        return True

    @_safe
    def copy_text(self, text: str) -> bool:
        return clipboard.write_text(str(text or ""))

    # ------------------------------------------------------ Spotify recording
    def _recorder(self) -> Any:
        if self._session is None:
            raise ApiError("Recording is not available.")
        return self._session

    @_safe
    def record_status(self) -> dict:
        return self._recorder().status()

    @_safe
    def record_login(self) -> dict:
        return self._recorder().login()

    @_safe
    def record_cancel_login(self) -> None:
        self._recorder().cancel_login()

    @_safe
    def record_logout(self) -> dict:
        return self._recorder().logout()

    # -------------------------------------------------------------- dialogs
    def _dialog(self, kind: str, directory: str = "", file_types: tuple = ()) -> Optional[str]:
        import webview
        kinds = webview.FileDialog
        dialog = kinds.FOLDER if kind == "folder" else kinds.OPEN
        result = self._window.create_file_dialog(
            dialog, directory=directory or "", allow_multiple=False, file_types=file_types)
        return str(result[0]) if result else None

    @_safe
    def pick_folder(self, initial: str = "") -> Optional[str]:
        return self._dialog("folder", initial)

    @_safe
    def pick_file(self, kind: str = "cookies") -> Optional[str]:
        if kind == "cookies":
            return self._dialog("file", file_types=("Cookies (*.txt)", "All files (*.*)"))
        raise ApiError(f"Unknown file kind: {kind}")

    @_safe
    def paste(self) -> str:
        return clipboard.read_text().strip()

    @_safe
    def open_folder(self, path: str) -> None:
        os.startfile(path)  # type: ignore[attr-defined]  # Windows only

    @_safe
    def open_url(self, url: str) -> None:
        if not url.startswith(("http://", "https://")):
            raise ApiError("Only http(s) URLs can be opened.")
        webbrowser.open(url)

    # --------------------------------------------------------------- window
    @_safe
    def minimize(self) -> None:
        self._window.minimize()

    @_safe
    def toggle_maximize(self) -> bool:
        """Maximize or restore; returns True when the window is maximized afterwards."""
        if self._maximized:
            self._window.restore()
            self._maximized = False
        else:
            self._normal_geo = self._current_geometry()
            self._window.maximize()
            self._maximized = True
        return self._maximized

    @_safe
    def get_rect(self) -> dict:
        win = self._window
        return {"x": win.x, "y": win.y, "w": win.width, "h": win.height}

    @_safe
    def resize_to(self, w: int, h: int, fix: str = "") -> None:
        """Resize from a JS edge handle. `fix` holds the edges that must stay in place
        ("E" when dragging the west edge, "S" when dragging the north edge)."""
        if self._view in (None, "launcher") or self._maximized:
            return
        from webview.window import FixPoint

        flags = FixPoint.NORTH | FixPoint.WEST
        if "E" in fix:
            flags = (flags & ~FixPoint.WEST) | FixPoint.EAST
        if "S" in fix:
            flags = (flags & ~FixPoint.NORTH) | FixPoint.SOUTH
        self._window.resize(
            max(int(w), TOOL_MIN_SIZE[0]), max(int(h), TOOL_MIN_SIZE[1]), flags)

    @_safe
    def close(self) -> None:
        self._save_geometry(self._view)
        self._close_session()
        self._window.destroy()

    @_safe
    def set_view(self, view: str) -> None:
        if view not in GEOMETRY_KEYS:
            raise ApiError(f"Unknown view: {view}")
        if self._maximized:
            self._window.restore()
            self._maximized = False
        self._save_geometry(self._view)
        cfg = self._load()
        w, h, x, y = parse_geometry(cfg.get(GEOMETRY_KEYS[view], ""))
        if view == "launcher":
            w, h = LAUNCHER_SIZE
        else:
            w, h = (w or TOOL_DEFAULT_SIZE[0], h or TOOL_DEFAULT_SIZE[1])
            w, h = max(w, TOOL_MIN_SIZE[0]), max(h, TOOL_MIN_SIZE[1])
        if x is None or y is None:
            sw, sh = self._screen_size()
            x, y = (sw - w) // 2, (sh - h) // 2
        self._window.resize(w, h)
        self._window.move(x, y)
        self._view = view

    @_safe
    def save_geometry(self, view: str) -> None:
        self._save_geometry(view)

    def _current_geometry(self) -> str:
        win = self._window
        return format_geometry(win.width, win.height, win.x, win.y)

    def _save_geometry(self, view: Optional[str]) -> None:
        if view is None or self._data_cleared or self._window is None:
            return
        cfg = self._load()
        if view == "launcher":
            value = f"+{self._window.x}+{self._window.y}"
        elif self._maximized:
            value = self._normal_geo
        else:
            value = self._current_geometry()
        if not value:
            return
        cfg[GEOMETRY_KEYS[view]] = value
        self._store(cfg)

    # ---------------------------------------------------------- app update
    @_safe
    def check_app_update(self) -> dict:
        try:
            return self._app_updater.check()
        except app_update.UpdateError as exc:
            raise ApiError(T(exc.key), T("upd_title"))

    @_safe
    def install_app_update(self) -> None:
        """Download the setup of the release found by check_app_update and run it silently.
        The setup closes this app, replaces it and starts the new version."""
        if not getattr(sys, "frozen", False):
            raise ApiError(T("upd_err_not_installed"), T("upd_title"))
        last = [-1]

        def progress(value: float) -> None:
            percent = int(value * 100)
            if percent != last[0]:
                last[0] = percent
                self._em.emit("update_progress", {"progress": value})

        try:
            setup = self._app_updater.download(progress)
        except app_update.UpdateError as exc:
            raise ApiError(T(exc.key), T("upd_title"))
        if not self._start_setup(setup):
            raise ApiError(T("upd_err_start"), T("upd_title"))
        self._save_geometry(self._view)
        self._close_session()
        self._window.destroy()
        self._exit_soon()

    @staticmethod
    def _exit_soon(delay: float = 5.0) -> None:
        """The setup replaces this .exe, so the process has to be gone even when a stray
        thread or window keeps it alive after the main window was destroyed."""
        timer = threading.Timer(delay, os._exit, args=(0,))
        timer.daemon = True
        timer.start()

    @_safe
    def cancel_app_update(self) -> None:
        self._app_updater.cancel()

    @staticmethod
    def _start_setup(setup: Path) -> bool:
        """Run the setup with admin rights (UAC prompt). False if it was not started,
        for example because the prompt was declined."""
        import ctypes
        cmd = app_update.setup_command(setup)
        # ShellExecuteW returns a value above 32 on success.
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", cmd["file"], cmd["params"], None, 1)
        if result <= 32:
            log.warning("Starting the update setup failed (ShellExecute code %s)", result)
        return result > 32

    # ---------------------------------------------------------- maintenance
    @_safe
    def clear_data(self) -> None:
        self._data_cleared = True
        shutil.rmtree(config.CONFIG_FILE.parent, ignore_errors=True)

    @_safe
    def uninstall_ffmpeg(self) -> None:
        if not installed_by_setup("FFmpegInstalledBySetup"):
            raise ApiError(T("ffmpeg_not_by_setup"))
        subprocess.Popen(
            ["winget", "uninstall", "yt-dlp.FFmpeg", "--accept-source-agreements"],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    @_safe
    def uninstall_app(self) -> None:
        uninstaller = self._find_uninstaller()
        if not uninstaller:
            raise ApiError(T("no_uninstaller"))
        import ctypes
        # ShellExecuteW with "runas" makes Windows show the UAC prompt for the uninstaller.
        ctypes.windll.shell32.ShellExecuteW(None, "runas", uninstaller, None, None, 1)
        self._window.destroy()

    @staticmethod
    def _find_uninstaller() -> Optional[str]:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (
                rf"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{_APP_ID}",
                rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{_APP_ID}",
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        raw, _ = winreg.QueryValueEx(key, "UninstallString")
                        path = raw.strip().strip('"')
                        if Path(path).exists():
                            return path
                except Exception as exc:
                    log.debug("No uninstaller entry under %s: %s", sub, exc)
                    continue

        exe_dir = Path(sys.executable).parent
        for name in ("unins000.exe", "uninstall.exe"):
            candidate = exe_dir / name
            if candidate.exists():
                return str(candidate)

        for base in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ):
            candidate = base / "DeuMediaDownloader" / "unins000.exe"
            if candidate.exists():
                return str(candidate)
        return None
