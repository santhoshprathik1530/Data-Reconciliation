import pytest
import recon


def compare(run, rules="", trim=False, empty=False, src="RECON_SOURCE", tgt="RECON_TARGET", keys=None):
    recon.setup(run)
    s, t = recon.read_catalog(run, src), recon.read_catalog(run, tgt)
    plan = []
    for a, b in recon.pair_tables(s, t, False):
        key = recon.suggest_key(run, src, a, s[a]) if a and b else None
        plan.append((a, b, keys[a[1]] if keys and a and a[1] in keys else key))
    options = {"trim": trim, "empty_is_null": empty, "columns": recon.parse_rules(rules)}
    run_id = recon.run_comparison(run, src, tgt, None, None, plan, s, t, options)
    return run_id, {r["TABLE_NAME"]: r for r in recon.fetch(run, "TABLE_RESULTS", run_id)}


def test_finds_every_planted_mistake_and_nothing_else(run):
    run_id, tables = compare(run)
    assert {t: r["NOTE"] for t, r in tables.items() if r["STATUS"] == "ERROR"} == {}
    scored = recon.score(run, run_id)
    assert [r for r in scored if r["RESULT"] != "Correct"] == []
    assert all(r["EXPECTED"] > 0 for r in scored if "must pass" not in r["PLANTED MISTAKE"])
    assert {t for t, r in tables.items() if r["STATUS"] == "MATCH"} == {"REGION", "NATION", "SUPPLIER"}
    changed = {(r["TABLE_NAME"], r["COLUMN_NAME"]) for r in recon.fetch(run, "COLUMN_RESULTS", run_id) if r["CHANGED_ROWS"]}
    assert changed == {("PART", "P_RETAILPRICE"), ("CUSTOMER", "C_NAME"), ("CUSTOMER", "C_COMMENT")}
    assert tables["LINEITEM"]["KEY_COLUMNS"] == "L_ORDERKEY, L_LINENUMBER"
    assert tables["LINEITEM"]["CHANGED_ROWS"] == tables["LINEITEM"]["EXTRA_ROWS"] == 0
    diffs = recon.fetch(run, "CELL_DIFFS", run_id, "SALES", "CUSTOMER")
    assert any(d["SOURCE_VALUE"] is None and d["TARGET_VALUE"] == "" for d in diffs)
    left = run("SELECT TABLE_NAME FROM RECON_APP.INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME LIKE 'WORK%'")
    assert left == []


def test_accepted_differences_pass(run):
    _, tables = compare(run, "PART.P_RETAILPRICE = 0.5\nCUSTOMER.C_NAME = ignore", empty=True)
    assert tables["PART"]["STATUS"] == tables["CUSTOMER"]["STATUS"] == "MATCH"
    assert "C_NAME" in tables["CUSTOMER"]["NOTE"]


def test_no_key_and_bad_key(run):
    _, tables = compare(run, keys={"PART": None, "CUSTOMER": ["NOPE"]})
    part = tables["PART"]
    assert part["STATUS"] == "DIFFERENT" and part["MISSING_ROWS"] == part["EXTRA_ROWS"] == 75
    assert tables["CUSTOMER"]["STATUS"] == "ERROR" and "NOPE" in tables["CUSTOMER"]["NOTE"]


def test_awkward_data(run):
    """Null keys, extra rows, source duplicates, quoted names, and extra tables or columns."""
    for db in ("A", "B"):
        run(f"CREATE DATABASE {db}")
        run(f"CREATE SCHEMA {db}.S")
    run('CREATE TABLE A.S.X (ID NUMBER, "Mixed Name" VARCHAR, GONE NUMBER)')
    run('CREATE TABLE B.S.X (ID NUMBER, "Mixed Name" VARCHAR, ADDED NUMBER)')
    run("INSERT INTO A.S.X VALUES (NULL, 'n', 1), (1, 'a', 1), (2, 'b', 1), (3, 'c', 1), (3, 'c', 1)")
    run("INSERT INTO B.S.X VALUES (NULL, 'n', 1), (1, 'a', 1), (2, NULL, 1), (3, 'c', 1), (9, 'z', 1)")
    run("CREATE TABLE B.S.ONLYB (ID NUMBER)")
    run_id, tables = compare(run, src="A", tgt="B", keys={"X": ["ID"]})
    x = tables["X"]
    assert x["STATUS"] == "DIFFERENT", x["NOTE"]
    assert (x["MATCHED_ROWS"], x["CHANGED_ROWS"], x["EXTRA_ROWS"], x["DUPLICATES_IN_SOURCE"], x["MISSING_ROWS"]) == (3, 1, 1, 1, 0)
    assert {r["ISSUE"] for r in recon.fetch(run, "SCHEMA_ISSUES", run_id)} == {"MISSING_COLUMN", "EXTRA_COLUMN"}
    assert tables["ONLYB"]["STATUS"] == "EXTRA_TABLE"


@pytest.mark.parametrize("text", ["ORDERS = 1", "A.B = lots", "A.B", "A.B = -1", "A.B = nan"])
def test_bad_rules_are_rejected(text):
    with pytest.raises(ValueError):
        recon.parse_rules(text)
