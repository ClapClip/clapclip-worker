"""Offline, synthetic metadata only. No external requests or source media."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mediaworker.downloader.browser_split import attach_split_candidates
from mediaworker.downloader.policy import DOWNLOAD_LIMITS
from mediaworker.downloader.worker import format_options
from mediaworker.engine.base import JobContext
from mediaworker.engine.download_engine import DownloadEngine


NOW = 1700000000
LICENSE = "Creative Commons Attribution license (reuse allowed)"


def fixture():
    return {
        "id": "synthetic", "title": "How a sundial works", "categories": ["Education"],
        "duration": 12.5, "availability": "public", "license": LICENSE, "age_limit": 0,
        "extractor": "youtube", "extractor_key": "Youtube", "live_status": "not_live",
        "formats": [
            {"format_id": "v", "protocol": "https", "ext": "mp4", "vcodec": "avc1.4D401F",
             "acodec": "none", "width": 1280, "height": 720,
             "url": "https://fixture.googlevideo.com/visual.mp4?id=fixture&expire=1700000900"},
            {"format_id": "a", "protocol": "https", "ext": "m4a", "vcodec": "none",
             "acodec": "mp4a.40.2", "abr": 128,
             "url": "https://fixture.googlevideo.com/narration.m4a?id=fixture&expire=1700000120"},
        ],
    }


def menu(info, platform="YouTube", width=1280, height=720):
    options = format_options(info, width, height, distributed=True)
    attach_split_candidates(info, options, platform, width, height, now=NOW)
    return list(options.values())


def pairs(info, **kwargs):
    return [item for item in menu(info, **kwargs) if "splitLicense" in item]


class BrowserSplitTests(unittest.TestCase):
    def test_only_anonymous_pair_and_shorter_expiry_on_private_option(self):
        data = fixture()
        baseline = copy.deepcopy(data)
        with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")):
            selected, audio = menu(data)
        self.assertEqual(data, baseline)
        self.assertEqual(selected["components"], ["v", "a"])
        self.assertEqual(selected["component_video"], [True, False])
        self.assertIs(selected["audio"], False)
        self.assertEqual(selected["splitLicense"], "cc-by")
        self.assertEqual(selected["browserDirect"], {
            "url": data["formats"][0]["url"], "audioUrl": data["formats"][1]["url"],
            "ext": "mp4", "expiresAt": "2023-11-14T22:15:20Z",
        })
        self.assertNotIn("googlevideo.com", json.dumps(selected["public"]))
        self.assertNotIn("splitLicense", selected["public"])
        self.assertIs(audio["audioOnlySource"], True)
        self.assertNotIn("browserDirect", audio)
        self.assertNotIn("splitLicense", audio)

    def test_exact_license_from_metadata_not_free_text(self):
        for license_name in (LICENSE, "CC BY", "CC-BY 4.0", "https://creativecommons.org/licenses/by/4.0/"):
            self.assertEqual(len(pairs(dict(fixture(), license=license_name))), 1)
        for v in (None, False, [], "Standard YouTube License", "Creative Commons", "CC BY-SA", "CC BY-NC 4.0",
                  "CC BY-ND 4.0", "CC BY 4.0 except third-party media", "not CC BY",
                  "https://creativecommons.org/licenses/by-nc/4.0/", "public domain"):
            with self.subTest(v=v):
                self.assertFalse(pairs(dict(fixture(), license=v, description=LICENSE)))

    def test_public_non_music_eligibility_and_origin(self):
        self.assertFalse(pairs(fixture(), platform="Reddit"))
        for change in ({"extractor_key": "Other"}, {"extractor": "generic"}, {"availability": "unlisted"},
                       {"availability": None}, {"availability": "private"}, {"age_limit": 18},
                       {"was_live": True}, {"is_live": True}, {"live_status": "was_live"},
                       {"is_private": True}, {"has_drm": True}, {"needs_auth": True}, {"entries": []},
                       {"license": None}, {"categories": None}, {"categories": []},
                       {"categories": ["Education", "Music"]}, {"categories": ["Unknown"]},
                       {"tags": ["MUSIC"]}, {"track": "fixture"}, {"artists": ["fixture"]},
                       {"title": "Fixture official audio"}, {"album": "fixture"},
                       {"channel": "Fixture - Topic"}, {"description": "Music credit"},
                       {"musicVideoType": "present"}, {"http_headers": {"Authorization": "fixture"}},
                       {"cookies": "fixture"}, {"username": "fixture"}):
            with self.subTest(change=change):
                self.assertFalse(pairs(dict(fixture(), **change)))

    def test_rejects_each_unsafe_component_and_ambiguous_source(self):
        for index in (0, 1):
            for change in ({"protocol": "http"}, {"protocol": "http_dash_segments"},
                           {"manifest_url": "fixture"}, {"fragments": []}, {"fragment_base_url": "fixture"},
                           {"has_drm": True}, {"has_drm": "maybe"}, {"hls_aes": {}},
                           {"http_headers": {"Referer": "fixture"}}, {"http_headers": {"Cookie": "fixture"}},
                           {"http_headers": {"Origin": "fixture"}}, {"http_headers": {"X-Private": "fixture"}},
                           {"cookies": "fixture"}, {"auth": "fixture"}, {"availability": "private"},
                           {"format_id": "invalid id"}, {"video_id": "another"}):
                data = fixture()
                data["formats"][index].update(change)
                with self.subTest(index=index, change=change):
                    self.assertFalse(pairs(data))
            for url in ("https://private.invalid/f", "https://googlevideo.com/f?id=fixture",
                        "https://googlevideo.com.external.invalid/f",
                        "https://user@fixture.googlevideo.com/f", "http://fixture.googlevideo.com/f",
                        "https://fixture.googlevideo.com/f?id=other", "https://fixture.googlevideo.com/f?id=fixture&sq=4",
                        "https://fixture.googlevideo.com/f?id=fixture&token=secret", "https://fixture.googlevideo.com/f?id=fixture&expire=1700000000",
                        "https://fixture.googlevideo.com/f.m3u8?id=fixture", "https://fixture.googlevideo.com/manifest/f?id=fixture"):
                data = fixture()
                data["formats"][index]["url"] = url
                with self.subTest(index=index, url=url):
                    self.assertFalse(pairs(data))
            data = fixture()
            data["formats"].append(copy.deepcopy(data["formats"][index]))
            self.assertFalse(pairs(data))

    def test_pair_requires_known_compatible_distinct_tracks_within_output_bounds(self):
        for index, change in ((0, {"width": 1282}), (0, {"height": 722}), (0, {"width": 1279}),
                              (0, {"acodec": None}), (0, {"vcodec": "vp9"}), (0, {"vcodec": "av01"}),
                              (1, {"acodec": "opus"}), (1, {"vcodec": "h264"}),
                              (1, {"format_id": "v"}), (1, {"acodec": "unknown"})):
            data = fixture()
            data["formats"][index].update(change)
            with self.subTest(change=change):
                self.assertFalse(pairs(data))
        data = fixture()
        data["formats"][1]["url"] = data["formats"][0]["url"]
        self.assertFalse(pairs(data))
        self.assertFalse(pairs(fixture(), width=640, height=360))

    def test_prefer_single_sources_without_changing_other_resolutions(self):
        data = fixture()
        video = data["formats"][0]
        data["formats"].append(dict(video, format_id="smaller", width=640, height=360,
                                    url="https://fixture.googlevideo.com/other.mp4?id=fixture"))
        data["formats"].append(dict(video, format_id="single", acodec="aac",
                                    url="https://fixture.googlevideo.com/mux.mp4?id=fixture"))
        main, smaller, audio = menu(data)
        self.assertEqual(main["components"], ["single"])
        self.assertNotIn("splitLicense", main)
        self.assertNotIn("audioUrl", main["browserDirect"])
        self.assertEqual(smaller["components"], ["smaller", "a"])
        self.assertEqual(smaller["public"]["height"], 360)
        self.assertEqual(audio["components"], ["a"])
        self.assertNotIn("splitLicense", audio)

    def test_actual_info_only_distributed_never_downloads_or_exposes_urls(self):
        for distributed in (False, True):
            with self.subTest(distributed=distributed), tempfile.TemporaryDirectory() as directory:
                params = {"operation": "info", "url": "https://www.youtube.com/watch?v=synthetic",
                          "limits": dict(DOWNLOAD_LIMITS)}
                ctx = JobContext("generated-info", "download", params, {}, Path(directory), distributed=distributed)
                with patch("mediaworker.engine.download_engine.EgressProxy"), \
                     patch("mediaworker.engine.download_engine.ProcessRunner") as runner, \
                     patch("mediaworker.downloader.browser_split.time.time", return_value=NOW):
                    engine = DownloadEngine(None)
                    runner.return_value.inspect.return_value = fixture()
                    result = json.loads(engine.run(ctx).output_path.read_text(encoding="utf-8"))
                    self.assertNotIn("googlevideo", json.dumps(result["formats"]))
                    self.assertNotIn("splitLicense", json.dumps(result["formats"]))
                    option = result["options"][result["formats"][0]["id"]]
                    self.assertEqual("splitLicense" in option, distributed)
                    self.assertEqual("browserDirect" in option, distributed)
                    if distributed:
                        ctx.params.update(operation="download", option=option)
                        with self.assertRaisesRegex(RuntimeError, "^NO_FORMATS$"):
                            engine.run(ctx)
                        del option["splitLicense"]
                        with self.assertRaisesRegex(RuntimeError, "^NO_FORMATS$"):
                            engine.run(ctx)
                    runner.return_value.inspect.assert_called_once()
                    runner.return_value.download.assert_not_called()
