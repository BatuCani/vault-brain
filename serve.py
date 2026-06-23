#!/usr/bin/env python3
"""
serve.py — MCP-Server für vault-brain.

Exponiert den Vault per Model Context Protocol (stdio) so dass
Cursor, ChatGPT-Desktop, Claude Desktop & Co. direkt darauf zugreifen können.

Bevorzugter Backend: `mcp` (pip install mcp → FastMCP).
Fallback:            minimaler stdio-JSON-RPC 2.0 (reines Python-stdlib).

Registrierung (einmalig, manuell):
    claude mcp add vault-brain -- python3 ~/.claude/skills/vault-brain/serve.py

Andere Vault (Test):
    python3 serve.py --vault /tmp/vb_synth

Tools:
  vault_search(query, top=5)   — BM25-Retrieval via retrieve.py
  vault_hybrid(query, top=5)   — RRF-Fusion via sweep.py (falls vorhanden)
  vault_graph(node)             — Nachbarn eines Knotens via graph.py
  vault_brain_status()          — Index-Statistik + Server-Info
"""

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

# ── Pfade ────────────────────────────────────────────────────────────────────
_HERE = Path(__file__).parent.resolve()
sys.path.insert(0, str(_HERE))

VAULT_DEFAULT = os.path.expanduser(os.environ.get("VAULT_BRAIN_VAULT", "~/Obsidian/Vault"))
SERVER_NAME = "vault-brain"
SERVER_VERSION = "1.0.0"

# ── Argparse (vor MCP-Start ausführen) ───────────────────────────────────────
def _parse_args():
    ap = argparse.ArgumentParser(description="vault-brain MCP server")
    ap.add_argument(
        "--vault",
        default=os.environ.get("VAULT_BRAIN_VAULT", VAULT_DEFAULT),
        help="Pfad zum Obsidian-Vault (überschreibt VAULT_BRAIN_VAULT env-var)",
    )
    # unbekannte Argumente ignorieren (MCP-Host kann extra flags schicken)
    args, _ = ap.parse_known_args()
    return args


# ── Lazy-Imports der lokalen Module ─────────────────────────────────────────
def _import_retrieve():
    from retrieve import build_index, bm25_scores, tokenize, read_file, best_snippets
    return build_index, bm25_scores, tokenize, read_file, best_snippets


def _import_sweep():
    """sweep.py ist optional — falls nicht vorhanden, graceful skip."""
    try:
        import sweep as _sweep_mod
        return _sweep_mod
    except ImportError:
        return None


def _import_graph():
    """graph.py-Funktionen direkt nutzen ohne CLI-Umweg."""
    try:
        import graph as _graph_mod
        return _graph_mod
    except ImportError:
        return None


# ── Tool-Implementierungen ───────────────────────────────────────────────────

def tool_vault_search(vault: str, query: str, top: int = 5) -> dict:
    """BM25-Retrieval über den Vault (retrieve.py)."""
    build_index, bm25_scores, tokenize, read_file, best_snippets = _import_retrieve()

    if not os.path.isdir(vault):
        return {"error": f"Vault nicht gefunden: {vault}"}

    docs = build_index(vault)
    qterms = list(dict.fromkeys(tokenize(query)))
    if not qterms:
        return {"error": "Leere Suchanfrage", "results": []}

    scores = bm25_scores(docs, qterms)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top]

    now = time.time()
    results = []
    for rel, score in ranked:
        d = docs[rel]
        mtime = d["mtime"]
        age_days = int((now - mtime) // 86400)
        abspath = os.path.join(vault, rel)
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

    return {
        "query": query,
        "query_terms": qterms,
        "vault": vault,
        "total_docs": len(docs),
        "matched": len(scores),
        "results": results,
    }


def tool_vault_hybrid(vault: str, query: str, top: int = 5) -> dict:
    """RRF-Fusion via sweep.py. Fallback auf BM25 wenn sweep.py fehlt."""
    sweep_mod = _import_sweep()
    if sweep_mod is None:
        # Fallback: normales BM25
        result = tool_vault_search(vault, query, top)
        result["_note"] = "sweep.py nicht gefunden — BM25-Fallback"
        return result

    if not os.path.isdir(vault):
        return {"error": f"Vault nicht gefunden: {vault}"}

    # sweep.py hat sweep() + format_results() als direkte API
    try:
        docs, angles, angle_results, rrf_scores, sorted_docs = sweep_mod.sweep(
            vault, query, also_terms=[], top_n=top
        )
        return sweep_mod.format_results(
            vault, query, [], docs, angles, angle_results, rrf_scores, sorted_docs
        )
    except Exception as e:
        # Letzter Fallback: BM25
        result = tool_vault_search(vault, query, top)
        result["_note"] = f"sweep() Fehler ({e}) — BM25-Fallback"
        return result


def tool_vault_graph(vault: str, node: str) -> dict:
    """Nachbarn eines Knotens im Wissens-Graphen (graph.py)."""
    graph_mod = _import_graph()
    if graph_mod is None:
        return {"error": "graph.py nicht importierbar"}

    graph_json = _HERE / "graph.json"
    if not graph_json.exists():
        # Versuch, den Graphen zu bauen
        try:
            vault_path = Path(vault)
            if vault_path.is_dir():
                g = graph_mod.build_graph(vault_path)
                with graph_json.open("w", encoding="utf-8") as f:
                    json.dump(g, f, ensure_ascii=False)
            else:
                return {"error": f"Vault nicht gefunden: {vault}"}
        except Exception as e:
            return {"error": f"Graph konnte nicht gebaut werden: {e}"}

    try:
        with graph_json.open(encoding="utf-8") as f:
            graph = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return {"error": f"graph.json konnte nicht geladen werden: {e}"}

    outgoing = graph.get(node, [])
    incoming = [
        {"source": src, "type": e["type"]}
        for src, edges in graph.items()
        if src != node
        for e in edges
        if e["target"] == node
    ]

    return {
        "node": node,
        "outgoing": outgoing,
        "incoming": incoming,
        "total_edges": len(outgoing) + len(incoming),
    }


def tool_vault_brain_status(vault: str) -> dict:
    """Index-Statistik und Server-Info."""
    try:
        build_index, *_ = _import_retrieve()
        docs = build_index(vault) if os.path.isdir(vault) else {}
        doc_count = len(docs)
        stale_count = sum(
            1 for d in docs.values()
            if (time.time() - d["mtime"]) > 45 * 86400
        )
    except Exception as e:
        doc_count = -1
        stale_count = -1
        vault_error = str(e)
    else:
        vault_error = None

    graph_json = _HERE / "graph.json"
    sweep_available = (_HERE / "sweep.py").exists()

    status = {
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "vault": vault,
        "vault_exists": os.path.isdir(vault),
        "doc_count": doc_count,
        "stale_docs": stale_count,
        "graph_built": graph_json.exists(),
        "sweep_available": sweep_available,
        "tools": ["vault_search", "vault_hybrid", "vault_graph", "vault_brain_status"],
    }
    if vault_error:
        status["vault_error"] = vault_error
    return status


# ── TOOL-DISPATCH (shared zwischen FastMCP und JSON-RPC-Fallback) ────────────

def dispatch_tool(name: str, args: dict, vault: str) -> dict:
    """Zentraler Dispatcher für alle Tools."""
    if name == "vault_search":
        query = args.get("query", "")
        top = int(args.get("top", 5))
        return tool_vault_search(vault, query, top)
    elif name == "vault_hybrid":
        query = args.get("query", "")
        top = int(args.get("top", 5))
        return tool_vault_hybrid(vault, query, top)
    elif name == "vault_graph":
        node = args.get("node", "")
        return tool_vault_graph(vault, node)
    elif name == "vault_brain_status":
        return tool_vault_brain_status(vault)
    else:
        return {"error": f"Unbekanntes Tool: {name}"}


# ── TOOL-DEFINITIONEN ────────────────────────────────────────────────────────

TOOL_DEFS = [
    {
        "name": "vault_search",
        "description": (
            "BM25-Keyword-Suche über den Vault. "
            "Gibt die Top-N relevantesten Notizen zurück mit relpath, title, score, "
            "modified, stale, snippets. Ideal für präzise Stichwort-Fragen."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Suchanfrage / Stichworte"},
                "top": {"type": "integer", "description": "Anzahl Top-Treffer (default 5)", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "vault_hybrid",
        "description": (
            "Multi-Angle-Retrieval mit Reciprocal Rank Fusion (RRF) über den Vault. "
            "Robuster als vault_search bei umgangssprachlichen oder vagen Fragen. "
            "Fällt auf BM25 zurück wenn sweep.py nicht verfügbar ist."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Suchanfrage (kann umgangssprachlich sein)"},
                "top": {"type": "integer", "description": "Anzahl Top-Treffer (default 5)", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "vault_graph",
        "description": (
            "Gibt alle direkten Nachbarn eines Knotens im Wissens-Graphen zurück. "
            "Nützlich für relationale Fragen: 'wer hängt mit X zusammen?', "
            "'welche Projekte sind verbunden?'. Baut graph.json automatisch wenn nötig."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Knoten-Name (Notiz-Titel ohne .md)"},
            },
            "required": ["node"],
        },
    },
    {
        "name": "vault_brain_status",
        "description": (
            "Gibt Status-Info zum vault-brain-Server zurück: "
            "Vault-Pfad, Anzahl indexierter Notizen, veraltete Notizen, "
            "Graph-Status, verfügbare Tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


# ══════════════════════════════════════════════════════════════════════════════
# BACKEND A: FastMCP (wenn `mcp` installiert)
# ══════════════════════════════════════════════════════════════════════════════

def run_fastmcp(vault: str):
    """Server mit FastMCP (mcp-Package)."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(SERVER_NAME)

    @mcp.tool()
    def vault_search(query: str, top: int = 5) -> str:
        """BM25-Keyword-Suche über den Vault.
        Gibt Top-N Notizen zurück mit relpath, title, score, modified, stale, snippets."""
        result = tool_vault_search(vault, query, top)
        return json.dumps(result, ensure_ascii=False, indent=2)

    @mcp.tool()
    def vault_hybrid(query: str, top: int = 5) -> str:
        """Multi-Angle-Retrieval mit RRF-Fusion (sweep.py). Fällt auf BM25 zurück wenn sweep.py fehlt."""
        result = tool_vault_hybrid(vault, query, top)
        return json.dumps(result, ensure_ascii=False, indent=2)

    @mcp.tool()
    def vault_graph(node: str) -> str:
        """Nachbarn eines Knotens im Wissens-Graphen. Nützlich für relationale Fragen."""
        result = tool_vault_graph(vault, node)
        return json.dumps(result, ensure_ascii=False, indent=2)

    @mcp.tool()
    def vault_brain_status() -> str:
        """Server-Status: Vault-Info, Index-Größe, verfügbare Features."""
        result = tool_vault_brain_status(vault)
        return json.dumps(result, ensure_ascii=False, indent=2)

    print(f"[vault-brain] FastMCP server starting, vault={vault}", file=sys.stderr)
    mcp.run(transport="stdio")


# ══════════════════════════════════════════════════════════════════════════════
# BACKEND B: Minimaler stdio-JSON-RPC 2.0 (reines stdlib, kein pip)
# ══════════════════════════════════════════════════════════════════════════════

def _jsonrpc_response(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _jsonrpc_error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _send(obj):
    line = json.dumps(obj, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def run_jsonrpc_fallback(vault: str):
    """Minimaler JSON-RPC 2.0 Server über stdin/stdout (reines stdlib)."""
    print(f"[vault-brain] stdlib JSON-RPC fallback starting, vault={vault}", file=sys.stderr)

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as e:
            _send(_jsonrpc_error(None, -32700, f"Parse error: {e}"))
            continue

        id_ = req.get("id")
        method = req.get("method", "")
        params = req.get("params", {})

        try:
            if method == "initialize":
                _send(_jsonrpc_response(id_, {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "capabilities": {"tools": {}},
                }))

            elif method == "initialized":
                # Notification — no response
                pass

            elif method == "tools/list":
                _send(_jsonrpc_response(id_, {"tools": TOOL_DEFS}))

            elif method == "tools/call":
                name = params.get("name", "")
                args = params.get("arguments", {})
                try:
                    result = dispatch_tool(name, args, vault)
                    text = json.dumps(result, ensure_ascii=False, indent=2)
                    _send(_jsonrpc_response(id_, {
                        "content": [{"type": "text", "text": text}],
                        "isError": "error" in result,
                    }))
                except Exception as e:
                    _send(_jsonrpc_response(id_, {
                        "content": [{"type": "text", "text": f"Tool error: {e}\n{traceback.format_exc()}"}],
                        "isError": True,
                    }))

            elif method == "ping":
                _send(_jsonrpc_response(id_, {}))

            else:
                if id_ is not None:  # Notifications don't get responses
                    _send(_jsonrpc_error(id_, -32601, f"Method not found: {method}"))

        except Exception as e:
            _send(_jsonrpc_error(id_, -32603, f"Internal error: {e}"))


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    args = _parse_args()
    vault = args.vault

    # FastMCP bevorzugt, stdlib-Fallback wenn Import scheitert
    try:
        from mcp.server.fastmcp import FastMCP  # noqa: F401
        run_fastmcp(vault)
    except ImportError:
        print(
            "[vault-brain] mcp-Paket nicht gefunden — stdlib JSON-RPC Fallback aktiv.\n"
            "  Tipp: pip install mcp  für bessere Kompatibilität.",
            file=sys.stderr,
        )
        run_jsonrpc_fallback(vault)


if __name__ == "__main__":
    main()
