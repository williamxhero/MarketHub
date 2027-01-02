from __future__ import annotations

from copy import deepcopy
from math import isfinite
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
import json
import os
import subprocess
import sys
import threading
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import HTTPException
from quotemux.infra.common import split_csv, stock_market_name
from quotemux.infra.db.client import query_dataframe as _query_dataframe, stream_query_batches
from quotemux.config_runtime.models import SourceInstanceConfig
from quotemux.config_runtime.runtime import get_config_runtime
from quotemux.source_packages.instance_context import use_source_instance
from quotemux.strict_read import StrictReadViolation
from quotemux.source_packages.registry import get_default_source_package_registry
from quotemux.stock_scope import scoped_stock_code
from routers.stock_quote_models import CurrentStockQuoteItem, CurrentStockQuotesMeta, CurrentStockQuotesQueryResult
from services.common import is_beijing_stock, require_adjust, require_quote_freq


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _live_stock_identity(value: str) -> tuple[str, str]:
    """Validate the original market before matching requests or legacy allowlists."""
    code = scoped_stock_code(value)
    return stock_market_name(code), code


def _live_ingest_deadline_seconds() -> int:
    try:
        configured = int(os.getenv("MHK_LIVE_INGEST_DEADLINE_SECONDS", "30"))
    except ValueError:
        configured = 30
    return max(8, min(30, configured))


@dataclass(frozen=True)
class CurrentBarRequest:
    codes: tuple[str, ...]
    freq: str
    count: int
    adjust: str
    effective_now: datetime
    derivation_scope: str = ""


class LiveBarUnavailable(RuntimeError):
    """The public API could not reach its internal live-ingest worker."""


class LiveClockUnhealthy(LiveBarUnavailable):
    """The host clock cannot safely label and persist a current Bar."""


class LiveBarDataIncomplete(LiveBarUnavailable):
    """A derived current period is missing an elapsed durable source Bar."""


class LiveClockHealth(Protocol):
    def assert_healthy(self) -> None: ...


class EnvironmentClockHealth:
    """Consume NTP skew measured by the service supervisor without trusting host timezone."""

    def assert_healthy(self) -> None:
        try:
            skew_seconds = abs(float(os.getenv("MHK_LIVE_CLOCK_SKEW_SECONDS", "0")))
            tolerance_seconds = float(os.getenv("MHK_LIVE_CLOCK_SKEW_TOLERANCE_SECONDS", "2"))
        except ValueError as exc:
            raise LiveClockUnhealthy("clock health configuration is invalid") from exc
        if tolerance_seconds < 0 or skew_seconds > tolerance_seconds:
            raise LiveClockUnhealthy(f"clock skew {skew_seconds:.3f}s exceeds tolerance {tolerance_seconds:.3f}s")


@dataclass(frozen=True)
class CurrentBarSession:
    market_status: str
    active: bool


class CurrentBarSessionResolver(Protocol):
    def resolve(self, effective_now: datetime) -> CurrentBarSession: ...


class FinalizedCurrentBarReader(Protocol):
    def get_latest_finalized(self, request: CurrentBarRequest, market_status: str) -> CurrentStockQuotesQueryResult: ...


class ElapsedMinuteBarReader(Protocol):
    def read_finalized(self, code: str, expected_starts: tuple[str, ...]) -> list[dict[str, object]]: ...


class ChinaStockSessionResolver:
    """Resolve China A-share continuous-trading eligibility from the durable calendar."""

    def resolve(self, effective_now: datetime) -> CurrentBarSession:
        local_now = effective_now.astimezone(SHANGHAI)
        calendar = query_dataframe(
            "select is_open from ref.trade_calendar where exchange in ('SSE', 'SHSE') and trade_date=%s::date limit 1",
            (local_now.date().isoformat(),),
        )
        if calendar.empty:
            raise LiveBarUnavailable("trading calendar is unavailable for the requested date")
        if not bool(calendar.iloc[0]["is_open"]):
            return CurrentBarSession(market_status="closed", active=False)
        clock = local_now.timetz().replace(tzinfo=None)
        if (clock.hour, clock.minute) < (9, 30):
            return CurrentBarSession(market_status="preopen", active=False)
        if (clock.hour, clock.minute) < (11, 30):
            return CurrentBarSession(market_status="trading", active=True)
        if (clock.hour, clock.minute) < (13, 0):
            return CurrentBarSession(market_status="recess", active=False)
        if (clock.hour, clock.minute) < (15, 0):
            return CurrentBarSession(market_status="trading", active=True)
        return CurrentBarSession(market_status="closed", active=False)


class PostgresFinalizedCurrentBarReader:
    """Read only canonical final history for non-active current-mode requests."""

    def get_latest_finalized(self, request: CurrentBarRequest, market_status: str) -> CurrentStockQuotesQueryResult:
        identities = tuple(dict.fromkeys(map(_live_stock_identity, request.codes)))
        # Durable stock minutes use Shanghai wall-clock timestamps.
        cutoff = request.effective_now.astimezone(SHANGHAI).replace(tzinfo=None)
        frame = query_dataframe(
            """
            select distinct on (bars.code) bars.market, bars.code, bars.bar_time, bars.open, bars.high, bars.low,
                   bars.close, bars.volume, bars.amount
            from fact.stock_bar_1m bars
            join unnest(%s::text[], %s::character(6)[]) as requested(market, code)
              on bars.market = requested.market and bars.code = requested.code
            where bars.bar_time < %s::timestamp
            order by bars.code, bars.bar_time desc
            """,
            ([market for market, _ in identities], [code for _, code in identities], cutoff),
        )
        rows = {(str(row["market"]), str(row["code"]).strip()): row for _, row in frame.iterrows()}
        items: list[CurrentStockQuoteItem] = []
        errors: list[dict[str, object]] = []
        for market, code in identities:
            row = rows.get((market, code))
            if row is None:
                errors.append({"code": code, "message": "no finalized eligible 1m Bar in canonical history"})
                continue
            raw_bar_time = row["bar_time"].to_pydatetime()
            interval_start = raw_bar_time.replace(tzinfo=SHANGHAI) if raw_bar_time.tzinfo is None else raw_bar_time.astimezone(SHANGHAI)
            items.append(
                CurrentStockQuoteItem(
                    code=code, trade_time=interval_start.isoformat(), freq="1m",
                    open=float(row["open"]), high=float(row["high"]), low=float(row["low"]), close=float(row["close"]),
                    volume=float(row["volume"]), amount=float(row["amount"]), adjust="none", is_suspended=False, is_st=False,
                    interval_start=interval_start.isoformat(), interval_end=(interval_start + timedelta(minutes=1)).isoformat(),
                    is_final=True, observed_at=interval_start.isoformat(), last_trade_at=interval_start.isoformat(),
                    provider="canonical_history", source_semantics="native", observation_version=f"final:{interval_start.isoformat()}",
                    freshness_ms=0, degraded=False, market_status=market_status,
                )
            )
        if not items:
            detail = str(errors[0]["message"]) if errors else "no finalized current Bar"
            raise LiveBarUnavailable(detail)
        return CurrentStockQuotesQueryResult(
            items=items,
            meta=CurrentStockQuotesMeta(total_rows=len(items), returned_rows=len(items), complete=not errors, truncated=False, effective_now=request.effective_now.isoformat()),
            errors=errors,
        )


class PostgresElapsedMinuteBarReader:
    """Read the finalized live revision by interval start, independent of historical bar labels."""

    def read_finalized(self, code: str, expected_starts: tuple[str, ...]) -> list[dict[str, object]]:
        market, code = _live_stock_identity(code)
        if not expected_starts:
            return []
        starts = [datetime.fromisoformat(item).astimezone(SHANGHAI) for item in expected_starts]
        frame = query_dataframe(
            """
            select obs.market, obs.code, obs.interval_start, obs.observation_version,
                   obs.open, obs.high, obs.low, obs.close, obs.volume, obs.amount
            from live.stock_bar_selected sel
            join live.stock_bar_observation obs
              on obs.observation_version = sel.observation_version
             and obs.market = sel.market and obs.code = sel.code and obs.freq = sel.freq
             and obs.interval_start = sel.interval_start and obs.provider = sel.provider
            where sel.market = %s and sel.code = %s::character(6) and sel.freq = '1m'
              and sel.state = 'finalized' and obs.finalized_at is not null
              and sel.interval_start = any(%s::timestamptz[])
            order by sel.interval_start
            """,
            (market, code, starts),
        )
        result: list[dict[str, object]] = []
        for _, row in frame.iterrows():
            interval_start = row["interval_start"].to_pydatetime().astimezone(SHANGHAI)
            result.append(
                {
                    "market": str(row["market"]),
                    "code": str(row["code"]).strip(),
                    "interval_start": interval_start.isoformat(),
                    "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]),
                    "close": float(row["close"]), "volume": float(row["volume"]), "amount": float(row["amount"]),
                    "freq": "1m", "is_final": True,
                    "observation_version": str(row["observation_version"]),
                }
            )
        return result


DERIVE_30M = "stocks.quotes.current.30m.derive"


@dataclass(frozen=True)
class _Binding:
    instance: SourceInstanceConfig
    version: str
    name: str
    target: str
    handler: Callable


def _derivation_plan() -> tuple[str, tuple[_Binding, ...]]:
    """Resolve one snapshot. Missing policy means native-only, including during config outages."""
    try:
        snapshot = get_config_runtime().get_active_snapshot()
        registry = get_default_source_package_registry()
        selected = snapshot.get_contract_source_instances(DERIVE_30M, ())
        bindings = []
        for instance in selected:
            if not instance.enabled or sum(i.instance_id == instance.instance_id for i in snapshot.source_instances) != 1:
                continue
            try:
                manifest = registry.get_manifest(instance.package_id)
                name = manifest.get_handler_name_for_capability(DERIVE_30M)
                if (
                    manifest.package_id != instance.package_id or not manifest.version
                    or manifest.capability_support_level(DERIVE_30M) != "derived"
                    or name not in manifest.list_handler_names()
                ):
                    continue
                target = manifest.get_handler_target(name)
                handler = registry.get_handler(instance.package_id, name)
                if callable(handler) and target:
                    bindings.append(_Binding(instance, manifest.version, name, target, handler))
            except StrictReadViolation:
                raise
            except Exception:
                continue
        # Keep credentials out of public diagnostics and cache keys.
        material = [snapshot.profile_id, snapshot.version, snapshot.published_at, id(registry),
                    [(item.instance.to_dict(), item.version, item.name, item.target, id(item.handler)) for item in bindings]]
        return sha256(json.dumps(material, sort_keys=True).encode()).hexdigest(), tuple(bindings)
    except StrictReadViolation:
        raise
    except Exception:
        return "unavailable", ()


def _period_policy() -> dict[str, object]:
    _, bindings = _derivation_plan()
    return {"30m": {
        "native": "stocks.quotes.current.30m", "fallback": DERIVE_30M,
        "configured_instances": [
            {"package_id": b.instance.package_id, "instance_id": b.instance.instance_id, "version": b.version}
            for b in bindings
        ],
    }}


def _validate_aggregate(result, code, starts, versions):
    if (
        not isinstance(result, dict) or result.get("code") != code
        or result.get("interval_start") != starts[0] or result.get("source_semantics") != "derived"
        or result.get("input_observation_versions") != versions
    ):
        raise ValueError("inconsistent derived identity or input versions")
    fields = [result[k] for k in ("open", "high", "low", "close", "volume", "amount")]
    if any(type(value) not in (float, int) or not isfinite(value) for value in fields):
        raise ValueError("invalid derived numeric values")
    opening, high, low, close, volume, amount = fields
    if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0 and amount >= 0 and volume == int(volume)):
        raise ValueError("invalid derived OHLCVA")


def _dispatch_30m(scope, code, starts, bars):
    versions = [row["observation_version"] for row in bars]
    token, bindings = _derivation_plan()
    if scope != token:
        raise LiveBarUnavailable("current 30m configuration changed")
    for binding in bindings:
        if _derivation_plan()[0] != scope:
            raise LiveBarUnavailable("current 30m configuration changed")
        try:
            with use_source_instance(deepcopy(binding.instance)):
                result = binding.handler(code, list(starts), deepcopy(bars))
            _validate_aggregate(result, code, starts, versions)
        except StrictReadViolation:
            raise
        except Exception:
            continue
        return result, {
            "capability": DERIVE_30M, "package_id": binding.instance.package_id,
            "instance_id": binding.instance.instance_id, "package_version": binding.version,
            "input_observation_versions": versions, "code": code,
        }
    raise LiveBarDataIncomplete("no configured current 30m derivation succeeded")


class CurrentBarGateway(Protocol):
    def get_current_quotes(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult: ...


class _UnavailableCurrentBarGateway:
    def get_current_quotes(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        raise LiveBarUnavailable("实时行情写穿 worker 尚未就绪")


class QuoteMuxWorkerGateway:
    """Invoke the separately deployed QuoteMux live-ingest command worker."""

    def __init__(
        self,
        session_resolver: CurrentBarSessionResolver | None = None,
        finalized_reader: FinalizedCurrentBarReader | None = None,
        clock_health: LiveClockHealth | None = None,
        elapsed_minute_reader: ElapsedMinuteBarReader | None = None,
        current_period_deriver: Callable[[str, list[str], list[dict[str, object]]], dict[str, object]] | None = None,
    ) -> None:
        self._cache: dict[tuple[str, ...], CurrentStockQuotesQueryResult] = {}
        self._cache_index: dict[tuple[str, ...], tuple[str, ...]] = {}
        self._inflight: dict[tuple[str, ...], Future[CurrentStockQuotesQueryResult]] = {}
        self._lock = threading.Lock()
        self._session_resolver = session_resolver or ChinaStockSessionResolver()
        self._finalized_reader = finalized_reader or PostgresFinalizedCurrentBarReader()
        self._clock_health = clock_health or EnvironmentClockHealth()
        self._elapsed_minute_reader = elapsed_minute_reader or PostgresElapsedMinuteBarReader()
        self._current_period_deriver = current_period_deriver

    def get_current_quotes(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        codes = tuple(dict.fromkeys(_live_stock_identity(code)[1] for code in request.codes))
        if codes != request.codes:
            request = replace(request, codes=codes)
        self._clock_health.assert_healthy()
        session = self._session_resolver.resolve(request.effective_now)
        if not session.active:
            if request.freq != "1m":
                raise LiveBarUnavailable("datetime=now 30m is available only during an active trading session")
            return self._finalized_reader.get_latest_finalized(request, session.market_status)
        if request.freq == "30m" and self._current_period_deriver is None:
            request = replace(request, derivation_scope=_derivation_plan()[0])
        result = self._get_active_batch(request) if len(request.codes) != 1 else self._get_active_single(request)
        if request.derivation_scope and any(item.source_semantics == "derived" for item in result.items):
            if request.derivation_scope != _derivation_plan()[0]:
                raise LiveBarUnavailable("current 30m configuration changed")
        return result

    def _get_active_batch(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        try:
            configured_workers = int(os.getenv("MHK_LIVE_BATCH_MAX_WORKERS", "6"))
        except ValueError:
            configured_workers = 6
        max_workers = max(4, min(8, configured_workers))
        child_results: dict[str, CurrentStockQuotesQueryResult] = {}
        child_errors: dict[str, dict[str, object]] = {}
        with ThreadPoolExecutor(max_workers=min(max_workers, len(request.codes))) as executor:
            futures = {
                code: executor.submit(
                    self._get_active_single,
                    replace(request, codes=(code,)),
                )
                for code in request.codes
            }
            for code, future in futures.items():
                try:
                    child_results[code] = future.result()
                except LiveBarUnavailable as exc:
                    child_errors[code] = {"code": code, "message": str(exc)}
        items: list[CurrentStockQuoteItem] = []
        errors: list[dict[str, object]] = []
        diagnostics: list[dict[str, object]] = []
        for code in request.codes:
            result = child_results.get(code)
            if result is None:
                errors.append(child_errors[code])
                continue
            items.extend(result.items)
            errors.extend(result.errors)
            diagnostics.extend(result.diagnostics)
        if not items:
            detail = str(errors[0].get("message", "no current Bar committed")) if errors else "no current Bar committed"
            raise LiveBarUnavailable(detail)
        return CurrentStockQuotesQueryResult(
            items=items,
            meta=CurrentStockQuotesMeta(total_rows=len(items), returned_rows=len(items), complete=not errors, truncated=False, effective_now=request.effective_now.isoformat(), historical_dataset_version=""),
            errors=errors,
            diagnostics=diagnostics,
        )

    def _get_active_single(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        if request.freq == "30m":
            return self._get_active_30m(request)
        base_key = self._base_key(request)
        cached = self._cached(base_key, request)
        if cached is not None:
            result, age_ms = cached
            if age_ms <= 60_000:
                return self._with_freshness(result, request, age_ms, degraded=False)
        try:
            refreshed = self._singleflight_refresh(base_key, request)
        except LiveBarUnavailable:
            if cached is not None and cached[1] <= 300_000:
                return self._with_freshness(cached[0], request, cached[1], degraded=True)
            raise
        refreshed_age_ms = self._result_age_ms(refreshed, request)
        if refreshed_age_ms > 300_000:
            raise LiveBarUnavailable("live-ingest worker returned an observation older than 300 seconds")
        self._remember(base_key, refreshed)
        return self._with_freshness(refreshed, request, refreshed_age_ms, degraded=False)

    def _get_active_30m(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        base_key = self._base_key(request)
        cached = self._cached(base_key, request)
        if cached is not None and cached[1] <= 60_000:
            return self._with_freshness(cached[0], request, cached[1], degraded=False)
        try:
            refreshed = self._singleflight_refresh(base_key, request)
        except LiveBarUnavailable:
            if cached is not None and cached[1] <= 300_000:
                return self._with_freshness(cached[0], request, cached[1], degraded=True)
            raise
        refreshed_age_ms = self._result_age_ms(refreshed, request)
        if refreshed_age_ms > 300_000:
            raise LiveBarUnavailable("current 30m Bar uses an observation older than 300 seconds")
        if request.derivation_scope and refreshed.items[0].source_semantics == "derived":
            if request.derivation_scope != _derivation_plan()[0]:
                raise LiveBarUnavailable("current 30m configuration changed")
        self._remember(base_key, refreshed)
        return self._with_freshness(refreshed, request, refreshed_age_ms, degraded=False)

    @staticmethod
    def _target_interval(request: CurrentBarRequest) -> datetime:
        current_minute = request.effective_now.astimezone(SHANGHAI).replace(second=0, microsecond=0)
        if request.freq == "30m":
            return current_minute.replace(minute=(current_minute.minute // 30) * 30)
        return current_minute

    def _base_key(self, request: CurrentBarRequest) -> tuple[str, ...]:
        return (request.codes[0], request.freq, self._target_interval(request).isoformat(), request.adjust, request.derivation_scope)

    def _cached(self, base_key: tuple[str, ...], request: CurrentBarRequest) -> tuple[CurrentStockQuotesQueryResult, int] | None:
        with self._lock:
            identity = self._cache_index.get(base_key)
            result = self._cache.get(identity) if identity is not None else None
        if result is None or len(result.items) != 1:
            return None
        item = result.items[0]
        try:
            observed_at = datetime.fromisoformat(item.observed_at).astimezone(SHANGHAI)
            target = datetime.fromisoformat(base_key[2]).astimezone(SHANGHAI)
        except ValueError:
            return None
        period_minutes = 30 if request.freq == "30m" else 1
        if item.interval_start != base_key[2] or observed_at > target + timedelta(minutes=period_minutes):
            return None
        # The request's effective time is the only clock exposed to this
        # boundary, so freshness remains deterministic under test and retries.
        age_ms = max(0, int((request.effective_now.astimezone(SHANGHAI) - observed_at).total_seconds() * 1_000))
        return result, age_ms

    @staticmethod
    def _result_age_ms(result: CurrentStockQuotesQueryResult, request: CurrentBarRequest) -> int:
        try:
            observed_at = datetime.fromisoformat(result.items[0].observed_at).astimezone(SHANGHAI)
        except (IndexError, ValueError) as exc:
            raise LiveBarUnavailable(f"live-ingest worker returned invalid observed_at: {exc}") from exc
        return max(0, int((request.effective_now.astimezone(SHANGHAI) - observed_at).total_seconds() * 1_000))

    def _singleflight_refresh(self, base_key: tuple[str, ...], request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        with self._lock:
            future = self._inflight.get(base_key)
            owner = future is None
            if future is None:
                future = Future()
                self._inflight[base_key] = future
        if not owner:
            try:
                return future.result(timeout=_live_ingest_deadline_seconds())
            except Exception as exc:
                raise LiveBarUnavailable(f"live-ingest concurrent refresh failed: {exc}") from exc
        try:
            result = self._refresh_worker(request)
            future.set_result(result)
            return result
        except Exception as exc:
            future.set_exception(exc)
            if isinstance(exc, LiveBarUnavailable):
                raise
            raise LiveBarUnavailable(str(exc)) from exc
        finally:
            with self._lock:
                self._inflight.pop(base_key, None)

    def _remember(self, base_key: tuple[str, ...], result: CurrentStockQuotesQueryResult) -> None:
        item = result.items[0]
        identity = (*base_key, item.provider, item.observation_version)
        with self._lock:
            previous = self._cache_index.get(base_key)
            if previous is not None and previous != identity:
                self._cache.pop(previous, None)
            self._cache[identity] = result
            self._cache_index[base_key] = identity

    @staticmethod
    def _with_freshness(result: CurrentStockQuotesQueryResult, request: CurrentBarRequest, age_ms: int, *, degraded: bool) -> CurrentStockQuotesQueryResult:
        return CurrentStockQuotesQueryResult(
            items=[item.model_copy(update={"freshness_ms": age_ms, "degraded": degraded}) for item in result.items],
            meta=result.meta.model_copy(update={"effective_now": request.effective_now.isoformat()}),
            errors=result.errors,
            diagnostics=result.diagnostics,
        )

    def _refresh_worker(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        if request.freq == "30m":
            try:
                return self._refresh_native_worker(request)
            except LiveBarUnavailable:
                return self._derive_active_30m(request)
        return self._refresh_native_worker(request)

    def _refresh_native_worker(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        payload = json.dumps(
            {"codes": list(request.codes), "freq": request.freq, "effective_now": request.effective_now.isoformat()},
            ensure_ascii=False,
        )
        executable = os.getenv("MHK_LIVE_INGEST_PYTHON", sys.executable)
        try:
            completed = subprocess.run(
                [executable, "-m", "quotemux.live_bars_worker"],
                input=payload,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=_live_ingest_deadline_seconds(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LiveBarUnavailable(f"live-ingest worker unavailable: {exc}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip()[-1200:]
            raise LiveBarUnavailable(f"live-ingest worker failed: {detail or completed.returncode}")
        try:
            result = json.loads(completed.stdout)
            if not isinstance(result, dict):
                raise ValueError("invalid worker envelope")
            raw_items = result.get("items", [])
            raw_errors = result.get("errors", [])
            raw_diagnostics = result.get("diagnostics", [])
            if not isinstance(raw_items, list) or not isinstance(raw_errors, list) or not isinstance(raw_diagnostics, list):
                raise ValueError("worker response has invalid items/errors/diagnostics")
            for raw in raw_items:
                if not isinstance(raw, dict) or any(
                    scoped_stock_code(raw.get("code"), raw.get(venue, "")) != request.codes[0]
                    for venue in ("market", "stock_market", "exchange")
                ):
                    raise ValueError("invalid worker stock identity")
            items = [CurrentStockQuoteItem.model_validate(item) for item in raw_items]
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            raise LiveBarUnavailable(f"live-ingest worker returned invalid response: {exc}") from exc
        if not items:
            detail = str(raw_errors[0].get("message", "no current Bar committed")) if raw_errors and isinstance(raw_errors[0], dict) else "no current Bar committed"
            raise LiveBarUnavailable(detail)
        target = self._target_interval(request).isoformat()
        if len(items) != 1 or items[0].code != request.codes[0] or items[0].freq != request.freq:
            raise LiveBarUnavailable("live-ingest worker returned an unexpected stock or frequency")
        item = items[0]
        end = self._target_interval(request) + timedelta(minutes=30 if request.freq == "30m" else 1)
        if item.source_semantics != "native" or item.is_final or item.interval_end != end.isoformat():
            raise LiveBarUnavailable("live-ingest worker returned an invalid current native Bar")
        if item.interval_start != target:
            raise LiveBarUnavailable("live-ingest worker returned a non-target interval")
        return CurrentStockQuotesQueryResult(
            items=items,
            meta=CurrentStockQuotesMeta(
                total_rows=len(items), returned_rows=len(items), complete=not raw_errors, truncated=False,
                effective_now=request.effective_now.isoformat(), historical_dataset_version="",
            ),
            errors=[dict(item) for item in raw_errors if isinstance(item, dict)],
            diagnostics=[dict(item) for item in raw_diagnostics if isinstance(item, dict)],
        )

    def _derive_active_30m(self, request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
        if self._current_period_deriver is None:
            scope, bindings = _derivation_plan()
            if scope != request.derivation_scope or not bindings:
                raise LiveBarUnavailable("no enabled current 30m derivation instance")
        interval_start = self._target_interval(request)
        current_minute = request.effective_now.astimezone(SHANGHAI).replace(second=0, microsecond=0)
        expected_starts: list[str] = []
        cursor = interval_start
        while cursor <= current_minute:
            expected_starts.append(cursor.isoformat())
            cursor += timedelta(minutes=1)
        current_minute_result = self._get_active_single(
            CurrentBarRequest(request.codes, "1m", 1, request.adjust, request.effective_now, request.derivation_scope)
        )
        if len(current_minute_result.items) != 1:
            raise LiveBarDataIncomplete("current 30m Bar has no committed current 1m input")
        current_item = current_minute_result.items[0]
        finalized = self._elapsed_minute_reader.read_finalized(request.codes[0], tuple(expected_starts[:-1]))
        minute_bars = finalized + [current_item.model_dump()]
        known_starts = {str(item.get("interval_start", "")) for item in minute_bars}
        missing = [start for start in expected_starts if start not in known_starts]
        if missing:
            raise LiveBarDataIncomplete(f"current 30m Bar has unexplained elapsed minutes: {','.join(missing)}")
        if self._current_period_deriver is not None:
            derived = self._current_period_deriver(request.codes[0], expected_starts, minute_bars)
            provenance = {"package_id": "injected", "instance_id": "injected"}
        else:
            if len(minute_bars) != len(expected_starts):
                raise LiveBarDataIncomplete("unexpected number of source minutes")
            for index, row in enumerate(minute_bars):
                try:
                    for venue in ("market", "stock_market", "exchange"):
                        if scoped_stock_code(row.get("code"), row.get(venue, "")) != request.codes[0]:
                            raise ValueError("mismatched stock")
                except ValueError as exc:
                    raise LiveBarDataIncomplete("invalid source minute identity") from exc
                if (
                    row.get("interval_start") != expected_starts[index] or row.get("freq") != "1m"
                    or row.get("is_final") is not (index < len(minute_bars) - 1)
                    or not isinstance(row.get("observation_version"), str) or not row["observation_version"].strip()
                ):
                    raise LiveBarDataIncomplete("invalid source minute order, finality or version")
            derived, provenance = _dispatch_30m(request.derivation_scope, request.codes[0], expected_starts, minute_bars)
        try:
            observation_material = json.dumps(
                [provenance, expected_starts, [row.get("observation_version") for row in minute_bars],
                 [derived[k] for k in ("open", "high", "low", "close", "volume", "amount")]],
                sort_keys=True, allow_nan=False,
            )
            observation_version = f"derived:{sha256(observation_material.encode('utf-8')).hexdigest()[:20]}"
            observed_at = current_item.observed_at
            item = CurrentStockQuoteItem(
                code=request.codes[0], trade_time=interval_start.isoformat(), freq="30m",
                open=float(derived["open"]), high=float(derived["high"]), low=float(derived["low"]), close=float(derived["close"]),
                volume=float(derived["volume"]), amount=float(derived["amount"]), adjust="none", is_suspended=False, is_st=False,
                interval_start=interval_start.isoformat(), interval_end=(interval_start + timedelta(minutes=30)).isoformat(),
                is_final=False, observed_at=observed_at, last_trade_at=current_item.last_trade_at,
                provider=provenance["package_id"], source_semantics="derived", observation_version=observation_version,
                freshness_ms=current_item.freshness_ms, degraded=current_item.degraded, market_status=current_item.market_status,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise LiveBarDataIncomplete(f"current 30m Bar derivation returned malformed OHLCVA: {exc}") from exc
        return CurrentStockQuotesQueryResult(
            items=[item],
            meta=CurrentStockQuotesMeta(total_rows=1, returned_rows=1, complete=True, truncated=False, effective_now=request.effective_now.isoformat(), historical_dataset_version=""),
            diagnostics=[*current_minute_result.diagnostics, provenance],
        )


_GATEWAY: CurrentBarGateway = QuoteMuxWorkerGateway()


def build_current_bar_request(
    *,
    code: str,
    codes: str,
    freq: str,
    count: int | None,
    adjust: str,
    trade_date: str,
    start_date: str,
    end_date: str,
    start_time: str,
    end_time: str,
    effective_now: datetime | None = None,
) -> CurrentBarRequest:
    if any((trade_date, start_date, end_date, start_time, end_time)):
        raise ValueError("datetime=now 不能与交易日期或时间范围参数组合")
    normalized_freq = require_quote_freq(freq)
    if normalized_freq not in {"1m", "30m"}:
        raise ValueError("datetime=now 当前仅支持 freq=1m 或 freq=30m")
    normalized_adjust = require_adjust(adjust)
    if normalized_adjust != "none":
        raise ValueError("datetime=now 当前仅支持 adjust=none")
    if count not in {None, 1}:
        raise ValueError("datetime=now 当前仅支持 count=1")
    raw_codes = ([code] if code.strip() else []) + split_csv(codes)
    if not raw_codes:
        raise HTTPException(status_code=400, detail="code 和 codes 至少需要传一个")
    if any(is_beijing_stock(value) for value in raw_codes):
        raise HTTPException(status_code=400, detail="当前股票范围仅支持沪深市场")
    normalized_codes = tuple(dict.fromkeys(_live_stock_identity(value)[1] for value in raw_codes))
    if len(normalized_codes) > 20:
        raise ValueError("datetime=now accepts at most 20 unique codes")
    allowlist_text = os.getenv("MHK_LIVE_ALLOWED_CODES", "600519,000001")
    allowlist: set[str] = set()
    for value in split_csv(allowlist_text):
        try:
            _, allowed_code = _live_stock_identity(value)
        except ValueError:
            continue
        allowlist.add(allowed_code)
    disallowed = [item for item in normalized_codes if item not in allowlist]
    if disallowed:
        raise ValueError(f"datetime=now code is outside the live allowlist: {','.join(disallowed)}")
    return CurrentBarRequest(
        codes=normalized_codes,
        freq=normalized_freq,
        count=count or 1,
        adjust=normalized_adjust,
        effective_now=(effective_now or datetime.now(tz=SHANGHAI)).astimezone(SHANGHAI),
    )


def get_current_quotes(request: CurrentBarRequest) -> CurrentStockQuotesQueryResult:
    """Delegate current-Bar retrieval to the internal live-ingest boundary."""
    return _GATEWAY.get_current_quotes(request)


def query_dataframe(
    query: str, params: tuple[object, ...] = (), *, optional_health: bool = False
) -> pd.DataFrame:
    if not optional_health:
        return _query_dataframe(query, params)
    # Optional staging failures must not trigger QuoteMux's shared cooldown.
    # Exhaust the single-row aggregate to release the cursor before returning.
    try:
        rows = [row for batch in stream_query_batches(query, params, batch_size=1) for row in batch]
        return pd.DataFrame(rows)
    except Exception:
        return pd.DataFrame()


def get_current_bar_health() -> dict[str, object]:
    """Operational state for mutable current Bars, intentionally separate from historical publication."""
    try:
        EnvironmentClockHealth().assert_healthy()
        clock: dict[str, object] = {"status": "healthy"}
    except LiveClockUnhealthy as exc:
        clock = {"status": "unhealthy", "detail": str(exc)}
    frame = query_dataframe(
        """
        select count(*) filter (where state='staged')::int as staged_count,
               count(*) filter (where state='staged' and interval_start +
                   (case freq when '30m' then interval '30 minutes' else interval '1 minute' end) + interval '7 seconds' < now())::int as overdue_staged_count,
               min(interval_start) filter (where state='staged' and interval_start +
                   (case freq when '30m' then interval '30 minutes' else interval '1 minute' end) + interval '7 seconds' < now()) as oldest_overdue_interval,
               max(selected_at) as last_selected_at,
               count(*) filter (where state='failed')::int as failed_count,
               count(*) filter (where freq='1m' and state='staged')::int as staged_1m_count,
               count(*) filter (where freq='30m' and state='staged')::int as staged_30m_count,
               count(*) filter (where freq='1m' and state='failed')::int as failed_1m_count,
               count(*) filter (where freq='30m' and state='failed')::int as failed_30m_count,
               max(selected_at) filter (where freq='1m') as last_selected_1m_at,
               max(selected_at) filter (where freq='30m') as last_selected_30m_at
        from live.stock_bar_selected
        """,
        optional_health=True,
    )
    if frame.empty:
        return {
            "status": "unhealthy", "capabilities": ["1m", "30m"], "clock": clock,
            "current_period_policy": _period_policy(),
            "worker": {"status": "unknown"}, "providers": {"primary": "mootdx", "fallback": "opentdx", "validator": "efinance"},
            "finalizer": {"status": "unknown"}, "detail": "live staging state is unavailable",
        }
    row = frame.iloc[0]
    staged_count = int(row.get("staged_count", 0) or 0)
    overdue_staged_count = int(row.get("overdue_staged_count", 0) or 0)
    failed_count = int(row.get("failed_count", 0) or 0)
    status = "unhealthy" if clock["status"] == "unhealthy" else "warning" if overdue_staged_count or failed_count else "healthy"
    return {
        "status": status,
        "capabilities": ["1m", "30m"],
        "clock": clock,
        "worker": {"status": "configured", "deadline_seconds": _live_ingest_deadline_seconds()},
        "providers": {"primary": "mootdx", "fallback": "opentdx", "validator": "efinance"},
        "current_period_policy": _period_policy(),
        "last_successful_observation": "" if row.get("last_selected_at") is None else str(row["last_selected_at"]),
        "periods": {
            "1m": {"staged_count": int(row.get("staged_1m_count", 0) or 0), "failed_count": int(row.get("failed_1m_count", 0) or 0), "last_selected_at": "" if row.get("last_selected_1m_at") is None else str(row["last_selected_1m_at"])},
            "30m": {"staged_count": int(row.get("staged_30m_count", 0) or 0), "failed_count": int(row.get("failed_30m_count", 0) or 0), "last_selected_at": "" if row.get("last_selected_30m_at") is None else str(row["last_selected_30m_at"])},
        },
        "finalizer": {
            "status": "backlog" if overdue_staged_count else "ready",
            "staged_count": staged_count,
            "overdue_staged_count": overdue_staged_count,
            "oldest_overdue_interval": "" if row.get("oldest_overdue_interval") is None else str(row["oldest_overdue_interval"]),
            "failed_count": failed_count,
        },
    }
