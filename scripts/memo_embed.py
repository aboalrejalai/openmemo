#!/usr/bin/env python3
"""Optional search by meaning for Memo, fully on this machine.

Keyword search cannot match an Arabic question to an English note that shares
no word with it. This module adds one more ranking to the fused search: the
notes and session memories nearest in meaning to the query.

How it stays light:

  - The model is a small local GGUF embedding model (default: Granite
    107M multilingual, 121 MB) run by `llama-server` on localhost. Nothing
    leaves the machine.
  - The server is not resident. It starts when a search or the indexer needs
    it and its supervisor stops it after MEMO_EMBED_IDLE_SEC (60) idle seconds.
  - Vectors live in .cache/vectors.db as 1 bit and 1 byte per dimension.
    Search is a Hamming scan in plain Python (about 4 ms for 35,000 vectors)
    and an int8 rescore of the best 200. No third-party package.

Off unless `embed_enabled` is true in .memo/settings.json (or
MEMO_EMBED_ENABLED=1). With the switch off, or with no llama-server or no
model file, every function here returns nothing and search is keyword-only.

  python3 scripts/memo_embed.py status          what is indexed, is the server up
  python3 scripts/memo_embed.py index           embed what is new or changed
  python3 scripts/memo_embed.py query "<text>"  nearest sections and memories
  python3 scripts/memo_embed.py stop            stop the server now
"""

from __future__ import annotations

import array
import fcntl
import heapq
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import memo_core as core  # noqa: E402

log = core.log

DEFAULT_MODEL = Path.home() / ".cache" / "memo" / "models" / "granite-embedding-107m-multilingual-Q8_0.gguf"
VECTORS_DB = core.CACHE_DIR / "vectors.db"
STAMP = core.CACHE_DIR / "embed.stamp"            # touched on every use; the supervisor watches it
SERVE_LOCK = core.CACHE_DIR / "embed-serve.lock"
INDEX_LOCK = core.CACHE_DIR / "embed-index.lock"
KICK_STAMP = core.CACHE_DIR / "embed-kick.stamp"
SERVER_LOG = core.CACHE_DIR / "embed-server.log"

TEXT_CHARS = 1100          # the model reads 512 tokens; longer text is cut
RESCORE = 200              # candidates kept after the 1-bit scan
BATCH = 24
TEXT_VERSION = "2"         # bump when the text built for a note changes: everything is re-embedded


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------

def _setting(key: str, default: Any) -> Any:
    raw = os.environ.get(f"MEMO_{key.upper()}")
    if raw is not None and raw != "":
        if isinstance(default, bool):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(default, (int, float)):
            try:
                return type(default)(raw)
            except ValueError:
                return default
        return raw
    try:
        from memo_capture import settings
        value = settings.load().get(key)
        return default if value in (None, "") else value
    except Exception:
        return default


def model_path() -> Path:
    return Path(str(_setting("embed_model", "") or DEFAULT_MODEL)).expanduser()


def server_bin() -> Optional[str]:
    return str(_setting("embed_bin", "")) or shutil.which("llama-server") or (
        "/opt/homebrew/bin/llama-server" if Path("/opt/homebrew/bin/llama-server").exists() else None)


def port() -> int:
    return int(_setting("embed_port", 37877))


def enabled() -> bool:
    """On only when switched on and both the server binary and the model exist."""
    if not _setting("embed_enabled", False):
        return False
    return bool(server_bin()) and model_path().exists()


def _model_id() -> str:
    return model_path().name


# ----------------------------------------------------------------------
# Server: started on demand, stopped when idle
# ----------------------------------------------------------------------

def _url(path: str) -> str:
    return f"http://127.0.0.1:{port()}{path}"


def _touch(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        pass


def alive(timeout: float = 0.25) -> bool:
    try:
        with urllib.request.urlopen(_url("/health"), timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError, ValueError):
        return False


def ensure_server(wait: float) -> bool:
    """True when the server answers within `wait` seconds, starting it if needed."""
    _touch(STAMP)
    if alive():
        return True
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "serve"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "MEMO_VAULT": str(core.VAULT_DIR)})
    except OSError as exc:
        log.debug("embed server not started: %s", exc)
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if alive():
            return True
        time.sleep(0.05)
    return False


def serve() -> int:
    """Supervisor: run llama-server, stop it after the idle period. One at a time."""
    core.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(SERVE_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0                                   # another supervisor owns the server
    binary = server_bin()
    if not binary or not model_path().exists():
        return 1
    idle = float(_setting("embed_idle_sec", 60))
    threads = str(int(_setting("embed_threads", 4)))
    _touch(STAMP)
    with open(SERVER_LOG, "w") as out:
        child = subprocess.Popen(
            [binary, "-m", str(model_path()), "--embedding", "--host", "127.0.0.1",
             "--port", str(port()), "-c", "2048", "-np", "4", "-b", "2048", "-ub", "2048",
             "--threads", threads],
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)

    def stop(*_args: Any) -> None:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while True:
        time.sleep(2)
        if child.poll() is not None:
            return child.returncode or 0
        try:
            quiet = time.time() - STAMP.stat().st_mtime
        except OSError:
            quiet = idle + 1
        if quiet > idle:
            stop()


def stop_server() -> bool:
    """Ask the supervisor to stop now (by ageing the stamp)."""
    try:
        os.utime(STAMP, (0, 0))
    except OSError:
        return False
    return True


def embed(texts: Sequence[str], timeout: float = 30.0) -> List[List[float]]:
    """Vectors for texts. Raises OSError when the server cannot answer in time."""
    _touch(STAMP)
    body = json.dumps({"input": [t[:TEXT_CHARS] or " " for t in texts]}).encode("utf-8")
    req = urllib.request.Request(_url("/v1/embeddings"), data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)["data"]
    return [item["embedding"] for item in sorted(data, key=lambda d: d.get("index", 0))]


def _embed_safe(texts: Sequence[str]) -> List[Optional[List[float]]]:
    """A batch, falling back to one text at a time (shortened) when it is refused."""
    try:
        return list(embed(texts))
    except urllib.error.HTTPError:
        out: List[Optional[List[float]]] = []
        for text in texts:
            vec: Optional[List[float]] = None
            for cut in (700, 350, 150):
                try:
                    vec = embed([text[:cut]])[0]
                    break
                except urllib.error.HTTPError:
                    continue
            out.append(vec)
        return out


# ----------------------------------------------------------------------
# Vector store
# ----------------------------------------------------------------------

def _db() -> sqlite3.Connection:
    core.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(VECTORS_DB), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS vec (kind TEXT NOT NULL, ref TEXT NOT NULL, hash TEXT NOT NULL, "
                 "bits BLOB NOT NULL, i8 BLOB NOT NULL, PRIMARY KEY (kind, ref)) WITHOUT ROWID")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    row = conn.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
    if row is None or row[0] != _model_id():       # another model: its vectors are not comparable
        with conn:
            conn.execute("DELETE FROM vec")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('model', ?)", (_model_id(),))
    return conn


def _pack(vec: Sequence[float]) -> Tuple[bytes, bytes]:
    """(1 bit per dimension, 1 signed byte per dimension)."""
    peak = max((abs(x) for x in vec), default=0.0) or 1.0
    i8 = array.array("b", (max(-127, min(127, round(x / peak * 127))) for x in vec))
    bits = 0
    for x in vec:
        bits = (bits << 1) | (1 if x > 0 else 0)
    return bits.to_bytes((len(vec) + 7) // 8, "big"), i8.tobytes()


_CACHE: Dict[str, Any] = {}
_QUERY_VECTORS: Dict[str, List[float]] = {}


def _load(kind: str) -> Tuple[List[str], List[int], List[bytes]]:
    """All vectors of a kind, cached until vectors.db changes."""
    try:
        stamp = (VECTORS_DB.stat().st_mtime_ns,
                 Path(str(VECTORS_DB) + "-wal").stat().st_mtime_ns
                 if Path(str(VECTORS_DB) + "-wal").exists() else 0)
    except OSError:
        return [], [], []
    hit = _CACHE.get(kind)
    if hit and hit[0] == stamp:
        return hit[1]
    conn = _db()
    try:
        rows = conn.execute("SELECT ref, bits, i8 FROM vec WHERE kind = ?", (kind,)).fetchall()
    finally:
        conn.close()
    data = ([r[0] for r in rows], [int.from_bytes(r[1], "big") for r in rows], [r[2] for r in rows])
    _CACHE[kind] = (stamp, data)
    return data


def _nearest(kind: str, vec: Sequence[float], limit: int, floor: float,
             prior: Optional[Any] = None) -> List[Tuple[float, str]]:
    refs, bits, i8s = _load(kind)
    if not refs:
        return []
    q_bits = int.from_bytes(_pack(vec)[0], "big")
    distance = [(b ^ q_bits).bit_count() for b in bits]
    order = heapq.nsmallest(RESCORE, range(len(refs)), key=distance.__getitem__)
    q_norm = sum(x * x for x in vec) ** 0.5 or 1.0
    scored: List[Tuple[float, str]] = []
    for i in order:
        doc = array.array("b", i8s[i])
        dot = sum(a * b for a, b in zip(vec, doc))
        d_norm = sum(b * b for b in doc) ** 0.5 or 1.0
        cosine = dot / (q_norm * d_norm)
        if cosine >= floor:
            scored.append((cosine * (prior(refs[i]) if prior else 1.0), refs[i]))
    scored.sort(reverse=True)
    return scored[:limit]


def search(kind: str, queries: Sequence[str], limit: int = 60, prior: Optional[Any] = None) -> List[str]:
    """Refs nearest in meaning to the queries, best first. Empty when off or not ready.

    kind "section": "<path>#<section index>"; kind "memory": "o<id>" / "s<id>".
    `prior(ref)` scales a similarity, so curated notes can outrank archives.
    A search never waits long: when the server is still loading, it returns
    nothing this time and the keyword rankings stand alone.
    """
    queries = [q for q in queries if q and q.strip()]
    if not queries or not enabled() or not VECTORS_DB.exists():
        return []
    if not _load(kind)[0]:
        return []
    if not ensure_server(float(_setting("embed_wait_sec", 1.2))):
        return []
    # One search asks twice (notes, then session memory): embed each query once.
    missing = [q for q in queries if q not in _QUERY_VECTORS]
    if missing:
        try:
            fresh = embed(missing, timeout=float(_setting("embed_query_timeout_sec", 2.0)))
        except (OSError, ValueError, KeyError) as exc:
            log.debug("query embedding failed: %s", exc)
            return []
        if len(_QUERY_VECTORS) > 64:
            _QUERY_VECTORS.clear()
        _QUERY_VECTORS.update(zip(missing, fresh))
    else:
        _touch(STAMP)
    vectors = [_QUERY_VECTORS[q] for q in queries]
    floor = float(_setting("embed_min_similarity", 0.5))
    fused: Dict[str, float] = {}
    for vec in vectors:
        for rank, (_cosine, ref) in enumerate(_nearest(kind, vec, limit, floor, prior), 1):
            fused[ref] = fused.get(ref, 0.0) + 1.0 / (60 + rank)
    return sorted(fused, key=lambda r: -fused[r])[:limit]


# ----------------------------------------------------------------------
# Indexer
# ----------------------------------------------------------------------

def _body(text: str) -> str:
    """Section text without YAML frontmatter."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            text = text[end + 5:]
    return text.strip()


def _section_items() -> Iterable[Tuple[str, str, str]]:
    conn = core.get_db()
    try:
        core.sync_index(conn, force=True)
        rows = conn.execute(
            "SELECT s.path, s.idx, s.digest, f.title, f.heading, f.content "
            "FROM docs_sections s JOIN docs_fts f ON f.rowid = s.id").fetchall()
    finally:
        conn.close()
    for path, idx, digest, title, heading, content in rows:
        # Session notes are embedded as observations (kind "memory"), not twice.
        if path.startswith("sessions/"):
            continue
        head = title if not heading or heading == title else f"{title} — {heading}"
        where = path[:-3].replace("/", " ").replace("-", " ")
        yield (f"{path}#{idx}", f"{digest}:{TEXT_VERSION}",
               f"{where} — {head}\n{_body(content or '')}")


def _memory_items() -> Iterable[Tuple[str, str, str]]:
    try:
        from memo_capture import paths
        state_db = paths.memo_home() / "state.db"
    except Exception:
        return
    if not state_db.exists():
        return
    conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=30)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(observations)")}
        keys = "search_keys" if "search_keys" in cols else "'[]'"
        for oid, title, subtitle, facts, narrative, key_json, digest in conn.execute(
                f"SELECT id, title, subtitle, facts, narrative, {keys}, content_hash FROM observations"):
            parts = [title or "", subtitle or ""]
            for raw in (key_json, facts):
                try:
                    parts.append(" · ".join(json.loads(raw or "[]")))
                except ValueError:
                    pass
            parts.append(narrative or "")
            text = "\n".join(p for p in parts if p)
            yield f"o{oid}", hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16], text
        for sid, request, learned, completed, notes in conn.execute(
                "SELECT id, request, learned, completed, notes FROM session_summaries"):
            text = "\n".join(p for p in (request, completed, learned, notes) if p)
            if text:
                yield f"s{sid}", hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16], text
    except sqlite3.Error as exc:
        log.debug("session memory not embedded: %s", exc)
    finally:
        conn.close()


def index(verbose: bool = False) -> Dict[str, int]:
    """Embed what is new or changed, drop what is gone. One indexer at a time."""
    if not enabled():
        return {"enabled": 0}
    core.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(INDEX_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"busy": 1}
    stats = {"embedded": 0, "removed": 0, "failed": 0, "total": 0}
    conn = _db()
    try:
        todo: List[Tuple[str, str, str, str]] = []
        for kind, items in (("section", _section_items()), ("memory", _memory_items())):
            have = dict(conn.execute("SELECT ref, hash FROM vec WHERE kind = ?", (kind,)))
            seen = set()
            for ref, digest, text in items:
                seen.add(ref)
                if have.get(ref) != digest:
                    todo.append((kind, ref, digest, text))
            gone = [ref for ref in have if ref not in seen]
            with conn:
                conn.executemany("DELETE FROM vec WHERE kind = ? AND ref = ?", [(kind, r) for r in gone])
            stats["removed"] += len(gone)
            stats["total"] += len(seen)
        if not todo:
            return stats
        if not ensure_server(30.0):
            stats["failed"] = len(todo)
            return stats
        started = time.time()
        for start in range(0, len(todo), BATCH):
            chunk = todo[start:start + BATCH]
            try:
                vectors = _embed_safe([c[3] for c in chunk])
            except (OSError, ValueError, KeyError) as exc:
                log.debug("embedding batch failed: %s", exc)
                stats["failed"] += len(chunk)
                if not ensure_server(30.0):
                    break
                continue
            with conn:
                for (kind, ref, digest, _text), vec in zip(chunk, vectors):
                    if vec is None:
                        stats["failed"] += 1
                        continue
                    bits, i8 = _pack(vec)
                    conn.execute("INSERT OR REPLACE INTO vec(kind, ref, hash, bits, i8) VALUES (?, ?, ?, ?, ?)",
                                 (kind, ref, digest, bits, i8))
                    stats["embedded"] += 1
            if verbose and (start // BATCH) % 40 == 0:
                done = start + len(chunk)
                rate = done / max(time.time() - started, 0.001)
                print(f"  {done}/{len(todo)}  {rate:.0f} texts/s", file=sys.stderr, flush=True)
        return stats
    finally:
        conn.close()
        lock.close()


def kick() -> None:
    """Notes or memories changed: index in the background, at most once a minute."""
    if not enabled():
        return
    try:
        if time.time() - KICK_STAMP.stat().st_mtime < 60:
            return
    except OSError:
        pass
    _touch(KICK_STAMP)
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "index"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "MEMO_VAULT": str(core.VAULT_DIR)})
    except OSError as exc:
        log.debug("embed indexer not started: %s", exc)


def status() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "switched_on": bool(_setting("embed_enabled", False)),
        "enabled": enabled(),
        "server_binary": server_bin(),
        "model": str(model_path()),
        "model_present": model_path().exists(),
        "server_running": alive(),
        "port": port(),
        "vectors": {},
    }
    if VECTORS_DB.exists():
        conn = _db()
        try:
            out["vectors"] = dict(conn.execute("SELECT kind, count(*) FROM vec GROUP BY kind"))
        finally:
            conn.close()
        out["vectors_db_bytes"] = VECTORS_DB.stat().st_size
    return out


def main(argv: Sequence[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "serve":
        return serve()
    if cmd == "index":
        print(json.dumps(index(verbose=sys.stderr.isatty() or "-v" in argv)))
        return 0
    if cmd == "stop":
        print("stopping" if stop_server() else "not running")
        return 0
    if cmd == "query" and len(argv) > 2:
        for kind in ("section", "memory"):
            print(kind, search(kind, [argv[2]], limit=8))
        return 0
    print(json.dumps(status(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
