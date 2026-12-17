"""Offline T4 preparation through real cache, indicators, selection and T10 readers."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from data import prepare
from data.cache import CacheStore, HistoricalDownloader, QuotaExceeded
from data.discovery import (
    DAY,
    DEFAULT_RULES,
    discover_calendar,
    discover_contracts,
    holidays,
    load_rules,
    parse_symbol,
)
from data.fyers_sample import SPOT, FyersHTTPError
from data.metadata import TradingCalendar, load_calendar, load_contracts
from data.planning import chunk, option_chunks
from data.storage import DataError, read_json, write_json
from engine.cli import _cache_reader
from engine.market import split_sessions
from models import IST, OptionType

ROOT = Path("data_cache")
STORE = CacheStore(ROOT / "fyers")
PLAN = ROOT / "option_plan.json"
INDEX = ROOT / "requests.json"
DAYS = [date(2025, 12, 15) + i * DAY for i in (0, 1, 2, 3, 4, 7, 8, 9, 11)]
EXPIRY = date(2025, 12, 30)
NEXT = date(2026, 1, 6)
SETUP = ["prepare", "--end", str(DAYS[-1]), "--lookback-days", "95"]


def at(day, hour=9, minute=15):
    return datetime.combine(day, time(hour, minute), IST)


def symbols(expiry):
    code = {EXPIRY: "25DEC", NEXT: "26106"}[expiry]
    return [
        f"NSE:NIFTY{code}{strike}{side}"
        for strike in (25000, 25100, 25200, 25400)
        for side in ("CE", "PE")
    ]


def bars(day):
    """Trend warmup, a 09:35 expansion, then a continuation at another strike."""
    for minute in range(375):
        i = minute // 5
        if day < DAYS[5]:
            n = 75 * DAYS.index(day) + i
            price = 24625 + n + 2 * (n % 2)
        else:
            price = [25002, 25003, 25004][i] if i < 3 else (25020 if i < 8 else 25100)
            if i >= 14:
                price = 24925 + i + 2 * (i % 2)
        yield [
            int((at(day) + timedelta(minutes=minute)).timestamp()),
            price,
            price + 1,
            price - 1,
            price,
            10,
        ]


class FakeAPI:
    """Only the four read-only operations. No actual FYERS credentials or I/O."""

    def __init__(self):
        self.calls = []
        self.budgets = []
        self.expiries = [EXPIRY, NEXT]
        self.failure = None

    def client(self, client_id, token, *, expired_budget):
        assert client_id == "test-ID" and token == "test-secret"
        self.budgets.append(expired_budget)
        return self

    def get(self, op, params):
        self.calls.append((op, params))
        if op == "expiries":
            first, last = (date.fromisoformat(params[key]) for key in ("range_from", "range_to"))
            values = [str(d) for d in self.expiries if first <= d <= last]
            return {"s": "ok", "data": {"expiry_dates": {"options": values}}}
        if op == "contracts":
            expiry = date.fromisoformat(params["expiry_date"])
            return {
                "s": "ok",
                "data": {"expiry_date": str(expiry), "contracts": {"options": symbols(expiry)}},
            }
        start, end = [int(params[k]) for k in ("range_from", "range_to")]
        if op == "history":
            assert params["symbol"] == SPOT and params["resolution"] == "1"
            rows = [r for d in DAYS if start <= at(d).timestamp() <= end for r in bars(d)]
            # An evening print on a missing weekday cannot create a regular session.
            late = int(at(date(2025, 12, 25), 18).timestamp())
            if start <= late <= end:
                rows.append([late, 42, 42, 42, 42, 0])
            return {"s": "ok" if rows else "no_data", "candles": rows, "message": "test-secret"}
        assert op == "expired_history" and self.budgets[-1] > 0
        if self.failure:
            raise self.failure
        return {"s": "ok", "candles": [[start, 100, 101, 99, 100, 10]]}

    def operations(self, op):
        return [params for name, params in self.calls if name == op]


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FYERS_CLIENT_ID", "test-ID")
    monkeypatch.delenv("FYERS_ACCESS_TOKEN", raising=False)
    Path(".env").write_text("FYERS_CLIENT_ID=wrong\nexport FYERS_ACCESS_TOKEN='test-secret'\n")
    fake = FakeAPI()
    monkeypatch.setattr(prepare, "FyersClient", fake.client)
    return fake


@pytest.fixture
def prepared(api):
    assert prepare.main(SETUP) == 0
    return api


def test_spot_only_and_engine_compatible(api, capsys):
    prepared = api
    assert prepare.main(SETUP) == 0
    assert prepared.budgets == [0]
    assert not prepared.operations("expired_history")
    assert STORE.load_state().expired_attempts == {}
    probes = prepared.operations("history")
    assert len(probes) == 2 and probes[0]["range_from"] > probes[1]["range_from"]
    for req in probes:
        first, last = (
            datetime.fromtimestamp(int(req[key]), IST).date() for key in ("range_from", "range_to")
        )
        assert first <= last <= DAYS[-1] and (last - first).days < 90
    assert [r["expiry_date"] for r in prepared.operations("contracts")] == [str(EXPIRY), str(NEXT)]
    calendar = load_calendar(ROOT / "calendar.json")
    assert [d for d in calendar.sessions if d <= DAYS[-1]] == DAYS
    assert calendar.covered_through == DAYS[-1] + 21 * DAY
    assert calendar.expiries == (EXPIRY, NEXT)
    records = load_contracts(ROOT / "contracts.csv")
    assert {r.contract.contract_id for r in records} == set(symbols(EXPIRY) + symbols(NEXT))
    assert {r.source for r in records} == {"NSE/FAOP/70616"}
    for row in records:
        assert row.contract.lot_size == (75 if row.contract.expiry == EXPIRY else 65)
        assert row.contract.tick_size == Decimal("0.05")
        assert row.contract.effective_date <= DAYS[5]
    plan = read_json(PLAN)
    holdout = split_sessions(DAYS[5:]).out_of_sample[0]
    assert (plan["warmup_from"], plan["start"], plan["end"], plan["holdout_start"]) == (
        str(DAYS[0]),
        str(DAYS[5]),
        str(DAYS[-1]),
        str(holdout),
    )
    assert "2025-12-25" in plan["missing_weekdays"]
    output = capsys.readouterr().out
    assert "2025-12-25" in output and "holdout_start=2025-12-26" in output
    assert "test-secret" not in output
    assert all(b"test-secret" not in p.read_bytes() for p in ROOT.rglob("*") if p.is_file())
    spot, planned = prepare._read_plan(PLAN)
    assert set(planned.values()) == {"train", "oos"}
    assert len(spot) == 2 and read_json(INDEX) == [r.record() for r in spot]
    assert STORE.load_state().completed == {r.key for r in spot}
    for req in [*spot, *planned]:
        assert not req.start < at(holdout) < req.end
    assert {r.symbol for r in planned if r.start.date() == DAYS[5]} == set(symbols(EXPIRY)[:4])
    train = _cache_reader(STORE.root, INDEX, holdout)
    assert all(len(train(d, SPOT)) == 375 for d in DAYS[:-1])
    assert not train(date(2025, 12, 25), SPOT)
    with pytest.raises(DataError, match="holdout"):
        train(holdout, SPOT)
    assert len(_cache_reader(STORE.root, INDEX, None)(holdout, SPOT)) == 375


@pytest.mark.parametrize(
    ("symbol", "expiry", "strike", "side"),
    [
        ("NSE:NIFTY26D0125750CE", date(2026, 12, 1), "25750", OptionType.CE),
        ("NSE:NIFTY26DEC25750PE", date(2026, 12, 29), "25750", OptionType.PE),
        ("NSE:NIFTY26O0624999.50CE", date(2026, 10, 6), "24999.50", OptionType.CE),
        ("NSE:NIFTY2610625750PE", NEXT, "25750", OptionType.PE),
    ],
)
def test_symbol_formats(symbol, expiry, strike, side):
    assert parse_symbol(symbol, expiry) == (Decimal(strike), side)


@pytest.mark.parametrize(
    "symbol",
    [
        "NSE:NIFTY2610725000CE",
        "NSE:NIFTY26DEC25000PE",
        "NSE:NIFTY26JAN25000FUT",
        "NSE:BANKNIFTY2610625000PE",
        "bad",
        None,
    ],
)
def test_malformed_or_wrong_expiry_rejected(symbol):
    with pytest.raises(DataError, match="symbol"):
        parse_symbol(symbol, NEXT)


@pytest.mark.parametrize("ext", ["csv", "json"])
def test_rule_overrides_are_complete_and_sourced(api, ext):
    path = Path("lots." + ext)
    row = dict(
        expiry_from=str(EXPIRY),
        expiry_through=str(EXPIRY),
        lot_size="40",
        tick_size="0.10",
        source="test archive",
    )
    if ext == "csv":
        path.write_text(",".join(row) + "\n" + ",".join(row.values()) + "\n")
    else:
        write_json(path, [row])
    rules = load_rules(path)
    calendar = TradingCalendar(DAYS[0], NEXT, (*DAYS, EXPIRY, NEXT), (EXPIRY, NEXT), "test")
    with pytest.raises(DataError, match="one sourced"):
        discover_contracts(api, calendar, DAYS[5], rules, ROOT)
    assert rules[0].lot == 40 and rules[0].tick == Decimal("0.10")
    with pytest.raises(DataError, match="one sourced"):
        discover_contracts(api, calendar, DAYS[5], rules * 2, ROOT)
    write_json(Path("invalid.json"), [{**row, "source": " "}])
    with pytest.raises(DataError, match="source"):
        load_rules(Path("invalid.json"))


def test_calendar_range_limit_holidays_and_gap(api):
    path = Path("holidays.txt")
    path.write_text("2026-01-01\n")
    write_json(Path("holidays.json"), ["2026-01-01"])
    excluded = holidays(path)
    assert excluded == holidays(Path("holidays.json"))
    calendar = discover_calendar(api, [date(2025, 1, 1), *DAYS], DAYS[-1], excluded)
    assert len(api.operations("expiries")) == 2
    assert date(2026, 1, 1) not in calendar.sessions
    assert date(2025, 12, 27) not in calendar.sessions
    assert date(2025, 12, 25) not in calendar.sessions
    unmapped = date(2025, 12, 31)
    calendar = TradingCalendar(DAYS[0], unmapped, (unmapped,), (unmapped,), "test")
    with pytest.raises(DataError, match="one sourced"):
        discover_contracts(api, calendar, DAYS[5], DEFAULT_RULES, ROOT)


def test_ninety_days_and_split_for_same_fixed_contract():
    symbol = symbols(NEXT)[0]
    d = date(2025, 1, 1)
    planned = option_chunks({symbol: [d + i * DAY for i in (91, 90, 0, 89, 0, 93)]}, d + 91 * DAY)
    assert planned == [
        chunk(symbol, d, d + 89 * DAY),
        chunk(symbol, d + 90 * DAY, d + 90 * DAY),
        chunk(symbol, d + 91 * DAY, d + 93 * DAY),
    ]


def test_fetch_resume_repair_index_and_replay(prepared, monkeypatch):
    spot, options = prepare._read_plan(PLAN)
    assert len(options) >= 4
    assert prepare.main(["fetch-options", "--max-requests", "1"]) == 0
    assert len(prepared.operations("expired_history")) == 1
    saved = read_json(INDEX)
    assert len(saved) == len(spot) + 1
    # Simulate process death just before publishing the newly completed request.
    write_json(INDEX, saved[:-1] + saved[:1])
    assert prepare.main(["fetch-options"]) == 0
    assert len(prepared.operations("expired_history")) == len(options)
    assert prepare.main(["fetch-options"]) == 0
    assert len(prepared.operations("expired_history")) == len(options)
    assert read_json(INDEX) == [r.record() for r in [*spot, *options]]
    for r, window in options.items():
        reader = _cache_reader(STORE.root, INDEX, DAYS[-1] if window == "train" else None)
        assert reader(r.start.date(), r.symbol)[0].timestamp == r.start
    original = CacheStore.load_artifact

    def spot_only(self, req):
        assert not req.expired
        return original(self, req)

    monkeypatch.setattr(CacheStore, "load_artifact", spot_only)
    assert prepare.main(SETUP) == 0
    assert len(prepared.operations("history")) == 2
    assert len(prepared.operations("contracts")) == 2
    assert read_json(INDEX) == [r.record() for r in [*spot, *options]]


def test_budget_and_day_rollover(prepared, capsys):
    today = datetime.now(IST).date()
    state = STORE.load_state()
    state.expired_attempts[str(today)] = 9
    STORE.save_state(state)
    assert prepare.main(["fetch-options"]) == 0
    assert prepare.main(["fetch-options"]) == 0
    assert "quota reached" in capsys.readouterr().out
    assert len(prepared.operations("expired_history")) == 1
    state = STORE.load_state()
    assert state.expired_attempts.pop(str(today)) == 10
    state.expired_attempts[str(today - DAY)] = 10
    STORE.save_state(state)
    assert prepare.main(["fetch-options"]) == 0
    assert len(prepared.operations("expired_history")) == len(read_json(PLAN)["requests"])


def test_quota_race_stops_and_preserves_first_success(prepared, monkeypatch, capsys):
    original = HistoricalDownloader.fetch

    def stop_after_one(self, req):
        if prepared.operations("expired_history"):
            raise QuotaExceeded()
        return original(self, req)

    monkeypatch.setattr(HistoricalDownloader, "fetch", stop_after_one)
    assert prepare.main(["fetch-options"]) == 0
    assert "1 completed" in capsys.readouterr().out
    assert sum(r["expired"] for r in read_json(INDEX)) == 1


def test_rate_limit_counts_failed_attempt_and_stops(prepared):
    prepared.failure = FyersHTTPError(429, "expired_history", -429, 30)
    assert prepare.main(["fetch-options"]) == 0
    assert len(prepared.operations("expired_history")) == 1
    assert sum(STORE.load_state().expired_attempts.values()) == 1
    assert not any(r["expired"] for r in read_json(INDEX))


def test_dry_run_is_offline_and_read_only_then_filter_by_window(prepared, monkeypatch):
    def no_client(*args, **kwargs):
        pytest.fail("dry run attempted to initialize a client")

    before = {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}
    with monkeypatch.context() as m:
        m.setattr(prepare, "FyersClient", no_client)
        assert prepare.main(["fetch-options", "--dry-run"]) == 0
    assert before == {p: p.read_bytes() for p in ROOT.rglob("*") if p.is_file()}
    assert prepare.main(["fetch-options", "--from-date", str(DAYS[-1]), "--window", "train"]) == 0
    assert not prepared.operations("expired_history")
    assert prepare.main(["fetch-options", "--window", "train", "--max-requests", "2"]) == 0
    assert len(prepared.operations("expired_history")) == 2
    assert all(
        int(p["range_to"]) < at(DAYS[-1]).timestamp()
        for p in prepared.operations("expired_history")
    )


@pytest.mark.parametrize("limit", ["0", "11"])
def test_invalid_budget_rejected_before_io(api, limit):
    with pytest.raises(SystemExit):
        prepare.main(["fetch-options", "--max-requests", limit])
    assert not api.calls


def test_invalid_dates_and_short_warmup(api, capsys):
    assert prepare.main(["prepare", "--end", str(datetime.now(IST).date())]) == 2
    assert not api.calls
    assert prepare.main([*SETUP, "--warmup-sessions", "1"]) == 2
    assert "warmup bars" in capsys.readouterr().err
    assert not PLAN.exists() and not api.operations("expired_history")


def test_tampered_plan_fails_before_spending(prepared):
    plan = read_json(PLAN)
    plan["requests"][0]["end_exclusive"] = at(DAYS[-1], 15, 30).isoformat()
    write_json(PLAN, plan)
    assert prepare.main(["fetch-options"]) == 2
    assert not prepared.operations("expired_history")


def test_offline_rebuild_needs_no_credentials_or_network(prepared, monkeypatch):
    original = read_json(PLAN)
    calls = prepared.calls.copy()
    monkeypatch.delenv("FYERS_CLIENT_ID")
    assert prepare.main([*SETUP, "--offline"]) == 0
    assert read_json(PLAN) == original
    assert prepared.calls == calls and prepared.budgets == [0]
    assert prepare.main([*SETUP, "--offline", "--lookback-days", "12"]) == 2
    assert read_json(PLAN) == original and prepared.calls == calls


def test_full_daily_cap_and_recent_first(prepared):
    plan = read_json(PLAN)
    # Add the remaining listed strikes on each side to exercise more than one day.
    plan["requests"] = [
        {**chunk(symbol, day, day).record(), "window": window, "expiry": str(EXPIRY)}
        for day, window in ((DAYS[5], "train"), (DAYS[-1], "oos"))
        for symbol in symbols(EXPIRY)
    ]
    write_json(PLAN, plan)
    assert prepare.main(["fetch-options", "--from-date", str(DAYS[5])]) == 0
    assert prepare.main(["fetch-options"]) == 0
    calls = prepared.operations("expired_history")
    assert len(calls) == 10
    assert int(calls[0]["range_from"]) == at(DAYS[-1]).timestamp()
    assert sum(r["expired"] for r in read_json(INDEX)) == 10
    assert sum(STORE.load_state().expired_attempts.values()) == 10


def test_shorter_verified_window_when_expiries_stop_early(api, capsys):
    api.expiries = [DAYS[-1]]
    original = api.get

    def early_expiry(op, params):
        if op == "contracts":
            return {
                "data": {"expiry_date": str(DAYS[-1]), "contracts": {"options": symbols(EXPIRY)}}
            }
        return original(op, params)

    api.get = early_expiry
    assert prepare.main(SETUP) == 0
    plan = read_json(PLAN)
    assert plan["end"] == plan["holdout_start"] == str(DAYS[-3])
    assert plan["last_spot_session"] == str(DAYS[-1])
    assert "no eligible expiry" in capsys.readouterr().out
    assert all(r["end_exclusive"][:10] <= plan["end"] for r in plan["requests"])


def test_multiple_expansions_and_later_continuation(api):
    original = api.get

    def more_setups(op, params):
        payload = original(op, params)
        if op == "history":
            for row in payload["candles"]:
                elapsed = row[0] - int(at(DAYS[5]).timestamp())
                if 20 * 60 <= elapsed < 70 * 60:
                    # Return inside the range, break it again before the second
                    # window opens, and make a new high after 09:55.
                    price = 25003 if elapsed < 25 * 60 else (25200 if elapsed < 40 * 60 else 25400)
                    row[1:5] = [price, price + 1, price - 1, price]
        return payload

    api.get = more_setups
    assert prepare.main(SETUP) == 0
    _, planned = prepare._read_plan(PLAN)
    assert {r.symbol for r in planned if r.start.date() == DAYS[5]} == (
        set(symbols(EXPIRY)[:2]) | set(symbols(EXPIRY)[4:])
    )


def test_missing_artifact_does_not_spend_another_request(prepared, capsys):
    assert prepare.main(["fetch-options", "--max-requests", "1"]) == 0
    completed = prepare._request(read_json(INDEX)[-1])
    STORE.artifact_path(completed).unlink()
    assert prepare.main(["fetch-options"]) == 2
    assert "artifact" in capsys.readouterr().err
    assert len(prepared.operations("expired_history")) == 1


def test_missing_plan_after_failed_preparation(api, capsys):
    assert prepare.main(["fetch-options", "--dry-run"]) == 2
    assert "Option plan missing" in capsys.readouterr().err
    assert not api.calls


def test_future_calendar_projection_stays_out_of_expired_lookup(api):
    yesterday = datetime.now(IST).date() - DAY
    api.expiries = [yesterday]
    calendar = discover_calendar(api, [yesterday], yesterday, set())
    assert api.operations("expiries")[0]["range_to"] == str(yesterday)
    assert calendar.covered_through == yesterday + 21 * DAY
    assert calendar.expiries == (yesterday,)


def test_repeated_monthly_ids_are_one_listing_each(api):
    calendar = TradingCalendar(DAYS[0], EXPIRY, (*DAYS, EXPIRY), (EXPIRY,), "test")
    ids = symbols(EXPIRY)
    write_json(ROOT / f"{EXPIRY}.json", ids + ids[:2])
    rows = discover_contracts(api, calendar, DAYS[5], DEFAULT_RULES, ROOT)
    assert [row.contract.contract_id for row in rows] == ids
