"""Clicks through the real Streamlit page, with Snowflake replaced by the emulator."""
import sys
import types

from conftest import ROOT
from streamlit.testing.v1 import AppTest


def test_full_demo(run, monkeypatch):
    class Row(dict):
        as_dict = dict.copy

    session = types.SimpleNamespace(sql=lambda q: types.SimpleNamespace(collect=lambda: [Row(r) for r in run(q)]))
    context = types.ModuleType("snowflake.snowpark.context")
    context.get_active_session = lambda: session
    monkeypatch.setitem(sys.modules, "snowflake.snowpark", types.ModuleType("snowflake.snowpark"))
    monkeypatch.setitem(sys.modules, "snowflake.snowpark.context", context)

    app = AppTest.from_file(str(ROOT / "app/streamlit_app.py"), default_timeout=120).run()
    assert not app.exception
    app.button[0].click().run()
    next(b for b in app.button if b.label == "Run comparison").click().run()
    assert not app.exception and not [e for e in app.error if "do not match" not in e.value]
    metrics = {m.label: m.value for m in app.metric}
    assert (metrics["Tables compared"], metrics["Match"], metrics["Different"], metrics["Missing or extra"]) == ("8", "3", "4", "1")
    assert any("10 of 10 correct" in m.value for m in app.markdown)
    for option in range(8):
        next(s for s in app.selectbox if s.label == "Table").set_value(option).run()
        assert not app.exception
