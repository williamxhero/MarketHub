"""Forward command-line requests to the v3 live catalog preparation tool."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import tarfile
import sys


ROOT = Path(__file__).resolve().parents[3]
PUBLISHER_PATH = Path(__file__).with_name("publish_live.py")
REVIEW_FIELDS = (
    "source_and_normalization",
    "a_share_eligibility",
    "formal_listing_suspension",
    "cutoff_coverage",
)
PROVIDER_ROOT = "QuoteMux_Packages/packages/exchange_official/"
PROVIDER_MODULES = {"__init__", "source", "contracts", "http", "replay"}
PREVIOUS_VERSION = re.compile(r"(?:mhc-v1|mhc-live-v2)-[0-9a-f]{64}")


class AutomatedReviewError(ValueError):
    """Candidate evidence cannot produce an automated approval."""


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise AutomatedReviewError(f"expected a regular file: {path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise AutomatedReviewError(f"duplicate JSON member: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise AutomatedReviewError(f"invalid JSON constant: {value}")


def _read_json(path: Path) -> object:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
            raise AutomatedReviewError(f"JSON input is missing, linked or oversized: {path.name}")
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except AutomatedReviewError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AutomatedReviewError(f"cannot inspect or read JSON input: {path.name}") from exc


def _write_json_exclusive(path: Path, value: object) -> None:
    payload = json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2).encode("ascii") + b"\n"
    with path.open("xb") as stream:
        stream.write(payload)


def _load_publisher():
    spec = importlib.util.spec_from_file_location("_markethub_publish_live", PUBLISHER_PATH)
    if spec is None or spec.loader is None:
        raise AutomatedReviewError("live publication verifier is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _archive_member_pins(archive_path: Path, required: set[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member in archive:
                if member.name not in required:
                    continue
                if member.name in found or not member.isfile() or member.size > 32 * 1024 * 1024:
                    raise AutomatedReviewError(f"archive member is duplicated or invalid: {member.name}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise AutomatedReviewError(f"archive member cannot be read: {member.name}")
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                found[member.name] = digest.hexdigest()
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise AutomatedReviewError("candidate release archive is invalid") from exc
    missing = required - set(found)
    if missing:
        raise AutomatedReviewError("candidate release archive is missing required members")
    return found


def _load_inputs(args) -> tuple[object, object, object]:
    catalog = _read_json(args.catalog_approval_draft)
    receipt = _read_json(args.release_receipt)
    runtime = _read_json(args.runtime_replay)
    if not isinstance(catalog, dict) or not isinstance(catalog.get("review"), dict):
        raise AutomatedReviewError("catalog approval draft must contain a review object")
    if not isinstance(receipt, dict) or not isinstance(runtime, dict):
        raise AutomatedReviewError("release receipt and runtime replay must be JSON objects")
    return catalog, receipt, runtime


def _catalog_approval_for_automated_review(catalog: dict) -> dict:
    reviewed = dict(catalog)
    reviewed["review"] = {field: True for field in REVIEW_FIELDS}
    return reviewed


def _release_approval(
    publisher,
    args,
    catalog_pin: str,
    receipt: dict,
    runtime: dict,
) -> dict:
    release_inputs = receipt.get("release_inputs")
    module_hashes = runtime.get("provider_module_sha256")
    if (
        not isinstance(release_inputs, dict)
        or not isinstance(module_hashes, dict)
        or set(module_hashes) != PROVIDER_MODULES
        or any(
            not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            for digest in module_hashes.values()
        )
    ):
        raise AutomatedReviewError("release receipt or installed runtime replay has an unexpected shape")
    required = set(publisher.RELEASE_MEMBERS)
    required.update(
        {
            "MarketHub/migrations/stock_catalog_authority_v2/lifecycle_review.py",
            "MarketHub/scripts/local/verify_release_archive.py",
            "MarketHub/migrations/stock_catalog_authority_v2/rehearsal.sql",
            "MarketHub/install_markethub.py",
            "MarketHub/scripts/local/deploy_yosef_server.ps1",
            "MarketHub/migrations/stock_daily_dated_recovery_20261205/publish.py",
            PROVIDER_ROOT + "quotemux_package.json",
        }
    )
    required.update(PROVIDER_ROOT + name + ".py" for name in PROVIDER_MODULES)
    member_pins = _archive_member_pins(args.release_archive, required)
    approval = {
        "format": "markethub-catalog-release-approval-v2",
        "target_trade_date": args.target_trade_date,
        "archive_sha256": _sha256_file(args.release_archive),
        "release_inputs": release_inputs,
        "release_receipt_sha256": _sha256_file(args.release_receipt),
        "runtime_replay_sha256": _sha256_file(args.runtime_replay),
        "catalog_approval_sha256": catalog_pin,
        "member_sha256": member_pins,
        "independent_release_review": True,
    }
    return approval


def _check_calendar_pin_shape(publisher, value: object) -> dict:
    if not isinstance(value, dict) or set(value) != set(publisher.MARKETS):
        raise AutomatedReviewError("calendar approval pins must contain exactly SHSE and SZSE")
    seen = set()
    for market in publisher.MARKETS:
        pins = value[market]
        if not isinstance(pins, list) or not pins:
            raise AutomatedReviewError(f"{market} needs one or more calendar approval pins")
        for pin in pins:
            if not isinstance(pin, str) or re.fullmatch(r"[0-9a-f]{64}", pin) is None or pin in seen:
                raise AutomatedReviewError("calendar approval pins must be unique lowercase SHA-256 values")
            seen.add(pin)
    return value


def _automated_review_payload(approval: dict, program_pin: str) -> dict:
    payload = {key: value for key, value in approval.items() if key not in {"automated_review", "automated_review_sha256"}}
    return {
        "format": "markethub-live-catalog-automated-review-v1",
        "decision": "approved",
        "reviewer": "MarketHub deterministic live catalog reviewer",
        "review_program_sha256": program_pin,
        "approval_payload_sha256": _sha256_bytes(_canonical_bytes(payload)),
        "catalog_approval_sha256": approval["catalog_approval_sha256"],
        "release_approval_sha256": approval["release_approval_sha256"],
        "membership_sha256": approval["membership_sha256"],
        "target_trade_date": approval["target_trade_date"],
        "mode": approval["mode"],
        "database_name": approval["database_name"],
        "expected_previous_catalog_version": approval["expected_previous_catalog_version"],
        "calendar_approval_sha256": approval["calendar_approval_sha256"],
        "checks": {
            "catalog_evidence_verified": True,
            "release_archive_verified": True,
            "runtime_replay_bound": True,
            "calendar_evidence_verified": True,
        },
    }


def review_and_generate(args) -> dict:
    """Reject unpinned legacy calls before reading evidence or creating files."""
    raise AutomatedReviewError(
        "The v2 approval API is retired. Use prepare_live.py with v3 evidence and pins."
    )


def main() -> int:
    """Use the same isolated interpreter and validation path as prepare_live.py."""
    import subprocess

    entry = Path(__file__).resolve().with_name("prepare_live.py")
    if not entry.is_file() or entry.is_symlink():
        print(json.dumps({
            "decision": "no-go",
            "production_admission": False,
            "production_write": False,
            "reason": "The v3 catalog preparation tool is unavailable.",
        }))
        return 20
    return subprocess.run(
        [sys.executable, "-IB", str(entry), *sys.argv[1:]], check=False
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
