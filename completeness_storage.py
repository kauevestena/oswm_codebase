"""Store completeness history within the per-file publication budget."""

import gzip
import hashlib
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile


DATA_BUDGET_BYTES = 80 * 1024 * 1024
PART_BYTES = 32 * 1024 * 1024
ARCHIVE_FORMAT = "oswm-completeness-gzip-v1"
HISTORY_DIR = "history"


def load_completeness(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if data.get("format") != ARCHIVE_FORMAT:
        return data

    archive, parts = data["archive"], data["parts"]
    if not re.fullmatch("[0-9a-f]{64}", archive) or type(parts) is not int or parts < 1:
        raise ValueError(f"Invalid completeness history index: {path}")
    history = path.parent / HISTORY_DIR / archive
    with TemporaryFile() as compressed:
        for number in range(parts):
            with (history / f"{number:06d}.bin").open("rb") as part:
                shutil.copyfileobj(part, compressed)
        compressed.seek(0)
        with gzip.GzipFile(fileobj=compressed) as stream:
            return json.load(stream)


def save_completeness(path: Path, data: dict) -> None:
    """Keep the legacy JSON layout until a lossless archive is needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    history = path.parent / HISTORY_DIR
    archive = None
    with TemporaryDirectory(dir=path.parent) as scratch:
        temporary = Path(scratch)
        document = temporary / path.name
        with document.open("w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))

        if document.stat().st_size > DATA_BUDGET_BYTES:
            with TemporaryFile(dir=temporary) as compressed:
                with document.open("rb") as source, gzip.GzipFile(
                    fileobj=compressed, mode="wb", mtime=0
                ) as stream:
                    shutil.copyfileobj(source, stream)
                compressed.seek(0)
                archive = hashlib.file_digest(compressed, "sha256").hexdigest()
                compressed.seek(0)

                staged_parts = temporary / "parts"
                staged_parts.mkdir()
                parts = 0
                while block := compressed.read(PART_BYTES):
                    (staged_parts / f"{parts:06d}.bin").write_bytes(block)
                    parts += 1
                history.mkdir(exist_ok=True)
                if not (history / archive).exists():
                    staged_parts.rename(history / archive)

            document.write_text(json.dumps({
                "format": ARCHIVE_FORMAT,
                "archive": archive,
                "parts": parts,
            }), encoding="utf-8")

        document.replace(path)

    if history.is_dir():
        for generation in history.iterdir():
            if generation.is_dir() and generation.name != archive:
                shutil.rmtree(generation)
        if archive is None:
            history.rmdir()
