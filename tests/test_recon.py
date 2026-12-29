import pytest
import recon
from conftest import ROOT, statements


def compare(run, rules="", trim=False, empty=False, src="RECON_SOURCE", tgt="RECON_TARGET", keys=None):
    recon.setup(run)
    s, t = recon.read_catalog(run, src), recon.read_catalog(run, tgt)
    plan = []
    for a, b in recon.pair_tables(s, t, False):
        key = recon.suggest_key(run, src, a, s[a]) if a and b else None
        plan.append((a, b, keys[a[1]] if keys and a and a[1] in keys else key))
    options = {"trim": trim, "empty_is_null": empty, "columns": recon.parse_rules(rules)}
    run_id = recon.run_comparison(run, src, tgt, None, None, plan, s, t, options)
    tables = {r["TABLE_NAME"]: r for r in recon.fetch(run, "TABLE_RESULTS", run_id)}
    checks = recon.fetch(run, "CHECKS", run_id)
    for name, r in tables.items():  # the check list must never contradict the table's status
        failed = any(c["STATUS"] == "FAIL" for c in checks if c["TABLE_NAME"] == name)
        assert failed == (r["STATUS"] != "MATCH"), name
    return run_id, tables, {(c["TABLE_NAME"], c["CHECK_NAME"]): c for c in checks}


def view(run, table, key, only_differences, src="RECON_SOURCE", tgt="RECON_TARGET", schema="SALES", **kw):
    s, t = recon.read_catalog(run, src), recon.read_catalog(run, tgt)
    name = (schema, table)
    cols, _ = recon.shared_columns(name, s[name], t[name], {"columns": {}})
    counts = [run(f"SELECT COUNT(*) AS N FROM {db}.{schema}.{table}")[0]["N"] for db in (src, tgt)]
    return recon.side_by_side(run, src, tgt, name, name, cols, key, only_differences, *counts, **kw)


def test_finds_every_planted_mistake_and_nothing_else(run):
    run_id, tables, checks = compare(run)
    scored = run(statements(ROOT / "sql/03_check_demo_result.sql")[0])
    assert len(scored) == 10 and [r for r in scored if r["RESULT"] != "Correct"] == []
    assert all(r["EXPECTED_COUNT"] > 0 for r in scored if "must pass" not in r["PLANTED_MISTAKE"])
    assert {t for t, r in tables.items() if r["STATUS"] == "MATCH"} == {"REGION", "NATION", "SUPPLIER"}
    changed = {(r["TABLE_NAME"], r["COLUMN_NAME"]) for r in recon.fetch(run, "COLUMN_RESULTS", run_id) if r["CHANGED_ROWS"]}
    assert changed == {("PART", "P_RETAILPRICE"), ("CUSTOMER", "C_NAME"), ("CUSTOMER", "C_COMMENT")}
    failed = {k for k, c in checks.items() if c["STATUS"] == "FAIL"}
    assert {c for t, c in failed if t == "ORDERS"} == {"Same data types", "Same row count", "Same column totals", "No missing rows"}
    assert {c for t, c in failed if t == "LINEITEM"} == {"Same row count", "Same column totals", "No added or lost copies"}
    assert checks["LINEITEM", "Key identifies each row"]["STATUS"] == "WARN"


def test_side_by_side(run, monkeypatch):
    assert len(view(run, "CUSTOMER", ["C_CUSTKEY"], True)) == 100
    assert len(view(run, "CUSTOMER", ["C_CUSTKEY"], False)) == 200
    comments = view(run, "CUSTOMER", ["C_CUSTKEY"], True, column="C_COMMENT")
    assert [(r["K0"], r["S3"], r["T3"]) for r in comments] == [(k, None, "") for k in (50, 100, 150, 200)]
    lost = view(run, "ORDERS", ["O_ORDERKEY"], True, issue="MISSING_IN_TARGET")
    assert len(lost) == 100 and all(r["S0"] and r["T0"] is None for r in lost)
    order_2 = [r["ISSUE"] for r in view(run, "LINEITEM", ["L_ORDERKEY", "L_LINENUMBER"], False, find="2") if r["K0"] == 2]
    assert order_2 == ["MATCH", "DUPLICATE_IN_TARGET"] * 3
    # Big tables: the shortcut that reads only the first rows must give the same rows as reading everything
    full = view(run, "ORDERS", ["O_ORDERKEY"], False)
    monkeypatch.setattr(recon, "VIEW_ROWS", 50)
    assert view(run, "ORDERS", ["O_ORDERKEY"], False) == full[:50]


def test_accepted_differences_pass(run):
    _, tables, checks = compare(run, "PART.P_RETAILPRICE = 0.5\nCUSTOMER.C_NAME = ignore", empty=True)
    assert tables["PART"]["STATUS"] == tables["CUSTOMER"]["STATUS"] == "MATCH"
    assert "C_NAME" in checks["CUSTOMER", "Same values in every column"]["DETAIL"]


def test_no_key_and_bad_key(run):
    _, tables, checks = compare(run, keys={"PART": None, "CUSTOMER": ["NOPE"]})
    part = tables["PART"]
    assert part["STATUS"] == "DIFFERENT" and part["MISSING_ROWS"] == part["EXTRA_ROWS"] == 75
    assert checks["PART", "Same values in every column"]["STATUS"] == "SKIPPED"
    assert tables["CUSTOMER"]["STATUS"] == "ERROR" and "NOPE" in tables["CUSTOMER"]["NOTE"]


def test_awkward_data(run):
    """Empty keys, extra rows, source duplicates, quoted names, and extra tables or columns."""
    for db in ("A", "B"):
        run(f"CREATE DATABASE {db}")
        run(f"CREATE SCHEMA {db}.S")
    run('CREATE TABLE A.S.X (ID NUMBER(10,0), "Mixed Name" VARCHAR, GONE NUMBER)')
    run('CREATE TABLE B.S.X (ID NUMBER(12,2), "Mixed Name" VARCHAR, ADDED NUMBER)')
    run("INSERT INTO A.S.X VALUES (NULL, 'n', 1), (1, 'a', 1), (2, 'b', 1), (3, 'c', 1), (3, 'c', 1)")
    run("INSERT INTO B.S.X VALUES (NULL, 'n', 1), (1, 'a', 1), (2, NULL, 1), (3, 'c', 1), (9, 'z', 1)")
    run("CREATE TABLE B.S.ONLYB (ID NUMBER)")
    run_id, tables, checks = compare(run, src="A", tgt="B", keys={"X": ["ID"]})
    x = tables["X"]
    assert x["STATUS"] == "DIFFERENT", x["NOTE"]
    assert (x["MATCHED_ROWS"], x["CHANGED_ROWS"], x["EXTRA_ROWS"], x["DUPLICATES_IN_SOURCE"], x["MISSING_ROWS"]) == (3, 1, 1, 1, 0)
    assert {r["ISSUE"] for r in recon.fetch(run, "SCHEMA_ISSUES", run_id)} == {"MISSING_COLUMN", "EXTRA_COLUMN", "SIZE_CHANGED"}
    assert "1 repeated in source, 1 empty in source" in checks["X", "Key identifies each row"]["DETAIL"]
    assert tables["ONLYB"]["STATUS"] == "EXTRA_TABLE"


@pytest.mark.parametrize("text", ["ORDERS = 1", "A.B = lots", "A.B", "A.B = -1", "A.B = nan"])
def test_bad_rules_are_rejected(text):
    with pytest.raises(ValueError):
        recon.parse_rules(text)
