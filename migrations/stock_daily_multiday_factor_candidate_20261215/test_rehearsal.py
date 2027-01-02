"""Offline rehearsal input checks. Full transactional checks run in the private PG harness."""
import json
from hashlib import sha256
from pathlib import Path
import unittest

if __package__:
    from . import rehearsal
    from . import test_candidate as fixtures
else:
    import rehearsal
    import test_candidate as fixtures


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CandidateTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.path = self.fixture.manifest_path
        pin = self.fixture.manifest["validator"]
        payload = Path(rehearsal.candidate.__file__).read_bytes()
        (self.path.parent / pin["file"]).write_bytes(payload)
        pin.update(bytes=len(payload), sha256=sha256(payload).hexdigest())
        self.fixture._save_manifest()

    def load(self):
        return rehearsal.prepare(self.path, sha256(self.path.read_bytes()).hexdigest())

    def test_shared_node_appears_once_per_day(self):
        version = self.load()
        self.assertEqual(len(version.rows), 6)
        self.assertEqual(len({row[:3] for row in version.rows}), 6)
        self.assertEqual(version.pin, sha256(self.path.read_bytes()).hexdigest())

    def test_bad_manifest_pin(self):
        with self.assertRaisesRegex(ValueError, "manifest"):
            rehearsal.prepare(self.path, "0"*64)

    def test_wrong_validator_pin(self):
        pin = self.fixture.manifest["validator"]
        (self.path.parent / pin["file"]).write_bytes(b"other")
        pin.update(bytes=5, sha256=sha256(b"other").hexdigest())
        self.fixture._save_manifest()
        with self.assertRaisesRegex(ValueError, "validator"):
            self.load()

    def test_incompatible_input_not_staged(self):
        self.fixture._edit_row(self.fixture.edges[1], current_factor="1.02")
        with self.assertRaisesRegex(ValueError, "incompatible"):
            self.load()

    def test_missing_factor_not_staged(self):
        edge = self.fixture.edges[1]
        path = self.path.parent / edge["file"]
        doc = json.loads(path.read_bytes())
        doc["rows"][0] = dict(market="SHSE", code="600519", status="unverified_gap",
                              reason="missing factor", evidence_sha256=edge["raw_sha256"][0])
        path.write_bytes(json.dumps(doc).encode())
        edge["sha256"] = sha256(path.read_bytes()).hexdigest()
        self.fixture._save_manifest()
        with self.assertRaisesRegex(ValueError, "gap"):
            self.load()

    def test_factor_and_reference_context_survive(self):
        self.fixture._edit_row(self.fixture.edges[1], current_factor="3/2", previous_close="15",
                               status="reference_only")
        rows = self.load().rows
        last = next(r for r in rows if r[:3] == ("2026-11-20", "SHSE", "600519"))
        self.assertEqual(last[3:], ("3/2", "reference_only"))
        self.assertNotEqual(rehearsal.digest(rows), rehearsal.digest(rows[:-1]))
