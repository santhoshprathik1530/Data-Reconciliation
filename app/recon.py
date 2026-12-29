"""Compares two Snowflake databases with SQL and stores the findings.

Every function takes `run`, a callable that executes one SQL statement and returns
a list of dicts, so the engine does not depend on Streamlit.
"""
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

RESULTS = "RECON_APP.RESULTS"
VIEW_ROWS = 1000  # most rows loaded at once in the side-by-side view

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
    """CHECKS (RUN_ID VARCHAR, SCHEMA_NAME VARCHAR, TABLE_NAME VARCHAR, SEQ NUMBER, CHECK_NAME VARCHAR,
        STATUS VARCHAR, DETAIL VARCHAR)""",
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


def shared_columns(src_table, src_cols, tgt_cols, rules):
    """The columns to compare, and the names of those the user chose to ignore."""
    by_upper = {c.upper(): c for c in tgt_cols}
    cols, ignored = [], []
    for c, info in src_cols.items():
        rule = rules["columns"].get(f"{src_table[1]}.{c}".upper())
        t = by_upper.get(c.upper())
        if rule == "ignore":
            ignored.append(c)
        elif t is not None:
            other = tgt_cols[t]
            cols.append({"name": c, "t_name": t, "s": compare_expr(c, info, other, rules),
                         "t": compare_expr(t, other, info, rules), "fam": family(info["type"]),
                         "same": family(info["type"]) == family(other["type"]), "tol": rule or 0})
    return cols, ignored


def key_positions(cols, key):
    by_name = {c["name"].upper(): i for i, c in enumerate(cols)}
    unknown = [k for k in key if k.upper() not in by_name]
    if unknown:
        raise ValueError(f"Key column not found on both sides, or ignored: {', '.join(unknown)}")
    return [by_name[k.upper()] for k in key]


def aligned_rows(s_name, t_name, cols, kidx, s_filter="", t_filter=""):
    """CTEs ending in C: one line per source/target row pair, with an ISSUE and a flag per differing column.

    Repeated keys are numbered 1, 2, 3... on each side and paired in that order, so a copy
    loaded twice shows up as one duplicate instead of multiplying the join.
    """
    def side(name, table, where):
        keys = ", ".join(cols[i][name] for i in kidx)
        picks = ", ".join(f"{c[name]} AS E{i}, {ident(c['name'] if name == 's' else c['t_name'])} AS R{i}"
                          for i, c in enumerate(cols))
        return (f"SELECT {picks}, ROW_NUMBER() OVER (PARTITION BY {keys} "
                f"ORDER BY HASH({', '.join(c[name] for c in cols)})) AS RN FROM {table} {where}")

    on = ["s.RN = t.RN"]
    for i in kidx:  # empty keys must pair with empty keys
        numeric = cols[i]["fam"] == "numeric" and cols[i]["same"]
        a, b = (f"NVL({x}.E{i}, 0)" if numeric else f"NVL(TO_VARCHAR({x}.E{i}), '')" for x in "st")
        on += [f"{a} = {b}", f"(s.E{i} IS NULL) = (t.E{i} IS NULL)"]

    def differs(i, c):
        unequal = f"s.E{i} <> t.E{i}"
        if c["tol"] and c["fam"] == "numeric" and c["same"]:
            unequal = f"ABS(s.E{i} - t.E{i}) > {c['tol']}"
        return f"COALESCE({unequal}, (s.E{i} IS NULL) <> (t.E{i} IS NULL))"

    n = range(len(cols))
    flags = ", ".join(f"s.RN IS NOT NULL AND t.RN IS NOT NULL AND {differs(i, cols[i])} AS X{i}" for i in n)
    values = ", ".join(f"TO_VARCHAR(s.R{i}) AS S{i}, TO_VARCHAR(t.R{i}) AS T{i}" for i in n)
    order = ", ".join(f"COALESCE(s.E{i}, t.E{i}) AS K{p}" for p, i in enumerate(kidx))
    return f"""WITH s AS ({side('s', s_name, s_filter)}), t AS ({side('t', t_name, t_filter)}),
        j AS (SELECT s.RN AS S_RN, t.RN AS T_RN, {order}, {values}, {flags}
              FROM s FULL OUTER JOIN t ON {' AND '.join(on)}),
        c AS (SELECT CASE WHEN T_RN IS NULL AND S_RN > 1 THEN 'DUPLICATE_IN_SOURCE'
                          WHEN T_RN IS NULL THEN 'MISSING_IN_TARGET'
                          WHEN S_RN IS NULL AND T_RN > 1 THEN 'DUPLICATE_IN_TARGET'
                          WHEN S_RN IS NULL THEN 'EXTRA_IN_TARGET'
                          WHEN {' OR '.join(f'X{i}' for i in n)} THEN 'CHANGED' ELSE 'MATCH' END AS ISSUE, j.*
              FROM j)"""


def same_value(a, b):
    if a is None or b is None or a == b:
        return a == b
    try:
        return Decimal(str(a)) == Decimal(str(b))  # 5.0 and 5.00 are the same total
    except InvalidOperation:
        return False


def names(items, limit=4):
    items = list(items)
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" and {more} more" if more > 0 else "")


def compare_table(run, run_id, src_db, tgt_db, src_table, tgt_table, src_cols, tgt_cols, key, rules):
    """Runs every check on one pair of tables. Stores the details; returns the TABLE_RESULTS row and the checks."""
    s_name, t_name = fqn(src_db, *src_table), fqn(tgt_db, *tgt_table)
    where = {"RUN_ID": run_id, "SCHEMA_NAME": src_table[0], "TABLE_NAME": src_table[1]}

    # 1. Structure
    by_upper = {c.upper(): c for c in tgt_cols}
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

    cols, ignored = shared_columns(src_table, src_cols, tgt_cols, rules)
    if not cols:
        raise ValueError("The two tables have no columns in common to compare")
    kidx = key_positions(cols, key) if key else None

    # 2. Row counts, whole-table fingerprint and column totals: one scan per side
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
    identical = sp["N"] == tp["N"] and sp["FP"] == tp["FP"]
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
    if not identical and key:
        _compare_by_key(run, s_name, t_name, cols, kidx, result, metrics)
    elif not identical:
        _compare_without_key(run, s_name, t_name, cols, result)
        for m in metrics:
            m["CHANGED_ROWS"] = None  # unknown, not zero
    insert(run, "COLUMN_RESULTS", metrics)
    row_problems = sum(result[k] for k in ROW_PROBLEMS)
    result["STATUS"] = "DIFFERENT" if row_problems else "SCHEMA_ONLY" if issues else "MATCH"

    # 4. The list of checks shown to the user. Something fails here exactly when the table is not a match.
    checks = [("Table exists on both sides", "PASS", f"{len(cols) + len(ignored)} shared columns")]

    def check(name, failed, bad, good):
        checks.append((name, "FAIL" if failed else "PASS", bad if failed else good))

    gone = [c for c, i, _, _ in issues if i == "MISSING_COLUMN"]
    added = [c for c, i, _, _ in issues if i == "EXTRA_COLUMN"]
    check("Same columns", gone or added,
          "; ".join([f"Missing in target: {names(gone)}"] * bool(gone) + [f"Only in target: {names(added)}"] * bool(added)),
          "Every column is on both sides")
    typed = [f"{c}: {s} became {t}" for c, i, s, t in issues if s and t]
    check("Same data types", typed, names(typed), "Every shared column has the same type")
    check("Same row count", sp["N"] != tp["N"], f"{sp['N']:,} in source, {tp['N']:,} in target "
          f"({tp['N'] - sp['N']:+,})", f"{sp['N']:,} rows on both sides")
    differing = [m["COLUMN_NAME"] for m in metrics if not all(
        same_value(m[f"SOURCE_{k}"], m[f"TARGET_{k}"]) for k in ("NULLS", "DISTINCT", "MIN", "MAX", "SUM"))]
    check("Same column totals", row_problems and differing, f"Different in {names(differing)}",
          "Empty values, distinct values, lowest, highest and sum all agree" if not differing or identical
          else "Any differences are within the rules you set")
    if key:
        bad = []
        for label, side, table in (("source", "s", s_name), ("target", "t", t_name)):
            exprs = [cols[i][side] for i in kidx]
            k = run(f"SELECT COUNT(*) AS N, COUNT_IF({' OR '.join(e + ' IS NULL' for e in exprs)}) AS EMPTY, "
                    f"COUNT(DISTINCT {', '.join(exprs)}) AS D FROM {table}")[0]
            empty, repeats = k["EMPTY"] or 0, k["N"] - (k["EMPTY"] or 0) - k["D"]
            bad += [f"{repeats:,} repeated in {label}"] * bool(repeats) + [f"{empty:,} empty in {label}"] * bool(empty)
        checks.append(("Key identifies each row", "WARN" if bad else "PASS",
                       f"{', '.join(key)}: " + (", ".join(bad) if bad else "unique and never empty")))
    else:
        checks.append(("Key identifies each row", "WARN", "No key was set, so changed rows can't be paired up"))
    same = "Both tables have an identical fingerprint" if identical else "Every source row was found"
    check("No missing rows", result["MISSING_ROWS"], f"{result['MISSING_ROWS']:,} source rows are not in the target"
          + ("" if key else " in the same form"), same)
    check("No extra rows", result["EXTRA_ROWS"], f"{result['EXTRA_ROWS']:,} target rows are not in the source"
          + ("" if key else " in the same form"), same if identical else "Every target row was found")
    if key or identical:
        dup_s, dup_t = result["DUPLICATES_IN_SOURCE"], result["DUPLICATES_IN_TARGET"]
        check("No added or lost copies", dup_s or dup_t,
              "; ".join([f"{dup_t:,} extra copies in the target"] * bool(dup_t)
                        + [f"{dup_s:,} copies in the source were not carried over"] * bool(dup_s)),
              same if identical else "Each row appears equally often on both sides")
        changed = [f"{m['COLUMN_NAME']} ({m['CHANGED_ROWS']:,})" for m in metrics if m["CHANGED_ROWS"]]
        note = f". Ignored: {names(ignored)}" if ignored else ""
        check("Same values in every column", changed,
              f"{result['CHANGED_ROWS']:,} rows changed. By column: {names(changed)}{note}",
              (same if identical else "Rows found on both sides have the same values") + note)
    else:
        for name in ("No added or lost copies", "Same values in every column"):
            checks.append((name, "SKIPPED", "Needs a key. Changed rows are counted as missing plus extra"))
    return result, checks


ROW_PROBLEMS = ("MISSING_ROWS", "EXTRA_ROWS", "CHANGED_ROWS", "DUPLICATES_IN_SOURCE", "DUPLICATES_IN_TARGET")


def _compare_by_key(run, s_name, t_name, cols, kidx, result, metrics):
    flags = ", ".join(f"COUNT_IF(X{i}) AS N{i}" for i in range(len(cols)))
    rows = {r["ISSUE"]: r for r in run(f"""{aligned_rows(s_name, t_name, cols, kidx)}
        SELECT ISSUE, COUNT(*) AS N, {flags} FROM c WHERE ISSUE <> 'MATCH' GROUP BY ISSUE""")}
    count = {issue: r["N"] for issue, r in rows.items()}
    result.update(MISSING_ROWS=count.get("MISSING_IN_TARGET", 0), EXTRA_ROWS=count.get("EXTRA_IN_TARGET", 0),
                  CHANGED_ROWS=count.get("CHANGED", 0), DUPLICATES_IN_SOURCE=count.get("DUPLICATE_IN_SOURCE", 0),
                  DUPLICATES_IN_TARGET=count.get("DUPLICATE_IN_TARGET", 0))
    result["MATCHED_ROWS"] = (result["SOURCE_ROWS"] - result["MISSING_ROWS"] - result["CHANGED_ROWS"]
                              - result["DUPLICATES_IN_SOURCE"])
    if "CHANGED" in rows:
        for i, m in enumerate(metrics):
            m["CHANGED_ROWS"] = rows["CHANGED"][f"N{i}"]


def _compare_without_key(run, s_name, t_name, cols, result):
    """Without a key we can count rows that have no identical twin, but not say which column changed."""
    def hashed(side, table):
        return f"SELECT HASH({', '.join(c[side] for c in cols)}) AS H, COUNT(*) AS N FROM {table} GROUP BY 1"

    r = run(f"""WITH s AS ({hashed('s', s_name)}), t AS ({hashed('t', t_name)})
        SELECT COALESCE(SUM(GREATEST(COALESCE(s.N, 0) - COALESCE(t.N, 0), 0)), 0) AS MISSING,
               COALESCE(SUM(GREATEST(COALESCE(t.N, 0) - COALESCE(s.N, 0), 0)), 0) AS EXTRA
        FROM s FULL OUTER JOIN t ON s.H = t.H""")[0]
    result.update(MISSING_ROWS=int(r["MISSING"]), EXTRA_ROWS=int(r["EXTRA"]),
                  MATCHED_ROWS=result["SOURCE_ROWS"] - int(r["MISSING"]))


# ---------- Side-by-side view ----------
def side_by_side(run, src_db, tgt_db, src_table, tgt_table, cols, key, only_differences,
                 source_rows, target_rows, issue=None, column=None, find=None):
    """Up to VIEW_ROWS lined-up rows in key order, read live from both tables."""
    s_name, t_name, kidx = fqn(src_db, *src_table), fqn(tgt_db, *tgt_table), key_positions(cols, key)
    filters = {}
    for side in "st":
        conditions = []
        if find:
            conditions.append("(" + " OR ".join(f"TO_VARCHAR({cols[i][side]}) = {lit(find)}" for i in kidx) + ")")
        elif not only_differences:
            # Only the first rows are shown, so don't join two huge tables to get them.
            for other, table, rows in (("s", s_name, source_rows), ("t", t_name, target_rows)):
                if rows > VIEW_ROWS:
                    first = cols[kidx[0]]
                    conditions.append(f"{first[side]} <= (SELECT MAX(B) FROM (SELECT {first[other]} AS B FROM {table} "
                                      f"ORDER BY 1 LIMIT {VIEW_ROWS}))")
        filters[side] = "WHERE " + " AND ".join(conditions) if conditions else ""
    keep = []
    if only_differences:
        keep.append("ISSUE <> 'MATCH'")
    if issue:
        keep.append(f"ISSUE = {lit(issue)}")
    if column:
        keep.append(f"X{next(i for i, c in enumerate(cols) if c['name'] == column)}")
    order = ", ".join(f"K{p}" for p in range(len(kidx)))
    return run(f"""{aligned_rows(s_name, t_name, cols, kidx, filters['s'], filters['t'])}
        SELECT * FROM c {'WHERE ' + ' AND '.join(keep) if keep else ''}
        ORDER BY {order}, COALESCE(S_RN, T_RN) LIMIT {VIEW_ROWS}""")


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
                checks = [("Table exists on both sides", "FAIL", f"Not found in the target. {rows:,} source rows affected")]
            elif s is None:
                rows = run(f"SELECT COUNT(*) AS N FROM {fqn(tgt_db, *t)}")[0]["N"]
                result = dict(blank, STATUS="EXTRA_TABLE", TARGET_ROWS=rows, EXTRA_ROWS=rows,
                              NOTE="Only exists in the target")
                checks = [("Table exists on both sides", "FAIL", f"Only found in the target, with {rows:,} rows")]
            else:
                result, checks = compare_table(run, run_id, src_db, tgt_db, s, t, src_cat[s], tgt_cat[t], key, rules)
        except Exception as e:  # one unreadable table must not stop the others, and must never look like a pass
            result = dict(blank, NOTE=f"Could not be checked: {str(e)[:900]}")
            checks = [("Table could be read and compared", "FAIL", str(e)[:900])]
        insert(run, "CHECKS", [{"RUN_ID": run_id, "SCHEMA_NAME": schema, "TABLE_NAME": table, "SEQ": i,
                                "CHECK_NAME": c, "STATUS": status, "DETAIL": detail}
                               for i, (c, status, detail) in enumerate(checks)])
        insert(run, "TABLE_RESULTS", [result])
    run(f"UPDATE {RESULTS}.RUNS SET STATUS = 'DONE', FINISHED_AT = SYSDATE() WHERE RUN_ID = {lit(run_id)}")
    return run_id


# ---------- Reading results ----------
def fetch(run, table, run_id, schema=None, table_name=None):
    where = f"RUN_ID = {lit(run_id)}"
    if table_name is not None:
        where += f" AND SCHEMA_NAME = {lit(schema)} AND TABLE_NAME = {lit(table_name)}"
    return run(f"SELECT * FROM {RESULTS}.{table} WHERE {where}")

