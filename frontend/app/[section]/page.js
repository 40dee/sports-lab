import Link from 'next/link';
import { notFound } from 'next/navigation';
import { readApi } from '../../lib/api';
import { failureView } from '../../lib/errors';
import RetryLink from './RetryLink';

export const dynamic = 'force-dynamic';

const sections = { plays: 'Plays', combos: 'Combos' };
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

function Combos({ data }) {
  return [['suggestions', 'Standard suggestions'], ['goblin', 'Goblin'], ['played', 'Played combos']]
    .map(([key, label]) => (
      <section key={key}>
        <h2>{label}</h2>
        <Table columns={['Slate', 'Legs']} rows={(data[key] ?? []).map((combo) => [
          combo.id, combo.day,
          (combo.legs ?? []).map((leg) => `${leg.player} · ${leg.direction} ${leg.line} ${leg.stat_group ?? ''}`).join(' / '),
        ])} />
      </section>
    ));
}

export default async function Section({ params, searchParams }) {
  const { section } = await params;
  if (!Object.hasOwn(sections, section)) notFound();
  const query = await searchParams;
  const paging = section === 'plays' && typeof query.cursor === 'string' ? { cursor: query.cursor } : {};

  let payload;
  try {
    payload = await readApi(`/v1/${section}`, paging);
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
      {(payload.meta?.stale || payload.meta?.settling) &&
        <p className="notice" role="status">Showing saved data while the current snapshot updates.</p>}
      {section === 'plays' && <Plays payload={payload} />}
      {section === 'combos' && <Combos data={payload.data} />}
    </>
  );
}
