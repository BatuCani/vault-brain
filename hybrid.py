#!/usr/bin/env python3
"""
hybrid.py — Hybrid-Suche: BM25 + Vektor-Embeddings + RRF-Fusion + optionalem Cross-Encoder-Reranking.

Importiert:
  - retrieve.py  -> build_index, bm25_scores, tokenize, read_file, best_snippets
  - embed.py     -> build_embed_index, embed_texts, cosine_scores

Ablauf:
  1. BM25-Scores ueber BM25-Index (retrieve.py)
  2. Cosine-Scores ueber Embedding-Index (embed.py)
  3. Reciprocal Rank Fusion (RRF, k=60) beider Rankings
  4. Top-N nach RRF-Score ausgeben
  5. [optional, --rerank] Cross-Encoder-Reranking der Top-RERANK_POOL Kandidaten

RRF-Score: sum_i 1/(k + rank_i)  (rank beginnt bei 1)
Rerank-Score: Cross-Encoder-Score (hoeher = relevanter).

CLI:
    hybrid.py --top 6 'frage'
    hybrid.py --vault /tmp/vb_test_hybrid --top 6 'frage'
    hybrid.py --rerank --top 6 'frage'
    hybrid.py --rerank --rerank-pool 30 --top 6 'frage'

Output: JSON mit relpath/title/rrf_score/bm25_rank/vec_rank[/rerank_score].
"""

import argparse
import json
import os
import sys
import time
import warnings

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

from retrieve import (  # noqa: E402
    build_index,
    bm25_scores,
    tokenize,
    read_file,
    best_snippets,
    VAULT_DEFAULT,
)
from embed import (  # noqa: E402
    build_embed_index,
    embed_texts,
    cosine_scores,
    _try_load_fastembed,
)
import embed as _embed_mod  # for runtime _BACKEND access

RRF_K = 60

# ---------------------------------------------------------------------------
# Cross-Encoder-Reranker (GBrains Reranking-Stufe)
# ---------------------------------------------------------------------------

# Modell-Praeferenzliste: erstes das geladen werden kann wird benutzt.
# Multilingual zuerst (DE+EN), dann EN-only Fallbacks.
RERANK_MODEL_CANDIDATES = [
    "jinaai/jina-reranker-v2-base-multilingual",   # DE+EN, multilingual, beste Qualitaet
    "BAAI/bge-reranker-base",                       # EN-optimiert, schnell
    "Xenova/ms-marco-MiniLM-L-12-v2",              # EN, bewaehrt
    "Xenova/ms-marco-MiniLM-L-6-v2",               # EN, sehr schnell
]

_RERANK_MODEL = None       # TextCrossEncoder Instanz (lazy)
_RERANK_BACKEND = None     # Modell-Name als String oder "unavailable"


def _try_load_reranker() -> bool:
    """
    Lazy-init Cross-Encoder. Probiert RERANK_MODEL_CANDIDATES der Reihe nach.
    Gibt True zurueck wenn ein Modell geladen wurde, sonst False.
    Setzt _RERANK_MODEL und _RERANK_BACKEND.
    """
    global _RERANK_MODEL, _RERANK_BACKEND
    if _RERANK_BACKEND is not None:
        return _RERANK_MODEL is not None

    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # type: ignore
    except ImportError:
        _RERANK_BACKEND = "unavailable"
        print(
            "[rerank] fastembed.rerank nicht verfuegbar — pip install fastembed>=0.4 "
            "fuer Cross-Encoder-Reranking. Fallback auf RRF-Ranking.",
            file=sys.stderr,
        )
        return False

    last_err = None
    for candidate in RERANK_MODEL_CANDIDATES:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                model = TextCrossEncoder(candidate)
            # Smoke-Test mit kurzem Beispiel
            _ = list(model.rerank("test", ["doc"]))
            _RERANK_MODEL = model
            _RERANK_BACKEND = candidate
            print(f"[rerank] Modell geladen: {candidate}", file=sys.stderr)
            return True
        except Exception as e:
            last_err = e
            continue

    _RERANK_BACKEND = "unavailable"
    print(
        f"[rerank] Kein Cross-Encoder-Modell ladbar (letzter Fehler: {last_err}) — "
        "Fallback auf RRF-Ranking.",
        file=sys.stderr,
    )
    return False


def cross_encoder_rerank(
    query: str,
    candidates: list[dict],
    text_field: str = "_fulltext",
) -> list[dict]:
    """
    Rerankt eine Liste von Ergebnis-Dicts per Cross-Encoder.
    Jedes Dict bekommt ein 'rerank_score' Feld.
    Gibt die Liste neu sortiert (absteigend nach rerank_score) zurueck.

    Falls kein Modell geladen werden kann, gibt es die unveraenderte Liste zurueck
    (kein Crash).
    """
    if not candidates:
        return candidates

    if not _try_load_reranker():
        # Fallback: rerank_score = None (Rangfolge unveraendert)
        for d in candidates:
            d["rerank_score"] = None
        return candidates

    # Dokument-Texte aus dem temporaeren Feld extrahieren
    texts = [d.get(text_field, d.get("title", "")) for d in candidates]

    try:
        scores = list(_RERANK_MODEL.rerank(query, texts))
    except Exception as e:
        print(f"[rerank] Fehler beim Reranking: {e} — Fallback auf RRF.", file=sys.stderr)
        for d in candidates:
            d["rerank_score"] = None
        return candidates

    for d, score in zip(candidates, scores):
        d["rerank_score"] = round(float(score), 6)

    return sorted(candidates, key=lambda d: d["rerank_score"], reverse=True)


# ---------------------------------------------------------------------------
# RRF
# ---------------------------------------------------------------------------

def reciprocal_rank_fusion(
    bm25_ranked: list[tuple[str, float]],
    vec_ranked: list[tuple[str, float]],
    k: int = RRF_K,
) -> dict[str, float]:
    """
    Fusioniert zwei gerankte Listen per RRF.
    bm25_ranked / vec_ranked: [(relpath, score), ...] absteigende Reihenfolge.
    Gibt {relpath: rrf_score} zurueck.
    """
    rrf: dict[str, float] = {}
    for rank, (doc_id, _) in enumerate(bm25_ranked, start=1):
        rrf[doc_id] = rrf.get(doc_id, 0.0) + 1.0 / (k + rank)
    for rank, (doc_id, _) in enumerate(vec_ranked, start=1):
        rrf[doc_id] = rrf.get(doc_id, 0.0) + 1.0 / (k + rank)
    return rrf


# ---------------------------------------------------------------------------
# Rank-Lookup Hilfsfunktion
# ---------------------------------------------------------------------------

def _rank_map(ranked: list[tuple[str, float]]) -> dict[str, int]:
    """Gibt {relpath: rank} zurueck (1-basiert). Nicht-enthaltene -> None."""
    return {doc_id: i + 1 for i, (doc_id, _) in enumerate(ranked)}


# ---------------------------------------------------------------------------
# Kern-Hybrid-Funktion
# ---------------------------------------------------------------------------

def hybrid_search(
    vault: str,
    query: str,
    top_n: int = 6,
    rerank: bool = False,
    rerank_pool: int = 20,
) -> dict:
    """
    Fuehrt BM25 + Vektor-Suche durch und gibt fusioniertes Ergebnis zurueck.

    Args:
        vault:        Pfad zum Vault-Verzeichnis.
        query:        Suchfrage.
        top_n:        Anzahl finale Treffer.
        rerank:       Falls True, wird nach RRF ein Cross-Encoder-Reranking
                      auf den Top-rerank_pool Kandidaten durchgefuehrt.
        rerank_pool:  Wie viele RRF-Kandidaten dem Reranker uebergeben werden
                      (sollte >= top_n sein; default 20).

    Returns dict:
        backend, bm25_matched, vec_matched, results[{relpath, title, rrf_score,
        bm25_rank, vec_rank, bm25_score, cosine_score[, rerank_score]}]
    """
    vault_abs = os.path.abspath(vault)

    # 1. BM25
    docs_bm25 = build_index(vault_abs)
    qterms = list(dict.fromkeys(tokenize(query)))
    bm25_sc = bm25_scores(docs_bm25, qterms)
    bm25_ranked = sorted(bm25_sc.items(), key=lambda kv: kv[1], reverse=True)

    # 2. Vektor
    _try_load_fastembed()
    embed_backend = _embed_mod._BACKEND or "stdlib"

    docs_vec = build_embed_index(vault_abs, verbose=False)
    if docs_vec:
        query_vec = embed_texts([query])[0]
        vec_sc = cosine_scores(docs_vec, query_vec)
        vec_ranked = sorted(vec_sc.items(), key=lambda kv: kv[1], reverse=True)
    else:
        vec_sc = {}
        vec_ranked = []

    # 3. RRF — bei rerank mehr Kandidaten holen
    pool_size = max(rerank_pool, top_n) if rerank else top_n
    rrf_scores = reciprocal_rank_fusion(bm25_ranked, vec_ranked)
    rrf_sorted = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:pool_size]

    bm25_map = _rank_map(bm25_ranked)
    vec_map = _rank_map(vec_ranked)

    # 4. Ergebnis-Dicts aufbauen
    now = time.time()
    results = []
    for rel, rrf_score in rrf_sorted:
        # Metadaten aus BM25-Index (immer vorhanden)
        d = docs_bm25.get(rel, {})
        mtime = d.get("mtime", 0)
        age_days = int((now - mtime) // 86400) if mtime else -1
        title = d.get("title", os.path.splitext(os.path.basename(rel))[0])

        text = read_file(os.path.join(vault_abs, rel)) or ""
        snippets = best_snippets(text, qterms) if qterms else []

        # Volltext temporaer fuer Cross-Encoder mitspeichern
        results.append({
            "relpath": rel,
            "title": title,
            "rrf_score": round(rrf_score, 6),
            "bm25_rank": bm25_map.get(rel),        # None = nicht in BM25-Top
            "vec_rank": vec_map.get(rel),           # None = nicht in Vec-Top
            "bm25_score": round(bm25_sc.get(rel, 0.0), 4),
            "cosine_score": round(vec_sc.get(rel, 0.0), 4),
            "age_days": age_days,
            "modified": time.strftime("%Y-%m-%d", time.localtime(mtime)) if mtime else "?",
            "snippets": snippets,
            "_fulltext": text[:2000],   # Reranker braucht max ~2k Zeichen
        })

    # 5. [optional] Cross-Encoder-Reranking
    rerank_backend = None
    if rerank:
        results = cross_encoder_rerank(query, results, text_field="_fulltext")
        rerank_backend = _RERANK_BACKEND

    # Temporaere Felder entfernen, auf top_n kuerzen
    for r in results:
        r.pop("_fulltext", None)
    results = results[:top_n]

    backend_info = {
        "embed": embed_backend,
    }
    if rerank:
        backend_info["reranker"] = rerank_backend or "unavailable"

    return {
        "query": query,
        "vault": vault_abs,
        "backend": backend_info if rerank else embed_backend,
        "total_docs": len(docs_bm25),
        "bm25_matched": len(bm25_ranked),
        "vec_matched": len(vec_ranked),
        "rrf_k": RRF_K,
        "reranked": rerank,
        "rerank_pool": pool_size if rerank else None,
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Hybrid-Suche (BM25 + Vektor + RRF [+ Cross-Encoder-Reranking]) ueber den Vault."
    )
    ap.add_argument("query", nargs="+", help="Suchfrage")
    ap.add_argument("--vault", default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT))
    ap.add_argument("--top", type=int, default=6, help="Anzahl Treffer (default 6)")
    ap.add_argument("--pretty", action="store_true", help="Lesbare Ausgabe statt JSON")
    ap.add_argument(
        "--rerank",
        action="store_true",
        help=(
            "Cross-Encoder-Reranking nach RRF aktivieren. "
            "Benoetigt fastembed mit rerank-Unterstuetzung. "
            "Faellt bei Fehler auf RRF-Ranking zurueck (kein Crash)."
        ),
    )
    ap.add_argument(
        "--rerank-pool",
        type=int,
        default=20,
        metavar="N",
        help="Anzahl RRF-Kandidaten fuer den Reranker (default 20, muss >= --top sein).",
    )
    args = ap.parse_args()

    query = " ".join(args.query)

    if not os.path.isdir(args.vault):
        print(json.dumps({"error": f"Vault nicht gefunden: {args.vault}"}))
        sys.exit(1)

    out = hybrid_search(
        args.vault,
        query,
        top_n=args.top,
        rerank=args.rerank,
        rerank_pool=args.rerank_pool,
    )

    if args.pretty:
        backend = out["backend"]
        if isinstance(backend, dict):
            backend_str = f"embed={backend.get('embed')} | reranker={backend.get('reranker')}"
        else:
            backend_str = backend
        print(f"Frage   : {out['query']}")
        print(f"Vault   : {out['total_docs']} Notizen")
        print(f"Backend : {backend_str}")
        print(f"BM25    : {out['bm25_matched']} Treffer | Vektor: {out['vec_matched']} Treffer")
        print(f"RRF k   : {out['rrf_k']}")
        if out.get("reranked"):
            print(f"Reranked: ja (Pool={out['rerank_pool']})")
        print()
        if not out["results"]:
            print("Keine Treffer.")
            return
        for i, r in enumerate(out["results"], 1):
            bm25_r = f"BM25-Rang #{r['bm25_rank']}" if r["bm25_rank"] else "nicht in BM25"
            vec_r = f"Vec-Rang #{r['vec_rank']}" if r["vec_rank"] else "nicht in Vektor"
            rerank_r = ""
            if "rerank_score" in r:
                rs = r["rerank_score"]
                rerank_r = f"  rerank={rs:.4f}" if rs is not None else "  rerank=n/a"
            print(
                f"{i}. {r['title']}\n"
                f"   rrf={r['rrf_score']:.6f}  {bm25_r}  {vec_r}{rerank_r}\n"
                f"   bm25={r['bm25_score']}  cosine={r['cosine_score']}  "
                f"({r['modified']})"
            )
            for s in r["snippets"]:
                print(f"   · {s}")
            print()
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
