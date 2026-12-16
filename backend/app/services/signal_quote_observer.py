"""Prospectively record fresh quote samples observed at signal levels."""

import asyncio
import logging
import math
from datetime import datetime, timezone

from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.database.base import SessionLocal
from app.database.models import (
    Signal,
    SignalEntry,
    SignalQuoteObservation,
    SignalStatus,
)
from app.market.providers.biquote import BiquoteMarketDataProvider, MarketSnapshot

logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _entry_triggered(signal: Signal, entry: SignalEntry, bid: float, ask: float) -> tuple[bool, str]:
    if signal.direction == "BUY":
        side, quote = "ask", ask
        reached = quote <= entry.entry_price if signal.order_type == "LIMIT" else quote >= entry.entry_price
    elif signal.direction == "SELL":
        side, quote = "bid", bid
        reached = quote >= entry.entry_price if signal.order_type == "LIMIT" else quote <= entry.entry_price
    else:
        return False, ""
    return reached, side


def _exit_observed(signal: Signal, level_type: str, level: float, bid: float, ask: float) -> tuple[bool, str]:
    if signal.direction == "BUY":
        side, quote = "bid", bid
        reached = quote <= level if level_type == "STOP_LOSS" else quote >= level
    elif signal.direction == "SELL":
        side, quote = "ask", ask
        reached = quote >= level if level_type == "STOP_LOSS" else quote <= level
    else:
        return False, ""
    return reached, side


def record_quote_observations(db: Session, snapshot: MarketSnapshot) -> int:
    """Persist first qualifying level observations from one fresh provider snapshot."""
    if (
        snapshot.status != "live"
        or snapshot.bid is None
        or snapshot.ask is None
        or not math.isfinite(snapshot.bid)
        or not math.isfinite(snapshot.ask)
        or snapshot.bid <= 0
        or snapshot.ask < snapshot.bid
        or snapshot.timestamp is None
        or not snapshot.source
    ):
        return 0

    quote_at = _utc(snapshot.timestamp)
    fetched_at = _utc(snapshot.fetched_at or snapshot.timestamp)
    signals = (
        db.query(Signal)
        .options(
            selectinload(Signal.entries),
            selectinload(Signal.take_profits),
            selectinload(Signal.quote_observations),
        )
        .filter(
            Signal.symbol == snapshot.symbol,
            Signal.status.in_([SignalStatus.PENDING, SignalStatus.ACTIVE]),
        )
        .all()
    )
    created_count = 0

    for signal in signals:
        if signal.created_at is None or quote_at <= _utc(signal.created_at):
            continue
        if signal.direction not in ("BUY", "SELL") or signal.order_type not in ("MARKET", "LIMIT", "STOP"):
            continue

        existing = {
            (observation.level_type, observation.sequence): observation
            for observation in signal.quote_observations
        }
        entries = sorted(signal.entries, key=lambda item: item.sequence)
        targets = sorted(signal.take_profits, key=lambda item: item.sequence)

        for entry in entries:
            is_market_reference = signal.order_type == "MARKET"
            if is_market_reference:
                triggered = True
                side = "ask" if signal.direction == "BUY" else "bid"
                observed_price = snapshot.ask if side == "ask" else snapshot.bid
                level_type = "ENTRY_REFERENCE"
            elif signal.order_type in ("LIMIT", "STOP"):
                triggered, side = _entry_triggered(signal, entry, snapshot.bid, snapshot.ask)
                observed_price = snapshot.ask if side == "ask" else snapshot.bid
                level_type = "ENTRY_TRIGGER"
            else:
                continue

            key = (level_type, entry.sequence)
            if triggered and key not in existing:
                observation = SignalQuoteObservation(
                    level_type=level_type,
                    sequence=entry.sequence,
                    level_price=entry.entry_price,
                    observed_price=observed_price,
                    quote_side=side,
                    source=snapshot.source,
                    provider=snapshot.provider,
                    quote_timestamp=quote_at,
                    fetched_at=fetched_at,
                    classification="reference_only" if is_market_reference else "observed",
                )
                signal.quote_observations.append(observation)
                existing[key] = observation
                created_count += 1

        entry_observations = [
            observation
            for (level_type, _), observation in existing.items()
            if level_type in ("ENTRY_REFERENCE", "ENTRY_TRIGGER")
        ]
        if not entry_observations:
            continue
        same_sample_as_entry = any(
            _utc(observation.quote_timestamp) >= quote_at
            for observation in entry_observations
        )
        exit_levels = [("STOP_LOSS", 1, signal.stop_loss)] + [
            ("TAKE_PROFIT", target.sequence, target.price) for target in targets
        ]
        for level_type, sequence, price in exit_levels:
            key = (level_type, sequence)
            if key in existing:
                continue
            reached, side = _exit_observed(signal, level_type, price, snapshot.bid, snapshot.ask)
            if not reached:
                continue
            signal.quote_observations.append(
                SignalQuoteObservation(
                    level_type=level_type,
                    sequence=sequence,
                    level_price=price,
                    observed_price=snapshot.bid if side == "bid" else snapshot.ask,
                    quote_side=side,
                    source=snapshot.source,
                    provider=snapshot.provider,
                    quote_timestamp=quote_at,
                    fetched_at=fetched_at,
                    classification="ambiguous" if same_sample_as_entry else "observed",
                )
            )
            created_count += 1

    if created_count:
        db.commit()
    return created_count


async def run_signal_quote_observer(provider: BiquoteMarketDataProvider) -> None:
    """Poll configured Biquote symbols and record sampled level observations."""
    allowed_symbols = {
        symbol.strip().upper()
        for symbol in settings.biquote_symbols.split(",")
        if symbol.strip()
    }
    interval = max(1, settings.biquote_poll_interval_seconds)

    while True:
        try:
            with SessionLocal() as db:
                symbols = {
                    symbol.upper()
                    for (symbol,) in (
                        db.query(Signal.symbol)
                        .filter(Signal.status.in_([SignalStatus.PENDING, SignalStatus.ACTIVE]))
                        .distinct()
                        .all()
                    )
                    if symbol.upper() in allowed_symbols
                }
                for symbol in sorted(symbols):
                    try:
                        snapshot = await provider.get_snapshot(symbol.upper())
                        record_quote_observations(db, snapshot)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        db.rollback()
                        logger.exception("Quote observation failed for configured symbol %s", symbol)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Quote observation cycle failed")
        await asyncio.sleep(interval)
