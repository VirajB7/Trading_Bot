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
