"""Exercise command routing with a small, isolated T4 cache of invented prices."""

import json

import pytest

from data.cache import CacheStore, DownloadRequest, DownloadState
from data.storage import write_json
from engine.cli import _cache_reader, main
from engine.market import SPOT
from tests.engine.test_replay import DAYS, at, candle


@pytest.fixture
def cli(tmp_path):
    store = CacheStore(tmp_path / "cache")
    state = DownloadState()
    index = []
    for day in DAYS[:4]:
        req = DownloadRequest(SPOT, at(9, 15, day), at(15, 30, day), False)
        index.append(req.record())
        state.completed.add(req.key)
        bars = [candle(SPOT, at(9, m, day), 25000) for m in range(15, 20)]
        raw = {
            "s": "ok",
            "candles": [
                [int(b.timestamp.timestamp()), b.open, b.high, b.low, b.close, 0] for b in bars
            ],
        }
        store.save_artifact(req, raw, bars)
    store.save_state(state)
    write_json(tmp_path / "requests.json", index)
    write_json(
        tmp_path / "calendar.json",
        {
            "covered_from": str(DAYS[0]),
            "covered_through": str(DAYS[-1]),
            "sessions": list(map(str, DAYS)),
            "expiries": [str(DAYS[-1])],
            "source": "synthetic",
        },
    )
    (tmp_path / "contracts.csv").write_text(
        "contract_id,underlying,expiry,strike,option_type,lot_size,tick_size,"
        "effective_date,valid_until,source\n"
        "C,NIFTY,2025-03-13,25000,CE,75,0.05,2025-03-03,,test\n"
        "P,NIFTY,2025-03-13,25000,PE,75,0.05,2025-03-03,,test\n"
    )
    args = [
        "--cache",
        str(store.root),
        "--requests",
        str(tmp_path / "requests.json"),
        "--calendar",
        str(tmp_path / "calendar.json"),
        "--contracts",
        str(tmp_path / "contracts.csv"),
        "--start",
        str(DAYS[0]),
        "--end",
        str(DAYS[3]),
        "--capital",
        "100000",
        "--output-dir",
        str(tmp_path),
    ]
    return args, store.artifact_path(req)


@pytest.mark.parametrize("command", ["in-sample", "compare", "stress"])
def test_training_never_opens_holdout_artifact(cli, tmp_path, command):
    args, holdout = cli
    holdout.write_text("unreadable holdout")
    main([command, *args])
    paths = sorted(tmp_path.glob(f"{command}-*.json"))
    assert len(paths) == (2 if command == "compare" else 1)
    for path in paths:
        report = json.loads(path.read_text())
        assert report["trade_sessions"] == list(map(str, DAYS[:3]))
        assert report["slippage_multiplier"] == ("2" if command == "stress" else "1")
        assert report["risk_mode"] in path.name
        assert report["curve"][0]["equity"] == "100000"
        assert report["trades"] == [] and report["profit_factor"] is None


def test_explicit_oos_only_trades_holdout(cli, tmp_path):
    args, _ = cli
    main(["oos", *args, "--mode", "premium_pct"])
    report = json.loads((tmp_path / "oos-premium_pct.json").read_text())
    assert report["warmup_sessions"] == list(map(str, DAYS[:3]))
    assert report["trade_sessions"] == [str(DAYS[3])]
    assert report["curve"][0]["time"].startswith(str(DAYS[3]))


def test_cache_reuses_chunks_across_replay_passes(tmp_path, monkeypatch):
    requests = [DownloadRequest(SPOT, at(9, 15, d), at(15, 30, d), False) for d in DAYS]
    index = tmp_path / "requests.json"
    write_json(index, [req.record() for req in requests])
    store = CacheStore(tmp_path / "cache")
    store.save_state(DownloadState(completed={req.key for req in requests}))
    loads = []

    def load(self, req):
        loads.append(req)
        return [candle(req.symbol, req.start, 25000)]

    monkeypatch.setattr(CacheStore, "load_artifact", load)
    read = _cache_reader(store.root, index, None)
    for _ in range(2):
        for day in DAYS:
            assert read(day, SPOT)[0].session_date == day
    assert loads == requests


def test_cross_boundary_artifact_rejected_before_it_is_read(cli, tmp_path, capsys):
    args, _ = cli
    index = tmp_path / "requests.json"
    write_json(
        index, [DownloadRequest(SPOT, at(9, 15, DAYS[0]), at(15, 30, DAYS[3]), False).record()]
    )
    with pytest.raises(SystemExit):
        main(["compare", *args])
    assert "spans the holdout boundary" in capsys.readouterr().err
