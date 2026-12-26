"""Build an offline dated roster from retained L/D source tables and raw quote records.

The outcome is a retrospective research candidate. Missing suspension-of-listing
coverage remains unknown even when every trading halt has been reconciled.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import re
import stat
import unicodedata
import zlib
from collections import Counter
from datetime import date
from hashlib import file_digest
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import lifecycle_review as lifecycle


def require(condition, message):
    if not condition:
        raise lifecycle.EvidenceError(message)


def local(root, relative):
    name = Path(lifecycle._text(relative, "relative path"))
    require(not name.anchor and ".." not in name.parts, "invalid evidence path")
    path = root / name
    require(
        path.resolve(strict=True).is_relative_to(root)
        and stat.S_ISREG(path.lstat().st_mode),
        f"nonlocal or nonregular evidence: {name}",
    )
    return path


def table(root, ref, header):
    lifecycle._members(ref, {"file", "sha256"}, "source table")
    data = lifecycle._pinned_bytes(
        local(root, lifecycle._text(ref["file"], "table path")),
        lifecycle._digest(ref["sha256"], "table"),
    )
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    require(next(reader, None) == header, "source table header mismatch")
    rows = list(reader)
    require(all(len(row) == len(header) for row in rows), "invalid source table width")
    return rows


def name_key(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def review(root: Path, manifest: dict, target: date) -> dict:
    root = root.resolve(strict=True)
    lifecycle._members(
        manifest,
        {"format", "target_trade_date", "candidates", "references", "trading_roster"},
        "retrospective manifest",
    )
    require(
        manifest["format"] == "markethub-retrospective-ld-v1"
        and manifest["target_trade_date"] == target.isoformat(),
        "manifest target or format mismatch",
    )
    candidates = table(
        root,
        manifest["candidates"],
        [
            "市场",
            "代码",
            "候选分区",
            "候选简称",
            "上市日对照",
            "摘牌日",
            "上市日来源",
            "交易状态",
            "定位表起始行",
            "定位表结束行",
        ],
    )
    refs = table(
        root,
        manifest["references"],
        ["代码", "分区", "原件定位", "SHA256", "原件路径相对于shsz-20261211"],
    )
    archive_root = (
        local(root, manifest["references"]["file"]).resolve(strict=True).parent.parent
    )
    require(archive_root.is_relative_to(root), "reference base outside evidence root")
    originals = {}
    for _, _, locator, pin, relative in refs:
        lifecycle._text(locator, "original locator")
        lifecycle._digest(pin, "original")
        if relative in originals:
            require(originals[relative] == pin, "one original has conflicting digests")
            continue
        with local(archive_root, relative).open("rb") as stream:
            require(
                file_digest(stream, "sha256").hexdigest() == pin,
                f"original mismatch: {relative}",
            )
        originals[relative] = pin

    def source(pattern):
        paths = {r[4] for r in refs if re.match(pattern, r[2])}
        require(len(paths) == 1, f"expected a single source for {pattern}")
        path = paths.pop()
        return lifecycle._pinned_bytes(local(archive_root, path), originals[path])

    day = target.strftime("%y%m%d")
    with ZipFile(io.BytesIO(source(r"(?:sh|sz)[0-9]{6}\.cod "))) as archive:
        quotes = {}
        for venue in ("sh", "sz"):
            member = f"{venue}{day}.cod"
            require(
                archive.namelist().count(member) == 1
                and archive.getinfo(member).file_size <= 32 << 20,
                f"missing, duplicated or oversized quote member: {member}",
            )
            quotes[venue] = archive.read(member)
    with gzip.GzipFile(
        fileobj=io.BytesIO(source("SuperMind CSV row index "))
    ) as stream:
        raw = stream.read((32 << 20) + 1)
    require(len(raw) <= 32 << 20, "oversized listing reference")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    require(
        reader.fieldnames
        and len(set(reader.fieldnames)) == len(reader.fieldnames)
        and {"symbol", "display_name", "listed_date"} <= set(reader.fieldnames),
        "invalid vendor header",
    )
    vendor = list(reader)
    roster = lifecycle._members(
        manifest["trading_roster"], {"file", "sha256"}, "trading roster"
    )
    trades = lifecycle._read_pinned(
        local(root, lifecycle._text(roster["file"], "roster path")),
        lifecycle._digest(roster["sha256"], "roster"),
    )
    traded = set()
    for row in lifecycle._list(trades, "trading roster"):
        require(
            isinstance(row, dict)
            and row.get("trade_date") == target.isoformat()
            and row.get("market") in lifecycle.MARKETS,
            "trading roster scope mismatch",
        )
        key = row["market"], lifecycle._code(row.get("code"), row["market"])
        require(key not in traded, "duplicate trading key")
        traded.add(key)

    members, differences, ranges = [], [], []
    listed, halted, codes = set(), set(), set()
    cursor = 2
    for market, symbol, status, name, start, end, _, trading, first, last in candidates:
        require(
            market in lifecycle.MARKETS and status in ("L", "D"),
            "invalid candidate scope",
        )
        venue = "sh" if market == "SHSE" else "sz"
        code = lifecycle._code(symbol[:6], market)
        require(
            symbol == code + "." + venue.upper() and code not in codes,
            f"invalid or duplicate {symbol}",
        )
        codes.add(code)
        name = lifecycle._security_name(name, code)
        require(
            lifecycle._day(start, "listing date") <= target, f"future listing: {symbol}"
        )
        require(
            int(first) == cursor <= int(last) <= len(refs) + 1,
            f"invalid reference range: {symbol}",
        )
        group = refs[cursor - 2 : int(last) - 1]
        cursor = int(last) + 1
        require(
            all(r[:2] == [symbol, status] for r in group),
            f"foreign source reference: {symbol}",
        )
        ranges.append([market, code, int(first), int(last)])
        members.append(
            {
                "market": market,
                "code": code,
                "status": status,
                "name": name,
                "listed_date": start,
                "delisted_date": end or None,
            }
        )
        if status == "D":
            require(
                trading == "已摘牌"
                and start
                <= lifecycle._day(end, "delisting date").isoformat()
                <= target.isoformat(),
                f"invalid termination: {symbol}",
            )
            continue
        require(
            not end and trading in ("停牌", "有成交"),
            f"invalid listed trading status: {symbol}",
        )
        listed.add((market, code))
        if trading == "停牌":
            halted.add((market, code))
        locations = [r[2] for r in group if ".cod name byte offset " in r[2]]
        indices = [r[2] for r in group if r[2].startswith("SuperMind CSV row index ")]
        require(
            len(locations) == len(indices) == 1,
            f"missing or ambiguous source locator: {symbol}",
        )
        match = re.fullmatch(
            rf"{venue}{day}\.cod name byte offset ([0-9]+) {code} 行情显示 (.+)",
            locations[0],
        )
        require(match, f"invalid quote locator: {symbol}")
        offset, data = int(match[1]), quotes[venue]
        require(
            40 <= offset <= len(data) - 32
            and offset % 150 == 40
            and data[offset - 40 : offset - 34] == code.encode(),
            f"wrong quote record: {symbol}",
        )
        shown = data[offset : offset + 32].split(b"\0")[0].decode("gbk").strip()
        require(shown == match[2], f"quote text mismatch: {symbol}")
        index = re.fullmatch(
            r"SuperMind CSV row index ([0-9]+) \(zero based, header excluded\) "
            + re.escape(symbol)
            + " listed_date "
            + re.escape(start)
            + " 仅交叉核对",
            indices[0],
        )
        require(index and int(index[1]) < len(vendor), f"invalid CSV locator: {symbol}")
        row = vendor[int(index[1])]
        require(
            None not in row
            and row["display_name"]
            and row["symbol"] == symbol
            and row["listed_date"] == start,
            f"listing source mismatch: {symbol}",
        )
        if shown != name or row["display_name"] != name:
            differences.append(
                {
                    "symbol": symbol,
                    "candidate": name,
                    "quote": shown,
                    "vendor": row["display_name"],
                    "vendor_typography_only": name != row["display_name"]
                    and name_key(name) == name_key(row["display_name"]),
                }
            )
    require(
        cursor == len(refs) + 2 and {m for m, _ in listed} == set(lifecycle.MARKETS),
        "unbound references or missing listed market",
    )
    require(
        listed - halted == traded,
        "trading roster differs from listed population minus reported halts",
    )
    members.sort(key=lambda row: (row["market"], row["code"]))
    return {
        "decision": "retrospective-candidate",
        "target_trade_date": target.isoformat(),
        "membership": members,
        "membership_sha256": lifecycle._canonical_sha256(members),
        "roster_sha256": lifecycle._canonical_sha256(sorted(listed)),
        "unpriced_listed_securities": sorted(halted),
        "counts": Counter(f"{r['market']}_{r['status']}" for r in members),
        "trading_keys": len(traded),
        "name_differences": differences,
        "references": len(refs),
        "original_files": len(originals),
        "source_tables": manifest,
        "source_row_ranges": ranges,
        "production_admission": False,
        "production_write": False,
        "limitations": [
            "P partition and cutoff coverage unknown",
            "D entries are source-indexed candidates",
            "trading halt labels reconciled to roster only",
            "name differences retained",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--target-trade-date", required=True, type=date.fromisoformat)
    parser.add_argument("--evidence-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        pin = lifecycle._digest(args.manifest_sha256, "manifest")
        result = review(
            args.evidence_root,
            lifecycle._read_pinned(args.manifest, pin),
            args.target_trade_date,
        )
        result["manifest_sha256"] = pin
    except (
        ValueError,
        OSError,
        BadZipFile,
        EOFError,
        KeyError,
        csv.Error,
        zlib.error,
        RuntimeError,
    ) as exc:
        print(
            json.dumps(
                {"decision": "no-go", "reason": str(exc), "production_admission": False}
            )
        )
        return lifecycle.NO_GO
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
