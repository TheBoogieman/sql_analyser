#!/usr/bin/env python3
"""
Excel export with three sheets:

1) Sheet "Columns": ONLY columns from the MAIN (top-level) SELECT of each statement.
   Columns: ["Source Table", "Alias/Column Name", "Transformation"]
   - Source Table resolves main SELECT aliases -> fully-qualified base tables.
   - Multiple source tables -> '; ' separated.
   - NEW: Skips projections that reference no columns (e.g., SELECT 1).

2) Sheet "Tables": DISTINCT base tables referenced anywhere (FROM/JOIN/CTEs/subqueries).
   Columns: ["Tables"]

3) Sheet "SQL Query": one cell containing the full, original SQL text.

Teradata-friendly (strips LOCKING ... FOR ACCESS, rewrites REPLACE VIEW).
Version-tolerant to sqlglot AST differences.
"""

from __future__ import annotations

import sys
import re
from pathlib import Path
from typing import List, Set, Tuple, Optional, Dict

import sqlglot
from sqlglot import expressions as exp

try:
    import pandas as pd
except Exception:
    pd = None

# NEW: for non-deprecated alignment setting
from openpyxl.styles import Alignment

# ----------------------- Teradata pre-normalization -----------------------
_LOCKING_ANYWHERE = re.compile(r'(?is)\bLOCKING\b.*?\bFOR\s+ACCESS\b')
_REPLACE_VIEW = re.compile(r'(?is)\bREPLACE\s+VIEW\b')
_MULTI_SEMI = re.compile(r';\s*;+')


def preprocess_sql(sql: str) -> str:
    text = _LOCKING_ANYWHERE.sub(' ', sql)
    text = _REPLACE_VIEW.sub('CREATE OR REPLACE VIEW', text)
    text = _MULTI_SEMI.sub(';', text)
    return text


# ----------------------- Small helpers -----------------------
def _id_to_str(node: Optional[exp.Expression]) -> Optional[str]:
    if not node:
        return None
    if hasattr(node, 'name'):
        try:
            return node.name
        except Exception:
            pass
    s = str(node)
    return s.strip('"`[]') if s else None


def _table_qname(t: exp.Table) -> str:
    parts = []
    if t.catalog:
        parts.append(_id_to_str(t.catalog))
    if t.db:
        parts.append(_id_to_str(t.db))
    if t.this:
        parts.append(_id_to_str(t.this))
    if parts:
        return '.'.join(parts)
    return _id_to_str(t.this) or ''


def _visible_cte_names(node: exp.Expression) -> Set[str]:
    names: Set[str] = set()
    with_node = node.find_ancestor(exp.With)
    if with_node:
        for cte in with_node.find_all(exp.CTE, bfs=False):
            if isinstance(cte.alias, exp.TableAlias) and cte.alias.name:
                names.add(cte.alias.name)
    return names


def _has_ancestor(node: exp.Expression, types: Tuple[type, ...]) -> bool:
    p = node.parent
    while p is not None:
        if isinstance(p, types):
            return True
        p = p.parent
    return False


# ----------------------- Parse -----------------------
def parse_sql(sql_text: str, dialect: str = 'teradata') -> List[exp.Expression]:
    cleaned = preprocess_sql(sql_text)
    statements = None
    try:
        statements = sqlglot.parse(cleaned, read=dialect)
    except Exception:
        for alt in ('teradata', 'spark', 'duckdb', 'postgres', None):
            try:
                statements = sqlglot.parse(cleaned) if alt is None else sqlglot.parse(cleaned, read=alt)
                break
            except Exception:
                continue
        if statements is None:
            raise
    return statements


# ----------------------- Tables (distinct, anywhere) -----------------------
def _collect_tables_anywhere_in_select(sel: exp.Select, acc: Set[str]):
    cte_names = _visible_cte_names(sel)
    for t in sel.find_all(exp.Table):
        name = _table_qname(t)
        bare = _id_to_str(t.this) or ''
        if bare in cte_names:
            continue
        if name:
            acc.add(name)

    # Recurse CTE bodies
    with_node = sel.find_ancestor(exp.With)
    if with_node:
        for cte in with_node.find_all(exp.CTE, bfs=False):
            cte_sub = cte.this
            if isinstance(cte_sub, exp.Subquery):
                inner = cte_sub.this
                if isinstance(inner, exp.Select):
                    _collect_tables_anywhere_in_select(inner, acc)

    # Recurse other subqueries
    for sub in sel.find_all(exp.Subquery):
        if isinstance(sub.parent, exp.CTE):
            continue
        inner = sub.this
        if isinstance(inner, exp.Select):
            _collect_tables_anywhere_in_select(inner, acc)


def collect_distinct_tables(statements: List[exp.Expression]) -> List[str]:
    table_set: Set[str] = set()
    for stmt in statements:
        for sel in stmt.find_all(exp.Select):
            _collect_tables_anywhere_in_select(sel, table_set)
    return sorted(table_set, key=lambda x: x.lower())


# ----------------------- Main SELECT only (Columns sheet) -----------------------
def _main_selects_for_statement(stmt: exp.Expression) -> List[exp.Select]:
    """Return SELECTs that are truly top-level for this statement."""
    mains: List[exp.Select] = []

    # CREATE VIEW/TABLE ... AS (Subquery(Select))
    if isinstance(stmt, exp.Create):
        sub = stmt.this
        if isinstance(sub, exp.Subquery) and isinstance(sub.this, exp.Select):
            return [sub.this]

    # WITH ... SELECT ...
    if isinstance(stmt, exp.With):
        if isinstance(stmt.this, exp.Select):
            return [stmt.this]

    # Standalone SELECT
    if isinstance(stmt, exp.Select):
        return [stmt]

    # Fallback: select nodes under stmt with no Subquery/CTE ancestor
    for sel in stmt.find_all(exp.Select):
        if not _has_ancestor(sel, (exp.Subquery, exp.CTE)):
            mains.append(sel)

    return mains


def _build_main_alias_map(sel: exp.Select) -> Dict[str, str]:
    """alias/base-name -> fully-qualified base table for THIS select's FROM/JOIN scope."""
    alias_map: Dict[str, str] = {}
    cte_names = _visible_cte_names(sel)

    for t in sel.find_all(exp.Table):
        # Only tables directly in THIS select scope
        if t.find_ancestor(exp.Select) is not sel:
            continue

        qname = _table_qname(t)
        bare = _id_to_str(t.this) or ''
        if bare in cte_names:
            continue

        alias_node = t.find_ancestor(exp.Alias)
        alias = _id_to_str(alias_node.alias) if isinstance(alias_node, exp.Alias) else None

        if qname:
            if bare:
                alias_map[bare] = qname
            if alias:
                alias_map[alias] = qname

    return alias_map


def _classify_transformation(expr: exp.Expression) -> List[str]:
    tags: Set[str] = set()
    if list(expr.find_all(exp.Case)):
        tags.add('CASE')

    # Aggregates
    agg_map = {
        'SUM': (exp.Sum,),
        'AVG': (exp.Avg,),
        'COUNT': (exp.Count,),
        'MIN': (exp.Min,),
        'MAX': (exp.Max,),
    }
    for tag, types in agg_map.items():
        if list(expr.find_all(types)):
            tags.add(tag)

    # Functions
    func_names = set()
    for f in expr.find_all(exp.Func):
        name = (f.name or '').upper()
        if name:
            func_names.add(name)
    common_map = {
        'COALESCE': 'COALESCE',
        'NVL': 'COALESCE',
        'IFNULL': 'COALESCE',
        'DATE_TRUNC': 'DATE_TRUNC',
        'DATEADD': 'DATEADD',
        'DATEDIFF': 'DATEDIFF',
        'SUBSTR': 'SUBSTR',
        'SUBSTRING': 'SUBSTR',
        'CONCAT': 'CONCAT',
        'LOWER': 'LOWER',
        'UPPER': 'UPPER',
        'ROUND': 'ROUND',
        'TRUNC': 'TRUNC',
        'ABS': 'ABS',
        'CAST': 'CAST',
        'TRY_CAST': 'CAST',
        'TO_DATE': 'TO_DATE',
        'TO_CHAR': 'TO_CHAR',
        'TO_TIMESTAMP': 'TO_TIMESTAMP',
    }
    for fn in func_names:
        tag = common_map.get(fn)
        if tag:
            tags.add(tag)
        if fn in {'SUM', 'AVG', 'COUNT', 'MIN', 'MAX'}:
            tags.add(fn)

    # Arithmetic
    if any(isinstance(n, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)) for n in expr.find_all(exp.Expression)):
        tags.add('ARITHMETIC')

    # Literal-only (no columns) -> we will SKIP these upstream;
    # but keeping tag here is harmless if ever included intentionally.
    if isinstance(expr, exp.Literal) and not list(expr.find_all(exp.Column)):
        tags.add('LITERAL')

    return sorted(tags)


def _resolve_source_tables_for_expr(expr: exp.Expression, alias_map: Dict[str, str]) -> str:
    refs = []
    for c in expr.find_all(exp.Column):
        if c.table:
            refs.append(c.table)
    resolved = []
    for t in sorted(set(refs)):
        resolved.append(alias_map.get(t, t))
    uniq, seen = [], set()
    for r in resolved:
        if r and r not in seen:
            seen.add(r)
            uniq.append(r)
    return '; '.join(uniq)


def _has_column_reference(expr: exp.Expression) -> bool:
    """True if the expression references at least one column."""
    for _ in expr.find_all(exp.Column):
        return True
    return False


def collect_columns_from_main_selects(statements: List[exp.Expression]) -> List[Tuple[str, str, str]]:
    """
    Rows for "Columns": (Source Table, Alias/Column Name, Transformation)
    Only from main/top-level SELECT(s). We SKIP projections with NO column refs (e.g., SELECT 1).
    """
    rows: List[Tuple[str, str, str]] = []

    for stmt in statements:
        mains = _main_selects_for_statement(stmt)
        if not mains:
            continue

        for sel in mains:
            alias_map = _build_main_alias_map(sel)
            for proj in sel.expressions:
                # NEW: ignore literal-only (no column reference) projections
                if not _has_column_reference(proj):
                    continue

                out_name = proj.alias or proj.sql()
                source_tbls = _resolve_source_tables_for_expr(proj, alias_map)  # may be multi-table
                tags = _classify_transformation(proj)
                rows.append((source_tbls, out_name, ', '.join(tags)))
    return rows


# ----------------------- Excel export -----------------------
from openpyxl.styles import Alignment, Font


def write_excel(tables: List[str], columns_rows: List[Tuple[str, str, str]], original_sql: str, out_path: Path):
    if pd is None:
        raise RuntimeError('pandas is required. Install with: pip install pandas openpyxl')

    df_cols = pd.DataFrame(columns_rows, columns=['Source Table', 'Alias/Column Name', 'Transformation'])
    df_tbls = pd.DataFrame(tables, columns=['Tables'])
    # Keep the header row ('SQL') + one data row with the full SQL
    df_sql = pd.DataFrame([{'SQL': original_sql}])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(out_path, engine='openpyxl') as writer:
        # Write all three sheets
        df_cols.to_excel(writer, index=False, sheet_name='Columns')
        df_tbls.to_excel(writer, index=False, sheet_name='Tables')
        df_sql.to_excel(writer, index=False, sheet_name='SQL Query')

        # ---------- Autosize for Columns & Tables ----------
        for name, df in (('Columns', df_cols), ('Tables', df_tbls)):
            try:
                ws = writer.sheets[name]
                for i, col in enumerate(df.columns, start=1):
                    max_len = max([len(str(col))] + [len(str(x)) for x in df[col].astype(str).tolist()])
                    ws.column_dimensions[chr(64 + i)].width = min(max_len + 2, 80)
            except Exception:
                pass

        # ---------- Formatting for "SQL Query" ----------
        try:
            ws_sql = writer.sheets['SQL Query']

            # Header cell A1
            ws_sql['A1'].font = Font(bold=True)
            ws_sql['A1'].alignment = Alignment(horizontal='left', vertical='center')

            # Data cell with the SQL is A2 (since we exported a DataFrame with one row)
            cell = ws_sql['A2']

            # 1) Column width large enough to read comfortably (~140 characters)
            #    Excel's width units aren't exact characters, but 140-160 is a good reading width.
            ws_sql.column_dimensions['A'].width = 140

            # 2) Wrap, top-left align, no shrink, keep on one column
            cell.alignment = Alignment(wrap_text=True, horizontal='left', vertical='top', shrinkToFit=False)

            # 3) Estimate the number of lines to set an appropriate row height
            #    Rough heuristic: lines = existing line breaks + text length / chars_per_line
            sql_text = str(cell.value or '')
            # Assume ~140 chars per line at width 140; bump factor a bit for word-wrapping
            approx_chars_per_line = 130
            logical_lines = sql_text.count('\n') + 1
            wrapped_lines = max(1, (len(sql_text) // approx_chars_per_line) + 1)
            total_lines = max(logical_lines, wrapped_lines)

            # Default Excel row height is ~15 points. Use ~15.5 for readability, cap to avoid gigantic rows.
            ws_sql.row_dimensions[2].height = min(15.5 * total_lines, 1200)

            # 4) Optional: freeze header row so the "SQL" label stays visible when scrolling
            ws_sql.freeze_panes = 'A2'

        except Exception:
            pass

# ----------------------- CLI -----------------------
def main():
    if len(sys.argv) < 2:
        print('Usage: python extract_sql_structure.py <sql_file> [--dialect DIALECT] --excel OUT_XLSX')
        sys.exit(1)

    args = sys.argv[1:]
    dialect = 'teradata'
    excel_path: Optional[Path] = None
    if '--dialect' in args:
        i = args.index('--dialect')
        if i + 1 >= len(args):
            print('Missing value for --dialect')
            sys.exit(1)
        dialect = args[i + 1]
        del args[i : i + 2]

    if '--excel' in args:
        i = args.index('--excel')
        if i + 1 >= len(args):
            print('Missing value for --excel')
            sys.exit(1)
        excel_path = Path(args[i + 1])
        del args[i : i + 2]
    else:
        print('Missing --excel <output.xlsx>')
        sys.exit(1)

    sql_path = Path(args[0])
    original_sql = sql_path.read_text(encoding='utf-8', errors='ignore')
    statements = parse_sql(original_sql, dialect=dialect)

    # Build sheets
    tables = collect_distinct_tables(statements)
    columns_rows = collect_columns_from_main_selects(statements)

    write_excel(tables, columns_rows, original_sql, excel_path)
    print(f'Wrote Excel: {excel_path}')


if __name__ == '__main__':
    main()
