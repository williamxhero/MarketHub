"""Run with Python and psycopg on a local Linux host with PostgreSQL 18."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest

if __package__:
    from . import rehearsal
else:
    import rehearsal


@unittest.skipUnless(sys.platform == "linux" and Path("/usr/lib/postgresql/18/bin/initdb").exists(),
                     "PostgreSQL 18 private cluster requires Linux")
class PostgresRehearsalTests(unittest.TestCase):
    def test_rollback_replay_and_version_isolation(self):
        from psycopg.errors import UniqueViolation
        rows = (("2026-11-18", "SHSE", "600519", "1", "opening"),
                ("2026-11-19", "SHSE", "600519", "3/2", "reference_only"))
        first = rehearsal.Snapshot("a"*64, "first", "2026-11-19", rows)
        second = replace(first, pin="b"*64, basis="second", rows=(rows[0], (*rows[1][:3], "4/3", "traded")))
        with rehearsal.private_database() as db:
            self.assertEqual(rehearsal.stage(db, first), 2)
            self.assertEqual(rehearsal.stage(db, first), 0)
            with self.assertRaises(UniqueViolation):
                rehearsal.stage(db, replace(second, rows=second.rows + second.rows))
            self.assertEqual(db.execute("SELECT count(*) FROM pg_temp.versions").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM pg_temp.factors").fetchone(), (2,))
            with self.assertRaisesRegex(ValueError, "metadata"):
                rehearsal.read_version(db, second)
            self.assertEqual(rehearsal.stage(db, second), 2)
            with self.assertRaisesRegex(ValueError, "metadata"):
                rehearsal.stage(db, replace(second, pin=first.pin))
            self.assertEqual(rehearsal.read_version(db, first), rehearsal.digest(first.rows))
            db.execute("UPDATE pg_temp.factors SET factor='1' WHERE pin=%s", (second.pin,))
            with self.assertRaisesRegex(ValueError, "readback"):
                rehearsal.stage(db, second)
            self.assertEqual(rehearsal.read_version(db, first), rehearsal.digest(first.rows))


if __name__ == "__main__":
    unittest.main()
