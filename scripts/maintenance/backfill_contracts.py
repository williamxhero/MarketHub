from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date
from decimal import Context, Decimal, Inexact
from fractions import Fraction
from hashlib import sha256
from inspect import signature
import json
import math
from numbers import Real
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile


MIN_ACTIVE_BACKFILL_STOCKS = 1000
STOCK_MARKETS = ("SHSE", "SZSE")
MARKET_SCOPE = "shsz_ordinary_a_v2"
_MARKET_ALIASES = {
    "SHSE": ("SHSE", "SH", "SSE", "XSHG"),
    "SZSE": ("SZSE", "SZ", "XSHE"),
    "BJSE": ("BJSE", "BSE", "BJ", "XBEI", "XBSE", "BEIJING", "北交所", "北京证券交易所"),
    "HKEX": ("HKEX", "HK", "HKSE", "SEHK", "XHKG", "香港", "港股", "港交所", "香港交易所"),
}
_CANONICAL_VENUES = {alias: venue for venue, aliases in _MARKET_ALIASES.items() for alias in aliases}
_ORDINARY_CODES = {
    "SHSE": r"(600|601|603|605|688)[0-9]{3}",
    "SZSE": r"(000|001|002|003|300|301|302)[0-9]{3}",
}
_ARCHIVED_OUTSIDE_CODES = {
    "SHSE": r"(689|900)[0-9]{3}",
    "SZSE": r"(200|201)[0-9]{3}",
    # Legacy stock catalogs also contain these two Beijing index identifiers.
    "BJSE": r"((43|83|87|88|92)[0-9]{4}|899050|899601)",
    "HKEX": r"[0-9]{4,5}",
}
MONEY_FLOW_FIELDS = ("main_inflow", "main_outflow", "net_inflow", "active_buy_amount")
# Four directional buckets may each be rounded independently to 0.01 ten-thousand yuan.
AMOUNT_ROUNDING_TOLERANCE_YUAN = 200
WORKER_RUN_ID_ENV = "MARKETHUB_BACKFILL_WORKER_RUN_ID"
FUNDED_SCOPE_RECEIPT_ENV = "MARKETHUB_BACKFILL_FUNDED_SCOPE_RECEIPT"
FUNDED_SCOPE_RECEIPT_SHA256_ENV = "MARKETHUB_BACKFILL_FUNDED_SCOPE_RECEIPT_SHA256"
EXPECTED_CHECKPOINT_ENV = "MARKETHUB_BACKFILL_EXPECTED_CHECKPOINT_SHA256"
FILE_INPUT_ENV = "MARKETHUB_BACKFILL_INPUT_BUNDLE"
FILE_INPUT_SHA256_ENV = "MARKETHUB_BACKFILL_INPUT_SHA256"
FILE_INTENT_ENV = "MARKETHUB_BACKFILL_FILE_INTENT"
FILE_INTENT_SHA256_ENV = "MARKETHUB_BACKFILL_FILE_INTENT_SHA256"
FILE_DISPATCH_FD_ENV = "MARKETHUB_BACKFILL_FILE_DISPATCH_FD"
MAX_WORKER_STATE_BYTES = 1024 * 1024
MAX_FILE_INPUT_BYTES = 64 * 1024 * 1024
FILE_INPUT_FORMAT = "markethub-stock-backfill-input-v1"
REVIEWED_INDICATOR_FIELDS = {
    "turnover_rate", "total_mv", "float_mv", "total_share", "float_share", "free_share",
}


def is_ordinary_stock(market: object, code: object) -> bool:
    return (isinstance(market, str) and market in _ORDINARY_CODES and isinstance(code, str)
            and code != "000000" and re.fullmatch(_ORDINARY_CODES[market], code) is not None)


def is_archived_outside(market: object, code: object) -> bool:
    venue = _CANONICAL_VENUES.get(market) if isinstance(market, str) else None
    return (venue in _ARCHIVED_OUTSIDE_CODES and isinstance(code, str)
            and re.fullmatch(_ARCHIVED_OUTSIDE_CODES[venue], code) is not None)


def reviewed_stock_filter(market_sql: str, code_sql: str) -> str:
    """Keep ordinary, unknown and conflicting historical stock keys for validation."""
    outside = [
        f"({market_sql} in ({', '.join(map(repr, _MARKET_ALIASES[venue]))}) and {code_sql} ~ '^{pattern}$')"
        for venue, pattern in _ARCHIVED_OUTSIDE_CODES.items()
    ]
    return "(" + " or ".join(outside) + ") is not true"


HISTORICAL_STOCK_FILTER = reviewed_stock_filter("market", "code")
ORDINARY_A_SHARE_FILTER = "(" + " or ".join(
    f"(market = '{market}' and code ~ '^{pattern}$')" for market, pattern in _ORDINARY_CODES.items()
) + ") is true and code <> '000000'"


def _identity_fields_match(row: Mapping, market: str, code: str) -> bool:
    aliases = _MARKET_ALIASES[_CANONICAL_VENUES[market]]
    for field in ("market", "exchange", "stock_market", "venue"):
        value = row.get(field)
        if value is not None and value != "" and (not isinstance(value, str) or value.strip().upper() not in aliases):
            return False
    permitted = {code} | {f"{alias}.{code}" for alias in aliases} | {f"{code}.{alias}" for alias in aliases}
    for field in ("ts_code", "stock_code", "security_code", "symbol", "ticker"):
        value = row.get(field)
        if value is not None and value != "" and (not isinstance(value, str) or value.strip().upper() not in permitted):
            return False
    return True


def project_reviewed_stock_rows(rows: object) -> list[Mapping]:
    if not isinstance(rows, list):
        raise RuntimeError("invalid dated historical stock rows")
    projected = []
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise RuntimeError("invalid dated historical stock row")
        market, code = row.get("market"), row.get("code")
        ordinary, outside = is_ordinary_stock(market, code), is_archived_outside(market, code)
        if not (ordinary or outside) or not _identity_fields_match(row, market, code):
            raise RuntimeError(f"invalid dated historical stock identity: {market!r} {code!r}")
        if ordinary:
            if (market, code) in seen:
                raise RuntimeError(f"duplicate dated historical stock identity: {market} {code}")
            seen.add((market, code))
            projected.append(row)
    return projected


def file_stock_markets(rows: object, day: str, stage: str) -> dict[str, str]:
    if not isinstance(rows, list):
        raise ValueError(f"invalid rows in stock backfill input: {day} {stage}")
    markets = {}
    for row in rows:
        if (not isinstance(row, Mapping) or not is_ordinary_stock(row.get("market"), row.get("code"))
                or not _identity_fields_match(row, row["market"], row["code"]) or row.get("trade_date") != day):
            raise ValueError(f"invalid stock identity or trade date in input: {day} {stage}")
        code = row["code"]
        if code in markets:
            raise ValueError(f"duplicate stock identity in input: {day} {stage} {code}")
        markets[code] = row["market"]
    return markets


class FileFloat(float):
    """Keep the JSON token for exact validation without changing float semantics."""

    __slots__ = ("literal",)

    def __new__(cls, literal: str):
        value = super().__new__(cls, literal)
        value.literal = literal
        return value


class FileMoneyFlowRow(dict):
    """Keep JSON literals outside the fields used for binding and inspection."""

    __slots__ = ("literals",)

    def __init__(self, row: dict) -> None:
        super().__init__(row)
        self.literals = {
            field: row[field].literal
            for field in MONEY_FLOW_FIELDS if isinstance(row.get(field), FileFloat)
        }

    def amount(self, field: str) -> Decimal:
        if field not in self.literals:
            return Decimal(self[field])  # JSON integers are already exact.
        literal = self.literals[field]
        if not self[field]:
            # A true zero can have an exponent outside Decimal's supported range.
            if literal.lower().partition("e")[0].strip("-0."):
                raise RuntimeError(f"资金流定日核对数值下溢: code={self['code']} field={field}")
            return Decimal(0)
        return Decimal(literal)


def unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def validate_completed_trade_dates(
    dates: object, start_date: str, end_date: str, path: Path
) -> tuple[str, ...]:
    if (
        not isinstance(dates, list) or not dates
        or any(not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day)
               or not start_date <= day <= end_date for day in dates)
        or len(dates) != len(set(dates))
    ):
        raise ValueError(f"expected unique completed dates inside this batch: {path}")
    for day in dates:
        date.fromisoformat(day)
    return tuple(sorted(dates))


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def require_non_tushare_source_package(package_id: str) -> str:
    if (
        not isinstance(package_id, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", package_id) is None
        or package_id.casefold() == "tushare"
        or package_id.casefold().startswith("file.")
    ):
        raise ValueError("股票财务补数必须指定有效的非 Tushare source package")
    return package_id


def read_backfill_file(path: Path, expected_sha256: str, start_date: str, end_date: str) -> dict:
    from backfill_source_approval import APPROVED_DAY

    if not path.is_absolute() or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise ValueError("stock backfill requires an absolute input path and a SHA-256")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"stock backfill input is not a regular file: {path}")
        data = stream.read(MAX_FILE_INPUT_BYTES + 1)
    if len(data) > MAX_FILE_INPUT_BYTES or sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f"stock backfill input size or SHA-256 disagrees: {path}")
    document = json.loads(data, object_pairs_hook=unique_json_keys, parse_constant=_reject_json_constant,
                          parse_float=FileFloat)
    if (
        not isinstance(document, dict)
        or set(document) != {"format", "days"}
        or document["format"] != FILE_INPUT_FORMAT
        or not isinstance(document["days"], dict)
    ):
        raise ValueError(f"unsupported stock backfill input: {path}")
    days = document["days"]
    validate_completed_trade_dates(list(days), start_date, end_date, path)
    for day, sections in days.items():
        if not isinstance(sections, dict) or set(sections) != {"money_flow", "market_indicators"}:
            raise ValueError(f"stock backfill input must cover both stages: {day}")
        indicator_literals = REVIEWED_INDICATOR_FIELDS
        if day == APPROVED_DAY:
            indicator_literals = indicator_literals | {"dv_ratio", "dv_ttm"}
        for stage, entry in sections.items():
            if not isinstance(entry, dict) or set(entry) != {"provider", "raw_sha256", "rows"}:
                raise ValueError(f"invalid input provenance: {day} {stage}")
            provider, raw_hash, rows = entry["provider"], entry["raw_sha256"], entry["rows"]
            if (
                not isinstance(provider, str)
                or not isinstance(raw_hash, str)
                or re.fullmatch(r"[0-9a-f]{64}", raw_hash) is None
                or not isinstance(rows, list)
            ):
                raise ValueError(f"invalid input provenance or rows: {day} {stage}")
            require_non_tushare_source_package(provider)
            file_stock_markets(rows, day, stage)
            for index, row in enumerate(rows):
                if stage == "money_flow":
                    rows[index] = row = FileMoneyFlowRow(row)
                for field, value in row.items():
                    if stage == "market_indicators" and field in indicator_literals:
                        continue
                    if isinstance(value, FileFloat):
                        row[field] = float(value)
    return days


def read_backfill_worker_input(start_date: str, end_date: str, stage: str, state_path: Path) -> dict | None:
    from backfill_source_approval import APPROVED_DAY, includes_approved_day

    if includes_approved_day(start_date, end_date):
        raise ValueError(f"{APPROVED_DAY} stock financial writes require the source-approved atomic paired batch")
    path = os.getenv(FILE_INPUT_ENV, "")
    digest = os.getenv(FILE_INPUT_SHA256_ENV, "")
    if not path and not digest:
        return None
    intent_path = os.getenv(FILE_INTENT_ENV, "")
    intent_digest = os.getenv(FILE_INTENT_SHA256_ENV, "")
    worker_run_id = os.getenv(WORKER_RUN_ID_ENV, "")
    directory = Path(os.environ["MARKETHUB_RUNTIME_ROOT"]).resolve() / "stock-backfill-batches"
    if not intent_path or Path(intent_path).parent != directory or not worker_run_id:
        raise ValueError("stock backfill file inputs require a paired batch intent")
    descriptor = os.open(intent_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if (not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid()
                or status.st_mode & 0o077 or status.st_nlink != 1):
            raise ValueError("stock backfill intent must be a private regular file")
        intent_bytes = stream.read(MAX_WORKER_STATE_BYTES + 1)
    if len(intent_bytes) > MAX_WORKER_STATE_BYTES or sha256(intent_bytes).hexdigest() != intent_digest:
        raise ValueError("stock backfill intent changed after dispatch")
    intent = json.loads(intent_bytes, object_pairs_hook=unique_json_keys, parse_constant=_reject_json_constant)
    if not isinstance(intent, dict) or not isinstance(intent.get("identity"), dict):
        raise ValueError("invalid paired batch intent for stock backfill")
    identity = intent["identity"]
    dispatch = {
        "market_scope": MARKET_SCOPE,
        "start_date": start_date,
        "end_date": end_date,
        f"{stage}_state": str(state_path),
        "input_sha256": digest,
    }
    if (
        intent.get("phase") != f"{stage}_intent"
        or intent.get("file_input_worker_run_id") != worker_run_id
        or Path(intent_path).name != f"{identity.get('batch_id')}.json"
        or any(identity.get(key) != value for key, value in dispatch.items())
    ):
        raise ValueError("stock backfill input does not match its paired batch intent")
    dispatch_fd = os.getenv(FILE_DISPATCH_FD_ENV, "")
    if re.fullmatch(r"[0-9]{2,8}", dispatch_fd) is None:
        raise ValueError("stock backfill file inputs require a live paired dispatch")
    fd = int(dispatch_fd)
    status = os.fstat(fd)
    # The controller retains the only writer; an empty pipe becomes readable on EOF.
    if (
        not stat.S_ISFIFO(status.st_mode)
        or intent.get("file_input_dispatch") != [status.st_dev, status.st_ino]
    ):
        raise ValueError("stock backfill file dispatch does not match its live controller")
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    if poller.poll(0):
        raise ValueError("stock backfill file dispatch controller is no longer active")
    return read_backfill_file(Path(path), digest, start_date, end_date)


def backfill_file_rows(days: dict, trade_date: str, stage: str, markets: Mapping[str, str]) -> tuple[list[dict], str]:
    entry = days[trade_date][stage]
    for code, market in file_stock_markets(entry["rows"], trade_date, stage).items():
        if code not in markets:
            raise ValueError(f"stock backfill input code is not in the traded stock scope: {trade_date} {code}")
        if market != markets[code]:
            raise ValueError(f"stock backfill input market differs from the active stock: {trade_date} {code}")
    return entry["rows"], f"file.{entry['provider']}@{entry['raw_sha256']}"


def _read_worker_checkpoint_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    before = None
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    else:
        # Windows lacks O_NOFOLLOW. Check the leaf and compare it with the opened file.
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"worker state is not a regular file: {path}")
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (
            before is not None and not os.path.samestat(before, opened)
        ):
            raise ValueError(f"worker state is not a regular file: {path}")
        data = stream.read(MAX_WORKER_STATE_BYTES + 1)
    if len(data) > MAX_WORKER_STATE_BYTES:
        raise ValueError(f"worker state exceeds the size limit: {path}")
    return data


def read_paired_worker_checkpoint(
    path: Path, worker_run_id: str, expected_sha256: str
) -> dict[str, object]:
    data = _read_worker_checkpoint_bytes(path)
    if sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f"worker state changed after it was saved: {path}")
    state = json.loads(data, object_pairs_hook=unique_json_keys, parse_constant=_reject_json_constant)
    if not isinstance(state, dict) or state.get("worker_run_id") != worker_run_id:
        raise ValueError(f"worker state belongs to a different execution: {path}")
    if state.get("market_scope") != MARKET_SCOPE:
        raise ValueError(f"worker state has an unverified stock market scope: {path}")
    allowed_fields = {
        "worker_run_id", "completed_trade_dates", "completed_stock_universes", "market_scope",
    }
    allowed_variants = (
        allowed_fields,
        allowed_fields | {"source_package_id"},
        allowed_fields | {"source_package_id", "completed_money_flow_fact_digests"},
    )
    if set(state) not in allowed_variants:
        raise ValueError(f"invalid paired worker state fields: {path}")
    if "source_package_id" in state:
        require_non_tushare_source_package(state["source_package_id"])
    return state


def _standalone_identity(stage: str | None, source_package_id: str | None) -> dict[str, str]:
    if stage not in ("money_flow", "market_indicators") or source_package_id is None:
        raise ValueError("独立补数断点必须指定任务和来源")
    return {
        "stage": stage,
        "source_package_id": require_non_tushare_source_package(source_package_id),
        "market_scope": MARKET_SCOPE,
    }


def read_backfill_checkpoint(
    path: Path, start_date: str, end_date: str, *, source_package_id: str | None = None,
    stage: str | None = None,
    money_flow_fact_digests: dict[str, str] | None = None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    worker_run_id = os.getenv(WORKER_RUN_ID_ENV)
    if worker_run_id:
        expected = os.getenv(EXPECTED_CHECKPOINT_ENV) or None
        if expected is None:
            try:
                path.lstat()
            except FileNotFoundError:
                return (), {}
            raise ValueError(f"配对补数首次执行前发现已有断点: {path}")
        try:
            payload = read_paired_worker_checkpoint(path, worker_run_id, expected)
        except FileNotFoundError:
            raise ValueError(f"配对补数进度文件丢失: {path}") from None
        if payload.get("source_package_id") != source_package_id:
            raise ValueError(f"断点来源与当前 source package 不一致，请使用新 state 文件: {path}")
        dates = validate_completed_trade_dates(payload.get("completed_trade_dates"), start_date, end_date, path)
        if money_flow_fact_digests is not None:
            money_flow_fact_digests.update(
                validate_money_flow_fact_digests(payload.get("completed_money_flow_fact_digests"), dates)
            )
        return dates, validate_stock_universes(payload.get("completed_stock_universes"), dates)
    identity = _standalone_identity(stage, source_package_id)
    try:
        data = _read_worker_checkpoint_bytes(path)
    except FileNotFoundError:
        return (), {}
    payload = json.loads(
        data, object_pairs_hook=unique_json_keys, parse_constant=_reject_json_constant,
    )
    if not isinstance(payload, dict) or "completed_trade_dates" not in payload:
        raise ValueError(f"断点状态格式无效: {path}")
    completed = payload.pop("completed_trade_dates")
    if payload.get("source_package_id") != source_package_id:
        raise ValueError(f"断点来源与当前 source package 不一致。请保留原文件并核对: {path}")
    if payload != identity:
        raise ValueError(f"独立补数断点无法确认属于 {stage} 的沪深范围。请保留原文件并核对: {path}")
    if completed == []:
        return (), {}
    # Unlike a named batch, a standalone job can reuse dates across different windows.
    return validate_completed_trade_dates(completed, "00010101", "99991231", path), {}


def write_backfill_checkpoint(
    path: Path,
    dates: Iterable[str],
    stock_universes: Mapping[str, str],
    *,
    source_package_id: str | None = None,
    stage: str | None = None,
    money_flow_fact_digests: Mapping[str, str] | None = None,
) -> str:
    payload: dict[str, object] = {"completed_trade_dates": sorted(dates)}
    worker_run_id = os.getenv(WORKER_RUN_ID_ENV)
    if worker_run_id:
        payload["worker_run_id"] = worker_run_id
        payload["market_scope"] = MARKET_SCOPE
        payload["completed_stock_universes"] = dict(stock_universes)
        if money_flow_fact_digests is not None:
            payload["completed_money_flow_fact_digests"] = dict(money_flow_fact_digests)
        if source_package_id is not None:
            payload["source_package_id"] = require_non_tushare_source_package(source_package_id)
    else:
        payload.update(_standalone_identity(stage, source_package_id))
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    pending: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
            pending = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        pending.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return sha256(data).hexdigest()


def validate_stock_universes(value: object, dates: Iterable[str] | None = None) -> dict[str, str]:
    if (
        not isinstance(value, dict) or (dates is not None and set(value) != set(dates))
        or any(not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
               for digest in value.values())
    ):
        raise ValueError("股票池凭据与已补交易日不符")
    return value


def stock_universe_digest(markets: Mapping[str, str]) -> str:
    # Hash the same normalized code and market keys that the fact writers use.
    if any(not is_ordinary_stock(market, code) for code, market in markets.items()):
        raise ValueError("stock universe contains an invalid ordinary A-share identity")
    entries = sorted(markets.items())
    return sha256(json.dumps(entries, separators=(",", ":")).encode("ascii")).hexdigest()


def validate_money_flow_fact_digests(value: object, dates: Iterable[str]) -> dict[str, str]:
    expected_dates = set(dates)
    if (
        not isinstance(value, dict)
        or set(value) != expected_dates
        or any(not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
               for digest in value.values())
    ):
        raise ValueError("资金流事实摘要与已补日期不符")
    return value


def read_exact_stock_money_flow_facts(trade_date: str, markets: Mapping[str, str], *, cursor) -> list[dict]:
    # Row locks cannot prevent a concurrent insertion of a new key.
    cursor.execute("lock table fact.stock_money_flow_daily in share mode")
    cursor.execute(
        f"""
        select market, code, main_inflow, main_outflow, net_inflow, active_buy_amount, source
        from fact.stock_money_flow_daily
        where trade_date = %s::date and {HISTORICAL_STOCK_FILTER}
        order by market, code
        """,
        (trade_date,),
    )
    rows = cursor.fetchall()
    expected_keys = {(market, code) for code, market in markets.items()}
    actual_keys = [(row["market"], row["code"]) for row in rows]
    if len(rows) != len(expected_keys) or set(actual_keys) != expected_keys:
        raise RuntimeError(f"资金流事实范围与配对股票池不一致: trade_date={trade_date}")
    return rows


def require_money_flow_relationships(trade_date: str, code: str, row: Mapping[str, object]) -> None:
    for field in ("main_inflow", "main_outflow", "active_buy_amount"):
        if row[field] < 0:
            raise RuntimeError(
                f"资金流成交金额为负: trade_date={trade_date} code={code} field={field}"
            )
    # Main inflow is the large and extra-large portion of all active buys.
    if row["main_inflow"] > row["active_buy_amount"]:
        raise RuntimeError(
            f"资金流 main_inflow 超过 active_buy_amount: trade_date={trade_date} code={code}"
        )


def require_money_flow_within_turnover(
    trade_date: str, market: str, code: str, turnover: float, row: Mapping[str, object],
    *, file_row: Mapping[str, object] | None = None,
) -> None:
    if not math.isfinite(turnover):
        raise RuntimeError(f"资金流定日行情无有效成交额: trade_date={trade_date} market={market} code={code}")
    for field in MONEY_FLOW_FIELDS:
        amount = abs(float(row[field]))
        # Check the double that will be bound or was read under the publication lock.
        if amount > turnover and (
            Fraction(str(amount)) - Fraction(str(turnover)) > AMOUNT_ROUNDING_TOLERANCE_YUAN
        ):
            raise RuntimeError(
                f"资金流金额超过定日成交额: trade_date={trade_date} market={market} code={code} field={field}"
            )
    original = row if file_row is None else file_row
    if isinstance(original, FileMoneyFlowRow):
        # A finite binary64 turnover can extend to 324 decimal places. Add the
        # allowance exactly without rounding the (potentially much longer) input.
        limit = Context(prec=350, traps=[Inexact]).add(
            Decimal(str(turnover)), Decimal(AMOUNT_ROUNDING_TOLERANCE_YUAN),
        )
        amounts = {field: original.amount(field) for field in MONEY_FLOW_FIELDS}
        for field, amount in amounts.items():
            if amount.copy_abs() > limit:
                raise RuntimeError(
                    f"资金流金额超过定日成交额: trade_date={trade_date} "
                    f"market={market} code={code} field={field}"
                )
        require_money_flow_relationships(trade_date, code, amounts)


def stock_money_flow_fact_digest(
    trade_date: str, markets: Mapping[str, str], *, cursor, reviewed_quotes: Mapping[tuple[str, str], dict] | None = None,
) -> str:
    rows = read_exact_stock_money_flow_facts(trade_date, markets, cursor=cursor)
    payload = []
    for row in rows:
        values = [row[field] for field in MONEY_FLOW_FIELDS]
        if any(not _valid_metric(value) for value in values) or not isinstance(row["source"], str):
            raise RuntimeError(f"资金流事实字段无效: trade_date={trade_date} market={row['market']} code={row['code']}")
        if reviewed_quotes is not None:
            market, code = row["market"], row["code"]
            require_money_flow_within_turnover(trade_date, market, code, reviewed_quotes[market, code]["amount"], row)
        payload.append([row["market"], row["code"], *[float(value) for value in values], row["source"]])
    data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    return sha256(data).hexdigest()


_REVIEWED_STOCK_LISTS = ("expected_priced", "baseline_active", "baseline_halted", "provisional_keys", "reviewed_changes")
_REVIEWED_STOCK_ROWS_SQL = (
    "select jsonb_build_object("
    + ", ".join(f"'{key}',{key}" for key in _REVIEWED_STOCK_LISTS)
    + ") as reviewed from audit.stock_daily_recovery_scope where trade_date = "
)
StockKey = tuple[str, str]


def _project_reviewed_roster(
    reviewed: Mapping | None, trade_date: str,
) -> tuple[set[StockKey], set[StockKey], set[StockKey], set[StockKey]] | None:
    if reviewed is None:
        return None
    ordinary = {key: project_reviewed_stock_rows(reviewed[key]) for key in _REVIEWED_STOCK_LISTS}
    if not any(ordinary.values()) and any(reviewed.values()):
        return None  # The receipt is entirely outside the ordinary A-share scope.
    keys = {kind: {(row["market"], row["code"]) for row in rows} for kind, rows in ordinary.items()}
    active, halted = keys["baseline_active"], keys["baseline_halted"]
    if not halted <= active:
        raise RuntimeError("dated financial suspension does not belong to the baseline roster")
    added, removed = set(), set()
    day = date.fromisoformat(trade_date)
    for row in ordinary["reviewed_changes"]:
        key = row["market"], row["code"]
        action, effective = row.get("action"), row.get("effective_date")
        if not isinstance(effective, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", effective) is None:
            raise RuntimeError(f"invalid dated financial lifecycle date: {key}")
        if date.fromisoformat(effective) > day:
            raise RuntimeError(f"dated financial lifecycle action is not yet effective: {key}")
        if action == "listed" and key not in active:
            added.add(key)
        elif action == "delisted" and key in active - halted:
            removed.add(key)
        else:
            raise RuntimeError(f"dated financial lifecycle action conflicts with the baseline: {key}")
    priced = keys["expected_priced"]
    if priced != (active | added) - (removed | halted) or not keys["provisional_keys"] <= added:
        raise RuntimeError("dated financial priced roster differs from its approved lifecycle and suspension evidence")
    return priced, added, removed, halted


def has_reviewed_stock_scope(trade_date: str, *, cursor) -> bool:
    row = cursor.execute(_REVIEWED_STOCK_ROWS_SQL + "%s::date", (trade_date,)).fetchone()
    return row is not None and _project_reviewed_roster(row["reviewed"], trade_date) is not None


def active_stock_universe(
    trade_date: str, *, read_rows: Callable[[str, tuple[str]], list[dict]] | None = None, cursor=None,
) -> dict[str, str]:
    statement = f"""
        with target as (
            select trade_date from ref.trade_calendar
            where exchange='SHSE' and is_open and trade_date=%s::date
        ), halts as materialized (
            select distinct halt.market,halt.code from fact.stock_suspension_history halt
            join target on target.trade_date between halt.suspend_start_date and halt.suspend_end_date
            where halt.status='suspended'
        )
        select (
            select jsonb_agg(jsonb_build_object(
                'market',daily.market,'code',daily.code,'amount',daily.amount,'suspended',daily.is_suspended
            ))
            from fact.stock_daily_1d daily join target using(trade_date)
            where {reviewed_stock_filter("daily.market", "daily.code")}
        ) as active, (
            {_REVIEWED_STOCK_ROWS_SQL}target.trade_date
        ) as reviewed, (
            select jsonb_agg(jsonb_build_array(stock.market,stock.code,stock.identity_status,stock.listed_date is not null))
            from ref.stock stock
            where (stock.listed_date is null or stock.listed_date<=target.trade_date)
              and (stock.delisted_date is null or stock.delisted_date>target.trade_date)
              and stock.code is distinct from '000000'
              and {reviewed_stock_filter("stock.market", "stock.code")}
        ) as catalog, (
            select jsonb_agg(jsonb_build_array(market,code)) from halts
        ) as halted
        from target
    """
    if cursor is not None:
        cursor.execute(statement, (trade_date,))
        rows = cursor.fetchall()
    elif read_rows is not None:
        rows = read_rows(statement, (trade_date,))
    else:
        from quotemux.infra.db.client import query_dataframe

        rows = query_dataframe(statement, (trade_date,)).to_dict("records")
    if len(rows) != 1:
        raise RuntimeError(f"无法读取日线股票池: trade_date={trade_date}")
    day_rows = rows[0]
    reviewed = _project_reviewed_roster(day_rows["reviewed"], trade_date)
    priced, added, removed, reviewed_halted = reviewed if reviewed is not None else (None, set(), set(), None)
    authoritative = set()
    catalog_keys = set()
    for market, code, status, has_listed_date in day_rows["catalog"] or []:
        key = market, code
        if not is_ordinary_stock(*key) or key in catalog_keys:
            raise RuntimeError(f"日线参考名册包含未知或重复股票: trade_date={trade_date} market={market} code={code}")
        catalog_keys.add(key)
        if status == "authoritative" and has_listed_date:
            authoritative.add(key)
        elif status not in ("authoritative", "provisional") or key not in added:
            raise RuntimeError(f"日线参考名册包含未确认股票: trade_date={trade_date} market={market} code={code}")
    roster = (authoritative | added) - removed
    halted = roster.intersection((market, code) for market, code in day_rows["halted"] or [])
    expected = roster - halted
    if reviewed is not None and (priced != expected or reviewed_halted != halted):
        raise RuntimeError(f"参考名册或停牌与定日复核不一致: trade_date={trade_date}")
    markets = {}
    seen = set()
    for row in day_rows["active"] or []:
        market, code, amount = row["market"], row["code"], row["amount"]
        if (market, code) not in roster:
            raise RuntimeError(f"日线股票池含未确认证券: trade_date={trade_date} market={market} code={code}")
        if code in seen:
            raise RuntimeError(f"日线股票池代码重复: trade_date={trade_date} code={code}")
        seen.add(code)
        if amount is None:
            continue
        if (not _valid_metric(amount) or amount < 0
                or (amount > 0 and (row["suspended"] is not False or (market, code) in halted))):
            raise RuntimeError(f"日线股票池成交或停牌状态无效: trade_date={trade_date} code={code}")
        if amount > 0:
            markets[code] = market
    if len(markets) < MIN_ACTIVE_BACKFILL_STOCKS:
        raise RuntimeError(f"日线股票池缺失或代码重复: trade_date={trade_date}")
    actual = {(market, code) for code, market in markets.items()}
    if actual != expected:
        raise RuntimeError(f"日线股票池与当日名册不一致: trade_date={trade_date} 缺失={len(expected - actual)}")
    return markets


def require_dated_financial_fact_scope(
    trade_date: str, table: str, *, cursor=None, markets: Mapping[str, str] | None = None,
) -> None:
    from psycopg import sql

    if markets is None:
        markets = active_stock_universe(trade_date, cursor=cursor)
    # The shared writer lock protects these keys until the upsert completes.
    statement = sql.SQL("""
        select jsonb_agg(jsonb_build_array(market,code)) as keys from {}
        where trade_date=%s::date and {}
    """).format(sql.Identifier("fact", table), sql.SQL(HISTORICAL_STOCK_FILTER)).as_string()
    if cursor is not None:
        row = cursor.execute(statement, (trade_date,)).fetchone()
    else:
        from quotemux.infra.db.client import query_dataframe

        result = query_dataframe(statement, (trade_date,))
        row = result.iloc[0] if len(result) == 1 else None
    if row is None:
        raise RuntimeError(f"无法校验定日财务事实范围: trade_date={trade_date} table={table}")
    seen = set()
    for market, code in row["keys"] or []:
        if not is_ordinary_stock(market, code) or markets.get(code) != market or code in seen:
            raise RuntimeError(
                f"财务事实存在重复或定日范围外股票: trade_date={trade_date} table={table} market={market} code={code}"
            )
        seen.add(code)


def eligible_active_trade_dates(start_date: str, end_date: str, *, cursor=None) -> tuple[str, ...]:
    statement = f"""
        select coalesce(array_agg(trade_date::text order by trade_date), array[]::text[]) as dates
        from (
            select trade_date
            from fact.stock_daily_1d
            join ref.trade_calendar using (trade_date)
            where exchange='SHSE' and is_open and trade_date >= %s::date
              and trade_date <= coalesce(nullif(%s, '')::date, current_date)
              and {ORDINARY_A_SHARE_FILTER}
            group by trade_date
            having count(distinct (market,code)) filter (
                where amount > 0 and amount < 'Infinity'::float8 and is_suspended is false
            ) >= %s
        ) eligible
        """
    params = (start_date, end_date, MIN_ACTIVE_BACKFILL_STOCKS)
    if cursor is not None:
        cursor.execute(statement, params)
        row = cursor.fetchone()
    else:
        from quotemux.infra.db.client import query_dataframe

        frame = query_dataframe(statement, params)
        row = frame.iloc[0] if len(frame) == 1 else None
    # The database reader returns an empty frame on error. A successful
    # aggregate always contains a row, even for an empty trading window.
    if row is None:
        raise RuntimeError("无法读取补数所需的股票日线交易日")
    return tuple(day.replace("-", "") for day in row["dates"])


def require_enabled_backfill_source(package_id: str):
    from quotemux.config_runtime.models import build_runtime_snapshot
    from quotemux.config_runtime.store import RuntimeConfigStore, _runtime_root

    store = RuntimeConfigStore(_runtime_root())
    active_profile_id = store.read_state().active_profile_id
    profile = next((profile for profile in store.read_profiles() if profile.profile_id == active_profile_id), None)
    if profile is None or not active_profile_id:
        raise RuntimeError("补数需要预先发布的 QuoteMux 活动配置")
    snapshot = build_runtime_snapshot(profile)
    for instance in snapshot.list_enabled_source_instances():
        if instance.package_id == package_id:
            return instance
    raise RuntimeError(f"补数来源 {package_id} 未启用")


def load_backfill_source_handlers(instance, names: tuple[str, ...]) -> tuple[Callable, ...]:
    from quotemux.config_runtime.store import read_import_roots
    from quotemux.config_runtime.validation import validate_manifests
    from quotemux.source_packages.instance_context import use_source_instance
    from quotemux.source_packages.loader import load_builtin_manifests, load_external_manifests
    from quotemux.source_packages.registry import _activate_import_roots, _load_handler

    roots = read_import_roots()
    _activate_import_roots(roots)
    manifests = {manifest.package_id: manifest for manifest in load_builtin_manifests() + load_external_manifests(roots)}
    manifest = manifests.get(instance.package_id)
    if manifest is None:
        raise ValueError(f"补数来源包未安装: {instance.package_id}")
    with use_source_instance(instance):
        validate_manifests((manifest,))
        return tuple(_load_handler(manifest, name, roots) for name in names)


def validate_source_handlers(instance, handlers: Iterable[Callable], argument_count: int) -> None:
    from quotemux.source_packages.instance_context import use_source_instance

    with use_source_instance(instance):
        for handler in handlers:
            try:
                _validate_source_handler(handler, argument_count)
            except TypeError as exc:
                raise ValueError(f"source handler has an incompatible signature: {instance.package_id}") from exc


def _validate_source_handler(handler, argument_count: int) -> None:
    from quotemux.source_packages.isolated import IsolatedPackageHandler, ensure_package_environment
    from quotemux.source_packages.isolated import _portable_sys_paths, _source_instance_timeout_seconds, _worker_env

    if not callable(handler):
        raise ValueError(f"source handler is not callable: {handler!r}")
    if not isinstance(handler, IsolatedPackageHandler):
        signature(handler).bind(*([None] * argument_count))
        return

    # Import with the same interpreter, environment, and path setup as QuoteMux's worker.
    probe = """
from importlib import import_module
from inspect import signature
import json
import sys
from quotemux.source_packages.worker import _activate_import_paths, _load_source_instance
from quotemux.source_packages.instance_context import use_source_instance

paths, roots, package, target, argument_count = json.loads(sys.argv[1])
_activate_import_paths(tuple(paths), tuple(roots), package)
module, separator, name = target.partition(":")
if not module or not separator or not name:
    raise TypeError(f"invalid handler target: {target}")
with use_source_instance(_load_source_instance({})):
    signature(getattr(import_module(module), name)).bind(*([None] * argument_count))
"""
    environment = ensure_package_environment(handler.manifest)
    payload = json.dumps([_portable_sys_paths(), handler.import_roots, handler.manifest.package_root, handler.target, argument_count])
    try:
        completed = subprocess.run(
            [environment.python_executable, "-c", probe, payload],
            env=_worker_env(handler.import_roots, handler.manifest.package_root),
            capture_output=True,
            timeout=_source_instance_timeout_seconds(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"isolated handler import timed out: {handler.target}") from exc
    if completed.returncode:
        raise ValueError(f"cannot import isolated handler: {handler.target}")


def _valid_metric(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def require_complete_rows(
    *,
    trade_date: str,
    expected_markets: Mapping[str, str],
    items: Iterable[Mapping[str, object]],
    required_fields: Iterable[str],
    label: str,
) -> dict[str, Mapping[str, object]]:
    """Require one complete provider row for every expected active stock.

    Each returned security must be an ordinary A share. Every active stock
    must occur exactly once and have all required finite fact fields.
    """
    expected = dict(expected_markets)
    if any(not is_ordinary_stock(market, code) for code, market in expected.items()):
        raise RuntimeError(f"{label} 股票池含无效身份: trade_date={trade_date}")
    fields = tuple(required_fields)
    by_code: dict[str, Mapping[str, object]] = {}
    seen = set()
    for item in items:
        code = item.get("code")
        market = next((venue for venue in STOCK_MARKETS if is_ordinary_stock(venue, code)), None)
        if (market is None or not _identity_fields_match(item, market, code)
                or ("market" in item and item["market"] != market)):
            raise RuntimeError(
                f"{label} 返回非沪深普通 A 股或冲突身份: trade_date={trade_date} code={code!r}"
            )
        if str(item.get("trade_date", "")).replace("-", "") != trade_date:
            raise RuntimeError(f"{label} 返回交易日不符: trade_date={trade_date} code={code}")
        if code in seen:
            raise RuntimeError(f"{label} 返回重复代码: trade_date={trade_date} code={code}")
        seen.add(code)
        if code in expected:
            by_code[code] = item
    missing = sorted(expected.keys() - by_code.keys())
    if missing:
        raise RuntimeError(f"{label} 缺少股票代码: trade_date={trade_date} missing={','.join(missing[:20])}")
    incomplete = {
        code: [field for field in fields if not _valid_metric(by_code[code].get(field))]
        for code in sorted(expected)
    }
    incomplete = {code: values for code, values in incomplete.items() if values}
    if incomplete:
        sample = ";".join(f"{code}:{','.join(values)}" for code, values in list(incomplete.items())[:20])
        raise RuntimeError(f"{label} 必填字段缺失或数值无效: trade_date={trade_date} rows={sample}")
    return by_code
