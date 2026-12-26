// Chirp survey — locate nodes by walking round with a speaker playing the
// survey chirp. Meant to be glanced at on a phone during the walk, then used
// indoors to calculate and apply. The work is in server/chirp_mode.py.
import { useState, useEffect, useCallback } from 'react'
import { apiFetch, AuthError } from '../auth.js'
import { formatTime, formatDateTime } from './DetectionFormat.jsx'

const REFRESH_MS = 2000
const PER_NODE = 3
const RED = 'var(--red, #f44336)'
const YELLOW = 'var(--yellow, #ffc107)'
const GREEN = 'var(--green, #4caf50)'
const MUTED = 'var(--text-muted, #888)'

const cm = (m) => (m < 1 ? `${Math.round(m * 100)} cm` : `${m.toFixed(1)} m`)
const enz = (p) => p.map(v => v.toFixed(2)).join(', ')
const chirpTime = (c) => formatTime(new Date(c.tUs / 1000).toISOString())
const heardCount = (c) => c.arrivals.filter(a => a.status === 'heard').length

function describe(c) {
  return `${c.beside ? 'beside' : 'in the open, nearest'} ${c.nearestNode}, heard by ${heardCount(c)} of ${c.arrivals.length} nodes`
}

function missed(c) {
  return c.arrivals.filter(a => a.status !== 'heard')
    .map(a => `${a.nodeId}: ${a.status === 'no_audio' ? 'no audio from node' : 'not heard'}`).join(', ')
}

function Result({ data, busy, act, sty }) {
  const { result: r, resultStale: stale, sessionId } = data
  const timeOf = Object.fromEntries(data.chirps.map(c => [c.id, chirpTime(c)]))
  const times = (ids) => ids.map(id => timeOf[id] ?? `#${id}`).join(', ')
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={sty.label}>
        RESULT, {formatDateTime(r.calculatedAt)}, from {r.used.length} chirps
      </div>
      {stale && <div style={{ color: YELLOW }}>The chirps have changed since. Calculate again to apply.</div>}
      {r.nodes.map(n => {
        const now = data.nodes.find(x => x.nodeId === n.nodeId)
        const same = (p) => now && now.position.every((v, i) => v === p[i])
        return (
          <div key={n.nodeId} style={sty.card}>
            <div style={{ ...sty.row, justifyContent: 'space-between' }}>
              <strong>{n.nodeId}</strong>
              {same(n.new)
                ? <span style={{ color: GREEN }}>Applied</span>
                : <button className="btn" disabled={busy || stale || !now?.estimated || !same(n.old)}
                    title={same(n.old) ? undefined : 'Moved since the calculation. Calculate again.'}
                    onClick={() => act(`/sessions/${sessionId}/apply/${encodeURIComponent(n.nodeId)}`)}>
                    Apply
                  </button>}
            </div>
            <div style={sty.pairs}>
              <span style={{ color: MUTED }}>Likely error</span>
              <span style={{ color: n.likelyErrorM > 1 ? RED : n.likelyErrorM > 0.5 ? YELLOW : GREEN }}>
                {cm(n.likelyErrorM)}
              </span>
              <span style={{ color: MUTED }}>Moves by</span><span>{cm(n.movedM)}</span>
              <span style={{ color: MUTED }}>Old E, N, Alt</span><span>{enz(n.old)}</span>
              <span style={{ color: MUTED }}>New E, N, Alt</span><span>{enz(n.new)}</span>
            </div>
          </div>
        )
      })}
      <div style={sty.card}>
        <div>Check: surveyed distances, measured by the chirps alone</div>
        <div style={sty.pairs}>
          {r.distances.map(d => {
            const off = Math.abs(d.chirpM - d.surveyedM)
            return [
              <span key={`${d.nodeA}|${d.nodeB}`} style={{ color: MUTED }}>{d.nodeA} to {d.nodeB}</span>,
              <span key={`${d.nodeA}|${d.nodeB}|v`} style={{ color: off > 2 * d.likelyErrorM ? RED : GREEN }}>
                {d.chirpM.toFixed(2)} m, surveyed {d.surveyedM.toFixed(2)} m ({cm(off)} out, {cm(d.likelyErrorM)} expected)
              </span>,
            ]
          })}
        </div>
      </div>
      <div style={{ color: MUTED }}>
        Speed of sound {r.speedOfSound.toFixed(1)} m/s. Arrivals agree to {cm(r.misfitM)}.
        {r.leftOut.length > 0 && ` Heard by too few nodes to use: ${times(r.leftOut)}.`}
        {r.notBeside.length > 0 && ` Not about 30 cm from a node after all: ${times(r.notBeside)}.`}
        {r.ignored.length > 0 && ` Arrivals ignored, probably echoes: ${r.ignored.map(i => `${timeOf[i.chirpId] ?? `#${i.chirpId}`} at ${i.nodeId}`).join(', ')}.`}
      </div>
      {r.mixedBuffers && (
        <div style={{ color: YELLOW }}>
          Some nodes buffer audio on SD card and some in memory, which shifts their timing. This was allowed for, but the result is better with all nodes the same.
        </div>
      )}
    </div>
  )
}

export default function ChirpSurveyPanel({ sty: base }) {
  const [data, setData] = useState(null)
  const [viewing, setViewing] = useState(null)   // null follows the current set
  const [temperature, setTemperature] = useState('')
  const [showChirps, setShowChirps] = useState(false)
  const [busy, setBusy] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [actionError, setActionError] = useState(null)

  const load = useCallback(async () => {
    try {
      const res = await apiFetch(`/chirp-survey${viewing ? `?sessionId=${viewing}` : ''}`)
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
      setData(await res.json())
      setLoadError(null)
    } catch (err) {
      if (!(err instanceof AuthError)) setLoadError(err.message ?? String(err))
    }
  }, [viewing])

  const live = data?.enabled || data?.pending > 0
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (!live) return
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [live, load])

  const act = useCallback(async (path, body, method = 'POST') => {
    setBusy(path)
    setActionError(null)
    try {
      const res = await apiFetch(`/chirp-survey${path}`, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      })
      if (!res.ok) {
        const detail = (await res.json().catch(() => null))?.detail
        throw new Error(typeof detail === 'string' ? detail : `${res.status} ${res.statusText}`)
      }
      await load()
    } catch (err) {
      if (!(err instanceof AuthError)) setActionError(err.message ?? String(err))
    } finally {
      setBusy(null)
    }
  }, [load])

  const sty = {
    ...base,
    section: { ...base.section, fontSize: 12, display: 'flex', flexDirection: 'column', gap: 12, flexShrink: 0 },
    label: { ...base.label, marginBottom: 0 },
    card: { border: '1px solid var(--border, #333)', borderRadius: 6, padding: '8px 10px', display: 'flex', flexDirection: 'column', gap: 6 },
    pairs: { display: 'grid', gridTemplateColumns: 'max-content 1fr', gap: '3px 12px' },
  }

  if (!data) {
    return (
      <div style={sty.section}>
        <div style={sty.label}>CHIRP SURVEY</div>
        <span style={{ color: loadError ? RED : MUTED }}>{loadError ?? 'Loading…'}</span>
      </div>
    )
  }

  const { enabled, chirps, nodes, sessions, sessionId } = data
  const session = sessions.find(s => s.id === sessionId)
  const counted = chirps.filter(c => c.included)
  const last = chirps[chirps.length - 1]
  const open = counted.filter(c => !c.beside).length

  function toggleMode() {
    setViewing(null)
    act('/mode', { enabled: !enabled })
  }

  function restart() {
    setViewing(null)
    act('/restart')
  }

  function calculate() {
    const t = parseFloat(temperature)
    act(`/sessions/${sessionId}/calculate`, { temperatureC: Number.isNaN(t) ? null : t })
  }

  const applied = nodes.filter(n => n.applied)
  return (
    <div style={sty.section}>
      <div style={{ ...sty.row, justifyContent: 'space-between' }}>
        <div style={sty.label}>CHIRP SURVEY</div>
        <div style={sty.row}>
          {enabled && <button className="btn" disabled={!!busy} onClick={restart}>Restart</button>}
          <button className="btn" disabled={!!busy} onClick={toggleMode}>
            {enabled ? 'Turn chirp mode off' : 'Turn chirp mode on'}
          </button>
        </div>
      </div>

      <div style={{ color: enabled ? GREEN : MUTED }}>
        {enabled
          ? `Listening for chirps${data.pending ? `, collecting ${data.pending} now` : ''}.`
          : 'Off. Turning it on begins a new set of chirps.'}
      </div>
      {loadError && <div style={{ color: RED }}>Not updating: {loadError}</div>}
      {actionError && <div style={{ color: RED }}>{actionError}</div>}

      {sessions.length > 1 && (
        <label style={{ ...sty.row, color: MUTED }}>
          Set
          <select style={sty.input} value={sessionId} onChange={e => setViewing(Number(e.target.value))}>
            {sessions.map(s => (
              <option key={s.id} value={s.id}>
                {formatDateTime(s.startedAt)}, {s.chirpCount} chirps{s.endedAt ? '' : ' (running)'}
              </option>
            ))}
          </select>
        </label>
      )}

      {session && (
        <>
          <div style={sty.pairs}>
            {nodes.map(n => {
              const beside = counted.filter(c => c.beside && c.nearestNode === n.nodeId)
              const fewest = Math.min(...beside.map(heardCount))
              return [
                <strong key={n.nodeId}>{n.nodeId}</strong>,
                <span key={`${n.nodeId}|n`} style={{ color: beside.length >= PER_NODE ? GREEN : undefined }}>
                  {beside.length} of {PER_NODE}
                  {beside.length > 0 && (fewest === nodes.length
                    ? ', all heard by every node'
                    : `, one heard by only ${fewest}`)}
                </span>,
              ]
            })}
            <span style={{ color: MUTED }}>In the open</span>
            <span>{open}</span>
          </div>
          {last && (
            <div>
              Last chirp {chirpTime(last)}: {describe(last)}.
              {missed(last) && <span style={{ color: YELLOW }}> {missed(last)}.</span>}
            </div>
          )}
        </>
      )}

      {chirps.length > 0 && (
        <>
          <button onClick={() => setShowChirps(v => !v)} aria-expanded={showChirps}
            style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', textAlign: 'left', color: MUTED, fontSize: 12 }}>
            {showChirps ? '▾' : '▸'} {chirps.length} chirps{counted.length < chirps.length ? `, ${counted.length} ticked` : ''}
          </button>
          {showChirps && chirps.map(c => (
            <label key={c.id} title={missed(c) || undefined}
              style={{ display: 'flex', gap: 8, alignItems: 'baseline', opacity: c.included ? 1 : 0.5 }}>
              <input type="checkbox" checked={c.included} disabled={!!busy}
                onChange={e => act(`/chirps/${c.id}`, { included: e.target.checked }, 'PUT')} />
              <span>{chirpTime(c)}, {describe(c)}</span>
            </label>
          ))}
          <div style={sty.row}>
            <label style={{ color: MUTED }}>
              Air temperature{' '}
              <input type="number" step="0.5" min="-10" max="50" placeholder="optional" value={temperature}
                onChange={e => setTemperature(e.target.value)} style={{ ...sty.input, width: 84 }} /> °C
            </label>
            <button className="btn" disabled={!!busy} onClick={calculate}>
              {busy?.endsWith('/calculate') ? 'Calculating…' : 'Calculate'}
            </button>
          </div>
        </>
      )}

      {data.result && <Result data={data} busy={!!busy} act={act} sty={sty} />}

      {applied.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <div style={sty.label}>POSITIONS FROM CHIRPS</div>
          {applied.map(n => (
            <div key={n.nodeId} style={sty.row}>
              <span>
                <strong>{n.nodeId}</strong>, likely error {cm(n.applied.likelyErrorM)}, applied {formatDateTime(n.applied.appliedAt)}
              </span>
              <button className="btn" disabled={!!busy || !n.estimated}
                title={`Back to ${enz([n.applied.oldE, n.applied.oldN, n.applied.oldAlt])}`}
                onClick={() => act(`/undo/${encodeURIComponent(n.nodeId)}`)}>
                Undo
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
