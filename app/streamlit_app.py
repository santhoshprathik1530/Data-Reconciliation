import html
import json

import pandas as pd
import streamlit as st
from snowflake.snowpark.context import get_active_session

import recon

st.set_page_config(page_title="Data Reconciliation", page_icon=":material/compare_arrows:", layout="wide")
session = get_active_session()
state = st.session_state

GREEN, RED, AMBER, BLUE = "#1f9d61", "#d64545", "#c98a12", "#3b7dd8"
STATUS = {  # label, badge colour, icon
    "MATCH": ("Match", "green", ":material/check:"),
    "DIFFERENT": ("Data differs", "red", ":material/close:"),
    "SCHEMA_ONLY": ("Structure differs", "orange", ":material/schema:"),
    "MISSING_TABLE": ("Missing in target", "red", ":material/close:"),
    "EXTRA_TABLE": ("Only in target", "orange", ":material/add:"),
    "ERROR": ("Not checked", "gray", ":material/error:"),
}
CHECK = {
    "PASS": ("Passed", "green", ":material/check:"), "FAIL": ("Failed", "red", ":material/close:"),
    "WARN": ("Look at this", "orange", ":material/warning:"), "SKIPPED": ("Not possible", "gray", ":material/remove:"),
}
ISSUE = {  # label, highlight
    "MATCH": ("Same", None), "CHANGED": ("Changed", AMBER), "MISSING_IN_TARGET": ("Missing in target", RED),
    "EXTRA_IN_TARGET": ("Only in target", BLUE), "DUPLICATE_IN_TARGET": ("Extra copy in target", BLUE),
    "DUPLICATE_IN_SOURCE": ("Copy missing in target", RED),
}
ALL_SCHEMAS = "All schemas"
TABLES_PER_PAGE, ROWS_PER_PAGE = 25, 15

st.markdown("""<style>
.block-container {padding-top: 2.5rem; max-width: 1280px;}
.verdict {border-radius: 12px; padding: 1.1rem 1.4rem; margin: .4rem 0 1rem; border-left: 6px solid var(--c);
          background: color-mix(in srgb, var(--c) 10%, transparent);}
.verdict b {font-size: 1.35rem; display: block; line-height: 1.4;}
.verdict span {opacity: .75;}
.small-head {font-size: .8rem; opacity: .6;}
h1 {font-size: 2rem !important;}
/* Blue for controls, so red and green only ever mean failed and passed */
[data-testid="stBaseButton-primary"] {background: #2f6fc4; border-color: #2f6fc4;}
[data-testid="stBaseButton-primary"]:hover {background: #265da6; border-color: #265da6;}
[data-testid="stBaseButton-segmented_controlActive"], [data-testid="stBaseButton-segmented_controlActive"]:is(:hover, :focus,
:active) {background: #3b7dd822; border-color: #3b7dd8; color: #3b7dd8;}
[data-testid="stBaseButton-segmented_control"]:hover, [data-testid="stBaseButton-secondary"]:hover:enabled,
[data-testid="stBaseButton-tertiary"]:hover {border-color: #2f6fc4; color: #2f6fc4;}
label[data-baseweb="checkbox"]:has(input:checked) > :first-child {background-color: #2f6fc4 !important;
          border-color: #2f6fc4 !important;}
[data-testid="stBaseButton-tertiary"] {color: #3b7dd8;}
/* Compact lists with a line between rows */
.st-key-list {gap: 0;}
.st-key-list [data-testid="stHorizontalBlock"] {padding: .4rem 0; border-bottom: 1px solid rgba(128, 128, 128, .18);}
.st-key-list > :last-child [data-testid="stHorizontalBlock"] {border-bottom: none;}
.st-key-list [data-testid="stMarkdownContainer"], .st-key-title [data-testid="stMarkdownContainer"] {margin-bottom: 0;}
.st-key-list p, .st-key-title p {margin: 0;}
.st-key-list button {min-height: 0; padding: 0;}
</style>""", unsafe_allow_html=True)


def run(sql):
    return [r.as_dict() for r in session.sql(sql).collect()]


@st.cache_resource
def prepare():
    recon.setup(run)
    return True


def verdict(color, title, detail):
    st.markdown(f'<div class="verdict" style="--c:{color}"><b>{html.escape(title)}</b>'
                f'<span>{html.escape(detail)}</span></div>', unsafe_allow_html=True)


def heading(columns, labels):
    for col, label in zip(columns, labels):
        col.markdown(f'<div class="small-head">{label}</div>', unsafe_allow_html=True)


def go(page, **values):
    state.page = page
    for name, value in values.items():
        state[name] = value


def plural(n, word):
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def problem_summary(t):
    if t["STATUS"] == "ERROR":
        return "Could not be compared. Open it to see why"
    if t["STATUS"] == "MISSING_TABLE":
        return "This table was not migrated"
    if t["STATUS"] == "EXTRA_TABLE":
        return "This table is not in the source"
    parts = [plural(t[k], one) + rest for k, one, rest in (
        ("MISSING_ROWS", "row", " missing"), ("EXTRA_ROWS", "extra row", ""), ("CHANGED_ROWS", "row", " changed"),
        ("DUPLICATES_IN_TARGET", "row", " duplicated in target"),
        ("DUPLICATES_IN_SOURCE", "row", " duplicated in source only"),
        ("SCHEMA_ISSUES", "column", " with a different structure")) if t[k]]
    return ", ".join(parts)


def pager(name, total, per_page):
    """Previous/next buttons, shown only when needed. Returns the first item to show."""
    last = max((total - 1) // per_page, 0)
    page = min(state.get(name, 0), last)
    if last:
        text, back, forward = st.columns([8, 1, 1], vertical_alignment="center")
        text.caption(f"{page * per_page + 1:,} to {min((page + 1) * per_page, total):,} of {total:,}")
        back.button("Previous", key=f"{name}_back", disabled=page == 0, on_click=state.update,
                    args=({name: page - 1},), width="stretch")
        forward.button("Next", key=f"{name}_next", disabled=page == last, on_click=state.update,
                       args=({name: page + 1},), width="stretch")
    return page * per_page


# ---------- New comparison ----------
@st.cache_data(ttl=300, show_spinner="Reading the tables and finding a key for each...")
def find_tables(src_db, src_schema, tgt_db, tgt_schema):
    src, tgt = recon.read_catalog(run, src_db, src_schema), recon.read_catalog(run, tgt_db, tgt_schema)
    pairs = recon.pair_tables(src, tgt, src_schema is not None)
    keys = []
    for s, t in pairs:
        try:
            keys.append(recon.suggest_key(run, src_db, s, src[s]) if s and t else None)
        except Exception:  # the comparison itself reports why a table can't be read
            keys.append(None)
    return src, tgt, pairs, keys


def new_comparison(has_runs):
    if has_runs:
        st.button("Back to results", icon=":material/arrow_back:", type="tertiary", on_click=go, args=("overview",))
    st.title("Compare two databases", anchor=False)
    dbs = recon.list_databases(run)

    def pick(col, label, default):
        with col.container(border=True):
            st.markdown(f"**{label}**")
            db = st.selectbox("Database", dbs, index=dbs.index(default) if default in dbs else 0, key=f"db_{label}")
            schema = st.selectbox("Schema", [ALL_SCHEMAS] + recon.list_schemas(run, db), key=f"schema_{label}")
        return db, None if schema == ALL_SCHEMAS else schema

    left, right = st.columns(2)
    src_db, src_schema = pick(left, "Source (original)", "RECON_SOURCE")
    tgt_db, tgt_schema = pick(right, "Target (migrated)", "RECON_TARGET")
    if (src_schema is None) != (tgt_schema is None):
        st.warning("Choose one schema on both sides, or all schemas on both sides.")
        return

    choice = (src_db, src_schema, tgt_db, tgt_schema)
    edited, rules = None, {"trim": False, "empty_is_null": False, "columns": {}}
    if st.toggle("Choose tables, keys and accepted differences first",
                 help="Optional. Otherwise every table is compared strictly, using the key the app finds."):
        try:
            _, _, pairs, keys = find_tables(*choice)
        except Exception as e:
            st.error(f"The tables could not be read: {e}")
            return
        st.caption("The key is the column, or columns separated by commas, that identifies one row.")
        edited = st.data_editor(pd.DataFrame([{
            "Compare": True, "Source table": ".".join(s) if s else "(none)",
            "Target table": ".".join(t) if t else "(none)", "Key": ", ".join(k or []),
        } for (s, t), k in zip(pairs, keys)]), hide_index=True, width="stretch",
            disabled=["Source table", "Target table"], key=f"tables_{choice}")
        a, b = st.columns(2)
        rules["trim"] = a.checkbox("Ignore spaces at the start and end of text")
        rules["empty_is_null"] = a.checkbox("Treat empty text and NULL as the same")
        rule_text = b.text_area("Accepted differences by column, one per line",
                                placeholder="ORDERS.O_TOTALPRICE = 0.01\nORDERS.LOADED_AT = ignore")
        try:
            rules["columns"] = recon.parse_rules(rule_text)
        except ValueError as e:
            st.error(str(e))
            return

    if not st.button("Compare", type="primary", icon=":material/play_arrow:"):
        return
    try:
        src, tgt, pairs, keys = find_tables(*choice)
    except Exception as e:
        st.error(f"The tables could not be read: {e}")
        return
    known = {f"{s[1]}.{c}".upper() for s in src for c in src[s]}
    unknown = sorted(set(rules["columns"]) - known)
    if unknown:
        st.error(f"No such column in the source: {', '.join(unknown)}")
        return
    plan = [(s, t, k) for (s, t), k in zip(pairs, keys)]
    if edited is not None:
        plan = [(s, t, [k.strip() for k in str(row["Key"] or "").split(",") if k.strip()] or None)
                for (s, t), (_, row) in zip(pairs, edited.iterrows()) if row["Compare"]]
    if not plan:
        st.error("There are no tables to compare.")
        return
    bar = st.progress(0.0, "Starting...")
    run_id = recon.run_comparison(run, src_db, tgt_db, src_schema, tgt_schema, plan, src, tgt,
                                  dict(rules, tables_skipped=len(pairs) - len(plan)),
                                  lambda n, total, name: bar.progress(n / total, f"Table {n + 1} of {total}: {name}"))
    go("overview", run_id=run_id, table_page=0)
    st.rerun()


# ---------- Whole database ----------
def overview(runs):
    title, picker, new = st.columns([5, 3, 2], vertical_alignment="bottom")
    title.title("Data Reconciliation", anchor=False)
    by_id = {r["RUN_ID"]: r for r in runs}
    ids = list(by_id)
    if state.get("run_id") not in by_id:
        state.run_id = ids[0]
    if len(ids) > 1:
        state.run_id = picker.selectbox(
            "Comparison", ids, index=ids.index(state.run_id),
            format_func=lambda i: f"{by_id[i]['STARTED_AT']:%d %b %Y, %H:%M} UTC: {by_id[i]['TARGET_DB']}")
    new.button("New comparison", icon=":material/add:", on_click=go, args=("new",), width="stretch")

    chosen = by_id[state.run_id]
    tables = recon.fetch(run, "TABLE_RESULTS", state.run_id)
    good = [t for t in tables if t["STATUS"] == "MATCH"]
    errors = sum(t["STATUS"] == "ERROR" for t in tables)
    bad = len(tables) - len(good)
    detail = f"{chosen['SOURCE_DB']} compared with {chosen['TARGET_DB']} on {chosen['STARTED_AT']:%d %b %Y, %H:%M} UTC"
    skipped = json.loads(chosen["RULES"]).get("tables_skipped", 0)
    if skipped:
        detail += f". {plural(skipped, 'table')} left out by choice"
    if bad == 0:
        verdict(GREEN, "The compared tables match" if skipped else "The databases match", detail)
    elif bad == errors:
        verdict(AMBER, f"Not confirmed: {plural(errors, 'table')} could not be checked", detail)
    else:
        verdict(RED, f"The databases do not match: {bad} of {plural(len(tables), 'table')} "
                     f"need{'s' if bad == 1 else ''} attention", detail)

    def total(*names):
        return sum(t[n] or 0 for t in tables for n in names)

    rows, matched = total("SOURCE_ROWS"), total("MATCHED_ROWS")
    # Cut, not rounded, so 100% only ever means every row
    share = f"{matched * 10000 // rows / 100:.2f}%" if rows else "No rows"
    for col, (label, value) in zip(st.columns(5), (
            ("Tables matching", f"{len(good)} of {len(tables)}"), ("Source rows matching", share),
            ("Rows missing", f"{total('MISSING_ROWS', 'DUPLICATES_IN_SOURCE'):,}"),
            ("Rows changed", f"{total('CHANGED_ROWS'):,}"),
            ("Rows added", f"{total('EXTRA_ROWS', 'DUPLICATES_IN_TARGET'):,}"))):
        col.metric(label, value, border=True)

    st.subheader("Tables", anchor=False)
    options = {f"All ({len(tables)})": None, f"Need attention ({bad})": False, f"Match ({len(good)})": True}
    choose, find = st.columns([3, 1], vertical_alignment="center")
    picked = choose.segmented_control("Show", list(options), default=list(options)[0], label_visibility="collapsed")
    wanted = options.get(picked)
    shown = [t for t in tables if wanted is None or (t["STATUS"] == "MATCH") == wanted]
    if len(tables) > TABLES_PER_PAGE:
        text = find.text_input("Find a table", placeholder="Find a table", label_visibility="collapsed").upper()
        shown = [t for t in shown if text in t["TABLE_NAME"].upper()]
    if not shown:
        st.caption("No tables here.")
        return
    shown.sort(key=lambda t: (t["STATUS"] == "MATCH", t["SCHEMA_NAME"], t["TABLE_NAME"]))
    many_schemas = len({t["SCHEMA_NAME"] for t in tables}) > 1
    first = pager("table_page", len(shown), TABLES_PER_PAGE)
    layout = [2.4, 1.8, 1.3, 1.3, 4.2]
    with st.container(border=True, key="list"):
        heading(st.columns(layout), ["Table", "Status", "Source rows", "Target rows", "What is wrong"])
        for t in shown[first:first + TABLES_PER_PAGE]:
            name = f"{t['SCHEMA_NAME']}.{t['TABLE_NAME']}" if many_schemas else t["TABLE_NAME"]
            c = st.columns(layout, vertical_alignment="center")
            c[0].button(name, key=f"open_{t['SCHEMA_NAME']}_{t['TABLE_NAME']}", type="tertiary", on_click=go,
                        args=("table",), kwargs={"table": (t["SCHEMA_NAME"], t["TABLE_NAME"]), "row_page": 0})
            label, color, icon = STATUS[t["STATUS"]]
            c[1].badge(label, color=color, icon=icon)
            for col, n in ((c[2], t["SOURCE_ROWS"]), (c[3], t["TARGET_ROWS"])):
                col.write("" if n is None else f"{n:,}")
            c[4].write(problem_summary(t))


# ---------- One table ----------
def table_page(runs):
    chosen = next((r for r in runs if r["RUN_ID"] == state.get("run_id")), None)
    rows = recon.fetch(run, "TABLE_RESULTS", state.run_id, *state.table) if chosen else []
    if not rows:
        go("overview")
        st.rerun()
    t = rows[0]
    st.button("All tables", icon=":material/arrow_back:", type="tertiary", on_click=go, args=("overview",))
    label, color, icon = STATUS[t["STATUS"]]
    with st.container(horizontal=True, vertical_alignment="center", key="title"):
        st.title(t["TABLE_NAME"], width="content", anchor=False)
        st.badge(label, color=color, icon=icon)
    if t["STATUS"] != "MATCH":
        st.write(problem_summary(t))
    if t["SOURCE_ROWS"] is None or t["TARGET_ROWS"] is None:
        checks_view(t)
        return
    view = st.segmented_control("View", ["Checks", "Side by side"], default="Checks", key="view",
                                label_visibility="collapsed")
    if view == "Side by side":
        rows_view(chosen, t)
    else:
        checks_view(t)


def checks_view(t):
    where = (state.run_id, t["SCHEMA_NAME"], t["TABLE_NAME"])
    checks = sorted(recon.fetch(run, "CHECKS", *where), key=lambda c: c["SEQ"])
    if not checks:
        st.info("This comparison was made with an older version of the app. Run it again to see its checks.")
        return
    count = {s: sum(c["STATUS"] == s for c in checks) for s in CHECK}
    st.markdown(f"**{plural(len(checks), 'check')}:** " + ", ".join(
        f"{count[s]} {word}" for s, word in (("PASS", "passed"), ("FAIL", "failed"), ("WARN", "to look at"),
                                             ("SKIPPED", "not possible")) if count[s]))
    layout = [2.6, 1.5, 6]
    with st.container(border=True, key="list"):
        heading(st.columns(layout), ["Check", "Result", "What was found"])
        for c in checks:
            cells = st.columns(layout, vertical_alignment="center")
            cells[0].write(c["CHECK_NAME"])
            label, color, icon = CHECK[c["STATUS"]]
            cells[1].badge(label, color=color, icon=icon)
            cells[2].markdown(html.escape(c["DETAIL"] or "").replace("_", "\\_").replace("*", "\\*").replace("$", "\\$"))

    metrics = recon.fetch(run, "COLUMN_RESULTS", *where)
    if metrics and t["STATUS"] == "DIFFERENT":
        st.subheader("Column by column", anchor=False)
        metrics.sort(key=lambda m: -(m["CHANGED_ROWS"] or 0))
        table = pd.DataFrame([{
            "Column": m["COLUMN_NAME"],
            "Rows changed": "Unknown (no key)" if m["CHANGED_ROWS"] is None else f"{m['CHANGED_ROWS']:,}",
            "NULLs in source": f"{m['SOURCE_NULLS']:,}", "NULLs in target": f"{m['TARGET_NULLS']:,}",
            "Sum in source": m["SOURCE_SUM"] or "", "Sum in target": m["TARGET_SUM"] or "",
        } for m in metrics])

        def mark(row):
            red = f"background-color: {RED}33"
            return ["", red if row.iloc[1] not in ("0", "Unknown (no key)") else "",
                    *([red if row.iloc[2] != row.iloc[3] else ""] * 2),
                    *(["" if recon.same_value(row.iloc[4], row.iloc[5]) else red] * 2)]

        st.dataframe(table.style.apply(mark, axis=1), hide_index=True, width="stretch")


@st.cache_data(ttl=300, show_spinner=False)
def table_columns(run_id, src_db, tgt_db, src_schema, tgt_schema, table, rules_json):
    src, tgt = recon.read_catalog(run, src_db, src_schema), recon.read_catalog(run, tgt_db, tgt_schema)
    s, t = next(p for p in recon.pair_tables(src, tgt, src_schema is not None) if p[0] == table)
    return s, t, recon.shared_columns(s, src[s], tgt[t], json.loads(rules_json))[0]


@st.cache_data(ttl=300, show_spinner="Lining up the rows...")
def load_rows(run_id, dbs, s, t, cols, key, only_differences, counts, issue, column, find):
    return recon.side_by_side(run, *dbs, s, t, cols, key, only_differences, *counts,
                              issue=issue, column=column, find=find)


def rows_view(chosen, t):
    if t["STATUS"] == "ERROR":
        st.info("The rows can't be shown because this table could not be compared.")
        return
    if not t["KEY_COLUMNS"]:
        st.info("Rows can only be lined up when the table has a key. Start a new comparison, switch on "
                "\"Choose tables, keys and accepted differences first\", and enter the key for this table.")
        return
    key = [k.strip() for k in t["KEY_COLUMNS"].split(",")]
    metrics = recon.fetch(run, "COLUMN_RESULTS", state.run_id, t["SCHEMA_NAME"], t["TABLE_NAME"])
    changed = [m["COLUMN_NAME"] for m in metrics if m["CHANGED_ROWS"]]
    differs = t["STATUS"] == "DIFFERENT"
    first_page = {"on_change": state.update, "args": ({"row_page": 0},)}
    id_ = f"{state.run_id}_{t['SCHEMA_NAME']}_{t['TABLE_NAME']}"

    a, b, c = st.columns([2, 2, 2], vertical_alignment="bottom")
    choices = ["Only differences", "All rows"] if differs else ["All rows"]
    only = False
    if differs:
        only = a.segmented_control("Rows", choices, default=choices[0], key=f"rows_{id_}", **first_page) != "All rows"
    kinds = {"Any difference": (None, None)}
    for issue, column in (("MISSING_IN_TARGET", "MISSING_ROWS"), ("EXTRA_IN_TARGET", "EXTRA_ROWS"),
                          ("DUPLICATE_IN_TARGET", "DUPLICATES_IN_TARGET"),
                          ("DUPLICATE_IN_SOURCE", "DUPLICATES_IN_SOURCE")):
        if t[column]:
            kinds[ISSUE[issue][0]] = (issue, None)
    kinds.update({f"Changed: {name}": (None, name) for name in changed})
    kind = (None, None)
    if only and len(kinds) > 2:
        kind = kinds[b.selectbox("Kind of difference", list(kinds), key=f"kind_{id_}", **first_page)]
    find = c.text_input(f"Find by {' or '.join(key)}", key=f"find_{id_}", placeholder="Exact value",
                        **first_page).strip()

    try:
        s, tgt, cols = table_columns(state.run_id, chosen["SOURCE_DB"], chosen["TARGET_DB"], chosen["SOURCE_SCHEMA"],
                                     chosen["TARGET_SCHEMA"], (t["SCHEMA_NAME"], t["TABLE_NAME"]), chosen["RULES"])
        rows = load_rows(state.run_id, (chosen["SOURCE_DB"], chosen["TARGET_DB"]), s, tgt, cols, key, only,
                         (t["SOURCE_ROWS"], t["TARGET_ROWS"]), *kind, find or None)
    except Exception as e:
        st.error(f"The rows could not be read. The tables may have changed since this comparison. {e}")
        return
    narrow = bool(changed) and len(cols) > len(set(key) | set(changed)) and st.toggle(
        "Hide columns that never differ", value=True, key=f"narrow_{id_}")
    if not rows:
        st.info("No rows found." if find else "No rows to show.")
        return
    if len(rows) == recon.VIEW_ROWS:
        st.caption(f"Showing the first {recon.VIEW_ROWS:,} rows. Use Find to reach any other row.")

    start = pager("row_page", len(rows), ROWS_PER_PAGE)
    page = rows[start:start + ROWS_PER_PAGE]
    kidx = recon.key_positions(cols, key)
    visible = kidx + [i for i, col in enumerate(cols)
                      if i not in kidx and (not narrow or col["name"] in changed)]
    colors = [ISSUE[r["ISSUE"]][1] for r in page]

    def text(row, side, i):
        if row[f"{side}_RN"] is None:
            return ""
        value = row[f"{side}{i}"]
        return "NULL" if value is None else "(empty text)" if value == "" else value

    height = 35 * (len(page) + 1) + 3
    for col, side, title, db, table, field in zip(
            st.columns(2), "ST", ("Source", "Target"), (chosen["SOURCE_DB"], chosen["TARGET_DB"]), (s, tgt),
            ("name", "t_name")):
        data = pd.DataFrame([[ISSUE[r["ISSUE"]][0]] + [text(r, side, i) for i in visible] for r in page],
                            columns=["Result"] + [cols[i][field] for i in visible])

        def mark(row, side=side):
            r, color = page[row.name], colors[row.name]
            if not color:
                return [""] * len(row)
            if r["ISSUE"] != "CHANGED":
                return [f"background-color: {color}33"] * len(row)
            return [f"background-color: {color}33"] + [
                f"background-color: {color}55; font-weight: 600" if r[f"X{i}"] else "" for i in visible]

        with col:
            st.markdown(f"**{title}** :gray[{db}.{'.'.join(table)}]")
            st.dataframe(data.style.apply(mark, axis=1), hide_index=True, width="stretch", height=height,
                         column_config={"Result": st.column_config.TextColumn(pinned=True)})


prepare()
finished = run(f"SELECT * FROM {recon.RESULTS}.RUNS WHERE STATUS = 'DONE' ORDER BY STARTED_AT DESC LIMIT 50")
page = state.get("page", "overview")
if not finished or page == "new":
    new_comparison(bool(finished))
elif page == "table":
    table_page(finished)
else:
    overview(finished)
