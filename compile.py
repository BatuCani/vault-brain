#!/usr/bin/env python3
"""
compile.py — GBrain Compiled-Truth/Timeline Seitenstruktur fuer den Vault.
==============================================================================

Jede Notiz kann einen Sentinel `<!-- timeline -->` haben.
  - OBEN  (vor dem Sentinel): "Compiled Truth" — ueberschreibbar, aktuelle Synthese
  - UNTEN (nach dem Sentinel): append-only datierte Evidenz-Timeline

Loest das "append-log waechst ewig"-Problem aus GBrain.

CLI:
  --init  <datei>             Sentinel + Sektionen einfuegen, falls noch nicht vorhanden
  --append <datei> 'text'     Datierten Eintrag unter dem Sentinel anhaengen
  --truth  <datei> 'text'     Nur die obere Compiled-Truth ersetzen, Timeline unveraendert
  --check  <vault>            Notizen listen, die vom Pattern profitieren wuerden

Aufruf:
    python3 compile.py --init    /tmp/vb_test_compile/MyNote.md
    python3 compile.py --append  /tmp/vb_test_compile/MyNote.md 'Neue Erkenntnis'
    python3 compile.py --truth   /tmp/vb_test_compile/MyNote.md 'Aktualisierte Wahrheit'
    python3 compile.py --check   /tmp/vb_test_compile

Kein pip. Reines Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys
import tempfile
import time

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))

# Erkannte Sentinel-Varianten (GBrain-kompatibel, vgl. UPGRADING_DOWNSTREAM_AGENTS.md)
SENTINEL_PATTERNS = [
    "<!-- timeline -->",   # bevorzugt (serializeMarkdown-Ausgabe)
    "--- timeline ---",    # dekorierter Separator
]
SENTINEL_CANONICAL = "<!-- timeline -->"

# Ordner, die bei --check uebersprungen werden
SKIP_DIRS = {".obsidian", ".trash", ".git", "node_modules", "_Brain", ".smart-env", "_Archive", "_Inactive"}

# Heuristiken fuer --check
# Notizen gelten als "wachsende Append-Logs" wenn:
CHECK_MIN_LINES        = 30   # >= 30 Zeilen
CHECK_MIN_DATED_LINES  = 5    # >= 5 Zeilen, die mit einem Datum beginnen (YYYY-MM-DD)
CHECK_DATED_RATIO      = 0.25 # >= 25% der Zeilen sind datiert
CHECK_MAX_AGE_DAYS     = 90   # Notiz wurde in letzten 90 Tagen bearbeitet

DATE_RE = re.compile(r"^\s*[-*]?\s*\*{0,2}(20\d{2}-\d{2}-\d{2})\*{0,2}")

# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------


def _today_iso() -> str:
    return datetime.date.today().isoformat()


def _read(path: str) -> str:
    """Datei lesen; bei Fehler leere Zeichenkette."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError as exc:
        print(f"[compile] Lesefehler: {exc}", file=sys.stderr)
        return ""


def _write_atomic(path: str, content: str) -> None:
    """Schreibe Inhalt atomar (tmp + os.replace) in Datei."""
    dir_ = os.path.dirname(os.path.abspath(path)) or "."
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=dir_, delete=False, suffix=".tmp", encoding="utf-8"
        ) as fh:
            fh.write(content)
            tmp = fh.name
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[compile] Schreibfehler: {exc}", file=sys.stderr)
        sys.exit(1)


def _find_sentinel(text: str) -> tuple[int, str] | None:
    """
    Gibt (Zeilenindex, erkannter Sentinel-String) zurueck, wenn ein Sentinel gefunden.
    Sucht nach exaktem Match einer Zeile (stripped).
    """
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        stripped = line.strip()
        for pat in SENTINEL_PATTERNS:
            if stripped == pat:
                return i, pat
    return None


def _split(text: str) -> tuple[str, str | None]:
    """
    Teilt text in (truth_part, timeline_part) auf.
    timeline_part = None wenn kein Sentinel gefunden.
    truth_part enthaelt KEINEN Sentinel.
    """
    result = _find_sentinel(text)
    if result is None:
        return text, None
    idx, _pat = result
    lines = text.splitlines(keepends=True)
    truth = "".join(lines[:idx])
    timeline = "".join(lines[idx + 1 :])
    return truth, timeline


def _join(truth: str, timeline: str) -> str:
    """Baut Dateiinhalt aus truth + Sentinel + timeline zusammen."""
    # Sicherstellen, dass truth mit einem Newline endet
    if truth and not truth.endswith("\n"):
        truth += "\n"
    if timeline and not timeline.startswith("\n"):
        timeline = "\n" + timeline
    return truth + SENTINEL_CANONICAL + "\n" + timeline


# ---------------------------------------------------------------------------
# Modus: --init
# ---------------------------------------------------------------------------

TRUTH_TEMPLATE = """\
## Compiled Truth

_Hier steht die aktuelle Synthese. Wird ueberschrieben, wenn sich Evidenz aendert._

"""

TIMELINE_HEADER = """\
## Timeline

"""


def cmd_init(path: str) -> None:
    """Sentinel + Sektionen einfuegen, falls noch nicht vorhanden."""
    if not os.path.isfile(path):
        print(f"[compile] Datei nicht gefunden: {path}", file=sys.stderr)
        sys.exit(1)

    text = _read(path)
    truth, timeline = _split(text)

    if timeline is not None:
        print(f"[compile] --init: Sentinel bereits vorhanden in '{path}' — nichts geaendert.")
        return

    # Compiled-Truth-Bereich: nur anhaengen wenn noch nicht da
    if "## Compiled Truth" not in truth:
        truth = truth.rstrip("\n") + "\n\n" + TRUTH_TEMPLATE

    timeline_section = TIMELINE_HEADER

    new_text = _join(truth, timeline_section)
    _write_atomic(path, new_text)
    print(f"[compile] --init: Sentinel + Sektionen eingefuegt in '{path}'.")


# ---------------------------------------------------------------------------
# Modus: --append
# ---------------------------------------------------------------------------


def cmd_append(path: str, entry_text: str) -> None:
    """Datierten Eintrag unter dem Sentinel anhaengen."""
    if not os.path.isfile(path):
        print(f"[compile] Datei nicht gefunden: {path}", file=sys.stderr)
        sys.exit(1)

    text = _read(path)
    truth, timeline = _split(text)

    if timeline is None:
        # Kein Sentinel — erst initialisieren
        print(
            f"[compile] --append: Kein Sentinel in '{path}' — fuehre implizites --init durch.",
            file=sys.stderr,
        )
        cmd_init(path)
        text = _read(path)
        truth, timeline = _split(text)

    date = _today_iso()
    new_entry = f"- **{date}** — {entry_text.strip()}\n"

    # Eintrag ans Ende der Timeline
    if timeline is None:
        timeline = ""
    timeline_stripped = timeline.rstrip("\n")
    new_timeline = timeline_stripped + "\n" + new_entry

    new_text = _join(truth, new_timeline)
    _write_atomic(path, new_text)
    print(f"[compile] --append: Eintrag '{date}' hinzugefuegt in '{path}'.")


# ---------------------------------------------------------------------------
# Modus: --truth
# ---------------------------------------------------------------------------


def cmd_truth(path: str, new_truth_body: str) -> None:
    """Obere Compiled-Truth ersetzen; Timeline bleibt unveraendert."""
    if not os.path.isfile(path):
        print(f"[compile] Datei nicht gefunden: {path}", file=sys.stderr)
        sys.exit(1)

    text = _read(path)
    truth, timeline = _split(text)

    if timeline is None:
        print(
            f"[compile] --truth: Kein Sentinel in '{path}' — fuehre implizites --init durch.",
            file=sys.stderr,
        )
        cmd_init(path)
        text = _read(path)
        truth, timeline = _split(text)

    # Frontmatter beibehalten (YAML zwischen ---...---)
    frontmatter = ""
    body = truth
    fm_match = re.match(r"^(---\s*\n.*?\n---\s*\n)", truth, re.DOTALL)
    if fm_match:
        frontmatter = fm_match.group(1)
        body = truth[fm_match.end():]

    # Compiled-Truth-Bereich im body ersetzen oder neu anlegen
    if "## Compiled Truth" in body:
        # Alles zwischen "## Compiled Truth\n" und naechster "##"-Ueberschrift ersetzen
        body = re.sub(
            r"## Compiled Truth\n.*?(?=\n##|\Z)",
            "## Compiled Truth\n\n" + new_truth_body.strip() + "\n\n",
            body,
            count=1,
            flags=re.DOTALL,
        )
    else:
        # Einfach vorne ranheften
        body = "## Compiled Truth\n\n" + new_truth_body.strip() + "\n\n" + body

    new_truth = frontmatter + body
    new_text = _join(new_truth, timeline if timeline is not None else "")
    _write_atomic(path, new_text)
    print(f"[compile] --truth: Compiled Truth aktualisiert in '{path}'.")


# ---------------------------------------------------------------------------
# Modus: --check
# ---------------------------------------------------------------------------


def _walk_notes(vault: str):
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if fn.endswith(".md"):
                yield os.path.join(root, fn)


def cmd_check(vault: str) -> None:
    """Notizen listen, die vom Compiled-Truth/Timeline-Pattern profitieren wuerden."""
    if not os.path.isdir(vault):
        print(f"[compile] Vault nicht gefunden: {vault}", file=sys.stderr)
        sys.exit(1)

    now = time.time()
    candidates: list[dict] = []

    for path in _walk_notes(vault):
        text = _read(path)
        if not text:
            continue

        # Schon sentinel? -> ueberspringen
        if _find_sentinel(text) is not None:
            continue

        lines = text.splitlines()
        total = len(lines)
        if total < CHECK_MIN_LINES:
            continue

        dated = [l for l in lines if DATE_RE.match(l)]
        n_dated = len(dated)
        if n_dated < CHECK_MIN_DATED_LINES:
            continue
        ratio = n_dated / max(total, 1)
        if ratio < CHECK_DATED_RATIO:
            continue

        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        age_days = int((now - mtime) // 86400)
        if age_days > CHECK_MAX_AGE_DAYS:
            continue

        rel = os.path.relpath(path, vault)
        candidates.append({
            "relpath": rel,
            "lines": total,
            "dated_lines": n_dated,
            "dated_ratio": round(ratio, 2),
            "age_days": age_days,
        })

    if not candidates:
        print("[compile] --check: Keine Kandidaten gefunden.")
        return

    candidates.sort(key=lambda c: c["dated_lines"], reverse=True)
    print(f"[compile] --check: {len(candidates)} Kandidat(en) fuer Compiled-Truth/Timeline:\n")
    for c in candidates:
        print(
            f"  {c['relpath']}"
            f"  ({c['lines']} Zeilen, {c['dated_lines']} datiert"
            f" [{int(c['dated_ratio']*100)}%], {c['age_days']}d alt)"
        )
    print()
    print("Tipp: python3 compile.py --init <datei>  um das Pattern einzufuegen.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "compile.py — GBrain Compiled-Truth/Timeline-Pattern fuer Obsidian-Notizen.\n"
            "\n"
            "Sentinel: <!-- timeline -->\n"
            "  OBEN  = Compiled Truth (ueberschreibbar)\n"
            "  UNTEN = Timeline (append-only)\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--vault", default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT),
                    help="Pfad zum Vault (Default: Vault in iCloud)")

    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--init",   metavar="DATEI",
                     help="Sentinel + Sektionen einfuegen (idempotent)")
    grp.add_argument("--append", metavar="DATEI",
                     help="Datierten Eintrag anhaengen")
    grp.add_argument("--truth",  metavar="DATEI",
                     help="Compiled Truth ersetzen, Timeline unveraendert")
    grp.add_argument("--check",  metavar="VAULT",
                     help="Kandidaten-Notizen listen (ueberschreibt --vault)")

    ap.add_argument("text", nargs="?", default=None,
                    help="Eintrag-Text fuer --append und --truth")

    args = ap.parse_args()

    if args.init:
        cmd_init(args.init)
    elif args.append:
        if not args.text:
            ap.error("--append benoetigt einen Text-Parameter.")
        cmd_append(args.append, args.text)
    elif args.truth:
        if not args.text:
            ap.error("--truth benoetigt einen Text-Parameter.")
        cmd_truth(args.truth, args.text)
    elif args.check:
        cmd_check(args.check)


if __name__ == "__main__":
    main()
