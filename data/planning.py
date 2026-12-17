"""Spot-only preparation. No option history reads, fills, or performance metrics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal

from data.cache import (
    CacheStore,
    DownloadRequest,
    HistoricalDownloader,
    mark_complete,
    needs_download,
)
from data.discovery import DAY
from data.fyers_sample import SPOT
from data.metadata import ContractRecord, TradingCalendar
from data.series import SessionWindow, aggregate_spot_five_minutes
from data.storage import DataError, exclusive_lock, read_json
from models import IST, AccountState, Candle, DailySessionState, StrategyConfig
from strategy.contracts import select_expiry
from strategy.entries import Observation, evaluate_entry, opening_range
from strategy.indicators import IndicatorCalculator

OPEN = time(9, 15)
CLOSE = time(15, 30)
MAX_DAYS = 90


def chunk(symbol: str, first: date, last: date) -> DownloadRequest:
    """Include the entire last session, without requesting the following date."""
    return DownloadRequest(
        symbol,
        datetime.combine(first, OPEN, IST),
        datetime.combine(last, CLOSE, IST),
        expired=symbol != SPOT,
    )


def probe_spot(
    downloader: HistoricalDownloader, first: date, end: date
) -> tuple[list[DownloadRequest], dict[date, list[Candle]]]:
    """Probe newest first. Empty chunks and non-regular prints do not imply sessions."""
    requests = []
    spot = defaultdict(list)
    last = end
    while first <= last:
        start = max(first, last - (MAX_DAYS - 1) * DAY)
        request = chunk(SPOT, start, last)
        requests.append(request)
        for bar in downloader.fetch(request):
            if OPEN <= bar.timestamp.time() < CLOSE:
                spot[bar.session_date].append(bar)
        last = start - DAY
    return requests[::-1], dict(spot)


def publish_spot(
    probes: CacheStore,
    store: CacheStore,
    requests: Sequence[DownloadRequest],
    spot: Mapping[date, list[Candle]],
    holdout: date,
) -> list[DownloadRequest]:
    """Split validated probes locally. Only regular-session rows enter replay artifacts.

    Filter both source rows and normalized rows, preserving exact provider values.
    Probe checkpoints stay separate so even the first run has no mixed replay artifact.
    """
    published = []
    with exclusive_lock(store.root / "account.lock"):
        state = store.load_state()
        for request in requests:
            days = sorted(d for d in spot if request.start.date() <= d <= request.end.date())
            raw = read_json(probes.artifact_path(request))["raw"]
            for group in ([d for d in days if d < holdout], [d for d in days if d >= holdout]):
                if not group:
                    continue
                final = chunk(SPOT, group[0], group[-1])
                bars = [bar for day in group for bar in spot[day]]
                cached = store.load_artifact(final)
                if needs_download(state, final, cache_valid=cached is not None):
                    labels = {int(b.timestamp.timestamp()) for b in bars}
                    rows = [row for row in raw["candles"] if int(Decimal(str(row[0]))) in labels]
                    store.save_artifact(final, {**raw, "candles": rows}, bars)
                    cached = store.load_artifact(final)
                    mark_complete(state, final)
                if cached != bars:
                    raise DataError("Replay spot data disagrees with probe; inspect the cache")
                published.append(final)
        store.save_state(state)
    return published


def candidates(
    spot: Mapping[date, list[Candle]],
    calendar: TradingCalendar,
    records: Sequence[ContractRecord],
    start: date,
    end: date,
) -> dict[str, set[date]]:
    """Union every first setup and every possible continuation on first-setup days."""
    # Capital is required by the shared config but never used for pricing or sizing here.
    config = StrategyConfig(Decimal(1))
    account = AccountState.initialize(config.starting_capital_inr)
    indicators = IndicatorCalculator(config)
    history: list[Observation] = []
    needed: dict[str, set[date]] = defaultdict(set)
    by_expiry: dict[date, list[ContractRecord]] = defaultdict(list)
    for record in records:
        by_expiry[record.contract.expiry].append(record)
    warmup_bars = 0
    for day in sorted(spot):
        if day > end:
            break
        window = SessionWindow(datetime.combine(day, OPEN, IST), datetime.combine(day, CLOSE, IST))
        grouped = aggregate_spot_five_minutes(
            spot[day], windows=[window], symbol=SPOT, as_of=window.end
        )
        if day < start:
            warmup_bars += len(grouped.bars)
        elif warmup_bars < config.warmup_candles:
            raise DataError(f"Only {warmup_bars} complete warmup bars; increase --warmup-sessions")
        offset = len(history)
        for bar in grouped.bars:
            history.append((bar, indicators.update(bar, as_of=bar.close_time)))
        if day >= start:
            expiry = select_expiry(calendar, day, config.min_expiry_sessions_after_today)
            symbols = _session_candidates(
                history, offset, day, config, account, calendar, by_expiry[expiry]
            )
            for symbol in symbols:
                needed[symbol].add(day)
        history = history[-12:]
    return dict(needed)


def _session_candidates(
    history: Sequence[Observation],
    offset: int,
    day: date,
    config: StrategyConfig,
    account: AccountState,
    calendar: TradingCalendar,
    records: Sequence[ContractRecord],
) -> set[str]:
    """Give each evaluation only observations through its close, including prior-day lags."""
    freeze = datetime.combine(day, config.opening_range_end, IST)
    orb = opening_range(
        [b for b, _ in history[offset:] if b.close_time <= freeze], config, as_of=freeze
    )
    if orb is None:
        return set()
    symbols = set()

    def scan(state: DailySessionState, earliest: time, latest: time) -> None:
        for i in range(offset, len(history)):
            now = history[i][0].close_time
            if not earliest <= now.time() <= latest:
                continue
            intent = evaluate_entry(
                history[max(0, i - 12) : i + 1],
                state,
                account,
                config,
                calendar,
                records,
                as_of=now,
            )
            if intent:
                symbols.update((intent.ce_contract_id, intent.pe_contract_id))

    scan(
        DailySessionState(day, opening_range=orb), config.first_entry_start, config.first_entry_end
    )
    if symbols:
        # This hypothetical cooldown boundary lets evaluate_entry check every
        # continuation from 09:55, independently of option prices and actual exits.
        eligible = DailySessionState(
            day, baskets_entered=1, last_exit_time=datetime.combine(day, time(9, 40), IST)
        )
        scan(eligible, time(9, 55), time(13, 55))
    return symbols


def option_chunks(needed: Mapping[str, Iterable[date]], holdout: date) -> list[DownloadRequest]:
    """Pack each fixed contract's needed dates without padding across the split."""
    requests = []
    for symbol, dates in needed.items():
        first = last = None
        for day in sorted(set(dates)):
            if first is None:
                first = day
            elif (day - first).days >= MAX_DAYS or first < holdout <= day:
                requests.append(chunk(symbol, first, last))
                first = day
            last = day
        if first is not None:
            requests.append(chunk(symbol, first, last))
    return sorted(requests, key=lambda r: (r.start, r.symbol))
