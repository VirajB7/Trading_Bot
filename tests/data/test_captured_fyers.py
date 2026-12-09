"""Regression evidence from authenticated FYERS output, not a mock download."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from data.fyers_sample import select_pair
from data.sample_bars import map_candles, synchronize_minutes, timestamp_evidence
from models import IST, Timeframe


@pytest.fixture
def captured():
    path = Path(__file__).parent / "fixtures" / "fyers_20261125.json"
    return json.loads(path.read_text(), parse_float=Decimal)


def series(captured, name, frame):
    return map_candles(
        captured["responses"][name + "_" + frame.value],
        captured["report"][name + "_symbol"],
        frame,
    )


@pytest.mark.parametrize("name", ["spot", "ce", "pe"])
def test_actual_one_and_five_minute_labels_are_opens(captured, name):
    one = series(captured, name, Timeframe.M1)
    five = series(captured, name, Timeframe.M5)
    assert len(one) == 30 and len(five) == 6
    assert one[0].timestamp == datetime(2026, 11, 25, 9, 15, tzinfo=IST)
    assert one[0].close_time.minute == 16
    assert five[0].close_time.minute == 20
    evidence = timestamp_evidence(one, five)
    assert evidence["convention"] == "bar_open_supported"
    assert evidence["matching_complete_5m_groups"] == 6
    assert evidence["mismatching_complete_5m_groups"] == 0
    assert evidence["incomplete_5m_groups"] == 0


def test_actual_atm_pair_and_complete_overlap(captured):
    report = captured["report"]
    symbols = captured["responses"]["contracts"]["data"]["contracts"]["options"]
    ce, pe, strike = select_pair(symbols, Decimal("25740.35"))
    assert (ce, pe, strike) == (
        "NSE:NIFTY26D0125750CE",
        "NSE:NIFTY26D0125750PE",
        Decimal("25750"),
    )
    bars = synchronize_minutes(
        *(series(captured, name, Timeframe.M1) for name in ("spot", "ce", "pe")),
        start=datetime.fromisoformat(report["sample_start"]),
        end=datetime.fromisoformat(report["sample_end_exclusive"]),
    )
    assert len(bars) == 30
    assert all(bar.is_complete for bar in bars)
    assert bars[-1].timestamp == datetime(2026, 11, 25, 9, 44, tzinfo=IST)


def test_actual_prices_and_missing_historical_metadata(captured):
    ce = series(captured, "ce", Timeframe.M1)[0]
    pe = series(captured, "pe", Timeframe.M1)[0]
    assert (ce.open, ce.close, ce.volume, ce.open_interest) == (
        Decimal("191.00"),
        Decimal("222.20"),
        1564810,
        1290185,
    )
    assert pe.open == Decimal("294.25")
    metadata = captured["report"]["metadata"]
    assert metadata["observed_fields"] == {"expiry_date": "2026-12-01"}
    assert not metadata["lot_size_returned"]
    assert not metadata["tick_size_returned"]
    assert not metadata["effective_date_returned"]


def test_removing_a_captured_leg_bar_cannot_forward_fill(captured):
    captured["responses"]["ce_1m"]["candles"].pop(12)
    bars = synchronize_minutes(
        *(series(captured, name, Timeframe.M1) for name in ("spot", "ce", "pe")),
        start=datetime.fromisoformat(captured["report"]["sample_start"]),
        end=datetime.fromisoformat(captured["report"]["sample_end_exclusive"]),
    )
    assert len(bars) == 30
    assert bars[12].ce is None and not bars[12].is_complete
    assert bars[12].spot is not None and bars[12].pe is not None
    assert bars[11].is_complete and bars[13].is_complete


def test_capture_provenance_and_coverage_claims(captured):
    provenance = captured["provenance"]
    assert provenance["source"] == "authenticated_fyers_api"
    assert provenance["synthetic"] is False
    assert provenance["contract_discovery_original_option_count"] == 564
    assert provenance["contract_discovery_options_trimmed_to_selected_pair"] is True
    assert "full lookback limits are not verified" in captured["report"]["coverage"]["scope"]
    forbidden = {"access_token", "auth_code", "Authorization", "FYERS_APP_SECRET", "client_id"}

    def inspect(value):
        if isinstance(value, dict):
            assert not (forbidden & value.keys())
            for item in value.values():
                inspect(item)
        elif isinstance(value, list):
            for item in value:
                inspect(item)

    inspect(captured)
