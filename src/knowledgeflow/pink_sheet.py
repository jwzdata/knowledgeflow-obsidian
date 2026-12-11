"""Read the comparable 62% CFR China segment from the World Bank Pink Sheet."""

from datetime import datetime
from html.parser import HTMLParser
from io import BytesIO
import re
from urllib.parse import urlparse
from zipfile import ZipFile
import xml.etree.ElementTree as ET

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.link = None
        self.text = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.link = dict(attrs).get("href")
            self.text = []

    def handle_data(self, text):
        if self.link:
            self.text.append(text)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            self.links.append((self.link, "".join(self.text).strip()))
            self.link = None


def official_url(url):
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"www.worldbank.org", "thedocs.worldbank.org"}
        or parsed.username
    ):
        raise ValueError("只接受已登记的世界银行官方 HTTPS 地址")
    return url


def cells(z, member, strings):
    rows = []
    for row in ET.fromstring(z.read(member)).findall("s:sheetData/s:row", NS):
        values = {}
        for cell in row:
            n = cell.find("s:v", NS)
            value = n.text if n is not None else ""
            if cell.get("t") == "s":
                value = strings[int(value)]
            elif cell.get("t") == "inlineStr":
                value = "".join(cell.find("s:is", NS).itertext())
            values[cell.get("r")] = value or ""
        rows.append(values)
    return rows


def iron_records(raw, url, retrieved, make_record):
    with ZipFile(BytesIO(raw)) as archive:
        if sum(i.file_size for i in archive.infolist()) > 100_000_000:
            raise ValueError("工作簿超出大小限制")
        strings = [
            "".join(n.itertext())
            for n in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("s:si", NS)
        ]
        rels = {
            r.get("Id"): r.get("Target") for r in ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        }
        tabs = {
            s.get("name"): rels[
                s.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            ]
            for s in ET.fromstring(archive.read("xl/workbook.xml")).findall("s:sheets/s:sheet", NS)
        }

        def sheet(name):
            target = tabs[name]
            return cells(archive, target.lstrip("/") if target.startswith("/") else "xl/" + target, strings)

        descriptions = sheet("Description")
        prices = sheet("Monthly Prices")
    definitions = [
        (cell, text)
        for row in descriptions
        for cell, text in row.items()
        if "iron ore" in text.lower()
        and "62%" in text
        and re.search(r"december 2008|2008 \(december\)", text, re.I)
    ]
    unit = next(
        ((cell, text) for cell, text in definitions if "spot in us dollar/dry ton" in text.lower()), None
    )
    if not unit or "c.f.r. china" not in unit[1].lower():
        raise ValueError("铁矿石历史分段、单位或交货口径变化，需要复核原表说明")
    headers = [
        cell for row in prices[:12] for cell, label in row.items() if label.lower() == "iron ore, cfr spot"
    ]
    if len(headers) != 1:
        raise ValueError("铁矿石价格列不唯一")
    col, headrow = re.fullmatch(r"([A-Z]+)(\d+)", headers[0]).groups()
    unit_cell = col + str(int(headrow) + 1)
    unit_label = next(row[unit_cell] for row in prices if unit_cell in row)
    dated = [text for row in prices[:10] for text in row.values() if text.startswith("Updated on ")]
    publication = (
        datetime.strptime(dated[0][11:].strip(), "%B %d, %Y").date().isoformat() if len(dated) == 1 else ""
    )
    if publication and publication > retrieved[:10]:
        raise ValueError("未来工作簿更新日期")
    rows = []
    for row in prices:
        period_cell = next((k for k in row if re.fullmatch(r"A\d+", k)), None)
        value = row.get(period_cell, "")
        if not re.fullmatch(r"\d{4}M(?:0[1-9]|1[012])", value):
            continue
        period = value.replace("M", "-")
        if period < "2008-12":
            continue
        if period > retrieved[:7]:
            raise ValueError("未来统计期间")
        addr = col + period_cell[1:]
        raw_value = row.get(addr, "")
        price = None if raw_value.strip() in {"", "...", "..", "…", "NA", "N/A"} else raw_value
        rec = make_record(
            "worldbank-iron-ore-62",
            url,
            "iron-ore-62-cfr-china",
            "62% 铁矿粉中国到岸现货",
            period,
            price,
            "美元/干吨",
            "CFR China",
            f"'Monthly Prices'!{addr}",
            retrieved,
            raw_value=raw_value,
            raw_unit=unit_label,
            unit_locator=f"'Description'!{unit[0]}",
            raw_unit_locator=f"'Monthly Prices'!{unit_cell}",
            frequency="monthly",
            asset_name="prices.xlsx",
        )
        rec.update(
            publication_date=publication,
            publication_date_basis="workbook-update-label" if publication else "unknown",
        )
        rows.append(rec)
    if not rows or rows[0]["reference_period"] != "2008-12" or rows[-1]["value"] is None:
        raise ValueError("无法验证 62% 序列起点或最近观测")
    return (
        rows,
        {"prices.xlsx": (url, raw)},
        dict(unit_definition=unit[1], raw_unit=unit_label, coverage="2008-12 起，62% Fe CFR China"),
    )
