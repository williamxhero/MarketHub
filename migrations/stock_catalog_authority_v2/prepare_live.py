"""Prepare and replay both live catalog manifests without opening a database."""

import argparse
import io
import json
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import lifecycle_review as review
import publish_live as live
from import_snapshots import _promote_directory, _save


class CatalogReviewError(review.EvidenceError):
    def __init__(self, blockers):
        self.blockers = blockers
        super().__init__(
            " | ".join(
                f"{item.get('market', item.get('receipt_sha256', 'catalog'))}: {item['reason']}"
                for item in blockers
            )
        )


def release_manifest(args):
    receipt = review._read_pinned(args.release_receipt, args.receipt_sha256)
    if not isinstance(receipt, dict) or set(receipt) != {
        "archive_sha256",
        "release_inputs",
        "archive_path",
    }:
        raise review.EvidenceError("invalid archive preparation receipt")
    archive_pin = review._digest(receipt["archive_sha256"], "archive")
    content = live._pinned_content(args.release_archive, archive_pin)
    required = (
        review.RELEASE_MEMBERS
        | live.RELEASE_MEMBERS
        | {
            review.PROVIDER_ROOT + module + ".py"
            for module in ("__init__", "source", "contracts", "http", "replay")
        }
    )
    members = {}
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
        for item in archive:
            if item.name not in required:
                continue
            if item.name in members or item.type != tarfile.REGTYPE:
                raise review.EvidenceError("duplicate or nonregular release member")
            with archive.extractfile(item) as stream:
                members[item.name] = review._stream_sha256(stream)
    if members.keys() != required:
        raise review.EvidenceError(
            "missing release members: " + ", ".join(sorted(required - members.keys()))
        )
    return {
        "format": review.RELEASE_APPROVAL_FORMAT,
        "review_mode": "automated",
        "target_trade_date": args.target_trade_date,
        "archive_sha256": archive_pin,
        "release_inputs": receipt["release_inputs"],
        "release_receipt_sha256": args.receipt_sha256,
        "runtime_replay_sha256": args.runtime_replay_sha256,
        "catalog_approval_sha256": args.approval_sha256,
        "member_sha256": members,
    }


def prepare(args):
    target = review._day(args.target_trade_date, "target")
    for key in ("receipt_sha256", "runtime_replay_sha256", "approval_sha256"):
        review._digest(getattr(args, key), key)
    evidence = review._members(
        review._read_pinned(args.approval, args.approval_sha256),
        {
            "format",
            "scope",
            "target_trade_date",
            "cutoff",
            "markets",
            "transfers_sha256",
        },
        "automated catalog manifest",
    )
    if (
        evidence["format"] != "markethub-catalog-automated-evidence-v1"
        or evidence["scope"] != review.SCOPE
        or evidence["cutoff"] != review.CUTOFF_ID
        or evidence["target_trade_date"] != args.target_trade_date
    ):
        raise review.EvidenceError("wrong dated catalog manifest")
    report = review._automated_report(
        target, args.approval_sha256, evidence, args.evidence_root
    )
    if report["decision"] != "evidence-verified":
        raise CatalogReviewError(report["admission_blockers"])
    release = release_manifest(args)
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        release_pin = _save(root, release, ".json")
        approval = {
            "format": live.APPROVAL_FORMAT,
            "review_mode": "automated",
            "mode": "production" if args.apply_production else "rehearsal",
            "target_trade_date": args.target_trade_date,
            "database_name": args.database_name,
            "expected_previous_catalog_version": args.expected_previous_catalog_version,
            "catalog_approval_sha256": args.approval_sha256,
            "release_approval_sha256": release_pin,
            "membership_sha256": report["membership_sha256"],
            "calendar_approval_sha256": {
                "SHSE": args.shse_calendar,
                "SZSE": args.szse_calendar,
            },
        }
        live_pin = _save(root, approval, ".json")
        checked = argparse.Namespace(
            **vars(args),
            release_approval=root / (release_pin + ".json"),
            release_approval_sha256=release_pin,
            live_approval=root / (live_pin + ".json"),
            live_approval_sha256=live_pin,
            ordinary_facts_review=None,
            review_dated_rehearsal=False,
            stage_dated_rehearsal=False,
        )
        lifecycle = live._load_reviewer(checked)
        verified = live._inspect(checked, lifecycle)[3]
        live._read_release_members(verified)
        calendars = live._read_calendar_reviews(
            lifecycle, args.calendar_evidence_root, approval, verified
        )
        for market in live.MARKETS:
            calendar = calendars.get((market, target.year))
            if (
                calendar is None
                or calendar.reviewed_through is None
                or calendar.reviewed_through < target
                or not calendar.days[target.timetuple().tm_yday - 1]
            ):
                raise review.EvidenceError(
                    f"{market} calendar does not establish an open target day"
                )
        output = args.output
        if output.is_symlink() or output.exists():
            raise review.EvidenceError("output directory already exists")
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(
            prefix=f".{output.name}-", dir=output.parent
        ) as staging:
            staging_path = Path(staging)
            _save(staging_path, release, ".json")
            _save(staging_path, approval, ".json")
            try:
                _promote_directory(staging_path, output)
            except FileExistsError as exc:
                raise review.EvidenceError(
                    "output directory appeared during manifest preparation"
                ) from exc
    return {
        "decision": "manifests-verified",
        "mode": approval["mode"],
        "release_approval_sha256": release_pin,
        "live_approval_sha256": live_pin,
        "membership_sha256": report["membership_sha256"],
        "production_admission": False,
        "production_write": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "target-trade-date",
        "approval-sha256",
        "receipt-sha256",
        "runtime-replay-sha256",
        "database-name",
        "expected-previous-catalog-version",
    ):
        parser.add_argument("--" + name, required=True)
    for name in (
        "approval",
        "evidence-root",
        "calendar-evidence-root",
        "release-archive",
        "release-receipt",
        "runtime-replay",
        "output",
    ):
        parser.add_argument("--" + name, required=True, type=Path)
    for market in ("shse", "szse"):
        parser.add_argument("--" + market + "-calendar", action="append", required=True)
    parser.add_argument(
        "--production-manifest", dest="apply_production", action="store_true"
    )
    args = parser.parse_args()
    try:
        result = prepare(args)
    except (ValueError, OSError, ImportError, tarfile.TarError, EOFError) as exc:
        result = {
            "decision": "no-go",
            "reason": str(exc),
            "production_admission": False,
            "production_write": False,
        }
        if isinstance(exc, CatalogReviewError):
            result.update(stage="catalog", blockers=exc.blockers)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["decision"] == "manifests-verified" else review.NO_GO


if __name__ == "__main__":
    raise SystemExit(main())
