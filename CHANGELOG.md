# Changelog

All notable changes to OpenMemo are listed here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.1] - 2027-01-01

### Fixed
- **Memories keep the day of their work.** An observation or summary was stamped with the moment the observer answered. After an observer outage (an expired subscription, for example) the whole backlog landed on the day it was finally read. Both now take the time of the events they describe.
- **No stuck queue rows.** An unexpected error while a session was processed left its rows in `processing`, with nobody working on them until the worker was restarted. They now go back to the queue with the error recorded and are retried.
- The idle sweep and the asking thread could close the same observer at once, which raised `'NoneType' object has no attribute 'stdout'`. Closing is now safe from both.
- When the machine that owns a session corrects a memory's date, other machines follow it on the next sync. Before, they kept the old date.

## [0.2.0] - 2026-12-19

Search was rebuilt. On a private 40-question set over a vault of about 830 notes, the right note came first 40% of the time before and 77.5% after (keyword search only), and a `memo_search` call takes about a third of the time.

### Added
- **Section index.** The vault index holds one row per section (`#`, `##`, `###`) instead of one per note, so a result carries the `section` heading and `line` that matched. The index file is now `.cache/memory.v2.db`; older index files are removed when it is first built.
- **Fused ranking.** Every strategy runs (phrase, all terms, any term, prefix, trigram substring, graph names, the graph entity's own note) and the rankings are combined by reciprocal rank, then nudged toward curated and recently dated notes. Before, the first strategy that found anything decided the result.
- **Arabic spelling folded** at index and query time: أ/إ/آ → ا, ة → ه, ى → ي, ؤ → و, ئ → ي, no diacritics, and the article (`ال`, `وال`, `بال`, `لل`…) is optional.
- **`queries` on `memo_search`**: up to 4 other phrasings of the same question, searched and fused with `query`. Useful for an Arabic question over English notes.
- **Search keys.** The observer writes 5–8 short search phrases per observation, about half in Arabic, and session search ranks on them.
- **Optional on-device semantic search** (`scripts/memo_embed.py`, off by default). With `embed_enabled` in `.memo/settings.json`, a local `llama-server` and a GGUF embedding model, notes and observations are embedded on the machine and searched by meaning. The model server starts on demand and stops after `embed_idle_sec` (60) of no use. Nothing leaves the machine; without the binary or the model, search stays keyword-only.
- `scripts/search_eval.py` measures hit@1, hit@5, MRR and latency on your own question set in `docs/search-eval.json`.

### Changed
- Stop words in English and Arabic are dropped from the query, and graph entities are matched by whole words weighted by rarity.
- The MCP server checks the vault for changed files at most once every 2 seconds (`MEMO_SYNC_TTL`), so an edit made outside the server shows up within 2 seconds.
- `sessions/**/pasted_content-*.md` (raw pasted text) is no longer indexed.

### Fixed
- Session search treated any fragment of a word as a graph entity name (`out` matched every entity whose name contains it), which flooded results with unrelated names.
- A quoted query returned graph-entity notes that do not contain the phrase. It now returns phrase matches only.
- Two machines could write the same session file on the same day (the daily `memo_save_memory` note), which left git sync stuck on an add/add conflict. A named machine that does not own unstamped ids now adds `-<name>` to the filename.
- The remote container's PID 1 never reaped background git processes; after about a week the leftover processes hit the container's process limit and every git call failed. `deploy/memo-mcp/compose.yml` now sets `init: true`.

## [0.1.2] - 2026-12-12

### Fixed
- Screenshots and other images an agent opened were sent to the observer as base64 text, up to 16,000 unreadable characters each. The image filter only knew the API shape; it now also handles the Read tool and MCP shapes, and leaves a short note that an image was there.

### Changed
- The observer's copy of an Edit or Write result no longer carries the whole file from before the change, or the text the tool input already has. The old and new text and the patch are kept in full, and the `tool_uses` backup is unchanged.
- A request's summary is asked for in the same call as its last batch of events: one observer call instead of two. If that reply has no summary, it is asked for alone, as before.
- The host's task-list and turn-recap tools (`mcp__ccd_turn__update_plan`, `mcp__ccd_turn__wrap_up`) are skipped by default. A `skip_tools` value already set in `.memo/settings.json` overrides the default, so add them there to get the same effect.

## [0.1.1] - 2026-11-23

### Fixed
- The observer burned through model usage limits. It kept one resumed conversation per session, so every tool event re-read the whole session history: one small event cost 50–90k tokens, and the cost kept growing with the session. The 400k-character cap never applied, because its counter reset whenever the conversation was resumed.
- Recorded `discovery_tokens` were cumulative per conversation, so token stats were heavily overstated.

### Changed
- Every observer call is now a fresh conversation (no `--resume` / `--conversation`). It carries only the rules, the user's request, the last summary, the titles already recorded and the new events, so a call costs about the same at event 500 as at event 5.
- Events are sent once a session has been quiet for `observer_quiet_sec` (default 60), as soon as `observer_batch_size` events are queued (default 15, was 1), or when the session ends. A busy session makes about one call a minute instead of one per tool.
- The extra "new request" priming call is gone: the request travels with the first batch.
- A request that recorded nothing and got only a short reply no longer triggers a summary call.

## [0.1.0] - 2026-11-22

First public release.

### Added
- One-command install: `curl -fsSL https://raw.githubusercontent.com/aboalrejalai/openmemo/main/install.sh | sh`.
- `memo --version`.
- Hybrid search (`hybrid-rrf`) that fuses vault FTS5, session BM25, an Arabic/substring trigram index and knowledge-graph aliases, all local.
- `memo ui`: local web Studio with the knowledge graph, memory stream and dossier reader.
- `memo init`: detects and wires Claude Code, Cursor, Codex CLI, Gemini CLI, Antigravity, Windsurf and OpenCode.
- MCP server over stdio, plus a password-protected remote MCP container (`docker compose up -d`).
- Demo vault with templates, a demo project note and a graph entity.
- GitHub Actions CI on Linux, macOS and Windows (Python 3.9, 3.12 and 3.13), plus installer and Docker server jobs.
- `SECURITY.md` and this changelog.
- Windows support: `irm .../install.ps1 | iex`, a `memo.cmd` launcher, and portable file locks (`scripts/oslock.py`).

### Fixed
- Two sessions whose ids shared their first 8 characters could overwrite each other's note when they had the same topic on the same day.
- Note templates carried a fixed Second Brain sync id, so every new note shared it.
- The Claude, Codex and Cursor plugin manifests pointed at a private repository.
- The worker and `memo ui` could hang on start on machines with slow DNS: Python's HTTP server did a reverse DNS lookup when binding.
- Two identical prompts sent in the same millisecond were stored as one.
- Without `MEMO_VAULT`, the capture code fell back to a personal path instead of the checkout or `~/openmemo`.
- The server image defaulted to the Asia/Riyadh time zone; it is UTC now (set `TZ` to change it).
- `memo init` now links the skills into `~/.claude/skills/` too, so Claude Code sees them.
- The `memo` and `memo-vault` skills can be invoked by the agent on its own again.

### Changed
- All components now carry version 0.1.0 (they were 2.1.0, 2.0.0 and 1.0.0).
- Python 3.9 is the minimum supported version (macOS ships with it).
- Personal names and private data were removed from docs, templates, tests and tool descriptions.

[Unreleased]: https://github.com/aboalrejalai/openmemo/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/aboalrejalai/openmemo/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/aboalrejalai/openmemo/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/aboalrejalai/openmemo/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/aboalrejalai/openmemo/releases/tag/v0.1.0
