#!/usr/bin/env python3
"""Measure vault search quality and speed against a fixed question set.

    python3 scripts/search_eval.py                 # table + totals
    python3 scripts/search_eval.py --json out.json # also save the numbers
    python3 scripts/search_eval.py --cases docs/search-eval.json

Run it before and after any change to search. A case passes at k when one of
its expected notes is in the first k vault results. An expected path ending in
'/' matches any note in that folder. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memo_core as core  # noqa: E402


def _match(path: str, expect) -> bool:
    return any(path == e or (e.endswith("/") and path.startswith(e)) for e in expect)


def run(cases, limit: int = 5, repeats: int = 3):
    rows = []
    for case in cases:
        times = []
        results = []
        for _ in range(repeats):
            start = time.perf_counter()
            _strategy, results = core.search(case["q"], limit=limit)
            times.append((time.perf_counter() - start) * 1000)
        paths = [r["path"] for r in results]
        rank = next((i for i, p in enumerate(paths, 1) if _match(p, case["expect"])), 0)
        rows.append({"q": case["q"], "kind": case.get("kind", ""), "rank": rank,
                     "ms": round(statistics.median(times), 1), "top": paths[:3]})
    return rows


def totals(rows):
    def block(sub):
        n = len(sub) or 1
        return {
            "cases": len(sub),
            "hit@1": round(100 * sum(1 for r in sub if r["rank"] == 1) / n, 1),
            "hit@5": round(100 * sum(1 for r in sub if r["rank"]) / n, 1),
            "mrr": round(sum(1 / r["rank"] for r in sub if r["rank"]) / n, 3),
            "median_ms": round(statistics.median(r["ms"] for r in sub), 1) if sub else 0,
            "max_ms": round(max((r["ms"] for r in sub), default=0), 1),
        }
    out = {"all": block(rows)}
    for kind in sorted({r["kind"] for r in rows}):
        out[kind] = block([r for r in rows if r["kind"] == kind])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default=str(core.VAULT_DIR / "docs" / "search-eval.json"))
    ap.add_argument("--json", dest="json_out")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not Path(args.cases).exists():
        print(f"no question set at {args.cases}\n"
              'write one: {"cases": [{"q": "a question", "expect": ["folder/note.md"], "kind": "en"}]}',
              file=sys.stderr)
        return 2
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    core.search("warm up", limit=1)
    rows = run(cases, limit=args.limit)
    summary = totals(rows)

    if not args.quiet:
        for r in rows:
            mark = f"#{r['rank']}" if r["rank"] else "MISS"
            print(f"{mark:5} {r['ms']:7.1f}ms  [{r['kind']:11}] {r['q']}")
            if not r["rank"]:
                print(f"        got: {r['top']}")
        print()
    for name, block in summary.items():
        print(f"{name:12} n={block['cases']:2}  hit@1={block['hit@1']:5}%  hit@5={block['hit@5']:5}%  "
              f"mrr={block['mrr']:.3f}  median={block['median_ms']}ms  max={block['max_ms']}ms")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"summary": summary, "rows": rows},
                                                  ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
