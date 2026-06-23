<div align="center">

# 🧠 vault-brain

### Your notes, but they *answer back*.

A **local, zero-cost "second brain"** for your Obsidian / Markdown vault.
It doesn't just search — it **reads your notes and answers**, with sources,
**knowledge gaps**, and contradiction warnings.

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![100% local](https://img.shields.io/badge/100%25-local-success)
![Cost](https://img.shields.io/badge/cost-%E2%82%AC0-brightgreen)
![No API key](https://img.shields.io/badge/engine-no%20API%20key-orange)

*Inspired by [garrytan/gbrain](https://github.com/garrytan/gbrain) — rebuilt to run fully local & free.*

</div>

---

> **Search** shows you 10 files and says *"read them yourself."*
> **vault-brain** reads them for you, answers — **and tells you what's missing.**

```text
$ vault ask "what's in my marathon plan and what's missing?"

Answer: A 24-week sub-3:20 plan in 4 phases (base → build → peak → taper),
        80/20 easy/hard, long runs ramping to 32 km, race pace 4:44/km.

Sources: [[Training Plan]] · [[Long Runs]] · [[Race Day]]

⚠️ Gaps:
  • no in-race fueling strategy (gels) recorded
  • exam date conflict: calendar says 27.07, your note says 30.07
  • no current fitness baseline since April

Freshness: plan last edited 75 days ago — a reality-check is overdue.
```

That **"Gaps" block is the whole point** — it tells you what your own brain *doesn't* know.

## ✨ What makes it different

- 🔎 **Hybrid retrieval** — semantic vectors **+** BM25 keywords, fused with RRF (+ optional cross-encoder rerank). Finds notes by *meaning*, not just exact words.
- 🧩 **Mandatory gap analysis** — every answer surfaces what's missing or contradictory.
- 🕸️ **Self-wiring knowledge graph** from your `[[wikilinks]]` — zero LLM calls.
- 🌙 **Dream cycle** — duplicates, orphans, stale notes, contradictions, backlink suggestions.
- 🩺 **Doctor** (vault health audit) · **schema** validation · **compiled-truth/timeline** pages.
- 🗄️ **SQLite/FTS5** mirror, self-healing `--rebuild`. Markdown stays the source of truth.
- 💸 **100% local, €0** — no server, no Postgres, no API key for the engine.

## 🧬 How it works

Each note becomes ~384 numbers (an **embedding**) — a *map of meaning* where similar notes sit close together:

```text
  Marathon ● Long Run ● Tempo          🏃 running cluster
  Recovery ● HRV ● Sleep ● Whoop       😴 recovery cluster
  Exam ● Stochastics ● Lecture         🎓 uni cluster
```

Your question is placed on the same map → nearest notes are pulled, fused with keyword
search, read in full, and synthesized into an answer **plus an explicit list of gaps**.
Indexes are precomputed & cached, so queries are fast.

## 🧩 Modules

| File | Does |
|---|---|
| `retrieve.py` | BM25 keyword search + cache + staleness |
| `sweep.py` | Multi-angle retrieval + RRF fusion |
| `hybrid.py` | **Vector + BM25 + RRF** (+ `--rerank`) — best search |
| `embed.py` | Local embeddings (fastembed, multilingual) |
| `graph.py` | Typed knowledge graph from `[[links]]` |
| `db.py` | SQLite/FTS5 store, `--rebuild` |
| `dream.py` | Gap-sweep: recent / stale / orphans / dupes / backlinks / contradictions |
| `doctor.py` | Vault health report |
| `schema.py` | Page-type taxonomy + validation |
| `compile.py` | Compiled-truth / timeline note structure |
| `think.py` | One-command answer (retrieval + LLM synthesis) |
| `capture.py` | Quick-capture inbox |
| `serve.py` | MCP server — use it from Cursor / ChatGPT / Claude Desktop |
| `nightly.sh` | Daemon: re-index → dream-sweep → briefing (cron) |

## 🚀 Quick start

```bash
git clone https://github.com/BatuCani/vault-brain.git
cd vault-brain
export VAULT_BRAIN_VAULT="$HOME/Obsidian/MyVault"

pip install fastembed          # optional: semantic search
python3 embed.py --build       # one-time index (incremental afterwards)

python3 hybrid.py --top 6 --pretty "what's in my training plan and what's missing?"
```

**As a [Claude Code](https://claude.com/claude-code) skill:** drop the folder into
`~/.claude/skills/vault-brain/` and just say *"ask the vault: …"* — `SKILL.md` defines the
answer format (prose + sources + gaps + staleness).

## 🔐 Privacy

The engine is local; your notes never leave your machine (except the snippets sent to your
LLM during synthesis). The derived indexes (`*.pkl`, `*.db`, …) are **git-ignored** — they
contain your note content and must never be committed.

## 📄 License

MIT — do whatever you want. Concept credit: [garrytan/gbrain](https://github.com/garrytan/gbrain).
