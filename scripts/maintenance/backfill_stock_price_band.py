from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sys
import tempfile

from backfill_contracts import (
    MARKET_SCOPE,
    MAX_WORKER_STATE_BYTES,
    MIN_ACTIVE_BACKFILL_STOCKS,
    ORDINARY_A_SHARE_CODES,
    ORDINARY_A_SHARE_FILTER,
    load_backfill_source_handlers,
    unique_json_keys,
    validate_completed_trade_dates,
    validate_source_handlers,
)


PACKAGE = "a_stock_data"
CAPABILITY = "stocks.indicators.price_band_snapshot"
HANDLER = "get_stock_price_band_snapshot"
SOURCE = "a_stock_data.tdx_md1"
MARKETS = {"SHSE": "sh", "SZSE": "sz"}


def _load_env_file(path: Path) -> bool:
    if not path.is_file():
        return False
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line != "" and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            os.environ.setdefault(name, value)
    return True


def _bootstrap_env() -> None:
    code_root = os.getenv("MARKETHUB_CODE_ROOT", "")
    workspace_root = (
        Path(code_root).expanduser().resolve()
        if code_root
        else next(
            (parent for parent in Path(__file__).resolve().parents if (parent / "QuoteMux" / "src").is_dir()),
            Path(__file__).resolve().parents[2],
        )
    )
    source_root = str(workspace_root / "QuoteMux" / "src")
    if source_root not in sys.path:
        sys.path.insert(0, source_root)
    environment_paths: list[Path] = []
    env_path = os.getenv("MARKETHUB_ENV_PATH", "").strip()
    if env_path:
        environment_paths.append(Path(env_path).expanduser())
    configured_runtime_root = os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip()
    if configured_runtime_root:
        environment_paths.append(Path(configured_runtime_root).expanduser() / "env" / "markethub.env")
    environment_paths.append(workspace_root / "runtime" / "env" / "markethub.env")
    for path in environment_paths:
        if _load_env_file(path):
            if os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip():
                break
    runtime_root = os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip()
    if runtime_root == "":
        raise RuntimeError("MARKETHUB_RUNTIME_ROOT is required and must be provided directly or by a loaded env file")
    runtime_path = Path(runtime_root).expanduser()
    if not runtime_path.is_absolute():
        raise RuntimeError("MARKETHUB_RUNTIME_ROOT must be an absolute directory")
    os.environ["MARKETHUB_RUNTIME_ROOT"] = str(runtime_path)
    os.environ.setdefault("MARKETHUB_DATA_ROOT", runtime_root)
    os.environ.setdefault("QUOTEMUX_RUNTIME_ROOT", str(runtime_path / "runtime"))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按交易日批量回填股票历史涨跌停边界")
    parser.add_argument("--source-package", default=os.getenv("MARKETHUB_PRICE_BAND_SOURCE_PACKAGE", ""))
    parser.add_argument("--start-date", required=True)
    parser.add_argument("--end-date", required=True)
    parser.add_argument("--batch-days", type=int, default=5)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--state-path", type=Path, required=True)
    args = parser.parse_args()
    for day in (args.start_date, args.end_date):
        if not re.fullmatch("[0-9]{8}", day):
            raise ValueError("交易日必须为 YYYYMMDD")
        date.fromisoformat(day)
    if args.start_date > args.end_date or args.workers < 1 or args.batch_days < 1:
        raise ValueError("交易日范围或批量参数无效")
    return args


def _resolve_source(package: str):
    if package != PACKAGE:
        raise ValueError(f"历史涨跌停边界必须显式指定 {PACKAGE}")
    from quotemux.capabilities import get_capability_config_root
    from quotemux.config_runtime.models import build_runtime_snapshot
    from quotemux.config_runtime.store import RuntimeConfigStore, _runtime_root
    from quotemux.source_packages.loader import load_builtin_manifests, load_external_manifests

    store = RuntimeConfigStore(_runtime_root())
    active = store.read_state().active_profile_id
    profiles = [p for p in store.read_profiles() if p.profile_id == active]
    if not active or len(profiles) != 1:
        raise RuntimeError("补数需要预先发布的 QuoteMux 活动配置")
    # Validate raw IDs before RuntimeSnapshot filters unknown and disabled instances.
    profile = profiles[0]
    policies = [p for p in profile.contract_policy_overrides
                if get_capability_config_root(p.contract_name) == get_capability_config_root(CAPABILITY)]
    known = {instance.instance_id for instance in profile.source_instances}
    if (len(policies) != 1 or len(known) != len(profile.source_instances)
            or any(not key or key not in known for key in policies[0].source_order)):
        raise RuntimeError(f"价格带来源顺序或实例无效: {CAPABILITY}")
    instances = build_runtime_snapshot(profile).get_contract_source_instances(CAPABILITY, ())
    if not instances or instances[0].package_id != PACKAGE:
        raise RuntimeError(f"活动配置未首选启用 {PACKAGE} 的 {CAPABILITY}")
    manifests = load_builtin_manifests() + load_external_manifests(store.read_import_roots())
    manifest = {m.package_id: m for m in manifests}.get(PACKAGE)
    if (manifest is None or not manifest.supports_capability(CAPABILITY)
            or manifest.get_handler_name_for_capability(CAPABILITY) != HANDLER
            or manifest.capability_support_level(CAPABILITY) != "native"
            or manifest.get_handler_target(HANDLER) != f"quotemux_packages.{PACKAGE}.price_bands:{HANDLER}"):
        raise RuntimeError(f"价格带来源未声明所需原生能力: {CAPABILITY}")
    instance = instances[0]
    handler, = load_backfill_source_handlers(instance, (HANDLER,))
    validate_source_handlers(instance, (handler,), 2)
    return instance, handler


def _read_completed(path: Path, start: str, end: str) -> tuple[dict[str, str], bool]:
    if not path.is_absolute() or path.is_symlink():
        raise ValueError(f"需要独立绝对断点文件路径: {path}")
    if not path.exists():
        return {}, False
    if not path.is_file() or path.stat().st_size > MAX_WORKER_STATE_BYTES:
        raise ValueError(f"断点文件无效: {path}")
    payload = json.loads(path.read_bytes(), object_pairs_hook=unique_json_keys)
    if not isinstance(payload, dict) or payload.get("source_package_id") != PACKAGE:
        raise ValueError(f"断点来源不匹配，请使用新 state 文件: {path}")
    legacy = "market_scope" not in payload
    if not legacy and payload["market_scope"] != MARKET_SCOPE:
        raise ValueError(f"断点市场范围不匹配。请使用新 state 文件: {path}")
    days = validate_completed_trade_dates(payload.get("completed_trade_dates"), start, end, path)
    receipts = payload.get("completed_price_band_sha256")
    if (not isinstance(receipts, dict) or receipts.keys() != set(days)
            or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in receipts.values())):
        raise ValueError(f"断点缺少逐日价格带凭据: {path}")
    return receipts, legacy


def _write_completed(path: Path, completed: dict[str, str]) -> None:
    payload = {
        "source_package_id": PACKAGE,
        "market_scope": MARKET_SCOPE,
        "completed_trade_dates": sorted(completed),
        "completed_price_band_sha256": completed,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            pending = Path(handle.name)
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        pending.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


@contextmanager
def _transaction(*, write: bool = False):
    from quotemux.infra.db.client import _acquire_connection, _release_connection
    from quotemux.infra.db.locks import acquire_stock_fact_publication_lock

    connection = _acquire_connection()
    try:
        with connection.transaction(), connection.cursor() as cursor:
            if write:
                cursor.execute("set transaction isolation level read committed")
                cursor.execute("set local lock_timeout = '2s'")
                # Dated recovery inserts the receipt under this same publication lock.
                # The runtime role only has SELECT and INSERT on the audit table.
                acquire_stock_fact_publication_lock(cursor)
                cursor.execute("""
                    lock table ref.stock, ref.trade_calendar, fact.stock_suspension_history,
                               fact.stock_daily_1d in share mode nowait
                """)
                cursor.execute("lock table fact.stock_price_band_daily in share row exclusive mode nowait")
            else:
                cursor.execute("set transaction isolation level repeatable read read only")
            yield cursor
    finally:
        _release_connection(connection)


def _trade_dates(cursor, start: str, end: str) -> list[str]:
    cursor.execute(f"""
        select to_char(trade_date, 'YYYYMMDD') as day from (
            select trade_date from ref.trade_calendar where exchange='SHSE' and is_open
            union select trade_date from audit.stock_daily_recovery_scope
            union select trade_date from fact.stock_daily_1d where ({ORDINARY_A_SHARE_FILTER})
        ) dates where trade_date between %s::date and %s::date order by trade_date
    """, (start, end))
    return [row["day"] for row in cursor.fetchall()]


def _keys(rows: list[dict]) -> dict[str, str]:
    from quotemux.infra.common import stock_market_name

    markets = {}
    for row in rows:
        code, market = row["code"], row["market"]
        pattern = ORDINARY_A_SHARE_CODES.get(market)
        if (not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code) or code in markets
                or market not in MARKETS or pattern is None or not pattern.fullmatch(code)
                or stock_market_name(code) != market):
            raise RuntimeError(f"无效或重复的价格带证券: {market} {code}")
        markets[code] = market
    return markets


def _reviewed_rows(rows: list[dict]) -> list[dict]:
    # Compare the Shanghai/Shenzhen projection of the historical receipt.
    # Its digest still binds the original row.
    return [
        row for row in rows
        if isinstance(row.get("code"), str)
        and (pattern := ORDINARY_A_SHARE_CODES.get(row.get("market"))) is not None
        and pattern.fullmatch(row["code"])
    ]


def _day_scope(cursor, day: str) -> tuple[dict[str, str], bytes | None]:
    cursor.execute("select 1 from ref.trade_calendar where exchange='SHSE' and is_open and trade_date=%s", (day,))
    if not cursor.fetchone():
        raise RuntimeError(f"缺少开市交易日: {day}")
    cursor.execute(f"""
        select market, code, is_suspended, amount from fact.stock_daily_1d
        where trade_date = %s and ({ORDINARY_A_SHARE_FILTER})
    """, (day,))
    daily = cursor.fetchall()
    markets = _keys(daily)
    for row in daily:
        amount = row["amount"]
        if (row["is_suspended"] and amount not in (None, 0)) or (
            not row["is_suspended"] and (amount is None or not isfinite(amount) or amount <= 0)
        ):
            raise RuntimeError(f"日线成交额与停牌状态不一致: {day} {row['code']}")
    traded = _keys([r for r in daily if not r["is_suspended"]])
    if len(traded) < MIN_ACTIVE_BACKFILL_STOCKS:
        raise RuntimeError(f"日线股票池不足: {day}")
    # Include suspended stocks without a daily bar and retain exchange-traded depositary receipts.
    cursor.execute("""
        select s.market, s.code, exists (
            select 1 from fact.stock_suspension_history h
            where h.market=s.market and h.code=s.code and h.status='suspended'
              and %(day)s::date between h.suspend_start_date and h.suspend_end_date
        ) as halted from ref.stock s
        where s.identity_status='authoritative' and s.market in ('SHSE','SZSE') and s.code <> '000000'
          and s.listed_date <= %(day)s and (s.delisted_date is null or s.delisted_date > %(day)s)
          and not (s.market='SHSE' and left(s.code,3)='900')
          and not (s.market='SZSE' and left(s.code,3)='200')
    """, {"day": day})
    active = cursor.fetchall()
    listed = _keys(active)
    halted = _keys([r for r in active if r["halted"]])
    cursor.execute("""
        select baseline_active, baseline_halted, reviewed_changes, expected_priced,
               sha256(convert_to(to_jsonb(receipt)::text, 'UTF8')) as receipt_digest
        from audit.stock_daily_recovery_scope receipt where trade_date = %s
    """, (day,))
    scope = cursor.fetchone()
    if scope is not None:
        changes = _reviewed_rows(scope["reviewed_changes"])
        _keys(changes)
        target = date.fromisoformat(day)
        for change in changes:
            value = change.get("effective_date")
            if (not isinstance(value, str) or not re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
                    or date.fromisoformat(value) > target):
                raise RuntimeError(f"定日复核名册生效日无效: {day} {change['code']}")
        added = _keys([r for r in changes if r["action"] == "listed"])
        removed = _keys([r for r in changes if r["action"] == "delisted"])
        if (listed != _keys(_reviewed_rows(scope["baseline_active"]))
                or halted != _keys(_reviewed_rows(scope["baseline_halted"]))
                or len(added) + len(removed) != len(changes) or listed.keys() & added.keys()
                or not removed.items() <= listed.items() or removed.keys() & halted.keys()
                or traded != _keys(_reviewed_rows(scope["expected_priced"]))):
            raise RuntimeError(f"价格带与定日复核名册不符: {day}")
        listed = {code: market for code, market in listed.items() if code not in removed} | added
    # A suspended stock may have a placeholder bar or no bar. A traded bar must never be suspended.
    if not markets.items() <= listed.items() or traded.items() != listed.items() - halted.items():
        raise RuntimeError(f"日线、上市及停牌证券范围不一致: {day}")
    return listed, scope["receipt_digest"] if scope is not None else None


def _fetch_snapshot(day: str, markets: dict[str, str], resolved_source) -> list[dict]:
    from quotemux.source_packages.instance_context import use_source_instance

    instance, handler = resolved_source
    with use_source_instance(instance):
        return handler(day, {code: MARKETS[market] for code, market in markets.items()})


def _valid_band(status: str, upper, lower) -> bool:
    if status == "no_price_limit":
        return upper is None and lower is None
    return (status == "price_limits" and all(type(v) in (int, float) and isfinite(v) for v in (upper, lower))
            and 0 < lower < upper)


def _checked_rows(day: str, markets: dict[str, str], items: list[dict]) -> dict[tuple, tuple]:
    if not isinstance(items, list) or not markets or len(items) != len(markets):
        raise RuntimeError(f"涨跌停边界覆盖不足: {day}")
    result = {}
    evidence = None
    iso_day = date.fromisoformat(day).isoformat()
    for item in items:
        if not isinstance(item, dict) or not {"limit_up", "limit_down"} <= item.keys():
            raise RuntimeError(f"价格带字段缺失: {day}")
        code = item.get("code")
        market = markets.get(code)
        key = (market, code)
        digest = item.get("source_evidence_sha256")
        if (market is None or key in result or item.get("market") != MARKETS[market]
                or item.get("trade_date") != iso_day
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or (evidence is not None and digest != evidence)):
            raise RuntimeError(f"价格带证券、日期或来源证据不一致: {day} {code}")
        evidence = digest
        upper, lower = item["limit_up"], item["limit_down"]
        status = {"limited": "price_limits", "no_limit": "no_price_limit"}.get(item.get("band_status"))
        if not _valid_band(status, upper, lower):
            raise RuntimeError(f"价格带数值或状态无效: {day} {code}")
        result[key] = (upper, lower, status, digest, SOURCE)
    return result


def _read_facts(cursor, day: str) -> dict[tuple, tuple]:
    cursor.execute(f"""
        select market, code, upper_limit, lower_limit, price_band_status, source_evidence_sha256, source
        from fact.stock_price_band_daily where trade_date = %s and ({ORDINARY_A_SHARE_FILTER})
    """, (day,))
    rows = cursor.fetchall()
    _keys(rows)
    result = {}
    evidence = None
    for row in rows:
        key = row["market"], row["code"]
        upper, lower, status = row["upper_limit"], row["lower_limit"], row["price_band_status"]
        digest = row["source_evidence_sha256"]
        if (row["source"] != SOURCE or not _valid_band(status, upper, lower)
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or (evidence is not None and digest != evidence)):
            raise RuntimeError(f"已存价格带状态或来源证据无效: {day} {key}")
        evidence = digest
        result[key] = (upper, lower, status, digest, row["source"])
    return result


def _digest(rows: dict[tuple, tuple]) -> str:
    return sha256(json.dumps(sorted(rows.items()), separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _check_daily(cursor, day: str, expected: dict[tuple, tuple]) -> None:
    cursor.execute(f"""
        select market, code, low, high from fact.stock_daily_1d
        where trade_date = %s and not coalesce(is_suspended, false) and ({ORDINARY_A_SHARE_FILTER})
    """, (day,))
    for row in cursor.fetchall():
        key = row["market"], row["code"]
        upper, lower, status, *_ = expected[key]
        low, high = row["low"], row["high"]
        if (not all(type(v) in (int, float) and isfinite(v) and v > 0 for v in (low, high))
                or low > high or (status == "price_limits" and not lower <= low <= high <= upper)):
            raise RuntimeError(f"价格带与日线行情不符: {day} {key}")


def _write_rows(day: str, scope: tuple[dict[str, str], bytes | None], items: list[dict]) -> str:
    expected = _checked_rows(day, scope[0], items)
    with _transaction(write=True) as cursor:
        if _day_scope(cursor, day) != scope:
            raise RuntimeError(f"补数期间价格带证券范围已变化: {day}")
        _check_daily(cursor, day, expected)
        current = _read_facts(cursor, day)
        if any(expected.get(key) != value for key, value in current.items()):
            raise RuntimeError(f"已有价格带超出范围或与来源不符: {day}")
        missing = sorted(expected.keys() - current.keys())
        if missing:
            cursor.executemany("""
                insert into fact.stock_price_band_daily (
                    market, code, trade_date, upper_limit, lower_limit, price_band_status, source_evidence_sha256, source
                ) values (%s, %s, %s, %s, %s, %s, %s, %s)
            """, [(*key, day, *expected[key]) for key in missing])
        stored = _read_facts(cursor, day)
        if stored != expected:
            raise RuntimeError(f"价格带写后核对失败: {day}")
        return _digest(stored)


def _verify_completed(cursor, completed: dict[str, str]) -> None:
    for day, digest in completed.items():
        markets, _ = _day_scope(cursor, day)
        rows = _read_facts(cursor, day)
        expected_keys = {(market, code) for code, market in markets.items()}
        if rows.keys() != expected_keys or _digest(rows) != digest:
            raise RuntimeError(f"价格带断点与现存沪深事实不符。请保留原断点并使用新 state 文件: {day}")
        _check_daily(cursor, day, rows)


def main() -> int:
    _bootstrap_env()
    args = _parse_args()
    resolved = _resolve_source(args.source_package)
    completed, legacy = _read_completed(args.state_path, args.start_date, args.end_date)
    from quotemux.strict_read import reject_in_strict_public_read

    reject_in_strict_public_read("stock_price_band_backfill")
    with _transaction() as cursor:
        days = _trade_dates(cursor, args.start_date, args.end_date)
        if not days or completed.keys() - set(days):
            raise RuntimeError("价格带交易日为空或与断点不符")
        remaining = [day for day in days if day not in completed]
        if legacy or not remaining:
            # Reject an incompatible legacy checkpoint before any provider dispatch.
            _verify_completed(cursor, completed)
        if not remaining:
            print("stock_price_band_backfill=complete")
            return 0
        batch = remaining[:args.batch_days]
        scopes = {day: _day_scope(cursor, day) for day in batch}
    # Never retain database locks during network requests. Writes are serialized by day.
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        for offset in range(0, len(batch), args.workers):
            chunk = batch[offset:offset + args.workers]
            snapshots = [executor.submit(_fetch_snapshot, day, scopes[day][0], resolved) for day in chunk]
            for day, future in zip(chunk, snapshots, strict=True):
                completed[day] = _write_rows(day, scopes[day], future.result())
                _write_completed(args.state_path, completed)
                print(f"stock_price_band_backfill=success trade_date={day} rows={len(scopes[day][0])}", flush=True)
    print(f"stock_price_band_backfill=batch_complete processed={len(batch)} remaining={len(remaining) - len(batch)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
