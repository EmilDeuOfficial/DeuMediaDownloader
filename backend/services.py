"""Per-service runtimes: resolve a URL, queue tasks, forward task updates as events.

This is the logic that used to live inside the three Tk apps in ui.py. A
ServiceRuntime knows nothing about the window; it only talks to an Emitter.
"""
import logging
import os
import sys
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .config import AUDIO_FORMATS, T, VIDEO_FORMATS, WIKI_PAGES
from .errors import short_error
from .downloader import (
    DownloadStatus,
    DownloadTask,
    InstagramDownloadManager,
    InstagramTask,
    SoundCloudDownloadManager,
    SoundCloudTask,
    SpotifyClient,
    SpotifyDownloadManager,
    TikTokDownloadManager,
    TikTokTask,
    YouTubeClient,
    YouTubeDownloadManager,
    YouTubeTask,
    _apply_template,
    extract_instagram_entries,
    extract_soundcloud_entries,
    extract_tiktok_entries,
    extract_youtube_entries,
    is_youtube_url,
    remove_partial_files,
)
from . import spotify_errors
from .record import SpotifyRecordManager

log = logging.getLogger(__name__)

SERVICE_IDS = ("spotify", "youtube", "tiktok", "soundcloud", "instagram")
_NAME_MAX = 60
_FINISHED = (DownloadStatus.DONE, DownloadStatus.ERROR, DownloadStatus.CANCELLED)
# Lists the user has not answered yet (playlist, profile or channel waiting for the choice).
_MAX_PENDING = 8
# A task in one of these states can be paused or cancelled; CONVERTING and EMBEDDING are short
# ffmpeg steps that are not interrupted.
_INTERRUPTIBLE = (DownloadStatus.QUEUED, DownloadStatus.SEARCHING, DownloadStatus.DOWNLOADING,
                  DownloadStatus.RECORDING)


def _short(text: str, limit: int) -> str:
    return text[:limit] + "…" if len(text) > limit else text


def _default_open(path: str) -> None:
    try:
        os.startfile(path)  # type: ignore[attr-defined]  # Windows only
    except Exception as exc:
        log.warning("Could not open %s: %s", path, exc)


def _default_spawn(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


@dataclass
class ResolveContext:
    log: Callable[[str], None]
    client: Any
    config: dict


@dataclass
class ServiceSpec:
    id: str
    concurrency_key: str
    open_folder_key: str
    make_manager: Callable[[int, bool], Any]
    resolve: Callable[[str, ResolveContext], list]
    make_task: Callable[[Any, str, str], Any]
    task_name: Callable[[Any, dict], str]
    log_name: Callable[[Any], str]
    queued_key: str
    init_client: Optional[Callable[[dict, Callable[[str], None]], Any]] = None
    needs_client: bool = False
    can_pause: bool = True
    # Returns {"message", "kind"} when a submit cannot start (for example "not logged in").
    precheck: Optional[Callable[[], Optional[dict]]] = None


def item_label(item: Any) -> str:
    """Text for an entry in the list the user picks from."""
    if isinstance(item, dict):
        return str(item.get("title") or item.get("url") or "")
    name = getattr(item, "display_name", None)
    return str(name() if callable(name) else item)


def _status_text(status: DownloadStatus) -> str:
    """Status name in the active language (falls back to the enum's English value)."""
    key = f"status_{status.name.lower()}"
    text = T(key)
    return status.value if text == key else text


def task_url(task: Any) -> str:
    """Link the task was downloaded from (shown in the queue's "Copy link" menu)."""
    url = getattr(task, "url", "") or ""
    if url:
        return url
    track = getattr(task, "track", None)
    track_id = getattr(track, "track_id", "") or ""
    if track_id.startswith(("http://", "https://")):
        return track_id                      # a YouTube link pasted into the Spotify view
    return f"https://open.spotify.com/track/{track_id}" if track_id else ""


def serialize_task(spec: ServiceSpec, task: Any, config: dict) -> dict:
    status: DownloadStatus = task.status
    label = _status_text(status)
    if status == DownloadStatus.ERROR and task.error_msg:
        # Short version for the queue; the full text goes to the log, the tooltip and stderr.
        label = f"{label}: {short_error(task.error_msg)}"
    fmt = getattr(task, "format_name", "")
    info = AUDIO_FORMATS.get(fmt) or VIDEO_FORMATS.get(fmt) or {}
    return {
        "id": task.task_id,
        "service": spec.id,
        "name": spec.task_name(task, config),
        "format": fmt,
        "ext": info.get("ext", ""),
        "status": status.name,
        "label": label,
        "progress": task.progress,
        "error": task.error_msg,
        "can_pause": spec.can_pause,
        "url": task_url(task),
    }


def _print_error(name: str, message: str) -> None:
    """Full error in the log file and on stderr (visible when the app is started from a terminal)."""
    log.error("%s: %s", name, message)
    try:
        if sys.stderr:
            sys.stderr.write(f"[ERROR] {name}: {message}\n")
    except (OSError, ValueError):
        pass  # no console (windowed .exe) or stderr already closed


def _status_log_line(name: str, task: Any) -> str:
    if task.status == DownloadStatus.DONE:
        return T("log_done").format(name)
    if task.status == DownloadStatus.ERROR:
        return T("log_error").format(name, task.error_msg)
    return f"{_status_text(task.status)}: {name}"


class ServiceRuntime:
    def __init__(self, spec: ServiceSpec, emitter: Any, ffmpeg_ok: bool,
                 opener: Optional[Callable[[str], None]] = None,
                 spawn: Optional[Callable[[Callable[[], None]], None]] = None):
        self._spec = spec
        self._em = emitter
        self._ffmpeg_ok = ffmpeg_ok
        self._opener = opener or _default_open
        self._spawn = spawn or _default_spawn
        self._config: dict = {}
        self._client: Any = None
        self._manager: Any = None
        self._workers: Optional[int] = None
        self._tasks: Dict[str, Any] = {}
        self._notified: set = set()  # task ids whose on_done was already handled
        # token -> (items, out_dir, fmt) of a resolved list that waits for the user's choice
        self._pending: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ setup
    def configure(self, config: dict) -> None:
        self._config = dict(config)
        if self._spec.init_client:
            self._client = self._spec.init_client(self._config, self._log)
        workers = int(self._config.get(self._spec.concurrency_key, 2))
        if self._manager is None or workers != self._workers:
            self._manager = self._spec.make_manager(workers, self._ffmpeg_ok)
            self._workers = workers

    # ---------------------------------------------------------------- queries
    def tasks(self) -> List[dict]:
        with self._lock:
            return [serialize_task(self._spec, t, self._config) for t in self._tasks.values()]

    def clear_done(self) -> List[str]:
        with self._lock:
            done = [tid for tid, t in self._tasks.items() if t.status in _FINISHED]
            for tid in done:
                del self._tasks[tid]
        return done

    # ----------------------------------------------------------------- submit
    def submit(self, url: str, out_dir: str, fmt: str) -> None:
        if self._spec.needs_client and self._client is None:
            self._em.emit("resolve_error", {
                "service": self._spec.id, "message": T("mb_api_msg").format(WIKI_PAGES["spotify_api"]), "kind": "api",
            })
            return
        problem = self._spec.precheck() if self._spec.precheck else None
        if problem:
            self._em.emit("resolve_error", {"service": self._spec.id, **problem})
            return
        self._spawn(lambda: self._resolve_and_queue(url, out_dir, fmt))

    def _resolve_and_queue(self, url: str, out_dir: str, fmt: str) -> None:
        try:
            ctx = ResolveContext(log=self._log, client=self._client, config=self._config)
            items = self._spec.resolve(url, ctx)
            if len(items) > 1:
                self._offer(items, out_dir, fmt)
                return
            self._queue_all(items, out_dir, fmt)
            self._em.emit("resolve_done", {"service": self._spec.id})
        except Exception as exc:
            explained = spotify_errors.explain(exc) if self._spec.needs_client else None
            msg, kind = explained or (str(exc), "error")
            if explained:
                log.warning("Spotify error while resolving: %s", exc)
            self._log(T("err_resolving").format(msg))
            self._em.emit("resolve_error", {
                "service": self._spec.id, "message": msg, "kind": kind,
            })

    def _queue_all(self, items: list, out_dir: str, fmt: str) -> None:
        self._log(T(self._spec.queued_key).format(len(items), fmt))
        for item in items:
            self._queue(item, out_dir, fmt)

    # ------------------------------------------------------ choose from a list
    def _offer(self, items: list, out_dir: str, fmt: str) -> None:
        """A playlist, profile or channel: show its entries first and queue what the user ticks."""
        token = uuid.uuid4().hex
        with self._lock:
            while len(self._pending) >= _MAX_PENDING:
                del self._pending[next(iter(self._pending))]
            self._pending[token] = (items, out_dir, fmt)
        self._em.emit("resolve_choice", {
            "service": self._spec.id,
            "token": token,
            "entries": [{"index": i, "title": item_label(item)} for i, item in enumerate(items)],
        })

    def choose(self, token: str, indices: List[int]) -> bool:
        """Queue the entries of an offered list whose positions are in `indices`.
        False if the list is gone (answered twice, or pushed out by newer lists)."""
        with self._lock:
            pending = self._pending.pop(token, None)
        if pending is None:
            return False
        items, out_dir, fmt = pending
        wanted = sorted({i for i in indices if isinstance(i, int) and 0 <= i < len(items)})
        try:
            if wanted:
                self._queue_all([items[i] for i in wanted], out_dir, fmt)
        finally:
            self._em.emit("resolve_done", {"service": self._spec.id})
        return True

    def discard(self, token: str) -> bool:
        """The user closed the list without choosing."""
        with self._lock:
            known = self._pending.pop(token, None) is not None
        self._em.emit("resolve_done", {"service": self._spec.id})
        return known

    def _queue(self, item: Any, out_dir: str, fmt: str) -> None:
        spec = self._spec
        task = spec.make_task(item, out_dir, fmt)
        task.on_progress = self._on_progress
        task.on_status = self._on_status
        task.on_done = self._on_done
        with self._lock:
            self._tasks[task.task_id] = task
        self._em.emit("task_added", serialize_task(spec, task, self._config))
        self._log(T("log_queued").format(spec.log_name(task)))
        self._manager.submit(task)

    # -------------------------------------------------------------- callbacks
    def _on_progress(self, task: Any) -> None:
        self._em.emit_progress(self._spec.id, task.task_id, task.progress)

    def _on_status(self, task: Any) -> None:
        self._em.emit("task_status", serialize_task(self._spec, task, self._config))
        self._log(_status_log_line(self._spec.log_name(task), task))
        if task.status == DownloadStatus.ERROR:
            _print_error(self._spec.log_name(task), task.error_msg)

    def _on_done(self, task: Any) -> None:
        self._em.emit("task_status", serialize_task(self._spec, task, self._config))
        with self._lock:
            if task.task_id in self._notified:
                return
            self._notified.add(task.task_id)
            all_done = all(t.status in _FINISHED for t in self._tasks.values())
        if all_done and self._config.get(self._spec.open_folder_key, False):
            self._opener(task.output_dir)

    # ------------------------------------------------------- pause / cancel
    def _task(self, task_id: str) -> Any:
        with self._lock:
            return self._tasks.get(task_id)

    def output_file(self, task_id: str) -> str:
        """The finished file of a task, or "" when it has none (yet)."""
        task = self._task(task_id)
        if task is None or task.status != DownloadStatus.DONE:
            return ""
        path = getattr(task, "output_file", "") or ""
        return path if path and os.path.isfile(path) else ""

    def _set_status(self, task: Any, status: DownloadStatus, progress: Optional[float] = None) -> None:
        task.status = status
        task.error_msg = ""
        if progress is not None:
            task.progress = progress
        if task.on_status:
            task.on_status(task)

    def pause(self, task_id: str) -> bool:
        """Pause a queued or running task. A running download stops and keeps its partial
        file (the worker sets the status); a waiting task is paused right away."""
        task = self._task(task_id)
        if task is None or not self._spec.can_pause or task.status not in _INTERRUPTIBLE:
            return False
        task.stop = "pause"
        if task.status == DownloadStatus.QUEUED:
            self._set_status(task, DownloadStatus.PAUSED)
        return True

    def resume(self, task_id: str) -> bool:
        """Put a paused task back into the queue; yt-dlp continues from the partial file."""
        task = self._task(task_id)
        if task is None or task.status != DownloadStatus.PAUSED:
            return False
        task.stop = None
        with self._lock:
            self._notified.discard(task_id)
        self._set_status(task, DownloadStatus.QUEUED)
        self._manager.submit(task)
        return True

    def cancel(self, task_id: str) -> bool:
        """Cancel a queued, paused or running task and remove its partial files. A conversion
        can be cancelled too (it can take minutes for a long video); the worker stops it."""
        task = self._task(task_id)
        if task is None or task.status not in _INTERRUPTIBLE + (DownloadStatus.PAUSED, DownloadStatus.CONVERTING):
            return False
        task.stop = "cancel"
        if task.status in (DownloadStatus.QUEUED, DownloadStatus.PAUSED):
            remove_partial_files(task)
            self._set_status(task, DownloadStatus.CANCELLED, progress=0.0)
            self._on_done(task)
        return True

    def _log(self, msg: str) -> None:
        self._em.emit("log", {"service": self._spec.id, "msg": msg})


# ---------------------------------------------------------------------------
# Real service definitions
# ---------------------------------------------------------------------------

def _spotify_init_client(config: dict, log: Callable[[str], None]) -> Any:
    cid = config.get("spotify_client_id", "")
    csec = config.get("spotify_client_secret", "")
    if not (cid and csec):
        log(T("no_credentials"))
        return None
    try:
        client = SpotifyClient(cid, csec)
        log(T("spotify_init"))
        return client
    except Exception as exc:
        explained = spotify_errors.explain(exc)
        log(T("spotify_auth_err").format(explained[0] if explained else exc))
        return None


def _is_youtube_playlist(url: str) -> bool:
    return "playlist?list=" in url or ("/playlist" in url and "watch?v=" not in url)


def _spotify_resolve(url: str, ctx: ResolveContext) -> list:
    if is_youtube_url(url):
        ctx.log(T("fetching_youtube"))
        yt = YouTubeClient()
        if _is_youtube_playlist(url):
            return yt.get_playlist_tracks(url)
        return [yt.get_track_info(url)]

    if ctx.client is None:
        raise ValueError(T("no_credentials"))
    kind, sp_id = ctx.client.parse_url(url)
    ctx.log(T("fetching_spotify").format(kind))
    if kind == "track":
        return [ctx.client.get_track_info(sp_id)]
    if kind == "playlist":
        return ctx.client.get_playlist_tracks(sp_id)
    if kind == "album":
        return ctx.client.get_album_tracks(sp_id)
    raise ValueError(f"Unknown type: {kind}")


def _record_resolve(url: str, ctx: ResolveContext) -> list:
    if is_youtube_url(url):
        raise ValueError(T("err_rec_youtube"))
    return _spotify_resolve(url, ctx)


def _record_precheck(session: Any) -> Callable[[], Optional[dict]]:
    def check() -> Optional[dict]:
        status = session.status()
        if not status["logged_in"]:
            return {"message": T("err_rec_login"), "kind": "login"}
        if status["premium"] is False:
            return {"message": T("err_rec_premium"), "kind": "error"}
        return None
    return check


def _spotify_task_name(task: DownloadTask, cfg: dict) -> str:
    tmpl = cfg.get("sp_filename_template", "{artist} - {title}")
    t = task.track
    name = _apply_template(tmpl, artist=t.artist, title=t.title,
                           album=t.album or "", year=t.year or "")
    return _short(name, _NAME_MAX - 3)


def _flat_task_name(template_key: str) -> Callable[[Any, dict], str]:
    def name_of(task: Any, cfg: dict) -> str:
        tmpl = cfg.get(template_key, "{title}")
        raw = task.display_name()
        parts = raw.split(" - ", 1) if " - " in raw else ["", raw]
        name = _apply_template(tmpl, artist=parts[0].strip(), title=parts[1].strip())
        return _short(name, _NAME_MAX - 3)
    return name_of


def _youtube_resolve(url: str, ctx: ResolveContext) -> list:
    ctx.log(T("fetching_youtube"))
    return extract_youtube_entries(url)


def _tiktok_resolve(url: str, ctx: ResolveContext) -> list:
    ctx.log(T("fetching_tiktok"))
    return extract_tiktok_entries(url)


def _soundcloud_resolve(url: str, ctx: ResolveContext) -> list:
    ctx.log(T("fetching_soundcloud"))
    return extract_soundcloud_entries(url)


def _instagram_resolve(url: str, ctx: ResolveContext) -> list:
    ctx.log(T("fetching_instagram"))
    return extract_instagram_entries(url)


def _spotify_spec() -> ServiceSpec:
    return ServiceSpec(
        id="spotify",
        concurrency_key="concurrent_downloads",
        open_folder_key="sp_open_folder",
        make_manager=SpotifyDownloadManager,
        resolve=_spotify_resolve,
        make_task=lambda track, out_dir, fmt: DownloadTask(
            task_id=str(uuid.uuid4()), track=track, output_dir=out_dir, format_name=fmt),
        task_name=_spotify_task_name,
        log_name=lambda task: task.track.display_name(),
        queued_key="queued_n_tracks",
        init_client=_spotify_init_client,
        needs_client=True,
    )


def _spotify_record_spec(session: Any) -> ServiceSpec:
    return ServiceSpec(
        id="spotify_record",
        concurrency_key="sp_rec_concurrent",
        open_folder_key="sp_open_folder",
        make_manager=lambda workers, ffmpeg_ok: SpotifyRecordManager(ffmpeg_ok, session),
        resolve=_record_resolve,
        make_task=lambda track, out_dir, fmt: DownloadTask(
            task_id=str(uuid.uuid4()), track=track, output_dir=out_dir, format_name=fmt),
        task_name=_spotify_task_name,
        log_name=lambda task: task.track.display_name(),
        queued_key="queued_n_tracks",
        # Same client as the download mode; its log lines are already written by that runtime.
        init_client=lambda config, log: _spotify_init_client(config, lambda message: None),
        needs_client=True,
        can_pause=False,
        precheck=_record_precheck(session),
    )


def _youtube_spec() -> ServiceSpec:
    return ServiceSpec(
        id="youtube",
        concurrency_key="yt_concurrent",
        open_folder_key="yt_open_folder",
        make_manager=YouTubeDownloadManager,
        resolve=_youtube_resolve,
        make_task=lambda entry, out_dir, fmt: YouTubeTask(
            task_id=str(uuid.uuid4()), url=entry["url"], title=entry["title"],
            output_dir=out_dir, format_name=fmt),
        task_name=_flat_task_name("yt_filename_template"),
        log_name=lambda task: task.display_name(),
        queued_key="queued_n_videos",
    )


def _tiktok_spec() -> ServiceSpec:
    return ServiceSpec(
        id="tiktok",
        concurrency_key="tt_concurrent",
        open_folder_key="tt_open_folder",
        make_manager=TikTokDownloadManager,
        resolve=_tiktok_resolve,
        make_task=lambda entry, out_dir, fmt: TikTokTask(
            task_id=str(uuid.uuid4()), url=entry["url"], title=entry["title"],
            output_dir=out_dir, format_name=fmt),
        task_name=_flat_task_name("tt_filename_template"),
        log_name=lambda task: task.display_name(),
        queued_key="queued_n_videos",
    )


def _soundcloud_spec() -> ServiceSpec:
    return ServiceSpec(
        id="soundcloud",
        concurrency_key="sc_concurrent",
        open_folder_key="sc_open_folder",
        make_manager=SoundCloudDownloadManager,
        resolve=_soundcloud_resolve,
        make_task=lambda entry, out_dir, fmt: SoundCloudTask(
            task_id=str(uuid.uuid4()), url=entry["url"], title=entry["title"],
            output_dir=out_dir, format_name=fmt),
        task_name=_flat_task_name("sc_filename_template"),
        log_name=lambda task: task.display_name(),
        queued_key="queued_n_tracks",
    )


def _instagram_spec() -> ServiceSpec:
    return ServiceSpec(
        id="instagram",
        concurrency_key="ig_concurrent",
        open_folder_key="ig_open_folder",
        make_manager=InstagramDownloadManager,
        resolve=_instagram_resolve,
        make_task=lambda entry, out_dir, fmt: InstagramTask(
            task_id=str(uuid.uuid4()), url=entry["url"], title=entry["title"],
            output_dir=out_dir, format_name=fmt),
        task_name=_flat_task_name("ig_filename_template"),
        log_name=lambda task: task.display_name(),
        queued_key="queued_n_videos",
    )


def build_runtimes(emitter: Any, ffmpeg_ok: bool, session: Any = None) -> Dict[str, ServiceRuntime]:
    specs = [_spotify_spec(), _youtube_spec(), _tiktok_spec(), _soundcloud_spec(), _instagram_spec()]
    if session is not None:
        specs.append(_spotify_record_spec(session))
    return {s.id: ServiceRuntime(s, emitter, ffmpeg_ok) for s in specs}
