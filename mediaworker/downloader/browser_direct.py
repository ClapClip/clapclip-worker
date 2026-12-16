"""Private, short-lived browser hints from the current info result only.

No destination is resolved or requested here. The owner-bound backend must
admit the destination before projection; the browser must use an anonymous
CORS fetch with redirect:error. A hint is never proof of a usable download.
"""
from datetime import datetime, timezone
import ipaddress
import math
import re
import time
from urllib.parse import parse_qsl, unquote, urlsplit

from .safety import ServiceError, hostname

_BROWSER_DEFAULT_HEADERS = {"user-agent", "accept", "accept-language"}
_CREDENTIAL_FIELDS = {"cookies", "cookiefile", "cookiesfrombrowser", "cookies_from_browser"}
_CREDENTIAL_QUERY = {"access_token", "id_token", "refresh_token", "oauth_token", "authorization", "bearer",
                     "cookie", "session", "session_id", "sessionid", "password", "passwd", "auth_token", "login"}
_EXPIRY_KEYS = {"expire", "expires"}
_MAX_URL = 8192
_TTL = 300


def _number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
    except OverflowError:
        return False


def _codec(value):
    return (isinstance(value, str) and value.lower() not in {"none", "unknown", "n/a", "null", "undefined"}
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", value) is not None)


def _anonymous_defaults(info, source):
    for item in (info, source):
        if any(item.get(name) is not None for name in _CREDENTIAL_FIELDS):
            return False
        headers = item.get("http_headers")
        if headers is None:
            continue
        if not isinstance(headers, dict):
            return False
        for name, value in headers.items():
            if (not isinstance(name, str) or not isinstance(value, str)
                    or len(value) > 2048 or re.search(r"[\x00-\x1f\x7f]", value)):
                return False
            if name.lower() in _BROWSER_DEFAULT_HEADERS:
                continue
            # yt-dlp's standard headers include this browser-managed hint.
            # It is not forwarded, and the real CORS fetch can still fail.
            if name.lower() == "sec-fetch-mode" and value == "navigate":
                continue
            return False
    return True


def _url_and_expiry(value, now):
    if (not isinstance(value, str) or not value or len(value) > _MAX_URL
            or re.search(r"[\x00-\x20\\\x7f]", value) or "#" in value):
        return None
    try:
        value.encode("utf-8", errors="strict")
        parsed = urlsplit(value)
        host = hostname(parsed.hostname or "")
        if (parsed.scheme != "https" or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None):
            return None
        if (not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", parsed.netloc)
                or host.endswith((".localhost", ".local", ".internal", ".localdomain", ".home.arpa"))
                or re.search(r"\.(?:m3u8?|mpd|ism|isml)(?:$|[/;])", unquote(parsed.path), re.I)):
            return None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return None
        # Reject legacy numeric IPv4 spellings too. Final DNS/public-address
        # validation remains the backend's mandatory projection gate.
        if all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", part) for part in host.split(".")):
            return None
        expires = now + _TTL
        for key, raw in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=128):
            if key.lower() in {"x-amz-signedheaders", "x-goog-signedheaders"} and raw.lower() != "host":
                return None
            if key.lower() in _CREDENTIAL_QUERY:
                return None
            if key.lower() not in _EXPIRY_KEYS:
                continue
            if not re.fullmatch(r"[0-9]{1,12}", raw):
                return None
            source_expiry = int(raw)
            if source_expiry > 253402300799:
                return None
            expires = min(expires, source_expiry)
        if expires <= now:
            return None
        return value, datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, UnicodeError, ServiceError):
        return None


def _public_recording(row):
    return (row.get("availability") in (None, "public", "unlisted")
            and row.get("live_status") in (None, "not_live", "was_live", "post_live")
            and all(row.get(name) is None or row.get(name) is False for name in
                    ("is_live", "has_drm", "hls_aes", "is_private", "needs_auth")))


def unique_sources(info):
    """A repeated format ID cannot be bound safely on this or a later extraction."""
    if (not isinstance(info, dict) or info.get("_type") not in (None, "video") or "entries" in info
            or not _public_recording(info) or not _number(info.get("duration"))
            or not isinstance(info.get("formats"), list)):
        return {}
    sources = {}
    for row in info["formats"]:
        fid = row.get("format_id") if isinstance(row, dict) else None
        if isinstance(fid, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", fid):
            sources[fid] = None if fid in sources else row
    return {fid: row for fid, row in sources.items() if row is not None and _public_recording(row)}


def audio_only_source(source):
    """Require positive audio evidence and explicit absence of a video track."""
    return (source is not None and source.get("vcodec") == "none" and _codec(source.get("acodec"))
            and source.get("video_ext") in (None, "none")
            and all(source.get(name) in (None, 0) for name in ("width", "height", "fps", "vbr"))
            and source.get("ext") in ("m4a", "webm", "mp3", "opus", "ogg", "aac", "mp4")
            and source.get("protocol") in ("http", "https", "m3u8_native", "http_dash_segments"))


def progressive_url(info, source, now):
    """Project only an anonymous, single-file audiovisual stream with a short expiry."""
    if (source.get("ext") not in ("mp4", "webm") or source.get("protocol") != "https"
            or not _codec(source.get("vcodec")) or not _codec(source.get("acodec"))
            or not _number(source.get("width")) or not _number(source.get("height"))
            or any(source.get(name) is not None for name in ("fragments", "fragment_base_url", "requested_formats"))
            or source.get("manifest_url") not in (None, "") or not _anonymous_defaults(info, source)):
        return None
    if not _number(now) or now > 253402300799 - _TTL:
        return None
    direct = _url_and_expiry(source.get("url"), int(now))
    if direct is None:
        return None
    url, expires = direct
    return {"url": url, "expiresAt": expires, "ext": source["ext"]}


def private_sources(info, *, now=None):
    moment = time.time() if now is None else now
    direct, audio = {}, set()
    for fid, source in unique_sources(info).items():
        if audio_only_source(source):
            audio.add(fid)
        elif hint := progressive_url(info, source, moment):
            direct[fid] = hint
    return direct, audio


def attach_candidates(options, direct, audio):
    """Only annotate private options. Never add source URLs to public format labels."""
    for option in options.values():
        option.pop("browserDirect", None)
        option.pop("audioOnlySource", None)
        components = option.get("components")
        video = option.get("component_video")
        public = option.get("public")
        if (not isinstance(components, list) or len(components) != 1 or not isinstance(components[0], str)
                or not isinstance(video, list) or len(video) != 1 or not isinstance(public, dict)):
            continue
        fid = components[0]
        if (option.get("audio") is True and video[0] is False and fid in audio and public.get("ext") == "mp3"):
            option["audioOnlySource"] = True
        elif (option.get("audio") is False and video[0] is True and fid in direct
              and direct[fid]["ext"] == public.get("ext")):
            option["browserDirect"] = direct[fid]
