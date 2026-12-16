"""Compare each signal entry with historical bid/ask observations."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from app.market.providers.dukascopy import HistoricalTick


@dataclass
class EntryObservation:
    sequence: int
    requested_entry: float
    entry_at: Optional[datetime] = None
    entry_quote: Optional[float] = None
    first_level: Optional[str] = None
    first_level_at: Optional[datetime] = None
    first_level_quote: Optional[float] = None
    ambiguous: bool = False


@dataclass
class HistoricalComparison:
    direction: str
    order_type: str
    stop: float
    target: float
    entries: list[EntryObservation]
    previous_timestamp: Optional[datetime] = None
    gaps_over_five_minutes: int = 0
    tick_count: int = 0
    first_tick_at: Optional[datetime] = None
    last_tick_at: Optional[datetime] = None
    _previous_tick: Optional[HistoricalTick] = field(default=None, repr=False)

    def observe(self, tick: HistoricalTick) -> None:
        if self.previous_timestamp and tick.timestamp < self.previous_timestamp:
            raise ValueError("Historical ticks must be chronological")
        if self.previous_timestamp and tick.timestamp - self.previous_timestamp > timedelta(minutes=5):
            self.gaps_over_five_minutes += 1
        self.previous_timestamp = tick.timestamp
        self.first_tick_at = self.first_tick_at or tick.timestamp
        self.last_tick_at = tick.timestamp
        self.tick_count += 1

        entry_price = tick.ask if self.direction == "BUY" else tick.bid
        exit_price = tick.bid if self.direction == "BUY" else tick.ask
        for entry in self.entries:
            if entry.first_level is not None:
                if entry.first_level_at == tick.timestamp:
                    entry.ambiguous = True
                continue
            if entry.entry_at is None:
                if self.order_type == "MARKET":
                    triggered = True
                elif self.order_type == "LIMIT":
                    triggered = entry_price <= entry.requested_entry if self.direction == "BUY" else entry_price >= entry.requested_entry
                else:
                    triggered = entry_price >= entry.requested_entry if self.direction == "BUY" else entry_price <= entry.requested_entry
                if not triggered:
                    continue
                entry.entry_at = tick.timestamp
                entry.entry_quote = entry_price
            target_reached = exit_price >= self.target if self.direction == "BUY" else exit_price <= self.target
            stop_reached = exit_price <= self.stop if self.direction == "BUY" else exit_price >= self.stop
            if target_reached or stop_reached:
                entry.first_level = "TP1" if target_reached and not stop_reached else "SL" if stop_reached and not target_reached else "BOTH"
                entry.first_level_at = tick.timestamp
                entry.first_level_quote = exit_price
                entry.ambiguous = (
                    entry.entry_at == tick.timestamp
                    or (self._previous_tick is not None and self._previous_tick.timestamp == tick.timestamp)
                    or entry.first_level == "BOTH"
                )
        self._previous_tick = tick
