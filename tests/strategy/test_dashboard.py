"""Offline session review fixtures."""

from decimal import Decimal

from data.storage import read_json
from strategy.dashboard import CAPTURE, calculator, demo, market, render


def test_real_sample_shows_only_available_values() -> None:
    view = market(read_json(CAPTURE), calculator())
    assert len(view["options"]) == 30
    assert view["options"][-1]["total"] == Decimal("464.40")
    assert len(view["prices"]) == 6
    assert view["prices"][0]["time"] == "09:20"
    assert view["prices"][-1]["count"] == 6
    assert view["prices"][-1]["atr"] is None


def test_gaps_stay_visible_and_do_not_count() -> None:
    source = read_json(CAPTURE)
    for key in ("spot_1m", "pe_1m"):
        source["responses"][key]["candles"].pop(2)
    view = market(source, calculator())
    assert view["options"][2]["missing"]
    assert view["options"][2]["total"] is None
    assert view["prices"][0] == {"time": "09:20"}
    assert view["prices"][-1]["count"] == 5


def test_demo_is_warm_and_separate() -> None:
    rows = demo()["prices"]
    assert len(rows) == 75
    assert rows[0]["count"] == 301
    assert all(isinstance(rows[0][key], Decimal) for key in ("fast", "slow", "atr", "adx"))
    page = render([CAPTURE])
    assert "__SESSIONS__" not in page
    assert "Synthetic demo" in page
    assert "No results loaded" in page


def test_audit_report_can_be_embedded_without_script_injection(tmp_path):
    import json

    from data.storage import write_json

    unsafe = "</script><script>alert(42)</script>__SESSIONS__"
    report = tmp_path / "report.json"
    write_json(report, {"trades": [{"reason": unsafe}]})
    page = render([CAPTURE], report=report)
    assert unsafe not in page and page.count("</script>") == 1
    embedded = page.split("const initialReport=", 1)[1].split(";\n", 1)[0]
    assert json.loads(embedded)["trades"][0]["reason"] == unsafe
    assert "innerHTML" not in page and "<script src" not in page


def test_backtest_audit_controls_and_legacy_support():
    page = render([CAPTURE])
    for hook in (
        "audit-session",
        "trade-filter",
        "trade-table",
        "sessionChart",
        "marker ",
        " IN · ",
        " OUT",
        "Why did we enter?",
        "entry_audit",
        "Actual values",
        "Entry NIFTY",
        "Exit NIFTY",
        "Entry CE",
        "Exit PE",
        "Charges + slippage",
        "All sessions",
        "No entry audit",
        "Session candles unavailable",
    ):
        assert hook in page
    assert "pending T9" not in page and "const initialReport=null;" in page
