"""Offline, synthetic metadata only. No external requests or source media."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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
    with patch("mediaworker.downloader.worker.time.time", return_value=NOW):
        options = format_options(info, width, height, distributed=True, platform=platform)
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

    def test_manifest_slots_never_hide_lower_direct_or_licensed_mp4(self):
        data = fixture()
        first, audio = data["formats"]
        small = dict(first, format_id="small", width=320, height=180)
        filler = [
            dict(first, ext=ext, format_id=f"{ext}{height}", width=width, height=height,
                 protocol="m3u8_native", url="https://fixture.invalid/playlist.m3u8")
            for width, height in ((1280, 720), (854, 480), (640, 360), (426, 240), (320, 180))
            for ext in ("mp4", "webm")
        ]
        for progressive in (True, False):
            source = dict(small, acodec="aac") if progressive else small
            for inputs in (filler + [source, audio], [audio, source] + filler[::-1]):
                data["formats"] = inputs
                result = menu(data)
                self.assertEqual(len(result), 9)
                self.assertEqual(result[0]["public"]["quality"], "180p")
                self.assertEqual(result[0]["components"], ["small"] if progressive else ["small", "a"])
                self.assertEqual("audioUrl" in result[0]["browserDirect"], not progressive)
                self.assertTrue(result[-1]["audioOnlySource"])
                self.assertFalse(any("browserDirect" in o for o in format_options(data).values()))
        self.assertFalse(pairs(dict(data, license=None)))

    def test_only_an_admitted_progressive_mp4_takes_an_mp4_slot(self):
        data = fixture()
        first, audio = data["formats"]
        webm = dict(first, format_id="web", ext="webm", acodec="opus", vcodec="vp9",
                    url="https://fixture.googlevideo.com/mux.webm?id=fixture")
        regular = dict(first, format_id="mux", acodec="aac",
                       url="https://fixture.googlevideo.com/mux.mp4?id=fixture")
        for url in ("https://fixture.invalid/mux.mp4", regular["url"] + "&referer=bad",
                    regular["url"] + f"&expire={NOW + 5}"):
            bad = dict(regular, url=url)
            for inputs in ([webm, bad, first, audio], [audio, first, bad, webm]):
                result = menu(dict(data, formats=inputs))
                self.assertEqual([row["components"] for row in result], [["v", "a"], ["web"], ["a"]])
                self.assertNotIn("splitLicense", result[1])
                self.assertNotIn("browserDirect", result[1]["public"])
        result = menu(dict(data, formats=[webm, first, audio, regular]))
        self.assertEqual([row["components"] for row in result], [["mux"], ["web"], ["a"]])

    def test_progressive_duplicates_prefer_longer_validity_independent_of_order(self):
        data = fixture()
        first, audio = data["formats"]
        normal = dict(first, format_id="longer", acodec="aac")
        brief = dict(normal, format_id="brief", url=f"https://fixture.googlevideo.com/brief.mp4?expire={NOW + 6}")
        for rows in ([brief, normal, audio], [normal, brief, audio]):
            options = menu(dict(data, formats=rows))
            self.assertEqual(options[0]["components"], ["longer"])
            self.assertNotIn("audioUrl", options[0]["browserDirect"])

    def test_pair_lifetime_then_audio_bitrate_then_stable_track_id(self):
        data = fixture()
        first, audio = data["formats"]
        def sound(name, seconds, bitrate):
            return dict(audio, format_id=name, abr=bitrate,
                        url=f"https://fixture.googlevideo.com/{name}.m4a?id=fixture&expire={NOW + seconds}")
        early = dict(first, format_id="shortvideo",
                     url=f"https://fixture.googlevideo.com/short.mp4?id=fixture&expire={NOW + 60}")
        near = sound("near", 1, 384)
        medium = sound("medium", 120, 256)
        late = sound("late", 240, 128)
        tie = sound("late2", 240, 128)
        for inputs in ([early, near, medium, late, tie, first], [first, tie, late, medium, near, early]):
            row, = pairs(dict(data, formats=inputs))
            self.assertEqual(row["components"], ["v", "late"])
            self.assertEqual(row["browserDirect"]["expiresAt"], "2023-11-14T22:17:20Z")
        # Video dominates both lifetimes, so the richer audio wins.
        for inputs in ([early, late, medium], [medium, late, early]):
            row, = pairs(dict(data, formats=inputs))
            self.assertEqual(row["components"], ["shortvideo", "medium"])
        for seconds in (1, 5, 6):
            audio = sound("edge", seconds, 96)
            self.assertEqual(bool(pairs(dict(data, formats=[first, audio]))), seconds > 5)

    def test_ranking_does_not_relax_identity_or_authentication_rules(self):
        data = fixture()
        first, audio = data["formats"]
        for query in ("ID=fixture", "id=fixture&id=fixture", "id=another", "id=fixture&api_key=fixture",
                      "id=fixture&x-goog-credential=fixture", "id=fixture&http_headers=fixture"):
            other = dict(audio, format_id="other", abr=320, url="https://fixture.googlevideo.com/other.m4a?" + query)
            self.assertFalse(pairs(dict(data, formats=[first, other])))
            chosen, = pairs(dict(data, formats=[other, first, audio]))
            self.assertEqual(chosen["components"], ["v", "a"])

    def test_actual_info_only_distributed_never_downloads_or_exposes_urls(self):
        for distributed in (False, True):
            with self.subTest(distributed=distributed), tempfile.TemporaryDirectory() as directory:
                params = {"operation": "info", "url": "https://www.youtube.com/watch?v=synthetic",
                          "limits": dict(DOWNLOAD_LIMITS)}
                ctx = JobContext("generated-info", "download", params, {}, Path(directory), distributed=distributed)
                with patch("mediaworker.engine.download_engine.EgressProxy"), \
                     patch("mediaworker.engine.download_engine.ProcessRunner") as runner, \
                     patch("mediaworker.downloader.worker.time.time", return_value=NOW):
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
