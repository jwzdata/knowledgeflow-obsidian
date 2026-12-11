"""Read candidate history for the Obsidian review panel and CLI."""

from datetime import date, datetime
from pathlib import Path

from .agent_tools import parse_fields
from .pipeline import Store, load_jsonl


def note_path(vault: Path, relative: str) -> Path | None:
    if not relative:
        return None
    path = (vault / relative).resolve()
    if path.is_relative_to(vault.resolve()) and path.suffix == ".md" and path.is_file():
        return path
    return None


def candidates(store: Store, view: str, source: str, offset: int, limit: int) -> dict:
    first_publication = {}
    decisions = {}
    for event in load_jsonl(store.data / "decisions.jsonl"):
        identifier = event["candidate_id"]
        decisions[identifier] = event
        if event["decision"] == "published" and event.get("decided_at"):
            stamp = datetime.fromisoformat(event["decided_at"]).astimezone()
            first_publication[identifier] = min(stamp, first_publication.get(identifier, stamp))

    rows = []
    local_today = date.today()
    for item in load_jsonl(store.data / "candidates.jsonl"):
        if source and item["source_id"] != source:
            continue
        identifier = item["id"]
        decision = decisions.get(identifier, {})
        state = decision.get("decision", "pending")
        stamp = first_publication.get(identifier)
        score = item.get("quality", {}).get("overall", 0)
        if view == "today" and (state != "published" or not stamp or stamp.date() != local_today):
            continue
        if view == "priority" and (state != "published" or score < 75):
            continue
        relative = decision.get("path", "")
        path = note_path(store.vault, relative) if state == "published" else None
        if view == "priority":
            if not path:
                continue
            # Review status lives in frontmatter. Large article bodies are not needed here.
            with path.open(encoding="utf-8-sig") as handle:
                lines = []
                if handle.readline().rstrip() == "---":
                    for line in handle:
                        if line.rstrip() == "---":
                            break
                        lines.append(line)
                fields = parse_fields("".join(lines))
            if fields.get("review_status") == "reviewed" or decision.get("review_status") == "reviewed":
                continue
        rows.append(
            {
                "id": identifier,
                "title": item.get("title_zh") or item["title"],
                "source": item.get("source_title") or item["source_id"],
                "status": state,
                "score": score,
                "path": relative if path else "",
                "url": item["url"],
                "first_published": stamp.isoformat() if stamp else "",
                "discovered_at": item.get("discovered_at", ""),
            }
        )
    if view == "priority":
        rows.sort(key=lambda r: (r["score"], r["first_published"], r["id"]), reverse=True)
    else:
        rows.sort(
            key=lambda r: (r["first_published"] if view == "today" else r["discovered_at"], r["id"]),
            reverse=True,
        )
    offset = max(0, offset)
    return {"count": len(rows), "offset": offset, "results": rows[offset : offset + min(100, max(1, limit))]}
