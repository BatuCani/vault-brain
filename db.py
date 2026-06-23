#!/usr/bin/env python3
"""
db.py — SQLite-Backing-Store fuer den Vault.

Prinzip: Markdown = Source of Truth. Die DB ist ein jederzeit rebuildbarer
Spiegel. FTS5-Volltext-Suche, Links-Graph, inkrementelle mtime-Updates.

Tabellen:
  notes(relpath TEXT PK, title TEXT, mtime REAL, content TEXT)
  notes_fts  — FTS5 virtual table (content=notes, tokenize=unicode61)
  links(src TEXT, dst TEXT, type TEXT)

CLI:
  db.py --rebuild [--vault X]          # Self-Healing-Neuaufbau (inkrementell)
  db.py --search 'Begriff' [--top N]   # FTS5-Suche
  db.py --stats                        # Zusammenfassung

Stdlib only: sqlite3, re, os, argparse, json, time, pathlib
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

# ── Konstanten ──────────────────────────────────────────────────────────────
VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))
SKIP_DIRS = {".obsidian", ".trash", ".git", "node_modules", "_Brain", ".smart-env", "_Archive", "_Inactive"}
MAX_FILE_BYTES = 1_000_000

# DB liegt neben diesem Skript, Name beinhaltet vault-Schluessel
_HERE = Path(__file__).parent

# Link-Pattern
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:\|[^\]]*)?\]\]")
DATAVIEW_RE = re.compile(r"^(?:related|links|up|down|parent|child)::\s*(.+)", re.MULTILINE)

# ── Hilfsfunktionen ──────────────────────────────────────────────────────────

def _db_path(vault: str) -> Path:
    """DB-Pfad: neben db.py, Name = vault-slug."""
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", os.path.basename(vault.rstrip("/\\")) or "vault")
    return _HERE / f"vault_{slug}.db"


def _extract_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            t = s.lstrip("#").strip()
            if t:
                return t
    return fallback


def _extract_links(text: str, relpath: str) -> list[tuple[str, str, str]]:
    """Gibt Liste von (src_relpath, dst_stem, type) zurueck."""
    src = relpath
    results = []

    # [[WikiLinks]] direkt im Text
    for m in WIKILINK_RE.finditer(text):
        dst = m.group(1).strip()
        results.append((src, dst, "wikilink"))

    # Dataview-Felder: related:: [[A]], [[B]] oder related:: A, B
    for m in DATAVIEW_RE.finditer(text):
        field_val = m.group(1)
        for link_m in WIKILINK_RE.finditer(field_val):
            dst = link_m.group(1).strip()
            results.append((src, dst, "dataview"))
        # auch einfache Komma-Listen ohne [[]]
        if "[[" not in field_val:
            for part in field_val.split(","):
                dst = part.strip()
                if dst:
                    results.append((src, dst, "dataview"))

    # Deduplizieren (selbe src+dst+type)
    seen: set[tuple] = set()
    deduped = []
    for row in results:
        if row not in seen:
            seen.add(row)
            deduped.append(row)
    return deduped


def _walk_notes(vault: str):
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if fn.endswith(".md"):
                yield os.path.join(root, fn)


def _read_file(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# ── DB-Setup ─────────────────────────────────────────────────────────────────

def _connect(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript("""
        CREATE TABLE IF NOT EXISTS notes (
            relpath TEXT PRIMARY KEY,
            title   TEXT NOT NULL DEFAULT '',
            mtime   REAL NOT NULL DEFAULT 0,
            content TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts
        USING fts5(
            relpath UNINDEXED,
            title,
            content,
            content='notes',
            content_rowid='rowid',
            tokenize='unicode61'
        );

        CREATE TABLE IF NOT EXISTS links (
            src  TEXT NOT NULL,
            dst  TEXT NOT NULL,
            type TEXT NOT NULL DEFAULT 'wikilink',
            UNIQUE(src, dst, type)
        );

        -- Trigger: FTS sync bei INSERT/UPDATE/DELETE auf notes
        CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
            INSERT INTO notes_fts(rowid, relpath, title, content)
            VALUES (new.rowid, new.relpath, new.title, new.content);
        END;

        CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
            INSERT INTO notes_fts(notes_fts, rowid, relpath, title, content)
            VALUES ('delete', old.rowid, old.relpath, old.title, old.content);
        END;

        CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
            INSERT INTO notes_fts(notes_fts, rowid, relpath, title, content)
            VALUES ('delete', old.rowid, old.relpath, old.title, old.content);
            INSERT INTO notes_fts(rowid, relpath, title, content)
            VALUES (new.rowid, new.relpath, new.title, new.content);
        END;
    """)
    con.commit()


# ── Rebuild (inkrementell per mtime) ────────────────────────────────────────

def rebuild(vault: str, verbose: bool = True) -> dict:
    vault_abs = os.path.abspath(vault)
    if not os.path.isdir(vault_abs):
        raise FileNotFoundError(f"Vault nicht gefunden: {vault_abs}")

    db_path = _db_path(vault_abs)
    con = _connect(db_path)
    _ensure_schema(con)

    t0 = time.time()
    stats = {"added": 0, "updated": 0, "skipped": 0, "deleted": 0, "errors": 0}

    # Bekannte relpaths aus DB laden (fuer Loeschen von geloeschten Dateien)
    existing_relpaths: dict[str, float] = {
        row[0]: row[1]
        for row in con.execute("SELECT relpath, mtime FROM notes").fetchall()
    }
    seen_relpaths: set[str] = set()

    for path in _walk_notes(vault_abs):
        try:
            st = os.stat(path)
        except OSError:
            stats["errors"] += 1
            continue

        if st.st_size > MAX_FILE_BYTES:
            stats["skipped"] += 1
            continue

        rel = os.path.relpath(path, vault_abs)
        seen_relpaths.add(rel)

        # Inkrementell: mtime unveraendert -> ueberspringen
        existing_mtime = existing_relpaths.get(rel)
        if existing_mtime is not None and abs(existing_mtime - st.st_mtime) < 1e-6:
            stats["skipped"] += 1
            continue

        text = _read_file(path)
        if text is None:
            stats["errors"] += 1
            continue

        title = _extract_title(text, os.path.splitext(os.path.basename(path))[0])
        links = _extract_links(text, rel)

        if existing_mtime is None:
            # Neu
            con.execute(
                "INSERT INTO notes(relpath, title, mtime, content) VALUES (?,?,?,?)",
                (rel, title, st.st_mtime, text),
            )
            stats["added"] += 1
        else:
            # Aktualisiert
            con.execute(
                "UPDATE notes SET title=?, mtime=?, content=? WHERE relpath=?",
                (title, st.st_mtime, text, rel),
            )
            stats["updated"] += 1

        # Links fuer diese Notiz neu schreiben
        con.execute("DELETE FROM links WHERE src=?", (rel,))
        if links:
            con.executemany(
                "INSERT OR IGNORE INTO links(src, dst, type) VALUES (?,?,?)", links
            )

    # Geloeschte Notizen entfernen
    deleted_relpaths = set(existing_relpaths.keys()) - seen_relpaths
    for rel in deleted_relpaths:
        con.execute("DELETE FROM notes WHERE relpath=?", (rel,))
        con.execute("DELETE FROM links WHERE src=?", (rel,))
        stats["deleted"] += 1

    con.commit()

    # FTS Integrity-Check (self-healing)
    try:
        con.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')")
    except sqlite3.OperationalError:
        # FTS-Index kaputt -> neu aufbauen
        if verbose:
            print("[db] FTS-Index inkonsistent, rebuilde...", file=sys.stderr)
        con.execute("INSERT INTO notes_fts(notes_fts) VALUES('rebuild')")

    con.commit()
    con.close()

    elapsed = time.time() - t0
    total = con_count(db_path)

    result = {
        "db": str(db_path),
        "vault": vault_abs,
        "total_notes": total,
        "elapsed_s": round(elapsed, 3),
        **stats,
    }
    if verbose:
        print(
            f"[db] rebuild fertig in {elapsed:.2f}s — "
            f"+{stats['added']} neu, ~{stats['updated']} upd, "
            f"-{stats['deleted']} del, {stats['skipped']} skip, "
            f"{stats['errors']} err | {total} Notizen gesamt"
        )
    return result


def con_count(db_path: Path) -> int:
    try:
        con = sqlite3.connect(str(db_path))
        n = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        con.close()
        return n
    except Exception:
        return -1


# ── FTS5-Suche ───────────────────────────────────────────────────────────────

def search(vault: str, query: str, top: int = 5) -> list[dict]:
    vault_abs = os.path.abspath(vault)
    db_path = _db_path(vault_abs)

    if not db_path.exists():
        print(f"[db] Keine DB gefunden: {db_path}. Zuerst --rebuild ausfuehren.", file=sys.stderr)
        return []

    con = _connect(db_path)

    # FTS5-Suche mit rank und Snippet
    # Escape von Query: einfache Anfuehrungszeichen verdoppeln
    fts_query = query.replace('"', '""')
    try:
        rows = con.execute(
            """
            SELECT n.relpath, n.title, n.mtime,
                   snippet(notes_fts, 2, '[', ']', '...', 32) AS snip,
                   rank
            FROM notes_fts
            JOIN notes n ON n.relpath = notes_fts.relpath
            WHERE notes_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, top),
        ).fetchall()
    except sqlite3.OperationalError as e:
        # Fallback: einfacheres MATCH ohne JOIN-Sonderzeichen
        print(f"[db] FTS-Fehler: {e}", file=sys.stderr)
        return []

    now = time.time()
    results = []
    for relpath, title, mtime, snip, rank in rows:
        age_days = int((now - mtime) // 86400)
        results.append(
            {
                "relpath": relpath,
                "title": title,
                "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
                "age_days": age_days,
                "stale": age_days > 45,
                "snippet": snip,
                "fts_rank": round(rank, 4),
            }
        )

    con.close()
    return results


# ── Stats ────────────────────────────────────────────────────────────────────

def stats(vault: str) -> dict:
    vault_abs = os.path.abspath(vault)
    db_path = _db_path(vault_abs)

    if not db_path.exists():
        return {"error": f"Keine DB: {db_path}. Zuerst --rebuild ausfuehren."}

    con = _connect(db_path)

    note_count = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    link_count = con.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    link_types = con.execute(
        "SELECT type, COUNT(*) FROM links GROUP BY type"
    ).fetchall()

    newest = con.execute(
        "SELECT relpath, title, mtime FROM notes ORDER BY mtime DESC LIMIT 5"
    ).fetchall()

    oldest = con.execute(
        "SELECT relpath, title, mtime FROM notes ORDER BY mtime ASC LIMIT 3"
    ).fetchall()

    total_chars = con.execute("SELECT SUM(LENGTH(content)) FROM notes").fetchone()[0] or 0

    top_linked = con.execute(
        "SELECT dst, COUNT(*) as cnt FROM links GROUP BY dst ORDER BY cnt DESC LIMIT 5"
    ).fetchall()

    con.close()

    return {
        "db": str(db_path),
        "vault": vault_abs,
        "notes": note_count,
        "links": link_count,
        "link_types": dict(link_types),
        "total_chars": total_chars,
        "top_linked_notes": [{"dst": r, "count": c} for r, c in top_linked],
        "newest_5": [
            {
                "relpath": rel,
                "title": title,
                "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            }
            for rel, title, mtime in newest
        ],
        "oldest_3": [
            {
                "relpath": rel,
                "title": title,
                "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            }
            for rel, title, mtime in oldest
        ],
    }


# ── CLI ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="SQLite-Mirror des Vault. Markdown bleibt Source of Truth.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Beispiele:
  db.py --rebuild
  db.py --rebuild --vault /tmp/vb_test_db
  db.py --search 'marathon training'
  db.py --search 'HRV recovery' --top 3
  db.py --stats
        """,
    )
    ap.add_argument("--vault", default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT))
    ap.add_argument("--rebuild", action="store_true", help="Vault neu in DB einlesen (inkrementell)")
    ap.add_argument("--search", metavar="QUERY", help="FTS5-Volltextsuche")
    ap.add_argument("--top", type=int, default=5, help="Max. Treffer (default: 5)")
    ap.add_argument("--stats", action="store_true", help="DB-Zusammenfassung")
    ap.add_argument("--json", action="store_true", help="Ausgabe als JSON")

    args = ap.parse_args()

    if not args.rebuild and not args.search and not args.stats:
        ap.print_help()
        sys.exit(0)

    if args.rebuild:
        result = rebuild(args.vault)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))

    if args.search:
        results = search(args.vault, args.search, args.top)
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            if not results:
                print(f'Keine Treffer fuer "{args.search}".')
            else:
                print(f'\nFTS5-Suche: "{args.search}" — {len(results)} Treffer\n')
                for i, r in enumerate(results, 1):
                    stale = "  [alt]" if r["stale"] else ""
                    print(f'{i}. {r["title"]}  ({r["modified"]}{stale})')
                    print(f'   {r["relpath"]}')
                    if r["snippet"]:
                        print(f'   >> {r["snippet"]}')
                    print()

    if args.stats:
        result = stats(args.vault)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            if "error" in result:
                print(f'Fehler: {result["error"]}')
                sys.exit(1)
            print(f'\n=== Vault-Brain DB Stats ===')
            print(f'DB:          {result["db"]}')
            print(f'Vault:       {result["vault"]}')
            print(f'Notizen:     {result["notes"]}')
            print(f'Links:       {result["links"]}  {result["link_types"]}')
            print(f'Zeichen:     {result["total_chars"]:,}')
            print()
            if result["top_linked_notes"]:
                print("Top verlinkte Notizen:")
                for item in result["top_linked_notes"]:
                    print(f'  {item["count"]}x  {item["dst"]}')
                print()
            print("Neueste 5:")
            for n in result["newest_5"]:
                print(f'  {n["modified"]}  {n["title"]}')
            print()


if __name__ == "__main__":
    main()
