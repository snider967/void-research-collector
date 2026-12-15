"""Verified local backups and safe restore.

A backup is one portable ZIP file in the data folder's `backups` folder,
outside the app bundle. It holds a consistent copy of the database, made with
SQLite's online backup API, and a manifest with the copy's SHA-256 hash,
schema version, app version and record counts. A backup is only listed as
made after the copy passes SQLite's integrity and foreign key checks and the
finished ZIP has been read back and its hash matches.

Restore never overwrites the current data without a copy: it first makes a
"before restore" backup, prepares the restored database next to the current
one, upgrades it if it is older, keeps the research ID counters at their
highest value so no ID is reused, checks it, and only then swaps it in with
an atomic rename. If any step fails, the current database is untouched.

Retention: backups you make are kept until you delete them. Of the automatic
daily backups, the newest 14 are kept, then the newest of each of the 8 most
recent weeks and the 12 most recent months that have one. The rule counts
backups, not days, on purpose: it never keeps less than 14 days' worth, and
keeps a longer span when the app is not opened every day. The newest 5 copies made before an app update and the newest 5
made before a restore are kept. Pruning only runs after a new backup has been
verified, so the last good backup is never removed by a failure.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import zipfile

from . import __version__

FORMAT = "research-collector-backup"
DATABASE_MEMBER = "research.sqlite3"
MANIFEST_MEMBER = "manifest.json"
KINDS = {
    "manual": "Made by you",
    "daily": "Automatic daily backup",
    "pre_upgrade": "Before an app update",
    "pre_restore": "Before a restore",
}
AUTOMATIC = ("daily", "pre_upgrade", "pre_restore")
OWN_NAME = re.compile(r"research-(\d{8}T\d{12}Z)-(manual|daily|pre_upgrade|pre_restore)\.zip")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()-]{0,150}\.zip")
MAX_MANIFEST_BYTES = 65_536
MAX_DATABASE_BYTES = 8 * 1024**3
MAX_RATIO = 200  # a database compresses well, but not this well: refuse likely ZIP bombs
CHUNK = 1024 * 1024

# Held while a backup or restore runs, so the scheduled pass never writes
# during a database swap.
MAINTENANCE = threading.RLock()


class BackupError(Exception):
    """A plain-language reason the backup or restore did not happen."""


@dataclass
class BackupInfo:
    name: str
    path: Path
    kind: str
    created_at: str
    app_version: str
    schema_version: int
    database_sha256: str
    database_bytes: int
    file_bytes: int
    counts: dict = field(default_factory=dict)
    note: str = ""
    problem: str | None = None

    @property
    def label(self) -> str:
        return KINDS.get(self.kind, "Copied into the backups folder")

    @property
    def deletable(self) -> bool:
        return self.kind not in AUTOMATIC


def backups_dir(database: Path) -> Path:
    return database.parent / "backups"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _check_database(path: Path) -> int:
    """Run SQLite's checks on a copy and return its schema version."""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("The database copy failed SQLite's integrity check.")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupError("The database copy has broken links between records.")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError as error:
        raise BackupError("The file is not a readable Research Collector database.") from error
    if not {"projects", "articles"} <= tables:
        raise BackupError("The file is not a Research Collector database.")
    return version


def record_counts(path: Path) -> dict:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

        def count(table: str, where: str = "") -> int:
            if table not in tables:
                return 0
            try:
                return connection.execute(f"SELECT COUNT(*) FROM {table} {where}").fetchone()[0]
            except sqlite3.OperationalError:  # an older schema without that column
                if table == "articles":
                    # Before schema 3 the only article was the app's built-in practice
                    # record (schema 3 marks it foundation_demo), so it is not counted.
                    return 0
                return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        return {
            "articles": count("articles", "WHERE origin != 'foundation_demo'"),
            "screening_decisions": count("screening_events"),
            "research_ids": count("research_ids"),
            "notes": count("screening_notes"),
            "snapshots": count("corpus_snapshots"),
        }


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _free_space_check(directory: Path, needed: int) -> None:
    free = shutil.disk_usage(directory).free
    if free < needed * 2 + 50 * 1024**2:
        raise BackupError(
            f"There is not enough free disk space for a backup ({free // 1024**2} MB free). "
            "Free some space on the Mac, then try again."
        )


def create_backup(database: Path, kind: str = "manual", *, note: str = "", now: datetime | None = None) -> BackupInfo:
    if kind not in KINDS:
        raise ValueError(f"unknown backup kind {kind}")
    if not database.exists():
        raise BackupError("There is no database to back up yet.")
    with MAINTENANCE:
        directory = backups_dir(database)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _free_space_check(directory, database.stat().st_size)
        moment = now or datetime.now(UTC)
        name = f"research-{_stamp(moment)}-{kind}.zip"
        final = directory / name
        if final.exists():
            raise BackupError("A backup with this time already exists. Try again in a moment.")
        copy = directory / f".{name}.sqlite3.partial"
        partial = directory / f".{name}.partial"
        try:
            with closing(sqlite3.connect(database, timeout=10)) as source, closing(sqlite3.connect(copy)) as target:
                source.backup(target)
            schema = _check_database(copy)
            digest = _sha256(copy)
            manifest = {
                "format": FORMAT, "format_version": 1, "kind": kind, "note": note,
                "created_at": moment.astimezone(UTC).isoformat(timespec="seconds"),
                "app_version": __version__, "schema_version": schema,
                "database_sha256": digest, "database_bytes": copy.stat().st_size, "counts": record_counts(copy),
            }
            with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.writestr(MANIFEST_MEMBER, json.dumps(manifest, indent=2, sort_keys=True))
                archive.write(copy, DATABASE_MEMBER)
            with partial.open("rb") as handle:
                os.fsync(handle.fileno())
            os.chmod(partial, 0o600)
            info = read_backup(partial, verify=True)
            if info.database_sha256 != digest:
                raise BackupError("The finished backup did not match the database copy.")
            os.replace(partial, final)
        finally:
            copy.unlink(missing_ok=True)
            partial.unlink(missing_ok=True)
        prune(database, protect=name)
        return read_backup(final)


def _read_manifest(archive: zipfile.ZipFile) -> dict:
    names = sorted(info.filename for info in archive.infolist())
    if names != sorted((DATABASE_MEMBER, MANIFEST_MEMBER)):
        raise BackupError("The ZIP file is not a Research Collector backup.")
    entry = archive.getinfo(MANIFEST_MEMBER)
    if entry.file_size > MAX_MANIFEST_BYTES:
        raise BackupError("The backup's manifest is too large.")
    try:
        manifest = json.loads(archive.read(MANIFEST_MEMBER).decode("utf-8"))
    except (ValueError, UnicodeError) as error:
        raise BackupError("The backup's manifest cannot be read.") from error
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("format_version") != 1:
        raise BackupError("The ZIP file is not a Research Collector backup.")
    required = {"kind": str, "created_at": str, "app_version": str, "schema_version": int,
                "database_sha256": str, "database_bytes": int, "counts": dict}
    for key, kind in required.items():
        if not isinstance(manifest.get(key), kind):
            raise BackupError("The backup's manifest is incomplete.")
    if not re.fullmatch(r"[0-9a-f]{64}", manifest["database_sha256"]):
        raise BackupError("The backup's manifest is incomplete.")
    database = archive.getinfo(DATABASE_MEMBER)
    if (database.file_size != manifest["database_bytes"] or database.file_size > MAX_DATABASE_BYTES
            or database.file_size > MAX_RATIO * max(database.compress_size, 1) + CHUNK):
        raise BackupError("The backup's database size does not match its manifest.")
    return manifest


def _extract_database(archive: zipfile.ZipFile, manifest: dict, target: Path) -> None:
    digest = hashlib.sha256()
    written = 0
    with archive.open(DATABASE_MEMBER) as source, target.open("xb") as handle:
        while chunk := source.read(CHUNK):
            written += len(chunk)
            if written > manifest["database_bytes"]:
                raise BackupError("The backup's database is larger than its manifest says.")
            digest.update(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    if written != manifest["database_bytes"] or digest.hexdigest() != manifest["database_sha256"]:
        raise BackupError("The backup is damaged: its contents do not match the recorded checksum.")


def read_backup(path: Path, *, verify: bool = False, extract_to: Path | None = None) -> BackupInfo:
    """Read a backup's manifest. With verify, also check the hash and run SQLite's checks."""
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = _read_manifest(archive)
            if verify or extract_to:
                target = extract_to or path.with_name(f".{path.name}.verify")
                try:
                    _extract_database(archive, manifest, target)
                    if _check_database(target) != manifest["schema_version"]:
                        raise BackupError("The backup's schema version does not match its manifest.")
                finally:
                    if extract_to is None:
                        target.unlink(missing_ok=True)
    except (zipfile.BadZipFile, OSError, EOFError) as error:
        if extract_to is not None:
            extract_to.unlink(missing_ok=True)
        raise BackupError("The file is damaged or is not a ZIP file.") from error
    except BackupError:
        if extract_to is not None:
            extract_to.unlink(missing_ok=True)
        raise
    return BackupInfo(
        path.name, path, manifest["kind"] if manifest["kind"] in KINDS else "imported",
        manifest["created_at"], manifest["app_version"], manifest["schema_version"],
        manifest["database_sha256"], manifest["database_bytes"], path.stat().st_size,
        manifest["counts"], str(manifest.get("note") or ""),
    )


def list_backups(database: Path) -> list[BackupInfo]:
    """Every backup in the folder, newest first. Damaged files are listed with the problem."""
    directory = backups_dir(database)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file() or not SAFE_NAME.fullmatch(path.name):
            continue
        try:
            info = read_backup(path)
            own = OWN_NAME.fullmatch(path.name)
            if not own or own.group(2) != info.kind:
                info.kind = "imported"
        except BackupError as error:
            stat = path.stat()
            info = BackupInfo(path.name, path, "imported",
                              datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds"),
                              "", 0, "", 0, stat.st_size, problem=str(error))
        found.append(info)
    return sorted(found, key=lambda info: (info.created_at, info.name), reverse=True)


def latest_backup(database: Path) -> BackupInfo | None:
    return next((info for info in list_backups(database) if info.problem is None), None)


def find_backup(database: Path, name: str) -> Path:
    """Resolve a backup name from a form or link without allowing any other path."""
    if not SAFE_NAME.fullmatch(name or ""):
        raise BackupError("That backup was not found.")
    directory = backups_dir(database)
    path = directory / name
    if path.parent != directory or path.is_symlink() or not path.is_file():
        raise BackupError("That backup was not found.")
    return path


def prune(database: Path, protect: str = "") -> list[str]:
    """Apply the retention rule to automatic backups. Returns the names removed.
    The backup just made is never removed."""
    keep: set[str] = {protect}
    by_kind: dict[str, list[BackupInfo]] = {}
    for info in list_backups(database):
        if info.problem is None and OWN_NAME.fullmatch(info.name):
            by_kind.setdefault(info.kind, []).append(info)
    for kind in ("pre_upgrade", "pre_restore"):
        keep.update(info.name for info in by_kind.get(kind, [])[:5])
    daily = by_kind.get("daily", [])
    keep.update(info.name for info in daily[:14])
    weeks: dict[tuple, str] = {}
    months: dict[str, str] = {}
    for info in daily:  # newest first, so the first seen per period is that period's newest
        moment = datetime.fromisoformat(info.created_at)
        weeks.setdefault(tuple(moment.isocalendar())[:2], info.name)
        months.setdefault(moment.strftime("%Y-%m"), info.name)
    keep.update(list(weeks.values())[:8])
    keep.update(list(months.values())[:12])
    removed = []
    for kind in AUTOMATIC:
        for info in by_kind.get(kind, []):
            if info.name not in keep:
                info.path.unlink(missing_ok=True)
                removed.append(info.name)
    return removed


def ensure_daily_backup(database: Path, now: datetime | None = None) -> BackupInfo | None:
    """Make today's automatic backup if there is none yet. Only runs while the app is open."""
    moment = now or datetime.now(UTC)
    today = moment.astimezone().date()
    for info in list_backups(database):
        if info.kind == "daily" and info.problem is None and \
                datetime.fromisoformat(info.created_at).astimezone().date() == today:
            return None
    return create_backup(database, "daily", now=moment)


def delete_backup(database: Path, name: str) -> str:
    path = find_backup(database, name)
    try:
        info = read_backup(path)
    except BackupError:
        info = None
    if info is not None and not OWN_NAME.fullmatch(name):
        info.kind = "imported"
    if info is not None and not info.deletable:
        raise BackupError("Automatic backups are removed by the retention rule, not by hand.")
    path.unlink()
    return f"The backup {name} was deleted."


@dataclass(frozen=True)
class RestoreResult:
    restored: BackupInfo
    safety: BackupInfo


def restore_backup(database: Path, name: str) -> RestoreResult:
    from .database import SCHEMA_VERSION, initialize

    path = find_backup(database, name)
    with MAINTENANCE:
        info = read_backup(path)
        if info.schema_version > SCHEMA_VERSION:
            raise BackupError(
                f"This backup is from a newer version of Research Collector (schema {info.schema_version}). "
                "Install that version to restore it."
            )
        staged = database.with_name(f".restore-{os.getpid()}-{threading.get_ident()}.sqlite3")
        staged.unlink(missing_ok=True)
        try:
            read_backup(path, extract_to=staged)
            with closing(sqlite3.connect(database)) as connection:
                counters = connection.execute("SELECT project_id, kind, next_value FROM id_counters").fetchall()
            safety = create_backup(database, "pre_restore", note=f"Made before restoring {name}.")
            if info.schema_version < SCHEMA_VERSION:
                initialize(staged, backup_before_upgrade=False)
            with closing(sqlite3.connect(staged)) as connection, connection:
                # IDs are never reused: keep each counter at the higher of the two values.
                for project_id, kind, value in counters:
                    connection.execute(
                        "INSERT INTO id_counters (project_id, kind, next_value) VALUES (?, ?, ?) "
                        "ON CONFLICT (project_id, kind) DO UPDATE SET next_value = max(next_value, excluded.next_value)",
                        (project_id, kind, value),
                    )
            _check_database(staged)
            os.chmod(staged, 0o600)
            os.replace(staged, database)
        except sqlite3.DatabaseError as error:
            raise BackupError("The backup could not be prepared for restore. Nothing was changed.") from error
        finally:
            staged.unlink(missing_ok=True)
        return RestoreResult(info, safety)
