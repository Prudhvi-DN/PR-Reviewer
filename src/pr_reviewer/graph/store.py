"""SQLite cache of per-file facts, keyed by blob sha.

Re-indexing only parses files whose content changed since the last run, so
keeping the develop baseline fresh after each merge is cheap.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, Optional

from .model import FileFacts

# Bump when indexer output changes shape; invalidates every cached file.
INDEX_VERSION = "12"
# Busy timeout: a second process (UI + CLI, two pipeline jobs sharing a cache) waits instead of failing at once.
BUSY_TIMEOUT_S = 30


class FactStore:
    """One index run is one transaction: put()/delete()/set_json() never commit on their own, only commit() does (the
    indexer calls it once, at the end). With WAL, readers keep seeing the previous complete baseline while the indexer
    writes, and never a half-updated one (new facts with an old `base:<role>` ref, or removed files still present);
    an index run that fails part-way is rolled back on close. `batch_size` is accepted for compatibility and ignored."""

    def __init__(self, path: Path, batch_size: Optional[int] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=BUSY_TIMEOUT_S)
        self.db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_S * 1000}")
        try:  # readers (the UI, a review) never block the indexer and vice versa
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:  # e.g. a file system without shared memory: keep the default journal
            pass
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS files (
                repo TEXT NOT NULL, path TEXT NOT NULL, sha TEXT NOT NULL,
                facts TEXT NOT NULL, PRIMARY KEY (repo, path)
            );
            """
        )
        if self.get_meta("index_version") != INDEX_VERSION:
            self.db.execute("DELETE FROM files")
            self.set_meta("index_version", INDEX_VERSION)
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ── meta ──
    def get_meta(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def get_json(self, key: str, default=None):
        raw = self.get_meta(key)
        return json.loads(raw) if raw else default

    def set_json(self, key: str, value) -> None:
        self.set_meta(key, json.dumps(value))

    # ── file facts ──
    def shas(self, repo: str) -> dict[str, str]:
        return dict(self.db.execute("SELECT path, sha FROM files WHERE repo = ?", (repo,)).fetchall())

    def put(self, sha: str, facts: FileFacts) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO files (repo, path, sha, facts) VALUES (?, ?, ?, ?)",
            (facts.repo, facts.path, sha, json.dumps(facts.to_dict())),
        )


    def delete(self, repo: str, paths: Iterable[str]) -> None:
        self.db.executemany("DELETE FROM files WHERE repo = ? AND path = ?", [(repo, p) for p in paths])

    def load(self, repo: Optional[str] = None) -> list[FileFacts]:
        if repo:
            rows = self.db.execute("SELECT facts FROM files WHERE repo = ? ORDER BY path", (repo,))
        else:
            rows = self.db.execute("SELECT facts FROM files ORDER BY repo, path")
        return [FileFacts.from_dict(json.loads(r[0])) for r in rows]

    def snapshot(self, keys: Iterable[str] = ()) -> tuple[list[FileFacts], dict]:
        """All file facts and the given meta values (JSON) read in one read transaction, so they belong to the same
        index run even while an indexer commits."""
        in_tx = self.db.in_transaction
        if not in_tx:
            self.db.execute("BEGIN")
        try:
            facts = self.load()
            meta = {k: self.get_json(k) for k in keys}
        finally:
            if not in_tx:
                self.db.commit()
        return facts, meta

    def commit(self) -> None:
        self.db.commit()
