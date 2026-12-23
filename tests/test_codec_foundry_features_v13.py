# -*- coding: utf-8 -*-
"""Feature tests: FFmpeg provisioning, update fallback, live scheduler reorder."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
TEST_APP_DATA = Path(tempfile.mkdtemp(prefix="codec_foundry_feature_test_"))
os.environ["CODECFOUNDRY_DATA_DIR"] = str(TEST_APP_DATA)
MODULE_PATH = ROOT / "CodecFoundry.pyw"
SPEC = importlib.util.spec_from_file_location("codec_foundry_v1_features", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
cf = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cf
SPEC.loader.exec_module(cf)


def make_task(output_name: str, codec: str = "hevc") -> cf.VideoTask:
    return cf.VideoTask(
        source=Path(f"D:/src/{output_name}"),
        output=Path(f"D:/out/{output_name}"),
        info=cf.VideoInfo(codec, 1920, 1080, 30.0, duration=1.0, frame_count=30),
    )


class StartupUsageTests(unittest.TestCase):
    def test_cpvc_fingerprint_vector(self):
        components = cf.normalize_components(
            smbios_uuid=["{00112233-4455-6677-8899-aabbccddeeff}"],
            baseboard_serial=[" board\tserial ", "BOARD SERIAL", "To be filled by O.E.M."],
            cpu_id=["ff-ff", " CPU|01% "],
            machine_guid=["00000000-0000-0000-0000-000000000000", "guid-01"],
        )
        canonical = (b"YCTS_MACHINE_V1\nSMBIOS_UUID=00112233-4455-6677-8899-AABBCCDDEEFF\n"
                     b"BASEBOARD_SERIAL=BOARD SERIAL\nCPU_ID=CPU%7C01%25\nMACHINE_GUID=GUID-01\n")
        self.assertEqual(cf.machine_id_from_components(components), cf.hashlib.sha256(canonical).hexdigest())

    def test_usage_over_http(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received = []
        statuses = iter([429, 503, 204, 204, 204, 422])

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.headers["Content-Type"],
                                 self.rfile.read(int(self.headers["Content-Length"]))))
                status = next(statuses)
                self.send_response(status)
                if status == 429:
                    self.send_header("Retry-After", "17")
                self.end_headers()

            def log_message(self, *_):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = cf.threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            endpoint = f"http://127.0.0.1:{server.server_port}/api/v1/usage"
            try:
                with (mock.patch.object(cf, "USAGE_ENDPOINT", endpoint),
                      mock.patch.object(cf.time, "sleep") as sleep,
                      mock.patch.object(cf, "get_machine_id",
                                        side_effect=["a"*64, "a"*64, "b"*64, "b"*64, "invalid"])):
                    for _ in range(5):
                        cf._report_usage(cf.time.monotonic() + 600)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(len(received), 6)
        self.assertEqual(received[:3], [received[0]] * 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(sleep.call_args_list[0], mock.call(17))
        events = []
        for path, content_type, body in received:
            self.assertEqual((path, content_type), ("/api/v1/usage", "application/json"))
            self.assertLessEqual(len(body), 2048)
            event = json.loads(body)
            self.assertEqual(set(event), {"software_id", "software_name", "event_id", "machine_id"})
            self.assertEqual((event["software_id"], event["software_name"]), ("codecfoundry", "CodecFoundry"))
            self.assertEqual(cf.uuid.UUID(event["event_id"]).version, 4)
            events.append(event)
        self.assertEqual([e["machine_id"] for e in events], ["a"*64]*4 + ["b"*64]*2)
        self.assertEqual(len({e["event_id"] for e in events}), 4)

    def test_gui_reports_after_ready_only(self):
        from contextlib import ExitStack

        for forwarded, ready, expected in [(True, True, 0), (False, False, 0), (False, True, 1)]:
            with self.subTest(forwarded=forwarded, ready=ready), ExitStack() as stack:
                def replace(name, **kwargs):
                    return stack.enter_context(mock.patch.object(cf, name, **kwargs))
                for name in ("QApplication", "QPalette", "QColor", "detach_windows_console_for_gui",
                             "load_application_icon", "CodecFoundryWindow"):
                    replace(name)
                replace("single_instance_preferred", return_value=True)
                replace("acquire_single_instance", return_value=(mock.Mock(), forwarded))
                replace("run_ffmpeg_startup_phase", return_value=ready)
                report = replace("report_startup")
                timer = replace("QTimer")
                timer.singleShot.side_effect = lambda _, callback: callback()
                cf.gui_main([])
                self.assertEqual(report.call_count, expected)

    def test_unreachable_service_stops_after_three_retries(self):
        with (mock.patch.object(cf, "get_machine_id", return_value="a"*64),
              mock.patch.object(cf, "urlopen", side_effect=TimeoutError) as send,
              mock.patch.object(cf.time, "sleep") as sleep):
            cf._report_usage(cf.time.monotonic() + 600)
        self.assertEqual(send.call_count, 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertTrue(all(call.kwargs["timeout"] == 5 for call in send.call_args_list))


def make_settings(codec: str = "hevc") -> cf.EncodeSettings:
    return cf.EncodeSettings(
        codec=codec,
        maxrate=None,
        bufsize=None,
        fps_text=None,
        fps_value=None,
        resolution=None,
        cq=23.0,
        preset="p7",
        lookahead=20,
        multipass="fullres",
        overwrite=False,
        copy_subtitles=True,
    )


def _close_window(window) -> None:
    """Close a test window deterministically (filter removed, object deleted)."""
    app = cf.QApplication.instance()
    if app is not None:
        try:
            app.removeEventFilter(window)
        except RuntimeError:
            pass
    window.app_logger.close()
    window.close_finalized = True
    window.close()
    window.deleteLater()
    if app is not None:
        app.processEvents()


def make_item(output_name: str, codec: str = "hevc", preferred_slot: int = 0) -> cf.PendingTaskItem:
    return cf.PendingTaskItem(
        task=make_task(output_name, codec),
        settings=make_settings(codec),
        preferred_slot=preferred_slot,
        ffmpeg="ffmpeg",
        ffprobe="ffprobe",
        affinity_enabled=True,
        software_fallback=True,
        validation_gpus=(),
    )


class FfmpegVersionTests(unittest.TestCase):
    def test_old_ffmpeg_without_fps_mode_is_rejected(self):
        completed = cf.subprocess.CompletedProcess(["ffmpeg"], 0, "ffmpeg version 4.4.2-0ubuntu1\n", "")
        with mock.patch.object(cf, "run_captured_text", return_value=completed):
            self.assertEqual(cf._tool_version_tuple("ffmpeg"), (4, 4, 2, 0))
            self.assertFalse(cf.ffmpeg_version_ok("ffmpeg"))

    def test_modern_ffmpeg_is_accepted(self):
        completed = cf.subprocess.CompletedProcess(["ffmpeg"], 0, "ffmpeg version 6.1.1-full_build-www.gyan.dev\n", "")
        with mock.patch.object(cf, "run_captured_text", return_value=completed):
            self.assertTrue(cf.ffmpeg_version_ok("ffmpeg"))

    def test_gyan_full_build_version_parses(self):
        completed = cf.subprocess.CompletedProcess(
            ["ffmpeg"], 0, "ffmpeg version 9.0.1-full_build-www.gyan.dev Copyright (c) 2000-2026\n", ""
        )
        with mock.patch.object(cf, "run_captured_text", return_value=completed):
            self.assertEqual(cf._tool_version_tuple("ffmpeg"), (9, 0, 1, 0))
            self.assertTrue(cf.ffmpeg_version_ok("ffmpeg"))

    def test_git_build_without_dotted_version_is_judged_by_date(self):
        modern_git = cf.subprocess.CompletedProcess(
            ["ffmpeg"], 0,
            "ffmpeg version git-2026-02-09-9bfa1635ae-essentials_build-www.gyan.dev "
            "Copyright (c) 2000-2026\n",
            "",
        )
        with mock.patch.object(cf, "run_captured_text", return_value=modern_git):
            self.assertEqual(cf._tool_version_tuple("ffmpeg"), (2026, 2, 9, 0))
            self.assertTrue(cf.ffmpeg_version_ok("ffmpeg"))
        ancient_git = cf.subprocess.CompletedProcess(
            ["ffmpeg"], 0, "ffmpeg version git-2019-01-01-abcdef1\n", ""
        )
        with mock.patch.object(cf, "run_captured_text", return_value=ancient_git):
            self.assertFalse(cf.ffmpeg_version_ok("ffmpeg"))

    def test_broken_or_missing_executable_is_rejected(self):
        with mock.patch.object(cf, "run_captured_text", side_effect=OSError("missing")):
            self.assertIsNone(cf._tool_version_tuple("ffmpeg"))
            self.assertFalse(cf.ffmpeg_version_ok("ffmpeg"))

    def test_explicit_cli_paths_are_kept_verbatim(self):
        with mock.patch.object(cf, "ensure_ffmpeg_runtime") as ensure:
            ffmpeg, ffprobe = cf.resolve_ffmpeg_toolchain(
                "D:/tools/ffmpeg.exe", "D:/tools/ffprobe.exe",
                explicit_ffmpeg=True, explicit_ffprobe=True,
            )
        self.assertEqual(ffmpeg, "D:/tools/ffmpeg.exe")
        self.assertEqual(ffprobe, "D:/tools/ffprobe.exe")
        ensure.assert_not_called()

    def test_ensure_ffmpeg_runtime_uses_installed_pair(self):
        cf._ffmpeg_runtime_cache = None
        install_dir = cf.FFMPEG_INSTALL_DIR
        install_dir.mkdir(parents=True, exist_ok=True)
        (install_dir / "ffmpeg.exe").write_bytes(b"fake")
        (install_dir / "ffprobe.exe").write_bytes(b"fake")
        with mock.patch.object(cf, "ffmpeg_version_ok", return_value=True):
            ffmpeg, ffprobe = cf.ensure_ffmpeg_runtime()
        self.assertEqual(Path(ffmpeg), install_dir / "ffmpeg.exe")
        self.assertEqual(Path(ffprobe), install_dir / "ffprobe.exe")
        cf._ffmpeg_runtime_cache = None

    def test_external_ffmpeg_from_appdata_apps_is_preferred_over_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            appdata = Path(temp_dir) / "Roaming"
            flashcut = appdata / "FlashCut" / "ffmpeg"
            flashcut.mkdir(parents=True)
            flashcut_ff = flashcut / "ffmpeg.exe"
            flashcut_fp = flashcut / "ffprobe.exe"
            flashcut_ff.write_bytes(b"x")
            flashcut_fp.write_bytes(b"x")
            with mock.patch.dict(
                cf.os.environ, {"APPDATA": str(appdata)}
            ), mock.patch.object(cf, "ffmpeg_version_ok", return_value=True):
                found = cf._find_external_ffmpeg()
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found[0].parent, flashcut)
            self.assertEqual(found[1].parent, flashcut)

    def test_ensure_ffmpeg_runtime_raises_when_nothing_works(self):
        cf._ffmpeg_runtime_cache = None
        with mock.patch.object(cf, "ffmpeg_version_ok", return_value=False), \
             mock.patch.object(cf, "_install_ffmpeg_binaries", return_value=False), \
             mock.patch.object(cf, "_find_external_ffmpeg", return_value=None):
            with self.assertRaises(cf.TranscodeError):
                cf.ensure_ffmpeg_runtime()
        cf._ffmpeg_runtime_cache = None

    def test_github_ffmpeg_assets_prefer_full_build(self):
        payload = {
            "tag_name": "9.0.1",
            "assets": [
                {"name": "ffmpeg-9.0.1-essentials_build.7z",
                 "browser_download_url": "https://github.example/essentials.7z"},
                {"name": "ffmpeg-9.0.1-full_build.7z",
                 "browser_download_url": "https://github.example/full.7z"},
            ],
        }
        with mock.patch.object(cf, "_fetch_update_json", return_value=dict(payload)):
            assets = cf._parse_github_ffmpeg_assets()
        self.assertEqual(assets, [("ffmpeg-9.0.1-full_build.7z",
                                   "https://github.example/full.7z")])

    def test_gitee_ffmpeg_assets_listed(self):
        payload = {
            "assets": [
                {"name": "ffmpeg.zip", "browser_download_url": "https://gitee.example/ffmpeg.zip"},
                {"name": "ffprobe.zip", "browser_download_url": "https://gitee.example/ffprobe.zip"},
                {"name": "notes.txt", "browser_download_url": "https://gitee.example/notes.txt"},
                {"name": "ffplay.zip", "browser_download_url": "https://gitee.example/ffplay.zip"},
            ],
        }
        with mock.patch.object(cf, "_fetch_update_json", return_value=dict(payload)):
            assets = cf._parse_gitee_ffmpeg_assets()
        self.assertEqual(len(assets), 2)
        self.assertTrue(all(name.endswith(".zip") for name, _ in assets))
        self.assertFalse(any("ffplay" in name for name, _ in assets))

    def test_stale_part_files_are_cleaned_before_install(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_dir = Path(temp_dir)
            (install_dir / "ffmpeg.zip.part").write_bytes(b"junk")
            (install_dir / "ffprobe.7z.part").write_bytes(b"junk")
            leftover = install_dir / ".dl-github"
            leftover.mkdir()
            (leftover / "old.zip").write_bytes(b"junk")
            (leftover / "old.zip.part").write_bytes(b"junk")
            extracted = leftover / "extracted"
            extracted.mkdir()
            (extracted / "partial.exe").write_bytes(b"x")
            cf._cleanup_stale_downloads(install_dir)
            self.assertEqual(list(install_dir.glob("*.part")), [])
            self.assertEqual(list(leftover.glob("*.part")), [])
            self.assertFalse(extracted.exists())
            # finished archives and the work dir survive so extraction can resume
            self.assertTrue((leftover / "old.zip").exists())

    def test_archive_readable_accepts_intact_zip(self):
        import zipfile as zip_module
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "ok.zip"
            with zip_module.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("bin/ffmpeg.exe", b"fake")
            self.assertTrue(cf._archive_readable(archive))
            archive.write_bytes(b"not a zip")
            self.assertFalse(cf._archive_readable(archive))

    def test_extraction_prefers_native_7z_over_py7zr(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "x.zip"
            import zipfile as zip_module
            with zip_module.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("ffmpeg.exe", b"fake")
            with mock.patch.object(cf.shutil, "which", return_value="C:/tools/7z.exe"), \
                 mock.patch.object(
                     cf, "_extract_with_native_tool", return_value=True
                 ) as native:
                self.assertTrue(cf._extract_archive(archive, Path(temp_dir) / "out"))
            native.assert_called_once()

    def test_fps_mode_capability_fallback_accepts_unparseable_build(self):
        def fake_run(command, *args, **kwargs):
            if "-h" in command:
                return cf.subprocess.CompletedProcess(
                    command, 0, "  -fps_mode            force constant frame rate\n", ""
                )
            return cf.subprocess.CompletedProcess(
                command, 0, "ffmpeg version some-unknown-build\n", ""
            )
        with mock.patch.object(cf, "run_captured_text", side_effect=fake_run):
            self.assertTrue(cf.ffmpeg_version_ok("ffmpeg"))

    def test_probe_sources_ranks_fastest_first(self):
        fast = cf.FfmpegSource("github", "fast", [("a.7z", "https://github.example/a")])
        slow = cf.FfmpegSource("gitee", "slow", [("b.zip", "https://gitee.example/b")])
        speeds = {"github": 50 * 1024 * 1024, "gitee": 1024 * 1024}
        with mock.patch.object(
            cf, "_probe_download_speed",
            side_effect=lambda url, timeout=5.0, cancel_event=None: speeds[
                "github" if "github" in url else "gitee"
            ],
        ):
            ranked = cf._probe_sources([fast, slow], None)
        self.assertEqual([source.key for _, source in ranked], ["github", "gitee"])

    def test_resume_uses_downloaded_archive_without_redownload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_dir = Path(temp_dir)
            import zipfile as zip_module
            work_dir = install_dir / ".dl-gitee"
            work_dir.mkdir(parents=True)
            archive = work_dir / "ffmpeg.zip"
            with zip_module.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("ffmpeg.exe", b"fake-ffmpeg")
                zip_file.writestr("ffprobe.exe", b"fake-ffprobe")
            source = cf.FfmpegSource("gitee", "gitee", [("ffmpeg.zip", "https://gitee.example/ffmpeg.zip")])
            with mock.patch.object(cf, "_download_archive", return_value=True) as download, \
                 mock.patch.object(cf, "ffmpeg_version_ok", return_value=True), \
                 mock.patch.object(cf, "say"):
                result = cf._install_from_source(
                    install_dir, source, None, None, "ffmpeg.exe", "ffprobe.exe"
                )
            self.assertTrue(result)
            download.assert_not_called()
            # after success the work dir (install packages) is deleted
            self.assertFalse(work_dir.exists())
            self.assertTrue((install_dir / "ffmpeg.exe").exists())


class UpdateFallbackTests(unittest.TestCase):
    def test_version_key_and_comparison(self):
        self.assertGreater(cf._version_key("v1.3.0"), cf._version_key("1.2.0"))
        self.assertGreater(cf._version_key("2.0.0-rc1"), cf._version_key("1.9.9"))
        self.assertFalse(cf._is_newer_version("1.2.0", "1.2.0"))
        self.assertTrue(cf._is_newer_version("v1.2.1", "1.2.0"))

    def test_update_json_is_the_normal_path(self):
        info = {
            "latest": "9.9.9",
            "published": "2026-01-01",
            "notes": ["第一条", "第二条"],
            "download_pages": ["https://gitee.example/", "https://github.example/"],
        }
        with mock.patch.object(cf, "_get_update_json_info", return_value=dict(info)) as json_info, \
             mock.patch.object(cf, "_get_latest_release_info") as release_info:
            result = cf.check_for_updates("1.2.0")
        self.assertEqual(result["latest"], "9.9.9")
        self.assertEqual(cf.update_notes_text(result), "1. 第一条\n2. 第二条")
        json_info.assert_called_once()
        release_info.assert_not_called()

    def test_release_fallback_when_update_json_fails(self):
        release = {
            "latest": "1.3.0",
            "published": "2026-02-01",
            "notes": ["fix: 修复BUG"],
            "download_pages": ["https://github.com/YCTS-otree/CodecFoundry/releases/tag/v1.3.0"],
            "from_release": True,
        }
        with mock.patch.object(cf, "_get_update_json_info", return_value=None), \
             mock.patch.object(cf, "_get_latest_release_info", return_value=dict(release)):
            result = cf.check_for_updates("1.2.0")
        self.assertIsNotNone(result)
        self.assertTrue(result["from_release"])

    def test_no_dialog_when_latest_is_not_newer(self):
        release = {
            "latest": "1.0.0",
            "notes": ["x"],
            "download_pages": ["https://example.com/"],
            "from_release": True,
        }
        with mock.patch.object(cf, "_get_update_json_info", return_value=None), \
             mock.patch.object(cf, "_get_latest_release_info", return_value=dict(release)):
            self.assertIsNone(cf.check_for_updates("1.2.0"))

    def test_broken_release_body_shows_fallback_notes(self):
        self.assertEqual(
            cf.update_notes_text({"notes": None, "latest": "1.3.0"}),
            cf.FALLBACK_RELEASE_NOTES,
        )
        self.assertEqual(
            cf.update_notes_text({"notes": [], "latest": "1.3.0"}),
            cf.FALLBACK_RELEASE_NOTES,
        )

    def test_offline_check_is_distinguished_from_up_to_date(self):
        with mock.patch.object(cf, "urlopen", side_effect=cf.URLError("offline")):
            self.assertIsNone(cf.check_for_updates("1.2.0"))
            self.assertFalse(cf.update_sources_reachable())

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"tag_name": "v1.2.0", "html_url": "https://example.com/"}'

        with mock.patch.object(cf, "urlopen", return_value=FakeResponse()):
            self.assertIsNone(cf.check_for_updates("1.2.0"))
            self.assertTrue(cf.update_sources_reachable())

    def test_latest_release_parses_tag_and_broken_body(self):
        payload = {
            "tag_name": "v1.4.0",
            "html_url": "https://github.com/YCTS-otree/CodecFoundry/releases/tag/v1.4.0",
            "body": "",
            "published_at": "2026-03-01T00:00:00Z",
        }
        results = {url: dict(payload) for url in cf.RELEASE_INFO_URLS}
        with mock.patch.object(cf, "_fetch_urls_race", return_value=results):
            info = cf._get_latest_release_info()
        self.assertEqual(info["latest"], "1.4.0")
        self.assertEqual(info["notes"], [cf.FALLBACK_RELEASE_NOTES])

    def test_update_json_race_prefers_github_when_reachable(self):
        github = {
            "latest": "2.0.0",
            "download_pages": ["https://github.example/x"],
            "notes": ["github note"],
        }
        gitee = {
            "latest": "1.5.0",
            "download_pages": ["https://gitee.example/x"],
            "notes": ["gitee note"],
        }
        results = {
            cf.UPDATE_INFO_URLS[0]: dict(github),
            cf.UPDATE_INFO_URLS[1]: dict(gitee),
        }
        with mock.patch.object(cf, "_fetch_urls_race", return_value=results):
            info = cf._get_update_json_info()
        self.assertEqual(info["latest"], "2.0.0")
        self.assertIn("github", info["source"])

    def test_update_json_falls_back_to_gitee_when_github_down(self):
        gitee = {
            "latest": "1.6.0",
            "download_pages": ["https://gitee.example/x"],
        }
        results = {cf.UPDATE_INFO_URLS[0]: None, cf.UPDATE_INFO_URLS[1]: dict(gitee)}
        with mock.patch.object(cf, "_fetch_urls_race", return_value=results):
            info = cf._get_update_json_info()
        self.assertEqual(info["latest"], "1.6.0")
        self.assertIn("gitee", info["source"])


class SchedulerReorderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    def setUp(self):
        self.scheduler = cf.LiveScheduler(cf.ProcessController())

    def test_reorder_waiting_moves_items_and_keeps_unknowns(self):
        first, second, third = (make_item("a.mp4"), make_item("b.mp4"), make_item("c.mp4"))
        self.scheduler.waiting = [first, second, third]
        self.scheduler.waiting_keys = {str(item.task.output) for item in self.scheduler.waiting}
        self.scheduler.reorder_waiting([str(Path("D:/out/c.mp4")), str(Path("D:/out/a.mp4"))])
        order = [str(item.task.output) for item in self.scheduler.waiting]
        expected = [str(Path("D:/out/c.mp4")), str(Path("D:/out/a.mp4")), str(Path("D:/out/b.mp4"))]
        self.assertEqual(order, expected)

    def test_reorder_ignores_non_waiting_keys(self):
        first, second = make_item("a.mp4"), make_item("b.mp4")
        self.scheduler.waiting = [first, second]
        self.scheduler.waiting_keys = {str(item.task.output) for item in self.scheduler.waiting}
        self.scheduler.reorder_waiting([str(Path("D:/out/missing.mp4")), str(Path("D:/out/b.mp4"))])
        order = [str(item.task.output) for item in self.scheduler.waiting]
        expected = [str(Path("D:/out/b.mp4")), str(Path("D:/out/a.mp4"))]
        self.assertEqual(order, expected)

    def test_take_next_respects_codec_and_order(self):
        hevc_item = make_item("a.mp4", codec="hevc")
        av1_item = make_item("b.mp4", codec="av1")
        self.scheduler.waiting = [av1_item, hevc_item]
        gpu = cf.GpuCapability(0, "GPU", 1, frozenset({"hevc", "av1"}), frozenset({"h264", "hevc", "av1"}))
        hevc_slot = cf.EncoderSlot(gpu, 0, codec="hevc")
        av1_slot = cf.EncoderSlot(gpu, 0, codec="av1")
        self.assertIs(self.scheduler._take_next_locked(hevc_slot), hevc_item)
        self.assertIs(self.scheduler._take_next_locked(av1_slot), av1_item)
        self.assertIsNone(self.scheduler._take_next_locked(hevc_slot))

    def test_plan_assignment_balances_load(self):
        tasks = [make_task(f"v{index}.mp4") for index in range(4)]
        gpu = cf.GpuCapability(0, "GPU", 2, frozenset({"hevc"}), frozenset({"h264", "hevc"}))
        slots = [
            cf.EncoderSlot(gpu, engine, codec="hevc", slot_id=engine)
            for engine in range(2)
        ]
        pairs = cf.plan_task_assignment(tasks, slots, make_settings())
        self.assertEqual(len(pairs), 4)
        per_slot = {}
        for _task, slot in pairs:
            per_slot[slot.slot_id] = per_slot.get(slot.slot_id, 0) + 1
        self.assertEqual(set(per_slot.values()), {2})

    def test_plan_assignment_preserves_intake_order_top_to_bottom(self):
        # Execution must follow the visible list top-to-bottom, so assignment
        # keeps the intake order instead of re-sorting by workload.
        small = make_task("a.mp4")
        small = cf.replace(small, info=cf.VideoInfo("hevc", 1280, 720, 30.0, duration=1.0, frame_count=30))
        huge = make_task("b.mp4")
        huge = cf.replace(huge, info=cf.VideoInfo("hevc", 3840, 2160, 30.0, duration=100.0, frame_count=3000))
        tasks = [small, huge]
        gpu = cf.GpuCapability(0, "GPU", 2, frozenset({"hevc"}), frozenset({"h264", "hevc"}))
        slots = [cf.EncoderSlot(gpu, engine, codec="hevc", slot_id=engine) for engine in range(2)]
        pairs = cf.plan_task_assignment(tasks, slots, make_settings())
        self.assertEqual([task.output.name for task, _ in pairs], ["a.mp4", "b.mp4"])

    def test_report_with_mixed_settings_writes_generic_header(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir)
            task = cf.VideoTask(
                source=folder / "x.mp4",
                output=folder / "x_out.mp4",
                info=cf.VideoInfo("hevc", 1920, 1080, 30.0, duration=1.0, frame_count=30),
            )
            results = [(task, False, "失败：测试")]
            report = cf.write_compression_report(
                [task], results, None, None, cf.datetime.now(), cf.datetime.now()
            )
            self.assertTrue(report.is_file())
            self.assertIn("多种", report.read_text(encoding="utf-8-sig"))

    def test_plan_event_order_matches_intake_top_to_bottom(self):
        events = []
        cf.set_event_callback(lambda kind, payload: events.append((kind, dict(payload))))
        scheduler = cf.LiveScheduler(cf.ProcessController())
        gpu = cf.GpuCapability(0, "GPU", 2, frozenset({"hevc"}), frozenset({"h264", "hevc"}))
        tasks = [make_task(name) for name in ("a.mp4", "b.mp4", "c.mp4")]
        plan = cf.JobPlan(
            tasks=tasks,
            skipped_tasks=[],
            all_tasks=list(tasks),
            settings=make_settings(),
            usable_gpus=[gpu],
            output_dir=None,
            codec="hevc",
            container="mp4",
        )
        args = cf.argparse.Namespace(
            ffmpeg="ffmpeg", ffprobe="ffprobe",
            no_cpu_affinity=False, no_software_fallback=False,
            debug_progress=False,
        )
        try:
            scheduler._append_request_locked(plan, args, fresh=True)
        finally:
            cf.set_event_callback(None)
        plan_events = [payload for kind, payload in events if kind == "plan"]
        self.assertTrue(plan_events)
        ordered = [str(item["output"]) for item in plan_events[0]["ordered_tasks"]]
        self.assertEqual(ordered, [str(t.output) for t in tasks])

    def test_kill_all_app_processes_taskkills_every_tracked_pid(self):
        with mock.patch.object(cf.subprocess, "run") as run:
            cf._app_processes.clear()
            cf._app_processes.update({111, 222})
            cf.kill_all_app_processes()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(cf._app_processes, set())

    def test_status_change_relayouts_without_animation(self):
        window = cf.CodecFoundryWindow()
        try:
            source = str(Path("D:/video/source.mp4"))
            first = {
                "source": source,
                "output": str(Path("D:/out/a.mp4")),
                "filename": "a.mp4",
            }
            second = {
                "source": source,
                "output": str(Path("D:/out/b.mp4")),
                "filename": "b.mp4",
            }
            window._create_task_card(0, first, "waiting")
            window._create_task_card(0, second, "waiting")
            window.waiting_order = [first["output"], second["output"]]
            window._reflow_animations.clear()
            window._update_task_card(
                first["output"], "success", 0,
                {"input_size": 1000, "output_size": 500},
            )
            # Immediate relayout: no glide animations are started.
            self.assertEqual(window._reflow_animations, {})
            # Finished cards KEEP their queue position so the batch visibly
            # executes top-to-bottom (they must not sink below the waiting ones).
            self.assertEqual(
                list(window.waiting_order),
                [first["output"], second["output"]],
            )
            first_frame = window.task_widgets[first["output"]]["frame"]
            second_frame = window.task_widgets[second["output"]]["frame"]
            self.assertLess(first_frame.y(), second_frame.y())
        finally:
            _close_window(window)

    def test_running_card_keeps_its_top_position(self):
        # The top card starts transcoding IN PLACE: the list executes visibly
        # top-to-bottom instead of the running card jumping to the bottom.
        window = cf.CodecFoundryWindow()
        try:
            source = str(Path("D:/video/source.mp4"))
            keys = []
            for index in range(3):
                record = {
                    "source": source,
                    "output": str(Path(f"D:/out/{index}.mp4")),
                    "filename": f"f{index}.mp4",
                }
                window._create_task_card(0, record, "waiting")
                keys.append(record["output"])
            window.waiting_order = list(keys)
            window._rebuild_task_sidebar(animate=False)
            cf.QApplication.instance().processEvents()
            frames = [window.task_widgets[k]["frame"] for k in keys]
            self.assertEqual([f.y() for f in frames], sorted(f.y() for f in frames))
            window._update_task_card(keys[0], "running", 0)
            self.assertEqual(window.waiting_order, keys)
            self.assertLess(frames[0].y(), frames[1].y())
            self.assertLess(frames[1].y(), frames[2].y())
            window._update_task_card(keys[0], "success", 0,
                                     {"input_size": 1000, "output_size": 500})
            self.assertEqual(window.waiting_order, keys)
            self.assertLess(frames[0].y(), frames[1].y())
        finally:
            _close_window(window)


class CliForwardTests(unittest.TestCase):
    def test_only_real_jobs_are_forwarded(self):
        self.assertTrue(cf._cli_request_can_forward(["--hlm", "D:/x.HLM"]))
        self.assertTrue(cf._cli_request_can_forward(["a.mp4", "b.mkv"]))
        self.assertFalse(cf._cli_request_can_forward(["--version"]))
        self.assertFalse(cf._cli_request_can_forward(["--doctor"]))
        self.assertFalse(cf._cli_request_can_forward(["--dry-run", "a.mp4"]))
        self.assertFalse(cf._cli_request_can_forward(["--help"]))

    def test_ipc_roundtrip_delivers_payload(self):
        import threading

        unique_name = f"CodecFoundry-test-{os.getpid()}"
        received: list[str] = []
        with mock.patch.object(cf, "SINGLE_INSTANCE_SERVER_NAME", unique_name):
            server, forwarded = cf.acquire_single_instance([])
            if server is None:
                self.skipTest("sandbox blocks named pipes; IPC covered by logic tests")
            self.assertFalse(forwarded)

            sockets: list[object] = []

            def handle_connection() -> None:
                socket = server.nextPendingConnection()
                sockets.append(socket)

                def read_payload() -> None:
                    raw = bytes(socket.readAll())
                    if not raw.strip():
                        return
                    socket.write(b"ok")
                    socket.flush()
                    socket.disconnectFromServer()
                    data = json.loads(raw.decode("utf-8"))
                    received.extend(str(item) for item in data.get("argv", []))

                socket.readyRead.connect(read_payload)

            server.newConnection.connect(handle_connection)
            app = cf.QApplication.instance() or cf.QApplication([])
            # Write without waitFor*: their return values are unreliable under
            # this sandbox, but the server-side processing is deterministic.
            client = cf.QLocalSocket()
            client.connectToServer(unique_name)
            payload = json.dumps(
                {"argv": ["--hlm", "D:/forwarded.HLM", "--codec", "av1"]}
            ).encode("utf-8")
            client.write(payload)
            client.flush()
            deadline = cf.time.time() + 4
            while not received and cf.time.time() < deadline:
                app.processEvents()
                cf.time.sleep(0.01)
            client.disconnectFromServer()
            client.deleteLater()
            server.close()
            server.deleteLater()
        self.assertEqual(received, ["--hlm", "D:/forwarded.HLM", "--codec", "av1"])

    def test_forward_requires_acknowledgement(self):
        fake_socket = mock.Mock()
        fake_socket.waitForConnected.return_value = True
        fake_socket.waitForBytesWritten.return_value = True
        fake_socket.waitForReadyRead.return_value = True
        fake_socket.readAll.return_value = b"ok"
        with mock.patch.object(cf, "QLocalSocket", return_value=fake_socket):
            self.assertTrue(cf._forward_to_running_instance(["--hlm", "D:/x.HLM"]))
        fake_socket.readAll.return_value = b""
        with mock.patch.object(cf, "QLocalSocket", return_value=fake_socket):
            self.assertFalse(cf._forward_to_running_instance(["--hlm", "D:/x.HLM"]))


class GuiReorderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    def test_card_reorder_updates_visible_and_real_order(self):
        window = cf.CodecFoundryWindow()
        window.waiting_order = ["A", "B", "C"]
        fake_scheduler = mock.Mock()
        window.scheduler = fake_scheduler
        try:
            window._handle_card_reorder("C", "A")
        finally:
            _close_window(window)
        self.assertEqual(window.waiting_order, ["C", "A", "B"])
        fake_scheduler.reorder_waiting.assert_called_once_with(["C", "A", "B"])

    def test_card_reorder_ignores_unknown_dragged_key(self):
        window = cf.CodecFoundryWindow()
        window.waiting_order = ["A", "B"]
        fake_scheduler = mock.Mock()
        window.scheduler = fake_scheduler
        try:
            window._handle_card_reorder("MISSING", "A")
        finally:
            _close_window(window)
        self.assertEqual(window.waiting_order, ["A", "B"])
        fake_scheduler.reorder_waiting.assert_not_called()

    def test_task_card_frame_starts_long_press_drag_only_when_draggable(self):
        frame = cf.TaskCardFrame()
        frame.set_task_key("K")
        frame.set_draggable(False)
        self.assertFalse(frame._draggable)
        frame.set_draggable(True)
        self.assertTrue(frame._draggable)
        frame.deleteLater()

    def test_begin_card_drag_only_accepts_waiting_tasks(self):
        window = cf.CodecFoundryWindow()
        try:
            source = str(Path("D:/video/source.mp4"))
            record = {
                "source": source,
                "output": str(Path("D:/out/a.mp4")),
                "filename": "a.mp4",
            }
            window._create_task_card(0, record, "waiting")
            waiting_key = record["output"]
            window.waiting_order = [waiting_key]
            self.assertTrue(window.begin_card_drag(waiting_key))
            self.assertEqual(window._active_drag_key, waiting_key)
            window.on_card_drag_finished(waiting_key)
            # running cards cannot be dragged
            window._update_task_card(waiting_key, "running", 0)
            self.assertFalse(window.begin_card_drag(waiting_key))
        finally:
            _close_window(window)

    def test_drag_moved_live_reorders_waiting_order(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1500, 900)
            window.show()
            cf.QApplication.instance().processEvents()
            source = str(Path("D:/video/source.mp4"))
            keys = []
            for index in range(3):
                record = {
                    "source": source,
                    "output": str(Path(f"D:/out/{index}.mp4")),
                    "filename": f"f{index}.mp4",
                }
                window._create_task_card(0, record, "waiting")
                keys.append(record["output"])
            window.waiting_order = list(keys)
            # The sidebar layout is disabled (positions are managed manually),
            # so stack the cards once before measuring their centers.
            window._rebuild_task_sidebar(animate=False)
            cf.QApplication.instance().processEvents()
            window.begin_card_drag(keys[0])
            first_center = window.task_widgets[keys[1]]["frame"].mapToGlobal(
                window.task_widgets[keys[1]]["frame"].rect().center()
            ).y()
            second_center = window.task_widgets[keys[2]]["frame"].mapToGlobal(
                window.task_widgets[keys[2]]["frame"].rect().center()
            ).y()
            midpoint = (first_center + second_center) // 2
            window.on_card_drag_moved(keys[0], midpoint)
            self.assertEqual(window.waiting_order, [keys[1], keys[0], keys[2]])
            window.on_card_drag_finished(keys[0])
            self.assertEqual(window.waiting_order, [keys[1], keys[0], keys[2]])
        finally:
            _close_window(window)

    def test_second_rebuild_cancels_stale_drag_glide(self):
        # A drag glide toward old targets must never outlive the next rebuild:
        # cards used to keep sliding to the drag layout and embed the next card.
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1500, 900)
            window.show()
            cf.QApplication.instance().processEvents()
            source = str(Path("D:/video/source.mp4"))
            keys = []
            for index in range(3):
                record = {
                    "source": source,
                    "output": str(Path(f"D:/out/{index}.mp4")),
                    "filename": f"f{index}.mp4",
                }
                window._create_task_card(0, record, "waiting")
                keys.append(record["output"])
            window.waiting_order = list(keys)
            window._rebuild_task_sidebar(animate=False)
            cf.QApplication.instance().processEvents()
            # drag layout: card 0 out, cards 1/2 glide up toward the indicator
            window._rebuild_task_sidebar(
                exclude_key=keys[0], insert_key=keys[0], animate=True
            )
            # final rebuild must win over that in-flight glide
            window._rebuild_task_sidebar(animate=True)
            self.assertEqual(window._reflow_animations, {})
            frames = [window.task_widgets[k]["frame"] for k in keys]
            self.assertGreaterEqual(frames[1].y(), frames[0].y() + frames[0].height())
            self.assertGreaterEqual(frames[2].y(), frames[1].y() + frames[1].height())
        finally:
            _close_window(window)

    def test_cards_refit_width_when_sidebar_resizes(self):
        # The sidebar layout is disabled, so a splitter drag must reflow the
        # cards to the new width or they get clipped by the sidebar edge.
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1500, 900)
            window.show()
            cf.QApplication.instance().processEvents()
            source = str(Path("D:/video/source.mp4"))
            keys = []
            for index in range(3):
                record = {
                    "source": source,
                    "output": str(Path(f"D:/out/{index}.mp4")),
                    "filename": f"f{index}.mp4",
                }
                window._create_task_card(0, record, "waiting")
                keys.append(record["output"])
            window.waiting_order = list(keys)
            window._rebuild_task_sidebar(animate=False)
            cf.QApplication.instance().processEvents()
            host = window.task_host
            frames = [window.task_widgets[k]["frame"] for k in keys]
            before_width = host.width()
            for frame in frames:
                self.assertEqual(frame.width(), max(1, before_width))
            left, sidebar = window.main_splitter.sizes()
            window.main_splitter.setSizes([left - 120, sidebar + 120])
            cf.QApplication.instance().processEvents()
            cf.QApplication.instance().processEvents()
            after_width = host.width()
            self.assertGreater(after_width, before_width)
            for frame in frames:
                self.assertEqual(frame.width(), max(1, after_width))
        finally:
            _close_window(window)


class StopSweepTests(unittest.TestCase):
    """停止全部 must hard-kill everything even when a stop request raises."""

    @unittest.skipUnless(os.name == "nt", "CTRL_BREAK quirk is Windows-only")
    def test_request_stop_never_uses_ctrl_break_on_windows(self):
        # On Windows CTRL_BREAK never reaches CREATE_NO_WINDOW children and
        # raises SystemError from a console-less GUI; terminate() is the only
        # reliable stop.
        process = mock.Mock()
        process.poll.return_value = None
        process.send_signal.side_effect = SystemError("WinError 6 invalid handle")
        cf.ProcessController._request_stop(process)
        process.send_signal.assert_not_called()
        process.terminate.assert_called_once()

    def test_cancel_force_sweeps_even_when_stop_request_raises(self):
        controller = cf.ProcessController()
        first = mock.Mock()
        first.pid = 101
        first.poll.return_value = None
        second = mock.Mock()
        second.pid = 102
        second.poll.return_value = None
        controller.register(first, "a")
        controller.register(second, "b")
        with mock.patch.object(
            controller, "_request_stop", side_effect=RuntimeError("boom")
        ), mock.patch.object(controller, "_force_stop") as force:
            controller.cancel(grace_seconds=0)
        self.assertEqual(force.call_count, 2)

    def test_cancel_task_force_sweeps_even_when_stop_request_raises(self):
        controller = cf.ProcessController()
        process = mock.Mock()
        process.pid = 103
        process.poll.return_value = None
        controller.register(process, "a")
        with mock.patch.object(
            controller, "_request_stop", side_effect=RuntimeError("boom")
        ), mock.patch.object(controller, "_force_stop") as force:
            controller.cancel_task("a", grace_seconds=0)
        self.assertEqual(force.call_count, 1)

    def test_cancel_session_final_sweeps_run_when_cancel_raises(self):
        window = cf.CodecFoundryWindow()
        try:
            window.controller = mock.Mock()
            window.controller.cancel.side_effect = RuntimeError("boom")
            window.scheduler = mock.Mock()
            with mock.patch.object(cf, "kill_all_app_processes") as kill_all:
                window._cancel_session()
            kill_all.assert_called_once()
            window.controller.cancel.assert_called_once()
            window.controller.force_stop_all.assert_called_once()
            window.scheduler.request_shutdown.assert_called_once()
        finally:
            _close_window(window)

    def test_ffmpeg_setup_window_shows_manual_buttons_on_failure(self):
        window = cf.FfmpegSetupWindow()
        try:
            window._on_progress(
                {"stage": "download", "name": "x.zip", "done": 50, "total": 100,
                 "speed": 1024 * 1024, "eta": 5.0}
            )
            first_bar = next(iter(window._bars.values()))["bar"]
            self.assertIn("50%", first_bar.text())
            window._on_done({"error": "安装失败", "install_dir": "D:/x"})
            self.assertTrue(window._failed)
            self.assertFalse(window.manual_frame.isHidden())
        finally:
            window.deleteLater()

    def test_ffmpeg_setup_window_two_bars_for_two_archives(self):
        window = cf.FfmpegSetupWindow()
        try:
            window._on_progress(
                {"stage": "download", "name": "ffmpeg.zip", "done": 10, "total": 100,
                 "speed": 1024 * 1024, "eta": 3.0}
            )
            window._on_progress(
                {"stage": "download", "name": "ffprobe.zip", "done": 20, "total": 100,
                 "speed": 2048 * 1024, "eta": 2.0}
            )
            self.assertEqual(len(window._bars), 2)
        finally:
            window.deleteLater()

    def test_setup_window_close_cancels_install(self):
        window = cf.FfmpegSetupWindow()
        cancel_event = cf.threading.Event()
        try:
            window.set_cancel_event(cancel_event)
            window.set_install_running(True)
            window.close()
            self.assertTrue(cancel_event.is_set())
        finally:
            window.deleteLater()

    def test_single_instance_preference_defaults_enabled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir) / "data"
            data_dir.mkdir()
            (data_dir / "settings.json").write_text(
                json.dumps({"config_version": "1.3.7", "single_instance": False}),
                encoding="utf-8",
            )
            with mock.patch.object(cf, "APP_SETTINGS_PATH", data_dir / "settings.json"):
                self.assertFalse(cf.single_instance_preferred())
            with mock.patch.object(cf, "APP_SETTINGS_PATH", data_dir / "missing.json"):
                self.assertTrue(cf.single_instance_preferred())


class StartupWindowTests(unittest.TestCase):
    def test_ffmpeg_setup_window_construction(self):
        app = cf.QApplication.instance() or cf.QApplication([])
        window = cf.FfmpegSetupWindow()
        self.assertIsNotNone(window.bar_host)
        self.assertIsNotNone(window.detail_label)
        self.assertIsNotNone(window.background_button)
        self.assertIsNotNone(window.close_button)
        window.deleteLater()


class FramelessResizeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    @staticmethod
    def _mouse_event(kind, global_pos: cf.QPoint):
        from PySide6.QtGui import QMouseEvent
        return QMouseEvent(
            kind,
            cf.QPoint(0, 0),
            global_pos,
            cf.Qt.MouseButton.LeftButton,
            cf.Qt.MouseButton.LeftButton,
            cf.Qt.KeyboardModifier.NoModifier,
        )

    def test_resize_edge_detection_is_only_3px_border(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1000, 800)
            width, height = window.rect().width(), window.rect().height()
            self.assertEqual(window._resize_edge_at(cf.QPoint(2, height // 2)), "l")
            self.assertEqual(window._resize_edge_at(cf.QPoint(width - 2, height // 2)), "r")
            self.assertEqual(window._resize_edge_at(cf.QPoint(width // 2, 2)), "t")
            self.assertEqual(window._resize_edge_at(cf.QPoint(width // 2, height - 2)), "b")
            self.assertEqual(window._resize_edge_at(cf.QPoint(2, 2)), "lt")
            self.assertEqual(window._resize_edge_at(cf.QPoint(width - 2, height - 2)), "rb")
            # Beyond the 3px border (or inside the window): no resize zone at all
            self.assertIsNone(window._resize_edge_at(cf.QPoint(6, height // 2)))
            self.assertIsNone(window._resize_edge_at(cf.QPoint(width - 6, height // 2)))
            self.assertIsNone(window._resize_edge_at(cf.QPoint(width // 2, 6)))
            self.assertIsNone(window._resize_edge_at(cf.QPoint(width // 2, height - 6)))
            self.assertIsNone(window._resize_edge_at(cf.QPoint(width // 2, height // 2)))
        finally:
            _close_window(window)

    def test_press_on_edge_starts_resize_and_resizes_on_move(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1000, 800)
            window.show()
            self.app.processEvents()
            rect = window.geometry()
            right_edge = window.mapToGlobal(cf.QPoint(rect.width() - 2, rect.height() // 2))
            press = self._mouse_event(cf.QEvent.Type.MouseButtonPress, right_edge)
            self.assertTrue(window.eventFilter(window, press))
            self.assertEqual(window._resize_edge, "r")
            moved = self._mouse_event(cf.QEvent.Type.MouseMove, right_edge + cf.QPoint(40, 0))
            self.assertTrue(window.eventFilter(window, moved))
            self.assertEqual(window.width(), rect.width() + 40)
            release = self._mouse_event(cf.QEvent.Type.MouseButtonRelease, right_edge + cf.QPoint(40, 0))
            self.assertTrue(window.eventFilter(window, release))
            self.assertIsNone(window._resize_edge)
        finally:
            _close_window(window)

    def test_press_inside_window_never_resizes(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1000, 800)
            window.show()
            self.app.processEvents()
            rect = window.geometry()
            center = window.mapToGlobal(cf.QPoint(rect.width() // 2, rect.height() // 2))
            press = self._mouse_event(cf.QEvent.Type.MouseButtonPress, center)
            self.assertFalse(window.eventFilter(window, press))
            self.assertIsNone(window._resize_edge)
        finally:
            _close_window(window)

    def test_minimum_size_is_respected_while_resizing(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1000, 800)
            window.show()
            self.app.processEvents()
            rect = window.geometry()
            left_edge = window.mapToGlobal(cf.QPoint(2, rect.height() // 2))
            press = self._mouse_event(cf.QEvent.Type.MouseButtonPress, left_edge)
            window.eventFilter(window, press)
            self.assertEqual(window._resize_edge, "l")
            moved = self._mouse_event(cf.QEvent.Type.MouseMove, left_edge + cf.QPoint(5000, 0))
            window.eventFilter(window, moved)
            self.assertGreaterEqual(window.width(), window.minimumWidth())
            release = self._mouse_event(cf.QEvent.Type.MouseButtonRelease, left_edge)
            window.eventFilter(window, release)
        finally:
            _close_window(window)

    def test_press_over_foreign_popup_does_not_start_resize(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1000, 800)
            window.show()
            self.app.processEvents()
            rect = window.geometry()
            right_edge = window.mapToGlobal(cf.QPoint(rect.width() - 2, rect.height() // 2))
            foreign = cf.QWidget()  # a real top-level (dialog-like) widget
            self.assertIs(foreign.window(), foreign)
            press = self._mouse_event(cf.QEvent.Type.MouseButtonPress, right_edge)
            with mock.patch.object(cf.QApplication, "widgetAt", return_value=foreign):
                self.assertFalse(window.eventFilter(window, press))
            self.assertIsNone(window._resize_edge)
            foreign.deleteLater()
        finally:
            _close_window(window)

    def test_press_over_scrollbar_like_child_still_resizes(self):
        # Even when a scrollbar sits under the right border, the press must
        # start the resize (regression: right edge dead in the middle band).
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1400, 900)
            window.show()
            self.app.processEvents()
            rect = window.geometry()
            right_edge = window.mapToGlobal(cf.QPoint(rect.width() - 2, rect.height() // 2))
            child = mock.Mock()
            child.window.return_value = window  # any child of the main window
            press = self._mouse_event(cf.QEvent.Type.MouseButtonPress, right_edge)
            with mock.patch.object(cf.QApplication, "widgetAt", return_value=child):
                self.assertTrue(window.eventFilter(window, press))
            self.assertEqual(window._resize_edge, "r")
            release = self._mouse_event(cf.QEvent.Type.MouseButtonRelease, right_edge)
            window.eventFilter(window, release)
        finally:
            _close_window(window)

    def test_splitter_handle_stays_draggable(self):
        window = cf.CodecFoundryWindow()
        try:
            window.resize(1500, 900)
            window.show()
            self.app.processEvents()
            # The sidebar width is bounded but never locked: min != max.
            self.assertEqual(window.task_sidebar.minimumWidth(), 360)
            self.assertEqual(window.task_sidebar.maximumWidth(), 760)
            handle = window.main_splitter.handle(1)
            self.assertIsNotNone(handle)
            # A manual "drag" width is preserved by the responsive layout pass:
            # the splitter scales the requested sizes to the available width,
            # but must NOT reset the sidebar back to its initial default.
            window.main_splitter.setSizes([900, 500])
            window._apply_responsive_layout()
            dragged_sizes = list(window.main_splitter.sizes())
            window._apply_responsive_layout()
            self.assertEqual(list(window.main_splitter.sizes()), dragged_sizes)
            self.assertGreater(dragged_sizes[1], 360)
        finally:
            _close_window(window)

    def test_safe_exit_releases_ipc_slot_and_starts_watchdog(self):
        window = cf.CodecFoundryWindow()
        try:
            server = cf.QLocalServer()
            server.listen("CodecFoundry-test-exit-" + str(os.getpid()))
            window.ipc_server = server
            window._begin_safe_exit(running=False)
            self.assertTrue(window.closing)
            self.assertIsNone(window.ipc_server)
            self.assertFalse(server.isListening())
            self.assertIsNotNone(getattr(window, "exit_watchdog", None))
            self.assertTrue(window.close_finalized)
        finally:
            _close_window(window)

    def test_external_activation_ignored_while_closing(self):
        window = cf.CodecFoundryWindow()
        try:
            window.closing = True
            window.hide()
            window._activate_from_external()
            self.assertFalse(window.isVisible())
        finally:
            _close_window(window)

    def test_drop_indicator_shown_during_card_drag(self):
        window = cf.CodecFoundryWindow()
        try:
            source = str(Path("D:/video/source.mp4"))
            keys = []
            for index in range(3):
                record = {
                    "source": source,
                    "output": str(Path(f"D:/out/{index}.mp4")),
                    "filename": f"f{index}.mp4",
                }
                window._create_task_card(0, record, "waiting")
                keys.append(record["output"])
            window.waiting_order = list(keys)
            window.begin_card_drag(keys[0])
            window.on_card_drag_started(keys[0])
            self.assertIsNotNone(window._drop_indicator)
            self.assertFalse(window._drop_indicator.isHidden())
            self.assertGreaterEqual(window.task_layout.indexOf(window._drop_indicator), 0)
            window.on_card_drag_finished(keys[0])
            self.assertEqual(window.task_layout.indexOf(window._drop_indicator), -1)
            self.assertTrue(window._drop_indicator.isHidden())
        finally:
            _close_window(window)

    def test_failed_request_reenables_start_button(self):
        window = cf.CodecFoundryWindow()
        try:
            window.start_button.setEnabled(False)
            window.stop_button.setEnabled(True)
            window._handle_backend_event("request_failed", {"text": "HLM 文件不存在"})
            self.assertTrue(window.start_button.isEnabled())
            self.assertFalse(window.stop_button.isEnabled())
            self.assertIn("启动失败", window.status_label.text())
        finally:
            _close_window(window)

    def test_retry_all_button_restarts_failed_tasks(self):
        window = cf.CodecFoundryWindow()
        try:
            source = str(Path("D:/video/source.mp4"))
            failed_record = {
                "source": source,
                "output": str(Path("D:/out/f.mp4")),
                "filename": "f.mp4",
            }
            window._create_task_card(0, failed_record, "failed")
            window.last_batch_args = [source, "--codec", "hevc", "--cq", "23"]
            window._update_retry_all_button()
            self.assertFalse(window.retry_all_button.isHidden())
            with mock.patch.object(window, "_launch_pending_restarts") as launch:
                window._retry_all_failed()
                self.app.processEvents()
            self.assertIn(failed_record["output"], window.pending_restarts)
            self.assertEqual(
                window.task_records[failed_record["output"]]["status"], "waiting"
            )
            self.assertTrue(launch.called)
        finally:
            _close_window(window)


class EngineQueueRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    def test_nine_videos_have_nine_total_assignments_and_completed_queues(self):
        window = cf.CodecFoundryWindow()
        scheduler = cf.LiveScheduler(cf.ProcessController())
        gpu = cf.GpuCapability(0, "GPU", 4, frozenset({"hevc"}), frozenset({"hevc"}))
        tasks = [make_task(f"queue-{index}.mp4") for index in range(9)]
        plan = cf.JobPlan(tasks, [], tasks, make_settings(), [gpu], None, "hevc", "mp4")
        args = cf.argparse.Namespace(
            ffmpeg="ffmpeg", ffprobe="ffprobe", no_cpu_affinity=False,
            no_software_fallback=False, debug_progress=False,
        )
        events = []

        def receive(kind, payload):
            events.append((kind, dict(payload)))
            window._handle_backend_event(kind, payload)

        cf.set_event_callback(receive)
        try:
            scheduler._append_request_locked(plan, args, fresh=True)
            self.assertEqual(sum(s["queue_total"] for s in window.slot_states.values()), 9)
            self.assertEqual(sorted(s["queue_total"] for s in window.slot_states.values()), [2, 2, 2, 3])
            # Force a free engine to take another engine's planned task.
            first = scheduler.waiting[0]
            first.preferred_slot = 3
            with mock.patch.object(cf.threading.Thread, "start"):
                scheduler.dispatch()
            self.assertEqual(first.preferred_slot, 0)
            self.assertEqual(sum(s["queue_total"] for s in window.slot_states.values()), 9)

            def complete(slot, task, settings, view, *args, finish_hook, **kwargs):
                output = str(task.output)
                work = cf.task_equivalent_frames(task, settings)
                cf.emit_event("task_start", slot_id=slot.slot_id, output=output,
                              filename=task.source.name, equivalent_frames=work,
                              queue_total=9, completed_equivalent_frames=scheduler.completed_work)
                completed, remaining = finish_hook("success")
                cf.emit_event("task_done", slot_id=slot.slot_id, output=output,
                              status="success", completed_equivalent_frames=completed)
                return task, True, "校验通过"

            with mock.patch.object(cf, "encode_task", side_effect=complete):
                while scheduler.busy or scheduler.waiting:
                    for slot_id, item in list(scheduler.busy.items()):
                        slot = next(s for s in scheduler.slots if s.slot_id == slot_id)
                        scheduler._worker_thread(slot, item)
                    with mock.patch.object(cf.threading.Thread, "start"):
                        scheduler.dispatch()
            self.assertEqual(sum(s["completed_count"] for s in window.slot_states.values()), 9)
            for slot_id, state in window.slot_states.items():
                self.assertEqual(state["completed_count"], state["queue_total"])
                self.assertEqual(window.slot_widgets[slot_id]["queue"].value(), 1000)
                self.assertIn("100.0% · ETA 00:00:00", window.slot_widgets[slot_id]["queue_text"].text())
        finally:
            cf.set_event_callback(None)
            _close_window(window)

    def test_engine_progress_and_eta_ignore_other_engines(self):
        window = cf.CodecFoundryWindow()
        try:
            window._ensure_slot_cards(2)
            window.session_completed_equivalent = 9000
            window.session_completed_count = 8
            window.session_total_count = 9
            state = window.slot_states[0]
            state.update(queue_total=2, completed_count=1, queue_equivalent=200,
                         completed_equivalent=100, current_equivalent=100,
                         progress=0.5, equivalent_fps=10, active=True)
            window.slot_states[1].update(equivalent_fps=1000, active=True)
            window._update_slot_queue(0)
            self.assertEqual(window.slot_widgets[0]["queue_text"].text(),
                             "队列 1/2 · 75.0% · ETA 00:00:05")
        finally:
            _close_window(window)

    def test_idle_scheduler_exit_uses_normal_confirmation_and_shuts_down(self):
        window = cf.CodecFoundryWindow()
        worker = mock.Mock()
        worker.is_alive.return_value = True
        window.worker = worker
        window.scheduler = cf.LiveScheduler(cf.ProcessController())
        window.intake_queue = cf.queue.Queue()
        window.start_button.setEnabled(True)
        try:
            self.assertFalse(window._has_active_tasks())
            with mock.patch.object(cf, "QMessageBox") as message_box, \
                 mock.patch.object(window, "_set_safe_exit_topmost"):
                window.closeEvent(mock.Mock())
                message_box.return_value.setText.assert_called_once_with("确定退出 CodecFoundry 吗？")
            window.active_slot_files[0] = "正在校验的视频.mp4"
            self.assertTrue(window._has_active_tasks())
            with mock.patch.object(cf, "QMessageBox") as message_box, \
                 mock.patch.object(window, "_set_safe_exit_topmost"):
                window.closeEvent(mock.Mock())
                message_box.return_value.setText.assert_called_once_with("编码或校验任务仍在运行。")
            window.active_slot_files.clear()
            window.intake_queue.put(cf.SchedulerRequest([], fresh=True))
            self.assertTrue(window._has_active_tasks())
            window.intake_queue.get_nowait()
            window.start_button.setEnabled(False)  # Planning or saving the report.
            self.assertTrue(window._has_active_tasks())
            window.start_button.setEnabled(True)
            with mock.patch.object(window, "_set_safe_exit_topmost"):
                window._begin_safe_exit(running=False)
            self.assertTrue(window.scheduler.shutdown)
            self.assertTrue(window.close_timer.isActive())
            worker.is_alive.return_value = False
            window._finish_close_when_ready()
            self.assertTrue(window.close_finalized)
        finally:
            window.close_timer.stop()
            if getattr(window, "exit_watchdog", None):
                window.exit_watchdog.stop()
            window.worker = None
            _close_window(window)


class NonStrictValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    def test_failed_validation_keep_delete_and_strict_preserve_source(self):
        for enabled, choice in ((False, "keep"), (True, "keep"), (True, "delete")):
            with self.subTest(enabled=enabled, choice=choice), tempfile.TemporaryDirectory() as folder:
                source, output = Path(folder) / "source.mp4", Path(folder) / "output.mp4"
                source.write_bytes(b"original-video" * 10)
                output.write_bytes(b"encoded-video")
                task = cf.VideoTask(source, output, cf.VideoInfo("hevc", 1920, 1080, 30, duration=1, frame_count=30))
                settings = cf.replace(make_settings(), non_strict_validation=enabled)
                gpu = cf.GpuCapability(0, "GPU", 1, frozenset({"hevc"}), frozenset({"hevc"}))
                slot = cf.EncoderSlot(gpu, 0, slot_id=0, codec="hevc")
                events = []

                def receive(kind, payload):
                    events.append((kind, payload))
                    if kind == "validation_review":
                        payload["response_queue"].put(choice)

                cf.set_event_callback(receive)
                try:
                    with mock.patch.object(cf, "run_ffmpeg", return_value=(0, "")), \
                         mock.patch.object(cf, "validate_existing_output", return_value=(False, "帧率不一致")), \
                         mock.patch.object(cf, "probe_video", return_value=cf.VideoInfo("av1", 1280, 720, 24, duration=0.9, frame_count=22)):
                        result = cf.encode_task(slot, task, settings, cf.QueueView(0, 1, 30, 0),
                                                "ffmpeg", False, False, cf.ProcessController())
                    retained = enabled and choice == "keep"
                    self.assertEqual(output.exists(), retained)
                    self.assertEqual(source.read_bytes(), b"original-video" * 10)
                    self.assertFalse(result[1])
                    done = [p for k, p in events if k == "task_done"][-1]
                    self.assertEqual(done["status"], "failed")
                    self.assertEqual(done["retained_output"], retained)
                    reviews = [p for k, p in events if k == "validation_review"]
                    self.assertEqual(len(reviews), int(enabled))
                    if enabled:
                        for pair in ("HEVC → AV1", "1920x1080 → 1280x720", "30 fps → 24 fps", "1.000 秒 → 0.900 秒"):
                            self.assertIn(pair, reviews[0]["difference"])
                    if retained:
                        report = cf.build_compression_report([task], [result], settings, cf.datetime.now(), cf.datetime.now())
                        self.assertIn("用户选择保留", report)
                        self.assertIn("成功：0", report)
                finally:
                    cf.set_event_callback(None)

    def test_waiting_for_decision_can_be_cancelled(self):
        controller = cf.ProcessController()
        task = make_task("cancel-review.mp4")
        received = cf.threading.Event()
        cf.set_event_callback(lambda *args: received.set())
        result = []
        try:
            with mock.patch.object(cf, "describe_validation_difference", return_value="时长不一致"):
                worker = cf.threading.Thread(target=lambda: result.append(cf.request_output_retention(
                    task, make_settings(), "ffprobe", "时长不一致", controller)))
                worker.start()
                self.assertTrue(received.wait(1))
                controller.cancel_event.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(result, [False])
        finally:
            controller.cancel_event.set()
            cf.set_event_callback(None)

    def test_settings_persist_and_build_non_strict_request(self):
        window = cf.CodecFoundryWindow()
        dialog = cf.SettingsDialog(window)
        try:
            self.assertTrue(cf.DEFAULT_PREFERENCES["non_strict_validation"])
            dialog.non_strict_check.setChecked(True)
            with mock.patch.object(window, "_save_preferences", return_value=True):
                window.apply_settings_dialog(dialog)
            self.assertTrue(window.non_strict_validation)
            window.input_list.addItem("D:/source.mp4")
            self.assertIn("--non-strict-validation", window._validate_and_build_args())
            with tempfile.TemporaryDirectory() as folder, \
                 mock.patch.object(cf, "APP_SETTINGS_PATH", Path(folder) / "settings.json"):
                cf._write_preferences_document(window._collect_preferences())
                self.assertTrue(cf.load_app_preferences()["non_strict_validation"])
            dialog._restore_defaults()
            self.assertTrue(dialog.non_strict_check.isChecked())
        finally:
            dialog.close()
            _close_window(window)

    def test_stop_dismisses_open_review(self):
        window = cf.CodecFoundryWindow()
        response = cf.queue.Queue()
        controller = cf.ProcessController()
        try:
            cf.QTimer.singleShot(0, controller.cancel_event.set)
            window._handle_validation_review(dict(
                output="D:/out/stopped.mp4", difference="GPU 解码失败",
                response_queue=response, controller=controller,
            ))
            self.assertEqual(response.get_nowait(), "delete")
            self.assertFalse(window._validation_review_active)
        finally:
            _close_window(window)

    def test_concurrent_reviews_are_serialized_and_card_warns_when_retained(self):
        window = cf.CodecFoundryWindow()
        first, second = cf.queue.Queue(), cf.queue.Queue()
        controller = cf.ProcessController()
        one = dict(output="D:/out/one.mp4", difference="帧率：30 → 24", response_queue=first, controller=controller)
        two = dict(output="D:/out/two.mp4", difference="时长不一致", response_queue=second, controller=controller)
        seen = []

        def choose():
            box = self.app.activeModalWidget()
            seen.append(box.text())
            if len(seen) == 1:
                window._handle_validation_review(two)
                button = next(b for b in box.buttons() if b.text() == "保留输出文件")
                cf.QTimer.singleShot(0, choose)
            else:
                button = next(b for b in box.buttons() if b.text() == "删除输出文件")
            button.click()

        try:
            cf.QTimer.singleShot(0, choose)
            window._handle_validation_review(one)
            self.assertEqual(first.get_nowait(), "keep")
            self.assertEqual(second.get_nowait(), "delete")
            self.assertEqual(len(seen), 2)
            self.assertFalse(window._validation_review_active)
            record = dict(source="D:/src/one.mp4", output=one["output"], filename="one.mp4")
            window._create_task_card(0, record, "waiting")
            window._update_task_card(one["output"], "failed", 0,
                                     dict(retained_output=True, error="校验未通过；用户选择保留"))
            widgets = window.task_widgets[one["output"]]
            self.assertEqual(widgets["status"].text(), "已保留 · 校验未通过")
            self.assertEqual(widgets["action"].text(), "打开")
            self.assertNotIn("校验通过", widgets["after"].text())
        finally:
            _close_window(window)


class ParallelSingleVideoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cf.QApplication.instance() or cf.QApplication([])

    def setUp(self):
        self.gpu = cf.GpuCapability(0, "GPU", 2, frozenset({"hevc"}), frozenset({"h264"}))
        self.settings = make_settings()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.task = cf.VideoTask(root / "source.mp4", root / "result.mp4",
                                 cf.VideoInfo("h264", 1920, 1080, 30, duration=1000, frame_count=30000))
        self.task.source.write_bytes(b"source")
        self.slots = cf.create_slots([self.gpu], "hevc", True)
        cf.assign_slot_cores(self.slots)

    def test_physical_engines_gate_logical_slot_count(self):
        def select(slots, tasks=None, **changes):
            return cf.parallel_video_slots(tasks or [self.task], slots, cf.replace(self.settings, **changes))

        self.assertEqual(len(select(self.slots)), 4)
        self.assertEqual(len(select(cf.create_slots([self.gpu], "hevc", True, "input", 3))), 5)
        one = cf.replace(self.gpu, encoder_engines=1)
        self.assertFalse(select(cf.create_slots([one], "hevc", True)))
        self.assertFalse(select(self.slots, [self.task, make_task("another.mp4")]))
        self.assertFalse(select(self.slots, parallel_single_video=False))
        self.assertFalse(select(self.slots, [cf.replace(self.task, clip_start=3)]))
        self.assertEqual(cf.segment_boundaries(101, 101, 4), [0, 25, 50, 76, 101])

    def test_variable_rate_cuts_use_real_presentation_timestamps(self):
        packets = [{"pts_time": pts} for pts in (7.09, 6.98, 11.94, 12.01)]
        probe = cf.subprocess.CompletedProcess([], 0, json.dumps({
            "format": {"start_time": "2"}, "packets": packets,
        }))
        with mock.patch.object(cf, "run_captured_text", return_value=probe):
            cuts = cf.align_segment_cuts(self.task.source, [0, 5, 10, 15], "ffprobe")
        self.assertEqual([round(cut, 2) for cut in cuts], [0, 4.98, 10.01, 15])

    def test_incompatible_parts_never_reach_muxer(self):
        for last in [("1/30", "other", 7500), ("1/30", "same", 7499)]:
            streams = [("1/30", "same", 7500)] * 3 + [last]
            with (mock.patch.object(cf, "run_ffmpeg", return_value=(0, "")) as run,
                  mock.patch.object(cf, "align_segment_cuts", side_effect=lambda _, cuts, __: cuts),
                  mock.patch.object(cf, "segment_stream_info", side_effect=streams),
                  self.assertRaises(cf.TranscodeError)):
                cf.encode_parallel_video(self.task, self.settings, self.slots, "ffmpeg", "ffprobe",
                                         False, cf.ProcessController(), mock.Mock(), "test")
            self.assertEqual(run.call_count, 4)
            self.assertFalse(self.task.output.exists())

    def test_setting_saved_reset_and_used_for_retries(self):
        window = cf.CodecFoundryWindow()
        dialog = cf.SettingsDialog(window)
        try:
            dialog._restore_defaults()
            self.assertTrue(dialog.parallel_single_check.isChecked())
            self.assertEqual(dialog.parallel_minutes_spin.value(), 3)
            dialog.parallel_minutes_spin.setValue(7)
            dialog.parallel_single_check.setChecked(False)
            self.assertFalse(dialog.parallel_minutes_spin.isEnabled())
            with mock.patch.object(window, "_save_preferences", return_value=True):
                window.apply_settings_dialog(dialog)
            self.assertFalse(window._collect_preferences()["parallel_single_video"])
            args = window._with_encoding_preferences(["video.mp4"])
            self.assertTrue(cf.build_parser().parse_args(args).no_parallel_single_video)
            self.assertFalse(cf._cli_request_can_forward(args))
            window.parallel_single_video = True
            args = window._with_encoding_preferences(args + ["--parallel-threshold-minutes=1"])
            self.assertNotIn("--no-parallel-single-video", args)
            self.assertEqual(cf.build_parser().parse_args(args).parallel_threshold_minutes, 7)
            self.assertEqual(window._collect_preferences()["parallel_threshold_minutes"], 7)
        finally:
            dialog.close()
            _close_window(window)

    def simulate(self, delta, failure=False, cancel=False, added=False, seconds=5):
        scheduler = cf.LiveScheduler(cf.ProcessController())
        tasks = [self.task]
        plan = cf.JobPlan(tasks, [], tasks, self.settings, [self.gpu], None, "hevc", "mp4")
        args = cf.build_parser().parse_args(["--encoder-hyperthread"])
        events = []
        cf.set_event_callback(lambda kind, payload: events.append((kind, payload)))
        self.addCleanup(cf.set_event_callback, None)
        scheduler._append_request_locked(plan, args, fresh=True)
        with mock.patch.object(cf.threading.Thread, "start"):
            scheduler.dispatch()
        commands = []

        def run(command, label, cores, affinity, controller, callback=None, task_key=None, **kwargs):
            commands.append(command)
            if len(commands) == 1:
                callback({"frame": 10})
                self.assertFalse(callback({"frame": 15}))  # 4.99 s, even a slow sample must wait
                if added:
                    scheduler.waiting.append(make_item("added.mp4"))
                if callback({"frame": 10 + delta}):
                    return 1, "stopped for parallel encoding"
            if kwargs.get("group"):
                if cancel:
                    controller.cancel_task(task_key)
                    return 130, "cancelled"
                if failure:
                    return 1, "segment failed"
                callback({"frame": 7500, "finished": True})
            Path(command[-1]).write_bytes(b"out")
            return 0, ""

        with (mock.patch.object(cf, "time") as clock,
              mock.patch.object(cf, "run_ffmpeg", side_effect=run),
              mock.patch.object(cf, "align_segment_cuts", side_effect=lambda _, cuts, __: cuts),
              mock.patch.object(cf, "segment_stream_info", return_value=("1/30", "same", 7500)),
              mock.patch.object(cf, "validate_existing_output", return_value=(True, "ok")) as validate):
            samples = iter((10, 14.99, 10 + seconds))
            clock.monotonic.side_effect = lambda: next(samples, 30)
            clock.perf_counter.side_effect = [100.0, 168.24, 3600.0]
            scheduler._worker_thread(scheduler.slots[0], scheduler.busy[0])
        self.assertFalse(scheduler.busy)
        self.assertEqual(len(scheduler.chunk_results), 1)
        self.assertEqual(scheduler.chunk_results[0][1], not cancel)
        self.assertEqual(validate.call_count, 0 if cancel else 1)
        self.assertEqual(sum(k == "task_done" for k, _ in events), 1)
        self.assertFalse(list(self.task.output.parent.glob("Temp/cf-parts-*")))
        return scheduler, commands, events

    def test_fresh_overwrite_after_four_segments_tracks_single_engine(self):
        scheduler, _, events = self.simulate(833)
        self.assertEqual(len(scheduler.slot_completed), 4)
        window = cf.CodecFoundryWindow()
        self.addCleanup(_close_window, window)
        for kind, payload in events:
            window._handle_backend_event(kind, payload)
        with mock.patch.object(cf, "write_batch_compression_reports", return_value=([], [])):
            scheduler._finalize_chunk()
        cf.set_event_callback(window._handle_backend_event)
        settings = cf.replace(self.settings, parallel_single_video=False, overwrite=True)
        plan = cf.JobPlan([self.task], [], [self.task], settings, [self.gpu], None, "hevc", "mp4")
        args = cf.build_parser().parse_args(["--encoder-hyperthread"])
        scheduler._append_request_locked(plan, args, fresh=True)
        cf.emit_event("task_start", slot_id=0, output=str(self.task.output),
                      equivalent_frames=30000, completed_equivalent_frames=scheduler.completed_work)
        cf.emit_event("task_progress", slot_id=0, progress=0.58, equivalent_fps=100)
        self.assertEqual(window.slot_widgets[0]["queue"].value(), 580)
        self.assertEqual(window.overall_progress.value(), 580)
        self.assertIn("ETA 00:02:06", window.overall_detail.text())
        self.assertEqual(scheduler.completed_count, 0)

    def test_custom_threshold_suppresses_split(self):
        self.settings = cf.replace(self.settings, parallel_threshold_minutes=6)
        _, commands, _ = self.simulate(500)  # 300 seconds
        self.assertEqual(len(commands), 1)

    def test_exact_three_minutes_or_faster_and_new_submissions_stay_single(self):
        for delta, added in ((1000, False), (1100, False), (900, True)):
            with self.subTest(delta=delta, added=added):
                self.task.output.unlink(missing_ok=True)
                scheduler, commands, _ = self.simulate(delta, added=added, seconds=6)
                self.assertEqual(len(commands), 1)
                self.assertEqual(scheduler.slot_completed, {0: (1, 30000)})

    def test_parallel_lifecycle_and_one_report_entry(self):
        scheduler, commands, events = self.simulate(833)
        elapsed = [p["elapsed_seconds"] for k, p in events if k in ("task_verification_start", "task_done")]
        self.assertEqual([round(t, 2) for t in elapsed], [68.24, 68.24])
        self.assertIn("耗时 00:01:08.2", scheduler.chunk_results[0][2])
        self.assertEqual(len(commands), 6)
        self.assertEqual(scheduler.completed_count, 1)
        self.assertEqual(scheduler.slot_completed, {i: (1, 7500) for i in range(4)})
        self.assertEqual(sorted(float(cmd[cmd.index("-ss")+1]) for cmd in commands[1:-1]),
                         [0, 250, 500, 750])
        for cmd in commands[1:-1]:
            self.assertNotIn("0:a?", cmd)
            self.assertNotIn("0:s?", cmd)
        self.assertIn("1:a?", commands[-1])
        self.assertIn("1:s?", commands[-1])
        window = cf.CodecFoundryWindow()
        try:
            for kind, payload in events:
                window._handle_backend_event(kind, payload)
            self.assertEqual(len(window.task_records), 1)
            self.assertEqual(window.session_completed_count, 1)
            key = str(self.task.output)
            self.assertEqual(window.task_widgets[key]["elapsed"].text(), "耗时 00:01:08.2")
            window._update_task_card(key, "waiting", 0)
            self.assertEqual(window.task_widgets[key]["elapsed"].text(), "")
            self.assertFalse(window.active_slot_files)
            for i in range(4):
                self.assertEqual(window.slot_widgets[i]["queue"].value(), 1000)
                self.assertFalse(window.slot_states[i]["active"])
        finally:
            _close_window(window)

    def test_failure_retries_single_and_cancellation_never_retries(self):
        scheduler, commands, events = self.simulate(190, failure=True)
        self.assertIn("segment_reset", [kind for kind, _ in events])
        self.assertEqual(commands[-1], commands[0])
        self.assertEqual(scheduler.slot_completed, {0: (1, 30000)})
        self.task.output.unlink()
        scheduler, commands, _ = self.simulate(190, cancel=True)
        self.assertEqual(commands.count(commands[0]), 1)
        self.assertFalse(scheduler.slot_completed)
        self.assertFalse(self.task.output.exists())


class MultiBackendTests(unittest.TestCase):
    def test_cpu_requires_opt_in_when_no_hardware_is_available(self):
        parser = cf.build_parser()
        self.assertFalse(parser.parse_args([]).allow_cpu)
        self.assertTrue(parser.parse_args(["--allow-cpu"]).allow_cpu)
        with mock.patch.object(cf, "available_ffmpeg_encoders", return_value={"libx265"}) as encoders:
            with self.assertRaisesRegex(cf.NoHardwareEncoder, "允许纯 CPU 编解码"):
                cf.prepare_encoding_devices("ffmpeg", [], "hevc", "auto", False, cf.ProcessController())
            encoders.assert_not_called()
            devices = cf.prepare_encoding_devices("ffmpeg", [], "hevc", "auto", True, cf.ProcessController())
        self.assertEqual([device.backend for device in devices], ["cpu"])

    def test_hardware_switches_and_cpu_warning_in_gui(self):
        app = cf.QApplication.instance() or cf.QApplication([])
        window = cf.CodecFoundryWindow()
        dialog = cf.SettingsDialog(window)
        try:
            dialog._restore_defaults()
            self.assertTrue(all(check.isChecked() for check in dialog.hardware_checks.values()))
            self.assertFalse(dialog.allow_cpu_check.isChecked())
            dialog.hardware_checks["amf"].setChecked(False)
            dialog.allow_cpu_check.setChecked(True)
            with mock.patch.object(window, "_save_preferences", return_value=True):
                window.apply_settings_dialog(dialog)
            args = window._with_encoding_preferences(["sample.mkv", "--backend", "nvenc"])
            self.assertEqual(args, ["sample.mkv", "--disable-backend", "amf", "--allow-cpu"])
            self.assertTrue(window._collect_preferences()["allow_cpu_encoding"])
            with mock.patch.object(window, "_show_no_hardware_warning") as warning:
                window._handle_backend_event("no_hardware_encoder", {"text": "请开启「允许纯 CPU 编解码」"})
            warning.assert_called_once_with("请开启「允许纯 CPU 编解码」")
        finally:
            dialog.close()
            _close_window(window)

    def test_probe_is_authoritative_and_no_nvidia_is_required(self):
        configured = cf.load_gpu_config(ROOT / "gpus.json")
        with mock.patch.object(cf, "detect_nvidia_gpus", side_effect=cf.TranscodeError("missing")), \
             mock.patch.object(cf, "detect_windows_gpu_models", return_value={
                 "amf": "AMD Radeon RX 9070 XT", "qsv": "Intel Arc B580",
             }):
            amd, intel = cf.discover_encoding_devices(configured, "nvidia-smi")
        self.assertIn("av1", amd.encode)
        self.assertIn("hevc", intel.decode)
        with mock.patch.object(cf, "probe_encoder", side_effect=lambda _, gpu, codec: gpu == intel and codec == "av1"), \
             mock.patch.object(cf, "available_ffmpeg_encoders", return_value={"libsvtav1"}):
            devices = cf.prepare_encoding_devices("ffmpeg", [amd, intel], "av1", "auto", True, cf.ProcessController())
        self.assertEqual([gpu.backend for gpu in devices], ["qsv", "cpu"])
        self.assertEqual([slot.gpu.backend for slot in cf.create_slots(devices, "av1")], ["qsv"])

    def test_amf_and_qsv_use_vendor_encode_decode_and_validation_options(self):
        task = make_task("backends.mkv")
        settings = cf.replace(make_settings(), resolution=(1280, 720))
        for backend, vendor in (("amf", "0x1002"), ("qsv", "0x8086")):
            gpu = cf.GpuCapability(1, backend, 1, frozenset({"hevc"}), frozenset({"hevc"}), backend=backend)
            command = cf.build_ffmpeg_command(task, gpu, settings, "ffmpeg", True)
            self.assertEqual(command[command.index("-c:v") + 1], f"hevc_{backend}")
            self.assertIn("scale=1280:720:flags=lanczos", command[command.index("-vf") + 1])
            self.assertNotIn("-rc-lookahead", command)
            validation = cf.build_validation_decode_command(task.output, "ffmpeg", gpu.index, gpu)
            self.assertIn(f"d3d11va=cf_d3d:,vendor_id={vendor}", validation)
            self.assertIn("-xerror", validation)
            self.assertIn("d3d11", validation)

    def test_retry_order_codec_and_cancel(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as folder:
                task = cf.replace(make_task("retry.mp4"), output=Path(folder) / "output.mp4")
                devices = [
                    cf.GpuCapability(i, backend, 1, frozenset({"hevc"}),
                                     frozenset({"hevc"}) if backend == "amf" else frozenset(),
                                     backend=backend)
                    for i, backend in enumerate(("amf", "qsv", "cpu"))
                ]
                controller = cf.ProcessController()
                attempted = []

                def run(command, *_args):
                    attempted.append((command[command.index("-c:v") + 1], "-hwaccel" in command))
                    if cancel:
                        controller.cancel_event.set()
                    return (0, "") if attempted[-1][0] == "libx265" else (1, "encoder failed")

                with mock.patch.object(cf, "run_ffmpeg", side_effect=run), \
                     mock.patch.object(cf, "validate_existing_output", return_value=(True, "verified")) as validate:
                    result = cf.encode_task(cf.EncoderSlot(devices[0], 0), task, make_settings(),
                                            cf.QueueView(0, 1, 30, 0), "ffmpeg", False, True,
                                            controller, validation_gpus=devices)
                if cancel:
                    self.assertEqual(attempted, [("hevc_amf", True)])
                    self.assertFalse(result[1])
                    validate.assert_not_called()
                else:
                    self.assertEqual(attempted, [("hevc_amf", True), ("hevc_amf", False),
                                                 ("hevc_qsv", False), ("libx265", False)])
                    self.assertTrue(result[1])
                    self.assertEqual(validate.call_args.args[9][0].backend, "cpu")


if __name__ == "__main__":
    unittest.main()
