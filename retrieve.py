#!/usr/bin/env python3
"""
retrieve.py — BM25-Keyword-Retrieval über den Vault.

Reines Python (stdlib only, keine Installs). Gibt die Top-N relevantesten
Notizen zu einer Frage als JSON zurück — Pfad, Titel, Score, Alter (Staleness)
und passende Snippets. Das ist die "halbe" GBrain-Hybrid-Suche (BM25);
Embeddings/Vektor können später als zweite Hälfte dazu.

Aufruf:
    python3 retrieve.py "wie sieht mein marathon trainingsplan aus"
    python3 retrieve.py --top 8 "spanisch lernen routine"
    python3 retrieve.py --pretty "boxen wochenplan"

Output: JSON auf stdout (oder lesbar mit --pretty).
"""

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time

VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".index_cache.json")

# Ordner, die nie indexiert werden
SKIP_DIRS = {".obsidian", ".trash", ".git", "node_modules", "_Brain", ".smart-env", "_Archive", "_Inactive"}
MAX_FILE_BYTES = 1_000_000  # größere/Binärdateien überspringen
CACHE_VERSION = 2  # hochzählen, wenn sich tokenize() ändert (invalidiert Cache)

# Tokenizer: Unicode-Wortzeichen ohne Underscore -> Buchstaben (inkl. ß, Umlaute)
# + Ziffern, keine Symbole. Ab 2 Zeichen.
TOKEN_RE = re.compile(r"[^\W_]{2,}")

# BM25-Parameter (Okapi)
K1 = 1.5
B = 0.75


def tokenize(text):
    return [t.lower() for t in TOKEN_RE.findall(text)]


def read_file(path, retries=1):
    """Datei lesen mit kleinem Retry (iCloud kann zicken)."""
    for attempt in range(retries + 1):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            if attempt < retries:
                time.sleep(0.15)
            else:
                return None
    return None


def extract_title(text, fallback):
    """Erste Markdown-Überschrift, sonst Dateiname ohne Endung."""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            t = s.lstrip("#").strip()
            if t:
                return t
    return fallback


def walk_notes(vault):
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if fn.endswith(".md"):
                yield os.path.join(root, fn)


def load_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            c = json.load(f)
        if c.get("version") == CACHE_VERSION and isinstance(c.get("docs"), dict):
            return c
    except (OSError, ValueError):
        pass
    return {"version": CACHE_VERSION, "docs": {}}


def save_cache(cache):
    try:
        dir_ = os.path.dirname(CACHE_PATH) or "."
        with tempfile.NamedTemporaryFile(
            "w", dir=dir_, delete=False, suffix=".tmp", encoding="utf-8"
        ) as f:
            json.dump(cache, f)
            tmp = f.name
        os.replace(tmp, CACHE_PATH)  # atomar auf APFS
    except OSError:
        pass  # Cache ist Optimierung, kein Muss


def build_index(vault):
    """Liefert dict relpath -> {tf, len, title, mtime}. Nutzt mtime-Cache."""
    vault_abs = os.path.abspath(vault)
    cache = load_cache()
    if cache.get("vault") != vault_abs:
        cache = {"version": CACHE_VERSION, "docs": {}, "vault": vault_abs}  # anderer Vault -> kalt
    old = cache["docs"]
    docs = {}
    seen = set()
    for path in walk_notes(vault):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size > MAX_FILE_BYTES:
            continue
        rel = os.path.relpath(path, vault)
        seen.add(rel)
        cached = old.get(rel)
        if cached and abs(cached.get("mtime", -1) - st.st_mtime) < 1e-6:
            docs[rel] = cached  # unverändert -> Cache nutzen
            continue
        text = read_file(path)
        if text is None:
            # unlesbar: alten Cache-Eintrag behalten, falls vorhanden
            if cached:
                docs[rel] = cached
            continue
        toks = tokenize(text)
        tf = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        docs[rel] = {
            "tf": tf,
            "len": len(toks),
            "title": extract_title(text, os.path.splitext(os.path.basename(path))[0]),
            "mtime": st.st_mtime,
        }
    cache["docs"] = docs
    cache["vault"] = vault_abs
    save_cache(cache)
    return docs


def bm25_scores(docs, query_terms):
    N = len(docs)
    if N == 0:
        return {}
    avgdl = sum(d["len"] for d in docs.values()) / max(N, 1) or 1
    # Dokumentfrequenz je Query-Term
    df = {}
    for term in query_terms:
        df[term] = sum(1 for d in docs.values() if term in d["tf"])
    idf = {}
    for term, n in df.items():
        idf[term] = math.log(1 + (N - n + 0.5) / (n + 0.5))
    scores = {}
    for rel, d in docs.items():
        dl = d["len"] or 1
        s = 0.0
        for term in query_terms:
            f = d["tf"].get(term, 0)
            if f == 0:
                continue
            denom = f + K1 * (1 - B + B * dl / avgdl)
            s += idf[term] * (f * (K1 + 1)) / denom
        if s > 0:
            scores[rel] = s
    return scores


def best_snippets(text, query_terms, max_snips=3, width=200):
    qset = set(query_terms)
    scored = []
    for i, line in enumerate(text.splitlines()):
        s = line.strip()
        if not s or s.startswith("#") and len(s) < 4:
            continue
        toks = set(tokenize(s))
        hits = len(toks & qset)
        if hits:
            snip = s if len(s) <= width else s[:width].rstrip() + "…"
            scored.append((hits, -len(s), i, snip))
    scored.sort(reverse=True)
    out, seen = [], set()
    for _, _, i, snip in scored:
        if snip in seen:
            continue
        seen.add(snip)
        out.append(snip)
        if len(out) >= max_snips:
            break
    return out


def main():
    ap = argparse.ArgumentParser(description="BM25-Retrieval über den Vault.")
    ap.add_argument("query", nargs="+", help="Suchfrage / Stichworte")
    ap.add_argument("--vault", default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT))
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--pretty", action="store_true", help="lesbar statt JSON")
    args = ap.parse_args()

    query = " ".join(args.query)
    qterms = list(dict.fromkeys(tokenize(query)))  # dedupe, Reihenfolge egal

    if not os.path.isdir(args.vault):
        print(json.dumps({"error": f"Vault nicht gefunden: {args.vault}"}))
        sys.exit(1)

    docs = build_index(args.vault)
    scores = bm25_scores(docs, qterms)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[: args.top]

    now = time.time()
    results = []
    for rel, score in ranked:
        d = docs[rel]
        mtime = d["mtime"]
        age_days = int((now - mtime) // 86400)
        abspath = os.path.join(args.vault, rel)
        text = read_file(abspath) or ""
        results.append({
            "relpath": rel,
            "wikilink": os.path.splitext(os.path.basename(rel))[0],
            "title": d["title"],
            "score": round(score, 3),
            "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            "age_days": age_days,
            "stale": age_days > 45,
            "snippets": best_snippets(text, qterms),
        })

    out = {
        "query": query,
        "query_terms": qterms,
        "vault": args.vault,
        "total_docs": len(docs),
        "matched": len(scores),
        "results": results,
    }

    if args.pretty:
        print(f"Frage: {out['query']}")
        print(f"Vault: {out['total_docs']} Notizen · {out['matched']} mit Treffer\n")
        if not results:
            print("Keine Treffer.")
        for i, r in enumerate(results, 1):
            flag = "  ⚠️ alt" if r["stale"] else ""
            print(f"{i}. {r['title']}  (score {r['score']}, {r['modified']}{flag})")
            print(f"   {r['relpath']}")
            for s in r["snippets"]:
                print(f"   · {s}")
            print()
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
