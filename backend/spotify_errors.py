"""Turns Spotify's technical answers into messages a user can act on.

Spotify reports a wrong Client ID as "error: invalid_client, error_description: Failed to get
client". explain() translates that (and the other common answers), check_credentials() finds
such a problem before the browser opens for the login.
"""
import logging
from typing import Optional, Tuple

import requests

from .config import T, WIKI_PAGES
from .errors import RecordError

log = logging.getLogger(__name__)

_TOKEN_URL = "https://accounts.spotify.com/api/token"
_TIMEOUT = 15

# Kinds the page knows: "api" offers to open the settings, "error" is a plain message.
_HTTP_KEYS = {401: "err_spotify_relogin", 403: "err_sp_forbidden", 404: "err_sp_not_found", 429: "err_sp_rate_limit"}


class SpotifyLoginError(RecordError):
    """A translated Spotify problem; `kind` tells the page which dialog to show."""

    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind


def _credentials_message(description: str) -> str:
    # An unknown Client ID answers "Failed to get client", a wrong secret "Invalid client (secret)".
    key = "err_sp_client_id" if "failed to get client" in description.lower() else "err_sp_client_secret"
    return T(key).format(WIKI_PAGES["spotify_api"])


def explain(exc: BaseException) -> Optional[Tuple[str, str]]:
    """(message, kind) for an error of Spotify or of the way there, None for anything else."""
    if isinstance(exc, SpotifyLoginError):
        return str(exc), exc.kind
    if isinstance(exc, requests.RequestException):
        return T("err_sp_network"), "error"

    from spotipy.exceptions import SpotifyException
    from spotipy.oauth2 import SpotifyOauthError
    if isinstance(exc, SpotifyOauthError):
        error = getattr(exc, "error", None) or ""
        description = getattr(exc, "error_description", None) or str(exc)
        if error == "invalid_client":
            return _credentials_message(description), "api"
        if error == "invalid_grant":
            return T("err_spotify_relogin"), "error"
        return T("err_sp_login").format(description), "error"
    if isinstance(exc, SpotifyException):
        status = getattr(exc, "http_status", 0) or 0
        if status >= 500:
            return T("err_sp_server"), "error"
        if status in _HTTP_KEYS:
            return T(_HTTP_KEYS[status]), "error"
    return None


def translated(exc: Exception) -> Exception:
    """`exc` as a SpotifyLoginError when it can be explained, otherwise `exc` itself."""
    explained = explain(exc)
    if explained is None or isinstance(exc, SpotifyLoginError):
        return exc
    log.warning("Spotify error: %s", exc)
    return SpotifyLoginError(*explained)


def check_credentials(client_id: str, client_secret: str) -> None:
    """Ask Spotify whether it accepts the pair. Raises SpotifyLoginError when it does not or
    cannot be reached; any other answer is left to the login itself."""
    try:
        resp = requests.post(_TOKEN_URL, data={"grant_type": "client_credentials"},
                             auth=(client_id, client_secret), timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise translated(exc) from exc
    if resp.ok:
        return
    try:
        answer = resp.json()
    except ValueError:
        answer = {}
    if isinstance(answer, dict) and answer.get("error") == "invalid_client":
        description = str(answer.get("error_description") or "")
        log.warning("Spotify rejects the credentials: %s", description)
        raise SpotifyLoginError(_credentials_message(description), "api")
    log.warning("Unexpected answer to the credentials check: HTTP %s", resp.status_code)
