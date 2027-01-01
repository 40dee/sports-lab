import Link from 'next/link';
import { notFound } from 'next/navigation';
import { readApi } from '../../lib/api';
import { failureView } from '../../lib/errors';
import RetryLink from './RetryLink';

export const dynamic = 'force-dynamic';

const sections = { plays: 'Plays', combos: 'Combos', results: 'Results' };
const percent = (value) => value == null ? '—' : `${(100 * value).toFixed(1)}%`;

function Table({ columns, rows }) {
  if (!rows.length) return <p className="notice">No records for this view.</p>;
  return (
    <div className="table-wrap" tabIndex={0} role="region" aria-label="Scrollable data table">
      <table>
        <thead><tr>{columns.map((column) => <th key={column} scope="col">{column}</th>)}</tr></thead>
        <tbody>{rows.map(([key, ...cells]) => (
          <tr key={key}>{cells.map((cell, index) => <td key={columns[index]}>{cell ?? '—'}</td>)}</tr>
        ))}</tbody>
      </table>
    </div>
  );
}

function Plays({ payload }) {
  const { data, page } = payload;
  return (
    <>
      <p className="subtitle">{data.board.day}</p>
      <Table columns={['Player', 'Stat', 'Tier', 'Direction', 'Line', 'Projection', 'Probability']}
        rows={data.cards.map((card, index) => [
          `${card.forecast_id}-${index}`, card.player, card.stat, card.tier, card.direction,
          card.line, card.projection, percent(card.probability),
        ])} />
      {page?.next && <Link className="paging" href={`/plays?cursor=${encodeURIComponent(page.next)}`}>Next plays</Link>}
    </>
  );
}

// Suggested and played legs keep their details under `card`; saved Goblin pairs keep them on the leg.
function legText(leg) {
  const player = leg.player ?? leg.card?.Player ?? '—';
  const line = leg.line ?? leg.card?.Line ?? '—';
  return `${player} · ${leg.direction} ${line} ${leg.stat_group ?? leg.card?.Stat ?? ''}`.trim();
}

function Combos({ data }) {
  return [['suggestions', 'Standard suggestions'], ['goblin', 'Goblin'], ['played', 'Played combos']]
    .map(([key, label]) => (
      <section key={key}>
        <h2>{label}</h2>
        <Table columns={['Slate', 'Legs']} rows={(data[key] ?? []).map((combo) => [
          combo.id, combo.day,
          (combo.legs ?? []).map(legText).join(' / '),
        ])} />
      </section>
    ));
}

function Results({ payload, summary }) {
  const { data, page } = payload;
  const columns = ['Game date', 'Player', 'Stat', 'Pick', 'Line', 'Actual', 'Outcome'];
  return (
    <>
      <dl className="metrics">
        <div><dt>Settled picks</dt><dd>{summary.n}</dd></div>
        <div><dt>Hit rate</dt><dd>{percent(summary.hit_rate)}</dd></div>
        <div><dt>Brier score</dt><dd>{summary.brier?.toFixed(3) ?? '—'}</dd></div>
      </dl>
      <Table columns={columns} rows={data.map((row) => [row.ID, ...columns.map((column) => row[column])])} />
      {page.page > 1 && <Link className="paging" href={`/results?page=${page.page - 1}&pin=${page.pin}`}>Previous</Link>}
      {page.page < page.pages && <Link className="paging" href={`/results?page=${page.page + 1}&pin=${page.pin}`}>Next results</Link>}
    </>
  );
}

export default async function Section({ params, searchParams }) {
  const { section } = await params;
  if (!Object.hasOwn(sections, section)) notFound();
  const query = await searchParams;
  const paging = section === 'results'
    ? { fmt: 'obj', ...(typeof query.page === 'string' && { page: query.page }),
        ...(typeof query.pin === 'string' && { pin: query.pin }) }
    : section === 'plays' && typeof query.cursor === 'string' ? { cursor: query.cursor } : {};

  let payload;
  let summary;
  try {
    [payload, summary] = await Promise.all([
      readApi(`/v1/${section}`, paging),
      section === 'results' ? readApi('/v1/results/summary') : null,
    ]);
  } catch (error) {
    const { message, wait } = failureView(error);
    return (
      <>
        <h1>{sections[section]}</h1>
        <p className="notice" role="status">{message}</p>
        <RetryLink key={wait} href={`/${section}`} label={`Reload ${sections[section]}`} wait={wait} />
      </>
    );
  }

  return (
    <>
      <h1>{sections[section]}</h1>
      {(payload.meta?.stale || payload.meta?.settling || summary?.meta?.stale || summary?.meta?.settling) &&
        <p className="notice" role="status">Showing saved data while the current snapshot updates.</p>}
      {section === 'plays' && <Plays payload={payload} />}
      {section === 'combos' && <Combos data={payload.data} />}
      {section === 'results' && <Results payload={payload} summary={summary.data} />}
    </>
  );
}
