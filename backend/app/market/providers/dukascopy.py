"""Bounded access to historical Dukascopy bid/ask ticks."""

import asyncio
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


_SCRIPT = Path(__file__).resolve().parents[3] / "market-data" / "dukascopy-ticks.cjs"
_INSTRUMENTS = {"XAUUSD": "xauusd"}
_MAX_OUTPUT_BYTES = 32 * 1024 * 1024


class HistoricalDataError(RuntimeError):
    """The provider did not return valid historical evidence."""


@dataclass(frozen=True)
class HistoricalTick:
    timestamp: datetime
    bid: float
    ask: float


@dataclass(frozen=True)
class HistoricalTickBatch:
    symbol: str
    provider_symbol: str
    start: datetime
    end: datetime
    fetched_at: datetime
    ticks: tuple[HistoricalTick, ...]
    coverage: str = "unverified"
    provider: str = "Dukascopy"
    price_basis: str = "bid_ask"


async def fetch_historical_ticks(symbol: str, start: datetime, end: datetime) -> HistoricalTickBatch:
    """Fetch at most one hour in UTC; a nonempty result does not establish coverage."""
    instrument = _INSTRUMENTS.get(symbol.upper())
    if instrument is None:
        raise HistoricalDataError("Dukascopy historical data is not configured for this instrument")
    if (
        start.tzinfo is None or start.utcoffset() is None
        or end.tzinfo is None or end.utcoffset() is None
    ):
        raise ValueError("Historical tick range requires timezone-aware timestamps")
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    if end <= start or end - start > timedelta(hours=1):
        raise ValueError("Historical tick range must be positive and no longer than one hour")
    if end > datetime.now(timezone.utc):
        raise ValueError("Historical tick range cannot end in the future")

    # Provider timestamps have millisecond precision; ceil both half-open bounds.
    def ceil_millisecond(value: datetime) -> datetime:
        return value + timedelta(microseconds=(-value.microsecond % 1000))

    provider_start = ceil_millisecond(start)
    provider_end = ceil_millisecond(end)
    if provider_start == provider_end:
        return HistoricalTickBatch(
            symbol=symbol.upper(), provider_symbol=instrument, start=start, end=end,
            fetched_at=datetime.now(timezone.utc), ticks=(),
        )
    try:
        process = await asyncio.create_subprocess_exec(
            "node", str(_SCRIPT), instrument, provider_start.isoformat(), provider_end.isoformat(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as error:
        raise HistoricalDataError("Node.js 20+ is required for Dukascopy historical data") from error
    async def read_bounded(stream, limit: int) -> bytes:
        chunks = []
        size = 0
        while chunk := await stream.read(65536):
            size += len(chunk)
            if size > limit:
                raise HistoricalDataError("Dukascopy tick batch exceeded the output limit")
            chunks.append(chunk)
        return b"".join(chunks)

    async def collect():
        stdout, _ = await asyncio.gather(
            read_bounded(process.stdout, _MAX_OUTPUT_BYTES),
            read_bounded(process.stderr, 65536),
        )
        await process.wait()
        return stdout

    try:
        stdout = await asyncio.wait_for(collect(), timeout=45)
    except (asyncio.TimeoutError, asyncio.CancelledError, HistoricalDataError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
        raise
    if process.returncode:
        raise HistoricalDataError("Dukascopy historical tick request failed")
    try:
        payload = json.loads(stdout)
        if not isinstance(payload, list):
            raise ValueError("Expected an array")
        ticks = []
        for item in payload:
            timestamp = datetime.fromtimestamp(item["timestamp"] / 1000, tz=timezone.utc)
            bid = float(item["bidPrice"])
            ask = float(item["askPrice"])
            if (
                not start <= timestamp < end
                or not math.isfinite(bid) or not math.isfinite(ask)
                or bid <= 0 or ask < bid
            ):
                raise ValueError("Invalid tick")
            ticks.append(HistoricalTick(timestamp=timestamp, bid=bid, ask=ask))
        if any(a.timestamp > b.timestamp for a, b in zip(ticks, ticks[1:])):
            raise ValueError("Out-of-order ticks")
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        raise HistoricalDataError("Dukascopy returned invalid historical ticks") from error
    return HistoricalTickBatch(
        symbol=symbol.upper(), provider_symbol=instrument, start=start, end=end,
        fetched_at=datetime.now(timezone.utc), ticks=tuple(ticks),
    )
