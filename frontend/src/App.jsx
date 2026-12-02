import { useEffect, useMemo, useRef, useState, useCallback } from 'react'

// ---------------------------------------------------------------- helpers
const api = async (path, opts) => {
  const r = await fetch(path, opts)
  if (!r.ok) {
    let msg = `${r.status}`
    try { msg = (await r.json()).detail || msg } catch { /* ignore */ }
    throw new Error(msg)
  }
  return r.json()
}

export function inr(x, { paise = true } = {}) {
  if (x === null || x === undefined || Number.isNaN(x)) return '—'
  const neg = x < 0
  const [w, f] = Math.abs(x).toFixed(2).split('.')
  let whole = w
  if (w.length > 3) {
    let head = w.slice(0, -3)
    const tail = w.slice(-3)
    const groups = []
    while (head.length > 2) { groups.unshift(head.slice(-2)); head = head.slice(0, -2) }
    if (head) groups.unshift(head)
    whole = groups.join(',') + ',' + tail
  }
  return (neg ? '-' : '') + '₹' + whole + (paise ? '.' + f : '')
}
const compact = (x) => {
  if (!x) return '₹0'
  if (x >= 1e7) return '₹' + (x / 1e7).toFixed(2) + ' Cr'
  if (x >= 1e5) return '₹' + (x / 1e5).toFixed(2) + ' L'
  return inr(x, { paise: false })
}
const fmtDate = (s) => {
  if (!s) return '—'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return s
  return d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' })
}
const fmtTime = (s) => {
  if (!s) return ''
  const d = new Date(s)
  return d.toLocaleString('en-IN', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
}
const VERDICT = { APPROVE: 'Approved', HOLD: 'On hold', REJECT: 'Rejected' }
const ICON = { pass: '✓', warn: '!', fail: '✕', info: 'i', running: '' }

function useHashRoute() {
  const [hash, setHash] = useState(window.location.hash.slice(1) || '/')
  useEffect(() => {
    const on = () => { setHash(window.location.hash.slice(1) || '/'); window.scrollTo(0, 0) }
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return hash
}
const go = (path) => { window.location.hash = path }

function Toast({ msg, onDone }) {
  useEffect(() => { if (msg) { const t = setTimeout(onDone, 2400); return () => clearTimeout(t) } }, [msg, onDone])
  return msg ? <div className="toast" role="status">{msg}</div> : null
}

// ---------------------------------------------------------------- app shell
export default function App() {
  const route = useHashRoute()
  const [health, setHealth] = useState(null)
  const [settings, setSettings] = useState(false)
  const [toast, setToast] = useState('')
  useEffect(() => { api('/api/health').then(setHealth).catch(() => setHealth({ ok: false })) }, [])

  let page
  if (route.startsWith('/run/')) page = <RunPage id={route.slice(5)} key={route} />
  else if (route === '/dashboard') page = <Dashboard toast={setToast} />
  else if (route === '/master') page = <Master />
  else page = <ProcessPage health={health} toast={setToast} />

  const tab = route.startsWith('/run/') || route === '/' ? 'process' : route.slice(1)
  return (
    <>
      <header className="topbar">
        <div className="brand"><span className="brand-mark" aria-hidden /> Invoice Desk <small>Kestrel Foods · Accounts Payable</small></div>
        <nav className="nav" aria-label="Main">
          <a href="#/" className={tab === 'process' ? 'active' : ''}>Process an invoice</a>
          <a href="#/dashboard" className={tab === 'dashboard' ? 'active' : ''}>Dashboard</a>
          <a href="#/master" className={tab === 'master' ? 'active' : ''}>Vendors, POs &amp; rules</a>
        </nav>
        <button className="engine-pill" onClick={() => setSettings(true)} title="Extraction engine settings">
          <span className="dot" style={{ background: health?.llm_configured ? '#5fd39a' : '#e3b34c' }} />
          {health ? (health.llm_configured ? 'Gemini extraction' : 'Offline extraction') : '…'}
        </button>
      </header>
      {page}
      {settings && <Settings health={health} onClose={() => setSettings(false)} toast={setToast} />}
      <Toast msg={toast} onDone={() => setToast('')} />
    </>
  )
}

function Settings({ health, onClose, toast }) {
  const [test, setTest] = useState(null)
  const [busy, setBusy] = useState(false)
  const runTest = async () => { setBusy(true); try { setTest(await api('/api/engine/test', { method: 'POST' })) } finally { setBusy(false) } }
  const reset = async () => {
    if (!window.confirm('Clear all runs and restore the demo history?')) return
    await api('/api/reset', { method: 'POST' }); toast('Demo data restored'); onClose(); go('/dashboard')
  }
  return (
    <div className="modal-bg" onClick={onClose}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="st-h" onClick={(e) => e.stopPropagation()}>
        <h2 id="st-h">Extraction engine</h2>
        <p>{health?.llm_configured
          ? 'A Gemini API key is configured. Invoices are read by Gemini (it sees the PDF itself, including scans). If a call fails, the run falls back to the offline extractor and says so.'
          : 'No Gemini API key is set, so invoices are read by the offline rule-based extractor. Add GEMINI_API_KEY as a secret to switch.'}</p>
        <p className="small faint">Models tried in order: {health?.models?.join(', ')}</p>
        <div style={{ display: 'flex', gap: 8, marginTop: 14, flexWrap: 'wrap' }}>
          <button className="btn" onClick={runTest} disabled={busy}>{busy ? 'Testing…' : 'Test connection'}</button>
          <button className="btn" onClick={reset}>Reset demo data</button>
          <button className="btn primary" style={{ marginLeft: 'auto' }} onClick={onClose}>Close</button>
        </div>
        {test && <p className="small" style={{ color: test.ok ? 'var(--approve)' : 'var(--hold)', marginTop: 12 }}>{test.detail}</p>}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- process (intake)
const STAGE_HELP = [
  ['Receive document', 'Fingerprint the file so re-sent copies are caught'],
  ['Read the document', 'Use the text layer, or OCR if it is a scan'],
  ['Extract invoice fields', 'AI reads vendor, numbers, lines, tax, bank details'],
  ['Check the invoice itself', 'Required fields, arithmetic, GST type and rate, dates'],
  ['Verify the vendor', 'Vendor master, GSTIN checksum, status, bank account'],
  ['Check for duplicates', 'Number, reformatted serials, amount, lines, PO'],
  ['Match to a purchase order', 'Use the PO number, or infer it from the line items'],
  ['Compare against the PO', 'Unit prices, quantities and cumulative billing'],
  ['Decide and explain', 'Approve, hold or reject, with reasons and next steps'],
]

function ProcessPage({ health, toast }) {
  const [samples, setSamples] = useState([])
  const [over, setOver] = useState(false)
  const [engine, setEngine] = useState('auto')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const input = useRef()
  useEffect(() => { api('/api/samples').then(setSamples).catch((e) => setErr(e.message)) }, [])

  const start = async (fd) => {
    setErr(''); setBusy(true)
    fd.append('engine', engine)
    try { const { id } = await api('/api/runs', { method: 'POST', body: fd }); go('/run/' + id) }
    catch (e) { setErr(e.message); setBusy(false) }
  }
  const upload = (file) => { if (!file) return; const fd = new FormData(); fd.append('file', file); start(fd) }
  const runSample = (name) => { const fd = new FormData(); fd.append('sample', name); start(fd) }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h1>Process an invoice</h1>
          <p>Drop in a vendor invoice. It will be read, checked against the vendor master and purchase orders, and come back approved, on hold or rejected, with the reasons.</p>
        </div>
      </div>
      {err && <div className="err">{err}</div>}
      <div className="intake">
        <div className="col">
          <div
            className={'drop' + (over ? ' over' : '')}
            onClick={() => input.current.click()}
            onDragOver={(e) => { e.preventDefault(); setOver(true) }}
            onDragLeave={() => setOver(false)}
            onDrop={(e) => { e.preventDefault(); setOver(false); upload(e.dataTransfer.files[0]) }}
            role="button" tabIndex={0} onKeyDown={(e) => e.key === 'Enter' && input.current.click()}
          >
            <h2>Drop an invoice here</h2>
            <p>PDF (digital or scanned) or a photo of a paper invoice · up to 15 MB</p>
            <span className="btn primary" aria-hidden>{busy ? 'Starting…' : 'Choose file'}</span>
            <input ref={input} type="file" accept=".pdf,.png,.jpg,.jpeg" hidden onChange={(e) => upload(e.target.files[0])} />
          </div>
          <div className="engine-choice small">
            <span className="muted">Read with</span>
            <div className="seg" role="group" aria-label="Extraction engine">
              <button className={engine === 'auto' ? 'on' : ''} onClick={() => setEngine('auto')}>Best available</button>
              <button className={engine === 'gemini' ? 'on' : ''} onClick={() => setEngine('gemini')} disabled={!health?.llm_configured}
                title={health?.llm_configured ? '' : 'Add GEMINI_API_KEY to enable'}>Gemini</button>
              <button className={engine === 'rules' ? 'on' : ''} onClick={() => setEngine('rules')}>Offline parser</button>
            </div>
          </div>
          <section className="panel">
            <div className="panel-head"><h2>Prepared test invoices</h2><span className="small faint">Realistic inputs built for this demo</span></div>
            <ul className="samples">
              {samples.map((s) => (
                <li key={s.file}>
                  <span className={'kind' + (s.kind === 'Happy path' ? ' happy' : '')}>{s.kind}</span>
                  <span className="desc">{s.description}</span>
                  <span className="vendor">{s.vendor}</span>
                  <span className="acts">
                    <a className="btn ghost" href={'/api/samples/' + s.file} target="_blank" rel="noreferrer">View PDF</a>
                    <button className="btn" onClick={() => runSample(s.file)} disabled={busy}>Run</button>
                  </span>
                </li>
              ))}
            </ul>
          </section>
        </div>
        <section className="panel">
          <div className="panel-head"><h2>What happens to each invoice</h2></div>
          <div className="panel-body">
            <ol className="stage-preview">
              {STAGE_HELP.map(([t, d]) => <li key={t}><div><b>{t}</b><span>{d}</span></div></li>)}
            </ol>
            <p className="small muted" style={{ margin: '12px 0 0' }}>
              The AI only reads the document. Every decision is made by explicit rules you can see on the{' '}
              <a href="#/master">rules page</a>, so the same invoice always gets the same answer.
            </p>
          </div>
        </section>
      </div>
    </main>
  )
}

// ---------------------------------------------------------------- run view
function RunPage({ id }) {
  const [data, setData] = useState(null)
  const [events, setEvents] = useState([])
  const [err, setErr] = useState('')
  const [live, setLive] = useState(false)

  const load = useCallback(() => api('/api/runs/' + id).then((d) => { setData(d); setEvents(d.events); return d }), [id])

  useEffect(() => {
    let es
    load().then((d) => {
      if (d.run.status === 'running') {
        setLive(true)
        es = new EventSource(`/api/runs/${id}/stream`)
        const seen = new Set(d.events.map((e) => e.id))
        es.addEventListener('stage', (m) => {
          const e = JSON.parse(m.data)
          if (seen.has(e.id)) return
          seen.add(e.id)
          setEvents((prev) => [...prev, e])
        })
        es.addEventListener('done', () => { es.close(); load() })
        es.onerror = () => { es.close(); setTimeout(load, 800) }
      }
    }).catch((e) => setErr(e.message))
    return () => es && es.close()
  }, [id, load])

  const stages = data?.stages || []
  const state = useMemo(() => {
    const m = {}
    for (const e of events) m[e.stage] = e
    return m
  }, [events])

  if (err) return <main className="page"><div className="err">Couldn't load this run: {err}</div></main>
  if (!data) return <main className="page"><p className="muted">Loading…</p></main>
  const run = data.run
  const result = data.result
  const done = run.status === 'done'
  const extract = state.extract?.payload?.data
  const read = state.read?.payload?.data

  return (
    <main className="page">
      <div className="run-head">
        <a className="btn ghost" href="#/dashboard">← All runs</a>
        <h1 style={{ fontSize: 19 }}>{run.invoice_number || run.filename}</h1>
        {done ? <span className={'chip ' + run.decision}>{VERDICT[run.decision]}</span>
          : <span className={'chip ' + run.status}>{run.status === 'running' ? 'Processing' : 'Error'}</span>}
        <span className="meta">{run.vendor_name ? run.vendor_name + ' · ' : ''}{run.source === 'history' ? 'Processed ' : 'Started '}{fmtTime(run.created_at)}{run.duration_ms && run.source !== 'history' ? ` · ${(run.duration_ms / 1000).toFixed(1)} s` : ''}</span>
        <a className="btn" style={{ marginLeft: 'auto' }} href="#/">Process another</a>
      </div>
      <div className="run-grid">
        <div className="col">
          <section className="panel">
            <div className="docwrap">
              <img src={`/api/runs/${id}/preview.png`} alt="Invoice page" />
              {done && <div className={`stamp ${run.decision} ${live ? '' : 'still'}`}>{VERDICT[run.decision]}<small>{fmtDate(run.finished_at || run.created_at)} · AP</small></div>}
              <div className="doc-actions"><a className="btn" href={`/api/runs/${id}/document`} target="_blank" rel="noreferrer">Open PDF</a></div>
            </div>
            <div className="panel-body">
              <h3 style={{ marginBottom: 6 }}>What was read</h3>
              {extract ? <Fields fields={extract.fields} /> : <p className="small muted">Fields appear here once extraction finishes.</p>}
              {read?.method === 'ocr' && (
                <details style={{ marginTop: 10 }}>
                  <summary className="small" style={{ cursor: 'pointer', color: 'var(--ledger)' }}>Show OCR text</summary>
                  <div className="ocr" style={{ marginTop: 6 }}>{read.text}</div>
                </details>
              )}
            </div>
          </section>
        </div>
        <div className="col">
          <section className="panel">
            <div className="panel-head">
              <h2>Run log</h2>
              <span className="small faint">{extract?.engine || ''}</span>
            </div>
            <ol className="timeline">
              {stages.map(([key, title]) => <Stage key={key} k={key} title={title} ev={state[key]} live={live} />)}
            </ol>
          </section>
        </div>
        <div className="col">
          <DecisionPanel run={run} result={result} />
        </div>
      </div>
    </main>
  )
}

function Fields({ fields }) {
  return (
    <table className="fields">
      <tbody>
        {fields.map((f) => (
          <tr key={f.key}>
            <td>{f.label}</td>
            <td>
              {f.value === null || f.value === '' || f.value === undefined
                ? <span className={['invoice_number', 'invoice_date', 'total'].includes(f.key) ? 'missing' : 'faint'}>
                  {['invoice_number', 'invoice_date', 'total'].includes(f.key) ? 'Missing' : 'Not on invoice'}</span>
                : <>{typeof f.value === 'number' ? inr(f.value) : (f.key.endsWith('date') ? fmtDate(f.value) : f.value)}
                  {f.grounded === true && <span className="trace" title="This exact value appears in the document text">✓ in document</span>}
                  {f.grounded === false && <span className="trace" style={{ color: 'var(--reject)' }}>not found in text</span>}</>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function Stage({ k, title, ev, live }) {
  const status = ev ? ev.status : 'pending'
  const p = ev?.payload || {}
  const auto = status === 'warn' || status === 'fail' || !!p.highlight
  const [open, setOpen] = useState(null)
  const isOpen = open === null ? auto : open
  const finished = ev && status !== 'running'
  return (
    <li className={'stage ' + status}>
      <span className={'marker ' + status} aria-label={status}>{ICON[status] || ''}</span>
      <div className="stage-body">
        <button className="stage-row" onClick={() => finished && setOpen(!isOpen)} aria-expanded={isOpen} disabled={!finished}>
          <h3>{title}</h3>
          {finished && p.ms !== undefined && <span className="ms">{p.ms < 1 ? '<1 ms' : p.ms < 1000 ? `${p.ms} ms` : `${(p.ms / 1000).toFixed(1)} s`}</span>}
        </button>
        <div className="stage-sum">
          {status === 'running' ? 'Working…' : status === 'pending' ? '' : p.summary}
        </div>
        {finished && isOpen && (
          <>
            {p.checks?.length > 0 && (
              <ul className="checks">
                {p.checks.map((c, i) => (
                  <li key={i}><span className={'ic ' + c.status}>{ICON[c.status]}</span>
                    <span><span className="lbl">{c.label}</span>{c.detail && <span className="det">{c.detail}</span>}</span></li>
                ))}
              </ul>
            )}
            <StageExtra k={k} data={p.data || {}} />
          </>
        )}
        {finished && !isOpen && (
          <button className="btn ghost small" style={{ paddingLeft: 0 }} onClick={() => setOpen(true)}>Show {p.checks?.length || ''} {p.checks?.length === 1 ? 'check' : 'checks'}</button>
        )}
      </div>
    </li>
  )
}

function StageExtra({ k, data }) {
  if (k === 'extract' && data.line_items?.length) {
    return (
      <div className="extra">
        <table className="mini">
          <thead><tr><th>Line item</th><th className="right">Qty</th><th className="right">Rate</th><th className="right">Amount</th></tr></thead>
          <tbody>{data.line_items.map((l, i) => (
            <tr key={i}><td>{l.description}</td><td className="right num">{l.quantity?.toLocaleString('en-IN')} {l.unit || ''}</td>
              <td className="right num">{inr(l.unit_price)}</td><td className="right num">{inr(l.amount)}</td></tr>))}
          </tbody>
        </table>
        {data.notes && <p className="small" style={{ margin: '8px 0 0', color: 'var(--hold)' }}>Note on invoice: “{data.notes}”</p>}
      </div>
    )
  }
  if (k === 'duplicate' && data.signals) {
    return (
      <div className="extra">
        <table className="mini">
          <thead><tr><th>Compared with {data.compared_with}</th><th className="right">Match</th></tr></thead>
          <tbody>{data.signals.map((s) => (
            <tr key={s.signal}><td>{s.signal}</td><td className={'right ' + (s.hit ? 'bad' : 'faint')}>{s.hit ? 'Yes' : 'No'}</td></tr>))}
          </tbody>
        </table>
        {data.prior_run && <a className="btn ghost small" style={{ paddingLeft: 0 }} href={'#/run/' + data.prior_run}>Open the earlier invoice</a>}
      </div>
    )
  }
  if (k === 'po_match' && data.candidates?.length) {
    return (
      <div className="extra">
        <table className="mini">
          <thead><tr><th>Open PO for this vendor</th><th style={{ width: '38%' }}>Confidence</th></tr></thead>
          <tbody>{data.candidates.map((c) => (
            <tr key={c.po_number}><td><b>{c.po_number}</b> <span className="faint">{c.description}</span></td>
              <td><div className="bar"><span style={{ width: `${Math.round(c.confidence * 100)}%`, background: c.po_number === data.po_number ? 'var(--approve)' : '#9fb2c4' }} /></div>
                <span className="small muted">{Math.round(c.confidence * 100)}% · lines {Math.round(c.line_score * 100)}% · amount fit {Math.round(c.amount_fit * 100)}%</span></td></tr>))}
          </tbody>
        </table>
      </div>
    )
  }
  if (k === 'amounts' && data.po) {
    const po = data.po
    const sub = data.rows?.reduce((a, r) => a + (r.invoice?.amount || 0), 0) || 0
    const prior = Math.min(po.billed, po.value)
    const thisIn = Math.max(0, Math.min(sub, po.value - po.billed))
    const over = Math.max(0, po.billed + sub - po.value)
    const scale = Math.max(po.value, po.billed + sub)
    return (
      <div className="extra">
        <table className="mini">
          <thead><tr><th>Line</th><th className="right">PO rate</th><th className="right">Billed rate</th><th className="right">Qty after this</th></tr></thead>
          <tbody>{data.rows.map((r, i) => (
            <tr key={i}><td>{r.po_line.description}</td>
              <td className="right num">{inr(r.po_line.unit_price)}</td>
              <td className={'right num ' + (Math.abs(r.price_variance_pct || 0) > 1 ? 'bad' : '')}>{inr(r.invoice.unit_price)}{r.price_variance_pct ? ` (${r.price_variance_pct > 0 ? '+' : ''}${r.price_variance_pct}%)` : ''}</td>
              <td className={'right num ' + (r.over_qty ? 'bad' : '')}>{(r.qty_after ?? 0).toLocaleString('en-IN')} / {r.po_line.ordered_qty.toLocaleString('en-IN')}</td></tr>))}
          </tbody>
        </table>
        <div className="pobar">
          <div className="bar">
            <span className="prior" style={{ width: `${(prior / scale) * 100}%` }} />
            <span style={{ left: `${(prior / scale) * 100}%`, width: `${(thisIn / scale) * 100}%` }} />
            {over > 0 && <span className="over" style={{ left: `${((prior + thisIn) / scale) * 100}%`, width: `${(over / scale) * 100}%` }} />}
          </div>
          <div className="legend">
            <span><i className="sw" style={{ background: '#9fb2c4' }} />Billed before {compact(po.billed)}</span>
            <span><i className="sw" style={{ background: 'var(--ledger)' }} />This invoice, within PO {compact(thisIn)}</span>
            {over > 0 && <span><i className="sw" style={{ background: 'var(--reject)' }} />Over PO {compact(over)}</span>}
            <span>PO value {compact(po.value)}</span>
          </div>
        </div>
      </div>
    )
  }
  return null
}

function DecisionPanel({ run, result }) {
  const [copied, setCopied] = useState(false)
  if (run.status === 'error') return <section className="panel"><div className="waiting">The run stopped with an error: {run.headline}</div></section>
  if (!result) {
    return (
      <section className="panel">
        <div className="panel-head"><h2>Decision</h2></div>
        <div className="waiting"><span className="marker running" style={{ margin: 0 }} /> The decision appears when every check has run.</div>
      </section>
    )
  }
  const d = result.decision
  const partial = d === 'HOLD' && result.approvable_amount > 0
  const copy = async () => {
    const e = result.vendor_email
    try { await navigator.clipboard.writeText(`To: ${e.to}\nSubject: ${e.subject}\n\n${e.body}`); setCopied(true); setTimeout(() => setCopied(false), 1800) } catch { /* ignore */ }
  }
  return (
    <section className={'panel decision ' + d}>
      <div className="band">
        <div className="verdict">{VERDICT[d]}</div>
        <div className="headline">{result.headline}</div>
      </div>
      <div className="split">
        <div><div className="k">Invoice total</div><div className="v num">{inr(result.total)}</div></div>
        <div>
          <div className="k">{d === 'APPROVE' ? 'Cleared for payment' : partial ? 'Can be released now' : 'Cleared for payment'}</div>
          <div className="v num" style={{ color: d === 'APPROVE' || partial ? 'var(--approve)' : 'var(--ink-3)' }}>{inr(result.approvable_amount || 0)}</div>
        </div>
      </div>
      {result.reasons.length > 0 && (
        <div className="section">
          <h3>Why</h3>
          <ul className="reasons">
            {result.reasons.map((r, i) => <li key={i}><span className={'tag ' + r.severity}>{r.category}</span><span>{r.text}</span></li>)}
          </ul>
        </div>
      )}
      {d === 'APPROVE' && (
        <div className="section">
          <h3>Why</h3>
          <p style={{ margin: 0 }}>Every check passed: known and active vendor, bank details match our records, no duplicate, and the amounts are within PO tolerance{result.po_method === 'inferred' ? ` (${result.po_number} was inferred from the line items)` : ` against ${result.po_number}`}.</p>
        </div>
      )}
      {result.actions.length > 0 && (
        <div className="section">
          <h3>Next steps</h3>
          <ol className="actions">{result.actions.map((a, i) => <li key={i}>{a}</li>)}</ol>
        </div>
      )}
      {result.vendor_email && (
        <div className="section">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
            <h3 style={{ margin: 0 }}>Email to vendor (draft)</h3>
            <button className="btn ghost small" onClick={copy}>{copied ? 'Copied' : 'Copy email'}</button>
          </div>
          <div className="email">
            <div className="eh">
              <div><b>To</b><span>{result.vendor_email.to_name} &lt;{result.vendor_email.to}&gt;</span></div>
              <div><b>Subject</b><span>{result.vendor_email.subject}</span></div>
            </div>
            <pre>{result.vendor_email.body}</pre>
          </div>
          <p className="small faint" style={{ margin: '6px 0 0' }}>{result.vendor_email.note} Nothing is sent without a person reviewing it.</p>
        </div>
      )}
      {result.notes.length > 0 && (
        <div className="section">
          <h3>Also noted</h3>
          <ul className="reasons">{result.notes.map((n, i) => <li key={i}><span className={'tag ' + n.severity}>{n.severity === 'info' ? 'Info' : 'Note'}</span><span className="small">{n.text}</span></li>)}</ul>
        </div>
      )}
      <div className="section small muted">
        Read by {result.engine} from {result.read_method === 'ocr' ? 'a scanned image (OCR)' : result.read_method === 'image' ? 'a scanned image' : "the PDF's text"} · {Math.round(result.confidence * 100)}% confidence in the inputs
      </div>
    </section>
  )
}

// ---------------------------------------------------------------- dashboard
function Dashboard() {
  const [stats, setStats] = useState(null)
  const [runs, setRuns] = useState([])
  const [filter, setFilter] = useState('ALL')
  useEffect(() => {
    const load = () => { api('/api/stats').then(setStats); api('/api/runs').then(setRuns) }
    load()
    const t = setInterval(load, 4000)
    return () => clearInterval(t)
  }, [])
  if (!stats) return <main className="page"><p className="muted">Loading…</p></main>
  const n = stats.total || 1
  const shown = runs.filter((r) => filter === 'ALL' || r.decision === filter || (filter === 'running' && r.status === 'running'))
  const maxExc = Math.max(1, ...stats.exceptions.map((e) => e.count))
  return (
    <main className="page">
      <div className="page-head">
        <div><h1>Dashboard</h1><p>Every invoice the desk has processed, what happened to it, and why.</p></div>
        <a className="btn primary" href="#/">Process an invoice</a>
      </div>
      <div className="kpis">
        <div className="kpi"><div className="k">Invoices processed</div><div className="v">{stats.total}</div>
          <div className="s">{compact(Object.values(stats.value_by_decision).reduce((a, b) => a + b, 0))} in total</div></div>
        <div className="kpi"><div className="k">Approved without a person</div><div className="v">{Math.round(stats.auto_approve_rate * 100)}%</div>
          <div className="s">{stats.by_decision.APPROVE} invoices · {compact(stats.value_by_decision.APPROVE)}</div></div>
        <div className="kpi"><div className="k">Waiting on a person</div><div className="v" style={{ color: 'var(--hold)' }}>{stats.by_decision.HOLD}</div>
          <div className="s">{compact(stats.held_value)} held</div></div>
        <div className="kpi"><div className="k">Stopped before payment</div><div className="v" style={{ color: 'var(--reject)' }}>{stats.by_decision.REJECT}</div>
          <div className="s">{compact(stats.prevented)} not paid</div></div>
      </div>
      <div className="dash-grid">
        <section className="panel">
          <div className="panel-head">
            <h2>Runs</h2>
            <div className="filters">
              <div className="seg" role="group" aria-label="Filter runs">
                {[['ALL', 'All'], ['APPROVE', 'Approved'], ['HOLD', 'On hold'], ['REJECT', 'Rejected']].map(([k, l]) => (
                  <button key={k} className={filter === k ? 'on' : ''} onClick={() => setFilter(k)}>{l}</button>))}
              </div>
            </div>
          </div>
          <div style={{ overflowX: 'auto' }}>
            <table className="table">
              <thead><tr><th>When</th><th>Vendor · invoice</th><th className="right">Total</th><th>Decision</th><th className="hide-sm">Why</th><th className="hide-sm right">Time</th></tr></thead>
              <tbody>
                {shown.map((r) => (
                  <tr key={r.id} onClick={() => go('/run/' + r.id)} tabIndex={0} onKeyDown={(e) => e.key === 'Enter' && go('/run/' + r.id)}>
                    <td className="small muted num">{fmtTime(r.created_at)}{r.source === 'history' && <div className="faint">history</div>}</td>
                    <td><b>{r.vendor_name || r.filename}</b><div className="small muted">{r.invoice_number || 'No invoice no.'}{r.po_number ? ' · ' + r.po_number : ''}</div></td>
                    <td className="right num">{inr(r.total)}</td>
                    <td>{r.status === 'done' ? <span className={'chip ' + r.decision}>{VERDICT[r.decision]}</span> : <span className={'chip ' + r.status}>{r.status === 'running' ? 'Processing' : 'Error'}</span>}</td>
                    <td className="why hide-sm">{r.decision === 'APPROVE' ? 'All checks passed' : r.headline}</td>
                    <td className="hide-sm right small faint num">{r.source !== 'history' && r.duration_ms ? (r.duration_ms / 1000).toFixed(1) + ' s' : ''}</td>
                  </tr>
                ))}
                {!shown.length && <tr><td colSpan={6} className="empty">No runs match this filter.</td></tr>}
              </tbody>
            </table>
          </div>
        </section>
        <div className="col">
          <section className="panel">
            <div className="panel-head"><h2>Outcomes</h2></div>
            <div className="panel-body">
              <div className="mix" aria-hidden>
                <span style={{ width: `${(stats.by_decision.APPROVE / n) * 100}%`, background: 'var(--approve)' }} />
                <span style={{ width: `${(stats.by_decision.HOLD / n) * 100}%`, background: 'var(--hold)' }} />
                <span style={{ width: `${(stats.by_decision.REJECT / n) * 100}%`, background: 'var(--reject)' }} />
              </div>
              {['APPROVE', 'HOLD', 'REJECT'].map((k) => (
                <div className="legend-row" key={k}>
                  <span><i className="sw" style={{ background: `var(--${k === 'APPROVE' ? 'approve' : k === 'HOLD' ? 'hold' : 'reject'})` }} />{VERDICT[k]}</span>
                  <span className="num">{stats.by_decision[k]} · {compact(stats.value_by_decision[k])}</span>
                </div>
              ))}
            </div>
          </section>
          <section className="panel">
            <div className="panel-head"><h2>Why invoices were stopped</h2></div>
            <div className="panel-body">
              {stats.exceptions.length === 0 && <p className="small muted" style={{ margin: 0 }}>No exceptions yet.</p>}
              {stats.exceptions.map((e) => (
                <div className="exc" key={e.category}>
                  <span>{e.category}</span>
                  <div className="bar"><span style={{ width: `${(e.count / maxExc) * 100}%`, background: 'var(--hold)' }} /></div>
                  <span className="num right">{e.count}</span>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    </main>
  )
}

// ---------------------------------------------------------------- master data
const RULE_TEXT = {
  unit_price_tolerance_pct: ['Unit price tolerance', (v) => `±${v}%`, 'A billed unit price can differ from the PO price by this much before the invoice is held.'],
  po_overbilling_tolerance_pct: ['PO over-billing tolerance', (v) => `${v}%`, 'Cumulative billing on a PO may exceed its value by this much (rounding, small freight) before it is held.'],
  po_inference_min_confidence: ['Minimum confidence to infer a PO', (v) => `${Math.round(v * 100)}%`, 'When no PO number is printed, the best match must reach this confidence and beat the next one by 15 points.'],
  vendor_name_match_min: ['Vendor name match', (v) => `${v}% similar`, 'Used only when the GSTIN is missing or unreadable.'],
  duplicate_lookback_days: ['Duplicate look-back window', (v) => `${v} days`, 'Earlier invoices from the same vendor in this window are compared on number, serial, amount, lines and PO.'],
  max_invoice_age_days: ['Oldest invoice accepted', (v) => `${v} days`, 'Older invoices are held: GST input credit may have lapsed.'],
  controller_approval_above: ['Auto-approval limit', (v) => inr(v, { paise: false }), 'Anything above this needs the financial controller, however clean it is.'],
  arithmetic_tolerance_abs: ['Rounding tolerance', (v) => inr(v), 'Allowed difference when checking line × rate, tax and totals.'],
  valid_gst_rates: ['Valid GST slabs', (v) => v.map((x) => x + '%').join(', '), 'Any other effective rate is treated as an error on the invoice.'],
}

function Master() {
  const [m, setM] = useState(null)
  const [tab, setTab] = useState('pos')
  useEffect(() => { api('/api/master').then(setM) }, [])
  if (!m) return <main className="page"><p className="muted">Loading…</p></main>
  return (
    <main className="page">
      <div className="page-head"><div><h1>Vendors, POs &amp; rules</h1><p>The reference data every invoice is checked against. Buyer: {m.company.name}, GSTIN {m.company.gstin}.</p></div></div>
      <div className="tabs" role="tablist">
        {[['pos', 'Purchase orders'], ['vendors', 'Vendor master'], ['rules', 'Decision rules']].map(([k, l]) => (
          <button key={k} role="tab" aria-selected={tab === k} className={tab === k ? 'on' : ''} onClick={() => setTab(k)}>{l}</button>))}
      </div>
      {tab === 'pos' && (
        <section className="panel" style={{ overflowX: 'auto' }}>
          <table className="table">
            <thead><tr><th>PO</th><th>Vendor</th><th>Lines</th><th className="right">Value</th><th style={{ width: 200 }}>Billed (approved)</th><th>Invoices</th></tr></thead>
            <tbody>
              {m.pos.map((p) => (
                <tr key={p.po_number} style={{ cursor: 'default' }}>
                  <td><b>{p.po_number}</b><div className="small faint" style={{ whiteSpace: 'nowrap' }}>{fmtDate(p.date)}</div></td>
                  <td>{p.vendor_name}<div className="small muted">{p.description}</div></td>
                  <td className="small">{p.lines.map((l, i) => <div key={i}>{l.quantity.toLocaleString('en-IN')} {l.unit} × {inr(l.unit_price)} <span className="muted">{l.description}</span></div>)}</td>
                  <td className="right num">{inr(p.value)}</td>
                  <td><div className="bar"><span style={{ width: `${Math.min(100, (p.billed / p.value) * 100)}%` }} /></div>
                    <span className="small muted num">{inr(p.billed, { paise: false })} · {inr(p.remaining, { paise: false })} left</span></td>
                  <td className="small">{p.invoices.length ? p.invoices.map((i) => (
                    <div key={i.id}><a href={'#/run/' + i.id}>{i.invoice_number || 'no number'}</a> <span className={'chip ' + i.decision}>{VERDICT[i.decision]}</span></div>)) : <span className="faint">None</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {tab === 'vendors' && (
        <section className="panel" style={{ overflowX: 'auto' }}>
          <table className="table">
            <thead><tr><th>Vendor</th><th>GSTIN</th><th>Status</th><th>Bank on file</th><th>Contact on file</th></tr></thead>
            <tbody>
              {m.vendors.map((v) => (
                <tr key={v.id} style={{ cursor: 'default' }}>
                  <td><b>{v.name}</b><div className="small muted">{v.id} · {v.category} · {v.state}</div></td>
                  <td className="num small">{v.gstin}</td>
                  <td>{v.status === 'approved' ? <span className="chip APPROVE">Approved</span> : <span className="chip REJECT">Blocked</span>}
                    {v.blocked_reason && <div className="small muted" style={{ maxWidth: '28ch' }}>{v.blocked_reason}</div>}</td>
                  <td className="small">{v.bank.bank_name}<div className="muted num">{v.bank.account_number} · {v.bank.ifsc}</div></td>
                  <td className="small">{v.contact}<div className="muted">{v.phone}<br />{v.email}</div></td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {tab === 'rules' && (
        <>
          <section className="panel" style={{ marginBottom: 16 }}>
            <div className="panel-body">
              <h2 style={{ marginBottom: 6 }}>How a decision is made</h2>
              <p style={{ margin: 0, maxWidth: '78ch' }}>Each check produces findings. <b style={{ color: 'var(--reject)' }}>Reject</b> findings (duplicate, unknown or blocked vendor) mean the invoice must not be paid.{' '}
                <b style={{ color: 'var(--hold)' }}>Hold</b> findings (bank change, over PO, price variance, missing information, uncertain PO) mean a person must look before payment.
                If there are none, the invoice is <b style={{ color: 'var(--approve)' }}>approved</b>. When going over the PO is the only problem, the part within the PO can be released straight away.</p>
            </div>
          </section>
          <div className="rules">
            {Object.entries(RULE_TEXT).map(([k, [label, fmt, desc]]) => m.rules[k] !== undefined && (
              <div className="panel rule" key={k}><div className="small muted">{label}</div><div className="v">{fmt(m.rules[k])}</div><p>{desc}</p></div>
            ))}
          </div>
        </>
      )}
    </main>
  )
}
