from __future__ import annotations

import argparse
from collections.abc import Mapping
import os
import sys
from pathlib import Path
from typing import Callable

from backfill_contracts import (
    BEIJING_CODE,
    MONEY_FLOW_FIELDS as REQUIRED_FIELDS,
    WORKER_RUN_ID_ENV,
    FileMoneyFlowRow,
    active_stock_universe,
    backfill_file_rows,
    eligible_active_trade_dates,
    load_backfill_source_handlers,
    read_backfill_checkpoint,
    read_backfill_worker_input,
    read_exact_stock_money_flow_facts,
    ORDINARY_A_SHARE_FILTER,
    require_dated_financial_fact_scope,
    require_enabled_backfill_source,
    require_money_flow_relationships,
    require_money_flow_within_turnover,
    require_non_tushare_source_package,
    stock_money_flow_fact_digest,
    stock_universe_digest,
    validate_source_handlers,
    write_backfill_checkpoint,
)

STAGE = "money_flow"
DEFAULT_START_DATE = "20200101"
DEFAULT_BATCH_DAYS = 1


def _load_env_file(path: Path) -> bool:
    if not path.is_file():
        return False
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line == "" or line.startswith("#") or "=" not in line:
            continue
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
    quotemux_source_root = str(workspace_root / "QuoteMux" / "src")
    if quotemux_source_root not in sys.path:
        sys.path.insert(0, quotemux_source_root)
    candidates: list[Path] = []
    env_path = os.getenv("MARKETHUB_ENV_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    configured_runtime_root = os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip()
    if configured_runtime_root:
        candidates.append(Path(configured_runtime_root).expanduser() / "env" / "markethub.env")
    candidates.append(workspace_root / "runtime" / "env" / "markethub.env")
    for path in candidates:
        if str(path) != "." and _load_env_file(path):
            if os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip():
                break
    runtime_root = os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip()
    if runtime_root == "":
        raise RuntimeError("MARKETHUB_RUNTIME_ROOT is required and must be provided directly or by a loaded env file")
    runtime_path = Path(runtime_root).expanduser()
    if not runtime_path.is_absolute():
        raise RuntimeError("MARKETHUB_RUNTIME_ROOT must be an absolute directory")
    os.environ["MARKETHUB_RUNTIME_ROOT"] = str(runtime_path)
    os.environ.setdefault("QUOTEMUX_RUNTIME_ROOT", str(runtime_path / "runtime"))
    os.environ.setdefault("QUOTEMUX_CACHE_PAYLOAD_ROOT", str(runtime_path / "cache_payloads"))
    os.environ.setdefault("MARKETHUB_DATA_ROOT", str(runtime_path))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按交易日回填个股资金流事实表")
    parser.add_argument("--start-date", default=DEFAULT_START_DATE)
    parser.add_argument("--end-date", default="")
    parser.add_argument("--batch-days", type=int, default=DEFAULT_BATCH_DAYS)
    parser.add_argument("--state-path", default="")
    parser.add_argument(
        "--source-package",
        default=os.getenv("MARKETHUB_MONEY_FLOW_SOURCE_PACKAGE", ""),
        help="提供四项合格资金流字段的启用来源包，不允许 Tushare",
    )
    parser.add_argument("--check-source", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def _state_path(value: str) -> Path:
    if value != "":
        return Path(value).expanduser()
    return Path(os.environ["MARKETHUB_DATA_ROOT"]) / "backfill_state" / "stock_money_flow.json"


def _ensure_table(cursor=None) -> None:
    statements = (
        """
        create table if not exists fact.stock_money_flow_daily (
            market text not null,
            code text not null,
            trade_date date not null,
            main_inflow double precision,
            main_outflow double precision,
            net_inflow double precision,
            active_buy_amount double precision,
            source text not null,
            loaded_at timestamp with time zone not null default now(),
            primary key (market, code, trade_date)
        )
        """,
        "create index if not exists stock_money_flow_daily_date_idx on fact.stock_money_flow_daily (trade_date)",
        "alter table fact.stock_money_flow_daily add column if not exists active_buy_amount double precision",
    )
    if cursor is None:
        from quotemux.infra.db.client import execute_sql

        for statement in statements:
            if not execute_sql(statement, ()):
                raise RuntimeError("创建资金流事实表失败")
        return
    for statement in statements:
        cursor.execute(statement)


def _resolve_source_handlers(source_package_id: str) -> tuple[object, Callable[..., object]]:
    source_instance = require_enabled_backfill_source(source_package_id)
    handler, = load_backfill_source_handlers(source_instance, ("get_stock_money_flow_snapshot",))
    return source_instance, handler


def _validate_resolved_source(resolved_source) -> None:
    validate_source_handlers(resolved_source[0], (resolved_source[1],), 2)

def _fetch_snapshot(
    trade_date: str,
    source_package_id: str,
    *,
    resolved_source: tuple[object, Callable[..., object]] | None = None,
) -> list[dict[str, object]]:
    from quotemux.source_packages.instance_context import use_source_instance

    source_instance, handler = resolved_source or _resolve_source_handlers(source_package_id)
    view = "main"
    with use_source_instance(source_instance):
        items = handler(trade_date, view)
    if not isinstance(items, list):
        raise RuntimeError(f"资金流返回结构无效: trade_date={trade_date}")
    rows = []
    for item in items:
        row = item.model_dump()
        if BEIJING_CODE.fullmatch(str(row.get("code", "")).strip()):
            continue
        if row.get("view") != view:
            raise RuntimeError(
                f"资金流返回口径不符: trade_date={trade_date} code={row.get('code')} "
                f"expected={view} actual={row.get('view')!r}"
            )
        rows.append(row)
    return rows


def require_recorded_file_money_flow(
    trade_date: str, markets: dict[str, str], items: list[dict[str, object]], source: str, *, cursor=None,
    reviewed_quotes: dict[tuple[str, str], dict] | None = None,
) -> None:
    from backfill_contracts import require_complete_rows

    expected = require_complete_rows(
        trade_date=trade_date,
        expected_markets=markets,
        items=items,
        required_fields=REQUIRED_FIELDS,
        label="资金流",
    )
    if cursor is None:
        from quotemux.infra.db.client import _acquire_connection, _release_connection

        connection = _acquire_connection()
        try:
            with connection.transaction(), connection.cursor() as fresh_cursor:
                require_dated_financial_fact_scope(trade_date, "stock_money_flow_daily", cursor=fresh_cursor)
                recorded = read_exact_stock_money_flow_facts(trade_date, markets, cursor=fresh_cursor)
        finally:
            _release_connection(connection)
    else:
        recorded = read_exact_stock_money_flow_facts(trade_date, markets, cursor=cursor)
    by_identity = {(row["market"], row["code"]): row for row in recorded}
    for code, market in sorted(markets.items()):
        row = by_identity[(market, code)]
        # Compare the bound binary64 amounts before rechecking the original JSON.
        if row["source"] != source or any(row[field] != float(expected[code][field]) for field in REQUIRED_FIELDS):
            raise RuntimeError(f"资金流事实与配对文件不一致: trade_date={trade_date} market={market} code={code}")
        if reviewed_quotes is not None:
            require_money_flow_within_turnover(
                trade_date, market, code, reviewed_quotes[market, code]["amount"], row,
                file_row=expected[code],
            )


def _check_reviewed_turnover(cursor, trade_date: str, markets: dict[str, str], by_code: dict[str, dict]) -> None:
    cursor.execute(
        f"""
        select market, code, amount from fact.stock_daily_1d
        where trade_date = %s::date and coalesce(amount, 0) > 0 and ({ORDINARY_A_SHARE_FILTER})
        """,
        (trade_date,),
    )
    daily = cursor.fetchall()
    by_key = {(row["market"], row["code"]): row["amount"] for row in daily}
    if len(by_key) != len(daily) or set(by_key) != {(market, code) for code, market in markets.items()}:
        raise RuntimeError(f"资金流与定日行情证券范围不一致: trade_date={trade_date}")
    for code, market in sorted(markets.items()):
        require_money_flow_within_turnover(trade_date, market, code, by_key[market, code], by_code[code])


def _write_fact_rows(
    trade_date: str, markets: dict[str, str], by_code: dict[str, dict], statement: str, rows: list[tuple],
    fact_digests: dict[str, str] | None,
) -> None:
    from quotemux.infra.db.client import _acquire_connection, _release_connection
    from quotemux.infra.db.locks import acquire_stock_fact_publication_lock

    connection = _acquire_connection()
    try:
        with connection.transaction(), connection.cursor() as cursor:
            # Reads after lock acquisition must see commits made while waiting.
            cursor.execute("set transaction isolation level read committed")
            acquire_stock_fact_publication_lock(cursor)
            _write_fact_rows_with_cursor(cursor, trade_date, markets, by_code, statement, rows, fact_digests,
                                         paired=bool(os.getenv(WORKER_RUN_ID_ENV)))
    finally:
        _release_connection(connection)


def _write_fact_rows_with_cursor(
    cursor, trade_date: str, markets: dict[str, str], by_code: dict[str, dict], statement: str, rows: list[tuple],
    fact_digests: dict[str, str] | None, *, paired: bool,
) -> None:
    from backfill_source_approval import APPROVED_DAY

    if active_stock_universe(trade_date, cursor=cursor) != markets:
        raise RuntimeError(f"资金流写入时日线股票池已变化: trade_date={trade_date}")
    require_dated_financial_fact_scope(trade_date, "stock_money_flow_daily", cursor=cursor)
    cursor.execute(
        "select 1 from audit.stock_daily_recovery_scope where trade_date = %s::date", (trade_date,),
    )
    if cursor.fetchone() is not None:
        _check_reviewed_turnover(cursor, trade_date, markets, by_code)
    else:
        if trade_date == APPROVED_DAY:
            raise RuntimeError("formal stock finance backfill lost committed dated quote coverage")
        # Only now is the worker's review status known. Unreviewed files
        # retain the original mixed int/float comparison from preflight.
        for code, row in by_code.items():
            if isinstance(row, FileMoneyFlowRow):
                require_money_flow_relationships(trade_date, code, row)
    if paired:
        # Prevent concurrent writes that do not use the advisory lock.
        cursor.execute("lock table fact.stock_money_flow_daily in share row exclusive mode")
    cursor.executemany(statement, rows)
    if fact_digests is not None:
        fact_digests[trade_date] = stock_money_flow_fact_digest(trade_date, markets, cursor=cursor)
    elif paired:
        read_exact_stock_money_flow_facts(trade_date, markets, cursor=cursor)


def validate_money_flow_rows(
    trade_date: str, markets: dict[str, str], items: list[dict[str, object]],
    *, reviewed: bool | None = None,
) -> dict[str, Mapping[str, object]]:
    from backfill_contracts import require_complete_rows

    by_code = require_complete_rows(
        trade_date=trade_date,
        expected_markets=markets,
        items=items,
        required_fields=REQUIRED_FIELDS,
        label="资金流",
    )
    for code in sorted(by_code):
        row = by_code[code]
        if isinstance(row, FileMoneyFlowRow) and reviewed is not False:
            # Compare like representations. The locked review checks the original
            # JSON separately, including integers not representable in binary64.
            row = {field: float(row[field]) for field in REQUIRED_FIELDS}
        require_money_flow_relationships(trade_date, code, row)
    return by_code


def _write_rows(
    trade_date: str, markets: dict[str, str], items: list[dict[str, object]], *, source: str,
    fact_digests: dict[str, str] | None = None,
    cursor=None,
) -> int:
    by_code = validate_money_flow_rows(trade_date, markets, items)
    rows = [
        (
            markets[code], code, trade_date,
            by_code[code]["main_inflow"], by_code[code]["main_outflow"],
            by_code[code]["net_inflow"], by_code[code]["active_buy_amount"], source,
        )
        for code in sorted(by_code)
    ]
    statement = """
        insert into fact.stock_money_flow_daily (market, code, trade_date, main_inflow, main_outflow, net_inflow, active_buy_amount, source)
        values (%s, %s, %s::date, %s, %s, %s, %s, %s)
        on conflict (market, code, trade_date) do update set
            main_inflow = excluded.main_inflow,
            main_outflow = excluded.main_outflow,
            net_inflow = excluded.net_inflow,
            active_buy_amount = excluded.active_buy_amount,
            source = excluded.source,
            loaded_at = now()
    """
    if cursor is None:
        _write_fact_rows(trade_date, markets, by_code, statement, rows, fact_digests)
    else:
        _write_fact_rows_with_cursor(cursor, trade_date, markets, by_code, statement, rows, fact_digests, paired=True)
    return len(rows)


def _backfill_day(
    trade_date: str,
    markets: dict[str, str],
    source_package_id: str,
    *,
    resolved_source: tuple[object, Callable[..., object]] | None = None,
    fact_digests: dict[str, str] | None = None,
) -> int:
    items = _fetch_snapshot(trade_date, source_package_id, resolved_source=resolved_source)
    written = _write_rows(
        trade_date,
        markets,
        items,
        source=source_package_id,
        fact_digests=fact_digests,
    )
    if written != len(markets):
        raise RuntimeError(f"资金流覆盖不足: trade_date={trade_date} expected={len(markets)} actual={written}")
    return written


def main() -> int:
    _bootstrap_env()
    args = _parse_args()
    if getattr(args, "check_source", False):
        source_package_id = require_non_tushare_source_package(args.source_package)
        _validate_resolved_source(_resolve_source_handlers(source_package_id))
        return 0
    if args.batch_days < 1:
        raise ValueError("batch_days 必须大于 0")
    state_path = _state_path(args.state_path)
    inputs = read_backfill_worker_input(args.start_date, args.end_date, STAGE, state_path)
    if inputs is None:
        source_package_id = require_non_tushare_source_package(args.source_package)
        resolved_source = _resolve_source_handlers(source_package_id)
        _validate_resolved_source(resolved_source)
    else:
        source_package_id = None
        resolved_source = None
    paired = bool(os.getenv(WORKER_RUN_ID_ENV))
    fact_digests: dict[str, str] | None = {} if paired and inputs is None else None
    days, stock_universes = read_backfill_checkpoint(
        state_path,
        args.start_date,
        args.end_date,
        stage=STAGE,
        source_package_id=source_package_id,
        money_flow_fact_digests=fact_digests,
    )
    completed = set(days)
    eligible = eligible_active_trade_dates(args.start_date, args.end_date)
    if inputs is not None and set(inputs) != set(eligible):
        raise RuntimeError("资金流文件的交易日与已完成日线的股票池不一致")
    candidates = [day for day in eligible if day not in completed]
    batch = candidates[: args.batch_days]
    if batch == []:
        print("stock_money_flow_backfill=complete")
        return 0
    _ensure_table()
    for trade_date in batch:
        markets = active_stock_universe(trade_date)
        if inputs is None:
            rows = _backfill_day(
                trade_date,
                markets,
                source_package_id,
                resolved_source=resolved_source,
                fact_digests=fact_digests,
            )
        else:
            items, source = backfill_file_rows(inputs, trade_date, "money_flow", markets)
            rows = _write_rows(trade_date, markets, items, source=source)
        completed.add(trade_date)
        if paired:
            stock_universes[trade_date] = stock_universe_digest(markets)
        checkpoint_sha256 = write_backfill_checkpoint(
            state_path,
            completed,
            stock_universes,
            stage=STAGE,
            source_package_id=source_package_id,
            money_flow_fact_digests=fact_digests,
        )
        print(f"stock_money_flow_backfill=success trade_date={trade_date} rows={rows}", flush=True)
    if paired:
        print(f"stock_backfill_checkpoint_sha256={checkpoint_sha256}")
    print(f"stock_money_flow_backfill=batch_complete processed={len(batch)} remaining={len(candidates) - len(batch)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
