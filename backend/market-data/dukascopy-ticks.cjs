'use strict';

const { getHistoricalRates } = require('dukascopy-node');

async function main() {
  const [instrument, from, to] = process.argv.slice(2);
  if (instrument !== 'xauusd' || !from || !to) {
    throw new Error('Expected supported instrument and UTC range');
  }
  const start = Date.parse(from);
  const end = Date.parse(to);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start || end - start > 3600000) {
    throw new Error('Historical tick range must be positive and no longer than one hour');
  }
  const ticks = await getHistoricalRates({
    instrument,
    dates: { from: new Date(start), to: new Date(end) },
    timeframe: 'tick',
    format: 'json',
    volumes: false,
    batchSize: 1,
    retryCount: 2,
    rateLimitRetryCount: 2,
    failAfterRetryCount: true,
  });
  process.stdout.write(JSON.stringify(ticks));
}

main().catch((error) => {
  const message = error instanceof Error ? error.message : 'Invalid provider request';
  process.stderr.write(`${message}\n`);
  process.exitCode = 1;
});
