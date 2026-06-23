#!/usr/bin/env python3
"""
vault-brain/graph.py — Typed-Link Knowledge-Graph-Extractor
Reine Python-stdlib, kein pip, kein LLM, kein API.

Extracts two kinds of edges from Obsidian markdown files:
  (a) plain [[Wikilink]]       → type "mentions"
  (b) "verb:: [[Target]]"      → type = verb  (works_at, attended, founded, …)
      "verb:: Plain Text"      → type = verb  (non-wikilink plain-text targets)

CLI:
  python3 graph.py --build                  # scan vault, write graph.json
  python3 graph.py --neighbors 'NodeName'   # show direct neighbours + edge types
  python3 graph.py --type works_at          # all edges of that type
  python3 graph.py --vault /path/to/vault --build   # override vault path
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# ── Default vault path ──────────────────────────────────────────────────────
VAULT_DEFAULT = Path(
    "~/Obsidian/Vault"
)

# ── Directories to skip ──────────────────────────────────────────────────────
SKIP_DIRS = {".obsidian", ".trash", "_Brain", "_Archive", "_Inactive"}

# ── Regex patterns ───────────────────────────────────────────────────────────
# Dataview inline field:  verb:: [[Target]]  or  verb:: Plain text value
# verb: one or more word-chars + underscores, no spaces
RE_DATAVIEW = re.compile(
    r"^(?:[-*>]\s*)?(?P<verb>[A-Za-z][A-Za-z0-9_]*)::[ \t]+"
    r"(?:\[\[(?P<wl_target>[^\]|#]+?)(?:\|[^\]]*)?\]\]|(?P<plain_target>[^\n\[\]]+?))\s*$",
    re.MULTILINE,
)

# Plain wikilink anywhere in text: [[Target]] or [[Target|alias]]
RE_WIKILINK = re.compile(r"\[\[([^\]|#]+?)(?:\|[^\]])?\]\]")

# ── Graph data structure ─────────────────────────────────────────────────────
# graph[node] = list of {target, type, source}
# "source" = same as the node key (redundant but handy for --type queries)
Graph = dict[str, list[dict[str, str]]]


def note_name(path: Path) -> str:
    """Return the canonical node name for a .md file (stem, no extension)."""
    return path.stem


def add_edge(graph: Graph, src: str, tgt: str, etype: str) -> None:
    """Add a directed edge src→tgt with given type (deduplicates)."""
    tgt = tgt.strip()
    if not tgt or tgt == src:
        return
    entry = {"target": tgt, "type": etype, "source": src}
    if entry not in graph.setdefault(src, []):
        graph[src].append(entry)


def extract_edges(path: Path, graph: Graph) -> None:
    """Parse one markdown file and add its edges to the graph."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return

    src = note_name(path)

    # ── Pass 1: Dataview typed links ─────────────────────────────────────
    dataview_wikilinks: set[str] = set()
    for m in RE_DATAVIEW.finditer(text):
        verb = m.group("verb").lower()
        wl = m.group("wl_target")
        plain = m.group("plain_target")
        if wl:
            wl = wl.strip()
            add_edge(graph, src, wl, verb)
            dataview_wikilinks.add(wl)
        elif plain:
            plain = plain.strip()
            if plain:
                add_edge(graph, src, plain, verb)

    # ── Pass 2: Plain [[Wikilinks]] not already captured as typed ────────
    for m in RE_WIKILINK.finditer(text):
        tgt = m.group(1).strip()
        if tgt and tgt not in dataview_wikilinks:
            add_edge(graph, src, tgt, "mentions")


def build_graph(vault: Path) -> Graph:
    """Walk vault, skip excluded dirs, extract edges from all .md files."""
    graph: Graph = {}
    for root, dirs, files in os.walk(vault):
        # Prune excluded directories in-place
        dirs[:] = [
            d for d in dirs
            if d not in SKIP_DIRS and not d.startswith(".")
        ]
        for fname in files:
            if fname.endswith(".md"):
                extract_edges(Path(root) / fname, graph)
    return graph


def graph_json_path(script_dir: Path) -> Path:
    return script_dir / "graph.json"


def load_graph(script_dir: Path) -> Graph:
    gp = graph_json_path(script_dir)
    if not gp.exists():
        print(
            f"[graph.py] graph.json not found at {gp}\n"
            "Run:  python3 graph.py --build  first.",
            file=sys.stderr,
        )
        sys.exit(1)
    with gp.open(encoding="utf-8") as f:
        return json.load(f)


# ── CLI commands ─────────────────────────────────────────────────────────────

def cmd_build(vault: Path, script_dir: Path) -> None:
    if not vault.exists():
        print(f"[graph.py] Vault not found: {vault}", file=sys.stderr)
        sys.exit(1)
    print(f"[graph.py] Scanning vault: {vault} …")
    graph = build_graph(vault)
    out = graph_json_path(script_dir)
    with out.open("w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, indent=2)
    edge_count = sum(len(v) for v in graph.values())
    print(
        f"[graph.py] Done. {len(graph)} source nodes, {edge_count} edges → {out}"
    )


def cmd_neighbors(node: str, script_dir: Path) -> None:
    graph = load_graph(script_dir)

    # Outgoing edges (node is source)
    outgoing = graph.get(node, [])

    # Incoming edges (node appears as target in other nodes)
    incoming: list[dict[str, str]] = []
    for src, edges in graph.items():
        if src == node:
            continue
        for e in edges:
            if e["target"] == node:
                incoming.append({"source": src, "type": e["type"]})

    if not outgoing and not incoming:
        print(f"[graph.py] Node '{node}' not found or has no edges.")
        return

    print(f"\n=== Neighbours of '{node}' ===\n")
    if outgoing:
        print("Outgoing (this node → others):")
        for e in outgoing:
            print(f"  --[{e['type']}]--> {e['target']}")
    if incoming:
        print("\nIncoming (others → this node):")
        for e in incoming:
            print(f"  {e['source']} --[{e['type']}]-->")
    print()


def cmd_type(edge_type: str, script_dir: Path) -> None:
    graph = load_graph(script_dir)
    edge_type = edge_type.lower()
    results: list[tuple[str, str]] = []
    for src, edges in graph.items():
        for e in edges:
            if e["type"] == edge_type:
                results.append((src, e["target"]))

    if not results:
        print(f"[graph.py] No edges of type '{edge_type}' found.")
        return

    print(f"\n=== All '{edge_type}' edges ({len(results)}) ===\n")
    for src, tgt in sorted(results):
        print(f"  {src}  --[{edge_type}]-->  {tgt}")
    print()


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Typed-link Knowledge-Graph for Obsidian vaults"
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=VAULT_DEFAULT,
        help="Path to the Obsidian vault (default: Vault)",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--build",
        action="store_true",
        help="Scan vault and write graph.json",
    )
    group.add_argument(
        "--neighbors",
        metavar="NODE",
        help="Show all neighbours of a node",
    )
    group.add_argument(
        "--type",
        metavar="EDGE_TYPE",
        dest="edge_type",
        help="List all edges of a given type",
    )

    args = parser.parse_args()
    script_dir = Path(__file__).parent.resolve()

    if args.build:
        cmd_build(args.vault, script_dir)
    elif args.neighbors:
        cmd_neighbors(args.neighbors, script_dir)
    elif args.edge_type:
        cmd_type(args.edge_type, script_dir)


if __name__ == "__main__":
    main()
