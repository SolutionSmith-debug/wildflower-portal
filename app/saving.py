"""One zip with everything in it: a backup going out, or a setup folder coming in."""

from __future__ import annotations

import io
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from app import db, loading
from app.actors import Actor, Problem, require
from app.config import Config

FOLDERS = ("email", "photos", "resources", "receipts")
SIGN_INS = ("sessions", "login_links", "enroll_links", "assistant_tokens", "challenges")
MOST_FILES, MOST_BYTES = 200, 40 * 1024 * 1024


def backup(settings: Config, folder: Path) -> Path:
    """The database, photos and shared files. Safe while the server runs."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"portal-{datetime.now():%Y%m%d-%H%M%S}.zip"
    copy = folder / f".{target.stem}.db"
    source, snapshot = sqlite3.connect(settings.db_path), sqlite3.connect(copy)
    try:
        source.backup(snapshot)
        # A backup copied somewhere else shouldn't carry anyone's way in.
        snapshot.execute("PRAGMA journal_mode = DELETE")
        for table in SIGN_INS:
            snapshot.execute(f"DELETE FROM {table}")
        snapshot.commit()
        snapshot.execute("VACUUM")
        snapshot.close()
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(copy, "portal.db")
            for path in _extras(settings.data_dir):
                archive.write(path, path.relative_to(settings.data_dir).as_posix())
    finally:
        source.close()
        copy.unlink(missing_ok=True)
    target.chmod(0o600)
    return target


def _extras(data_dir: Path) -> list[Path]:
    found = [data_dir / "logo.png", *(p for f in FOLDERS for p in (data_dir / f).glob("*"))]
    return [path for path in found if path.is_file()]


def load_setup(conn: db.Conn, actor: Actor, settings: Config, content: bytes) -> str:
    """Load a zipped setup folder, the same as `manage setup`. Only for an empty portal."""
    require(actor, "manage")
    with tempfile.TemporaryDirectory() as place:
        folder = Path(place)
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                _unpack(archive, folder)
            return loading.load(conn, _inside(folder), settings.data_dir)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
            raise Problem("That isn’t a zip file we can open.") from error
        except (KeyError, TypeError, OSError, ValueError) as error:
            if isinstance(error, Problem):
                raise
            raise Problem(f"Something in that setup file isn’t right: {error}") from error


def _unpack(archive: zipfile.ZipFile, folder: Path) -> None:
    files = [item for item in archive.infolist() if not item.is_dir()]
    if len(files) > MOST_FILES or sum(item.file_size for item in files) > MOST_BYTES:
        raise Problem("That file is too big to be a setup file.")
    for item in files:
        if folder.resolve() not in (folder / item.filename).resolve().parents:
            raise Problem(f"This isn’t a setup file: it has {item.filename}.")
    archive.extractall(folder)


def _inside(folder: Path) -> Path:
    """Zipping a folder on a Mac puts everything one level down, beside a folder of its own."""
    for place in (folder, *(path for path in sorted(folder.iterdir()) if path.is_dir())):
        if (place / "setup.json").is_file():
            return place
    raise Problem("There’s no setup.json in that file.")
