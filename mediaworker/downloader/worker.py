"""Shared download processing for local jobs and the private outbound node."""
from dataclasses import dataclass, field
from contextlib import nullcontext
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from .timings import record as record_timing
from .safety import ServiceError, hostname
from .policy import DOWNLOAD_POLICY_VERSION, DOWNLOAD_LIMITS
from .fresh_metadata import encode_component, read_component
from .browser_direct import attach_candidates, audio_only_source, private_sources, unique_sources
from .browser_split import youtube_candidates
from .mp4_copy import PROBE_ENTRIES, compatible as copy_compatible, probe_shape

PROTOCOLS = {"http", "https", "m3u8_native", "http_dash_segments"}
FORMAT_ID = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
log = logging.getLogger(__name__)


def positive_env(name, default, maximum):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if value < 1 or value > maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


@dataclass
class Config:
    max_duration: int = DOWNLOAD_LIMITS["maxDuration"]
    max_width: int = DOWNLOAD_LIMITS["maxWidth"]
    max_height: int = DOWNLOAD_LIMITS["maxHeight"]
    job_timeout: int = 300
    info_timeout: int = 40
    extra_hosts: tuple = ()
    public_dns: bool = False
    python: str = sys.executable
    ffmpeg: str = field(default_factory=lambda: shutil.which("ffmpeg") or "ffmpeg")
    ffprobe: str = field(default_factory=lambda: shutil.which("ffprobe") or "ffprobe")
    node: str = field(default_factory=lambda: shutil.which("node") or "")

    @classmethod
    def from_env(cls):
        extra = tuple(hostname(item.strip()) for item in os.environ.get("DOWNLOAD_EXTRA_ALLOWED_HOSTS", "").split(",") if item.strip())
        return cls(
            job_timeout=positive_env("DOWNLOAD_JOB_TIMEOUT", 300, 1800),
            info_timeout=positive_env("DOWNLOAD_INFO_TIMEOUT", 40, 120),
            extra_hosts=extra,
            public_dns=os.environ.get("DOWNLOAD_PUBLIC_DNS") == "true",
            ffmpeg=os.environ.get("DOWNLOAD_FFMPEG", shutil.which("ffmpeg") or "ffmpeg"),
            ffprobe=os.environ.get("DOWNLOAD_FFPROBE", shutil.which("ffprobe") or "ffprobe"),
            node=os.environ.get("DOWNLOAD_NODE", shutil.which("node") or ""),
        )


def finite_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _format_candidates(info):
    candidates = []
    for item in info.get("formats", []):
        if not isinstance(item, dict) or not FORMAT_ID.fullmatch(str(item.get("format_id", ""))):
            continue
        if item.get("has_drm") or item.get("protocol") not in PROTOCOLS:
            continue
        if item.get("ext") not in {"mp4", "webm", "m4a", "mp3", "opus", "ogg", "aac"}:
            continue
        # Missing codecs are not evidence of audio; never advertise fake MP3.
        audio = bool(item.get("acodec") and item["acodec"] != "none")
        video = bool(item.get("vcodec") and item["vcodec"] != "none")
        # Generic direct files may omit codecs entirely. Offer their container,
        # verify its video stream locally before release, and never infer MP3.
        unknown = (info.get("extractor") == "generic" and item.get("vcodec") is None
                   and item.get("acodec") is None and item.get("video_ext") in {"mp4", "webm"}
                   and item.get("protocol") in {"http", "https"})
        candidates.append({**item, "_audio": audio, "_video": video or unknown, "_unknown": unknown})
    return candidates


def format_options(info, max_width=1280, max_height=720, *, distributed=False, platform=None):
    candidates = _format_candidates(info)
    audios = sorted([item for item in candidates if item["_audio"]], key=lambda item: (not item["_video"], finite_number(item.get("abr")) or 0), reverse=True)
    pairs = {}
    youtube = distributed and platform == "YouTube"
    if distributed:
        now = int(time.time())
        direct, audio_ids = private_sources(info, now=now)
        if youtube:
            direct, pairs = youtube_candidates(info, direct, max_width, max_height, now)
        # Confirmed standalone audio outranks an unknown or combined track.
        audios.sort(key=lambda row: row["format_id"] not in audio_ids)
    options, seen = {}, set()
    def video_order(row):
        height = finite_number(row.get("height")) or 0
        width = finite_number(row.get("width")) or 0
        if min(width, height) <= 0:
            return (3,) if youtube else (-height, False, 0)
        scale = min(1, max_width / width, max_height / height)
        # Prefer an already conforming source at the same output resolution,
        # then the smallest larger source instead of needlessly fetching 4K.
        if youtube:
            # Only a deliverable MP4 can win an MP4 quality slot. Keep WebM
            # independent and rank transfer candidates before legacy-only rows.
            fid = row["format_id"]
            single = direct.get(fid)
            pair = pairs.get(fid)
            group = (0 if row["ext"] == "mp4" else 1) if single or pair else 2
            displayed = int(height * scale) // 2 * 2
            expiry, bitrate = pair[:2] if pair else (0, 0)
            if single:
                expiry = -datetime.fromisoformat(single["expiresAt"]).timestamp()
            return group, -displayed, not single, expiry, bitrate, scale < 1, width * height, str(fid)
        if distributed:
            # Dedupe is by the displayed, even output height. Prefer progressive
            # choices within that group before considering a separate track.
            return (-(int(height * scale) // 2 * 2), row["format_id"] not in direct, scale < 1, width * height)
        return (-int(height * scale), scale < 1, width * height)

    for item in sorted(candidates, key=video_order):
        if not item["_video"] or item.get("ext") not in {"mp4", "webm"}:
            continue
        height = finite_number(item.get("height"))
        width = finite_number(item.get("width"))
        if height is None or width is None or height <= 0 or width <= 0:
            continue
        if min(width, height, max_width, max_height) < 2:
            continue  # 4:2:0 video needs even dimensions; audio remains valid.
        scale = min(1, max_width / width, max_height / height)
        width, height = max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)
        quality = f"{int(height)}p" if height else "Original"
        ext = item["ext"]
        selected = [item]
        silent = False
        if not item["_audio"] and not item["_unknown"]:
            compatible = next((audio for audio in audios if not audio["_video"] and ((ext == "mp4" and audio["ext"] == "m4a") or (ext == "webm" and audio["ext"] in {"webm", "opus", "ogg"}))), None)
            if compatible is not None:
                selected.append(compatible)
            else:
                silent = True
        if (ext, quality) in seen:
            continue
        seen.add((ext, quality))
        fid = "f_" + uuid.uuid4().hex
        public = {"id": fid, "label": f"{quality} · {ext.upper()}" + (" · video only" if silent else ""), "ext": ext, "quality": quality,
                  "width": int(width), "height": int(height)}
        options[fid] = {
            "public": public,
            "components": [part["format_id"] for part in selected],
            # Audio has no video dimensions. Larger video sources are scaled
            # locally; never filter a separate audio track by video dimensions.
            "component_video": [part["_video"] for part in selected],
            "audio": False,
        }
        if len(options) >= 8:
            break
    if audios:
        audio = audios[0]
        fid = "f_" + uuid.uuid4().hex
        options[fid] = {
            "public": {"id": fid, "label": "Audio · MP3", "ext": "mp3", "quality": "192 kbps"},
            "components": [audio["format_id"]],
            "component_video": [False],
            "audio": True,
        }
    if distributed:
        attach_candidates(options, direct, audio_ids)
        for option in options.values():
            if option["audio"]:
                continue
            vid = option["components"][0]
            if vid in pairs:
                _, _, aid, hint = pairs[vid]
                option.update(splitLicense="cc-by", components=[vid, aid],
                              component_video=[True, False], browserDirect=hint)
    return options


def resolve_format_option(info, option, max_width=1280, max_height=720):
    """Revalidate the chosen streams, independently of the short display menu."""
    def unavailable():
        raise ServiceError("NO_FORMATS", "The selected format is no longer available.", 422)

    if not isinstance(option, dict):
        unavailable()
    components, audio, public = option.get("components"), option.get("audio"), option.get("public")
    if (not isinstance(components, list) or not 1 <= len(components) <= 2
            or not all(isinstance(part, str) and FORMAT_ID.fullmatch(part) for part in components)
            or len(set(components)) != len(components) or not isinstance(audio, bool)
            or not isinstance(public, dict)):
        unavailable()
    ext = public.get("ext")
    if not isinstance(ext, str) or ext not in ({"mp3"} if audio else {"mp4", "webm"}):
        unavailable()
    candidates = _format_candidates(info)
    selected = []
    for component in components:
        candidate = next((row for row in candidates if row["format_id"] == component), None)
        if candidate is None:
            unavailable()
        selected.append(candidate)
    first = selected[0]
    # Previously accepted tasks omit this field. For new audio-only jobs
    # re-check the exact track before enabling network access to media.
    if "audioOnlySource" in option:
        if (option["audioOnlySource"] is not True or not audio or len(components) != 1
                or not audio_only_source(unique_sources(info).get(components[0]))):
            unavailable()
    if audio:
        if len(selected) != 1 or not first["_audio"]:
            unavailable()
    else:
        width, height = finite_number(first.get("width")), finite_number(first.get("height"))
        if (not first["_video"] or first["ext"] != ext or width is None or height is None
                or min(width, height, max_width, max_height) < 2):
            unavailable()
        if len(selected) == 2:
            track = selected[1]
            compatible = track["ext"] == "m4a" if ext == "mp4" else track["ext"] in {"webm", "opus", "ogg"}
            if first["_audio"] or first["_unknown"] or not track["_audio"] or track["_video"] or not compatible:
                unavailable()
        scale = min(1, max_width / width, max_height / height)
        public = {**public, "width": max(2, int(width * scale) // 2 * 2),
                  "height": max(2, int(height * scale) // 2 * 2)}
    resolved = {"public": public, "components": list(components), "audio": audio,
                "component_video": [part["_video"] for part in selected]}
    if option.get("audioOnlySource") is True:
        resolved["audioOnlySource"] = True
    return resolved


def stop_process(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # taskkill may be unavailable or denied; the Popen handle can still
        # terminate our own child. Never silently wait for a timed-out job.
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


def _extractor_failure_code(stderr):
    """Return a reviewed category; never expose extractor output in logs or APIs."""
    text = stderr.casefold()
    if "clapclip_reextract_disabled" in text or "clapclip_fresh_metadata_invalid" in text:
        return "INVALID_FRESH_METADATA"
    if re.search(r"destination unavailable|proxy authentication|required proxy|proxy error.{0,80}403", text):
        return "EGRESS_REJECTED"
    if re.search(r"\b429\b|too many requests|rate.?limit", text):
        return "HTTP_RATE_LIMITED"
    if re.search(r"\b(500|502|503|504)\b|timed? out|temporary failure|connection reset|connection refused|remote end closed", text):
        return "HTTP_TRANSIENT"
    if re.search(r"\b403\b", text):
        return "HTTP_FORBIDDEN"
    if re.search(r"\bprivate\b|members.only|login required|sign.?in required|not authorized", text):
        return "SOURCE_RESTRICTED"
    if re.search(r"requested format.{0,80}(not available|unavailable)|format.{0,40}(not available|unavailable)", text):
        return "FORMAT_UNAVAILABLE"
    if re.search(r"unsupported url|no suitable extractor", text):
        return "UNSUPPORTED_MEDIA"
    return "EXTRACTOR_FAILED"


class ProcessRunner:
    def __init__(self, config, proxy):
        self.config, self.proxy = config, proxy
        self.output_details = None

    def base_args(self):
        c = self.config
        args = [c.python, str(Path(__file__).with_name("yt_runner.py")),
                "--ignore-config", "--no-plugin-dirs", "--no-remote-components",
                "--no-playlist", "--playlist-end", "1", "--no-cache-dir", "--no-cookies",
                "--no-cookies-from-browser", "--no-write-comments",
                "--no-write-subs", "--no-write-auto-subs", "--no-write-thumbnail",
                "--no-check-formats", "--socket-timeout", "15", "--retries", "1",
                "--fragment-retries", "1", "--extractor-retries", "1",
                "--proxy", self.proxy.url, "--geo-verification-proxy", self.proxy.url,
                "--downloader", "native", "--fixup", "never", "--no-warnings",
                "--no-js-runtimes", "--js-runtimes", "node:" + c.node,
                "--concurrent-fragments", "1", "--limit-rate", "8M",
                "--match-filter", "!is_live"]
        return args

    def run(self, args, directory, cancel, timeout, on_line=None, output_limit=8 * 1024 * 1024, failure_phase="process"):
        from .egress import EgressProxy
        # A new receipt belongs to this invocation, including a nested native
        # fallback. Requests capture it on entry, so late handlers cannot write
        # into the next run's observations. Observations never replace causes.
        scope = (self.proxy.diagnostics(failure_phase)
                 if isinstance(self.proxy, EgressProxy) and failure_phase in {"info", "download_source"}
                 else nullcontext())
        with scope:
            return self._run(args, directory, cancel, timeout, on_line, output_limit, failure_phase)

    def _run(self, args, directory, cancel, timeout, on_line=None, output_limit=8 * 1024 * 1024, failure_phase="process"):
        if "--clapclip-section-limit" in args:
            return self.run_section(args, directory, cancel, on_line, output_limit)
        started=time.monotonic()
        stage={"info":"info","download_source":"source","probe":"source_probe","output_probe":"output_probe"}.get(failure_phase,"encode")
        if args and args[0]==self.config.ffmpeg:
            stage="decode" if "null" in args else "copy" if "copy" in args else "encode"
        record_timing(stage,started,state="begin")
        # Do not leak service/API secrets, cloud credentials or proxy bypass vars.
        keep = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
        env = {key: value for key, value in os.environ.items() if key.upper() in keep}
        env.update({"HOME": str(directory), "USERPROFILE": str(directory), "TMPDIR": str(directory),
                    "TMP": str(directory), "TEMP": str(directory), "PYTHONUTF8": "1",
                    "CLAPCLIP_DOWNLOAD_POLICY_VERSION": str(DOWNLOAD_POLICY_VERSION),
                    "CLAPCLIP_PROXY_PORT": str(self.proxy.port), "CLAPCLIP_NODE": self.config.node,
                    "HTTP_PROXY": self.proxy.url, "HTTPS_PROXY": self.proxy.url, "ALL_PROXY": self.proxy.url, "NO_PROXY": ""})
        try:
            process = subprocess.Popen(args, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                                       start_new_session=os.name != "nt",
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except OSError:
            error = ServiceError("SERVICE_UNAVAILABLE", "The download engine is unavailable.", 503)
            error.phase = failure_phase
            error.diagnostic_code = "LOCAL_PROCESS_FAILED"
            raise error from None
        chunks, stderr_tail, total, overflow = [], bytearray(), [0], threading.Event()

        def reader(stream, save):
            buffered = b""
            while True:
                chunk = stream.read1(8192)
                if not chunk:
                    break
                total[0] += len(chunk)
                if total[0] > output_limit:
                    overflow.set()
                    break
                if save:
                    chunks.append(chunk)
                    if on_line:
                        buffered += chunk
                        while b"\n" in buffered:
                            line, buffered = buffered.split(b"\n", 1)
                            on_line(line.decode("utf-8", "replace"))
                else:
                    # Keep only a small private tail for classifying failures.
                    # Raw stderr can contain source URLs and is never logged.
                    stderr_tail.extend(chunk)
                    if len(stderr_tail) > 32 * 1024:
                        del stderr_tail[:-32 * 1024]
            stream.close()

        readers = [threading.Thread(target=reader, args=(process.stdout, True), daemon=True), threading.Thread(target=reader, args=(process.stderr, False), daemon=True)]
        for thread in readers:
            thread.start()
        def output_overflow():
            error = ServiceError("MEDIA_UNAVAILABLE", "The source returned too much data.", 422)
            error.diagnostic_code = "PROCESS_OUTPUT_LIMIT"
            return error

        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancel.is_set():
                    raise ServiceError("CANCELLED", "The download was cancelled.", 409)
                if time.monotonic() > deadline:
                    raise ServiceError("TIMEOUT", "This video took too long to process. Try a shorter video.", 422)
                if overflow.is_set():
                    raise output_overflow()
                time.sleep(0.1)
            for thread in readers:
                thread.join(timeout=2)
            if overflow.is_set():
                raise output_overflow()
            if process.returncode:
                error = ServiceError("MEDIA_UNAVAILABLE", "This video is unavailable, restricted, or not supported by the source right now.", 422)
                error.diagnostic_code = (
                    _extractor_failure_code(stderr_tail.decode("utf-8", "replace"))
                    if failure_phase in {"info", "download_source"}
                    else "LOCAL_PROCESS_FAILED"
                )
                error.phase = failure_phase
                raise error
            return b"".join(chunks).decode("utf-8", "replace")
        except ServiceError as error:
            error.phase = failure_phase
            error.diagnostic_code = getattr(error, "diagnostic_code", error.code)
            raise
        finally:
            stop_process(process)
            record_timing(stage,started)
            for thread in readers:
                thread.join(timeout=2)

    def inspect(self, url, directory, cancel):
        raw = self.run(self.base_args() + ["--skip-download", "--dump-single-json", "--", url], directory, cancel, self.config.info_timeout, failure_phase="info")
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            error = ServiceError("MEDIA_UNAVAILABLE", "The source did not return a supported video.", 422)
            error.phase = "info"
            error.diagnostic_code = "INVALID_SOURCE_JSON"
            raise error from None

    def run_section(self, args, directory, cancel, on_line, output_limit):
        from .section_pipe import SectionFailure, run as section_run
        native=list(args)
        values={}
        try:
            for flag in ("--clapclip-section-limit","--clapclip-section-deadline","--clapclip-section-components"):
                if native.count(flag)!=1:raise ValueError()
                index=native.index(flag);values[flag]=native[index+1];del native[index:index+2]
            window=int(values["--clapclip-section-limit"])
            components=int(values["--clapclip-section-components"])
            deadline=float(values["--clapclip-section-deadline"])
            if not 1<=window<=300 or components not in {1,2} or not math.isfinite(deadline):raise ValueError()
            def argument(flag):
                if native.count(flag)!=1:raise ValueError()
                return native[native.index(flag)+1]
            path=Path(argument("--clapclip-info-json"));target=Path(argument("--output"))
            if (path.is_symlink() or path.resolve().parent!=directory.resolve()
                    or not re.fullmatch(r"\.fresh-component-[0-9a-f]{32}\.json",path.name)
                    or target.resolve().parent!=directory.resolve() or target.name not in {"source-0.media","source-1.media"}):
                raise ValueError()
            info=read_component(path,argument("--clapclip-component"))
            source=info["formats"][0]
            duration=finite_number(info.get("duration"))
            if duration is None or duration<=0:raise ValueError()
        except (ValueError,TypeError,IndexError,KeyError,OverflowError):
            error=ServiceError("MEDIA_UNAVAILABLE","The selected source metadata could not be used.",422)
            error.phase,error.diagnostic_code="download_source","INVALID_FRESH_METADATA"
            raise error from None
        started=time.monotonic()
        record_timing("source",started,state="begin",protocol=source["protocol"])
        try:
            component=int(target.stem.split('-')[1])
            video=bool(source.get("vcodec") and source["vcodec"]!="none")
            audio=bool(source.get("acodec") and source["acodec"]!="none")
            reason=None
            if source["protocol"] not in PROTOCOLS or source["ext"] not in {"mp4","m4a"}:
                reason="unsupported_protocol_or_container"
            elif (not all(isinstance(source.get(key),str) and source[key] for key in ("vcodec","acodec"))
                  or not video and not audio):
                reason="unknown_stream_mapping"
            elif os.name=="nt" and Path(self.config.python).resolve()!=Path(sys.executable).resolve():
                reason="unsupported_interpreter_launch"
            elif duration<=window:
                reason="short_source"
            if reason:
                log.info("download section mode=full_native reason=%s protocol=%s component=%d format_preserved=true window_start=0 window_end=%d",reason,source["protocol"],component,window)
                return self.run(native,directory,cancel,self.copy_budget(cancel,deadline,"download_source"),on_line,output_limit,failure_phase="download_source")
            try:
                metrics=section_run(native,self.config.ffmpeg,self.config.node,target,window,video,
                                    "optional" if video and components==1 else audio,
                                    directory,cancel,deadline,self.proxy,stop_process)
            except SectionFailure as failure:
                if failure.fallback:
                    remaining=self.copy_budget(cancel,deadline,"download_source")
                    log.info("download section mode=full_native reason=%s protocol=%s component=%d format_preserved=true window_start=0 window_end=%d",failure.reason,source["protocol"],component,window)
                    return self.run(native,directory,cancel,remaining,on_line,output_limit,failure_phase="download_source")
                code=failure.reason if failure.reason in {"CANCELLED","TIMEOUT"} else "MEDIA_UNAVAILABLE"
                error=ServiceError(code,"The source section could not be processed.",409 if code=="CANCELLED" else 422)
                error.phase,error.diagnostic_code="download_source",failure.reason
                raise error from None
            metrics.update(component=component,format_preserved=True,source_duration=duration,
                           component_count=components,
                           elapsed_seconds=round(time.monotonic()-started,3))
            log.info("download section %s",json.dumps(metrics,separators=(",",":"),sort_keys=True))
            if on_line:on_line("progress:100%")
            return ""
        finally:
            try:output_bytes=target.stat().st_size
            except OSError:output_bytes=0
            record_timing("source",started,output_bytes=output_bytes,protocol=source["protocol"])

    def copy_mp4(self, files, option, target, directory, cancel, deadline, input_options):
        """Try a validated local remux, retaining sources for encoder fallback."""
        if option["audio"] or option["public"]["ext"] != "mp4":
            return False
        max_width = min(self.config.max_width, option["public"].get("width", 0))
        max_height = min(self.config.max_height, option["public"].get("height", 0))
        try:
            inputs = []
            for path in files:
                raw = self.run([self.config.ffprobe, "-v", "error", *input_options,
                                "-show_entries", PROBE_ENTRIES, "-of", "json", str(path)],
                               directory, cancel, min(15, self.copy_budget(cancel, deadline, "probe")), failure_phase="probe")
                details = json.loads(raw)
                if not probe_shape(details):
                    return False
                inputs.append(details)
            audio = len(files) == 2 or any(s.get("codec_type") == "audio" for s in inputs[0].get("streams", []))
            if len(files) == 2:
                admitted = (copy_compatible(inputs[0], max_width, max_height, video=True, audio=False)
                            and copy_compatible(inputs[1], max_width, max_height, video=False, audio=True))
            else:
                admitted = copy_compatible(inputs[0], max_width, max_height, video=True, audio=audio)
            if not admitted:
                return False
            command = [self.config.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            for path in files:
                command += input_options + ["-i", str(path)]
            command += ["-map", "0:v:0"]
            if audio:
                command += ["-map", "1:a:0" if len(files) == 2 else "0:a:0"]
            command += ["-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy",
                        "-movflags", "+faststart", "-t", str(self.config.max_duration - 0.1), str(target)]
            self.run(command, directory, cancel, self.copy_budget(cancel, deadline), failure_phase="transcode")
            raw = self.run([self.config.ffprobe, "-v", "error", *input_options,
                            "-show_entries", PROBE_ENTRIES, "-of", "json", str(target)],
                           directory, cancel, min(15, self.copy_budget(cancel, deadline, "output_probe")), failure_phase="output_probe")
            if not copy_compatible(json.loads(raw), max_width, max_height,
                                   video=True, audio=audio, max_duration=self.config.max_duration):
                target.unlink(missing_ok=True)
                return False
            # Decode every selected stream. A packet-copy success alone is not
            # evidence that the resulting container is playable.
            self.run([self.config.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
                      "-err_detect", "explode", *input_options, "-i", str(target), "-map", "0:v:0",
                      *( ["-map", "0:a:0"] if audio else [] ), "-threads", "2", "-f", "null", "-"],
                     directory, cancel, self.copy_budget(cancel, deadline, "output_probe"), failure_phase="output_probe")
            return True
        except ServiceError as error:
            if error.code in {"TIMEOUT", "CANCELLED"}:
                try:target.unlink(missing_ok=True)
                except OSError:pass  # Preserve cancellation; lifecycle owns final cleanup.
                raise
            target.unlink(missing_ok=True)
            return False
        except (ValueError, TypeError, OSError):
            target.unlink(missing_ok=True)
            return False

    def copy_budget(self, cancel, deadline, phase="transcode"):
        remaining = deadline - time.monotonic()
        code = "CANCELLED" if cancel.is_set() else "TIMEOUT" if remaining <= 0 else None
        if code:
            error = ServiceError(code, "The download was cancelled." if code == "CANCELLED" else "This video took too long to process.", 409 if code == "CANCELLED" else 422)
            error.phase = phase
            error.diagnostic_code = code
            raise error
        return remaining

    def download(self, job, media, option, directory, update):
        info = self.inspect(media["url"], directory, job["cancel"])
        if not isinstance(info, dict):
            raise ServiceError("MEDIA_UNAVAILABLE", "The source did not return supported media metadata.", 422)
        duration = finite_number(info.get("duration"))
        if duration is None or duration <= 0:
            raise ServiceError("DURATION_LIMIT", "The source duration could not be determined.", 422)
        if info.get("_type") in {"playlist", "multi_video"} or info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise ServiceError("MEDIA_UNAVAILABLE", "Choose one public recorded video.", 422)
        option = resolve_format_option(info, option, self.config.max_width, self.config.max_height)
        self.output_details = None
        self.proxy.allow_media()
        deadline = time.monotonic() + self.config.job_timeout
        def remaining(phase):
            # The new MP4 fallback never receives an extra minimum second.
            if not option["audio"] and option["public"]["ext"] == "mp4":
                return self.copy_budget(job["cancel"], deadline, phase)
            return max(1, deadline - time.monotonic())
        files = []
        component_video = option.get("component_video", [not option["audio"]] * len(option["components"]))
        for index, (component, is_video) in enumerate(zip(option["components"], component_video)):
            def progress(line):
                if line.startswith("progress:"):
                    try:
                        current = float(line.split(":", 1)[1].strip().strip("%"))
                        update("downloading", min(88, int((index + current / 100) / len(option["components"]) * 88)))
                    except ValueError:
                        pass

            selector = "/".join(f"{component}[protocol={protocol}]" for protocol in sorted(PROTOCOLS))
            target = directory / f"source-{index}.media"
            metadata_path = directory / (".fresh-component-" + uuid.uuid4().hex + ".json")
            try:
                try:
                    payload = encode_component(info, component)
                except (ValueError, TypeError):
                    error = ServiceError("MEDIA_UNAVAILABLE", "The selected source metadata could not be used.", 422)
                    error.phase, error.diagnostic_code = "download_source", "INVALID_FRESH_METADATA"
                    raise error from None
                descriptor = os.open(metadata_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(payload)
                section_args=(["--clapclip-section-limit",str(self.config.max_duration),
                               "--clapclip-section-deadline",str(deadline),
                               "--clapclip-section-components",str(len(option["components"]))] if duration>self.config.max_duration else [])
                self.run(self.base_args() + ["--no-simulate", "--no-part", "--no-continue", "--no-overwrites",
                         "--format", selector, "--output", str(target), "--newline", "--progress", "--progress-delta", "0.5",
                         "--progress-template", "download:progress:%(progress._percent_str)s",
                         "--clapclip-info-json", str(metadata_path), "--clapclip-component", component,*section_args],
                         directory, job["cancel"], remaining("download_source"), progress, failure_phase="download_source")
            finally:
                metadata_path.unlink(missing_ok=True)
            if not target.is_file() or target.stat().st_size == 0:
                raise ServiceError("MEDIA_UNAVAILABLE", "The source did not provide a downloadable file.", 422)
            files.append(target)
        update("processing", 90)
        # Protocol + demuxer allowlists prohibit HTTP, HLS, concat and file-playlist indirection.
        input_options = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm,mpegts,mp3,ogg,aac"]
        probe = self.run([self.config.ffprobe, "-v", "error", *input_options, "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(files[0])], directory, job["cancel"], min(15, remaining("probe")), failure_phase="probe")
        try:
            details = json.loads(probe)
            duration = float(details.get("format", {}).get("duration", 0))
        except (ValueError, TypeError):
            duration = 0
        if not math.isfinite(duration) or duration <= 0:
            raise ServiceError("DURATION_LIMIT", "The output duration is invalid.", 422)
        if option.get("audioOnlySource") and any(stream.get("codec_type") == "video" for stream in details.get("streams", [])):
            raise ServiceError("NO_FORMATS", "The selected audio source unexpectedly includes video.", 422)
        if option["audio"] and not any(stream.get("codec_type") == "audio" for stream in details.get("streams", [])):
            raise ServiceError("NO_FORMATS", "This video has no downloadable audio track.", 422)
        if not option["audio"] and not any(stream.get("codec_type") == "video" for stream in details.get("streams", [])):
            raise ServiceError("NO_FORMATS", "This source has no downloadable video track.", 422)
        target = directory / ("result." + option["public"]["ext"])
        command = [self.config.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        for path in files:
            command += input_options + ["-i", str(path)]
        command += ["-map_metadata", "-1", "-map_chapters", "-1", "-threads", "2"]
        if option["audio"]:
            command += ["-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", "192k"]
        else:
            command += ["-map", "0:v:0", "-map", "1:a:0" if len(files) == 2 else "0:a:0?"]
            # ffmpeg autorotates decoded frames. Scale their displayed shape,
            # then clear SAR/rotation so post-validation and players agree.
            scale = ("scale=w='max(2,trunc(iw*sar/2)*2)':h=ih,setsar=1,"
                     f"scale=w='min(iw,{self.config.max_width})':h='min(ih,{self.config.max_height})':"
                     "force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1")
            command += ["-vf", scale, "-pix_fmt", "yuv420p", "-metadata:s:v:0", "rotate=0"]
            if option["public"]["ext"] == "mp4":
                command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac"]
            else:
                command += ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "6",
                            "-crf", "30", "-b:v", "0", "-c:a", "libopus"]
        if option["public"]["ext"] == "mp4":
            command += ["-movflags", "+faststart"]
        # Reserve 0.1s for encoder/container rounding, then enforce the exact
        # output bound using ffprobe; never silently tolerate an overlong file.
        command += ["-ss", "0", "-t", str(self.config.max_duration - 0.1)]
        command += [str(target)]
        if not self.copy_mp4(files, option, target, directory, job["cancel"], deadline, input_options):
            self.run(command, directory, job["cancel"], remaining("transcode"), failure_phase="transcode")
        if not target.is_file() or target.stat().st_size <= 0:
            raise ServiceError("MEDIA_UNAVAILABLE", "The source did not produce a playable file.", 422)
        output_probe = self.run([self.config.ffprobe, "-v", "error", *input_options,
                                 "-show_entries", "format=duration:stream=codec_type,width,height,duration,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
                                 "-of", "json", str(target)], directory, job["cancel"],
                                min(15, remaining("output_probe")), failure_phase="output_probe")
        try:
            final = json.loads(output_probe)
            final_duration = float(final.get("format", {}).get("duration", 0))
        except (ValueError, TypeError):
            final = {}
            final_duration = 0
        if not math.isfinite(final_duration) or final_duration <= 0 or final_duration > self.config.max_duration:
            raise ServiceError("DURATION_LIMIT", "The output duration is invalid.", 422)
        if option["audio"]:
            valid_stream = any(s.get("codec_type") == "audio" for s in final.get("streams", []))
        else:
            valid_stream = any(s.get("codec_type") == "video" and
                               isinstance(s.get("width"), int) and isinstance(s.get("height"), int) and
                               0 < s["width"] <= self.config.max_width and
                               0 < s["height"] <= self.config.max_height for s in final.get("streams", []))
        if not valid_stream:
            raise ServiceError("MEDIA_UNAVAILABLE", "The output video dimensions are invalid.", 422)
        for stream in final.get("streams", []):
            try:
                stream_duration = float(stream.get("duration", "nan"))
            except (ValueError, TypeError):
                stream_duration = float("nan")
            if math.isfinite(stream_duration) and stream_duration > self.config.max_duration:
                raise ServiceError("DURATION_LIMIT", "The output exceeds the duration limit.", 422)
            if stream.get("codec_type") == "video":
                rotations = [stream.get("tags", {}).get("rotate", 0)] + [s.get("rotation", 0) for s in stream.get("side_data_list", [])]
                if any(float(value) % 360 for value in rotations) or stream.get("sample_aspect_ratio") not in {None, "1:1", "N/A"}:
                    raise ServiceError("MEDIA_UNAVAILABLE", "The output display shape is invalid.", 422)
        video = next((s for s in final.get("streams", []) if s.get("codec_type") == "video"), {})
        self.output_details = (video.get("width", 0), video.get("height", 0), final_duration)
        for path in files:
            path.unlink(missing_ok=True)
        return target
