"""Faster pages (DECISIONS D76): the dashboard's data changes a few times a day, its pages were rebuilt on every click.

``data_stamp`` is a fingerprint of everything a page reads from the private home – the price store, the feeds, the
research book, the judgement log, the cases and reports, the desk, the chief and the state files – plus today's date.
Reading it costs a few directory listings. Two things hang on it:

- :class:`PageCache` keeps a rendered page until the fingerprint changes, ten minutes pass, or any form is posted;
- :func:`memo` keeps the result of a slow, read-only computation (the signal indicators, the news ranking) for as long
  as its own key is the same.

Neither ever serves something computed from older data than the fingerprint says: a changed file is a new key.
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from datetime import date
from pathlib import Path

from osloquant import judgements as jg

#: files and folders under the home whose change means the pages may change; folders are listed one level down
#: dashboard_state.json is left out on purpose: every front-page visit writes it (signals seen), only the front page reads
#: it, and the front page is never cached – watching it would empty the cache on every visit to «I dag»
WATCH_FILES = ("researchbook.yaml", "judgements.jsonl", "watchlist.yaml", "dashboard.yaml", "coverage.yaml", "reports.yaml")
WATCH_DIRS = ("data", "feeds", "cases", "cases/reports_pdf", "desk", "chief", "signals", "funds", "weekly", "reports")
TTL_SECONDS = 1800        # a page is rebuilt at the latest every half hour (relative dates, «for x min siden»)
#: switched off by the test suite (tests/conftest.py), whose fixtures change data without touching files
ENABLED = True


def _stat(p: Path) -> tuple:
    try:
        s = p.stat()
        return (s.st_mtime_ns, s.st_size)
    except OSError:
        return (0, 0)


def data_stamp(home: Path | None = None) -> tuple:
    """A fingerprint of the home's data: changes whenever a watched file or a file in a watched folder changes."""
    home = home or jg.home()
    parts: list = [date.today().isoformat()]
    for name in WATCH_FILES:
        parts.append(_stat(home / name))
    for d in WATCH_DIRS:
        folder = home / d
        newest, count = 0, 0
        try:
            with os.scandir(folder) as it:
                for e in it:
                    try:
                        st = e.stat()
                    except OSError:
                        continue
                    count += 1
                    newest = max(newest, st.st_mtime_ns)
                    if e.is_dir():                                   # a report folder per company: its own files count
                        try:
                            with os.scandir(e.path) as sub:
                                for f in sub:
                                    newest = max(newest, f.stat().st_mtime_ns)
                        except OSError:
                            pass
        except OSError:
            pass
        parts.append((d, newest, count))
    return tuple(parts)


class PageCache:
    """Rendered GET pages, keyed by path and query; dropped when the data stamp changes, after ``ttl`` seconds, or on
    :meth:`clear` (any POST). Thread-safe; at most ``size`` pages, least recently used out first."""

    def __init__(self, size: int = 300, ttl: float = TTL_SECONDS):
        self.size, self.ttl = size, ttl
        self._d: OrderedDict[str, tuple] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key: str, stamp: tuple):
        with self._lock:
            hit = self._d.get(key)
            if hit and hit[0] == stamp and time.monotonic() - hit[1] < self.ttl:
                self._d.move_to_end(key)
                self.hits += 1
                return hit[2], hit[3]
            self.misses += 1
            return None

    def put(self, key: str, stamp: tuple, body: bytes, mimetype: str) -> None:
        with self._lock:
            self._d[key] = (stamp, time.monotonic(), body, mimetype)
            self._d.move_to_end(key)
            while len(self._d) > self.size:
                self._d.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._d.clear()

    def __len__(self) -> int:
        return len(self._d)


_memo: dict = {}
_memo_lock = threading.Lock()


def memo(name: str, key, compute):
    """``compute()`` once per ``(name, key)``; the newest key per name is kept (one entry per name)."""
    if not ENABLED:
        return compute()
    with _memo_lock:
        hit = _memo.get(name)
        if hit is not None and hit[0] == key:
            return hit[1]
    value = compute()
    with _memo_lock:
        _memo[name] = (key, value)
    return value


def clear_memo() -> None:
    with _memo_lock:
        _memo.clear()
