"""On-demand, provisional Dukascopy comparison for a signal."""

import asyncio
import hashlib
import json
import math
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import Signal, SignalHistoricalEvaluation, SignalStatus
from app.market.providers.dukascopy import fetch_historical_ticks
from app.trade.historical_evaluation import EntryObservation, HistoricalComparison

ALGORITHM_VERSION = "dukascopy-tick-comparison-v1"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def evaluation_input(signal: Signal) -> dict:
    if signal.symbol.upper() != "XAUUSD":
        raise ValueError("Historical comparison currently supports XAUUSD only")
    if signal.direction not in ("BUY", "SELL") or signal.order_type not in ("MARKET", "LIMIT", "STOP"):
        raise ValueError("Unsupported direction or entry type")
    if signal.status in (SignalStatus.CANCELLED, SignalStatus.INVALID, SignalStatus.COMPLETED):
        raise ValueError("Signal lifecycle timing is unavailable for historical comparison")
    try:
        normalized = json.loads(signal.normalized_json)
    except (ValueError, TypeError) as error:
        raise ValueError("Signal revision history is invalid") from error
    if not isinstance(normalized, dict) or normalized.get("manual_edits"):
        raise ValueError("Edited signals require a complete revision timeline before historical comparison")
    entries = sorted(signal.entries, key=lambda entry: entry.sequence)
    targets = sorted(signal.take_profits, key=lambda target: target.sequence)
    if not entries or not targets or signal.message is None:
        raise ValueError("Signal needs an entry, TP1, stop and source timestamp")
    prices = [entry.entry_price for entry in entries] + [targets[0].price, signal.stop_loss]
    if any(price is None or not math.isfinite(price) or price <= 0 for price in prices):
        raise ValueError("Signal levels must be finite positive prices")
    if signal.direction == "BUY":
        valid = signal.stop_loss < min(prices[:-2]) and targets[0].price > max(prices[:-2])
    else:
        valid = signal.stop_loss > max(prices[:-2]) and targets[0].price < min(prices[:-2])
    if not valid:
        raise ValueError("TP1 and stop must be on the correct side of each entry")
    start = max(_utc(signal.message.received_at), _utc(signal.created_at))
    return {
        "version": ALGORITHM_VERSION,
        "signal_id": signal.id,
        "symbol": signal.symbol.upper(),
        "direction": signal.direction,
        "order_type": signal.order_type,
        "entries": [{"sequence": entry.sequence, "price": float(entry.entry_price)} for entry in entries],
        "stop": float(signal.stop_loss),
        "target": float(targets[0].price),
        "start": start.isoformat(),
        "horizon_hours": 168,
    }


def _hash_json(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def latest_evaluation(db: Session, signal: Signal) -> dict | None:
    inputs = evaluation_input(signal)
    record = (
        db.query(SignalHistoricalEvaluation)
        .filter_by(signal_id=signal.id, input_hash=_hash_json(inputs))
        .order_by(SignalHistoricalEvaluation.created_at.desc(), SignalHistoricalEvaluation.id.desc())
        .first()
    )
    return json.loads(record.result_json) if record else None


async def evaluate_signal(db: Session, signal: Signal) -> dict:
    inputs = evaluation_input(signal)
    signal_id = signal.id
    input_hash = _hash_json(inputs)
    start = datetime.fromisoformat(inputs["start"])
    now = datetime.now(timezone.utc)
    end = min(start + timedelta(days=7), now)
    if end <= start:
        raise ValueError("Signal is not yet eligible for historical comparison")

    comparison = HistoricalComparison(
        direction=signal.direction,
        order_type=signal.order_type,
        stop=signal.stop_loss,
        target=inputs["target"],
        entries=[EntryObservation(sequence=item["sequence"], requested_entry=item["price"]) for item in inputs["entries"]],
    )
    db.rollback()
    snapshot_hasher = hashlib.sha256()
    empty_intervals = 0
    intervals = 0
    cursor = start
    async with asyncio.timeout(240):
        while cursor < end:
            next_hour = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            batch_end = min(next_hour, end)
            batch = await fetch_historical_ticks(inputs["symbol"], cursor, batch_end)
            intervals += 1
            if not batch.ticks:
                empty_intervals += 1
            snapshot_hasher.update(f"{cursor.isoformat()}|{batch_end.isoformat()}|".encode())
            for tick in batch.ticks:
                comparison.observe(tick)
                snapshot_hasher.update(f"{tick.timestamp.isoformat()}|{tick.bid!r}|{tick.ask!r}\n".encode())
            cursor = batch_end

    results = []
    for entry in comparison.entries:
        result = asdict(entry)
        for key in ("entry_at", "first_level_at"):
            result[key] = result[key].isoformat() if result[key] else None
        results.append(result)
    snapshot_hash = snapshot_hasher.hexdigest()
    result = {
        "signal_id": signal_id,
        "algorithm_version": ALGORITHM_VERSION,
        "provider": "Dukascopy",
        "provider_symbol": "xauusd",
        "price_basis": "bid_ask",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "horizon_end": (start + timedelta(days=7)).isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_hash": snapshot_hash,
        "tick_count": comparison.tick_count,
        "first_tick_at": comparison.first_tick_at.isoformat() if comparison.first_tick_at else None,
        "last_tick_at": comparison.last_tick_at.isoformat() if comparison.last_tick_at else None,
        "interval_count": intervals,
        "empty_intervals": empty_intervals,
        "gaps_over_five_minutes": comparison.gaps_over_five_minutes,
        "coverage": "unverified",
        "entries": results,
        "assumptions": (
            "Hypothetical first eligible bid/ask quote, each entry independently, TP1 versus SL. "
            "Ticks are historical observations, not fills. Coverage, costs, slippage, cancellations "
            "and revisions are not verified; no definitive accuracy or profit is inferred."
        ),
    }
    record = SignalHistoricalEvaluation(
        signal_id=signal_id, input_hash=input_hash, snapshot_hash=snapshot_hash,
        result_json=json.dumps(result, allow_nan=False), created_at=datetime.now(timezone.utc),
    )
    db.rollback()
    current = db.get(Signal, signal_id)
    if current is None or _hash_json(evaluation_input(current)) != input_hash:
        raise ValueError("Signal changed during comparison; run it again")
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(SignalHistoricalEvaluation).filter_by(
            signal_id=signal_id, input_hash=input_hash, snapshot_hash=snapshot_hash,
        ).one_or_none()
        if existing is None:
            raise
        return json.loads(existing.result_json)
    return result
