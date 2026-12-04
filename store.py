"""SQLite persistence for sources and chunks, plus brute-force vector search."""
import json
import os
import sqlite3
import threading
import time

import numpy as np

DATA_DIR = os.path.abspath(os.getenv("DATA_DIR", "data"))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "cue.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,              -- video | audio | document | link
    title TEXT NOT NULL,
    origin TEXT,                     -- original filename or URL
    file TEXT,                       -- stored filename inside UPLOAD_DIR
    status TEXT NOT NULL,            -- queued | processing | ready | failed
    progress TEXT,
    error TEXT,
    meta TEXT NOT NULL DEFAULT '{}',
    insights TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    text TEXT NOT NULL,
    start_s REAL,
    end_s REAL,
    page INTEGER,
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_source ON chunks(source_id, idx);
"""

JSON_FIELDS = ("meta", "insights")
LIST_FIELDS = "id, kind, title, origin, status, progress, error, meta, created_at"


def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def query(sql, args=()):
    con = connect()
    try:
        with con:
            return [_decode(dict(r)) for r in con.execute(sql, args)]
    finally:
        con.close()


def _decode(row):
    for f in JSON_FIELDS:
        if isinstance(row.get(f), str):
            row[f] = json.loads(row[f])
    return row


def init():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    con = connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
    finally:
        con.close()


# --- sources -----------------------------------------------------------------

def create_source(sid, kind, title, origin, file=None, meta=None):
    query("INSERT INTO sources (id, kind, title, origin, file, status, meta, created_at) "
          "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
          (sid, kind, title, origin, file, json.dumps(meta or {}), time.time()))
    return get_source(sid)


def get_source(sid):
    rows = query("SELECT * FROM sources WHERE id = ?", (sid,))
    return rows[0] if rows else None


def list_sources():
    return query(f"SELECT {LIST_FIELDS} FROM sources ORDER BY created_at DESC")


def ready_sources(ids=None):
    sql = "SELECT id, title, kind, meta, insights FROM sources WHERE status = 'ready'"
    if ids:
        sql += f" AND id IN ({','.join('?' * len(ids))})"
    return query(sql, tuple(ids or ()))


def update_source(sid, **fields):
    for f in JSON_FIELDS:
        if f in fields and not isinstance(fields[f], (str, type(None))):
            fields[f] = json.dumps(fields[f])
    query(f"UPDATE sources SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*fields.values(), sid))
    if "status" in fields:
        _invalidate()


def delete_source(sid):
    src = get_source(sid)
    if not src:
        return False
    query("DELETE FROM sources WHERE id = ?", (sid,))
    _invalidate()
    if src["file"]:
        try:
            os.remove(os.path.join(UPLOAD_DIR, src["file"]))
        except FileNotFoundError:
            pass
    return True


# --- chunks ------------------------------------------------------------------

def add_chunks(sid, chunks, vectors):
    con = connect()
    try:
        with con:
            con.execute("DELETE FROM chunks WHERE source_id = ?", (sid,))
            con.executemany(
                "INSERT INTO chunks (source_id, idx, text, start_s, end_s, page, embedding) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(sid, i, c["text"], c.get("start"), c.get("end"), c.get("page"), v.astype(np.float32).tobytes())
                 for i, (c, v) in enumerate(zip(chunks, vectors))])
    finally:
        con.close()
    _invalidate()


def get_chunks(sid):
    return query("SELECT id, idx, text, start_s, end_s, page FROM chunks WHERE source_id = ? ORDER BY idx", (sid,))


# ponytail: whole index held in one numpy matrix, brute-force cosine. Fine to ~500k chunks in a
# single process; move to pgvector/Qdrant when you outgrow that or run several app processes.
_lock = threading.Lock()
_index = {"version": 0, "loaded": -1, "ids": np.zeros(0, np.int64), "src": np.zeros(0, object), "mat": None}


def _invalidate():
    with _lock:
        _index["version"] += 1


def _load_index():
    with _lock:
        if _index["loaded"] == _index["version"]:
            return _index["ids"], _index["src"], _index["mat"]
        version = _index["version"]
    rows = query("SELECT c.id, c.source_id, c.embedding FROM chunks c "
                 "JOIN sources s ON s.id = c.source_id WHERE s.status = 'ready'")
    ids = np.array([r["id"] for r in rows], dtype=np.int64)
    src = np.array([r["source_id"] for r in rows], dtype=object)
    mat = np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]) if rows else None
    with _lock:
        if _index["version"] == version:
            _index.update(loaded=version, ids=ids, src=src, mat=mat)
    return ids, src, mat


def search(qvec, source_ids, k=8):
    """Top-k chunks by cosine similarity, restricted to source_ids. Vectors are pre-normalised."""
    ids, src, mat = _load_index()
    if mat is None:
        return []
    scores = mat @ np.asarray(qvec, dtype=np.float32)
    scores = np.where(np.isin(src, list(source_ids)), scores, -np.inf)
    top = [i for i in np.argsort(-scores)[:k] if np.isfinite(scores[i])]
    if not top:
        return []
    score_by_id = {int(ids[i]): float(scores[i]) for i in top}
    rows = query("SELECT c.id, c.source_id, c.idx, c.text, c.start_s, c.end_s, c.page, s.title, s.kind, s.meta "
                 f"FROM chunks c JOIN sources s ON s.id = c.source_id WHERE c.id IN ({','.join('?' * len(top))})",
                 tuple(score_by_id))
    for r in rows:
        r["score"] = score_by_id[r["id"]]
    return sorted(rows, key=lambda r: -r["score"])
