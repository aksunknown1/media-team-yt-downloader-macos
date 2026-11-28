"""Core (non-GUI) regression tests.

Run with:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src import metadata, utils
from src.converter import (
    build_premiere_format_selector,
    _build_mobile_ffmpeg_command,
)
from src.downloader import Downloader
from src.ytdlp_engine import _make_progress_parser, _US


class UrlTests(unittest.TestCase):
    def test_common_video_urls(self):
        for url in (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/live/dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
        ):
            self.assertTrue(utils.is_valid_youtube_url(url), url)

    def test_non_youtube_rejected(self):
        for url in ("", "not a url", "https://vimeo.com/123"):
            self.assertFalse(utils.is_valid_youtube_url(url), url)

    def test_playlist_detection(self):
        self.assertTrue(utils.is_playlist_url(
            "https://www.youtube.com/playlist?list=PL123"))
        self.assertFalse(utils.is_playlist_url(
            "https://www.youtube.com/watch?v=abc&playlist=foo"))
        self.assertFalse(utils.is_playlist_url(
            "https://www.youtube.com/watch?v=abc"))

    def test_clean_url_keeps_only_useful_params(self):
        cleaned = utils.clean_youtube_url(
            "https://www.youtube.com/watch?v=abc&list=PL1&start_radio=1&pp=x")
        self.assertEqual(
            cleaned, "https://www.youtube.com/watch?v=abc&list=PL1")


class FormatTests(unittest.TestCase):
    def test_curate_formats_orders_and_keeps_audio(self):
        formats = metadata.curate_formats([
            {"vcodec": "avc1", "height": 1080, "filesize": 10},
            {"vcodec": "avc1", "height": 480, "filesize": 5},
            {"vcodec": "none", "filesize": 2},
        ])
        labels = [f.label for f in formats]
        self.assertEqual(labels[0], "Best available")
        self.assertIn("1080p", labels)
        self.assertIn("480p", labels)
        self.assertEqual(labels[-1], "Audio only (MP3)")

    def test_premiere_selector_caps(self):
        self.assertIn("height<=1080", build_premiere_format_selector(1080))
        self.assertIn("height<=2160", build_premiere_format_selector(2160))
        self.assertEqual(build_premiere_format_selector(None),
                         "bestvideo+bestaudio/best")

    def test_3gp_command_profile(self):
        with patch("src.converter.get_ffmpeg_path", return_value="ffmpeg"):
            cmd = _build_mobile_ffmpeg_command("in.mp4", "out.3g2")
        joined = " ".join(cmd)
        for expected in (
            "-f 3g2", "-brand mp42", "-c:v mpeg4", "-vtag mp4v",
            "-level 3", "-b:v 384k", "-r 24",
            "scale=320:240", "-c:a libopencore_amrnb", "-b:a 12.2k",
        ):
            self.assertIn(expected, joined)


class DownloaderTests(unittest.TestCase):
    def test_filename_templates(self):
        expected = os.path.join(r"C:\videos", "%(title)s.%(ext)s")
        self.assertEqual(Downloader._single_outtmpl(r"C:\videos"), expected)
        self.assertEqual(
            Downloader._playlist_outtmpl(r"C:\videos", 7), expected)

    def test_progress_parser_tagged_line(self):
        events = []
        parse = _make_progress_parser(
            lambda *args: events.append(args))
        line = _US.join([
            "DLPRG", "50", "100", "NA", "1024", "10",
        ])
        parse(line)
        self.assertEqual(len(events), 1)
        fraction, speed, eta, downloaded, total = events[0]
        self.assertAlmostEqual(fraction, 0.5)
        self.assertEqual(speed, 1024)
        self.assertEqual(eta, 10)
        self.assertEqual(downloaded, 50)
        self.assertEqual(total, 100)

    def test_progress_parser_human_line(self):
        events = []
        parse = _make_progress_parser(lambda *args: events.append(args))
        parse("[download]  50.0% of 10.00MiB at 1.00MiB/s ETA 00:10")
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0][0], 0.5)


class ThumbnailTests(unittest.TestCase):
    def test_entry_thumbnail_uses_mqdefault(self):
        url = metadata._entry_thumbnail({"id": "dQw4w9WgXcQ"}, "")
        self.assertEqual(
            url, "https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg")


class UtilityTests(unittest.TestCase):
    def test_open_folder_opens_exact_output_directory_in_finder(self):
        with tempfile.TemporaryDirectory(prefix="My videos ") as directory:
            with patch("subprocess.Popen") as launch:
                utils.open_folder(directory)
            launch.assert_called_once_with(["/usr/bin/open", directory])

    def test_sanitize_folder_name(self):
        self.assertEqual(utils.sanitize_folder_name('a/b:c*?"<>|'),
                         "a_b_c______")
        self.assertEqual(utils.sanitize_folder_name("..."), "playlist")
        self.assertEqual(utils.sanitize_folder_name(""), "playlist")
        self.assertEqual(utils.sanitize_folder_name("CON"), "_CON")

    def test_format_helpers(self):
        self.assertEqual(utils.format_bytes(0), "0 B")
        self.assertEqual(utils.format_bytes(1536), "1.5 KB")
        self.assertEqual(utils.format_speed(0), "0 B/s")
        self.assertEqual(utils.format_eta_clock(0), "--:--")

    def test_default_download_dir_exists(self):
        self.assertTrue(os.path.isdir(utils.default_download_dir()))


class ParallelTests(unittest.TestCase):
    def test_run_entries_parallel_limit(self):
        downloader = Downloader(event_callback=lambda event: None)
        seen = []
        lock = threading.Lock()
        state = {"current": 0, "max": 0}

        def task(sequence, entry):
            with lock:
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
            time.sleep(0.08)
            with lock:
                seen.append(sequence)
                state["current"] -= 1

        downloader._run_entries([1, 2, 3, 4, 5], 3, task)
        self.assertEqual(sorted(seen), [1, 2, 3, 4, 5])
        self.assertGreaterEqual(state["max"], 2)
        self.assertLessEqual(state["max"], 3)

    def test_parallel_progress_aggregates(self):
        events = []
        downloader = Downloader(event_callback=events.append)
        downloader._begin_parallel(2, 2)
        downloader._parallel_progress(1, 1.0, 100, 5, 10, 20)
        parallel_events = [e for e in events if e.get("parallel")]
        self.assertTrue(parallel_events)
        self.assertAlmostEqual(parallel_events[-1]["progress"], 0.5)
        self.assertEqual(parallel_events[-1]["active"], 2)

    def test_engine_playlist_parallel_downloads_all(self):
        entries = [type("E", (), {"index": i, "url": f"u{i}",
                                  "title": f"V{i}"})()
                   for i in range(1, 7)]
        events = []
        lock = threading.Lock()
        state = {"current": 0, "max": 0}

        def fake_download(url, dest, selector, **kwargs):
            with lock:
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
            time.sleep(0.08)
            with lock:
                state["current"] -= 1
            return os.path.join(dest, "file.mp4"), {"title": "V"}

        downloader = Downloader(event_callback=events.append)
        with patch("src.downloader.ytdlp_engine.find_exe",
                   return_value="fake"), \
             patch("src.downloader.ytdlp_engine.download",
                   side_effect=fake_download):
            downloader.download_playlist_with_selection(
                entries, tempfile.gettempdir(), "best", False, parallel=3)
        done = [e for e in events if e["type"] == "video_done"]
        self.assertEqual(len(done), 6)
        self.assertGreaterEqual(state["max"], 2)
        self.assertLessEqual(state["max"], 3)


if __name__ == "__main__":
    unittest.main()
