// GPS positioning trial — how well do GPS-derived positions, and the spacing
// between them, match the known ones, and does averaging for longer help? The maths is
// server-side (server/gps_trial.py); this only picks a range and shows it.
import { useState, useEffect, useCallback } from 'react'
import { apiFetch } from '../auth.js'
import { formatDateTime } from './DetectionFormat.jsx'

const HOUR_MS = 60 * 60 * 1000

// There is deliberately no "all" option: a range that spans a node being
// moved would average two different positions together.
const RANGES = [
  { key: '30min',  label: 'Last 30 min', hours: 0.5 },
  { key: '6h',     label: 'Last 6 h',    hours: 6 },
  { key: '24h',    label: 'Last 24 h',   hours: 24 },
  { key: '3d',     label: 'Last 3 days', hours: 72 },
  { key: '7d',     label: 'Last 7 days', hours: 168 },
  { key: 'custom', label: 'Custom' },
]

const PERIOD_LABEL = { 30: '30 min', 360: '6 h', 1440: '24 h' }

const metres = (v) => (v == null ? '—' : `${v.toFixed(2)} m`)
const signed = (v) => (v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(2)} m`)

const HEADING = { e: ['E', 'W'], n: ['N', 'S'] }
const toward = (v, axis) => `${Math.abs(v).toFixed(2)} m ${HEADING[axis][v < 0 ? 1 : 0]}`

// Same bands as the trial plan: under 0.5 m good, up to 1 m marginal.
function errorColor(v) {
  if (v == null) return undefined
  if (v < 0.5) return 'var(--green, #4caf50)'
  return v <= 1 ? 'var(--yellow, #ffc107)' : 'var(--red, #f44336)'
}

async function readError(res) {
  const body = await res.json().catch(() => null)
  const detail = body?.detail
  if (Array.isArray(detail)) return detail.map(d => d.msg).join('; ')
  return detail ?? `${res.status}`
}

function MeasuredDistance({ pair, isAdmin, sty, onChanged }) {
  const ref = pair.reference
  const [editing, setEditing] = useState(false)
  const [distance, setDistance] = useState('')
  const [height, setHeight] = useState('')
  const [error, setError] = useState(null)

  const path = `/analytics/gps-trial/distances/${encodeURIComponent(pair.nodeA)}/${encodeURIComponent(pair.nodeB)}`

  function startEdit() {
    const taped = ref?.source === 'measured'
    setDistance(taped ? Math.hypot(ref.horizontalM, ref.heightM).toFixed(3) : '')
    setHeight(taped ? ref.heightM.toFixed(3) : '')
    setError(null)
    setEditing(true)
  }

  async function send(options) {
    try {
      const res = await apiFetch(path, options)
      if (!res.ok) throw new Error(await readError(res))
      setEditing(false)
      onChanged()
    } catch (err) {
      setError(err.message ?? String(err))
    }
  }

  function save() {
    const distanceM = parseFloat(distance)
    const heightM = height.trim() === '' ? 0 : parseFloat(height)
    if (!(distanceM > 0) || Number.isNaN(heightM)) {
      setError('Enter the distance in metres')
      return
    }
    send({
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ distanceM, heightM }),
    })
  }

  if (editing) {
    const input = { ...sty.input, width: 90 }
    return (
      <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
        <input style={input} type="number" step="0.01" placeholder="tape, m" aria-label="Taped straight-line distance in metres"
          value={distance} onChange={e => setDistance(e.target.value)} />
        <input style={input} type="number" step="0.01" placeholder="height, m" aria-label={`Height of ${pair.nodeB} above ${pair.nodeA} in metres`}
          title={`Height of ${pair.nodeB} above ${pair.nodeA} (negative if lower)`}
          value={height} onChange={e => setHeight(e.target.value)} />
        <button className="btn" onClick={save}>Save</button>
        <button className="btn" onClick={() => setEditing(false)}>Cancel</button>
        {error && <span style={{ color: 'var(--red, #f44336)' }}>{error}</span>}
      </div>
    )
  }

  return (
    <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
      <span>
        {ref
          ? `${metres(ref.horizontalM)} across, ${signed(ref.heightM)} height (${ref.source === 'measured' ? 'taped' : 'from surveyed positions'})`
          : 'Not known'}
      </span>
      {isAdmin && <button className="btn" onClick={startEdit}>{ref?.source === 'measured' ? 'Edit' : 'Enter tape'}</button>}
      {isAdmin && ref?.source === 'measured' && (
        <button className="btn" onClick={() => send({ method: 'DELETE' })}>Clear</button>
      )}
      {error && <span style={{ color: 'var(--red, #f44336)' }}>{error}</span>}
    </div>
  )
}

function PositionsTable({ positions, sty }) {
  const surveyed = positions.filter(p => p.surveyed)
  const mean = (i) => surveyed.reduce((sum, p) => sum + p.difference[i], 0) / surveyed.length
  const place = ([e, n, alt]) => `${toward(e, 'e')}, ${toward(n, 'n')}, ${signed(alt)}`
  const muted = { ...sty.td, color: 'var(--text-muted, #888)' }
  return (
    <div style={{ ...sty.tableWrap, flexShrink: 0 }}>
      <table style={sty.table}>
        <thead>
          <tr>
            <th style={sty.th}>Node</th>
            <th style={sty.th} title="East or west, north or south, and height, from the array origin">Position on the hub</th>
            <th style={sty.th}>GPS average</th>
            <th style={sty.th}>Time averaged</th>
            <th style={sty.th}>Difference</th>
            <th style={sty.th}>Direction</th>
            <th style={sty.th}>Height difference</th>
            {positions[0].periods.map(p => (
              <th key={p.minutes} style={sty.th} title={`Typical horizontal difference if GPS were averaged for only ${PERIOD_LABEL[p.minutes]}`}>
                Typical, {PERIOD_LABEL[p.minutes]}
              </th>
            ))}
            <th style={sty.th} title="Largest horizontal shift of any one 24 h average from the mean of them all. Needs at least two full days.">Largest 24 h shift</th>
          </tr>
        </thead>
        <tbody>
          {positions.map(p => {
            // A difference from a rough estimate isn't a GPS error, so don't grade it.
            const grade = (v) => ({ ...sty.td, color: p.surveyed ? errorColor(v) : undefined })
            const [e, n, alt] = p.difference
            return (
              <tr key={p.nodeId}>
                <td style={sty.td}><span style={sty.nodeCol}>{p.nodeId}</span> ({p.surveyed ? 'surveyed' : 'estimated'})</td>
                <td style={sty.td}>{place(p.stored)}</td>
                <td style={sty.td}>{place(p.gps)}</td>
                <td style={sty.td}>{(p.minutes / 60).toFixed(1)} h</td>
                <td style={grade(p.horizontalM)}>{metres(p.horizontalM)}</td>
                <td style={sty.td}>{toward(e, 'e')}, {toward(n, 'n')}</td>
                <td style={sty.td}>{signed(alt)}</td>
                {p.periods.map(w => <td key={w.minutes} style={grade(w.medianErrorM)}>{metres(w.medianErrorM)}</td>)}
                <td style={sty.td}>{metres(p.periods[p.periods.length - 1].scatterM)}</td>
              </tr>
            )
          })}
          {surveyed.length > 1 && (
            <tr>
              <td style={muted} colSpan={4}>Average of the surveyed nodes</td>
              <td style={muted}>{metres(Math.hypot(mean(0), mean(1)))}</td>
              <td style={muted}>{toward(mean(0), 'e')}, {toward(mean(1), 'n')}</td>
              <td style={muted}>{signed(mean(2))}</td>
              <td style={muted} colSpan={positions[0].periods.length + 1} />
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}

function PairCard({ pair, isAdmin, sty, onChanged }) {
  const daily = pair.periods[pair.periods.length - 1].windows
  return (
    <div style={{ ...sty.tableWrap, padding: 12, display: 'flex', flexDirection: 'column', gap: 8, flexShrink: 0 }}>
      <div style={{ ...sty.nodeCol, fontSize: 13 }}>{pair.nodeA} to {pair.nodeB}</div>
      <div style={{ fontSize: 12, display: 'grid', gridTemplateColumns: 'max-content 1fr', gap: '4px 12px', alignItems: 'center' }}>
        <span style={{ color: 'var(--text-muted, #888)' }}>Measured</span>
        <MeasuredDistance pair={pair} isAdmin={isAdmin} sty={sty} onChanged={onChanged} />
        <span style={{ color: 'var(--text-muted, #888)' }}>GPS, whole range</span>
        <span>
          {pair.commonMinutes === 0
            ? 'No usable fixes from both nodes at the same time'
            : `${metres(pair.gpsHorizontalM)} across, ${signed(pair.gpsHeightM)} height (${(pair.commonMinutes / 60).toFixed(1)} h in common)`}
        </span>
      </div>
      {pair.commonMinutes > 0 && (
        <table style={sty.table}>
          <thead>
            <tr>
              <th style={sty.th}>Averaged over</th>
              <th style={sty.th}>Periods</th>
              <th style={sty.th}>Typical error</th>
              <th style={sty.th}>Worst error</th>
              <th style={sty.th}>Typical height error</th>
              <th style={sty.th}>Worst height error</th>
              <th style={sty.th} title="Largest horizontal shift of any one period from the average of them all. Needs no measured distance.">Largest shift</th>
            </tr>
          </thead>
          <tbody>
            {pair.periods.map(p => (
              <tr key={p.minutes}>
                <td style={sty.td}>{PERIOD_LABEL[p.minutes] ?? `${p.minutes} min`}</td>
                <td style={sty.td}>{p.count}</td>
                <td style={{ ...sty.td, color: errorColor(p.medianErrorM) }}>{metres(p.medianErrorM)}</td>
                <td style={{ ...sty.td, color: errorColor(p.worstErrorM) }}>{metres(p.worstErrorM)}</td>
                <td style={sty.td}>{metres(p.medianHeightErrorM)}</td>
                <td style={sty.td}>{metres(p.worstHeightErrorM)}</td>
                <td style={sty.td}>{metres(p.scatterM)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {daily.length > 0 && (
        <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
          Day by day: {daily.map(w => `${metres(w.horizontalM)} (from ${formatDateTime(new Date(w.startMs).toISOString())})`).join(', ')}
        </div>
      )}
    </div>
  )
}

export default function GpsTrialPanel({ isAdmin = false, sty }) {
  const [range, setRange] = useState('3d')
  const [customFrom, setCustomFrom] = useState('')
  const [customTo, setCustomTo] = useState('')
  const [minSatellites, setMinSatellites] = useState('8')
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)

  const fetchTrial = useCallback(async () => {
    const now = Date.now()
    const preset = RANGES.find(r => r.key === range)
    if (range === 'custom' && !customFrom) return
    const since = preset.hours ? now - preset.hours * HOUR_MS : new Date(customFrom).getTime()
    const until = range === 'custom' && customTo ? new Date(customTo).getTime() : now
    try {
      const params = new URLSearchParams({
        sinceMs: String(since), untilMs: String(until), minSatellites: minSatellites || '0',
      })
      const res = await apiFetch(`/analytics/gps-trial?${params}`)
      if (!res.ok) throw new Error(await readError(res))
      setData(await res.json())
      setError(null)
    } catch (err) {
      setError(err.message ?? String(err))
    }
  }, [range, customFrom, customTo, minSatellites])

  useEffect(() => {
    fetchTrial()
  }, [fetchTrial])

  const lowPrecision = (data?.nodes ?? []).filter(n => n.lowPrecisionFixes > 0)

  return (
    <>
      <div style={{ ...sty.toolbar, flexWrap: 'wrap' }}>
        {RANGES.map(r => (
          <button key={r.key} style={sty.presetBtn(range === r.key)} onClick={() => setRange(r.key)}>{r.label}</button>
        ))}
        {range === 'custom' && (
          <>
            <input type="datetime-local" aria-label="From" value={customFrom} onChange={e => setCustomFrom(e.target.value)} style={sty.input} />
            <span style={{ color: 'var(--text-muted, #888)', fontSize: 12 }}>to</span>
            <input type="datetime-local" aria-label="To" value={customTo} onChange={e => setCustomTo(e.target.value)} style={sty.input} />
          </>
        )}
        <label style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
          Min satellites{' '}
          <input type="number" min="0" max="50" value={minSatellites} onChange={e => setMinSatellites(e.target.value)} style={{ ...sty.input, width: 56 }} />
        </label>
        <div style={{ flex: 1 }} />
        <button className="btn" onClick={fetchTrial}>Refresh</button>
      </div>
      <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
        Choose a range in which no node was moved.
      </div>

      {error && <div style={{ fontSize: 12, color: 'var(--red, #f44336)' }}>{error}</div>}
      {lowPrecision.length > 0 && (
        <div style={{ fontSize: 12, color: 'var(--yellow, #ffc107)' }}>
          Some fixes were left out because they came without HDOP, which means older node firmware: {lowPrecision.map(n => `${n.nodeId} (${n.lowPrecisionFixes.toLocaleString()})`).join(', ')}.
        </div>
      )}

      {!data ? (
        !error && <div style={sty.empty}>{range === 'custom' ? 'Choose a start time.' : 'Loading…'}</div>
      ) : data.nodes.length === 0 ? (
        <div style={sty.empty}>No GPS fixes logged in this range.</div>
      ) : (
        <>
          <div style={sty.sectionLabel}>Signal per node</div>
          <div style={{ ...sty.tableWrap, flexShrink: 0 }}>
            <table style={sty.table}>
              <thead>
                <tr>
                  <th style={sty.th}>Node</th>
                  <th style={sty.th}>Fixes logged</th>
                  <th style={sty.th}>Usable</th>
                  <th style={sty.th}>Average satellites</th>
                  <th style={sty.th}>Average HDOP</th>
                  <th style={sty.th}>Last fix</th>
                </tr>
              </thead>
              <tbody>
                {data.nodes.map(n => (
                  <tr key={n.nodeId}>
                    <td style={{ ...sty.td, ...sty.nodeCol }}>{n.nodeId}</td>
                    <td style={sty.td}>{n.fixes.toLocaleString()}</td>
                    <td style={sty.td}>{Math.round(100 * n.usedFixes / n.fixes)}%</td>
                    <td style={sty.td}>{n.avgSatellites?.toFixed(1) ?? '—'}</td>
                    <td style={sty.td}>{n.avgHdop?.toFixed(2) ?? '—'}</td>
                    <td style={sty.td}>{formatDateTime(new Date(n.lastMs).toISOString())}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div style={sty.sectionLabel}>GPS against each node's position</div>
          {data.positions.length > 0 ? (
            <>
              <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
                Includes any error in the array origin, which shifts every node the same way. An estimated position may itself be what's wrong.
              </div>
              <PositionsTable positions={data.positions} sty={sty} />
            </>
          ) : (
            <div style={sty.empty}>{data.hasOrigin ? 'No node has both a position and a usable fix in this range.' : 'Set the array origin to compare positions.'}</div>
          )}
          <div style={sty.sectionLabel}>GPS against measured spacing</div>
          <div style={{ fontSize: 12, color: 'var(--text-muted, #888)' }}>
            Only times when both nodes of a pair had a usable fix are compared.
          </div>
          {data.pairs.map(p => (
            <PairCard key={`${p.nodeA}|${p.nodeB}`} pair={p} isAdmin={isAdmin} sty={sty} onChanged={fetchTrial} />
          ))}
        </>
      )}
    </>
  )
}
