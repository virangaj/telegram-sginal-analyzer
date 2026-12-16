import React from 'react';
import { Signal, SignalQuoteObservation, SignalQuoteProgress } from '@/lib/types';

type Level = {
  key: string;
  label: string;
  price: number;
  observation?: SignalQuoteObservation;
};

function observationKey(observation: SignalQuoteObservation): string {
  return `${observation.level_type}:${observation.sequence}`;
}

function observationLabel(observation: SignalQuoteObservation): string {
  if (observation.level_type === 'STOP_LOSS') return 'Stop loss';
  if (observation.level_type === 'TAKE_PROFIT') return `TP${observation.sequence}`;
  if (observation.classification === 'reference_only') return `Entry ${observation.sequence} reference`;
  return `Entry ${observation.sequence} trigger`;
}

function observationStyle(observation?: SignalQuoteObservation): string {
  if (!observation) return 'border-slate-400/50 bg-[var(--glass-surface)]';
  if (observation.classification === 'ambiguous') return 'border-amber-300 bg-amber-400 text-amber-950';
  if (observation.classification === 'reference_only') return 'border-violet-300 bg-violet-300 text-violet-950';
  return 'border-emerald-300 bg-emerald-400 text-emerald-950';
}

function observationTextStyle(observation?: SignalQuoteObservation): string {
  if (!observation) return 'text-slate-400';
  if (observation.classification === 'ambiguous') return 'text-amber-200';
  if (observation.classification === 'reference_only') return 'text-violet-200';
  return 'text-emerald-200';
}

function latestObservationLabel(observation: SignalQuoteObservation): string {
  const level = observationLabel(observation);
  if (observation.classification === 'ambiguous') return `${level} ambiguous sample`;
  if (observation.classification === 'reference_only') return `${level} quote`;
  return `${level} quote observed beyond`;
}

function eventDescription(observation: SignalQuoteObservation): string {
  const timestamp = new Date(observation.quote_timestamp).toLocaleString();
  const classification = observation.classification === 'ambiguous'
    ? 'Ordering is ambiguous in this sample.'
    : observation.classification === 'reference_only'
      ? 'Reference quote only; not an entry fill.'
      : 'Sampled quote was at or beyond this level; not an execution.';
  return `${observation.provider} ${observation.source} ${observation.quote_side} ${observation.observed_price} versus level ${observation.level_price} at ${timestamp}. ${classification}`;
}

export function SignalProgressTrack({ signal, progress }: { signal: Signal; progress?: SignalQuoteProgress }) {
  const observations = signal.quote_observations ?? [];
  const observationMap = new Map(observations.map((observation) => [observationKey(observation), observation]));
  const levels: Level[] = [
    { key: 'STOP_LOSS:1', label: 'SL', price: signal.stop_loss, observation: observationMap.get('STOP_LOSS:1') },
    ...signal.entries.map((price, index) => {
      const sequence = index + 1;
      const observation = observationMap.get(`ENTRY_REFERENCE:${sequence}`)
        ?? observationMap.get(`ENTRY_TRIGGER:${sequence}`);
      return {
        key: `ENTRY:${sequence}`,
        label: signal.entries.length > 1 ? `E${sequence}` : 'Entry',
        price,
        observation,
      };
    }),
    ...signal.take_profits.map((price, index) => {
      const sequence = index + 1;
      return {
        key: `TAKE_PROFIT:${sequence}`,
        label: `TP${sequence}`,
        price,
        observation: observationMap.get(`TAKE_PROFIT:${sequence}`),
      };
    }),
  ].filter((level) => Number.isFinite(level.price) && level.price > 0).sort((a, b) => a.price - b.price);
  const currentPrice = progress?.price != null && Number.isFinite(progress.price) && progress.price > 0 ? progress.price : null;
  const referencePrice = progress?.entry_price ?? signal.entries.find((price) => Number.isFinite(price) && price > 0) ?? null;
  const prices = [...levels.map((level) => level.price), ...(currentPrice === null ? [] : [currentPrice]), ...(referencePrice === null ? [] : [referencePrice])];
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const range = max - min;
  const positionOf = (price: number) => range === 0 ? 50 : 2 + ((price - min) / range) * 96;
  const lineColor = progress?.state === 'favorable' ? 'bg-emerald-400' : progress?.state === 'unfavorable' ? 'bg-red-400' : progress?.state === 'awaiting_observation' ? 'bg-sky-400' : 'bg-slate-400';
  const textColor = progress?.state === 'favorable' ? 'text-emerald-300' : progress?.state === 'unfavorable' ? 'text-red-300' : progress?.state === 'awaiting_observation' ? 'text-sky-300' : 'text-slate-300';
  const stateLabel = progress?.state === 'favorable' ? 'Toward target' : progress?.state === 'unfavorable' ? 'Toward stop' : progress?.state === 'flat' ? 'At entry reference' : 'Entry not observed';
  const latest = [...observations].sort((a, b) => Date.parse(b.quote_timestamp) - Date.parse(a.quote_timestamp))[0];

  return (
    <div className="w-full py-1">
      <p className="text-[10px] uppercase tracking-wide text-slate-400">Sampled quote · not execution</p>
      <div className="relative mt-3 h-11" role="img" aria-label="Signal price levels and sampled quote observations; these are not execution results">
        <div className="absolute left-1 right-1 top-2 h-0.5 bg-slate-500/50" />
        {currentPrice !== null && referencePrice !== null && (
          <div className={`absolute top-2 h-1 ${lineColor}`} style={{
            left: `${Math.min(positionOf(currentPrice), positionOf(referencePrice))}%`,
            width: `${Math.abs(positionOf(currentPrice) - positionOf(referencePrice))}%`,
          }} />
        )}
        {levels.map((level) => {
          const position = positionOf(level.price);
          const observation = level.observation;
          const title = observation ? eventDescription(observation) : `${level.label} ${level.price}: no qualifying quote observed`;
          return (
            <div
              key={level.key}
              title={title}
              className="absolute top-0 -translate-x-1/2"
              style={{ left: `${position}%` }}
            >
              <span className={`mx-auto block h-4 w-4 rounded-full border-2 ${observationStyle(observation)}`} />
              <span className={`mt-1 block whitespace-nowrap text-[10px] ${observationTextStyle(observation)}`}>
                {level.label}
              </span>
            </div>
          );
        })}
        {currentPrice !== null && (
          <span title={`Current ${progress?.price_side} ${currentPrice}`} className={`absolute top-0 h-5 w-1 -translate-x-1/2 rounded ${lineColor}`} style={{ left: `${positionOf(currentPrice)}%` }} />
        )}
      </div>
      <p className={`text-xs ${currentPrice === null ? 'text-amber-200' : textColor}`}>
        {currentPrice === null ? (progress?.reason ?? 'Current quote unavailable') : (
          `${stateLabel} · ${progress?.price_side} ${currentPrice} · ${progress?.provider} ${progress?.source} · ${progress?.timestamp ? new Date(progress.timestamp).toLocaleString() : 'time unavailable'}${progress?.entry_sequence ? ` · Entry ${progress.entry_sequence} ${progress.entry_kind}` : ''}`
        )}
      </p>
      <p className="text-xs text-slate-300">
        {latest
          ? `${latestObservationLabel(latest)} · ${new Date(latest.quote_timestamp).toLocaleTimeString()}`
          : 'No qualifying quote observation recorded'}
      </p>
      {latest && latest.classification === 'ambiguous' && (
        <p className="mt-1 text-[10px] text-amber-200">Entry/exit order could not be established.</p>
      )}
      <p className="mt-1 text-[10px] text-slate-500">Biquote sampled quotes, not fills or profit. Entry may have occurred between samples; missing observations do not prove it was untouched.</p>
    </div>
  );
}
