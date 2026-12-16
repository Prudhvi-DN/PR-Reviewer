"""Regression tests for the second SQL review round: release-script overlays, statement splitting, proc outputs,
dev-DB replay, rename pairing, table types, performance."""
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.diff import graph_diff
from pr_reviewer.analysis.impact import compute_impact
from pr_reviewer.analysis.rules import RuleContext, contract_changes, run_rules
from pr_reviewer.builder import build_graph, overlay_many
from pr_reviewer.indexers import index_file
from pr_reviewer.indexers.sql import (canonical_type, devdb_facts, extract_sql_refs, parse_sql_file, proc_outputs,
                                      split_statements, statement_ops)


def _facts(files):
    return {("database", p): index_file("database", p, t) for p, t in files.items()}


def _mod(sql):
    return next(o for o in parse_sql_file(sql) if o["op"] == "module")


def _review(files, changes, layout="path", extra_facts=None):
    f = _facts(files)
    f.update(extra_facts or {})
    b0 = build_graph(f, sql_layout=layout)
    b1 = overlay_many(b0, {"database": changes})
    diff = graph_diff(b0.graph, b1.graph)
    cs = ChangeSet(role="database", files=changes)
    ctx = RuleContext(b0.graph, b1.graph, diff, compute_impact(b0.graph, b1.graph, diff), cs)
    return b0, b1, diff, run_rules(ctx)


# ── 1. a touched release script must not re-apply its unchanged ops ──────────

REL = "Releases/1_20/x.sql"
REL_FILES = {
    "Tables/T.sql": "CREATE TABLE dbo.T (Id INT NOT NULL, X NVARCHAR(200) NULL)\n",
    "Stored Procedures/P.sql": "CREATE PROCEDURE dbo.P AS SELECT Id, X FROM dbo.T\n",
    "Stored Procedures/Q.sql": "CREATE PROCEDURE dbo.Q AS EXEC dbo.P\n",
    REL: "DROP PROCEDURE IF EXISTS dbo.P\nGO\nALTER TABLE dbo.T ALTER COLUMN X NVARCHAR(50) NULL\nGO\n",
}


@pytest.mark.parametrize("layout", ["ssdt", "path"])
def test_touched_release_script_reapplies_nothing(layout):
    head = REL_FILES[REL] + "PRINT 'done'\n"
    _, _, diff, findings = _review(REL_FILES, [FileChange(REL, "modified", None, REL_FILES[REL], head)], layout)
    assert diff == {}, {k: (c.change, c.details) for k, c in diff.items()}
    assert findings == [], [(f.rule, f.title) for f in findings]


def test_new_destructive_op_in_release_script_is_reported_in_path_layout():
    files = {**REL_FILES, REL: "PRINT 'start'\n"}
    head = files[REL] + "GO\nALTER TABLE dbo.T ALTER COLUMN X NVARCHAR(50) NULL\nGO\nDROP PROCEDURE IF EXISTS dbo.P\n"
    _, _, diff, findings = _review(files, [FileChange(REL, "modified", None, files[REL], head)], "path")
    assert diff["db:column:dbo.t.x"].change == "modified"
    assert diff["db:object:dbo.p"].change == "removed"
    rules = {f.rule for f in findings}
    assert "db-type-change" in rules and "broken-reference" in rules, rules


def test_ssdt_release_script_does_not_override_definition_but_is_flagged():
    files = {**REL_FILES, REL: "PRINT 'start'\n"}
    head = files[REL] + "GO\nALTER TABLE dbo.T ALTER COLUMN X NVARCHAR(50) NULL\nGO\nALTER TABLE dbo.T DROP COLUMN Id\n"
    _, b1, diff, findings = _review(files, [FileChange(REL, "modified", None, files[REL], head)], "ssdt")
    assert b1.schema["tables"]["dbo.t"]["columns"]["x"]["type"] == "NVARCHAR(200)"
    assert "id" in b1.schema["tables"]["dbo.t"]["columns"]
    assert diff == {}
    risk = [f for f in findings if f.rule == "db-script-data-loss"]
    assert len(risk) == 2, [(f.rule, f.title) for f in findings]
    assert all(f.file == REL for f in risk)
    assert {f.line for f in risk} == {3, 5}
    # narrowing a column is "verify" (medium); dropping one that other objects still use is high and names its users
    by_line = {f.line: f for f in risk}
    assert by_line[3].severity == "medium"
    assert by_line[5].severity == "high" and "still use" in by_line[5].title and by_line[5].evidence


def test_added_release_script_applies_all_ops_in_path_layout():
    new = "Releases/1_21/y.sql"
    head = "ALTER TABLE dbo.T ALTER COLUMN X NVARCHAR(50) NULL\n"
    _, _, diff, _ = _review(REL_FILES | {REL: "PRINT 1\n"}, [FileChange(new, "added", None, None, head)], "path")
    assert diff["db:column:dbo.t.x"].details == ["type: NVARCHAR(200) → NVARCHAR(50)"]


# ── 2. ON only blocks a split for FK actions ─────────────────────────────────

def test_update_after_join_on_line_is_a_new_statement():
    r = extract_sql_refs("SELECT @a = WK.X FROM App.S S JOIN App.W WK ON WK.SId = S.Id\n"
                         "UPDATE D SET D.F = 1 FROM App.Data D WHERE D.Id = 1")
    assert r["tables"] == ["app.s", "app.w", "app.data"], r["tables"]


def test_fk_actions_and_trigger_events_do_not_split():
    stmts = split_statements("CREATE TABLE dbo.A (Id INT, B INT REFERENCES dbo.B (Id) ON DELETE CASCADE ON UPDATE NO ACTION)")
    assert len(stmts) == 1, stmts
    stmts = split_statements("DECLARE c CURSOR FOR SELECT a FROM dbo.T FOR UPDATE OF a")
    assert len(stmts) == 1, stmts
    stmts = split_statements("MERGE dbo.T t USING dbo.S s ON t.Id = s.Id WHEN MATCHED THEN UPDATE SET t.a = s.a "
                             "WHEN NOT MATCHED THEN INSERT (a) VALUES (s.a);")
    assert len(stmts) == 1, stmts


REAL_REPO = Path(os.environ.get("PRR_REAL_DB_REPO", "/repo"))
REAL_PROCS = ["App.CpAgentSkillBulkFileDataValidate", "App.CpForecastWorkloadBulkFileDataValidate",
              "CpGetPlanCompareSummary", "CpPlanShrinkageUseTrendsConfirm", "App.CpPlanShrinkageUseTrendsConfirmSave",
              "App.CpGlobalWhatIfUpdateScenario", "App.CpUpdateBillableTraining"]


def _real(path):
    raw = subprocess.run(["git", "-C", str(REAL_REPO), "show", f"origin/develop:{path}"], capture_output=True).stdout
    return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", "replace")


@pytest.mark.skipif(not (REAL_REPO / ".git").exists(), reason="real SSDT repo not mounted at /repo")
@pytest.mark.parametrize("proc", REAL_PROCS)
def test_real_procs_emit_no_one_part_junk_tables(proc):
    names = subprocess.run(["git", "-C", str(REAL_REPO), "ls-tree", "-r", "--name-only", "origin/develop", "Tables/"],
                           capture_output=True, text=True).stdout.split("\n")
    real = {n.rsplit("/", 1)[-1][:-4].lower() for n in names if n.lower().endswith(".sql")}
    op = _mod(_real(f"Stored Procedures/{proc}.sql"))
    junk = [t for t in op["refs"]["tables"]
            if re.fullmatch(r"dbo\.\w{1,3}", t) and t not in real and t.split(".")[1] not in real]
    assert junk == [], junk


# ── 3. CASE … END inside a long select list is linear ────────────────────────

def test_proc_outputs_with_many_case_columns_is_linear():
    body = "SELECT " + ",\n".join(f"CASE WHEN a = {i} THEN 1 END AS c{i}" for i in range(8000)) + "\nFROM dbo.T\n"
    t = time.time()
    out = proc_outputs(body)
    assert time.time() - t < 1.0
    assert len(out) == 8000 and out[-1] == "c7999"


# ── 4. dev-DB snapshot structure survives a re-created table ─────────────────

def _col(name, typ, pk=False):
    return {"name": name, "type": typ, "nullable": not pk, "default": None, "identity": False, "pk": pk,
            "unique": False}


def test_recreated_table_keeps_devdb_structure():
    base = "CREATE TABLE dbo.T (Id INT NOT NULL PRIMARY KEY, D DATETIME2(7) NULL, Amt DECIMAL NULL)\n"
    dev = [{"op": "create_table", "table": "dbo.t", "name": "dbo.T", "line": 0,
            "constraints": [{"kind": "pk", "columns": ["id"]}],
            "columns": [_col("Id", "INT", True), _col("D", "DATETIME2"), _col("Amt", "DECIMAL(18,0)"),
                        _col("Drift", "INT")]}]
    head = base.replace("Amt DECIMAL NULL", "Amt DECIMAL NULL, Note NVARCHAR(10) NULL")
    _, b1, diff, _ = _review({"Tables/T.sql": base}, [FileChange("Tables/T.sql", "modified", None, base, head)],
                             extra_facts={("devdb", "__devdb__"): devdb_facts(dev)})
    assert {k: c.change for k, c in diff.items() if k.startswith("db:column")} == {"db:column:dbo.t.note": "added"}
    assert "drift" in b1.schema["tables"]["dbo.t"]["columns"]
    # a real change in the PR is still seen, on top of the dev-DB structure
    head2 = base.replace("D DATETIME2(7) NULL", "D DATETIME2(7) NOT NULL")
    _, _, diff, _ = _review({"Tables/T.sql": base}, [FileChange("Tables/T.sql", "modified", None, base, head2)],
                            extra_facts={("devdb", "__devdb__"): devdb_facts(dev)})
    assert {k: c.details for k, c in diff.items()} == {"db:column:dbo.t.d": ["nullable: True → False"]}


@pytest.mark.parametrize("a,b", [("DATETIME2", "DATETIME2(7)"), ("DECIMAL", "DECIMAL(18,0)"), ("numeric", "NUMERIC(18, 0)"),
                                 ("VARCHAR", "VARCHAR(1)"), ("NVARCHAR", "nvarchar(1)"), ("FLOAT", "FLOAT(53)"),
                                 ("TIME", "TIME(7)"), ("DATETIMEOFFSET", "DATETIMEOFFSET(7)"), ("INT", "INTEGER"),
                                 ("DECIMAL(10)", "DECIMAL(10,0)"), ("[nvarchar](50)", "NVARCHAR(50)")])
def test_equivalent_type_spellings(a, b):
    assert canonical_type(a) == canonical_type(b)


def test_type_spelling_only_change_is_not_a_diff():
    base = "CREATE TABLE dbo.T (Id INT NOT NULL, D DATETIME2 NULL, Amt DECIMAL NULL)\n"
    head = "CREATE TABLE dbo.T (Id INTEGER NOT NULL, D DATETIME2(7) NULL, Amt DECIMAL(18, 0) NULL)\n"
    _, _, diff, findings = _review({"Tables/T.sql": base}, [FileChange("Tables/T.sql", "modified", None, base, head)])
    assert diff == {} and findings == []


# ── 5. line-based rename pairing needs the same file ─────────────────────────

def test_same_line_in_different_files_is_not_a_rename():
    files = {"Tables/A.sql": "CREATE TABLE dbo.A (\n Id INT NOT NULL,\n Old1 NVARCHAR(10) NULL,\n X INT NULL)\n",
             "Releases/r1.sql": "SELECT 1\n"}
    changes = [FileChange("Tables/A.sql", "modified", None, files["Tables/A.sql"],
                          "CREATE TABLE dbo.A (\n Id INT NOT NULL,\n X INT NULL)\n"),
               FileChange("Releases/r1.sql", "modified", None, files["Releases/r1.sql"],
                          "SELECT 1\n\nALTER TABLE dbo.A ADD Unrelated NVARCHAR(10) NULL\n")]
    _, _, diff, _ = _review(files, changes)
    assert diff["db:column:dbo.a.old1"].renamed_to is None
    assert diff["db:column:dbo.a.unrelated"].renamed_from is None


# ── 6. deleting a table type file drops the type ─────────────────────────────

def test_deleted_type_file_drops_the_type():
    files = {"User Defined Types/TT.sql": "CREATE TYPE dbo.TT AS TABLE (Id INT NOT NULL)\n",
             "Stored Procedures/P.sql": "CREATE PROCEDURE dbo.P @t dbo.TT READONLY AS SELECT Id FROM @t\n"}
    _, b1, diff, _ = _review(files, [FileChange("User Defined Types/TT.sql", "deleted", None,
                                                files["User Defined Types/TT.sql"], None)])
    assert "db:type:dbo.tt" not in b1.graph.nodes
    assert diff["db:type:dbo.tt"].change == "removed"


# ── 7. which SELECT is the result set ────────────────────────────────────────

@pytest.mark.parametrize("body,expected", [
    ("BEGIN\n BEGIN TRY\n  SELECT Id, Name FROM dbo.T\n END TRY\n BEGIN CATCH\n"
     "  SELECT ERROR_MESSAGE() AS ErrorMessage\n END CATCH\nEND", ["id", "name"]),
    ("SELECT a, b FROM dbo.T\nSELECT @x\n", ["a", "b"]),
    ("SELECT a, b FROM dbo.T\nSELECT @@ROWCOUNT\n", ["a", "b"]),
    ("SELECT a, b INTO #t FROM dbo.T\nSELECT c FROM #t\n", ["c"]),
    ("IF EXISTS (SELECT 1 FROM dbo.T) SELECT a FROM dbo.T\n", ["a"]),
    ("IF EXISTS (SELECT z FROM dbo.T) RETURN\n", []),
])
def test_proc_outputs_pick_the_result_set(body, expected):
    assert _mod(f"CREATE PROCEDURE dbo.P @x INT AS\n{body}")["outputs"] == expected


def test_proc_outputs_on_different_branches_are_ambiguous():
    op = _mod("CREATE PROCEDURE dbo.P @a INT AS\nIF @a = 1\n  SELECT x FROM dbo.T\nELSE\n  SELECT x, y FROM dbo.T\n")
    assert op["outputs_ambiguous"] is True
    op = _mod("CREATE PROCEDURE dbo.P AS\nSELECT x, y FROM dbo.T\n")
    assert not op.get("outputs_ambiguous")


def test_ambiguous_result_change_is_medium():
    from pr_reviewer.analysis.impact import Impact
    from pr_reviewer.graph.model import CONTAINS, Edge, KnowledgeGraph, Node, Ref, REFERENCES
    from pr_reviewer.indexers.sql import build_schema, schema_facts
    from types import SimpleNamespace

    old = "CREATE PROCEDURE dbo.P @a INT AS\nIF @a = 1\n SELECT Name FROM dbo.C\nELSE\n SELECT Name, X FROM dbo.C\n"
    new = old.replace("SELECT Name, X", "SELECT Nm, X").replace("SELECT Name FROM", "SELECT Nm FROM")

    def graph(sql):
        g = KnowledgeGraph()
        g.add_facts([schema_facts(build_schema([("database", "p.sql", parse_sql_file(sql))]))])
        t = Node("cs:type:M.R", "cs_type", "R", "webapi", "M.cs", 1)
        p = Node("cs:property:M.R.Name", "cs_property", "Name", "webapi", "M.cs", 2, 2, "x", {"owner": "R"})
        c = Node("cs:method:S.Get", "cs_method", "Get", "webapi", "S.cs", 5, 9, "s", {"owner": "S"})
        for n in (t, p, c):
            g.add_node(n)
        g.add_edge(Edge(t.id, p.id, CONTAINS))
        g.record(Ref(c.id, "sql_proc", "dbo.p", {"result_type": "R"}), "db:object:dbo.p", 1.0, REFERENCES)
        return g
    g0, g1 = graph(old), graph(new)
    cs = SimpleNamespace(role="database", paths=set(), files=[], file=lambda p: None)
    f = next(f for f in contract_changes(RuleContext(g0, g1, graph_diff(g0, g1), Impact({}, []), cs))
             if f.rule == "db-proc-result-change")
    assert f.severity == "medium"


# ── 8. line numbers are not quadratic ────────────────────────────────────────

def test_long_insert_file_parses_fast():
    sql = "".join(f"INSERT INTO dbo.T (a) VALUES ({i})\n" for i in range(16000)) + "ALTER TABLE dbo.T ADD C INT NULL\n"
    t = time.time()
    ops = parse_sql_file(sql)
    assert time.time() - t < 1.5
    assert ops[-1]["op"] == "add_column" and ops[-1]["line"] == 16001


# ── 9. comma joins ───────────────────────────────────────────────────────────

def test_comma_join_aliases_are_captured():
    r = extract_sql_refs("UPDATE D SET D.V = 1 FROM App.H H, App.Det D WHERE H.Id = D.HId")
    assert sorted(r["tables"]) == ["app.det", "app.h"], r["tables"]
    assert ["d", "v"] in r["qualified"] and r["aliases"]["d"] == "app.det"
    r = extract_sql_refs("SELECT a.X FROM dbo.A a, dbo.B AS b, dbo.C WHERE a.Id = b.Id")
    assert sorted(r["tables"]) == ["dbo.a", "dbo.b", "dbo.c"], r["tables"]


# ── 10. module keywords inside string literals ──────────────────────────────

def test_module_keyword_in_string_literal_is_ignored():
    ops = parse_sql_file("INSERT INTO dbo.Log (Msg) VALUES (N'Alter view dbo.Report to add totals')\n"
                         "ALTER TABLE dbo.T ADD C INT NULL\n")
    assert [(o["op"], o.get("table") or o.get("name")) for o in ops] == [("add_column", "dbo.t")]


# ── 11. SQL callers passing named parameters ─────────────────────────────────

CALLEE = "CREATE PROCEDURE dbo.P @CustomerId INT AS SELECT 1 AS z\n"


@pytest.mark.parametrize("call,severity", [("EXEC dbo.P @CustomerId = 1", "high"),
                                           ("EXEC dbo.P 1", "medium")])
def test_sql_caller_params_are_checked(call, severity):
    files = {"Stored Procedures/P.sql": CALLEE, "Stored Procedures/Q.sql": f"CREATE PROCEDURE dbo.Q AS\n{call}\n"}
    head = CALLEE.replace("@CustomerId", "@CustId")
    _, _, _, findings = _review(files, [FileChange("Stored Procedures/P.sql", "modified", None, CALLEE, head)])
    f = next(f for f in findings if f.rule == "db-proc-params-change")
    assert f.severity == severity
    assert any(e.name == "dbo.Q" for e in f.evidence)


def test_exec_named_params_are_extracted():
    r = extract_sql_refs("EXEC dbo.P @A = 1, @B = @x OUTPUT; EXEC @rc = dbo.Q 1, 2; EXEC dbo.R")
    assert r["exec_params"] == {"dbo.p": [["a", "b"]], "dbo.q": [None], "dbo.r": [[]]}


# ── 12. trailing END strip and renames ───────────────────────────────────────

def test_trailing_end_strip_is_linear():
    t = time.time()
    statement_ops("DROP TABLE dbo.T" + " \n" * 20000 + "x")
    statement_ops("DROP TABLE dbo.T" + " " * 20000 + "END ; END")
    assert time.time() - t < 1.0
    ops = statement_ops("IF 1=1\nBEGIN\n DROP TABLE dbo.T\nEND;\nEND")
    assert [(o["op"], o["table"]) for o in ops] == [("drop_table", "dbo.t")]
    ops = statement_ops("ALTER TABLE dbo.T ADD Legend INT NULL\nEND")
    assert [o["column"]["name"] for o in ops] == ["Legend"]


def test_column_and_table_rename_in_same_script():
    files = {"Tables/T.sql": "CREATE TABLE dbo.T (Id INT NOT NULL, Old INT NULL)\n", "Migr/r.sql": "PRINT 1\n"}
    head = "PRINT 1\nGO\nEXEC sp_rename 'dbo.T.Old', 'New', 'COLUMN'\nGO\nEXEC sp_rename 'dbo.T', 'T2'\n"
    _, b1, diff, _ = _review(files, [FileChange("Migr/r.sql", "modified", None, files["Migr/r.sql"], head)])
    assert set(b1.schema["tables"]["dbo.t2"]["columns"]) == {"id", "new"}
    assert diff["db:table:dbo.t"].change == "removed" and diff["db:table:dbo.t2"].change == "added"


def test_bracketed_keywords_do_not_split_or_name_tables():
    r = extract_sql_refs("UPDATE A\n SET A.[End] = 1, A.[Start] = 2\n FROM #NewHireData A WHERE A.Id = 1")
    assert r["tables"] == [], r["tables"]
    r = extract_sql_refs("INSERT INTO @H ([Move to LOA], [Back from LOA]) SELECT a, b FROM dbo.T")
    assert r["tables"] == ["dbo.t"], r["tables"]


# ── bare column identifiers in statements that also use local relations ─────

def _groups(sql):
    r = extract_sql_refs(sql)
    return {(t, i, "low" if i in g["low"] else "high") for g in r["ident_groups"] for t in g["tables"]
            for i in g["idents"] + g["low"]}


def test_bare_columns_link_in_mixed_temp_and_real_statement():
    sql = ("DECLARE @Agents TABLE (AgentId INT)\nDECLARE @AgentActual TABLE (AgentId INT, DbColumn NVARCHAR(9), Actual FLOAT)\n"
           "INSERT INTO @AgentActual (AgentId, DbColumn, Actual)\n"
           "SELECT AgentId, DbColumn, Actual FROM (SELECT UserId AS AgentId, Kpi1, Kpi6 FROM App.UserKpiDataDay\n"
           "  WHERE [Date] = @d AND UserId IN (SELECT AgentId FROM @Agents)) AS A\n"
           "UNPIVOT (Actual FOR DbColumn IN (Kpi1, Kpi6)) AS U")
    g = _groups(sql)
    assert ("app.userkpidataday", "kpi6", "high") in g and ("app.userkpidataday", "userid", "high") in g, g


def test_assignment_select_and_param_where_link_columns():
    g = _groups("SELECT @x = Name FROM App.FmPlan WHERE Id = @FmPlanId")
    assert {("app.fmplan", "name", "high"), ("app.fmplan", "id", "high")} <= g, g
    g = _groups("UPDATE App.FmPlan SET Status = 1 WHERE Id = @FmPlanId")
    assert ("app.fmplan", "status", "high") in g and ("app.fmplan", "id", "high") in g


def test_local_columns_and_unknown_locals_lower_confidence():
    g = _groups("CREATE TABLE #t (Id INT, Total INT)\nINSERT INTO #t (Id, Total) SELECT Id, Amount FROM dbo.Orders")
    assert ("dbo.orders", "id", "low") in g and ("dbo.orders", "amount", "high") in g, g
    g = _groups("SELECT Amount FROM dbo.Orders o CROSS APPLY dbo.fnSplit(o.Tags) s")
    assert ("dbo.orders", "amount", "low") in g, g
    g = _groups("SELECT Amount FROM dbo.Orders JOIN #unknown u ON u.Id = Orders.Id")
    assert ("dbo.orders", "amount", "low") in g, g


def test_scalar_subquery_alias_is_not_a_derived_table():
    r = extract_sql_refs("SELECT Id, (SELECT Name FROM dbo.C FOR JSON PATH) AS Data, Data FROM dbo.Orders")
    assert any("data" in g["idents"] for g in r["ident_groups"]), r["ident_groups"]


def test_three_part_names_never_produce_does_not_exist():
    files = {"Tables/T.sql": "CREATE TABLE App.T (Id INT NOT NULL, Name INT NULL)\n",
             "Stored Procedures/P.sql": "CREATE PROCEDURE App.P AS\nUPDATE cp SET ToDate = 1 FROM [snap].[App].[T] cp "
                                        "WHERE cp.Name = 1 AND cp.ToDate IS NULL\n"}
    g = build_graph(_facts(files)).graph
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "sql_column"}
    assert res.get("app.t.name") == "db:column:app.t.name" and "app.t.todate" not in res, res


KPI_TABLE = "CREATE TABLE App.UserKpiDataDay (Id INT NOT NULL, UserId INT NOT NULL, [Date] DATE NULL, Kpi1 FLOAT NULL, Kpi6 FLOAT NULL)\n"
KPI_PROC = ("CREATE PROCEDURE App.GetAgentGrid @d DATE AS\nBEGIN\n"
            " DECLARE @Agents TABLE (AgentId INT)\n DECLARE @AgentActual TABLE (AgentId INT, DbColumn NVARCHAR(10), Actual FLOAT)\n"
            " INSERT INTO @AgentActual (AgentId, DbColumn, Actual)\n"
            " SELECT AgentId, DbColumn, Actual FROM (SELECT UserId AS AgentId, Kpi1, Kpi6 FROM App.UserKpiDataDay\n"
            "   WHERE [Date] = @d AND UserId IN (SELECT AgentId FROM @Agents)) AS A\n"
            " UNPIVOT (Actual FOR DbColumn IN (Kpi1, Kpi6)) AS U\n"
            " SELECT * FROM @AgentActual\nEND\n")


def test_dropping_column_used_only_bare_in_mixed_statement_is_reported():
    files = {"Tables/App.UserKpiDataDay.sql": KPI_TABLE, "Stored Procedures/App.GetAgentGrid.sql": KPI_PROC}
    head = KPI_TABLE.replace(", Kpi6 FLOAT NULL", "")
    _, _, diff, findings = _review(files, [FileChange("Tables/App.UserKpiDataDay.sql", "modified", None, KPI_TABLE, head)])
    assert diff["db:column:app.userkpidataday.kpi6"].change == "removed"
    f = next((f for f in findings if f.rule == "broken-reference"), None)
    assert f is not None, [(x.rule, x.title) for x in findings]
    assert "Kpi6" in f.title and any(e.name == "App.GetAgentGrid" for e in f.evidence)


@pytest.mark.skipif(not (REAL_REPO / ".git").exists(), reason="real SSDT repo not mounted at /repo")
@pytest.mark.parametrize("path,table,col", [
    ("Stored Procedures/GetTeamPerformanceAgentDataGridDay.sql", "app.userkpidataday", "kpi6"),
    ("Stored Procedures/FmCreatePlan.sql", "app.fmplan", "id"),
    ("Stored Procedures/GetKpiTrendKpiCompareWeek.sql", "app.userkpiscoreweek", "kpi12"),
])
def test_real_bare_column_patterns_are_linked(path, table, col):
    refs = _mod(_real(path))["refs"]
    assert any(table in g["tables"] and col in g["idents"] + g["low"] for g in refs["ident_groups"]), path
