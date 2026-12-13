"""Bound concurrent source-list reads and deliver outcomes in configured order."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit


@dataclass
class FetchOutcome:
    started_at: str
    elapsed_ms: int
    value: object
    error: Exception | None


def _read(source, fetch, gate):
    with gate:
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        start = monotonic()
        try:
            value = fetch(source, started_at)
        except Exception as error:
            return FetchOutcome(started_at, round((monotonic() - start) * 1000), None, error)
        return FetchOutcome(started_at, round((monotonic() - start) * 1000), value, None)


def ordered_fetch(sources, fetch, workers=4):
    """Fetch only the listing in workers. The caller owns all ledger writes and deduplication."""
    if not sources:
        return
    if isinstance(workers, bool) or not isinstance(workers, int) or not 1 <= workers <= 8:
        raise ValueError("source_fetch_workers must be an integer from 1 to 8")
    workers = min(workers, len(sources))
    if workers == 1:
        gate = Lock()
        for source in sources:
            yield source, _read(source, fetch, gate)
        return

    gates = {}
    queue = iter(sources)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def submit(source):
            try:
                host = urlsplit(source.get("endpoint") or source.get("url") or "").hostname
            except ValueError:
                host = None  # The adapter will report the invalid URL.
            if host not in gates:
                gates[host] = Lock()
            return source, pool.submit(_read, source, fetch, gates[host])

        # Buffer one extra group so other readers can work while an earlier listing is slow.
        pending = deque(submit(source) for source in islice(queue, 2 * workers))
        while pending:
            source, future = pending.popleft()
            outcome = future.result()
            following = next(queue, None)
            if following is not None:
                pending.append(submit(following))
            yield source, outcome
