#!/usr/bin/env python3
"""
dream.py — Vault-Brain Gap-Sweep (Dream Cycle)
================================================
Scannt den Vault (oder einen beliebigen --vault) nach sechs Heuristiken:

  A) RECENT        — Notizen, die in den letzten N Tagen geändert wurden
  B) STALE         — Notizen, die >60 Tage alt SIND, aber häufig verlinkt werden
  C) ORPHANS       — Notizen ohne ein- oder ausgehende [[links]]
  D) NEAR-DUPES    — Paare mit Jaccard-Ähnlichkeit über Schwelle (Token-Shingles)
  E) BACKLINK-TIPS — Orphans, die schon im Text anderer Notizen erwähnt werden
  F) CONTRADICTIONS— Notizen mit gleicher benannter Entität + widersprüchlichen
                      Zahlen/Daten (z.B. zwei 'Zielzeit'-Werte)

Erzeugt einen Gap-Report-Markdown.

CLI:
  python3 dream.py [--vault PATH] [--days N] [--stale-days N] [--write]
                   [--duplicates] [--suggest-links] [--contradictions]
                   [--jaccard FLOAT] [--shingle-size N]

  --vault           Pfad zum Obsidian-Vault   (default: Vault in iCloud)
  --days            Lookback-Fenster "recent" (default: 7)
  --stale-days      Schwelle für "stale"      (default: 60)
  --write           Report in _Brain/Daily-Gaps.md schreiben
  --duplicates      Near-Duplicate-Scan einschalten (default: an)
  --no-duplicates   Near-Duplicate-Scan ausschalten
  --suggest-links   Backlink-Vorschläge für Orphans einschalten (default: an)
  --no-suggest-links Backlink-Vorschläge ausschalten
  --contradictions  Widerspruchs-Scan einschalten (default: an)
  --no-contradictions Widerspruchs-Scan ausschalten
  --jaccard FLOAT   Jaccard-Schwelle für Duplikate (default: 0.6)
  --shingle-size N  Shingle-Größe (default: 3 Token)

Ohne --write: Report wird gedruckt, nichts geschrieben.
Pure Python 3 stdlib — kein pip, kein API, kein Ollama.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

# ---------------------------------------------------------------------------
# Konstanten
# ---------------------------------------------------------------------------

VAULT_DEFAULT = Path(
    os.path.expanduser(
        "~/Obsidian/Vault"
    )
)

SKIP_DIRS = {".obsidian", ".trash", "_Brain", "_Archive", "_Inactive"}

STALE_DEFAULT_DAYS = 60
RECENT_DEFAULT_DAYS = 7

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:\|[^\]]+)?\]\]")

# Tokenizer: Wörter aus alphanumerischen Zeichen (inkl. Umlaute), mind. 2 Zeichen
TOKEN_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)

# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------


def iter_notes(vault: Path) -> list[Path]:
    """Alle .md-Dateien im Vault (SKIP_DIRS ausschließen)."""
    notes: list[Path] = []
    for root, dirs, files in os.walk(vault):
        dirs[:] = [
            d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
        ]
        for fname in files:
            if fname.endswith(".md"):
                notes.append(Path(root) / fname)
    return notes


def note_age_days(path: Path, now_ts: float) -> float:
    """Alter einer Notiz in Tagen (basierend auf mtime)."""
    try:
        mtime = path.stat().st_mtime
        return (now_ts - mtime) / 86400.0
    except OSError:
        return 0.0


def extract_outlinks(content: str) -> set[str]:
    """Alle [[Ziele]] aus dem Dateiinhalt extrahieren (lowercase, normiert)."""
    raw = WIKILINK_RE.findall(content)
    return {t.strip().lower() for t in raw}


def stem_lower(path: Path) -> str:
    """Datei-Stem (ohne .md) in Kleinbuchstaben, für Link-Matching."""
    return path.stem.lower()


def tokenize(text: str) -> list[str]:
    """Tokenisiert Text: Kleinbuchstaben-Tokens mit mind. 2 Zeichen."""
    return [t.lower() for t in TOKEN_RE.findall(text)]


def make_shingles(tokens: list[str], size: int = 3) -> set[str]:
    """Erzeugt n-Gram-Shingles aus einer Token-Liste."""
    if len(tokens) < size:
        return {" ".join(tokens)} if tokens else set()
    return {" ".join(tokens[i : i + size]) for i in range(len(tokens) - size + 1)}


def jaccard(set_a: set, set_b: set) -> float:
    """Jaccard-Ähnlichkeit zweier Mengen."""
    if not set_a and not set_b:
        return 1.0
    union = len(set_a | set_b)
    if union == 0:
        return 0.0
    return len(set_a & set_b) / union


# ---------------------------------------------------------------------------
# Heuristik D: Near-Duplicates via Jaccard über Token-Shingles
# ---------------------------------------------------------------------------


def find_near_duplicates(
    notes: list[Path],
    vault: Path,
    threshold: float = 0.6,
    shingle_size: int = 3,
) -> list[tuple[str, str, float]]:
    """
    Vergleicht alle Notiz-Paare per Jaccard-Shingle-Ähnlichkeit.

    Gibt Liste von (relpath_a, relpath_b, score) zurück, sortiert nach Score desc.
    Nur Paare über threshold werden zurückgegeben.

    Laufzeit: O(n^2) — akzeptabel für typische Vault-Größen (<5000 Notizen).
    Für große Vaults wäre MinHash/LSH angebracht; hier reine stdlib.
    """
    # Shingles vorberechnen
    shingle_map: dict[Path, set[str]] = {}
    for note in notes:
        try:
            content = note.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            content = ""
        tokens = tokenize(content)
        shingle_map[note] = make_shingles(tokens, size=shingle_size)

    duplicates: list[tuple[str, str, float]] = []

    def rel(p: Path) -> str:
        try:
            return str(p.relative_to(vault))
        except ValueError:
            return str(p)

    # Paarweise Vergleiche (nur oberes Dreieck)
    notes_list = list(notes)
    for i in range(len(notes_list)):
        for j in range(i + 1, len(notes_list)):
            a, b = notes_list[i], notes_list[j]
            sa = shingle_map.get(a, set())
            sb = shingle_map.get(b, set())
            # Schnellprüfung: leere Dokumente überspringen
            if not sa and not sb:
                continue
            score = jaccard(sa, sb)
            if score >= threshold:
                duplicates.append((rel(a), rel(b), round(score, 3)))

    duplicates.sort(key=lambda x: -x[2])
    return duplicates


# ---------------------------------------------------------------------------
# Heuristik E: Backlink-Vorschläge für Orphan-Notizen
# ---------------------------------------------------------------------------


def find_backlink_suggestions(
    orphans: list[Path],
    all_notes: list[Path],
    vault: Path,
) -> list[tuple[str, list[str]]]:
    """
    Für jeden Orphan: Welche anderen Notizen erwähnen den Orphan-Titel im Text
    (aber verlinken ihn noch nicht per [[link]])?

    Gibt Liste von (orphan_relpath, [kandidat_relpath, ...]) zurück.
    Nur Orphans mit mindestens einem Kandidaten werden zurückgegeben.
    """

    def rel(p: Path) -> str:
        try:
            return str(p.relative_to(vault))
        except ValueError:
            return str(p)

    orphan_set = set(orphans)
    suggestions: list[tuple[str, list[str]]] = []

    for orphan in orphans:
        orphan_stem = orphan.stem  # Originaltitel (case-preserving) für Suche
        orphan_stem_lower = orphan_stem.lower()
        # Kandidaten-Notizen: alle außer dem Orphan selbst
        candidates: list[str] = []
        for note in all_notes:
            if note == orphan:
                continue
            # Schon ein Orphan? (würden wir trotzdem vorschlagen)
            try:
                content = note.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            # Prüfen: erwähnt der Text den Orphan-Titel?
            existing_links = {t.lower() for t in WIKILINK_RE.findall(content)}
            if orphan_stem_lower in existing_links:
                # Schon verlinkt — kein Vorschlag nötig
                continue
            # Prüfen: kommt der Stem (case-insensitive) im Text vor?
            if orphan_stem_lower in content.lower():
                candidates.append(rel(note))
        if candidates:
            suggestions.append((rel(orphan), sorted(candidates)))

    return suggestions


# ---------------------------------------------------------------------------
# Heuristik F: Contradiction-Kandidaten (gleiche Entität, widersprüchliche Werte)
# ---------------------------------------------------------------------------

# Muster für "Schlüssel: Wert" — erfasst Dataview-Felder und einfache Key-Value-Paare
# Beispiel: "Zielzeit:: 3:29:00"  oder  "Kalorienbudget: 2800 kcal"
KV_RE = re.compile(
    r"^[>*\-]?\s*(?P<key>[A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß0-9_\- ]{0,40}):{1,2}\s*"
    r"(?P<value>[^\n]{1,120})$",
    re.MULTILINE,
)

# Wert-Extraktion: erstes Vorkommen von Zahl oder Zeitangabe (zB 3:29, 2026-07-30)
VALUE_RE = re.compile(
    r"(\d{1,4}:\d{2}(?::\d{2})?|\d{4}-\d{2}-\d{2}|\d+(?:[.,]\d+)?(?:\s*[a-zA-Z]+)?)"
)


def normalize_key(key: str) -> str:
    """Schlüssel normieren: Kleinbuchstaben, Leerzeichen/Bindestriche kollabieren."""
    return re.sub(r"[\s\-_]+", "_", key.strip().lower())


def extract_kv_pairs(content: str) -> list[tuple[str, str]]:
    """
    Extrahiert (normierter_schlüssel, erster_wert) aus dem Text.
    Gibt deduplizierte Liste zurück.
    """
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str]] = []
    for m in KV_RE.finditer(content):
        key = normalize_key(m.group("key"))
        raw_val = m.group("value").strip()
        # Ersten "messbaren" Wert extrahieren (Zahl oder Datum)
        vm = VALUE_RE.search(raw_val)
        if vm:
            val = vm.group(1).strip()
            pair = (key, val)
            if pair not in seen:
                seen.add(pair)
                result.append(pair)
    return result


def find_contradictions(
    notes: list[Path],
    vault: Path,
) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """
    Sucht Paare von Notizen, die denselben Schlüssel mit unterschiedlichem Wert haben.

    Gibt Liste von (relpath_a, relpath_b, [(schlüssel, wert_a, wert_b), ...]) zurück.
    Paare ohne tatsächliche Unterschiede werden übersprungen.

    Implementierung: Für jeden Schlüssel → alle Notizen mit diesem Schlüssel →
    wenn ein Schlüssel in ≥2 Notizen mit verschiedenen Werten vorkommt → Kandidat.
    """

    def rel(p: Path) -> str:
        try:
            return str(p.relative_to(vault))
        except ValueError:
            return str(p)

    # Für jeden normierten Schlüssel: Liste von (value, relpath)
    key_index: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for note in notes:
        try:
            content = note.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        pairs = extract_kv_pairs(content)
        note_rel = rel(note)
        for key, val in pairs:
            key_index[key].append((val, note_rel))

    # Widersprüche finden: gleicher Key, verschiedene Werte
    # Ausgabe: pro Paar von Notizen + Keys mit Widerspruch
    pair_conflicts: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)

    for key, entries in key_index.items():
        # Nur Keys mit ≥2 verschiedenen Werten sind interessant
        unique_vals = {val for val, _ in entries}
        if len(unique_vals) < 2:
            continue
        # Paarweise Konflikte
        entry_list = list(entries)
        for i in range(len(entry_list)):
            for j in range(i + 1, len(entry_list)):
                val_a, path_a = entry_list[i]
                val_b, path_b = entry_list[j]
                if val_a == val_b:
                    continue
                # Kanonisch: kleinerer Pfad zuerst
                if path_a > path_b:
                    path_a, path_b = path_b, path_a
                    val_a, val_b = val_b, val_a
                pair_key = (path_a, path_b)
                pair_conflicts[pair_key].append((key, val_a, val_b))

    results: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    for (path_a, path_b), conflicts in sorted(pair_conflicts.items()):
        results.append((path_a, path_b, conflicts))

    return results


# ---------------------------------------------------------------------------
# Haupt-Scan-Logik
# ---------------------------------------------------------------------------


def sweep(
    vault: Path,
    days: int = RECENT_DEFAULT_DAYS,
    stale_days: int = STALE_DEFAULT_DAYS,
    do_duplicates: bool = True,
    do_suggest_links: bool = True,
    do_contradictions: bool = True,
    jaccard_threshold: float = 0.6,
    shingle_size: int = 3,
) -> dict:
    """
    Gibt ein Dict zurück:
      {
        "recent":           [(relpath, age_days), ...],
        "stale":            [(relpath, age_days, inlink_count), ...],
        "orphans":          [relpath, ...],
        "duplicates":       [(relpath_a, relpath_b, score), ...],
        "link_suggestions": [(orphan_relpath, [kandidat_relpath, ...]), ...],
        "contradictions":   [(relpath_a, relpath_b, [(key, val_a, val_b), ...]), ...],
        "total_notes":      int,
        "vault":            str,
        "as_of":            str,
      }
    """
    now_ts = datetime.datetime.now().timestamp()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    notes = iter_notes(vault)
    if not notes:
        return {
            "recent": [],
            "stale": [],
            "orphans": [],
            "duplicates": [],
            "link_suggestions": [],
            "contradictions": [],
            "total_notes": 0,
            "vault": str(vault),
            "as_of": now_str,
        }

    # Index: stem -> Path (für Link-Auflösung)
    stem_to_path: dict[str, Path] = {}
    for n in notes:
        stem_to_path[stem_lower(n)] = n

    # Inlink-Zähler + Outlink-Sets
    inlink_count: dict[str, int] = defaultdict(int)
    outlinks_by_note: dict[Path, set[str]] = {}

    for n in notes:
        try:
            content = n.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            content = ""
        outs = extract_outlinks(content)
        outlinks_by_note[n] = outs
        for target in outs:
            inlink_count[target] += 1

    # --- A) RECENT ---
    recent: list[tuple[Path, float]] = []
    for n in notes:
        age = note_age_days(n, now_ts)
        if age <= days:
            recent.append((n, age))
    recent.sort(key=lambda x: x[1])

    # --- B) STALE + LINKED ---
    stale: list[tuple[Path, float, int]] = []
    for n in notes:
        age = note_age_days(n, now_ts)
        if age >= stale_days:
            stem = stem_lower(n)
            links_in = inlink_count.get(stem, 0)
            if links_in > 0:
                stale.append((n, age, links_in))
    stale.sort(key=lambda x: (-x[2], x[1]))

    # --- C) ORPHANS ---
    orphan_paths: list[Path] = []
    for n in notes:
        stem = stem_lower(n)
        has_inlinks = inlink_count.get(stem, 0) > 0
        has_outlinks = len(outlinks_by_note.get(n, set())) > 0
        if not has_inlinks and not has_outlinks:
            orphan_paths.append(n)
    orphan_paths.sort()

    def rel(p: Path) -> str:
        try:
            return str(p.relative_to(vault))
        except ValueError:
            return str(p)

    # --- D) NEAR-DUPLICATES ---
    duplicates: list[tuple[str, str, float]] = []
    if do_duplicates:
        duplicates = find_near_duplicates(
            notes, vault,
            threshold=jaccard_threshold,
            shingle_size=shingle_size,
        )

    # --- E) BACKLINK-SUGGESTIONS ---
    link_suggestions: list[tuple[str, list[str]]] = []
    if do_suggest_links and orphan_paths:
        link_suggestions = find_backlink_suggestions(orphan_paths, notes, vault)

    # --- F) CONTRADICTIONS ---
    contradictions: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    if do_contradictions:
        contradictions = find_contradictions(notes, vault)

    return {
        "recent": [(rel(n), round(age, 1)) for n, age in recent],
        "stale": [
            (rel(n), round(age, 1), cnt) for n, age, cnt in stale
        ],
        "orphans": [rel(n) for n in orphan_paths],
        "duplicates": duplicates,
        "link_suggestions": link_suggestions,
        "contradictions": contradictions,
        "total_notes": len(notes),
        "vault": str(vault),
        "as_of": now_str,
    }


# ---------------------------------------------------------------------------
# Report-Generierung
# ---------------------------------------------------------------------------


def build_report(
    result: dict,
    days: int,
    stale_days: int,
    do_duplicates: bool = True,
    do_suggest_links: bool = True,
    do_contradictions: bool = True,
) -> str:
    as_of = result["as_of"]
    total = result["total_notes"]
    vault = result["vault"]

    lines: list[str] = []
    lines.append("# Vault-Brain Daily Gap Report")
    lines.append("")
    lines.append(f"**Datum:** {as_of}  ")
    lines.append(f"**Vault:** `{vault}`  ")
    lines.append(f"**Notizen gescannt:** {total}")
    lines.append("")
    lines.append("---")
    lines.append("")

    # --- A) Recent ---
    recent = result["recent"]
    lines.append(f"## A) Kürzlich geändert (letzte {days} Tage)")
    lines.append("")
    if recent:
        lines.append(f"_{len(recent)} Notiz(en) — potenziell aktive Arbeit:_")
        lines.append("")
        for relpath, age in recent:
            age_str = "heute" if age < 0.5 else f"vor {age:.1f} Tagen"
            lines.append(f"- `{relpath}` — {age_str}")
    else:
        lines.append(f"_Keine Notizen in den letzten {days} Tagen geändert._")
    lines.append("")

    # --- B) Stale + Linked ---
    stale = result["stale"]
    lines.append(
        f"## B) Veraltete Notizen mit eingehenden Links (>{stale_days} Tage)"
    )
    lines.append("")
    lines.append(
        "_Diese Notizen werden häufig verlinkt, sind aber möglicherweise veraltet:_"
    )
    lines.append("")
    if stale:
        for relpath, age, cnt in stale:
            lines.append(
                f"- `{relpath}` — {age:.0f} Tage alt, {cnt} Inlink(s)"
            )
    else:
        lines.append(
            f"_Keine stark verlinkten Notizen älter als {stale_days} Tage._"
        )
    lines.append("")

    # --- C) Orphans ---
    orphans = result["orphans"]
    lines.append("## C) Orphan-Notizen (keine ein-/ausgehenden Links)")
    lines.append("")
    if orphans:
        lines.append(
            f"_{len(orphans)} Notiz(en) ohne jegliche Verlinkung — isoliertes Wissen:_"
        )
        lines.append("")
        for relpath in orphans:
            lines.append(f"- `{relpath}`")
    else:
        lines.append("_Keine Orphans gefunden. Gut vernetzte Wissensbasis._")
    lines.append("")

    # --- D) Near-Duplicates ---
    if do_duplicates:
        duplicates = result.get("duplicates", [])
        lines.append("## D) Near-Duplicate-Kandidaten (Jaccard-Shingles)")
        lines.append("")
        if duplicates:
            lines.append(
                f"_{len(duplicates)} Paar(e) mit hoher Textähnlichkeit — "
                "Merge oder Konsolidierung erwägen:_"
            )
            lines.append("")
            for rel_a, rel_b, score in duplicates:
                lines.append(f"- **{score:.0%}** ähnlich:")
                lines.append(f"  - `{rel_a}`")
                lines.append(f"  - `{rel_b}`")
        else:
            lines.append("_Keine Near-Duplicates gefunden._")
        lines.append("")

    # --- E) Backlink-Suggestions ---
    if do_suggest_links:
        suggestions = result.get("link_suggestions", [])
        lines.append("## E) Backlink-Vorschläge für Orphans")
        lines.append("")
        if suggestions:
            lines.append(
                f"_{len(suggestions)} Orphan(s) werden bereits im Text anderer "
                "Notizen erwähnt — fehlende `[[Links]]` setzen:_"
            )
            lines.append("")
            for orphan_rel, candidates in suggestions:
                orphan_stem = Path(orphan_rel).stem
                lines.append(f"- `{orphan_rel}` wird erwähnt in:")
                for cand in candidates:
                    lines.append(
                        f"  - `{cand}` → `[[{orphan_stem}]]` einfügen"
                    )
        else:
            lines.append(
                "_Keine Orphans gefunden, die in anderen Notizen erwähnt werden._"
            )
        lines.append("")

    # --- F) Contradictions ---
    if do_contradictions:
        contradictions = result.get("contradictions", [])
        lines.append("## F) Widerspruchs-Kandidaten (gleicher Schlüssel, verschiedene Werte)")
        lines.append("")
        if contradictions:
            lines.append(
                f"_{len(contradictions)} Paar(e) mit widersprüchlichen Werten — "
                "manuelle Prüfung empfohlen:_"
            )
            lines.append("")
            for rel_a, rel_b, conflicts in contradictions:
                lines.append(f"- `{rel_a}` vs. `{rel_b}`:")
                for key, val_a, val_b in conflicts:
                    lines.append(
                        f"  - **{key}**: `{val_a}` vs. `{val_b}`"
                    )
        else:
            lines.append("_Keine Widersprüche gefunden._")
        lines.append("")

    # --- Summary ---
    lines.append("---")
    lines.append("")
    lines.append("## Zusammenfassung")
    lines.append("")
    lines.append("| Kategorie | Anzahl |")
    lines.append("|-----------|--------|")
    lines.append(f"| Kürzlich geändert         | {len(recent)} |")
    lines.append(f"| Stale + verlinkt          | {len(stale)} |")
    lines.append(f"| Orphans                   | {len(orphans)} |")
    if do_duplicates:
        lines.append(f"| Near-Duplicates           | {len(result.get('duplicates', []))} |")
    if do_suggest_links:
        lines.append(f"| Backlink-Vorschläge       | {len(result.get('link_suggestions', []))} |")
    if do_contradictions:
        lines.append(f"| Widerspruchs-Kandidaten   | {len(result.get('contradictions', []))} |")
    lines.append("")

    # --- LLM-Hint ---
    lines.append("---")
    lines.append("")
    lines.append("## Optional: LLM-Briefing")
    lines.append("")
    lines.append(
        "_Um Claude Code diesen Report in ein synthetisiertes Briefing zu verwandeln:_"
    )
    lines.append("")
    lines.append("```bash")
    lines.append(
        'claude -p "Lies ~/Obsidian/Vault/_Brain/Daily-Gaps.md und erstelle daraus ein prägnantes Briefing (max. 300 Wörter): was sind die wichtigsten Gaps, welche veralteten Notizen brauchen Updates, welche Duplikate sollten gemergt und welche Widersprüche geklärt werden? Priorität: Aktionierbarkeit."'
    )
    lines.append("```")
    lines.append("")
    lines.append("---")
    lines.append(
        "_Generiert von `dream.py` — reine Heuristik, kein LLM im Skript._"
    )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Vault-Brain Dream Cycle — Gap-Sweep ohne LLM"
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=VAULT_DEFAULT,
        help=f"Pfad zum Obsidian-Vault (default: {VAULT_DEFAULT})",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=RECENT_DEFAULT_DAYS,
        help="Lookback-Fenster für 'recent' in Tagen (default: 7)",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=STALE_DEFAULT_DAYS,
        dest="stale_days",
        help="Schwelle für 'stale' in Tagen (default: 60)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Report in VAULT/_Brain/Daily-Gaps.md schreiben",
    )

    # --- Neue Flags (je pair: --foo / --no-foo) ---
    parser.add_argument(
        "--duplicates",
        dest="duplicates",
        action="store_true",
        default=True,
        help="Near-Duplicate-Scan einschalten (default: an)",
    )
    parser.add_argument(
        "--no-duplicates",
        dest="duplicates",
        action="store_false",
        help="Near-Duplicate-Scan ausschalten",
    )
    parser.add_argument(
        "--suggest-links",
        dest="suggest_links",
        action="store_true",
        default=True,
        help="Backlink-Vorschläge für Orphans einschalten (default: an)",
    )
    parser.add_argument(
        "--no-suggest-links",
        dest="suggest_links",
        action="store_false",
        help="Backlink-Vorschläge ausschalten",
    )
    parser.add_argument(
        "--contradictions",
        dest="contradictions",
        action="store_true",
        default=True,
        help="Widerspruchs-Scan einschalten (default: an)",
    )
    parser.add_argument(
        "--no-contradictions",
        dest="contradictions",
        action="store_false",
        help="Widerspruchs-Scan ausschalten",
    )

    # --- Tuning-Parameter ---
    parser.add_argument(
        "--jaccard",
        type=float,
        default=0.6,
        metavar="FLOAT",
        help="Jaccard-Schwelle für Near-Duplicate-Erkennung (default: 0.6)",
    )
    parser.add_argument(
        "--shingle-size",
        type=int,
        default=3,
        dest="shingle_size",
        metavar="N",
        help="Shingle-Größe für Jaccard (default: 3 Token)",
    )

    args = parser.parse_args()

    vault = args.vault.expanduser().resolve()

    if not vault.exists():
        print(
            f"[dream.py] FEHLER: Vault-Pfad existiert nicht: {vault}",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"[dream.py] Scanne: {vault}", file=sys.stderr)
    result = sweep(
        vault,
        days=args.days,
        stale_days=args.stale_days,
        do_duplicates=args.duplicates,
        do_suggest_links=args.suggest_links,
        do_contradictions=args.contradictions,
        jaccard_threshold=args.jaccard,
        shingle_size=args.shingle_size,
    )
    print(
        f"[dream.py] {result['total_notes']} Notizen | "
        f"{len(result['recent'])} recent | "
        f"{len(result['stale'])} stale | "
        f"{len(result['orphans'])} orphans | "
        f"{len(result.get('duplicates', []))} dupes | "
        f"{len(result.get('link_suggestions', []))} link-tips | "
        f"{len(result.get('contradictions', []))} contradictions",
        file=sys.stderr,
    )

    report = build_report(
        result,
        days=args.days,
        stale_days=args.stale_days,
        do_duplicates=args.duplicates,
        do_suggest_links=args.suggest_links,
        do_contradictions=args.contradictions,
    )

    if args.write:
        out_dir = vault / "_Brain"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "Daily-Gaps.md"
        out_path.write_text(report, encoding="utf-8")
        print(f"[dream.py] Report geschrieben: {out_path}", file=sys.stderr)
    else:
        print(report)

    # Crontab-Vorschlag (immer auf stderr)
    print("", file=sys.stderr)
    print("─" * 60, file=sys.stderr)
    print("CRONTAB (täglich 03:00):", file=sys.stderr)
    print(
        f"  0 3 * * * /usr/bin/python3 {__file__} --write >> /tmp/dream_cron.log 2>&1",
        file=sys.stderr,
    )
    print("", file=sys.stderr)
    print("LLM-Schritt (optional, nach dem Cron):", file=sys.stderr)
    print(
        '  /usr/local/bin/claude -p "Lies ~/Obsidian/Vault/_Brain/Daily-Gaps.md und erstelle ein prägnantes Briefing (max 300 Wörter): wichtigste Gaps, veraltete Notizen, Duplikate und Widersprüche. Priorität: Aktionierbarkeit."',
        file=sys.stderr,
    )
    print("─" * 60, file=sys.stderr)


if __name__ == "__main__":
    main()
