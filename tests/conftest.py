"""Runs the real setup script and engine against fakesnow, a local Snowflake emulator, on small made-up data."""
import pathlib
import re
import sys

import fakesnow
import pytest
import snowflake.connector

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "app"))

COLUMNS = {
    "REGION": "R_REGIONKEY NUMBER(38,0), R_NAME VARCHAR(25), R_COMMENT VARCHAR(152)",
    "NATION": "N_NATIONKEY NUMBER(38,0), N_NAME VARCHAR(25), N_REGIONKEY NUMBER(38,0), N_COMMENT VARCHAR(152)",
    "SUPPLIER": "S_SUPPKEY NUMBER(38,0), S_NAME VARCHAR(25), S_ACCTBAL NUMBER(12,2)",
    "PART": "P_PARTKEY NUMBER(38,0), P_NAME VARCHAR(55), P_RETAILPRICE NUMBER(12,2)",
    "PARTSUPP": "PS_PARTKEY NUMBER(38,0), PS_SUPPKEY NUMBER(38,0), PS_AVAILQTY NUMBER(38,0)",
    "CUSTOMER": "C_CUSTKEY NUMBER(38,0), C_NAME VARCHAR(25), C_MKTSEGMENT VARCHAR(10), C_COMMENT VARCHAR(117)",
    "ORDERS": "O_ORDERKEY NUMBER(38,0), O_CUSTKEY NUMBER(38,0), O_ORDERSTATUS VARCHAR(1), O_TOTALPRICE NUMBER(12,2), "
              "O_ORDERDATE DATE, O_ORDERPRIORITY VARCHAR(15), O_CLERK VARCHAR(15), O_SHIPPRIORITY NUMBER(38,0), "
              "O_COMMENT VARCHAR(79)",
    "LINEITEM": "L_ORDERKEY NUMBER(38,0), L_PARTKEY NUMBER(38,0), L_LINENUMBER NUMBER(38,0), "
                "L_EXTENDEDPRICE NUMBER(12,2), L_SHIPDATE DATE",
}
ROWS = {
    "REGION": [f"({i}, 'Region {i}', 'it''s {i}')" for i in range(5)],
    "NATION": [f"({i}, 'Nation {i}', {i % 5}, 'c{i}')" for i in range(25)],
    "SUPPLIER": [f"({i}, 'Supplier {i}', {i * 1.25})" for i in range(1, 41)],
    "PART": [f"({i}, 'Part {i}', {900 + i / 4})" for i in range(1, 101)],
    "PARTSUPP": [f"({p}, {s}, 5)" for p in range(1, 31) for s in (1, 2)],
    "CUSTOMER": [f"({i}, 'Customer#{i:09d}', '{('BUILDING', 'MACHINERY')[i % 2]}', 'hello {i}')" for i in range(1, 201)],
    "ORDERS": [f"({i}, {i % 200 + 1}, 'O', {i * 10.5}, '{('1998-07-01', '1998-07-02', '1997-01-05')[i % 3]}', "
               f"'1-URGENT', 'Clerk', 0, 'x{i}')" for i in range(1, 301)],
    "LINEITEM": [f"({o}, {o % 100 + 1}, {n}, {o * n * 1.1:.2f}, '{('1998-08-03', '1998-01-01')[o % 2]}')"
                 for o in range(1, 301) for n in (1, 2, 3)],
}


def statements(path):
    script = re.sub(r"--.*", "", path.read_text())
    return [s for s in script.split(";") if s.strip()]


def emulate_hash_agg(sql):
    """fakesnow has no HASH_AGG, so use another order-independent fingerprint. Test-only."""
    while "HASH_AGG(" in sql:
        start = sql.index("HASH_AGG(")
        end, depth = start + len("HASH_AGG("), 1
        while depth:
            depth += {"(": 1, ")": -1}.get(sql[end], 0)
            end += 1
        sql = f"{sql[:start]}SUM(HASH({sql[start + 9:end - 1]})){sql[end:]}"
    return sql


@pytest.fixture
def run():
    with fakesnow.patch():
        cur = snowflake.connector.connect().cursor(snowflake.connector.cursor.DictCursor)

        def run(sql):
            return cur.execute(emulate_hash_agg(sql)).fetchall()

        run("CREATE DATABASE SNOWFLAKE_SAMPLE_DATA")
        run("CREATE SCHEMA SNOWFLAKE_SAMPLE_DATA.TPCH_SF1")
        for t, cols in COLUMNS.items():
            run(f"CREATE TABLE SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.{t} ({cols})")
            run(f"INSERT INTO SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.{t} VALUES {', '.join(ROWS[t])}")
        for statement in statements(ROOT / "sql/01_setup_demo_data.sql"):
            run(statement)
        yield run
