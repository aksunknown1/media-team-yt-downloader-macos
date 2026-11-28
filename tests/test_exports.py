"""Regressions for keeping a source safe during a multi-format export."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from src import converter, exports
from src.downloader import DownloadEvents, Downloader


class ExportTests(unittest.TestCase):
    def test_ffprobe_can_return_no_stdout(self):
        result = subprocess.CompletedProcess(["ffprobe"], 0, stdout=None)
        with (patch("src.converter.get_ffprobe_path", return_value="ffprobe"),
              patch("src.converter.subprocess.run", return_value=result) as run):
            self.assertFalse(converter.is_premiere_mp4("clip.mp4"))
            self.assertIsNone(converter.probe_duration("clip.mp4"))
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_failed_last_output_keeps_source_and_publishes_nothing(self):
        with TemporaryDirectory() as folder:
            source = Path(folder, "video.mp4")
            source.write_bytes(b"original")

            def encode(_cmd, filename, *_args):
                if filename.endswith(".3g2"):
                    raise RuntimeError("encoder failed")
                Path(filename).write_bytes(b"first output")

            with (patch("src.converter.is_premiere_mp4", return_value=True),
                  patch("src.converter.probe_duration", return_value=1.0),
                  patch("src.converter._run_ffmpeg", side_effect=encode)):
                with self.assertRaisesRegex(RuntimeError, "encoder failed"):
                    exports.export_outputs(source, exports.MODES[exports.ALL],
                                           None, True, lambda *_: None, Event())

            self.assertEqual(list(Path(folder).iterdir()), [source])
            self.assertEqual(source.read_bytes(), b"original")

    def test_compatible_source_remains_as_requested_mp4(self):
        with TemporaryDirectory() as folder:
            source = Path(folder, "video.mp4")
            source.write_bytes(b"compatible")
            with patch("src.converter.is_premiere_mp4", return_value=True):
                result = exports.export_outputs(source, ("mp4",), None, True,
                                                lambda *_: None, Event())
            self.assertEqual(result, [str(source)])
            self.assertEqual(source.read_bytes(), b"compatible")


    def test_next_audio_download_can_finish_before_its_export_turn(self):
        requests = []
        export_called = Event()
        download_done = Event()
        events = []

        def emit(event):
            events.append(event["type"])
            if event["type"] == DownloadEvents.CONVERSION_WAITING:
                requests.append(event["ready"])
                download_done.set()

        def export(source, *_, conversion_slot, **_kwargs):
            with conversion_slot("CPU"):
                export_called.set()
            return [source]

        with TemporaryDirectory() as folder:
            source = Path(folder, "audio.webm")
            source.touch()
            downloader = Downloader(emit, output_formats=("mp3",), schedule_conversion=True)
            target = downloader.download_video_premiere_ready
            worker = Thread(target=target, args=("https://youtu.be/example", folder, None, True))
            with (patch("src.ytdlp_engine.find_exe", return_value="yt-dlp"),
                  patch("src.ytdlp_engine.download", return_value=(str(source), {})) as download,
                  patch("src.exports.export_outputs", side_effect=export)):
                try:
                    worker.start()
                    self.assertTrue(download_done.wait(2))
                    self.assertFalse(export_called.is_set())
                finally:
                    if requests:
                        requests[0].set()
                    else:
                        downloader.cancel()
                    worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(download.call_args.args[2], "bestaudio/best")
            self.assertFalse(download.call_args.kwargs["is_audio"])
            self.assertTrue(export_called.is_set())
            self.assertEqual(events[-1], DownloadEvents.FINISHED)


    def test_premiere_compatible_download_never_requests_a_conversion_slot(self):
        events = []
        with TemporaryDirectory() as folder:
            source = Path(folder, "already-ready.mp4")
            source.touch()
            with (patch("src.ytdlp_engine.find_exe", return_value="yt-dlp"),
                  patch("src.ytdlp_engine.download", return_value=(str(source), {})),
                  patch("src.converter.is_premiere_mp4", return_value=True)):
                downloader = Downloader(events.append, output_formats=("mp4",),
                                        schedule_conversion=True)
                downloader.download_video_premiere_ready(
                    "https://youtu.be/example", folder, 1080, delete_original=True)
            self.assertTrue(source.exists())
        kinds = [event["type"] for event in events]
        self.assertNotIn(DownloadEvents.CONVERSION_WAITING, kinds)
        self.assertIn(DownloadEvents.CONVERSION_SKIPPED, kinds)
        self.assertEqual(kinds[-1], DownloadEvents.FINISHED)


    def test_videotoolbox_fallback_releases_gpu_before_requesting_cpu(self):
        calls = []

        @contextmanager
        def slot(lane):
            calls.append(("start", lane))
            try:
                yield
            finally:
                calls.append(("end", lane))

        def encode(cmd, *_):
            if "h264_videotoolbox" in cmd:
                raise RuntimeError("no GPU")

        with (patch("src.converter.probe_duration", return_value=1),
              patch("src.converter.is_videotoolbox_available", return_value=True),
              patch("src.converter.get_ffmpeg_path", return_value="ffmpeg"),
              patch("src.converter._run_ffmpeg", side_effect=encode)):
            converter.encode_premiere("input.mp4", "output.mp4", None, Event(),
                                      conversion_slot=slot)
        self.assertEqual(calls, [("start", "GPU"), ("end", "GPU"),
                                 ("start", "CPU"), ("end", "CPU")])
