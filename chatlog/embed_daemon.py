#!/usr/bin/env python3
"""Local embedding store and auto-idle Unix-socket daemon for chatlog.

Runs inside the uv-managed venv (~/.cache/chatlog/embed-venv) so the main `chatlog`
CLI stays pure stdlib with zero startup overhead when embeddings are off.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import socketserver
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

import numpy as np

HOME = Path.home()
CACHE_DIR = HOME / ".cache" / "chatlog"
DEFAULT_INDEX_DB = CACHE_DIR / "index.sqlite"
DEFAULT_EMBED_DB = CACHE_DIR / "embeddings.sqlite"
DEFAULT_LOCK_PATH = CACHE_DIR / "embed.lock"
DEFAULT_SOCK_PATH = CACHE_DIR / "embed.sock"
DEFAULT_PID_PATH = CACHE_DIR / "embed.pid"
DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_IDLE_TIMEOUT = 600
CHUNK_VERSION = 1

MAX_USER_CHARS = 700
MAX_ASST_CHARS = 900
EXTRA_CHUNK_WINDOW = 1400
MAX_EXTRA_CHUNKS_PER_EXCHANGE = 2


class ChunkMeta(NamedTuple):
    id: int
    source: str
    session_id: str
    role: str
    project: str
    title: str
    seq_start: int
    seq_end: int
    ts: float
    user_preview: str
    asst_preview: str


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if path in (Path("/"), Path("/tmp"), Path("/private/tmp"), HOME):
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _chmod_0600(path: Path) -> None:
    try:
        if path.exists() and not path.is_symlink():
            os.chmod(path, 0o600)
    except OSError:
        pass


def shorten_home(s: str | None) -> str:
    if not s:
        return ""
    h = str(HOME)
    return s.replace(h, "~", 1) if s.startswith(h) else s


def _clean_preview(text: str, max_chars: int) -> str:
    s = " ".join(text.split())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 3].rstrip() + "..."


def _project_label(project: str) -> str:
    if not project:
        return ""
    p = shorten_home(project).rstrip("/")
    parts = [x for x in p.split("/") if x and x != "~"]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else p)


def build_exchange_chunks(
    source: str,
    session_id: str,
    role: str,
    project: str,
    title: str,
    turns: list[tuple[int, int, float | None, str, str]],
) -> list[dict[str, Any]]:
    """Group ordered turns [(id, seq, ts, speaker, text), ...] into exchange chunks.

    Each user turn is paired with the assistant turns that immediately follow it.
    Long exchanges emit up to MAX_EXTRA_CHUNKS_PER_EXCHANGE additional windows so
    important details later in a response remain searchable without huge log dumps
    polluting the index.
    """
    if not turns:
        return []

    exchanges: list[list[tuple[int, int, float | None, str, str]]] = []
    cur: list[tuple[int, int, float | None, str, str]] = []
    for t in turns:
        speaker = t[3]
        if speaker == "user" and cur:
            exchanges.append(cur)
            cur = [t]
        else:
            cur.append(t)
    if cur:
        exchanges.append(cur)

    header_parts = [p for p in (_project_label(project), (title or "").strip()[:120]) if p]
    header = " | ".join(header_parts)

    chunks: list[dict[str, Any]] = []
    for ex in exchanges:
        user_texts = [t[4].strip() for t in ex if t[3] == "user" and t[4].strip()]
        asst_texts = [t[4].strip() for t in ex if t[3] != "user" and t[4].strip()]
        user_full = "\n".join(user_texts)
        asst_full = "\n".join(asst_texts)
        if not user_full and not asst_full:
            continue

        seq_start = ex[0][1]
        seq_end = ex[-1][1]
        max_turn_id = max(t[0] for t in ex)
        ts_vals = [t[2] for t in ex if t[2]]
        ts = float(ts_vals[-1]) if ts_vals else 0.0
        ended_with_user = 1 if ex[-1][3] == "user" else 0

        user_preview = _clean_preview(user_full, 160)
        asst_preview = _clean_preview(asst_full, 220)

        parts: list[str] = []
        if header:
            parts.append(header)
        if user_full:
            parts.append(f"User: {user_full[:MAX_USER_CHARS]}")
        if asst_full:
            parts.append(f"Assistant: {asst_full[:MAX_ASST_CHARS]}")
        primary_text = "\n".join(parts)

        chunks.append(
            {
                "source": source,
                "session_id": session_id,
                "role": role,
                "project": project,
                "title": title,
                "seq_start": seq_start,
                "seq_end": seq_end,
                "chunk_idx": 0,
                "max_turn_id": max_turn_id,
                "ts": ts,
                "ended_with_user": ended_with_user,
                "user_preview": user_preview,
                "asst_preview": asst_preview,
                "embed_text": primary_text,
            }
        )

        # Emit up to MAX_EXTRA_CHUNKS_PER_EXCHANGE additional windows for long assistant replies
        if len(asst_full) > MAX_ASST_CHARS + 300:
            offset = MAX_ASST_CHARS
            emitted = 0
            while offset < len(asst_full) and emitted < MAX_EXTRA_CHUNKS_PER_EXCHANGE:
                # Snap start to next whitespace boundary so previews never begin mid-word
                if offset > 0 and not asst_full[offset - 1].isspace():
                    ws = asst_full.find(" ", offset, offset + 40)
                    if ws != -1:
                        offset = ws + 1
                window = asst_full[offset : offset + EXTRA_CHUNK_WINDOW]
                if len(window.strip()) < 80:
                    break
                extra_parts = []
                if header:
                    extra_parts.append(header)
                if user_preview:
                    extra_parts.append(f"User: {user_preview}")
                extra_parts.append(f"Assistant (cont.): {window}")
                chunks.append(
                    {
                        "source": source,
                        "session_id": session_id,
                        "role": role,
                        "project": project,
                        "title": title,
                        "seq_start": seq_start,
                        "seq_end": seq_end,
                        "chunk_idx": emitted + 1,
                        "max_turn_id": max_turn_id,
                        "ts": ts,
                        "ended_with_user": ended_with_user,
                        "user_preview": user_preview,
                        "asst_preview": "..." + _clean_preview(window, 217),
                        "embed_text": "\n".join(extra_parts),
                    }
                )
                offset += EXTRA_CHUNK_WINDOW - 200
                emitted += 1

    return chunks


def _migrate_and_dedupe_embed_db(conn: sqlite3.Connection) -> None:
    """Idempotently add chunk_idx/min_turn_id columns and clean duplicate chunk rows."""
    emb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(embedded_sessions)").fetchall()}
    if "min_turn_id" not in emb_cols:
        conn.execute("ALTER TABLE embedded_sessions ADD COLUMN min_turn_id INTEGER NOT NULL DEFAULT 0")

    chunk_cols = {r["name"] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    added_chunk_idx = False
    if "chunk_idx" not in chunk_cols:
        conn.execute("ALTER TABLE chunks ADD COLUMN chunk_idx INTEGER NOT NULL DEFAULT 0")
        added_chunk_idx = True

    has_unique_idx = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_chunks_unique'").fetchone()
    )
    if not added_chunk_idx and has_unique_idx:
        return

    # 1. Remove stale max_turn_id copies left behind when a session was re-parsed.
    conn.execute(
        """
        DELETE FROM chunks
        WHERE id IN (
            SELECT c.id
            FROM chunks c
            JOIN (
                SELECT source, session_id, seq_start, seq_end, MAX(max_turn_id) AS keep_tid
                FROM chunks
                GROUP BY source, session_id, seq_start, seq_end
                HAVING COUNT(DISTINCT max_turn_id) > 1
            ) k
              ON c.source = k.source AND c.session_id = k.session_id
             AND c.seq_start = k.seq_start AND c.seq_end = k.seq_end
            WHERE c.max_turn_id < k.keep_tid
        )
        """
    )

    # 2. Remove exact duplicate chunks (e.g. from interrupted mid-session commits).
    conn.execute(
        """
        DELETE FROM chunks
        WHERE id NOT IN (
            SELECT MAX(id)
            FROM chunks
            GROUP BY source, session_id, seq_start, seq_end, user_preview, asst_preview
        )
        """
    )

    # 3. Assign chunk_idx (0, 1, 2, ...) to surviving multi-window legacy exchanges.
    if added_chunk_idx:
        multi = conn.execute(
            """
            SELECT source, session_id, seq_start, seq_end
            FROM chunks
            GROUP BY source, session_id, seq_start, seq_end
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        for g in multi:
            crows = conn.execute(
                """
                SELECT id FROM chunks
                WHERE source = ? AND session_id = ? AND seq_start = ? AND seq_end = ?
                ORDER BY id ASC
                """,
                (g["source"], g["session_id"], g["seq_start"], g["seq_end"]),
            ).fetchall()
            for idx_val, cr in enumerate(crows):
                if idx_val > 0:
                    conn.execute("UPDATE chunks SET chunk_idx = ? WHERE id = ?", (idx_val, cr["id"]))

    # 4. Ensure (source, session_id, seq_start, seq_end, chunk_idx) is unique before creating index.
    conn.execute(
        """
        DELETE FROM chunks
        WHERE id NOT IN (
            SELECT MAX(id)
            FROM chunks
            GROUP BY source, session_id, seq_start, seq_end, chunk_idx
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chunks_unique "
        "ON chunks(source, session_id, seq_start, seq_end, chunk_idx)"
    )
    conn.commit()


def open_embed_db(embed_db_path: Path, model_name: str) -> sqlite3.Connection:
    _ensure_private_dir(embed_db_path.parent)
    conn = sqlite3.connect(str(embed_db_path), timeout=20.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")

    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    cur_model = conn.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
    cur_ver = conn.execute("SELECT value FROM meta WHERE key = 'chunk_version'").fetchone()

    needs_reset = (
        cur_model is None
        or cur_model["value"] != model_name
        or cur_ver is None
        or cur_ver["value"] != str(CHUNK_VERSION)
    )
    if needs_reset:
        conn.executescript(
            """
            DROP TABLE IF EXISTS chunks;
            DROP TABLE IF EXISTS embedded_sessions;
            CREATE TABLE embedded_sessions (
                source TEXT NOT NULL,
                session_id TEXT NOT NULL,
                min_turn_id INTEGER NOT NULL DEFAULT 0,
                max_turn_id INTEGER NOT NULL DEFAULT 0,
                last_seq_start INTEGER NOT NULL DEFAULT 0,
                ended_with_user INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (source, session_id)
            );
            CREATE TABLE chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                project TEXT NOT NULL,
                title TEXT NOT NULL,
                seq_start INTEGER NOT NULL,
                seq_end INTEGER NOT NULL,
                chunk_idx INTEGER NOT NULL DEFAULT 0,
                max_turn_id INTEGER NOT NULL,
                ts REAL NOT NULL,
                user_preview TEXT NOT NULL,
                asst_preview TEXT NOT NULL,
                vec BLOB NOT NULL
            );
            CREATE INDEX idx_chunks_sess ON chunks(source, session_id);
            CREATE INDEX idx_chunks_ts ON chunks(ts DESC);
            CREATE UNIQUE INDEX idx_chunks_unique ON chunks(source, session_id, seq_start, seq_end, chunk_idx);
            """
        )
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('model', ?)", (model_name,))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('chunk_version', ?)", (str(CHUNK_VERSION),))
        conn.commit()
    else:
        _migrate_and_dedupe_embed_db(conn)
    _chmod_0600(embed_db_path)
    return conn


def _normalize_f16(vec: np.ndarray) -> np.ndarray:
    v = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(v))
    if norm > 0.0:
        v = v / norm
    return v.astype(np.float16)


class EmbeddingEngine:
    """Wraps a local embedding model, SQLite vector store, and in-memory search matrix."""

    def __init__(
        self,
        index_db_path: Path = DEFAULT_INDEX_DB,
        embed_db_path: Path = DEFAULT_EMBED_DB,
        lock_path: Path = DEFAULT_LOCK_PATH,
        model_name: str = DEFAULT_MODEL,
        embed_passages_fn: Callable[[list[str]], list[np.ndarray]] | None = None,
        embed_query_fn: Callable[[str], np.ndarray] | None = None,
    ) -> None:
        self.index_db_path = Path(index_db_path)
        self.embed_db_path = Path(embed_db_path)
        self.lock_path = Path(lock_path)
        self.model_name = model_name
        self._model = None
        self._embed_passages_fn = embed_passages_fn
        self._embed_query_fn = embed_query_fn

        # In-memory cache of chunks for fast vectorized search
        self._loaded_max_chunk_id = 0
        self._chunk_count = 0
        self._dim = 0
        self._vecs: np.ndarray | None = None  # shape (N, dim) float32 normalized
        self._meta: list[ChunkMeta] = []
        self._op_lock = threading.Lock()

        self.embed_conn = open_embed_db(self.embed_db_path, self.model_name)
        self._load_memory_cache(full=True)

    def _ensure_model(self) -> Any:
        if self._model is None:
            from fastembed import TextEmbedding

            threads = max(1, min(8, os.cpu_count() or 4))
            self._model = TextEmbedding(self.model_name, threads=threads)
        return self._model

    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        if not texts:
            return []
        if self._embed_passages_fn is not None:
            return self._embed_passages_fn(texts)
        model = self._ensure_model()
        return [np.asarray(v, dtype=np.float32) for v in model.embed(texts, batch_size=64)]

    def embed_query(self, query: str) -> np.ndarray:
        if self._embed_query_fn is not None:
            return np.asarray(self._embed_query_fn(query), dtype=np.float32)
        model = self._ensure_model()
        vecs = list(model.query_embed(query))
        return np.asarray(vecs[0], dtype=np.float32)

    def _load_memory_cache(self, full: bool = False) -> None:
        if full:
            self._loaded_max_chunk_id = 0
            self._meta = []
            self._vecs = None
            self._chunk_count = 0

        rows = self.embed_conn.execute(
            """
            SELECT id, source, session_id, role, project, title,
                   seq_start, seq_end, ts, user_preview, asst_preview, vec
            FROM chunks
            WHERE id > ?
            ORDER BY id ASC
            """,
            (self._loaded_max_chunk_id,),
        ).fetchall()

        # Detect if deletions occurred (count mismatch)
        db_cnt = self.embed_conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        if not full and db_cnt != self._chunk_count + len(rows):
            self._load_memory_cache(full=True)
            return

        if not rows:
            return

        new_vecs: list[np.ndarray] = []
        for r in rows:
            v = np.frombuffer(r["vec"], dtype=np.float16).astype(np.float32)
            new_vecs.append(v)
            self._meta.append(
                ChunkMeta(
                    id=r["id"],
                    source=r["source"],
                    session_id=r["session_id"],
                    role=r["role"],
                    project=r["project"],
                    title=r["title"],
                    seq_start=r["seq_start"],
                    seq_end=r["seq_end"],
                    ts=r["ts"],
                    user_preview=r["user_preview"],
                    asst_preview=r["asst_preview"],
                )
            )
            self._loaded_max_chunk_id = r["id"]

        arr = np.vstack(new_vecs)
        self._dim = arr.shape[1]
        if self._vecs is None:
            self._vecs = arr
        else:
            self._vecs = np.vstack([self._vecs, arr])
        self._chunk_count = len(self._meta)

    def sync(
        self,
        sources: list[str] | None = None,
        roles: list[str] | None = None,
        since_ts: float | None = None,
        project: str | None = None,
        batch_size: int = 128,
    ) -> dict[str, Any]:
        """Incrementally embed any new turns from index.sqlite into embeddings.sqlite."""
        t0 = time.time()
        sources = sources or ["claude", "codex", "agy"]
        roles = roles or ["interactive"]

        if not self.index_db_path.is_file():
            return {"sessions_updated": 0, "chunks_added": 0, "total_chunks": self._chunk_count, "seconds": 0.0}

        with self._op_lock:
            _ensure_private_dir(self.lock_path.parent)
            with open(self.lock_path, "w") as lock_fh:
                _chmod_0600(self.lock_path)
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    return self._sync_locked(sources, roles, since_ts, project, batch_size, t0)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _commit_session_group(
        self,
        group: list[dict[str, Any]],
        batch_size: int,
    ) -> tuple[int, bool]:
        """Embed all chunks for a batch of complete sessions and commit atomically."""
        group_chunks = [c for job in group for c in job["chunks"]]
        embedded_rows: list[tuple[Any, ...]] = []
        for i in range(0, len(group_chunks), batch_size):
            sub = group_chunks[i : i + batch_size]
            vecs = self.embed_passages([c["embed_text"] for c in sub])
            for c, v in zip(sub, vecs):
                vf16 = _normalize_f16(v)
                embedded_rows.append(
                    (
                        c["source"],
                        c["session_id"],
                        c["role"],
                        c["project"],
                        c["title"],
                        c["seq_start"],
                        c["seq_end"],
                        c["chunk_idx"],
                        c["max_turn_id"],
                        c["ts"],
                        c["user_preview"],
                        c["asst_preview"],
                        vf16.tobytes(),
                    )
                )

        deleted_any = False
        try:
            for job in group:
                if job["delete_mode"] == "all":
                    self.embed_conn.execute(
                        "DELETE FROM chunks WHERE source = ? AND session_id = ?",
                        (job["source"], job["session_id"]),
                    )
                    deleted_any = True
                elif job["delete_mode"] == "tail":
                    self.embed_conn.execute(
                        "DELETE FROM chunks WHERE source = ? AND session_id = ? AND seq_start >= ?",
                        (job["source"], job["session_id"], job["tail_seq"]),
                    )
                    deleted_any = True
            if embedded_rows:
                self.embed_conn.executemany(
                    """
                    INSERT INTO chunks(
                        source, session_id, role, project, title,
                        seq_start, seq_end, chunk_idx, max_turn_id, ts,
                        user_preview, asst_preview, vec
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    embedded_rows,
                )
            self.embed_conn.executemany(
                """
                INSERT OR REPLACE INTO embedded_sessions(
                    source, session_id, min_turn_id, max_turn_id, last_seq_start, ended_with_user, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [job["session_update"] for job in group],
            )
            self.embed_conn.commit()
        except Exception:
            self.embed_conn.rollback()
            raise
        return len(embedded_rows), deleted_any

    def _sync_locked(
        self,
        sources: list[str],
        roles: list[str],
        since_ts: float | None,
        project: str | None,
        batch_size: int,
        t0: float,
    ) -> dict[str, Any]:
        session_jobs: list[dict[str, Any]] = []
        with contextlib.closing(sqlite3.connect(f"file:{self.index_db_path}?mode=ro", uri=True, timeout=15.0)) as idx_conn:
            idx_conn.row_factory = sqlite3.Row
            clauses = [
                f"s.source IN ({','.join('?' for _ in sources)})",
                f"s.role IN ({','.join('?' for _ in roles)})",
            ]
            params: list[Any] = list(sources) + list(roles)
            if since_ts is not None:
                clauses.append("s.updated_at >= ?")
                params.append(since_ts)
            if project:
                clauses.append("LOWER(s.project) LIKE ?")
                params.append(f"%{project.lower()}%")

            sess_rows = idx_conn.execute(
                f"""
                SELECT s.source, s.session_id, s.role, s.project, s.title, s.updated_at,
                       MIN(t.id) AS min_turn_id, MAX(t.id) AS max_turn_id
                FROM sessions s
                JOIN turns t ON t.source = s.source AND t.session_id = s.session_id
                WHERE {' AND '.join(clauses)}
                GROUP BY s.source, s.session_id
                ORDER BY s.updated_at DESC
                """,
                params,
            ).fetchall()

            existing = {
                (r["source"], r["session_id"]): (
                    r["min_turn_id"],
                    r["max_turn_id"],
                    r["last_seq_start"],
                    r["ended_with_user"],
                )
                for r in self.embed_conn.execute(
                    "SELECT source, session_id, min_turn_id, max_turn_id, last_seq_start, ended_with_user FROM embedded_sessions"
                ).fetchall()
            }

            for sr in sess_rows:
                key = (sr["source"], sr["session_id"])
                cur_min_tid = sr["min_turn_id"]
                cur_max_tid = sr["max_turn_id"]
                prev = existing.get(key)
                if prev and prev[1] == cur_max_tid and (prev[0] == 0 or prev[0] == cur_min_tid):
                    continue

                delete_mode: str | None = None
                tail_seq = 0
                if prev:
                    prev_min_tid, prev_max_tid, prev_last_seq_start, prev_ended_with_user = prev
                    reparsed = cur_max_tid < prev_max_tid or (prev_min_tid > 0 and cur_min_tid != prev_min_tid)
                    if not reparsed and prev_min_tid == 0:
                        # Legacy rows lack min_turn_id; detect re-parses when new turn IDs carry earlier seqs.
                        new_min = idx_conn.execute(
                            "SELECT MIN(seq) FROM turns WHERE source = ? AND session_id = ? AND id > ?",
                            (sr["source"], sr["session_id"], prev_max_tid),
                        ).fetchone()[0]
                        if new_min is not None:
                            cutoff = prev_last_seq_start if prev_ended_with_user == 1 else prev_last_seq_start + 1
                            if new_min < cutoff:
                                reparsed = True

                    if reparsed:
                        delete_mode = "all"
                        turn_rows = idx_conn.execute(
                            "SELECT id, seq, ts, speaker, text FROM turns WHERE source = ? AND session_id = ? ORDER BY seq ASC",
                            (sr["source"], sr["session_id"]),
                        ).fetchall()
                    elif prev_ended_with_user == 1:
                        delete_mode = "tail"
                        tail_seq = prev_last_seq_start
                        turn_rows = idx_conn.execute(
                            "SELECT id, seq, ts, speaker, text FROM turns WHERE source = ? AND session_id = ? AND seq >= ? ORDER BY seq ASC",
                            (sr["source"], sr["session_id"], prev_last_seq_start),
                        ).fetchall()
                    else:
                        turn_rows = idx_conn.execute(
                            "SELECT id, seq, ts, speaker, text FROM turns WHERE source = ? AND session_id = ? AND id > ? ORDER BY seq ASC",
                            (sr["source"], sr["session_id"], prev_max_tid),
                        ).fetchall()
                else:
                    turn_rows = idx_conn.execute(
                        "SELECT id, seq, ts, speaker, text FROM turns WHERE source = ? AND session_id = ? ORDER BY seq ASC",
                        (sr["source"], sr["session_id"]),
                    ).fetchall()

                turns_list = [(r["id"], r["seq"], r["ts"], r["speaker"], r["text"]) for r in turn_rows]
                chunks = build_exchange_chunks(
                    sr["source"],
                    sr["session_id"],
                    sr["role"],
                    sr["project"] or "",
                    sr["title"] or "",
                    turns_list,
                )
                if chunks:
                    last_c = chunks[-1]
                    session_update = (
                        sr["source"],
                        sr["session_id"],
                        cur_min_tid,
                        cur_max_tid,
                        last_c["seq_start"],
                        last_c["ended_with_user"],
                        float(sr["updated_at"] or 0.0),
                    )
                else:
                    session_update = (
                        sr["source"],
                        sr["session_id"],
                        cur_min_tid,
                        cur_max_tid,
                        0,
                        0,
                        float(sr["updated_at"] or 0.0),
                    )
                session_jobs.append(
                    {
                        "source": sr["source"],
                        "session_id": sr["session_id"],
                        "delete_mode": delete_mode,
                        "tail_seq": tail_seq,
                        "chunks": chunks,
                        "session_update": session_update,
                    }
                )

        chunks_added = 0
        deleted_any = False
        commit_threshold = max(batch_size, 512)
        group: list[dict[str, Any]] = []
        group_chunks = 0
        for job in session_jobs:
            group.append(job)
            group_chunks += len(job["chunks"])
            if group_chunks >= commit_threshold:
                added, del_flag = self._commit_session_group(group, batch_size)
                chunks_added += added
                deleted_any = deleted_any or del_flag
                group = []
                group_chunks = 0
        if group:
            added, del_flag = self._commit_session_group(group, batch_size)
            chunks_added += added
            deleted_any = deleted_any or del_flag

        self._load_memory_cache(full=deleted_any)
        return {
            "sessions_updated": len(session_jobs),
            "chunks_added": chunks_added,
            "total_chunks": self._chunk_count,
            "seconds": round(time.time() - t0, 3),
        }

    def search(
        self,
        query: str,
        top_k: int = 40,
        sources: list[str] | None = None,
        roles: list[str] | None = None,
        since_ts: float | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.time()
        sources_set = set(sources or ["claude", "codex", "agy"])
        roles_set = set(roles or ["interactive"])
        proj_sub = project.lower() if project else None

        with self._op_lock:
            self._load_memory_cache(full=False)
            if self._vecs is None or self._chunk_count == 0:
                return {"results": [], "total_chunks": 0, "seconds": round(time.time() - t0, 4)}

            q_vec = self.embed_query(query).astype(np.float32)
            q_norm = float(np.linalg.norm(q_vec))
            if q_norm > 0.0:
                q_vec = q_vec / q_norm

            keep_idx: list[int] = []
            for idx, m in enumerate(self._meta):
                if m.source not in sources_set or m.role not in roles_set:
                    continue
                if since_ts is not None and m.ts < since_ts:
                    continue
                if proj_sub and proj_sub not in m.project.lower():
                    continue
                keep_idx.append(idx)

            if not keep_idx:
                return {"results": [], "total_chunks": self._chunk_count, "seconds": round(time.time() - t0, 4)}

            idx_arr = np.asarray(keep_idx, dtype=np.int64)
            scores = self._vecs[idx_arr] @ q_vec

            k = min(top_k, len(scores))
            if k < len(scores):
                part = np.argpartition(-scores, k - 1)[:k]
                order = part[np.argsort(-scores[part])]
            else:
                order = np.argsort(-scores)

            results = []
            for pos in order:
                m = self._meta[int(idx_arr[int(pos)])]
                results.append(
                    {
                        "source": m.source,
                        "session_id": m.session_id,
                        "role": m.role,
                        "project": shorten_home(m.project),
                        "title": m.title,
                        "seq_start": m.seq_start,
                        "seq_end": m.seq_end,
                        "ts": m.ts,
                        "user_preview": m.user_preview,
                        "asst_preview": m.asst_preview,
                        "score": round(float(scores[int(pos)]), 4),
                    }
                )

            return {
                "results": results,
                "total_chunks": self._chunk_count,
                "scanned_chunks": len(keep_idx),
                "seconds": round(time.time() - t0, 4),
            }


class EmbedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        sock_path: Path,
        pid_path: Path,
        engine: EmbeddingEngine,
        idle_timeout: int,
    ) -> None:
        self.sock_path = Path(sock_path)
        self.pid_path = Path(pid_path)
        self.engine = engine
        self.idle_timeout = max(5, int(idle_timeout))
        self.started_at = time.monotonic()
        self.last_activity = self.started_at
        self._activity_lock = threading.Lock()
        self._active_requests = 0
        self._stop_event = threading.Event()

        _ensure_private_dir(self.sock_path.parent)
        if self.sock_path.exists():
            try:
                self.sock_path.unlink()
            except OSError:
                pass
        old_umask = os.umask(0o077)
        try:
            super().__init__(str(self.sock_path), EmbedRequestHandler)
        finally:
            os.umask(old_umask)
        _chmod_0600(self.sock_path)

        self._write_pid_file()

    def _write_pid_file(self) -> None:
        _ensure_private_dir(self.pid_path.parent)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.pid_path.parent),
                prefix=self.pid_path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                os.chmod(tmp_path, 0o600)
                tf.write(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "model": self.engine.model_name,
                            "idle_timeout": self.idle_timeout,
                            "started_at": time.time(),
                        }
                    )
                )
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.pid_path)
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

    def begin_request(self) -> None:
        with self._activity_lock:
            self._active_requests += 1
            self.last_activity = time.monotonic()

    def end_request(self) -> None:
        with self._activity_lock:
            self._active_requests = max(0, self._active_requests - 1)
            self.last_activity = time.monotonic()

    def touch(self) -> None:
        with self._activity_lock:
            self.last_activity = time.monotonic()

    def idle_remaining(self) -> float:
        with self._activity_lock:
            return max(0.0, self.idle_timeout - (time.monotonic() - self.last_activity))

    def should_idle_shutdown(self) -> bool:
        with self._activity_lock:
            return self._active_requests == 0 and (time.monotonic() - self.last_activity) >= self.idle_timeout

    def cleanup_files(self) -> None:
        try:
            if not self.pid_path.exists():
                return
            data = json.loads(self.pid_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("pid") != os.getpid():
                return
        except (OSError, ValueError, TypeError):
            return
        for p in (self.sock_path, self.pid_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass


class EmbedRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(30.0)
        srv: EmbedUnixServer = self.server  # type: ignore[assignment]
        srv.begin_request()
        try:
            try:
                raw = self.rfile.readline()
            except OSError:
                return
            if not raw:
                return
            try:
                req = json.loads(raw.decode("utf-8"))
            except ValueError as e:
                self._reply({"ok": False, "error": f"invalid json: {e}"})
                return

            op = req.get("op")
            try:
                if op == "ping":
                    self._reply(
                        {
                            "ok": True,
                            "pid": os.getpid(),
                            "model": srv.engine.model_name,
                            "total_chunks": srv.engine._chunk_count,
                            "idle_timeout": srv.idle_timeout,
                            "idle_remaining_s": round(srv.idle_remaining(), 1),
                            "uptime_s": round(time.monotonic() - srv.started_at, 1),
                        }
                    )
                elif op == "sync":
                    res = srv.engine.sync(
                        sources=req.get("sources"),
                        roles=req.get("roles"),
                        since_ts=req.get("since_ts"),
                        project=req.get("project"),
                    )
                    srv.touch()
                    self._reply({"ok": True, **res})
                elif op == "search":
                    res = srv.engine.search(
                        query=str(req.get("query", "")),
                        top_k=int(req.get("top_k", 40)),
                        sources=req.get("sources"),
                        roles=req.get("roles"),
                        since_ts=req.get("since_ts"),
                        project=req.get("project"),
                    )
                    srv.touch()
                    self._reply({"ok": True, **res})
                elif op == "shutdown":
                    self._reply({"ok": True, "stopping": True})
                    srv._stop_event.set()
                    threading.Thread(target=srv.shutdown, daemon=True).start()
                else:
                    self._reply({"ok": False, "error": f"unknown op: {op}"})
            except Exception as e:
                self._reply({"ok": False, "error": str(e)})
        finally:
            srv.end_request()

    def _reply(self, payload: dict[str, Any]) -> None:
        try:
            data = (json.dumps(payload) + "\n").encode("utf-8")
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            pass


def run_daemon(args: argparse.Namespace) -> int:
    engine = EmbeddingEngine(
        index_db_path=Path(args.db),
        embed_db_path=Path(args.embed_db),
        lock_path=Path(args.lock),
        model_name=args.model,
    )
    # Pre-load the embedding model so the first query returns immediately once ready
    engine._ensure_model()

    server = EmbedUnixServer(
        sock_path=Path(args.socket),
        pid_path=Path(args.pid_file),
        engine=engine,
        idle_timeout=args.idle_timeout,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        server._stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def _watchdog() -> None:
        poll = min(5.0, max(0.5, server.idle_timeout / 10.0))
        while not server._stop_event.wait(poll):
            if server.should_idle_shutdown():
                server._stop_event.set()
                server.shutdown()
                return

    wd = threading.Thread(target=_watchdog, daemon=True)
    wd.start()

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        server.cleanup_files()
        with engine._op_lock:
            engine.embed_conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="embed_daemon", description="Local embedding daemon for chatlog.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the auto-idle Unix socket embedding daemon")
    p_serve.add_argument("--socket", default=str(DEFAULT_SOCK_PATH))
    p_serve.add_argument("--pid-file", default=str(DEFAULT_PID_PATH))
    p_serve.add_argument("--db", default=str(DEFAULT_INDEX_DB))
    p_serve.add_argument("--embed-db", default=str(DEFAULT_EMBED_DB))
    p_serve.add_argument("--lock", default=str(DEFAULT_LOCK_PATH))
    p_serve.add_argument("--model", default=DEFAULT_MODEL)
    p_serve.add_argument("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT)

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        return run_daemon(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
