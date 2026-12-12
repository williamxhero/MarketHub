"""Publish an independently approved current SHSE/SZSE catalog."""

from __future__ import annotations

import argparse
import io
import ipaddress
import json
import os
import re
import sys
import tarfile
from dataclasses import asdict
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = "MarketHub/migrations/stock_catalog_authority_v2/"
SERVICES = "MarketHub/services/markethub_api/src/services/"
APPROVAL_FORMAT = "markethub-live-stock-catalog-approval-v1"
REVIEWER = MIGRATION + "lifecycle_review.py"
REHEARSAL_SCHEMA = MIGRATION + "rehearsal.sql"
DATED_SCHEMA = MIGRATION + "dated_rehearsal.sql"
LIVE_SCHEMA = MIGRATION + "live_publication.sql"
MODULES = (
    "stock_catalog_candidate",
    "stock_name_history_publication",
    "market_data_version",
    "stock_catalog_publication",
)
RELEASE_MEMBERS = frozenset(
    {
        MIGRATION + "publish_live.py",
        DATED_SCHEMA,
        LIVE_SCHEMA,
        *(SERVICES + name + ".py" for name in ("__init__", *MODULES)),
    }
)
PREVIOUS_VERSION = re.compile(r"(?:mhc-v1|mhc-live-v2)-[0-9a-f]{64}")

LATEST_TRADING_DAY = """
with checked as (
    select pg_catalog.clock_timestamp() as instant
), local_clock as (
    select instant, instant at time zone 'Asia/Shanghai' as local_time from checked
), boundary as (
    select instant, local_time::date
        - case when local_time::time < time '15:30' then 1 else 0 end as day
    from local_clock
), calendar as (
    select case when exchange in ('SHSE','SSE') then 'SHSE' else 'SZSE' end as market,
           trade_date, bool_or(is_open) as is_open,
           count(distinct is_open) = 1 and bool_and(is_open is not null) as consistent
    from only ref.trade_calendar, boundary
    where exchange in ('SHSE','SSE','SZSE') and trade_date <= boundary.day
    group by 1, trade_date
), latest as (
    select max(trade_date) filter (where market = 'SHSE' and is_open) as sh_day,
           max(trade_date) filter (where market = 'SZSE' and is_open) as sz_day
    from calendar
)
select instant, sh_day, sz_day, (day - sh_day + 1) * 2 as expected_dates,
       (select count(*) from calendar
        where trade_date >= latest.sh_day and consistent) as verified_dates
from latest, boundary
"""


class LivePublicationError(ValueError):
    """The live operation lacks an approved, current candidate."""


def _release_path(member: str) -> Path:
    return ROOT / member.removeprefix("MarketHub/")


def _pinned_content(path: Path, pin: str, *, limit: int | None = None) -> bytes:
    if not isinstance(pin, str) or re.fullmatch(r"[0-9a-f]{64}", pin) is None:
        raise LivePublicationError("a full SHA-256 is required for " + path.name)
    if path.is_symlink() or not path.is_file():
        raise LivePublicationError("an approved file is missing or linked: " + path.name)
    with path.open("rb") as stream:
        content = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(content) > limit:
        raise LivePublicationError("approved file exceeds the input size limit: " + path.name)
    if sha256(content).hexdigest() != pin:
        raise LivePublicationError("the approved digest does not match " + path.name)
    return content


def _load_verified_module(
    name: str, filename: Path, content: bytes, *, package: bool = False
) -> ModuleType:
    module = ModuleType(name)
    module.__file__ = str(filename)
    if package:
        module.__package__ = name
        module.__path__ = []
    else:
        module.__package__ = name.rpartition(".")[0]
    sys.modules[name] = module
    exec(compile(content, str(filename), "exec", dont_inherit=True), module.__dict__)
    return module


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise LivePublicationError("release approval contains a duplicate JSON key")
    return fields


def _invalid_constant(value: str) -> None:
    raise LivePublicationError("release approval contains a nonfinite JSON number")


def _load_reviewer(args) -> ModuleType:
    # The independently pinned approval and original archive must both
    # identify the reviewer before any release code is executed.
    payload = _pinned_content(
        args.release_approval, args.release_approval_sha256, limit=32 * 1024 * 1024
    )
    try:
        approval = json.loads(
            payload, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant
        )
        if (
            approval["format"] != "markethub-catalog-release-approval-v2"
            or approval["independent_release_review"] is not True
        ):
            raise LivePublicationError("an affirmative independent release approval is required")
        pin = approval["member_sha256"][REVIEWER]
        archive_bytes = _pinned_content(args.release_archive, approval["archive_sha256"])
    except (KeyError, TypeError, RecursionError) as exc:
        raise LivePublicationError(
            "release approval does not bind an archive and lifecycle reviewer"
        ) from exc
    path = _release_path(REVIEWER)
    content = _pinned_content(path, pin, limit=32 * 1024 * 1024)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            files = [item for item in archive if item.name == REVIEWER]
            if len(files) != 1 or not files[0].isfile() or files[0].size != len(content):
                raise LivePublicationError("the native archive has no unique approved reviewer")
            archived = archive.extractfile(files[0])
            if archived is None or archived.read() != content:
                raise LivePublicationError("lifecycle reviewer differs from the native archive")
    except (tarfile.TarError, EOFError) as exc:
        raise LivePublicationError("candidate release archive is invalid") from exc
    return _load_verified_module("_markethub_live_lifecycle", path, content)


def _inspect(args, lifecycle):
    target = lifecycle._day(args.target_trade_date, "live publication target")
    catalog_pin = lifecycle._digest(args.approval_sha256, "independently retained catalog approval")
    live_pin = lifecycle._digest(
        args.live_approval_sha256, "independently retained live publication approval"
    )
    approval = lifecycle._members(
        lifecycle._read_pinned(args.live_approval, live_pin),
        {
            "format",
            "target_trade_date",
            "mode",
            "expected_previous_catalog_version",
            "database_name",
            "catalog_approval_sha256",
            "release_approval_sha256",
            "membership_sha256",
            "independent_live_publication_review",
        },
        "live publication approval",
    )
    mode = "production" if args.apply_production else "rehearsal"
    if (
        approval["format"] != APPROVAL_FORMAT
        or approval["mode"] != mode
        or approval["independent_live_publication_review"] is not True
    ):
        raise LivePublicationError(
            "an affirmative independent approval for this live publication mode is required"
        )
    if lifecycle._day(approval["target_trade_date"], "live approval date") != target:
        raise LivePublicationError("live publication approval applies to a different target date")
    prior = approval["expected_previous_catalog_version"]
    if not isinstance(prior, str) or (prior and not PREVIOUS_VERSION.fullmatch(prior)):
        raise LivePublicationError(
            "expected previous catalog version must be empty or an exact live version"
        )
    if not isinstance(approval["database_name"], str) or not approval["database_name"]:
        raise LivePublicationError("live approval must name the target database")
    if (
        approval["catalog_approval_sha256"] != catalog_pin
        or approval["release_approval_sha256"] != args.release_approval_sha256
    ):
        raise LivePublicationError(
            "live approval belongs to a different catalog approval or candidate release"
        )

    release = lifecycle._review_release(
        args, target, catalog_pin, additional_members=RELEASE_MEMBERS
    )
    review = lifecycle._report(
        target, catalog_pin, lifecycle._read_pinned(args.approval, catalog_pin), args.evidence_root
    )
    if review["decision"] != "evidence-verified":
        reasons = [blocker["reason"] for blocker in review["blockers"]]
        raise LivePublicationError(
            "the Shanghai and Shenzhen catalog review failed: " + " | ".join(reasons)
        )
    if approval["membership_sha256"] != review["membership_sha256"]:
        raise LivePublicationError("live approval belongs to a different catalog membership")
    observed = max(
        lifecycle._utc(
            lifecycle._read_pinned(args.evidence_root / f"{pin}.json", pin)["observed_at_utc"],
            "catalog source observation",
        )
        for market in review["markets"].values()
        for pin in (market["snapshot_sha256"], *market["event_sha256"])
    )
    return target, approval, live_pin, release, review, observed


def _read_release_members(release):
    paths = release["publication_member_sha256"]
    members = {member: _pinned_content(_release_path(member), pin) for member, pin in paths.items()}
    members[REHEARSAL_SCHEMA] = _pinned_content(
        _release_path(REHEARSAL_SCHEMA), release["rehearsal_schema_sha256"]
    )
    return members


def _load_services(members):
    init = SERVICES + "__init__.py"
    _load_verified_module("services", _release_path(init), members[init], package=True)
    loaded = {}
    for name in MODULES:
        member = SERVICES + name + ".py"
        loaded[name] = _load_verified_module(
            "services." + name, _release_path(member), members[member]
        )
    return loaded["stock_catalog_candidate"], loaded["stock_catalog_publication"]


def _check_database(connection, expected_name: str) -> None:
    identity = connection.execute("""
        select pg_catalog.current_database() as name,
               pg_catalog.inet_server_addr()::text as server_address,
               pg_catalog.current_setting('session_replication_role') as replication
    """).fetchone()
    address = identity["server_address"]
    if (
        identity["name"] != expected_name
        or identity["replication"] not in ("origin", "local")
        or (address is not None and not ipaddress.ip_interface(address).ip.is_loopback)
    ):
        raise LivePublicationError(
            "the PostgreSQL session does not match the approved local database"
        )


def _check_freshness(connection, target: date, observed: datetime) -> None:
    latest = connection.execute(LATEST_TRADING_DAY).fetchone()
    if (
        latest["sh_day"] is None
        or latest["sh_day"] != latest["sz_day"]
        or latest["expected_dates"] != latest["verified_dates"]
    ):
        raise LivePublicationError(
            "the Shanghai and Shenzhen calendars do not prove the latest completed session"
        )
    if target != latest["sh_day"]:
        raise LivePublicationError(
            "target is not the latest completed Shanghai and Shenzhen trading date"
        )
    if observed > latest["instant"]:
        raise LivePublicationError("catalog evidence was observed after the current database clock")


def _install_schema(connection, lifecycle, members, tuple_row) -> None:
    rehearsal = members[REHEARSAL_SCHEMA].decode("utf-8")
    dated = members[DATED_SCHEMA].decode("utf-8")
    live = members[LIVE_SCHEMA].decode("utf-8")
    with connection.cursor(row_factory=tuple_row) as cursor:
        if (
            cursor.execute(
                "select pg_catalog.to_regclass('audit.stock_catalog_v2_rehearsal')"
            ).fetchone()[0]
            is None
        ):
            cursor.execute(rehearsal)
        if (
            cursor.execute(
                "select pg_catalog.to_regclass('readmodel.stock_catalog_dated_rehearsal')"
            ).fetchone()[0]
            is None
        ):
            cursor.execute(dated)
        if (
            cursor.execute(
                "select pg_catalog.to_regclass('readmodel.stock_catalog_live_admission')"
            ).fetchone()[0]
            is None
        ):
            lifecycle._verify_dated_catalog_schema(cursor, dated)
            cursor.execute(live)
        lifecycle._verify_live_catalog_schema(cursor, dated, live, rehearsal)


def _build_candidate(candidate_module, lifecycle, target, approval_pin, review, observed):
    membership_pin = review["membership_sha256"]
    identity = lifecycle._canonical_sha256(
        {
            "scope": "live-shsz-stock-catalog",
            "target_trade_date": target.isoformat(),
            "live_approval_sha256": approval_pin,
            "membership_sha256": membership_pin,
        }
    )
    items = tuple(
        candidate_module.StockCatalogItem(
            item["code"],
            item["name"],
            item["market"],
            "",
            item["status"],
            item["listed_date"],
            item["delisted_date"] or "",
        )
        for item in sorted(review["membership"], key=lambda row: (row["code"], row["market"]))
    )
    source = candidate_module.CatalogSourceEvidence(
        approval_pin,
        membership_pin,
        "exchange_catalog_live_v2",
        observed,
        target,
        0,
        0,
        len(items),
        0,
    )
    return candidate_module.StockCatalogCandidate(
        "mhc-live-v2-" + identity, identity, items, source
    )


def _publish(args, lifecycle):
    target, approval, live_pin, release, review, observed = _inspect(args, lifecycle)
    members = _read_release_members(release)
    mode = approval["mode"]
    rehearsal = mode == "rehearsal"
    dsn_key = lifecycle.REHEARSAL_DSN_ENV if rehearsal else "MARKETHUB_CATALOG_V2_LIVE_DSN"
    dsn = os.environ.get(dsn_key)
    if not dsn:
        raise LivePublicationError("approved local database DSN is absent")
    lifecycle._require_local_catalog_dsn(
        dsn, approved_database=approval["database_name"], rehearsal=rehearsal
    )

    import psycopg
    from psycopg.rows import dict_row, tuple_row

    candidate_module, publisher = _load_services(members)
    candidate = _build_candidate(candidate_module, lifecycle, target, live_pin, review, observed)
    try:
        with psycopg.connect(
            dsn,
            row_factory=dict_row,
            application_name="markethub-live-catalog-v2",
            connect_timeout=10,
        ) as connection:
            _check_database(connection, approval["database_name"])
            # Dated staging takes these locks in the same order. Keep calendar
            # membership and the pointer fixed throughout publication.
            connection.execute(
                "select pg_catalog.pg_advisory_xact_lock("
                "pg_catalog.hashtext('markethub:stock-catalog-v2-rehearsal'))"
            )
            connection.execute(
                "select pg_catalog.pg_advisory_xact_lock("
                "pg_catalog.hashtext('markethub:stock-catalog-publication'))"
            )
            connection.execute("lock table ref.trade_calendar in share mode")
            _check_freshness(connection, target, observed)
            publisher._prepare_publication(connection)
            _install_schema(connection, lifecycle, members, tuple_row)
            publication, created = publisher.publish_live_stock_catalog_candidate(
                connection,
                candidate,
                approval_sha256=live_pin,
                approval=approval,
                expected_previous_catalog_version=approval["expected_previous_catalog_version"],
            )
            _check_freshness(connection, target, observed)
    except psycopg.Error as exc:
        raise LivePublicationError(
            "database rejected live stock catalog publication"
            + (f" ({exc.sqlstate})" if exc.sqlstate else "")
        ) from exc
    return {
        "format": "markethub-live-stock-catalog-publication-v1",
        "decision": "live-catalog-published",
        "mode": mode,
        "target_trade_date": target.isoformat(),
        "live_approval_sha256": live_pin,
        "membership_sha256": review["membership_sha256"],
        "release": release,
        "publication": {**asdict(publication), "created": created},
        "production_admission": not rehearsal,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-trade-date", required=True)
    for name in (
        "approval",
        "evidence-root",
        "release-archive",
        "release-receipt",
        "runtime-replay",
        "release-approval",
        "live-approval",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("approval-sha256", "release-approval-sha256", "live-approval-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--apply-production", action="store_true")
    parser.set_defaults(
        ordinary_facts_review=None, review_dated_rehearsal=False, stage_dated_rehearsal=False
    )
    args = parser.parse_args()
    try:
        result = _publish(args, _load_reviewer(args))
    except (OSError, ValueError, ImportError) as exc:
        if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError):
            reason = str(exc)
        else:
            reason = "approved release files or runtime dependencies could not be loaded"
        result = {
            "decision": "no-go",
            "blockers": [{"reason": reason}],
            "production_admission": False,
        }
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["decision"] == "live-catalog-published" else 20


if __name__ == "__main__":
    raise SystemExit(main())
