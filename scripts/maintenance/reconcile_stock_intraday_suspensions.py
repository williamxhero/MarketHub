"""Confirm zero-turnover daily rows against source-native full-day suspensions.

Only source-native full-day suspension evidence can exclude a code-day from the
240-minute capture obligation. Only the configured AKShare/Eastmoney interval is eligible by default. An
explicit ``--allow-sina-hq`` opt-in may use exact-date Sina HQ status=03
evidence for unresolved candidates. Ambiguous rows remain visible and fail the job.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

import psycopg
from quotemux.stock_scope import STOCK_FINANCIAL_MARKET_SCOPE, stock_in_scope, stock_market_condition


Candidate = tuple[str, str, str, int, str] | tuple[str, str, str, int, str, str]
EXCHANGE_TIMEZONE = timezone(timedelta(hours=8))


EASTMONEY_SOURCE = "Eastmoney.RPT_CUSTOM_SUSPEND_DATA_INTERFACE"
EASTMONEY_SOURCE_MARKER = "suspend_tfp_em_active_on_trade_date"
EASTMONEY_MARKETS = {"SHSE": "SH", "SZSE": "SZ"}
SINA_HQ_SOURCE = "Sina.hq.sinajs.cn"
SINA_HQ_SOURCE_MARKER = "sina_hq_status_03_exact_target_day"
EASTMONEY_FIELDS = {
    "代码": "SECURITY_CODE", "停牌时间": "SUSPEND_START_TIME", "停牌截止时间": "SUSPEND_END_TIME",
    "停牌期限": "SUSPEND_EXPIRE", "预计复牌时间": "PREDICT_RESUME_DATE", "所属市场": "TRADE_MARKET",
    "SECUCODE": "SECUCODE",
}


def service_environment() -> None:
    script = Path(__file__).resolve()
    # Installed scripts live under <runtime>/scripts. A checkout instead lives
    # under <workspace>/MarketHub/scripts/maintenance.
    default_root = (script.parents[1] if script.parent.name == "scripts" else
                    Path(os.getenv("MARKETHUB_CODE_ROOT") or script.parents[3]) / "runtime")
    runtime = Path(os.getenv("MARKETHUB_RUNTIME_ROOT") or default_root).expanduser()
    env_path = Path(os.getenv("MARKETHUB_ENV_PATH") or runtime / "env/markethub.env").expanduser()
    lines = env_path.read_text(encoding="utf-8").splitlines()
    requested_root = os.getenv("MARKETHUB_RUNTIME_ROOT")
    if requested_root and any(line.startswith("MARKETHUB_RUNTIME_ROOT=") and line.split("=", 1)[1] != requested_root
                              for line in lines):
        raise ValueError(f"Conflicting MARKETHUB_RUNTIME_ROOT in {env_path}")
    for raw in lines:
        if raw and not raw.startswith("#") and "=" in raw:
            key, value = raw.split("=", 1)
            os.environ.setdefault(key, value)
    runtime = Path(os.getenv("MARKETHUB_RUNTIME_ROOT") or runtime).expanduser()
    if not runtime.is_absolute():
        raise ValueError("MARKETHUB_RUNTIME_ROOT must be absolute")
    os.environ["MARKETHUB_RUNTIME_ROOT"] = str(runtime)
    workspace = Path(os.getenv("MARKETHUB_CODE_ROOT") or (
        "/data/MarketHub2/current" if runtime == Path("/data/markethub") else runtime.parent
    )).expanduser()
    if not workspace.is_absolute():
        raise ValueError("MARKETHUB_CODE_ROOT must be absolute")
    os.environ["MARKETHUB_CODE_ROOT"] = str(workspace)
    os.environ.setdefault("MARKETHUB_DATA_ROOT", str(runtime / "store"))
    os.environ.setdefault("QUOTEMUX_RUNTIME_ROOT", str(runtime / "runtime"))
    os.environ.setdefault("QUOTEMUX_CACHE_PAYLOAD_ROOT", str(runtime / "cache_payloads"))
    os.environ.setdefault("QUOTEMUX_PACKAGE_REPO_SPEC", str(workspace / "QuoteMux_Packages"))
    os.environ.setdefault("QUOTEMUX_PACKAGE_VENV_ROOT", str(runtime / "package_venvs" / os.getenv("MARKETHUB_RELEASE", "")))
    for directory in (workspace / "QuoteMux/src", workspace / "MarketHub/services/markethub_api/src"):
        path = str(directory)
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)


def api_json(base: str, path: str, *, post: bool = False) -> object:
    request = Request(f"{base}{path}", data=b"" if post else None, method="POST" if post else "GET")
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def require_stable_daily_snapshot(before: object, after: object) -> None:
    """Allow unrelated minute writes while guarding the daily facts being reconciled."""
    if not isinstance(before, dict) or not isinstance(after, dict) or after.get("status") != "ok":
        raise RuntimeError("MarketHub health changed during suspension source probe")
    before_datasets, after_datasets = before.get("dataset_versions"), after.get("dataset_versions")
    if not isinstance(before_datasets, dict) or not isinstance(after_datasets, dict):
        raise RuntimeError("MarketHub daily dataset version unavailable during suspension source probe")
    before_daily = before_datasets.get("stock_daily_1d")
    after_daily = after_datasets.get("stock_daily_1d")
    if not before_daily or not after_daily or (before.get("version"), before_daily) != (after.get("version"), after_daily):
        raise RuntimeError("MarketHub release/stock daily dataset version changed during suspension source probe")


def db_connection() -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"], port=os.environ["MARKETHUB_DB_PORT"],
        dbname=os.environ["MARKETHUB_DB_NAME"], user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"], connect_timeout=15,
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _session_boundary(value: object) -> tuple[date | None, time | None]:
    if value is None or value == "":
        return None, None
    text = str(value).strip().replace("/", "-")
    timestamp = datetime.fromisoformat(text)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(EXCHANGE_TIMEZONE)
    return timestamp.date(), timestamp.time() if len(text) > 10 else None


def _reconcile_stock(market: object, code: object) -> bool:
    return (
        isinstance(market, str) and market in EASTMONEY_MARKETS
        and isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) is not None
        and stock_in_scope(code, market)
    )


def _stock_condition(alias: str) -> str:
    return f"btrim({alias}.code) ~ '^[0-9]{{6}}$' and {stock_market_condition(alias)}"


def _eastmoney_active_codes(records: list[dict[str, object]], target_date: str) -> tuple[str, ...]:
    """Only an interval covering the full exchange session qualifies."""
    target = date.fromisoformat(target_date)
    active: set[str] = set()
    for row in records:
        code = str(row.get("代码", "")).strip()
        if not re.fullmatch(r"[0-9]{6}", code):
            continue
        try:
            start, starts_at = _session_boundary(row.get("停牌时间"))
            end, ends_at = _session_boundary(row.get("停牌截止时间"))
            resume, _ = _session_boundary(row.get("预计复牌时间"))
        except (ValueError, OverflowError):
            continue
        if not start or start > target or (resume and resume <= target) or (end and end < target):
            continue
        if start == target and starts_at is not None and starts_at > time(9, 30):
            continue
        if end == target and ends_at is not None and ends_at < time(15):
            continue
        duration = row.get("停牌期限")
        if duration == "停牌一天":
            if start != target or end != target or starts_at is None or ends_at is None:
                continue
        elif duration == "连续停牌":
            if (start == target and starts_at is None) or (end == target and ends_at is None):
                continue
        elif duration or "native_record" in row:
            # Only legacy date-only observations omit the duration entirely.
            continue
        active.add(code)
    return tuple(sorted(active))


def _eastmoney_identity_matches(row: dict[str, object], market: str, code: str) -> bool:
    if not _reconcile_stock(market, code) or str(row.get("代码", "")).strip() != code:
        return False
    if "native_record" in row:
        native = row["native_record"]
        if not isinstance(native, dict) or any(row.get(key) != native.get(field) for key, field in EASTMONEY_FIELDS.items()):
            return False
    expected = EASTMONEY_MARKETS[market]
    secucode = str(row.get("SECUCODE") or "").strip().upper()
    if secucode and secucode != f"{code}.{expected}":
        return False
    market_text = str(row.get("所属市场") or "").strip()
    if not market_text:
        return bool(secucode)
    suffixes = {suffix for name, suffix in (("上交所", "SH"), ("深交所", "SZ"), ("北交所", "BJ"), ("北京", "BJ"))
                if name in market_text}
    return suffixes == {expected}


def _sina_hq_record(market: str, code: str, target_date: str) -> dict[str, object] | None:
    """Fetch one exact Sina HQ quote and retain auditable raw response metadata."""
    if not _reconcile_stock(market, code):
        return None
    symbol = f"{EASTMONEY_MARKETS[market].lower()}{code}"
    url = f"https://hq.sinajs.cn/list={symbol}"
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 (QuantResearch qr792)", "Referer": "https://finance.sina.com.cn/"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = response.read()
    except Exception:
        return None
    return _parse_sina_payload(symbol, payload)


def _parse_sina_payload(symbol: str, payload: bytes) -> dict[str, object]:
    # The wire encoding can differ from UTF-8. Preserve bytes even on parse failure.
    record: dict[str, object] = {
        "symbol": symbol, "source_url": f"https://hq.sinajs.cn/list={symbol}",
        "raw_sha256": hashlib.sha256(payload).hexdigest(),
        "raw_base64": base64.b64encode(payload).decode("ascii"),
    }
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = payload.decode("gb18030")
        except UnicodeDecodeError:
            return {**record, "parse_status": "invalid_encoding"}
    record["raw_response"] = text
    match = re.fullmatch(rf'\s*var\s+hq_str_{re.escape(symbol)}="([^"]*)";?\s*', text)
    if not match:
        return {**record, "parse_status": "invalid_payload"}
    fields = match[1].split(",")
    if len(fields) < 33:
        return {**record, "parse_status": "short_payload", "field_count": len(fields)}
    return {
        **record, "status_field_32": fields[32].strip(),
        "quote_date": fields[30].strip(), "quote_time": fields[31].strip(),
        "parse_status": "ok",
    }


def _verify_sina_evidence(qualified: list[dict]) -> None:
    for row in qualified:
        if row.get("source") != SINA_HQ_SOURCE:
            continue
        record = row.get("source_record")
        if not isinstance(record, dict) or not isinstance(record.get("raw_base64"), str):
            raise ValueError("Missing original Sina HQ response")
        payload = base64.b64decode(record["raw_base64"], validate=True)
        if not _confirmed_suspension_source(row) or row.get("source_code") != record["symbol"]:
            raise ValueError("Invalid Sina HQ suspension identity")
        parsed = _parse_sina_payload(record["symbol"], payload)
        if parsed["parse_status"] != "ok" or any(record.get(k) != v for k, v in parsed.items()):
            raise ValueError("Sina HQ suspension evidence differs from original response")


def _sina_hq_identity_matches(row: dict[str, object], market: str, code: str, target_date: str) -> bool:
    if not _reconcile_stock(market, code):
        return False
    expected_symbol = f"{EASTMONEY_MARKETS[market].lower()}{code}"
    return (row.get("symbol") == expected_symbol and row.get("parse_status") == "ok"
            and row.get("status_field_32") == "03" and row.get("quote_date") == target_date
            and isinstance(row.get("raw_sha256"), str) and bool(row.get("raw_sha256"))
            and isinstance(row.get("source_url"), str)
            and row["source_url"] == f"https://hq.sinajs.cn/list={expected_symbol}")


def _scoped_sina_hq_rows(
    target_date: str,
    targets: list[Candidate],
    allowed_codes: set[tuple[str, str]] | None = None,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for market, code, day, *_rest in targets:
        if day != target_date or not _reconcile_stock(market, code):
            continue
        if allowed_codes is not None and (market, code) not in allowed_codes:
            continue
        record = _sina_hq_record(market, code, target_date)
        if record is not None:
            rows.append({**record, "market": market, "code": code})
    return rows


def _scoped_eastmoney_rows(target_date: str) -> list[dict[str, object]]:
    # The upstream endpoint accepts only a date. Keep native evidence for
    # confirmed Shanghai and Shenzhen identities from its response.
    return [
        row for row in _eastmoney_rows(target_date)
        if any(_eastmoney_identity_matches(row, market, str(row.get("代码", "")).strip())
               for market in EASTMONEY_MARKETS)
    ]


def _eastmoney_rows(target_date: str) -> list[dict[str, object]]:
    # Read the published snapshot directly. Config runtime initialization can
    # synthesize a default profile and import packages outside this contract.
    from quotemux.capabilities import get_capability_config_root
    from quotemux.config_runtime.models import build_runtime_snapshot
    from quotemux.config_runtime.store import RuntimeConfigStore
    from quotemux.source_packages.instance_context import use_source_instance
    from quotemux.source_packages.registry import _activate_import_roots

    store = RuntimeConfigStore(Path(os.environ["QUOTEMUX_RUNTIME_ROOT"]))
    active = store.read_state().active_profile_id
    profiles = [item for item in store.read_profiles() if item.profile_id == active]
    if not active or len(profiles) != 1:
        raise RuntimeError("Expected exactly one active QuoteMux profile for suspension reconciliation")
    profile = profiles[0]
    contract = "stocks.quotes.daily_snapshot"
    ids = {item.instance_id for item in profile.source_instances}
    policies = [item for item in profile.contract_policy_overrides
                if get_capability_config_root(item.contract_name) == contract]
    if "" in ids or len(ids) != len(profile.source_instances) or len(policies) != 1:
        raise RuntimeError("Invalid QuoteMux snapshot instances or policy")
    order = policies[0].source_order
    if len(set(order)) != len(order) or not set(order) <= ids:
        raise RuntimeError("Ambiguous or unknown QuoteMux snapshot source")
    snapshot = build_runtime_snapshot(profile)
    instances = snapshot.get_contract_source_instances(contract, ())
    # Some published profiles leave this maintenance-only contract in auto
    # mode with an empty source_order.  The AKShare instance is still enabled
    # globally and is the source implemented by this reconciler.  Resolve that
    # single enabled instance explicitly instead of treating an empty order as
    # a missing provider.  Multiple enabled AKShare instances remain unsafe and
    # fail closed.
    if not instances and not policies[0].source_order:
        instances = tuple(
            item for item in snapshot.list_enabled_source_instances()
            if item.package_id == "akshare"
        )
    instance = next((item for item in instances if item.package_id == "akshare" and item.enabled), None)
    if instance is None:
        raise RuntimeError("AKShare snapshot source instance unavailable")
    _activate_import_roots(store.read_import_roots())
    with use_source_instance(instance):
        from quotemux_packages.akshare.suspensions import get_stock_suspension_records

        return [
            {**{key: row.get(field) for key, field in EASTMONEY_FIELDS.items()}, "native_record": row}
            for row in get_stock_suspension_records(target_date)
        ]


def _snapshot_shortfall_codes(target_date: str) -> tuple[str, ...]:
    return _eastmoney_active_codes(_scoped_eastmoney_rows(target_date), target_date)


def _explicit_sina_hq_candidates(
    connection: psycopg.Connection,
    target_date: str,
    codes: tuple[tuple[str, str], ...],
) -> list[Candidate]:
    """Return only explicitly requested active identities absent from daily facts."""
    if not codes:
        return []
    if not target_date:
        raise ValueError("--target-date is required with --sina-hq-codes")
    placeholders = ", ".join(["(%s, %s)"] * len(codes))
    params: list[object] = [target_date, target_date, target_date, target_date]
    for market, code in codes:
        params.extend((market, code))
    params.extend((target_date, target_date, target_date))
    with connection.cursor() as cursor:
        cursor.execute(
            f"""select stock.market, btrim(stock.code), %s::date,
                              greatest(coalesce(coverage.row_count, 0), (
                                  select count(*) from fact.stock_bar_1m minute
                                  where minute.market=stock.market and minute.code=stock.code
                                    and minute.bar_time >= %s::date
                                    and minute.bar_time < %s::date + interval '1 day'
                              ))
                       from ref.stock stock
                       left join readmodel.stock_bar_1m_daily_coverage coverage
                         on coverage.market=stock.market and coverage.code=stock.code
                        and coverage.trade_date=%s::date
                       where (stock.market, btrim(stock.code)) in ({placeholders})
                         and {_stock_condition('stock')}
                         and stock.listed_date <= %s::date
                         and (stock.delisted_date is null or stock.delisted_date > %s::date)
                         and stock.identity_status = 'authoritative'
                         and not exists (
                             select 1 from fact.stock_daily_1d daily
                             where daily.market=stock.market and daily.code=stock.code
                               and daily.trade_date=%s::date
                         )
                       order by stock.market, stock.code""",
            tuple(params),
        )
        return [
            (str(market), str(code), str(day), int(bars), "snapshot_shortfall_no_daily")
            for market, code, day, bars in cursor.fetchall()
        ]


def candidates(
    connection: psycopg.Connection,
    target_date: str,
    *,
    include_snapshot_shortfall: bool = False,
    sina_hq_codes: tuple[tuple[str, str], ...] = (),
) -> list[Candidate]:
    if include_snapshot_shortfall and not target_date:
        raise ValueError("--target-date is required with --include-snapshot-shortfall")
    # bar_time is an exchange-local timestamp without time zone. Coverage can
    # lag ingestion, so positive evidence from either source must block a write.
    with connection.cursor() as cursor:
        cursor.execute(
            f"""select daily.market, btrim(daily.code), daily.trade_date::text,
                      greatest(coalesce(coverage.row_count, 0), (
                          select count(*) from fact.stock_bar_1m minute
                          where minute.market=daily.market and minute.code=daily.code
                            and minute.bar_time >= daily.trade_date
                            and minute.bar_time < daily.trade_date + interval '1 day'
                      )), daily.xmin::text
               from fact.stock_daily_1d daily
               left join readmodel.stock_bar_1m_daily_coverage coverage
                 on coverage.market=daily.market and coverage.code=daily.code
                and coverage.trade_date=daily.trade_date
               where daily.trade_date = coalesce(%s::date, (
                   select max(recent.trade_date) from fact.stock_daily_1d recent where {_stock_condition('recent')}
               ))
                 and {_stock_condition('daily')}
                 and daily.volume = 0
                 and daily.amount is not null and abs(daily.amount) <= 1e-12
                 and daily.is_suspended is false
               order by daily.market, daily.code""",
            (target_date or None,),
        )
        result = [
            (str(market), str(code), str(day), int(bars), "daily_row", str(revision))
            for market, code, day, bars, revision in cursor.fetchall()
        ]
        if include_snapshot_shortfall:
            shortfall_codes = _snapshot_shortfall_codes(target_date)
            if shortfall_codes:
                cursor.execute(
                    f"""select stock.market, btrim(stock.code), %s::date,
                              greatest(coalesce(coverage.row_count, 0), (
                                  select count(*) from fact.stock_bar_1m minute
                                  where minute.market=stock.market and minute.code=stock.code
                                    and minute.bar_time >= %s::date
                                    and minute.bar_time < %s::date + interval '1 day'
                              ))
                       from ref.stock stock
                       left join readmodel.stock_bar_1m_daily_coverage coverage
                         on coverage.market=stock.market and coverage.code=stock.code
                        and coverage.trade_date=%s::date
                       where stock.code = any(%s::text[])
                         and {_stock_condition('stock')}
                         and stock.listed_date <= %s::date
                         and (stock.delisted_date is null or stock.delisted_date > %s::date)
                         and stock.identity_status = 'authoritative'
                         and not (stock.market = 'SHSE' and left(stock.code, 3) = '900')
                         and not (stock.market = 'SZSE' and left(stock.code, 3) = '200')
                         and not exists (
                             select 1 from fact.stock_daily_1d daily
                             where daily.market=stock.market and daily.code=stock.code
                               and daily.trade_date=%s::date
                         )
                       order by stock.market, stock.code""",
                    (target_date, target_date, target_date, target_date, list(shortfall_codes),
                     target_date, target_date, target_date),
                )
                result.extend(
                    (str(market), str(code), str(day), int(bars), "snapshot_shortfall_no_daily")
                    for market, code, day, bars in cursor.fetchall()
                )
        if sina_hq_codes:
            explicit = _explicit_sina_hq_candidates(connection, target_date, sina_hq_codes)
            existing = {(row[0], row[1], row[2]) for row in result}
            result.extend(row for row in explicit if (row[0], row[1], row[2]) not in existing)
    if len(result) > 100:
        raise RuntimeError(f"suspension candidate count {len(result)} exceeds safety bound 100")
    return result


def source_probe(
    targets: list[Candidate], *, allow_sina_hq: bool = False,
    sina_hq_codes: tuple[tuple[str, str], ...] = (),
) -> tuple[list[dict], list[dict], list[dict]]:
    targets = [row for row in targets if _reconcile_stock(row[0], row[1])]
    dates = sorted({str(row[2]) for row in targets})
    raw: list[dict] = []
    qualified: list[dict] = []
    residual: list[dict] = []
    for target_date in dates:
        date_arg = target_date.replace("-", "")
        source_rows = _scoped_eastmoney_rows(target_date)
        raw.append({"source": EASTMONEY_SOURCE, "target_date": target_date,
                    "request": {"date": date_arg}, "market_scope": STOCK_FINANCIAL_MARKET_SCOPE, "rows": source_rows})
        active_by_code: dict[str, list[dict[str, object]]] = {}
        for source_row in source_rows:
            for code in _eastmoney_active_codes([source_row], target_date):
                active_by_code.setdefault(code, []).append(source_row)
        sina_by_code: dict[str, list[dict[str, object]]] = {}
        if allow_sina_hq:
            sina_rows = _scoped_sina_hq_rows(target_date, targets, set(sina_hq_codes) or None)
            raw.append({"source": SINA_HQ_SOURCE, "target_date": target_date,
                        "request": {"exact_candidates": sorted({row[1] for row in targets if row[2] == target_date})},
                        "market_scope": STOCK_FINANCIAL_MARKET_SCOPE, "rows": sina_rows})
            for source_row in sina_rows:
                if _sina_hq_identity_matches(source_row, source_row["market"], source_row["code"], target_date):
                    sina_by_code.setdefault(source_row["code"], []).append(source_row)
        for market, code, day, existing_bars, candidate_kind, *revision in targets:
            if day != target_date:
                continue
            key = {"market": market, "code": code, "trade_date": day,
                   "candidate_kind": candidate_kind}
            if revision:
                key["daily_revision"] = revision[0]
            verified = [row for row in active_by_code.get(code, [])
                        if _eastmoney_identity_matches(row, market, code)]
            verified_sina = [row for row in sina_by_code.get(code, [])
                             if _sina_hq_identity_matches(row, market, code, target_date)]
            if existing_bars == 0 and len(verified) == 1:
                qualified.append({**key, "source": EASTMONEY_SOURCE,
                                  "source_marker": EASTMONEY_SOURCE_MARKER,
                                  "source_code": verified[0].get("SECUCODE", code),
                                  "source_record": verified[0]})
            elif existing_bars == 0 and len(verified) == 0 and len(verified_sina) == 1:
                qualified.append({**key, "source": SINA_HQ_SOURCE,
                                  "source_marker": SINA_HQ_SOURCE_MARKER,
                                  "source_code": verified_sina[0].get("symbol", code),
                                  "source_record": verified_sina[0]})
            else:
                residual.append({**key, "reason": "eastmoney_full_day_suspension_not_confirmed",
                                 "suspension_rows": len(verified), "sina_rows": len(verified_sina),
                                 "existing_1m_bars": existing_bars})
    if len(qualified) + len(residual) != len(targets):
        raise RuntimeError("Suspension source probe target accounting mismatch")
    return raw, qualified, residual


def _confirmed_suspension_source(row: dict) -> bool:
    record = row.get("source_record")
    if row.get("source") == EASTMONEY_SOURCE and row.get("source_marker") == EASTMONEY_SOURCE_MARKER:
        return (isinstance(record, dict) and _eastmoney_identity_matches(record, row["market"], row["code"])
                and row["code"] in _eastmoney_active_codes([record], row["trade_date"]))
    if row.get("source") == SINA_HQ_SOURCE and row.get("source_marker") == SINA_HQ_SOURCE_MARKER:
        return isinstance(record, dict) and _sina_hq_identity_matches(
            record, row["market"], row["code"], row["trade_date"]
        )
    return False


def apply_qualified(connection: psycopg.Connection, qualified: list[dict], data_version: str,
                    captured_at: str) -> tuple[int, int, int]:
    if any(not _reconcile_stock(row.get("market"), row.get("code")) for row in qualified):
        raise ValueError("Suspension write requires a Shanghai or Shenzhen stock identity")
    if any(not _confirmed_suspension_source(row) for row in qualified):
        raise ValueError("Suspension write requires matching full-day source evidence")
    if any(row["candidate_kind"] not in ("daily_row", "snapshot_shortfall_no_daily") or
           (row["candidate_kind"] == "daily_row" and not row.get("daily_revision")) for row in qualified):
        raise ValueError("Missing suspension candidate type or daily row revision")
    inserted = updated = ineligible = 0
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                "select pg_advisory_xact_lock(hashtext('markethub:stock-fact-publication'))"
            )
            # Validate the whole batch before any DML. xmin is only a transient
            # row revision during this probe, never a dataset version.
            for row in qualified:
                market, code, day = row["market"], row["code"], row["trade_date"]
                cursor.execute(
                    """select not exists (
                           select 1 from fact.stock_bar_1m minute
                           where minute.market=%s and minute.code=%s and minute.bar_time >= %s::date
                             and minute.bar_time < %s::date + interval '1 day'
                       ) and not exists (
                           select 1 from readmodel.stock_bar_1m_daily_coverage coverage
                           where coverage.market=%s and coverage.code=%s and coverage.trade_date=%s::date
                             and coverage.row_count > 0
                       ) and coalesce((
                           select daily.xmin::text=%s::text and daily.volume=0
                              and daily.amount is not null and abs(daily.amount) <= 1e-12
                              and daily.is_suspended is false
                           from fact.stock_daily_1d daily
                           where daily.market=%s and daily.code=%s and daily.trade_date=%s::date
                           for update
                       ), %s)""",
                    (market, code, day, day, market, code, day, row.get("daily_revision", ""),
                     market, code, day, row["candidate_kind"] == "snapshot_shortfall_no_daily"),
                )
                if cursor.fetchone() != (True,):
                    raise RuntimeError(f"Suspension candidate changed before write: {market}:{code}:{day}")
            for row in qualified:
                market, code, day = row["market"], row["code"], row["trade_date"]
                cursor.execute(
                    """insert into fact.stock_suspension_history
                         (market, code, suspend_start_date, suspend_end_date, resume_date,
                          status, source, source_marker, captured_at_utc, data_version, loaded_at)
                       select %s, %s, %s::date, %s::date, null, 'suspended', %s, %s,
                              %s::timestamptz, %s, now()
                       where not exists (
                           select 1 from fact.stock_suspension_history existing
                           where existing.market=%s and existing.code=%s and existing.status='suspended'
                             and %s::date between existing.suspend_start_date and existing.suspend_end_date
                       )""",
                    (market, code, day, day, row["source"], row["source_marker"], captured_at, data_version,
                     market, code, day),
                )
                inserted += cursor.rowcount
                if row["candidate_kind"] == "daily_row":
                    cursor.execute(
                        """update fact.stock_daily_1d daily
                           set is_suspended = true, amount = 0
                           where daily.market=%s and daily.code=%s and daily.trade_date=%s::date
                             and daily.volume=0
                             and daily.amount is not null and abs(daily.amount) <= 1e-12
                             and daily.is_suspended is false
                             and not exists (
                                 select 1 from fact.stock_bar_1m minute
                                 where minute.market=daily.market
                                   and minute.code=daily.code
                                   and minute.bar_time >= %s::date
                                   and minute.bar_time < %s::date + interval '1 day'
                             )""",
                        (market, code, day, day, day),
                    )
                    if cursor.rowcount != 1:
                        raise RuntimeError(f"Suspension daily row changed during write: {market}:{code}:{day}")
                    updated += cursor.rowcount
                    cursor.execute(
                        """update market_data_capture_gaps gaps
                           set status='ineligible_suspended', last_seen_at=now(), resolved_at=null,
                               last_error='source-confirmed full-day suspension; 1m bars not expected'
                           from fact.stock_daily_1d daily
                           where gaps.capability_id='stocks.quotes.intraday'
                             and gaps.code=%s and gaps.trade_date=%s::date
                             and gaps.market=daily.market
                             and gaps.status not in ('resolved', 'ineligible_suspended')
                             and daily.market=%s and daily.code=gaps.code
                             and daily.trade_date=gaps.trade_date
                             and daily.is_suspended is true
                             and daily.volume=0
                             and daily.amount = 0
                             and exists (
                                 select 1 from fact.stock_suspension_history history
                                 where history.market=daily.market and history.code=daily.code
                                   and history.status='suspended'
                                   and daily.trade_date between history.suspend_start_date and history.suspend_end_date
                             )""",
                        (code, day, market),
                    )
                    ineligible += cursor.rowcount
            for row in qualified:
                if row["candidate_kind"] != "daily_row":
                    continue
                cursor.execute(
                    """select daily.is_suspended and exists (
                           select 1 from fact.stock_suspension_history history
                           where history.market=daily.market and history.code=daily.code
                             and history.status='suspended'
                             and daily.trade_date between history.suspend_start_date and history.suspend_end_date)
                       from fact.stock_daily_1d daily
                       where daily.market=%s and daily.code=%s and daily.trade_date=%s::date
                         and daily.volume=0
                         and daily.amount = 0""",
                    (row["market"], row["code"], row["trade_date"]),
                )
                result = cursor.fetchone()
                if result != (True,):
                    raise RuntimeError(f"post-write suspension verification failed: {row['market']}:{row['code']}:{row['trade_date']}")
    return inserted, updated, ineligible


def apply_if_requested(connection: psycopg.Connection, qualified: list[dict], data_version: str,
                       captured_at: str, *, dry_run: bool) -> tuple[int, int, int]:
    _verify_sina_evidence(qualified)
    if dry_run:
        return 0, 0, 0
    return apply_qualified(connection, qualified, data_version, captured_at)


def _parse_sina_hq_codes(raw: str) -> tuple[tuple[str, str], ...]:
    if not raw.strip():
        return ()
    result: list[tuple[str, str]] = []
    for item in raw.split(","):
        value = item.strip().upper()
        match = re.fullmatch(r"(SHSE|SZSE)\.([0-9]{6})", value)
        if not match or not stock_in_scope(match.group(2), match.group(1)):
            raise ValueError("--sina-hq-codes accepts only SHSE/SZSE ordinary-A identities like SHSE.688121")
        identity = (match.group(1), match.group(2))
        if identity not in result:
            result.append(identity)
    return tuple(result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-date", default="", help="default: latest Shanghai or Shenzhen daily fact date")
    parser.add_argument(
        "--include-snapshot-shortfall",
        action="store_true",
        help="include suspended active codes absent from daily facts",
    )
    parser.add_argument(
        "--allow-sina-hq", action="store_true",
        help="opt in to exact-date Sina HQ status=03 evidence for unresolved candidates",
    )
    parser.add_argument(
        "--sina-hq-codes", default="",
        help="comma-separated explicit SHSE/SZSE identities to add as daily shortfall candidates",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="probe providers and write evidence artifacts without database writes",
    )
    parser.add_argument("--audit-root", type=Path)
    args = parser.parse_args()
    sina_hq_codes = _parse_sina_hq_codes(args.sina_hq_codes)
    if sina_hq_codes and not args.allow_sina_hq:
        parser.error("--sina-hq-codes requires --allow-sina-hq")
    service_environment()
    if args.audit_root is None:
        args.audit_root = Path(os.environ["MARKETHUB_RUNTIME_ROOT"]) / "audit/stock-intraday-suspension-reconcile"
    host = os.getenv("MARKETHUB_HOST") or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = os.getenv("MARKETHUB_PORT") or "8803"
    api = (os.getenv("MARKETHUB_BASE_URL") or f"http://{host}:{port}").rstrip("/")
    task_center = os.getenv("MARKETHUB_TASK_CENTER_URL", "").strip().rstrip("/")
    if not task_center:
        if Path(os.environ["MARKETHUB_RUNTIME_ROOT"]) != Path("/data/markethub"):
            raise RuntimeError("Set MARKETHUB_TASK_CENTER_URL in markethub.env for this runtime")
        task_center = "http://127.0.0.1:8810"
    tasks = api_json(task_center, "/api/tasks")
    if not isinstance(tasks, list) or any(item.get("task_id") == "markethub_stock_intraday_capture"
                                      and item.get("status") == "running" for item in tasks):
        print("deferred: stock intraday capture is running", file=sys.stderr)
        return 75
    before = api_json(api, "/api/health")
    if not isinstance(before, dict) or before.get("status") != "ok":
        raise RuntimeError("MarketHub health is not ok")
    args.audit_root.mkdir(parents=True, exist_ok=True)
    run_dir = args.audit_root / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir.mkdir()
    with db_connection() as connection:
        targets = candidates(
            connection,
            args.target_date,
            include_snapshot_shortfall=args.include_snapshot_shortfall,
            sina_hq_codes=sina_hq_codes,
        )
        connection.commit()
        raw, qualified, residual = (source_probe(
                                        targets,
                                        allow_sina_hq=args.allow_sina_hq,
                                        sina_hq_codes=sina_hq_codes,
                                    ) if targets else ([], [], []))
        after_probe = api_json(api, "/api/health")
        require_stable_daily_snapshot(before, after_probe)
        captured_at = datetime.now(timezone.utc).isoformat()
        raw_path = run_dir / "source_raw.json"
        source_names = sorted({str(item["source"]) for item in [*raw, *qualified] if item.get("source")})
        source_markers = sorted({str(item["source_marker"]) for item in qualified if item.get("source_marker")})
        raw_path.write_text(json.dumps({"captured_at_utc": captured_at, "sources": source_names,
                                        "market_scope": STOCK_FINANCIAL_MARKET_SCOPE,
                                        "targets": targets, "responses": raw}, ensure_ascii=False,
                                       indent=2, default=str) + "\n", encoding="utf-8")
        qualified_path = run_dir / "qualified.json"
        qualified_path.write_text(json.dumps(qualified, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        residual_path = run_dir / "residual.json"
        residual_path.write_text(json.dumps(residual, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        qualified_by_kind = {
            kind: sum(1 for row in qualified if row.get("candidate_kind") == kind)
            for kind in ("daily_row", "snapshot_shortfall_no_daily")
        }
        manifest = {"captured_at_utc": captured_at, "dry_run": args.dry_run,
                    "market_scope": STOCK_FINANCIAL_MARKET_SCOPE,
                    "source": source_names[0] if len(source_names) == 1 else "mixed",
                    "source_marker": source_markers[0] if len(source_markers) == 1 else "mixed",
                    "sources": source_names, "source_markers": source_markers,
                    "release": before.get("version"), "data_version_before": before.get("data_version"),
                    "data_version_after_probe": after_probe.get("data_version"),
                    "stock_daily_dataset_version": before["dataset_versions"]["stock_daily_1d"],
                    "include_snapshot_shortfall": args.include_snapshot_shortfall,
                    "allow_sina_hq": args.allow_sina_hq,
                    "sina_hq_codes": [f"{market}.{code}" for market, code in sina_hq_codes],
                    "target_count": len(targets), "qualified_count": len(qualified),
                    "qualified_by_kind": qualified_by_kind,
                    "residual_count": len(residual), "residual": residual,
                    "raw_sha256": sha256(raw_path), "qualified_sha256": sha256(qualified_path),
                    "residual_sha256": sha256(residual_path), "script_sha256": sha256(Path(__file__))}
        manifest_path = run_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        inserted, updated, ineligible = apply_if_requested(
            connection, qualified, str(after_probe.get("data_version", "")), captured_at,
            dry_run=args.dry_run,
        )
        manifest["history_rows_inserted"] = inserted
        manifest["daily_flags_corrected"] = updated
        manifest["capture_gaps_ineligible"] = ineligible
        manifest["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.dry_run:
        audit = api_json(api, "/api/admin/capture-gaps/audit?window_count=90", post=True)
        (run_dir / "capture_gap_audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if qualified and not args.dry_run:
        with db_connection() as connection, connection.cursor() as cursor:
            for row in qualified:
                if row["candidate_kind"] != "daily_row":
                    continue
                cursor.execute(
                    """select status from market_data_capture_gaps
                       where capability_id='stocks.quotes.intraday'
                         and market=%s and code=%s and trade_date=%s::date""",
                    (row["market"], row["code"], row["trade_date"]),
                )
                gap = cursor.fetchone()
                if gap is not None and gap[0] != "ineligible_suspended":
                    raise RuntimeError(f"capture gap not classified as source-confirmed suspension: {row['code']} {row['trade_date']} status={gap[0]}")
    print(json.dumps({"artifact": str(run_dir), "dry_run": args.dry_run,
                      "targets": len(targets), "qualified": len(qualified),
                      "qualified_by_kind": {kind: sum(1 for row in qualified if row.get("candidate_kind") == kind)
                                            for kind in ("daily_row", "snapshot_shortfall_no_daily")},
                      "residual": len(residual), "history_rows_inserted": inserted,
                      "daily_flags_corrected": updated,
                      "capture_gaps_ineligible": ineligible}, ensure_ascii=False), flush=True)
    return 2 if residual else 0


if __name__ == "__main__":
    raise SystemExit(main())
