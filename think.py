#!/usr/bin/env python3
"""
think.py — Vault-Brain "think": automatisierbare Ende-zu-Ende-Antwort.

Entspricht GBrains `gbrain think`: Retrieval -> Notizen lesen -> Prompt bauen
-> claude -p aufrufen -> synthetisierte Antwort ausgeben (optional speichern).

Ablauf:
  1. Retrieval: hybrid.py > sweep.py > retrieve.py (beste verfuegbare Variante)
  2. Top-N Notiz-Volltexte lesen
  3. Prompt assemblieren (GBrain-Antwortformat: Antwort + Quellen + Gaps + Aktualitaet)
  4. claude -p (subprocess, Prompt ueber stdin) aufrufen
  5. Ausgabe (+ optional nach _Brain/ speichern)

CLI:
    python3 think.py 'frage' [--top 6] [--save] [--dry-run] [--vault X]

Flags:
  --top N       Anzahl Retrieval-Treffer (default 6)
  --save        Antwort nach Vault/_Brain/JJJJ-MM-TT-<slug>.md schreiben
  --dry-run     Prompt drucken OHNE claude -p (fuer Tests / Cron-Debugging)
  --vault PATH  Vault-Pfad (default: VAULT_BRAIN_VAULT env oder Vault-Konstante)
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# Pfade + Konstanten
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))
BRAIN_SAVE_DIR = "_Brain"
CLAUDE_CANDIDATES = [
    "~/.local/bin/claude",
    os.path.expanduser("~/.local/bin/claude"),
    "claude",  # falls im PATH
]
STALE_DAYS = 45  # ab hier ⚠️-Warnung


# ---------------------------------------------------------------------------
# Claude-Binary finden
# ---------------------------------------------------------------------------

def find_claude() -> str | None:
    """Gibt den ersten funktionierenden claude-Pfad zurueck, oder None."""
    import shutil
    for candidate in CLAUDE_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("claude")
    return found


# ---------------------------------------------------------------------------
# Retrieval (beste verfuegbare Variante)
# ---------------------------------------------------------------------------

def do_retrieval(vault: str, query: str, top_n: int) -> dict:
    """
    Gibt Retrieval-Ergebnis als dict zurueck.

    Prioritaet: hybrid.py > sweep.py > retrieve.py
    Importiert jeweils als Modul (kein Subprocess).
    """
    vault_abs = os.path.abspath(vault)

    # Versuch 1: hybrid.py (BM25 + Vektor + RRF)
    try:
        from hybrid import hybrid_search  # noqa: E402
        result = hybrid_search(vault_abs, query, top_n=top_n)
        result["retrieval_backend"] = "hybrid"
        return result
    except Exception:
        pass

    # Versuch 2: sweep.py (Multi-Angle BM25 + RRF)
    try:
        from sweep import sweep, format_results  # noqa: E402
        docs, angles, angle_results, rrf_scores, sorted_docs = sweep(
            vault_abs, query, [], top_n
        )
        result = format_results(
            vault_abs, query, [], docs, angles, angle_results, rrf_scores, sorted_docs
        )
        result["retrieval_backend"] = "sweep"
        return result
    except Exception:
        pass

    # Versuch 3: retrieve.py (BM25, plain)
    from retrieve import build_index, bm25_scores, tokenize, read_file, best_snippets  # noqa: E402
    docs = build_index(vault_abs)
    qterms = list(dict.fromkeys(tokenize(query)))
    scores = bm25_scores(docs, qterms)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_n]

    now = time.time()
    results = []
    for rel, score in ranked:
        d = docs[rel]
        mtime = d["mtime"]
        age_days = int((now - mtime) // 86400)
        abspath = os.path.join(vault_abs, rel)
        text = read_file(abspath) or ""
        results.append({
            "relpath": rel,
            "wikilink": os.path.splitext(os.path.basename(rel))[0],
            "title": d["title"],
            "score": round(score, 3),
            "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            "age_days": age_days,
            "stale": age_days > STALE_DAYS,
            "snippets": best_snippets(text, qterms),
        })

    return {
        "query": query,
        "vault": vault_abs,
        "total_docs": len(docs),
        "results": results,
        "retrieval_backend": "retrieve",
    }


# ---------------------------------------------------------------------------
# Notiz-Volltexte lesen
# ---------------------------------------------------------------------------

def read_notes(vault: str, results: list[dict]) -> list[dict]:
    """
    Liest Volltext jeder Treffer-Notiz.
    Gibt Liste von {relpath, wikilink, title, text, age_days, modified, stale} zurueck.
    """
    vault_abs = os.path.abspath(vault)
    # Importiere read_file aus retrieve.py
    try:
        from retrieve import read_file  # noqa: E402
    except ImportError:
        def read_file(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    return f.read()
            except OSError:
                return None

    enriched = []
    for r in results:
        rel = r.get("relpath", "")
        abs_path = os.path.join(vault_abs, rel)
        text = read_file(abs_path) or ""
        wikilink = r.get("wikilink") or os.path.splitext(os.path.basename(rel))[0]
        stale = r.get("stale", False)
        if not stale and r.get("age_days", 0) > STALE_DAYS:
            stale = True
        enriched.append({
            "relpath": rel,
            "wikilink": wikilink,
            "title": r.get("title", wikilink),
            "text": text,
            "age_days": r.get("age_days", -1),
            "modified": r.get("modified", "?"),
            "stale": stale,
        })
    return enriched


# ---------------------------------------------------------------------------
# Prompt-Assemblierung
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
Du bist das persoenliche Vault-Brain des Nutzers. Du beantwortest Fragen \
AUSSCHLIESSLICH basierend auf den bereitgestellten Notizen (kein Allgemeinwissen \
erfinden — Luecken gehoeren in den Gaps-Abschnitt, nicht in die Antwort).

Antworte IMMER in diesem exakten Format:

**Antwort:** 2–6 Saetze Prosa, die die Frage direkt beantwortet. \
Cross-Notiz-Reasoning erlaubt. Konkret, kein Geschwafel. Nur aus Notiz-Inhalt.

**Quellen:** Die tatsaechlich benutzten Notizen als [[Wikilink]] (eine pro Zeile \
mit Mini-Begruendung, warum diese Notiz relevant war).

**Wissenslücken (Gaps):** Liste konkret auf, was der Vault zu dieser Frage NICHT \
abdeckt. Nicht vage "eventuell fehlt was", sondern spezifisch. \
Falls vollstaendig abgedeckt: "Keine offensichtlichen Luecken."

**Aktualitaet:** Nur wenn Notizen stale (>45 Tage alt) ODER Thema zeitkritisch: \
Warne mit Datum, z.B. "Ernaehrungsnotiz zuletzt 2026-03-15 (vor 99 Tagen)". \
Sonst weglassen.

Widersprueche zwischen Notizen aktiv benennen, nicht stillschweigend eine waehlen.\
"""


def build_prompt(question: str, notes: list[dict]) -> str:
    """Assembliert den vollstaendigen Prompt fuer claude -p."""
    notes_block = ""
    for i, n in enumerate(notes, 1):
        stale_note = f"  [STALE: zuletzt {n['modified']}, {n['age_days']} Tage alt]" if n["stale"] else ""
        notes_block += f"""
--- Notiz {i}: [[{n['wikilink']}]]{stale_note} ---
{n['text'].strip()}
"""

    prompt = f"""{SYSTEM_PROMPT}

---

FRAGE: {question}

NOTIZEN AUS DEM VAULT:
{notes_block}

---

Beantworte jetzt die Frage im vorgegebenen Format. Streng basierend auf den \
Notizen oben. Deutsch bevorzugt (ausser die Notizen sind auf Englisch).
"""
    return prompt


# ---------------------------------------------------------------------------
# claude -p aufrufen
# ---------------------------------------------------------------------------

def call_claude(prompt: str, claude_bin: str) -> str:
    """
    Ruft `claude -p` mit dem Prompt ueber stdin auf.
    Gibt die Antwort als String zurueck, oder wirft RuntimeError.
    """
    try:
        result = subprocess.run(
            [claude_bin, "-p", "-"],
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip()
            raise RuntimeError(
                f"claude -p fehlgeschlagen (exit {result.returncode}): {stderr[:500]}"
            )
        return result.stdout.strip()
    except FileNotFoundError:
        raise RuntimeError(
            f"claude nicht gefunden: {claude_bin}\n"
            "Hinweis: claude liegt unter ~/.local/bin/claude\n"
            "Losung: export PATH=$PATH:~/.local/bin"
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("claude -p Timeout nach 120s — Antwort zu lange?")


# ---------------------------------------------------------------------------
# Slug-Erzeugung fuer Dateinamen
# ---------------------------------------------------------------------------

def make_slug(question: str, max_len: int = 40) -> str:
    """Erzeugt einen sicheren Dateiname-Slug aus der Frage."""
    slug = question.lower()
    slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)
    slug = re.sub(r"\s+", "-", slug.strip())
    slug = re.sub(r"-+", "-", slug)
    return slug[:max_len].rstrip("-")


# ---------------------------------------------------------------------------
# Antwort in _Brain/ speichern
# ---------------------------------------------------------------------------

def save_to_brain(
    vault: str,
    question: str,
    answer: str,
    notes: list[dict],
    date_str: str,
) -> str:
    """
    Schreibt die Antwort nach Vault/_Brain/JJJJ-MM-TT-<slug>.md.
    Gibt den gespeicherten Pfad zurueck.
    """
    brain_dir = os.path.join(os.path.abspath(vault), BRAIN_SAVE_DIR)
    os.makedirs(brain_dir, exist_ok=True)

    slug = make_slug(question)
    filename = f"{date_str}-{slug}.md"
    filepath = os.path.join(brain_dir, filename)

    sources_yaml = json.dumps(
        [f"[[{n['wikilink']}]]" for n in notes], ensure_ascii=False
    )

    # Backlinks-Abschnitt
    backlinks_list = "\n".join(f"- [[{n['wikilink']}]]" for n in notes)

    content = f"""---
type: brain-answer
question: "{question}"
created: {date_str}
sources: {sources_yaml}
---

# {question}

{answer}

## Quellen (Backlinks)
{backlinks_list}
"""

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    return filepath


# ---------------------------------------------------------------------------
# Hauptfunktion
# ---------------------------------------------------------------------------

def think(
    question: str,
    vault: str,
    top_n: int = 6,
    dry_run: bool = False,
    save: bool = False,
) -> int:
    """
    Ende-zu-Ende-Denk-Zyklus.
    Gibt Exit-Code zurueck (0 = Erfolg, 1 = Fehler).
    """
    vault_abs = os.path.abspath(vault)
    today = datetime.date.today().isoformat()

    # 0. Vault-Check
    if not os.path.isdir(vault_abs):
        print(f"[ERROR] Vault nicht gefunden: {vault_abs}", file=sys.stderr)
        return 1

    # 1. Retrieval
    print(f"[think] Vault: {vault_abs}", file=sys.stderr)
    print(f"[think] Frage: {question}", file=sys.stderr)
    print(f"[think] Retrieval (top={top_n})...", file=sys.stderr)

    try:
        retrieval = do_retrieval(vault_abs, question, top_n)
    except Exception as e:
        print(f"[ERROR] Retrieval fehlgeschlagen: {e}", file=sys.stderr)
        return 1

    backend = retrieval.get("retrieval_backend", "?")
    results = retrieval.get("results", [])
    total_docs = retrieval.get("total_docs", 0)

    print(
        f"[think] Backend={backend}  Vault={total_docs} Notizen  "
        f"Treffer={len(results)}",
        file=sys.stderr,
    )

    if not results:
        print("[think] Keine Treffer — Frage ist moeglicherweise nicht im Vault abgedeckt.", file=sys.stderr)
        print(
            "\n**Antwort:** Keine relevanten Notizen im Vault gefunden.\n\n"
            "**Wissenslücken (Gaps):** Es gibt keine Notizen zu diesem Thema im Vault."
        )
        return 0

    # 2. Notiz-Volltexte lesen
    print(f"[think] Lese {len(results)} Notizen...", file=sys.stderr)
    notes = read_notes(vault_abs, results)

    for n in notes:
        flag = "  [STALE]" if n["stale"] else ""
        print(f"  - [[{n['wikilink']}]]  ({n['modified']}, {n['age_days']}d){flag}", file=sys.stderr)

    # 3. Prompt assemblieren
    prompt = build_prompt(question, notes)

    if dry_run:
        print("\n" + "=" * 72, file=sys.stderr)
        print("[dry-run] Assemblierter Prompt (wird NICHT an claude gesendet):", file=sys.stderr)
        print("=" * 72, file=sys.stderr)
        print(prompt)
        print("=" * 72, file=sys.stderr)
        print(f"[dry-run] claude-Aufruf waere: claude -p - (stdin)", file=sys.stderr)
        claude_bin = find_claude()
        if claude_bin:
            print(f"[dry-run] claude gefunden: {claude_bin}", file=sys.stderr)
        else:
            print("[dry-run] WARNUNG: claude nicht im PATH. Pfad pruefen: ~/.local/bin/claude", file=sys.stderr)
        return 0

    # 4. claude -p aufrufen
    claude_bin = find_claude()
    if not claude_bin:
        print(
            "[ERROR] claude nicht gefunden.\n"
            "Hinweis: Pfad pruefen — ~/.local/bin/claude\n"
            "Fix: export PATH=$PATH:~/.local/bin",
            file=sys.stderr,
        )
        return 1

    print(f"[think] Rufe claude -p auf ({claude_bin})...", file=sys.stderr)
    try:
        answer = call_claude(prompt, claude_bin)
    except RuntimeError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1

    # 5. Antwort ausgeben
    print()
    print(answer)
    print()

    # 6. Optional speichern
    if save:
        try:
            saved_path = save_to_brain(vault_abs, question, answer, notes, today)
            print(f"[think] Gespeichert: {saved_path}", file=sys.stderr)
        except OSError as e:
            print(f"[WARN] Speichern fehlgeschlagen: {e}", file=sys.stderr)

    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description=(
            "Vault-Brain think — Ende-zu-Ende synthetisierte Antwort aus dem Vault.\n"
            "Retrieval + Notizen lesen + Prompt bauen + claude -p aufrufen.\n\n"
            "Beispiel:\n"
            "  python3 think.py 'wie sieht mein marathonplan aus' --top 6\n"
            "  python3 think.py 'was fehlt bei meiner ernaehrung' --save\n"
            "  python3 think.py 'whoop recovery' --dry-run --vault /tmp/vb_test"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("question", nargs="+", help="Frage an den Vault")
    ap.add_argument(
        "--vault",
        default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT),
        help=f"Pfad zum Vault (default: {VAULT_DEFAULT})",
    )
    ap.add_argument(
        "--top",
        type=int,
        default=6,
        help="Anzahl Retrieval-Treffer die gelesen werden (default 6)",
    )
    ap.add_argument(
        "--save",
        action="store_true",
        help="Antwort nach _Brain/JJJJ-MM-TT-<slug>.md speichern",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Prompt assemblieren + drucken, OHNE claude -p aufzurufen",
    )
    args = ap.parse_args()

    question = " ".join(args.question)

    sys.exit(
        think(
            question=question,
            vault=args.vault,
            top_n=args.top,
            dry_run=args.dry_run,
            save=args.save,
        )
    )


if __name__ == "__main__":
    main()
