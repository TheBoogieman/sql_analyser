#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""
sql-lineage_v4.py (v4.1 — Tableau/Teradata pre-clean + recursion fix)

Adds:
- Pre-cleaner for Tableau Teradata SQL:
  * Moves QUALIFY lines that appear before FROM to the end of the SELECT.
  * Strips leading '#' from identifiers (e.g., #TEMP -> TEMP).
- Fixes accidental recursive redefinition of build_table_declarations.
- All prior features (batch, template CSV, PATHS CSV, Mermaid) preserved.

"""

from __future__ import annotations
import argparse
import csv
import json
import re
import sys
import textwrap
from pathlib import Path
from typing import Dict, List, Tuple, Optional

import sqlglot as sg
from sqlglot import exp, transforms
from sqlglot.errors import ParseError
from sqlglot.optimizer.eliminate_subqueries import eliminate_subqueries
from sqlglot.optimizer import qualify as qual
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.lineage import lineage as sg_lineage

__version__ = "4.1.0-teradata-tableau-preclean"

# ----------------------------
# Pre-clean Tableau Teradata SQL
# ----------------------------
_RE_HASH_IDENT = re.compile(r'(?<!\w)#([A-Za-z_][A-Za-z0-9_]*)')
_RE_LINE_IS_COMMENT = re.compile(r'^\s*--')
_RE_SELECT = re.compile(r'^\s*select\b', re.IGNORECASE)
_RE_FROM = re.compile(r'^\s*from\b', re.IGNORECASE)
_RE_QUALIFY = re.compile(r'^\s*qualify\b', re.IGNORECASE)

def preclean_tableau_teradata_sql(text: str) -> str:
    """
    Heuristic pre-clean to repair typical Tableau Teradata patterns:
      - QUALIFY appearing before FROM within the SELECT.
      - SQL Server-style '#' temporary tables.

    Algorithm (line-oriented, conservative):
      - Normalize line endings.
      - Strip leading '#' from identifiers on non-comment lines.
      - While inside a SELECT block, stash QUALIFY lines until we've seen FROM.
        If a QUALIFY is seen before FROM, we remove it from there and later
        inject it just before the end of the current SELECT block (before ')').
    """
    # Normalize line endings
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')

    out: List[Optional[str]] = []
    pending_qualify: List[str] = []
    in_select = False
    seen_from = False
    paren_depth = 0

    # We consider a SELECT block to end when paren_depth returns to 0 and we
    # see a line with a closing ')' that matches the CREATE ... AS ( SELECT ... ) pattern,
    # or when we hit a semicolon if there are no parentheses (rare here).
    for idx, raw_line in enumerate(lines):
        line = raw_line

        # Replace '#IDENT' with 'IDENT' outside of comments.
        if not _RE_LINE_IS_COMMENT.match(line):
            line = _RE_HASH_IDENT.sub(r'\1', line)

        # Track parentheses depth
        open_count = line.count('(')
        close_count = line.count(')')

        # Detect (re-)start of a SELECT
        if not in_select and _RE_SELECT.search(line):
            in_select = True
            seen_from = False
            pending_qualify = []

        # Inside current SELECT: capture QUALIFY lines that appear before FROM
        skip_line = False
        if in_select:
            if _RE_FROM.search(line):
                seen_from = True
            if not seen_from and _RE_QUALIFY.search(line):
                # Stash and skip for now (to be re-inserted at end of this SELECT)
                pending_qualify.append(line.strip())
                skip_line = True

        # Emit current line unless it was a stashed QUALIFY
        if not skip_line:
            out.append(line)
        else:
            out.append(None)  # keep position for easier relative insert logic
        # Update depth *after* we appended (to decide where to inject)
        paren_depth += open_count - close_count

        # End of SELECT block? (closing parenthesis brings depth back to 0)
        # We also catch simple SELECT ... ; cases as a fallback.
        end_of_select = False
        if in_select:
            if paren_depth == 0 and close_count:
                end_of_select = True
            elif ';' in line and not pending_qualify and seen_from:
                end_of_select = True

        if end_of_select:
            if pending_qualify:
                # Insert pending QUALIFY lines just before the most recent non-None line
                # which likely is the ')' ending the AS (SELECT ...).
                # Find insertion index: last real line index in 'out'
                insert_at = len(out)
                # Back up over trailing None placeholders
                while insert_at > 0 and out[insert_at - 1] is None:
                    insert_at -= 1
                # Inject pending QUALIFY before the last emitted line (ideally the ')')
                for q in pending_qualify:
                    out.insert(insert_at - 1 if insert_at > 0 else 0, q)
                    insert_at += 1
                pending_qualify = []
            in_select = False
            seen_from = False

    # Rebuild, dropping None placeholders
    return '\n'.join([l for l in out if l is not None])

# ----------------------------
# File I/O utilities
# ----------------------------
def read_text_file(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")

def load_schema_json(path: Optional[str] = None) -> Dict:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Schema file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8-sig"))

def load_business_meta_json(path: Optional[str] = None) -> Dict:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Business meta JSON not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        raise ValueError(f"Failed to parse business meta JSON: {p}: {e}")

# ----------------------------
# AST helpers / transforms
# ----------------------------
def summarize_expression(expr: exp.Expression, dialect: str) -> str:
    stmt_type = type(expr).__name__
    tables = sorted({t.sql(dialect=dialect) for t in expr.find_all(exp.Table)})
    cte_names: List[str] = []
    with_ = expr.args.get("with")
    if with_ and getattr(with_, "expressions", None):
        for cte in with_.expressions:
            cte_names.append(str(cte.alias))
    return "\n" \
        + f"- Statement: {stmt_type}\n" \
        + f"  Tables: {', '.join(tables) if tables else '(none)'}\n" \
        + f"  CTEs: {', '.join(cte_names) if cte_names else '(none)'}"

def hoist_to_ctes(expr: exp.Expression) -> exp.Expression:
    expr2 = eliminate_subqueries(expr)
    expr3 = transforms.move_ctes_to_top_level(expr2)
    return expr3

def qualify_for_lineage(expr: exp.Expression, dialect: str, schema: Optional[Dict] = None) -> exp.Expression:
    return qual.qualify(
        expr,
        dialect=dialect,
        schema=schema or {},
        validate_qualify_columns=False,
        infer_schema=True,
        expand_stars=True,
        quote_identifiers=True,
        identify=True,
    )

# ----------------------------
# Declarations resolver
# ----------------------------
def build_table_declarations(expr: exp.Expression, dialect: str) -> Dict[str, str]:
    """
    Map alias or base-table -> literal declaration:
      - alias -> "BASE AS ALIAS"
      - base  -> "BASE"
    Keys are lowercase to simplify lookups.
    """
    decl: Dict[str, str] = {}
    for t in expr.find_all(exp.Table):
        base = t.this.sql(dialect=dialect)
        alias = t.args.get("alias")
        if alias and getattr(alias, "this", None):
            alias_name = getattr(alias.this, "this", None) or alias.sql(dialect=dialect)
            declared = f"{base} AS {alias_name}"
            decl[str(alias_name).lower()] = declared
        decl[base.lower()] = base
    return decl
# ----------------------------
# Column-level mapping
# ----------------------------
def column_lineage_mapping(
    expr: exp.Expression, dialect: str, schema: Optional[Dict] = None, include_raw: bool = False
) -> Tuple[Dict[str, List[Dict[str, str]]], Optional[List[Dict]]]:
    qualified = qualify_for_lineage(expr.copy(), dialect, schema)
    scope = build_scope(qualified)
    mapping: Dict[str, List[Dict[str, str]]] = {}
    raw_edges: List[Dict] = []
    for out_name in qualified.named_selects:
        node = sg_lineage(column=out_name, sql=qualified, scope=scope, trim_selects=False, dialect=dialect)
        sources: List[Dict[str, str]] = []
        for n in node.walk():
            if n.downstream:
                continue
            table_expr = n.expression.find(exp.Table)
            col_name = exp.to_column(n.name).name
            if table_expr:
                base = table_expr.this.sql(dialect=dialect)
                alias = table_expr.args.get("alias")
                if alias and getattr(alias, "this", None):
                    alias_name = getattr(alias.this, "this", None) or alias.sql(dialect=dialect)
                    declared = f"{base} AS {alias_name}"
                else:
                    declared = base
                sources.append({"table": table_expr.sql(dialect=dialect), "column": col_name, "declared": declared})
            else:
                sources.append({"table": "(none)", "column": col_name, "declared": "(none)"})
        # de-dupe preserving order
        seen = set()
        uniq: List[Dict[str, str]] = []
        for s in sources:
            key = (s["table"], s["column"], s.get("declared", ""))
            if key not in seen:
                seen.add(key)
                uniq.append(s)
        mapping[out_name] = uniq

        if include_raw:
            for n in node.walk():
                raw_edges.append(
                    {
                        "node_id": id(n),
                        "name": n.name,
                        "expr": n.expression.sql(dialect=dialect, pretty=True),
                        "table": (n.expression.find(exp.Table).sql(dialect=dialect) if n.expression.find(exp.Table) else None),
                        "downstream_ids": [id(d) for d in n.downstream],
                    }
                )
    return mapping, (raw_edges if include_raw else None)

# ----------------------------
# PATHS (subq/CTE/main)
# ----------------------------
def index_scope_names(root: Scope) -> Dict[exp.Select, str]:
    index: Dict[exp.Select, str] = {}
    if isinstance(root.expression, exp.Select):
        index[root.expression] = "mainq"
    for sc in root.traverse():
        sel = sc.expression
        if not isinstance(sel, exp.Select): continue
        if sel in index: continue
        alias_name: Optional[str] = None
        if sc.parent is not None:
            for name, source in sc.parent.sources.items():
                if source is sc:
                    alias_name = name
                    break
        if alias_name is None and getattr(sel, "parent", None) is not None:
            parent = sel.parent
            alias_name = getattr(parent, "alias", None) or getattr(parent, "name", None)
        if hasattr(alias_name, "name"):
            alias_name = alias_name.name
        elif hasattr(alias_name, "this"):
            alias_name = getattr(alias_name, "this", None)
        index[sel] = alias_name or ("mainq" if sc is root else "subq")
    return index

def enumerate_paths_root_to_leaves(node) -> List[List]:
    if not node.downstream:
        return [[node]]
    paths: List[List] = []
    for d in node.downstream:
        for p in enumerate_paths_root_to_leaves(d):
            paths.append([node] + p)
    return paths

def label_node(node, scope_name_index: Dict[exp.Select, str], root: Scope, dialect: str) -> str:
    col = exp.to_column(node.name).name
    table_expr = node.expression.find(exp.Table)
    if table_expr:
        alias = table_expr.args.get("alias")
        if alias and getattr(alias, "this", None):
            alias_name = getattr(alias.this, "this", None) or str(alias)
            return f"{alias_name}.{col}"
        base_name = table_expr.this.sql(dialect=dialect)
        return f"{base_name}.{col}"
    src_select = getattr(node, "source", None)
    scope_name = scope_name_index.get(src_select) if isinstance(src_select, exp.Select) else None
    if not scope_name:
        scope_name = "mainq"
    return f"{scope_name}.{col}"

def column_lineage_paths(expr: exp.Expression, dialect: str, schema: Optional[Dict] = None) -> Dict[str, List[List[str]]]:
    qualified = qualify_for_lineage(expr.copy(), dialect, schema)
    root = build_scope(qualified)
    scope_name_idx = index_scope_names(root)
    result: Dict[str, List[List[str]]] = {}
    for out_name in qualified.named_selects:
        node = sg_lineage(column=out_name, sql=qualified, scope=root, trim_selects=False, dialect=dialect)
        raw_paths = enumerate_paths_root_to_leaves(node)
        chains: List[List[str]] = []
        for p in raw_paths:
            labels = [label_node(n, scope_name_idx, root, dialect) for n in p]
            if labels and labels[0].startswith("mainq."):
                labels = list(reversed(labels))
            # collapse immediate duplicates
            deduped: List[str] = []
            for lb in labels:
                if not deduped or deduped[-1] != lb:
                    deduped.append(lb)
            if not deduped[-1].startswith("mainq."):
                deduped.append(f"mainq.{out_name}")
            chains.append(deduped)
        # unique chains
        uniq: List[List[str]] = []
        seen = set()
        for c in chains:
            key = tuple(c)
            if key not in seen:
                seen.add(key)
                uniq.append(c)
        result[out_name] = uniq
    return result

# ----------------------------
# Mermaid
# ----------------------------
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]")

def _node_id(label: str, counter: Dict[str, int]) -> str:
    base = _SANITIZE_RE.sub("_", label)
    if base not in counter:
        counter[base] = 1
        return base
    counter[base] += 1
    return f"{base}_{counter[base]}"

def _escape_label(label: str) -> str:
    return label.replace("\\", "\\\\").replace("\"", "\\\"")

def _append_mermaid_edges(lines: List[str], chains: List[List[str]]) -> None:
    id_counter: Dict[str, int] = {}
    edge_set = set()
    name_to_id: Dict[str, str] = {}
    def get_id(label: str) -> str:
        if label not in name_to_id:
            name_to_id[label] = _node_id(label, id_counter)
        return name_to_id[label]
    for chain in chains:
        for a, b in zip(chain, chain[1:]):
            a_id = get_id(a)
            b_id = get_id(b)
            edge_key = (a_id, b_id)
            if edge_key in edge_set:
                continue
            edge_set.add(edge_key)
            lines.append(f'  {a_id}["{_escape_label(a)}"] --> {b_id}["{_escape_label(b)}"]')

def paths_to_mermaid_per_column(paths: Dict[str, List[List[str]]]) -> str:
    lines: List[str] = []
    lines.append("%%{init: {'theme': 'neutral'}}%%")
    for out_col, chains in paths.items():
        lines.append(f"\n%% {out_col}")
        lines.append("flowchart LR")
        _append_mermaid_edges(lines, chains)
    return "\n".join(lines)

def paths_to_mermaid_combined(paths: Dict[str, List[List[str]]]) -> str:
    lines: List[str] = []
    lines.append("%%{init: {'theme': 'neutral'}}%%")
    lines.append("flowchart LR")
    all_chains: List[List[str]] = []
    for _, chains in paths.items():
        all_chains.extend(chains)
    _append_mermaid_edges(lines, all_chains)
    return "\n".join(lines)

def paths_to_mermaid_per_table(paths: Dict[str, List[List[str]]], expr: Optional[exp.Expression], dialect: Optional[str]) -> str:
    lines: List[str] = []
    lines.append("%%{init: {'theme': 'neutral'}}%%")
    decl_map: Dict[str, str] = {}
    if expr is not None and dialect is not None:
        decl_map = build_table_declarations(expr, dialect)
    grouped: Dict[str, List[List[str]]] = {}
    for _, chains in paths.items():
        for chain in chains:
            if not chain:
                continue
            leaf_left = chain[0].split(".", 1)[0]
            group_key = decl_map.get(leaf_left.lower(), "(none)")
            grouped.setdefault(group_key, []).append(chain)
    keys = sorted([k for k in grouped.keys() if k != "(none)"]) + (["(none)"] if "(none)" in grouped else [])
    for k in keys:
        lines.append(f"\n%% {k}")
        lines.append("flowchart LR")
        _append_mermaid_edges(lines, grouped[k])
    return "\n".join(lines)

def write_paths_mermaid_out(path: str, paths: Dict[str, List[List[str]]], mode: str = "per-column",
                            expr: Optional[exp.Expression] = None, dialect: Optional[str] = None) -> None:
    if mode == "per-column":
        mermaid = paths_to_mermaid_per_column(paths)
    elif mode == "combined":
        mermaid = paths_to_mermaid_combined(paths)
    elif mode == "per-table":
        mermaid = paths_to_mermaid_per_table(paths, expr=expr, dialect=dialect)
    else:
        raise ValueError(f"Unknown Mermaid mode: {mode}")
    p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    text = "```mermaid\n" + mermaid + "\n```" if p.suffix.lower() in (".md", ".markdown") else mermaid
    p.write_text(text, encoding="utf-8")
    print(f"Wrote Mermaid diagram: {p} (mode={mode})")

# ----------------------------
# PATHS CSV writer
# ----------------------------
def write_paths_csv_out(path: str, paths: Dict[str, List[List[str]]], expr: Optional[exp.Expression] = None,
                        dialect: Optional[str] = None, fmt: str = "extended") -> None:
    p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    decl_map: Dict[str, str] = {}
    if fmt == "extended" and expr is not None and dialect is not None:
        decl_map = build_table_declarations(expr, dialect)
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if fmt == "extended":
            w.writerow(["output_column", "path", "leaf_source_declared"])
        else:
            w.writerow(["output_column", "path"])
        for out_col, chains in paths.items():
            for chain in chains:
                path_str = " -> ".join(chain)
                if fmt == "extended":
                    leaf_declared = ""
                    if chain:
                        left_id = chain[0].split(".", 1)[0]
                        leaf_declared = decl_map.get(left_id.lower(), "")
                    w.writerow([out_col, path_str, leaf_declared])
                else:
                    w.writerow([out_col, path_str])
    print(f"Wrote lineage PATHS CSV: {p} (format={fmt})")

# ----------------------------
# Core parse / transform
# ----------------------------
def process_sql(sql_text: str, read_dialect: str, write_dialect: Optional[str], to_cte: bool, pretty: bool
               ) -> Tuple[List[str], List[str]]:
    exprs = sg.parse(sql_text, read=read_dialect)
    rendered: List[str] = []
    summaries: List[str] = []
    for expr in exprs:
        transformed = hoist_to_ctes(expr) if to_cte else expr
        out_sql = transformed.sql(dialect=write_dialect or read_dialect, pretty=pretty)
        rendered.append(out_sql)
        summaries.append(summarize_expression(transformed, dialect=write_dialect or read_dialect))
    return rendered, summaries

# ----------------------------
# TEMPLATE CSV helpers
# ----------------------------
def _get_main_select(qualified: exp.Expression) -> Optional[exp.Select]:
    root = build_scope(qualified)
    if isinstance(root.expression, exp.Select):
        return root.expression
    for s in qualified.find_all(exp.Select):
        return s
    return None

def select_item_index(qualified: exp.Expression, dialect: str) -> Dict[str, exp.Expression]:
    sel = _get_main_select(qualified)
    if sel is None or not getattr(sel, "expressions", None):
        return {}
    names = list(qualified.named_selects)
    exprs = list(sel.expressions)
    out: Dict[str, exp.Expression] = {}
    if len(names) == len(exprs):
        for n, e in zip(names, exprs):
            out[n] = e
        return out
    for e in exprs:
        name = None
        if isinstance(e, exp.Alias) and getattr(e, "alias", None):
            name = str(e.alias)
        else:
            try:
                name = e.output_name
            except Exception:
                pass
        if not name:
            txt = e.sql(dialect=dialect)
            m = re.search(r"\s+AS\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", txt, flags=re.I)
            if m:
                name = m.group(1)
        if name:
            out[name] = e
    return out

def _base_of_alias(e: exp.Expression) -> exp.Expression:
    return e.this if isinstance(e, exp.Alias) else e

def is_direct_projection(e: exp.Expression) -> bool:
    return isinstance(_base_of_alias(e), exp.Column)

def _render_query_path(chain: List[str]) -> str:
    return " -> ".join(s.upper() for s in chain)

def _split_declared_schema_table(declared: str) -> Tuple[str, str]:
    if not declared or declared == "(none)":
        return "", ""
    left = declared.split(" AS ", 1)[0].strip()
    if "." in left:
        schema, table = left.split(".", 1)
        return schema.strip('"'), table.strip('"')
    return "", left.strip('"')

def _leaf_from_chain(chain: List[str]) -> Tuple[str, str]:
    if not chain:
        return "", ""
    left = chain[0]
    parts = left.split(".", 2)
    if len(parts) == 2:
        return parts[0], parts[1]
    if len(parts) >= 3:
        return f"{parts[0]}.{parts[1]}", parts[2]
    return "", ""

def _choose_chains(chains: List[List[str]], mode: str) -> List[List[str]]:
    if not chains:
        return []
    if mode == "one-row":
        chains_sorted = sorted(chains, key=lambda c: len(c))
        return [chains_sorted[0]]
    return list(chains)

def _business_overlay(col: str, meta: Dict) -> Tuple[str, str, str]:
    default = (meta.get("default") or {})
    overrides = (meta.get("overrides") or {})
    o = overrides.get(col) or {}
    desc = o.get("Business Description", default.get("Business Description", ""))
    filt = o.get("Column Filter", default.get("Column Filter", ""))
    comm = o.get("Comments", default.get("Comments", ""))
    return desc, filt, comm

def write_template_csv_out(path: str, expr: exp.Expression, dialect: str, schema: Optional[Dict],
                           query_name: str, business_meta: Optional[Dict], multi_source_mode: str,
                           schema_default: Optional[str]) -> None:
    qualified = qualify_for_lineage(expr.copy(), dialect, schema)
    sel_index = select_item_index(qualified, dialect)
    paths = column_lineage_paths(expr=expr, dialect=dialect, schema=schema)
    decl_map = build_table_declarations(qualified, dialect)
    p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Query Name", "Report Output Column", "Business Description", "Query Path",
                    "Direct or Derived?", "Transformation Logic", "Column Filter",
                    "Schema Name", "Source Table", "Source Column(s)", "Comments"])
        for out_name in qualified.named_selects:
            expr_node = sel_index.get(out_name) or sel_index.get(str(out_name))
            if expr_node is None:
                w.writerow([query_name, out_name, "", "", "Derived", "", "", "", "", "",
                            f"WARNING: projection not located for {out_name}"])
                continue
            derived_flag = "Direct" if is_direct_projection(expr_node) else "Derived"
            logic_sql = expr_node.sql(dialect=dialect, pretty=True)
            col_paths = paths.get(out_name, [])
            chains = _choose_chains(col_paths, multi_source_mode)
            desc, filt, comm = _business_overlay(out_name, business_meta or {})
            if not chains:
                w.writerow([query_name, out_name, desc, "", derived_flag, logic_sql, filt, "", "", "", comm])
                continue
            if multi_source_mode == "aggregate":
                tables_to_cols: Dict[Tuple[str, str], List[str]] = {}
                qp_display = _render_query_path(chains[0])
                for chain in chains:
                    leaf_id, leaf_col = _leaf_from_chain(chain)
                    declared = decl_map.get(leaf_id.lower(), "")
                    schema_name, table_name = _split_declared_schema_table(declared)
                    if not schema_name and schema_default:
                        schema_name = schema_default
                    if leaf_col:
                        tables_to_cols.setdefault((schema_name, table_name), []).append(leaf_col)
                for (schema_name, table_name), cols in list(tables_to_cols.items())[:1]:
                    base_cols = sorted(set(cols))
                    extra_tables = list(tables_to_cols.items())[1:]
                    if extra_tables:
                        extras = [f"{s2}.{t2}: {', '.join(sorted(set(c2)))}".strip(".") for (s2, t2), c2 in extra_tables]
                        extra_comment = (comm + (" " if comm else "") + "Additional sources: " + "; ".join(extras)).strip()
                    else:
                        extra_comment = comm
                    w.writerow([query_name, out_name, desc, qp_display, derived_flag, logic_sql, filt,
                                schema_name, table_name, ", ".join(base_cols), extra_comment])
            else:
                for chain in chains:
                    qp = _render_query_path(chain)
                    leaf_id, leaf_col = _leaf_from_chain(chain)
                    declared = decl_map.get(leaf_id.lower(), "")
                    schema_name, table_name = _split_declared_schema_table(declared)
                    if not schema_name and schema_default:
                        schema_name = schema_default
                    w.writerow([query_name, out_name, desc, qp, derived_flag, logic_sql, filt,
                                schema_name, table_name, leaf_col, comm])
    print(f"Wrote template CSV: {p}")

# ----------------------------
# CLI
# ----------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Parse/transform SQL with sqlglot; compute lineage mapping, PATHS, Mermaid, and CSV (single file or batch)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            r"""
Examples:

# Batch: TEMPLATE CSV (per-source)
python sql-lineage_v4.py --batch-dir ./f --read teradata ^
  --batch-output-type template --batch-out-dir ./out --multi-source-mode per-source --schema-default LUV_ALL

# Batch: PATHS CSV (extended) + Mermaid per-table
python sql-lineage_v4.py --batch-dir ./f --read teradata ^
  --paths-csv-format extended --batch-output-type paths --batch-mermaid --batch-mermaid-mode per-table --batch-out-dir ./out
"""
        ),
    )
    # Single-file flags
    parser.add_argument("--path", help=r"Path to a single SQL file")
    parser.add_argument("--read", required=True, choices=["snowflake", "teradata"], help="Input dialect")
    parser.add_argument("--write", choices=["snowflake", "teradata"], help="Output dialect (default = --read)")
    parser.add_argument("--to-cte", action="store_true", help="Hoist derived subqueries to CTEs")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print output")
    parser.add_argument("--print-ast", action="store_true", help="Print AST summary")
    parser.add_argument("--out", help="Write transformed SQL to file")

    # Mapping (single-file)
    parser.add_argument("--schema", help="Path to schema JSON for qualification (recommended)")
    parser.add_argument("--lineage", action="store_true", help="Compute column-level source mapping")
    parser.add_argument("--lineage-out", help="Write mapping to JSON/CSV file (infer by extension)")
    parser.add_argument("--lineage-raw", action="store_true", help="Include raw lineage nodes/edges in mapping JSON")

    # PATHS + Mermaid + CSV (single-file)
    parser.add_argument("--lineage-paths", action="store_true", help="Compute ordered step-wise lineage paths")
    parser.add_argument("--paths-out", help="Write lineage PATHS JSON")
    parser.add_argument("--paths-mermaid-out", help="Write Mermaid diagram (.mmd or .md)")
    parser.add_argument("--paths-mermaid-mode",
                        choices=["per-column", "combined", "per-table"], default="per-column")
    parser.add_argument("--paths-csv-out", help="Write lineage PATHS CSV")
    parser.add_argument("--paths-csv-format", choices=["legacy", "extended"], default="extended")

    # TEMPLATE CSV (single-file)
    parser.add_argument("--template-csv-out", help="Write TEMPLATE CSV (Prabhu format)")
    parser.add_argument("--query-name", help="Query Name for TEMPLATE CSV (default: SQL filename stem)")
    parser.add_argument("--business-meta", help="Business meta JSON for TEMPLATE CSV (optional)")
    parser.add_argument("--multi-source-mode", choices=["per-source", "one-row", "aggregate"], default="per-source")
    parser.add_argument("--schema-default", help="Default schema name if leaf tables are unqualified (optional)")

    # BATCH mode (defaults to PATHS CSVs)
    parser.add_argument("--batch-dir", help="Process all *.sql in this directory")
    parser.add_argument("--batch-recursive", action="store_true", help="Recurse into subdirectories")
    parser.add_argument("--batch-out-dir", help="Directory where lineage_<name>.csv/.mmd will be written (default = batch dir)")
    parser.add_argument("--batch-output-type", choices=["paths", "mapping", "template"], default="paths")

    # Batch Mermaid controls
    parser.add_argument("--batch-mermaid", action="store_true", help="Also write Mermaid per SQL in batch")
    parser.add_argument("--batch-mermaid-mode",
                        choices=["per-column", "combined", "per-table"], default="per-column")
    return parser

def write_lineage_out(path: str, mapping: Dict[str, List[Dict[str, str]]], raw_edges: Optional[List[Dict]]):
    p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    if p.suffix.lower() == ".csv":
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["output_column", "source_table", "source_column", "source_declared"])
            for out_col, sources in mapping.items():
                for s in sources:
                    w.writerow([out_col, s["table"], s["column"], s.get("declared", "")])
        print(f"Wrote lineage CSV: {p}")
    else:
        payload = {"mapping": mapping}
        if raw_edges is not None:
            payload["raw"] = raw_edges
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Wrote lineage JSON: {p}")

# ----------------------------
# BATCH helpers
# ----------------------------
def process_single_sql_file(sql_path: Path, read_dialect: str, write_dialect: Optional[str],
                            to_cte: bool, pretty: bool) -> Tuple[str, Optional[exp.Expression], str]:
    # Pre-clean
    sql_text_raw = read_text_file(sql_path)
    sql_text = preclean_tableau_teradata_sql(sql_text_raw)
    rendered, _ = process_sql(sql_text=sql_text, read_dialect=read_dialect,
                              write_dialect=write_dialect, to_cte=to_cte, pretty=pretty)
    if not rendered:
        return "", None, write_dialect or read_dialect
    last_sql = rendered[-1]
    dialect = write_dialect or read_dialect
    expr = sg.parse_one(last_sql, read=dialect)
    return last_sql, expr, dialect

def run_batch(args: argparse.Namespace) -> int:
    batch_dir = Path(args.batch_dir)
    if not batch_dir.exists() or not batch_dir.is_dir():
        print(f"Batch dir not found or not a directory: {batch_dir}", file=sys.stderr)
        return 2

    out_dir = Path(args.batch_out_dir) if args.batch_out_dir else batch_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    pattern = "**/*.sql" if args.batch_recursive else "*.sql"
    sql_files = sorted(batch_dir.glob(pattern))
    if not sql_files:
        print(f"No .sql files found in {batch_dir} (recursive={args.batch_recursive}).")
        return 0

    schema = load_schema_json(args.schema) if getattr(args, "schema", None) else {}
    business_meta = load_business_meta_json(args.business_meta) if getattr(args, "business_meta", None) else {}

    ok = 0; failed = 0
    for sql_path in sql_files:
        try:
            print(f"Processing: {sql_path}")
            _, expr, dialect = process_single_sql_file(sql_path=sql_path, read_dialect=args.read,
                                                       write_dialect=args.write, to_cte=args.to_cte, pretty=args.pretty)
            if expr is None:
                print(f"[Skip] No statements found in {sql_path}")
                continue

            csv_path = out_dir / f"lineage_{sql_path.stem}.csv"
            mmd_path = out_dir / f"lineage_{sql_path.stem}.mmd"

            if args.batch_output_type == "paths":
                paths = column_lineage_paths(expr=expr, dialect=dialect, schema=schema)
                write_paths_csv_out(str(csv_path), paths, expr=expr, dialect=dialect, fmt=args.paths_csv_format if hasattr(args, "paths_csv_format") else "extended")
                if args.batch_mermaid:
                    write_paths_mermaid_out(str(mmd_path), paths, mode=args.batch_mermaid_mode, expr=expr, dialect=dialect)

            elif args.batch_output_type == "mapping":
                mapping, _ = column_lineage_mapping(expr=expr, dialect=dialect, schema=schema, include_raw=False)
                write_lineage_out(str(csv_path), mapping, raw_edges=None)
                if args.batch_mermaid:
                    paths = column_lineage_paths(expr=expr, dialect=dialect, schema=schema)
                    write_paths_mermaid_out(str(mmd_path), paths, mode=args.batch_mermaid_mode, expr=expr, dialect=dialect)

            elif args.batch_output_type == "template":
                qname = args.query_name or sql_path.stem
                write_template_csv_out(path=str(csv_path), expr=expr, dialect=dialect, schema=schema,
                                       query_name=qname, business_meta=business_meta,
                                       multi_source_mode=args.multi_source_mode, schema_default=args.schema_default)
            else:
                raise ValueError(f"Unknown batch output type: {args.batch_output_type}")

            ok += 1
        except ParseError as e:
            failed += 1
            print(f"[Parse error] {sql_path}: {e}", file=sys.stderr)
        except Exception as e:
            failed += 1
            print(f"[Error] {sql_path}: {e}", file=sys.stderr)
    print(f"Batch complete. Success: {ok}, Failed: {failed}, Out: {out_dir}")
    return 0 if failed == 0 else 1

# ----------------------------
# Main
# ----------------------------
def main() -> int:
    args = build_arg_parser().parse_args()
    if args.batch_dir:
        return run_batch(args)

    if args.lineage_out and not args.lineage:
        args.lineage = True

    if not args.path:
        print("Either --path (single file) or --batch-dir must be provided.", file=sys.stderr)
        return 2

    sql_path = Path(args.path)
    if not sql_path.exists():
        print(f"File not found: {sql_path}", file=sys.stderr)
        return 2
    if sql_path.is_dir():
        print(f"--path points to a directory: {sql_path}. Use --batch-dir for folders.", file=sys.stderr)
        return 2

    try:
        # Pre-clean
        sql_text_raw = read_text_file(sql_path)
        sql_text = preclean_tableau_teradata_sql(sql_text_raw)

        rendered, summaries = process_sql(sql_text=sql_text, read_dialect=args.read,
                                          write_dialect=args.write, to_cte=args.to_cte, pretty=args.pretty)
        output_sql = ";\n\n".join(rendered).rstrip()
        if output_sql and not output_sql.endswith(";"):
            output_sql += ";"

        if args.out:
            p = Path(args.out); p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(output_sql + "\n", encoding="utf-8")
            print(f"Wrote: {args.out} ({len(rendered)} statement(s))")
        else:
            print(output_sql)

        if args.print_ast:
            print("\n-- AST summary --")
            for i, summary in enumerate(summaries, 1):
                print(f"[{i}]\n{summary}")

        if not rendered:
            print("No SQL statements to analyze.")
            return 0

        last_sql = rendered[-1]
        dialect = args.write or args.read
        expr = sg.parse_one(last_sql, read=dialect)

        schema = load_schema_json(args.schema) if getattr(args, "schema", None) else {}
        business_meta = load_business_meta_json(args.business_meta) if getattr(args, "business_meta", None) else {}

        # Mapping
        if args.lineage:
            mapping, raw_edges = column_lineage_mapping(expr=expr, dialect=dialect, schema=schema, include_raw=args.lineage_raw)
            print("\n-- Column Lineage Mapping --")
            print(json.dumps(mapping, indent=2))
            if args.lineage_out:
                write_lineage_out(args.lineage_out, mapping, raw_edges)

        # PATHS + Mermaid + CSV
        if args.lineage_paths or args.paths_mermaid_out or args.paths_csv_out or args.paths_out:
            paths = column_lineage_paths(expr=expr, dialect=dialect, schema=schema)
            if args.lineage_paths:
                print("\n-- Column Lineage PATHS (earliest -> latest) --")
                print(json.dumps(paths, indent=2))
            if args.paths_out:
                p = Path(args.paths_out); p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(paths, indent=2), encoding="utf-8")
                print(f"Wrote lineage PATHS JSON: {args.paths_out}")
            if args.paths_mermaid_out:
                write_paths_mermaid_out(args.paths_mermaid_out, paths, mode=args.paths_mermaid_mode, expr=expr, dialect=dialect)
            if args.paths_csv_out:
                write_paths_csv_out(args.paths_csv_out, paths, expr=expr, dialect=dialect, fmt=args.paths_csv_format)

        # TEMPLATE CSV
        if args.template_csv_out:
            qname = args.query_name or sql_path.stem
            write_template_csv_out(path=args.template_csv_out, expr=expr, dialect=dialect, schema=schema,
                                   query_name=qname, business_meta=business_meta,
                                   multi_source_mode=args.multi_source_mode, schema_default=args.schema_default)
        return 0

    except ParseError as e:
        print(f"Parse error: {e}", file=sys.stderr); return 1

if __name__ == "__main__":
    sys.exit(main())