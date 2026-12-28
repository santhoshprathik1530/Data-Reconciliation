import pandas as pd
import streamlit as st
from snowflake.snowpark.context import get_active_session

import recon

st.set_page_config(page_title="Data Reconciliation", layout="wide")
session = get_active_session()

STATUS = {
    "MATCH": "✅ Match", "DIFFERENT": "❌ Different", "SCHEMA_ONLY": "⚠️ Data matches, structure differs",
    "MISSING_TABLE": "❌ Missing in target", "EXTRA_TABLE": "⚠️ Only in target", "ERROR": "⛔ Not checked",
}
ALL = "(all schemas, matched by name)"


def run(sql):
    return [r.as_dict() for r in session.sql(sql).collect()]


def show(rows, columns=None):
    df = pd.DataFrame(rows)
    if columns:
        df = df[list(columns)].rename(columns=columns)
    st.dataframe(df, hide_index=True, width="stretch")


@st.cache_resource
def prepare():
    recon.setup(run)
    return True


prepare()
st.title("Data Reconciliation")
st.caption("Checks whether a migrated database matches the original: whole database, then table, column and row.")
tab_run, tab_results = st.tabs(["Compare", "Results"])

# ---------- Compare ----------
with tab_run:
    dbs = recon.list_databases(run)
    left, right = st.columns(2)

    def pick(col, label, default):
        db = col.selectbox(f"{label} database", dbs, index=dbs.index(default) if default in dbs else 0)
        schemas = [ALL] + recon.list_schemas(run, db)
        schema = col.selectbox(f"{label} schema", schemas, key=f"schema_{label}")
        return db, None if schema == ALL else schema

    src_db, src_schema = pick(left, "Source", "RECON_SOURCE")
    tgt_db, tgt_schema = pick(right, "Target", "RECON_TARGET")
    choice = (src_db, src_schema, tgt_db, tgt_schema)

    if (src_schema is None) != (tgt_schema is None):
        st.warning("Choose one schema on both sides, or all schemas on both sides.")
    elif st.button("Find tables and suggest keys"):
        try:
            src = recon.read_catalog(run, src_db, src_schema)
            tgt = recon.read_catalog(run, tgt_db, tgt_schema)
            pairs = recon.pair_tables(src, tgt, src_schema is not None)
            keys = []
            with st.spinner("Looking for a unique key in each table..."):
                for s, t in pairs:
                    try:
                        keys.append(recon.suggest_key(run, src_db, s, src[s]) if s and t else None)
                    except Exception:  # the comparison itself reports why a table can't be read
                        keys.append(None)
            st.session_state.found = {"choice": choice, "src": src, "tgt": tgt, "pairs": pairs, "keys": keys}
        except Exception as e:
            st.session_state.pop("found", None)
            st.error(f"Could not read the tables: {e}")

    found = st.session_state.get("found")
    if found and found["choice"] == choice:
        if not found["pairs"]:
            st.info("No tables found.")
        else:
            st.markdown("**Check the keys.** The key identifies a row. The app suggests one that is unique in the "
                        "source; correct it if it's wrong. Separate several columns with commas.")
            table = pd.DataFrame([{
                "Compare": True, "Source table": ".".join(s) if s else "(none)",
                "Target table": ".".join(t) if t else "(none)", "Key columns": ", ".join(k or []),
            } for (s, t), k in zip(found["pairs"], found["keys"])])
            edited = st.data_editor(table, hide_index=True, width="stretch",
                                    disabled=["Source table", "Target table"])
            with st.expander("Rules for differences you accept (optional)"):
                trim = st.checkbox("Ignore spaces at the start and end of text")
                empty = st.checkbox("Treat empty text and NULL as the same")
                rule_text = st.text_area("Per column, one per line",
                                         placeholder="ORDERS.O_TOTALPRICE = 0.01\nORDERS.LOADED_AT = ignore")
            if st.button("Run comparison", type="primary"):
                try:
                    rules = {"trim": trim, "empty_is_null": empty, "columns": recon.parse_rules(rule_text)}
                    known = {f"{s[1]}.{c}".upper() for s in found["src"] for c in found["src"][s]}
                    unknown = sorted(set(rules["columns"]) - known)
                    if unknown:
                        raise ValueError(f"No such column in the source: {', '.join(unknown)}")
                except ValueError as e:
                    st.error(str(e))
                else:
                    plan = []
                    for (s, t), (_, row) in zip(found["pairs"], edited.iterrows()):
                        if row["Compare"]:
                            key = [k.strip() for k in str(row["Key columns"] or "").split(",") if k.strip()]
                            plan.append((s, t, key or None))
                    if not plan:
                        st.error("Select at least one table.")
                    else:
                        bar = st.progress(0.0, "Starting...")
                        st.session_state.run_id = recon.run_comparison(
                            run, src_db, tgt_db, src_schema, tgt_schema, plan, found["src"], found["tgt"], rules,
                            lambda n, total, name: bar.progress(n / total, f"Table {n + 1} of {total}: {name}"))
                        skipped = len(found["pairs"]) - len(plan)
                        bar.progress(1.0, "Done")
                        st.success("Finished. Open the Results tab."
                                   + (f" {skipped} table(s) were not selected and not checked." if skipped else ""))

# ---------- Results ----------
with tab_results:
    runs = run(f"SELECT * FROM {recon.RESULTS}.RUNS WHERE STATUS = 'DONE' ORDER BY STARTED_AT DESC LIMIT 50")
    if not runs:
        st.info("No results yet. Run a comparison first.")
        st.stop()
    by_id = {r["RUN_ID"]: r for r in runs}
    ids = list(by_id)
    latest = st.session_state.get("run_id")
    run_id = st.selectbox(
        "Run", ids, index=ids.index(latest) if latest in ids else 0,
        format_func=lambda i: f"{by_id[i]['STARTED_AT']:%Y-%m-%d %H:%M} UTC: "
                              f"{by_id[i]['SOURCE_DB']} vs {by_id[i]['TARGET_DB']}")
    tables = sorted(recon.fetch(run, "TABLE_RESULTS", run_id), key=lambda r: (r["STATUS"] == "MATCH", r["TABLE_NAME"]))

    st.subheader("Database")
    statuses = [t["STATUS"] for t in tables]
    if "ERROR" in statuses:
        st.error("Not proven: some tables could not be checked.")
    elif all(s == "MATCH" for s in statuses):
        st.success("Every compared table matches.")
    else:
        st.error("The databases do not match.")
    total = sum(t["SOURCE_ROWS"] or 0 for t in tables)
    matched = sum(t["MATCHED_ROWS"] or 0 for t in tables)
    cells = st.columns(5)
    cells[0].metric("Tables compared", len(tables))
    cells[1].metric("Match", statuses.count("MATCH"))
    cells[2].metric("Different", statuses.count("DIFFERENT") + statuses.count("SCHEMA_ONLY"))
    cells[3].metric("Missing or extra", statuses.count("MISSING_TABLE") + statuses.count("EXTRA_TABLE"))
    # Cut, not rounded, so 100% only ever means every row
    cells[4].metric("Source rows matching", f"{matched * 10000 // total / 100:.2f}%" if total else "n/a")

    st.subheader("Tables")
    show([dict(t, STATUS=STATUS[t["STATUS"]]) for t in tables], {
        "SCHEMA_NAME": "Schema", "TABLE_NAME": "Table", "STATUS": "Status", "SOURCE_ROWS": "Source rows",
        "TARGET_ROWS": "Target rows", "MISSING_ROWS": "Missing", "EXTRA_ROWS": "Extra", "CHANGED_ROWS": "Changed",
        "DUPLICATES_IN_TARGET": "Duplicates (target)", "DUPLICATES_IN_SOURCE": "Duplicates (source)",
        "SCHEMA_ISSUES": "Structure issues", "KEY_COLUMNS": "Key", "NOTE": "Note"})

    st.subheader("Look inside a table")
    t = tables[st.selectbox("Table", range(len(tables)),
                            format_func=lambda i: f"{tables[i]['SCHEMA_NAME']}.{tables[i]['TABLE_NAME']}: "
                                                  f"{STATUS[tables[i]['STATUS']]}")]
    where = (run_id, t["SCHEMA_NAME"], t["TABLE_NAME"])
    if t["NOTE"]:
        st.info(t["NOTE"])
    issues = recon.fetch(run, "SCHEMA_ISSUES", *where)
    if issues:
        st.markdown("**Structure issues**")
        show(issues, {"COLUMN_NAME": "Column", "ISSUE": "Issue", "SOURCE_TYPE": "Source type",
                      "TARGET_TYPE": "Target type"})
    rows = recon.fetch(run, "ROW_ISSUES", *where)
    if rows:
        st.markdown(f"**Row issues** (up to {recon.SAMPLE_ROWS} examples of each)")
        show(rows, {"ISSUE": "Issue", "ROW_KEY": "Row"})
    metrics = recon.fetch(run, "COLUMN_RESULTS", *where)
    bad = [m["COLUMN_NAME"] for m in metrics if m["CHANGED_ROWS"]]
    if bad:
        st.markdown("**Changed values, side by side**")
        column = st.selectbox("Column", bad)
        count = next(m["CHANGED_ROWS"] for m in metrics if m["COLUMN_NAME"] == column)
        st.write(f"`{column}` differs in {count:,} rows. Showing up to {recon.SAMPLE_ROWS}.")
        diffs = [d for d in recon.fetch(run, "CELL_DIFFS", *where) if d["COLUMN_NAME"] == column]
        for d in diffs:  # otherwise NULL and empty text look identical on screen
            for side in ("SOURCE_VALUE", "TARGET_VALUE"):
                d[side] = "NULL" if d[side] is None else "'" + d[side] + "'"
        show(diffs, {"ROW_KEY": "Row", "SOURCE_VALUE": "Source value", "TARGET_VALUE": "Target value"})
    if metrics:
        with st.expander("Column totals on both sides (distinct counts are approximate)"):
            show([{k: v for k, v in m.items() if k not in ("RUN_ID", "SCHEMA_NAME", "TABLE_NAME")} for m in metrics])

    chosen = by_id[run_id]
    if (chosen["SOURCE_DB"], chosen["TARGET_DB"]) == ("RECON_SOURCE", "RECON_TARGET"):
        st.subheader("Demo only: did it find every planted mistake?")
        try:
            scored = recon.score(run, run_id)
        except Exception as e:
            st.warning(f"The answer key could not be read: {e}")
        else:
            st.write(f"{sum(r['RESULT'] == 'Correct' for r in scored)} of {len(scored)} correct")
            show(scored)
