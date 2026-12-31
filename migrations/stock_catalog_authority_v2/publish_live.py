"""Publish an automatically reviewed current SHSE/SZSE catalog."""

from __future__ import annotations

import argparse
import io
import ipaddress
import json
import os
import re
import sys
import tarfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from importlib.machinery import PathFinder
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = "MarketHub/migrations/stock_catalog_authority_v2/"
SERVICES = "MarketHub/services/markethub_api/src/services/"
APPROVAL_FORMAT = "markethub-live-stock-catalog-approval-v2"
REVIEWER = MIGRATION + "lifecycle_review.py"
REHEARSAL_SCHEMA = MIGRATION + "rehearsal.sql"
DATED_SCHEMA = MIGRATION + "dated_rehearsal.sql"
LIVE_SCHEMA = MIGRATION + "live_publication.sql"
CALENDAR_SCHEMA = MIGRATION + "live_calendar_approval.sql"
CALENDAR_MEMBER = "QuoteMux_Packages/packages/exchange_official/calendar.py"
AUTO_REVIEW_MEMBER = MIGRATION + "auto_review_live_publication.py"
CALENDAR_FORMAT = "quotemux-exchange-calendar-report-v1"
CALENDAR_MODULE = "quotemux_packages.exchange_official.calendar"
MARKETS = ("SHSE", "SZSE")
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
        CALENDAR_SCHEMA,
        CALENDAR_MEMBER,
        AUTO_REVIEW_MEMBER,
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
select instant, day as cutoff_day, sh_day, sz_day, (day - sh_day + 1) * 2 as expected_dates,
       (select count(*) from calendar
        where trade_date >= latest.sh_day and consistent) as verified_dates,
       (select jsonb_agg(jsonb_build_array(market, to_char(trade_date, 'YYYY-MM-DD'), is_open)
                         order by market, trade_date)
        from calendar where trade_date >= latest.sh_day and consistent) as calendar_rows
from latest, boundary
"""


class LivePublicationError(ValueError):
    """The live operation lacks an approved, current candidate."""


@dataclass(frozen=True)
class CalendarReview:
    reviewed_at: datetime
    reviewed_through: date | None
    days: tuple[bool, ...]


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
            "calendar_approval_sha256",
            "independent_live_publication_review",
            "automated_review",
            "automated_review_sha256",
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
        target, catalog_pin, lifecycle._read_pinned(args.approval, catalog_pin), args.evidence_root,
        require_originals=True,
    )
    if review["decision"] != "evidence-verified":
        reasons = [blocker["reason"] for blocker in review["blockers"]]
        raise LivePublicationError(
            "the Shanghai and Shenzhen catalog review failed: " + " | ".join(reasons)
        )
    if approval["membership_sha256"] != review["membership_sha256"]:
        raise LivePublicationError("live approval belongs to a different catalog membership")
    observed = lifecycle._source_observed_at(review, args.evidence_root)
    calendar_reviews = _read_calendar_reviews(
        lifecycle, args.calendar_evidence_root, approval, release
    )
    _validate_automated_review(lifecycle, approval, release)
    return target, approval, live_pin, release, review, observed, calendar_reviews


def _validate_automated_review(lifecycle, approval: dict, release: dict) -> None:
    report = lifecycle._members(
        approval["automated_review"],
        {
            "format",
            "decision",
            "reviewer",
            "review_program_sha256",
            "approval_payload_sha256",
            "catalog_approval_sha256",
            "release_approval_sha256",
            "membership_sha256",
            "target_trade_date",
            "mode",
            "database_name",
            "expected_previous_catalog_version",
            "calendar_approval_sha256",
            "checks",
        },
        "automated live publication review",
    )
    checks = lifecycle._members(
        report["checks"],
        {
            "catalog_evidence_verified",
            "release_archive_verified",
            "runtime_replay_bound",
            "calendar_evidence_verified",
        },
        "automated review checks",
    )
    payload = {
        key: value
        for key, value in approval.items()
        if key not in {"automated_review", "automated_review_sha256"}
    }
    expected_bindings = {
        "catalog_approval_sha256": approval["catalog_approval_sha256"],
        "release_approval_sha256": approval["release_approval_sha256"],
        "membership_sha256": approval["membership_sha256"],
        "target_trade_date": approval["target_trade_date"],
        "mode": approval["mode"],
        "database_name": approval["database_name"],
        "expected_previous_catalog_version": approval["expected_previous_catalog_version"],
        "calendar_approval_sha256": approval["calendar_approval_sha256"],
    }
    if (
        report["format"] != "markethub-live-catalog-automated-review-v1"
        or report["decision"] != "approved"
        or report["reviewer"] != "MarketHub deterministic live catalog reviewer"
        or report["review_program_sha256"]
        != release["publication_member_sha256"].get(AUTO_REVIEW_MEMBER)
        or report["approval_payload_sha256"] != lifecycle._canonical_sha256(payload)
        or any(report.get(key) != value for key, value in expected_bindings.items())
        or any(value is not True for value in checks.values())
        or approval["automated_review_sha256"] != lifecycle._canonical_sha256(report)
    ):
        raise LivePublicationError("automated review receipt does not bind the verified publication")


def _load_calendar_replayer(pin: str):
    locations = None
    for component_count in range(1, len(CALENDAR_MODULE.split(".")) + 1):
        name = ".".join(CALENDAR_MODULE.split(".")[:component_count])
        # Unlike importlib.util.find_spec on a dotted name, this does not import
        # either parent package before the approved file has been verified.
        spec = PathFinder.find_spec(name, locations)
        if spec is None:
            raise LivePublicationError("the approved official calendar module is not installed")
        locations = spec.submodule_search_locations
        if locations is None and name != CALENDAR_MODULE:
            raise LivePublicationError("the official calendar parent is not an installed package")
    if spec.origin is None or spec.submodule_search_locations is not None:
        raise LivePublicationError("the installed official calendar must be a Python source file")
    path = Path(spec.origin)
    if path.name != "calendar.py":
        raise LivePublicationError("the installed official calendar must be a Python source file")
    content = _pinned_content(path, pin, limit=32 * 1024 * 1024)
    module = _load_verified_module("_markethub_official_calendar", path, content)
    replay = getattr(module, "replay_official_trading_calendar", None)
    if not callable(replay):
        raise LivePublicationError("the approved official calendar module does not export replay")
    return replay


def _read_calendar_reviews(
    lifecycle, evidence_root: Path, approval: dict, release: dict
) -> dict[tuple[str, int], CalendarReview]:
    pins = lifecycle._members(
        approval["calendar_approval_sha256"], set(MARKETS), "calendar approvals"
    )
    replay = _load_calendar_replayer(release["publication_member_sha256"][CALENDAR_MEMBER])
    reviews = {}
    seen_pins = set()
    annual_notices = set()
    for market in MARKETS:
        market_pins = pins[market]
        if not isinstance(market_pins, list) or not market_pins:
            raise LivePublicationError(f"{market} needs at least one independent calendar approval")
        for supplied_pin in market_pins:
            pin = lifecycle._digest(supplied_pin, f"{market} calendar approval")
            if pin in seen_pins:
                raise LivePublicationError("an official calendar approval was reused")
            seen_pins.add(pin)
            report = lifecycle._members(
                replay(evidence_root, pin),
                {
                    "format",
                    "exchange",
                    "year",
                    "approval_sha256",
                    "annual_notice_sha256",
                    "reviewed_through",
                    "reviewed_at_utc",
                    "rows",
                },
                f"{market} official calendar",
            )
            year = report["year"]
            if (
                report["format"] != CALENDAR_FORMAT
                or report["exchange"] != market
                or report["approval_sha256"] != pin
                or type(year) is not int
                or not 1 <= year <= 9999
            ):
                raise LivePublicationError(
                    f"{market} received a mismatched official calendar report"
                )
            annual_pin = lifecycle._digest(
                report["annual_notice_sha256"], f"{market} annual notice"
            )
            if annual_pin in annual_notices or (market, year) in reviews:
                raise LivePublicationError(
                    "official calendars must use distinct notices and market years"
                )
            annual_notices.add(annual_pin)
            reviewed_at = lifecycle._utc(
                report["reviewed_at_utc"], f"{market} calendar observation"
            )
            reviewed_through = report["reviewed_through"]
            if reviewed_through is not None:
                reviewed_through = lifecycle._day(
                    reviewed_through, f"{market} reviewed-through day"
                )
                if (
                    reviewed_through.year != year
                    or lifecycle._cutoff(reviewed_through) > reviewed_at
                ):
                    raise LivePublicationError(f"{market} calendar claims coverage before review")
            reviews[market, year] = CalendarReview(
                reviewed_at, reviewed_through, _calendar_days(lifecycle, report, market, year)
            )
    return reviews


def _calendar_days(lifecycle, report: dict, market: str, year: int) -> tuple[bool, ...]:
    start = date(year, 1, 1)
    rows = report["rows"]
    if not isinstance(rows, list) or len(rows) != (date(year, 12, 31) - start).days + 1:
        raise LivePublicationError(f"{market} calendar does not cover the entire approved year")
    days = []
    for offset, raw in enumerate(rows):
        row = lifecycle._members(
            raw, {"exchange", "trade_date", "is_open"}, f"{market} calendar date"
        )
        if (
            row["trade_date"] != (start + timedelta(days=offset)).isoformat()
            or row["exchange"] != market
            or type(row["is_open"]) is not bool
        ):
            raise LivePublicationError(f"{market} calendar dates or trading flags are inconsistent")
        days.append(row["is_open"])
    return tuple(days)


def _read_release_members(release):
    paths = release["publication_member_sha256"]
    members = {
        member: _pinned_content(_release_path(member), pin)
        for member, pin in paths.items()
        if member != CALENDAR_MEMBER
    }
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


def _official_calendar_rows(
    reviews: dict[tuple[str, int], CalendarReview], cutoff: date, target: date
) -> list[list[object]]:
    verified_rows = []
    for market in MARKETS:
        day = cutoff
        market_rows = []
        while True:
            review = reviews.get((market, day.year))
            if review is None or review.reviewed_through is None or review.reviewed_through < day:
                raise LivePublicationError(
                    f"{market} official calendar does not prove {day.isoformat()}"
                )
            is_open = review.days[(day - date(day.year, 1, 1)).days]
            market_rows.append([market, day.isoformat(), is_open])
            if is_open:
                break
            if day <= target:
                raise LivePublicationError(
                    f"{market} official calendar does not open on the target day"
                )
            day -= timedelta(days=1)
        if day != target:
            raise LivePublicationError(
                f"target is not the latest completed {market} official trading date"
            )
        verified_rows.extend(reversed(market_rows))
    return verified_rows


def _check_freshness(
    connection,
    target: date,
    observed: datetime,
    calendar_reviews: dict[tuple[str, int], CalendarReview],
) -> date:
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
    if any(review.reviewed_at > latest["instant"] for review in calendar_reviews.values()):
        raise LivePublicationError("official calendar review is after the current database clock")
    cutoff = latest["cutoff_day"]
    if _official_calendar_rows(calendar_reviews, cutoff, target) != latest["calendar_rows"]:
        raise LivePublicationError(
            "database trading dates differ from the independently reviewed calendars"
        )
    return cutoff


def _install_schema(connection, lifecycle, members, tuple_row) -> None:
    rehearsal = members[REHEARSAL_SCHEMA].decode("utf-8")
    dated = members[DATED_SCHEMA].decode("utf-8")
    live = members[LIVE_SCHEMA].decode("utf-8")
    calendar = members[CALENDAR_SCHEMA].decode("utf-8")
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
        upgraded = cursor.execute("""
            select exists (
                select 1 from pg_catalog.pg_constraint
                where conrelid = pg_catalog.to_regclass('readmodel.stock_catalog_live_admission')
                  and conname = 'stock_catalog_live_admission_calendar_check'
            )
        """).fetchone()[0]
        if not upgraded:
            lifecycle._verify_live_catalog_schema(cursor, dated, live, rehearsal)
            cursor.execute(calendar)
        lifecycle._verify_live_catalog_schema(
            cursor, dated, live, rehearsal, calendar_approval=True
        )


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
    target, approval, live_pin, release, review, observed, calendar_reviews = _inspect(args, lifecycle)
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
            _check_freshness(connection, target, observed, calendar_reviews)
            publisher._prepare_publication(connection)
            _install_schema(connection, lifecycle, members, tuple_row)
            publication, created = publisher.publish_live_stock_catalog_candidate(
                connection,
                candidate,
                approval_sha256=live_pin,
                approval=approval,
                expected_previous_catalog_version=approval["expected_previous_catalog_version"],
            )
            cutoff = _check_freshness(connection, target, observed, calendar_reviews)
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
        "calendar_approval_sha256": approval["calendar_approval_sha256"],
        "calendar_checked_through": cutoff.isoformat(),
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
        "calendar-evidence-root",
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
