"""On-demand public datasets with versioned observations and source evidence."""

import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from html import unescape
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .pipeline import Store, USER_AGENT, load_jsonl, save_json, save_jsonl, utc_now


def fetch(url):
    hosts = {"www.worldbank.org", "thedocs.worldbank.org", "www.sse.net.cn", "publicreporting.cftc.gov"}

    def check(value):
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.hostname not in hosts or parts.username:
            raise ValueError("Expected a registered official HTTPS endpoint")

    check(url)
    with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=45) as response:
        check(response.url)
        payload = response.read(20_000_001)
    if len(payload) > 20_000_000:
        raise ValueError("Dataset response exceeds 20 MB")
    return payload


MARKETS = {
    "worldbank-iron-ore-62": (
        "世界银行62%铁矿石中国到岸月价",
        "https://www.worldbank.org/en/research/commodity-markets",
        "只取2008年12月起62% Fe中国到岸现货。Description明确此段单位为美元/干吨，原始列头与单元格均保存在结构化记录中。",
        ["世界银行", "铁矿石", "月价"],
    ),
    "sse-cdfi-iron-freight": (
        "铁矿石进口航线运费",
        "https://www.sse.net.cn/index/singleIndex?indexType=cdfi",
        "上海航运交易所当期报价。航线、货种、货量规格和计价单位应同时使用。",
        ["运费", "铁矿石", "航线"],
    ),
    "cftc-cot-copper": (
        "COMEX铜期货分类持仓周报",
        "https://publicreporting.cftc.gov/resource/72hh-3qpy.json?%24where=cftc_contract_market_code%3D%27085692%27&%24order=report_date_as_yyyy_mm_dd+DESC&%24limit=12",
        "COMEX Copper #1，市场代码 085692。仅期货分类持仓，覆盖最近12个报告期。",
        ["铜", "CFTC", "期货持仓"],
    ),
}


def market_data(source):
    _, url, definition, _ = MARKETS[source]
    retrieved = utc_now()
    if source == "worldbank-iron-ore-62":
        from .pink_sheet import Links, official_url, iron_records
        from urllib.parse import urljoin

        links = Links()
        links.feed(fetch(url).decode("utf-8"))
        urls = [
            official_url(urljoin(url, u)) for u, title in links.links if title.lower() == "monthly prices"
        ]
        if len(urls) != 1:
            raise ValueError("粉单月度工作簿入口变化")
        return iron_records(fetch(urls[0]), urls[0], retrieved, record)
    raw = fetch(url)
    rows = []
    if source == "sse-cdfi-iron-freight":
        table = None
        for fragment in re.findall(r"<table\b[^>]*>(.*?)</table>", raw.decode("utf-8"), re.I | re.S):
            if "西澳大利亚丹皮尔—中国青岛" in fragment and "巴西图巴朗—中国青岛" in fragment:
                table = fragment
                break
        if table is None:
            raise ValueError("未识别 CDFI 航线表")
        lines = [
            [
                unescape(re.sub(r"<[^>]+>", " ", cell)).strip()
                for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, re.I | re.S)
            ]
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S)
        ]
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", " ".join(lines[0]))
        if len(dates) != 1 or date.fromisoformat(dates[0]) > date.today():
            raise ValueError("缺少有效的运价统计日期")
        routes = {"西澳大利亚丹皮尔—中国青岛": "dampier-qingdao", "巴西图巴朗—中国青岛": "tubarao-qingdao"}
        for line in lines[1:]:
            if not line or line[0] not in routes:
                continue
            if len(line) != 6 or line[2:4] != ["铁矿石", "美元/吨"] or not line[1] or Decimal(line[4]) <= 0:
                raise ValueError("航线单位、货量或运价格式变化")
            rows.append(
                record(
                    source,
                    url,
                    routes[line[0]],
                    line[0],
                    dates[0],
                    line[4],
                    line[3],
                    line[0],
                    "当期表 / " + line[0] + " / 指数/运价",
                    retrieved,
                    frequency="daily",
                    cargo_spec=line[1],
                    change_from_previous=line[5],
                    asset_name="cdfi-table.html",
                )
            )
        if {r["series_or_document_id"] for r in rows} != set(routes.values()) or len(rows) != 2:
            raise ValueError("需取得两条不同航线的报价")
        name = "cdfi-table.html"
        raw = ("<table>" + table + "</table>").encode("utf-8")
    else:
        data = json.loads(raw)
        if not isinstance(data, list) or len(data) != 12:
            raise ValueError("CFTC 最近12期窗口不完整")
        columns = {
            "open_interest_all": "总持仓",
            "m_money_positions_long_all": "管理基金多头",
            "m_money_positions_short_all": "管理基金空头",
        }
        for index, item in enumerate(data):
            if (
                item["cftc_contract_market_code"] != "085692"
                or "COPPER" not in item["market_and_exchange_names"]
            ):
                raise ValueError("CFTC 合约不匹配")
            period = date.fromisoformat(item["report_date_as_yyyy_mm_dd"][:10])
            if period > date.today():
                raise ValueError("报告日期晚于获取日期")
            for col, label in columns.items():
                value = item[col]
                if not str(value).isdigit():
                    raise ValueError("持仓字段不是非负整数")
                rows.append(
                    record(
                        source,
                        url,
                        col,
                        label,
                        period.isoformat(),
                        value,
                        "手",
                        "COMEX Copper #1",
                        f"记录[{index}]/{col}",
                        retrieved,
                        frequency="weekly",
                        asset_name="cot.json",
                    )
                )
        name = "cot.json"
    return rows, {name: (url, raw)}, {"scope": definition}


def record(source, url, series, name, period, value, unit, geo, locator, retrieved, **extra):
    if value is not None:
        value = str(value)
        if not Decimal(value).is_finite():
            raise ValueError("非有限数值")
    return dict(
        source_id=source,
        source_url=url,
        series_or_document_id=series,
        series_name=name,
        reference_period=period,
        value=value,
        missing=value is None,
        unit=unit,
        geography=geo,
        publication_date="",
        publication_date_basis="unknown",
        retrieved_at=retrieved,
        evidence_locator=locator,
        verification_scope="官方响应字段抽取；未独立核验原始统计",
        **extra,
    )


def sync_dataset(store: Store, source: str) -> dict:
    """Commit the current pointer only after all evidence and rows are durable."""
    rows, assets, definitions = market_data(source)
    keys = {(r["series_or_document_id"], r["geography"], r["reference_period"]) for r in rows}
    if not rows or len(keys) != len(rows):
        raise ValueError("Dataset is empty or contains duplicate observations")
    folder = store.data / "datasets" / source
    # These three readers each return one authoritative artifact per snapshot.
    ((name, (url, payload)),) = assets.items()
    digest = hashlib.sha256(payload).hexdigest()
    version = hashlib.sha256(("v1\n" + url + "\n" + digest).encode()).hexdigest()
    dest = folder / "versions" / version
    dest.mkdir(parents=True, exist_ok=True)
    raw = dest / name
    if raw.exists() and hashlib.sha256(raw.read_bytes()).hexdigest() != digest:
        raise ValueError("Stored source artifact failed its checksum")
    if not raw.exists():
        temporary = dest / (name + ".tmp")
        temporary.write_bytes(payload)
        temporary.replace(raw)
    observations = dest / "observations.jsonl"
    if not observations.exists():
        for row in rows:
            row.update(revision_or_version=version, sha256=digest, raw_file=f"versions/{version}/{name}")
        rows.sort(key=lambda row: (row["reference_period"], row["series_or_document_id"]), reverse=True)
        save_jsonl(observations, rows)
    # An identical fetch retains the first capture time for that source artifact.
    saved = load_jsonl(observations)
    if not saved:
        raise ValueError("Stored observations are missing")
    snapshot = {
        "source_id": source,
        "version": version,
        "observations": len(saved),
        "latest_period": saved[0]["reference_period"],
        "earliest_period": saved[-1]["reference_period"],
        "retrieved_at": saved[0]["retrieved_at"],
        "source_url": url,
        "sha256": digest,
        "asset": name,
        "definitions": definitions,
    }
    save_json(dest / "manifest.json", snapshot)
    latest = {**snapshot, "last_checked_at": utc_now()}
    save_json(folder / "latest.json", latest)
    return latest


def query_dataset(store: Store, source: str, series: str, period: str, limit: int) -> dict:
    folder = store.data / "datasets" / source
    try:
        latest = json.loads((folder / "latest.json").read_text("utf-8"))
    except FileNotFoundError:
        raise ValueError(f"No local snapshot. Run dataset-sync --source {source} first.") from None
    version = latest["version"]
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("Invalid dataset version")
    path = folder / "versions" / version / "observations.jsonl"
    if not path.is_file():
        raise ValueError("Snapshot observations are missing")
    rows = [
        r
        for r in load_jsonl(path)
        if (not series or r["series_or_document_id"] == series)
        and (not period or r["reference_period"] == period or r["reference_period"].startswith(period + "-"))
    ]
    return {"snapshot": latest, "matching_observations": len(rows), "rows": rows[: max(0, limit)]}
