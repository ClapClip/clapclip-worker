"""Private browser-only hints for two tracks from one eligible public recording.

The platform's explicit attribution licence and non-music metadata are necessary
conditions, not proof of ownership. No source requests, resolution, or merging
are performed here. Main must independently check the URLs and authorize use.
"""
import re
from datetime import datetime, timezone
from unicodedata import normalize
from urllib.parse import parse_qsl, unquote, urlsplit

from .browser_direct import _anonymous_defaults, _url_and_expiry, audio_only_source, unique_sources

# Full value matches only. Never infer permission from a description or tags.
_CC_BY = re.compile(
    r"Creative Commons Attribution licen[cs]e \(reuse allowed\)"
    r"|(?:Creative Commons Attribution|CC[ -]BY)(?: (?:1\.0|2\.0|2\.5|3\.0|4\.0))?"
    r"|https://creativecommons\.org/licenses/by/(?:1\.0|2\.0|2\.5|3\.0|4\.0)/?", re.I | re.ASCII)
_CATEGORIES = {
    "education", "science & technology", "howto & style", "travel & events", "news & politics",
    "autos & vehicles", "pets & animals", "sports", "people & blogs", "nonprofits & activism",
    "film & animation", "gaming", "comedy", "entertainment",
}
_MUSIC_FIELDS = (
    "music", "music_info", "music_track", "music_video_type", "musicVideoType", "music_tracks",
    "track", "track_id", "track_number", "artist", "artists", "album", "album_artist",
    "composer", "genre", "genres", "song", "songs", "song_name", "soundtrack",
)
_MUSIC_TEXT = re.compile(
    r"\b(?:music(?:al)?|songs?|tracks?|albums?|artists?|lyrics?|soundtracks?|concerts?|"
    r"instrumental|remix|karaoke|official audio|cover song|symphony|dj set|ost|vevo)\b"
    r"| - topic\b|🎵|🎶|音乐|音樂|歌曲|演唱会|演唱會|配乐|配樂|音楽|음악|m[uú]sica|musique|musik|музык",
    re.I)
_CREDENTIALS = ("authorization", "proxy-authorization", "cookie", "username", "password", "http_auth",
                "auth", "credentials", "token", "access_token", "sessionid", "cookies", "referer", "origin")
# Main rejects additional credential-bearing parameters on track pairs.
_TRACK_PARAMS = {"range", "sq", "manifest", "playlist", "sabr", "pot", "api_key", "credential",
                 "x-api-key", "x-auth-token", "set-cookie", "referrer", "http_headers", "headers",
                 "x-amz-credential", "x-amz-security-token", "x-goog-credential", "x-goog-security-token"}
_AUDIO = re.compile(r"aac(?:-lc)?|mp4a\.40\.(?:2|5|29)", re.I | re.ASCII)
_VIDEO = re.compile(r"h\.?264|avc1(?:\.[0-9a-f]{6})?", re.I | re.ASCII)


def _eligible(info):
    license_name = info.get("license")
    if not isinstance(license_name, str) or not _CC_BY.fullmatch(license_name.strip()):
        return False
    extractors = [info[k] for k in ("extractor", "extractor_key") if k in info]
    if not extractors or not all(isinstance(x, str) and x.casefold() == "youtube" for x in extractors):
        return False
    if (info.get("availability") != "public" or info.get("live_status") not in (None, "not_live")
            or info.get("age_limit") not in (None, 0) or info.get("was_live") or info.get("is_unlisted")
            or not isinstance(info.get("title"), str) or not info["title"].strip()):
        return False
    categories = info.get("categories")
    if (not isinstance(categories, list) or not categories
            or not all(isinstance(x, str) and x.casefold() in _CATEGORIES for x in categories)):
        return False
    if any(info.get(key) for key in _MUSIC_FIELDS):
        return False
    tags = info.get("tags") or []
    if not isinstance(tags, list):
        return False
    fields = [info.get(key) for key in ("title", "description", "category", "channel", "uploader", "alt_title")]
    return all(value is None or (isinstance(value, str) and not _MUSIC_TEXT.search(normalize("NFKC", value)))
               for value in fields + tags)


def _source(info, row, now):
    if (row.get("protocol") != "https" or row.get("availability") not in (None, "public")
            or row.get("age_limit") not in (None, 0) or row.get("live_status") not in (None, "not_live")
            or row.get("manifest_url") not in (None, "") or row.get("is_unlisted") or row.get("was_live")
            or any(row.get(key) is not None for key in (
                "fragments", "fragment_base_url", "requested_formats", "requested_downloads",
                "extra_param_to_segment_url", "extra_param_to_key_url", "http_auth"))
            or any(row.get(key) for key in _MUSIC_FIELDS)
            or any(item.get(k) is not None for k in _CREDENTIALS for item in (info, row))
            or not _anonymous_defaults(info, row)):
        return None
    if "video_id" in row and row["video_id"] != info.get("id"):
        return None
    value = row.get("url")
    if not isinstance(value, str) or not value.isascii() or re.search(r"%(?![0-9a-fA-F]{2})", value):
        return None
    direct = _url_and_expiry(value, now)
    if not direct:
        return None
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if not host.endswith(".googlevideo.com"):
        return None
    try:
        path = unquote(parsed.path, errors="strict")
        query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=128, errors="strict")
    except ValueError:
        return None
    if not path.startswith("/") or re.search(r"(?:^|/)manifest(?:/|$)|[\s\\\x00-\x1f\x7f]", path, re.I):
        return None
    identity = None
    for raw_key, value in query:
        key = raw_key.casefold()
        if key in _CREDENTIALS or key in _TRACK_PARAMS:
            return None
        if key == "id":
            if raw_key != "id" or identity is not None or not value:
                return None
            identity = value
        if key == "mime" and value != ("audio/mp4" if row["vcodec"] == "none" else "video/mp4"):
            return None
    return direct, identity


def _video(row, width, height):
    w, h = row.get("width"), row.get("height")
    return (row.get("ext") == "mp4" and row.get("acodec") == "none"
            and row.get("audio_ext") in (None, "none") and row.get("audio_channels") in (None, 0)
            and isinstance(row.get("vcodec"), str) and _VIDEO.fullmatch(row["vcodec"])
            and type(w) is int and type(h) is int and not w % 2 and not h % 2
            and 2 <= w <= min(1280, width) and 2 <= h <= min(720, height))


def _usable_single(hint, cutoff):
    # A progressive hint rejected by Main cannot take the MP4 slot.
    url = urlsplit(hint["url"])
    return (hint["expiresAt"] > cutoff and url.path.startswith("/")
            and (url.hostname == "googlevideo.com" or url.hostname.endswith(".googlevideo.com"))
            and not any(key.casefold() in {"proxy-authorization", "referer", "cookies"}
                        for key, _ in parse_qsl(url.query, keep_blank_values=True)))


def youtube_candidates(info, direct, max_width, max_height, now):
    """Select from all tracks before the eight-item website menu is built."""
    # Leave time to get an owner-bound permit (Main requires >1 second).
    cutoff = datetime.fromtimestamp(now + 5, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    direct = {fid: hint for fid, hint in direct.items() if _usable_single(hint, cutoff)}
    if not _eligible(info):
        return direct, {}

    audio, videos = {}, []
    for fid, row in unique_sources(info).items():
        pure = row.get("ext") == "m4a" and audio_only_source(row) and _AUDIO.fullmatch(row["acodec"])
        if not pure and not _video(row, max_width, max_height):
            continue
        source = _source(info, row, now)
        if not source:
            continue
        (url, expiry), identity = source
        if expiry <= cutoff:
            continue
        end = int(datetime.fromisoformat(expiry).timestamp())
        if pure:
            abr = row.get("abr")
            rate = abr if type(abr) in (int, float) and 0 < abr <= 10000 else 0
            # At most one candidate per expiry second and identity. This bounds
            # comparison work even for an extractor with many identical tracks.
            group = audio.setdefault(identity, {})
            pick = (-rate, fid, url)
            if end not in group or pick < group[end]:
                group[end] = pick
        else:
            videos.append((fid, url, end, identity))

    pairs = {}
    for vid, url, end, identity in videos:
        # A later audio expiry is useful only until the video itself expires.
        choices = ((-min(end, stop), rate_key, aid, audio_url)
                   for stop, (rate_key, aid, audio_url) in audio.get(identity, {}).items()
                   if url != audio_url and vid != aid)
        best = min(choices, default=None)
        if best is not None:
            expiry_key, rate_key, aid, audio_url = best
            expiry = datetime.fromtimestamp(-expiry_key, timezone.utc).isoformat().replace("+00:00", "Z")
            hint = {"url": url, "audioUrl": audio_url, "expiresAt": expiry, "ext": "mp4"}
            pairs[vid] = (expiry_key, rate_key, aid, hint)
    return direct, pairs
