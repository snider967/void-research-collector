"""Backups, restore, retention and the copy made before an upgrade. Synthetic data only."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import zipfile

from research_collector import __version__
from research_collector.articles import add_manual_url, import_manual_text
from research_collector.backup import (
    BackupError, backups_dir, create_backup, delete_backup, ensure_daily_backup, find_backup, list_backups,
    prune, read_backup, restore_backup,
)
from research_collector.database import (
    SCHEMA_V2, SCHEMA_VERSION, connect, initialize, install_foundation, upgrade_to_v3, upgrade_to_v4,
    upgrade_to_v5,
)
from research_collector.research.screening import record_decision

T0 = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)



def undo_schema_11(connection):
    """Put a current database back to its schema 10 shape (tests only)."""
    from research_collector.database import SCHEMA_V3
    for name in ("route_permissions_live_insert", "route_permissions_live_update"):
        connection.execute(f"DROP TRIGGER {name}")
    connection.execute("DROP TABLE live_route_approvals")
    for statement in SCHEMA_V3:
        if "route_permissions_offline" in statement:
            connection.execute(statement)
    connection.execute("UPDATE route_permissions SET state = 'unknown' WHERE route_id IN "
                       "(SELECT id FROM routes WHERE network <> 'none')")
    connection.execute("DROP INDEX articles_download_queue")
    connection.execute("ALTER TABLE articles DROP COLUMN download_tier")

class BackupTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "research.sqlite3"
        initialize(self.database)

    def articles(self):
        with closing(connect(self.database)) as connection:
            return [row[0] for row in connection.execute(
                "SELECT collection_id FROM articles WHERE origin != 'foundation_demo' ORDER BY id")]

    def add(self, n):
        return add_manual_url(self.database, "synthetic", f"https://examples.invalid/b/{n}", f"Story {n}").collection_id

    def test_backup_is_verified_and_listed(self):
        self.add(1)
        info = create_backup(self.database, now=T0)
        self.assertEqual(info.name, "research-20261126T150000000000Z-manual.zip")
        self.assertEqual((info.kind, info.schema_version, info.counts["articles"]), ("manual", SCHEMA_VERSION, 1))
        self.assertEqual([b.name for b in list_backups(self.database)], [info.name])
        self.assertEqual(read_backup(info.path, verify=True).database_sha256, info.database_sha256)
        self.assertEqual(oct(info.path.stat().st_mode & 0o777), "0o600")
        # No partial files are left behind.
        self.assertEqual(sorted(p.name for p in backups_dir(self.database).iterdir()), [info.name])

    def test_restore_brings_back_old_data_keeps_a_safety_copy_and_never_reuses_ids(self):
        first = self.add(1)
        backup = create_backup(self.database, now=T0)
        second = self.add(2)
        self.assertEqual(self.articles(), [first, second])
        result = restore_backup(self.database, backup.name)
        self.assertEqual(self.articles(), [first])
        self.assertEqual(result.safety.kind, "pre_restore")
        self.assertEqual(result.safety.counts["articles"], 2)
        # The collection ID counter stays past the ID used after the backup.
        third = self.add(3)
        self.assertNotIn(third, (first, second))
        # The safety copy restores the later state.
        restore_backup(self.database, result.safety.name)
        self.assertEqual(self.articles()[:2], [first, second])

    def test_damaged_and_foreign_files_are_refused_without_changes(self):
        self.add(1)
        info = create_backup(self.database, now=T0)
        folder = backups_dir(self.database)
        damaged = folder / "damaged.zip"
        with zipfile.ZipFile(info.path) as source, zipfile.ZipFile(damaged, "w") as target:
            target.writestr("manifest.json", source.read("manifest.json"))
            target.writestr("research.sqlite3", source.read("research.sqlite3")[:-1] + b"x")
        with self.assertRaisesRegex(BackupError, "checksum"):
            restore_backup(self.database, "damaged.zip")
        extra = folder / "extra.zip"
        with zipfile.ZipFile(extra, "w") as target:
            target.writestr("manifest.json", "{}")
            target.writestr("../evil", "x")
            target.writestr("research.sqlite3", "x")
        with self.assertRaisesRegex(BackupError, "not a Research Collector backup"):
            restore_backup(self.database, "extra.zip")
        (folder / "notzip.zip").write_bytes(b"hello")
        with self.assertRaisesRegex(BackupError, "damaged or is not a ZIP"):
            restore_backup(self.database, "notzip.zip")
        newer = folder / "newer.zip"
        with zipfile.ZipFile(info.path) as source, zipfile.ZipFile(newer, "w") as target:
            manifest = json.loads(source.read("manifest.json"))
            manifest["schema_version"] = 99
            target.writestr("manifest.json", json.dumps(manifest))
            target.writestr("research.sqlite3", source.read("research.sqlite3"))
        with self.assertRaisesRegex(BackupError, "newer version"):
            restore_backup(self.database, "newer.zip")
        for name in ("../research.sqlite3", "a/b.zip", "", ".hidden.zip"):
            with self.assertRaises(BackupError):
                find_backup(self.database, name)
        self.assertEqual(len(self.articles()), 1)
        problems = {b.name: b.problem for b in list_backups(self.database)}
        self.assertIsNone(problems[info.name])
        self.assertIn("damaged", problems["notzip.zip"])
        # Nothing was restored, so no safety copies were made.
        self.assertFalse(any(b.kind == "pre_restore" for b in list_backups(self.database)))

    def test_retention_keeps_manual_and_thins_automatic_backups(self):
        manual = create_backup(self.database, now=T0 - timedelta(days=400))
        for day in reversed(range(40)):
            create_backup(self.database, "daily", now=T0 - timedelta(days=day))
        for hour in range(7):
            create_backup(self.database, "pre_upgrade", now=T0 + timedelta(hours=hour))
        kinds = [b.kind for b in list_backups(self.database)]
        self.assertEqual(kinds.count("pre_upgrade"), 5)
        daily = kinds.count("daily")
        self.assertGreater(daily, 14)
        self.assertLess(daily, 40)
        self.assertIn(manual.name, [b.name for b in list_backups(self.database)])
        self.assertEqual(prune(self.database), [])
        with self.assertRaisesRegex(BackupError, "retention"):
            delete_backup(self.database, list_backups(self.database)[0].name)
        self.assertIn("deleted", delete_backup(self.database, manual.name))

    def test_when_the_app_is_opened_rarely_the_newest_daily_backups_are_still_kept(self):
        # Review 2026-12-11 item 10: retention counts backups, not days. That is kept on purpose: it never keeps
        # fewer than 14 days' worth, and when the app is opened every few days it keeps a longer span.
        for step in reversed(range(14)):
            create_backup(self.database, "daily", now=T0 - timedelta(days=5 * step))
        self.assertEqual([b.kind for b in list_backups(self.database)].count("daily"), 14)

    def test_a_name_that_disagrees_with_the_manifest_is_treated_as_imported(self):
        daily = create_backup(self.database, "daily", now=T0)
        renamed = daily.path.with_name(daily.name.replace("-daily.zip", "-manual.zip"))
        daily.path.rename(renamed)
        (info,) = list_backups(self.database)
        self.assertEqual((info.name, info.kind), (renamed.name, "imported"))
        self.assertEqual(prune(self.database), [])

    def test_daily_backup_only_once_a_day(self):
        self.assertIsNotNone(ensure_daily_backup(self.database, T0))
        self.assertIsNone(ensure_daily_backup(self.database, T0 + timedelta(minutes=5)))
        self.assertIsNotNone(ensure_daily_backup(self.database, T0 + timedelta(days=1)))

    def test_screening_history_survives_a_round_trip(self):
        cid = self.add(1)
        import_manual_text(self.database, cid, "Some synthetic text for the round trip. " * 5, True)
        record_decision(self.database, cid, "initial", "defer")
        info = create_backup(self.database, now=T0)
        self.assertEqual(info.counts["screening_decisions"], 1)
        restore_backup(self.database, info.name)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM screening_events").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")


class UpgradeBackupTest(unittest.TestCase):
    def build_v5(self, path):
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            with connection:
                install_foundation(connection)
                for statement in SCHEMA_V2:
                    connection.execute(statement)
                upgrade_to_v3(connection)
                upgrade_to_v4(connection)
                upgrade_to_v5(connection)
                connection.execute("PRAGMA user_version = 5")

    def test_a_new_app_version_backs_up_first_even_without_a_schema_change(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            initialize(path)
            initialize(path)
            self.assertEqual(list_backups(path), [])  # same version: no copy
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE settings SET value = '0.0.1' WHERE key = 'app_version'")
            initialize(path)
            [copy] = list_backups(path)
            self.assertEqual(copy.kind, "pre_upgrade")
            self.assertIn("0.0.1", copy.note)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute(
                    "SELECT value FROM settings WHERE key = 'app_version'").fetchone()[0], __version__)
            initialize(path)
            self.assertEqual(len(list_backups(path)), 1)

    def test_a_schema_7_database_gains_the_audit_guards(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            initialize(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                for name in ("permission_events_append_only_update", "permission_events_append_only_delete",
                             "routes_network_fixed"):
                    connection.execute(f"DROP TRIGGER {name}")
                undo_schema_11(connection)
                connection.execute("DROP TABLE snapshot_logs")
                connection.execute("ALTER TABLE articles DROP COLUMN byline")
                connection.execute("PRAGMA user_version = 7")
            initialize(path)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                with self.assertRaises(sqlite3.IntegrityError), connection:
                    connection.execute("DELETE FROM permission_events")
            [copy] = list_backups(path)
            self.assertEqual((copy.kind, copy.schema_version), ("pre_upgrade", 7))

    def test_a_schema_8_database_keeps_its_checks_and_can_check_an_earlier_state_again(self):
        from research_collector.research.assessment import assess_all

        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            initialize(path)
            add_manual_url(path, "cbc", "https://www.cbc.ca/news/canada/new-brunswick/x-1.9", "Invented story")
            assess_all(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                before = connection.execute("SELECT * FROM assessments").fetchall()
                # Put back the schema 8 table, with its one-check-per-inputs rule.
                sql = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'assessments'").fetchone()[0]
                connection.execute(sql.replace('"assessments"', "assessments", 1)
                                   .replace("CREATE TABLE assessments", "CREATE TABLE assessments_v8", 1)
                                   .replace("evaluated_at TEXT NOT NULL",
                                            "evaluated_at TEXT NOT NULL, UNIQUE (article_id, inputs_sha256)"))
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("INSERT INTO assessments_v8 SELECT * FROM assessments")
                connection.execute("DROP TABLE assessments")
                connection.execute("ALTER TABLE assessments_v8 RENAME TO assessments")
                undo_schema_11(connection)
                connection.execute("DROP TABLE snapshot_logs")
                connection.execute("ALTER TABLE articles DROP COLUMN byline")
                connection.execute("PRAGMA user_version = 8")
            initialize(path)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute("SELECT * FROM assessments").fetchall(), before)
                sql = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'assessments'").fetchone()[0]
                self.assertNotIn("UNIQUE", sql)
                with self.assertRaises(sqlite3.IntegrityError), connection:
                    connection.execute("DELETE FROM assessments")
            [copy] = list_backups(path)
            self.assertEqual((copy.kind, copy.schema_version), ("pre_upgrade", 8))

    def test_upgrade_makes_a_verified_copy_first_and_it_can_roll_back(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            self.build_v5(path)
            initialize(path)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM corpus_snapshots").fetchone()[0], 0)
            [copy] = list_backups(path)
            self.assertEqual((copy.kind, copy.schema_version), ("pre_upgrade", 5))
            read_backup(copy.path, verify=True)
            # A second start makes no new copy.
            initialize(path)
            self.assertEqual(len(list_backups(path)), 1)
            # Restoring the old copy upgrades it again, so the app keeps working.
            restore_backup(path, copy.name)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_copy_of_a_pre_schema_3_database_does_not_count_the_practice_record(self):
        # Void's 0.5.2 test (V052-5): a copy made before upgrading a schema 1 database said
        # "1 article", and the first copy after it "0 articles", which looked like a loss.
        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                with connection:
                    install_foundation(connection)
                    connection.execute("PRAGMA user_version = 1")
            initialize(path)
            [copy] = list_backups(path)
            self.assertEqual((copy.kind, copy.schema_version), ("pre_upgrade", 1))
            self.assertEqual(copy.counts["articles"], 0)
            self.assertEqual(create_backup(path, "manual").counts["articles"], 0)

    def test_new_database_makes_no_upgrade_copy(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            initialize(path)
            self.assertEqual(list_backups(path), [])


if __name__ == "__main__":
    unittest.main()
