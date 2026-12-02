import importlib
import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path


class RestoreArchiveTest(unittest.TestCase):
    def load_restore_module(self):
        try:
            return importlib.import_module("bot_restore")
        except ModuleNotFoundError:
            self.fail("restore archive helper is not implemented yet")

    def test_restore_overlays_allowed_files_and_restores_env(self):
        restore = self.load_restore_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "bot-yt"
            root.mkdir()
            (root / "keep.txt").write_text("keep", encoding="utf-8")
            (root / ".env").write_text("current-secret", encoding="utf-8")
            archive = Path(temp_dir) / "restore.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("backup-bot-yt/bot_config.json", json.dumps({"restored": True}))
                zf.writestr("backup-bot-yt/assets/channel/intro.mp4", b"asset-bytes")
                zf.writestr("backup-bot-yt/tokens/channel.json", json.dumps({"refresh_token": "fixture"}))
                zf.writestr("backup-bot-yt/.env", "old-secret")

            plan = restore.prepare_restore_archive(archive, root)
            try:
                self.assertNotIn(".env", plan.ignored)
                self.assertIn(".env", plan.files)
                self.assertEqual(restore.apply_restore_plan(plan, root), 4)
            finally:
                restore.discard_restore_plan(plan)

            self.assertEqual(stat.S_IMODE((root / "tokens/channel.json").stat().st_mode), 0o600)
            self.assertEqual(json.loads((root / "bot_config.json").read_text()), {"restored": True})
            self.assertEqual((root / "assets/channel/intro.mp4").read_bytes(), b"asset-bytes")
            self.assertEqual(json.loads((root / "tokens/channel.json").read_text()), {"refresh_token": "fixture"})
            self.assertEqual((root / "keep.txt").read_text(), "keep")
            self.assertEqual((root / ".env").read_text(), "old-secret")

    def test_restore_rejects_path_traversal(self):
        restore = self.load_restore_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "bot-yt"
            root.mkdir()
            archive = Path(temp_dir) / "restore.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("backup-bot-yt/../../escaped.txt", "nope")

            with self.assertRaises(restore.RestoreArchiveError):
                restore.prepare_restore_archive(archive, root)
            self.assertFalse((Path(temp_dir) / "escaped.txt").exists())

    def test_restore_rejects_files_outside_backup_allowlist(self):
        restore = self.load_restore_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "bot-yt"
            root.mkdir()
            archive = Path(temp_dir) / "restore.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("backup-bot-yt/bot_yt.py", "# unexpected code")

            with self.assertRaises(restore.RestoreArchiveError):
                restore.prepare_restore_archive(archive, root)
            self.assertFalse((root / "bot_yt.py").exists())


if __name__ == "__main__":
    unittest.main()
