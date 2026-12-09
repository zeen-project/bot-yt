import ast
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


def load_functions(names):
    tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {"json": json, "subprocess": subprocess}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(BOT_SOURCE), "exec"), namespace)
    return namespace


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are required")
class TelegramVideoCompatibilityTest(unittest.TestCase):
    def test_download_video_is_transcoded_to_h264_aac_mp4(self):
        namespace = load_functions({
            "run_cmd",
            "make_telegram_compatible_video",
            "is_telegram_compatible_video",
            "prepare_telegram_video",
        })
        self.assertIn("prepare_telegram_video", namespace)

        with tempfile.TemporaryDirectory() as work_dir:
            source = Path(work_dir) / "source.mkv"
            output = Path(work_dir) / "telegram_compatible.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=24:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(source),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            namespace["prepare_telegram_video"](str(source), str(output))

            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries",
                    "stream=codec_type,codec_name,pix_fmt", "-of", "json", str(output),
                ],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            streams = json.loads(probe.stdout)["streams"]
            video = next(stream for stream in streams if stream["codec_type"] == "video")
            audio = next(stream for stream in streams if stream["codec_type"] == "audio")

            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual(video["pix_fmt"], "yuv420p")
            self.assertEqual(audio["codec_name"], "aac")
            self.assertTrue(output.is_file())


    def test_compatible_h264_aac_mp4_is_reused_without_transcoding(self):
        namespace = load_functions({
            "run_cmd",
            "make_telegram_compatible_video",
            "is_telegram_compatible_video",
            "prepare_telegram_video",
        })
        self.assertIn("prepare_telegram_video", namespace)

        with tempfile.TemporaryDirectory() as work_dir:
            source = Path(work_dir) / "source_compatible.mp4"
            output = Path(work_dir) / "transcoded.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=green:s=320x240:r=24:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-movflags", "+faststart", "-shortest", str(source),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            result = namespace["prepare_telegram_video"](str(source), str(output))

            self.assertEqual(result, str(source))
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
