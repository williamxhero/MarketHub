"""Focused offline tests for multi-session factor candidate screening."""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


MODULE = Path(__file__).with_name("candidate.py")
SPEC = importlib.util.spec_from_file_location("multiday_candidate", MODULE)
candidate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(candidate)


class CandidateTests(unittest.TestCase):
    def test_security_key_accepts_only_sh_sz_a_share_code_families(self):
        for market, code in (("SHSE", "600000"), ("SHSE", "688581"),
                             ("SZSE", "000001"), ("SZSE", "300001"),
                             ("SZSE", "003028")):
            with self.subTest(market=market, code=code):
                self.assertEqual(candidate._key(market, code), (market, code))

        for market, code in (("SHSE", "689009"),  # CDR
                             ("SHSE", "900901"),  # B share
                             ("SZSE", "200002"),  # B share
                             ("BJSE", "920001"),  # Beijing Stock Exchange
                             ("HKEX", "00700"),
                             ("SZSE", "303001"),  # outside current A-share code families
                             ("SZSE", "159001")):
            with self.subTest(market=market, code=code):
                with self.assertRaises(candidate.CandidateError):
                    candidate._key(market, code)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.raw_pins = []
        for name, content in (("quotes.bin", b"fixed quote receipt"), ("actions.bin", b"fixed action receipt")):
            path = self.root / name
            path.write_bytes(content)
            self.raw_pins.append({"file": name, "sha256": sha256(content).hexdigest(), "bytes": len(content)})
        definition = {"format": "markethub-multiday-factor-definition-v1",
                      "orientation": "raw_price_multiplier",
                      "formula": "current_factor_over_previous_factor_equals_previous_close_over_current_pre_close",
                      "factor_half_unit": "0.0000005", "quote_half_unit": "0.005"}
        definition_payload = json.dumps(definition, sort_keys=True).encode()
        (self.root / "definition.json").write_bytes(definition_payload)
        anchors = {"format": "markethub-multiday-factor-anchor-v1", "rows": [
            {"market": market, "code": code, "trade_date": "2026-11-18", "factor": "1.000000",
             "raw_sha256": self.raw_pins[index % 2]["sha256"]}
            for index, (market, code) in enumerate((("SHSE", "600519"), ("SZSE", "000001")))
        ]}
        anchor_payload = json.dumps(anchors, sort_keys=True).encode()
        (self.root / "anchors.json").write_bytes(anchor_payload)
        self.edges = []
        for index, (start, end) in enumerate((("2026-11-18", "2026-11-19"), ("2026-11-19", "2026-11-20"))):
            rows = []
            for market, code in (("SHSE", "600519"), ("SZSE", "000001")):
                rows.append({"market": market, "code": code, "status": "traded", "previous_close": "10.00",
                             "current_pre_close": "10.00", "previous_factor": "1.000000",
                             "current_factor": "1.000000"})
            self._edge(start, end, rows)
        roster_doc = {"format": "markethub-multiday-factor-roster-v1", "scope": ["SHSE", "SZSE"],
                      "keys": [{"market": "SHSE", "code": "600519"},
                               {"market": "SZSE", "code": "000001"}]}
        roster_payload = json.dumps(roster_doc, sort_keys=True).encode()
        (self.root / "roster.json").write_bytes(roster_payload)
        roster_source_payload = json.dumps({"trade_date": "2026-11-19", "rows": [
            {"market": "SHSE", "code": "600519"}, {"market": "SZSE", "code": "000001"},
            {"market": "BJSE", "code": "920000"},
        ]}, sort_keys=True).encode()
        (self.root / "roster-source.json").write_bytes(roster_source_payload)
        builder_payload = b"print('fixed builder fixture')\n"
        (self.root / "builder.py").write_bytes(builder_payload)
        listing_payload = json.dumps({"format": "markethub-multiday-factor-listing-anchors-v1", "rows": []},
                                     sort_keys=True).encode()
        (self.root / "listing-anchors.json").write_bytes(listing_payload)
        validator_payload = b"# fixed validator fixture\n"
        (self.root / "validator.py").write_bytes(validator_payload)
        self.manifest = {
            "format": candidate.FORMAT, "scope": ["SHSE", "SZSE"], "candidate_id": "test-candidate",
            "target_date": "2026-11-19", "basis_id": "basis-2026-r1",
            "sessions": ["2026-11-18", "2026-11-19", "2026-11-20"],
            "roster": {"file": "roster.json", "sha256": sha256(roster_payload).hexdigest(),
                       "source_file": "roster-source.json", "source_sha256": sha256(roster_source_payload).hexdigest()},
            "listing_anchors": {"file": "listing-anchors.json", "sha256": sha256(listing_payload).hexdigest()},
            "builder": {"format": "markethub-multiday-factor-builder-v1", "file": "builder.py",
                        "sha256": sha256(builder_payload).hexdigest(), "bytes": len(builder_payload)},
            "validator": {"file": "validator.py", "sha256": sha256(validator_payload).hexdigest(),
                          "bytes": len(validator_payload)},
            "source": {"provider": "test", "release": "r1", "revision_policy": "pinned fixture",
                       "raw_receipts": self.raw_pins},
            "definition": {"file": "definition.json", "sha256": sha256(definition_payload).hexdigest()},
            "anchor": {"file": "anchors.json", "sha256": sha256(anchor_payload).hexdigest()},
            "keys": [{"market": "SHSE", "code": "600519"}, {"market": "SZSE", "code": "000001"}],
            "edges": self.edges,
        }
        self.manifest_path = self.root / "manifest.json"
        self._save_manifest()

    def tearDown(self):
        self.temp.cleanup()

    def _edge(self, start, end, rows):
        document = {"format": candidate.EDGE_FORMAT, "from": start, "to": end,
                    "basis_id": "basis-2026-r1", "rows": rows}
        name = f"edge-{len(self.edges)}.json"
        payload = json.dumps(document, sort_keys=True).encode()
        (self.root / name).write_bytes(payload)
        self.edges.append({"from": start, "to": end, "file": name, "sha256": sha256(payload).hexdigest(),
                           "raw_sha256": [item["sha256"] for item in self.raw_pins]})

    def _save_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest, sort_keys=True), encoding="utf-8")

    def _append_target_roster_rows(self, *rows):
        pin = self.manifest["roster"]
        path = self.root / pin["source_file"]
        document = json.loads(path.read_bytes())
        document["rows"].extend({"market": market, "code": code} for market, code in rows)
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        pin["source_sha256"] = sha256(payload).hexdigest()
        self._save_manifest()

    def test_valid_candidate_checks_each_security_on_every_edge(self):
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["security_count"], 2)
        self.assertEqual(report["checked_security_edges"], 4)
        self.assertEqual(report["compatible_security_edges"], 4)
        self.assertEqual(report["shared_factor_checks"], 2)
        self.assertEqual(report["executed_validator_sha256"], sha256(MODULE.read_bytes()).hexdigest())
        self.assertFalse(report["source_admission"])
        self.assertFalse(report["production_write"])

    def test_mixed_target_roster_filters_to_ordinary_sh_sz_a_share_families(self):
        self._append_target_roster_rows(
            ("SHSE", "900901"), ("SZSE", "200002"), ("HKEX", "00001"),
            ("BJSE", "920000"), ("SHSE", "689009"),
            ("SHSE", "609001"), ("SZSE", "004001"), ("SZSE", "303001"),
        )
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["security_count"], 2)
        self.assertEqual(report["checked_security_edges"], 4)
        self.assertEqual(report["unverified_gap_security_edges"], 0)

    def test_mixed_target_roster_still_requires_each_ordinary_a_share(self):
        self._append_target_roster_rows(("SHSE", "689009"), ("SZSE", "302001"))
        with self.assertRaisesRegex(candidate.CandidateError, "keys differ from the pinned target daily roster"):
            candidate.evaluate(self.manifest_path)

    def _edit_row(self, pin, index=0, **fields):
        path = self.root / pin["file"]
        doc = json.loads(path.read_bytes())
        doc["rows"][index].update(fields)
        payload = json.dumps(doc, sort_keys=True).encode()
        path.write_bytes(payload)
        pin["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()

    def test_exact_fraction_factor_values_are_supported(self):
        self._edit_row(self.manifest["anchor"], factor="1.5")
        self._edit_row(self.edges[0], previous_factor="3/2", current_factor="3/2")
        self._edit_row(self.edges[1], previous_factor="1.500", current_factor="3/2")
        self.assertEqual(candidate.evaluate(self.manifest_path)["incompatible_security_edges"], 0)

    def test_edge_local_rescaling_cannot_hide_switch(self):
        for status in ("traded", "reference_only"):
            with self.subTest(status=status):
                self._edit_row(self.edges[1], status=status, previous_factor="5.975678",
                               current_factor="5.975678")
                with self.assertRaisesRegex(candidate.CandidateError, "inconsistent factor.*2026-11-19"):
                    candidate.evaluate(self.manifest_path)

    def test_anchor_is_enforced_at_either_endpoint(self):
        for day in self.manifest["sessions"]:
            with self.subTest(day=day):
                self._edit_row(self.manifest["anchor"], trade_date=day, factor="2")
                with self.assertRaisesRegex(candidate.CandidateError, "factor anchor mismatch"):
                    candidate.evaluate(self.manifest_path)

    def test_anchor_before_window_is_not_assumed_constant(self):
        self._edit_row(self.manifest["anchor"], trade_date="2026-10-01", factor="0.95")
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["anchor"]["matched_in_window"], 1)
        self.assertEqual(report["anchor"]["outside_window"], 1)

    def test_switch_jump_and_reversal_are_both_reported(self):
        self._edit_row(self.manifest["anchor"], factor="5.975678")
        self._edit_row(self.edges[0], previous_factor="5.975678", previous_close="72.18",
                       current_pre_close="72.18")
        self._edit_row(self.edges[1], current_factor="5.975678", previous_close="68.01",
                       current_pre_close="68.01")
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual([f["edge"] for f in report["failures"]], [0, 1])

    def test_unproven_not_listed_is_rejected(self):
        self._edit_row(self.edges[0], status="not_listed")
        with self.assertRaises(candidate.CandidateError):
            candidate.evaluate(self.manifest_path)

    def test_first_session_listing_factor_is_binding(self):
        pin = self.manifest["listing_anchors"]
        path = self.root / pin["file"]
        doc = json.loads(path.read_bytes())
        doc["rows"].append({"market": "SHSE", "code": "600519", "factor": "2",
                            "listing_date": "2026-11-18", "evidence_sha256": self.raw_pins[0]["sha256"]})
        payload = json.dumps(doc).encode()
        path.write_bytes(payload)
        pin["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        with self.assertRaisesRegex(candidate.CandidateError, "listing anchor"):
            candidate.evaluate(self.manifest_path)

    def test_gap_does_not_join_nonadjacent_observations(self):
        self.manifest["sessions"].append("2026-11-23")
        doc = json.loads((self.root / self.edges[1]["file"]).read_bytes())
        doc["rows"][0].update(previous_factor="2", current_factor="2")
        self._edge("2026-11-20", "2026-11-23", doc["rows"])
        gap = {"market": "SHSE", "code": "600519", "status": "unverified_gap",
               "evidence_sha256": self.raw_pins[0]["sha256"], "reason": "missing factor"}
        doc["rows"][0] = gap
        path = self.root / self.edges[1]["file"]
        path.write_text(json.dumps(doc), encoding="utf8")
        self.edges[1]["sha256"] = sha256(path.read_bytes()).hexdigest()
        self._save_manifest()
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["edge_screen_result"], "has_unverified_gaps")
        self.assertEqual(report["shared_factor_checks"], 2)

    def test_reference_only_rows_are_counted_separately(self):
        path = self.root / self.edges[0]["file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        document["rows"][0]["status"] = "reference_only"
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        self.edges[0]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["traded_security_edges"], 3)
        self.assertEqual(report["reference_only_security_edges"], 1)

    def test_different_basis_across_edges_is_rejected(self):
        path = self.root / self.edges[1]["file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        document["basis_id"] = "other-basis"
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        self.edges[1]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        with self.assertRaises(candidate.CandidateError):
            candidate.evaluate(self.manifest_path)

    def test_missing_security_edge_is_rejected(self):
        path = self.root / self.edges[0]["file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        document["rows"].pop()
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        self.edges[0]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        with self.assertRaisesRegex(candidate.CandidateError, "roster is incomplete"):
            candidate.evaluate(self.manifest_path)

    def test_incompatible_factor_step_is_reported(self):
        path = self.root / self.edges[0]["file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        document["rows"][0]["current_factor"] = "1.100000"
        self._edit_row(self.edges[1], previous_factor="1.1", current_factor="1.1")
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        self.edges[0]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["incompatible_security_edges"], 1)
        self.assertEqual(report["failures"][0]["code"], "600519")

    def test_changed_source_receipt_is_rejected(self):
        (self.root / "quotes.bin").write_bytes(b"changed")
        with self.assertRaisesRegex(candidate.CandidateError, "receipt size or SHA-256 mismatch"):
            candidate.evaluate(self.manifest_path)

    def test_unverified_gap_is_visible_and_blocks_review_readiness(self):
        path = self.root / self.edges[0]["file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        document["rows"][0] = {"market": "SHSE", "code": "600519", "status": "unverified_gap",
                               "reason": "suspension evidence not yet reviewed",
                               "evidence_sha256": self.raw_pins[1]["sha256"]}
        payload = json.dumps(document, sort_keys=True).encode()
        path.write_bytes(payload)
        self.edges[0]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["unverified_gap_security_edges"], 1)
        self.assertEqual(report["anchor"]["unobserved_in_window"], 1)
        self.assertEqual(report["anchor"]["matched_in_window"], 1)
        self.assertEqual(report["edge_screen_result"], "has_unverified_gaps")

    def test_excessive_precision_half_unit_fails_closed(self):
        definition_path = self.root / "definition.json"
        definition = json.loads(definition_path.read_text(encoding="utf-8"))
        definition["factor_half_unit"] = "2"
        payload = json.dumps(definition, sort_keys=True).encode()
        definition_path.write_bytes(payload)
        self.manifest["definition"]["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        with self.assertRaisesRegex(candidate.CandidateError, "half-unit must be smaller"):
            candidate.evaluate(self.manifest_path)

    def test_builder_and_roster_pins_are_required(self):
        (self.root / "builder.py").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(candidate.CandidateError, "receipt size or SHA-256 mismatch"):
            candidate.evaluate(self.manifest_path)

    def test_prelisting_and_listing_anchor_edges_are_explicit(self):
        evidence = b"official listing receipt"
        (self.root / "listing.html").write_bytes(evidence)
        pin = sha256(evidence).hexdigest()
        listing_doc = {"format": "markethub-multiday-factor-listing-anchors-v1", "rows": [
            {"market": "SZSE", "code": "000001", "listing_date": "2026-11-20",
             "factor": "1.000000", "evidence_sha256": pin}
        ]}
        listing_payload = json.dumps(listing_doc, sort_keys=True).encode()
        (self.root / "listing-anchors.json").write_bytes(listing_payload)
        self.manifest["listing_anchors"] = {"file": "listing-anchors.json",
                                            "sha256": sha256(listing_payload).hexdigest()}
        roster_source = {"trade_date": "2026-11-20", "rows": [
            {"market": "SHSE", "code": "600519"}, {"market": "SZSE", "code": "000001"},
            {"market": "BJSE", "code": "920000"},
        ]}
        roster_source_payload = json.dumps(roster_source, sort_keys=True).encode()
        (self.root / "roster-source.json").write_bytes(roster_source_payload)
        self.manifest["roster"]["source_sha256"] = sha256(roster_source_payload).hexdigest()
        self.manifest["target_date"] = "2026-11-20"
        self._edit_row(self.manifest["anchor"], 1, trade_date="2026-11-20")
        self.manifest["source"]["raw_receipts"].append(
            {"file": "listing.html", "sha256": pin, "bytes": len(evidence)})
        for edge in self.edges:
            edge["raw_sha256"].append(pin)
            edge_path = self.root / edge["file"]
            edge_doc = json.loads(edge_path.read_text(encoding="utf-8"))
            if edge_doc["to"] == "2026-11-19":
                edge_doc["rows"][1] = {"market": "SZSE", "code": "000001", "status": "not_listed",
                                       "listing_date": "2026-11-20", "evidence_sha256": pin}
            else:
                edge_doc["rows"][1] = {"market": "SZSE", "code": "000001", "status": "listing_anchor",
                                       "listing_date": "2026-11-20", "evidence_sha256": pin,
                                       "current_pre_close": "10.00", "current_factor": "1.000000"}
            payload = json.dumps(edge_doc, sort_keys=True).encode()
            edge_path.write_bytes(payload)
            edge["sha256"] = sha256(payload).hexdigest()
        self._save_manifest()
        report = candidate.evaluate(self.manifest_path)
        self.assertEqual(report["not_listed_security_edges"], 1)
        self.assertEqual(report["listing_anchor_edges"], 1)
        # A later event can make the rebased listing factor non-unit.
        self._edit_row(self.manifest["listing_anchors"], factor="2/3")
        self._edit_row(self.edges[1], 1, current_factor="2/3")
        self._edit_row(self.manifest["anchor"], 1, factor="2/3")
        self.assertEqual(candidate.evaluate(self.manifest_path)["listing_anchor_edges"], 1)
        self._edit_row(self.manifest["anchor"], 1, trade_date="2026-11-18")
        with self.assertRaisesRegex(candidate.CandidateError, "precedes listing"):
            candidate.evaluate(self.manifest_path)


if __name__ == "__main__":
    unittest.main()
