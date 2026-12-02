"""Moodle web-session autologin via tool_mobile_get_autologin_key.

Used for Moodle web endpoints that do not accept REST wstoken authentication
(such as third-party plagiarism/grading plugins like TomaGrade).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import posixpath
import threading
import time
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx

from moodle_cli.client import (
    MoodleError,
    get_site_info,
    redact_secrets,
    sanitize_http_error,
    sanitize_url,
)
from moodle_cli.config import AuthError, Site, atomic_write_text, config_path, data_dir

MAX_REDIRECTS = 6
_SESSION_LOCK = threading.Lock()
_SESSION_CACHE: dict[tuple[str, int, str, str], dict[str, str]] = {}
_AUTH_PATH_SEGMENTS = frozenset({"login", "saml", "saml2", "sso", "idp", "adfs", "oauth", "oauth2", "my.policy"})


def url_origin(url: str | httpx.URL) -> tuple[str, str, int]:
    parsed = urlparse(str(url))
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError:
        port = -1
    return scheme, host, port


def is_same_site_url(url: str, site_url: str) -> bool:
    """Return True iff `url` is HTTPS, has no userinfo or '..' segments, and lives under `site_url`."""
    parsed = urlparse(url)
    decoded_path = unquote(parsed.path or "/")
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or ".." in decoded_path.split("/")
    ):
        return False
    site_parsed = urlparse(site_url)
    site_prefix = posixpath.normpath(site_parsed.path or "/").rstrip("/") + "/"
    norm_path = posixpath.normpath(decoded_path)
    return url_origin(url) == url_origin(site_url) and (
        norm_path == site_prefix.rstrip("/") or norm_path.startswith(site_prefix)
    )


def _profile_key() -> str:
    return str(config_path().resolve())


def _profile_hash() -> str:
    return hashlib.sha256(_profile_key().encode("utf-8")).hexdigest()[:12]


def _cache_key(site: Site) -> tuple[str, int, str, str]:
    return (_profile_key(), site.year, site.url, site.token)


def _session_state_file(site: Site) -> Path:
    token_hash = hashlib.sha256(f"{site.url}\0{site.token}".encode("utf-8")).hexdigest()[:16]
    return data_dir() / "state" / f"web_session_{_profile_hash()}_{site.year}_{token_hash}.json"


def _load_cached_cookies(site: Site) -> dict[str, str] | None:
    mem_key = _cache_key(site)
    with _SESSION_LOCK:
        if mem_key in _SESSION_CACHE:
            return dict(_SESSION_CACHE[mem_key])
    path = _session_state_file(site)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    cookies = raw.get("cookies") if isinstance(raw, dict) else None
    if not isinstance(cookies, dict) or not cookies:
        return None
    cleaned = {str(k): str(v) for k, v in cookies.items() if k and v}
    if not cleaned:
        return None
    with _SESSION_LOCK:
        _SESSION_CACHE[mem_key] = cleaned
    return dict(cleaned)


def _save_cached_cookies(site: Site, cookies: dict[str, str]) -> None:
    mem_key = _cache_key(site)
    with _SESSION_LOCK:
        _SESSION_CACHE[mem_key] = dict(cookies)
    payload = {"cookies": cookies, "saved_at": int(time.time())}
    try:
        atomic_write_text(_session_state_file(site), json.dumps(payload, indent=2) + "\n", private=True)
    except OSError:
        # In-memory cache still works even if the state directory is read-only.
        pass


def clear_cached_session(site: Site) -> None:
    """Clear any cached Moodle web-session cookies for `site`."""
    mem_key = _cache_key(site)
    with _SESSION_LOCK:
        _SESSION_CACHE.pop(mem_key, None)
    try:
        _session_state_file(site).unlink(missing_ok=True)
    except OSError:
        pass


def clear_web_sessions(year: int | None = None) -> None:
    """Delete cached web-session cookies for the active config profile (one year or all years)."""
    profile = _profile_key()
    with _SESSION_LOCK:
        for key in list(_SESSION_CACHE):
            if key[0] == profile and (year is None or key[1] == year):
                _SESSION_CACHE.pop(key, None)
    state_dir = data_dir() / "state"
    if not state_dir.exists():
        return
    ph = _profile_hash()
    pattern = f"web_session_{ph}_{year}_*.json" if year is not None else f"web_session_{ph}_*.json"
    for path in state_dir.glob(pattern):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


_LOGIN_HTML_MARKERS = (
    'name="logintoken"',
    "name='logintoken'",
    'name="samlrequest"',
    'name="samlresponse"',
    'id="page-login-index"',
    "pagelayout-login",
    'class="loginform"',
)


def _is_auth_redirect(location: str) -> bool:
    parsed = urlparse(location)
    segments = {seg.lower() for seg in (parsed.path or "").split("/") if seg}
    if segments & _AUTH_PATH_SEGMENTS:
        return True
    query_keys = {k.lower() for k in parse_qs(parsed.query, keep_blank_values=True)}
    return "samlrequest" in query_keys


def _is_unexpected_html_response(response: httpx.Response) -> bool:
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "text/html":
        return False
    cd = (response.headers.get("content-disposition") or "").lower()
    return "attachment" not in cd and "filename" not in cd


def _looks_like_login_html(html_text: str) -> bool:
    low = (html_text or "")[:262144].lower()
    if any(marker in low for marker in _LOGIN_HTML_MARKERS):
        return True
    has_form = "<form" in low
    has_pw = 'type="password"' in low or "type='password'" in low
    if has_form and has_pw and (
        "login/index.php" in low or 'name="username"' in low or "name='username'" in low
    ):
        return True
    return False


def _read_snippet(response: httpx.Response, max_bytes: int = 262144) -> str:
    buf = bytearray()
    for chunk in response.iter_bytes():
        buf.extend(chunk)
        if len(buf) >= max_bytes:
            break
    return bytes(buf[:max_bytes]).decode("utf-8", errors="replace")


def _extract_session_cookies(resp: httpx.Response, site_url: str) -> dict[str, str]:
    """Extract MoodleSession* cookies from `resp.cookies.jar` safely, preferring the most specific matching path."""
    site_path = posixpath.normpath(urlparse(site_url).path or "/")
    site_prefix = site_path.rstrip("/") + "/"
    best: dict[str, tuple[int, str]] = {}
    for cookie in resp.cookies.jar:
        if cookie.is_expired():
            continue
        name = cookie.name or ""
        val = cookie.value or ""
        low = name.lower()
        if not val or not low.startswith("moodlesession") or low.startswith("moodlesessiontest"):
            continue
        cpath = posixpath.normpath(cookie.path or "/")
        cprefix = cpath.rstrip("/") + "/"
        if cpath != "/" and not (site_path == cpath or site_prefix.startswith(cprefix)):
            continue
        score = len(cpath)
        prev = best.get(name)
        if prev is None or score >= prev[0]:
            best[name] = (score, val)
    return {name: val for name, (_, val) in best.items()}


def _cookie_header(cookies: dict[str, str]) -> dict[str, str]:
    if not cookies:
        return {}
    return {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}


def _request_autologin_key(site: Site) -> tuple[str, str]:
    if not site.private_token:
        raise AuthError(
            "This file requires a Moodle web session, but no mobile private token is stored. "
            f"Run `mdl auth login --year {site.year}` once to refresh your login, then try again."
        )
    url = f"{site.url}/webservice/rest/server.php"
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            response = client.post(
                url,
                data={
                    "wstoken": site.token,
                    "wsfunction": "tool_mobile_get_autologin_key",
                    "moodlewsrestformat": "json",
                    "privatetoken": site.private_token,
                },
                headers={"User-Agent": "MoodleMobile"},
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise MoodleError(f"Could not request Moodle autologin key: {sanitize_http_error(exc)}") from None

    try:
        result = response.json()
    except json.JSONDecodeError as exc:
        raise MoodleError(
            f"Moodle returned a non-JSON response for tool_mobile_get_autologin_key (HTTP {response.status_code})."
        ) from exc

    if isinstance(result, dict) and "exception" in result:
        code = str(result.get("errorcode") or "autologin_error")
        if code == "autologinkeygenerationlockout":
            raise MoodleError(
                "Moodle rate-limits web-session autologin keys to once every few minutes; please try again shortly."
            )
        msg = str(result.get("message") or "Could not obtain Moodle autologin key.")
        detail = redact_secrets(f"{code}: {msg}", site.token)
        detail = redact_secrets(detail, site.private_token)
        if code in {"invalidtoken", "invalidprivatetoken"}:
            raise AuthError(
                f"{detail}. Run `mdl auth login --year {site.year}` to refresh your Moodle tokens."
            )
        raise MoodleError(detail)

    if not isinstance(result, dict) or not result.get("key") or not result.get("autologinurl"):
        raise MoodleError("Moodle did not return an autologin key.")

    key = str(result["key"]).strip()
    autologin_url = str(result["autologinurl"]).strip()
    if not is_same_site_url(autologin_url, site.url):
        raise ValueError(f"Refusing untrusted Moodle autologin URL: {sanitize_url(autologin_url)}.")
    return key, autologin_url


def _get_cookies_with_source(site: Site, *, force_refresh: bool = False) -> tuple[dict[str, str], bool]:
    if not force_refresh:
        cached = _load_cached_cookies(site)
        if cached:
            return cached, True

    if not site.private_token:
        raise AuthError(
            "This file requires a Moodle web session, but no mobile private token is stored. "
            f"Run `mdl auth login --year {site.year}` once to refresh your login, then try again."
        )
    userid = int(get_site_info(site=site)["userid"])
    key, autologin_url = _request_autologin_key(site)

    with httpx.Client(timeout=30, follow_redirects=False) as client:
        try:
            resp = client.post(
                autologin_url,
                data={"userid": str(userid), "key": key, "urltogo": f"{site.url}/my/"},
                headers={"User-Agent": "MoodleMobile"},
            )
        except httpx.HTTPError as exc:
            raise MoodleError(f"Moodle autologin failed: {sanitize_http_error(exc)}") from None

    session_cookies = _extract_session_cookies(resp, site.url)
    location = resp.headers.get("location", "").strip() if resp.status_code in (301, 302, 303, 307, 308) else ""
    next_url = urljoin(str(resp.url), location) if location else ""
    autologin_succeeded = bool(
        next_url and is_same_site_url(next_url, site.url) and not _is_auth_redirect(next_url)
    )

    if not autologin_succeeded or not session_cookies:
        raise AuthError(
            "Moodle autologin did not establish a web session. "
            f"Try running `mdl auth login --year {site.year}` again."
        )

    _save_cached_cookies(site, session_cookies)
    return session_cookies, False


def get_web_session_cookies(site: Site, *, force_refresh: bool = False) -> dict[str, str]:
    """Obtain (or return cached) MoodleSession cookies for `site` via mobile autologin."""
    cookies, _ = _get_cookies_with_source(site, force_refresh=force_refresh)
    return cookies


def fetch_web_html(site: Site, url: str) -> str:
    """Fetch a same-site Moodle web page using a cached/autologin web session."""
    if not is_same_site_url(url, site.url):
        raise ValueError(f"Refusing to fetch non-Moodle URL with web session: {sanitize_url(url)}.")

    for attempt in range(2):
        cookies, used_cache = _get_cookies_with_source(site, force_refresh=(attempt == 1))
        current_url = url
        needs_refresh = False

        with httpx.Client(timeout=30, follow_redirects=False) as client:
            for hop in range(MAX_REDIRECTS + 1):
                client.cookies.clear()
                try:
                    response = client.get(current_url, headers=_cookie_header(cookies))
                except httpx.HTTPError as exc:
                    raise MoodleError(f"Could not fetch Moodle page: {sanitize_http_error(exc)}") from None

                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location", "").strip()
                    if not location or hop == MAX_REDIRECTS:
                        raise MoodleError(f"Redirect failed while fetching {sanitize_url(url)}.")
                    next_url = urljoin(current_url, location)
                    if _is_auth_redirect(next_url) or not is_same_site_url(next_url, site.url):
                        if _is_auth_redirect(next_url):
                            clear_cached_session(site)
                        if used_cache:
                            clear_cached_session(site)
                            needs_refresh = True
                            break
                        raise AuthError(
                            f"Moodle web session was rejected while fetching {sanitize_url(url)}. "
                            f"Run `mdl auth login --year {site.year}` and try again."
                        )
                    current_url = next_url
                    continue

                if response.status_code in (401, 403):
                    if used_cache:
                        clear_cached_session(site)
                        needs_refresh = True
                        break
                    raise AuthError(f"HTTP {response.status_code} fetching {sanitize_url(url)}.")
                if response.status_code >= 400:
                    raise MoodleError(f"HTTP {response.status_code} fetching {sanitize_url(url)}.")
                if _looks_like_login_html(response.text):
                    clear_cached_session(site)
                    if used_cache:
                        needs_refresh = True
                        break
                    raise AuthError(
                        f"Moodle web session was rejected while fetching {sanitize_url(url)}. "
                        f"Run `mdl auth login --year {site.year}` and try again."
                    )
                return response.text

        if not needs_refresh:
            break

    raise MoodleError(f"Could not fetch {sanitize_url(url)} after refreshing Moodle web session.")


@contextlib.contextmanager
def open_web_file_stream(site: Site, url: str) -> Iterator[httpx.Response]:
    """Stream a Moodle web-authenticated file URL (e.g. plagiarism/tomagrade/getfile.php).

    MoodleSession cookies are only sent while staying on the configured Moodle site.
    If Moodle redirects off-site to an external HTTPS signed-download URL (non-SSO),
    cookies are permanently stripped for all remaining hops (including any bounce-back).
    """
    if not is_same_site_url(url, site.url):
        raise ValueError(f"Refusing to open non-Moodle URL with web session: {sanitize_url(url)}.")

    for attempt in range(2):
        cookies, used_cache = _get_cookies_with_source(site, force_refresh=(attempt == 1))
        current_url = url
        on_site = True
        needs_refresh = False

        client = httpx.Client(timeout=30, follow_redirects=False)
        yielded = False
        try:
            for hop in range(MAX_REDIRECTS + 1):
                client.cookies.clear()
                req_headers = _cookie_header(cookies) if on_site else None
                try:
                    cm = client.stream("GET", current_url, headers=req_headers)
                    response = cm.__enter__()
                except httpx.HTTPError as exc:
                    raise MoodleError(f"Could not download file: {sanitize_http_error(exc)}") from None

                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location", "").strip()
                    cm.__exit__(None, None, None)
                    if not location or hop == MAX_REDIRECTS:
                        raise MoodleError(f"Redirect failed while fetching {sanitize_url(url)}.")
                    next_url = urljoin(current_url, location)
                    next_parsed = urlparse(next_url)
                    if (
                        next_parsed.scheme.lower() != "https"
                        or not next_parsed.hostname
                        or next_parsed.username is not None
                        or next_parsed.password is not None
                    ):
                        raise ValueError(
                            f"Refusing insecure redirect to {sanitize_url(next_url)}."
                        )
                    if _is_auth_redirect(next_url):
                        if on_site:
                            clear_cached_session(site)
                            if used_cache:
                                needs_refresh = True
                                break
                        if not on_site:
                            raise AuthError(
                                f"External download host redirected to an authentication page while fetching {sanitize_url(url)}."
                            )
                        raise AuthError(
                            f"Moodle web session was rejected while fetching {sanitize_url(url)}. "
                            f"Run `mdl auth login --year {site.year}` and try again."
                        )
                    if not is_same_site_url(next_url, site.url):
                        on_site = False
                    current_url = next_url
                    continue

                if response.status_code in (401, 403):
                    status = response.status_code
                    cm.__exit__(None, None, None)
                    if on_site and used_cache:
                        clear_cached_session(site)
                        needs_refresh = True
                        break
                    if not on_site:
                        raise AuthError(
                            f"HTTP {status} fetching {sanitize_url(url)} from external download host."
                        )
                    raise AuthError(f"HTTP {status} fetching {sanitize_url(url)}. Check your Moodle login.")

                if response.status_code >= 400:
                    status = response.status_code
                    cm.__exit__(None, None, None)
                    raise MoodleError(f"HTTP {status} fetching {sanitize_url(url)}.")

                if on_site and _is_unexpected_html_response(response):
                    try:
                        snippet = _read_snippet(response)
                    except httpx.HTTPError as exc:
                        raise MoodleError(f"Could not download file: {sanitize_http_error(exc)}") from None
                    finally:
                        cm.__exit__(None, None, None)
                    if _looks_like_login_html(snippet):
                        clear_cached_session(site)
                        if used_cache:
                            needs_refresh = True
                            break
                        raise AuthError(
                            f"Moodle web session was rejected while fetching {sanitize_url(url)}. "
                            f"Run `mdl auth login --year {site.year}` and try again."
                        )
                    raise MoodleError(
                        "Moodle returned an HTML page instead of a graded submission file "
                        "(the file may not be available yet or your session may have expired)."
                    )

                yielded = True
                try:
                    yield response
                finally:
                    cm.__exit__(None, None, None)
                return
        finally:
            client.close()

        if yielded or not needs_refresh:
            break

    raise MoodleError(f"Could not fetch {sanitize_url(url)} after refreshing Moodle web session.")
