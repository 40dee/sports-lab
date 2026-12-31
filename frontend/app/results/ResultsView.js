import { BREAKEVEN, number, outcomeLabel, percent, playerName, rate, sharpCsv, shortDate, tone } from '../../lib/results';
import { DatePicker, LogFilters, Pager } from './Controls';

const BRIER_TONES = { 'Excellent Calibration': 'good', 'Good Calibration': 'good', 'Coin Flip': 'warn', 'Poor Calibration': 'bad' };

function Bar({ wins, losses }) {
  const total = wins + losses;
  return (
    <div className="bar" role="img" aria-label={`${wins} wins, ${losses} losses`}>
      <i className="w" style={{ width: `${total ? (100 * wins) / total : 0}%` }} />
      <i className="l" style={{ width: `${total ? (100 * losses) / total : 0}%` }} />
    </div>
  );
}

function Summary({ data }) {
  return (
    <section className="card">
      <dl className="stats">
        <div><dt>Hit rate</dt><dd className={tone(data.hit_rate)}>{percent(data.hit_rate)}</dd></div>
        <div>
          <dt>Brier score</dt><dd>{data.brier == null ? '—' : data.brier.toFixed(3)}</dd>
          <small className={BRIER_TONES[data.brier_label] ?? ''}>{data.brier_label}</small>
        </div>
        <div><dt>Settled picks</dt><dd>{data.wins + data.losses}</dd></div>
      </dl>
      <Bar wins={data.wins} losses={data.losses} />
      <p className="split"><span className="good">{data.wins} wins</span><span className="bad">{data.losses} losses</span></p>
      {data.pushes != null && <p className="muted">Pushes: {data.pushes}</p>}
    </section>
  );
}

// Daily hit rate as inline SVG: no chart library, readable at phone width.
function DailyChart({ days, cumulative }) {
  if (!days.length || !days.some((day) => day.hit_rate != null)) {
    return <p className="card muted">No wins or losses match yet. The chart appears after picks settle.</p>;
  }
  const width = 340; const height = 170; const left = 32; const top = 8; const bottom = 22;
  const x = (i) => left + (days.length === 1 ? (width - left) / 2 : (i * (width - left - 8)) / (days.length - 1));
  const y = (value) => top + (1 - value) * (height - top - bottom);
  const points = (key) => days.map((day, i) => (day[key] == null ? null : `${x(i)},${y(day[key])}`)).filter(Boolean).join(' ');
  return (
    <figure className="card chart">
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Daily hit rate">
        {[0, 0.25, 0.5, 0.75, 1].map((value) => (
          <g key={value}>
            <line className="grid" x1={left} x2={width} y1={y(value)} y2={y(value)} />
            <text x={left - 4} y={y(value) + 3} textAnchor="end">{value * 100}%</text>
          </g>
        ))}
        {!cumulative && <line className="breakeven" x1={left} x2={width} y1={y(BREAKEVEN)} y2={y(BREAKEVEN)} />}
        <polyline className="daily" points={points('hit_rate')} />
        {cumulative && <polyline className="cumulative" points={points('cumulative')} />}
        {days.map((day, i) => day.hit_rate != null && (
          <circle key={day.date} cx={x(i)} cy={y(day.hit_rate)} r="2.5">
            <title>{`${day.date}: ${percent(day.hit_rate)} (${day.wins}-${day.losses})`}</title>
          </circle>
        ))}
        <text x={left} y={height - 5}>{shortDate(days[0].date)}</text>
        {days.length > 1 && <text x={width} y={height - 5} textAnchor="end">{shortDate(days.at(-1).date)}</text>}
      </svg>
      <figcaption>{cumulative ? 'Green: daily hit rate. Dashed blue: cumulative hit rate.'
        : `Dashed line: ${percent(BREAKEVEN)} breakeven. Ties, DNP and excluded picks don’t count. This is not ROI.`}</figcaption>
      <details className="days">
        <summary>Daily numbers</summary>
        <ul>{[...days].reverse().map((day) => (
          <li key={day.date}><span>{shortDate(day.date)}</span><span>{day.wins}-{day.losses}</span>
            <strong className={tone(day.hit_rate)}>{percent(day.hit_rate)}</strong></li>
        ))}</ul>
      </details>
    </figure>
  );
}

function Records({ title, records }) {
  const shown = records.filter((record) => record.wins + record.losses > 0);
  return (
    <section>
      {title && <h2>{title}</h2>}
      <div className="card">
        {!shown.length && <p className="muted">No settled picks here yet.</p>}
        {shown.map(({ label, wins, losses }) => (
          <div className="record" key={label}>
            <p className="split"><span>{label}</span><strong className={tone(rate(wins, losses))}>{percent(rate(wins, losses))}</strong></p>
            <Bar wins={wins} losses={losses} />
            <p className="muted"><span className="good">{wins}W</span>–<span className="bad">{losses}L</span> · {wins + losses} settled</p>
          </div>
        ))}
      </div>
    </section>
  );
}

function Confidence({ data }) {
  return (
    <>
      <Records title="MORE vs LESS" records={data.direction} />
      <Records title="Saved confidence" records={data.confidence} />
      <p className="muted">Gold: 50% to below 65%; High: 65% and above. {data.confidence_unavailable} settled picks without saved confidence are left out.</p>
    </>
  );
}

function Section({ title, children }) {
  return <details className="section"><summary>{title}</summary>{children}</details>;
}

function PlayerChart({ bars }) {
  const max = Math.max(1, ...bars.map((bar) => bar.Value));
  const picks = [...new Set(bars.map((bar) => bar.Pick))];
  return (
    <section className="card">
      <h3>Line vs projection vs actual</h3>
      {picks.map((pick) => (
        <div className="record" key={pick}>
          <p className="muted">{pick}</p>
          {bars.filter((bar) => bar.Pick === pick).map((bar) => (
            <div className="hbar" key={bar.Series}>
              <span>{bar.Series}</span>
              <i className={bar.Series.toLowerCase()} style={{ width: `${(60 * bar.Value) / max}%` }} />
              <b>{number(bar.Value)}</b>
            </div>
          ))}
        </div>
      ))}
      <p className="muted">Latest six matching picks. Missing actuals are left out.</p>
    </section>
  );
}

function PickCard({ row }) {
  const outcome = row.Outcome ?? 'PENDING';
  const state = outcome === 'WIN' ? 'won' : outcome === 'LOSS' ? 'lost' : 'open';
  return (
    <li className={`card pick ${state}`}>
      <p className="split">
        <strong>{playerName(row.Player)}</strong>
        <span className={`badge ${state}`}>{outcomeLabel(outcome)}</span>
      </p>
      <p className="prop">
        <span className={row.Pick === 'MORE' ? 'good' : 'bad'}>{row.Pick === 'MORE' ? '↑' : '↓'} {row.Pick}</span>
        {' '}{number(row.Line)} {row.Stat}
      </p>
      <dl className="facts">
        <div><dt>Projection</dt><dd>{number(row.Projection)}</dd></div>
        <div><dt>Actual</dt><dd>{number(row.Actual)}</dd></div>
        <div><dt>Confidence</dt><dd>{percent(row['Estimated hit probability'] ?? null)}</dd></div>
      </dl>
      <p className="muted">{shortDate(row['Game date'])} · {row['Line type']} · {row.Platform === 'prizepicks' ? 'PrizePicks' : row.Platform}
        {row['Forecast model'] ? ` · ${row['Forecast model']}` : ''}</p>
    </li>
  );
}

export default function ResultsView({ filters, dashboard, log, chart, updating }) {
  const { data: rows, page } = log;
  return (
    <>
      <h1>Results</h1>
      <p className="subtitle">Standard playable PrizePicks predictions.</p>
      {updating && <p className="notice" role="status">Showing saved data while the current snapshot updates.</p>}
      <DatePicker filters={filters} dates={dashboard.dates} />
      <Summary data={dashboard} />
      <DailyChart days={dashboard.daily} />
      <Confidence data={dashboard} />

      <Section title="Fantasy Score · Standard only">
        {dashboard.fantasy ? (
          <>
            <Summary data={dashboard.fantasy} />
            {dashboard.fantasy.wins + dashboard.fantasy.losses > 0 && (
              <><DailyChart days={dashboard.fantasy.daily} cumulative /><Confidence data={dashboard.fantasy} /></>
            )}
          </>
        ) : <p className="card muted">No saved Fantasy Score predictions match this date.</p>}
      </Section>

      <Section title="Prop types">
        <Records records={dashboard.props} />
        <p className="muted">Excludes Fantasy Score. Only final MORE/LESS wins and losses count.</p>
      </Section>

      <Section title="Sharp +EV">
        <p className="muted">Frozen pregame sportsbook quotes. Sharp and Pinnacle groups use the offered sharp side; aligned and opposition groups use the model side.</p>
        <Records records={dashboard.sharp} />
        <a className="button" download="nba_sharp_market.csv"
          href={`data:text/csv;charset=utf-8,${encodeURIComponent(sharpCsv(dashboard.sharp))}`}>Download Sharp +EV CSV</a>
      </Section>

      <h2 id="picks">Pick log</h2>
      <p className="muted">Newest games first · {page.total} matching picks. The full audit CSV is in Streamlit.</p>
      <LogFilters filters={filters} players={dashboard.players} />
      {chart?.length > 0 && <PlayerChart bars={chart} />}
      {rows.length ? <ul className="picks">{rows.map((row) => <PickCard key={row.ID} row={row} />)}</ul>
        : <p className="card muted">No results match these filters.</p>}
      <Pager filters={filters} page={page.page} pages={page.pages} pin={page.pin} />
    </>
  );
}
