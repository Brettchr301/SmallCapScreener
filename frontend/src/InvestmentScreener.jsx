import { useState, useEffect, useCallback } from 'react'
import { Search, TrendingUp, Star, BarChart2, Settings, Download, RefreshCw, Gem, ChevronLeft, Activity } from 'lucide-react'
import { LineChart, Line, BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer } from 'recharts'
import api from './api'
import './InvestmentScreener.css'

const fmtPct = v => v != null ? (v * 100).toFixed(1) + '%' : '—'
const fmtUsd = v => {
  if (v == null) return '—'
  if (Math.abs(v) >= 1e9) return '$' + (v / 1e9).toFixed(1) + 'B'
  if (Math.abs(v) >= 1e6) return '$' + (v / 1e6).toFixed(1) + 'M'
  if (Math.abs(v) >= 1e3) return '$' + (v / 1e3).toFixed(0) + 'K'
  return '$' + v.toFixed(0)
}
const fmtNum = (v, d = 2) => v != null ? Number(v).toFixed(d) : '—'

function StabilityBar({ score }) {
  if (score == null) return <span>—</span>
  const bars = []
  for (let i = 1; i <= 10; i++) {
    const hue = score >= 7 ? 142 : score >= 4 ? 45 : 0
    bars.push(
      <span key={i} className="dot" style={{
        background: i <= score ? `hsl(${hue}, 70%, 50%)` : 'var(--bg-secondary)',
      }} />
    )
  }
  return <span className="stability-bar" title={`${score}/10`}>{bars} <span style={{ fontSize: 11, marginLeft: 4, color: 'var(--text-muted)' }}>{score}</span></span>
}

export default function InvestmentScreener() {
  const [tab, setTab] = useState('screener')
  const [settings, setSettings] = useState(null)
  const [apiUsage, setApiUsage] = useState(null)

  // Screener state
  const [caps, setCaps] = useState({ NANO: true, MICRO: true, SMALL: true, MID: true })
  const [sectors, setSectors] = useState([])
  const [industries, setIndustries] = useState([])
  const [selSector, setSelSector] = useState('')
  const [selIndustry, setSelIndustry] = useState('')
  const [minRoic, setMinRoic] = useState('')
  const [minStability, setMinStability] = useState('')
  const [gemsOnly, setGemsOnly] = useState(false)
  const [companies, setCompanies] = useState([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [searchText, setSearchText] = useState('')
  const [maxPe, setMaxPe] = useState('')
  const [minEpSpread, setMinEpSpread] = useState('')
  const [maxMcPretax, setMaxMcPretax] = useState('')
  const [sortBy, setSortBy] = useState('market_cap')
  const [sortOrder, setSortOrder] = useState('desc')
  const [perPage, setPerPage] = useState(50)
  const [loading, setLoading] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [scanStatus, setScanStatus] = useState('')

  // API Monitor state
  const [apiStatus, setApiStatus] = useState(null)

  // Detail state
  const [detailSymbol, setDetailSymbol] = useState(null)
  const [detail, setDetail] = useState(null)
  const [detailTab, setDetailTab] = useState('income')

  // Gems state
  const [gems, setGems] = useState([])

  // Benchmarks state
  const [benchmarks, setBenchmarks] = useState([])

  // Settings form
  const [apiKey, setApiKey] = useState('')
  const [cacheTtl, setCacheTtl] = useState(24)
  const [riskFree, setRiskFree] = useState(4.25)
  const [erp, setErp] = useState(5.5)

  const loadSettings = useCallback(async () => {
    try {
      const { data } = await api.get('/screener/settings')
      setSettings(data)
      setCacheTtl(data.cache_ttl_hours)
      setRiskFree(data.risk_free_rate)
      setErp(data.equity_risk_premium)
    } catch { /* ignore */ }
  }, [])

  const loadUsage = useCallback(async () => {
    try {
      const { data } = await api.get('/screener/api-usage')
      setApiUsage(data)
    } catch { /* ignore */ }
  }, [])

  const loadIndustries = useCallback(async () => {
    try {
      const { data } = await api.get('/screener/industries')
      setIndustries(data)
      const secs = [...new Set(data.map(d => d.sector).filter(Boolean))]
      setSectors(secs)
    } catch { /* ignore */ }
  }, [])

  useEffect(() => {
    loadSettings()
    loadUsage()
    loadIndustries()
  }, [loadSettings, loadUsage, loadIndustries])

  const loadCompanies = useCallback(async (p = 1) => {
    setLoading(true)
    try {
      const activeCaps = Object.entries(caps).filter(([, v]) => v).map(([k]) => k)
      const params = {
        sort_by: sortBy, order: sortOrder, page: p, per_page: perPage,
        gems_only: gemsOnly,
      }
      if (searchText.trim()) params.search = searchText.trim()
      if (activeCaps.length > 0 && activeCaps.length < 4) params.cap = activeCaps.join(',')
      if (selSector) params.sector = selSector
      if (selIndustry) params.industry = selIndustry
      if (minRoic) params.min_roic = parseFloat(minRoic)
      if (maxPe) params.max_pe = parseFloat(maxPe)
      if (minEpSpread) params.min_ep_spread = parseFloat(minEpSpread)
      if (maxMcPretax) params.max_mc_pretax = parseFloat(maxMcPretax)
      if (minStability) params.min_stability = parseInt(minStability)
      const { data } = await api.get('/screener/companies', { params })
      setCompanies(data.companies)
      setTotal(data.total)
      setPage(p)
    } catch { /* ignore */ }
    setLoading(false)
  }, [caps, selSector, selIndustry, minRoic, maxPe, minEpSpread, maxMcPretax, minStability, gemsOnly, sortBy, sortOrder, searchText, perPage])

  useEffect(() => {
    if (tab === 'screener') loadCompanies(1)
  }, [tab, loadCompanies])

  const handleScan = async () => {
    setScanning(true)
    try {
      // Phase 1: Scan universe
      setScanStatus('Phase 1/3: Scanning SEC EDGAR + yfinance for US small/micro/nano caps...')
      const activeCaps = Object.entries(caps).filter(([, v]) => v).map(([k]) => k)
      const scanBody = { cap_categories: activeCaps, sectors: selSector ? [selSector] : [], limit: 5000 }
      const { data: scanResult } = await api.post('/screener/scan', scanBody)

      // Phase 2: Batch fetch financials in chunks with rate-limit handling
      let totalFetched = 0, totalSkipped = 0, totalErrors = 0, totalRemaining = '?'
      let hasMore = true
      while (hasMore) {
        setScanStatus(`Phase 2/3: Fetching financials... ${totalFetched} done, ~${totalRemaining} remaining`)
        const { data: fetchResult } = await api.post('/screener/batch-fetch', { symbols: [], max_companies: 20 })
        totalFetched += fetchResult.fetched
        totalSkipped = fetchResult.skipped || 0
        totalErrors += fetchResult.errors
        totalRemaining = fetchResult.remaining || 0

        if (fetchResult.rate_limited && fetchResult.cooldown_seconds > 0) {
          // Rate limited — wait it out and retry
          const wait = fetchResult.cooldown_seconds
          for (let i = wait; i > 0; i--) {
            setScanStatus(`Rate limited — auto-resuming in ${i}s (${totalFetched} fetched so far)...`)
            await new Promise(r => setTimeout(r, 1000))
          }
          continue  // retry after cooldown
        }

        if (fetchResult.fetched + fetchResult.errors === 0) hasMore = false
      }

      // Phase 3: Compute McKinsey metrics
      setScanStatus(`Phase 3/3: Computing McKinsey metrics for ${totalFetched} companies...`)
      const { data: metricsResult } = await api.post('/screener/compute-metrics')

      await loadCompanies(1)
      await loadIndustries()
      setScanStatus(`Done! ${metricsResult.computed} stocks analyzed, ${metricsResult.hidden_gems_found} hidden gems found.`)
    } catch (err) {
      setScanStatus('Error: ' + (err.response?.data?.detail || err.message))
    }
    setTimeout(() => setScanning(false), 3000)
  }

  const handleRefresh = async () => {
    setScanning(true)
    try {
      let totalFetched = 0, totalErrors = 0, totalRemaining = '?'
      let hasMore = true
      while (hasMore) {
        setScanStatus(`Fetching financials... ${totalFetched} done, ${totalErrors} errors, ~${totalRemaining} remaining`)
        const { data: r } = await api.post('/screener/batch-fetch', { symbols: [], max_companies: 20 })
        totalFetched += r.fetched
        totalErrors += r.errors
        totalRemaining = r.remaining || 0
        if (r.rate_limited && r.cooldown_seconds > 0) {
          for (let i = r.cooldown_seconds; i > 0; i--) {
            setScanStatus(`Rate limited — auto-resuming in ${i}s (${totalFetched} fetched so far)...`)
            await new Promise(res => setTimeout(res, 1000))
          }
          continue
        }
        if (r.fetched + r.errors === 0) hasMore = false
      }
      setScanStatus(`Computing metrics for ${totalFetched} companies...`)
      const { data: m } = await api.post('/screener/compute-metrics')
      await loadCompanies(1)
      await loadIndustries()
      setScanStatus(`Done! ${m.computed} analyzed, ${m.hidden_gems_found} gems found.`)
    } catch (err) {
      setScanStatus('Error: ' + (err.response?.data?.detail || err.message))
    }
    setTimeout(() => setScanning(false), 3000)
  }

  const handleSort = col => {
    if (sortBy === col) {
      setSortOrder(o => o === 'desc' ? 'asc' : 'desc')
    } else {
      setSortBy(col)
      setSortOrder('desc')
    }
  }

  const openDetail = async (sym) => {
    setDetailSymbol(sym)
    setTab('detail')
    try {
      const { data } = await api.get(`/screener/companies/${sym}/detail`)
      setDetail(data)
    } catch { /* ignore */ }
  }

  const loadGems = async () => {
    try {
      const { data } = await api.get('/screener/hidden-gems')
      setGems(data)
    } catch { /* ignore */ }
  }

  const loadBenchmarks = async () => {
    try {
      const { data } = await api.get('/screener/benchmarks')
      setBenchmarks(data)
    } catch { /* ignore */ }
  }

  const loadApiStatus = async () => {
    try {
      const { data } = await api.get('/screener/api-status')
      setApiStatus(data)
    } catch { /* ignore */ }
  }

  useEffect(() => {
    if (tab === 'gems') loadGems()
    if (tab === 'benchmarks') loadBenchmarks()
    if (tab === 'api-monitor') { loadApiStatus(); const iv = setInterval(loadApiStatus, 5000); return () => clearInterval(iv) }
  }, [tab])

  const saveSettings = async () => {
    try {
      const body = { cache_ttl_hours: cacheTtl, risk_free_rate: riskFree, equity_risk_premium: erp }
      await api.put('/screener/settings', body)
      await loadSettings()
      alert('Settings saved')
    } catch (err) {
      alert('Error: ' + (err.response?.data?.detail || err.message))
    }
  }

  const exportExcel = async (sym) => {
    if (!sym) return
    try {
      const resp = await api.get('/screener/export/excel', { params: { symbol: sym }, responseType: 'blob' })
      const url = URL.createObjectURL(resp.data)
      const a = document.createElement('a')
      a.href = url
      a.download = `${sym}_deep_dive_${new Date().toISOString().slice(0, 10)}.xlsx`
      a.click()
      URL.revokeObjectURL(url)
    } catch { /* ignore */ }
  }

  const filteredIndustries = selSector
    ? industries.filter(i => i.sector === selSector)
    : industries

  const tabs = [
    { id: 'screener', label: 'Screener', icon: <Search size={15} /> },
    { id: 'detail', label: 'Company Detail', icon: <TrendingUp size={15} /> },
    { id: 'gems', label: 'Hidden Gems', icon: <Gem size={15} /> },
    { id: 'benchmarks', label: 'Benchmarks', icon: <BarChart2 size={15} /> },
    { id: 'api-monitor', label: 'API Monitor', icon: <Activity size={15} /> },
    { id: 'settings', label: 'Settings', icon: <Settings size={15} /> },
  ]

  return (
    <div className="screener-layout">
      <div className="screener-sidebar panel">
        {tabs.map(t => (
          <button key={t.id} className={tab === t.id ? 'active' : ''} onClick={() => setTab(t.id)}>
            {t.icon} {t.label}
          </button>
        ))}
      </div>

      <div className="screener-content">
        {/* SCREENER TAB */}
        {tab === 'screener' && (
          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 'var(--space-md)' }}>
              <h2 style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <TrendingUp size={20} /> McKinsey Screener
              </h2>
              <div style={{ display: 'flex', gap: 8 }}>
                <button className="btn btn-secondary" onClick={handleRefresh} disabled={scanning}>
                  <RefreshCw size={14} /> Refresh Data
                </button>
                <button className="btn btn-primary" onClick={handleScan} disabled={scanning}>
                  <RefreshCw size={14} /> Full Scan
                </button>
              </div>
            </div>


            {/* Search Bar */}
            <div className="panel" style={{ padding: 'var(--space-sm) var(--space-md)', marginBottom: 'var(--space-sm)' }}>
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <Search size={16} style={{ color: 'var(--text-muted)' }} />
                <input type="text" value={searchText}
                  onChange={e => setSearchText(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && loadCompanies(1)}
                  placeholder="Search by ticker or company name..."
                  style={{ flex: 1, padding: '8px 12px', background: 'var(--bg-secondary)', border: '1px solid var(--border-subtle)',
                           borderRadius: 4, color: 'var(--text-primary)', fontSize: 14 }} />
                {searchText && <button style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', fontSize: 16 }}
                  onClick={() => { setSearchText(''); setTimeout(() => loadCompanies(1), 0) }}>x</button>}
              </div>
            </div>

            <div className="panel" style={{ padding: 'var(--space-md)', marginBottom: 'var(--space-md)' }}>
              <div className="screener-filters">
                <div>
                  <span style={{ fontSize: 11, color: 'var(--text-muted)', fontWeight: 600, textTransform: 'uppercase', letterSpacing: 0.5 }}>Cap Size</span>
                  <div className="cap-checks">
                    {['NANO', 'MICRO', 'SMALL', 'MID'].map(c => (
                      <label key={c}>
                        <input type="checkbox" checked={caps[c]} onChange={() => setCaps(p => ({ ...p, [c]: !p[c] }))} />
                        <span className={`cap-badge ${c}`}>{c}</span>
                      </label>
                    ))}
                  </div>
                </div>
                <label>
                  Sector
                  <select value={selSector} onChange={e => { setSelSector(e.target.value); setSelIndustry('') }}>
                    <option value="">All Sectors</option>
                    {sectors.map(s => <option key={s} value={s}>{s}</option>)}
                  </select>
                </label>
                <label>
                  Industry
                  <select value={selIndustry} onChange={e => setSelIndustry(e.target.value)}>
                    <option value="">All Industries</option>
                    {filteredIndustries.map(i => <option key={i.industry} value={i.industry}>{i.industry} ({i.count})</option>)}
                  </select>
                </label>
                <label>
                  Min ROIC %
                  <input type="number" value={minRoic} onChange={e => setMinRoic(e.target.value)} placeholder="e.g. 10" style={{ width: 80 }} />
                </label>
                <label>
                  Max P/E
                  <input type="number" value={maxPe} onChange={e => setMaxPe(e.target.value)} placeholder="e.g. 20" style={{ width: 80 }} />
                </label>
                <label>
                  Min Stability
                  <input type="number" value={minStability} onChange={e => setMinStability(e.target.value)} min={1} max={10} placeholder="1-10" style={{ width: 80 }} />
                </label>
                <label>
                  Min ROIC-WACC %
                  <input type="number" value={minEpSpread} onChange={e => setMinEpSpread(e.target.value)} placeholder="e.g. 5" style={{ width: 80 }} />
                </label>
                <label>
                  Max MC/Pretax
                  <input type="number" value={maxMcPretax} onChange={e => setMaxMcPretax(e.target.value)} placeholder="e.g. 15" style={{ width: 80 }} />
                </label>
                <label style={{ flexDirection: 'row', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
                  <input type="checkbox" checked={gemsOnly} onChange={() => setGemsOnly(g => !g)} />
                  <Star size={14} style={{ color: '#f59e0b' }} /> Gems Only
                </label>
                <button className="btn btn-secondary" onClick={() => loadCompanies(1)} style={{ alignSelf: 'flex-end' }}>
                  Apply Filters
                </button>
              </div>
            </div>

            <div className="panel" style={{ padding: 0, overflow: 'auto' }}>
              <table className="data-grid" style={{ width: '100%', fontSize: 12 }}>
                <thead>
                  <tr>
                    {[
                      ['symbol', 'Ticker'], ['company_name', 'Company'], ['market_cap', 'Mkt Cap'],
                      ['last_price', 'Price'], ['pe_ratio', 'P/E'], ['cap_category', 'Cap'],
                      ['roic_current', 'ROIC'], ['wacc_estimated', 'WACC'],
                      ['ep_spread', 'ROIC-WACC'], ['roic_stability_score', 'Stab'],
                      ['free_cash_flow_yield', 'FCF Yld'], ['mc_to_pretax_income', 'MC/Pretax'],
                      ['gem_score', 'Gem'],
                      ['_export', ''],
                    ].map(([key, label]) => (
                      <th key={key} onClick={() => handleSort(key)}
                        style={{ cursor: 'pointer', whiteSpace: 'nowrap', padding: '8px 10px', userSelect: 'none' }}>
                        {label} {sortBy === key ? (sortOrder === 'desc' ? '▼' : '▲') : ''}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {loading ? (
                    <tr><td colSpan={14} style={{ textAlign: 'center', padding: 40 }}>Loading...</td></tr>
                  ) : companies.length === 0 ? (
                    <tr><td colSpan={14} style={{ textAlign: 'center', padding: 40, color: 'var(--text-muted)' }}>
                      No companies found. Run a scan to populate data.
                    </td></tr>
                  ) : companies.map(c => (
                    <tr key={c.symbol} onClick={() => openDetail(c.symbol)} style={{ cursor: 'pointer' }}>
                      <td style={{ fontWeight: 600, color: 'var(--accent-primary)' }}>{c.symbol}</td>
                      <td style={{ maxWidth: 180, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{c.company_name}</td>
                      <td>{fmtUsd(c.market_cap)}</td>
                      <td>{c.last_price != null ? '$' + Number(c.last_price).toFixed(2) : '—'}</td>
                      <td>{c.pe_ratio != null ? Number(c.pe_ratio).toFixed(1) : '—'}</td>
                      <td><span className={`cap-badge ${c.cap_category || ''}`}>{c.cap_category || '—'}</span></td>
                      <td style={{ color: c.roic_current > 0 ? 'var(--status-success)' : c.roic_current < 0 ? '#ef4444' : undefined }}>{fmtPct(c.roic_current)}</td>
                      <td>{fmtPct(c.wacc_estimated)}</td>
                      <td style={{ color: c.ep_spread > 0 ? 'var(--status-success)' : '#ef4444' }}>{fmtPct(c.ep_spread)}</td>
                      <td><StabilityBar score={c.roic_stability_score} /></td>
                      <td>{fmtPct(c.free_cash_flow_yield)}</td>
                      <td>{c.mc_to_pretax_income != null ? fmtNum(c.mc_to_pretax_income, 1) + 'x' : '—'}</td>
                      <td>
                        {c.gem_score != null ? (
                          <span style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                            {c.is_hidden_gem && <Star size={12} style={{ color: '#f59e0b' }} />}
                            {fmtNum(c.gem_score, 0)}
                          </span>
                        ) : '—'}
                      </td>
                      <td>
                        <button className="btn btn-secondary" style={{ padding: '2px 8px', fontSize: 11 }}
                          onClick={e => { e.stopPropagation(); exportExcel(c.symbol) }}
                          title="Export deep dive Excel">
                          <Download size={12} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 'var(--space-sm)', fontSize: 12, color: 'var(--text-muted)' }}>
              <span>{total.toLocaleString()} stocks {searchText || selSector || selIndustry || minRoic || maxPe ? '(filtered)' : 'total'}</span>
              <span>Click row for details | Use download button for Excel deep dive</span>
            </div>

            {total > perPage && (
              <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', gap: 8, marginTop: 'var(--space-md)' }}>
                <button className="btn btn-secondary" disabled={page <= 1} onClick={() => loadCompanies(page - 1)}>Prev</button>
                <span style={{ padding: '6px 12px', color: 'var(--text-secondary)', fontSize: 13 }}>
                  Page {page} of {Math.ceil(total / perPage)}
                </span>
                <button className="btn btn-secondary" disabled={page >= Math.ceil(total / perPage)} onClick={() => loadCompanies(page + 1)}>Next</button>
                <select value={perPage} onChange={e => { setPerPage(parseInt(e.target.value)); setPage(1) }}
                  style={{ marginLeft: 12, padding: '4px 8px', background: 'var(--bg-secondary)', border: '1px solid var(--border-subtle)', borderRadius: 4, color: 'var(--text-primary)', fontSize: 12 }}>
                  {[25, 50, 100, 200, 500].map(n => <option key={n} value={n}>{n} per page</option>)}
                </select>
              </div>
            )}

            {apiUsage && (
              <div style={{ marginTop: 'var(--space-sm)', fontSize: 11, color: 'var(--text-muted)', textAlign: 'right' }}>
                API: {apiUsage.calls_used_today}/{apiUsage.daily_limit} calls today
              </div>
            )}
          </div>
        )}

        {/* COMPANY DETAIL TAB */}
        {tab === 'detail' && (
          <div>
            {!detail ? (
              <div className="panel" style={{ padding: 'var(--space-xl)', textAlign: 'center', color: 'var(--text-muted)' }}>
                Select a company from the Screener to view details.
              </div>
            ) : (
              <>
                <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 'var(--space-md)' }}>
                  <button className="btn btn-secondary" onClick={() => setTab('screener')} style={{ padding: '4px 8px' }}>
                    <ChevronLeft size={16} />
                  </button>
                  <h2>{detail.company.symbol} — {detail.company.company_name}</h2>
                  <span className={`cap-badge ${detail.company.cap_category || ''}`}>{detail.company.cap_category}</span>
                  <span style={{ color: 'var(--text-muted)', fontSize: 13 }}>{detail.company.sector} / {detail.company.industry}</span>
                  <div style={{ marginLeft: 'auto' }}>
                    <button className="btn btn-secondary" onClick={() => exportExcel(detail.company.symbol)}>
                      <Download size={14} /> Export
                    </button>
                  </div>
                </div>

                <div className="metric-grid">
                  <div className="metric-card">
                    <div className="label">Market Cap</div>
                    <div className="value">{fmtUsd(detail.company.market_cap)}</div>
                    <div className="sub">Beta: {fmtNum(detail.company.beta)}</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">ROIC (Current)</div>
                    <div className="value" style={{ color: detail.metrics.roic_current > 0 ? 'var(--status-success)' : '#ef4444' }}>
                      {fmtPct(detail.metrics.roic_current)}
                    </div>
                    <div className="sub">5yr Avg: {fmtPct(detail.metrics.roic_5yr_avg)} | {detail.metrics.roic_vs_industry || '—'} industry</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">ROIC Stability</div>
                    <div className="value"><StabilityBar score={detail.metrics.roic_stability_score} /></div>
                    <div className="sub">StDev: {fmtPct(detail.metrics.roic_5yr_stdev)}</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">WACC</div>
                    <div className="value">{fmtPct(detail.metrics.wacc_estimated)}</div>
                    <div className="sub">CoE: {fmtPct(detail.metrics.cost_of_equity)} | CoD: {fmtPct(detail.metrics.cost_of_debt)}</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">Economic Profit</div>
                    <div className="value" style={{ color: detail.metrics.economic_profit > 0 ? 'var(--status-success)' : '#ef4444' }}>
                      {fmtUsd(detail.metrics.economic_profit)}
                    </div>
                    <div className="sub">EP Spread: {fmtPct(detail.metrics.ep_spread)}</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">Gem Score</div>
                    <div className="value" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      {detail.metrics.is_hidden_gem ? <Star size={18} style={{ color: '#f59e0b' }} /> : null}
                      {fmtNum(detail.metrics.gem_score, 0)}
                    </div>
                    <div className="sub">Rev CAGR: {fmtPct(detail.metrics.revenue_cagr_5yr)} | FCF Yield: {fmtPct(detail.metrics.free_cash_flow_yield)}</div>
                  </div>
                </div>

                {/* 200-Week MA Section */}
                {detail.ma_200w && detail.ma_200w.ma_200w && (
                  <div className="panel" style={{ padding: 'var(--space-md)', marginBottom: 'var(--space-md)' }}>
                    <h3 style={{ marginBottom: 'var(--space-sm)' }}>200-Week Moving Average</h3>
                    <div className="metric-grid">
                      <div className="metric-card">
                        <div className="label">200-Week MA</div>
                        <div className="value">{fmtUsd(detail.ma_200w.ma_200w)}</div>
                        <div className="sub" style={{ color: detail.ma_200w.ma_200w_pct_diff < 0 ? '#ef4444' : 'var(--status-success)' }}>
                          {fmtPct(detail.ma_200w.ma_200w_pct_diff)} vs MA
                        </div>
                      </div>
                      <div className="metric-card">
                        <div className="label">Std Dev (Weekly)</div>
                        <div className="value">{fmtUsd(detail.ma_200w.std_dev)}</div>
                      </div>
                      <div className="metric-card">
                        <div className="label">+1 SD / -1 SD</div>
                        <div className="value" style={{ fontSize: 16 }}>{fmtUsd(detail.ma_200w.upper_1sd)} / {fmtUsd(detail.ma_200w.lower_1sd)}</div>
                      </div>
                      <div className="metric-card">
                        <div className="label">+2 SD / -2 SD</div>
                        <div className="value" style={{ fontSize: 16 }}>{fmtUsd(detail.ma_200w.upper_2sd)} / {fmtUsd(detail.ma_200w.lower_2sd)}</div>
                      </div>
                    </div>
                  </div>
                )}

                {/* ROIC Trend Chart */}
                {detail.financials.length > 0 && (
                  <div className="panel" style={{ padding: 'var(--space-md)', marginBottom: 'var(--space-md)' }}>
                    <h3 style={{ marginBottom: 'var(--space-sm)' }}>ROIC Trend</h3>
                    <ResponsiveContainer width="100%" height={180}>
                      <LineChart data={detail.financials.map(f => ({
                        year: f.fiscal_year,
                        roic: f.operating_income && f.total_equity != null
                          ? ((f.operating_income * 0.79) / ((f.total_equity || 0) + (f.total_debt || 0) - (f.cash_and_equivalents || 0))) || 0
                          : null
                      }))}>
                        <XAxis dataKey="year" tick={{ fill: 'var(--text-muted)', fontSize: 11 }} />
                        <YAxis tickFormatter={v => (v * 100).toFixed(0) + '%'} tick={{ fill: 'var(--text-muted)', fontSize: 11 }} />
                        <Tooltip formatter={v => v != null ? (v * 100).toFixed(1) + '%' : '—'} />
                        <Line type="monotone" dataKey="roic" stroke="var(--accent-primary)" strokeWidth={2} dot={{ r: 3 }} />
                      </LineChart>
                    </ResponsiveContainer>
                  </div>
                )}

                {/* Financial Statement Tabs */}
                <div className="panel" style={{ padding: 'var(--space-md)' }}>
                  <div className="detail-tabs">
                    {['income', 'balance', 'cashflow', 'ownership'].map(t => (
                      <button key={t} className={detailTab === t ? 'active' : ''} onClick={() => setDetailTab(t)}>
                        {t === 'income' ? 'Income Statement' : t === 'balance' ? 'Balance Sheet' : t === 'cashflow' ? 'Cash Flow' : 'Ownership'}
                      </button>
                    ))}
                  </div>

                  <div style={{ overflowX: 'auto' }}>
                    <table className="data-grid" style={{ width: '100%', fontSize: 12 }}>
                      {detailTab === 'income' && (
                        <>
                          <thead><tr>
                            <th>Year</th><th>Revenue</th><th>COGS</th><th>Gross Profit</th>
                            <th>OpEx</th><th>Op Income</th><th>Net Income</th><th>EBITDA</th>
                          </tr></thead>
                          <tbody>
                            {detail.financials.map(f => (
                              <tr key={f.fiscal_year}>
                                <td>{f.fiscal_year}</td><td>{fmtUsd(f.revenue)}</td><td>{fmtUsd(f.cost_of_revenue)}</td>
                                <td>{fmtUsd(f.gross_profit)}</td><td>{fmtUsd(f.operating_expenses)}</td>
                                <td>{fmtUsd(f.operating_income)}</td><td>{fmtUsd(f.net_income)}</td><td>{fmtUsd(f.ebitda)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </>
                      )}
                      {detailTab === 'balance' && (
                        <>
                          <thead><tr>
                            <th>Year</th><th>Total Assets</th><th>Cash</th><th>Total Debt</th>
                            <th>Total Liabilities</th><th>Total Equity</th><th>Goodwill</th>
                          </tr></thead>
                          <tbody>
                            {detail.financials.map(f => (
                              <tr key={f.fiscal_year}>
                                <td>{f.fiscal_year}</td><td>{fmtUsd(f.total_assets)}</td><td>{fmtUsd(f.cash_and_equivalents)}</td>
                                <td>{fmtUsd(f.total_debt)}</td><td>{fmtUsd(f.total_liabilities)}</td>
                                <td>{fmtUsd(f.total_equity)}</td><td>{fmtUsd(f.goodwill)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </>
                      )}
                      {detailTab === 'cashflow' && (
                        <>
                          <thead><tr>
                            <th>Year</th><th>Operating CF</th><th>CapEx</th><th>Free CF</th>
                            <th>Dividends</th><th>Buybacks</th>
                          </tr></thead>
                          <tbody>
                            {detail.financials.map(f => (
                              <tr key={f.fiscal_year}>
                                <td>{f.fiscal_year}</td><td>{fmtUsd(f.operating_cash_flow)}</td>
                                <td>{fmtUsd(f.capital_expenditure)}</td><td>{fmtUsd(f.free_cash_flow)}</td>
                                <td>{fmtUsd(f.dividends_paid)}</td><td>{fmtUsd(f.share_repurchase)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </>
                      )}
                      {detailTab === 'ownership' && (
                        <>
                          <thead><tr>
                            <th>Year</th><th>Institutional %</th><th>Insider %</th><th>Shares Outstanding</th>
                          </tr></thead>
                          <tbody>
                            {detail.financials.map(f => (
                              <tr key={f.fiscal_year}>
                                <td>{f.fiscal_year}</td>
                                <td>{f.institutional_ownership_pct != null ? f.institutional_ownership_pct.toFixed(1) + '%' : '—'}</td>
                                <td>{f.insider_ownership_pct != null ? f.insider_ownership_pct.toFixed(1) + '%' : '—'}</td>
                                <td>{f.shares_outstanding ? (f.shares_outstanding / 1e6).toFixed(1) + 'M' : '—'}</td>
                              </tr>
                            ))}
                          </tbody>
                        </>
                      )}
                    </table>
                  </div>
                </div>
              </>
            )}
          </div>
        )}

        {/* HIDDEN GEMS TAB */}
        {tab === 'gems' && (
          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 'var(--space-md)' }}>
              <h2 style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Gem size={20} style={{ color: '#f59e0b' }} /> Hidden Gems
              </h2>
              <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>Click a row to view details, use row export buttons for Excel</span>
            </div>

            {gems.length > 0 && (
              <div className="metric-grid" style={{ marginBottom: 'var(--space-md)' }}>
                <div className="metric-card">
                  <div className="label">Gems Found</div>
                  <div className="value">{gems.length}</div>
                </div>
                <div className="metric-card">
                  <div className="label">Avg ROIC</div>
                  <div className="value">{fmtPct(gems.reduce((s, g) => s + (g.roic_current || 0), 0) / gems.length)}</div>
                </div>
                <div className="metric-card">
                  <div className="label">Avg Gem Score</div>
                  <div className="value">{fmtNum(gems.reduce((s, g) => s + (g.gem_score || 0), 0) / gems.length, 0)}</div>
                </div>
              </div>
            )}

            <div className="panel" style={{ padding: 0, overflow: 'auto' }}>
              <table className="data-grid" style={{ width: '100%', fontSize: 12 }}>
                <thead>
                  <tr>
                    <th>Symbol</th><th>Company</th><th>Sector</th><th>Industry</th>
                    <th>Mkt Cap</th><th>Cap</th><th>ROIC</th><th>Stability</th>
                    <th>EP Spread</th><th>Rev CAGR</th><th>FCF Yield</th><th>Gem Score</th><th>Export</th>
                  </tr>
                </thead>
                <tbody>
                  {gems.length === 0 ? (
                    <tr><td colSpan={13} style={{ textAlign: 'center', padding: 40, color: 'var(--text-muted)' }}>
                      No hidden gems found yet. Run a scan first.
                    </td></tr>
                  ) : gems.map(g => (
                    <tr key={g.symbol} onClick={() => openDetail(g.symbol)} style={{ cursor: 'pointer' }}>
                      <td style={{ fontWeight: 600, color: 'var(--accent-primary)' }}>{g.symbol}</td>
                      <td>{g.company_name}</td>
                      <td>{g.sector}</td><td>{g.industry}</td>
                      <td>{fmtUsd(g.market_cap)}</td>
                      <td><span className={`cap-badge ${g.cap_category || ''}`}>{g.cap_category}</span></td>
                      <td style={{ color: g.roic_current > 0 ? 'var(--status-success)' : '#ef4444' }}>{fmtPct(g.roic_current)}</td>
                      <td><StabilityBar score={g.roic_stability_score} /></td>
                      <td>{fmtPct(g.ep_spread)}</td>
                      <td>{fmtPct(g.revenue_cagr_5yr)}</td>
                      <td>{fmtPct(g.free_cash_flow_yield)}</td>
                      <td><Star size={12} style={{ color: '#f59e0b' }} /> {fmtNum(g.gem_score, 0)}</td>
                      <td>
                        <button className="btn btn-secondary" style={{ padding: '2px 8px', fontSize: 11 }}
                          onClick={e => { e.stopPropagation(); exportExcel(g.symbol) }}>
                          <Download size={12} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* BENCHMARKS TAB */}
        {tab === 'benchmarks' && (
          <div>
            <h2 style={{ marginBottom: 'var(--space-md)' }}>Industry Benchmarks</h2>
            <div className="panel" style={{ padding: 0, overflow: 'auto' }}>
              <table className="data-grid" style={{ width: '100%', fontSize: 12 }}>
                <thead>
                  <tr>
                    <th>Industry</th><th>Sector</th><th>Avg ROIC</th><th>Median ROIC</th>
                    <th>Avg Op Margin</th><th>Avg Rev Growth</th><th>Avg WACC</th><th>Companies</th>
                  </tr>
                </thead>
                <tbody>
                  {benchmarks.length === 0 ? (
                    <tr><td colSpan={8} style={{ textAlign: 'center', padding: 40, color: 'var(--text-muted)' }}>
                      No benchmarks computed yet. Run a scan first.
                    </td></tr>
                  ) : benchmarks.map(b => (
                    <tr key={b.industry}>
                      <td style={{ fontWeight: 500 }}>{b.industry}</td>
                      <td>{b.sector}</td>
                      <td>{fmtPct(b.avg_roic)}</td>
                      <td>{fmtPct(b.median_roic)}</td>
                      <td>{fmtPct(b.avg_operating_margin)}</td>
                      <td>{fmtPct(b.avg_revenue_growth)}</td>
                      <td>{fmtPct(b.avg_wacc)}</td>
                      <td>{b.company_count}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* API MONITOR TAB */}
        {tab === 'api-monitor' && (
          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 'var(--space-md)' }}>
              <h2 style={{ display: 'flex', alignItems: 'center', gap: 8 }}><Activity size={20} /> API Monitor</h2>
              <button className="btn btn-secondary" onClick={loadApiStatus}><RefreshCw size={14} /> Refresh</button>
            </div>

            {!apiStatus ? (
              <div className="panel" style={{ padding: 40, textAlign: 'center', color: 'var(--text-muted)' }}>Loading API status...</div>
            ) : (
              <>
                {/* Rate Limit Alert */}
                {apiStatus.rate_limit.is_limited && (
                  <div className="panel" style={{ padding: 'var(--space-md)', marginBottom: 'var(--space-md)', borderColor: '#f59e0b', background: '#f59e0b11' }}>
                    <span style={{ color: '#f59e0b', fontWeight: 700, fontSize: 14 }}>Rate Limited</span>
                    <p style={{ color: 'var(--text-secondary)', fontSize: 13, margin: '4px 0 0' }}>
                      Cooldown: {apiStatus.rate_limit.cooldown_seconds}s remaining. Auto-resumes when ready.
                    </p>
                  </div>
                )}

                {/* Source Cards */}
                <div className="metric-grid" style={{ marginBottom: 'var(--space-md)' }}>
                  {apiStatus.sources.map(src => (
                    <div className="metric-card" key={src.name}>
                      <div className="label">{src.name}</div>
                      <div className="value" style={{ fontSize: 18, display: 'flex', alignItems: 'center', gap: 8 }}>
                        <span style={{ width: 10, height: 10, borderRadius: '50%', background: src.status === 'active' ? '#34d399' : '#f59e0b' }} />
                        {src.status.toUpperCase()}
                      </div>
                      <div className="sub">{src.description}</div>
                      <div style={{ marginTop: 8, fontSize: 12, color: 'var(--text-secondary)' }}>
                        <div>Calls today: <strong>{src.calls_today}</strong></div>
                        <div>Limit: {src.daily_limit || 'None (soft throttle)'}</div>
                        <div>Rate: {src.rate_limit_type}</div>
                        {src.cooldown_seconds > 0 && <div style={{ color: '#f59e0b' }}>Cooldown: {src.cooldown_seconds}s</div>}
                      </div>
                      <div style={{ marginTop: 6, fontSize: 11, color: 'var(--text-muted)' }}>{src.rate_limit_note}</div>
                    </div>
                  ))}
                </div>

                {/* Coverage & Totals */}
                <div className="metric-grid" style={{ marginBottom: 'var(--space-md)' }}>
                  <div className="metric-card">
                    <div className="label">Data Coverage</div>
                    <div className="value">{apiStatus.coverage.pct_complete}%</div>
                    <div className="sub">{apiStatus.coverage.with_financials} / {apiStatus.coverage.total_companies} companies fetched</div>
                    <div className="api-meter" style={{ marginTop: 8 }}>
                      <div className="api-meter-fill" style={{ width: apiStatus.coverage.pct_complete + '%', background: apiStatus.coverage.pct_complete >= 80 ? '#34d399' : 'var(--accent-primary)' }} />
                    </div>
                    <div className="sub" style={{ marginTop: 4 }}>{apiStatus.coverage.with_metrics} with computed metrics</div>
                  </div>
                  <div className="metric-card">
                    <div className="label">Today's Activity</div>
                    <div className="value">{apiStatus.totals.calls_today}</div>
                    <div className="sub">total API calls today</div>
                    <div style={{ marginTop: 8, fontSize: 12 }}>
                      <span style={{ color: '#34d399' }}>{apiStatus.totals.success} OK</span>
                      {' / '}
                      <span style={{ color: '#ef4444' }}>{apiStatus.totals.errors} errors</span>
                      {apiStatus.totals.rate_limited > 0 && <>{' / '}<span style={{ color: '#f59e0b' }}>{apiStatus.totals.rate_limited} throttled</span></>}
                    </div>
                  </div>
                  <div className="metric-card">
                    <div className="label">Last Activity</div>
                    <div style={{ fontSize: 13, color: 'var(--text-secondary)', marginTop: 8 }}>
                      <div>Last scan: {apiStatus.last_scan || 'Never'}</div>
                      <div>Last fetch: {apiStatus.last_financial_fetch || 'Never'}</div>
                    </div>
                    {apiStatus.rate_limit.total_rate_limits_session > 0 && (
                      <div style={{ marginTop: 8, fontSize: 12, color: '#f59e0b' }}>
                        {apiStatus.rate_limit.total_rate_limits_session} rate limits hit this session
                      </div>
                    )}
                  </div>
                </div>

                {/* Hourly Usage Chart */}
                {apiStatus.hourly_data.length > 0 && (
                  <div className="panel" style={{ padding: 'var(--space-md)', marginBottom: 'var(--space-md)' }}>
                    <h3 style={{ marginBottom: 'var(--space-sm)' }}>API Calls by Hour (Last 24h)</h3>
                    <ResponsiveContainer width="100%" height={160}>
                      <BarChart data={apiStatus.hourly_data}>
                        <XAxis dataKey="hour" tick={{ fill: 'var(--text-muted)', fontSize: 11 }} />
                        <YAxis tick={{ fill: 'var(--text-muted)', fontSize: 11 }} />
                        <Tooltip />
                        <Bar dataKey="api_calls" fill="var(--accent-primary)" radius={[3, 3, 0, 0]} />
                      </BarChart>
                    </ResponsiveContainer>
                  </div>
                )}

                {/* Recent Errors */}
                {apiStatus.recent_errors.length > 0 && (
                  <div className="panel" style={{ padding: 'var(--space-md)' }}>
                    <h3 style={{ marginBottom: 'var(--space-sm)' }}>Recent Errors & Rate Limits</h3>
                    <table className="data-grid" style={{ width: '100%', fontSize: 12 }}>
                      <thead><tr><th>Time</th><th>Type</th><th>Symbol</th><th>Status</th><th>Error</th></tr></thead>
                      <tbody>
                        {apiStatus.recent_errors.map((e, i) => (
                          <tr key={i}>
                            <td style={{ whiteSpace: 'nowrap' }}>{e.time?.slice(11, 19) || '—'}</td>
                            <td>{e.type}</td>
                            <td style={{ fontWeight: 600 }}>{e.symbol || '—'}</td>
                            <td><span style={{ color: e.status === 'RATE_LIMITED' ? '#f59e0b' : '#ef4444' }}>{e.status}</span></td>
                            <td style={{ maxWidth: 300, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{e.error || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </>
            )}
          </div>
        )}

        {/* SETTINGS TAB */}
        {tab === 'settings' && (
          <div>
            <h2 style={{ marginBottom: 'var(--space-md)' }}>Screener Settings</h2>

            <div className="panel" style={{ padding: 'var(--space-lg)' }}>
              <div className="settings-form">
                <div style={{ padding: '12px', background: 'var(--bg-secondary)', borderRadius: 6, border: '1px solid var(--border-subtle)', marginBottom: 8 }}>
                  <span style={{ color: 'var(--status-success)', fontWeight: 600 }}>Data Source: yfinance + SEC EDGAR</span>
                  <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '4px 0 0' }}>
                    No API key needed. Unlimited calls. All US public companies covered.
                  </p>
                </div>

                <label>
                  Cache TTL (hours)
                  <select value={cacheTtl} onChange={e => setCacheTtl(parseInt(e.target.value))}>
                    {[12, 24, 48, 168].map(h => <option key={h} value={h}>{h === 168 ? '7 days' : h + 'h'}</option>)}
                  </select>
                </label>

                <label>
                  Risk-Free Rate (%)
                  <input type="number" value={riskFree} onChange={e => setRiskFree(parseFloat(e.target.value) || 0)} step={0.25} />
                  <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>10-year Treasury yield for WACC calculation</span>
                </label>

                <label>
                  Equity Risk Premium (%)
                  <input type="number" value={erp} onChange={e => setErp(parseFloat(e.target.value) || 0)} step={0.5} />
                  <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>Damodaran consensus ~5.5%</span>
                </label>

                <button className="btn btn-primary" onClick={saveSettings} style={{ alignSelf: 'flex-start' }}>
                  Save Settings
                </button>
              </div>

              {apiUsage && (
                <div style={{ marginTop: 'var(--space-lg)' }}>
                  <h3>API Usage Today</h3>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginTop: 8 }}>
                    <span style={{ fontSize: 24, fontWeight: 700 }}>{apiUsage.calls_used_today}</span>
                    <span style={{ color: 'var(--text-muted)' }}>/ {apiUsage.daily_limit}</span>
                  </div>
                  <div className="api-meter">
                    <div className="api-meter-fill" style={{
                      width: (apiUsage.calls_used_today / apiUsage.daily_limit * 100) + '%',
                      background: apiUsage.calls_used_today > 200 ? '#ef4444' : apiUsage.calls_used_today > 150 ? '#f59e0b' : 'var(--accent-primary)',
                    }} />
                  </div>
                  <p style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 4 }}>{apiUsage.remaining} calls remaining</p>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Scan overlay */}
        {scanning && (
          <div className="progress-overlay">
            <div className="progress-box panel" style={{ minWidth: 420 }}>
              <h3>Working...</h3>
              <p style={{ color: 'var(--text-secondary)', marginTop: 8, fontSize: 13 }}>{scanStatus}</p>
              <div className="api-meter" style={{ marginTop: 16 }}>
                <div className="api-meter-fill" style={{
                  width: scanStatus.includes('Done') ? '100%' : scanStatus.includes('Rate limited') ? '50%' : '80%',
                  background: scanStatus.includes('Rate limited') ? '#f59e0b' : scanStatus.includes('Done') ? '#34d399' : 'var(--accent-primary)',
                  transition: 'width 0.5s, background 0.5s',
                }} />
              </div>
              <p style={{ color: 'var(--text-muted)', marginTop: 8, fontSize: 11 }}>
                {scanStatus.includes('Rate limited') ? 'Will auto-resume when cooldown expires' : 'This may take a few minutes for large datasets'}
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
