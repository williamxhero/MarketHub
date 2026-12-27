from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))
QUOTEMUX_ROOT = Path(__file__).resolve().parents[4] / "QuoteMux" / "src"
sys.path.insert(0, str(QUOTEMUX_ROOT))

from runtime_paths import configure_python_path

configure_python_path()

import pandas as pd
import pyarrow as pa
import pytest
from routers.stock_quote_models import StockDailyWindowQueryPayload

from services import daily_window

VERSION = "mhd-v1-price-band-test"
EVIDENCE = "a" * 64


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    daily_window.clear_coverage_cache()
    daily_window.clear_response_cache()
    monkeypatch.setattr(
        daily_window,
        "require_dataset_version",
        lambda _dataset_id, requested_dataset_version="", requested_market_version="": (
            requested_dataset_version or VERSION
        ),
    )
    monkeypatch.setattr(
        daily_window,
        "_load_coverage_uncached",
        lambda _payload: (
            {
                "universe_size": 1,
                "expected_total": 1,
                "actual_total": 1,
                "missing_total": 0,
                "duplicate_total": 0,
            },
            [
                {
                    "code": "600000",
                    "expected_rows": 1,
                    "actual_rows": 1,
                    "missing_rows": 0,
                    "missing_trade_dates": [],
                    "complete": True,
                }
            ],
        ),
    )


def _payload(**updates: object) -> StockDailyWindowQueryPayload:
    values: dict[str, object] = {
        "data_version": "mhf-v1-test",
        "dataset_version": VERSION,
        "freq": "1d",
        "universe": "codes",
        "codes": ["600000"],
        "start_date": "2021-01-01",
        "end_date": "2021-01-31",
        "page_size": 10,
    }
    values.update(updates)
    return StockDailyWindowQueryPayload.model_validate(values)


def _band(status: str | None = "price_limits", **updates: object) -> dict[str, object]:
    item: dict[str, object] = {
        "code": "600000",
        "trade_time": "2021-01-04",
        "freq": "1d",
        "open": 10.0,
        "high": 10.0,
        "low": 10.0,
        "close": 10.0,
        "pre_close": 10.0,
        "change": 0.0,
        "pct_chg": 0.0,
        "volume": 1000.0,
        "amount": 10000.0,
        "adjust": "none",
        "is_suspended": False,
        "is_st": False,
        "upper_limit": 11.0 if status == "price_limits" else None,
        "lower_limit": 9.0 if status == "price_limits" else None,
        "price_band_status": status,
        "source": "a_stock_data.tdx_md1" if status else None,
        "source_evidence_sha256": EVIDENCE if status else None,
        "price_band_dataset_version": VERSION,
        "daily_is_st": False,
    }
    item.update(updates)
    return item


@pytest.mark.parametrize("status", ["price_limits", "no_price_limit", None])
def test_price_band_item_validation_accepts_present_and_missing_rows(
    status: str | None,
) -> None:
    daily_window._validate_price_band_items([_band(status)], VERSION)


@pytest.mark.parametrize(
    "updates",
    [
        {"price_band_dataset_version": "mhd-v1-stale"},
        {"source_evidence_sha256": "bad"},
        {"upper_limit": None},
        {"price_band_status": "unknown"},
        {"price_band_status": None, "source": "a_stock_data.tdx_md1"},
    ],
)
def test_price_band_item_validation_rejects_invalid_evidence(
    updates: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        daily_window._validate_price_band_items([_band(**updates)], VERSION)


def test_json_opt_in_joins_exact_key_and_places_version_bind_correctly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, tuple[object, ...]]] = []

    def query(sql: str, params: tuple[object, ...]) -> pd.DataFrame:
        calls.append((sql, params))
        assert "price_band.market=daily_rows.market" in sql
        assert "price_band.code=daily_rows.code" in sql
        assert "price_band.trade_date=daily_rows.trade_date" in sql
        return pd.DataFrame(
            [
                {
                    "items_json": json.dumps([_band()]),
                    "returned_rows": 1,
                    "has_more": False,
                    "last_trade_time": "2021-01-04",
                    "last_code": "600000",
                }
            ]
        )

    monkeypatch.setattr(daily_window, "query_dataframe", query)
    response = daily_window.build_response(_payload(include_price_band=True), False)
    assert (
        json.loads(response.content)["items"][0]["price_band_dataset_version"]
        == VERSION
    )
    _sql, params = calls[0]
    assert params[-2] == VERSION
    assert params[-1] == 10
    assert "price_band" not in daily_window._page_query(False, False)


def test_json_opt_in_preserves_missing_band_as_null_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _band(None)
    monkeypatch.setattr(
        daily_window,
        "query_dataframe",
        lambda *_: pd.DataFrame(
            [
                {
                    "items_json": json.dumps([row]),
                    "returned_rows": 1,
                    "has_more": False,
                    "last_trade_time": "2021-01-04",
                    "last_code": "600000",
                }
            ]
        ),
    )
    item = json.loads(
        daily_window.build_response(_payload(include_price_band=True), False).content
    )["items"][0]
    assert item["price_band_status"] is None
    assert item["upper_limit"] is None
    assert item["source_evidence_sha256"] is None
    assert item["price_band_dataset_version"] == VERSION


def test_arrow_opt_in_has_a_versioned_schema_and_daily_st(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _band()
    row = {
        **item,
        "trade_date": date(2021, 1, 4),
        "price_band_upper_limit": item["upper_limit"],
        "price_band_lower_limit": item["lower_limit"],
        "price_band_source": item["source"],
        "price_band_source_evidence_sha256": item["source_evidence_sha256"],
        "adj_factor": 1.0,
    }

    def stream(sql: str, _params: tuple[object, ...], *, batch_size: int):
        if "count(delivered.code)" in sql:
            yield [
                {
                    "returned_rows": 1,
                    "has_more": False,
                    "last_trade_time": date(2021, 1, 4),
                    "last_code": "600000",
                }
            ]
        elif "select code,trade_date" in sql:
            yield [row]

    monkeypatch.setattr(daily_window, "stream_query_batches", stream)
    prepared = daily_window.prepare_arrow_response(_payload(include_price_band=True))
    reader = pa.ipc.open_stream(b"".join(prepared.body))
    table = reader.read_all()
    assert tuple(table.schema.names) == tuple(
        daily_window.ARROW_PRICE_BAND_SCHEMA.names
    )
    assert table.to_pylist()[0]["price_band_dataset_version"] == VERSION
    assert table.to_pylist()[0]["daily_is_st"] is False
    assert (
        reader.schema.metadata[b"markethub.schema_version"].decode()
        == daily_window.ARROW_PRICE_BAND_SCHEMA_VERSION
    )
