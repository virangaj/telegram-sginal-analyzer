import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { apiClient } from '@/lib/api';
import { HistoricalSignalEvaluation as Evaluation, Signal } from '@/lib/types';

function errorMessage(error: unknown): string {
  if (axios.isAxiosError(error)) {
    const detail: unknown = error.response?.data?.detail;
    if (typeof detail === 'string') return detail;
  }
  return 'Historical comparison is unavailable. Check that the backend and Dukascopy adapter are running.';
}

export function HistoricalSignalEvaluation({ signal }: { signal: Signal }) {
  const [result, setResult] = useState<Evaluation | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const requestVersion = useRef(0);
  const supported = signal.symbol.toUpperCase() === 'XAUUSD';

  useEffect(() => {
    let active = true;
    const version = ++requestVersion.current;
    setResult(null);
    setError('');
    setLoading(false);
    if (supported) {
      apiClient.getHistoricalEvaluation(signal.id).then(({ data }) => {
        if (active && requestVersion.current === version) setResult(data);
      }).catch((failure: unknown) => {
        if (active && requestVersion.current === version) setError(errorMessage(failure));
      });
    }
    return () => { active = false; requestVersion.current++; };
  }, [signal.id, signal.updated_at, supported]);

  async function runComparison() {
    const version = ++requestVersion.current;
    setLoading(true);
    setError('');
    try {
      const { data } = await apiClient.runHistoricalEvaluation(signal.id);
      if (requestVersion.current === version) setResult(data);
    } catch (failure) {
      if (requestVersion.current === version) setError(errorMessage(failure));
    } finally {
      if (requestVersion.current === version) setLoading(false);
    }
  }

  return (
    <section aria-label={`Dukascopy history for signal ${signal.id}`} className="mt-4 border-t border-[var(--glass-border)] pt-3">
      <div className="flex flex-wrap items-center gap-3">
        <p className="text-xs font-medium text-slate-300">Dukascopy historical comparison</p>
        <button type="button" disabled={!supported || loading} onClick={runComparison}
          className="glass-icon-button px-3 py-1 text-xs disabled:opacity-50">
          {loading ? 'Comparing history…' : result ? 'Re-run comparison' : 'Compare historical ticks'}
        </button>
        {loading && <span role="status" className="text-xs text-slate-400">Up to four minutes for seven days of data.</span>}
      </div>
      {!supported && <p className="mt-2 text-xs text-slate-400">Historical comparison currently supports XAUUSD only.</p>}
      {error && <p role="alert" className="mt-2 text-xs text-amber-200">{error}</p>}
      {result && (
        <div className="mt-3 space-y-2 text-xs">
          <p className="text-amber-200">Provisional observations only · coverage unverified · not executed trades</p>
          <ul className="space-y-1 text-slate-200">
            {result.entries.map((entry) => (
              <li key={entry.sequence}>
                Entry {entry.sequence} ({entry.requested_entry}):{' '}
                {!entry.entry_at
                  ? 'No entry condition observed in returned ticks'
                  : entry.ambiguous
                    ? 'Ordering ambiguous'
                    : entry.first_level
                      ? `${entry.first_level} was first in returned ticks${entry.first_level_at ? ` at ${new Date(entry.first_level_at).toLocaleString()}` : ''}`
                      : 'Entry condition observed; no TP1 or SL observed in returned ticks'}
              </li>
            ))}
          </ul>
          <p className="text-slate-400">
            {new Date(result.start).toLocaleString()} – {new Date(result.end).toLocaleString()} · {result.tick_count.toLocaleString()} ticks · {result.empty_intervals} empty intervals · {result.gaps_over_five_minutes} gaps over five minutes
          </p>
          <p className="text-slate-400">{result.assumptions} Missing history does not prove a level was untouched.</p>
        </div>
      )}
    </section>
  );
}
