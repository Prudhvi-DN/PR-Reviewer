"""SQL Server indexer.

Each .sql file is turned into a list of schema *operations* (create table, add /
drop / alter / rename column, unique, FK, index, proc/view/function/trigger
definitions). Replaying the operations of all files in order produces the schema
state, which works for both state-based repos (one CREATE per object) and
migration-based repos (V001__..., V002__...). The dev DB snapshot is just one
more list of operations replayed last, so it wins on structure.

T-SQL procedure bodies are not parsed into an AST; references are extracted with
a token scanner (tables after FROM/JOIN/INTO/UPDATE/..., alias.column pairs, bare
identifiers matched later against the referenced tables' columns).
"""
from __future__ import annotations

import bisect
import copy
import itertools
import operator
import re
from typing import Iterable, Optional

from ..config import DATABASE, DEVDB
from ..graph.model import CONTAINS, FOREIGN_KEY, REFERENCES, Edge, FileFacts, Node, Ref
from .base import sig_hash

_NAME = r"(?:\[[^\]]+\]|\"[^\"]+\"|[\w@#$]+)"
_QNAME = rf"{_NAME}(?:\s*\.\s*{_NAME}){{0,2}}"
_GO = re.compile(r"^\s*GO\s*(?:\d+)?\s*;?\s*$", re.I | re.M)
_MODULE = re.compile(
    rf"\b(CREATE\s+OR\s+ALTER|CREATE|ALTER)\s+(PROC|PROCEDURE|VIEW|FUNCTION|TRIGGER)\s+({_QNAME})", re.I)
_STMT_START = re.compile(
    r"(?m)^[ \t]*(?=(?:CREATE|ALTER\s+TABLE|DROP|EXEC|EXECUTE|INSERT|UPDATE\s|DELETE\s|IF\b|BEGIN\b|END\b|PRINT|SET\s|DECLARE|ELSE\b)\b)",
    re.I)
SQL_KEYWORDS = {
    "select", "from", "where", "join", "inner", "left", "right", "outer", "full", "cross", "on", "and", "or",
    "not", "null", "is", "in", "exists", "as", "set", "update", "insert", "into", "values", "delete", "merge",
    "using", "when", "then", "else", "end", "case", "begin", "declare", "return", "returns", "if", "while",
    "group", "by", "order", "having", "top", "distinct", "union", "all", "with", "nolock", "output", "inserted",
    "deleted", "matched", "target", "source", "apply", "pivot", "unpivot", "over", "partition", "asc", "desc",
    "like", "between", "count", "sum", "min", "max", "avg", "cast", "convert", "isnull", "coalesce", "getdate",
    "getutcdate", "nocount", "proc", "procedure", "create", "alter", "view", "function", "trigger", "table",
    "exec", "execute", "int", "varchar", "nvarchar", "bit", "datetime", "decimal", "for", "after", "instead",
    "of", "offset", "fetch", "next", "rows", "only", "row_number", "go", "print", "raiserror", "throw", "try",
    "catch", "transaction", "commit", "rollback", "tran", "scope_identity", "identity", "default", "primary",
    "key", "foreign", "references", "constraint", "index", "unique", "clustered", "nonclustered", "len", "upper",
    "lower", "ltrim", "rtrim", "dateadd", "datediff", "year", "month", "day", "abs", "round", "string_agg",
    "cascade", "no", "action", "cursor", "local", "fast_forward", "open", "close", "deallocate", "readonly",
}


# ── name helpers ─────────────────────────────────────────────────────────────

def unquote(name: str) -> str:
    return name.strip().strip("[]\"").strip()


def split_name(qname: str) -> list[str]:
    return [unquote(p) for p in re.findall(_NAME, qname)]


def object_key(qname: str, default_schema: str = "dbo") -> str:
    """'[dbo].[Orders]' → 'dbo.orders'; 'Orders' → 'dbo.orders'; 'db.dbo.Orders' → 'dbo.orders'."""
    parts = split_name(qname)
    if not parts:
        return ""
    if len(parts) == 1:
        parts = [default_schema, parts[0]]
    return f"{parts[-2]}.{parts[-1]}".lower()


def display_name(qname: str) -> str:
    parts = split_name(qname)
    if len(parts) == 1:
        parts = ["dbo", parts[0]]
    return ".".join(parts[-2:])


_LEXEME = re.compile(r"'|\[|\"|--|/\*")


def _lex_end(sql: str, i: int) -> int:
    """End (exclusive) of the string literal / quoted identifier / comment starting at `i`."""
    n = len(sql)
    ch = sql[i]
    if ch in "'\"[":
        close = "]" if ch == "[" else ch
        j = i + 1
        while j < n:
            k = sql.find(close, j)
            if k < 0:
                return n
            if k + 1 < n and sql[k + 1] == close:   # '' / ]] / "" escapes
                j = k + 2
                continue
            return k + 1
        return n
    if sql.startswith("--", i):
        k = sql.find("\n", i)
        return n if k < 0 else k
    depth, j = 0, i                                   # /* ... */ (T-SQL block comments nest)
    while j < n:
        if sql.startswith("/*", j):
            depth, j = depth + 1, j + 2
        elif sql.startswith("*/", j):
            depth, j = depth - 1, j + 2
            if depth == 0:
                return j
        else:
            j += 1
    return n


def strip_comments(sql: str) -> str:
    """Remove comments but keep line numbers stable. Comment markers inside string literals and quoted
    identifiers ('--x', '/* */', [a--b]) are not comments."""
    out, i = [], 0
    while True:
        m = _LEXEME.search(sql, i)
        if not m:
            out.append(sql[i:])
            break
        out.append(sql[i:m.start()])
        end = _lex_end(sql, m.start())
        tok = sql[m.start():end]
        if tok.startswith("--"):
            pass
        elif tok.startswith("/*"):
            out.append("\n" * tok.count("\n") or " ")
        else:
            out.append(tok)
        i = end
    return "".join(out)


def strip_strings(sql: str) -> str:
    return re.sub(r"N?'(?:[^']|'')*'", "''", sql)


def _mask(s: str) -> str:
    """Same length as `s`, with the contents of string literals and [quoted] identifiers blanked out, so
    parentheses, commas and keywords inside them don't confuse structural scanning."""
    def blank(m: re.Match) -> str:
        t = m.group(0)
        return t[0] + re.sub(r"[^\n]", "x", t[1:-1]) + t[-1] if len(t) >= 2 else t
    return re.sub(r"'(?:[^']|'')*'?|\[[^\]]*\]?", blank, s)


_DEPTH_STEP = bytes(2 if i == 40 else 0 if i == 41 else 1 for i in range(256))   # '(' +1, ')' -1, else 0 (+1 bias)


def _mask_brackets(s: str) -> str:
    """Same length as `s`, with the contents of [quoted] identifiers blanked: `SET A.[End] = …` or `[Back from LOA]`
    must not look like the END / FROM keywords."""
    if "[" not in s:
        return s
    return re.sub(r"\[[^\]\n]*\]", lambda m: "[" + "x" * (len(m.group(0)) - 2) + "]", s)


def _depths(masked: str) -> list[int]:
    """Parenthesis depth before each character (and after the last). Runs in C: every character becomes a byte
    (1 + its depth step), the running sum minus the position is the depth."""
    steps = masked.encode("latin-1", "replace").translate(_DEPTH_STEP)
    return list(map(operator.sub, itertools.accumulate(steps, initial=0), range(len(steps) + 1)))


def _split_pos(s: str, sep: str = ",") -> list[tuple[str, int]]:
    """Top-level split of `s` on `sep`: [(stripped item, offset of the item in s)]."""
    masked = _mask(s)
    out, depth, start = [], 0, 0
    for i, ch in enumerate(masked + sep):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            raw = s[start:i]
            if raw.strip():
                out.append((raw.strip(), start + len(raw) - len(raw.lstrip())))
            start = i + 1
    return out


def _top_level_split(s: str, sep: str = ",") -> list[str]:
    return [p for p, _ in _split_pos(s, sep)]


def _paren_body(s: str, start: int) -> tuple[str, int]:
    """Contents of the parenthesised group opening at/after `start`."""
    masked = _mask(s)
    i = masked.index("(", start)
    depth = 0
    for j in range(i, len(s)):
        depth += {"(": 1, ")": -1}.get(masked[j], 0)
        if depth == 0:
            return s[i + 1 : j], j
    return s[i + 1 :], len(s)


def _col_list(s: str) -> list[str]:
    return [unquote(re.sub(r"\s+(ASC|DESC)\s*$", "", c, flags=re.I)).lower() for c in _top_level_split(s)]


# Implicit lengths / precisions SQL Server applies when a type is written without them.
_TYPE_DEFAULT_ARGS = {"DATETIME2": "7", "TIME": "7", "DATETIMEOFFSET": "7", "DECIMAL": "18,0", "NUMERIC": "18,0",
                      "VARCHAR": "1", "NVARCHAR": "1", "CHAR": "1", "NCHAR": "1", "VARBINARY": "1", "BINARY": "1",
                      "FLOAT": "53"}
_TYPE_ALIASES = {"INTEGER": "INT", "DEC": "DECIMAL", "CHARACTER": "CHAR", "ROWVERSION": "TIMESTAMP",
                 "DOUBLEPRECISION": "FLOAT"}


def canonical_type(t: Optional[str]) -> str:
    """One spelling per SQL Server type, so `DATETIME2` == `datetime2(7)`, `DECIMAL` == `DECIMAL(18, 0)`,
    `INTEGER` == `INT`, `FLOAT` == `FLOAT(53)`. Used whenever types from different sources are compared."""
    if not t:
        return ""
    s = re.sub(r"[\s\[\]\"]", "", str(t)).upper()
    m = re.match(r"^(?:SYS\.)?([\w.]+?)(?:\((.*)\))?$", s)
    if not m:
        return s
    base, args = m.group(1), m.group(2)
    base = _TYPE_ALIASES.get(base, base)
    if args is None:
        args = _TYPE_DEFAULT_ARGS.get(base)
    elif base in ("DECIMAL", "NUMERIC") and "," not in args:
        args += ",0"
    elif base == "FLOAT" and args.isdigit():
        args = "24" if int(args) <= 24 else "53"
    return f"{base}({args})" if args is not None else base


# ── column definitions ───────────────────────────────────────────────────────

_TYPE = re.compile(rf"^({_NAME})\s+((?:\[[^\]]+\]|[\w.]+)(?:\s*\([^)]*\))?)(.*)$", re.S)


def _without_checks(rest: str) -> str:
    """Blank out inline CHECK (...) constraints: `CHECK (C IS NOT NULL)` says nothing about nullability."""
    while True:
        m = re.search(r"\bCHECK\s*\(", rest, re.I)
        if not m:
            return rest
        _, end = _paren_body(rest, m.end() - 1)
        rest = rest[:m.start()] + " " * (end + 1 - m.start()) + rest[end + 1:]


def parse_column_def(text: str) -> Optional[dict]:
    m = _TYPE.match(text.strip())
    if not m:
        return None
    name, ctype, rest = unquote(m.group(1)), m.group(2), m.group(3)
    if name.upper() in ("CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "INDEX", "CHECK", "PERIOD"):
        return None
    # Keywords are looked for outside string literals and CHECK constraints, with whitespace normalised
    # (`NOT\nNULL`, `NOT  NULL`).
    rest_u = re.sub(r"\s+", " ", _without_checks(_mask(rest))).upper()
    col = {
        "name": name,
        "type": re.sub(r"\s+", "", ctype.upper()).replace("[", "").replace("]", ""),
        "nullable": not (re.search(r"\bNOT NULL\b", rest_u) or "PRIMARY KEY" in rest_u),
        "default": None,
        "identity": "IDENTITY" in rest_u,
        "pk": "PRIMARY KEY" in rest_u,
        "unique": bool(re.search(r"\bUNIQUE\b", rest_u)),
        "computed": ctype.upper().startswith("AS"),
    }
    if re.search(r"\bDEFAULT\b", rest_u):
        dm = re.search(r"\bDEFAULT\s+(\(.*\)|N?'(?:[^']|'')*'|[-\w.]+)", rest, re.I | re.S)
        if dm:
            col["default"] = dm.group(1)
    fk = re.search(rf"\bREFERENCES\s+({_QNAME})\s*\(([^)]*)\)", rest, re.I)
    if fk:
        col["fk"] = {"ref_table": object_key(fk.group(1)), "ref_columns": _col_list(fk.group(2))}
    return col


# ── statement → ops ──────────────────────────────────────────────────────────

def _table_constraint(item: str) -> Optional[dict]:
    u = item.upper()
    body = re.sub(rf"^CONSTRAINT\s+{_NAME}\s+", "", item.strip(), flags=re.I)
    bu = body.upper()
    if bu.startswith("PRIMARY KEY"):
        cols, _ = _paren_body(body, 0)
        return {"kind": "pk", "columns": _col_list(cols)}
    if bu.startswith("UNIQUE"):
        cols, _ = _paren_body(body, 0)
        return {"kind": "unique", "columns": _col_list(cols)}
    if bu.startswith("FOREIGN KEY"):
        cols, end = _paren_body(body, 0)
        rm = re.search(rf"REFERENCES\s+({_QNAME})\s*\(([^)]*)\)", body[end:], re.I)
        if rm:
            return {"kind": "fk", "columns": _col_list(cols), "ref_table": object_key(rm.group(1)),
                    "ref_columns": _col_list(rm.group(2))}
    if bu.startswith("DEFAULT"):
        dm = re.match(rf"DEFAULT\s+(.+?)\s+FOR\s+({_NAME})", body, re.I | re.S)
        if dm:
            return {"kind": "default", "column": unquote(dm.group(2)).lower(), "value": dm.group(1).strip()}
    if u.startswith(("CHECK", "INDEX")) or "CHECK" in bu[:10]:
        return {"kind": "check"}
    return None


# DDL that an `IF <condition>` on the same line guards (idempotent deployment scripts).
_DDL_AFTER_IF = re.compile(
    r"\b(?:ALTER\s+TABLE|DROP\s+(?:TABLE|PROC|PROCEDURE|VIEW|FUNCTION|TRIGGER|TYPE)|"
    r"CREATE\s+(?:TABLE|TYPE|(?:UNIQUE\s+)?(?:(?:NON)?CLUSTERED\s+)?INDEX)|"
    r"EXEC(?:UTE)?\s+(?:[\w\[\]]+\.)*\[?sp_rename\b)", re.I)


def _shift(ops: list[dict], delta: int) -> list[dict]:
    """Ops carry `line_delta` (lines from the start of the statement text) for themselves and their columns."""
    if delta:
        for op in ops:
            op["line_delta"] = op.get("line_delta", 0) + delta
            for c in _op_columns(op):
                c["line_delta"] = c.get("line_delta", 0) + delta
    return ops


def _op_columns(op: dict) -> list[dict]:
    cols = [c for c in op.get("columns", []) if isinstance(c, dict)]
    if isinstance(op.get("column"), dict):
        cols.append(op["column"])
    return cols


def statement_ops(stmt: str) -> list[dict]:
    s = stmt.rstrip()
    # Wrapping control flow from idempotent scripts: IF NOT EXISTS (...) / BEGIN / END.
    lead = re.match(r"\s*(?:(?:BEGIN|END|ELSE)\b\s*;?\s*)*", s, re.I).end()
    return _shift(_statement_ops(_strip_trailing_end(s[lead:])), s[:lead].count("\n"))


def _strip_trailing_end(body: str) -> str:
    """Drop the `END` / `;` tail that closes a wrapping BEGIN … END. Linear in the text length (a regex with
    adjacent `\\s*` groups anchored at `$` backtracks quadratically on long whitespace runs)."""
    while True:
        body = body.rstrip().rstrip(";").rstrip()
        if len(body) >= 3 and body[-3:].upper() == "END" and (len(body) == 3 or not re.match(r"[\w@#$]", body[-4])):
            body = body[:-3]
            continue
        return body


def _columns_of(s: str, open_at: int, into: dict) -> None:
    body, _ = _paren_body(s, open_at)
    body_start = s.index("(", open_at) + 1
    for item, off in _split_pos(body):
        col = parse_column_def(item)
        if col:
            col["line_delta"] = s[:body_start + off].count("\n")
            into["columns"].append(col)
        else:
            c = _table_constraint(item)
            if c:
                into["constraints"].append(c)


def _sp_rename(args_text: str) -> list[dict]:
    """EXEC sp_rename 'old', 'new'[, 'COLUMN'] — positional or named (@objname = N'…', @newname, @objtype)."""
    named: dict[str, str] = {}
    positional: list[str] = []
    for item in _top_level_split(args_text):
        am = re.match(r"(?:@(\w+)\s*=\s*)?N?'((?:[^']|'')*)'", item.strip(), re.I)
        if not am:
            continue
        if am.group(1):
            named[am.group(1).lower()] = am.group(2)
        else:
            positional.append(am.group(2))
    for key, val in zip(("objname", "newname", "objtype"), positional):
        named.setdefault(key, val)
    old, new, kind = named.get("objname"), named.get("newname"), (named.get("objtype") or "").upper()
    if not old or not new:
        return []
    parts = split_name(old)
    if kind == "COLUMN" or len(parts) == 3:
        table = object_key(".".join(parts[:-1]))
        return [{"op": "rename_column", "table": table, "old": parts[-1].lower(), "new": unquote(new)}]
    if kind in ("", "OBJECT"):
        return [{"op": "rename_table", "table": object_key(old), "new": unquote(new)}]
    return []


def _statement_ops(s: str) -> list[dict]:
    ops: list[dict] = []

    if re.match(r"IF\b", s, re.I):
        masked = _mask(s)
        depths = _depths(masked)
        for m in _DDL_AFTER_IF.finditer(s):
            if depths[m.start()] == 0 and masked[m.start()] == s[m.start()]:
                return _shift(statement_ops(s[m.start():]), s[:m.start()].count("\n"))
        return []

    m = re.match(rf"CREATE\s+TABLE\s+({_QNAME})\s*\(", s, re.I)
    if m:
        if m.group(1).lstrip().startswith("#"):
            return []                                           # temp table, not part of the schema
        table = {"op": "create_table", "table": object_key(m.group(1)), "name": display_name(m.group(1)),
                 "columns": [], "constraints": []}
        _columns_of(s, m.end() - 1, table)
        return [table]

    m = re.match(rf"CREATE\s+TYPE\s+({_QNAME})\s+AS\s+TABLE\s*\(", s, re.I)
    if m:
        typ = {"op": "create_type", "type": object_key(m.group(1)), "name": display_name(m.group(1)),
               "columns": [], "constraints": []}
        _columns_of(s, m.end() - 1, typ)
        return [typ]

    m = re.match(rf"ALTER\s+TABLE\s+({_QNAME})\s+(?:WITH\s+(?:NO)?CHECK\s+)?(.*)$", s, re.I | re.S)
    if m:
        table, rest, roff = object_key(m.group(1)), m.group(2), m.start(2)
        if re.match(r"ADD\b", rest, re.I) and \
                not re.match(r"ADD\s+(CONSTRAINT|PRIMARY|FOREIGN|UNIQUE|CHECK|DEFAULT|INDEX|PERIOD)\b", rest, re.I):
            for item, off in _split_pos(rest[3:]):
                col = parse_column_def(item)
                if col:
                    col["line_delta"] = s[:roff + 3 + off].count("\n")
                    ops.append({"op": "add_column", "table": table, "column": col})
        elif re.match(r"ADD\b", rest, re.I):
            for item in _top_level_split(rest[3:]):
                c = _table_constraint(item)
                if c:
                    ops.append({"op": "add_constraint", "table": table, "constraint": c})
        elif re.match(r"DROP\s+COLUMN\b", rest, re.I):
            for c in _top_level_split(re.sub(r"^DROP\s+", "", rest, flags=re.I)):
                if re.match(r"CONSTRAINT\b", c, re.I):
                    continue
                c = re.sub(r"^COLUMN\s+(?:IF\s+EXISTS\s+)?", "", c, flags=re.I)
                ops.append({"op": "drop_column", "table": table, "column": unquote(c).lower()})
        elif re.match(r"ALTER\s+COLUMN\s+", rest, re.I):
            col = parse_column_def(re.sub(r"^ALTER\s+COLUMN\s+", "", rest, flags=re.I))
            if col:
                ops.append({"op": "alter_column", "table": table, "column": col})
        # DROP CONSTRAINT / DROP <name> (a constraint) / other ALTER TABLE forms: no column change.
        return ops

    m = re.match(rf"CREATE\s+(UNIQUE\s+)?(?:CLUSTERED\s+|NONCLUSTERED\s+)?INDEX\s+({_NAME})\s+ON\s+({_QNAME})\s*\(", s, re.I)
    if m:
        cols, _ = _paren_body(s, m.end() - 1)
        return [{"op": "create_index", "table": object_key(m.group(3)), "name": unquote(m.group(2)),
                 "unique": bool(m.group(1)), "columns": _col_list(cols)}]

    m = re.match(rf"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({_QNAME})", s, re.I)
    if m:
        if m.group(1).lstrip().startswith("#"):
            return []
        return [{"op": "drop_table", "table": object_key(m.group(1))}]

    m = re.match(rf"DROP\s+TYPE\s+(?:IF\s+EXISTS\s+)?({_QNAME})", s, re.I)
    if m:
        return [{"op": "drop_type", "type": object_key(m.group(1))}]

    m = re.match(rf"DROP\s+(PROC|PROCEDURE|VIEW|FUNCTION|TRIGGER)\s+(?:IF\s+EXISTS\s+)?({_QNAME})", s, re.I)
    if m:
        return [{"op": "drop_module", "name": object_key(m.group(2))}]

    m = re.match(r"EXEC(?:UTE)?\s+(?:[\w\[\]]+\.)*\[?sp_rename\]?\s+(.*)$", s, re.I | re.S)
    if m:
        return _sp_rename(m.group(1))
    return ops


# ── procedure contract: parameters and result columns ───────────────────────

_PARAM = re.compile(rf"^(@[\w@#$]+)\s+(?:AS\s+)?({_QNAME}(?:\s*\([^)]*\))?)(.*)$", re.S | re.I)


def _module_header(body: str) -> tuple[str, str]:
    """(text between the module name and its AS, text after AS)."""
    hm = _MODULE.match(body)
    if not hm:
        return "", body
    rest = body[hm.end():]
    masked = _mask(rest)
    depths = _depths(masked)
    for m in re.finditer(r"\bAS\b", masked, re.I):
        if depths[m.start()] == 0 and not re.search(r"\bEXEC(?:UTE)?\s*$", masked[:m.start()], re.I):
            return rest[:m.start()], rest[m.end():]
    return "", rest


def proc_params(header: str) -> list[dict]:
    h = re.split(r"\bWITH\s+(?:RECOMPILE|ENCRYPTION|EXEC|EXECUTE|NATIVE_COMPILATION|SCHEMABINDING)\b|\bFOR\s+REPLICATION\b",
                 header, flags=re.I)[0].strip()
    if h.startswith("(") and h.endswith(")"):
        h = h[1:-1]
    out = []
    for item in _top_level_split(h):
        m = _PARAM.match(item)
        if not m:
            continue
        rest = m.group(3)
        dm = re.search(r"=\s*(.+?)\s*(?:\b(?:OUT|OUTPUT|READONLY)\b\s*)*$", rest, re.I | re.S)
        out.append({"name": m.group(1)[1:].lower(),
                    "type": re.sub(r"\s+", "", m.group(2).upper()).replace("[", "").replace("]", ""),
                    "default": dm.group(1).strip() if dm else None,
                    "output": bool(re.search(r"\bOUT(?:PUT)?\b", _mask(rest).upper())),
                    "readonly": "READONLY" in _mask(rest).upper()})
    return out


_SELECT_END = re.compile(
    r"\b(FROM|INTO|WHERE|GROUP|ORDER|HAVING|UNION|EXCEPT|INTERSECT|OPTION|END|SELECT|INSERT|UPDATE|DELETE|IF|ELSE|"
    r"RETURN|DECLARE|SET|EXEC|EXECUTE|WHILE|BEGIN|COMMIT|ROLLBACK|FOR)\b|;", re.I)


def _alias_text(a: str) -> str:
    a = a.strip()
    if a[:2].upper() == "N'":
        a = a[1:]
    return a.strip("'").strip("[]\"").strip().lower()


def _output_name(item: str) -> Optional[str]:
    item = item.strip()
    m = re.match(rf"^(.*\S)\s+AS\s+({_NAME}|N?'[^']*')$", item, re.I | re.S)
    if m:
        return _alias_text(m.group(2))
    m = re.match(rf"^({_NAME}|'[^']*')\s*=(?!=)\s*\S", item, re.S)
    if m and not item.startswith("@"):
        return _alias_text(m.group(1))
    if re.match(rf"^(?:{_NAME}\s*\.\s*)*\*$", item):
        return "*"
    m = re.match(rf"^(?:{_NAME}\s*\.\s*)*({_NAME})$", item)
    if m:
        return unquote(m.group(1)).lower()
    m = re.match(rf"^(.*[\w\])'])\s+({_NAME})$", item, re.S)
    if m and unquote(m.group(2)).lower() not in SQL_KEYWORDS:
        return _alias_text(m.group(2))
    return None


def _select_list(text: str) -> Optional[list[str]]:
    t = re.sub(r"^\s*(?:ALL|DISTINCT)\b", "", text, flags=re.I)
    t = re.sub(r"^\s*TOP\s*(?:\([^)]*\)|[\w@]+)(?:\s+PERCENT)?(?:\s+WITH\s+TIES)?", "", t, flags=re.I)
    names = []
    items = _split_pos(t)
    if items and all(re.fullmatch(r"@@?[\w@#$]+", item) for item, _ in items):
        return None                                             # SELECT @x / SELECT @@ROWCOUNT: not a result set
    for item, _ in items:
        if re.match(r"@[\w@#$]+\s*[-+*/%&|^]?=(?!=)", item):
            return None                                         # SELECT @x = … assigns variables
        n = _output_name(item)
        if n:
            names.append(n)
    return names


_SELECT_END_OR_CASE = re.compile(_SELECT_END.pattern + r"|\bCASE\b", re.I)
_CATCH_EDGE = re.compile(r"\b(BEGIN|END)\s+CATCH\b", re.I)


def _catch_ranges(masked: str) -> list[tuple[int, int]]:
    """[start, end) of every BEGIN CATCH … END CATCH block (outermost)."""
    out, stack = [], []
    for m in _CATCH_EDGE.finditer(masked):
        if m.group(1).upper() == "BEGIN":
            stack.append(m.start())
        elif stack:
            st = stack.pop()
            if not stack:
                out.append((st, m.end()))
    if stack:
        out.append((stack[0], len(masked)))
    return out


def _result_sets(body: str) -> list[tuple[int, list[str]]]:
    return [(pos, cols) for pos, cols, _ in _result_sets_raw(body)]


def _local_columns(select_text: str) -> Optional[set[str]]:
    """Columns a derived table / CTE *introduces* (aliased expressions: `x AS Name`, `Name = x`); pass-through
    columns (`Kpi1`, `T.Kpi1`) are the underlying table's own. None when unknown (`SELECT *`)."""
    t = re.sub(r"^\s*(?:ALL|DISTINCT)\b", "", select_text, flags=re.I)
    t = re.sub(r"^\s*TOP\s*(?:\([^)]*\)|[\w@]+)(?:\s+PERCENT)?(?:\s+WITH\s+TIES)?", "", t, flags=re.I)
    out: set[str] = set()
    for item, _ in _split_pos(t):
        if re.fullmatch(rf"(?:{_NAME}\s*\.\s*)*\*", item):
            return None
        if re.fullmatch(rf"(?:{_NAME}\s*\.\s*)*{_NAME}", item):
            continue
        n = _output_name(item)
        if n:
            out.add(n)
    return out


def _subquery_columns(text: str) -> Optional[set[str]]:
    raw = _result_sets_raw(text)
    return _local_columns(raw[0][2]) if raw else None


def _result_sets_raw(body: str) -> list[tuple[int, list[str], str]]:
    """(position, column names) of every top-level SELECT that returns rows to the caller: not one inside a
    subquery / IF EXISTS (…), a CATCH block, a UNION's later branch, a cursor, INSERT … SELECT, SELECT … INTO, a
    variable assignment or a variable-only SELECT."""
    masked = _mask(body)
    depths = _depths(masked)
    catches = _catch_ranges(masked)
    catch_starts = [a for a, _ in catches]
    # Positions of INSERT and of the tokens that end an INSERT's reach, so "is this SELECT fed into an INSERT" is a
    # bisect instead of a regex over the text before every SELECT.
    inserts, barriers = [], []
    for t in re.finditer(r"\b(INSERT|SELECT|BEGIN|END|VALUES)\b|;", masked, re.I):
        (inserts if (t.group(1) or "").upper() == "INSERT" else barriers).append(t.start())
    out = []
    for m in re.finditer(r"\bSELECT\b", masked, re.I):
        st = m.start()
        c = bisect.bisect_right(catch_starts, st) - 1
        if depths[st] != 0 or (c >= 0 and st < catches[c][1]):
            continue
        j = st
        while j > 0 and masked[j - 1].isspace():
            j -= 1
        words = re.findall(r"\w+", masked[max(0, j - 40):j])[-2:]
        last = words[-1].upper() if words else ""
        if last in ("UNION", "EXCEPT", "INTERSECT") or (last == "ALL" and len(words) > 1 and words[0].upper() == "UNION"):
            continue                                            # column names come from the first SELECT
        if last == "FOR":
            continue                                            # cursor definition
        k = bisect.bisect_left(inserts, st)
        if k and bisect.bisect_left(barriers, st) == bisect.bisect_right(barriers, inserts[k - 1]):
            continue                                            # INSERT … SELECT (no barrier in between)
        # One pass to the clause that ends the select list; CASE … END pairs inside it are skipped.
        end, term, case = len(body), "", 0
        for t in _SELECT_END_OR_CASE.finditer(masked, m.end()):
            if depths[t.start()] != 0:
                continue
            word = t.group(0).upper()
            if word == "CASE":
                case += 1
                continue
            if word == "END" and case:
                case -= 1
                continue
            end, term = t.start(), word
            break
        if term == "INTO":
            continue
        cols = _select_list(body[m.end():end])
        if cols is not None:
            out.append((m.start(), cols, body[m.end():end]))
    return out


def proc_outputs(body: str) -> Optional[list[str]]:
    """Column names of the result set: the last result-set SELECT of the main path (see `_result_sets`).
    [] when the body returns no rows."""
    sets = _result_sets(body)
    return sets[-1][1] if sets else []


def outputs_ambiguous(body: str) -> bool:
    """More than one result-set SELECT with different columns (IF … SELECT a ELSE SELECT a, b, or several result
    sets): which one a caller maps cannot be told statically."""
    return len({tuple(c) for _, c in _result_sets(body)}) > 1


def module_op(kind_word: str, qname: str, body: str) -> dict:
    kind = {"PROC": "proc", "PROCEDURE": "proc", "VIEW": "view", "FUNCTION": "function", "TRIGGER": "trigger"}[kind_word.upper()]
    op = {"op": "module", "kind": kind, "name": object_key(qname), "display": display_name(qname),
          "refs": extract_sql_refs(body), "body_hash": sig_hash(re.sub(r"\s+", " ", body.strip()).lower())}
    if kind == "proc":
        header, after = _module_header(body)
        op["params"] = proc_params(header)
        sets = _result_sets(after)
        op["outputs"] = sets[-1][1] if sets else []
        if len({tuple(c) for _, c in sets}) > 1:
            op["outputs_ambiguous"] = True
        op["types"] = sorted({object_key(re.sub(r"\(.*", "", p["type"])) for p in op["params"]})
    if kind == "trigger":
        tm = re.search(rf"\bON\s+({_QNAME})", body, re.I)
        if tm:
            op["on_table"] = object_key(tm.group(1))
    return op


def parse_sql_file(source: str) -> list[dict]:
    """All schema operations in a .sql file, each tagged with its 1-based line (columns with their own line)."""
    clean = strip_comments(source)
    ops: list[dict] = []
    pos = 0
    batches = []
    for m in _GO.finditer(clean):
        batches.append((clean[pos : m.start()], pos))
        pos = m.end()
    batches.append((clean[pos:], pos))
    line_starts = [0] + [m.end() for m in re.finditer("\n", clean)]

    def line_of(offset: int) -> int:
        return bisect.bisect_right(line_starts, offset)

    for batch, offset in batches:
        if not batch.strip():
            continue
        # Searched on the literal-masked text: `N'Alter view dbo.Report …'` inside a string is not a module.
        mod = _MODULE.search(_mask(batch))
        head = batch[: mod.start()] if mod else batch
        for piece, poff in _pieces(head):
            line_no = line_of(offset + poff)
            for op in statement_ops(piece):
                op["line"] = line_no + op.pop("line_delta", 0)
                for c in _op_columns(op):
                    c["line"] = line_no + c.pop("line_delta", 0)
                ops.append(op)
        if mod:
            op = module_op(mod.group(2), batch[mod.start(3):mod.end(3)], batch[mod.start():])
            op["line"] = line_of(offset + mod.start())
            ops.append(op)
    return ops


def _pieces(batch: str) -> Iterable[tuple[str, int]]:
    # Only statement keywords at the start of a line, outside parentheses and string literals: an unbracketed
    # column named Begin / Update / Set / End inside CREATE TABLE ( … ) does not start a statement.
    masked = _mask(batch)
    depths = _depths(masked)
    starts = [m.start() for m in _STMT_START.finditer(batch)
              if depths[m.end()] == 0 and masked[m.end():m.end() + 1] == batch[m.end():m.end() + 1]]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(batch)
        piece = batch[st:end]
        if piece.strip():
            yield piece, st + (len(piece) - len(piece.lstrip()))


# ── reference extraction (procs, views, inline SQL from C#) ──────────────────

# Words that end a table reference instead of being its alias (`FROM dbo.Orders JOIN dbo.Items i`).
_ALIAS_STOP = (r"(?:JOIN|INNER|LEFT|RIGHT|FULL|CROSS|OUTER|APPLY|ON|WHERE|GROUP|ORDER|HAVING|UNION|EXCEPT|INTERSECT|"
               r"SET|USING|WITH|OPTION|WHEN|THEN|OUTPUT|VALUES|SELECT|INTO|FROM|AS|PIVOT|UNPIVOT|FOR|DEFAULT|EXEC|"
               r"EXECUTE|INSERT|UPDATE|DELETE|MERGE|BEGIN|END|IF|ELSE|RETURN|DECLARE|WHILE|GO|TABLESAMPLE|WINDOW|"
               r"CASCADE|NO|PRINT|RAISERROR|THROW|COMMIT|ROLLBACK|OPEN|CLOSE|FETCH|DEALLOCATE|TRUNCATE|CREATE|ALTER|"
               r"DROP|AND|OR|NOT|BY|ROWS|OFFSET)\b")
_TABLE_REF = re.compile(
    rf"\b(FROM|JOIN|INTO|UPDATE|MERGE(?:\s+INTO)?|DELETE(?:\s+FROM)?|APPLY|USING)\s+({_QNAME})"
    rf"(?:\s+(?:AS\s+)?(?!{_ALIAS_STOP})({_NAME}))?",
    re.I)
_EXEC = re.compile(rf"\bEXEC(?:UTE)?\s+(?:@\w+\s*=\s*)?({_QNAME})", re.I)
_QUALIFIED = re.compile(rf"(?<![\w@#$.\]])({_NAME})\s*\.\s*({_NAME}|\*)(?![\w@#$])(?!\s*\.)")
_QUALIFIED3 = re.compile(rf"(?<![\w@#$.\]])({_NAME})\s*\.\s*({_NAME})\s*\.\s*({_NAME})(?![\w@#$])(?!\s*\.)")
_IDENT = re.compile(r"(?<![@#$.\w\[])(?:\[([A-Za-z_]\w*)\]|([A-Za-z_]\w*+)(?![\]$#@]))(?!\s*\.)(?!\s*\()")
_INSERT_COLS = re.compile(rf"\bINSERT\s+(?:INTO\s+)?({_QNAME})\s*\(([^)]*)\)", re.I)
_INSERT_NOCOLS = re.compile(rf"\bINSERT\s+(?:INTO\s+)?({_QNAME})\s+(?:VALUES|SELECT|OUTPUT)\b", re.I)


_ROWSET_FUNCS = {"string_split", "openjson", "openquery", "openrowset", "opendatasource", "openxml",
                 "generate_series", "inserted", "deleted"}

_STMT_TOKEN = re.compile(
    r"\b(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|DECLARE|SET|IF|ELSE|WHILE|BEGIN|END|RETURN|EXEC|EXECUTE|CREATE|"
    r"ALTER|DROP|OPEN|CLOSE|FETCH|DEALLOCATE|PRINT|THROW|RAISERROR|TRUNCATE|GO|UNION|EXCEPT|INTERSECT|ALL|THEN|"
    r"FOR|AS|VALUES|CASE|ON)\b|;|\(|\)", re.I)
_HARD_START = {"DECLARE", "IF", "ELSE", "WHILE", "BEGIN", "END", "RETURN", "EXEC", "EXECUTE", "CREATE", "ALTER",
               "DROP", "OPEN", "CLOSE", "FETCH", "DEALLOCATE", "PRINT", "THROW", "RAISERROR", "TRUNCATE", "GO"}


def split_statements(s: str) -> list[str]:
    """Split T-SQL (comments and strings already stripped) into statements, so aliases can be scoped to the
    statement that defines them. Subqueries, CTE bodies, INSERT … SELECT, UNION, MERGE … THEN UPDATE and CASE … END
    stay inside their statement."""
    out: list[str] = []
    start, depth, case = 0, 0, 0
    first: Optional[str] = None
    prev, prev_end = "", 0
    seen_select = False

    def cut(pos: int) -> None:
        nonlocal start, first, seen_select
        if s[start:pos].strip():
            out.append(s[start:pos])
        start, first, seen_select = pos, None, False

    for m in _STMT_TOKEN.finditer(_mask_brackets(s)):
        tok = m.group(0).upper()
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth > 0:
            pass
        elif tok == ";":
            cut(m.end())
        elif tok == "CASE":
            case += 1
        elif tok == "END" and case > 0:
            case -= 1
        elif tok in ("ELSE", "THEN") and case > 0:
            pass
        else:
            boundary = False
            if tok in _HARD_START:
                boundary = True
                if tok in ("EXEC", "EXECUTE") and first == "INSERT" and not seen_select:
                    boundary = False                         # INSERT … EXEC
                elif tok == "IF" and prev == "DROP":
                    boundary = False                         # DROP TABLE IF EXISTS
                elif tok == "FETCH" and re.match(r"\s+(?:NEXT|FIRST)\s+\S+\s+ROWS?\s+ONLY", s[m.end():], re.I):
                    boundary = False                         # OFFSET … FETCH NEXT n ROWS ONLY
            elif tok == "WITH":
                boundary = bool(re.match(rf"\s+(?:XMLNAMESPACES\b|{_NAME}\s*(?:\([^)]*\))?\s+AS\s*\()", s[m.end():], re.I))
            elif tok in ("UPDATE", "DELETE", "INSERT", "MERGE"):
                gap = s[prev_end:m.start()]
                # Only directly after the keyword: `ON DELETE CASCADE` (FK action), `FOR UPDATE` (cursor / trigger),
                # `FOR INSERT, UPDATE` (trigger events). `… JOIN x ON a = b` followed by UPDATE is a new statement.
                adjacent = prev in ("ON", "FOR") and not gap.strip() or \
                    prev in ("INSERT", "UPDATE", "DELETE") and gap.strip() == "," or \
                    bool(re.search(r"\b(?:AFTER|INSTEAD\s+OF)\s*$", gap, re.I))      # trigger AFTER / INSTEAD OF
                boundary = prev != "THEN" and not adjacent and first != "MERGE"
            elif tok == "SELECT":
                boundary = not (prev in ("UNION", "EXCEPT", "INTERSECT", "ALL", "FOR", "AS")
                                or (first in ("INSERT", "WITH") and not seen_select))
            elif tok == "SET":
                boundary = first not in ("UPDATE", "MERGE") and prev not in ("ON",)
            if boundary:
                cut(m.start())
                first = tok
            elif first is None:
                first = tok
            if tok == "SELECT" or (tok == "VALUES" and first == "INSERT"):
                seen_select = True
        prev, prev_end = tok, m.end()
    cut(len(s))
    return out


def extract_sql_refs(sql: str) -> dict:
    """Tables, procs and columns referenced by a T-SQL text.

    Aliases are resolved per statement. Column references are emitted as [table key, column] pairs (with
    `aliases` mapping each key to itself), so `M` can mean App.Maps in one statement and #Map in the next.
    Temp tables, table variables, CTEs, derived tables, cursors and rowset functions are statement-local
    relations: they never become table refs and columns read through them produce no refs."""
    s = strip_strings(strip_comments(sql))
    cursors = {unquote(n).lower() for n in
               re.findall(rf"\bDECLARE\s+({_NAME})\s+(?:(?:INSENSITIVE|SCROLL)\s+)*CURSOR\b", s, re.I)}
    ctes = {unquote(n).lower() for n in re.findall(rf"(?:\bWITH|,)\s*({_NAME})\s*(?:\([^)]*\))?\s+AS\s*\(", s, re.I)}
    ctes -= SQL_KEYWORDS
    tables: dict[str, None] = {}
    aliases: dict[str, str] = {}
    qualified: list[list[str]] = []
    idents: set[str] = set()
    inserts: dict[str, list[str]] = {}
    star: set[str] = set()
    alias_names: set[str] = set()
    uses: list[tuple] = []                          # (statement no, alias, table key, column, soft)
    meanings: dict[str, set] = {}                   # alias → every relation it names anywhere in the text
    exec_params: dict[str, list] = {}               # proc → per EXEC: named parameters passed (None: positional)
    ident_groups: list[dict] = []                   # per statement: its real tables and the bare names it uses
    local_tables = _declared_local_tables(s)        # #t / @t → declared columns
    cte_cols = _cte_columns(s)                      # CTE → columns it introduces (None: unknown)

    for no, stmt in enumerate(split_statements(s)):
        stmt = re.sub(rf"\bFETCH\s+(?:(?:NEXT|PRIOR|FIRST|LAST)\s+|(?:ABSOLUTE|RELATIVE)\s+\S+\s+)?FROM\s+(?:GLOBAL\s+)?{_NAME}",
                      "FETCH ", stmt, flags=re.I)
        derived_cols = _derived_tables(stmt)
        derived = set(derived_cols)
        local_names = ctes | cursors | derived | _ROWSET_FUNCS
        rels: dict[str, set] = {}          # alias / name → {table key or None (statement-local)}
        named: list[tuple[str, Optional[str]]] = []
        bm = _mask_brackets(stmt)
        matches = [(m.group(2), m.group(3)) for m in _TABLE_REF.finditer(stmt) if bm[m.start()] == stmt[m.start()]] \
            + _comma_tables(stmt)
        alias_defs = {unquote(a).lower() for _, a in matches if a} - SQL_KEYWORDS
        stmt_real: set[str] = set()
        stmt_locals: set[str] = set()      # local relations used by this statement (#t, @t, CTE, derived, rowset)
        ext_names: set[str] = set()        # aliases / names of three-part (db.schema.table) references
        for name, alias in matches:
            name = name.strip()
            parts = split_name(name)
            if not parts:
                continue
            last = parts[-1].lower()
            if last in SQL_KEYWORDS and len(parts) == 1 and not name.startswith(("[", '"')):
                continue
            alias = unquote(alias).lower() if alias else None
            # `UPDATE FD SET … FROM #FileData FD`, `DELETE d FROM App.X d`: the target is an alias of this statement.
            if len(parts) == 1 and alias is None and last in alias_defs and not name.startswith(("#", "@")):
                continue
            local = name.startswith(("#", "@")) or (len(parts) == 1 and last in local_names)
            if local:
                stmt_locals.add(name.lower() if name.startswith(("#", "@")) else last)
            key = None if local else object_key(name)
            if key and len(parts) == 3:
                # db.schema.table: possibly another database's copy (a snapshot / DWH table) whose columns differ
                # from this database's; its alias.column refs are linked only when the column exists here.
                ext_names.add(alias or last)
            if key:
                tables[key] = None
                stmt_real.add(key)
            if alias:
                rels.setdefault(alias, set()).add(key)
            named.append((name.lower() if local and len(parts) == 1 else last, key))
        for last, key in named:            # a table's own name works as an alias unless an explicit alias shadows it
            if last not in alias_defs:
                rels.setdefault(last, set()).add(key)
        for n in derived:
            rels.setdefault(n, set()).add(None)
        alias_names |= set(rels)
        for a, k in rels.items():
            meanings.setdefault(a, set()).update(k)
        resolved = {a: next(iter(k)) for a, k in rels.items() if len(k) == 1}   # ambiguous aliases are dropped

        for m in _QUALIFIED3.finditer(stmt):
            key = object_key(f"{m.group(1)}.{m.group(2)}")
            if key in stmt_real:
                uses.append((no, key.split(".")[-1], key, unquote(m.group(3)).lower(), False))
        for m in _QUALIFIED.finditer(stmt):
            a, c = unquote(m.group(1)).lower(), unquote(m.group(2)).lower()
            key = resolved.get(a)
            if key is None:
                continue
            if c == "*":
                star.add(key)
                continue
            uses.append((no, a, key, c, a in ext_names))
        if stmt_real:
            # Bare identifiers are linked to this statement's real tables (the linker keeps those that are columns
            # of one of them). Statement-local relations only lower the confidence: a name declared as a column of
            # a local table used here, or any name when a local relation's columns are unknown (TVF, SELECT *,
            # SELECT … INTO #t), might be that relation's column instead.
            stmt_locals |= derived
            local_cols: set[str] = set()
            unknown = bool(re.search(rf"\b(?:FROM|JOIN|APPLY)\s+{_QNAME}\s*\(", bm, re.I))
            for ln in stmt_locals:
                cols = (local_tables.get(ln, None) if ln[:1] in "#@" else
                        cte_cols.get(ln) if ln in cte_cols else derived_cols.get(ln) if ln in derived_cols else None)
                if cols is None:
                    unknown = unknown or ln not in cursors
                else:
                    local_cols |= cols
            # A keyword is only a column name when bracketed (`[Action]`) or one that DML never uses as a keyword.
            names = {g1.lower() if g1 else g2.lower() for g1, g2 in _IDENT.findall(stmt)
                     if g1 or g2.lower() not in SQL_KEYWORDS or g2.lower() in _COLUMN_LIKE_KEYWORDS}
            names -= set(rels) | cursors | _ROWSET_FUNCS
            idents |= names
            if names:
                low = sorted(names) if unknown else sorted(names & local_cols)
                high = [] if unknown else sorted(names - local_cols)
                ident_groups.append({"tables": sorted(stmt_real), "idents": high, "low": low})
        for m in _INSERT_COLS.finditer(stmt):
            if not m.group(1).lstrip().startswith(("#", "@")):
                inserts[object_key(m.group(1))] = _col_list(m.group(2))
        for m in _INSERT_NOCOLS.finditer(stmt):
            if not m.group(1).lstrip().startswith(("#", "@")):
                inserts.setdefault(object_key(m.group(1)), ["*"])
        if re.search(r"\bSELECT\s+(?:DISTINCT\s+)?(?:TOP\s*\(?\d+\)?\s+)?\*", stmt, re.I):
            star |= stmt_real
        for m in _EXEC.finditer(stmt):
            if not m.group(1).startswith("@"):
                exec_params.setdefault(object_key(m.group(1)), []).append(_exec_args(stmt[m.end():]))

    procs = sorted({object_key(m.group(1)) for m in _EXEC.finditer(s)
                    if not unquote(split_name(m.group(1))[-1]).lower().startswith(("sp_executesql", "sp_rename"))
                    and not m.group(1).startswith("@")})
    # The output keeps the familiar [alias, column] shape. An alias that names different relations in different
    # statements is emitted per statement (`m#3`), so it can never borrow another statement's table.
    soft: list[list[str]] = []
    for no, a, key, c, is_soft in uses:
        if len(meanings.get(a, {key})) > 1:
            a = f"{a}#{no}"
        aliases[a] = key
        (soft if is_soft else qualified).append([a, c])
    seen: set[tuple] = set()
    qualified = [q for q in qualified if not (tuple(q) in seen or seen.add(tuple(q)))]
    soft = [q for q in soft if not (tuple(q) in seen or seen.add(tuple(q)))]
    idents -= SQL_KEYWORDS | alias_names | cursors | ctes | _ROWSET_FUNCS
    return {"tables": list(tables), "aliases": aliases, "qualified": qualified, "idents": sorted(idents),
            "procs": procs, "inserts": inserts, "star": sorted(star),
            "ident_groups": _merge_groups(ident_groups, cursors),
            "qualified_soft": soft,     # alias.column through db.schema.table: linked only if the column exists
            "exec_params": {k: v for k, v in exec_params.items() if k in procs}}


_COLUMN_LIKE_KEYWORDS = {"action", "close", "open"}


def _merge_groups(groups: list[dict], drop: set[str]) -> list[dict]:
    """One group per distinct table set; a name is high-confidence for the set if any statement used it so."""
    merged: dict[tuple, dict] = {}
    for g in groups:
        m = merged.setdefault(tuple(g["tables"]), {"tables": g["tables"], "idents": set(), "low": set()})
        m["idents"] |= set(g["idents"]) - drop
        m["low"] |= set(g["low"]) - drop
    out = []
    for m in merged.values():
        low = m["low"] - m["idents"]
        if m["idents"] or low:
            out.append({"tables": m["tables"], "idents": sorted(m["idents"]), "low": sorted(low)})
    return out


def _declared_local_tables(s: str) -> dict[str, set[str]]:
    """`DECLARE @t TABLE (…)` / `CREATE TABLE #t (…)` → their declared column names."""
    out: dict[str, set[str]] = {}
    for m in re.finditer(r"\b(?:DECLARE\s+(@[\w@#$]+)\s+(?:AS\s+)?TABLE|CREATE\s+TABLE\s+(#[\w#$@]+))\s*\(", s, re.I):
        try:
            body, _ = _paren_body(s, m.end() - 1)
        except ValueError:
            continue
        cols = {c["name"].lower() for c in (parse_column_def(i) for i in _top_level_split(body)) if c}
        out[(m.group(1) or m.group(2)).lower()] = cols
    return out


def _cte_columns(s: str) -> dict[str, Optional[set[str]]]:
    out: dict[str, Optional[set[str]]] = {}
    for m in re.finditer(rf"(?:\bWITH|,)\s*({_NAME})\s*(\([^)]*\))?\s+AS\s*\(", s, re.I):
        name = unquote(m.group(1)).lower()
        if name in SQL_KEYWORDS:
            continue
        if m.group(2):
            out[name] = set(_col_list(m.group(2)[1:-1]))
            continue
        try:
            body, _ = _paren_body(s, m.end() - 1)
        except ValueError:
            continue
        out[name] = _subquery_columns(body)
    return out


def _derived_tables(stmt: str) -> dict[str, Optional[set[str]]]:
    """Derived tables `(SELECT …) [AS] X [(cols)]` of a statement → the columns they introduce (None: unknown).
    A `)` followed by a name is only a derived table when the parenthesis holds a query (not `ISNULL(a, 0) Total`)."""
    if ")" not in stmt:
        return {}
    masked = _mask(stmt)
    open_of: dict[int, int] = {}
    stack: list[int] = []
    for m in re.finditer(r"[()]", masked):
        if m.group(0) == "(":
            stack.append(m.start())
        elif stack:
            open_of[m.start()] = stack.pop()
    out: dict[str, Optional[set[str]]] = {}
    for m in re.finditer(rf"\)\s*(?:AS\s+)?({_NAME})(\s*\([^)]*\))?", stmt, re.I):
        name = unquote(m.group(1)).lower()
        if name in SQL_KEYWORDS or m.start() not in open_of:
            continue
        op = open_of[m.start()]
        inner = stmt[op + 1:m.start()]
        if not re.match(r"\s*(?:SELECT|WITH|VALUES)\b", inner, re.I):
            continue
        if not re.search(r"\b(?:FROM|JOIN|APPLY|USING)\s*$", masked[max(0, op - 30):op], re.I):
            continue                     # `(SELECT … FOR JSON PATH) AS Col`: a scalar subquery's column alias
        if m.group(2):
            out[name] = set(_col_list(m.group(2).strip()[1:-1]))
        elif re.match(r"\s*VALUES\b", inner, re.I):
            out[name] = None
        else:
            out[name] = _subquery_columns(inner)
    return out


def _exec_args(text: str) -> Optional[list[str]]:
    """Parameter names passed by `EXEC proc @a = 1, @b = @x OUTPUT`; None when any argument is positional."""
    names = []
    for item in _top_level_split(text.strip().rstrip(";")):
        am = re.match(r"@([\w@#$]+)\s*=", item)
        if not am:
            return None
        names.append(am.group(1).lower())
    return names


_FROM_END = re.compile(
    r"\b(?:WHERE|GROUP|ORDER|HAVING|UNION|EXCEPT|INTERSECT|OPTION|FOR|SELECT|INSERT|UPDATE|DELETE|MERGE|SET|INTO|"
    r"WINDOW|OUTPUT|RETURN|IF|ELSE|BEGIN|END|DECLARE|EXEC|EXECUTE|WHILE|WHEN|THEN|PIVOT|UNPIVOT)\b|;|\)", re.I)
_COMMA_ITEM = re.compile(rf"({_QNAME})(?:\s+(?:AS\s+)?(?!{_ALIAS_STOP})({_NAME}))?", re.I)


def _comma_tables(stmt: str) -> list[tuple[str, Optional[str]]]:
    """(name, alias) of the 2nd, 3rd … relations of an old-style comma join: `FROM App.H H, App.Det D`."""
    if "," not in stmt or not re.search(r"\bFROM\b", stmt, re.I):
        return []
    masked = _mask(stmt)
    depths = _depths(masked)
    out = []
    for m in re.finditer(r"\bFROM\b", masked, re.I):
        d, end = depths[m.start()], len(stmt)
        for t in _FROM_END.finditer(masked, m.end()):
            if depths[t.start()] == d:
                end = t.start()
                break
        for item, _ in _split_pos(stmt[m.end():end])[1:]:
            im = _COMMA_ITEM.match(item)
            if im and not item[im.end(1):].lstrip().startswith("(") and not im.group(1).startswith("("):
                out.append((im.group(1), im.group(2)))
    return out


# ── replay ops → schema state → graph facts ──────────────────────────────────

def empty_schema() -> dict:
    return {"tables": {}, "modules": {}, "types": {}}


def apply_ops(state: dict, ops: Iterable[dict], repo: str, path: str) -> None:
    tables, modules, types = state["tables"], state["modules"], state.setdefault("types", {})
    for op in ops:
        where = {"repo": repo, "file": path, "line": op.get("line", 0)}
        kind = op["op"]
        t = tables.get(op.get("table", ""))
        # The dev DB snapshot wins on structure, but keep the repo's source location for links.
        existing = t if kind == "create_table" else modules.get(op.get("name", "")) if kind == "module" else None
        own_where = where
        if repo == DEVDB and existing is not None and existing.get("repo") != DEVDB:
            where = {k: existing[k] for k in ("repo", "file", "line")}
        if kind == "create_table":
            cols = {}
            for c in op["columns"]:
                # each column at its own line; columns only in the dev DB (drift) point at the dev DB
                loc = {**own_where, "line": c.get("line") or own_where["line"]}
                old_col = (t or {}).get("columns", {}).get(c["name"].lower())
                if repo == DEVDB and old_col and old_col.get("repo") != DEVDB:
                    loc = {k: old_col[k] for k in ("repo", "file", "line")}
                cols[c["name"].lower()] = {**c, **loc, "changed_by": "create_table"}
            tbl = {"key": op["table"], "name": op["name"], "columns": cols, "uniques": [], "fks": [],
                   "indexes": [], **where}
            for c in op["columns"]:
                if c.get("fk"):
                    tbl["fks"].append({"columns": [c["name"].lower()], **c["fk"]})
                if c.get("unique"):
                    tbl["uniques"].append([c["name"].lower()])
            for con in op["constraints"]:
                _apply_constraint(tbl, con, where)
            tables[op["table"]] = tbl
        elif kind == "add_column" and t is not None:
            c = op["column"]
            t["columns"][c["name"].lower()] = {**c, **where, "line": c.get("line") or where["line"],
                                              "changed_by": "add_column", "added": True}
            if c.get("fk"):
                t["fks"].append({"columns": [c["name"].lower()], **c["fk"]})
        elif kind == "drop_column" and t is not None:
            t["columns"].pop(op["column"], None)
        elif kind == "alter_column" and t is not None:
            c = op["column"]
            old = t["columns"].get(c["name"].lower(), {})
            t["columns"][c["name"].lower()] = {**old, "name": c["name"], "type": c["type"], "nullable": c["nullable"],
                                              **where, "changed_by": "alter_column"}
        elif kind == "rename_column" and t is not None and op["old"] in t["columns"]:
            col = t["columns"].pop(op["old"])
            t["columns"][op["new"].lower()] = {**col, "name": op["new"], **where, "changed_by": "rename_column",
                                               "renamed_from": op["old"]}
        elif kind == "rename_table" and t is not None:
            schema = op["table"].split(".")[0]
            new_key = f"{schema}.{op['new'].lower()}"
            tables[new_key] = {**tables.pop(op["table"]), "key": new_key, "name": f"{schema}.{op['new']}", **where}
        elif kind == "drop_table":
            tables.pop(op["table"], None)
        elif kind == "add_constraint" and t is not None:
            _apply_constraint(t, op["constraint"], where)
        elif kind == "create_index" and t is not None:
            t["indexes"].append({"name": op["name"], "columns": op["columns"], "unique": op["unique"], **where})
            if op["unique"]:
                t["uniques"].append(op["columns"])
        elif kind == "module":
            modules[op["name"]] = {**op, **where}
        elif kind == "drop_module":
            modules.pop(op["name"], None)
        elif kind == "create_type":
            types[op["type"]] = {"key": op["type"], "name": op["name"], **where,
                                 "columns": {c["name"].lower(): {**c, **where, "line": c.get("line") or where["line"]}
                                             for c in op["columns"]}}
        elif kind == "drop_type":
            types.pop(op["type"], None)


def _apply_constraint(t: dict, con: dict, where: dict) -> None:
    if con["kind"] == "unique":
        t["uniques"].append(con["columns"])
        t.setdefault("constraint_changes", []).append({**con, **where})
    elif con["kind"] == "pk":
        for c in con["columns"]:
            if c in t["columns"]:
                t["columns"][c]["pk"] = True
                t["columns"][c]["nullable"] = False
    elif con["kind"] == "fk":
        t["fks"].append({k: con[k] for k in ("columns", "ref_table", "ref_columns")} | where)
    elif con["kind"] == "default" and con["column"] in t["columns"]:
        t["columns"][con["column"]]["default"] = con["value"]


def build_schema(file_ops: list[tuple[str, str, list[dict]]], base: Optional[dict] = None) -> dict:
    """Replay [(repo, path, ops)] in order on top of `base` (deep-copied)."""
    state = copy.deepcopy(base) if base else empty_schema()
    for repo, path, ops in file_ops:
        apply_ops(state, ops, repo, path)
    return state


def column_id(table_key: str, col: str) -> str:
    return f"db:column:{table_key}.{col.lower()}"


def table_id(table_key: str) -> str:
    return f"db:table:{table_key}"


def module_id(key: str) -> str:
    return f"db:object:{key}"


def type_id(key: str) -> str:
    return f"db:type:{key}"


def type_column_id(key: str, col: str) -> str:
    return f"db:typecol:{key}.{col.lower()}"


def schema_facts(state: dict) -> FileFacts:
    """Turn a schema state into graph nodes/edges/refs."""
    facts = FileFacts(repo=DATABASE, path="__schema__")
    for key, t in state["tables"].items():
        tid = table_id(key)
        facts.nodes.append(Node(
            tid, "db_table", t["name"], t.get("repo", DATABASE), t.get("file", ""), t.get("line", 0), 0,
            sig_hash(sorted(t["columns"]), sorted(map(tuple, t["uniques"]))),
            {"uniques": t["uniques"], "fks": t["fks"], "indexes": t.get("indexes", []),
             "constraint_changes": t.get("constraint_changes", [])},
        ))
        for cname, c in t["columns"].items():
            cid = column_id(key, cname)
            facts.nodes.append(Node(
                cid, "db_column", f"{t['name']}.{c['name']}", c.get("repo", DATABASE), c.get("file", ""),
                c.get("line", 0), 0,
                sig_hash(canonical_type(c["type"]), c["nullable"], c.get("default") is not None, c.get("identity")),
                {"table": key, "type": c["type"], "nullable": c["nullable"], "default": c.get("default"),
                 "identity": c.get("identity", False), "pk": c.get("pk", False), "changed_by": c.get("changed_by"),
                 "renamed_from": c.get("renamed_from"), "computed": c.get("computed", False)},
            ))
            facts.edges.append(Edge(tid, cid, CONTAINS))
        for fk in t["fks"]:
            for src_col, dst_col in zip(fk["columns"], fk.get("ref_columns", [])):
                facts.edges.append(Edge(column_id(key, src_col), column_id(fk["ref_table"], dst_col), FOREIGN_KEY))
    for key, t in state.get("types", {}).items():
        tid = type_id(key)
        cols = t["columns"]
        facts.nodes.append(Node(
            tid, "db_type", t["name"], t.get("repo", DATABASE), t.get("file", ""), t.get("line", 0), 0,
            sig_hash(sorted((n, canonical_type(c["type"]), c["nullable"], c.get("default") is not None)
                            for n, c in cols.items())),
            {"columns": {n: c["type"] for n, c in cols.items()}, "table_type": True}))
        for cname, c in cols.items():
            cid = type_column_id(key, cname)
            facts.nodes.append(Node(
                cid, "db_type_column", f"{t['name']}.{c['name']}", c.get("repo", DATABASE), c.get("file", ""),
                c.get("line", 0), 0,
                sig_hash(canonical_type(c["type"]), c["nullable"], c.get("default") is not None, c.get("identity")),
                {"type_name": key, "type": c["type"], "nullable": c["nullable"], "default": c.get("default"),
                 "identity": c.get("identity", False)}))
            facts.edges.append(Edge(tid, cid, CONTAINS))
    for key, m in state["modules"].items():
        mid = module_id(key)
        attrs = {"on_table": m.get("on_table", "")}
        if m["kind"] == "proc":
            attrs.update(params=m.get("params"), outputs=m.get("outputs"))
            if m.get("outputs_ambiguous"):
                attrs["outputs_ambiguous"] = True
        if m.get("refs", {}).get("exec_params"):
            attrs["exec_params"] = m["refs"]["exec_params"]     # named parameters this module passes to procs
        facts.nodes.append(Node(mid, f"db_{m['kind']}", m["display"], m.get("repo", DATABASE), m.get("file", ""),
                                m.get("line", 0), 0, m["body_hash"], attrs))
        for tkey in m.get("types", []):          # table-valued parameters (`@p dbo.X READONLY`)
            if tkey in state.get("types", {}):
                facts.edges.append(Edge(mid, type_id(tkey), REFERENCES))
        facts.refs.append(Ref(mid, "sqlrefs", "", m["refs"]))
        if m.get("on_table"):
            facts.refs.append(Ref(mid, "sql_table", m["on_table"]))
    return facts


def index_sql(path: str, source: str, repo: str = DATABASE) -> FileFacts:
    """Per-file facts for the cache: only the ops; nodes are built by replaying all files."""
    return FileFacts(repo=repo, path=path, extra={"ops": parse_sql_file(source)})


DEVDB_PATH = "__devdb__"


def devdb_facts(ops: list[dict]) -> FileFacts:
    return FileFacts(repo=DEVDB, path=DEVDB_PATH, extra={"ops": ops})
