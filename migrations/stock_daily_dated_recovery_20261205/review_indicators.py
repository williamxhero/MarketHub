"""Review the 2026-11-19 indicator candidates without requiring complete dividend data."""
import argparse
import csv
from decimal import Decimal
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "maintenance"))
import backfill_source_approval as checks

SUPPLEMENT = "ed55751c373182ccda7f8e92cc67b3cf217f3075d7be030b857e77358080c945"
UNITS = checks.STAGE_UNITS["market_indicators"]


def pinned(path, digest):
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"unexpected archive digest for {path.name}")
    return data


def records(data):
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode("utf8"), newline=""), strict=True))


def supplement_by_symbol(data, symbols):
    observations = json.loads(gzip.decompress(data), object_pairs_hook=checks.unique_json_keys,
                              parse_float=Decimal)
    result = {}
    for i, row in enumerate(observations):
        symbol = row["股票代码"]
        if symbol not in symbols:
            continue
        if symbol in result:
            raise ValueError(f"duplicate supplemental observation for {symbol}")
        result[symbol] = (i, row)
    if result.keys() != symbols:
        raise ValueError("missing supplemental observation")
    return result


def check_supplement(row, quote, replay):
    if (Decimal(row["收盘价:不复权"]) != Decimal(quote["close"])
            or Decimal(row["成交量"]) != Decimal(quote["volume"])):
        raise ValueError("undated supplemental observation differs from dated quote")
    free = Decimal(row["自由流通股"])
    if not 0 < free <= Decimal(replay["float_share"]) * 10000 or free != free.to_integral_value():
        raise ValueError("invalid free float share count")
    return format(free / 10000, ".4f")


def review(args):
    from quotemux_packages.supermind_archive import review as replay

    prices = pinned(args.quotes, checks.SUPERMIND_INPUTS["quote"])
    capital = pinned(args.valuations, checks.SUPERMIND_INPUTS["valuation"])
    result = replay(prices, capital)
    if (result["sha256"] != checks.SUPERMIND_CALCULATION_SHA256
            or sha256(result["csv"]).hexdigest() != checks.SUPERMIND_CALCULATION_SHA256
            or result["scope_sha256"] != checks.TARGET_STOCK_UNIVERSE_SHA256
            or result["algorithm"] != checks.SUPERMIND_ALGORITHM):
        raise ValueError("wrong dated indicator calculation")
    quotes, valuations = records(prices), records(capital)
    rows = list(csv.DictReader(io.StringIO(result["csv"].decode("ascii"))))
    symbols = {r["symbol"] for r in rows}
    supplement = supplement_by_symbol(pinned(args.supplement, SUPPLEMENT), symbols)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=["code", "market", "trade_date", *UNITS], lineterminator="\n")
    writer.writeheader()
    missing = {f: 0 for f in UNITS}
    conflicts = {}
    origins = {}
    for r in rows:
        symbol = r.pop("symbol")
        refs = result["origins"][symbol]
        q, v = quotes[refs["quote"]], valuations[refs["valuation"]]
        if (q["symbol"] != symbol or v["valuation_symbol"] != symbol
                or not q["quote_date"] == v["valuation_date"] == r["trade_date"] == checks.TARGET_TRADE_DATE):
            raise ValueError("source row identity differs from dated replay")
        i, observation = supplement[symbol]
        origins[symbol] = {**refs, "supplement": i}
        r["free_share"] = check_supplement(observation, q, r)
        for field, column in (("dv_ratio", "valuation_dividend_rate"),
                              ("dv_ttm", "valuation_dividend_rate_12_months")):
            r[field] = v[column]
            if not r[field]:
                missing[field] += 1
            elif not Decimal(r[field]).is_finite() or Decimal(r[field]) < 0:
                raise ValueError(f"invalid dividend observation for {symbol}")
        for field, column in (("total_share", "总股本"), ("float_share", "流通a股")):
            alternate = Decimal(observation[column]) / 10000
            if alternate != Decimal(r[field]):
                conflicts.setdefault(symbol, {})[field] = [r[field], str(alternate)]
        writer.writerow(dict(r, code=symbol[:6], market={"SH": "SHSE", "SZ": "SZSE"}[symbol[-2:]]))

    payload = output.getvalue().encode("ascii")
    index = json.dumps(origins, sort_keys=True, separators=(",", ":")).encode()
    report = dict(format="markethub-indicator-candidate-review-v1", review_mode="automated",
                  decision="candidate-verified", production_admission=False, source_published_at=None,
                  trade_date=checks.TARGET_TRADE_DATE, units=UNITS, rows=len(rows), missing=missing,
                  inputs={**checks.SUPERMIND_INPUTS, "supplement": SUPPLEMENT},
                  candidate_sha256=sha256(payload).hexdigest(), origins_sha256=sha256(index).hexdigest(),
                  calculation_sha256=result["sha256"], algorithm=result["algorithm"],
                  derived_fields=["total_mv", "float_mv", "turnover_rate"],
                  free_share_source="iWencai 自由流通股, undated row matched by symbol, close and volume",
                  dividend_source="SuperMind valuation_dividend_rate / valuation_dividend_rate_12_months",
                  null_encoding="empty CSV cell", source_differences=result["differences"],
                  share_conflicts_replay_then_supplement=conflicts)
    args.output.mkdir(exist_ok=False)
    (args.output / "candidate.csv").write_bytes(payload)
    (args.output / "origins.json").write_bytes(index)
    (args.output / "review.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("quotes", "valuations", "supplement", "output"):
        parser.add_argument("--" + option, required=True, type=Path)
    receipt = review(parser.parse_args())
    print(json.dumps({k: receipt[k] for k in ("decision", "rows", "missing", "candidate_sha256")}))
