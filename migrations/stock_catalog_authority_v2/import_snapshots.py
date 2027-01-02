"""Build review inputs from pinned SH/SZ snapshots and optional continuous event segments."""

import argparse
import json
import os
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

import lifecycle_review as review


def _promote_directory(staging: Path, output: Path) -> None:
    """Publish only if the destination name is free at the instant of rename."""
    if os.name == "nt":
        # Windows rename rejects existing destinations, including empty directories.
        os.rename(staging, output)
        return
    if sys.platform != "linux":
        raise review.EvidenceError("atomic no-replace directory publication unavailable")
    try:
        import ctypes
    except ImportError as exc:
        raise review.EvidenceError("atomic no-replace publication requires ctypes") from exc

    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise review.EvidenceError("atomic no-replace publication requires renameat2")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    at_fdcwd, rename_noreplace = -100, 1
    if renameat2(at_fdcwd, os.fsencode(staging), at_fdcwd, os.fsencode(output), rename_noreplace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), output)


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


def _export(root, pin, source, target, history):
    path = root / f"{pin}.raw"
    raw = review._read_pinned(path, pin, direct_local=True)
    if not isinstance(raw, dict) or raw.get("format") != "markethub-dated-source-export-v1":
        raise review.EvidenceError("invalid acquisition export")
    if history and set(raw) == {"format", "transfer"}:
        metadata = raw["transfer"]
        groups = {"transfer": [metadata]}
        kind = review.TRANSFER_FORMAT
    elif history and set(raw) == {"format", "metadata", "events"}:
        metadata = raw["metadata"]
        groups = {"events": review._list(raw["events"], "events")}
        kind = review.EVENT_FORMAT
    else:
        review._members(raw, {"format", "metadata", *review.STATUSES}, "dated snapshot export")
        metadata = raw["metadata"]
        groups = {s: review._list(raw[s], s) for s in review.STATUSES}
        kind = review.SNAPSHOT_FORMAT
    if (not isinstance(metadata, dict) or metadata.get("format") != kind
            or metadata.get("source") != source or metadata.get("scope") != review.SCOPE
            or {"partitions", "events", "source_evidence_sha256"} & metadata.keys()):
        raise review.EvidenceError("invalid acquisition metadata or source")
    if kind != review.TRANSFER_FORMAT and metadata.get("market") not in review.MARKETS:
        raise review.EvidenceError("unsupported acquisition market")
    if not history and metadata.get("as_of") != target.isoformat():
        raise review.EvidenceError("expected a same-day snapshot")
    return metadata, groups, path.stat().st_size


def _bind(root, pin, metadata, groups, size):
    receipt = metadata.copy()
    if metadata["format"] == review.SNAPSHOT_FORMAT:
        receipt["partitions"] = {s: {"count": len(rows), "rows": rows} for s, rows in groups.items()}
    elif metadata["format"] == review.EVENT_FORMAT:
        # Preserve the declared count so the reviewer can detect a truncated segment.
        receipt["events"] = groups["events"]
    bindings = {}
    for group, rows in groups.items():
        bindings[group] = {"coverage": [pin], "rows": [
            {"row_sha256": review._canonical_sha256(row),
             "refs": [{"sha256": pin, "locator": "/transfer" if group == "transfer" else f"/{group}/{i}"}]}
            for i, row in enumerate(rows)
        ]}
    index = {"format": review.ORIGINALS_INDEX_FORMAT,
             "receipt_payload_sha256": review._canonical_sha256(receipt),
             "originals": {pin: size}, "bindings": bindings}
    receipt["source_evidence_sha256"] = _save(root, index, ".evidence")
    return _save(root, receipt, ".json")


def build(root, target, *, history=False):
    captures = review._capture_inventory(root, target)
    if not history and len(captures) != len(review.MARKETS):
        raise review.EvidenceError("expected one acquisition export per market")
    snapshots = {}
    events = {market: [] for market in review.MARKETS}
    transfers = []
    for pin, source in sorted(captures.items()):
        metadata, groups, size = _export(root, pin, source, target, history)
        digest = _bind(root, pin, metadata, groups, size)
        if metadata["format"] == review.TRANSFER_FORMAT:
            transfers.append(digest)
            continue
        market = metadata["market"]
        if metadata["format"] == review.EVENT_FORMAT:
            start = review._day(metadata.get("from_exclusive"), "event coverage start")
            events[market].append((start, digest))
        elif market in snapshots:
            raise review.EvidenceError("duplicate market snapshot")
        else:
            snapshots[market] = digest
    if set(snapshots) != set(review.MARKETS):
        raise review.EvidenceError("missing market snapshot")
    markets = {market: {"snapshot_sha256": snapshots[market],
                        "event_sha256": [digest for _, digest in sorted(events[market])]}
               for market in review.MARKETS}
    manifest = {"format": "markethub-catalog-automated-evidence-v1", "scope": review.SCOPE,
                "target_trade_date": target.isoformat(), "cutoff": review.CUTOFF_ID,
                "markets": markets, "transfers_sha256": sorted(transfers)}
    pin = _save(root, manifest, ".json")
    return review._automated_report(target, pin, manifest, root)


def import_history(inputs, target, output):
    """Stage only pinned originals. Publish the offline directory after full replay."""
    if output.is_symlink() or output.exists():
        raise review.EvidenceError("history output must be a new directory")
    inventory = review._digest(os.environ.get("MARKETHUB_CATALOG_CAPTURE_INVENTORY_SHA256"),
                               "independent acquisition inventory")
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        root = Path(temporary) / "batch"
        root.mkdir()

        def copy_original(pin, suffix):
            name = pin + suffix
            payload = review._pinned_bytes(review._local_evidence(inputs, name), pin)
            with (root / name).open("xb") as stream:
                stream.write(payload)

        copy_original(inventory, ".inventory")
        for pin in review._capture_inventory(root, target):
            copy_original(pin, ".raw")
        report = build(root, target, history=True)
        if report["decision"] == "evidence-verified":
            if target == review.FORMAL_DATED_RECOVERY_DAY:
                review.validate_catalog_originals_proof(report)
            try:
                _promote_directory(root, output)
            except FileExistsError as exc:
                raise review.EvidenceError("history output must be a new directory") from exc
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-trade-date", required=True)
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--history-output", type=Path,
                        help="Replay historical captures into a new offline evidence directory")
    args = parser.parse_args()
    try:
        target = review._day(args.target_trade_date, "target")
        if args.history_output is None:
            result = build(args.evidence_root, target)
        else:
            result = import_history(args.evidence_root, target, args.history_output)
    except (review.EvidenceError, OSError, ValueError, RecursionError) as exc:
        result = {"decision": "no-go", "production_admission": False, "blockers": [{"reason": str(exc)}]}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["decision"] == "evidence-verified" else review.NO_GO


if __name__ == "__main__":
    raise SystemExit(main())
