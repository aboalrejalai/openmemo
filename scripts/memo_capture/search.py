"""Search session memory: the three-step, progressive-disclosure flow.

1. search()            → a compact index (ids, dates, types, titles): FTS5 BM25,
                         observer search keys, trigram substrings, graph names
                         and optional embeddings, fused by reciprocal rank
2. timeline()          → what happened around one id or date
3. get_observations()  → full facts, narrative and files for chosen ids
"""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import state
from .paths import vault_dir

_TERM = re.compile(r"[\w؀-ۿ][\w؀-ۿ.\-/]*", re.UNICODE)
_RRF_K = 60

_GRAPH_CACHE: Dict[str, Any] = {"mtime": 0.0, "path": "", "entities": []}


def _load_graph_entities() -> List[Dict[str, Any]]:
    """Load graph/entities.json with mtime caching for sub-millisecond alias expansion."""
    try:
        gpath = vault_dir() / "graph" / "entities.json"
        if not gpath.exists():
            return []
        st = gpath.stat()
        key_path = str(gpath)
        if _GRAPH_CACHE["path"] == key_path and _GRAPH_CACHE["mtime"] == st.st_mtime:
            return _GRAPH_CACHE["entities"]
        data = json.loads(gpath.read_text(encoding="utf-8"))
        entities = data.get("entities") or []
        _GRAPH_CACHE.update({"mtime": st.st_mtime, "path": key_path, "entities": entities})
        return entities
    except Exception:
        return []


def expand_query_with_graph(query: str) -> Tuple[List[str], Set[str]]:
    """The query's terms plus the names of graph entities it names.

    Returns (expanded_terms, matched entity ids and dossier file stems).
    Matching is memo_core.graph_named: whole words, weighted by rarity. It
    used to accept any query word found inside a name, so a short word such
    as `out` named every entity whose name contains it, and those names
    flooded the search.
    """
    raw_terms = _TERM.findall(query or "")
    if not raw_terms:
        return [], set()
    expanded: List[str] = list(raw_terms)
    seen_lower: Set[str] = {t.lower() for t in expanded}
    matched_slugs: Set[str] = set()
    try:
        core = _core()
        named = core.graph_named(query)
        common = core._GRAPH_CACHE["df"]
        stop = core.STOP_WORDS
        fold = core.normalize_ar
    except Exception:
        return expanded, set()
    for value, ent in named:
        if value < 0.5:
            continue
        if ent.get("id"):
            matched_slugs.add(ent["id"].lower())
        if ent.get("file"):
            matched_slugs.add(Path(ent["file"]).stem.lower())
        if value >= 1.0:
            for name in ent["names"]:
                if name == ent.get("id"):
                    continue                      # ids are slugs (tech-claude), not words people write
                for sub_t in _TERM.findall(name):
                    key = fold(sub_t).lower()
                    # Words many entities share (Code, AI, Suite) match half the
                    # memory and say nothing about this one.
                    if (key in seen_lower or len(key) < 3 or key in stop
                            or common.get(key, 0) > 3):
                        continue
                    seen_lower.add(key)
                    expanded.append(sub_t)
    return expanded[:18], matched_slugs


def _core():
    """memo_core, for the Arabic folding and stop words the vault search uses."""
    import sys
    scripts = str(Path(__file__).resolve().parent.parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import memo_core
    return memo_core


def _query_forms(query: str, expanded_terms: Optional[List[str]] = None) -> List[str]:
    """The query's meaningful terms with their Arabic spellings folded and unfolded."""
    try:
        core = _core()
        _all, terms = core.query_terms(query or "")
        forms: List[str] = []
        keep = {t.lower() for t in terms}
        extra = [t for t in (expanded_terms or [])
                 if t.lower() in keep or core.normalize_ar(t).lower() not in core.STOP_WORDS]
        raw = {t.lower() for t in _all}
        extra = [t for t in extra if t.lower() not in raw or t.lower() in keep]
        for term in [*terms, *extra]:
            for variant in core.term_variants(term):
                if variant not in forms:
                    forms.append(variant)
        return forms
    except Exception:
        return list(expanded_terms if expanded_terms is not None else _TERM.findall(query or ""))


_ARABIC = re.compile("[\u0621-\u064a]")


def _fts_query(query: str, expanded_terms: Optional[List[str]] = None) -> Optional[str]:
    terms = _query_forms(query, expanded_terms)
    if not terms:
        return None
    quoted = ['"' + t.replace('"', "") + '"' for t in terms[:24] if t.strip()]
    return " OR ".join(quoted) if quoted else None


def _date_ms(value: Optional[str], end: bool = False) -> Optional[int]:
    if not value:
        return None
    day = datetime.date.fromisoformat(value[:10])
    moment = datetime.datetime.combine(day, datetime.time.max if end else datetime.time.min)
    return int(moment.timestamp() * 1000)


def _when(ms: int) -> str:
    return datetime.datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M")


def _filters(project, obs_type, since, until, alias=""):
    where, params = [], []
    if project:
        where.append(f"({alias}project = ? OR {alias}project LIKE ?)")
        params += [project, f"{project}/%"]
    if obs_type:
        where.append(f"{alias}type = ?")
        params.append(obs_type)
    if since:
        where.append(f"{alias}created_at >= ?")
        params.append(_date_ms(since))
    if until:
        where.append(f"{alias}created_at <= ?")
        params.append(_date_ms(until, end=True))
    return (" AND " + " AND ".join(where)) if where else "", params


# How much each ranking counts when they are fused.
_WEIGHTS = {"fts": 1.0, "keys": 1.0, "semantic": 1.0, "trigram": 0.5, "graph": 0.6}


def search(conn, query: str, *, project: Optional[str] = None, obs_type: Optional[str] = None,
           concept: Optional[str] = None, since: Optional[str] = None, until: Optional[str] = None,
           limit: int = 20, queries: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Session memory search: several local rankings fused by reciprocal rank (RRF).

      fts       FTS5 BM25 over observations and summaries, graph aliases added
      keys      the search keys the observer wrote (English and Arabic)
      trigram   substring matches (Arabic roots, partial tokens), best first
      semantic  nearest by meaning, when the optional embedder is on
      graph     observations in a project or about an entity the query names

    `queries` are extra phrasings of the same question; each one votes.
    """
    asked = [q for q in dict.fromkeys([query, *(queries or [])]) if q and q.strip()][:5]
    hits: Dict[str, Dict[str, Any]] = {}
    rrf: Dict[str, float] = {}
    slugs: Set[str] = set()

    def vote(name: str, keys: List[str]) -> None:
        seen: Set[str] = set()
        for key in keys:
            if key in seen or key not in hits:
                continue
            seen.add(key)
            rrf[key] = rrf.get(key, 0.0) + _WEIGHTS[name] / (_RRF_K + len(seen))

    def load(key: str) -> bool:
        """Fetch a hit found by a ranking that only knows its id; honours the filters."""
        if key in hits:
            return True
        is_obs = key.startswith("o")
        if not is_obs and obs_type:
            return False
        table = "observations" if is_obs else "session_summaries"
        where, params = _filters(project, obs_type if is_obs else None, since, until)
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ?{where}", (int(key[1:]), *params)).fetchone()
        if row is None:
            return False
        hits[key] = _obs_hit(row, 0.0) if is_obs else _summary_hit(row, 0.0)
        return True

    def ranked_ids(table: str, source: str, alias: str, expr: str, flt: Tuple[str, list],
                   n: int) -> List[Tuple[float, int]]:
        """(bm25, row id) for `expr`, best first. Without filters the FTS index
        answers alone; joining every match to its row cost 25 ms a query."""
        fwhere, fparams = flt
        try:
            if fwhere:
                rows = conn.execute(
                    f"SELECT {table}.rank, {alias}.id FROM {table} JOIN {source} {alias} "
                    f"ON {alias}.id = {table}.rowid WHERE {table} MATCH ?{fwhere} "
                    f"ORDER BY {table}.rank LIMIT ?", (expr, *fparams, n)).fetchall()
            else:
                rows = conn.execute(f"SELECT rank, rowid FROM {table} WHERE {table} MATCH ? "
                                    f"ORDER BY rank LIMIT ?", (expr, n)).fetchall()
        except Exception:
            return []
        return [(r[0], r[1]) for r in rows]

    obs_filter = _filters(project, obs_type, since, until, "o.")
    sum_filter = _filters(project, None, since, until, "s.")
    for q in asked:
        expanded_terms, matched = expand_query_with_graph(q)
        slugs |= matched
        fts = _fts_query(q, expanded_terms)
        found = 0
        if fts:
            scored = [(score, f"o{i}") for score, i in
                      ranked_ids("observations_fts", "observations", "o", fts, obs_filter, limit * 3)]
            if not obs_type:
                scored += [(score, f"s{i}") for score, i in
                           ranked_ids("summaries_fts", "session_summaries", "s", fts, sum_filter, limit * 2)]
            ranked = [key for _score, key in sorted(scored) if load(key)]
            found = len(ranked)
            vote("fts", ranked)

            # The observer's search keys.
            try:
                krows = conn.execute("SELECT rowid FROM observation_keys WHERE observation_keys MATCH ? "
                                     "ORDER BY rank LIMIT ?", (fts, limit * 3)).fetchall()
            except Exception:
                krows = []
            vote("keys", [k for k in (f"o{r[0]}" for r in krows) if load(k)])

        # Substring index: for Arabic (a word inside a longer word) and for queries
        # the word index could not answer. Scanning it for common English words
        # cost 28 ms a query and repeated what the word index already found.
        forms = _query_forms(q, expanded_terms)
        whole = q.strip().replace('"', "")
        candidates = [c for c in dict.fromkeys([whole, *forms]) if len(c.replace('"', "")) >= 3]
        if found >= limit:
            candidates = [c for c in candidates if _ARABIC.search(c)]
        if candidates and state.has_trigram(conn):
            expr = " OR ".join('"' + c.replace('"', "") + '"' for c in candidates[:10])
            try:
                refs = conn.execute("SELECT kind, ref FROM memory_trigram WHERE memory_trigram MATCH ? "
                                    "ORDER BY rank LIMIT ?", (expr, limit * 3)).fetchall()
            except Exception:
                refs = []
            keys = [("o" if ref["kind"] == "observation" else "s") + str(ref["ref"]) for ref in refs]
            vote("trigram", [k for k in keys if load(k)])

    # Nearest by meaning (optional; empty when the embedder is off or not ready).
    try:
        import memo_embed
        refs = memo_embed.search("memory", asked, limit=limit * 3)
    except Exception:
        refs = []
    vote("semantic", [k for k in refs if load(k)])

    # Observations in a project, or about an entity, that the query names: newest first.
    if slugs:
        named: List[Tuple[int, str]] = []
        for key, item in hits.items():
            proj_low = str(item.get("project") or "").lower()
            title_low = str(item.get("title") or "").lower()
            if any(s == proj_low or proj_low.startswith(f"{s}/") or s in title_low for s in slugs):
                named.append((item["at"], key))
        vote("graph", [key for _at, key in sorted(named, reverse=True)])

    out: List[Dict[str, Any]] = []
    for key, item in hits.items():
        if concept and item["kind"] == "observation" and concept not in item.get("concepts", []):
            continue
        # Negative, so the ascending sort below puts the highest fused score first.
        item["score"] = -round(rrf.get(key, 0.0), 6)
        out.append(item)
    out.sort(key=lambda h: (h["score"], -h["at"]))
    return out[:limit]


def _obs_hit(r, score) -> Dict[str, Any]:
    return {"kind": "observation", "id": r["id"], "project": r["project"], "type": r["type"],
            "title": r["title"], "subtitle": r["subtitle"] or "", "date": _when(r["created_at"]),
            "at": int(r["created_at"]), "session": r["content_session_id"],
            "concepts": state.loads(r["concepts"]), "score": float(score or 0)}


def _summary_hit(r, score) -> Dict[str, Any]:
    return {"kind": "session", "id": f"S{r['id']}", "project": r["project"], "type": "session",
            "title": r["request"] or "session", "subtitle": (r["completed"] or "")[:200],
            "date": _when(r["created_at"]), "at": int(r["created_at"]), "session": r["content_session_id"],
            "score": float(score or 0)}


def format_index(hits: List[Dict[str, Any]]) -> str:
    lines = []
    for h in hits:
        icon = "🎯" if h["kind"] == "session" else ""
        lines.append(f"{h['id']} {h['date']} [{h['project']}] {icon}{h['type']} · {h['title']}")
    return "\n".join(lines)


def _anchor_ms(conn, anchor: str) -> Optional[int]:
    anchor = str(anchor or "").strip()
    if re.fullmatch(r"\d+", anchor):
        row = conn.execute("SELECT created_at FROM observations WHERE id = ?", (int(anchor),)).fetchone()
        return int(row[0]) if row else None
    if re.fullmatch(r"[Ss]\d+", anchor):
        row = conn.execute("SELECT created_at FROM session_summaries WHERE id = ?", (int(anchor[1:]),)).fetchone()
        return int(row[0]) if row else None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", anchor):
        return _date_ms(anchor)
    return None


def timeline(conn, anchor: str, *, before: int = 10, after: int = 10,
             project: Optional[str] = None) -> List[Dict[str, Any]]:
    at = _anchor_ms(conn, anchor)
    if at is None:
        return []
    where, params = _filters(project, None, None, None)
    items: List[Dict[str, Any]] = []
    for op, order, n in (("<", "DESC", before), (">=", "ASC", after + 1)):
        items += [_obs_hit(r, 0) for r in conn.execute(
            f"SELECT * FROM observations WHERE created_at {op} ?{where} ORDER BY created_at {order} LIMIT ?",
            (at, *params, n))]
        items += [_summary_hit(r, 0) for r in conn.execute(
            f"SELECT * FROM session_summaries WHERE created_at {op} ?{where} ORDER BY created_at {order} LIMIT ?",
            (at, *params, n))]
    items.sort(key=lambda h: h["at"])
    seen, out = set(), []
    for h in items:
        if (h["kind"], h["id"]) not in seen:
            seen.add((h["kind"], h["id"]))
            out.append(h)
    return out


def get_observations(conn, ids: List[Any]) -> List[Dict[str, Any]]:
    out = []
    for raw in ids[:50]:
        text = str(raw).strip()
        if re.fullmatch(r"[Ss]\d+", text):
            r = conn.execute("SELECT * FROM session_summaries WHERE id = ?", (int(text[1:]),)).fetchone()
            if r:
                out.append({"id": f"S{r['id']}", "kind": "session", "project": r["project"],
                            "date": _when(r["created_at"]), "request": r["request"],
                            "investigated": r["investigated"], "learned": r["learned"],
                            "completed": r["completed"], "next_steps": r["next_steps"], "notes": r["notes"],
                            "files_read": state.loads(r["files_read"]),
                            "files_edited": state.loads(r["files_edited"]), "session": r["content_session_id"],
                            "markdown": _markdown(conn, r["content_session_id"])})
            continue
        if not re.fullmatch(r"\d+", text):
            continue
        r = conn.execute("SELECT * FROM observations WHERE id = ?", (int(text),)).fetchone()
        if r:
            out.append({"id": r["id"], "kind": "observation", "project": r["project"], "type": r["type"],
                        "title": r["title"], "subtitle": r["subtitle"], "date": _when(r["created_at"]),
                        "facts": state.loads(r["facts"]), "narrative": r["narrative"],
                        "concepts": state.loads(r["concepts"]), "files_read": state.loads(r["files_read"]),
                        "files_modified": state.loads(r["files_modified"]), "session": r["content_session_id"],
                        "markdown": _markdown(conn, r["content_session_id"])})
    return out


def _markdown(conn, sid: str) -> Optional[str]:
    row = conn.execute("SELECT markdown_path FROM sessions WHERE content_session_id = ?", (sid,)).fetchone()
    return row[0] if row else None


def semantic_block(conn, project: str, prompt: str, limit: int = 5) -> str:
    """Prompt-time context (semantic_inject): the best matches for the new prompt."""
    hits = [h for h in search(conn, prompt, project=project, limit=limit) if h["kind"] == "observation"]
    if not hits:
        return ""
    return ("<memo-context>\nMemo: past observations related to this request "
            "(details: memo_get_observations):\n" + format_index(hits) + "\n</memo-context>")


# ----------------------------------------------------------------------
# Observation Hygiene: Deletion & Duplicate Compaction
# ----------------------------------------------------------------------

def delete_observation(conn, obs_id: int) -> bool:
    """Delete a single observation from SQLite and rebuild FTS5 cleanly."""
    row = conn.execute("SELECT id FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
    if not row:
        return False
    with state.transaction(conn):
        conn.execute("DELETE FROM observation_files WHERE observation_id = ?", (int(obs_id),))
        if state.has_trigram(conn):
            conn.execute("DELETE FROM memory_trigram WHERE kind = 'observation' AND ref = ?", (int(obs_id),))
        conn.execute("DELETE FROM observations WHERE id = ?", (int(obs_id),))
        conn.execute("DELETE FROM observation_keys WHERE rowid = ?", (int(obs_id),))
        conn.execute("INSERT INTO observations_fts(observations_fts) VALUES ('rebuild')")
    return True


def find_duplicate_observations(conn, limit: int = 100) -> List[Dict[str, Any]]:
    """Find observations with identical normalized (project, type, title)."""
    rows = conn.execute(
        """SELECT id, project, type, title, occurrence_count, created_at
           FROM observations ORDER BY created_at ASC, id ASC"""
    ).fetchall()
    groups: Dict[Tuple[str, str, str], List[Any]] = {}
    for r in rows:
        norm_title = re.sub(r"\s+", " ", (r["title"] or "").strip().lower())
        if not norm_title:
            continue
        key = ((r["project"] or "").strip().lower(), (r["type"] or "").strip().lower(), norm_title)
        groups.setdefault(key, []).append(r)

    dups: List[Dict[str, Any]] = []
    for (proj, otype, _), items in groups.items():
        if len(items) > 1:
            keep = items[0]
            drops = [int(x["id"]) for x in items[1:]]
            dups.append({
                "project": keep["project"],
                "type": keep["type"],
                "title": keep["title"],
                "keep_id": int(keep["id"]),
                "drop_ids": drops,
                "count": len(items),
            })
    dups.sort(key=lambda d: d["count"], reverse=True)
    return dups[:limit]


def deduplicate_observations(conn) -> Dict[str, Any]:
    """Merge duplicate observations by summing occurrence_count into keep_id and deleting drop_ids."""
    dups = find_duplicate_observations(conn, limit=5000)
    if not dups:
        return {"groups_merged": 0, "observations_removed": 0}
    removed = 0
    with state.transaction(conn):
        for grp in dups:
            keep_id = grp["keep_id"]
            drop_ids = grp["drop_ids"]
            conn.execute(
                "UPDATE observations SET occurrence_count = occurrence_count + ? WHERE id = ?",
                (len(drop_ids), keep_id),
            )
            for did in drop_ids:
                conn.execute("DELETE FROM observation_files WHERE observation_id = ?", (did,))
                if state.has_trigram(conn):
                    conn.execute("DELETE FROM memory_trigram WHERE kind = 'observation' AND ref = ?", (did,))
                conn.execute("DELETE FROM observations WHERE id = ?", (did,))
                conn.execute("DELETE FROM observation_keys WHERE rowid = ?", (did,))
                removed += 1
        conn.execute("INSERT INTO observations_fts(observations_fts) VALUES ('rebuild')")
    return {"groups_merged": len(dups), "observations_removed": removed}
