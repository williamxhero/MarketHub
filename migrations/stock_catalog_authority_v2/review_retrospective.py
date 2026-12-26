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
from html.parser import HTMLParser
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


class _Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _notice_text(payload, locator):
    if payload.startswith(b"%PDF"):
        match = re.search(
            r"PDF (?:p\. *|page |第)([0-9]+)(?:-([0-9]+))?(?:页|\s|$)", locator
        )
        if not match:
            return [], "unsupported PDF locator"
        try:
            import pymupdf
        except ImportError:
            return [], "PyMuPDF unavailable"
        first, last = int(match[1]), int(match[2] or match[1])
        try:
            with pymupdf.open(stream=payload, filetype="pdf") as doc:
                if not 1 <= first <= last <= doc.page_count or last - first > 2:
                    return [], "invalid PDF page range"
                pages = [(n, doc[n - 1].get_text()) for n in range(first, last + 1)]
                if first > 1 and first <= 3:
                    pages.append((1, doc[0].get_text()))
                return pages, None
        except (RuntimeError, ValueError, pymupdf.FileDataError):
            return [], "unreadable PDF"
    if "HTML" not in locator and not locator.startswith("page text /"):
        return [], "unsupported notice locator"
    for codec in ("utf-8-sig", "gb18030"):
        try:
            html = payload.decode(codec)
        except UnicodeError:
            continue
        parser = _Body()
        parser.feed(html)
        parser.close()
        return [(None, "".join(parser.parts))], None
    return [], "unknown notice encoding"


def _compact(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace(
        "終止", "终止"
    )


def _delisting_match(text, locator, code, name, end, header=""):
    text, locator = map(_compact, (text, locator))
    day = date.fromisoformat(end)
    stamp = (
        rf"(?<!\d){day.year}(?:年|[-./])0?{day.month}(?:月|[-./])0?{day.day}(?!\d)日?"
    )
    label = _compact(name)
    if set(re.findall(r"(?<!\d)\d{6}(?!\d)", locator)) - {code}:
        return None
    if not re.search(stamp, locator):
        # Exchange annual chronicles omit the year within individual entries.
        if not text.startswith(f"{day.year}年深圳证券交易所大事记"):
            return None
        short = rf"(?<![0-9年]){day.month}月{day.day}日"
        for entry in text.split("▲"):
            if (
                len(label) >= 3
                and label in entry
                and label in locator
                and re.search(short, locator)
                and re.search(
                    re.escape(label) + r"(?:股票)?自" + short + "起终止上市", entry
                )
                and entry.count("终止上市的决定") == 1
            ):
                return "chronicle-name"
        return None
    identity = rf"(?<!\d){code}(?!\d)"
    # Extracted yearbook cells run together. Require the exact row identity,
    # effective-date column and the next row or section boundary.
    table = text.partition(f"{day.year}年终止上市的公司")[2]
    if table and code in locator and end in locator:
        boundary = rf"(?=$|[^0-9]|{day.year}年|[0-9]{{0,3}}[69][0-9]{{5}}(?![0-9]))"
        effective = rf"{day.year}-0?{day.month}-0?{day.day}{boundary}"
        chinese = rf"{day.year}年0?{day.month}月0?{day.day}日"
        prefix = code + re.escape(label)
        if re.search(prefix + r"\d{4}-\d{1,2}-\d{1,2}" + effective, table):
            return "table-code-date"
        if "终止上市实施起始日" in table[:100]:
            if re.search(prefix + r"\d{4}年\d{1,2}月\d{1,2}日" + chinese, table):
                return "table-code-date"
            if "公告刊登日" not in table[:100] and re.search(prefix + effective, table):
                return "table-code-date"
    # A transfer agent may give a separate registration code in the same
    # sentence. Bind the date directly to the original A-share identity.
    if code.startswith("6") and code in locator and len(label) >= 3 and re.search(
        rf"A股\(证券简称:{re.escape(label)},证券代码:{code},确权证券代码:4\d{{5}}\)"
        rf"于{stamp}在上交所摘牌并终止上市", text
    ):
        return "registration-notice"
    # PDF extraction joins the stock code to the next numbered field.
    # Require both the preceding name and the exact numbered date fields.
    if code in locator and len(label) >= 3 and re.search(
        rf"证券简称:{re.escape(label)}3、证券代码:{code}4、终止上市决定日期:"
        rf"\d{{4}}年\d{{1,2}}月\d{{1,2}}日5、摘牌日期:{stamp}", text
    ):
        return "numbered-notice"
    action = r"(?:摘牌|终止(?:其股票在本所|在上海证券交易所挂牌|在上海证券交易所)?上市)"
    clause = rf"(?:{stamp}(?:起|被|于|在|对|公司|其|股票|上海证券交易所|深圳证券交易所|上交所|予以|於|深交所){{0,8}}{action}|(?:摘牌日期?|终止上市的?日期|终止上市暨摘牌日)[:为自]*{stamp})"
    for match in re.finditer(clause, text):
        context = text[max(0, match.start() - 160) : match.end() + 60]
        if re.search(
            r"预计|拟于|可能|暂缓|取消|推迟|延期|决定日期|决定日|不予",
            text[max(0, match.start() - 12) : match.end()],
        ):
            continue
        nearby = set(re.findall(r"(?<!\d)\d{6}(?!\d)", context))
        if nearby - {code}:
            continue
        if re.search(identity, context):
            return "nearby-code"
        if len(label) >= 3 and label in context and label in locator:
            return "nearby-name"
        for heading in (text[:600], _compact(header)[:600]):
            identifiers = re.findall(
                r"(?:证券代码|股票代码|證券代碼)[:]?([0-9]{6})(?!\d)", heading
            )
            if set(identifiers) == {code} and not re.search(
                r"(?:证券代码|股票代码|證券代碼)[:]?" + rf"(?!{code})\d{{6}}", text
            ):
                return "notice-header"
    return None


def _review_delisting(root, group, code, name, end):
    # The first binding is the termination notice. Listing corroboration and
    # last-trade references must never substitute for the effective date.
    symbol, _, locator, pin, relative = group[0]
    result = {"symbol": symbol, "sha256": pin, "locator": locator}
    path = local(root, relative)
    pages, error = _notice_text(
        lifecycle._pinned_bytes(path, pin, expected_size=path.stat().st_size), locator
    )
    header = pages.pop()[1] if pages and pages[0][0] != 1 and pages[-1][0] == 1 else ""
    for page, text in pages:
        method = _delisting_match(text, locator, code, name, end, header)
        if method:
            return dict(result, match=method, page=page)
    return dict(result, gap=error or "issuer and effective date not resolved together")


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
    delistings = []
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
            delistings.append(_review_delisting(archive_root, group, code, name, end))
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
        "delisting_notice_checks": delistings,
        "delisting_notice_counts": Counter(
            r.get("match", "unresolved") for r in delistings
        ),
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
