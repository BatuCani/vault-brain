#!/usr/bin/env python3
"""
capture.py — Schnell-Erfassung / Inbox-Ingestion für den Vault.

Schreibt einen flüchtigen Gedanken, einen Clip oder einen beliebigen Text
atomar als Markdown-Notiz in _Brain/Inbox/ (oder ein anderes --to-Ziel).

Dateiname:  JJJJ-MM-TT-HHMM-<slug>.md
Frontmatter: type: capture, created, tags (optional), source (optional)

CLI-Verwendung:
    python3 capture.py 'mein gedanke'            # Arg direkt
    echo 'text' | python3 capture.py -           # stdin
    python3 capture.py --tag boxing --tag marathon 'Tempo 4:10 bei km 32 gehalten'
    python3 capture.py --source 'Podcast XY' 'Key-Takeaway hier'
    python3 capture.py --to 'Projekte/Ideen' 'Neue Feature-Idee'
    python3 capture.py --vault /tmp/test-vault 'Synthetik-Test'

Stdlib only. Kein pip nötig.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

# ── Konstanten ────────────────────────────────────────────────────────────────

VAULT_DEFAULT = Path(
    os.environ.get(
        "VAULT_BRAIN_VAULT",
        "~/Obsidian/Vault",
    )
)

# Standard-Inbox innerhalb von _Brain/
INBOX_DEFAULT = "_Brain/Inbox"

# Maximale Wörter für den Slug
SLUG_MAX_WORDS = 6

# Zeichen, die im Slug erlaubt sind (nach Normalisierung)
_SLUG_SAFE = re.compile(r"[^a-z0-9]+")


# ── Slug-Generierung ─────────────────────────────────────────────────────────

def make_slug(text: str, max_words: int = SLUG_MAX_WORDS) -> str:
    """
    Erstellt einen URL-sicheren Slug aus den ersten `max_words` Wörtern.

    Beispiel: 'Tempo 4:10 bei km 32 gehalten!' → 'tempo-4-10-bei-km-32'
    """
    # Kleinbuchstaben, Umlaute normalisieren
    t = text.lower()
    t = (
        t.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    # Nur Wörter (alphanumerisch) extrahieren
    words = re.findall(r"[a-z0-9]+", t)
    chosen = words[:max_words]
    if not chosen:
        return "capture"
    return "-".join(chosen)


# ── Frontmatter-Builder ───────────────────────────────────────────────────────

def build_frontmatter(
    created: str,
    tags: list[str],
    source: Optional[str],
) -> str:
    """
    Erzeugt den YAML-Frontmatter-Block (kein pyyaml nötig).

    Ergebnis-Beispiel:
        ---
        type: capture
        created: 2026-06-22T14:05
        tags:
          - boxing
          - marathon
        source: "Podcast XY"
        ---
    """
    lines = ["---", "type: capture", f"created: {created}"]

    if tags:
        lines.append("tags:")
        for tag in tags:
            # Einfache Zeichen-Sanitierung für Tag-Werte
            safe_tag = tag.strip().replace('"', "").replace("'", "")
            lines.append(f"  - {safe_tag}")

    if source:
        # Anführungszeichen im Source-Wert escapen
        safe_source = source.replace('"', '\\"')
        lines.append(f'source: "{safe_source}"')

    lines.append("---")
    lines.append("")  # Leerzeile nach Frontmatter
    return "\n".join(lines)


# ── Notiz zusammenbauen ──────────────────────────────────────────────────────

def build_note(
    content: str,
    created_dt: datetime,
    tags: list[str],
    source: Optional[str],
) -> tuple[str, str]:
    """
    Baut den vollständigen Notiz-Text und den Dateinamen.

    Rückgabe: (filename, note_text)
    """
    created_iso = created_dt.strftime("%Y-%m-%dT%H:%M")
    date_part = created_dt.strftime("%Y-%m-%d-%H%M")
    slug = make_slug(content.strip())
    filename = f"{date_part}-{slug}.md"

    frontmatter = build_frontmatter(
        created=created_iso,
        tags=tags,
        source=source,
    )

    # Inhalt: Frontmatter + leere Zeile + Content
    note_text = frontmatter + content.strip() + "\n"

    return filename, note_text


# ── Atomar schreiben ─────────────────────────────────────────────────────────

def write_atomic(path: Path, content: str) -> None:
    """
    Schreibt `content` atomar nach `path` via tmp-Datei + os.replace().
    Erstellt das Elternverzeichnis falls nötig.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    # tmp-Datei im selben Verzeichnis (sonst schlägt os.replace über Devices fehl)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, str(path))
    except Exception:
        # Aufräumen falls etwas schief geht
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ── Hauptlogik ────────────────────────────────────────────────────────────────

def capture(
    content: str,
    vault: Path,
    to: str = INBOX_DEFAULT,
    tags: Optional[list[str]] = None,
    source: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Path:
    """
    Erfasst `content` als Notiz im Vault.

    Parameter:
        content  — der zu speichernde Text
        vault    — Wurzelpfad des Vaults
        to       — Unterordner relativ zum Vault (default: _Brain/Inbox)
        tags     — optionale Tags
        source   — optionale Quelle
        now      — datetime für Tests (default: jetzt)

    Rückgabe: absoluter Pfad der erstellten Datei.
    """
    if not content or not content.strip():
        raise ValueError("Inhalt darf nicht leer sein.")

    tags = tags or []
    now = now or datetime.now()

    filename, note_text = build_note(
        content=content,
        created_dt=now,
        tags=tags,
        source=source,
    )

    target_dir = vault / to
    target_path = target_dir / filename

    write_atomic(target_path, note_text)
    return target_path


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Schnell-Erfassung: Schreibt einen Gedanken/Clip atomar in die "
            "Vault-Inbox (_Brain/Inbox/) oder ein anderes Zielverzeichnis."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Beispiele:
  python3 capture.py 'mein gedanke'
  echo 'text' | python3 capture.py -
  python3 capture.py --tag boxing --tag marathon 'Tempo 4:10 gehalten'
  python3 capture.py --source 'Podcast EP42' 'Key-Takeaway'
  python3 capture.py --to 'Projekte/Ideen' 'neue feature idee'
  python3 capture.py --vault /tmp/test-vault 'synthetik test'
        """,
    )

    ap.add_argument(
        "content",
        nargs="?",
        metavar="TEXT",
        help=(
            "Der zu erfassende Text. "
            "Nutze '-' um aus stdin zu lesen."
        ),
    )
    ap.add_argument(
        "--vault",
        type=Path,
        default=VAULT_DEFAULT,
        metavar="PFAD",
        help=f"Vault-Wurzelpfad (default: {VAULT_DEFAULT})",
    )
    ap.add_argument(
        "--to",
        default=INBOX_DEFAULT,
        metavar="ORDNER",
        help=f"Zielordner relativ zum Vault (default: {INBOX_DEFAULT})",
    )
    ap.add_argument(
        "--tag",
        dest="tags",
        action="append",
        default=[],
        metavar="TAG",
        help="Tag hinzufügen (mehrfach nutzbar: --tag a --tag b)",
    )
    ap.add_argument(
        "--source",
        default=None,
        metavar="QUELLE",
        help="Quelle des Inhalts (z. B. 'Podcast EP42', 'Tweet', …)",
    )

    args = ap.parse_args()

    # Inhalt bestimmen: Argument, stdin ('-'), oder Fehler
    if args.content is None or args.content == "-":
        if sys.stdin.isatty() and args.content != "-":
            ap.print_help()
            print(
                "\nFehler: Kein Text angegeben. Nutze einen Argument-Text "
                "oder '-' für stdin.",
                file=sys.stderr,
            )
            sys.exit(1)
        content = sys.stdin.read()
    else:
        content = args.content

    if not content.strip():
        print("Fehler: Leerer Inhalt — nichts zu erfassen.", file=sys.stderr)
        sys.exit(1)

    try:
        created_path = capture(
            content=content,
            vault=args.vault,
            to=args.to,
            tags=args.tags,
            source=args.source,
        )
    except Exception as exc:
        print(f"Fehler beim Schreiben: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Erfasst: {created_path}")


if __name__ == "__main__":
    main()
