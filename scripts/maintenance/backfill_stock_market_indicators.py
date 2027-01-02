from __future__ import annotations

import argparse
from decimal import Context, Decimal, Inexact
from fractions import Fraction
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
from typing import Callable

from backfill_contracts import (
    FUNDED_SCOPE_RECEIPT_ENV,
    FUNDED_SCOPE_RECEIPT_SHA256_ENV,
    FileFloat,
    WORKER_RUN_ID_ENV,
    active_stock_universe,
    backfill_file_rows,
    eligible_active_trade_dates,
    has_reviewed_stock_scope,
    load_backfill_source_handlers,
    read_backfill_checkpoint,
    read_backfill_worker_input,
    HISTORICAL_STOCK_FILTER,
    MARKET_SCOPE,
    require_dated_financial_fact_scope,
    require_enabled_backfill_source,
    require_non_tushare_source_package,
    stock_money_flow_fact_digest,
    stock_universe_digest,
    unique_json_keys,
    validate_money_flow_fact_digests,
    validate_stock_universes,
    validate_source_handlers,
    write_backfill_checkpoint,
)
from backfill_stock_money_flow import _bootstrap_env, require_recorded_file_money_flow

STAGE = "market_indicators"
DEFAULT_START_DATE = "20200101"
DEFAULT_BATCH_DAYS = 5
REQUIRED_BASIC_FIELDS = ("turnover_rate", "total_share", "float_share", "free_share")
REQUIRED_VALUATION_FIELDS = ("dv_ratio", "dv_ttm")
REQUIRED_MARKET_VALUE_FIELDS = ("total_mv", "float_mv")
QUOTE_ABS_TOLERANCE = Fraction("0.00005")
QUOTE_REL_TOLERANCE = Fraction("1e-12")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按交易日回填全市场换手率和流通市值")
    parser.add_argument("--start-date", default=DEFAULT_START_DATE, help="起始交易日，YYYYMMDD")
    parser.add_argument("--end-date", default="", help="结束交易日，YYYYMMDD，默认最新完整交易日")
    parser.add_argument("--batch-days", type=int, default=DEFAULT_BATCH_DAYS, help="本次最多处理的交易日数")
    parser.add_argument("--state-path", default="", help="断点状态文件路径")
    parser.add_argument(
        "--source-package",
        default=os.getenv("MARKETHUB_MARKET_INDICATORS_SOURCE_PACKAGE", ""),
        help="提供全部市场指标字段的启用来源包，不允许 Tushare",
    )
    parser.add_argument("--check-source", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def _state_path(value: str) -> Path:
    if value != "":
        return Path(value).expanduser()
    return Path(os.environ["MARKETHUB_DATA_ROOT"]) / "backfill_state" / "stock_market_indicators.json"


def _fetch_indicators(
    trade_date: str,
    source_package_id: str,
    *,
    resolved_source: tuple[object, tuple[Callable[..., object], ...]] | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    from quotemux.source_packages.instance_context import use_source_instance

    source_instance, handlers = resolved_source or _resolve_source_handlers(source_package_id)
    basic_handler, valuation_handler, market_value_handler = handlers
    with use_source_instance(source_instance):
        basic_items = basic_handler("", "", trade_date, "", "")
        valuation_items = valuation_handler("", "", trade_date, "", "")
        market_value_items = market_value_handler("", "", trade_date, "", "")
    return (
        [item.model_dump() for item in basic_items],
        [item.model_dump() for item in valuation_items],
        [item.model_dump() for item in market_value_items],
    )


def _resolve_source_handlers(
    source_package_id: str,
) -> tuple[object, tuple[Callable[..., object], ...]]:
    source_instance = require_enabled_backfill_source(source_package_id)
    handlers = load_backfill_source_handlers(
        source_instance,
        ("get_stock_daily_basic", "get_stock_daily_valuation", "get_stock_daily_market_value"),
    )
    return source_instance, handlers


def _validate_resolved_source(resolved_source) -> None:
    validate_source_handlers(resolved_source[0], resolved_source[1], 5)

def _ensure_table(cursor=None) -> None:
    statements = (
        """
        create table if not exists fact.stock_market_indicators_daily (
            market text not null,
            code text not null,
            trade_date date not null,
            turnover_rate double precision,
            total_mv double precision,
            float_mv double precision,
            total_share double precision,
            float_share double precision,
            free_share double precision,
            dv_ratio double precision,
            dv_ttm double precision,
            source text not null,
            loaded_at timestamp with time zone not null default now(),
            primary key (market, code, trade_date)
        )
        """,
        "create index if not exists stock_market_indicators_daily_date_idx on fact.stock_market_indicators_daily (trade_date)",
        "alter table fact.stock_market_indicators_daily add column if not exists float_share double precision",
        "alter table fact.stock_market_indicators_daily add column if not exists free_share double precision",
        "alter table fact.stock_market_indicators_daily add column if not exists dv_ratio double precision",
        "alter table fact.stock_market_indicators_daily add column if not exists dv_ttm double precision",
        "alter table fact.stock_market_indicators_daily add column if not exists total_share double precision",
        "alter table fact.stock_market_indicators_daily add column if not exists total_mv double precision",
    )
    if cursor is None:
        from quotemux.infra.db.client import execute_sql

        for statement in statements:
            if not execute_sql(statement, ()):
                raise RuntimeError("创建流通市值和换手率事实表失败")
        return
    for statement in statements:
        cursor.execute(statement)


def prepare_indicator_rows(
    trade_date: str,
    markets: dict[str, str],
    basic_items: list[dict[str, object]],
    valuation_items: list[dict[str, object]],
    market_value_items: list[dict[str, object]],
    *,
    source: str,
) -> list[tuple]:
    from backfill_contracts import require_complete_rows

    basic_by_code = require_complete_rows(
        trade_date=trade_date, expected_markets=markets, items=basic_items,
        required_fields=REQUIRED_BASIC_FIELDS, label="市场指标 basic",
    )
    valuation_by_code = require_complete_rows(
        trade_date=trade_date, expected_markets=markets, items=valuation_items,
        required_fields=REQUIRED_VALUATION_FIELDS, label="市场指标 valuation",
    )
    market_value_by_code = require_complete_rows(
        trade_date=trade_date, expected_markets=markets, items=market_value_items,
        required_fields=REQUIRED_MARKET_VALUE_FIELDS, label="市场指标 market_value",
    )
    codes = sorted(markets)
    for code in codes:
        basic = basic_by_code[code]
        shares = (basic["free_share"], basic["float_share"], basic["total_share"])
        free_share, float_share, total_share = (
            _file_decimal(value) if isinstance(value, FileFloat) else value for value in shares
        )
        stored_free_share, stored_float_share, stored_total_share = map(float, shares)
        if not (
            0 <= free_share <= float_share <= total_share
            and 0 <= stored_free_share <= stored_float_share <= stored_total_share
        ):
            raise RuntimeError(
                f"市场指标股本关系无效: trade_date={trade_date} code={code} "
                "expected 0 <= free_share <= float_share <= total_share"
            )
    return [
        (
            markets[code],
            code,
            trade_date,
            basic_by_code[code]["turnover_rate"],
            market_value_by_code[code]["total_mv"],
            market_value_by_code[code]["float_mv"],
            basic_by_code[code]["total_share"],
            basic_by_code[code]["float_share"],
            basic_by_code[code]["free_share"],
            valuation_by_code[code]["dv_ratio"],
            valuation_by_code[code]["dv_ttm"],
            source,
        )
        for code in codes
    ]


def _write_rows(
    trade_date: str,
    markets: dict[str, str],
    basic_items: list[dict[str, object]],
    valuation_items: list[dict[str, object]],
    market_value_items: list[dict[str, object]],
    *,
    source: str,
    funded_file: tuple[list[dict[str, object]], str] | None = None,
    funded_money_flow_digest: str | None = None,
    cursor=None,
) -> int:
    rows = prepare_indicator_rows(
        trade_date, markets, basic_items, valuation_items, market_value_items, source=source,
    )
    statement = """
        insert into fact.stock_market_indicators_daily (market, code, trade_date, turnover_rate, total_mv, float_mv, total_share, float_share, free_share, dv_ratio, dv_ttm, source)
        values (%s, %s, %s::date, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (market, code, trade_date) do update set
            turnover_rate = excluded.turnover_rate,
            total_mv = excluded.total_mv,
            float_mv = excluded.float_mv,
            total_share = excluded.total_share,
            float_share = excluded.float_share,
            free_share = excluded.free_share,
            dv_ratio = excluded.dv_ratio,
            dv_ttm = excluded.dv_ttm,
            source = excluded.source,
            loaded_at = now()
        """
    if cursor is None:
        _write_fact_rows(trade_date, markets, statement, rows, funded_file, funded_money_flow_digest)
    else:
        _write_fact_rows_with_cursor(cursor, trade_date, markets, statement, rows, funded_file, funded_money_flow_digest)
    return len(rows)


def _write_fact_rows(
    trade_date: str, markets: dict[str, str], statement: str, rows: list[tuple],
    funded_file: tuple[list[dict[str, object]], str] | None,
    funded_money_flow_digest: str | None,
) -> None:
    from quotemux.infra.db.client import _acquire_connection, _release_connection
    from quotemux.infra.db.locks import acquire_stock_fact_publication_lock

    connection = _acquire_connection()
    try:
        with connection.transaction(), connection.cursor() as cursor:
            # Reads after lock acquisition must see commits made while waiting.
            cursor.execute("set transaction isolation level read committed")
            acquire_stock_fact_publication_lock(cursor)
            _write_fact_rows_with_cursor(cursor, trade_date, markets, statement, rows, funded_file, funded_money_flow_digest)
    finally:
        _release_connection(connection)


def _write_fact_rows_with_cursor(
    cursor, trade_date: str, markets: dict[str, str], statement: str, rows: list[tuple],
    funded_file: tuple[list[dict[str, object]], str] | None, funded_money_flow_digest: str | None,
) -> None:
    from backfill_source_approval import APPROVED_DAY

    if active_stock_universe(trade_date, cursor=cursor) != markets:
        raise RuntimeError(f"市场指标写入时日线股票池已变化: trade_date={trade_date}")
    require_dated_financial_fact_scope(trade_date, "stock_market_indicators_daily", cursor=cursor, markets=markets)
    # The daily amount may have changed since the funding transaction.
    # Check the locked funding rows against the same quotes as the indicators.
    reviewed_quotes = None
    if has_reviewed_stock_scope(trade_date, cursor=cursor):
        reviewed_quotes = _check_reviewed_quote_values(cursor, trade_date, rows)
    elif trade_date == APPROVED_DAY:
        raise RuntimeError("formal stock finance backfill lost committed dated quote coverage")
    if funded_file is not None:
        require_recorded_file_money_flow(
            trade_date, markets, *funded_file, cursor=cursor, reviewed_quotes=reviewed_quotes,
        )
    if funded_money_flow_digest is not None:
        actual_digest = stock_money_flow_fact_digest(
            trade_date, markets, cursor=cursor, reviewed_quotes=reviewed_quotes,
        )
        if actual_digest != funded_money_flow_digest:
            raise RuntimeError(f"配对资金流事实在指标写入前发生变化: trade_date={trade_date}")
    if funded_file is not None:
        # Preserve the original JSON-to-double binding after the optional exact check.
        rows = [tuple(float(value) if isinstance(value, FileFloat) else value for value in row) for row in rows]
    cursor.executemany(statement, rows)


def _file_decimal(value: FileFloat) -> Decimal:
    if not value:
        # Exact zero may have an exponent outside Decimal's supported range.
        if value.literal.lower().partition("e")[0].strip("-0."):
            raise RuntimeError("市场指标定日核对数值下溢")
        return Decimal(0)
    return Decimal(value.literal)


def _quote_fraction(value) -> Fraction:
    if isinstance(value, FileFloat):
        value = _file_decimal(value)
    if isinstance(value, Decimal):
        if not value:
            return Fraction(0)
        if not -324 <= value.adjusted() <= 308 or not float(value):
            raise RuntimeError("市场指标定日核对数值超出支持精度")
        # Bound the denominator, ignoring insignificant zeros but never rounding
        # away a significant digit. Use a private context, independent of callers.
        try:
            return Fraction(value.normalize(Context(prec=4096, traps=[Inexact])))
        except Inexact as exc:
            raise RuntimeError("市场指标定日核对数值超出支持精度") from exc
    return Fraction(str(value))


def _matches_quote(reported, calculated: Fraction) -> bool:
    try:
        if not isfinite(reported) or not isfinite(calculated):
            return False
    except (OverflowError, TypeError, ValueError):
        return False
    actual = _quote_fraction(reported)
    tolerance = max(QUOTE_ABS_TOLERANCE, QUOTE_REL_TOLERANCE * max(abs(actual), abs(calculated)))
    return abs(actual - calculated) <= tolerance


def _check_reviewed_quote_values(cursor, trade_date: str, rows: list[tuple]) -> dict[tuple[str, str], dict]:
    cursor.execute(
        f"""
        select market, code, close, volume, amount from fact.stock_daily_1d
        where trade_date = %s::date and coalesce(amount, 0) > 0 and {HISTORICAL_STOCK_FILTER}
        """,
        (trade_date,),
    )
    daily = cursor.fetchall()
    by_key = {(row["market"], row["code"]): row for row in daily}
    if len(by_key) != len(daily) or set(by_key) != {(row[0], row[1]) for row in rows}:
        raise RuntimeError(f"市场指标与定日行情证券范围不一致: trade_date={trade_date}")
    for market, code, _, turnover_rate, total_mv, float_mv, total_share, float_share, *_ in rows:
        quote = by_key[(market, code)]
        close, volume = quote["close"], quote["volume"]
        if any(value is None or not isfinite(value) or value <= 0 for value in (close, volume)):
            raise RuntimeError(f"市场指标定日行情无有效收盘价或成交量: trade_date={trade_date} market={market} code={code}")
        if not isfinite(float_share) or float_share <= 0:
            raise RuntimeError(f"市场指标流通股本必须为正: trade_date={trade_date} market={market} code={code}")
        if not isfinite(total_share):
            raise RuntimeError(f"市场指标与定日行情不一致: trade_date={trade_date} market={market} code={code} field=total_mv")
        # Use the decimal inputs before multiplication or division so half a unit
        # in the fourth decimal place is accepted exactly in either direction.
        price = _quote_fraction(close)
        floating = _quote_fraction(float_share)
        # Shares are in ten thousands, market values in ten thousand yuan, and turnover is a percent.
        expected = {
            "turnover_rate": (turnover_rate, _quote_fraction(volume) / floating / 100),
            "total_mv": (total_mv, price * _quote_fraction(total_share)),
            "float_mv": (float_mv, price * floating),
        }
        for field, (reported, calculated) in expected.items():
            if not _matches_quote(reported, calculated):
                raise RuntimeError(
                    f"市场指标与定日行情不一致: trade_date={trade_date} market={market} code={code} field={field}"
                )
    return by_key


def _backfill_trade_date(
    trade_date: str,
    markets: dict[str, str],
    source_package_id: str,
    *,
    resolved_source: tuple[object, tuple[Callable[..., object], ...]] | None = None,
    funded_money_flow_digest: str | None = None,
) -> None:
    expected = len(markets)
    basic_items, valuation_items, market_value_items = _fetch_indicators(
        trade_date,
        source_package_id,
        resolved_source=resolved_source,
    )
    written = _write_rows(
        trade_date,
        markets,
        basic_items,
        valuation_items,
        market_value_items,
        source=source_package_id,
        funded_money_flow_digest=funded_money_flow_digest,
    )
    if written != expected:
        raise RuntimeError(f"stock_market_indicators 覆盖不足: trade_date={trade_date} expected={expected} actual={written}")


def _funded_money_flow_facts(
    eligible: tuple[str, ...],
) -> tuple[dict[str, str], dict[str, str]]:
    receipt_path = os.getenv(FUNDED_SCOPE_RECEIPT_ENV)
    expected = os.getenv(FUNDED_SCOPE_RECEIPT_SHA256_ENV)
    if not receipt_path or not expected:
        raise RuntimeError("配对指标补数缺少已验证的资金流股票池")
    data = Path(receipt_path).read_bytes()
    if sha256(data).hexdigest() != expected:
        raise RuntimeError("配对指标补数的资金流凭据在启动后发生变化")
    receipt = json.loads(data, object_pairs_hook=unique_json_keys)
    if not isinstance(receipt, dict) or receipt.get("phase") != "market_indicators_intent":
        raise RuntimeError("配对指标补数的资金流凭据无效")
    identity = receipt.get("identity")
    if not isinstance(identity, dict) or identity.get("market_scope") != MARKET_SCOPE:
        raise RuntimeError("配对指标补数的资金流凭据缺少当前沪深普通 A 股范围")
    scope = validate_stock_universes(receipt.get("money_flow_scope"))
    if not scope:
        raise RuntimeError("配对指标补数缺少已验证的资金流股票池")
    missing = sorted(set(scope) - set(eligible))
    if missing:
        raise RuntimeError(f"资金流已补日期缺少可用的日线股票池: {','.join(missing[:20])}")
    fact_digests = receipt.get("money_flow_fact_digests", {})
    if fact_digests:
        fact_digests = validate_money_flow_fact_digests(fact_digests, scope)
    elif fact_digests != {}:
        raise RuntimeError("配对指标补数的资金流事实摘要无效")
    return scope, fact_digests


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

    days, stock_universes = read_backfill_checkpoint(
        state_path,
        args.start_date,
        args.end_date,
        stage=STAGE,
        source_package_id=source_package_id,
    )
    completed = set(days)
    eligible = eligible_active_trade_dates(args.start_date, args.end_date)
    paired = bool(os.getenv(WORKER_RUN_ID_ENV))
    if paired:
        funded, funded_fact_digests = _funded_money_flow_facts(eligible)
        if inputs is None and set(funded_fact_digests) != set(funded):
            raise RuntimeError("在线配对指标补数缺少资金流事实摘要")
    else:
        funded, funded_fact_digests = {}, {}
    if inputs is not None and set(inputs) != set(funded):
        raise RuntimeError("市场指标文件的交易日与已验证的资金流交易日不一致")
    if paired and any(funded.get(day) != digest for day, digest in stock_universes.items()):
        raise RuntimeError("已补指标的股票池与资金流凭据不一致")
    planned = sorted(funded) if paired else eligible
    candidates = [day for day in planned if day not in completed]
    batch = candidates[: args.batch_days]
    if batch == []:
        print("stock_market_indicators_backfill=complete")
        return 0
    paired_markets = {}
    if paired:
        selected = set(batch)
        # The wrapper holds the shared writer lock across all worker invocations.
        # Check the whole funded scope before the first indicator write, then recheck each batch as it runs.
        dates_to_check = batch if completed else candidates
        for trade_date in dates_to_check:
            markets = active_stock_universe(trade_date)
            if stock_universe_digest(markets) != funded[trade_date]:
                raise RuntimeError(f"日线股票池与资金流补数时的股票池不一致: trade_date={trade_date}")
            if inputs is not None:
                # Another batch can take the writer lock between the two wrappers.
                items, source = backfill_file_rows(inputs, trade_date, "money_flow", markets)
                require_recorded_file_money_flow(trade_date, markets, items, source)
            if trade_date in selected:
                paired_markets[trade_date] = markets

    _ensure_table()
    for trade_date in batch:
        markets = paired_markets[trade_date] if paired else active_stock_universe(trade_date)
        if inputs is None:
            _backfill_trade_date(
                trade_date,
                markets,
                source_package_id,
                resolved_source=resolved_source,
                funded_money_flow_digest=funded_fact_digests.get(trade_date),
            )
        else:
            items, source = backfill_file_rows(inputs, trade_date, "market_indicators", markets)
            funded_file = backfill_file_rows(inputs, trade_date, "money_flow", markets)
            _write_rows(trade_date, markets, items, items, items, source=source, funded_file=funded_file)
        completed.add(trade_date)
        if paired:
            stock_universes[trade_date] = funded[trade_date]
        checkpoint_sha256 = write_backfill_checkpoint(
            state_path,
            completed,
            stock_universes,
            stage=STAGE,
            source_package_id=source_package_id,
        )
        print(f"stock_market_indicators_backfill=success trade_date={trade_date}")
    if paired:
        print(f"stock_backfill_checkpoint_sha256={checkpoint_sha256}")
    print(f"stock_market_indicators_backfill=batch_complete processed={len(batch)} remaining={len(candidates) - len(batch)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
