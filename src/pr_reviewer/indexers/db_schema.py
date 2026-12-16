"""Dev SQL Server introspection — structure only, never row data.

Reads tables, columns, keys, unique indexes and module definitions (procs, views,
functions, triggers) from the system catalog and converts them into the same
operation format the SQL file indexer produces.
"""
from __future__ import annotations

import re
from urllib.parse import unquote as url_unquote, urlparse

from .sql import module_op

_COLUMNS = """
SELECT s.name, t.name, c.name, ty.name, c.max_length, c.precision, c.scale,
       c.is_nullable, c.is_identity, c.is_computed, dc.definition, c.column_id
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
JOIN sys.columns c ON c.object_id = t.object_id
JOIN sys.types ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.default_constraints dc ON dc.object_id = c.default_object_id
WHERE t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id
"""

_KEYS = """
SELECT s.name, t.name, i.name, i.is_primary_key, i.is_unique, i.is_unique_constraint, c.name, ic.key_ordinal
FROM sys.indexes i
JOIN sys.tables t ON t.object_id = i.object_id
JOIN sys.schemas s ON s.schema_id = t.schema_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE t.is_ms_shipped = 0 AND (i.is_unique = 1 OR i.is_primary_key = 1) AND ic.is_included_column = 0
ORDER BY s.name, t.name, i.name, ic.key_ordinal
"""

_FKS = """
SELECT ps.name, pt.name, pc.name, rs.name, rt.name, rc.name, fk.name
FROM sys.foreign_key_columns fkc
JOIN sys.foreign_keys fk ON fk.object_id = fkc.constraint_object_id
JOIN sys.tables pt ON pt.object_id = fkc.parent_object_id
JOIN sys.schemas ps ON ps.schema_id = pt.schema_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.tables rt ON rt.object_id = fkc.referenced_object_id
JOIN sys.schemas rs ON rs.schema_id = rt.schema_id
JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id
"""

_MODULES = """
SELECT s.name, o.name, o.type, m.definition
FROM sys.sql_modules m
JOIN sys.objects o ON o.object_id = m.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE o.is_ms_shipped = 0 AND o.type IN ('P', 'V', 'FN', 'IF', 'TF', 'TR')
"""

_MODULE_KIND = {"P": "PROCEDURE", "V": "VIEW", "FN": "FUNCTION", "IF": "FUNCTION", "TF": "FUNCTION", "TR": "TRIGGER"}


def parse_connection(conn: str) -> dict:
    """Accepts `mssql://user:pass@host:1433/db` or ADO/ODBC style `Server=host,1433;Database=db;User Id=..;Password=..`."""
    if "://" in conn:
        u = urlparse(conn)
        return {"server": u.hostname or "localhost", "port": u.port or 1433, "user": url_unquote(u.username or ""),
                "password": url_unquote(u.password or ""), "database": u.path.lstrip("/")}
    kv = {}
    for part in conn.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            kv[k.strip().lower()] = v.strip().strip("{}")
    server = kv.get("server") or kv.get("data source") or kv.get("address") or "localhost"
    server = re.sub(r"^tcp:", "", server, flags=re.I)
    host, _, port = server.partition(",")
    return {"server": host, "port": int(port or 1433), "user": kv.get("user id") or kv.get("uid") or kv.get("user", ""),
            "password": kv.get("password") or kv.get("pwd", ""),
            "database": kv.get("database") or kv.get("initial catalog", "")}


def _type_text(name: str, max_length: int, precision: int, scale: int) -> str:
    n = name.upper()
    if n in ("VARCHAR", "CHAR", "VARBINARY", "BINARY"):
        return f"{n}({'MAX' if max_length == -1 else max_length})"
    if n in ("NVARCHAR", "NCHAR"):
        return f"{n}({'MAX' if max_length == -1 else max_length // 2})"
    if n in ("DECIMAL", "NUMERIC"):
        return f"{n}({precision},{scale})"
    if n in ("DATETIME2", "TIME", "DATETIMEOFFSET") and scale not in (7, None):
        return f"{n}({scale})"
    return n


def introspect(conn_str: str, timeout: int = 30) -> list[dict]:
    """Return schema operations describing the dev DB's structure."""
    import pymssql  # optional dependency (installed in the Docker image)

    p = parse_connection(conn_str)
    conn = pymssql.connect(server=p["server"], port=p["port"], user=p["user"], password=p["password"],
                           database=p["database"], login_timeout=timeout, timeout=timeout)
    try:
        cur = conn.cursor()
        tables: dict[str, dict] = {}
        cur.execute(_COLUMNS)
        for schema, table, col, typ, max_len, prec, scale, nullable, identity, computed, default, _ in cur.fetchall():
            key = f"{schema}.{table}".lower()
            t = tables.setdefault(key, {"op": "create_table", "table": key, "name": f"{schema}.{table}",
                                        "columns": [], "constraints": [], "line": 0})
            t["columns"].append({"name": col, "type": _type_text(typ, max_len, prec, scale), "nullable": bool(nullable),
                                 "default": default, "identity": bool(identity), "pk": False, "unique": False,
                                 "computed": bool(computed)})
        cur.execute(_KEYS)
        groups: dict[tuple, dict] = {}
        for schema, table, idx, is_pk, is_unique, _, col, _ in cur.fetchall():
            g = groups.setdefault((f"{schema}.{table}".lower(), idx), {"pk": bool(is_pk), "cols": []})
            g["cols"].append(col.lower())
        for (key, _), g in groups.items():
            if key in tables:
                tables[key]["constraints"].append({"kind": "pk" if g["pk"] else "unique", "columns": g["cols"]})
        cur.execute(_FKS)
        fks: dict[tuple, dict] = {}
        for ps, pt, pc, rs, rt, rc, name in cur.fetchall():
            f = fks.setdefault((f"{ps}.{pt}".lower(), name), {"kind": "fk", "columns": [], "ref_table": f"{rs}.{rt}".lower(),
                                                              "ref_columns": []})
            f["columns"].append(pc.lower())
            f["ref_columns"].append(rc.lower())
        for (key, _), f in fks.items():
            if key in tables:
                tables[key]["constraints"].append(f)
        ops = list(tables.values())
        cur.execute(_MODULES)
        for schema, name, otype, definition in cur.fetchall():
            if definition:
                ops.append({**module_op(_MODULE_KIND[otype.strip()], f"{schema}.{name}", definition), "line": 0})
        return ops
    finally:
        conn.close()
