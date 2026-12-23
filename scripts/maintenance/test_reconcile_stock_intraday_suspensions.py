from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path


SCRIPT = Path(__file__).with_name("reconcile_stock_intraday_suspensions.py")
SPEC = importlib.util.spec_from_file_location("reconcile_stock_intraday_suspensions", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class _Cursor:
    def __init__(self, results: list[list[tuple[object, ...]]], fetchone_results: list[tuple[object, ...]] | None = None) -> None:
        self.results = iter(results)
        self.fetchone_results = iter(fetchone_results or [(True,)])
        self.executed: list[tuple[str, object]] = []
        self.rowcount = 0

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: object = None) -> None:
        self.executed.append((query, params))

    def fetchall(self) -> list[tuple[object, ...]]:
        return next(self.results)

    def fetchone(self) -> tuple[object, ...]:
        return next(self.fetchone_results)


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor

    def transaction(self) -> "_Connection":
        return self

    def __enter__(self) -> "_Connection":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_candidates_adds_snapshot_shortfall_codes_without_daily_rows(monkeypatch) -> None:
    monkeypatch.setattr(MODULE, "_snapshot_shortfall_codes", lambda _day: ("000016",))
    cursor = _Cursor(
        [
            [("SHSE", "600000", "2026-10-23", 0, "revision")],
            [("SZSE", "000016", "2026-10-23", 0)],
        ]
    )

    result = MODULE.candidates(
        _Connection(cursor),
        "2026-10-23",
        include_snapshot_shortfall=True,
    )

    assert result == [
        ("SHSE", "600000", "2026-10-23", 0, "daily_row", "revision"),
        ("SZSE", "000016", "2026-10-23", 0, "snapshot_shortfall_no_daily"),
    ]
    assert "not exists" in cursor.executed[1][0]


def _eastmoney_record(market: str, code: str, day: str) -> dict[str, object]:
    suffix = "SH" if market == "SHSE" else "SZ"
    resume_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return {
        "代码": code,
        "SECUCODE": f"{code}.{suffix}",
        "所属市场": "上交所" if market == "SHSE" else "深交所",
        "停牌时间": f"{day} 09:30:00",
        "停牌截止时间": f"{day} 15:00:00",
        "停牌期限": "停牌一天",
        "预计复牌时间": f"{resume_day} 00:00:00",
    }


def test_no_row_qualified_candidate_writes_history_only() -> None:
    cursor = _Cursor([])
    cursor.rowcount = 1
    connection = _Connection(cursor)

    inserted, updated, ineligible = MODULE.apply_qualified(
        connection,
        [
            {
                "market": "SZSE",
                "code": "000016",
                "trade_date": "2026-10-23",
                "candidate_kind": "snapshot_shortfall_no_daily",
                "source": MODULE.EASTMONEY_SOURCE,
                "source_marker": MODULE.EASTMONEY_SOURCE_MARKER,
                "source_record": _eastmoney_record("SZSE", "000016", "2026-10-23"),
            }
        ],
        "mhf-v1-test",
        "2026-10-23T12:00:00+00:00",
    )

    assert (inserted, updated, ineligible) == (1, 0, 0)
    assert len(cursor.executed) == 3
    assert "pg_advisory_xact_lock" in cursor.executed[0][0]
    assert "select not exists" in cursor.executed[1][0]
    assert "insert into fact.stock_suspension_history" in cursor.executed[2][0]


def test_eastmoney_active_filter_excludes_future_start() -> None:
    rows = [
        {"代码": "688053", "停牌时间": "2026-11-10", "停牌截止时间": "2026-11-10"},
        {"代码": "688121", "停牌时间": "2026-10-29", "停牌截止时间": None},
        {"代码": "000831", "停牌时间": "2026-11-02", "停牌截止时间": "2026-11-13"},
    ]

    assert MODULE._eastmoney_active_codes(rows, "2026-11-09") == ("000831", "688121")


def test_eastmoney_real_akshare_columns_match_target_markets() -> None:
    # This mirrors the actual AKShare/Eastmoney response shape: the current
    # endpoint exposes ``代码`` and ``所属市场`` but no ``SECUCODE`` column.
    rows = [
        {"代码": "688121", "所属市场": "上交所"},
        {"代码": "688496", "所属市场": "上交所"},
        {"代码": "000831", "所属市场": "深交所"},
        {"代码": "002129", "所属市场": "深交所"},
        {"代码": "002623", "所属市场": "深交所"},
        {"代码": "002717", "所属市场": "深交所"},
    ]
    expected = [
        ("SHSE", "688121"),
        ("SHSE", "688496"),
        ("SZSE", "000831"),
        ("SZSE", "002129"),
        ("SZSE", "002623"),
        ("SZSE", "002717"),
    ]

    assert all(MODULE._eastmoney_identity_matches(row, market, code)
               for row, (market, code) in zip(rows, expected, strict=True))


def test_eastmoney_identity_rejects_wrong_market_without_secucode() -> None:
    assert not MODULE._eastmoney_identity_matches(
        {"代码": "688121", "所属市场": "深交所"}, "SHSE", "688121"
    )


def test_eastmoney_identity_uses_market_when_secucode_is_null() -> None:
    assert MODULE._eastmoney_identity_matches(
        {"代码": "688121", "SECUCODE": None, "所属市场": "上交所"}, "SHSE", "688121"
    )


def test_snapshot_shortfall_reads_eastmoney(monkeypatch) -> None:
    monkeypatch.setattr(
        MODULE,
        "_scoped_eastmoney_rows",
        lambda _day: [_eastmoney_record("SHSE", "688121", "2026-11-09")],
    )
    assert MODULE._snapshot_shortfall_codes("2026-11-09") == ("688121",)


def test_source_probe_uses_eastmoney_and_qualifies(monkeypatch) -> None:
    targets = [("SHSE", "688121", "2026-11-09", 0, "snapshot_shortfall_no_daily")]
    monkeypatch.setattr(
        MODULE,
        "_scoped_eastmoney_rows",
        lambda _day: [_eastmoney_record("SHSE", "688121", "2026-11-09")],
    )

    raw, result, residual = MODULE.source_probe(targets)
    assert raw[0]["source"] == MODULE.EASTMONEY_SOURCE
    assert result[0]["source"] == MODULE.EASTMONEY_SOURCE
    assert result[0]["source_marker"] == MODULE.EASTMONEY_SOURCE_MARKER
    assert residual == []


def test_source_probe_keeps_unconfirmed_gap(monkeypatch) -> None:
    targets = [("SHSE", "688121", "2026-11-09", 0, "snapshot_shortfall_no_daily")]
    monkeypatch.setattr(MODULE, "_scoped_eastmoney_rows", lambda _day: [])
    _raw, qualified, residual = MODULE.source_probe(targets)
    assert qualified == []
    assert residual[0]["reason"] == "eastmoney_full_day_suspension_not_confirmed"


def test_eastmoney_lineage_is_used_for_history_insert() -> None:
    cursor = _Cursor([])
    cursor.rowcount = 1
    connection = _Connection(cursor)

    MODULE.apply_qualified(
        connection,
        [{
            "market": "SHSE",
            "code": "688121",
            "trade_date": "2026-11-09",
            "candidate_kind": "snapshot_shortfall_no_daily",
            "source": MODULE.EASTMONEY_SOURCE,
            "source_marker": MODULE.EASTMONEY_SOURCE_MARKER,
            "source_record": _eastmoney_record("SHSE", "688121", "2026-11-09"),
        }],
        "mhf-v1-test",
        "2026-11-09T12:00:00+00:00",
    )

    params = cursor.executed[2][1]
    assert MODULE.EASTMONEY_SOURCE in params
    assert MODULE.EASTMONEY_SOURCE_MARKER in params


def test_dry_run_apply_gate_skips_database_write() -> None:
    assert MODULE.apply_if_requested(None, [{"candidate_kind": "snapshot_shortfall_no_daily"}], "dv", "captured", dry_run=True) == (0, 0, 0)


def _sina_record(market: str, code: str, day: str, *, status: str = "03") -> dict[str, object]:
    symbol = ("sh" if market == "SHSE" else "sz") + code
    return {
        "symbol": symbol,
        "source_url": f"https://hq.sinajs.cn/list={symbol}",
        "raw_sha256": "a" * 64,
        "raw_response": f'var hq_str_{symbol}="name,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,{day},09:00:00,{status},";',
        "status_field_32": status,
        "quote_date": day,
        "quote_time": "09:00:00",
        "parse_status": "ok",
    }


def test_sina_exact_status_requires_target_date_and_status_03() -> None:
    good = _sina_record("SHSE", "688121", "2026-12-22")
    assert MODULE._sina_hq_identity_matches(good, "SHSE", "688121", "2026-12-22")
    assert not MODULE._sina_hq_identity_matches(good, "SHSE", "688121", "2026-12-23")
    assert not MODULE._sina_hq_identity_matches(
        _sina_record("SHSE", "688121", "2026-12-22", status="00"),
        "SHSE", "688121", "2026-12-22",
    )
    assert not MODULE._sina_hq_identity_matches(
        _sina_record("SZSE", "200001", "2026-12-22"),
        "SZSE", "200001", "2026-12-22",
    )


def test_source_probe_does_not_use_sina_without_explicit_opt_in(monkeypatch) -> None:
    monkeypatch.setattr(MODULE, "_scoped_eastmoney_rows", lambda _day: [])
    monkeypatch.setattr(MODULE, "_scoped_sina_hq_rows", lambda *_args: (_ for _ in ()).throw(AssertionError("Sina must be opt-in")))
    _raw, qualified, residual = MODULE.source_probe(
        [("SHSE", "688121", "2026-12-22", 0, "snapshot_shortfall_no_daily")]
    )
    assert qualified == []
    assert residual[0]["reason"] == "eastmoney_full_day_suspension_not_confirmed"


def test_source_probe_qualifies_exact_sina_fallback(monkeypatch) -> None:
    target = ("SHSE", "688121", "2026-12-22", 0, "snapshot_shortfall_no_daily")
    monkeypatch.setattr(MODULE, "_scoped_eastmoney_rows", lambda _day: [])
    monkeypatch.setattr(MODULE, "_scoped_sina_hq_rows", lambda _day, _targets, _allowed=None: [
        {**_sina_record("SHSE", "688121", "2026-12-22"), "market": "SHSE", "code": "688121"}
    ])
    raw, qualified, residual = MODULE.source_probe([target], allow_sina_hq=True)
    assert any(item["source"] == MODULE.SINA_HQ_SOURCE for item in raw)
    assert qualified[0]["source"] == MODULE.SINA_HQ_SOURCE
    assert qualified[0]["source_marker"] == MODULE.SINA_HQ_SOURCE_MARKER
    assert residual == []


def test_source_probe_rejects_sina_old_status_date(monkeypatch) -> None:
    target = ("SZSE", "002717", "2026-12-22", 0, "snapshot_shortfall_no_daily")
    monkeypatch.setattr(MODULE, "_scoped_eastmoney_rows", lambda _day: [])
    monkeypatch.setattr(MODULE, "_scoped_sina_hq_rows", lambda _day, _targets, _allowed=None: [
        {**_sina_record("SZSE", "002717", "2026-12-11"), "market": "SZSE", "code": "002717"}
    ])
    _raw, qualified, residual = MODULE.source_probe([target], allow_sina_hq=True)
    assert qualified == []
    assert residual[0]["sina_rows"] == 0


def test_parse_sina_hq_codes_requires_scoped_identity() -> None:
    assert MODULE._parse_sina_hq_codes("SHSE.688121, SZSE.002717, SHSE.688121") == (
        ("SHSE", "688121"), ("SZSE", "002717")
    )
    for value in ("688121", "BJSE.920001", "SHSE.900001"):
        try:
            MODULE._parse_sina_hq_codes(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"out-of-scope code accepted: {value}")


def test_explicit_sina_candidates_query_only_requested_active_missing_rows() -> None:
    cursor = _Cursor([[('SHSE', '688121', '2026-12-22', 0)]])
    result = MODULE._explicit_sina_hq_candidates(
        _Connection(cursor), "2026-12-22", (("SHSE", "688121"),)
    )
    assert result == [("SHSE", "688121", "2026-12-22", 0, "snapshot_shortfall_no_daily")]
    query, params = cursor.executed[0]
    assert "(stock.market, btrim(stock.code)) in ((%s, %s))" in query
    assert params == (
        "2026-12-22", "2026-12-22", "2026-12-22", "2026-12-22",
        "SHSE", "688121", "2026-12-22", "2026-12-22", "2026-12-22",
    )


def test_source_probe_sina_queries_only_explicit_codes(monkeypatch) -> None:
    target = ("SHSE", "688121", "2026-12-22", 0, "snapshot_shortfall_no_daily")
    monkeypatch.setattr(MODULE, "_scoped_eastmoney_rows", lambda _day: [])
    seen: list[set[tuple[str, str]] | None] = []

    def _sina(_day, _targets, allowed_codes=None):
        seen.append(allowed_codes)
        return []

    monkeypatch.setattr(MODULE, "_scoped_sina_hq_rows", _sina)
    MODULE.source_probe([target], allow_sina_hq=True, sina_hq_codes=(("SHSE", "688121"),))
    assert seen == [{("SHSE", "688121")}]


def test_confirmed_sina_source_and_apply_lineage() -> None:
    record = _sina_record("SHSE", "688121", "2026-12-22")
    row = {
        "market": "SHSE", "code": "688121", "trade_date": "2026-12-22",
        "candidate_kind": "snapshot_shortfall_no_daily",
        "source": MODULE.SINA_HQ_SOURCE, "source_marker": MODULE.SINA_HQ_SOURCE_MARKER,
        "source_record": record,
    }
    assert MODULE._confirmed_suspension_source(row)
    cursor = _Cursor([])
    cursor.rowcount = 1
    inserted, updated, ineligible = MODULE.apply_qualified(
        _Connection(cursor), [row], "dv", "2026-12-22T12:00:00+00:00"
    )
    assert (inserted, updated, ineligible) == (1, 0, 0)
    assert MODULE.SINA_HQ_SOURCE in cursor.executed[2][1]
