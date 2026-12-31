// Pure display helpers for Results, testable without Next.js.
export const RESULT_OPTIONS = ['WIN', 'LOSS', 'PENDING', 'TIE', 'DNP', 'LATE_EXCLUDED', 'EXCLUDED_INSUFFICIENT_EVIDENCE'];
export const BREAKEVEN = 0.542;

export const percent = (value) => (value == null ? '—' : `${(100 * value).toFixed(1)}%`);
export const rate = (wins, losses) => (wins + losses ? wins / (wins + losses) : null);
export const tone = (value) => (value == null ? '' : value >= BREAKEVEN ? 'good' : value < 0.5 ? 'bad' : '');

export function number(value) {
  const parsed = typeof value === 'number' ? value : Number.parseFloat(value);
  return Number.isFinite(parsed) ? String(Math.round(parsed * 100) / 100) : '—';
}

export function playerName(name) {
  const text = String(name ?? '');
  const comma = text.lastIndexOf(',');
  return comma < 0 ? text : `${text.slice(comma + 1).trim()} ${text.slice(0, comma).trim()}`;
}

export function shortDate(value) {
  const date = new Date(`${value}T12:00:00Z`);
  if (Number.isNaN(date.getTime())) return value ?? '—';
  return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

export function outcomeLabel(outcome) {
  return { WIN: '✓ Win', LOSS: '✕ Loss', PENDING: 'Pending', TIE: 'Tie', DNP: 'DNP', LATE_EXCLUDED: 'Excluded',
    EXCLUDED_INSUFFICIENT_EVIDENCE: 'Excluded · evidence' }[outcome] ?? outcome ?? 'Pending';
}

// Only known, non-empty filters go into a URL.
export function resultsQuery(values) {
  const params = new URLSearchParams();
  for (const key of ['date', 'result', 'player', 'prop', 'page', 'pin']) {
    const value = values[key];
    if (typeof value === 'string' && value) params.set(key, value);
    else if (key === 'page' && value > 1) params.set(key, String(value));
  }
  return params.toString();
}

export const resultsHref = (values) => {
  const query = resultsQuery(values);
  return query ? `/results?${query}` : '/results';
};

export function sharpCsv(rows) {
  const quote = (value) => `"${String(value).replaceAll('"', '""')}"`;
  return ['Category,Settled,Wins,Losses,Hit rate', ...rows.map((row) => [
    quote(row.label), row.wins + row.losses, row.wins, row.losses, rate(row.wins, row.losses) ?? '',
  ].join(','))].join('\n');
}
