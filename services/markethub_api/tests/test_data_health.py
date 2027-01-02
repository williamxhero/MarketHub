from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd


SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from runtime_paths import configure_python_path


configure_python_path()

from services import data_health


def test_data_health_profiles_are_loaded_from_service_json() -> None:
    profiles_path = data_health._profiles_path()
    assert profiles_path.name == "data_health_checks.json"
    assert profiles_path.parent.name == "services"
    assert "docs" not in str(profiles_path)

    profiles = data_health._load_profiles()
    assert len(profiles) >= 83
    money_flow = profiles["concepts.indicators.money_flow"]
    assert money_flow["reference_objects"] == ["ref.trade_calendar", "ref.concept", "ref.concept_stock_membership"]
    assert {check["type"] for check in money_flow["checks"]} >= {"database_available", "table_exists", "reference_valid", "fixed_field", "money_flow_values_valid"}


def test_data_health_run_endpoint_returns_structured_checks(monkeypatch, tmp_path) -> None:
    from fastapi.testclient import TestClient
    from app import app

    monkeypatch.setenv("MARKETHUB_DATA_HEALTH_ROOT", str(tmp_path))
    monkeypatch.setattr(data_health, "is_db_available", lambda: False)

    response = TestClient(app).post("/api/data-health/run")
    assert response.status_code == 200
    capability = _capability(response.json(), "concepts.indicators.money_flow")
    checks = capability["checks"]
    assert isinstance(checks, list)
    assert checks != []
    assert {"check_id", "title", "status", "result_text", "error_text"}.issubset(set(checks[0]))
    assert (tmp_path / "latest.json").is_file()


def test_data_health_get_reads_latest_snapshot_without_running_checks(monkeypatch, tmp_path) -> None:
    from fastapi.testclient import TestClient
    from app import app

    snapshot = {
        "status": "healthy",
        "market_scope": data_health.STOCK_DAILY_SCOPE,
        "scope_revision": 2,
        "checked_at": "2026-07-07 12:00:00",
        "summary": {"status": "healthy", "total": 1, "healthy": 1, "warning": 0, "unhealthy": 0},
        "dependencies": {},
        "groups": [],
        "capabilities": [],
    }
    monkeypatch.setenv("MARKETHUB_DATA_HEALTH_ROOT", str(tmp_path))
    (tmp_path / "latest.json").write_text(__import__("json").dumps(snapshot), encoding="utf-8")
    monkeypatch.setattr(data_health, "is_db_available", lambda: (_ for _ in ()).throw(AssertionError("GET should not run checks")))

    response = TestClient(app).get("/api/data-health")
    assert response.status_code == 200
    assert response.json() == snapshot


def test_data_health_async_endpoint_returns_and_persists_completed_job(monkeypatch, tmp_path) -> None:
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.data_health import router

    app = FastAPI()
    app.include_router(router)

    monkeypatch.setenv("MARKETHUB_DATA_HEALTH_ROOT", str(tmp_path))
    expected = {"status": "warning", "market_scope": data_health.STOCK_DAILY_SCOPE, "scope_revision": 2}
    monkeypatch.setattr(data_health, "run_data_health_check", lambda: (data_health._write_latest_payload(expected) or expected))

    with TestClient(app) as client:
        response = client.post("/api/data-health/run-async")
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        for _ in range(50):
            job = client.get(f"/api/data-health/jobs/{job_id}").json()
            if job["status"] == "succeeded":
                break
            time.sleep(0.01)
        assert job["status"] == "succeeded"
        assert client.get("/api/data-health").json() == expected


def test_data_health_async_endpoint_reuses_active_job(monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.data_health import router

    app = FastAPI()
    app.include_router(router)

    started = data_health.threading.Event()
    release = data_health.threading.Event()

    def blocking_check() -> dict[str, object]:
        started.set()
        release.wait(timeout=2)
        return {"status": "healthy", "market_scope": data_health.STOCK_DAILY_SCOPE, "scope_revision": 2}

    monkeypatch.setattr(data_health, "run_data_health_check", blocking_check)
    with TestClient(app) as client:
        first = client.post("/api/data-health/run-async")
        assert first.status_code == 202
        assert started.wait(timeout=1)
        second = client.post("/api/data-health/run-async")
        assert second.status_code == 202
        assert second.json()["job_id"] == first.json()["job_id"]
        assert second.json()["reused"] is True
        release.set()


def _capability(payload: dict[str, object], capability_id: str) -> dict[str, object]:
    capabilities = payload["capabilities"]
    assert isinstance(capabilities, list)
    for item in capabilities:
        assert isinstance(item, dict)
        if item.get("capability_id") == capability_id:
            return item
    raise AssertionError(f"missing capability {capability_id}")


def _checks_by_id(capability: dict[str, object]) -> dict[str, dict[str, str]]:
    checks = capability["checks"]
    assert isinstance(checks, list)
    result: dict[str, dict[str, str]] = {}
    for check in checks:
        assert isinstance(check, dict)
        result[str(check["check_id"])] = {str(key): str(value) for key, value in check.items()}
    return result


def _availability(objects: dict[str, bool]) -> dict[str, object]:
    return {
        "status": "warning",
        "warnings": [],
        "objects": [
            {"name": name, "exists": exists, "missing_indexes": [], "row_count": 100 if exists else 0, "min_value": "2026-01-01", "max_value": "2026-07-01"}
            for name, exists in objects.items()
        ],
    }


def test_money_flow_profile_contains_expected_structured_checks(monkeypatch) -> None:
    monkeypatch.setattr(data_health, "is_db_available", lambda: False)

    payload = data_health._compute_data_health()
    capability = _capability(payload, "concepts.indicators.money_flow")
    checks = _checks_by_id(capability)

    assert checks["database_available"]["status"] == "unhealthy"
    assert checks["table_exists:fact.stock_daily_1d"]["status"] == "unhealthy"
    assert checks["table_exists:ref.trade_calendar"]["status"] == "unhealthy"
    assert checks["table_exists:ref.concept"]["status"] == "unhealthy"
    assert checks["table_exists:ref.concept_stock_membership"]["status"] == "unhealthy"
    assert "trade_calendar_available" in checks
    assert "concept_reference_valid" in checks
    assert "concept_membership_valid" in checks
    assert "concept_id/trade_date/scope" in checks["capability_key_unique_rule"]["title"]
    assert "concept" in checks["scope_fixed"]["title"]
    assert "money_flow_values_valid" in checks
    assert "non_trading_day_empty_result" in checks
    assert "concept_money_flow_long_empty" in checks


def test_db_unavailable_has_no_coarse_logic_dependency_check(monkeypatch) -> None:
    monkeypatch.setattr(data_health, "is_db_available", lambda: False)

    payload = data_health._compute_data_health()
    capability = _capability(payload, "concepts.indicators.money_flow")
    checks = capability["checks"]
    assert isinstance(checks, list)

    assert all(isinstance(check, dict) and check.get("check_id") != "coarse_logic_dependency" for check in checks)
    database_check = _checks_by_id(capability)["database_available"]
    assert database_check["status"] == "unhealthy"
    assert database_check["error_text"] != ""


def test_dependency_tables_are_reported_independently(monkeypatch) -> None:
    monkeypatch.setattr(data_health, "is_db_available", lambda: True)
    monkeypatch.setattr(
        data_health,
        "get_fact_ref_availability",
        lambda: _availability(
            {
                "fact.stock_daily_1d": False,
                "ref.trade_calendar": True,
                "ref.concept": True,
                "ref.concept_stock_membership": False,
            }
        ),
    )
    monkeypatch.setattr(data_health, "query_dataframe", lambda *args, **kwargs: _empty_frame())

    payload = data_health._compute_data_health()
    checks = _checks_by_id(_capability(payload, "concepts.indicators.money_flow"))

    assert checks["table_exists:fact.stock_daily_1d"]["status"] == "unhealthy"
    assert checks["table_exists:fact.stock_daily_1d"]["error_text"] != ""
    assert checks["table_exists:ref.trade_calendar"]["status"] == "healthy"
    assert checks["table_exists:ref.concept"]["status"] == "healthy"
    assert checks["table_exists:ref.concept_stock_membership"]["status"] == "unhealthy"


def test_status_from_checks_priority() -> None:
    assert data_health._status_from_checks([{"status": "healthy"}]) == "healthy"
    assert data_health._status_from_checks([{"status": "healthy"}, {"status": "warning"}]) == "warning"
    assert data_health._status_from_checks([{"status": "healthy"}, {"status": "unknown"}]) == "warning"
    assert data_health._status_from_checks([{"status": "warning"}, {"status": "unhealthy"}]) == "unhealthy"


def test_concept_money_flow_value_check_reads_latest_snapshot_payload(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        data_health,
        "load_scoped_concept_report",
        lambda *_args, **_kwargs: SimpleNamespace(
            expected_keys={("C1", "2026-09-08")},
            missing_keys=[],
            items=[SimpleNamespace(inflow=12.5, outflow=10.0, net_inflow=2.5)],
        ),
    )

    check = data_health._concept_money_flow_value_check("2026-09-08")

    assert check.status == "healthy"
    assert "2026-09-08" in check.result_text


def test_concept_money_flow_value_check_rejects_missing_latest_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(
        data_health,
        "load_scoped_concept_report",
        lambda *_args, **_kwargs: type("Report", (), {"expected_keys": {("C1", "2026-09-08")}, "missing_keys": [("C1", "2026-09-08")], "items": []})(),
    )

    check = data_health._concept_money_flow_value_check("2026-09-08")

    assert check.status == "unhealthy"
    assert "2026-09-08" in check.error_text


def test_duplicate_check_uses_primary_key_index_without_scanning(monkeypatch) -> None:
    def fail_query_dataframe(*args, **kwargs):
        raise AssertionError("should not scan duplicate rows when primary key index exists")

    monkeypatch.setattr(data_health, "query_dataframe", fail_query_dataframe)
    check = data_health._duplicate_check(
        "fact.stock_bar_1m",
        {"fact.stock_bar_1m": {"exists": True, "missing_indexes": []}},
        True,
    )

    assert check.status == "healthy"
    assert check.error_text == ""


def test_scoped_single_table_checks_do_not_qualify_columns_with_schema(monkeypatch) -> None:
    queries: list[str] = []

    def fake_query_dataframe(query: str, *args, **kwargs) -> pd.DataFrame:
        queries.append(query)
        return pd.DataFrame([{"has_rows": True}])

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)

    assert data_health._has_scoped_rows("ref.stock", {"row_count": 1}) is True
    assert data_health._has_scoped_rows("fact.stock_daily_1d", {"row_count": 1}) is True

    assert all("ref.stock.market" not in query for query in queries)
    assert all("fact.stock_daily_1d.market" not in query for query in queries)
    assert all("market = 'SHSE'" in query for query in queries)


def test_duplicate_check_scope_uses_unqualified_columns_for_schema_table(monkeypatch) -> None:
    queries: list[str] = []

    def fake_query_dataframe(query: str, *args, **kwargs) -> pd.DataFrame:
        queries.append(query)
        return pd.DataFrame([{"duplicate_group_count": 0}])

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "OBJECT_PRIMARY_KEY_INDEXES", {})
    check = data_health._duplicate_check(
        "ref.stock",
        {"ref.stock": {"exists": True, "missing_indexes": ["stock_pkey"]}},
        True,
    )

    assert check.status == "healthy"
    assert len(queries) == 1
    assert "ref.stock.market" not in queries[0]
    assert "market = 'SHSE'" in queries[0]


def test_recent_coverage_uses_provider_earliest_date(monkeypatch) -> None:
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "_recent_dated_coverage", lambda *_args, **_kwargs: (9, 10, 0, True))
    check = data_health._recent_coverage_check(
        "daily_coverage_90d",
        "",
        "fact.stock_daily_1d",
        "trade_date",
        "1990-12-19",
        {"fact.stock_daily_1d": {"exists": True}},
        True,
        {"status": "healthy"},
    )

    assert check.status == "warning"
    assert "1990-12-19" in check.error_text
    assert "9/10" in check.error_text


def test_recent_coverage_rejects_missing_provider_earliest_date() -> None:
    check = data_health._recent_coverage_check(
        "daily_coverage_90d",
        "",
        "fact.stock_daily_1d",
        "trade_date",
        "",
        {"fact.stock_daily_1d": {"exists": True}},
        True,
        {"status": "healthy"},
    )

    assert check.status == "unknown"
    assert "provider_earliest_date" in check.error_text


def test_recent_minute_coverage_warns_for_exact_gaps_when_all_dates_have_bars(monkeypatch) -> None:
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "_recent_dated_coverage", lambda *_args, **_kwargs: (63, 63, 0, True))
    monkeypatch.setattr(data_health, "_minute_gap_counts", lambda *_args, **_kwargs: {"2026-09-01": (84519, 0)})
    check = data_health._recent_coverage_check(
        "minute_session_coverage_90d:fact.stock_bar_1m", "",
        "fact.stock_bar_1m", "bar_time", "2024-01-01",
        {"fact.stock_bar_1m": {"exists": True}}, True, {"status": "healthy"},
    )
    assert check.status == "warning"
    assert "84519" in check.error_text


def test_recent_minute_session_check_reports_incomplete_trade_day(monkeypatch) -> None:
    import pandas as pd

    def fake_query_dataframe(query: str, params: object = None):
        if "select trade_date::text as trade_date from completed_trade_days" in query:
            assert params == (10,)
            return pd.DataFrame([{"trade_date": "2026-07-09"}])
        if "count(*) filter (where missing)" in query:
            return pd.DataFrame(columns=["trade_date", "unresolved_keys", "unresolved_identities"])
        assert ">= %s::timestamp" in query
        assert "<= %s::timestamp" in query
        assert "= any(%s::date[])" in query
        assert "expected_minutes" not in query
        assert "2026-07-09" in str(params)
        return pd.DataFrame(
            [
                {
                    "trade_date": "2026-07-09",
                    "expected_stocks": 5000,
                    "minute_count": 120,
                    "total_rows": 600000,
                    "first_minute": "09:31:00",
                    "last_minute": "11:30:00",
                    "min_rows_per_minute": 5000,
                    "max_rows_per_minute": 5000,
                }
            ]
        )

    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    check = data_health._recent_minute_session_check(
        "recent_minute_session_complete:fact.stock_bar_1m",
        "1m recent session completeness",
        "fact.stock_bar_1m",
        240,
        10,
        0.95,
        {"fact.stock_bar_1m": {"exists": True}},
        True,
        {"status": "healthy"},
    )

    assert check.status == "warning"
    assert "120/240" in check.error_text
    assert "09:31-11:30" in check.error_text


def test_recent_minute_session_check_passes_complete_trade_days(monkeypatch) -> None:
    import pandas as pd

    def fake_query_dataframe(query: str, params: object = None):
        if "select trade_date::text as trade_date from completed_trade_days" in query:
            return pd.DataFrame([{"trade_date": "2026-07-08"}])
        if "count(*) filter (where missing)" in query:
            return pd.DataFrame(columns=["trade_date", "unresolved_keys", "unresolved_identities"])
        return pd.DataFrame(
            [
                {
                    "trade_date": "2026-07-08",
                    "expected_stocks": 5518,
                    "minute_count": 240,
                    "total_rows": 1329838,
                    "first_minute": "09:31:00",
                    "last_minute": "15:00:00",
                    "min_rows_per_minute": 5518,
                    "max_rows_per_minute": 5518,
                }
            ]
        )

    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)

    check = data_health._recent_minute_session_check(
        "recent_minute_session_complete:fact.stock_bar_1m",
        "",
        "fact.stock_bar_1m",
        240,
        10,
        0.95,
        {"fact.stock_bar_1m": {"exists": True}},
        True,
        {"status": "healthy"},
    )

    assert check.status == "healthy"
    assert check.error_text == ""


def test_recent_minute_session_check_reports_missing_expected_day(monkeypatch) -> None:
    import pandas as pd

    def fake_query_dataframe(query: str, params: object = None):
        if "select trade_date::text as trade_date from completed_trade_days" in query:
            return pd.DataFrame([{"trade_date": "2026-07-09"}, {"trade_date": "2026-07-08"}])
        if "count(*) filter (where missing)" in query:
            return pd.DataFrame(columns=["trade_date", "unresolved_keys", "unresolved_identities"])
        return pd.DataFrame(
            [
                {
                    "trade_date": "2026-07-09",
                    "expected_stocks": 5518,
                    "minute_count": 240,
                    "total_rows": 1329838,
                    "first_minute": "09:31:00",
                    "last_minute": "15:00:00",
                    "min_rows_per_minute": 5518,
                    "max_rows_per_minute": 5518,
                }
            ]
        )

    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    check = data_health._recent_minute_session_check(
        "recent_minute_session_complete:fact.stock_bar_1m",
        "",
        "fact.stock_bar_1m",
        240,
        10,
        0.95,
        {"fact.stock_bar_1m": {"exists": True}},
        True,
        {"status": "healthy"},
    )

    assert check.status == "warning"
    assert "2026-07-08 无 1m 数据" in check.error_text


def test_recent_minute_session_check_reports_unresolved_exact_stock_days(monkeypatch) -> None:
    import pandas as pd

    def fake_query_dataframe(query: str, params: object = None):
        if "select trade_date::text as trade_date from completed_trade_days" in query:
            return pd.DataFrame([{"trade_date": "2026-09-29"}])
        if "count(*) filter (where missing)" in query:
            assert "2026-09-29" in str(params)
            return pd.DataFrame([{"trade_date": "2026-09-29", "unresolved_keys": 2639, "unresolved_identities": 0}])
        return pd.DataFrame([{
            "trade_date": "2026-09-29", "minute_count": 240,
            "expected_stocks": 2895,
            "total_rows": 695000, "first_minute": "09:31:00",
            "last_minute": "15:00:00", "min_rows_per_minute": 2895,
            "max_rows_per_minute": 2896,
        }])

    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))
    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    check = data_health._recent_minute_session_check(
        "recent_minute_session_complete:fact.stock_bar_1m", "",
        "fact.stock_bar_1m", 240, 10, 0.95,
        {"fact.stock_bar_1m": {"exists": True}}, True, {"status": "healthy"},
    )
    assert check.status == "warning"
    assert "2026-09-29" in check.error_text
    assert "2639" in check.error_text


def test_market_data_contract_check_reports_metric_failure() -> None:
    metrics = {metric_name: expectation[0] for metric_name, expectation in data_health.MARKET_DATA_CONTRACT_EXPECTATIONS.items()}
    metrics["global_ref_index_bad_name_count"] = 2

    check = data_health._market_data_contract_check("global_ref_index_bad_name_count", metrics)

    assert check.check_id == "market_data_contract:global_ref_index_bad_name_count"
    assert check.status == "unhealthy"
    assert "2" in check.error_text
    assert "0" in check.error_text


def test_market_data_contract_check_is_configured_on_stock_daily_profile() -> None:
    profiles = data_health._load_profiles()
    checks = profiles["stocks.quotes.daily"]["checks"]

    assert any(check.get("type") == "market_data_contract" for check in checks if isinstance(check, dict))


def test_concept_market_data_contract_is_isolated_from_stock_daily_profile() -> None:
    profiles = data_health._load_profiles()
    concept_check = next(
        check
        for check in profiles["concepts.quotes.daily"]["checks"]
        if isinstance(check, dict) and check.get("type") == "market_data_contract"
    )
    stock_check = next(
        check
        for check in profiles["stocks.quotes.daily"]["checks"]
        if isinstance(check, dict) and check.get("type") == "market_data_contract"
    )

    assert "second_stage_amount_mismatch_count" in concept_check["metrics"]
    assert "second_stage_amount_mismatch_count" not in stock_check["metrics"]


def test_market_data_contract_checks_share_one_metrics_query(monkeypatch) -> None:
    calls = 0

    def fake_query_metrics(index_code: str) -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {metric_name: expectation[0] for metric_name, expectation in data_health.MARKET_DATA_CONTRACT_EXPECTATIONS.items()}

    monkeypatch.setattr(data_health, "_query_market_data_contract_metrics", fake_query_metrics)
    cache: dict[str, object] = {}
    checks = data_health._market_data_contract_checks(
        ["global_ref_index_bad_name_count", "global_stock_daily_core_null_count"],
        "000001",
        [],
        {object_name: {"exists": True} for object_name in data_health.MARKET_DATA_CONTRACT_REQUIRED_OBJECTS},
        True,
        {"status": "healthy"},
        cache,
    )

    assert calls == 1
    assert [check.status for check in checks] == ["healthy", "healthy"]


def test_market_data_contract_active_stock_check_ignores_future_listings(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: tuple[str, str]) -> pd.DataFrame:
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame()

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "listed_date" in captured_query
    assert "delisted_date" in captured_query


def test_market_data_contract_excludes_b_shares_without_full_daily_provider_contract(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: object = None):
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame([{}])

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "900" in captured_query
    assert "200" in captured_query


def test_market_data_contract_uses_canonical_concept_membership_snapshot(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: object = None):
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame([{}])

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "active_members as materialized" in captured_query
    assert "assessed_members" in captured_query
    assert "concept_stock_membership" in captured_query
    assert "to_date(canonical.start_date, 'YYYYMMDD') <= day.trade_date" in captured_query
    assert "nullif(canonical.end_date, '') is null" in captured_query
    assert "to_date(nullif(canonical.end_date, ''), 'YYYYMMDD') >= day.trade_date" in captured_query


def test_market_data_contract_core_fields_do_not_reject_source_confirmed_suspensions(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: tuple[str, str]) -> pd.DataFrame:
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame()

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "is_suspended" in captured_query
    assert "independently_halted" in captured_query


def test_market_data_contract_missing_daily_checks_accept_suspension_history(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: tuple[str, str]) -> pd.DataFrame:
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame()

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "suspension" in captured_query
    assert "independently_halted" in captured_query
    assert "delisted_date" in captured_query


def test_market_data_contract_latest_date_check_ignores_unclosed_partial_rows(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: tuple[str, str]) -> pd.DataFrame:
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame()

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    assert "trade_date <= target.trade_date" in captured_query
    assert "bar.trade_date" in captured_query


def test_market_data_contract_limits_current_daily_scan_to_target_day(monkeypatch) -> None:
    import pandas as pd

    captured_query = ""

    def fake_query_dataframe(query: str, params: object = None):
        nonlocal captured_query
        captured_query = query
        return pd.DataFrame()

    monkeypatch.setattr(data_health, "query_dataframe", fake_query_dataframe)
    monkeypatch.setattr(data_health, "_recovery_scope_availability", lambda: (True, True))

    data_health._query_market_data_contract_metrics("000001")

    daily_stocks = captured_query.split("daily_stocks as not materialized", 1)[1].split(")", 1)[0]
    assert "bar.trade_date = target.trade_date" in daily_stocks
    assert "bar.market = 'SHSE'" in captured_query
    assert "bar.market = 'SZSE'" in captured_query
    assert "target.trade_date - 20 as first_day" in captured_query
    assert "lag(stock_rows.close) over(partition by stock_rows.market,stock_rows.code order by stock_rows.trade_date)" in captured_query
    assert "from coverage_rows state\r\n            join fact.stock_daily_1d stock_rows using (market,code,trade_date)" in captured_query or "from coverage_rows state\n            join fact.stock_daily_1d stock_rows using (market,code,trade_date)" in captured_query
    assert "exists (select from coverage_roster roster" in captured_query


def test_core_dataset_freshness_reports_each_dataset_against_calendar_target(monkeypatch) -> None:
    import pandas as pd

    monkeypatch.setattr(
        data_health,
        "_query_core_dataset_freshness",
        lambda: {
            "target_trade_date": "2026-09-07",
            "fact.stock_daily_1d": "2026-09-04",
            "fact.index_bar_1d": "2026-08-28",
            "fact.concept_daily_1d": "2026-08-28",
            "fact.board_daily_1d": "2026-08-28",
        },
    )

    checks = data_health._core_dataset_freshness_checks(
        {object_name: {"exists": True} for object_name in data_health.CORE_DATASET_FRESHNESS_OBJECTS},
        True,
        {"status": "healthy"},
        {},
    )

    assert [check.status for check in checks] == ["unhealthy", "unhealthy", "unhealthy", "unhealthy"]
    assert "目标交易日 2026-09-07，最新 2026-09-04" in checks[0].error_text


def _empty_frame():
    import pandas as pd

    return pd.DataFrame()
