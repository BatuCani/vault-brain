#!/usr/bin/env python3
"""
embed.py — Lokale Vektor-Embeddings fuer den Vault.

Backend-Prioritaet:
  1. fastembed (jinaai/jina-embeddings-v2-base-de, Deutsch-optimiert, ONNX CPU)
  2. Stdlib-Fallback: char-3gram TF-IDF Hashing-Vektoren, L2-normiert

Cache: .embed_cache_<vaultkey>.pkl neben diesem Skript (vault-gekeyt + mtime).
Cache-Version steigt, wenn sich Backend oder Feature-Dim aendert.

CLI:
    embed.py --build [--vault X]              # Alle Notizen einbetten + cachen
    embed.py --query 'text' [--top 5 --vault X]   # Cosine-Suche

Output von --query: JSON auf stdout + "backend" Feld.
"""

import argparse
import hashlib
import json
import math
import os
import pickle
import struct
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
from retrieve import (  # noqa: E402
    build_index,
    read_file,
    tokenize,
    walk_notes,
    VAULT_DEFAULT,
    SKIP_DIRS,
)

# ---------------------------------------------------------------------------
# Konstanten
# ---------------------------------------------------------------------------

CACHE_VERSION = 4          # erhoehen wenn Feature-Dim oder Backend-Logik aendert
# Modell-Praeferenzliste: erstes das funktioniert wird benutzt.
# paraphrase-multilingual-MiniLM-L12-v2: multilingual (DE+EN), 384-dim, bewaehrt.
# jinaai/jina-embeddings-v2-base-de: DE-Spezialist, 768-dim (ONNX manchmal zickig).
MODEL_CANDIDATES = [
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",  # 384-dim, multilingual
    "jinaai/jina-embeddings-v2-base-de",                             # 768-dim, DE-optimiert
    "BAAI/bge-small-en-v1.5",                                        # 384-dim, Fallback EN
]
FALLBACK_DIM = 2048        # char-3gram TF-IDF Hash-Dim (Haelfte wegen L2 sym)
MAX_FILE_BYTES = 1_000_000


def _cache_path(vault_abs: str) -> str:
    vkey = hashlib.md5(vault_abs.encode()).hexdigest()[:10]
    return os.path.join(_HERE, f".embed_cache_{vkey}.pkl")


# ---------------------------------------------------------------------------
# Backend-Auswahl (einmalig beim Import)
# ---------------------------------------------------------------------------

_BACKEND = None   # "fastembed" | "stdlib"
_FE_MODEL = None  # fastembed.TextEmbedding Instanz (lazy)
_EMBED_DIM = None


def _try_load_fastembed():
    """
    Lazy-init fastembed model. Probiert MODEL_CANDIDATES der Reihe nach.
    Setzt _BACKEND/_FE_MODEL/_EMBED_DIM.
    """
    global _BACKEND, _FE_MODEL, _EMBED_DIM
    if _BACKEND is not None:
        return  # bereits initialisiert
    try:
        import warnings
        from fastembed import TextEmbedding  # type: ignore
        last_err = None
        for candidate in MODEL_CANDIDATES:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    model = TextEmbedding(model_name=candidate)
                # Dimensionspruefung: embed eine kurze Zeichenkette
                test = list(model.embed(["test"]))
                _EMBED_DIM = len(test[0])
                _FE_MODEL = model
                _BACKEND = f"fastembed:{candidate.split('/')[-1]}"
                return
            except Exception as e:
                last_err = e
                continue
        # Alle Kandidaten gescheitert -> stdlib
        _BACKEND = "stdlib"
        _EMBED_DIM = FALLBACK_DIM
    except ImportError:
        _BACKEND = "stdlib"
        _EMBED_DIM = FALLBACK_DIM


# ---------------------------------------------------------------------------
# stdlib Fallback: char-3gram TF-IDF Hashing
# ---------------------------------------------------------------------------

def _char3grams(text: str):
    """Char-Trigramme aus lowercased Text."""
    t = text.lower()
    for i in range(len(t) - 2):
        yield t[i:i+3]


def _stdlib_embed(texts: list[str]) -> list[list[float]]:
    """char-3gram TF-IDF Hashing-Vektor, L2-normiert. Dimension = FALLBACK_DIM."""
    results = []
    for text in texts:
        vec = [0.0] * FALLBACK_DIM
        tokens = tokenize(text)
        if not tokens:
            results.append(vec)
            continue
        # TF ueber Trigramme
        tf: dict[int, int] = {}
        for tok in tokens:
            for gram in _char3grams(tok):
                # FNV-1a Hashing -> Bucket
                h = 2166136261
                for c in gram.encode():
                    h ^= c
                    h = (h * 16777619) & 0xFFFFFFFF
                idx = h % FALLBACK_DIM
                tf[idx] = tf.get(idx, 0) + 1
        # Normalisierung
        total = sum(tf.values())
        norm_sq = sum((v / total) ** 2 for v in tf.values())
        norm = math.sqrt(norm_sq) if norm_sq > 0 else 1.0
        for idx, cnt in tf.items():
            vec[idx] = (cnt / total) / norm
        results.append(vec)
    return results


# ---------------------------------------------------------------------------
# Einheitlicher Embed-Aufruf
# ---------------------------------------------------------------------------

def embed_texts(texts: list[str], show_progress: bool = False) -> list[list[float]]:
    """
    Bettet eine Liste von Texten ein. Waehlt automatisch Backend.
    Gibt Liste von Float-Vektoren zurueck.
    """
    _try_load_fastembed()
    if not texts:
        return []

    if _FE_MODEL is not None:
        vecs = list(_FE_MODEL.embed(texts, batch_size=32))
        return [v.tolist() for v in vecs]
    else:
        return _stdlib_embed(texts)


# ---------------------------------------------------------------------------
# Cache (pickle, vault-gekeyt)
# ---------------------------------------------------------------------------

def _load_embed_cache(vault_abs: str) -> dict:
    path = _cache_path(vault_abs)
    _try_load_fastembed()  # ensure _BACKEND/_EMBED_DIM set
    try:
        with open(path, "rb") as f:
            c = pickle.load(f)
        if (
            isinstance(c, dict)
            and c.get("version") == CACHE_VERSION
            and c.get("vault") == vault_abs
            and c.get("backend") == _BACKEND
            and c.get("dim") == _EMBED_DIM
        ):
            return c
    except (OSError, pickle.UnpicklingError, EOFError, KeyError):
        pass
    return {
        "version": CACHE_VERSION,
        "vault": vault_abs,
        "backend": _BACKEND,
        "dim": _EMBED_DIM,
        "docs": {},   # rel -> {vec, mtime, title}
    }


def _save_embed_cache(vault_abs: str, cache: dict):
    path = _cache_path(vault_abs)
    try:
        dir_ = os.path.dirname(path) or "."
        with tempfile.NamedTemporaryFile("wb", dir=dir_, delete=False, suffix=".tmp") as f:
            pickle.dump(cache, f, protocol=4)
            tmp = f.name
        os.replace(tmp, path)
    except OSError:
        pass  # Cache ist Optimierung


# ---------------------------------------------------------------------------
# Build: alle Notizen einbetten + cachen
# ---------------------------------------------------------------------------

def build_embed_index(vault: str, verbose: bool = True) -> dict:
    """
    Liest alle Notizen, embedded Neues/Geaendertes, speichert Cache.
    Gibt cache["docs"] zurueck: rel -> {vec, mtime, title}.
    """
    vault_abs = os.path.abspath(vault)
    _try_load_fastembed()
    cache = _load_embed_cache(vault_abs)
    old_docs = cache["docs"]

    # Alle Notizen einlesen
    to_embed = []   # (rel, text, mtime, title_fallback)
    keep = {}       # rel -> bestehender cache-Eintrag (unveraendert)

    for path in walk_notes(vault):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size > MAX_FILE_BYTES:
            continue
        rel = os.path.relpath(path, vault)
        old = old_docs.get(rel)
        if old and abs(old.get("mtime", -1) - st.st_mtime) < 1e-6:
            keep[rel] = old
            continue
        text = read_file(path)
        if text is None:
            if old:
                keep[rel] = old
            continue
        title = _extract_title(text, os.path.splitext(os.path.basename(path))[0])
        to_embed.append((rel, text, st.st_mtime, title))

    n_cached = len(keep)
    n_new = len(to_embed)

    if verbose:
        print(
            f"[embed] backend={_BACKEND}  dim={_EMBED_DIM}  "
            f"cached={n_cached}  neu={n_new}",
            file=sys.stderr,
        )

    # fastembed macht intern Batching; wir delegieren direkt an embed_texts
    new_docs = dict(keep)
    if to_embed:
        texts = [t for _, t, _, _ in to_embed]
        if verbose:
            print(f"[embed] Einbetten {n_new} Notizen ...", file=sys.stderr)
        vecs = embed_texts(texts, show_progress=verbose)
        for (rel, _, mtime, title), vec in zip(to_embed, vecs):
            new_docs[rel] = {"vec": vec, "mtime": mtime, "title": title}
        if verbose:
            print(f"[embed] Fertig. Gesamt: {len(new_docs)} Notizen.", file=sys.stderr)

    cache["docs"] = new_docs
    cache["backend"] = _BACKEND
    cache["dim"] = _EMBED_DIM
    _save_embed_cache(vault_abs, cache)
    return new_docs


# ---------------------------------------------------------------------------
# Cosine-Suche
# ---------------------------------------------------------------------------

def _l2(vec) -> float:
    return math.sqrt(sum(x * x for x in vec))


def cosine_scores(docs: dict, query_vec: list[float]) -> dict[str, float]:
    """Cosine-Similarity zwischen query_vec und allen Notiz-Vektoren."""
    qnorm = _l2(query_vec)
    if qnorm == 0:
        return {}
    scores = {}
    for rel, d in docs.items():
        vec = d["vec"]
        dot = sum(a * b for a, b in zip(query_vec, vec))
        vnorm = _l2(vec)
        if vnorm == 0:
            continue
        scores[rel] = dot / (qnorm * vnorm)
    return scores


# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------

def _extract_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            t = s.lstrip("#").strip()
            if t:
                return t
    return fallback


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Vektor-Embeddings fuer den Vault.")
    ap.add_argument("--vault", default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT))
    ap.add_argument("--build", action="store_true", help="Alle Notizen einbetten")
    ap.add_argument("--query", metavar="TEXT", help="Cosine-Suche mit diesem Text")
    ap.add_argument("--top", type=int, default=5, help="Anzahl Treffer (default 5)")
    args = ap.parse_args()

    if not os.path.isdir(args.vault):
        print(json.dumps({"error": f"Vault nicht gefunden: {args.vault}"}))
        sys.exit(1)

    _try_load_fastembed()

    if args.build:
        t0 = time.time()
        docs = build_embed_index(args.vault, verbose=True)
        elapsed = time.time() - t0
        print(json.dumps({
            "action": "build",
            "backend": _BACKEND,
            "dim": _EMBED_DIM,
            "total_docs": len(docs),
            "elapsed_s": round(elapsed, 2),
            "vault": args.vault,
        }, ensure_ascii=False, indent=2))

    elif args.query:
        docs = build_embed_index(args.vault, verbose=False)
        if not docs:
            print(json.dumps({"error": "Kein Embedding-Index. Erst --build ausfuehren."}))
            sys.exit(1)
        query_vec = embed_texts([args.query])[0]
        scores = cosine_scores(docs, query_vec)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:args.top]
        results = []
        for rel, score in ranked:
            d = docs[rel]
            results.append({
                "relpath": rel,
                "title": d["title"],
                "cosine": round(score, 4),
            })
        print(json.dumps({
            "query": args.query,
            "backend": _BACKEND,
            "dim": _EMBED_DIM,
            "total_docs": len(docs),
            "results": results,
        }, ensure_ascii=False, indent=2))

    else:
        ap.print_help()


if __name__ == "__main__":
    main()
