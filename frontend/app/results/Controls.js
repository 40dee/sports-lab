'use client';

import { useRouter } from 'next/navigation';
import { useTransition } from 'react';
import { RESULT_OPTIONS, outcomeLabel, playerName, resultsHref, shortDate } from '../../lib/results';

// Every change goes through a transition, so the wait is always visible.
function useGo() {
  const router = useRouter();
  const [pending, start] = useTransition();
  return [pending, (values, scroll = false) => start(() => router.push(resultsHref(values), { scroll }))];
}

function Busy({ pending, label }) {
  if (!pending) return null;
  return <div className="loading-pill" role="status"><span className="spinner" aria-hidden="true" /> {label}</div>;
}

export function DatePicker({ filters, dates }) {
  const [pending, go] = useGo();
  return (
    <label className="field">
      <span>Game date (Pacific)</span>
      <select value={filters.date ?? ''} disabled={pending}
        onChange={(event) => go({ date: event.target.value, result: filters.result })}>
        <option value="">All dates</option>
        {dates.map((date) => <option key={date} value={date}>{shortDate(date)} · {date}</option>)}
      </select>
      <Busy pending={pending} label="Loading that date…" />
    </label>
  );
}

export function LogFilters({ filters, players }) {
  const [pending, go] = useGo();
  const change = (next) => go({ date: filters.date, result: filters.result, player: filters.player,
    prop: filters.prop, ...next });
  return (
    <div className="filters">
      <label className="field">
        <span>Result</span>
        <select value={filters.result ?? ''} disabled={pending} onChange={(e) => change({ result: e.target.value })}>
          <option value="">All results</option>
          {RESULT_OPTIONS.map((value) => <option key={value} value={value}>{outcomeLabel(value)}</option>)}
        </select>
      </label>
      <label className="field">
        <span>Player</span>
        <select value={filters.player ?? ''} disabled={pending}
          onChange={(e) => change({ player: e.target.value, prop: '' })}>
          <option value="">All players</option>
          {Object.keys(players).map((name) => <option key={name} value={name}>{playerName(name)}</option>)}
        </select>
      </label>
      <label className="field">
        <span>Prop</span>
        <select value={filters.prop ?? ''} disabled={pending || !filters.player}
          onChange={(e) => change({ prop: e.target.value })}>
          <option value="">{filters.player ? 'All props' : 'Pick a player first'}</option>
          {(players[filters.player] ?? []).map((prop) => <option key={prop} value={prop}>{prop}</option>)}
        </select>
      </label>
      <Busy pending={pending} label="Filtering…" />
    </div>
  );
}

export function Pager({ filters, page, pages, pin }) {
  const [pending, go] = useGo();
  const move = (next) => go({ ...filters, page: next, pin }, false);
  return (
    <div className="pager">
      <button type="button" disabled={pending || page <= 1} onClick={() => move(page - 1)}>Newer</button>
      <span>Page {page} of {Math.max(1, pages)}</span>
      <button type="button" disabled={pending || page >= pages} onClick={() => move(page + 1)}>Older</button>
      <Busy pending={pending} label="Loading page…" />
    </div>
  );
}
