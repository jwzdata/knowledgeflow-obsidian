"""Read version-specific publications from the registered official indexes."""

import html
import json
import re
from datetime import date
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


def clean(fragment):
    return " ".join(html.unescape(re.sub("<[^>]+>", "", fragment)).split())


def entry(title, url, summary, published="", basis="official-index-reported"):
    return dict(
        title=title,
        url=url,
        summary=summary,
        published_at=published,
        publication_date_basis=basis if published else "unknown",
    )


def _nfra_data(payload):
    response = json.loads(payload)
    if not isinstance(response, dict) or response.get("rptCode") != 200 or not isinstance(response.get("data"), dict):
        raise ValueError("金融监管总局接口返回异常")
    return response["data"]


def nfra_news(payload, source):
    rows = _nfra_data(payload).get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("金融监管总局监管动态列表为空或格式变化")
    articles = {}
    for row in rows:
        doc_id = str(row.get("docId", ""))
        title = clean(row.get("docSubtitle") or "")
        if not re.fullmatch(r"[1-9][0-9]*", doc_id) or not title:
            raise ValueError("金融监管总局监管动态缺少文章编号或标题")
        published = date.fromisoformat((row.get("publishDate") or "").split(" ")[0])
        # Keep the official redirect URL so stripping fragments cannot collapse different articles.
        url = f"https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html?docId={doc_id}&itemId=915"
        articles.setdefault(doc_id, entry(title, url, clean(row.get("docSummary") or ""), published.isoformat()))
    return list(articles.values())


def nfra_summary(item, fetch):
    match = re.fullmatch(
        r"https://www\.nfra\.gov\.cn/cn/view/pages/ItemDetail\.html\?docId=([0-9]+)&itemId=915", item["url"]
    )
    if not match:
        raise ValueError("金融监管总局文章链接与监管动态栏目不符")
    doc_id = match[1]
    payload = fetch(f"https://www.nfra.gov.cn/cbircweb/static/doc/{doc_id}/getDocById", timeout=10, accept="application/json")
    doc = _nfra_data(payload)
    if str(doc.get("docId")) != doc_id:
        raise ValueError("金融监管总局正文编号与列表不符")
    body = re.sub(r"<(head|script|style|noscript)\b[^>]*>.*?</\1>", "", doc.get("docClob") or "", flags=re.I | re.S)
    # Inline formatting can split one decimal or year across several spans.
    blocks = re.split(r"</(?:p|div|tr|h[1-6])>|<br\s*/?>", body, flags=re.I)
    summary = "\n\n".join(text for text in map(clean, blocks) if text)
    if not summary:
        raise ValueError("金融监管总局文章缺少正文")
    return summary[:3600]


def standards(payload, source):
    document = payload.decode("utf-8")
    results = []
    for block in re.split(r'<div class="panel panel-default post">', document)[1:]:
        link = re.search(r'<a\s+[^>]*tid="BV_GB"[^>]*pid="([A-F0-9]{32})"[^>]*>(.*?)</a>', block, re.S)
        if not link:
            continue
        title = clean(link[2])
        if not re.match(r"GB/T\s*" + re.escape(source["standard_number"]) + r"-\d{4}\b", title):
            continue
        status = re.search(r'class="s-status[^"]*">([^<]+)</span>', block)
        dates = dict(re.findall(r"<span>(发布于|实施于)</span>\s*<time[^>]*>([\d-]+)</time>", block))
        if not status or "发布于" not in dates or "实施于" not in dates:
            raise ValueError("标准目录缺少状态或日期")
        results.append(
            entry(
                title,
                "https://std.samr.gov.cn/gb/search/gbDetailed?id=" + link[1],
                f"{title}。标准状态为{status[1]}，发布日期为{dates['发布于']}，实施日期为{dates['实施于']}。",
                dates["发布于"],
            )
        )
    if not results:
        raise ValueError("标准目录中未识别所订阅的标准号")
    return results


def fetch_filings(source):
    endpoint = source["url"]
    if endpoint != "https://www.cninfo.com.cn/new/hisAnnouncement/query":
        raise ValueError("公告查询入口与登记地址不一致")
    results = []
    for keyword in source["filing_topics"]:
        form = urlencode(
            dict(
                pageNum=1,
                pageSize=30,
                column=source["market"],
                tabName="fulltext",
                stock=source["stock"],
                searchkey=keyword,
                plate="",
                secid="",
                category="",
                trade="",
                seDate="",
                sortName="",
                sortType="",
                isHLtitle="true",
            )
        ).encode()
        req = Request(
            endpoint,
            data=form,
            headers={"Accept": "application/json", "User-Agent": "KnowledgeFlow-Obsidian"},
        )
        with urlopen(req, timeout=20) as response:
            if urlsplit(response.url)[:2] != ("https", "www.cninfo.com.cn"):
                raise ValueError("巨潮查询跳转到其他站点")
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError("公告查询超出单页大小限制")
            doc = json.loads(raw)
        if not isinstance(doc.get("announcements"), list) and not (
            doc.get("announcements") is None and doc.get("totalAnnouncement") == 0
        ):
            raise ValueError("巨潮公告列表结构变化")
        results.append(doc)
    return json.dumps(results, ensure_ascii=False).encode()


def filings(payload, source):
    found = {}
    for doc in json.loads(payload):
        for r in doc.get("announcements") or []:
            if r.get("secCode") != source["stock"].split(",")[0]:
                continue
            title = clean(r["announcementTitle"])
            is_hedge = "套期保值" in title
            is_report = re.search(
                r"(?:内部控制(?:自我)?评价报告|(?<!半)年度报告)(?:[（(][^）)]*(?:修订|更正|更新)[^）)]*[）)])?$",
                title,
            )
            if not (is_hedge or is_report) or re.search(r"英文版|英文译本", title):
                continue
            m = re.fullmatch(r"finalpage/(\d{4}-\d{2}-\d{2})/(\d+)\.pdf", r.get("adjunctUrl") or "", re.I)
            if not m or m[2] != str(r["announcementId"]):
                continue
            url = "https://static.cninfo.com.cn/" + r["adjunctUrl"]
            found[url] = entry(
                f"{r['secName']} · {title}",
                url,
                f"{r['secName']}（{r['secCode']}）于 {m[1]} 披露《{title}》。公告编号 {m[2]}。该条目用于定位上市公司公告，经营数据及决策内容请以附件正文为准。",
                m[1],
            )
    return sorted(found.values(), key=lambda e: e["published_at"], reverse=True)


def postmortems(payload, source):
    records = json.loads(payload)
    if not isinstance(records, list) or any(
        not isinstance(r.get("updates"), list) or not r.get("id") for r in records
    ):
        raise ValueError("Google 事故索引结构变化")
    found = []
    for r in records:
        for u in r["updates"]:
            text = u.get("text", "").lstrip().replace("\\#", "#")
            heading = text.partition("\n")[0].strip()
            if not re.fullmatch(
                r"#{1,6}\s*#*\s*(?:(?:final|detailed)\s+)?incident report\s*#*", heading, re.I
            ):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]+", r["id"]):
                raise ValueError("无效事故编号")
            found.append(
                entry(
                    "Google Cloud 事故复盘 · " + r["external_desc"],
                    "https://status.cloud.google.com/incidents/" + r["id"],
                    text[:3200],
                    u["when"],
                )
            )
            break
    return found


def studies(payload, source):
    records = json.loads(payload)["studies"]
    if not isinstance(records, list):
        raise ValueError("临床研究记录结构变化")
    found = []
    for r in records:
        protocol = r["protocolSection"]
        ident, status = protocol["identificationModule"], protocol["statusModule"]
        nct, updated = ident["nctId"], status["lastUpdatePostDateStruct"]["date"]
        if not re.fullmatch(r"NCT\d{8}", nct):
            raise ValueError("研究注册号格式变化")
        date.fromisoformat(updated)
        flag = "已发布结果" if r["hasResults"] else "未发布结果"
        summary = (
            f"{nct} · 登记状态 {status['overallStatus']} · {flag} · 记录更新 {updated}。\n"
            + protocol.get("descriptionModule", {}).get("briefSummary", "")
        )
        found.append(
            entry(
                ident["briefTitle"],
                "https://clinicaltrials.gov/study/" + nct,
                summary,
                updated,
                "registry-update-reported",
            )
        )
    return found


def rio_tables(payload, source):
    document = payload.decode("utf-8")
    blocks = re.split(r"""<div class=['"]document-basket-doc['"]""", document)[1:]
    found = []
    for block in blocks:
        title = re.search(r"""<div class=['"]document-basket-doc-title['"]>(.*?)</div>""", block, re.S)
        link = re.search(
            r"""<a[^>]*class=['"][^'"]*document-list-download-file[^'"]*['"][^>]*href=['"]([^'"]+)""", block
        )
        if not title or not link:
            continue
        text = clean(title[1])
        url = html.unescape(link[1])
        if not re.search("quarter operations review.*production tables", text, re.I):
            continue
        parts = urlsplit(url)
        if (
            parts.scheme == "https"
            and parts.hostname in {"cdn-rio.dataweavers.io", "www.riotinto.com"}
            and parts.path.lower().endswith(".xlsx")
        ):
            found.append(
                entry(
                    "力拓季度生产表 · " + text,
                    url,
                    "力拓投资者关系栏目公布的季度生产数据工作簿："
                    + text
                    + "。铁矿石产量、发运量及合并范围应按工作表的期间、单位和脚注使用。",
                )
            )
    if not found:
        raise ValueError("力拓目录未识别到季度生产表")
    return found


READERS = {
    "nfra-news": nfra_news,
    "samr-standard-editions": standards,
    "cninfo-filings": filings,
    "gcloud-final-reports": postmortems,
    "clinical-registry": studies,
    "rio-quarter-tables": rio_tables,
}
