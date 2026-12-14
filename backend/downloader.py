import ctypes
import glob
import logging
import os
import re
import shutil
import threading
import queue
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional, Callable, List, Dict, Any

import requests
import yt_dlp

from . import secure_store
from .config import AUDIO_FORMATS, ORIGINAL_EXTS, VIDEO_FORMATS, WIKI_PAGES, load_config, T
from .converter import embed_metadata, fetch_cover, find_deno, find_ffmpeg
from . import video_convert
from .spotify_errors import check_credentials

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------

class DownloadStatus(Enum):
    QUEUED      = "Queued"
    SEARCHING   = "Searching…"
    DOWNLOADING = "Downloading…"
    RECORDING   = "Recording…"
    CONVERTING  = "Converting…"
    EMBEDDING   = "Embedding…"
    DONE        = "Done"
    ERROR       = "Error"
    PAUSED      = "Paused"
    CANCELLED   = "Cancelled"


def _sanitize(name: str) -> str:
    name = name.replace('|', '｜').replace(':', '꞉')  # Unicode lookalikes (visually identical, Windows-safe)
    name = re.sub(r'[\\/*?"<>]', '', name)
    name = re.sub(r'\s{2,}', ' ', name)
    return name.strip()


def _apply_template(template: str, artist: str = "", title: str = "",
                    album: str = "", year: str = "") -> str:
    try:
        result = template.format(
            artist=artist or "Unknown Artist",
            title=title  or "Unknown Title",
            album=album  or "",
            year=year    or "",
        )
        result = re.sub(r'\s*\(\s*\)\s*', ' ', result)  # empty () from template
        result = re.sub(r'\s*\[\s*\]\s*', ' ', result)  # empty [] from template
        result = result.strip(" -\u2014_").strip()
    except (KeyError, ValueError):
        result = title or artist or "track"
    return _sanitize(result) or "track"


_RATE_MAP = {"1M": 1_048_576, "5M": 5_242_880, "10M": 10_485_760, "50M": 52_428_800}

# yt-dlp's EmbedThumbnail postprocessor only supports these container/codec
# extensions (its own reported list); WAV (and anything else) raises a hard
# PostProcessingError that aborts the task even though the file already
# downloaded and converted successfully.
_THUMBNAIL_EMBED_EXTS = {"mp3", "mkv", "mka", "ogg", "opus", "flac", "m4a", "mp4", "m4v", "mov"}


def _backoff(attempt: int) -> float:
    """Seconds to wait before retry number `attempt` (0-based): 1, 2, 4, ... at most 30."""
    return min(2 ** attempt, 30)


# Network behaviour for every yt-dlp call. Without a socket timeout a stalled connection
# hangs a download forever; without backoff the retries hammer a rate-limited server.
_NETWORK_OPTS = {
    "socket_timeout":      30,
    "retries":             10,
    "fragment_retries":    10,
    "extractor_retries":   3,
    "file_access_retries": 5,
    "retry_sleep_functions": {"http": _backoff, "fragment": _backoff, "extractor": _backoff},
}


def _base_opts() -> dict:
    """Network settings plus the locations of the external programs yt-dlp uses
    (ffmpeg, the deno JavaScript runtime)."""
    opts: dict = {**_NETWORK_OPTS}
    path = find_ffmpeg()
    if path:
        opts["ffmpeg_location"] = str(Path(path).parent)
    deno = find_deno()
    if deno:
        opts["js_runtimes"] = {"deno": {"path": deno}}
    return opts


def _cookie_opts(cfg: dict, prefix: str) -> dict:
    """Login cookies for a site that blocks anonymous requests (TikTok, Instagram). A manually
    exported cookie file (cfg["<prefix>_cookies_file"]) always works and takes priority since it
    needs no browser-side decryption; otherwise fall back to reading the selected browser's
    cookie jar directly (cfg["<prefix>_cookies_browser"]). Sites without these settings get none."""
    cookie_file = cfg.get(f"{prefix}_cookies_file", "")
    if cookie_file:
        return {"cookiefile": cookie_file}
    browser = cfg.get(f"{prefix}_cookies_browser", "")
    return {"cookiesfrombrowser": (browser,)} if browser else {}


def _audio_postprocessor(fmt_info: Dict[str, Any]) -> Dict[str, Any]:
    """yt-dlp post-processor that turns the downloaded audio into the chosen format."""
    ext = fmt_info["ext"]
    if fmt_info.get("original"):
        # "best" copies the stream into its own audio container (opus -> .opus, aac -> .m4a)
        return {"key": "FFmpegExtractAudio", "preferredcodec": "best"}
    if fmt_info.get("convert"):
        # yt-dlp's audio extractor cannot write this container (AIFF); the converter can
        return {"key": "FFmpegVideoConvertor", "preferedformat": ext}
    # yt-dlp names the codec "vorbis" (it writes an .ogg file); "ogg" is not a codec name for it
    pp: Dict[str, Any] = {"key": "FFmpegExtractAudio", "preferredcodec": "vorbis" if ext == "ogg" else ext}
    quality = fmt_info.get("ydl_quality", "0")
    if quality and quality != "0":
        pp["preferredquality"] = quality
    return pp


# loudnorm works at 192 kHz internally; -ar brings the result back to a normal sample rate.
_LOUDNORM_ARGS = ["-af", "loudnorm", "-ar", "48000"]


def _audio_chain(fmt_info: Dict[str, Any], normalize: bool) -> tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """Post-processors and post-processor arguments for an audio download.

    The audio extractor copies the stream when the source already has the wanted codec
    (Opus to Opus, AAC to M4A), and ffmpeg cannot filter a copied stream. So the volume is
    evened out in a step of its own that writes a lossless FLAC, and the extractor encodes
    that file once. AIFF is written by the converter anyway and needs no extra step.
    "Original" is never normalized: that would re-encode it.
    yt-dlp looks the arguments up by the lower-case post-processor name.
    """
    target = _audio_postprocessor(fmt_info)
    if not normalize or fmt_info.get("original"):
        return [target], {}
    args = {"videoconvertor": list(_LOUDNORM_ARGS)}
    if target["key"] == "FFmpegVideoConvertor":
        return [target], args
    return [{"key": "FFmpegVideoConvertor", "preferedformat": "flac"}, target], args


def _existing_output(out_dir: Path, stem: str, fmt_info: Dict[str, Any]) -> Optional[Path]:
    """The finished file of an earlier download, if there is one. An "Original" download
    has no fixed extension, so every container it can end up in is checked."""
    exts = ORIGINAL_EXTS if fmt_info.get("original") else (fmt_info["ext"],)
    for ext in exts:
        path = out_dir / f"{stem}.{ext}"
        if path.exists():
            return path
    return None


def _merge_opts(is_video: bool, fmt_info: Dict[str, Any], ext: str) -> Dict[str, Any]:
    """Video and audio streams are merged into the container the user picked. Without this
    yt-dlp chooses itself (MKV would come out as .webm for AV1 + Opus). MOV and AVI are merged
    as mp4 first and converted afterwards."""
    if not is_video:
        return {}
    return {"merge_output_format": "mp4" if fmt_info.get("convert") else ext}


def _friendly_tiktok_error(msg: str) -> str:
    """Chrome's and Edge's "App-Bound Encryption" (rolled out since mid-2024)
    permanently broke yt-dlp's cookie decryption for those browsers on Windows - see
    https://github.com/yt-dlp/yt-dlp/issues/10927. There is no fix on yt-dlp's or our
    side; Firefox (if installed) or a manually exported cookie file still work."""
    if "Failed to decrypt with DPAPI" in msg:
        return T("tt_err_dpapi").format(WIKI_PAGES["tiktok_cookies"])
    if "could not find" in msg and "cookies database" in msg:
        return T("tt_err_no_browser").format(WIKI_PAGES["tiktok_cookies"])
    return msg


# What Instagram answers when it wants a login (or has rate limited the anonymous request).
_INSTAGRAM_LOGIN_HINTS = ("login required", "rate-limit reached", "empty media response",
                          "requested content is not available", "restricted video")


# What YouTube answers when a video needs a signed-in (age verified) account.
_YOUTUBE_LOGIN_HINTS = ("confirm your age", "age-restricted", "inappropriate for some users",
                        "members-only", "join this channel")


def _friendly_youtube_error(msg: str) -> str:
    """yt-dlp's long "use --cookies-from-browser" text, replaced by a hint to the settings."""
    low = msg.lower()
    if "Failed to decrypt with DPAPI" in msg:
        return T("yt_err_dpapi").format(WIKI_PAGES["youtube_cookies"])
    if "could not find" in msg and "cookies database" in msg:
        return T("yt_err_no_browser").format(WIKI_PAGES["youtube_cookies"])
    if any(hint in low for hint in _YOUTUBE_LOGIN_HINTS):
        return T("yt_err_age").format(WIKI_PAGES["youtube_cookies"])
    return msg


def _friendly_instagram_error(msg: str) -> str:
    """Same cookie problems as TikTok, plus Instagram's "log in" answers, with a link to the tutorial."""
    low = msg.lower()
    if "Failed to decrypt with DPAPI" in msg:
        return T("ig_err_dpapi").format(WIKI_PAGES["instagram_cookies"])
    if "could not find" in msg and "cookies database" in msg:
        return T("ig_err_no_browser").format(WIKI_PAGES["instagram_cookies"])
    if any(hint in low for hint in _INSTAGRAM_LOGIN_HINTS):
        return T("ig_err_login").format(WIKI_PAGES["instagram_cookies"])
    return msg


class TaskInterrupted(yt_dlp.utils.DownloadCancelled):
    """Raised inside a running download when the user pauses or cancels the task.

    Deriving from yt-dlp's DownloadCancelled makes yt-dlp abort at once without
    retrying other formats. `reason` is "pause" or "cancel".
    """

    def __init__(self, reason: str):
        super().__init__(f"task {reason}")
        self.reason = reason


def _check_stop(task) -> None:
    if task.stop:
        raise TaskInterrupted(task.stop)


# yt-dlp's unfinished download files plus the thumbnail it writes next to the media file.
_PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp", ".webp", ".jpg", ".jpeg", ".png")


def _work_dir(task) -> Path:
    """Private folder of `task` inside its output folder, for download and conversion files.

    Two tasks with the same file name (one song in two formats) would otherwise write the
    same temporary files and fail with "file in use".
    """
    return Path(task.output_dir) / f".dmd-{task.task_id[:8]}"


def _make_work_dir(task) -> Path:
    work = _work_dir(task)
    work.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetFileAttributesW(str(work), 0x02)   # hidden
        except Exception as exc:
            log.debug("Could not hide the work folder %s: %s", work, exc)
    return work


def _is_partial(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(_PARTIAL_SUFFIXES) or ".part-frag" in name


def remove_partial_files(task) -> None:
    """Delete everything `task` has downloaded so far (its private work folder)."""
    shutil.rmtree(_work_dir(task), ignore_errors=True)


def _has_partial_files(task) -> bool:
    work = _work_dir(task)
    return work.is_dir() and any(p.name.lower().endswith((".part", ".ytdl")) for p in work.iterdir())


def _publish_result(task, stem: str, ext: str) -> Path:
    """Move the finished file from the work folder next to the other downloads.

    The file is normally `stem.ext`; when yt-dlp ended up with another container, the
    biggest file that is not a leftover is taken instead.
    """
    work = _work_dir(task)
    produced = work / f"{stem}.{ext}"
    if not ext or not produced.exists():
        found = work.glob(glob.escape(stem) + ".*") if work.is_dir() else []
        candidates = [p for p in found if not _is_partial(p)]
        if not candidates:
            raise FileNotFoundError("Downloaded file not found.")
        produced = max(candidates, key=lambda p: p.stat().st_size)
    final = Path(task.output_dir) / f"{stem}{produced.suffix}"
    os.replace(produced, final)
    shutil.rmtree(work, ignore_errors=True)
    return final


def _run_ydl(task, ydl_opts: Dict[str, Any], url: str) -> None:
    """Run the yt-dlp download. YouTube sometimes answers HTTP 416 when yt-dlp tries to
    resume a paused download from its .part file; then the download starts over once."""
    for attempt in (1, 2):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
            return
        except TaskInterrupted:
            raise
        except Exception as exc:
            if attempt == 1 and "416" in str(exc) and _has_partial_files(task):
                remove_partial_files(task)
                continue
            raise


def _finish_interrupted(task, reason: str, status_cb, progress_cb) -> None:
    """Common end of a download that was stopped by the user."""
    if reason == "cancel":
        remove_partial_files(task)
        status_cb(DownloadStatus.CANCELLED)
        progress_cb(0.0)
        if task.on_done:
            task.on_done(task)
    else:
        # Paused: keep the partial file and the progress; resuming re-queues the task
        # and yt-dlp continues from the .part file.
        status_cb(DownloadStatus.PAUSED)


class _ProgressTracker:
    """Maps the download and everything after it onto one progress bar.

    yt-dlp downloads video and audio as two files one after the other; their bytes are added
    up, so the bar does not jump back to zero for the second file. The download fills the bar
    up to `download_share`, the conversion (see _convert_video) fills the rest.
    """

    def __init__(self, task, status, progress, download_share: float):
        self._task = task
        self._status = status
        self._progress = progress
        self.share = download_share
        self._files: Dict[str, List[int]] = {}
        self._expected = 0
        self.duration = 0.0

    def download_hook(self, d: dict) -> None:
        if d["status"] != "downloading":
            return
        _check_stop(self._task)
        if self._task.status != DownloadStatus.DOWNLOADING:
            self._status(DownloadStatus.DOWNLOADING)
        info = d.get("info_dict") or {}
        if not self.duration:
            self.duration = float(info.get("duration") or 0)
        if not self._expected:
            self._expected = sum(int(f.get("filesize") or f.get("filesize_approx") or 0)
                                 for f in info.get("requested_formats") or [])
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        self._files[d.get("filename") or ""] = [int(d.get("downloaded_bytes") or 0), int(total)]
        done = sum(v[0] for v in self._files.values())
        whole = max(self._expected, sum(v[1] for v in self._files.values()))
        if whole > 0:
            # Without sizes in advance the second file raises the total; never move back.
            value = min(done / whole, 1.0) * self.share
            if value > self._task.progress:
                self._progress(value)

    def postprocessor_hook(self, d: dict) -> None:
        """Merging, audio extraction and the like: shown as converting."""
        if d.get("status") == "started" and d.get("postprocessor") != "MoveFiles":
            self.converting()

    def converting(self) -> None:
        if self._task.status != DownloadStatus.CONVERTING:
            self._status(DownloadStatus.CONVERTING)
            self._progress(max(self._task.progress, self.share))

    def convert_progress(self, fraction: float) -> None:
        self._progress(self.share + (0.99 - self.share) * fraction)

    def hooks(self) -> Dict[str, Any]:
        return {"progress_hooks": [self.download_hook], "postprocessor_hooks": [self.postprocessor_hook]}


# Share of the progress bar for the download when the video is converted afterwards (the
# conversion of a long 4K video can take as long as the download).
_CONVERT_DOWNLOAD_SHARE = 0.5

# MOV and AVI are converted after the download: an H.264 stream can simply be copied into them,
# so among the formats of the chosen resolution H.264 (and AAC) is preferred. "res" comes first,
# so this never lowers the resolution.
_CONVERT_FORMAT_SORT = ["res", "vcodec:h264", "acodec:aac"]


def _convert_video(task, stem: str, ext: str, tracker: _ProgressTracker) -> None:
    """Turn the downloaded video in the work folder into `stem.ext` (MOV or AVI) with progress."""
    work = _work_dir(task)
    sources = [p for p in work.glob(glob.escape(stem) + ".*")
               if not _is_partial(p) and p.suffix.lower() != f".{ext}"]
    if not sources:
        return
    src = max(sources, key=lambda p: p.stat().st_size)
    tracker.converting()
    try:
        video_convert.convert(find_ffmpeg() or "ffmpeg", src, work / f"{stem}.{ext}",
                              tracker.convert_progress, lambda: bool(task.stop), tracker.duration)
    except video_convert.ConvertCancelled:
        raise TaskInterrupted(task.stop or "cancel")
    src.unlink(missing_ok=True)


class _TaskManager:
    """Runs queued tasks on a limited number of worker threads.

    A task can be re-submitted (resume). Every submit gets a new run id so an older
    queue entry of the same task is recognised as stale and skipped, as is an entry
    of a task that was paused or cancelled while it waited.
    """

    def __init__(self, max_workers: int = 2, ffmpeg_ok: bool = True):
        self._max_workers = max_workers
        self._ffmpeg_ok   = ffmpeg_ok
        self._active      = 0
        self._lock        = threading.Lock()
        self._pending: queue.Queue = queue.Queue()
        self._dispatcher  = threading.Thread(target=self._dispatch_loop, daemon=True)
        self._dispatcher.start()

    def submit(self, task) -> None:
        with self._lock:
            task.run_id += 1
            token = task.run_id
        self._pending.put((task, token))

    @staticmethod
    def _stale(task, token: int) -> bool:
        return task.run_id != token or bool(task.stop)

    def _dispatch_loop(self) -> None:
        while True:
            task, token = self._pending.get()
            if self._stale(task, token):
                continue
            while True:
                with self._lock:
                    if self._active < self._max_workers:
                        self._active += 1
                        break
                time.sleep(0.2)
            if self._stale(task, token):
                with self._lock:
                    self._active -= 1
                continue
            threading.Thread(target=self._run_task, args=(task,), daemon=True).start()

    def _run_task(self, task) -> None:
        try:
            self._run(task)
        finally:
            with self._lock:
                self._active -= 1

    def _run(self, task) -> None:
        raise NotImplementedError


# ===========================================================================
# SPOTIFY
# ===========================================================================

@dataclass
class TrackInfo:
    track_id:    str
    title:       str
    artist:      str
    album:       str
    cover_url:   Optional[str]
    duration_ms: int
    year:        Optional[str] = None

    def display_name(self) -> str:
        return f"{self.artist} - {self.title}"


@dataclass
class DownloadTask:
    task_id:      str
    track:        TrackInfo
    output_dir:   str
    format_name:  str
    status:       DownloadStatus = DownloadStatus.QUEUED
    progress:     float          = 0.0
    error_msg:    str            = ""
    output_file:  str            = ""
    stop:         Optional[str]  = None    # "pause" or "cancel", set by the user
    run_id:       int            = 0       # bumped on every submit (see _TaskManager)

    on_progress: Optional[Callable] = field(default=None, repr=False)
    on_status:   Optional[Callable] = field(default=None, repr=False)
    on_done:     Optional[Callable] = field(default=None, repr=False)


class SpotifyClient:
    def __init__(self, client_id: str, client_secret: str):
        import spotipy
        from spotipy.oauth2 import SpotifyOAuth

        # Cache is keyed by client_id: a token cached under different (e.g. old/rotated)
        # credentials causes Spotify's token endpoint to reject refresh attempts with
        # "invalid_client", since a refresh token is only valid for the client it was issued to.
        cache_path = Path.home() / ".spotify_downloader" / f".spotify_token_cache_{client_id}"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache_path = cache_path
        self._unchecked = (client_id, client_secret)

        self._sp = spotipy.Spotify(
            auth_manager=SpotifyOAuth(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri="http://127.0.0.1:8888/callback",
                scope="playlist-read-private playlist-read-collaborative",
                cache_handler=secure_store.token_cache(str(cache_path)),
                open_browser=True,
            )
        )

    def _api(self, method: str, *args, **kwargs) -> Any:
        """Call `self._sp.<method>`; logs in again once if Spotify revoked the cached token."""
        from spotipy.oauth2 import SpotifyOauthError
        pair = getattr(self, "_unchecked", None)
        if pair and not self._cache_path.exists():
            # The first call opens the login page and waits for it. With a wrong Client ID that
            # page only shows an error and the wait never ends, so ask Spotify first.
            check_credentials(*pair)
        self._unchecked = None
        try:
            return getattr(self._sp, method)(*args, **kwargs)
        except SpotifyOauthError as exc:
            if getattr(exc, "error", None) != "invalid_grant":
                raise
            # "Refresh token revoked": the user changed the password or removed the app's
            # access. Without the cache file spotipy opens the login page on the next call.
            self._cache_path.unlink(missing_ok=True)
        try:
            return getattr(self._sp, method)(*args, **kwargs)
        except SpotifyOauthError as exc:
            raise ValueError(T("err_spotify_relogin")) from exc

    def parse_url(self, url: str) -> tuple[str, str]:
        patterns = [
            (r"/track/([A-Za-z0-9]+)",    "track"),
            (r"/playlist/([A-Za-z0-9]+)", "playlist"),
            (r"/album/([A-Za-z0-9]+)",    "album"),
            (r"spotify:track:([A-Za-z0-9]+)",     "track"),
            (r"spotify:playlist:([A-Za-z0-9]+)",  "playlist"),
            (r"spotify:album:([A-Za-z0-9]+)",     "album"),
        ]
        for pattern, kind in patterns:
            m = re.search(pattern, url)
            if m:
                return kind, m.group(1)
        raise ValueError(f"Could not parse Spotify URL: {url}")

    def get_track_info(self, track_id: str) -> TrackInfo:
        return self._track_from_data(self._api("track", track_id))

    def get_playlist_tracks(self, playlist_id: str) -> List[TrackInfo]:
        import spotipy
        try:
            return self._get_playlist_tracks_via_api(playlist_id)
        except spotipy.exceptions.SpotifyException as exc:
            if exc.http_status != 403:
                raise
            # Spotify's Web API rejects "get playlist items" with 403 for playlists the
            # authenticated user doesn't own, unless the app has been granted Extended
            # Quota Mode (Spotify no longer approves this for hobby apps). The public
            # embed page exposes the same track listing with no such restriction, so we
            # fall back to that for other people's playlists.
            return self._get_playlist_tracks_via_embed(playlist_id)

    def _get_playlist_tracks_via_api(self, playlist_id: str) -> List[TrackInfo]:
        tracks: List[TrackInfo] = []
        results = self._api("playlist_items", playlist_id, additional_types=("track",))
        while results:
            for item in results.get("items", []):
                if not item:
                    continue
                t = item.get("item") or item.get("track")
                if not t or not t.get("id") or t.get("type") == "episode":
                    continue
                try:
                    tracks.append(self._track_from_data(t))
                except Exception as exc:
                    log.warning("Skipping playlist track %s: %s", t.get("id"), exc)
            results = self._api("next", results) if results.get("next") else None
        return tracks

    def _get_playlist_tracks_via_embed(self, playlist_id: str) -> List[TrackInfo]:
        resp = requests.get(
            f"https://open.spotify.com/embed/playlist/{playlist_id}", timeout=15
        )
        resp.raise_for_status()
        m = re.search(
            r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S
        )
        if not m:
            raise ValueError("Could not read playlist from Spotify's public page.")

        import json
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
        track_ids = [
            item["uri"].rsplit(":", 1)[-1]
            for item in entity.get("trackList") or []
            if (item.get("uri") or "").startswith("spotify:track:")
        ]

        # The embed page only exposes a preview window of the playlist (currently
        # ~100 tracks); this is a known limit of this fallback, not a bug.
        #
        # Spotify's batch "Get Several Tracks" endpoint (/v1/tracks?ids=...) is
        # blocked by the same Extended Quota restriction as playlist items, even
        # though the single-track endpoint isn't - so these have to be fetched
        # one at a time.
        tracks: List[TrackInfo] = []
        for track_id in track_ids:
            try:
                tracks.append(self.get_track_info(track_id))
            except Exception as exc:
                log.warning("Skipping track %s: %s", track_id, exc)
        return tracks

    def get_album_tracks(self, album_id: str) -> List[TrackInfo]:
        album_data = self._api("album", album_id)
        album_name = album_data["name"]
        cover_url  = album_data["images"][0]["url"] if album_data["images"] else None
        year       = album_data.get("release_date", "")[:4] or None

        tracks: List[TrackInfo] = []
        results = self._api("album_tracks", album_id)
        while results:
            for t in results["items"]:
                tracks.append(TrackInfo(
                    track_id    = t["id"],
                    title       = t["name"],
                    artist      = ", ".join(a["name"] for a in t["artists"]),
                    album       = album_name,
                    cover_url   = cover_url,
                    duration_ms = t["duration_ms"],
                    year        = year,
                ))
            results = self._api("next", results) if results.get("next") else None
        return tracks

    @staticmethod
    def _track_from_data(data: dict) -> TrackInfo:
        images    = data["album"]["images"]
        cover_url = images[0]["url"] if images else None
        year      = data["album"].get("release_date", "")[:4] or None
        return TrackInfo(
            track_id    = data["id"],
            title       = data["name"],
            artist      = ", ".join(a["name"] for a in data["artists"]),
            album       = data["album"]["name"],
            cover_url   = cover_url,
            duration_ms = data["duration_ms"],
            year        = year,
        )


def _search_entries(query: str) -> List[Dict[str, Any]]:
    """Top 5 YouTube results (flat metadata) for `query`. A failed search counts as no result."""
    opts = {
        "quiet":         True,
        "no_warnings":   True,
        "extract_flat":  True,
        "skip_download": True,
        **_base_opts(),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch5:{query}", download=False)
        return [e for e in ((info or {}).get("entries") or []) if e]
    except Exception as exc:
        log.warning("YouTube search failed for %r: %s", query, exc)
        return []


def _search_queries(artist: str, title: str) -> List[str]:
    """Queries in the order they are tried.

    Spotify joins several artists with ", " and YouTube often finds nothing for the
    combined string (for example "HARDX, NX!ZE - ELECTROSOULS"), so each artist alone
    is tried afterwards.
    """
    queries = [f"{artist} - {title}"]
    for name in artist.split(", "):
        name = name.strip()
        query = f"{name} - {title}"
        if name and query not in queries:
            queries.append(query)
    return queries


def _pick_by_duration(entries: List[Dict[str, Any]], target_s: float) -> Optional[Dict[str, Any]]:
    """Result whose duration is closest to the Spotify track (first result if unknown)."""
    valid = [e for e in entries if e.get("id")]
    if not valid:
        return None
    if target_s <= 0:
        return valid[0]
    timed = [e for e in valid if (e.get("duration") or 0) > 0]
    if not timed:
        return valid[0]
    return min(timed, key=lambda e: abs(e["duration"] - target_s))


def _find_best_youtube_match(artist: str, title: str, duration_ms: int) -> str:
    """URL of the YouTube video that best matches the Spotify track.

    Raises LookupError when none of the search queries finds anything, instead of
    handing yt-dlp an empty search (it would finish without error and without a file).
    """
    target_s = duration_ms / 1000 if duration_ms > 0 else 0
    queries = _search_queries(artist, title)
    for query in queries:
        best = _pick_by_duration(_search_entries(query), target_s)
        if best:
            return f"https://www.youtube.com/watch?v={best['id']}"
    raise LookupError(T("err_no_match").format(queries[0]))


def download_spotify_track(task: DownloadTask, ffmpeg_ok: bool) -> None:
    def _status(s: DownloadStatus, msg: str = ""):
        task.status    = s
        task.error_msg = msg
        if task.on_status:
            task.on_status(task)

    def _progress(pct: float):
        task.progress = pct
        if task.on_progress:
            task.on_progress(task)

    try:
        _check_stop(task)
        cfg      = load_config()
        fmt_info = AUDIO_FORMATS[task.format_name]
        ext      = fmt_info["ext"]
        quality  = fmt_info["ydl_quality"]
        track    = task.track
        out_dir  = Path(task.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        tmpl          = cfg.get("sp_filename_template", "{artist} - {title}")
        safe_filename = _apply_template(tmpl, artist=track.artist, title=track.title,
                                        album=track.album, year=track.year or "")
        final_path    = _existing_output(out_dir, safe_filename, fmt_info)

        if final_path and cfg.get("sp_skip_existing", True):
            task.output_file = str(final_path)
            _status(DownloadStatus.DONE)
            _progress(1.0)
            if task.on_done:
                task.on_done(task)
            return

        tracker = _ProgressTracker(task, _status, _progress, 0.8)

        _status(DownloadStatus.SEARCHING)
        _progress(0.0)

        search_url = _find_best_youtube_match(
            track.artist, track.title, track.duration_ms
        )
        _check_stop(task)

        work = _make_work_dir(task)
        ydl_opts: Dict[str, Any] = {
            "format":         "bestaudio/best",
            "outtmpl":        str(work / f"{safe_filename}.%(ext)s"),
            "quiet":          True,
            "no_warnings":    True,
            **tracker.hooks(),
            "noplaylist":     True,
            **_base_opts(),
            **_cookie_opts(cfg, "yt"),   # the source is YouTube: same sign-in as the YouTube downloader
        }

        if find_ffmpeg():
            chain, pp_args = _audio_chain(fmt_info, bool(cfg.get("sp_normalize", False)))
            ydl_opts["postprocessors"] = chain
            if pp_args:
                ydl_opts["postprocessor_args"] = pp_args

        _status(DownloadStatus.DOWNLOADING)

        _check_stop(task)
        _run_ydl(task, ydl_opts, search_url)

        final_path = _publish_result(task, safe_filename, ext)
        task.output_file = str(final_path)

        _status(DownloadStatus.EMBEDDING)
        _progress(0.90)

        cover_data = fetch_cover(track.cover_url) if cfg.get("sp_embed_cover", True) else None
        try:
            embed_metadata(
                filepath   = str(final_path),
                ext        = final_path.suffix.lstrip("."),
                title      = track.title,
                artist     = track.artist,
                album      = track.album,
                year       = track.year,
                cover_data = cover_data,
            )
        except Exception as exc:
            log.warning("Could not write tags to %s: %s", final_path.name, exc)

        _status(DownloadStatus.DONE)
        _progress(1.0)
        if task.on_done:
            task.on_done(task)

    except TaskInterrupted as stop:
        _finish_interrupted(task, stop.reason, _status, _progress)

    except Exception as exc:
        remove_partial_files(task)
        _status(DownloadStatus.ERROR, str(exc))
        _progress(0.0)
        if task.on_done:
            task.on_done(task)


class SpotifyDownloadManager(_TaskManager):
    def _run(self, task) -> None:
        download_spotify_track(task, self._ffmpeg_ok)


# ===========================================================================
# YOUTUBE
# ===========================================================================

def is_youtube_url(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


class YouTubeClient:
    """Used by the Spotify downloader to resolve YouTube URLs pasted into its URL field."""
    @staticmethod
    def _ydl_opts() -> dict:
        return {"quiet": True, "no_warnings": True, **_base_opts(), **_cookie_opts(load_config(), "yt")}

    def get_track_info(self, url: str) -> TrackInfo:
        url = re.sub(r"[&?]list=[^&]+", "", url)
        url = re.sub(r"[&?]index=[^&]+", "", url)
        with yt_dlp.YoutubeDL({**self._ydl_opts(), "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        return self._info_to_track(info)

    def get_playlist_tracks(self, url: str) -> List[TrackInfo]:
        with yt_dlp.YoutubeDL({**self._ydl_opts(), "extract_flat": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        entries = info.get("entries", [info])
        tracks = []
        for e in entries:
            if not e:
                continue
            try:
                tracks.append(self._info_to_track(e))
            except Exception as exc:
                log.warning("Skipping playlist entry %s: %s", e.get("id"), exc)
        return tracks

    @staticmethod
    def _info_to_track(info: dict) -> TrackInfo:
        title     = info.get("title", "Unknown")
        uploader  = info.get("uploader") or info.get("channel") or "YouTube"
        thumbnail = info.get("thumbnail")
        duration  = info.get("duration") or 0
        raw_id    = info.get("id", "")
        video_id  = f"https://www.youtube.com/watch?v={raw_id}" if raw_id else title[:16]
        year      = str(info["upload_date"][:4]) if info.get("upload_date") else None

        artist, clean_title = uploader, title
        if " - " in title:
            parts = title.split(" - ", 1)
            artist, clean_title = parts[0].strip(), parts[1].strip()

        return TrackInfo(
            track_id    = video_id,
            title       = clean_title,
            artist      = artist,
            album       = "YouTube",
            cover_url   = thumbnail,
            duration_ms = int(duration * 1000),
            year        = year,
        )


@dataclass
class YouTubeTask:
    task_id:     str
    url:         str
    title:       str
    output_dir:  str
    format_name: str
    status:      DownloadStatus = DownloadStatus.QUEUED
    progress:    float          = 0.0
    error_msg:   str            = ""
    output_file: str            = ""
    stop:        Optional[str]  = None
    run_id:      int            = 0

    on_progress: Optional[Callable] = field(default=None, repr=False)
    on_status:   Optional[Callable] = field(default=None, repr=False)
    on_done:     Optional[Callable] = field(default=None, repr=False)

    def display_name(self) -> str:
        return self.title or self.url


_YT_CHANNEL = re.compile(r"youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)(?P<tab>/[^?#]*)?")
_YT_TABS = ("videos", "shorts", "streams", "live", "releases", "podcasts", "playlists", "featured")


def is_youtube_playlist(url: str) -> bool:
    return "playlist?list=" in url or ("/playlist" in url and "watch?v=" not in url)


def _youtube_channel_url(url: str) -> Optional[str]:
    """The tab to list for a channel link (the Videos tab if the link names none), or None
    when `url` is not a channel."""
    match = _YT_CHANNEL.search(url)
    if not match or "watch?v=" in url:
        return None
    tab = (match.group("tab") or "").strip("/").split("/")[0]
    if tab in _YT_TABS:
        return url
    base = url[:match.start("tab")] if match.group("tab") else url.split("?")[0].split("#")[0].rstrip("/")
    return base.rstrip("/") + "/videos"


def extract_youtube_entries(url: str) -> List[Dict[str, Any]]:
    channel = _youtube_channel_url(url)
    if channel:
        url = channel
    is_playlist = bool(channel) or is_youtube_playlist(url)

    if not is_playlist:
        url = re.sub(r"[&?]list=[^&]+", "", url)
        url = re.sub(r"[&?]index=[^&]+", "", url)

    ydl_opts = {
        "quiet":         True,
        "no_warnings":   True,
        "extract_flat":  "in_playlist" if is_playlist else False,
        "noplaylist":    not is_playlist,
        "skip_download": True,
        **_base_opts(),
        **_cookie_opts(load_config(), "yt"),
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise type(exc)(_friendly_youtube_error(str(exc))) from exc

    if info is None:
        raise ValueError("Could not extract info from URL.")

    entries: List[Dict[str, Any]] = []
    if info.get("_type") == "playlist":
        for entry in info.get("entries") or []:
            if not entry:
                continue
            vid_url = (
                entry.get("url")
                or entry.get("webpage_url")
                or f"https://www.youtube.com/watch?v={entry.get('id', '')}"
            )
            entries.append({"url": vid_url, "title": entry.get("title") or "Unknown"})
    else:
        entries.append({
            "url":   info.get("webpage_url") or url,
            "title": info.get("title") or "Unknown",
        })
    return entries


def download_youtube_task(task: YouTubeTask, ffmpeg_ok: bool) -> None:
    def _status(s: DownloadStatus, msg: str = ""):
        task.status    = s
        task.error_msg = msg
        if task.on_status:
            task.on_status(task)

    def _progress(pct: float):
        task.progress = pct
        if task.on_progress:
            task.on_progress(task)

    try:
        _check_stop(task)
        cfg      = load_config()
        is_video = task.format_name in VIDEO_FORMATS
        fmt_info = VIDEO_FORMATS[task.format_name] if is_video else AUDIO_FORMATS[task.format_name]
        ext      = fmt_info["ext"]
        out_dir  = Path(task.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        raw_title = task.title or "track"
        if " - " in raw_title:
            _yt_artist, _yt_title = raw_title.split(" - ", 1)
        else:
            _yt_artist, _yt_title = "", raw_title
        tmpl       = cfg.get("yt_filename_template", "{title}")
        safe_title = _apply_template(tmpl, artist=_yt_artist.strip(),
                                     title=_yt_title.strip())
        final_path = _existing_output(out_dir, safe_title, fmt_info)

        if final_path:
            task.output_file = str(final_path)
            _status(DownloadStatus.DONE)
            _progress(1.0)
            if task.on_done:
                task.on_done(task)
            return

        convert = is_video and bool(fmt_info.get("convert")) and ffmpeg_ok
        tracker = _ProgressTracker(task, _status, _progress, _CONVERT_DOWNLOAD_SHARE if convert else 0.95)

        _status(DownloadStatus.DOWNLOADING)
        _progress(0.0)

        postprocessors: List[Dict[str, Any]] = []

        work = _make_work_dir(task)
        ydl_opts: Dict[str, Any] = {
            "format":         fmt_info["ydl_format"] if is_video else "bestaudio/best",
            "outtmpl":        str(work / f"{safe_title}.%(ext)s"),
            **_merge_opts(is_video, fmt_info, ext),
            "quiet":          True,
            "no_warnings":    True,
            "noplaylist":     True,
            **tracker.hooks(),
            **_base_opts(),
            **_cookie_opts(cfg, "yt"),
        }
        if convert:
            ydl_opts["format_sort"] = list(_CONVERT_FORMAT_SORT)

        if not is_video and ffmpeg_ok:
            chain, pp_args = _audio_chain(fmt_info, bool(cfg.get("yt_normalize", False)))
            postprocessors += chain
            if pp_args:
                ydl_opts["postprocessor_args"] = pp_args

        can_embed = fmt_info.get("original") or ext in _THUMBNAIL_EMBED_EXTS
        if cfg.get("yt_embed_thumbnail", True) and not is_video and ffmpeg_ok and can_embed:
            ydl_opts["writethumbnail"] = True
            postprocessors.append({"key": "EmbedThumbnail"})

        if cfg.get("yt_write_subtitles", False) and ffmpeg_ok:
            langs = [l.strip() for l in cfg.get("yt_subtitle_langs", "en").split(",") if l.strip()]
            ydl_opts["writesubtitles"] = True
            ydl_opts["subtitleslangs"] = langs
            postprocessors.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})

        if cfg.get("yt_sponsorblock", False):
            cats = ["sponsor", "selfpromo", "interaction", "intro", "outro"]
            postprocessors.append({"key": "SponsorBlock", "categories": cats})
            postprocessors.append({"key": "ModifyChapters", "remove_sponsor_segments": cats})

        if postprocessors:
            ydl_opts["postprocessors"] = postprocessors

        rate = cfg.get("yt_rate_limit", "")
        if rate and rate in _RATE_MAP:
            ydl_opts["ratelimit"] = _RATE_MAP[rate]

        _check_stop(task)
        _run_ydl(task, ydl_opts, task.url)
        _check_stop(task)
        if convert:
            _convert_video(task, safe_title, ext, tracker)

        final_path = _publish_result(task, safe_title, ext)
        task.output_file = str(final_path)
        _status(DownloadStatus.DONE)
        _progress(1.0)
        if task.on_done:
            task.on_done(task)

    except TaskInterrupted as stop:
        _finish_interrupted(task, stop.reason, _status, _progress)

    except Exception as exc:
        remove_partial_files(task)
        _status(DownloadStatus.ERROR, _friendly_youtube_error(str(exc)))
        _progress(0.0)
        if task.on_done:
            task.on_done(task)


class YouTubeDownloadManager(_TaskManager):
    def _run(self, task) -> None:
        download_youtube_task(task, self._ffmpeg_ok)


# ===========================================================================
# TIKTOK, SOUNDCLOUD, INSTAGRAM
#
# Three sites with the same shape: a URL turns into a flat list of {url, title} entries, each
# entry becomes one task. They differ in the config prefix ("tt", "sc", "ig"), the login
# cookies they need and how their titles are built.
# ===========================================================================

def is_tiktok_url(url: str) -> bool:
    return "tiktok.com" in url


def is_soundcloud_url(url: str) -> bool:
    return "soundcloud.com" in url or "snd.sc" in url


def is_instagram_url(url: str) -> bool:
    return "instagram.com" in url or "instagr.am" in url


def _social_title(info: dict, generic_prefixes: tuple) -> str:
    """"<uploader> - <description>" for a short video. Placeholder texts the site puts in
    when there is no caption ("TikTok video #...", "Video by ...") fall back to the upload date."""
    uploader = (info.get("uploader") or info.get("creator") or info.get("channel") or "").strip()
    desc     = " ".join((info.get("description") or "").split())
    title    = " ".join((info.get("title") or "").split())
    vid_id   = info.get("id", "video")

    def _generic(s: str) -> bool:
        return s.startswith(generic_prefixes) or s == vid_id

    if desc and not _generic(desc):
        text = desc[:80].strip()
    elif title and not _generic(title):
        text = title[:80].strip()
    else:
        raw  = info.get("upload_date") or ""
        text = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}" if len(raw) == 8 else vid_id[:20]

    return f"{uploader} - {text}" if uploader else text


def _tiktok_title(info: dict) -> str:
    return _social_title(info, ("TikTok video #",))


def _instagram_title(info: dict) -> str:
    return _social_title(info, ("Video by ", "Post by ", "Reel by "))


def _soundcloud_title(info: dict) -> str:
    """"<artist> - <track>"; the artist is missing in a flat playlist entry."""
    artist = (info.get("artist") or info.get("uploader") or "").strip()
    title  = (info.get("title") or "").strip() or str(info.get("id", "track"))
    return f"{artist} - {title}" if artist else title


@dataclass
class SiteTask:
    task_id:     str
    url:         str
    title:       str
    output_dir:  str
    format_name: str
    status:      DownloadStatus = DownloadStatus.QUEUED
    progress:    float          = 0.0
    error_msg:   str            = ""
    output_file: str            = ""
    stop:        Optional[str]  = None
    run_id:      int            = 0

    on_progress: Optional[Callable] = field(default=None, repr=False)
    on_status:   Optional[Callable] = field(default=None, repr=False)
    on_done:     Optional[Callable] = field(default=None, repr=False)

    def display_name(self) -> str:
        return self.title or self.url


class TikTokTask(SiteTask):
    pass


class SoundCloudTask(SiteTask):
    pass


class InstagramTask(SiteTask):
    pass


def _entries_from_info(info: dict, url: str, title_of: Callable[[dict], str],
                       fallback_url: Callable[[dict], str],
                       inherit_owner: bool = False) -> List[Dict[str, Any]]:
    """Entries of a playlist or a single item. With `inherit_owner` an entry that does not say who
    posted it belongs to the profile that was listed (Instagram lists only ids and links)."""
    entries: List[Dict[str, Any]] = []
    if info.get("_type") == "playlist":
        owner = (info.get("uploader") or info.get("channel") or "") if inherit_owner else ""
        for entry in info.get("entries") or []:
            if not entry:
                continue
            if owner and not (entry.get("uploader") or entry.get("creator") or entry.get("channel")):
                entry = {**entry, "uploader": owner}
            entries.append({
                "url":   entry.get("url") or entry.get("webpage_url") or fallback_url(entry),
                "title": title_of(entry),
            })
    else:
        entries.append({"url": info.get("webpage_url") or url, "title": title_of(info)})
    return entries


def _extract_site_entries(url: str, flat, cookies: dict, title_of: Callable[[dict], str],
                          fallback_url: Callable[[dict], str],
                          friendly: Callable[[str], str],
                          enrich: Optional[Callable[[dict], dict]] = None,
                          inherit_owner: bool = False) -> List[Dict[str, Any]]:
    ydl_opts = {
        "quiet":         True,
        "no_warnings":   True,
        "extract_flat":  flat,
        "skip_download": True,
        **_base_opts(),
        **cookies,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise type(exc)(friendly(str(exc))) from exc

    if info is None:
        raise ValueError("Could not extract info from URL.")
    if enrich:
        info = enrich(info)
    return _entries_from_info(info, url, title_of, fallback_url, inherit_owner)


def extract_tiktok_entries(url: str) -> List[Dict[str, Any]]:
    is_playlist = ("/tag/" in url or "/music/" in url or
                   ("/@" in url and "/video/" not in url))
    return _extract_site_entries(
        url, is_playlist, _cookie_opts(load_config(), "tt"), _tiktok_title,
        lambda e: f"https://www.tiktok.com/video/{e.get('id', '')}", _friendly_tiktok_error)


_LOOKUP_THREADS = 6


def _slug_title(url: str) -> str:
    """"city-ports" for https://soundcloud.com/artist/city-ports, as a last resort."""
    slug = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return slug.replace("-", " ").replace("_", " ").strip() or "track"


def _soundcloud_lookup(info: dict) -> dict:
    """SoundCloud lists the tracks of a set without their names. Look the missing ones up,
    a few at a time; a track that cannot be looked up is named after its link."""
    entries = info.get("entries") if info.get("_type") == "playlist" else None
    missing = [e for e in entries or [] if e and not e.get("title") and e.get("url")]
    if not missing:
        return info

    def lookup(entry: dict) -> dict:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True,
                                   "noplaylist": True, **_base_opts()}) as ydl:
                full = ydl.extract_info(entry["url"], download=False)
            if full and full.get("title"):
                return {**entry, "title": full["title"], "uploader": full.get("uploader"),
                        "artist": full.get("artist")}
        except Exception as exc:
            log.debug("Could not look up %s: %s", entry["url"], exc)
        return {**entry, "title": _slug_title(entry["url"])}

    with ThreadPoolExecutor(max_workers=_LOOKUP_THREADS) as pool:
        found = dict(zip((id(e) for e in missing), pool.map(lookup, missing)))
    return {**info, "entries": [found.get(id(e), e) for e in entries]}


def extract_soundcloud_entries(url: str) -> List[Dict[str, Any]]:
    """A track, a set (playlist or album), or a profile with all its tracks."""
    return _extract_site_entries(
        url, "in_playlist", {}, _soundcloud_title, lambda e: url, lambda msg: msg,
        enrich=_soundcloud_lookup)


def extract_instagram_entries(url: str) -> List[Dict[str, Any]]:
    """A post, a reel, a story, or a profile with its posts (profiles need a login)."""
    return _extract_site_entries(
        url, "in_playlist", _cookie_opts(load_config(), "ig"), _instagram_title,
        lambda e: url, _friendly_instagram_error, inherit_owner=True)


def _download_site_task(task: SiteTask, ffmpeg_ok: bool, prefix: str, default_title: str,
                        friendly: Callable[[str], str]) -> None:
    def _status(s: DownloadStatus, msg: str = ""):
        task.status    = s
        task.error_msg = msg
        if task.on_status:
            task.on_status(task)

    def _progress(pct: float):
        task.progress = pct
        if task.on_progress:
            task.on_progress(task)

    try:
        _check_stop(task)
        cfg      = load_config()
        is_video = task.format_name in VIDEO_FORMATS
        fmt_info = VIDEO_FORMATS[task.format_name] if is_video else AUDIO_FORMATS[task.format_name]
        ext      = fmt_info["ext"]
        out_dir  = Path(task.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        raw_title = task.title or default_title
        if " - " in raw_title:
            _artist, _title = raw_title.split(" - ", 1)
        else:
            _artist, _title = "", raw_title
        tmpl       = cfg.get(f"{prefix}_filename_template", "{title}")
        safe_title = _apply_template(tmpl, artist=_artist.strip(), title=_title.strip())
        final_path = _existing_output(out_dir, safe_title, fmt_info)

        if final_path:
            task.output_file = str(final_path)
            _status(DownloadStatus.DONE)
            _progress(1.0)
            if task.on_done:
                task.on_done(task)
            return

        convert = is_video and bool(fmt_info.get("convert")) and ffmpeg_ok
        tracker = _ProgressTracker(task, _status, _progress, _CONVERT_DOWNLOAD_SHARE if convert else 0.95)

        _status(DownloadStatus.DOWNLOADING)
        _progress(0.0)

        postprocessors: List[Dict[str, Any]] = []

        work = _make_work_dir(task)
        ydl_opts: Dict[str, Any] = {
            "format":         fmt_info["ydl_format"] if is_video else "bestaudio/best",
            "outtmpl":        str(work / f"{safe_title}.%(ext)s"),
            **_merge_opts(is_video, fmt_info, ext),
            "quiet":          True,
            "no_warnings":    True,
            "noplaylist":     True,
            **tracker.hooks(),
            **_base_opts(),
            **_cookie_opts(cfg, prefix),
        }
        if convert:
            ydl_opts["format_sort"] = list(_CONVERT_FORMAT_SORT)

        if not is_video and ffmpeg_ok:
            chain, pp_args = _audio_chain(fmt_info, bool(cfg.get(f"{prefix}_normalize", False)))
            postprocessors += chain
            if pp_args:
                ydl_opts["postprocessor_args"] = pp_args

        can_embed = fmt_info.get("original") or ext in _THUMBNAIL_EMBED_EXTS
        if cfg.get(f"{prefix}_embed_thumbnail", True) and not is_video and ffmpeg_ok and can_embed:
            ydl_opts["writethumbnail"] = True
            postprocessors.append({"key": "EmbedThumbnail"})

        if postprocessors:
            ydl_opts["postprocessors"] = postprocessors

        rate = cfg.get(f"{prefix}_rate_limit", "")
        if rate and rate in _RATE_MAP:
            ydl_opts["ratelimit"] = _RATE_MAP[rate]

        _check_stop(task)
        _run_ydl(task, ydl_opts, task.url)
        _check_stop(task)
        if convert:
            _convert_video(task, safe_title, ext, tracker)

        final_path = _publish_result(task, safe_title, ext)
        task.output_file = str(final_path)
        _status(DownloadStatus.DONE)
        _progress(1.0)
        if task.on_done:
            task.on_done(task)

    except TaskInterrupted as stop:
        _finish_interrupted(task, stop.reason, _status, _progress)

    except Exception as exc:
        remove_partial_files(task)
        _status(DownloadStatus.ERROR, friendly(str(exc)))
        _progress(0.0)
        if task.on_done:
            task.on_done(task)


def download_tiktok_task(task: TikTokTask, ffmpeg_ok: bool) -> None:
    _download_site_task(task, ffmpeg_ok, "tt", "video", _friendly_tiktok_error)


def download_soundcloud_task(task: SoundCloudTask, ffmpeg_ok: bool) -> None:
    _download_site_task(task, ffmpeg_ok, "sc", "track", lambda msg: msg)


def download_instagram_task(task: InstagramTask, ffmpeg_ok: bool) -> None:
    _download_site_task(task, ffmpeg_ok, "ig", "video", _friendly_instagram_error)


class TikTokDownloadManager(_TaskManager):
    def _run(self, task) -> None:
        download_tiktok_task(task, self._ffmpeg_ok)


class SoundCloudDownloadManager(_TaskManager):
    def _run(self, task) -> None:
        download_soundcloud_task(task, self._ffmpeg_ok)


class InstagramDownloadManager(_TaskManager):
    def _run(self, task) -> None:
        download_instagram_task(task, self._ffmpeg_ok)
