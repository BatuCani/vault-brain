---
name: vault-brain
description: Beantwortet Fragen über deinen eigenen Obsidian-Vault (Vault) — nicht als Trefferliste, sondern als synthetisierte Antwort mit Quellen, Wissenslücken (Gaps) und Staleness-Hinweisen. Wie GBrains "think": liest die relevanten Notizen und gibt die Antwort, statt nur Dokumente zu zeigen. Use when user says "vault ask", "frag den vault", "frag mein brain", "was weiß mein brain über", "was weiß ich über", "such im vault", "vault brain", oder eine Frage stellt, die aus den eigenen Notizen (Training, Uni, Gesundheit, Projekte, Journal …) beantwortet werden soll.
---

# Vault Brain — dein persönliches GBrain-`think`

Macht aus Claude Code die Synthese-Schicht über dem Vault: Retrieval per BM25
(`retrieve.py`), dann eine echte Antwort statt einer Trefferliste. Läuft komplett
lokal, 0 € (kein API-Key, kein Plugin, kein Ollama).

**Vault-Pfad:** `~/Obsidian/Vault`

## Ablauf (immer in dieser Reihenfolge)

### 1. Retrieval
Führe das Skript mit der Frage des Users aus (aus dem Skill-Ordner):

```bash
cd ~/.claude/skills/vault-brain && python3 retrieve.py "<die frage des users>"
```

- Default Top-5. Bei breiten Fragen `--top 8`.
- Liefert JSON: `results[]` mit `relpath`, `wikilink`, `title`, `score`,
  `modified`, `age_days`, `stale`, `snippets`.
- `--pretty` für eine schnelle, lesbare Übersicht (für dich, nicht zum Parsen).

### 2. Notizen lesen
Lies die **Top-Treffer im Volltext** mit dem Read-Tool (Pfad = `vault + relpath`).
Faustregel: die obersten 3–5 Treffer ganz lesen. Snippets reichen NICHT — sie
sind nur der Köder; die Antwort baust du aus dem echten Notizinhalt.

### 3. Antwort synthetisieren — IMMER dieses Format
Schreibe eine zusammenhängende Antwort, **nicht** eine Liste von Dokumenten:

> **Antwort:** 2–6 Sätze Prosa, die die Frage direkt beantwortet. Cross-Notiz-
> Reasoning erlaubt (mehrere Notizen kombinieren). Konkret, kein Geschwafel.
>
> **Quellen:** die tatsächlich benutzten Notizen als `[[Wikilink]]`
> (Feld `wikilink` aus dem JSON), je eine Zeile mit Mini-Begründung.
>
> **Wissenslücken (Gaps):** ← der wichtigste Teil. Liste konkret auf, was der
> Vault zu dieser Frage **nicht** abdeckt. Nicht „eventuell fehlt was", sondern
> spezifisch: „kein aktuelles Gewicht geloggt", „letzter Long-Run-Eintrag ist von
> vor 3 Wochen", „keine Notiz zu Ernährung am Wettkampftag". Wenn das Brain die
> Frage vollständig abdeckt: „Keine offensichtlichen Lücken." Erfinde keine.
>
> **Aktualität:** Wenn benutzte Notizen `stale` (Feld true, >45 Tage alt) sind
> oder das Thema zeitkritisch ist, warne explizit mit Datum:
> „⚠️ Trainingsplan zuletzt 2026-04-30 geändert (vor 53 Tagen) — evtl. veraltet."
> Sonst weglassen.

**Prinzipien**
- Antworte nur aus dem, was wirklich in den Notizen steht. Spekulation gehört in
  „Gaps", nicht in „Antwort".
- Widersprüche zwischen Notizen aktiv benennen (z. B. zwei verschiedene
  Zielzeiten) — nicht stillschweigend eine wählen.
- Keine Treffer / Frage nicht aus dem Vault beantwortbar? Sag das klar und nenn
  in „Gaps", welche Notiz fehlen würde. Nicht aus Allgemeinwissen auffüllen und
  so tun, als käme es aus dem Brain.

### 4. Optional in Obsidian ablegen
Wenn der User die Antwort gespeichert haben will (Trigger: „--save", „speicher
das", „leg das in obsidian ab", „als notiz"), schreibe sie nach
`Vault/_Brain/JJJJ-MM-TT <kurzer-slug>.md` mit diesem Frontmatter:

```markdown
---
type: brain-answer
question: "<die frage>"
created: JJJJ-MM-TT
sources: ["[[notiz-a]]", "[[notiz-b]]"]
---

# <Frage>

<Antwort-Prosa>

## Quellen
- [[notiz-a]] — warum
- [[notiz-b]] — warum

## Wissenslücken
- …

## Aktualität
- …
```

Lege den Ordner `_Brain/` an, falls er fehlt. Diese Notizen erscheinen sofort in
Obsidian und sind über Backlinks mit den Quellen verknüpft. (`_Brain/` ist in
`retrieve.py` von der Indexierung ausgeschlossen, damit generierte Antworten die
Suche nicht zumüllen.)

## Hinweise
- Erster Lauf indexiert alle ~1200 Notizen (dauert ein paar Sekunden, iCloud);
  danach cached `retrieve.py` per mtime → Folgefragen sind schnell.
- BM25 = Stichwort-Matching. Wenn der User umgangssprachlich fragt, übersetze die
  Frage beim Retrieval in die wahrscheinlichen Vault-Begriffe (z. B. „wie fit bin
  ich gerade" → `recovery whoop schlaf hrv training belastung`). Ruhig 1–2
  retrieve-Läufe mit verschiedenen Stichworten, wenn der erste dünn ist.
- **GBrain-Vollausbau ist gebaut** (Modul-Abschnitte unten): `hybrid.py` (Vektor+BM25+RRF),
  `embed.py`, `db.py` (SQLite/FTS5), `doctor.py` (Audit), `schema.py`, `compile.py`,
  `serve.py` (MCP). **Beste Suche = `hybrid.py`**, sobald `embed.py --build` einmal über
  den Vault lief; sonst `sweep.py` / `retrieve.py`.

## dream.py — Dream Cycle (Gap-Sweep, 6 Heuristiken)

`dream.py` scannt den Vault heuristisch (kein LLM, reine stdlib) und schreibt einen Gap-Report:

- **A) Recent** — in den letzten N Tagen geändert (`--days`, default 7)
- **B) Stale + verlinkt** — alt aber oft verlinkt (`--stale-days`, default 60) → evtl. veraltet
- **C) Orphans** — keine ein-/ausgehenden `[[links]]`
- **D) Near-Duplicates** — Jaccard über Token-Shingles > Schwelle → Merge-Kandidaten
- **E) Backlink-Tipps** — Orphans, die im Text anderer Notizen erwähnt werden → fehlende `[[Links]]`
- **F) Widersprüche** — gleicher Dataview-Schlüssel, verschiedene Werte (z. B. zwei Zielzeiten)

```bash
python3 ~/.claude/skills/vault-brain/dream.py            # alle A–F, stdout
python3 ~/.claude/skills/vault-brain/dream.py --write    # → _Brain/Daily-Gaps.md
python3 ~/.claude/skills/vault-brain/dream.py --no-duplicates --no-suggest-links --no-contradictions  # nur A/B/C
python3 ~/.claude/skills/vault-brain/dream.py --jaccard 0.5 --shingle-size 2  # empfindlicher
```

Crontab (täglich 03:00): `0 3 * * * /usr/bin/python3 ~/.claude/skills/vault-brain/dream.py --write >> /tmp/dream_cron.log 2>&1`
Optionaler LLM-Schritt danach: `claude -p "Lies _Brain/Daily-Gaps.md und mach ein 300-Wörter-Briefing, priorisiert nach Aktionierbarkeit."`
Report landet in `Vault/_Brain/Daily-Gaps.md` (sofort in Obsidian). `_Brain/` ist von der Indexierung ausgeschlossen.

## graph.py — Typed-Link Knowledge-Graph

`graph.py` extrahiert einen relationalen Graphen aus dem Vault (reine stdlib,
null LLM-Calls). Kanten-Typen:
- **mentions** — schlichter `[[Wikilink]]` im Fließtext
- **works_at / attended / founded / advises / …** — Dataview Inline-Feld
  `verb:: [[Ziel]]` oder `verb:: Plaintext`

**Wann benutzen:** Wenn der User fragt „wer hängt mit X zusammen?", „welche
Projekte/Personen sind verbunden?", „wer attended Meeting Q1?", „alle
works_at-Beziehungen?" — also relationale Fragen statt Volltext-Fragen.
Für Volltext-Retrieval bleibt `retrieve.py` die erste Wahl.

```bash
# Einmal bauen (graph.json landet neben graph.py):
python3 ~/.claude/skills/vault-brain/graph.py --build

# Alle direkten Nachbarn eines Knotens + Kantentypen:
python3 ~/.claude/skills/vault-brain/graph.py --neighbors 'Lukas Roth'

# Alle Kanten eines bestimmten Typs:
python3 ~/.claude/skills/vault-brain/graph.py --type works_at
python3 ~/.claude/skills/vault-brain/graph.py --type attended

# Anderen Vault (z.B. Synthetik-Test):
python3 ~/.claude/skills/vault-brain/graph.py --vault /tmp/vb_test_graph --build
```

Output: JSON-Adjazenzliste `{node: [{target, type, source}]}` in `graph.json`.
`--neighbors` und `--type` lesen `graph.json` — vorher `--build` ausführen.
Überspringt `.obsidian/`, `.trash/`, `_Brain/`.

## sweep.py — Multi-Angle-Retrieval + RRF-Fusion

`sweep.py` ist die robustere Retrieval-Variante (importiert `retrieve.py`): es läuft
BM25 für **mehrere Stichwort-Winkel** (Rohfrage / ohne Stoppwörter / `--also`-Synonyme)
und fusioniert die Rankings per Reciprocal Rank Fusion (RRF, k=60). Das ist die
„Fusion"-Hälfte von GBrains Hybrid-Suche — ohne Embeddings.

**Nutze `sweep.py` statt `retrieve.py`, wenn:** die Frage umgangssprachlich/vage ist
(„wie fit bin ich gerade"), du Synonyme mitsuchen willst, oder breite Themenabdeckung
brauchst. Für präzise Stichwort-Fragen reicht `retrieve.py` (schneller, kein RRF-Overhead).

```bash
python3 ~/.claude/skills/vault-brain/sweep.py --top 6 \
  --also 'recovery hrv schlaf' 'wie fit bin ich gerade'
```

Output wie `retrieve.py`, aber mit `rrf_score` statt `score` und `angle_hits`
(welche Winkel das Dokument gefunden haben). Danach wie gewohnt: Top-Notizen lesen →
Antwort + Quellen + Gaps synthetisieren.

## hybrid.py — Vektor + BM25 + RRF (volle GBrain-Hybrid-Suche) ⭐

**Beste Suche.** Kombiniert BM25 (`retrieve.py`) + semantische Vektor-Suche (`embed.py`)
per RRF (k=60) — findet auch Notizen **ohne Keyword-Overlap**.

```bash
python3 ~/.claude/skills/vault-brain/hybrid.py --top 6 'frage'
```

**Voraussetzung:** einmal `embed.py --build` über den Vault. Output-Felder:
`rrf_score / bm25_rank / vec_rank / cosine_score`. Danach wie immer: Notizen lesen → synthetisieren.

## embed.py — Lokale Vektor-Embeddings

```bash
python3 ~/.claude/skills/vault-brain/embed.py --build         # einmal (inkrementell per mtime)
python3 ~/.claude/skills/vault-brain/embed.py --query 'text' --top 5
```

Backend: `fastembed` (multilingual DE+EN, ONNX CPU, 0 €), stdlib-Fallback wenn nicht verfügbar.

## db.py — SQLite/FTS5 Store (self-healing)

Markdown = Source of Truth, in SQLite gespiegelt, jederzeit `--rebuild`-bar (FTS5, stdlib).

```bash
python3 ~/.claude/skills/vault-brain/db.py --rebuild
python3 ~/.claude/skills/vault-brain/db.py --search 'begriff' --top 5
python3 ~/.claude/skills/vault-brain/db.py --stats
```

## doctor.py — Vault-Gesundheitsreport (`gbrain doctor`)

```bash
python3 ~/.claude/skills/vault-brain/doctor.py
```

Prüft cause-ranked: kaputte `[[Links]]`, Schema-Verstöße, Waisen, stale-but-linked,
fehlende Embeddings. Vor größeren Sessions / nach Massenimporten sinnvoll.

## schema.py + schema.json — Page-Type-Taxonomie

```bash
python3 ~/.claude/skills/vault-brain/schema.py --validate "$VAULT"
python3 ~/.claude/skills/vault-brain/schema.py --show-types
```

9 Typen: training-log, training-plan, calendar-event, uni-module, project, daily-note,
knowledge, person, note. Typ-Erkennung via `type:`-Frontmatter → Pfad → Dateiname.

## compile.py — Compiled-Truth/Timeline-Pattern

Gegen wuchernde Append-Logs: oben Synthese (überschreibbar), unten datierte Timeline
(append-only, Sentinel `<!-- timeline -->`).

```bash
python3 ~/.claude/skills/vault-brain/compile.py --init <datei>
python3 ~/.claude/skills/vault-brain/compile.py --append <datei> "datierter eintrag"
python3 ~/.claude/skills/vault-brain/compile.py --truth <datei> "neue synthese"
python3 ~/.claude/skills/vault-brain/compile.py --check "$VAULT"   # Kandidaten finden
```

## serve.py — MCP-Server (Vault-Brain für andere Clients)

Exponiert `vault_search` / `vault_hybrid` / `vault_graph` / `vault_brain_status` via MCP (stdio)
→ aus Cursor / ChatGPT-Desktop / Claude-Desktop abfragbar.

```
claude mcp add vault-brain -- python3 ~/.claude/skills/vault-brain/serve.py
```
