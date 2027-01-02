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
        split = re.fullmatch(
            r"PDF page (\d+), identity on page (\d+) / (\d{6}) / (.+)", locator
        )
        if split:
            if int(split[2]) != int(split[1]) + 1:
                return [], "nonadjacent identity page"
            match = split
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
                if not split and first > 1 and first <= 3:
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
    other_codes = set(re.findall(r"(?<!\d)\d{6}(?!\d)", locator)) - {code}
    escaped = re.escape(label)
    if other_codes:
        # Old SZSE locators sometimes quote the entire A/B code field.
        if not (
            code.startswith("0")
            and other_codes == {"2" + code[1:]}
            and f"股票代码:{code}、2{code[1:]}" in locator
            and re.search(stamp, locator)
        ):
            return None
        if re.search(
            rf"股票种类:A股、B股股票简称:{escaped}、B股票代码:{code}、2{code[1:]}终止上市日期:{stamp}",
            text,
        ) or (
            label.endswith("A")
            and re.search(
                rf"终止上市股票\(A股、B股\)股票代码:{code}、2{code[1:]}股票简称:{escaped}、"
                rf"{re.escape(label[:-1])}B2、终止上市日期:自{stamp}起",
                text,
            )
        ):
            return "joint-exchange-notice"
        return None
    if not re.search(stamp, locator):
        # Exchange annual chronicles omit the year within individual entries.
        if not text.startswith(f"{day.year}年深圳证券交易所大事记"):
            return None
        short = rf"(?<![0-9年]){day.month}月{day.day}日"
        if code in locator and re.search(short, locator):
            stem = re.sub(r"^\*?(?:PT|ST)", "", label)
            if len(stem) >= 2 and re.search(
                rf"▲\d+日,作出关于[^。▲]{{0,12}}{re.escape(stem)}[^。▲]{{0,12}}股份有限公司股票终止上市的决定,公司股票自{short}起?终止上市。",
                text,
            ):
                return "chronicle-issuer"
        # Bind the effective date and issuer to one entry under one month.
        month = [
            "一",
            "二",
            "三",
            "四",
            "五",
            "六",
            "七",
            "八",
            "九",
            "十",
            "十一",
            "十二",
        ][day.month - 1]
        heading = rf"(?<![一二三四五六七八九十]){month}月(?=▲)"
        statement = re.search(r"([^。/▲,]{2,40}股份有限公司)终止上市。", locator)
        stem = re.sub(r"^\*?(?:PT|ST)", "", label)
        if (
            statement
            and len(stem) >= 2
            and stem in statement[1]
            and locator.startswith(code + "HTML正文" + month + "月▲/")
            and f"/▲{day.day}日," in locator
        ):
            sections = re.split(heading, text)
            if len(sections) == 2:
                section = re.split(r"[一二三四五六七八九十]{1,2}月(?=▲)", sections[1])[
                    0
                ]
                if re.search(
                    rf"▲{day.day}日,[^▲]*?。{re.escape(statement[0])}", section
                ):
                    return "chronicle-name"
        if (
            label.endswith("A")
            and len(label) >= 4
            and code in locator
            and re.search(short, locator)
            and f"同日,终止{label[:-1]}上市" in locator
            and re.search(
                rf"p{short},[^。]{{1,120}}。同日,终止{re.escape(label[:-1])}上市,", text
            )
        ):
            return "chronicle-same-day"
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
    issuer_header = text.startswith(f"{label}({code})_公司公告_") or (
        label.endswith("退市")
        and re.match(rf"^[^()]{{2,10}}\({code}\)_公司公告_", text)
    )
    if issuer_header and re.search(
        rf"(?:{stamp},公司股份被终止在上海证券交易所上市。|"
        rf"本公司股票将于{stamp}起终止在上海证券交易所上市交易。特此公告|"
        rf"本公司因[^。]{{1,50}}连续亏损,于{stamp}被深圳证券交易所终止上市。|"
        rf"深圳证券交易所于{stamp}对公司股票予以摘牌。公司股票被深交所终止上市|公司股票于{stamp}终止上市并摘牌,|公司于{stamp}被深圳证券交易所摘牌。|"
        rf"公司股票已于{stamp}起摘牌。公司股票终止上市后,)",
        text,
    ):
        return "issuer-report"
    if re.search(
        rf"于{stamp}起被深圳证券交易所终止上市,终止上市时流通股本为[\d.]+万股。在深圳证券交易所上市期间的股票简称:S?{escaped},股票代码:{code},",
        text,
    ):
        return "transfer-history"
    history = re.search(
        rf"上市交易,股票简称“([^”]+)”,代码{code}。[^；]{{0,450}}?上交所决定公司股票自{stamp}起终止上市。",
        text,
    )
    if history and f"/{history[1]}/" in locator:
        return "issuer-code-history"
    if code in locator and re.search(
        rf"终止上市股票种类:A股股票简称:S?{escaped}股票代码:{code}\d{{4}}年\d+月\d+日,上海证券交易所对([^,。]{{2,10}})作出了[^。]{{1,100}},\1从{stamp}起终止上市。",
        text,
    ):
        return "share-confirmation"
    if (
        code in locator
        and re.search(rf"{escaped}\({code}\)被[^。]{{1,30}}吸收合并", text)
        and re.search(
            rf"关于攀钢集团重庆钛业股份有限公司人民币普通股股票终止上市的决定攀钢集团重庆钛业股份有限公司:鉴于你公司已被攀枝花新钢钒股份有限公司吸收合并,[^。]{{1,180}}本所决定你公司人民币普通股\(以下简称“A股”\)股票自{stamp}起终止上市。",
            text,
        )
        and label == "攀渝钛业"
    ):
        return "merger-decision"
    # Extracted yearbook cells run together. Require the exact row identity,
    # effective-date column and the next row or section boundary.
    table = text.partition(f"{day.year}年终止上市的公司")[2]
    if (
        label in locator
        and len(label) >= 4
        and re.search(
            rf"{escaped}股份有限公司\(以下简称“{escaped}”\).*?自{stamp}起,本所依法终止{escaped}在本所上市交易。",
            text,
        )
    ):
        return "named-exchange-notice"
    if table and code in locator and end in locator:
        if (
            label.startswith("退市")
            and len(label) >= 4
            and re.fullmatch(
                rf"序号证券代码证券简称终止上市日期1{code}\.SH\*ST{re.escape(label[2:])}{day:%Y%m%d}",
                table,
            )
        ):
            return "table-code-date"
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
    if code in locator and len(label) >= 3:
        removed = text.partition(f"{day.year}年除牌的公司股票代码股票简称除牌日期")[2]
        if removed and re.search(
            rf"(?<!\d){code}{escaped}{day.year}-0?{day.month}-0?{day.day}"
            rf"(?=$|{day.year}年恢复上市的公司|[^0-9])",
            removed,
        ):
            return "table-code-date"
        # SZSE forms also put the code before the name. The following field
        # numbers delimit both the code and the decision date.
        # Before six-digit codes, SZSE printed paired four-digit A/B codes.
        if (
            code.startswith("00")
            and label.endswith("A")
            and re.search(
                rf"终止上市股票\(A、B股\)股票代码:{code[2:]}2{code[3:]}"
                rf"股票简称:{escaped}{re.escape(label[:-1])}B2、终止上市日期:自{stamp}起3、",
                text,
            )
        ):
            return "historical-share-pair"
        if re.search(
            rf"在深圳证券交易所挂牌上市交易\(证券代码{code}\),{stamp},"
            r"因公司\d{4}年\d{1,2}月\d{1,2}日至\d{4}年\d{1,2}月\d{1,2}日"
            r"期间连续二十个交易日的每日收盘价均低于1元,公司股票被深圳证券交易所终止上市,",
            text,
        ) and text.startswith(f"{label}({code})_公司公告_"):
            return "issuer-history"
        numbered = (
            rf"(?:2[、.]证券代码:{code}3[、.]证券简称:{escaped}|"
            rf"证券简称:{escaped}3[、.]证券代码:{code})"
            r"4[、.]终止上市决定日期:\d{4}年\d{1,2}月\d{1,2}日"
            rf"5[、.](?:终止上市及)?摘牌日期:{stamp}"
        )
        if re.search(numbered, text):
            return "numbered-notice"
        if code.startswith("0") and re.search(
            rf"\(1\)人民币普通股\(A股\),证券简称:{escaped},证券代码:{code}。"
            rf"\(2\)境内上市外资股\(B股\),证券简称:[^,]{{1,16}}B,证券代码:2{code[1:]}。"
            r"2、终止上市决定日期:\d{4}年\d{1,2}月\d{1,2}日。3、摘牌日期:" + stamp,
            text,
        ):
            return "joint-exchange-notice"
        if code.startswith("6"):
            # A correction supersedes the earlier date in the same circular.
            if "更改终止上市日期" in text:
                pair = re.search(
                    r"退市([^()]{1,10})\(上交所證券代碼:(6\d{5})\)\(「\1」\)及"
                    r"退市([^()]{1,10})\(上交所證券代碼:(6\d{5})\)\(「\3」\)"
                    r"將於\d{4}年\d{1,2}月\d{1,2}日於上海證券交易所\(「上交所」\)终止上市。"
                    r"請留意,上述交易所通告發出之後,接獲上交所通知\1及\3的终止上市日期會更改為"
                    + stamp
                    + r"。因此,由"
                    + stamp
                    + r"起,\1及\3將從中華通特別證券名單中移除",
                    text,
                )
                if pair and pair[2] != pair[4] and code in (pair[2], pair[4]):
                    return "corrected-joint-date"
                return None
            if re.search(
                rf"关于调整上证系列指数样本股的公告(?:{escaped}和[^,。]{{2,10}}|[^,。]{{2,10}}和{escaped})"
                rf"被[^,。]{{2,12}}吸收合并后将于{stamp}摘牌,",
                text,
            ) and re.search(
                rf"纳入删除股票代码股票名称股票代码股票名称.{{0,150}}?{code}{escaped}(?=\d{{6}}|新综指|上证)",
                text,
            ):
                return "merger-removal"
            if (
                re.search(
                    rf"证券种类:人民币普通股\(二\)证券简称:{escaped}\(三\)证券代码:{code}"
                    r"\(四\)终止上市决定日期:\d{4}年\d{1,2}月\d{1,2}日",
                    text,
                )
                and re.search(
                    rf"上交所将在{stamp}对公司股票予以摘牌,公司股票终止上市", text
                )
                and text.count("证券代码:") == 1
            ):
                return "ordinary-share-notice"
            transfer = re.match(
                r"^1?(.{2,32}股份有限公司)股票转让公告重要提示股票简称:[^()]{1,12}"
                rf"\(在上海证券交易所退市时的股票简称为“{escaped}”,证券代码为“{code}”\)股票代码:4\d{{5}}开始转让日:",
                text,
            )
            if transfer:
                issuer = re.escape(transfer[1])
                if re.search(
                    rf"{issuer}\(以下简称“([^”]{{2,12}})”\)(?:[^。]{{1,160}}。[^。]{{1,140}}。\1)?已于{stamp}起终止上市,",
                    text[:800],
                ):
                    return "transfer-issuer"
            # Bonds in the masthead are not other stock issuers.
            first = text[:1000]
            if (
                re.match(rf"^1?证券代码:{code}证券简称:{escaped}公告编[号码]:", first)
                and not re.search(rf"(?:证券|股票)代码:(?!{code})\d{{6}}", text)
                and re.search(
                    rf"(?:[●]公司股票将于{stamp}(?:终止上市暨摘牌|被上海证券交易所予以摘牌)"
                    rf"|[●]终止上市暨摘牌日为{stamp}。)",
                    first,
                )
            ):
                return "issuer-summary"
        if re.search(rf"证券代码:{code},证券简称:{escaped}\)", text) and re.search(
            rf"本所将在{stamp}对{escaped}股票予以摘牌,{escaped}股票终止上市", text
        ):
            return "named-exchange-notice"
        if re.search(
            rf"\(1\)证券种类:人民币普通股,证券简称:{escaped},证券代码:{code};"
            r"\(2\)证券种类:可转换公司债券,证券简称:[^,;]{1,20},证券代码:\d{6};"
            rf"2\.终止上市决定日期:\d{{4}}年\d{{1,2}}月\d{{1,2}}日3\.摘牌日期:{stamp}",
            text,
        ):
            return "numbered-notice"
        # Mixed notices can corroborate an A share only in an explicitly
        # identified A slot followed by one joint exchange action.
        if code.startswith("6") and re.search(
            rf"股票\((?:A股证券简称为“{escaped}”,证券代码为“{code}”;"
            rf"B股证券简称为“[^”]{{1,16}}”,证券代码为“900\d{{3}}”|"
            rf"证券简称为{escaped}、[^,]{{1,12}}B,证券代码为{code}、900\d{{3}})"
            r"\)已被本所决定终止上市,退市整理期于\d{4}年\d{1,2}月\d{1,2}日届满,"
            rf"本所于{stamp}对其予以摘牌",
            text,
        ):
            return "joint-exchange-notice"
        # A registration notice places the original A-share identity after
        # the termination clause. The next line may begin with a year.
        original = (
            r"上市股票种类:A股股票简称:([^:]{1,20})股票代码:(\d{6})(?=\d{4}年|\D|$)"
        )
        if (
            text.count("鉴于") == 1
            and re.findall(original, text) == [(label, code)]
            and re.search(
                rf"鉴于[^。]{{1,80}}已于{stamp}起终止(?:在上海证券交易所挂牌)?上市"
                rf".{{0,600}}?{original}",
                text,
            )
        ):
            return "original-share-notice"
    # A transfer agent may give a separate registration code in the same
    # sentence. Bind the date directly to the original A-share identity.
    if (
        code.startswith("6")
        and code in locator
        and len(label) >= 3
        and re.search(
            rf"A股\(证券简称:{re.escape(label)},证券代码:{code},确权证券代码:4\d{{5}}\)"
            rf"于{stamp}在上交所摘牌并终止上市",
            text,
        )
    ):
        return "registration-notice"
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


# The SSE yearbooks use the security abbreviation in the issuer directory
# and the legal name in the chronology. These aliases carry no event dates.
_YEARBOOK_ISSUERS = {
    "齐鲁石化": "中国石化齐鲁股份有限公司",
    "*ST精密": "陕西精密合金股份有限公司",
    "*ST花雕": "福建闽越花雕股份有限公司",
    "*ST华圣": "广东华圣科技投资股份有限公司",
    "*ST数码": "陕西煤航数码测绘(集团)股份有限公司",
    "*ST龙昌": "中油龙昌(集团)股份有限公司",
    "*ST达曼": "西安达尔曼实业股份有限公司",
    "*ST中川": "中国四川国际合作股份有限公司",
    "*ST信联": "浙江信联股份有限公司",
}


def _yearbook_notice(payload, pages, locator, code, name, end):
    import pymupdf

    ref = re.fullmatch(
        r"PDF p\. (\d+)(?:-\d+)?(?: \(identity p\. (\d+)\))? / (\d{6}) / (\d{4}-\d{2}-\d{2}) 终止上市",
        locator,
    )
    if not ref or (ref[3], ref[4]) != (code, end):
        return None
    day = date.fromisoformat(end)
    volume = f"上海证券交易所统计年鉴{day.year+1}卷"
    text = "".join(_compact(t) for _, t in pages)
    if not text.startswith(volume + "Appendix"):
        return None
    label = _compact(name)
    alias = "齐鲁石化" if label == "齐鲁退市" else label
    if alias not in _YEARBOOK_ISSUERS:
        return None
    with pymupdf.open(stream=payload, filetype="pdf") as doc:
        # The 2006 volume cites only the appendix. Search its issuer directory.
        indices = [int(ref[2])] if ref[2] else range(169, min(206, len(doc)) + 1)
        for n in indices:
            if not 1 <= n <= len(doc):
                return None
            raw = doc[n - 1].get_text()
            directory = _compact(raw)
            if (
                directory.startswith(volume)
                and "ListedCompanies" in directory[:100]
                and re.search(rf"(?m)^\s*{code}\s*$", raw)
                and re.search(rf"{code}S?{re.escape(alias)}[A-M]", directory)
            ):
                break
        else:
            return None
    if len(pages) == 2:
        text = re.sub(
            r"通(?:\d+月)+"
            + volume
            + r"Appendix附录上市与摘牌ListingandDelisting·\d+·知》",
            "通知》",
            text,
        )
    stamp = f"{day.year}年{day.month}月{day.day}日"
    issuer = re.escape(_YEARBOOK_ISSUERS[alias])
    event = (
        rf"(?:经{issuer}申请,并获得上海证券交易所批准,公司流通股股票自{stamp}起终止上市交易。|"
        rf"{issuer}于\d+年\d+月\d+日收到上海证券交易所《关于决定公司股票终止上市的通知》[,。](?:上海证券交易所)?决定公司的?A?股?股票自{stamp}起终止上市。|"
        rf"{issuer}未按规定披露\d+年年度报告,根据《上海证券交易所股票上市规则》[^。]{{1,75}},本所决定自{stamp}起终止该公司股票上市。|"
        rf"{issuer}日前接到上海证券交易所有关通知:因公司未能依法披露[^。]+。截至[^。]+。根据有关规定,上海证券交易所决定公司股票自{stamp}起终止上市。)"
    )
    if re.search(event, text):
        return {
            "match": "yearbook-issuer",
            "page": int(ref[1]),
            "identity_page": n,
            "event_end_page": pages[-1][0],
        }
    return None


def _report_identity(root, group, text, code, name, end):
    day = date.fromisoformat(end)
    stamp = rf"{day.year}年0?{day.month}月0?{day.day}日"
    for _, _, locator, pin, relative in group[1:]:
        cover = locator.endswith(f"p.1 核代码 {code}")
        prior = re.match(rf"PDF p\.(\d+) {code} 证券简称或历史简称 ", locator)
        event = re.match(rf"{code} PDF 第(\d+)页 ", group[0][2])
        if cover:
            page = 1
        elif (
            prior
            and event
            and pin == group[0][3]
            and int(prior[1]) + 1 == int(event[1])
        ):
            page = int(prior[1])
        else:
            continue
        path = local(root, relative)
        identity, error = _notice_text(
            lifecycle._pinned_bytes(path, pin, expected_size=path.stat().st_size),
            f"PDF page {page}",
        )
        if error or not identity:
            continue
        heading = _compact(identity[0][1])
        if cover:
            issuer = re.search(
                rf"公司代码:{code}公司简称:([^\d]{{2,12}}?)\1股份有限公司", heading
            )
            if (
                not issuer
                or f"/{issuer[1]}/" not in _compact(group[0][2])
                or not text.startswith(issuer[1] + "股份有限公司")
            ):
                continue
            if not re.search(
                rf"上海证券交易所于{stamp}对公司股票予以摘牌,公司股票终止上市,", text
            ):
                continue
        else:
            if not re.search(
                rf"简称为{re.escape(_compact(name))}\(股票代码:{code}\)。由于三年连续亏损,[^。]+《深圳证券交易所股票上$",
                heading,
            ):
                continue
            if not re.match(
                rf"^\d+市规则》[^。]+。{stamp},公司股票被深圳证券交易所终止上市。", text
            ):
                continue
        return {
            "match": "report-identity",
            "identity_page": page,
            "identity_sha256": pin,
        }
    return None


def _review_delisting(root, group, code, name, end):
    # The first binding is the termination notice. Listing corroboration and
    # last-trade references must never substitute for the effective date.
    symbol, _, locator, pin, relative = group[0]
    result = {"symbol": symbol, "sha256": pin, "locator": locator}
    path = local(root, relative)
    payload = lifecycle._pinned_bytes(path, pin, expected_size=path.stat().st_size)
    pages, error = _notice_text(payload, locator)
    if (
        pages
        and locator.startswith("PDF p. ")
        and code.startswith("6")
        and locator.endswith(" 终止上市")
    ):
        binding = _yearbook_notice(payload, pages, locator, code, name, end)
        if binding:
            return dict(result, **binding)
    if (
        pages
        and locator.startswith(("PDF page ", "000"))
        and payload.startswith(b"%PDF")
        and re.search(
            rf"{date.fromisoformat(end).year}年0?{date.fromisoformat(end).month}月0?{date.fromisoformat(end).day}日",
            locator,
        )
    ):
        binding = _report_identity(root, group, _compact(pages[0][1]), code, name, end)
        if binding:
            return dict(result, page=pages[0][0], **binding)
    if len(pages) == 2 and re.fullmatch(
        r"PDF page \d+, identity on page \d+ / \d{6} / .+", locator
    ):
        # Only join a sentence that crosses the cited page break. An unrelated
        # identifier elsewhere on the following page cannot establish identity.
        (page, left), (other, right) = pages
        stamp = date.fromisoformat(end)
        when = rf"{stamp.year}年0?{stamp.month}月0?{stamp.day}日"
        if (
            code.startswith("6")
            and locator.startswith(
                f"PDF page {page}, identity on page {other} / {code} / "
            )
            and re.search(when + "被上海证券交易所终止上市", locator)
            and re.search(
                r"本公司股票于\d{4}年\d{1,2}月\d{1,2}日在上海证券交易所上市,"
                rf"于{when}被上海证券交易所终止上市,终止上市时流通股本$",
                _compact(left),
            )
            and re.match(
                rf"^{other}[\d,]+股。在上海证券交易所上市期间的股票简称:股票代码:{code}(?!\d)",
                _compact(right),
            )
        ):
            return dict(
                result, match="continued-share-history", page=page, identity_page=other
            )
        return dict(
            result, stage="matching", gap="split notice identity or date mismatch"
        )
    header = pages.pop()[1] if pages and pages[0][0] != 1 and pages[-1][0] == 1 else ""
    for page, text in pages:
        method = _delisting_match(text, locator, code, name, end, header)
        if method:
            return dict(result, match=method, page=page)
    reason = error or "issuer and effective date not resolved together"
    if not error and not any(text.strip() for _, text in pages):
        reason = "no extractable text on cited pages"
    stage = "extraction" if error or reason.startswith("no extractable") else "matching"
    return dict(result, gap=reason, stage=stage)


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
