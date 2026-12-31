"""Build review inputs from a pinned, same-day two-market acquisition batch."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

import lifecycle_review as review


def _save(root, value, suffix):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    pin = sha256(data).hexdigest()
    path = root / (pin + suffix)
    try:
        with path.open("xb") as stream:
            stream.write(data)
    except FileExistsError:
        review._pinned_bytes(path, pin)
    return pin


def build(root, target):
    captures = review._capture_inventory(root, target)
    if len(captures) != len(review.MARKETS):
        raise review.EvidenceError("expected one acquisition export per market")
    markets = {}
    for pin, source in captures.items():
        path = root / f"{pin}.raw"
        raw = review._members(review._read_pinned(path, pin, direct_local=True),
                              {"format", "metadata", *review.STATUSES}, "dated snapshot export")
        meta = raw["metadata"]
        if (raw["format"] != "markethub-dated-source-export-v1" or not isinstance(meta, dict)
                or meta.get("source") != source or meta.get("as_of") != target.isoformat()
                or meta.get("market") not in review.MARKETS or meta["market"] in markets
                or {"partitions", "source_evidence_sha256"} & meta.keys()):
            raise review.EvidenceError("invalid or duplicate same-day snapshot metadata")
        partitions, bindings = {}, {}
        for status in review.STATUSES:
            rows = review._list(raw[status], status)
            partitions[status] = {"count": len(rows), "rows": rows}
            bindings[status] = {"coverage": [pin], "rows": [
                {"row_sha256": review._canonical_sha256(row),
                 "refs": [{"sha256": pin, "locator": f"/{status}/{i}"}]}
                for i, row in enumerate(rows)
            ]}
        receipt = dict(meta, partitions=partitions)
        index = {"format": review.ORIGINALS_INDEX_FORMAT,
                 "receipt_payload_sha256": review._canonical_sha256(receipt),
                 "originals": {pin: path.stat().st_size}, "bindings": bindings}
        receipt["source_evidence_sha256"] = _save(root, index, ".evidence")
        markets[meta["market"]] = {"snapshot_sha256": _save(root, receipt, ".json"), "event_sha256": []}
    manifest = {"format": "markethub-catalog-automated-evidence-v1", "scope": review.SCOPE,
                "target_trade_date": target.isoformat(), "cutoff": review.CUTOFF_ID,
                "markets": markets, "transfers_sha256": []}
    pin = _save(root, manifest, ".json")
    return review._automated_report(target, pin, manifest, root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-trade-date", required=True)
    parser.add_argument("--evidence-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = build(args.evidence_root, review._day(args.target_trade_date, "target"))
    except (review.EvidenceError, OSError, ValueError) as exc:
        result = {"decision": "no-go", "production_admission": False, "blockers": [{"reason": str(exc)}]}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["decision"] == "evidence-verified" else review.NO_GO


if __name__ == "__main__":
    raise SystemExit(main())
