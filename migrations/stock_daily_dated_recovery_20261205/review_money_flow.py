"""Review the dated Phields money-flow candidate independently of indicator coverage.

Run under Linux with the local QuoteMux package installed. The pinned quote
readback has no date column, so only the exact dated export is accepted.
"""
import argparse
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "maintenance"))
import backfill_contracts as contracts
import backfill_phields as phields
import backfill_source_approval as checks

QUOTE_PIN = "d4444d9bb31183ddec5648e72faa5ada82446247eebc9144955e36f22f7a9560"
FIELDS = contracts.MONEY_FLOW_FIELDS


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def parse_rows(delivery, quotes):
    if sha256(quotes).hexdigest() != QUOTE_PIN:
        raise ValueError("wrong dated quote readback")
    baseline = {}
    for line in quotes.splitlines():
        quote = json.loads(line, object_pairs_hook=contracts.unique_json_keys)
        key = quote["code"], quote["market"]
        if key in baseline or quote["daily_present"] is not True or quote["is_suspended"] is not False:
            raise ValueError("unexpected dated trading key")
        baseline[key] = quote["amount"]
    reader = csv.reader(io.StringIO(delivery.decode("ascii"), newline=""), strict=True)
    if next(reader, None) != ["symbol", "trade_date", *FIELDS]:
        raise ValueError("unexpected money flow columns")
    rows = []
    for values in reader:
        if len(values) != 6 or values[1] != checks.TARGET_TRADE_DATE:
            raise ValueError("invalid dated money flow row")
        symbol = values[0]
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
            raise ValueError("invalid money flow symbol")
        code, market = symbol[:6], "SHSE" if symbol.endswith(".SH") else "SZSE"
        if (code, market) not in baseline:
            raise ValueError(f"duplicate or unknown trading key: {symbol}")
        if not all(re.fullmatch(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,2})?", v) for v in values[2:]):
            raise ValueError(f"expected exact yuan amounts: {symbol}")
        row = contracts.FileMoneyFlowRow(dict(
            code=code, market=market, trade_date=checks.APPROVED_DAY,
            **dict(zip(FIELDS, map(contracts.FileFloat, values[2:]), strict=True)),
        ))
        contracts.require_money_flow_within_turnover(
            checks.APPROVED_DAY, market, code, baseline.pop((code, market)), row,
        )
        restored = json.loads(encode(row), parse_float=contracts.FileFloat)
        if any(checks._normalized_number(restored, f) != row.amount(f) for f in FIELDS):
            raise ValueError(f"lossy money flow conversion: {symbol}")
        rows.append(row)
    if baseline or len(rows) != 5216:
        raise ValueError("incomplete money flow coverage")
    return rows


def review(args):
    delivery = args.delivery.read_bytes()
    rows = parse_rows(delivery, args.quotes.read_bytes())
    entry = dict(provider=checks.PHIELDS_PROVIDER, rows=rows,
                 raw_sha256=phields.OBJECTS["ticker_calendar.parquet"])
    payload = encode(entry)
    pin = sha256(payload).hexdigest()
    index = dict(format=checks.PHIELDS_INDEX, provider=entry["provider"], stage="money_flow",
                 effective_trade_date=checks.TARGET_TRADE_DATE, input_sha256=pin,
                 revision=phields.REVISION, algorithm=phields.ALGORITHM,
                 calculation_sha256=phields.CALCULATION_SHA256, objects=phields.OBJECTS,
                 rows={r["code"]: checks._canonical_sha256(r) for r in rows})
    data = encode(index)
    index_pin = sha256(data).hexdigest()
    with TemporaryDirectory(prefix="money-review-") as temp:
        root = Path(temp)
        for name, digest in phields.OBJECTS.items():
            path = args.calendar if name == "ticker_calendar.parquet" else args.shards / name
            if not path.is_file() or path.stat().st_size != phields.SIZES[digest]:
                raise ValueError(f"incorrect original size: {name}")
            shutil.copyfile(path, root / (digest + ".raw"))
        (root / (index_pin + ".index.json")).write_bytes(data)
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            checks._verify_index(fd, "money_flow", entry, pin, index_pin, phields.SIZES)
        finally:
            os.close(fd)
    receipt = dict(format="markethub-money-flow-candidate-review-v1", review_mode="automated",
                   decision="candidate-verified", derived=True, trade_date=checks.TARGET_TRADE_DATE,
                   provider=entry["provider"], algorithm=phields.ALGORITHM, rows=len(rows),
                   fields=FIELDS, unit="yuan", input_sha256=pin, original_index_sha256=index_pin,
                   delivery_sha256=sha256(delivery).hexdigest(), quote_readback_sha256=QUOTE_PIN,
                   source_published_at=None, production_admission=False)
    args.output.mkdir(exist_ok=False)
    (args.output / "candidate.json").write_bytes(payload)
    (args.output / (index_pin + ".index.json")).write_bytes(data)
    (args.output / "review.json").write_bytes(encode(receipt))
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("shards", "calendar", "delivery", "quotes", "output"):
        parser.add_argument("--" + option, required=True, type=Path)
    print(json.dumps(review(parser.parse_args())))
