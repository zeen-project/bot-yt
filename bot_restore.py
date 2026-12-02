"""Safe, staged restore handling for bot-owned backup ZIP files."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import zipfile


MAX_RESTORE_FILES = 5000
MAX_RESTORE_FILE_BYTES = 2 * 1024**3
MAX_RESTORE_TOTAL_BYTES = 4 * 1024**3
STAGE_PREFIX = ".restore_stage_"
ROLLBACK_PREFIX = ".restore_rollback_"

ROOT_FILES = {
    ".env",
    "cookies.txt",
    "bot_config.json",
    "channels.json",
    "pending_comments.json",
    "quota_usage.json",
    "token.json",
    "token.json.bak",
}


class RestoreArchiveError(ValueError):
    """The uploaded backup is invalid or unsafe to restore."""


@dataclass(frozen=True)
class RestorePlan:
    base_dir: str
    stage_dir: str
    files: tuple[str, ...]
    ignored: tuple[str, ...]
    total_bytes: int


def _safe_member_parts(info):
    name = info.filename
    if not name or "\x00" in name or "\\" in name:
        raise RestoreArchiveError("Arsip berisi nama file yang tidak aman.")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise RestoreArchiveError("Arsip berisi path absolut.")

    clean = name.rstrip("/") if info.is_dir() else name
    parts = clean.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RestoreArchiveError("Arsip berisi path traversal.")
    if parts and parts[0] == "backup-bot-yt":
        parts = parts[1:]
    return parts


def _is_allowed_file(parts):
    if not parts:
        return False
    if len(parts) == 1:
        name = parts[0]
        return (
            name in ROOT_FILES
            or (name.startswith("client_secret") and name.endswith(".json"))
        )
    return parts[0] in ("assets", "tokens")


def _is_secret_path(relative_path):
    first = relative_path.split("/", 1)[0]
    return (
        relative_path == "cookies.txt"
        or relative_path == "token.json"
        or relative_path == "token.json.bak"
        or relative_path.startswith("tokens/")
        or relative_path.startswith("client_secret")
        or first == ".env"
    )


def _validate_member_type(info):
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    allowed_type = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
    if file_type not in (0, allowed_type):
        raise RestoreArchiveError("Arsip berisi link atau tipe file khusus yang ditolak.")


def prepare_restore_archive(archive_path, base_dir):
    """Validate and stage an allowlisted backup ZIP without changing live files."""
    root = Path(base_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=root)).resolve()
    files = []
    ignored = []
    seen = set()
    total_bytes = 0

    try:
        if not zipfile.is_zipfile(archive_path):
            raise RestoreArchiveError("File bukan arsip ZIP yang valid.")
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_RESTORE_FILES:
                raise RestoreArchiveError("Arsip berisi terlalu banyak entri.")

            for info in infos:
                _validate_member_type(info)
                parts = _safe_member_parts(info)
                if not parts or info.is_dir():
                    continue
                relative_path = "/".join(parts)

                if not _is_allowed_file(parts):
                    raise RestoreArchiveError("Arsip memuat file di luar daftar data backup bot.")
                if relative_path in seen:
                    raise RestoreArchiveError("Arsip memiliki nama file duplikat.")
                if info.file_size < 0 or info.file_size > MAX_RESTORE_FILE_BYTES:
                    raise RestoreArchiveError("Ukuran salah satu file melewati batas restore.")
                total_bytes += info.file_size
                if total_bytes > MAX_RESTORE_TOTAL_BYTES:
                    raise RestoreArchiveError("Ukuran total hasil ekstrak melewati batas restore.")

                seen.add(relative_path)
                destination = stage.joinpath(*parts)
                if not destination.resolve().is_relative_to(stage):
                    raise RestoreArchiveError("Path arsip keluar dari folder staging.")
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                written = 0
                with archive.open(info, "r") as source, destination.open("xb") as target:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size or written > MAX_RESTORE_FILE_BYTES:
                            raise RestoreArchiveError("Ukuran file hasil ekstrak tidak sesuai arsip.")
                        target.write(chunk)
                if written != info.file_size:
                    raise RestoreArchiveError("Ukuran file hasil ekstrak tidak sesuai arsip.")
                os.chmod(destination, 0o600)

                if relative_path.endswith(".json") and (parts[0] == "tokens" or len(parts) == 1):
                    try:
                        with destination.open("r", encoding="utf-8") as json_file:
                            json.load(json_file)
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise RestoreArchiveError("Arsip memuat file JSON yang rusak.") from exc
                files.append(relative_path)

        if not files:
            raise RestoreArchiveError("Tidak ada file backup yang bisa dipulihkan di arsip.")
        return RestorePlan(
            base_dir=str(root),
            stage_dir=str(stage),
            files=tuple(files),
            ignored=tuple(ignored),
            total_bytes=total_bytes,
        )
    except RestoreArchiveError:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise RestoreArchiveError("Arsip tidak bisa dibaca atau diekstrak.") from exc


def apply_restore_plan(plan, base_dir):
    """Overlay staged files transactionally; files absent from the ZIP remain untouched."""
    root = Path(base_dir).resolve()
    stage = Path(plan.stage_dir).resolve()
    if root != Path(plan.base_dir).resolve() or stage.parent != root or not stage.name.startswith(STAGE_PREFIX):
        raise RestoreArchiveError("Restore plan tidak valid.")
    if not stage.is_dir():
        raise RestoreArchiveError("Data staging restore sudah tidak tersedia.")

    rollback = Path(tempfile.mkdtemp(prefix=ROLLBACK_PREFIX, dir=root)).resolve()
    changed = []
    try:
        for relative_path in plan.files:
            parts = relative_path.split("/")
            if any(part in ("", ".", "..") for part in parts) or not _is_allowed_file(parts):
                raise RestoreArchiveError("Restore plan berisi path yang tidak diizinkan.")

            source = stage.joinpath(*parts)
            if not source.resolve().is_relative_to(stage) or not source.is_file():
                raise RestoreArchiveError("File staging restore tidak valid.")
            destination = root.joinpath(*parts)
            parent = destination.parent
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not parent.resolve().is_relative_to(root):
                raise RestoreArchiveError("Folder tujuan keluar dari direktori bot.")
            if destination.exists() and destination.is_dir():
                raise RestoreArchiveError("Tujuan restore bertabrakan dengan folder.")

            backup = None
            if os.path.lexists(destination):
                backup = rollback.joinpath(*parts)
                backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(destination, backup)
            changed.append((destination, backup))
            os.replace(source, destination)
            os.chmod(destination, 0o600)

        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(rollback, ignore_errors=True)
        return len(plan.files)
    except Exception as exc:
        for destination, backup in reversed(changed):
            try:
                if os.path.lexists(destination):
                    if destination.is_dir() and not destination.is_symlink():
                        shutil.rmtree(destination)
                    else:
                        destination.unlink()
                if backup is not None and os.path.lexists(backup):
                    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    os.replace(backup, destination)
            except OSError:
                pass
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(rollback, ignore_errors=True)
        if isinstance(exc, RestoreArchiveError):
            raise
        raise RestoreArchiveError("Restore gagal; file sebelumnya telah dipulihkan sebisa mungkin.") from exc


def discard_restore_plan(plan):
    """Remove an uncommitted staging directory for a cancelled/expired restore."""
    try:
        root = Path(plan.base_dir).resolve()
        stage = Path(plan.stage_dir).resolve()
        if stage.parent == root and stage.name.startswith(STAGE_PREFIX):
            shutil.rmtree(stage, ignore_errors=True)
    except (OSError, AttributeError, TypeError):
        pass
