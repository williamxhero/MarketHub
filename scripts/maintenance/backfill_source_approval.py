"""Verify formal dated stock backfill originals and automated source checks."""

import csv
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from gzip import GzipFile
from hashlib import file_digest, sha256
from io import BytesIO, StringIO
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata
from zlib import error as ZlibError

from backfill_contracts import (
    FileFloat,
    FileMoneyFlowRow,
    MARKET_SCOPE,
    MAX_FILE_INPUT_BYTES,
    MONEY_FLOW_FIELDS,
    STOCK_MARKETS,
    active_stock_universe,
    file_stock_markets,
    require_non_tushare_source_package,
    stock_universe_digest,
    unique_json_keys,
)


PHIELDS_PROVIDER = "phields_l2_archive"
PHIELDS_INDEX = "markethub-phields-l2-originals-index-v1"
SUPERMIND_PROVIDER = "supermind_archive"
SUPERMIND_INDEX = "markethub-supermind-originals-index-v1"
SUPERMIND_ALGORITHM = "shsz-same-day-v1"
SUPERMIND_CALCULATION_SHA256 = "698d439a76cefe41af41b454171056d0e4797eda2a00e77d3ccda269f378bb5b"
SUPERMIND_INPUTS = {
    "quote": "4712d7b0c961056d12f96ea4694f95a03a43ddbfdd47d27fec7c5b65af051fe9",
    "valuation": "4c29e3e08c064ffe4118a59be7994271784501105c5f3985582313f7dbe22ee4",
}
SUPERMIND_SIZES = {SUPERMIND_INPUTS["quote"]: 572197, SUPERMIND_INPUTS["valuation"]: 1152490}
SUPERMIND_REPLAY_FIELDS = {"total_share", "float_share", "total_mv", "float_mv", "turnover_rate"}
APPROVED_DAY = "20261119"
TARGET_TRADE_DATE = "2026-11-19"
TARGET_SOURCE_CUTOFF = datetime(2026, 11, 19, 7, 30, tzinfo=UTC)
# FtShare's 15:00 and 09:30 Beijing session markers for the approved target day.
_FTSHARE_TIMES = {"tsmillis": 1795071600000, "tsmillisopen": 1795051800000}
_FTSHARE_CODE = "tradecode"
_FTSHARE_RECORDS = ("data", "records")
_FTSHARE_BAR_COLUMNS = {_FTSHARE_CODE, "open", "high", "low", "close", "volume", "turnover", "turnoverrate"}
# MarketHub #41 records the ordinary SH/SZ traded roster for this exact recovery.
TARGET_STOCK_UNIVERSE_SHA256 = "f46a35f56e840f2855a544fe9bd02db28215c5d7de6f4d190dbacf351f865cf3"
APPROVAL_FORMAT = "markethub-stock-backfill-source-approval-v3"
LEGACY_APPROVAL_FORMAT = "markethub-stock-backfill-source-approval-v2"
ORIGINAL_INDEX_FORMAT = "markethub-stock-backfill-originals-index-v2"
APPROVAL_PATH_ENV = "MARKETHUB_BACKFILL_SOURCE_APPROVAL"
APPROVAL_PIN_ENV = "MARKETHUB_BACKFILL_SOURCE_APPROVAL_SHA256"
APPROVAL_RAW_ENV = "MARKETHUB_BACKFILL_SOURCE_RAW_DIRECTORY"
MAX_APPROVAL_BYTES = 1024 * 1024
MAX_ORIGINAL_INDEX_BYTES = 32 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
CSV_JSON_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
JSON_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*")
VENUE_NAMES = {
    "SHSE": {"SH", "SHSE", "SSE", "XSHG", "SHANGHAI", "上海", "沪", "沪市", "上交所", "上海证券交易所"},
    "SZSE": {"SZ", "SZSE", "XSHE", "SHENZHEN", "深圳", "深", "深市", "深交所", "深圳证券交易所"},
}
# Canonical names are only for checking identities. Raw field references
# still use the exact original headings. Keep report/listing dates distinct.
MARKET_COLUMNS = {"market", "exchange", "venue", "trademarket", "交易所", "交易市场"}
# Eastmoney RPT_VALUEANALYSIS_DET board identifiers, scoped to TRADE_MARKET.
TRADE_MARKET_CODES = {
    "SHSE": {"069001001001", "069001001003", "069001001006"},
    "SZSE": {"069001002001", "069001002002", "069001002005"},
}
DATE_COLUMNS = {"tradedate", "tradingdate", "valuationdate", "quotedate", "交易日", "交易日期"}
# Event dates may coexist with a trade date. Only their use as evidence is excluded.
_DIVIDEND_EVENT_DATE_COLUMNS = {
    "noticedate", "plannoticedate", "announcementdate", "announcedate", "anndate",
    "planannouncementdate", "impanndate", "implementationnoticedate", "implementationannouncementdate",
    "dividprenoticedate", "dividagmpumdate", "dividplanannouncedate", "dividplandate",
    "equityrecorddate", "recorddate", "bookclosuredate", "dividregistdate", "declarationdate",
    "exdividend", "exdividenddate", "exdivdate", "exdate", "exrightsdate", "exrightdate",
    "exrightsdividenddate", "dividoperatedate", "aregdate", "adivdate", "dividenddate",
    "paydate", "paymentdate", "payabledate", "payoutdate", "dividpaydate", "divlistdate",
    "dividstockmarketdate", "dateofrecord", "exentitlement/exdividenddate", "payableday",
}
_EVENT_DATE_FORMAT = r"(?:(?:格式|format):?)?(?:yyyymmdd|yyyy/mm/dd|yyyy年mm月dd日)"
_EVENT_DATE_SUFFIX = re.compile(rf"(?:\({_EVENT_DATE_FORMAT}\)|\[{_EVENT_DATE_FORMAT}\]|【{_EVENT_DATE_FORMAT}】)$")
_DIVIDEND_PREFIX_ZH = r"(?:(?:现金)?(?:分红|红利|股息|股利)|权益分派)"
_DIVIDEND_EVENT_DATE_ZH = re.compile(
    rf"{_DIVIDEND_PREFIX_ZH}?"
    r"(?:公告|预案公告|实施公告|登记|股权登记|权益登记|除息|除权(?:[/、,]?(?:除)?息|\((?:除)?息\))?|"
    r"派息|分红|派发|发放|支付|到账|红股上市)日期?"
)
# AKShare stock_fhps_detail_em labels NOTICE_DATE as 最新公告日期.
# Match the announcement itself, not arbitrary latest or publication dates.
_LATEST_NOTICE_DATE = re.compile(
    rf"(?:最新{_DIVIDEND_PREFIX_ZH}?|{_DIVIDEND_PREFIX_ZH}最新)公告日期?"
    r"|(?:latest(?:cashdividend|dividend|div)?|(?:cashdividend|dividend|div)latest)"
    r"(?:notice|announcement|announce|ann)date"
)
_RQDATA_SECURITY_COLUMN = "orderbookid"
_NATIVE_CODE_COLUMNS = {"valuationsymbol", "quotesymbol", _RQDATA_SECURITY_COLUMN}
CODE_COLUMNS = {
    "code", "symbol", "ticker", "stockcode", "securitycode", "seccode",
    "secucode", "tscode", "证券代码", "股票代码",
    *_NATIVE_CODE_COLUMNS,
}
# Short HK tickers need an exchange marker to distinguish them from year keys.
_HK_VENUE = r"(?:HK|HKG|XHKG|HKEX|SEHK|港股|港交所)"
_HK_SEPARATOR = r"\s*(?:[.：:_-]\s*)?"
SECURITY_CODE_TOKEN = re.compile(
    rf"{_HK_VENUE}{_HK_SEPARATOR}[0-9]{{1,5}}|[0-9]{{1,5}}{_HK_SEPARATOR}{_HK_VENUE}|"
    r"(?:[A-Z\u4e00-\u9fff]+\.?)?[0-9]{5,6}|[0-9]{5,6}\.[A-Z\u4e00-\u9fff]+"
)
STAGE_UNITS = {
    "money_flow": dict.fromkeys(MONEY_FLOW_FIELDS, "yuan"),
    "market_indicators": {
        "turnover_rate": "percent",
        "total_mv": "ten_thousand_yuan",
        "float_mv": "ten_thousand_yuan",
        "total_share": "ten_thousand_shares",
        "float_share": "ten_thousand_shares",
        "free_share": "ten_thousand_shares",
        "dv_ratio": "percent",
        "dv_ttm": "percent",
    },
}
_FINANCIAL_VALUE_FIELDS = {
    **{field.replace("_", ""): field for fields in STAGE_UNITS.values() for field in fields},
    **{
        name: role
        for role, names in (
            ("turnover_rate", ("turn", "valuationturnoverrate", "换手率")),
            ("total_mv", ("totalmarketcap", "totalmarketcapitalization", "valuationmarketcap", "总市值", "总市场价值")),
            ("float_mv", ("notlimitedmarketcapa", "valuationcurrentmarketcap", "circmv", "floatmarketcap",
                          "circulatingmarketcap", "流通市值", "流通a股市值", "a股流通市值")),
            (None, ("主力流入净额", "主力资金流入净额", "主力净额", "主力资金净额", "activesellamount")),
            # The dated SuperMind field includes current-year proposals, even before ex-date.
            (None, ("valuationdividendrate",)),
            # iWencai uses fiscal-year payments and a year-end price for this yield.
            (None, ("股息率(股票获利率)", "股息率[股票获利率]", "股息率【股票获利率】")),
            ("dv_ttm", ("valuationdividendrate12months",)),
        )
        for name in names
    },
    **{
        stem + suffix: role
        for role, stems in (
            ("net_inflow", ("totalnetinflow", "netinflow")),
            (None, ("mainnetinflow", "netmaininflow", "mainnetoutflow", "netmainoutflow",
                    "totalnetoutflow", "netoutflow")),
        )
        for stem in stems
        for suffix in ("", "amount")
    },
    # net_inflow covers all active orders, not just those above the main-order threshold.
    **{
        prefix + stem + suffix: role
        for role, stems in (
            ("main_inflow", ("主力流入", "主力资金流入")),
            ("main_outflow", ("主力流出", "主力资金流出")),
            ("net_inflow", ("净流入", "资金净流入", "总净流入", "总资金净流入", "全部资金净流入")),
            (None, ("主力净流入", "主力资金净流入", "主力净流出", "主力资金净流出", "主力净买入",
                    "主动卖出", "净流出", "资金净流出", "总净流出", "总资金净流出", "全部资金净流出")),
            ("active_buy_amount", ("主动买入",)),
        )
        for prefix in ("", "今日", "当日")
        for stem in stems
        for suffix in (("", "额", "金额", "净额") if "净" in stem else ("", "额", "金额"))
    },
    # A recognized heading constrains the binding. It does not prove the provider's period or methodology.
    **{
        name: role
        for role, periods in (
            ("dv_ratio", ("上年", "上年度", "上一年", "上一年度", "去年", "previousyear", "prioryear", "lastyear")),
            ("dv_ttm", ("ttm", "12months", "12month", "trailing12month", "trailing12months",
                        "trailingtwelvemonth", "trailingtwelvemonths", "last12month", "last12months", "past12month",
                        "past12months", "近12月", "近十二月", "近12个月", "近十二个月", "过去12个月", "过去十二个月", "滚动12个月", "滚动十二个月")),
            (None, ("当年预案", "本年预案", "当年度预案", "本年度预案", "当年分红预案", "本年分红预案",
                    "currentyearplan", "thisyearplan", "currentyearproposed", "thisyearproposed")),
        )
        for label in ("股息率", "股息收益率", "股利收益率", "dividendyield", "dividendrate")
        for period in periods
        for name in (period + label, label + period, f"{label}({period})", f"{label}[{period}]", f"{label}【{period}】")
    },
    **{
        year + label + suffix: None
        for year in ("当年", "本年", "当年度", "本年度")
        for label in ("股息率", "股息收益率", "股利收益率")
        for plan in ("预案", "分红预案")
        for suffix in (plan, f"({plan})", f"[{plan}]", f"【{plan}】")
    },
}
_FINANCIAL_UNITS = r"(?:(?:人民币)?(?:元|万元|亿元)|yuan|cny|rmb|tenthousandyuan|%|百分比|pct|percent|percentage)"
_FINANCIAL_UNIT_LABEL = rf"(?:(?:单位|units?):?)?{_FINANCIAL_UNITS}"
_FINANCIAL_UNIT_SUFFIX = re.compile(
    rf"(?:\({_FINANCIAL_UNIT_LABEL}\)|\[{_FINANCIAL_UNIT_LABEL}\]|【{_FINANCIAL_UNIT_LABEL}】|/?{_FINANCIAL_UNITS})$"
)
# BaoStock distribution terms may support calculations but are not daily financial values.
_DIVIDEND_PER_SHARE = r"(?:(?:单位|units?):?)?(?:(?:人民币)?元|cny|rmb|yuan|股|shares?)(?:/|per)(?:股|shares?)"
_DIVIDEND_TERMS = re.compile(
    r"divid(?:cashpsbeforetax|cashpsaftertax|stocksps|cashstock|reservetostockps)"
    rf"(?:\({_DIVIDEND_PER_SHARE}\)|\[{_DIVIDEND_PER_SHARE}\]|【{_DIVIDEND_PER_SHARE}】|{_DIVIDEND_PER_SHARE})?"
)
_SHARE_CLASS_ROLES = (("a", "float_share", "free_share"), ("b", None, None), ("h", None, None))
_SHARE_COUNT_SUFFIXES = ("", "数", "数量")
_EASTMONEY_FREE_SHARE = "freeliqcishares"
_EASTMONEY_SHARE_BASIS_FIELDS = {
    _EASTMONEY_FREE_SHARE: "free_share",
    "totalshares": "total_share",
    "listedashares": "float_share",
}
_SHARE_HEADING_SEPARATORS = str.maketrans("", "", ".:/")
_SHARE_COUNT_UNIT = (
    r"(?:(?:[0-9,]+)?(?:百|千|万|十万|百万|千万|亿|thousand|tenthousand|"
    r"million|billion|k|m|b|mm|mn|bn)?(?:股|shares?)|原股数?|股数)"
)
_EASTMONEY_SHARE_UNIT = re.compile(rf"(?:单位|units?)?(?:{_SHARE_COUNT_UNIT}|(?:万|亿)?元)")
_FTSHARE_CAPITAL_FIELDS = {
    "totsharenum": "total_share",
    "asharecircunlimitnum": "float_share",
    # The unqualified A-share circulation count cannot establish unrestricted shares.
    "asharecircnum": None,
    "asharecirclimitnum": None,
    "bsharenum": None,
    "bsharecircnum": None,
    "bshareuncircnum": None,
    "hsharenum": None,
    "ossharenum": None,
    "sharecircnum": None,
}
_FTSHARE_CAPITAL_SHARE_UNIT = re.compile(rf"(?:单位|units?)?{_SHARE_COUNT_UNIT}")
_FTSHARE_CAPITAL_HEADING = re.compile(rf"(?P<field>{'|'.join(_FTSHARE_CAPITAL_FIELDS)})(?P<unit>.*)")
_SHARE_VALUE_FIELDS = {
    "totalshare": "total_share",
    "totalshares": "total_share",
    "valuationcapitalization": "total_share",
    "总股数": "total_share",
    "股份总数": "total_share",
    "floatshare": "float_share",
    "floatshares": "float_share",
    "freesharesa": "float_share",
    "listedashares": "float_share",
    "valuationcirculatingcap": "float_share",
    "freeshare": "free_share",
    "freefloatshares": "free_share",
    _EASTMONEY_FREE_SHARE: "free_share",
    "limitedashares": None,
    "limitedshares": None,
    "restrictedshares": None,
    **{
        name: float_role
        for share_class, float_role, _ in _SHARE_CLASS_ROLES
        for label in ("float", "circulating")
        for noun in ("share", "shares")
        for name in (f"{share_class}{label}{noun}", f"{label}{share_class}{noun}")
    },
    **dict.fromkeys(
        name
        for label in ("float", "circulating")
        for noun in ("share", "shares")
        for name in (f"total{label}{noun}", f"aggregate{label}{noun}", f"{label}{noun}total")
    ),
    **dict.fromkeys(
        name
        for share_class in ("b", "h")
        for noun in ("share", "shares")
        for name in (
            f"{share_class}{noun}", f"listed{share_class}{noun}",
            f"free{noun}{share_class}", f"{share_class}free{noun}",
            f"{share_class}freefloat{noun}", f"freefloat{share_class}{noun}",
        )
    ),
    **dict.fromkeys(
        name
        for stem in ("流通股", "流通股本", "流通股份")
        for suffix in _SHARE_COUNT_SUFFIXES
        for name in (
            f"总{stem}{suffix}", f"{stem}总数", f"{stem}总数量",
            f"{stem}{suffix}合计", f"{stem}合计{suffix}",
            f"{stem}{suffix}总计", f"{stem}总计{suffix}",
        )
    ),
    **dict.fromkeys(
        stem + suffix
        for share_class in ("b", "h")
        for stem in (
            f"{share_class}股", f"{share_class}股本", f"{share_class}股份",
            f"{share_class}股流通",
        )
        for suffix in _SHARE_COUNT_SUFFIXES
    ),
    **{
        name: role
        for share_class, float_role, free_role in _SHARE_CLASS_ROLES
        for qualifier, role in (
            ("流通", float_role), ("无限售条件流通", float_role), ("上市流通", float_role),
            ("自由流通", free_role),
        )
        for noun in ("股", "股本", "股份")
        for suffix in _SHARE_COUNT_SUFFIXES
        for name in (
            f"{qualifier}{share_class}{noun}{suffix}", f"{share_class}股{qualifier}{noun}{suffix}",
            f"{qualifier}{noun}({share_class}股){suffix}", f"{qualifier}{noun}{suffix}({share_class}股)",
        )
    },
    **{
        stem + suffix: role
        for role, names in (
            ("total_share", ("总股本", "总股份")),
            ("float_share", ("流通股", "流通股本", "流通股份", "无限售条件流通股", "无限售条件流通股份")),
            ("free_share", ("自由流通股", "自由流通股本", "自由流通股份")),
            (None, ("限售a股", "限售a股本", "限售股", "限售股本", "限售股份", "有限售条件股份",
                    "有限售条件流通a股", "有限售条件流通股", "有限售条件流通股份",
                    "港股流通股", "港股流通股本", "港股流通股份", "流通港股", "自由流通港股")),
        )
        for stem in names
        for suffix in _SHARE_COUNT_SUFFIXES
    },
}
_MIXED_FLOAT_COUNT = re.compile(
    r"流通股[本份]?(?:数量|数)?\([abh]股?(?:\+[abh]股?){1,2}\)(?:数量|数)?"
)
_SHARE_UNITS = r"(?:股|万股|shares?)"
_SHARE_UNIT_LABEL = rf"(?:(?:单位|units?):?)?{_SHARE_UNITS}"
_SHARE_UNIT_SUFFIX = re.compile(
    rf"(?:\({_SHARE_UNIT_LABEL}\)|\[{_SHARE_UNIT_LABEL}\]|【{_SHARE_UNIT_LABEL}】|/{_SHARE_UNITS}|万股)$"
)
_EXCLUDED_VALUE_CLASS = (
    r"(?:(?:沪深|沪市|深市|沪|深|上交所|深交所)?[bh][\s_-]*股|港股|港交所|香港(?:股票|交易所)?|"
    r"(?:北交所|北京证券交易所)(?:股票|个股)?|[bh][\s_-]*shares?)"
)
_EXCLUDED_VALUE_VENUE = r"(?:hk|hkg|hkex|hkse|sehk|xhkg|bj|bjse|bse|xbei|xbse|beijing)"
_EXCLUDED_VALUE_QUALIFIER = rf"\s*(?:{_EXCLUDED_VALUE_CLASS}|{_EXCLUDED_VALUE_VENUE})\s*"
_EXCLUDED_VALUE_MARKER = re.compile(
    rf"\({_EXCLUDED_VALUE_QUALIFIER}\)|\[{_EXCLUDED_VALUE_QUALIFIER}\]|【{_EXCLUDED_VALUE_QUALIFIER}】|"
    rf"{_EXCLUDED_VALUE_CLASS}|(?:^|[\s_./:-]){_EXCLUDED_VALUE_VENUE}(?=$|[\s_./:%(【\[\-])"
)
# Currency qualifies a metric here only in combination with an explicit excluded class.
_FOREIGN_AMOUNT_UNIT = r"(?:万|百万|千万|亿)?(?:港元|港币|美元|美金|hkd|usd)"
_FOREIGN_AMOUNT_LABEL = rf"(?:(?:单位|units?):?)?{_FOREIGN_AMOUNT_UNIT}"
_FOREIGN_AMOUNT_SUFFIX = re.compile(
    rf"(?:\({_FOREIGN_AMOUNT_LABEL}\)|\[{_FOREIGN_AMOUNT_LABEL}\]|【{_FOREIGN_AMOUNT_LABEL}】|/?{_FOREIGN_AMOUNT_UNIT})$"
)
_FTSHARE_CAPITAL_NON_SHARE_UNIT = re.compile(rf"(?:单位|units?)?(?:{_FINANCIAL_UNITS}|{_FOREIGN_AMOUNT_UNIT})")
# These labels identify a metric family without enough detail to select a target on their own.
_VALUE_FAMILIES = frozenset({
    "市值", "marketcap", "marketcapitalization", "股息率", "股息收益率", "股利收益率", "dividendyield", "dividendrate",
})


def includes_approved_day(start_date: str, end_date: str) -> bool:
    target = date.fromisoformat(TARGET_TRADE_DATE)
    return date.fromisoformat(start_date) <= target and (
        not end_date or target <= date.fromisoformat(end_date)
    )


def _digest(value: object) -> bool:
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_fields(value: object, fields: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == fields


def _reject_constant(constant: str) -> None:
    raise ValueError(f"invalid JSON constant in source evidence: {constant}")


def _decimal_literal(literal: str) -> Decimal:
    # A valid zero may have an exponent outside the Decimal constructor's range.
    if not literal.lower().partition("e")[0].strip("+-0."):
        return Decimal(0)
    return Decimal(literal)


def _json(data: bytes) -> object:
    try:
        return json.loads(
            data, object_pairs_hook=unique_json_keys, parse_constant=_reject_constant, parse_float=_decimal_literal,
        )
    except InvalidOperation as exc:
        raise ValueError("original JSON contains an invalid numeric value") from exc


def _canonical_sha256(value: object) -> str:
    return sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()


def _read_approval(path: Path, pin: str) -> dict:
    if not path.is_absolute() or not _digest(pin):
        raise ValueError("stock backfill source approval requires an absolute path and SHA-256")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("stock backfill source approval is not a regular file")
        data = stream.read(MAX_APPROVAL_BYTES + 1)
    if len(data) > MAX_APPROVAL_BYTES or sha256(data).hexdigest() != pin:
        raise ValueError("stock backfill source approval size or SHA-256 disagrees")
    return _json(data)


_PUBLICATION_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,](?P<fraction>[0-9]+))?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)


class LatePublicationError(ValueError):
    """A well-formed source timestamp exceeds the research cutoff."""


def _validate_source_publication_time(stage: str, published: object) -> datetime | None:
    if published is None:
        return None
    match = _PUBLICATION_TIME.fullmatch(published) if isinstance(published, str) else None
    if not match:
        raise ValueError(f"source publication time needs an ISO timestamp: {stage}")
    try:
        parsed = datetime.fromisoformat(published)
    except ValueError as exc:
        raise ValueError(f"source publication time needs an ISO timestamp: {stage}") from exc
    # fromisoformat truncates fractional seconds beyond six digits.
    remainder = (match["fraction"] or "")[6:]
    if parsed > TARGET_SOURCE_CUTOFF or (parsed == TARGET_SOURCE_CUTOFF and remainder.strip("0")):
        raise LatePublicationError(
            f"source publication time is after the 15:30 Beijing cutoff: {stage}"
        )
    return parsed


def _require_stage(stage: str, review: object, entry: dict, universe_pin: str) -> dict[str, int]:
    expected = {"provider", "raw_sha256", "raw_objects", "original_index_sha256",
                "effective_trade_date", "source_published_at",
                "license_or_entitlement", "normalization", "fields"}
    if not _has_fields(review, expected):
        raise ValueError(f"invalid source approval stage: {stage}")
    if (review["effective_trade_date"] != TARGET_TRADE_DATE or review["provider"] != entry["provider"]
            or review["raw_sha256"] != entry["raw_sha256"] or not _digest(review["original_index_sha256"])
            or not all(_text(review[key]) for key in ("license_or_entitlement", "normalization"))):
        raise ValueError(f"source approval does not match the dated input provenance: {stage}")
    require_non_tushare_source_package(review["provider"])
    published = review["source_published_at"]
    if review["provider"].casefold() == PHIELDS_PROVIDER and (
        review["provider"] != PHIELDS_PROVIDER or stage != "money_flow" or published is None
    ):
        raise ValueError("phields requires its exact money flow provider and an explicit publication time")
    if review["provider"].casefold() == SUPERMIND_PROVIDER and (
        review["provider"] != SUPERMIND_PROVIDER or stage != "market_indicators" or published is None
    ):
        raise ValueError("supermind requires its exact market indicators provider and an explicit publication time")
    _validate_source_publication_time(stage, published)
    fields = review["fields"]
    units = STAGE_UNITS[stage]
    if not _has_fields(fields, set(units)):
        raise ValueError(f"source approval does not cover every required field: {stage}")
    for field, unit in units.items():
        definition = fields[field]
        if (not _has_fields(definition, {"definition", "unit"}) or definition["unit"] != unit
                or not _text(definition["definition"])):
            raise ValueError(f"missing definition or incorrect normalized unit: {stage}.{field}")
    markets = file_stock_markets(entry["rows"], APPROVED_DAY, stage)
    if (stock_universe_digest(markets) != universe_pin
            or set(markets.values()) != set(STOCK_MARKETS)):
        raise ValueError(f"source approval stock universe disagrees with dated input: {stage}")
    objects = review["raw_objects"]
    if not isinstance(objects, list):
        raise ValueError(f"source approval raw objects must be a list: {stage}")
    result = {}
    for item in objects:
        if (not _has_fields(item, {"sha256", "size"})
                or not _digest(item["sha256"]) or type(item["size"]) is not int or item["size"] <= 0
                or item["sha256"] in result):
            raise ValueError(f"invalid or duplicated approved raw object: {stage}")
        result[item["sha256"]] = item["size"]
    if review["raw_sha256"] not in result:
        raise ValueError(f"dated input raw digest is not among the approved originals: {stage}")
    return result


def _open_evidence(directory_fd: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    return os.fdopen(fd, "rb")


def _read_evidence(
    directory_fd: int, name: str, pin: str, limit: int, *, size: int | None = None,
) -> bytes:
    with _open_evidence(directory_fd, name) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or (size is not None and info.st_size != size)):
            raise ValueError(f"stock backfill originals evidence has an invalid size or type: {name}")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size or sha256(data).hexdigest() != pin:
        raise ValueError(f"stock backfill originals evidence size or SHA-256 disagrees: {name}")
    return data


def _require_raw_objects(directory_fd: int, objects: dict[str, int]) -> None:
    for pin, size in objects.items():
        with _open_evidence(directory_fd, f"{pin}.raw") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size != size
                    or file_digest(stream, "sha256").hexdigest() != pin):
                raise ValueError(f"approved stock backfill raw evidence size or SHA-256 disagrees: {pin}")


def _pointer_tokens(location: object) -> tuple[str, ...]:
    if not isinstance(location, str):
        raise ValueError("an original JSON locator must be a JSON Pointer string")
    if not location:
        return ()
    if not location.startswith("/") or re.search(r"~(?![01])", location):
        raise ValueError("invalid original JSON Pointer")
    return tuple(token.replace("~1", "/").replace("~0", "~") for token in location[1:].split("/"))


def _follow_pointer(
    document: object, tokens: tuple[str, ...], *, file_date_code_column: str | None = None,
) -> object:
    for depth, token in enumerate(tokens):
        if isinstance(document, dict) and token in document:
            if file_date_code_column is not None and (
                SECURITY_CODE_TOKEN.fullmatch(token.strip().upper()) is not None
                or any(
                    _is_security_record_column(column, value, file_date_code_column, at_root=depth == 0)
                    for column, value in document.items()
                )
            ):
                raise ValueError("original stock backfill file date points into a security record")
            document = document[token]
        elif isinstance(document, list) and JSON_ARRAY_INDEX.fullmatch(token):
            position = int(token)
            if position >= len(document):
                raise ValueError("original JSON Pointer position is absent")
            document = document[position]
        else:
            raise ValueError("original JSON Pointer member is absent")
    return document


def _read_csv_records(payload: bytes) -> list[dict[str, str]]:
    reader = csv.reader(StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    try:
        headers = next(reader, [])
        if not headers or any(not _text(header) for header in headers) or len(set(headers)) != len(headers):
            raise ValueError("original CSV requires unique nonempty headers")
        rows = []
        for values in reader:
            if len(values) != len(headers):
                raise ValueError("original CSV record width differs from its headers")
            rows.append(dict(zip(headers, values, strict=True)))
    except csv.Error as exc:
        raise ValueError("malformed original CSV") from exc
    return rows


def _date_matches(value: object) -> bool:
    if type(value) is int:
        return str(value) == APPROVED_DAY
    if not isinstance(value, str):
        return False
    return value.strip() in (
        APPROVED_DAY, TARGET_TRADE_DATE, f"{TARGET_TRADE_DATE} 00:00:00", f"{TARGET_TRADE_DATE}T00:00:00",
    )


def _code_matches(value: object, code: str, market: str) -> bool:
    if type(value) is int:
        return f"{value:06d}" == code
    if not isinstance(value, str):
        return False
    token = value.strip().upper()
    return token == code or any(
        token in (venue + code, f"{venue}.{code}", f"{code}.{venue}") for venue in VENUE_NAMES[market]
    )


def _identity_key(column: str) -> str:
    return "".join(column.casefold().split()).replace("_", "").replace("-", "")


def _ftshare_capital_column(key: str) -> tuple[str, bool]:
    heading = _FTSHARE_CAPITAL_HEADING.fullmatch(key.translate(_SHARE_HEADING_SEPARATORS))
    if not heading:
        return "", False
    unit = heading["unit"]
    if not unit:
        return heading["field"], True
    if (unit[0], unit[-1]) in {("(", ")"), ("[", "]"), ("【", "】")}:
        unit = unit[1:-1]
    if _FTSHARE_CAPITAL_SHARE_UNIT.fullmatch(unit):
        return heading["field"], True
    if _FTSHARE_CAPITAL_NON_SHARE_UNIT.fullmatch(unit):
        return heading["field"], False
    return "", False


def _require_financial_value_field(column: str, field: str) -> None:
    heading = unicodedata.normalize("NFKC", column).casefold()
    key = _identity_key(heading)
    share_key = _SHARE_UNIT_SUFFIX.sub("", key)
    ftshare_field, share_units = _ftshare_capital_column(key)
    if (_MIXED_FLOAT_COUNT.fullmatch(share_key) or _SHARE_VALUE_FIELDS.get(share_key, field) != field
            or (ftshare_field and (not share_units or _FTSHARE_CAPITAL_FIELDS[ftshare_field] != field))):
        raise ValueError(f"stock backfill original share field cannot supply {field}: {column}")
    financial_key = _FINANCIAL_UNIT_SUFFIX.sub("", key)
    valuation_key = financial_key.translate(_SHARE_HEADING_SEPARATORS)
    if valuation_key in {"valuationdividendrate", "valuationdividendrate12months"}:
        financial_key = valuation_key
    if any(_DIVIDEND_TERMS.fullmatch(name.replace(".", "")) for name in (financial_key, share_key)):
        raise ValueError(f"dividend distribution terms cannot supply {field}: {column}")
    if _FINANCIAL_VALUE_FIELDS.get(financial_key, field) != field:
        raise ValueError(f"stock backfill original financial field cannot supply {field}: {column}")
    if _FOREIGN_AMOUNT_SUFFIX.sub("", financial_key) in {"notlimitedmarketcapb", "notlimitedmarketcaph"}:
        raise ValueError(f"stock backfill original financial field has an excluded stock class: {column}")
    for marker in _EXCLUDED_VALUE_MARKER.finditer(heading):
        left = _identity_key(heading[:marker.start()]).rstrip("./:")
        right = _identity_key(heading[marker.end():]).lstrip("./:")
        remaining = _FOREIGN_AMOUNT_SUFFIX.sub("", left + right)
        metric = _FINANCIAL_UNIT_SUFFIX.sub("", remaining)
        if (metric in _FINANCIAL_VALUE_FIELDS or metric in _VALUE_FAMILIES
                or _SHARE_UNIT_SUFFIX.sub("", remaining) in _SHARE_VALUE_FIELDS
                or _ftshare_capital_column(remaining)[0]):
            raise ValueError(f"stock backfill original financial field has an excluded stock class: {column}")


def _event_heading(column: str) -> str:
    # Normalize only for classification. The original field locator remains exact.
    return _identity_key(unicodedata.normalize("NFKC", column)).replace(".", "")


def _check_dividend_cell(record: dict, column: str, role: str | None) -> None:
    if role is None:
        return
    key = _FINANCIAL_UNIT_SUFFIX.sub("", _event_heading(column))
    if key in {"amount", "cashamount"}:
        # Generic cash columns also occur in daily feeds. Require the paired
        # ex-date and payment headings observed in dividend histories.
        names = {_EVENT_DATE_SUFFIX.sub("", _event_heading(name)) for name in record}
        if not (names & {"exdate", "exdivdate", "exdividenddate", "exentitlement/exdividenddate"}
                and names & {"paydate", "paymentdate", "payabledate", "payableday"}):
            return
    elif key not in {"dividendamount", "dividendamount(change)", "dividend(per10shares)"}:
        return
    raise ValueError(f"dividend distribution terms cannot supply {role}: {column}")


def _is_dividend_event_date(column: str) -> bool:
    key = _EVENT_DATE_SUFFIX.sub("", _event_heading(column))
    if _LATEST_NOTICE_DATE.fullmatch(key.translate(_SHARE_HEADING_SEPARATORS)):
        return True
    if key in _DIVIDEND_EVENT_DATE_COLUMNS or _DIVIDEND_EVENT_DATE_ZH.fullmatch(key):
        return True
    return any(
        key.startswith(prefix) and key[len(prefix):] in _DIVIDEND_EVENT_DATE_COLUMNS
        for prefix in ("dividend", "cashdividend", "div")
    )


def _is_security_record_column(column: str, value: object, declared: str, *, at_root: bool) -> bool:
    key = _identity_key(column)
    # A zero-valued root response code is API status, even when rows also use `code`.
    if at_root and key == "code" and type(value) in (int, str) and str(value).strip() == "0":
        return False
    if key == declared or key in _NATIVE_CODE_COLUMNS:
        return True
    if key not in CODE_COLUMNS:
        return False
    if type(value) is int:
        return 1 <= value <= 999999
    return isinstance(value, str) and SECURITY_CODE_TOKEN.fullmatch(value.strip().upper()) is not None


def _market_matches(value: object, market: str, column: str) -> bool:
    if not isinstance(value, str):
        return False
    token = value.strip().upper()
    return token in VENUE_NAMES[market] or (
        _identity_key(column) == "trademarket" and token in TRADE_MARKET_CODES[market]
    )


def _populated(value: object) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _source_number(value: object) -> Decimal | None:
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if not isinstance(value, str) or not CSV_JSON_NUMBER.fullmatch(value.strip()):
        return None
    try:
        number = _decimal_literal(value.strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _normalized_number(row: dict, field: str) -> Decimal:
    value = row[field]
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, float) and math.isfinite(value):
        try:
            if isinstance(row, FileMoneyFlowRow) and field in row.literals:
                return row.amount(field)
            if isinstance(value, FileFloat):
                exact = _decimal_literal(value.literal)
                if exact.is_finite() and (value or not exact):
                    return exact
        except (InvalidOperation, RuntimeError) as exc:
            raise ValueError(f"invalid normalized financial number: {field}") from exc
    raise ValueError(f"invalid normalized financial number: {field}")


def _shift_decimal(value: Decimal, shift: int) -> Decimal:
    if not value:
        return Decimal(0)
    sign, digits, exponent = value.as_tuple()
    # Moving the exponent is exact and does not materialize a power of ten.
    try:
        shifted = Decimal((sign, digits, exponent + shift))
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError("shifted original financial number is outside the decimal range") from exc
    if not shifted.is_finite():
        raise ValueError("shifted original financial number is outside the decimal range")
    return shifted


def _unpack_original(payload: bytes) -> bytes:
    if not payload.startswith(b"\x1f\x8b"):
        return payload
    try:
        with GzipFile(fileobj=BytesIO(payload), mode="rb") as compressed:
            data = compressed.read(MAX_FILE_INPUT_BYTES + 1)
    except (EOFError, OSError, ZlibError) as exc:
        raise ValueError("stock backfill gzip original is malformed or incomplete") from exc
    if len(data) > MAX_FILE_INPUT_BYTES:
        raise ValueError("decompressed stock backfill original exceeds the size limit")
    return data


def _record_data_sha256(record: dict) -> str | None:
    values = []
    for value in record.values():
        number = _source_number(value)
        if number is None:
            if value is not None and not isinstance(value, str):
                return None
            values.append(("text", value or ""))
        elif not number:
            values.append(("number", 0, "0", 0))
        else:
            # Strip redundant decimal zeros without using the Decimal context.
            sign, digits, exponent = number.as_tuple()
            digits_text = "".join(map(str, digits))
            significant = digits_text.rstrip("0")
            values.append(("number", sign, significant, exponent + len(digits_text) - len(significant)))
    return sha256(json.dumps(sorted(values), separators=(",", ":")).encode("ascii")).hexdigest()


def _ftshare_declaration(spec: dict) -> bool:
    return spec["format"] == "json" and spec["code_field"] == "trade_code" and spec.get("date_field") == "ts_millis"


def _successful_page(document: object) -> bool:
    return isinstance(document, dict) and type(document.get("code")) is int and document["code"] == 200


def _ftshare_row(record: dict, document: object) -> bool:
    data = document.get("data") if isinstance(document, dict) else None
    paginated = isinstance(data, dict) and {"pageNum", "pageSize", "total", "pages"} <= data.keys()
    successful_page = isinstance(data, dict) and _successful_page(document)
    columns = {_identity_key(column) for column in record}
    if successful_page and (_FTSHARE_TIMES.keys() <= columns or _FTSHARE_BAR_COLUMNS <= columns):
        return True
    # Independently recognise a displaced bar, without treating an ordinary
    # transaction ID or unrelated clock columns as a security identifier.
    symbol = record.get("trade_code")
    native_symbol = isinstance(symbol, str) and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ)", symbol)
    if native_symbol and (paginated or not _FTSHARE_TIMES.keys().isdisjoint(columns)):
        return True
    return _FTSHARE_CODE in columns and not _FTSHARE_TIMES.keys().isdisjoint(columns) and successful_page


def _read_original(directory_fd: int, pin: str, size: int, spec: object) -> tuple[dict, object, tuple[str, ...] | None]:
    row_date_fields = {"format", "code_field", "date_field"}
    file_date_fields = {"format", "code_field", "date_pointer"}
    if not isinstance(spec, dict) or not _text(spec.get("code_field")):
        raise ValueError(f"invalid stock backfill originals object declaration: {pin}")
    market_column = spec.get("market_field")
    if "market_field" in spec and (not _text(market_column) or market_column in (
        spec["code_field"], spec.get("date_field"),
    )):
        raise ValueError(f"invalid stock backfill original market column: {pin}")
    columns = spec.keys() - {"market_field"}
    format_name = spec.get("format")
    if (format_name in ("json", "csv") and columns == row_date_fields
            and _text(spec["date_field"]) and spec["code_field"] != spec["date_field"]):
        if _is_dividend_event_date(spec["date_field"]):
            raise ValueError("a dividend event date cannot supply the original stock backfill trade date")
        date_pointer = None
    elif format_name == "json" and columns == file_date_fields:
        date_pointer = _pointer_tokens(spec["date_pointer"])
        if any(_is_dividend_event_date(token) for token in date_pointer):
            raise ValueError("a dividend event date cannot supply the original stock backfill trade date")
    else:
        raise ValueError(f"invalid stock backfill originals object schema: {pin}")
    payload = _unpack_original(_read_evidence(directory_fd, f"{pin}.raw", pin, MAX_FILE_INPUT_BYTES, size=size))
    document = _json(payload) if format_name == "json" else _read_csv_records(payload)
    data = document.get("data") if isinstance(document, dict) else None
    records = data.get("records") if isinstance(data, dict) else None
    if _ftshare_declaration(spec):
        if not isinstance(records, list) or not _successful_page(document):
            raise ValueError("FtShare original requires a successful JSON data.records array")
    elif isinstance(records, list) and any(
        isinstance(record, dict) and _ftshare_row(record, document)
        for record in records
    ):
        raise ValueError("FtShare original requires the trade_code and ts_millis JSON declaration")
    if date_pointer is not None:
        code_column = _identity_key(spec["code_field"])
        if not date_pointer or not _date_matches(
            _follow_pointer(document, date_pointer, file_date_code_column=code_column)
        ):
            raise ValueError(f"original stock backfill file date differs from the target: {pin}")
    return spec, document, date_pointer


_SINA_BUCKET = re.compile(r"r[0-3](?:in|out|(?:net|x?ratio)(?:3|5|10)?)?")
_CLS_MAIN = {"mainfundin", "mainfundout", "mainfunddiff"}
_CLS_SNAPSHOT_FIELDS = _CLS_MAIN | {
    "superfunddiff", "largefunddiff", "mediumfunddiff", "littlefunddiff",
    "mainfund3", "mainfund5", "mainfund10", "mainfund20", "yearupratio",
    "yearupnum", "latestupdate", "yearavropenchange", "yearavrclosechange",
}
_TENCENT_GROSS = {"mainin", "mainout", "retailin", "retailout"}
_TENCENT_CURRENT = _TENCENT_GROSS | {
    "maininrate", "mainoutrate", "retailinrate", "retailoutrate",
    "superflow", "bigflow", "normalflow", "smallflow", "mcratio", "rank",
}
_TENCENT_MINUTE = {
    "price", "mainnetinflow", "retailnetinflow", "supernetinflow", "bignetinflow",
    "normalnetinflow", "smallnetinflow", "maininflow", "mainoutflow",
}


def _flow_heading(name: str) -> str:
    key = _identity_key(unicodedata.normalize("NFKC", name))
    return _FINANCIAL_UNIT_SUFFIX.sub("", key)


def _check_cls_flow_cell(record: dict, names: set[str], column: str, role: str | None) -> None:
    """CLS fundflow returns a current snapshot even for historical date requests."""
    if not _CLS_MAIN <= names or "mintime" not in names:
        return
    dates = [value for name, value in record.items() if _flow_heading(name) == "date"]
    if not dates or not all(_date_matches(value) for value in dates):
        raise ValueError("CLS snapshot date is missing or differs from the target")
    key = _flow_heading(column)
    if key in {"date", "mintime"}:
        raise ValueError("CLS snapshot date or time cannot supply a financial field")
    if role is not None and key in _CLS_SNAPSHOT_FIELDS:
        raise ValueError(f"CLS current snapshot cannot supply daily {role}: {column}")


def _check_tencent_flow_cell(record: dict, names: set[str], column: str, role: str | None) -> None:
    """Tencent hsfundtab mixes current totals, main-only nets and intraday observations."""
    names = {name.translate(_SHARE_HEADING_SEPARATORS) for name in names}
    current = _TENCENT_GROSS <= names
    history = {"mainnetin", "avgin"} <= names
    minute = {"mainnetinflow", "retailnetinflow"} <= names and ("time" in names or "price" in names)
    if not (current or minute or "mainnetin" in names or "fivedaymainnetin" in names):
        return
    if history and "date" not in names:
        raise ValueError("Tencent flow history is missing its date")
    if minute and "time" not in names:
        raise ValueError("Tencent minute flow is missing its time")
    for name, value in record.items():
        heading = _flow_heading(name).translate(_SHARE_HEADING_SEPARATORS)
        if heading == "date" and not _date_matches(value):
            raise ValueError("Tencent flow date differs from the target")
        if minute and heading == "time":
            stamp = str(value)
            if stamp[:8] != APPROVED_DAY or not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", stamp[8:]):
                raise ValueError("Tencent minute flow requires a valid target date and time")
    key = _flow_heading(column).translate(_SHARE_HEADING_SEPARATORS)
    if key in {"date", "time"}:
        raise ValueError("Tencent flow date or time cannot supply a financial field")
    if role is not None and (
        key in {"mainnetin", "fivedaymainnetin"}
        or (current and key in _TENCENT_CURRENT)
        or (history and key in {"avgin", "price"})
        or (minute and key in _TENCENT_MINUTE)
    ):
        raise ValueError(f"Tencent flow field cannot supply daily {role}: {column}")


def _check_flow_cell(record: dict, column: str, role: str | None, shift: int) -> None:
    """Check observed flow layouts without treating unrelated dates as sessions."""
    names = {_flow_heading(name) for name in record}
    _check_cls_flow_cell(record, names, column, role)
    _check_tencent_flow_cell(record, names, column, role)
    current = {"r0in", "r0out", "netamount"} <= names
    minute = {"ticktime", "netamount"} <= names
    dated = "opendate" in names and any(_SINA_BUCKET.fullmatch(n) and len(n) > 2 for n in names)
    if not (current or minute or dated):
        return
    for name, value in record.items():
        if _flow_heading(name) == "opendate" and not _date_matches(value):
            raise ValueError("Sina flow record date differs from the target")
    key = _flow_heading(column)
    if key == "opendate":
        raise ValueError("Sina flow date cannot supply a financial field")
    if role is None:
        return
    # Bucket totals can include trades outside both directional amounts.
    # Neither current snapshots nor intraday running sums establish daily values.
    if key == "netamount" and dated and not (current or minute) and role == "net_inflow":
        unit = _identity_key(unicodedata.normalize("NFKC", column))[len(key):].strip("()[]【】/")
        if shift or unit not in {"", "元", "人民币元", "yuan", "cny", "rmb"}:
            raise ValueError("Sina daily netamount requires unscaled yuan")
        return
    if _SINA_BUCKET.fullmatch(key) or key in {
        "netamount", "inamount", "outamount", "ratioamount", "turnover", "trade", "volume",
        "changeratio", "currcapital", "cntr0xratio", "catera", "catena", "ticktime",
    }:
        raise ValueError(f"Sina flow field cannot supply {role}: {column}")


_VALUATION_ROLES = {
    "totalshares": "total_share",
    "freesharesa": "float_share",
    "totalmarketcap": "total_mv",
    "notlimitedmarketcapa": "float_mv",
}


_CAPITAL_AGGREGATES = frozenset({"freeshares", "unlimitedshares"})
# RPT_SHAREBONUS_DET mixes distribution terms and report-period metrics.
# AKShare stock_fhps_detail_em prefixes its ratios with the type of distribution.
# DIVIDENT_RATIO is the provider's spelling.
_DISTRIBUTION_TERMS = {
    "pretaxbonusrmb", "exdividenddays", "送转股份送转总比例", "送转股份送股比例", "送转股份转股比例",
    "现金分红现金分红比例", "现金分红股息率",
}
_DISTRIBUTION_METRICS = {
    "bonusitratio", "bonusratio", "itratio", "dividentratio",
    "d10closeadjchrate", "bd10closeadjchrate", "d30closeadjchrate",
    "basiceps", "bvps", "percapitalreserve", "perunassignprofit", "pnpyoyratio", "totalshares",
    "每股收益", "每股净资产", "每股公积金", "每股未分配利润", "净利润同比增长", "总股本",
}
_DISTRIBUTION_DATES = {
    "equityrecorddate", "exdividenddate", "plannoticedate", "noticedate",
    "股权登记日", "除权除息日", "预案公告日", "最新公告日",
    "股权登记日期", "除权除息日期", "预案公告日期", "最新公告日期",
}
# Heading normalization removes the slash in 元/股, 元/10股 and 股/10股.
_DISTRIBUTION_UNIT = re.compile(
    r"(?:单位|units?)?(?:(?:人民币)?元|股|cny|rmb|yuan|shares?)(?:per|每)?(?:10)?(?:股|shares?)"
)
_DISTRIBUTION_FIELDS = _DISTRIBUTION_TERMS | _DISTRIBUTION_METRICS
_EASTMONEY_HEADINGS = (
    *_VALUATION_ROLES, "listedashares", *_CAPITAL_AGGREGATES, *_DISTRIBUTION_FIELDS,
)


def _eastmoney_heading(column: str) -> str:
    key = _identity_key(unicodedata.normalize("NFKC", column)).translate(_SHARE_HEADING_SEPARATORS)
    for name in _EASTMONEY_HEADINGS:
        if key.startswith(name):
            unit = key[len(name):]
            if unit and (unit[0], unit[-1]) in {("(", ")"), ("[", "]"), ("【", "】")}:
                unit = unit[1:-1]
            if (_EASTMONEY_SHARE_UNIT.fullmatch(unit) or re.fullmatch(_FINANCIAL_UNIT_LABEL, unit)
                    or (name in _DISTRIBUTION_FIELDS and _DISTRIBUTION_UNIT.fullmatch(unit))):
                return name
    return key


def _check_eastmoney_cell(record: dict, column: str, role: str | None, shift: int) -> None:
    if role is None:
        return
    names = {_eastmoney_heading(name) for name in record}
    key = _eastmoney_heading(column)
    distribution = (
        not names.isdisjoint(_DISTRIBUTION_TERMS)
        or not names.isdisjoint({"implplanprofile", "现金分红现金分红比例描述"})
        or (not names.isdisjoint({"assignprogress", "方案进度"}) and any(
            _EVENT_DATE_SUFFIX.sub("", _event_heading(name)).translate(_SHARE_HEADING_SEPARATORS)
            in _DISTRIBUTION_DATES
            for name in record
        ))
    )
    if key in _DISTRIBUTION_TERMS or (distribution and key in _DISTRIBUTION_METRICS):
        raise ValueError(f"Eastmoney dividend event cannot supply {role}: {column}")
    # PageAjax capital history reports listed A shares separately from aggregate counts.
    if "listedashares" in names and key in _CAPITAL_AGGREGATES:
        raise ValueError(f"Eastmoney capital aggregate cannot supply {role}: {column}")
    # RPT_VALUEANALYSIS_DET publishes individual shares and CNY.
    if not {"freesharesa", "notlimitedmarketcapa"} <= names:
        return
    if _VALUATION_ROLES.get(key) != role:
        raise ValueError(f"Eastmoney valuation column cannot supply {role}: {column}")
    raw = _identity_key(unicodedata.normalize("NFKC", column)).translate(_SHARE_HEADING_SEPARATORS)
    if raw != key or shift != -4:
        raise ValueError(f"Eastmoney valuation requires raw shares or CNY with decimal shift -4: {column}")
    amount = _source_number(record.get(column))
    if (amount is None or amount <= 0
            or (role in {"total_share", "float_share"} and amount != amount.to_integral_value())):
        raise ValueError(f"Eastmoney valuation requires positive amounts and whole share counts: {column}")


def _source_cell(
    reference: object, originals: dict, code: str, market: str, *,
    excluded_records: frozenset[str | None] = frozenset(),
    value_role: str | None = None,
    value_shift: int = 0,
) -> tuple[tuple, Decimal]:
    if (not _has_fields(reference, {"raw_sha256", "record", "field"})
            or not _digest(reference["raw_sha256"]) or not _text(reference["field"])):
        raise ValueError("invalid stock backfill original field reference")
    pin, location, field = reference["raw_sha256"], reference["record"], reference["field"]
    if pin not in originals:
        raise ValueError("stock backfill field refers to an unindexed original")
    spec, document, date_pointer = originals[pin]
    if spec["format"] == "json":
        position = _pointer_tokens(location)
        record = _follow_pointer(document, position)
    else:
        if type(location) is not int or not 0 <= location < len(document):
            raise ValueError("original CSV record number is absent")
        position = location
        record = document[position]
    if not isinstance(record, dict):
        raise ValueError("stock backfill original record has a different security code")
    _check_dividend_cell(record, field, value_role)
    _check_flow_cell(record, field, value_role, value_shift)
    _check_eastmoney_cell(record, field, value_role, value_shift)
    columns = {column: _identity_key(column) for column in record}
    ftshare = _ftshare_declaration(spec)
    if not ftshare and spec["format"] == "json" and _ftshare_row(record, document):
        raise ValueError("FtShare snapshot row requires its native declaration and locator")
    if ftshare:
        if len(position) != 3 or position[:2] != _FTSHARE_RECORDS or not JSON_ARRAY_INDEX.fullmatch(position[2]):
            raise ValueError("FtShare original requires a /data/records/row locator")
        suffix = {"SHSE": "SH", "SZSE": "SZ"}.get(market)
        if suffix is None or record.get("trade_code") != f"{code}.{suffix}":
            raise ValueError("FtShare original trade_code differs from the stock and market")
        if (type(record.get("ts_millis")) is not int or record["ts_millis"] != _FTSHARE_TIMES["tsmillis"]
                or type(record.get("ts_millis_open")) is not int
                or record["ts_millis_open"] != _FTSHARE_TIMES["tsmillisopen"]):
            raise ValueError("FtShare original does not carry the target session's integer open and close milliseconds")
        volume = record.get("volume")
        close = _source_number(record.get("close"))
        turnover_rate = _source_number(record.get("turnover_rate"))
        if type(volume) is not int or volume <= 0 or close is None or close <= 0 or turnover_rate is None or turnover_rate < 0:
            raise ValueError("FtShare original requires positive whole-share volume, positive close and nonnegative turnover_rate")
    elif not _code_matches(record.get(spec["code_field"]), code, market):
        raise ValueError("stock backfill original record has a different security code")
    if excluded_records and _record_data_sha256(record) in excluded_records:
        raise ValueError(f"supermind supplemental record duplicates a fixed original: {pin}")
    market_column = spec.get("market_field")
    if market_column is not None and not _market_matches(record.get(market_column), market, market_column):
        raise ValueError("stock backfill original record market differs from the stock")
    if date_pointer is None and not ftshare and not _date_matches(record.get(spec["date_field"])):
        raise ValueError("stock backfill original record date differs from the target")
    file_date_column = _identity_key(date_pointer[-1]) if date_pointer is not None else None
    # RQData's bare date identifies a capital observation. Other originals can use
    # the same heading for an independent date.
    rqdata_row = _RQDATA_SECURITY_COLUMN in columns.values()
    identity_columns = {spec["code_field"], spec.get("date_field"), market_column}
    for column, value in record.items():
        key = columns[column]
        if key == file_date_column and not _date_matches(value):
            raise ValueError("stock backfill original record date differs from the target")
        if ftshare and key in _FTSHARE_TIMES:
            if type(value) is not int or value != _FTSHARE_TIMES[key]:
                raise ValueError("FtShare original contains a conflicting session timestamp")
        elif key in CODE_COLUMNS or (ftshare and key == _FTSHARE_CODE):
            if _populated(value) and not _code_matches(value, code, market):
                raise ValueError("stock backfill original record has a different security code")
        elif key in MARKET_COLUMNS:
            if _populated(value) and not _market_matches(value, market, column):
                raise ValueError("stock backfill original record market differs from the stock")
        elif key in DATE_COLUMNS or ((rqdata_row or ftshare) and key == "date"):
            if _populated(value) and not _date_matches(value):
                raise ValueError("stock backfill original record date differs from the target")
        elif key != file_date_column:
            continue
        identity_columns.add(column)
    if field in identity_columns or _is_dividend_event_date(field):
        raise ValueError("stock backfill original identity cannot supply a financial field")
    number = _source_number(record.get(field))
    if number is None:
        raise ValueError("stock backfill original reference has no numeric financial field")
    return (pin, position, field), number


def _eastmoney_share_column(column: str) -> tuple[str | None, bool]:
    # Only fold additional separators for these three headings. Keep the original cell reference intact.
    key = _identity_key(unicodedata.normalize("NFKC", column)).translate(_SHARE_HEADING_SEPARATORS)
    for name, field in _EASTMONEY_SHARE_BASIS_FIELDS.items():
        if not key.startswith(name):
            continue
        unit = key[len(name):]
        if not unit:
            return field, True
        if (unit[0], unit[-1]) in {("(", ")"), ("[", "]"), ("【", "】")}:
            unit = unit[1:-1]
        if _EASTMONEY_SHARE_UNIT.fullmatch(unit):
            return field, re.fullmatch(r"(?:单位|units?)?(?:股|股数|原股数?|shares?)", unit) is not None
    return None, False


def _require_eastmoney_share_basis(anchor: tuple, shift: int, originals: dict, row: dict) -> None:
    if shift != -4:
        raise ValueError("FREELIQCI_SHARES requires a decimal shift of -4 from shares to ten thousand shares")
    pin, position, _ = anchor
    spec, document, _ = originals[pin]
    record = _follow_pointer(document, position) if spec["format"] == "json" else document[position]
    for column, raw in record.items():
        field, raw_shares = _eastmoney_share_column(column)
        if field is None:
            continue
        if field not in row:
            raise ValueError(f"FREELIQCI_SHARES original share basis requires normalized {field}: {column}")
        number = _source_number(raw)
        if number is None or number < 0 or number != number.to_integral_value() or not raw_shares:
            raise ValueError(f"FREELIQCI_SHARES original share basis requires a nonnegative whole share count: {column}")
        if _shift_decimal(number, -4) != _normalized_number(row, field):
            raise ValueError(f"FREELIQCI_SHARES original share basis differs from normalized {field}: {column}")


def _phields_yuan(row: dict, field: str) -> str:
    # Use the original JSON literal. Neither float rounding nor a Decimal context
    # rounding a sub-cent discrepancy away can establish an exact match.
    amount = _normalized_number(row, field)
    if not amount:
        return "0.00"
    if not -2 <= amount.adjusted() < 18:
        raise ValueError(f"phields amount outside the supported range: {field}")
    scaled = _shift_decimal(amount, 2)
    cents = int(scaled)
    if cents != scaled:
        raise ValueError(f"phields requires exact cents: {field}")
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def _verify_phields(
    directory_fd: int, stage: str, entry: dict, input_sha256: str, index: dict, approved: dict[str, int],
) -> set[str]:
    """Bind the fixed source index to raw shards and replay every amount."""
    if (stage != "money_flow" or entry["provider"] != PHIELDS_PROVIDER
            or not isinstance(index, dict) or index.get("format") != PHIELDS_INDEX):
        raise ValueError("phields requires its dedicated money flow index")

    import backfill_phields as source

    # The calendar is the primary object. The index pins the other six
    # originals as well. No generic CSV or caller-provided receipt is evidence.
    expected = {
        "format": PHIELDS_INDEX, "stage": stage, "provider": PHIELDS_PROVIDER,
        "effective_trade_date": TARGET_TRADE_DATE, "input_sha256": input_sha256,
        "revision": source.REVISION, "algorithm": source.ALGORITHM,
        "calculation_sha256": source.CALCULATION_SHA256, "objects": source.OBJECTS,
    }
    if ({k: x for k, x in index.items() if k != "rows"} != expected
            or entry["raw_sha256"] != source.OBJECTS["ticker_calendar.parquet"]
            or approved != source.SIZES):
        raise ValueError("phields evidence differs from the fixed original set or calculation")

    rows = entry["rows"]
    bindings = index.get("rows")
    if (len(rows) != 5216 or not _has_fields(bindings, {r["code"] for r in rows})
            or len(bindings) != len(rows)
            or stock_universe_digest({r["code"]: r["market"] for r in rows}) != TARGET_STOCK_UNIVERSE_SHA256):
        raise ValueError("phields stock coverage mismatch")

    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(("symbol", "trade_date", *MONEY_FLOW_FIELDS))
    for row in rows:
        code = row["code"]
        if (not _has_fields(row, {"code", "market", "trade_date", *MONEY_FLOW_FIELDS})
                or row["trade_date"] != APPROVED_DAY or bindings[code] != _canonical_sha256(row)):
            raise ValueError(f"phields normalized row mismatch: {code}")
        symbol = code + (".SH" if row["market"] == "SHSE" else ".SZ")
        writer.writerow((symbol, TARGET_TRADE_DATE, *(_phields_yuan(row, f) for f in MONEY_FLOW_FIELDS)))
    source.replay(directory_fd, approved, stream.getvalue().encode("ascii"))
    return set(approved)


def _replay_supermind(directory_fd: int) -> tuple[list[dict[str, str]], frozenset[str | None]]:
    try:
        from quotemux_packages.supermind_archive import review
    except ImportError as exc:
        raise ValueError("supermind archive review package is required") from exc

    raw = {
        kind: _read_evidence(directory_fd, f"{pin}.raw", pin, SUPERMIND_SIZES[pin], size=SUPERMIND_SIZES[pin])
        for kind, pin in SUPERMIND_INPUTS.items()
    }
    result = review(raw["quote"], raw["valuation"])
    expected = {
        "source": "supermind", "algorithm": SUPERMIND_ALGORITHM, "trade_date": TARGET_TRADE_DATE,
        "inputs": SUPERMIND_INPUTS, "scope_sha256": TARGET_STOCK_UNIVERSE_SHA256,
        "sha256": SUPERMIND_CALCULATION_SHA256,
    }
    if (not isinstance(result, dict) or result.get("admitted") is not False
            or any(result.get(key) != value for key, value in expected.items())):
        raise ValueError("supermind review identity, algorithm or calculation receipt differs")
    payload = result.get("csv")
    if type(payload) is not bytes or sha256(payload).hexdigest() != SUPERMIND_CALCULATION_SHA256:
        raise ValueError("supermind replay output bytes differ from the fixed calculation")
    # Exclude exact records from every date in both pinned archives even when copied into a different file or format.
    excluded_records = frozenset(
        _record_data_sha256(row)
        for kind in SUPERMIND_INPUTS
        for row in _read_csv_records(_unpack_original(raw[kind]))
    )
    return _read_csv_records(payload), excluded_records


def _verify_supermind(
    directory_fd: int, stage: str, entry: dict, input_sha256: str, index: object, approved: dict[str, int],
) -> set[str]:
    if (stage != "market_indicators" or entry["provider"] != SUPERMIND_PROVIDER
            or not isinstance(index, dict) or index.get("format") != SUPERMIND_INDEX):
        raise ValueError("supermind requires its dedicated market indicators index")
    expected = {
        "format": SUPERMIND_INDEX, "stage": stage, "provider": SUPERMIND_PROVIDER,
        "effective_trade_date": TARGET_TRADE_DATE, "input_sha256": input_sha256,
        "algorithm": SUPERMIND_ALGORITHM, "calculation_sha256": SUPERMIND_CALCULATION_SHA256,
        "inputs": SUPERMIND_INPUTS,
    }
    if ({key: value for key, value in index.items() if key not in {"objects", "rows"}} != expected
            or entry["raw_sha256"] != SUPERMIND_INPUTS["quote"]):
        raise ValueError("supermind index differs from the fixed originals or calculation")
    schemas = index.get("objects")
    if (not isinstance(schemas, dict) or not schemas or not all(_digest(pin) for pin in schemas)
            or schemas.keys() & SUPERMIND_SIZES.keys()
            or approved.keys() != schemas.keys() | SUPERMIND_SIZES.keys()
            or any(approved[pin] != size for pin, size in SUPERMIND_SIZES.items())):
        raise ValueError("supermind requires the exact fixed originals and declared supplemental objects")

    fields = set(STAGE_UNITS[stage])
    row_fields = fields | {"code", "market", "trade_date"}
    rows = {}
    for row in entry["rows"]:
        if (not _has_fields(row, row_fields) or not isinstance(row["code"], str)
                or row["market"] not in ("SHSE", "SZSE") or row["trade_date"] != APPROVED_DAY
                or row["code"] in rows):
            raise ValueError("supermind input has an invalid or duplicate normalized stock row")
        rows[row["code"]] = row
    bindings = index.get("rows")
    if (len(rows) != 5216 or not _has_fields(bindings, set(rows))
            or stock_universe_digest({code: row["market"] for code, row in rows.items()})
            != TARGET_STOCK_UNIVERSE_SHA256):
        raise ValueError("supermind stock coverage mismatch")

    replay, excluded_records = _replay_supermind(directory_fd)
    originals = {
        raw_pin: _read_original(directory_fd, raw_pin, approved[raw_pin], spec)
        for raw_pin, spec in schemas.items()
    }
    direct_fields = fields - SUPERMIND_REPLAY_FIELDS
    replay_fields = {"symbol", "trade_date", *SUPERMIND_REPLAY_FIELDS}
    value_pins: set[str] = set()
    seen: set[str] = set()
    for original in replay:
        if not _has_fields(original, replay_fields) or original["trade_date"] != TARGET_TRADE_DATE:
            raise ValueError("supermind replay has unexpected fields or trade date")
        code, _, suffix = original["symbol"].partition(".")
        row = rows.get(code)
        market = {"SH": "SHSE", "SZ": "SZSE"}.get(suffix)
        if row is None or code in seen or row["market"] != market:
            raise ValueError(f"supermind replay stock key differs from the normalized input: {original['symbol']}")
        seen.add(code)
        try:
            for field in SUPERMIND_REPLAY_FIELDS:
                if _source_number(original[field]) != _normalized_number(row, field):
                    raise ValueError(f"normalized financial number differs from the exact supermind replay: {field}")
            _verify_index_row(
                bindings[code], row, direct_fields, originals, exact_value_fields=True, value_pins=value_pins,
                excluded_records=excluded_records,
            )
        except ValueError as exc:
            raise ValueError(f"stock backfill originals index {stage}.{code}: {exc}") from exc
    if seen != rows.keys():
        raise ValueError("supermind replay is incomplete")
    if value_pins != schemas.keys():
        raise ValueError("each supermind supplemental object requires a direct value binding")
    return value_pins | SUPERMIND_SIZES.keys()


def _verify_index(
    directory_fd: int, stage: str, entry: dict, input_sha256: str, pin: str, approved_objects: dict[str, int],
) -> set[str]:
    index = _json(_read_evidence(directory_fd, f"{pin}.index.json", pin, MAX_ORIGINAL_INDEX_BYTES))
    if entry["provider"].casefold() == PHIELDS_PROVIDER:
        return _verify_phields(directory_fd, stage, entry, input_sha256, index, approved_objects)
    if entry["provider"].casefold() == SUPERMIND_PROVIDER:
        return _verify_supermind(directory_fd, stage, entry, input_sha256, index, approved_objects)
    if isinstance(index, dict) and index.get("format") == "markethub-stock-backfill-originals-index-v1":
        raise ValueError(f"formal stock backfill requires a v2 originals index with numeric value bindings: {stage}")
    if (not _has_fields(index, {"format", "stage", "provider", "effective_trade_date", "input_sha256",
                                "objects", "rows"})
            or index["format"] != ORIGINAL_INDEX_FORMAT or index["stage"] != stage
            or index["provider"] != entry["provider"] or index["effective_trade_date"] != TARGET_TRADE_DATE
            or index["input_sha256"] != input_sha256):
        raise ValueError(f"stock backfill originals index differs from the approved stage: {stage}")
    schemas = index["objects"]
    if not isinstance(schemas, dict) or not schemas or not schemas.keys() <= approved_objects.keys():
        raise ValueError(f"stock backfill originals index contains undeclared or missing objects: {stage}")
    rows = {row["code"]: row for row in entry["rows"]}
    if not _has_fields(index["rows"], set(rows)):
        raise ValueError(f"stock backfill originals index has incomplete or unexpected stock keys: {stage}")
    originals = {
        raw_pin: _read_original(directory_fd, raw_pin, approved_objects[raw_pin], spec)
        for raw_pin, spec in schemas.items()
    }
    used_pins: set[str] = set()
    for code, row in rows.items():
        try:
            used_pins.update(_verify_index_row(index["rows"][code], row, set(STAGE_UNITS[stage]), originals))
        except ValueError as exc:
            raise ValueError(f"stock backfill originals index {stage}.{code}: {exc}") from exc
    if used_pins != schemas.keys():
        raise ValueError(f"stock backfill originals index includes unused objects: {stage}")
    return used_pins


def _verify_index_row(
    binding: object, row: dict, fields: set[str], originals: dict, *, exact_value_fields: bool = False,
    value_pins: set[str] | None = None, excluded_records: frozenset[str | None] = frozenset(),
) -> set[str]:
    if (not _has_fields(binding, {"normalized_row_sha256", "fields"})
            or binding["normalized_row_sha256"] != _canonical_sha256(row)):
        raise ValueError("normalized row SHA-256 disagrees")
    if not fields <= row.keys() or not _has_fields(binding["fields"], fields):
        raise ValueError("originals index has incomplete or unexpected field coverage")
    used_pins: set[str] = set()
    assigned_value_cells = set()
    assigned_cell_groups = set()
    for field, financial in binding["fields"].items():
        if not _has_fields(financial, {"value", "decimal_shift", "support"}):
            raise ValueError(f"original financial field requires a value, decimal shift and support list: {field}")
        value, shift, support = financial["value"], financial["decimal_shift"], financial["support"]
        if type(shift) is not int or not -12 <= shift <= 12 or not isinstance(support, list):
            raise ValueError(f"invalid original financial field decimal shift or support: {field}")
        if exact_value_fields and (not isinstance(value, dict) or value.get("field") != field):
            raise ValueError(f"supermind supplemental value must use its exact original field: {field}")
        code, market = row["code"], row["market"]
        anchor, original = _source_cell(
            value, originals, code, market, excluded_records=excluded_records, value_role=field, value_shift=shift,
        )
        _require_financial_value_field(anchor[2], field)
        if _eastmoney_share_column(anchor[2])[0] == "free_share":
            if field != "free_share":
                raise ValueError(f"FREELIQCI_SHARES cannot supply {field}")
            _require_eastmoney_share_basis(anchor, shift, originals, row)
        cells = frozenset([anchor, *(
            _source_cell(ref, originals, code, market, excluded_records=excluded_records)[0] for ref in support
        )])
        if _ftshare_declaration(originals[anchor[0]][0]) and (
            field != "turnover_rate" or anchor[2] != "turnover_rate" or shift != 2
            or cells != {(anchor[0], anchor[1], column) for column in ("turnover_rate", "volume", "close")}
        ):
            raise ValueError("FtShare original only supplies turnover_rate at shift 2 with same-row volume and close")
        if len(cells) != len(support) + 1:
            raise ValueError(f"duplicate original financial field reference: {field}")
        if cells in assigned_cell_groups:
            raise ValueError(f"original cell group reused for distinct financial fields: {field}")
        if anchor in assigned_value_cells:
            raise ValueError(f"original value cell reused for distinct financial fields: {field}")
        if _shift_decimal(original, shift) != _normalized_number(row, field):
            raise ValueError(f"normalized financial number differs from its shifted original value: {field}")
        assigned_value_cells.add(anchor)
        assigned_cell_groups.add(cells)
        used_pins.update(pin for pin, _, _ in cells)
    if value_pins is not None:
        value_pins.update(pin for pin, _, _ in assigned_value_cells)
    return used_pins


def review_source_approval(
    approval_path: Path, approval_sha256: str, raw_directory: Path, input_sha256: str, days: dict,
    *, for_write: bool = False,
) -> str:
    """Review pinned sources. Historical read-only checks do not authorize a write."""
    review = _read_approval(approval_path, approval_sha256)
    if for_write and (not isinstance(review, dict) or review.get("format") != APPROVAL_FORMAT):
        raise ValueError("dated financial writes require an automated v3 source approval")
    if isinstance(review, dict) and review.get("format") == "markethub-stock-backfill-source-approval-v1":
        raise ValueError("formal stock backfill requires a v2 or v3 approval with original field indexes")
    automated = isinstance(review, dict) and review.get("format") == APPROVAL_FORMAT
    fields = {"format", "target_trade_date", "market_scope", "stock_universe_sha256", "input_sha256", "stages"}
    if automated:
        fields.add("review_mode")
    else:
        fields.update({"independent_source_review", "reviewed_by"})
    if (not _has_fields(review, fields)
            or review["format"] != (APPROVAL_FORMAT if automated else LEGACY_APPROVAL_FORMAT)
            or (automated and review["review_mode"] != "automated")
            or review["target_trade_date"] != TARGET_TRADE_DATE or review["market_scope"] != MARKET_SCOPE
            or not _digest(input_sha256) or review["input_sha256"] != input_sha256
            or (not automated and (review["independent_source_review"] is not True
                                   or not _text(review["reviewed_by"])))
            or review["stock_universe_sha256"] != TARGET_STOCK_UNIVERSE_SHA256 or set(days) != {APPROVED_DAY}
            or not _has_fields(review["stages"], set(STAGE_UNITS))):
        raise ValueError("automated source review does not match the formal dated stock backfill")
    universe_pin = review["stock_universe_sha256"]
    if not _has_fields(days[APPROVED_DAY], set(STAGE_UNITS)):
        raise ValueError("stock backfill input requires both formal finance stages")
    stage_objects = {}
    objects: dict[str, int] = {}
    for stage, entry in days[APPROVED_DAY].items():
        stage_objects[stage] = _require_stage(stage, review["stages"][stage], entry, universe_pin)
        if for_write and review["stages"][stage]["source_published_at"] is None:
            raise ValueError(f"dated financial writes require an explicit source publication time: {stage}")
        if for_write:
            # Phields published the pinned shards at 11:10 UTC on Nov 19
            # and the pinned calendar on Dec 11. A declared time cannot
            # make these originals available by 07:30 UTC on Nov 19.
            from backfill_phields import SIZES as phields_objects

            if phields_objects.keys() & stage_objects[stage].keys():
                raise LatePublicationError(
                    f"the pinned Phields archive was published after the 15:30 Beijing cutoff: {stage}"
                )
        for pin, size in stage_objects[stage].items():
            if objects.setdefault(pin, size) != size:
                raise ValueError(f"inconsistent approved raw evidence size: {pin}")
    if not raw_directory.is_absolute():
        raise ValueError("stock backfill raw evidence directory must be absolute")
    fd = os.open(raw_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        used_pins: set[str] = set()
        for stage, entry in days[APPROVED_DAY].items():
            pin = review["stages"][stage]["original_index_sha256"]
            used_pins.update(_verify_index(fd, stage, entry, input_sha256, pin, stage_objects[stage]))
        _require_raw_objects(fd, {pin: size for pin, size in objects.items() if pin not in used_pins})
    finally:
        os.close(fd)
    return universe_pin


def require_approved_stock_quote(cursor) -> dict[str, str]:
    quote = cursor.execute(
        """
        select approval_sha256, fact_rehearsal_sha256, daily_values_sha256 as quote_values_sha256,
               catalog_release_review_sha256, catalog_recovery_identity_sha256
        from audit.stock_daily_formal_publication_review(%s::date)
        """,
        (TARGET_TRADE_DATE,),
    ).fetchone()
    if not quote or not all(_digest(value) for value in quote.values()):
        raise ValueError("formal stock finance backfill needs an approved dated quote publication review")
    return quote


def require_approved_stock_scope(cursor, stock_universe_sha256: str) -> None:
    require_approved_stock_quote(cursor)
    markets = active_stock_universe(APPROVED_DAY, cursor=cursor)
    if stock_universe_digest(markets) != stock_universe_sha256:
        raise ValueError("approved stock universe differs from committed dated quote coverage")
