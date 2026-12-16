import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.schemas import signal_to_schema
from app.api.routes import market, signals
from app.database.base import get_db
from app.database.models import (
    Base,
    Channel,
    Message,
    Signal,
    SignalEntry,
    SignalQuoteObservation,
    SignalTakeProfit,
)
from app.market.providers.biquote import MarketSnapshot
from app.services.signal_quote_observer import record_quote_observations
from app.services.signal_quote_progress import quote_progress
from app.services.signal_service import SignalService


def build_database():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = Session(engine)
    channel = Channel(external_channel_id="-1001", channel_name="Test")
    db.add(channel)
    db.flush()
    message = Message(
        channel_id=channel.id,
        external_message_id="1",
        raw_text="signal",
        received_at=datetime(2026, 1, 1),
    )
    db.add(message)
    db.flush()
    signal = Signal(
        message_id=message.id,
        channel_id=channel.id,
        symbol="XAUUSD",
        direction="BUY",
        order_type="LIMIT",
        stop_loss=90,
        normalized_json="{}",
        created_at=datetime(2026, 1, 1),
    )
    signal.entries = [SignalEntry(entry_price=100, sequence=1)]
    signal.take_profits = [SignalTakeProfit(price=110, sequence=1)]
    db.add(signal)
    db.commit()
    return engine, db, signal


def snapshot(at, *, bid, ask, status="live"):
    return MarketSnapshot(
        symbol="XAUUSD",
        bid=bid,
        ask=ask,
        timestamp=at,
        fetched_at=at,
        source="Test feed",
        provider="Biquote",
        status=status,
    )


def test_buy_limit_records_side_aware_entry_then_target_once():
    engine, db, signal = build_database()
    try:
        entry_at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(entry_at, bid=99.9, ask=100)) == 1
        entry = db.query(SignalQuoteObservation).one()
        assert entry.level_type == "ENTRY_TRIGGER"
        assert entry.quote_side == "ask"
        assert entry.classification == "observed"

        target_at = datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(target_at, bid=110, ask=110.1)) == 1
        target = db.query(SignalQuoteObservation).filter_by(level_type="TAKE_PROFIT").one()
        assert target.quote_side == "bid"
        assert target.observed_price == 110
        assert target.classification == "observed"
        assert record_quote_observations(db, snapshot(target_at, bid=110, ask=110.1)) == 0

        response = signal_to_schema(db.get(Signal, signal.id))
        assert response.quote_observations[1].quote_timestamp == target_at
    finally:
        db.close()
        engine.dispose()


def test_market_reference_and_exit_in_same_sample_are_ambiguous():
    engine, db, signal = build_database()
    try:
        signal.order_type = "MARKET"
        db.commit()
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(at, bid=111, ask=112)) == 2
        records = db.query(SignalQuoteObservation).order_by(SignalQuoteObservation.level_type).all()
        entry = next(item for item in records if item.level_type == "ENTRY_REFERENCE")
        target = next(item for item in records if item.level_type == "TAKE_PROFIT")
        assert entry.classification == "reference_only"
        assert entry.observed_price == 112
        assert target.classification == "ambiguous"
    finally:
        db.close()
        engine.dispose()


def test_sell_stop_uses_bid_trigger_and_ask_target_observation():
    engine, db, signal = build_database()
    try:
        signal.direction = "SELL"
        signal.order_type = "STOP"
        signal.stop_loss = 110
        signal.take_profits[0].price = 90
        db.commit()

        entry_at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(entry_at, bid=100, ask=100.1)) == 1
        entry = db.query(SignalQuoteObservation).one()
        assert entry.quote_side == "bid"

        target_at = datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(target_at, bid=89.8, ask=89.9)) == 1
        target = db.query(SignalQuoteObservation).filter_by(level_type="TAKE_PROFIT").one()
        assert target.quote_side == "ask"
        assert target.classification == "observed"
    finally:
        db.close()
        engine.dispose()


def test_stale_and_pre_signal_quotes_are_not_recorded():
    engine, db, _ = build_database()
    try:
        before_signal = datetime(2025, 12, 31, 23, tzinfo=timezone.utc)
        stale = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        assert record_quote_observations(db, snapshot(before_signal, bid=99, ask=100)) == 0
        assert record_quote_observations(db, snapshot(stale, bid=99, ask=100, status="stale")) == 0
        assert db.query(SignalQuoteObservation).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_observed_levels_cannot_be_edited_and_are_removed_with_signal():
    engine, db, signal = build_database()
    try:
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        record_quote_observations(db, snapshot(at, bid=99, ask=100))
        try:
            SignalService.update_signal(db, signal.id, {"entries": [101]})
        except ValueError as error:
            assert "quote observations" in str(error)
        else:
            raise AssertionError("Observed signal levels must remain immutable")

        assert SignalService.delete_signals(db, signal.id) == 1
        assert db.query(SignalQuoteObservation).count() == 0
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize(
    "direction,bid,ask,expected,side",
    [("BUY", 102, 102.2, "favorable", "bid"), ("BUY", 98, 98.2, "unfavorable", "bid"),
     ("SELL", 97.8, 98, "favorable", "ask"), ("SELL", 101.8, 102, "unfavorable", "ask")],
)
def test_quote_progress_uses_first_observed_entry_and_exit_side(direction, bid, ask, expected, side):
    engine, db, signal = build_database()
    try:
        signal.direction = direction
        signal.entries.append(SignalEntry(entry_price=95, sequence=2))
        db.commit()
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        first = SignalQuoteObservation(
            level_type="ENTRY_TRIGGER", sequence=2, level_price=95, observed_price=100,
            quote_side="ask" if direction == "BUY" else "bid", source="Test feed",
            provider="Biquote", quote_timestamp=at, fetched_at=at, classification="observed",
        )
        second = SignalQuoteObservation(
            level_type="ENTRY_TRIGGER", sequence=1, level_price=100, observed_price=105,
            quote_side=first.quote_side, source="Test feed", provider="Biquote",
            quote_timestamp=at + timedelta(seconds=1), fetched_at=at, classification="observed",
        )
        signal.quote_observations.extend([second, first])
        result = quote_progress(signal, snapshot(at + timedelta(seconds=2), bid=bid, ask=ask))
        assert (result["state"], result["price_side"], result["entry_sequence"]) == (expected, side, 2)
    finally:
        db.close()
        engine.dispose()


def test_quote_progress_requires_fresh_matching_feed_and_reference():
    engine, db, signal = build_database()
    try:
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        pending = quote_progress(signal, snapshot(at, bid=99, ask=101))
        assert pending["state"] == "awaiting_observation"
        assert pending["price"] == 100
        record_quote_observations(db, snapshot(at, bid=99, ask=100))
        assert quote_progress(signal, snapshot(at, bid=99, ask=100, status="stale"))["state"] == "unavailable"
        different_feed = snapshot(at, bid=101, ask=102)
        different_feed.source = "Other feed"
        assert quote_progress(signal, different_feed)["state"] == "unavailable"
        assert quote_progress(signal, snapshot(at - timedelta(seconds=1), bid=101, ask=102))["state"] == "unavailable"
        signal.status = "completed"
        assert quote_progress(signal, snapshot(at, bid=101, ask=102))["state"] == "unavailable"
    finally:
        db.close()
        engine.dispose()


def test_market_reference_and_same_time_entries_use_lowest_sequence():
    engine, db, signal = build_database()
    try:
        signal.order_type = "MARKET"
        signal.entries.append(SignalEntry(entry_price=95, sequence=2))
        db.commit()
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        record_quote_observations(db, snapshot(at, bid=99, ask=100))
        result = quote_progress(signal, snapshot(at + timedelta(seconds=1), bid=100, ask=101))
        assert result["entry_sequence"] == 1
        assert result["entry_kind"] == "reference"
        assert result["state"] == "flat"
    finally:
        db.close()
        engine.dispose()


def test_quote_progress_endpoint_returns_direction(monkeypatch):
    engine, db, signal = build_database()
    try:
        at = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        record_quote_observations(db, snapshot(at, bid=99, ask=100))

        class Provider:
            async def get_snapshot(self, symbol):
                return snapshot(at + timedelta(seconds=1), bid=102, ask=103)

        monkeypatch.setattr(market, "get_market_provider", lambda: Provider())
        app = FastAPI()
        app.include_router(signals.router)
        app.dependency_overrides[get_db] = lambda: db

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                response = await client.get("/api/signals/quote-progress")
                assert response.status_code == 200
                assert response.json()[0]["state"] == "favorable"
                assert response.json()[0]["signal_id"] == signal.id

        asyncio.run(check())
    finally:
        db.close()
        engine.dispose()
