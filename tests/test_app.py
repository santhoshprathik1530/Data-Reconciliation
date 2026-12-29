"""Clicks through the real Streamlit page, with Snowflake replaced by the emulator."""
import sys
import types

import pytest
import streamlit as st
from conftest import ROOT
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import ButtonGroup

# AppTest reads the value of a single-choice button group as a list of letters. Give it a list.
_value = ButtonGroup.value.fget
ButtonGroup.value = property(lambda self: [v] if isinstance(v := _value(self), str) else v)


@pytest.fixture
def app(run, monkeypatch):
    class Row(dict):
        as_dict = dict.copy

    st.cache_data.clear()
    st.cache_resource.clear()
    session = types.SimpleNamespace(sql=lambda q: types.SimpleNamespace(collect=lambda: [Row(r) for r in run(q)]))
    context = types.ModuleType("snowflake.snowpark.context")
    context.get_active_session = lambda: session
    monkeypatch.setitem(sys.modules, "snowflake.snowpark", types.ModuleType("snowflake.snowpark"))
    monkeypatch.setitem(sys.modules, "snowflake.snowpark.context", context)
    app = AppTest.from_file(str(ROOT / "app/streamlit_app.py"), default_timeout=60).run()
    return click(app, "Compare")


def click(app, label):
    next(b for b in app.button if b.label == label).click().run()
    assert not app.exception, app.exception
    assert not app.error, app.error[0].value
    return app


def choose(app, label, value):
    next(b for b in app.get("button_group") if b.label == label).set_value([value]).run()
    assert not app.exception, app.exception
    assert not app.error, app.error[0].value


def test_overview(app):
    text = " ".join(m.value for m in app.markdown)
    assert "do not match: 5 of 8 tables need attention" in text
    metrics = {m.label: m.value for m in app.metric}
    assert metrics == {"Tables matching": "3 of 8", "Source rows matching": "79.44%", "Rows missing": "160",
                       "Rows changed": "175", "Rows added": "450"}


@pytest.mark.parametrize("table", ["CUSTOMER", "LINEITEM", "ORDERS", "PART", "REGION", "PARTSUPP"])
def test_table_pages(app, table):
    click(app, table)
    text = " ".join(m.value for m in app.markdown)
    assert "Table exists on both sides" in text
    if table == "PARTSUPP":
        return
    choose(app, "View", "Side by side")
    source, target = [d.value for d in app.dataframe]
    assert len(source) == len(target) == (5 if table == "REGION" else 15)
    if table == "REGION":
        assert set(source["Result"]) == {"Same"}
        return
    assert "Same" not in set(source["Result"])
    choose(app, "Rows", "All rows")
    assert "Same" in set(app.dataframe[0].value["Result"])


def test_choosing_tables_first(app):
    click(app, "New comparison")
    app.toggle[0].set_value(True).run()
    app.text_area[0].set_value("PART.P_RETAILPRICE = 0.5").run()
    click(app, "Compare")
    assert {m.label: m.value for m in app.metric}["Tables matching"] == "4 of 8"
