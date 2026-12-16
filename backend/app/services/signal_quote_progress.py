"""Describe current sampled-quote movement relative to an observed entry."""

import math
from datetime import timezone

from app.database.models import SignalStatus


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def quote_progress(signal, snapshot):
    result = {
        "signal_id": signal.id, "state": "unavailable", "reason": "Current quote unavailable",
        "price": None, "price_side": None, "timestamp": None, "provider": None, "source": None,
        "entry_sequence": None, "entry_price": None, "entry_kind": None,
    }
    if signal.status not in (SignalStatus.PENDING, SignalStatus.ACTIVE):
        result["reason"] = "Signal is no longer being tracked"
        return result
    if signal.direction not in ("BUY", "SELL"):
        result["reason"] = "Signal direction is unavailable"
        return result
    if not snapshot or snapshot.status != "live" or not snapshot.timestamp or not snapshot.source:
        result["reason"] = "A fresh Biquote quote is unavailable"
        return result
    if (
        snapshot.symbol.upper() != signal.symbol.upper()
        or snapshot.bid is None or snapshot.ask is None
        or not math.isfinite(snapshot.bid) or not math.isfinite(snapshot.ask)
        or snapshot.bid <= 0 or snapshot.ask < snapshot.bid
    ):
        result["reason"] = "Biquote returned an invalid quote"
        return result
    if signal.created_at is None or _utc(snapshot.timestamp) <= _utc(signal.created_at):
        result["reason"] = "Current quote predates the signal"
        return result

    entries = sorted(
        (o for o in signal.quote_observations if o.level_type in ("ENTRY_TRIGGER", "ENTRY_REFERENCE")),
        key=lambda o: (_utc(o.quote_timestamp), o.sequence),
    )
    result.update(timestamp=_utc(snapshot.timestamp), provider=snapshot.provider, source=snapshot.source)
    if not entries:
        result.update(
            state="awaiting_observation", reason="No entry trigger or market reference observed",
            price=(snapshot.bid + snapshot.ask) / 2, price_side="midpoint",
        )
        return result

    entry = entries[0]
    if (
        entry.provider != snapshot.provider or entry.source != snapshot.source
        or _utc(snapshot.timestamp) < _utc(entry.quote_timestamp)
        or not math.isfinite(entry.observed_price) or entry.observed_price <= 0
    ):
        result["reason"] = "Entry and current quote cannot be compared on the same feed and timeline"
        return result
    price = snapshot.bid if signal.direction == "BUY" else snapshot.ask
    movement = (price - entry.observed_price) * (1 if signal.direction == "BUY" else -1)
    result.update(
        state="favorable" if movement > 0 else "unfavorable" if movement < 0 else "flat",
        reason="Current quote compared with the first observed entry quote",
        price=price, price_side="bid" if signal.direction == "BUY" else "ask",
        entry_sequence=entry.sequence, entry_price=entry.observed_price,
        entry_kind="reference" if entry.level_type == "ENTRY_REFERENCE" else "trigger",
    )
    return result
