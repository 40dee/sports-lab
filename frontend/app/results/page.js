import { redirect } from 'next/navigation';
import { readApi } from '../../lib/api';
import { failureView } from '../../lib/errors';
import { resultsHref } from '../../lib/results';
import RetryLink from '../[section]/RetryLink';
import ResultsView from './ResultsView';

export const dynamic = 'force-dynamic';

const text = (value) => (typeof value === 'string' && value ? value : undefined);

export default async function Results({ searchParams }) {
  const query = await searchParams;
  const filters = Object.fromEntries(['date', 'result', 'player', 'prop', 'page', 'pin']
    .map((key) => [key, text(query[key])]).filter(([, value]) => value));
  const { date, result, player, prop, page, pin } = filters;
  const clean = (values) => Object.fromEntries(Object.entries(values).filter(([, value]) => value));

  let dashboard;
  let log;
  let chart = null;
  let changed = false;
  let failure = null;
  try {
    [dashboard, log, chart] = await Promise.all([
      readApi('/v1/results/dashboard', clean({ date })),
      readApi('/v1/results', clean({ fmt: 'obj', sort: 'newest', date, result, player, prop, page, pin })),
      player && prop ? readApi('/v1/results/chart', clean({ fmt: 'obj', date, result, player, prop })) : null,
    ]);
  } catch (error) {
    // New data arrived while paging: start again from the first page.
    if (error.status === 409 && pin) changed = true;
    else if (error.status === 404 || error.status === 400) {
      // Vercel can deploy before Render does; the new address or sort is not there yet.
      failure = { message: 'Results couldn’t load. If an update just went out, the API may still be deploying.', wait: 0 };
    } else failure = failureView(error);
  }
  if (changed) redirect(resultsHref({ date, result, player, prop }));

  if (failure) {
    return (
      <>
        <h1>Results</h1>
        <p className="notice" role="status">{failure.message}</p>
        {failure.wait > 0 && <p className="subtitle">It loads after an update or restart, usually in about a minute.</p>}
        <RetryLink key={failure.wait} href={resultsHref(filters)} label="Reload Results" wait={failure.wait} />
      </>
    );
  }

  const updating = [dashboard, log, chart].some((payload) => payload?.meta?.stale || payload?.meta?.settling);
  return <ResultsView filters={filters} dashboard={dashboard.data} log={log} chart={chart?.data} updating={updating} />;
}
