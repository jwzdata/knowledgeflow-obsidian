"""Deterministic, file-backed knowledge inflow pipeline."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator, Literal

from .source_fetch import ordered_fetch


USER_AGENT = "KnowledgeFlow-Obsidian/2.0 (+https://github.com/jwzdata/knowledgeflow-obsidian)"
TRACKING_KEYS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid"}
DETAIL_CONTAINER_TAGS = {"article", "main"}
DETAIL_SKIP_TAGS = {"script", "style", "svg", "noscript", "nav", "header", "footer", "aside", "form"}
DETAIL_SELECTOR_RE = re.compile(r"(?:article|main|content|detail|正文|正文内容|articlebody|mainbody|neirong)", re.I)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today() -> str:
    return datetime.now().date().isoformat()


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, value: Any) -> None:
    _replace_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    try:
        handle = path.open(encoding="utf-8")
    except FileNotFoundError:
        return
    with handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return list(iter_jsonl(path))


def append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def save_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    """Atomically rewrite a JSONL ledger after deterministic enrichment."""

    _replace_text(path, "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows))


@contextmanager
def _atomic_output(path: Path, mode: str, **options):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, mode, **options) as handle:
            yield handle
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_text(path: Path, text: str) -> None:
    with _atomic_output(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _extend_candidates(path: Path, rows: list[dict[str, Any]]) -> None:
    """Publish additions atomically and preserve the bytes of historical records."""
    with _atomic_output(path, "wb") as destination:
        if path.exists():
            with path.open("rb") as source:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
                if source.tell():
                    source.seek(-1, os.SEEK_END)
                    if source.read(1) != b"\n":
                        destination.write(b"\n")
        for row in rows:
            destination.write((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
        destination.flush()
        os.fsync(destination.fileno())


def canonical_url(value: str) -> str:
    value = html.unescape((value or "").strip())
    if not value.lower().startswith(("http://", "https://")):
        return ""
    parts = urllib.parse.urlsplit(value)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k.lower() not in TRACKING_KEYS]
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/":
        path = path.rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urllib.parse.urlencode(query), ""))


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "svg", "noscript"}:
            self.skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "svg", "noscript"} and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def plain_text(value: str, limit: int = 1600) -> str:
    parser = _Text()
    try:
        parser.feed(value or "")
        value = " ".join(parser.parts)
    except Exception:
        value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(value)).strip()[:limit]


class _DetailText(HTMLParser):
    """Extract readable text from likely article containers on HTML detail pages."""

    def __init__(self) -> None:
        super().__init__()
        self.candidate_depth = 0
        self.skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_map = {key.lower(): value or "" for key, value in attrs}
        if self.candidate_depth:
            self.candidate_depth += 1
            if tag in DETAIL_SKIP_TAGS:
                self.skip_depth += 1
            return
        if tag in DETAIL_SKIP_TAGS:
            self.skip_depth += 1
            return
        marker = " ".join((attrs_map.get("id", ""), attrs_map.get("class", "")))
        if tag in DETAIL_CONTAINER_TAGS or DETAIL_SELECTOR_RE.search(marker):
            self.candidate_depth = 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip_depth and tag in DETAIL_SKIP_TAGS:
            self.skip_depth -= 1
        if self.candidate_depth:
            self.candidate_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.candidate_depth and not self.skip_depth:
            text = re.sub(r"\s+", " ", html.unescape(data)).strip()
            if text:
                self.parts.append(text)


def extract_detail_summary(payload: str | bytes, limit: int = 1600) -> str:
    """Return a bounded article-body summary without navigation or scripts."""

    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="ignore")
    parser = _DetailText()
    try:
        parser.feed(payload or "")
        parser.close()
    except Exception:
        return ""
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()[:limit]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, names: set[str]) -> str:
    for child in node:
        if _local(str(child.tag)) in names and child.text:
            return child.text.strip()
    return ""


def parse_feed(payload: bytes, base_url: str = "") -> list[dict[str, str]]:
    root = ET.fromstring(payload)
    if _local(str(root.tag)) not in {"rss", "rdf", "feed"}:
        raise ValueError(f"Unsupported feed root: {_local(str(root.tag))}")
    rows: list[dict[str, str]] = []
    for node in root.iter():
        kind = _local(str(node.tag))
        if kind not in {"item", "entry"}:
            continue
        link = _child_text(node, {"link", "guid"})
        if kind == "entry":
            for child in node:
                if _local(str(child.tag)) == "link" and child.attrib.get("href"):
                    if child.attrib.get("rel", "alternate") == "alternate":
                        link = child.attrib["href"]
                        break
        rows.append({
            "title": plain_text(_child_text(node, {"title"}), 260),
            "url": canonical_url(urllib.parse.urljoin(base_url, link)) if link else "",
            "summary": plain_text(_child_text(node, {"description", "summary", "content", "encoded"})),
            "published_at": _child_text(node, {"pubdate", "published", "updated", "date"}),
        })
    return rows


def normalized_date(value: str) -> str:
    if not value:
        return ""
    try:
        dt = parsedate_to_datetime(value)
        return dt.date().isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        match = re.search(r"20\d{2}-\d{2}-\d{2}", value)
        return match.group(0) if match else ""


def slug(value: str, limit: int = 64) -> str:
    value = re.sub(r"[\\/:*?\"<>|#^\[\]]", "-", plain_text(value, limit))
    value = re.sub(r"\s+", "-", value).strip("-. ")
    return value[:limit] or "untitled"


def keyword_matches(haystack: str, keyword: str) -> bool:
    """Match short ASCII keywords as tokens; use phrases/substrings otherwise."""
    haystack = haystack.casefold()
    keyword = keyword.casefold().strip()
    if not keyword:
        return False
    if len(keyword) <= 3 and keyword.isascii() and keyword.isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", haystack) is not None
    return keyword in haystack


@dataclass
class Store:
    vault: Path

    @property
    def flow(self) -> Path:
        return self.vault / ".knowledgeflow"

    @property
    def config_file(self) -> Path:
        return self.flow / "config.json"

    @property
    def data(self) -> Path:
        return self.flow / "data"

    def config(self) -> dict[str, Any]:
        config = load_json(self.config_file, {})
        if not config.get("sources") or not config.get("topics"):
            raise ValueError(f"Invalid or missing config: {self.config_file}")
        return config

    @contextmanager
    def lock_updates(self):
        """Serialize CLI writers that share the candidate ledger and deferred queue."""
        self.data.mkdir(parents=True, exist_ok=True)
        with (self.data / "pipeline.lock").open("a+b") as handle:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise RuntimeError("KnowledgeFlow is already updating this vault") from error
            yield


def _fetch(url: str, timeout: int = 25, *, max_bytes: int = 8_000_000, accept: str = "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9") -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError(f"Source response exceeds {max_bytes} bytes")
        return payload


def fetch_source_items(source: dict[str, Any]) -> list[dict[str, str]]:
    url = source["url"]
    if source.get("kind") == "official_index":
        from .official_indexes import READERS, fetch_filings

        parser = source["parser"]
        if parser not in READERS:
            raise ValueError(f"Unsupported official index: {parser}")
        payload = fetch_filings(source) if parser == "cninfo-filings" else _fetch(url, accept="application/json, text/html;q=0.9")
        items = READERS[parser](payload, source)
    else:
        items = parse_feed(_fetch(url), url)
    if pattern := source.get("include_pattern"):
        allowed = re.compile(pattern)
        items = [item for item in items if allowed.search(item["url"])]
    return items


def fetch_detail_summary(url: str, timeout: int = 15, limit: int = 1600) -> str:
    """Best-effort extraction from an item's official HTML page.

    Detail fetches are deliberately non-fatal.  A feed item remains usable as
    a source card even when its page blocks automation or changes markup.
    """

    try:
        payload = _fetch(url, timeout=timeout, accept="text/html, application/xhtml+xml;q=0.9")
    except Exception:
        return ""
    return extract_detail_summary(payload, limit=limit)


def _detail_fallback_enabled(source: dict[str, Any]) -> bool:
    return bool(source.get("detail_fallback", source.get("kind") in {"html", "html_detail"}))


def _needs_detail(item: dict[str, Any], source: dict[str, Any], policy: dict[str, Any]) -> bool:
    minimum = int(policy.get("detail_fallback_min_summary_chars", 80))
    return _detail_fallback_enabled(source) and len(item.get("summary", "")) < minimum


def _enrich_item_summary(item: dict[str, str], source: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, str], str]:
    policy = config.get("policy", {})
    if not _needs_detail(item, source, policy):
        return item, "not-needed"
    summary = fetch_detail_summary(
        item.get("url", ""),
        timeout=int(policy.get("detail_fallback_timeout", 15)),
        limit=int(policy.get("detail_fallback_summary_limit", 1600)),
    )
    if not summary or len(summary.strip()) <= len(item.get("summary", "").strip()):
        return item, "failed"
    enriched = dict(item)
    enriched["summary"] = summary
    enriched["detail_fallback"] = "true"
    topic, hits = _topic_for(enriched, source, config)
    enriched["topic_id"] = topic["id"]
    enriched["topic_title"] = topic["title"]
    enriched["topic_directory"] = topic["directory"]
    enriched["quality"] = score_item(enriched, source, hits, config)
    return enriched, "enriched"


def _topic_for(item: dict[str, str], source: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    haystack = f"{item.get('title', '')} {item.get('summary', '')}".casefold()
    allowed = set(source.get("topics", []))
    source_terms = source.get("topic_keywords") if len(allowed) == 1 else None
    best: tuple[int, dict[str, Any], list[str]] | None = None
    fallback = config["topics"][-1]
    for topic in config["topics"]:
        if allowed and topic["id"] not in allowed:
            continue
        terms = source_terms or topic.get("keywords", [])
        keywords = [word for word in terms if keyword_matches(haystack, word)]
        rank = len(keywords)
        if best is None or rank > best[0]:
            best = (rank, topic, keywords)
    if best and (best[0] or best[1]["id"] in allowed):
        return best[1], best[2]
    return fallback, []


def score_item(item: dict[str, str], source: dict[str, Any], keyword_hits: list[str], config: dict[str, Any]) -> dict[str, Any]:
    tier = source.get("tier", "C").upper()
    authority = {"A": 100, "B": 82, "C": 65}.get(tier, 50)
    summary_len = len(item.get("summary", ""))
    structured = min(100, 35 + summary_len / 2) if item.get("url") and item.get("title") else 20
    relevance = min(100, 55 + len(keyword_hits) * 12) if keyword_hits else (72 if source.get("topics") else 45)
    published = normalized_date(item.get("published_at", ""))
    freshness = 65
    if published:
        try:
            age = max(0, (datetime.now().date() - datetime.fromisoformat(published).date()).days)
            max_age = int(config["policy"].get("max_age_days", 730))
            freshness = max(0, round(100 * (1 - min(age, max_age) / max_age), 1))
        except ValueError:
            pass
    overall = round(authority * 0.35 + relevance * 0.30 + freshness * 0.20 + structured * 0.15, 1)
    return {"overall": overall, "authority": authority, "relevance": round(relevance, 1), "freshness": freshness, "structured": round(structured, 1), "keyword_hits": keyword_hits}


def _candidate_from_feed(item: dict[str, Any], entry: dict[str, Any],
                         source: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    topic, hits = _topic_for(item, source, config)
    return {
        "id": entry["id"],
        "status": "pending",
        "title": item["title"],
        "url": item["url"],
        "summary": item.get("summary", ""),
        "published_at": normalized_date(item.get("published_at", "")),
        "publication_date_basis": item.get("publication_date_basis") or ("feed-reported" if item.get("published_at") else "unknown"),
        "discovered_at": entry["discovered_at"],
        "source_id": source["id"],
        "source_title": source["title"],
        "source_authority": source["authority"],
        "source_tier": source.get("tier", "C"),
        "topic_id": topic["id"],
        "topic_title": topic["title"],
        "topic_directory": topic["directory"],
        "tags": source.get("tags", []),
        "quality": score_item(item, source, hits, config),
    }


def sync(store: Store, *, offline: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    config = store.config()
    ledger = store.data / "candidates.jsonl"
    deferred_path = store.data / "deferred_sources.json"
    deferred = load_json(deferred_path, {})
    new_rows: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    detail_fallbacks = 0
    detail_failures = 0
    active_sources = [source for source in config["sources"] if source.get("active", True)]
    seen = {row.get("id") for row in iter_jsonl(ledger)} if active_sources and not offline else set()
    global_limit = int(config["policy"].get("max_items_per_source", 8))
    if offline:
        results = [{"source_id": src["id"], "title": src["title"], "status": "offline", "new": 0}
                   for src in active_sources]
    workers = config["policy"].get("source_fetch_workers", 4)
    listings = ordered_fetch(active_sources if not offline else [], lambda src, _: fetch_source_items(src), workers)
    for source, listing in listings:
        source_id = source["id"]
        result = {"source_id": source_id, "title": source["title"], "new": 0, "fetch_ms": listing.elapsed_ms}
        limit = min(global_limit, int(source.get("max_items_per_run", global_limit)))
        pending = {entry["id"]: entry for entry in deferred.get(source_id, [])}
        try:
            if listing.error is not None:
                raise listing.error
            items = listing.value
            discovered_at = listing.started_at
            for item in items:
                url = item.get("url", "")
                if not url or not item.get("title"):
                    continue
                candidate_id = "ki-" + hashlib.sha256(url.encode()).hexdigest()[:16]
                if candidate_id not in seen:
                    pending.setdefault(candidate_id, {
                        "id": candidate_id, "item": item, "discovered_at": discovered_at,
                    })
            result.update(status="ok", items=len(items))
        except Exception as exc:
            result.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])

        # Process old deferred entries first, including when the feed is unavailable.
        try:
            for candidate_id, entry in list(pending.items()):
                if candidate_id in seen:
                    del pending[candidate_id]
                    continue
                if result["new"] >= limit:
                    break
                if source.get("parser") == "nfra-news" and source.get("kind") == "official_index":
                    from .official_indexes import nfra_summary

                    item = dict(entry["item"], summary=nfra_summary(entry["item"], _fetch))
                else:
                    item, detail_status = _enrich_item_summary(entry["item"], source, config)
                    detail_fallbacks += detail_status == "enriched"
                    detail_failures += detail_status == "failed"
                row = _candidate_from_feed(item, entry, source, config)
                new_rows.append(row)
                seen.add(candidate_id)
                del pending[candidate_id]
                result["new"] += 1
        except Exception as exc:
            result.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])

        if pending:
            deferred[source_id] = list(pending.values())
        else:
            deferred.pop(source_id, None)
        result["deferred_candidates"] = len(pending)
        results.append(result)

    if new_rows:
        _extend_candidates(ledger, new_rows)
    if not offline and (deferred or deferred_path.exists()):
        save_json(deferred_path, deferred)
    report = {
        "ran_at": utc_now(),
        "offline": offline,
        "sources": len(results),
        "sources_checked": 0 if offline else len(results),
        "duration_ms": round((time.monotonic() - started) * 1000),
        "source_errors": sum(r["status"] == "error" for r in results),
        "new_candidates": len(new_rows),
        "deferred_candidates": sum(
            len(deferred.get(source["id"], [])) for source in active_sources
        ),
        "detail_fallbacks": detail_fallbacks,
        "detail_failures": detail_failures,
        "results": results,
    }
    latest_path = store.data / "sync_latest.json"
    online_path = store.data / "sync_online_latest.json"
    if not offline:
        save_json(online_path, report)
    elif not online_path.exists():
        previous = load_json(latest_path, {})
        if previous.get("offline") is False:
            save_json(online_path, previous)
    save_json(latest_path, report)
    return report


def _source_status(store: Store) -> dict[str, Any]:
    latest = load_json(store.data / "sync_latest.json", {})
    online = load_json(store.data / "sync_online_latest.json", {})
    if not online and latest.get("offline") is False:
        online = latest
    errors = online.get("source_errors", 0)
    checked = online.get("sources_checked", online.get("sources", 0))
    state = "error" if errors else "ok" if checked else "unchecked"
    timed = [row for row in online.get("results", []) if row.get("source_id") and isinstance(row.get("fetch_ms"), int)]
    slowest = sorted(timed, key=lambda row: row["fetch_ms"], reverse=True)[:3]
    return {
        "source_errors": errors,
        "deferred_candidates": latest.get("deferred_candidates", online.get("deferred_candidates", 0)),
        "source_check": {
            "errors": [row for row in online.get("results", []) if row.get("status") == "error"],
            "state": state,
            "checked_at": online.get("ran_at"),
            "sources": checked,
            "duration_ms": online.get("duration_ms"),
            "slowest_fetches": [{"source_id": row["source_id"], "title": row.get("title", row["source_id"]),
                                "fetch_ms": row["fetch_ms"]} for row in slowest],
            "latest_mode": "offline" if latest.get("offline") else "online" if latest else None,
        },
    }


def _decisions(store: Store) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in iter_jsonl(store.data / "decisions.jsonl"):
        latest[row["candidate_id"]] = row
    return latest


def _next_number(directory: Path) -> int:
    numbers = []
    for path in directory.glob("*.md"):
        match = re.match(r"(\d{3,})-", path.name)
        if match:
            numbers.append(int(match.group(1)))
    return max(numbers, default=0) + 1


def _yaml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_note(candidate: dict[str, Any], number: int) -> str:
    stamp = candidate.get("published_at") or today()
    title = candidate["title"]
    summary = candidate.get("summary") or "订阅源未提供摘要，请打开原文核验后再引用。"
    quality = candidate["quality"]
    date_label = "登记更新日" if candidate.get("publication_date_basis") == "registry-update-reported" else "来源发布日期"
    tags = list(dict.fromkeys([*candidate.get("tags", []), "自动入库", "来源卡", candidate["topic_id"]]))
    translations = "".join(
        f"{key}: {_yaml_string(candidate[key])}\n"
        for key in ("title_zh", "summary_zh") if candidate.get(key)
    )
    return f'''---
id: "kf-{candidate['id'].removeprefix('ki-')}"
title: {_yaml_string(f'[{stamp}] {title}')}
summary: {_yaml_string(summary[:280])}
{translations}type: "reference"
status: "published"
created: "{today()}"
updated: "{today()}"
content_updated: "{stamp}"
source_type: "curated"
source_coverage: "source-card"
verification: "automated-source-only"
content_level: "summary"
rag_priority: "secondary"
ingestion_mode: "auto"
auto_ingested: true
auto_quality_score: {quality['overall']}
review_status: "unreviewed"
knowledge_status: "evidence-only"
candidate_id: "{candidate['id']}"
source_feed: "{candidate['source_id']}"
publication_date_basis: {_yaml_string(candidate.get("publication_date_basis", "feed-reported" if candidate.get("published_at") else "unknown"))}
tags: {json.dumps(tags, ensure_ascii=False)}
sources: [{_yaml_string(candidate['url'])}]
---

# [{stamp}] {title}

> [!WARNING] 自动入库 · 待抽检
> 本文由固定来源自动筛选并归档，属于“来源陈述”而非独立事实确认。引用数据、因果或预测前，请打开原文复核。

## 核心摘要

{summary}

## 为什么进入知识库

- 主题路由：[[00-知识地图|{candidate['topic_title']}]]
- 来源级别：{candidate['source_tier']}；发布主体：{candidate['source_authority']}
- 综合质量分：**{quality['overall']} / 100**
- 命中词：{', '.join(quality.get('keyword_hits', [])) or '固定窄领域来源'}

## 证据边界

- 当前只确认该来源发布了上述内容，尚未逐条验证其方法、数据口径与外部有效性。
- 若形成长期知识，应补充至少一个独立来源，并将 `review_status` 改为 `reviewed`。
- 内容价值不足时可直接删除；候选 ID 已记录，系统不会重复生成。

## 原始来源

- 原文：[{title}]({candidate['url']})
- 来源栏目：{candidate['source_title']}
- {date_label}：{candidate.get('published_at') or '来源未提供'}
- 自动发现：{candidate['discovered_at']}
- 候选 ID：`{candidate['id']}`
'''


def promote(
    store: Store, *, dry_run: bool = False, retry_rejected: bool = False,
    run_mode: Literal["online", "offline"] | None = None,
) -> dict[str, Any]:
    """Standalone promotion reads local data unless an explicit retry permits detail access."""
    retry_rejected = retry_rejected and run_mode != "offline"
    config = store.config()
    policy = config["policy"]
    min_score = float(policy.get("min_score", 68))
    min_summary = int(policy.get("min_summary_chars", 60))
    decisions = _decisions(store)
    sources = {source["id"]: source for source in config["sources"]}
    candidate_rows = load_jsonl(store.data / "candidates.jsonl")
    candidates: list[dict[str, Any]] = []
    retry_events: list[dict[str, Any]] = []
    changed_candidates = False
    waiting_for_detail: set[str] = set()
    for index, row in enumerate(candidate_rows):
        prior = decisions.get(row["id"], {})
        state = prior.get("decision")
        retry = state == "rejected" and retry_rejected
        if state not in {None, "requeued"} and not retry:
            continue
        if state == "requeued" and prior.get("mode") == "offline-detail":
            waiting_for_detail.add(row["id"])
        source = sources.get(row.get("source_id"), {})
        resume = (row["id"] in waiting_for_detail and run_mode == "online" and source.get("active", True)
                  and row.get("url") and len(row.get("summary", "")) < min_summary)
        if resume or retry:
            enriched, detail_status = _enrich_item_summary(row, source, config)
            if detail_status == "enriched":
                row = enriched
                candidate_rows[index] = row
                changed_candidates = True
                if retry:
                    retry_events.append({"candidate_id": row["id"], "decision": "requeued", "mode": "auto-retry",
                                         "reason": "自动补抓详情页摘要后重试", "decided_at": utc_now()})
            elif retry:
                continue
        candidates.append(row)
    candidates.sort(key=lambda row: row.get("quality", {}).get("overall", 0), reverse=True)
    limit = int(policy.get("max_promotions_per_run", 24))
    promoted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    decision_rows: list[dict[str, Any]] = [*retry_events]
    next_numbers: dict[str, int] = {}
    awaiting_detail = 0
    for candidate in candidates:
        reasons = []
        if float(candidate["quality"].get("overall", 0)) < min_score:
            reasons.append(f"score<{min_score:g}")
        short_summary = len(candidate.get("summary", "")) < min_summary
        if short_summary:
            reasons.append(f"summary<{min_summary}")
        source = sources.get(candidate.get("source_id"), {})
        if source.get("require_keyword") and not candidate.get("quality", {}).get("keyword_hits"):
            reasons.append("required-topic-keyword-missing")
        previously_deferred = candidate["id"] in waiting_for_detail
        if (short_summary and len(reasons) == 1 and (run_mode == "offline" or previously_deferred)
                and source.get("active", True) and candidate.get("url") and _needs_detail(candidate, source, policy)):
            awaiting_detail += 1
            if not previously_deferred:
                decision_rows.append({"candidate_id": candidate["id"], "decision": "requeued", "mode": "offline-detail",
                                      "reason": "离线摘要不足，等待联网补抓详情", "decided_at": utc_now()})
            continue
        if reasons:
            rejected.append({"id": candidate["id"], "title": candidate["title"], "reasons": reasons})
            decision_rows.append({"candidate_id": candidate["id"], "decision": "rejected", "reason": ",".join(reasons), "decided_at": utc_now()})
            continue
        if len(promoted) >= limit:
            continue
        directory = store.vault / candidate["topic_directory"]
        directory_key = directory.as_posix()
        if directory_key not in next_numbers:
            next_numbers[directory_key] = _next_number(directory)
        number = next_numbers[directory_key]
        next_numbers[directory_key] += 1
        stamp = candidate.get("published_at") or today()
        relative = Path(candidate["topic_directory"]) / f"{number:03d}-{stamp}-{slug(candidate['title'])}.md"
        if not dry_run:
            directory.mkdir(parents=True, exist_ok=True)
            (store.vault / relative).write_text(render_note(candidate, number), "utf-8")
        promoted.append({"id": candidate["id"], "title": candidate["title"], "path": relative.as_posix(), "score": candidate["quality"]["overall"]})
        decision_rows.append({"candidate_id": candidate["id"], "decision": "published", "path": relative.as_posix(), "decided_at": utc_now()})
    if not dry_run:
        if changed_candidates:
            save_jsonl(store.data / "candidates.jsonl", candidate_rows)
        append_jsonl(store.data / "decisions.jsonl", decision_rows)
    report = {
        "ran_at": utc_now(),
        "dry_run": dry_run,
        "retry_rejected": retry_rejected,
        "requeued": len(retry_events),
        "promoted": len(promoted),
        "rejected": len(rejected),
        "awaiting_detail": awaiting_detail,
        "deferred": max(0, len(candidates) - len(promoted) - len(rejected)),
        "items": promoted,
        "rejected_items": rejected,
    }
    if not dry_run:
        save_json(store.data / "promote_latest.json", report)
    return report


def render_dashboard(store: Store) -> dict[str, Any]:
    config = store.config()
    candidates = load_jsonl(store.data / "candidates.jsonl")
    decisions = _decisions(store)
    published = [row for row in decisions.values() if row.get("decision") == "published"]
    rejected = [row for row in decisions.values() if row.get("decision") == "rejected"]
    pending = [row for row in candidates if decisions.get(row["id"], {}).get("decision") in {None, "requeued"}]
    source_status = _source_status(store)
    source_check = source_status["source_check"]
    source_summary = "尚无联网检查记录"
    if source_check["state"] != "unchecked":
        source_summary = f"{source_status['source_errors']} / {source_check['sources']} 异常（{source_check['checked_at']}）"
    if source_check["duration_ms"] is not None:
        source_summary += f" · 采集用时 {source_check['duration_ms'] / 1000:.1f} 秒"
    if source_check["latest_mode"] == "offline":
        source_summary += " · 最近一次为离线运行"
    if source_status["deferred_candidates"]:
        source_summary += f" · 待续采 {source_status['deferred_candidates']} 条"
    lines = [
        "---", "type: dashboard", f'updated: "{today()}"', "---", "", "# 知识流入流水线", "",
        "> [!INFO] 使用方式", "> 点击左侧丝带的 **KnowledgeFlow** 图标，或在终端运行 `./kb.sh run`。自动文章直接进入对应主题目录，并保留来源与删除防回流标记。", "",
        "## 当前状态", "",
        f"- 候选总数：**{len(candidates)}**", f"- 待处理：**{len(pending)}**", f"- 已自动入库：**{len(published)}**", f"- 已过滤：**{len(rejected)}**", f"- 来源检查：{source_summary}", "",
        "## 最近自动入库", "",
    ]
    recent = list(reversed(published[-20:]))
    lines.extend([f"- [[{row['path'][:-3]}]]" for row in recent] or ["- 暂无。运行一次流水线后会出现在这里。"])
    lines += ["", "## 待处理候选", ""]
    lines.extend([f"- **{row['quality']['overall']}** · [{row['title']}]({row['url']}) · `{row['id']}`" for row in pending[:30]] or ["- 无待处理候选。"])
    lines += ["", "## 固定来源", ""]
    lines.extend([f"- **{s['title']}** · {s['tier']} 级 · {'启用' if s.get('active', True) else '停用'} · [主页]({s.get('homepage', s['url'])})" for s in config["sources"]])
    target = store.vault / config["inbox_note"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", "utf-8")
    status = {"updated_at": utc_now(), "candidates": len(candidates), "pending": len(pending), "published": len(published), "rejected": len(rejected), "inbox_note": config["inbox_note"], **source_status}
    save_json(store.data / "status.json", status)
    return status


def health(store: Store) -> dict[str, Any]:
    from .agent_tools import field_list, field_str, parse_fields, split_frontmatter

    store.config()
    errors: list[str] = []
    generated = 0
    for path in store.vault.rglob("*.md"):
        relative = path.relative_to(store.vault)
        if any(part.startswith(".") for part in relative.parts):
            continue
        try:
            frontmatter, _ = split_frontmatter(path.read_text("utf-8-sig"))
        except (OSError, UnicodeError) as error:
            errors.append(f"{relative} unreadable ({type(error).__name__})")
            continue
        fields = parse_fields(frontmatter)
        if fields.get("auto_ingested") is not True:
            continue
        generated += 1
        for field in ("candidate_id", "review_status", "verification"):
            if not field_str(fields, field).strip():
                errors.append(f"{relative} missing {field}")
        if not field_list(fields, "sources"):
            errors.append(f"{relative} missing sources")
    report = {"checked_at": utc_now(), "healthy": not errors, "generated_notes": generated, "metadata_errors": errors, **_source_status(store)}
    save_json(store.data / "health_latest.json", report)
    return report


def run(store: Store, *, offline: bool = False, retry_rejected: bool = False) -> dict[str, Any]:
    from .agent_tools import build_hot_cache

    sync_report = sync(store, offline=offline)
    promote_report = promote(store, retry_rejected=retry_rejected, run_mode="offline" if offline else "online")
    dashboard = render_dashboard(store)
    hot_cache = build_hot_cache(store)
    health_report = health(store)
    report = {
        "ran_at": utc_now(),
        "sync": sync_report,
        "promote": promote_report,
        "dashboard": dashboard,
        "hot_cache": hot_cache,
        "health": health_report,
    }
    save_json(store.data / "run_latest.json", report)
    return report
