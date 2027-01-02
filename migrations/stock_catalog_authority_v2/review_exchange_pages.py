"""Replay a retained exchange page candidate against the original SSE/SZSE JSON."""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import date
from html import unescape
from pathlib import Path

import lifecycle_review as lr
import review_retrospective as retrospective
from review_retrospective import local, require


def _empty_szse_suspension(data, page):
    """Check the retained empty probe format, without inferring cutoff coverage."""
    # A termination query returns an empty suspension tab too. Its populated
    # sibling distinguishes it from the retained suspension probe.
    expected = {"tab1": ("暂停上市", "ztrq"), "tab2": ("终止上市", "zzrq")}
    tabs = lr._list(data, "SZSE suspension response")
    require(page == 1 and len(tabs) == 2, "expected both SZSE suspension probe tabs")
    positions = {}
    for index, tab in enumerate(tabs):
        require(
            isinstance(tab, dict)
            and tab.get("error", True) is None
            and tab.get("data") == []
            and isinstance(tab.get("metadata"), dict),
            "expected an empty, successful SZSE suspension probe",
        )
        meta = tab["metadata"]
        key = meta.get("tabkey")
        require(
            isinstance(key, str) and key in expected and key not in positions,
            "unexpected or duplicate SZSE suspension probe tab",
        )
        name, date_field = expected[key]
        columns = meta.get("cols")
        require(
            meta.get("catalogid") == "1793_ssgs"
            and meta.get("name") == name
            and isinstance(columns, dict)
            and set(columns) == {"zqdm", "zqjc", "ssrq", date_field},
            "unexpected SZSE suspension probe schema",
        )
        pagination = {"pageno": 1, "pagesize": 20, "pagecount": 0, "recordcount": 0}
        require(
            all(type(meta.get(k)) is int and meta[k] == v for k, v in pagination.items()),
            "invalid SZSE suspension probe pagination",
        )
        positions[key] = index
    return [], f"/{positions['tab1']}/data", 0, 1


def _empty_sse_suspension(data, page):
    """Check the retained empty SSE probe without inferring cutoff coverage."""
    require(
        isinstance(data, dict)
        and data.get("sqlId") == "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L"
        and data.get("actionErrors") == []
        and data.get("actionMessages") == []
        and data.get("fieldErrors") == {}
        and data.get("isPagination") == "true"
        and data.get("result") == []
        and isinstance(data.get("pageHelp"), dict)
        and data["pageHelp"].get("data") == [],
        "expected an empty, successful SSE suspension probe",
    )
    meta = data["pageHelp"]
    pagination = {
        "beginPage": 1, "endPage": 1, "pageNo": 1, "pageCount": 0,
        "pageSize": 1, "pageSizeWithOutLimit": 1, "total": 0,
    }
    require(
        type(page) is int and page == 1
        and all(type(meta.get(k)) is int and meta[k] == v for k, v in pagination.items()),
        "invalid SSE suspension probe pagination",
    )
    return [], "/result", 0, 1


def page_rows(data, board, status, page):
    if board == "szse" and status == "P":
        return _empty_szse_suspension(data, page)
    if board in ("sse-1", "sse-8") and status == "P":
        return _empty_sse_suspension(data, page)
    if board.startswith("sse"):
        rows, meta = data["result"], data["pageHelp"]
        keys = ("total", "pageCount", "pageNo")
        size, pointer = 100, "/result"
        for row in rows:
            require(
                row["STOCK_TYPE"] == board[-1]
                and row["STATE_CODE"] in ({"2", "7"} if status == "L" else {"3"}),
                "unexpected SSE board or state",
            )
    else:
        tabkey = "tab2" if status == "D" else "tab1"
        ((index, tab),) = [
            (i, t) for i, t in enumerate(data) if t["metadata"]["tabkey"] == tabkey
        ]
        rows, meta = tab["data"], tab["metadata"]
        keys = ("recordcount", "pagecount", "pageno")
        size, pointer = 20, f"/{index}/data"
    total, pages, actual = (int(str(meta[k])) for k in keys)
    require(
        total >= 0
        and pages == (total + size - 1) // size
        and 1 <= page == actual <= max(1, pages)
        and len(lr._list(rows, "page rows")) == min(size, total - (page - 1) * size),
        f"invalid pagination for {board} {status} page {page}",
    )
    require(status != "P" or not rows, "nonempty P requires a separate status mapping")
    return rows, pointer, total, max(1, pages)


def normalize(raw, market, status, source, number, target, excluded):
    sh, live = market == "SHSE", status == "L"
    code = raw["A_STOCK_CODE" if sh else "agdm" if live else "zqdm"]
    if sh and code == "689009":
        excluded["SHSE CDR"] += 1
        return None
    if not sh and not live and re.fullmatch(r"200[0-9]{3}", code):
        excluded["SZSE B"] += 1
        return None
    lr._code(code, market)
    name = raw["SEC_NAME_CN" if sh else "agjc" if live else "zqjc"]
    if not sh and live:
        match = re.fullmatch(
            rf"<a href='http://www\.szse\.cn/certificate/individual/index\.html\?code={code}' "
            r"target='_blank'><u>([^<>]+)</u></a>",
            name,
        )
        require(match, f"invalid SZSE name link for {code}")
        name = unescape(match[1])
    start = date.fromisoformat(raw["LIST_DATE" if sh else "agssrq" if live else "ssrq"])
    end = None if live else date.fromisoformat(raw["DELIST_DATE" if sh else "zzrq"])
    require(start <= (end or target) <= target, f"date mismatch for {code}")
    row = {
        "market": market,
        "code": code,
        "status": status,
        "listed_date": start.isoformat(),
        "delisted_date": end and end.isoformat(),
        "source": source,
        "row_number": number,
        "instrument_type": "a_share_equity",
    }
    if sh and not live and name == "-":
        row.update(
            name=None, issuer_abbr_hint=raw["COMPANY_ABBR"], gap="security name missing"
        )
    else:
        require("<" not in name and ">" not in name, f"markup in name for {code}")
        row["name"] = lr._security_name(name, code)
    return row


def compare_membership(prior, rows, target):
    """Report differences without inferring an effective date from page ordering."""
    start = lr._day(prior["target_trade_date"], "prior date")
    require(start < target, "comparison requires an earlier trade date")
    previous = {(r["market"], r["code"]): r for r in prior["membership"]}
    current = {(r["market"], r["code"]): r for r in rows}
    require(
        len(previous) == len(prior["membership"]) and len(current) == len(rows),
        "duplicate comparison key",
    )
    notices = {n["symbol"]: n for n in prior["delisting_notice_checks"]}
    changes, conflicts, gaps, name_hints = [], [], [], []
    counts = Counter()
    for key in sorted(previous.keys() | current.keys()):
        old, new = previous.get(key), current.get(key)
        market, code = key
        symbol = code + (".SH" if market == "SHSE" else ".SZ")
        if new is None:
            gaps.append({"symbol": symbol, "reason": "missing from later pages"})
            continue
        if old is None:
            if new["listed_date"] > start.isoformat() and new["status"] == "L":
                changes.append(
                    {
                        "symbol": symbol,
                        "event": "listing",
                        "page_date": new["listed_date"],
                    }
                )
            else:
                gaps.append({"symbol": symbol, "reason": "unexplained addition"})
            continue
        if old["listed_date"] != new["listed_date"]:
            gaps.append(
                {
                    "symbol": symbol,
                    "reason": "listing date differs",
                    "prior": old["listed_date"],
                    "page": new["listed_date"],
                }
            )
            continue
        if (
            old["status"] == "L"
            and new["status"] == "D"
            and new["delisted_date"] > start.isoformat()
        ):
            changes.append(
                {
                    "symbol": symbol,
                    "event": "delisting",
                    "page_date": new["delisted_date"],
                    "prior_name": old["name"],
                }
            )
            continue
        if old["status"] != new["status"]:
            gaps.append(
                {"symbol": symbol, "reason": "inconsistent status or event date"}
            )
            continue
        if old["status"] == "D":
            notice = notices.get(symbol)
            if not notice or not notice.get("match") or "gap" in notice:
                gaps.append(
                    {"symbol": symbol, "reason": "termination evidence unresolved"}
                )
                continue
            if old["delisted_date"] != new["delisted_date"]:
                conflicts.append(
                    {
                        "symbol": symbol,
                        "notice_date": old["delisted_date"],
                        "page_date": new["delisted_date"],
                        "notice": notice,
                    }
                )
                continue
            if new["name"] is None:
                name_hints.append(
                    {
                        "symbol": symbol,
                        "prior_name": old["name"],
                        "notice": notice,
                        "delisted_date": old["delisted_date"],
                    }
                )
        counts[market + "_" + old["status"]] += 1
    return {
        "prior_trade_date": start.isoformat(),
        "prior_membership_sha256": prior["membership_sha256"],
        "same_status_and_dates": counts,
        "changes": changes,
        "date_conflicts": conflicts,
        "unresolved": gaps,
        "historical_name_candidates": name_hints,
        "prior_trading_keys": prior["trading_keys"],
        "prior_halts": prior["unpriced_listed_securities"],
    }


def review(directory, pin, target, *, prior=None):
    directory = directory.resolve(strict=True)
    manifest = lr._read_pinned(local(directory, "manifest.json"), pin)
    require(
        manifest["target_trade_date"] == target.isoformat()
        and manifest["formal_admission"] is False
        and manifest["production_write"] is False,
        "expected an offline candidate for the requested date",
    )
    sources = lr._read_pinned(
        local(directory, "sources.json"), manifest["source_index_sha256"]
    )
    groups = {(b, s): {} for b in ("sse-1", "sse-8", "szse") for s in "LPD"}
    expected, excluded, bindings, seen = defaultdict(list), Counter(), [], set()
    for source, info in sources.items():
        status, page = info["status"], info["page"]
        suffix = {"L": str(page), "D": f"D-{page}", "P": "P"}[status]
        (board,) = [
            b
            for b in ("sse-1", "sse-8", "szse")
            if Path(source).name == f"{b}-{suffix}.json"
        ]
        market = "SZSE" if board == "szse" else "SHSE"
        pages = groups[board, status]
        require(
            type(page) is int and page not in pages and market == info["market"], source
        )
        data = lr._read_pinned(local(directory.parent, source), info["sha256"])
        rows, pointer, total, count = page_rows(data, board, status, page)
        require(len(rows) == info["count"], source)
        pages[page] = total, count
        for i, raw in enumerate(rows):
            row = normalize(raw, market, status, source, i + 1, target, excluded)
            if row is None:
                continue
            code = row["code"]
            require(code not in seen, f"duplicate security {code}")
            seen.add(code)
            expected[f"{market}-{status}.json"].append(row)
            bindings.append(
                {
                    "code": code,
                    "sha256": info["sha256"],
                    "locator": f"{pointer}/{i}",
                    "row_sha256": lr._canonical_sha256(row),
                }
            )
    for group, pages in groups.items():
        require(
            1 in pages and len(set(pages.values())) == 1 and len(pages) == pages[1][1],
            f"incomplete or inconsistent pages for {group}",
        )
        require(group[1] != "L" or pages[1][0] > 0, f"empty listed board {group}")
    require(dict(excluded) == manifest["excluded"], "exclusions differ")
    files = {f"{m}-{s}.json" for m in ("SHSE", "SZSE") for s in "LPD"}
    require(files == manifest["partitions"].keys(), "missing or extra partition")
    missing, counts = [], {}
    for filename in sorted(files):
        meta = manifest["partitions"][filename]
        actual = lr._read_pinned(local(directory, filename), meta["sha256"])
        rows = expected[filename]
        gaps = [r["code"] for r in rows if r["name"] is None]
        require(
            len(rows) == meta["count"] and len(gaps) == meta["missing_names"], filename
        )
        require(
            Counter(map(lr._canonical_sha256, rows))
            == Counter(map(lr._canonical_sha256, actual)),
            f"candidate differs from raw rows in {filename}",
        )
        missing.extend(gaps)
        counts[filename] = len(rows)
    report = {
        "decision": "candidate-pages-verified",
        "target_trade_date": target.isoformat(),
        "manifest_sha256": pin,
        "pages": len(sources),
        "counts": counts,
        "excluded": excluded,
        "missing_names": missing,
        "bindings": bindings,
        "production_admission": False,
        "production_write": False,
        "limitations": [
            "target cutoff and lifecycle continuity unverified",
            "empty P probes do not establish suspension-of-listing coverage",
            "transfers unverified",
            *manifest["limitations"],
        ],
    }

    if prior is not None:
        report["comparison"] = compare_membership(
            prior, [r for part in expected.values() for r in part], target
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--target-trade-date", required=True, type=date.fromisoformat)
    parser.add_argument("--prior-manifest", type=Path)
    parser.add_argument("--prior-manifest-sha256")
    parser.add_argument("--prior-root", type=Path)
    args = parser.parse_args()
    try:
        prior = None
        options = (args.prior_manifest, args.prior_manifest_sha256, args.prior_root)
        if any(x is not None for x in options):
            require(
                all(options),
                "prior comparison requires manifest, digest and evidence root",
            )
            manifest = lr._read_pinned(
                args.prior_manifest,
                lr._digest(args.prior_manifest_sha256, "prior manifest"),
            )
            prior = retrospective.review(
                args.prior_root,
                manifest,
                lr._day(manifest["target_trade_date"], "prior date"),
            )
        result = review(
            args.candidate, args.manifest_sha256, args.target_trade_date, prior=prior
        )
        if prior is not None:
            result["comparison"]["prior_manifest_sha256"] = args.prior_manifest_sha256
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        IndexError,
        AttributeError,
        retrospective.BadZipFile,
        retrospective.csv.Error,
        retrospective.zlib.error,
        EOFError,
        RuntimeError,
    ) as exc:
        print(
            json.dumps(
                {"decision": "no-go", "reason": str(exc), "production_admission": False}
            )
        )
        raise SystemExit(lr.NO_GO)
    print(json.dumps(result, sort_keys=True))
