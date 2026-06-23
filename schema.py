#!/usr/bin/env python3
"""
schema.py — Vault Page-Type Taxonomy + Validator.

Liest schema.json (stdlib JSON, kein pip nötig).
Falls pyyaml installiert ist, kann auch schema.yaml gelesen werden —
aber schema.json ist der primäre, stdlib-kompatible Pfad.

CLI:
    python3 schema.py --validate /tmp/vb_test_doctor
    python3 schema.py --validate /tmp/vb_test_doctor --verbose
    python3 schema.py --show-types

Als Modul:
    from schema import load_schema, classify_note, validate_note, ValidationResult
"""

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ── Pfade ────────────────────────────────────────────────────────────────────

_HERE = Path(__file__).parent.resolve()
SCHEMA_JSON = _HERE / "schema.json"
SCHEMA_YAML = _HERE / "schema.yaml"

VAULT_DEFAULT = Path(
    os.environ.get(
        "VAULT_BRAIN_VAULT",
        "~/Obsidian/Vault",
    )
)

SKIP_DIRS = {".obsidian", ".trash", "_Brain", ".git", "node_modules", ".smart-env", "_Archive", "_Inactive"}


# ── Schema laden ──────────────────────────────────────────────────────────────

def load_schema() -> dict:
    """
    Lädt das Schema. Bevorzugt schema.json (stdlib).
    Versucht pyyaml für schema.yaml nur als Bonus — kein pip-Install.
    """
    # Primär: JSON (stdlib, immer verfügbar)
    if SCHEMA_JSON.exists():
        with SCHEMA_JSON.open(encoding="utf-8") as f:
            return json.load(f)

    # Fallback: YAML wenn pyyaml da ist
    if SCHEMA_YAML.exists():
        try:
            import yaml  # noqa: PLC0415
            with SCHEMA_YAML.open(encoding="utf-8") as f:
                return yaml.safe_load(f)
        except ImportError:
            print(
                "[schema.py] WARNUNG: schema.yaml gefunden, aber pyyaml nicht "
                "installiert. Bitte pip install pyyaml oder schema.json erstellen.",
                file=sys.stderr,
            )

    raise FileNotFoundError(
        f"Kein Schema gefunden. Erwartet: {SCHEMA_JSON} oder {SCHEMA_YAML}"
    )


# ── Frontmatter parsen ───────────────────────────────────────────────────────

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$")


def parse_frontmatter(text: str) -> dict:
    """
    Minimaler YAML-Frontmatter-Parser (stdlib).
    Unterstützt: einfache key: value Zeilen + Listen (- item).
    Kein pyyaml nötig.
    """
    m = _FM_RE.match(text)
    if not m:
        return {}
    raw = m.group(1)
    result: dict = {}
    current_key: Optional[str] = None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Listenelement unter aktuellem Key?
        if stripped.startswith("- ") and current_key:
            val = stripped[2:].strip().strip('"').strip("'")
            if isinstance(result.get(current_key), list):
                result[current_key].append(val)
            continue
        kv = _KV_RE.match(stripped)
        if kv:
            key, val = kv.group(1), kv.group(2).strip()
            # Inline-Liste: [a, b, c]
            if val.startswith("[") and val.endswith("]"):
                items = [
                    i.strip().strip('"').strip("'")
                    for i in val[1:-1].split(",")
                    if i.strip()
                ]
                result[key] = items
                current_key = key
            elif val == "" or val == "|" or val == ">":
                result[key] = []
                current_key = key
            else:
                result[key] = val.strip('"').strip("'")
                current_key = key
    return result


# ── Typ-Klassifizierung ──────────────────────────────────────────────────────

def classify_note(relpath: str, frontmatter: dict, schema: dict) -> Optional[str]:
    """
    Bestimmt den Page-Type einer Notiz.

    Priorität:
      1. Explizites 'type:' im Frontmatter
      2. Pfad-Heuristik aus schema['path_type_map']
      3. Filename-Pattern-Matching
      4. None → unklarer Typ
    """
    # 1. Explizites Frontmatter-Feld
    fm_type = frontmatter.get("type", "").strip().lower()
    if fm_type and fm_type in schema.get("types", {}):
        return fm_type

    path_map = schema.get("path_type_map", {})
    types = schema.get("types", {})

    # Normalisiere relpath auf forward-slashes
    rel_fwd = relpath.replace(os.sep, "/")

    # 2. Pfad-Präfix-Heuristik
    for prefix, candidates in path_map.items():
        if rel_fwd.startswith(prefix) or f"/{prefix}" in rel_fwd:
            # Wenn es nur einen Kandidaten gibt → eindeutig
            if len(candidates) == 1:
                return candidates[0]
            # Mehrere Kandidaten → Filename-Patterns tiebreaker
            stem = Path(relpath).stem
            for tname in candidates:
                tdef = types.get(tname, {})
                for pat in tdef.get("filename_patterns", []):
                    if re.search(pat, stem):
                        return tname
            # Noch kein Treffer → ersten nehmen (wahrscheinlichster)
            return candidates[0]

    # 3. Globales Filename-Pattern
    stem = Path(relpath).stem
    for tname, tdef in types.items():
        for pat in tdef.get("filename_patterns", []):
            if re.search(pat, stem):
                return tname

    return None  # unklarer Typ


# ── Validierungsergebnis ─────────────────────────────────────────────────────

@dataclass
class ValidationResult:
    relpath: str
    detected_type: Optional[str]
    explicit_type: Optional[str]
    missing_required: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            self.detected_type is not None
            and not self.missing_required
        )

    @property
    def severity(self) -> str:
        if self.missing_required:
            return "ERROR"
        if self.detected_type is None:
            return "WARN"
        if self.warnings:
            return "WARN"
        return "OK"


# ── Notiz validieren ─────────────────────────────────────────────────────────

def validate_note(relpath: str, text: str, schema: dict) -> ValidationResult:
    """Validiert eine einzelne Notiz gegen das Schema."""
    fm = parse_frontmatter(text)
    explicit_type = fm.get("type", "").strip().lower() or None
    detected = classify_note(relpath, fm, schema)

    missing: list = []
    warnings: list = []

    if detected is None:
        warnings.append("Kein erkennbarer Page-Type (kein 'type:' Frontmatter und kein Pfad-Match)")
    else:
        tdef = schema.get("types", {}).get(detected, {})
        required = tdef.get("required_fields", [])
        for req in required:
            if req not in fm:
                missing.append(req)

        # Warnung wenn type im Frontmatter, aber nicht im Schema
        if explicit_type and explicit_type not in schema.get("types", {}):
            warnings.append(f"Unbekannter type='{explicit_type}' (nicht im Schema)")

    return ValidationResult(
        relpath=relpath,
        detected_type=detected,
        explicit_type=explicit_type,
        missing_required=missing,
        warnings=warnings,
    )


# ── Vault iterieren ───────────────────────────────────────────────────────────

def walk_vault(vault: Path):
    """Yield (relpath, abspath) für alle .md-Dateien im Vault."""
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if fn.endswith(".md"):
                abspath = Path(root) / fn
                relpath = str(abspath.relative_to(vault))
                yield relpath, abspath


def validate_vault(vault: Path, schema: dict) -> list[ValidationResult]:
    """Validiert alle Notizen im Vault."""
    results = []
    for relpath, abspath in walk_vault(vault):
        try:
            text = abspath.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            results.append(ValidationResult(
                relpath=relpath,
                detected_type=None,
                explicit_type=None,
                warnings=[f"Datei nicht lesbar: {e}"],
            ))
            continue
        results.append(validate_note(relpath, text, schema))
    return results


# ── CLI ───────────────────────────────────────────────────────────────────────

def cmd_validate(vault: Path, verbose: bool, schema: dict) -> None:
    if not vault.exists():
        print(f"[schema.py] Vault nicht gefunden: {vault}", file=sys.stderr)
        sys.exit(1)

    results = validate_vault(vault, schema)
    total = len(results)
    issues = [r for r in results if not r.ok]
    ok_count = total - len(issues)

    print(f"\nSchema-Validierung: {vault}")
    print(f"  {total} Notizen geprueft | {ok_count} OK | {len(issues)} mit Problemen\n")

    if not issues:
        print("  Alle Notizen sind valide.")
        return

    # Nach Severity sortieren: ERRORs zuerst
    issues.sort(key=lambda r: (0 if r.severity == "ERROR" else 1, r.relpath))

    for r in issues:
        tag = f"[{r.severity}]"
        print(f"  {tag} {r.relpath}")
        if r.detected_type:
            print(f"         Typ: {r.detected_type}")
        else:
            print("         Typ: UNBEKANNT")
        if r.missing_required:
            print(f"         Fehlende Pflichtfelder: {', '.join(r.missing_required)}")
        for w in r.warnings:
            print(f"         Warnung: {w}")
        if verbose:
            print(f"         Expliziter type= : {r.explicit_type or '(keiner)'}")
        print()


def cmd_show_types(schema: dict) -> None:
    print("\nVault Page-Types:\n")
    for tname, tdef in schema.get("types", {}).items():
        print(f"  {tname}")
        print(f"    Beschreibung : {tdef.get('description', '-')}")
        req = tdef.get("required_fields", [])
        opt = tdef.get("optional_fields", [])
        print(f"    Pflichtfelder: {', '.join(req) if req else '(keine)'}")
        print(f"    Optionale    : {', '.join(opt) if opt else '(keine)'}")
        hints = tdef.get("path_hints", [])
        if hints:
            print(f"    Pfad-Hints   : {', '.join(hints)}")
        print()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Vault Schema-Validator. Listet Notizen mit unklarem Typ oder fehlenden Pflichtfeldern."
    )
    ap.add_argument(
        "--vault",
        type=Path,
        default=VAULT_DEFAULT,
        help="Pfad zum Vault (default: Vault)",
    )
    ap.add_argument(
        "--validate",
        metavar="VAULT",
        type=Path,
        default=None,
        help="Vault validieren (überschreibt --vault)",
    )
    ap.add_argument(
        "--show-types",
        action="store_true",
        help="Alle Schema-Typen anzeigen",
    )
    ap.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Mehr Details",
    )
    args = ap.parse_args()

    schema = load_schema()

    if args.show_types:
        cmd_show_types(schema)
        return

    vault = args.validate if args.validate else args.vault
    cmd_validate(vault, args.verbose, schema)


if __name__ == "__main__":
    main()
