#!/usr/bin/env python3
"""
doctor.py — GBrain Self-Audit für den Vault.

Gibt einen Gesundheitsreport aus: Orphans, Stale-but-linked, kaputte [[Links]],
fehlende Embeddings (falls Embed-Cache vorhanden) und Schema-Verstöße.
Cause-ranked, lesbar.

Importiert aus retrieve.py (build_index, tokenize, read_file, walk_notes)
und schema.py (load_schema, validate_vault, ValidationResult).
Kein pip nötig — reines Python stdlib.

CLI:
    python3 doctor.py
    python3 doctor.py --vault /tmp/vb_test_doctor
    python3 doctor.py --vault /tmp/vb_test_doctor --json
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

# ── Eigene Module importieren ────────────────────────────────────────────────

_HERE = Path(__file__).parent.resolve()
sys.path.insert(0, str(_HERE))

from retrieve import build_index, read_file  # noqa: E402
from schema import load_schema, validate_vault, walk_vault  # noqa: E402

# ── Konstanten ────────────────────────────────────────────────────────────────

VAULT_DEFAULT = Path(
    os.environ.get(
        "VAULT_BRAIN_VAULT",
        "~/Obsidian/Vault",
    )
)

SKIP_DIRS = {".obsidian", ".trash", "_Brain", ".git", "node_modules", ".smart-env", "_Archive", "_Inactive"}

# Wikilink-Regex: [[Target]] oder [[Target|Alias]] oder [[Target#Heading]]
RE_WIKILINK = re.compile(r"\[\[([^\]|#]+?)(?:[|#][^\]]*)?\]\]")

# Alter in Tagen, ab dem eine Notiz als "stale" gilt
STALE_DAYS = 90

# Embed-Cache-Datei (erzeugt von einem zukünftigen embed.py)
EMBED_CACHE = _HERE / ".embed_cache.json"


# ── Hilfsfunktionen ───────────────────────────────────────────────────────────

def extract_wikilinks(text: str) -> list[str]:
    """Alle [[Wikilinks]] aus Text extrahieren (normalisiert, ohne Alias/Heading)."""
    return [m.group(1).strip() for m in RE_WIKILINK.finditer(text)]


def note_stem(relpath: str) -> str:
    """Dateiname ohne .md-Endung."""
    return Path(relpath).stem


def all_stems(vault_relpaths: list[str]) -> set[str]:
    """Set aller Note-Stems im Vault (case-insensitiv vergleichbar)."""
    return {note_stem(r) for r in vault_relpaths}


# ── Vault einlesen ────────────────────────────────────────────────────────────

def read_vault(vault: Path) -> dict[str, str]:
    """
    Gibt dict {relpath: text} für alle .md-Dateien zurück.
    """
    notes = {}
    for relpath, abspath in walk_vault(vault):
        text = read_file(str(abspath))
        if text is not None:
            notes[relpath] = text
    return notes


# ── Audit-Checks ─────────────────────────────────────────────────────────────

def check_broken_links(
    notes: dict[str, str],
    stems: set[str],
) -> list[dict]:
    """
    Findet [[Links]], deren Ziel-Notiz nicht im Vault existiert.
    """
    issues = []
    for relpath, text in notes.items():
        links = extract_wikilinks(text)
        for link in links:
            # Obsidian-Suche ist case-insensitiv und ignoriert Pfad
            link_stem = Path(link).stem  # Falls "Folder/Note" -> "Note"
            # Prüfe ob Stem im Vault existiert (case-insensitiv)
            if link_stem.lower() not in {s.lower() for s in stems}:
                issues.append({
                    "type": "broken_link",
                    "source": relpath,
                    "target": link,
                    "severity": "ERROR",
                    "msg": f"Kaputte Verlinkung: [[{link}]] → Ziel-Notiz nicht gefunden",
                })
    return issues


def check_orphans(
    notes: dict[str, str],
    stems: set[str],
) -> list[dict]:
    """
    Findet Notizen, die weder eingehende noch ausgehende Links haben.
    (Echte Waisen = komplett isoliert)
    """
    # Welche Notizen haben ausgehende Links?
    has_outgoing: set[str] = set()
    # Welche Note-Stems werden von anderen verlinkt?
    linked_targets: set[str] = set()

    for relpath, text in notes.items():
        links = extract_wikilinks(text)
        if links:
            has_outgoing.add(relpath)
            for link in links:
                linked_targets.add(Path(link).stem.lower())

    issues = []
    for relpath in notes:
        stem = note_stem(relpath)
        is_linked_to = stem.lower() in linked_targets
        has_out = relpath in has_outgoing
        if not is_linked_to and not has_out:
            issues.append({
                "type": "orphan",
                "source": relpath,
                "severity": "WARN",
                "msg": "Waisen-Notiz: Keine ein- oder ausgehenden Links",
            })
    return issues


def check_stale_linked(
    notes: dict[str, str],
    vault: Path,
) -> list[dict]:
    """
    Findet Notizen, die noch verlinkt werden (also relevant sind),
    aber seit >STALE_DAYS Tagen nicht mehr bearbeitet wurden.
    """
    # Welche Stems werden verlinkt?
    linked_targets: set[str] = set()
    for text in notes.values():
        for link in extract_wikilinks(text):
            linked_targets.add(Path(link).stem.lower())

    now = time.time()
    issues = []
    for relpath in notes:
        stem = note_stem(relpath)
        if stem.lower() not in linked_targets:
            continue
        abspath = vault / relpath
        try:
            mtime = abspath.stat().st_mtime
        except OSError:
            continue
        age_days = int((now - mtime) // 86400)
        if age_days > STALE_DAYS:
            issues.append({
                "type": "stale_linked",
                "source": relpath,
                "age_days": age_days,
                "severity": "WARN",
                "msg": f"Verlinkt aber veraltet: {age_days} Tage nicht bearbeitet (Grenze: {STALE_DAYS}d)",
            })
    return issues


def check_missing_embeddings(
    notes: dict[str, str],
) -> list[dict]:
    """
    Falls ein Embed-Cache existiert, prüfe welche Notizen darin fehlen.
    Wenn kein Cache → kein Check (stiller Skip).
    """
    if not EMBED_CACHE.exists():
        return []

    try:
        with EMBED_CACHE.open(encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    cached_paths: set[str] = set(cache.keys())
    issues = []
    for relpath in notes:
        if relpath not in cached_paths:
            issues.append({
                "type": "missing_embedding",
                "source": relpath,
                "severity": "INFO",
                "msg": "Kein Embedding im Cache (embed.py noch nicht gelaufen?)",
            })
    return issues


def check_schema_violations(
    vault: Path,
    schema: dict,
) -> list[dict]:
    """
    Delegiert Schema-Validierung an schema.py und wandelt die Ergebnisse um.
    """
    results = validate_vault(vault, schema)
    issues = []
    for r in results:
        if r.ok:
            continue
        if r.missing_required:
            issues.append({
                "type": "schema_violation",
                "source": r.relpath,
                "severity": "ERROR",
                "detected_type": r.detected_type,
                "missing_fields": r.missing_required,
                "msg": f"Schema-Verstoß ({r.detected_type or 'UNBEKANNT'}): fehlende Felder: {', '.join(r.missing_required)}",
            })
        elif r.detected_type is None:
            issues.append({
                "type": "unknown_type",
                "source": r.relpath,
                "severity": "WARN",
                "msg": "Unklarer Typ: kein 'type:' Frontmatter und kein Pfad-Match",
            })
        for w in r.warnings:
            issues.append({
                "type": "schema_warning",
                "source": r.relpath,
                "severity": "WARN",
                "msg": f"Schema-Warnung: {w}",
            })
    return issues


# ── Report zusammenbauen ──────────────────────────────────────────────────────

SEVERITY_RANK = {"ERROR": 0, "WARN": 1, "INFO": 2}


def run_audit(vault: Path) -> dict:
    """Vollständiger Audit. Gibt strukturierten Report zurück."""
    if not vault.exists():
        return {"error": f"Vault nicht gefunden: {vault}"}

    schema = load_schema()
    notes = read_vault(vault)
    stems = all_stems(list(notes.keys()))

    issues: list[dict] = []
    issues += check_broken_links(notes, stems)
    issues += check_schema_violations(vault, schema)
    issues += check_orphans(notes, stems)
    issues += check_stale_linked(notes, vault)
    issues += check_missing_embeddings(notes)

    # Sortierung: Severity (ERROR > WARN > INFO), dann Typ, dann Pfad
    issues.sort(key=lambda i: (
        SEVERITY_RANK.get(i["severity"], 99),
        i["type"],
        i["source"],
    ))

    # Statistiken
    counts = {"ERROR": 0, "WARN": 0, "INFO": 0}
    type_counts: dict[str, int] = {}
    for issue in issues:
        sev = issue["severity"]
        counts[sev] = counts.get(sev, 0) + 1
        t = issue["type"]
        type_counts[t] = type_counts.get(t, 0) + 1

    return {
        "vault": str(vault),
        "total_notes": len(notes),
        "total_issues": len(issues),
        "severity_counts": counts,
        "type_counts": type_counts,
        "issues": issues,
    }


# ── Ausgabe ───────────────────────────────────────────────────────────────────

SEVERITY_ICONS = {
    "ERROR": "[ERROR]",
    "WARN":  "[ WARN]",
    "INFO":  "[ INFO]",
}


def print_report(report: dict, json_output: bool = False) -> None:
    if "error" in report:
        print(f"[doctor.py] {report['error']}", file=sys.stderr)
        sys.exit(1)

    if json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    print()
    print("=" * 60)
    print("  Vault Doctor — Gesundheitsreport")
    print("=" * 60)
    print(f"  Vault : {report['vault']}")
    print(f"  Notizen: {report['total_notes']}")
    print()

    counts = report["severity_counts"]
    tc = report["type_counts"]
    errors = counts.get("ERROR", 0)
    warns  = counts.get("WARN", 0)
    infos  = counts.get("INFO", 0)

    # Zusammenfassung
    status = "OK" if errors == 0 and warns == 0 else ("KRITISCH" if errors > 0 else "WARNUNG")
    print(f"  Status : {status}")
    print(f"  Probleme: {errors} ERROR | {warns} WARN | {infos} INFO")
    print()

    if not report["issues"]:
        print("  Keine Probleme gefunden. Vault ist gesund.")
        print()
        return

    # Aufschlüsselung nach Typ
    if tc:
        print("  Aufschluesselung:")
        type_labels = {
            "broken_link":       "Kaputte Links",
            "schema_violation":  "Schema-Verstoesse",
            "unknown_type":      "Unbekannte Typen",
            "schema_warning":    "Schema-Warnungen",
            "orphan":            "Waisen-Notizen",
            "stale_linked":      "Veraltet-aber-verlinkt",
            "missing_embedding": "Fehlende Embeddings",
        }
        for ttype, count in sorted(tc.items(), key=lambda x: x[1], reverse=True):
            label = type_labels.get(ttype, ttype)
            print(f"    {label:30s}: {count}")
    print()

    # Detailausgabe
    print("-" * 60)
    last_type = None
    for issue in report["issues"]:
        itype = issue["type"]
        if itype != last_type:
            section_label = type_labels.get(itype, itype.upper()) if tc else itype
            print(f"\n  ── {section_label} ──")
            last_type = itype

        icon = SEVERITY_ICONS.get(issue["severity"], "[    ]")
        print(f"  {icon} {issue['source']}")
        print(f"           {issue['msg']}")
        if "missing_fields" in issue:
            print(f"           Fehlend: {', '.join(issue['missing_fields'])}")
        if "age_days" in issue:
            print(f"           Alter  : {issue['age_days']} Tage")

    print()
    print("-" * 60)
    print(f"  {report['total_issues']} Problem(e) gefunden.")
    print()


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "GBrain Self-Audit: Orphans, kaputte Links, Schema-Verstöße, "
            "fehlende Embeddings. Cause-ranked."
        )
    )
    ap.add_argument(
        "--vault",
        type=Path,
        default=VAULT_DEFAULT,
        help="Pfad zum Obsidian-Vault (default: Vault)",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Ausgabe als JSON (für Weiterverarbeitung)",
    )
    args = ap.parse_args()

    report = run_audit(args.vault)
    print_report(report, json_output=args.json_output)

    # Exit-Code: 1 wenn ERRORs vorhanden
    if report.get("severity_counts", {}).get("ERROR", 0) > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
