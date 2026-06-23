#!/usr/bin/env python3
"""
sweep.py — Multi-Angle-Retrieval + Reciprocal Rank Fusion (RRF) ueber den Vault.

Reines Python (stdlib only, keine Installs). Laeuft BM25 ueber MEHRERE
Stichword-Winkel (Rohfrage, gestoppte Variante, optionale Synonyme) und
fusioniert die Rankings per RRF (k=60). Der Index wird einmal gebaut und
ueber alle Winkel wiederverwendet. Ausgabe: JSON gleicher Form wie retrieve.py
+ rrf_score + angle_hits.

Importiert build_index, bm25_scores, tokenize aus retrieve.py (gleiches Verzeichnis).

Aufruf:
    python3 sweep.py "wie fit bin ich gerade"
    python3 sweep.py --top 6 --also 'recovery hrv schlaf' 'wie fit bin ich gerade'
    python3 sweep.py --vault /tmp/vb_test_sweep --pretty 'bin ich erholt'
    python3 sweep.py --vault /tmp/vb_test_sweep --top 6 --also 'recovery hrv schlaf' 'wie fit bin ich gerade'

Output: JSON auf stdout (oder lesbar mit --pretty).
"""

import argparse
import json
import os
import sys
import time

# ---- Import aus retrieve.py (gleiches Verzeichnis) -------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
from retrieve import build_index, bm25_scores, tokenize, read_file, best_snippets  # noqa: E402

# ---- Konstanten -------------------------------------------------------------
VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))

# Deutsche + englische Stoppwoerter, die in Suchfragen haeufig vorkommen,
# aber selten unterscheidend sind. Liste bewusst klein gehalten.
STOPWORDS = {
    # Deutsch
    "ich", "bin", "wie", "ist", "der", "die", "das", "ein", "eine",
    "und", "oder", "aber", "mit", "von", "zu", "bei", "an", "in",
    "im", "am", "um", "auf", "fuer", "gerade", "mein", "meine", "mein",
    "mir", "mich", "was", "wer", "wann", "warum", "welche", "welcher",
    "haben", "hat", "habe", "hatte", "nicht", "noch", "schon", "sehr",
    "auch", "sich", "es", "er", "sie", "wir", "ihr", "so", "als",
    "ob", "wenn", "dass", "dann", "hier", "da", "wo", "bis", "seit",
    # Englisch
    "i", "am", "is", "are", "the", "a", "an", "and", "or", "but",
    "my", "me", "how", "what", "when", "why", "which", "who", "do",
    "did", "does", "have", "has", "had", "not", "no", "yes", "be",
    "been", "being", "this", "that", "it", "he", "she", "we", "they",
    "at", "in", "on", "to", "of", "for", "with", "by", "from",
}

RRF_K = 60  # Standard RRF-Daempfungsparameter


# ---- RRF-Kernfunktion -------------------------------------------------------

def reciprocal_rank_fusion(ranked_lists, k=RRF_K):
    """
    Fusioniert mehrere gerankte Listen (je: [(doc_id, score), ...]) per RRF.

    RRF-Score fuer Dokument d = Summe ueber alle Listen l: 1 / (k + rank_d_in_l)
    rank beginnt bei 1. Dokumente, die in keiner Liste auftauchen, bekommen 0.

    Gibt dict {doc_id: rrf_score} zurueck (nur Docs mit rrf_score > 0).
    """
    rrf = {}
    for ranked in ranked_lists:
        for rank, (doc_id, _bm25) in enumerate(ranked, start=1):
            rrf[doc_id] = rrf.get(doc_id, 0.0) + 1.0 / (k + rank)
    return rrf


# ---- Winkel-Erzeugung -------------------------------------------------------

def build_angles(query, also_terms):
    """
    Gibt Liste von (label, [token, ...]) fuer alle Retrieval-Winkel zurueck.

    Winkel:
      1. raw   — Rohfrage tokenisiert
      2. stop  — Rohfrage ohne Stoppwoerter
      3. also  — --also Tokens (falls vorhanden)

    Duplikate unter den Winkeln werden behalten (jeder zieht eigenes Ranking).
    """
    raw_tokens = list(dict.fromkeys(tokenize(query)))
    stop_tokens = list(dict.fromkeys(t for t in raw_tokens if t not in STOPWORDS))

    angles = [("raw", raw_tokens)]

    # Nur hinzufuegen wenn stop_tokens sich von raw unterscheidet
    if stop_tokens and stop_tokens != raw_tokens:
        angles.append(("stop", stop_tokens))

    if also_terms:
        also_toks = list(dict.fromkeys(tokenize(" ".join(also_terms))))
        if also_toks:
            angles.append(("also", also_toks))

    return angles


# ---- Hauptlogik -------------------------------------------------------------

def sweep(vault, query, also_terms, top_n):
    """
    Baut den Index einmal, laeuft BM25 fuer alle Winkel, fusioniert per RRF.

    Gibt (docs, angles, rrf_scores, sorted_results) zurueck.
    """
    docs = build_index(vault)

    angles = build_angles(query, also_terms)

    # BM25 je Winkel -> gerankte Liste
    angle_results = {}
    for label, tokens in angles:
        if not tokens:
            angle_results[label] = []
            continue
        scores = bm25_scores(docs, tokens)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        angle_results[label] = ranked

    # RRF ueber alle Winkel
    rrf_scores = reciprocal_rank_fusion(
        [angle_results[label] for label, _ in angles]
    )

    # Top-N nach RRF-Score
    sorted_docs = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:top_n]

    return docs, angles, angle_results, rrf_scores, sorted_docs


# ---- CLI-Ausgabe ------------------------------------------------------------

def format_results(vault, query, also_terms, docs, angles, angle_results, rrf_scores, sorted_docs):
    """Erstellt das Ausgabe-Dict (gleiche Basis-Form wie retrieve.py)."""
    # Alle tokensets fuer Snippet-Highlighting sammeln
    all_tokens = list(
        dict.fromkeys(
            tok
            for _, tokens in angles
            for tok in tokens
        )
    )

    now = time.time()
    results = []
    for rel, rrf_score in sorted_docs:
        d = docs[rel]
        mtime = d["mtime"]
        age_days = int((now - mtime) // 86400)
        abspath = os.path.join(vault, rel)
        text = read_file(abspath) or ""

        # Welche Winkel haben dieses Dokument gefunden?
        hit_angles = []
        for label, ranked in angle_results.items():
            if any(doc_id == rel for doc_id, _ in ranked):
                hit_angles.append(label)

        results.append({
            "relpath": rel,
            "wikilink": os.path.splitext(os.path.basename(rel))[0],
            "title": d["title"],
            "rrf_score": round(rrf_score, 6),
            "angle_hits": hit_angles,
            "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            "age_days": age_days,
            "stale": age_days > 45,
            "snippets": best_snippets(text, all_tokens),
        })

    angle_summary = [
        {
            "label": label,
            "tokens": tokens,
            "matched_docs": len(angle_results.get(label, [])),
        }
        for label, tokens in angles
    ]

    return {
        "query": query,
        "also": also_terms,
        "vault": vault,
        "total_docs": len(docs),
        "angles": angle_summary,
        "rrf_k": RRF_K,
        "results": results,
    }


def main():
    ap = argparse.ArgumentParser(
        description="Multi-Angle BM25 + RRF-Fusion ueber den Vault."
    )
    ap.add_argument("query", nargs="+", help="Suchfrage / Stichworte")
    ap.add_argument(
        "--vault",
        default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT),
        help="Pfad zum Vault-Ordner",
    )
    ap.add_argument("--top", type=int, default=5, help="Anzahl Treffer (default 5)")
    ap.add_argument(
        "--also",
        metavar="WORDS",
        help="Zusaetzliche Synonym-/Stichworte als dritter Winkel (in Anfuehrungszeichen)",
    )
    ap.add_argument("--pretty", action="store_true", help="Lesbare Ausgabe statt JSON")
    args = ap.parse_args()

    query = " ".join(args.query)
    also_terms = args.also.split() if args.also else []

    if not os.path.isdir(args.vault):
        print(json.dumps({"error": f"Vault nicht gefunden: {args.vault}"}))
        sys.exit(1)

    docs, angles, angle_results, rrf_scores, sorted_docs = sweep(
        args.vault, query, also_terms, args.top
    )

    out = format_results(
        args.vault, query, also_terms, docs, angles, angle_results, rrf_scores, sorted_docs
    )

    if args.pretty:
        print(f"Frage : {out['query']}")
        if out["also"]:
            print(f"--also : {' '.join(out['also'])}")
        print(f"Vault : {out['total_docs']} Notizen")
        print(f"Winkel: {len(out['angles'])}")
        for a in out["angles"]:
            print(f"  [{a['label']}] {a['tokens']}  -> {a['matched_docs']} Treffer")
        print(f"RRF k={out['rrf_k']}\n")
        if not out["results"]:
            print("Keine Treffer.")
            return
        for i, r in enumerate(out["results"], 1):
            flag = "  (alt)" if r["stale"] else ""
            angles_str = "+".join(r["angle_hits"]) if r["angle_hits"] else "-"
            print(
                f"{i}. {r['title']}  "
                f"(rrf={r['rrf_score']:.5f}, Winkel: {angles_str}, {r['modified']}{flag})"
            )
            print(f"   {r['relpath']}")
            for s in r["snippets"]:
                print(f"   · {s}")
            print()
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
