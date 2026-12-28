"""Compares two Snowflake databases with SQL and stores the findings.

Every function takes `run`, a callable that executes one SQL statement and returns
a list of dicts, so the engine does not depend on Streamlit.
"""
import json
import uuid
from datetime import datetime, timezone

RESULTS = "RECON_APP.RESULTS"
SAMPLE_ROWS = 200  # examples kept per issue or column; counts are always complete

FAMILIES = {
    "numeric": {"NUMBER", "DECIMAL", "NUMERIC", "INT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE", "REAL", "DECFLOAT"},
    "text": {"TEXT", "VARCHAR", "CHAR", "STRING"},
    "date": {"DATE"},
    "json": {"VARIANT", "OBJECT", "ARRAY"},
}

DDL = [
    """RUNS (RUN_ID VARCHAR, STARTED_AT TIMESTAMP_NTZ, FINISHED_AT TIMESTAMP_NTZ, STATUS VARCHAR,
        SOURCE_DB VARCHAR, TARGET_DB VARCHAR, SOURCE_SCHEMA VARCHAR, TARGET_SCHEMA VARCHAR, RULES VARCHAR)""",
    """TABLE_RESULTS (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, STATUS VARCHAR, KEY_COLUMNS VARCHAR,
        SOURCE_ROWS NUMBER, TARGET_ROWS NUMBER, MATCHED_ROWS NUMBER, MISSING_ROWS NUMBER, EXTRA_ROWS NUMBER,
        CHANGED_ROWS NUMBER, DUPLICATES_IN_SOURCE NUMBER, DUPLICATES_IN_TARGET NUMBER, SCHEMA_ISSUES NUMBER,
        NOTE VARCHAR)""",
    """SCHEMA_ISSUES (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, COLUMN_NAME VARCHAR, ISSUE VARCHAR,
        SOURCE_TYPE VARCHAR, TARGET_TYPE VARCHAR)""",
    """COLUMN_RESULTS (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, COLUMN_NAME VARCHAR,
        CHANGED_ROWS NUMBER, SOURCE_NULLS NUMBER, TARGET_NULLS NUMBER, SOURCE_DISTINCT NUMBER, TARGET_DISTINCT NUMBER,
        SOURCE_MIN VARCHAR, TARGET_MIN VARCHAR, SOURCE_MAX VARCHAR, TARGET_MAX VARCHAR,
        SOURCE_SUM VARCHAR, TARGET_SUM VARCHAR)""",
    """ROW_ISSUES (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, ISSUE VARCHAR, ROW_KEY VARCHAR)""",
    """CELL_DIFFS (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, COLUMN_NAME VARCHAR, ROW_KEY VARCHAR,
        SOURCE_VALUE VARCHAR, TARGET_VALUE VARCHAR)""",
]


# ---------- SQL helpers ----------
def ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def fqn(*parts):
    return ".".join(ident(p) for p in parts)


def lit(value):
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def insert(run, table, rows):
    if rows:
        cols = list(rows[0])
        values = ", ".join("(" + ", ".join(lit(r[c]) for c in cols) + ")" for r in rows)
        run(f"INSERT INTO {RESULTS}.{table} ({', '.join(cols)}) VALUES {values}")


def setup(run):
    for ddl in DDL:
        run(f"CREATE TABLE IF NOT EXISTS {RESULTS}.{ddl}")


def family(data_type):
    for name, types in FAMILIES.items():
        if data_type in types:
            return name
    return data_type


# ---------- Reading the two databases ----------
def list_databases(run):
    rows = run("SELECT DATABASE_NAME FROM RECON_APP.INFORMATION_SCHEMA.DATABASES ORDER BY DATABASE_NAME")
    return [r["DATABASE_NAME"] for r in rows]


def list_schemas(run, db):
    rows = run(f"SELECT SCHEMA_NAME FROM {ident(db)}.INFORMATION_SCHEMA.SCHEMATA "
               "WHERE SCHEMA_NAME <> 'INFORMATION_SCHEMA' ORDER BY SCHEMA_NAME")
    return [r["SCHEMA_NAME"] for r in rows]


def read_catalog(run, db, schema=None):
    """{(schema, table): {column: info}}, for one schema or the whole database."""
    where = f"= {lit(schema)}" if schema else "<> 'INFORMATION_SCHEMA'"
    rows = run(f"""SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH,
        NUMERIC_PRECISION, NUMERIC_SCALE FROM {ident(db)}.INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA {where} ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION""")
    catalog = {}
    for r in rows:
        dtype = r["DATA_TYPE"]
        shown = dtype
        if family(dtype) == "text" and r["CHARACTER_MAXIMUM_LENGTH"]:
            shown = f"{dtype}({int(r['CHARACTER_MAXIMUM_LENGTH'])})"
        elif dtype in ("NUMBER", "DECIMAL") and r["NUMERIC_PRECISION"]:
            shown = f"{dtype}({int(r['NUMERIC_PRECISION'])},{int(r['NUMERIC_SCALE'] or 0)})"
        catalog.setdefault((r["TABLE_SCHEMA"], r["TABLE_NAME"]), {})[r["COLUMN_NAME"]] = {
            "type": dtype, "shown": shown}
    return catalog


def pair_tables(src, tgt, one_schema_each):
    """Match tables by name, ignoring case. With one schema chosen on each side, schema names may differ."""
    def key(k):
        return k[1].upper() if one_schema_each else (k[0].upper(), k[1].upper())

    def index(catalog):
        out = {}
        for k in catalog:
            if key(k) in out:
                raise ValueError(f"Two tables differ only by upper/lower case: {k[0]}.{k[1]}")
            out[key(k)] = k
        return out

    s, t = index(src), index(tgt)
    return [(s.get(k), t.get(k)) for k in sorted(set(s) | set(t))]


def suggest_key(run, db, table, columns):
    """First column, or pair of columns, that is unique and never null in the source. None if nothing fits."""
    ends = ("KEY", "ID", "NUM", "NUMBER", "CODE", "NO")
    cand = [c for c in columns if c.upper().endswith(ends) and family(columns[c]["type"]) != "json"][:6]
    if not cand:
        return None
    options = [[c] for c in cand] + [[a, b] for i, a in enumerate(cand) for b in cand[i + 1:]]
    for size in (1, 2):
        opts = [o for o in options if len(o) == size]
        if not opts:
            continue
        # COUNT(DISTINCT a, b) skips rows holding a null, so equality with COUNT(*) also proves "never null".
        exprs = ", ".join(f"COUNT(DISTINCT {', '.join(ident(c) for c in o)}) AS D{i}" for i, o in enumerate(opts))
        row = run(f"SELECT COUNT(*) AS N, {exprs} FROM {fqn(db, *table)}")[0]
        if not row["N"]:
            return None
        for i, o in enumerate(opts):
            if row[f"D{i}"] == row["N"]:
                return o
    return None


# ---------- Comparing one table ----------
def parse_rules(text):
    """Lines of 'TABLE.COLUMN = 0.01' (numeric tolerance) or 'TABLE.COLUMN = ignore'."""
    rules = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, _, value = line.partition("=")
        name, value = name.strip().upper(), value.strip().lower()
        if name.count(".") != 1 or not value:
            raise ValueError(f"Can't read this rule: {line.strip()!r}. Use TABLE.COLUMN = 0.01 or = ignore")
        if value == "ignore":
            rules[name] = "ignore"
        else:
            try:
                rules[name] = float(value)
            except ValueError:
                raise ValueError(f"Can't read this rule: {line.strip()!r}. Use a number or ignore") from None
            if not 0 <= rules[name] < float("inf"):
                raise ValueError(f"The tolerance must be zero or more: {line.strip()!r}")
    return rules


def compare_expr(col, info, other, rules):
    """The value actually compared. Different kinds of type are compared as text."""
    fam, ofam = family(info["type"]), family(other["type"])
    expr = ident(col)
    if fam == "json":
        expr = f"TO_JSON(TO_VARIANT({expr}))"
    elif fam != ofam:
        expr = f"TO_VARCHAR({expr})"
    if fam == "text" or fam != ofam:
        if rules.get("trim"):
            expr = f"TRIM({expr})"
        if rules.get("empty_is_null"):
            expr = f"NULLIF({expr}, '')"
    return expr


def compare_table(run, run_id, src_db, tgt_db, src_table, tgt_table, src_cols, tgt_cols, key, rules):
    """Runs all checks on one pair of tables, stores details and returns the TABLE_RESULTS row."""
    s_name, t_name = fqn(src_db, *src_table), fqn(tgt_db, *tgt_table)
    where = {"RUN_ID": run_id, "SCHEMA_NAME": src_table[0], "TABLE_NAME": src_table[1]}
    ids = ", ".join(lit(v) for v in where.values())
    by_upper = {c.upper(): c for c in tgt_cols}
    column_rules = {c.upper(): rules["columns"].get(f"{src_table[1]}.{c}".upper()) for c in src_cols}
    ignored = {c for c, r in column_rules.items() if r == "ignore"}

    # 1. Schema
    issues = []
    for c, info in src_cols.items():
        t = by_upper.get(c.upper())
        if t is None:
            issues.append((c, "MISSING_COLUMN", info["shown"], None))
        elif info["shown"] != tgt_cols[t]["shown"]:
            changed = family(info["type"]) != family(tgt_cols[t]["type"])
            issues.append((c, "TYPE_CHANGED" if changed else "SIZE_CHANGED", info["shown"], tgt_cols[t]["shown"]))
    src_upper = {c.upper() for c in src_cols}
    issues += [(c, "EXTRA_COLUMN", None, i["shown"]) for c, i in tgt_cols.items() if c.upper() not in src_upper]
    insert(run, "SCHEMA_ISSUES", [
        dict(where, COLUMN_NAME=c, ISSUE=i, SOURCE_TYPE=s, TARGET_TYPE=t) for c, i, s, t in issues])

    cols = []
    for c, info in src_cols.items():
        t = by_upper.get(c.upper())
        if t is not None and c.upper() not in ignored:
            cols.append({"name": c, "t_name": t, "s": compare_expr(c, info, tgt_cols[t], rules),
                         "t": compare_expr(t, tgt_cols[t], info, rules), "fam": family(info["type"]),
                         "same": family(info["type"]) == family(tgt_cols[t]["type"]),
                         "tol": column_rules[c.upper()] or 0})
    if not cols:
        raise ValueError("The two tables have no columns in common to compare")

    # 2. Row counts, whole-table fingerprint and column metrics: one scan per side
    def profile(side, table):
        parts = ["COUNT(*) AS N", f"HASH_AGG({', '.join(c[side] for c in cols)}) AS FP"]
        for i, c in enumerate(cols):
            raw = ident(c["name"] if side == "s" else c["t_name"])
            parts.append(f"COUNT({raw}) AS C{i}")
            if c["fam"] in ("numeric", "text", "date") or c["fam"].startswith("TIME"):
                parts += [f"APPROX_COUNT_DISTINCT({c[side]}) AS D{i}",
                          f"TO_VARCHAR(MIN({c[side]})) AS L{i}", f"TO_VARCHAR(MAX({c[side]})) AS H{i}"]
            if c["fam"] == "numeric" and c["same"]:
                parts.append(f"TO_VARCHAR(SUM({raw})) AS S{i}")
        return run(f"SELECT {', '.join(parts)} FROM {table}")[0]

    sp, tp = profile("s", s_name), profile("t", t_name)
    metrics = [dict(where, COLUMN_NAME=c["name"], CHANGED_ROWS=0,
                    SOURCE_NULLS=sp["N"] - sp[f"C{i}"], TARGET_NULLS=tp["N"] - tp[f"C{i}"],
                    SOURCE_DISTINCT=sp.get(f"D{i}"), TARGET_DISTINCT=tp.get(f"D{i}"),
                    SOURCE_MIN=sp.get(f"L{i}"), TARGET_MIN=tp.get(f"L{i}"),
                    SOURCE_MAX=sp.get(f"H{i}"), TARGET_MAX=tp.get(f"H{i}"),
                    SOURCE_SUM=sp.get(f"S{i}"), TARGET_SUM=tp.get(f"S{i}")) for i, c in enumerate(cols)]
    result = dict(where, STATUS="MATCH", KEY_COLUMNS=", ".join(key or []) or None, SOURCE_ROWS=sp["N"],
                  TARGET_ROWS=tp["N"], MATCHED_ROWS=sp["N"], MISSING_ROWS=0, EXTRA_ROWS=0, CHANGED_ROWS=0,
                  DUPLICATES_IN_SOURCE=0, DUPLICATES_IN_TARGET=0, SCHEMA_ISSUES=len(issues), NOTE=None)

    # 3. Rows and cells, only when the cheap checks show a difference
    notes = []
    if sp["N"] != tp["N"] or sp["FP"] != tp["FP"]:
        if key:
            _compare_by_key(run, run_id, ids, s_name, t_name, cols, key, result, metrics, notes)
        else:
            _compare_without_key(run, s_name, t_name, cols, result, notes)
            for m in metrics:
                m["CHANGED_ROWS"] = None  # unknown, not zero
    if ignored:
        notes.append("Ignored columns: " + ", ".join(sorted(ignored)))
    row_problems = sum(result[k] for k in ("MISSING_ROWS", "EXTRA_ROWS", "CHANGED_ROWS",
                                           "DUPLICATES_IN_SOURCE", "DUPLICATES_IN_TARGET"))
    if row_problems:
        result["STATUS"] = "DIFFERENT"
    elif issues:
        result["STATUS"] = "SCHEMA_ONLY"
    result["NOTE"] = ". ".join(notes) or None
    insert(run, "COLUMN_RESULTS", metrics)
    return result


def _compare_by_key(run, run_id, ids, s_name, t_name, cols, key, result, metrics, notes):
    by_name = {c["name"].upper(): i for i, c in enumerate(cols)}
    unknown = [k for k in key if k.upper() not in by_name]
    if unknown:
        raise ValueError(f"Key column not found on both sides, or ignored: {', '.join(unknown)}")
    kidx = [by_name[k.upper()] for k in key]

    def nulls(side, table):
        return run(f"SELECT COUNT_IF({' OR '.join(f'{cols[i][side]} IS NULL' for i in kidx)}) AS N FROM {table}")[0]["N"]

    has_nulls = nulls("s", s_name) + nulls("t", t_name) > 0
    if has_nulls:
        notes.append("Some key values are empty, so check that this is the right key")

    # Repeated keys are numbered 1, 2, 3... on each side and paired in that order, so a copy
    # loaded twice shows up as one duplicate instead of multiplying the join.
    def side_sql(side, table):
        keys = [cols[i][side] for i in kidx]
        picks = [f"{c[side]} AS E{i}, {ident(c['name'] if side == 's' else c['t_name'])} AS R{i}"
                 for i, c in enumerate(cols)]
        return (f"SELECT {', '.join(picks)}, ROW_NUMBER() OVER (PARTITION BY {', '.join(keys)} "
                f"ORDER BY HASH({', '.join(c[side] for c in cols)})) AS RN FROM {table}")

    on = ["s.RN = t.RN"]
    for i in kidx:
        if has_nulls:
            on += [f"NVL(TO_VARCHAR(s.E{i}), '') = NVL(TO_VARCHAR(t.E{i}), '')", f"(s.E{i} IS NULL) = (t.E{i} IS NULL)"]
        else:
            on.append(f"s.E{i} = t.E{i}")

    def differs(i, c):
        unequal = f"s.E{i} <> t.E{i}"
        if c["tol"] and c["fam"] == "numeric" and c["same"]:
            unequal = f"ABS(s.E{i} - t.E{i}) > {c['tol']}"
        return f"COALESCE({unequal}, (s.E{i} IS NULL) <> (t.E{i} IS NULL))"

    row_key = " || ', ' || ".join(
        f"{lit(cols[i]['name'] + '=')} || COALESCE(TO_VARCHAR(s.R{i}), TO_VARCHAR(t.R{i}), 'NULL')" for i in kidx)
    flags = ", ".join(f"s.RN IS NOT NULL AND t.RN IS NOT NULL AND {differs(i, c)} AS X{i}" for i, c in enumerate(cols))
    values = ", ".join(f"TO_VARCHAR(s.R{i}) AS S{i}, TO_VARCHAR(t.R{i}) AS T{i}" for i in range(len(cols)))
    any_flag = " OR ".join(f"X{i}" for i in range(len(cols)))
    work = f"{RESULTS}.WORK_{uuid.uuid4().hex.upper()}"
    try:
        run(f"""CREATE TRANSIENT TABLE {work} AS
            WITH s AS ({side_sql('s', s_name)}), t AS ({side_sql('t', t_name)}),
            j AS (SELECT s.RN AS S_RN, t.RN AS T_RN, {row_key} AS ROW_KEY, {values}, {flags}
                  FROM s FULL OUTER JOIN t ON {' AND '.join(on)}),
            c AS (SELECT CASE WHEN T_RN IS NULL AND S_RN > 1 THEN 'DUPLICATE_IN_SOURCE'
                              WHEN T_RN IS NULL THEN 'MISSING_IN_TARGET'
                              WHEN S_RN IS NULL AND T_RN > 1 THEN 'DUPLICATE_IN_TARGET'
                              WHEN S_RN IS NULL THEN 'EXTRA_IN_TARGET'
                              WHEN {any_flag} THEN 'CHANGED' ELSE 'MATCH' END AS ISSUE, j.* FROM j)
            SELECT * FROM c WHERE ISSUE <> 'MATCH'""")
        counts = {r["ISSUE"]: r["N"] for r in run(f"SELECT ISSUE, COUNT(*) AS N FROM {work} GROUP BY ISSUE")}
        result.update(MISSING_ROWS=counts.get("MISSING_IN_TARGET", 0), EXTRA_ROWS=counts.get("EXTRA_IN_TARGET", 0),
                      CHANGED_ROWS=counts.get("CHANGED", 0), DUPLICATES_IN_SOURCE=counts.get("DUPLICATE_IN_SOURCE", 0),
                      DUPLICATES_IN_TARGET=counts.get("DUPLICATE_IN_TARGET", 0))
        result["MATCHED_ROWS"] = (result["SOURCE_ROWS"] - result["MISSING_ROWS"] - result["CHANGED_ROWS"]
                                  - result["DUPLICATES_IN_SOURCE"])
        if not counts:
            notes.append("Not identical, but every row matches under the rules you set")
            return
        if result["DUPLICATES_IN_SOURCE"] or result["DUPLICATES_IN_TARGET"]:
            notes.append("The key repeats in at least one side")
        run(f"""INSERT INTO {RESULTS}.ROW_ISSUES SELECT {ids}, ISSUE, ROW_KEY FROM {work}
            WHERE ISSUE <> 'CHANGED'
            QUALIFY ROW_NUMBER() OVER (PARTITION BY ISSUE ORDER BY ROW_KEY) <= {SAMPLE_ROWS}""")
        changed = run("SELECT " + ", ".join(f"COUNT_IF(X{i}) AS N{i}" for i in range(len(cols))) + f" FROM {work}")[0]
        for i, c in enumerate(cols):
            metrics[i]["CHANGED_ROWS"] = changed[f"N{i}"]
            if changed[f"N{i}"]:
                run(f"""INSERT INTO {RESULTS}.CELL_DIFFS SELECT {ids}, {lit(c['name'])}, ROW_KEY, S{i}, T{i}
                    FROM {work} WHERE X{i} ORDER BY ROW_KEY LIMIT {SAMPLE_ROWS}""")
    finally:
        run(f"DROP TABLE IF EXISTS {work}")


def _compare_without_key(run, s_name, t_name, cols, result, notes):
    """Without a key we can count rows that have no identical twin, but not say which column changed."""
    def hashed(side, table):
        return f"SELECT HASH({', '.join(c[side] for c in cols)}) AS H, COUNT(*) AS N FROM {table} GROUP BY 1"

    r = run(f"""WITH s AS ({hashed('s', s_name)}), t AS ({hashed('t', t_name)})
        SELECT COALESCE(SUM(GREATEST(COALESCE(s.N, 0) - COALESCE(t.N, 0), 0)), 0) AS MISSING,
               COALESCE(SUM(GREATEST(COALESCE(t.N, 0) - COALESCE(s.N, 0), 0)), 0) AS EXTRA
        FROM s FULL OUTER JOIN t ON s.H = t.H""")[0]
    result.update(MISSING_ROWS=int(r["MISSING"]), EXTRA_ROWS=int(r["EXTRA"]),
                  MATCHED_ROWS=result["SOURCE_ROWS"] - int(r["MISSING"]))
    notes.append("No key, so a changed row counts as one missing plus one extra, and tolerances don't apply")


# ---------- Comparing a whole database ----------
def run_comparison(run, src_db, tgt_db, src_schema, tgt_schema, plan, src_cat, tgt_cat, rules, progress=None):
    """plan: list of (source table or None, target table or None, key columns or None)."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    insert(run, "RUNS", [{"RUN_ID": run_id, "STATUS": "RUNNING", "SOURCE_DB": src_db, "TARGET_DB": tgt_db,
                          "SOURCE_SCHEMA": src_schema, "TARGET_SCHEMA": tgt_schema, "RULES": json.dumps(rules)}])
    run(f"UPDATE {RESULTS}.RUNS SET STARTED_AT = SYSDATE() WHERE RUN_ID = {lit(run_id)}")
    for n, (s, t, key) in enumerate(plan):
        schema, table = s or t
        if progress:
            progress(n, len(plan), table)
        blank = {"RUN_ID": run_id, "SCHEMA_NAME": schema, "TABLE_NAME": table, "STATUS": "ERROR",
                 "KEY_COLUMNS": None, "SOURCE_ROWS": None, "TARGET_ROWS": None, "MATCHED_ROWS": 0,
                 "MISSING_ROWS": 0, "EXTRA_ROWS": 0, "CHANGED_ROWS": 0, "DUPLICATES_IN_SOURCE": 0,
                 "DUPLICATES_IN_TARGET": 0, "SCHEMA_ISSUES": 0, "NOTE": None}
        try:
            if t is None:
                rows = run(f"SELECT COUNT(*) AS N FROM {fqn(src_db, *s)}")[0]["N"]
                result = dict(blank, STATUS="MISSING_TABLE", SOURCE_ROWS=rows, MISSING_ROWS=rows,
                              NOTE="Not found in the target")
            elif s is None:
                rows = run(f"SELECT COUNT(*) AS N FROM {fqn(tgt_db, *t)}")[0]["N"]
                result = dict(blank, STATUS="EXTRA_TABLE", TARGET_ROWS=rows, EXTRA_ROWS=rows,
                              NOTE="Only exists in the target")
            else:
                result = compare_table(run, run_id, src_db, tgt_db, s, t, src_cat[s], tgt_cat[t], key, rules)
        except Exception as e:  # one unreadable table must not stop the others, and must never look like a pass
            result = dict(blank, NOTE=f"Could not be checked: {str(e)[:900]}")
        insert(run, "TABLE_RESULTS", [result])
    run(f"UPDATE {RESULTS}.RUNS SET STATUS = 'DONE', FINISHED_AT = SYSDATE() WHERE RUN_ID = {lit(run_id)}")
    return run_id


# ---------- Reading results ----------
def fetch(run, table, run_id, schema=None, table_name=None):
    where = f"RUN_ID = {lit(run_id)}"
    if table_name is not None:
        where += f" AND SCHEMA_NAME = {lit(schema)} AND TABLE_NAME = {lit(table_name)}"
    return run(f"SELECT * FROM {RESULTS}.{table} WHERE {where}")


def score(run, run_id):
    """Compares a demo run with RECON_APP.DEMO.ANSWER_KEY."""
    key = run("SELECT * FROM RECON_APP.DEMO.ANSWER_KEY ORDER BY TABLE_NAME, COLUMN_NAME")
    tables = {r["TABLE_NAME"]: r for r in fetch(run, "TABLE_RESULTS", run_id)}
    columns = {(r["TABLE_NAME"], r["COLUMN_NAME"]): r["CHANGED_ROWS"] for r in fetch(run, "COLUMN_RESULTS", run_id)}
    schema = {(r["TABLE_NAME"], r["COLUMN_NAME"], r["ISSUE"]) for r in fetch(run, "SCHEMA_ISSUES", run_id)}
    out = []
    for k in key:
        t, issue = tables.get(k["TABLE_NAME"]), k["ISSUE"]
        if t is None:
            found = None
        elif issue == "MATCH":
            found = 0 if t["STATUS"] == "MATCH" else None
        elif issue == "MISSING_TABLE":
            found = t["MISSING_ROWS"] if t["STATUS"] == "MISSING_TABLE" else None
        elif issue == "CHANGED_VALUE":
            found = columns.get((k["TABLE_NAME"], k["COLUMN_NAME"]))
        elif issue == "TYPE_CHANGED":
            found = int((k["TABLE_NAME"], k["COLUMN_NAME"], issue) in schema)
        else:
            found = t[{"MISSING_ROWS": "MISSING_ROWS", "DUPLICATE_ROWS": "DUPLICATES_IN_TARGET"}[issue]]
        out.append({"TABLE": k["TABLE_NAME"], "PLANTED MISTAKE": k["PLANTED_MISTAKE"], "COLUMN": k["COLUMN_NAME"],
                    "EXPECTED": k["EXPECTED_COUNT"], "FOUND": found,
                    "RESULT": "Correct" if found == k["EXPECTED_COUNT"] else "WRONG"})
    return out
