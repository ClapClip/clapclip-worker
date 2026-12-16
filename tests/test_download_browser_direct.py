import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mediaworker.downloader.browser_direct import attach_candidates as annotate, private_sources
from mediaworker.downloader.safety import ServiceError
from mediaworker.downloader.worker import Config, ProcessRunner
from mediaworker.downloader.policy import DOWNLOAD_LIMITS
from mediaworker.downloader.worker import format_options, resolve_format_option
from mediaworker.engine.base import JobContext
from mediaworker.engine.download_engine import DownloadEngine

NOW = 1700000000


def attach_candidates(info, options, *, now):
    annotate(options, *private_sources(info, now=now))


def candidate(info, option, *, now):
    row = copy.deepcopy(option)
    attach_candidates(info, {"selected": row}, now=now)
    return row.get("browserDirect")


def metadata(ext="mp4"):
    return {"_type": "video", "id": "generated", "title": "Generated fixture", "duration": 597,
            "formats": [{"format_id": "muxed", "ext": ext, "protocol": "https",
                         "url": "https://media.example.invalid/file." + ext,
                         "width": 3840, "height": 2160,
                         "vcodec": "avc1.640028" if ext == "mp4" else "vp9",
                         "acodec": "mp4a.40.2" if ext == "mp4" else "opus"}]}


def selected(info):
    return next(value for value in format_options(info).values() if not value["audio"])


class BrowserDirectTests(unittest.TestCase):
    def test_private_three_fields_long_large_source_and_default_headers_no_network(self):
        for ext in ("mp4", "webm"):
            with self.subTest(ext=ext):
                info = metadata(ext)
                info["http_headers"] = {"User-Agent": "generated standard browser hint", "Accept": "*/*",
                                        "Accept-Language": "en", "Sec-Fetch-Mode": "navigate"}
                options = format_options(info)
                before = copy.deepcopy([row["public"] for row in options.values()])
                with patch("socket.getaddrinfo", side_effect=AssertionError("no DNS in projection")) as dns:
                    attach_candidates(info, options, now=NOW)
                dns.assert_not_called()
                option = next(row for row in options.values() if not row["audio"])
                self.assertEqual(option["public"]["width"], 1280)
                self.assertEqual(option["public"]["height"], 720)
                self.assertEqual(option["browserDirect"], {"url": info["formats"][0]["url"],
                                                          "expiresAt": "2023-11-14T22:18:20Z", "ext": ext})
                self.assertEqual(before, [row["public"] for row in options.values()])
                self.assertTrue(all("browserDirect" not in row["public"] for row in options.values()))
                self.assertTrue(all("browserDirect" not in row for row in options.values() if row["audio"]))
                self.assertNotIn("headers", option["browserDirect"])

    def test_expiry_is_local_ttl_only_and_source_hint_can_only_shorten(self):
        info = metadata()
        option = selected(info)
        for query, expected in (("", NOW + 300), ("?expire=" + str(NOW + 600), NOW + 300),
                                ("?Expires=" + str(NOW + 20), NOW + 20),
                                ("?expires=" + str(NOW + 45) + "&expire=" + str(NOW + 25), NOW + 25)):
            with self.subTest(query=query):
                info["formats"][0]["url"] = "https://media.example.invalid/file.mp4" + query
                value = candidate(info, option, now=NOW)
                stamp = datetime.fromisoformat(value["expiresAt"].replace("Z", "+00:00"))
                self.assertEqual(int(stamp.timestamp()), expected)
                self.assertEqual(stamp.tzinfo, timezone.utc)
        for value in ("", "expired", str(NOW), str(NOW - 1), "9999999999999999"):
            info["formats"][0]["url"] = "https://media.example.invalid/file.mp4?expire=" + value
            self.assertIsNone(candidate(info, option, now=NOW))

    def test_credentials_custom_or_malformed_headers_preserve_worker_option(self):
        for location in ("top", "format"):
            for headers in ({"Cookie": "fixture"}, {"Authorization": "fixture"}, {"Proxy-Authorization": "fixture"},
                            {"Referer": "https://example.invalid/"}, {"Origin": "https://example.invalid"},
                            {"X-Required": "fixture"}, {"Range": "bytes=0-1"}, {"Sec-Fetch-Mode": "cors"},
                            {"User-Agent": "bad\r\nheader"}, {"Accept": []}, [], "", 0):
                with self.subTest(location=location, header_type=type(headers).__name__):
                    info = metadata()
                    destination = info if location == "top" else info["formats"][0]
                    destination["http_headers"] = headers
                    options = format_options(info)
                    expected = copy.deepcopy(options)
                    attach_candidates(info, options, now=NOW)
                    self.assertEqual(options, expected)
            for name in ("cookies", "cookiefile", "cookiesfrombrowser", "cookies_from_browser"):
                info = metadata()
                (info if location == "top" else info["formats"][0])[name] = "generated credential marker"
                self.assertIsNone(candidate(info, selected(info), now=NOW))

    def test_https_lexical_admission_rejects_ip_credentials_ports_controls_and_manifests(self):
        urls = ["http://media.example.invalid/v.mp4", "file:///generated.mp4", "https://127.0.0.1/v.mp4",
                "https://8.8.8.8/v.mp4", "https://[::1]/v.mp4", "https://127.0.0.01/v.mp4",
                "https://0x7f.0.0.1/v.mp4", "https://u:p@media.example.invalid/v.mp4", "https://@media.example.invalid/v.mp4",
                "https://media.example.invalid:80/v.mp4", "https://media.example.invalid:444/v.mp4",
                "https://media.example.invalid/v.mp4#fragment", "https://media.example.invalid/v.mp4\n",
                "https://media.example.invalid\\other/v.mp4", "https://media.example.invalid/v.m3u8",
                "https://media.example.invalid/v.mpd", "https://media.example.invalid/" + "x" * 8192]
        info = metadata()
        option = selected(info)
        for url in urls:
            with self.subTest(case=urls.index(url)):
                info["formats"][0]["url"] = url
                self.assertIsNone(candidate(info, option, now=NOW))
        info["formats"][0]["url"] = "https://media.example.invalid:443/v.mp4?sig=generated"
        self.assertIsNotNone(candidate(info, option, now=NOW))
        for key in ("X-Amz-SignedHeaders", "X-Goog-SignedHeaders"):
            for value in ("host%3Buser-agent", "host%3Bauthorization", "host%3Bx-required", ""):
                info["formats"][0]["url"] = "https://media.example.invalid/v.mp4?" + key + "=" + value
                self.assertIsNone(candidate(info, option, now=NOW))
            info["formats"][0]["url"] = "https://media.example.invalid/v.mp4?" + key + "=host"
            self.assertIsNotNone(candidate(info, option, now=NOW))

    def test_non_progressive_split_silent_unknown_codec_and_drm_do_not_get_hint(self):
        for field, value in (("protocol", "m3u8_native"), ("protocol", "http_dash_segments"),
                             ("protocol", "file"), ("fragments", []), ("fragment_base_url", "https://example.invalid/"),
                             ("manifest_url", "https://example.invalid/v.m3u8"), ("has_drm", True),
                             ("acodec", "none"), ("vcodec", None), ("vcodec", "unknown"), ("acodec", "unknown")):
            with self.subTest(field=field, value_type=type(value).__name__):
                info = metadata()
                option = selected(info)
                info["formats"][0][field] = value
                self.assertIsNone(candidate(info, option, now=NOW))
        info = metadata()
        option = selected(info)
        option["components"].append("audio")
        option["component_video"].append(False)
        self.assertIsNone(candidate(info, option, now=NOW))
        audio = next(row for row in format_options(metadata()).values() if row["audio"])
        self.assertIsNone(candidate(metadata(), audio, now=NOW))

    def test_final_video_and_selected_identity_are_required_unknown_shape_is_omitted(self):
        for field, value in (("_type", "playlist"), ("_type", "url"), ("_type", "url_transparent"),
                             ("entries", []), ("is_live", True), ("live_status", "is_upcoming"),
                             ("has_drm", []), ("is_live", 0), ("live_status", {}),
                             ("duration", float("nan")), ("duration", True), ("duration", 1 << 10000)):
            info = metadata()
            option = selected(info)
            info[field] = value
            self.assertIsNone(candidate(info, option, now=NOW))
        for value in (None, [], "bad"):
            self.assertIsNone(candidate(value, {}, now=NOW))
        info = metadata()
        option = selected(info)
        info["formats"].append(copy.deepcopy(info["formats"][0]))
        self.assertIsNone(candidate(info, option, now=NOW))
        for changed in ({"components": ["changed"]}, {"components": []}, {"component_video": [1]},
                        {"public": None}, {"public": {"ext": []}}):
            option = selected(metadata())
            option.update(changed)
            self.assertIsNone(candidate(metadata(), option, now=NOW))

    def test_no_login_media_private_or_ambiguous_locations(self):
        info = metadata()
        option = selected(info)
        for key in ("sessionid", "access_token", "auth_token", "Cookie", "authorization", "password"):
            info["formats"][0]["url"] = f"https://media.example.invalid/file.mp4?{key}=fixture"
            self.assertIsNone(candidate(info, option, now=NOW))
        for url in ("https://media.localhost/v.mp4", "https://my.local/v.mp4",
                    "https://media.example.invalid/path%2em3u8", "https://media.example.invalid:/file.mp4"):
            info["formats"][0]["url"] = url
            self.assertIsNone(candidate(info, option, now=NOW))
        for key, value in (("availability", "subscriber_only"), ("availability", "needs_auth"),
                           ("hls_aes", {"key": "fixture"}), ("is_private", True), ("has_drm", "unknown")):
            for position in ("top", "format"):
                info = metadata()
                (info if position == "top" else info["formats"][0])[key] = value
                self.assertIsNone(candidate(info, option, now=NOW))

    def test_duplicate_quality_prefers_usable_progressive_only_on_distributed_path(self):
        info = metadata()
        first = dict(info["formats"][0], format_id="silent", width=1280, height=720, acodec="none")
        info["formats"].insert(0, first)
        info["formats"].append(dict(first, format_id="not_anonymous", acodec="aac",
                                    http_headers={"Authorization": "fixture"}))
        ordinary = selected(info)
        self.assertEqual(ordinary["components"], ["silent"])
        self.assertNotIn("browserDirect", ordinary)
        options = format_options(info, distributed=True)
        videos = [row for row in options.values() if not row["audio"]]
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["components"], ["muxed"])
        self.assertEqual(videos[0]["browserDirect"]["url"], info["formats"][1]["url"])
        self.assertNotIn("browserDirect", videos[0]["public"])
        self.assertTrue(all("audioOnlySource" not in row for row in options.values()))

    def test_pure_audio_outranks_unknown_and_mixed_but_only_in_distributed_metadata(self):
        info = metadata()
        info["formats"].extend([
            {"format_id": "unknown", "ext": "m4a", "protocol": "https",
             "acodec": "aac", "abr": 300, "url": "https://media.example.invalid/unknown.m4a"},
            {"format_id": "clean", "ext": "m4a", "protocol": "https", "abr": 96,
             "acodec": "aac", "vcodec": "none", "url": "https://media.example.invalid/clean.m4a"},
        ])
        local = next(row for row in format_options(info).values() if row["audio"])
        self.assertNotIn("audioOnlySource", local)
        self.assertEqual(local["components"], ["unknown"])
        audio = next(row for row in format_options(info, distributed=True).values() if row["audio"])
        self.assertEqual(audio["components"], ["clean"])
        self.assertIs(audio["audioOnlySource"], True)
        self.assertNotIn("audioOnlySource", audio["public"])
        self.assertNotIn("browserDirect", audio)
        self.assertIs(resolve_format_option(info, audio)["audioOnlySource"], True)
        for change in ({"vcodec": None}, {"vcodec": "h264"}, {"acodec": "unknown"},
                       {"width": 1280}, {"video_ext": "mp4"}, {"has_drm": True}):
            with self.subTest(change=change):
                updated = copy.deepcopy(info)
                updated["formats"][-1].update(change)
                self.assertFalse(any("audioOnlySource" in row for row in format_options(updated, distributed=True).values()))
                with self.assertRaises(ServiceError):
                    resolve_format_option(updated, audio)
        info["formats"].append(dict(info["formats"][-1]))
        with self.assertRaises(ServiceError):
            resolve_format_option(info, audio)

    def test_on_refresh_combined_or_ambiguous_audio_cannot_start_network_transfer(self):
        info = metadata()
        prior = next(o for o in format_options(info).values() if o["audio"])
        self.assertEqual(resolve_format_option(info, prior)["components"], ["muxed"])
        with tempfile.TemporaryDirectory() as directory, patch("mediaworker.engine.download_engine.EgressProxy") as proxy:
            runner = ProcessRunner(Config(), proxy)
            with patch.object(runner, "inspect", return_value=info), patch.object(runner, "run") as execute:
                for flag in (True, False, None, "true", 1):
                    with self.subTest(flag=flag), self.assertRaises(ServiceError) as error:
                        runner.download({"cancel": None}, {"url": "fixture"},
                                        dict(prior, audioOnlySource=flag), Path(directory), None)
                    self.assertEqual(error.exception.code, "NO_FORMATS")
                proxy.allow_media.assert_not_called()
                execute.assert_not_called()

    def test_local_context_cannot_be_promoted_by_user_parameters(self):
        with tempfile.TemporaryDirectory() as directory:
            context = JobContext("local-info", "download",
                                 {"operation": "info", "url": "https://www.youtube.com/watch?v=generated",
                                  "distributed": True, "limits": dict(DOWNLOAD_LIMITS)}, {}, Path(directory))
            with patch("mediaworker.engine.download_engine.EgressProxy"), \
                 patch("mediaworker.engine.download_engine.ProcessRunner") as runner:
                runner.return_value.inspect.return_value = metadata()
                result = DownloadEngine(None).run(context)
            self.assertNotIn("browserDirect", result.output_path.read_text(encoding="utf-8"))
            self.assertNotIn("media.example.invalid", result.output_path.read_text(encoding="utf-8"))

    def test_media_resolve_discards_hint_and_keeps_fresh_format_binding(self):
        info = metadata()
        option = selected(info)
        option["browserDirect"] = {"url": "https://127.0.0.1/ignored", "expiresAt": "bad", "ext": "mp4"}
        resolved = resolve_format_option(info, option)
        self.assertEqual(resolved["components"], ["muxed"])
        self.assertNotIn("browserDirect", resolved)
        options = {"generated": option}
        info["formats"][0]["http_headers"] = {"Cookie": "fixture"}
        attach_candidates(info, options, now=NOW)
        self.assertNotIn("browserDirect", option)

    def test_actual_info_engine_only_private_option_gets_hint_without_proxy_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            context = JobContext("generated-info", "download",
                                 {"operation": "info", "url": "https://www.youtube.com/watch?v=generated",
                                  "limits": dict(DOWNLOAD_LIMITS)}, {}, Path(directory), distributed=True)
            with patch("mediaworker.engine.download_engine.EgressProxy") as proxy, \
                 patch("mediaworker.engine.download_engine.ProcessRunner") as runner, \
                 patch("mediaworker.downloader.browser_direct.time.time", return_value=NOW), \
                 self.assertLogs("mediaworker.engine.download_engine", level="INFO") as logs:
                source = metadata()
                source["formats"][0]["url"] = "https://fixture.googlevideo.com/clip.mp4"
                runner.return_value.inspect.return_value = source
                engine = DownloadEngine(None)
                result = engine.run(context)
            data = json.loads(result.output_path.read_text())
            option = next(row for row in data["options"].values() if not row["audio"])
            self.assertEqual(set(option["browserDirect"]), {"url", "expiresAt", "ext"})
            self.assertEqual(data["duration"], 597)
            self.assertTrue(all("browserDirect" not in row for row in data["formats"]))
            self.assertNotIn("googlevideo.com", "\n".join(logs.output))
            runner.return_value.inspect.assert_called_once()
            runner.return_value.download.assert_not_called()
            proxy.return_value.close.assert_called_once()
            self.assertEqual(result.content_type, "application/json")
            self.assertEqual(engine.result_byte_limit(context.params, 1), 512 * 1024)

    def test_unencodable_optional_url_does_not_break_actual_info_json(self):
        info = metadata()
        info["formats"][0]["url"] = "https://media.example.invalid/" + chr(0xD800) + ".mp4"
        option = selected(info)
        self.assertIsNone(candidate(info, option, now=NOW))
        with tempfile.TemporaryDirectory() as directory:
            context = JobContext("generated-info", "download",
                                 {"operation": "info", "url": "https://www.youtube.com/watch?v=generated",
                                  "limits": dict(DOWNLOAD_LIMITS)}, {}, Path(directory), distributed=True)
            with patch("mediaworker.engine.download_engine.EgressProxy") as proxy, \
                 patch("mediaworker.engine.download_engine.ProcessRunner") as runner, \
                 patch("mediaworker.downloader.browser_direct.time.time", return_value=NOW):
                runner.return_value.inspect.return_value = info
                result = DownloadEngine(None).run(context)
            data = json.loads(result.output_path.read_text(encoding="utf-8"))
            self.assertEqual(data["duration"], 597)
            self.assertTrue(data["formats"])
            self.assertTrue(all("browserDirect" not in row for row in data["options"].values()))
            self.assertEqual(next(row for row in data["options"].values() if not row["audio"])["components"], ["muxed"])
            proxy.return_value.close.assert_called_once()

    def test_signed_required_headers_preserve_actual_info_and_worker_option(self):
        for key in ("X-Amz-SignedHeaders", "X-Goog-SignedHeaders"):
            for header in ("user-agent", "range", "authorization"):
                with self.subTest(key=key, header=header), tempfile.TemporaryDirectory() as directory:
                    info = metadata()
                    info["formats"][0]["url"] += "?" + key + "=host%3B" + header
                    self.assertIsNone(candidate(info, selected(info), now=NOW))
                    context = JobContext("generated-info", "download",
                                         {"operation": "info", "url": "https://www.youtube.com/watch?v=generated",
                                          "limits": dict(DOWNLOAD_LIMITS)}, {}, Path(directory), distributed=True)
                    with patch("mediaworker.engine.download_engine.EgressProxy") as proxy, \
                         patch("mediaworker.engine.download_engine.ProcessRunner") as runner, \
                         patch("mediaworker.downloader.browser_direct.time.time", return_value=NOW):
                        runner.return_value.inspect.return_value = info
                        result = DownloadEngine(None).run(context)
                    data = json.loads(result.output_path.read_text(encoding="utf-8"))
                    private = next(row for row in data["options"].values() if not row["audio"])
                    self.assertEqual(private["components"], ["muxed"])
                    self.assertNotIn("browserDirect", private)
                    self.assertTrue(data["formats"])
                    self.assertEqual(data["duration"], 597)
                    self.assertNotIn("X-Amz-SignedHeaders", result.output_path.read_text(encoding="utf-8"))
                    self.assertNotIn("X-Goog-SignedHeaders", result.output_path.read_text(encoding="utf-8"))
                    proxy.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
