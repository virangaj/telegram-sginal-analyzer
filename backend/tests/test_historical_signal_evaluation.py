import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.routes import signals
from app.database.base import get_db
from app.database.models import Base, Channel, Message, Signal, SignalEntry, SignalHistoricalEvaluation, SignalTakeProfit
from app.market.providers import dukascopy
from app.market.providers.dukascopy import HistoricalDataError, HistoricalTick, HistoricalTickBatch
from app.services import historical_signal_evaluation as service
from app.trade.historical_evaluation import EntryObservation, HistoricalComparison


def tick(at, bid, ask):
    return HistoricalTick(timestamp=at, bid=bid, ask=ask)


def test_each_buy_limit_entry_is_evaluated_independently():
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    comparison = HistoricalComparison(
        direction="BUY", order_type="LIMIT", stop=90, target=110,
        entries=[EntryObservation(1, 100), EntryObservation(2, 95)],
    )
    comparison.observe(tick(at, 99.8, 100))
    comparison.observe(tick(at + timedelta(seconds=1), 110, 110.2))
    first, second = comparison.entries
    assert first.entry_quote == 100
    assert first.first_level == "TP1"
    assert first.first_level_quote == 110
    assert not first.ambiguous
    assert second.entry_at is None
    assert second.first_level is None


def test_sell_stop_and_duplicate_timestamp_are_ambiguous():
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    comparison = HistoricalComparison(
        direction="SELL", order_type="STOP", stop=110, target=90,
        entries=[EntryObservation(1, 100)],
    )
    comparison.observe(tick(at, 100, 100.1))
    comparison.observe(tick(at + timedelta(seconds=1), 89.8, 89.9))
    comparison.observe(tick(at + timedelta(seconds=1), 110, 110.1))
    entry = comparison.entries[0]
    assert entry.entry_quote == 100
    assert entry.first_level_quote == 89.9
    assert entry.first_level == "TP1"
    assert entry.ambiguous


def test_same_tick_entry_and_stop_is_ambiguous():
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    comparison = HistoricalComparison(
        direction="BUY", order_type="MARKET", stop=90, target=110,
        entries=[EntryObservation(1, 100)],
    )
    comparison.observe(tick(at, 89, 90))
    assert comparison.entries[0].first_level == "SL"
    assert comparison.entries[0].ambiguous


def test_evaluation_api_saves_and_reuses_seven_day_snapshot(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=8)).replace(tzinfo=None)
        channel = Channel(external_channel_id="1", channel_name="Test")
        db.add(channel)
        db.flush()
        message = Message(channel_id=channel.id, external_message_id="1", raw_text="test", received_at=start)
        db.add(message)
        db.flush()
        signal = Signal(
            channel_id=channel.id, message_id=message.id, symbol="XAUUSD", direction="BUY",
            order_type="LIMIT", stop_loss=90, normalized_json=json.dumps({}), created_at=start,
        )
        signal.entries = [SignalEntry(entry_price=100, sequence=1)]
        signal.take_profits = [SignalTakeProfit(price=110, sequence=1)]
        db.add(signal)
        db.commit()
        signal_id = signal.id

        async def fake_fetch(symbol, from_time, to_time):
            ticks = ()
            if from_time == start.replace(tzinfo=timezone.utc):
                ticks = (
                    tick(from_time + timedelta(seconds=1), 99.8, 100),
                    tick(from_time + timedelta(seconds=2), 110, 110.2),
                )
            return HistoricalTickBatch(
                symbol=symbol, provider_symbol="xauusd", start=from_time,
                end=to_time, fetched_at=now, ticks=ticks,
            )

        monkeypatch.setattr(service, "fetch_historical_ticks", fake_fetch)
        app = FastAPI()
        app.include_router(signals.router)
        app.dependency_overrides[get_db] = lambda: db

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                before = await client.get(f"/api/signals/{signal_id}/historical-evaluation")
                assert before.status_code == 200 and before.json() is None
                response = await client.post(f"/api/signals/{signal_id}/historical-evaluation")
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["coverage"] == "unverified"
                assert result["provider"] == "Dukascopy"
                assert result["entries"][0]["first_level"] == "TP1"
                assert result["entries"][0]["ambiguous"] is False
                assert result["tick_count"] == 2
                assert result["empty_intervals"] > 0
                assert datetime.fromisoformat(result["end"]) - datetime.fromisoformat(result["start"]) == timedelta(days=7)
                repeated = await client.post(f"/api/signals/{signal_id}/historical-evaluation")
                assert repeated.status_code == 200
                assert repeated.json()["snapshot_hash"] == result["snapshot_hash"]
                assert db.query(SignalHistoricalEvaluation).count() == 1
                saved = await client.get(f"/api/signals/{signal_id}/historical-evaluation")
                assert saved.json()["snapshot_hash"] == result["snapshot_hash"]
                denied = await client.post(
                    f"/api/signals/{signal_id}/historical-evaluation",
                    headers={"Origin": "https://untrusted.example"},
                )
                assert denied.status_code == 403

        asyncio.run(check())
    engine.dispose()


def test_revised_signal_cannot_be_replayed_without_revision_timeline():
    class SignalStub:
        symbol = "XAUUSD"
        direction = "BUY"
        order_type = "LIMIT"
        status = "pending"
        normalized_json = '{"manual_edits":[{}]}'

    with pytest.raises(ValueError, match="revision timeline"):
        service.evaluation_input(SignalStub())


def test_provider_uses_millisecond_bounds_and_rejects_out_of_order_ticks(monkeypatch):
    start = datetime(2024, 1, 3, 12, 0, 0, 500, tzinfo=timezone.utc)
    end = start + timedelta(seconds=2)
    args_seen = []

    class Process:
        returncode = 0

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stdout.feed_data(json.dumps([
                {"timestamp": int((start + timedelta(seconds=1)).timestamp() * 1000), "bidPrice": 100, "askPrice": 101},
                {"timestamp": int((start + timedelta(milliseconds=1)).timestamp() * 1000), "bidPrice": 100, "askPrice": 101},
            ]).encode())
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            return self.returncode

    async def create_process(*args, **kwargs):
        args_seen.extend(args)
        return Process()

    monkeypatch.setattr(dukascopy.asyncio, "create_subprocess_exec", create_process)
    with pytest.raises(HistoricalDataError, match="invalid historical ticks"):
        asyncio.run(dukascopy.fetch_historical_ticks("XAUUSD", start, end))
    assert datetime.fromisoformat(args_seen[-2]) == start.replace(microsecond=1000)
    assert datetime.fromisoformat(args_seen[-1]) == end.replace(microsecond=1000)


def test_provider_cancellation_terminates_subprocess(monkeypatch):
    class Process:
        returncode = None

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.killed = False

        def kill(self):
            self.killed = True
            self.returncode = -1

        async def wait(self):
            return self.returncode

    async def check():
        process = Process()

        async def create_process(*args, **kwargs):
            return process

        monkeypatch.setattr(dukascopy.asyncio, "create_subprocess_exec", create_process)
        start = datetime(2024, 1, 3, tzinfo=timezone.utc)
        task = asyncio.create_task(dukascopy.fetch_historical_ticks("XAUUSD", start, start + timedelta(minutes=1)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.killed

    asyncio.run(check())
