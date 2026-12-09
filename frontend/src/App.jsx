import { useState, useEffect, useRef } from 'react'
import axios from 'axios'
import { motion, AnimatePresence } from 'framer-motion'
import {
  Plane,
  Menu,
  X,
  AlertTriangle,
  Wind,
  CloudRain,
  CloudSnow,
  Cloud,
  Clock,
  CheckCircle,
  XCircle,
  HelpCircle,
  ExternalLink,
  Map,
  Camera,
  Info,
  Navigation,
  Radio
} from 'lucide-react'
import './App.css'
import { HowItWorksPage } from './components/HowItWorksPage'
import { ResourcesPage } from './components/ResourcesPage'
import { MonthlyStatsPage } from './components/MonthlyStatsPage'
import { DatabaseViewerPage } from './components/DatabaseViewerPage'
import { AdminDashboardPage } from './components/AdminDashboardPage'
import { formatWeatherPlain, formatAirportFull, formatChanceLevel, formatMultiAirportWeather } from './utils/helpers'

const API_URL = import.meta.env.VITE_API_URL || (import.meta.env.PROD ? '/api' : 'http://localhost:8000/api')
const MotionDiv = motion.div

function App() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [activeView, setActiveView] = useState('flights') // flights, how-it-works, resources, database, admin
  const [flightTab, setFlightTab] = useState('future') // future, history (for flights view)
  const [filterDirection, setFilterDirection] = useState('all') // all, arrival, departure
  const [filterAirport, setFilterAirport] = useState('all') // all, SEA, BOI
  const [selectedRiskFlight, setSelectedRiskFlight] = useState(null)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)

  // Handle URL hash-based routing for deep linking
  useEffect(() => {
    const handleHashChange = () => {
      const hash = window.location.hash.slice(1) // Remove #
      if (['flights', 'monthly-stats', 'how-it-works', 'resources', 'database', 'admin'].includes(hash)) {
        setActiveView(hash)
      }
    }

    // Set initial view from URL
    handleHashChange()

    // Listen for hash changes
    window.addEventListener('hashchange', handleHashChange)
    return () => window.removeEventListener('hashchange', handleHashChange)
  }, [])

  // Update URL hash when activeView changes
  const navigateToView = (view) => {
    setActiveView(view)
    window.location.hash = view
    setMobileMenuOpen(false) // Close mobile menu on navigation
  }

  // Update document title and track pageview based on active view
  useEffect(() => {
    const titles = {
      'flights': 'Will I Fly PUW - Pullman Flight Tracker & Cancellation Predictions',
      'monthly-stats': 'Monthly Statistics - Pullman Airport Flight Delays & Cancellations',
      'how-it-works': 'How It Works - Pullman Airport Weather Prediction System',
      'resources': 'Resources - Pullman Moscow Regional Airport Flight Information'
    }
    const newTitle = titles[activeView] || titles['flights']
    document.title = newTitle

    // Track virtual pageview in Google Tag Manager
    if (window.dataLayer) {
      window.dataLayer.push({
        'event': 'virtualPageview',
        'pageUrl': `/${activeView}`,
        'pageTitle': newTitle
      })
    }
  }, [activeView])

  const fetchData = async () => {
    try {
      const res = await axios.get(`${API_URL}/dashboard`)
      setData(res.data)
    } catch (err) {
      console.error("Failed to fetch data", err)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    let lastFetchTime = 0
    const runFetch = () => {
      lastFetchTime = Date.now()
      fetchData()
    }

    runFetch()
    // Poll every 2 minutes, pausing when tab is hidden to avoid wasted requests
    const interval = setInterval(() => {
      if (document.visibilityState === 'visible') {
        runFetch()
      }
    }, 120000)

    const handleVisibility = () => {
      if (document.visibilityState === 'visible' && Date.now() - lastFetchTime > 120000) {
        runFetch()
      }
    }
    document.addEventListener('visibilitychange', handleVisibility)

    return () => {
      clearInterval(interval)
      document.removeEventListener('visibilitychange', handleVisibility)
    }
  }, [])

  if (loading) return <div className="loading">Loading Flight Data...</div>

  // Filter Logic
  const getFilteredFlights = (flights) => {
    if (!flights) return []
    return flights.filter(f => {
      // Direction Filter
      if (filterDirection !== 'all') {
        if (filterDirection === 'arrival' && f.type !== 'arrival') return false
        if (filterDirection === 'departure' && f.type !== 'departure') return false
      }
      // Airport Filter
      if (filterAirport !== 'all') {
        const route = f.type === 'arrival' ? f.origin : f.destination
        // Check if route contains the filter string (e.g. SEA in KSEA)
        if (!route.includes(filterAirport)) return false
      }
      return true
    })
  }

  const displayedFlights = flightTab === 'future'
    ? getFilteredFlights(data?.future)
    : getFilteredFlights(data?.historical)

  // Format last updated timestamp
  const formatLastUpdated = (timestamp) => {
    if (!timestamp) return 'Never'
    const date = new Date(timestamp)
    const now = new Date()
    const diffMs = now - date
    const diffMins = Math.floor(diffMs / 60000)

    if (diffMins < 1) return 'Just now'
    if (diffMins < 60) return `${diffMins} min ago`
    if (diffMins < 1440) return `${Math.floor(diffMins / 60)} hr ago`
    return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
  }

  return (
    <div className="app-container">
      <header>
        <div className="header-left">
          <h1>
            <Plane /> Will I Fly PUW
          </h1>
        </div>
        <button
          className="mobile-menu-toggle"
          onClick={() => setMobileMenuOpen(!mobileMenuOpen)}
          aria-label="Toggle menu"
        >
          {mobileMenuOpen ? <X size={24} /> : <Menu size={24} />}
        </button>
      </header>

      <div className="app-content">
        {/* Main Navigation Tabs */}
        <nav className={`nav-tabs ${mobileMenuOpen ? 'mobile-open' : ''}`}>
          <button
            className={`nav-tab ${activeView === 'flights' ? 'active' : ''}`}
            onClick={() => navigateToView('flights')}
          >
            Flights
          </button>
          <button
            className={`nav-tab ${activeView === 'monthly-stats' ? 'active' : ''}`}
            onClick={() => navigateToView('monthly-stats')}
          >
            Monthly Stats
          </button>
          <button
            className={`nav-tab ${activeView === 'how-it-works' ? 'active' : ''}`}
            onClick={() => navigateToView('how-it-works')}
          >
            How It Works
          </button>
          <button
            className={`nav-tab ${activeView === 'resources' ? 'active' : ''}`}
            onClick={() => navigateToView('resources')}
          >
            Resources
          </button>
        </nav>

        {/* Conditional View Rendering */}
        {activeView === 'how-it-works' ? (
          <HowItWorksPage historyRange={data?.history_range} />
        ) : activeView === 'resources' ? (
          <ResourcesPage />
        ) : activeView === 'monthly-stats' ? (
          <MonthlyStatsPage />
        ) : activeView === 'database' ? (
          <DatabaseViewerPage />
        ) : activeView === 'admin' ? (
          <AdminDashboardPage />
        ) : (
          <>
            {/* Flights View */}
            {/* Summary Stats & Weather */}
            <div className="stats-grid">
              {data?.stats && <SummaryStats stats={data.stats} />}
            </div>

            {data?.weather_forecast && (
              <div style={{ marginBottom: '16px' }}>
                <WeatherWidget forecast={data.weather_forecast} />
              </div>
            )}

            {/* FAA Status for Connection Airports */}
            <div style={{ marginBottom: '16px' }}>
              <div style={{
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                marginBottom: '8px',
                fontSize: '0.85rem',
                color: 'var(--text-secondary)'
              }}>
                <Info size={14} />
                <span>FAA status for connecting airports (SEA, BOI) - updated every 30 minutes</span>
              </div>
              <div className="faa-ticker" style={{
                display: 'flex',
                alignItems: 'center',
                gap: '16px',
                padding: '12px 16px',
                background: 'var(--bg-primary)',
                border: '1px solid var(--border-default)',
                borderRadius: 'var(--radius-md)'
              }}>
                <FAAStatus airport="SEA" status={data?.faa_status?.SEA} />
                <FAAStatus airport="BOI" status={data?.faa_status?.BOI} />
              </div>
            </div>

            {/* Live Radar Inbound / Active Aircraft Banner (adsb.fi) */}
            {data?.live_aircraft && data.live_aircraft.length > 0 && (
              <LiveRadarBanner aircraft={data.live_aircraft} />
            )}

            {/* Live Aviation Weather Briefing (METAR/TAF + Runway + Trend + PIREPs) */}
            {data?.aviation_briefing && Object.keys(data.aviation_briefing).length > 0 && (
              <AviationBriefingBar
                briefing={data.aviation_briefing}
                trend={data?.puw_trend}
                pireps={data?.pirep_summary}
              />
            )}

            {/* 24-Hour PUW Aviation Timeline with Pinned Flights */}
            {data?.hourly_timeline && data.hourly_timeline.length > 0 && (
              <HourlyTimeline timeline={data.hourly_timeline} />
            )}

            {/* Backup Airport Options (GEG / LWS) & Road/Cam Quick Links */}
            {data?.alternate_airports && Object.keys(data.alternate_airports).length > 0 && (
              <AlternateAirportsPanel alternates={data.alternate_airports} />
            )}

            {/* Filters */}
            <div className="filters">
              <div className="filter-group">
                <button
                  className={`filter-btn ${filterDirection === 'all' ? 'active' : ''}`}
                  onClick={() => setFilterDirection('all')}
                >All</button>
                <button
                  className={`filter-btn ${filterDirection === 'arrival' ? 'active' : ''}`}
                  onClick={() => setFilterDirection('arrival')}
                >Arrivals</button>
                <button
                  className={`filter-btn ${filterDirection === 'departure' ? 'active' : ''}`}
                  onClick={() => setFilterDirection('departure')}
                >Departures</button>
              </div>
              <div className="filter-divider" style={{ width: '1px', height: '24px', background: 'var(--border-default)' }}></div>
              <div className="filter-group">
                <button
                  className={`filter-btn ${filterAirport === 'all' ? 'active' : ''}`}
                  onClick={() => setFilterAirport('all')}
                >All Airports</button>
                <button
                  className={`filter-btn ${filterAirport === 'SEA' ? 'active' : ''}`}
                  onClick={() => setFilterAirport('SEA')}
                >Seattle</button>
                <button
                  className={`filter-btn ${filterAirport === 'BOI' ? 'active' : ''}`}
                  onClick={() => setFilterAirport('BOI')}
                >Boise</button>
              </div>
            </div>

            {/* Flight Data Freshness Info */}
            {data?.data_freshness && (
              <div style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                padding: '12px 16px',
                background: 'var(--bg-secondary)',
                border: '1px solid var(--border-default)',
                borderRadius: 'var(--radius-md)',
                marginBottom: '16px',
                fontSize: '0.9rem'
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                  <Clock size={16} style={{ color: 'var(--text-secondary)' }} />
                  <div>
                    <div style={{ fontWeight: 600, marginBottom: '2px' }}>
                      Flight data last updated: {formatLastUpdated(data.last_updated)}
                    </div>
                    <div style={{ fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
                      Weather data: {data.data_freshness.weather_data_age_minutes < 1 ? 'Just now' : `${data.data_freshness.weather_data_age_minutes}m ago`}
                    </div>
                  </div>
                </div>
                {data.data_freshness.is_stale && (
                  <div style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '6px',
                    color: '#f97316',
                    fontSize: '0.85rem'
                  }}>
                    <AlertTriangle size={14} />
                    <span>Data may be stale</span>
                  </div>
                )}
              </div>
            )}

            {/* Flight Tabs (Upcoming vs History) */}
            <div className="tabs" style={{ display: 'flex', gap: '8px', marginBottom: '16px', borderBottom: '1px solid var(--border-default)', paddingBottom: '0' }}>
              <div
                className={`tab ${flightTab === 'future' ? 'active' : ''}`}
                onClick={() => setFlightTab('future')}
              >
                Upcoming Flights
              </div>
              <div
                className={`tab ${flightTab === 'historical' ? 'active' : ''}`}
                onClick={() => setFlightTab('historical')}
              >
                Recent History
              </div>
            </div>

            {/* Flight List */}
            <div className="flight-list">
              <AnimatePresence mode='wait'>
                <FlightTable
                  key={flightTab}
                  flights={displayedFlights}
                  isFuture={flightTab === 'future'}
                  onRiskClick={setSelectedRiskFlight}
                />
              </AnimatePresence>
            </div>

            {/* Risk Details Modal */}
            {selectedRiskFlight && (
              <RiskDetailsModal
                flight={selectedRiskFlight}
                onClose={() => setSelectedRiskFlight(null)}
              />
            )}
          </>
        )}
      </div>

      {/* Footer */}
      <footer style={{
        marginTop: '48px',
        padding: '24px 16px',
        borderTop: '1px solid var(--border-default)',
        textAlign: 'center',
        color: 'var(--text-secondary)',
        fontSize: '0.9rem'
      }}>
        <div style={{ marginBottom: '12px' }}>
          <a
            href="mailto:info@williflypuw.com"
            style={{
              color: 'var(--blue)',
              textDecoration: 'none',
              fontWeight: 500
            }}
          >
            info@williflypuw.com
          </a>
        </div>
        <div style={{ fontSize: '0.85rem' }}>
          <a
            href="https://github.com/AndrewHoehn/will-i-fly-puw"
            target="_blank"
            rel="noreferrer"
            style={{
              color: 'var(--text-secondary)',
              textDecoration: 'none',
              marginRight: '16px'
            }}
          >
            GitHub
          </a>
          <span style={{ marginRight: '16px' }}>•</span>
          <span>Made with data from NOAA Aviation Weather, Open-Meteo, FAA, AeroDataBox &amp; BTS</span>
        </div>
      </footer>
    </div>
  )
}

const LiveRadarBanner = ({ aircraft }) => {
  if (!aircraft || aircraft.length === 0) return null
  return (
    <div className="live-radar-banner">
      <div className="radar-header">
        <Radio size={15} className="radar-pulse-icon" />
        <span>Live Radar Near PUW</span>
      </div>
      <div className="radar-list">
        {aircraft.map((ac) => (
          <div key={ac.flight_id} className={`radar-chip ${ac.alert ? 'has-alert' : ''}`}>
            <strong>{ac.flight_number}</strong>
            <span className="radar-route">{ac.route}</span>
            <span className="radar-telemetry">
              {ac.distance_nm != null ? `${ac.distance_nm} nm ${ac.compass_dir || ''}` : ''}
              {ac.altitude_ft != null ? ` · ${ac.altitude_ft.toLocaleString()} ft` : ''}
              {ac.ground_speed_kt != null ? ` · ${ac.ground_speed_kt} kt` : ''}
              {ac.phase ? ` · ${ac.phase}` : ''}
              {ac.eta_minutes != null ? ` · ETA ~${ac.eta_minutes}m` : ''}
            </span>
            {ac.alert && <span className="radar-alert-tag">⚠ {ac.alert}</span>}
          </div>
        ))}
      </div>
    </div>
  )
}

const AviationBriefingBar = ({ briefing, trend, pireps }) => {
  const order = ['KPUW', 'KSEA', 'KBOI'].filter((c) => briefing[c])
  if (order.length === 0) return null

  const activeRunway = trend?.active_runway
  const trendDeteriorating = trend?.visibility_trend === 'deteriorating' || trend?.ceiling_trend === 'lowering' || trend?.fog_risk
  const hasPirepHazard = pireps && (pireps.max_icing === 'moderate' || pireps.max_icing === 'severe' || pireps.max_turbulence === 'moderate' || pireps.max_turbulence === 'severe' || pireps.poor_braking)

  return (
    <div className="aviation-briefing-wrapper">
      <div className="aviation-briefing-bar">
        {order.map((code) => {
          const b = briefing[code]
          const cat = (b.flight_category || 'UNKNOWN').toUpperCase()
          const shortCode = code.startsWith('K') ? code.slice(1) : code
          const parts = []
          if (b.temperature_f != null) parts.push(`${Math.round(b.temperature_f)}°F`)
          if (b.visibility_miles != null) parts.push(`${b.visibility_miles}mi`)
          if (b.ceiling_ft != null) parts.push(`Ceil ${b.ceiling_ft}ft`)
          if (b.wind_speed_knots != null) {
            parts.push(
              b.wind_gust_knots
                ? `${Math.round(b.wind_speed_knots)}G${Math.round(b.wind_gust_knots)}kt`
                : `${Math.round(b.wind_speed_knots)}kt`
            )
          }
          return (
            <div key={code} className="briefing-chip" title={b.raw_metar || b.raw_taf || ''}>
              <span className="briefing-airport">{shortCode}</span>
              {b.flight_category && (
                <span className={`flt-cat-pill flt-${cat.toLowerCase()}`}>{cat}</span>
              )}
              <span className="briefing-details">{parts.join(' · ')}</span>
            </div>
          )
        })}
      </div>

      <div className="aviation-meta-row">
        {activeRunway && (
          <span
            className={`meta-pill ${activeRunway.runway === '23' ? 'warn' : ''}`}
            title={`Minimums: ${activeRunway.min_ceiling_ft} ft / ${activeRunway.min_vis_mi} mi`}
          >
            <Navigation size={12} />
            PUW RWY {activeRunway.runway} ({activeRunway.approach})
          </span>
        )}
        {trend?.summary && (
          <span className={`meta-pill ${trendDeteriorating ? 'warn' : ''}`}>
            3h Trend: {trend.summary}
          </span>
        )}
        {hasPirepHazard && (
          <span className="meta-pill danger" title={pireps.hazards?.[0]?.raw || ''}>
            <AlertTriangle size={12} />
            PIREP: {pireps.summary}
          </span>
        )}
        <a
          href="https://weathercams.faa.gov"
          target="_blank"
          rel="noreferrer"
          className="meta-pill link"
          title="View live 4-direction FAA WeatherCams at KPUW"
        >
          <Camera size={12} />
          PUW FAA Cams <ExternalLink size={11} />
        </a>
      </div>
    </div>
  )
}

const HourlyTimeline = ({ timeline }) => {
  if (!timeline || timeline.length === 0) return null
  return (
    <div className="hourly-timeline-section">
      <div className="section-mini-header">
        <span>Next 24h at PUW (Ceiling, Visibility &amp; Scheduled Flights)</span>
      </div>
      <div className="hourly-timeline">
        {timeline.map((slot) => {
          const cat = (slot.flight_category || 'VFR').toUpperCase()
          const hasFlights = slot.flights && slot.flights.length > 0
          return (
            <div key={slot.time_iso} className={`timeline-slot ${hasFlights ? 'has-flight' : ''}`}>
              <div className="tl-top">
                <span className="tl-hour">{slot.hour_label}</span>
                <span className="tl-day">{slot.day_label}</span>
              </div>
              {slot.flight_category && (
                <span className={`flt-cat-pill flt-${cat.toLowerCase()}`}>{cat}</span>
              )}
              <div className="tl-metrics">
                {slot.ceiling_ft != null ? `${slot.ceiling_ft}ft` : 'Clr'} · {slot.visibility_miles != null ? `${slot.visibility_miles}mi` : '--'}
              </div>
              <div className="tl-sub">
                {slot.temperature_f != null ? `${slot.temperature_f}°` : '--'} · {slot.wind_gust_knots || slot.wind_speed_knots || 0}kt
              </div>
              {hasFlights && (
                <div className="tl-flights">
                  {slot.flights.map((f, idx) => (
                    <span key={idx} className="tl-flight-tag" title={`${f.number} ${f.route} (${f.local_time})`}>
                      ✈ {f.number}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

const AlternateAirportsPanel = ({ alternates }) => {
  const [expanded, setExpanded] = useState(false)
  const codes = ['KGEG', 'KLWS'].filter((c) => alternates[c])
  if (codes.length === 0) return null

  return (
    <div className="alternate-panel">
      <div className="alternate-header">
        <div className="alternate-title">
          <Map size={15} />
          <span>Backup Airport Weather (Spokane GEG &amp; Lewiston LWS)</span>
        </div>
        <div className="alternate-actions">
          <a
            href="https://wsdot.com/Travel/Real-time/Map/"
            target="_blank"
            rel="noreferrer"
            className="alt-link-btn"
          >
            US-195 Roads <ExternalLink size={11} />
          </a>
          <button
            type="button"
            className="alt-toggle-btn"
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? 'Hide details' : 'Compare'}
          </button>
        </div>
      </div>

      {!expanded ? (
        <div className="alternate-compact-row">
          {codes.map((code) => {
            const a = alternates[code]
            const cat = (a.flight_category || 'UNKNOWN').toUpperCase()
            const shortCode = code.slice(1)
            return (
              <div key={code} className="alt-compact-chip">
                <strong>{shortCode}</strong>
                <span className="alt-drive">~{a.drive_minutes}m drive</span>
                {a.flight_category && <span className={`flt-cat-pill flt-${cat.toLowerCase()}`}>{cat}</span>}
                <span className="alt-note">{a.comparison_note}</span>
              </div>
            )
          })}
        </div>
      ) : (
        <div className="alternate-airports-grid">
          {codes.map((code) => {
            const a = alternates[code]
            const cat = (a.flight_category || 'UNKNOWN').toUpperCase()
            return (
              <div key={code} className="alt-card">
                <div className="alt-card-top">
                  <div>
                    <strong>{code.slice(1)} — {a.airport_name}</strong>
                    <div className="alt-drive">~{a.drive_minutes} min drive ({a.distance_miles} mi)</div>
                  </div>
                  {a.flight_category && <span className={`flt-cat-pill flt-${cat.toLowerCase()}`}>{cat}</span>}
                </div>
                <div className="alt-metrics">
                  {a.temperature_f != null ? `${Math.round(a.temperature_f)}°F` : '--'}
                  {a.visibility_miles != null ? ` · Vis ${a.visibility_miles}mi` : ''}
                  {a.ceiling_ft != null ? ` · Ceil ${a.ceiling_ft}ft` : ''}
                  {a.wind_speed_knots != null ? ` · Wind ${Math.round(a.wind_speed_knots)}kt` : ''}
                </div>
                <div className="alt-note">{a.comparison_note}</div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

const WeatherWidget = ({ forecast }) => {
  if (!forecast || forecast.length === 0) return null
  return (
    <div className="weather-widget">
      {forecast.map((day, i) => (
        <div key={i} className="weather-day">
          <div className="w-day">{day.day}</div>
          <div className="w-icon">
            {day.desc.includes('Snow') ? <CloudSnow size={20} color="#60a5fa" /> :
              day.desc.includes('Rain') ? <CloudRain size={20} color="#60a5fa" /> :
                <Cloud size={20} color="#94a3b8" />}
          </div>
          <div className="w-temp">{day.temp ? Math.round(day.temp) : '--'}°</div>
        </div>
      ))}
    </div>
  )
}


const formatAirport = (code) => {
  if (!code) return ''
  // If 4 letters and starts with K, remove K (e.g. KSEA -> SEA)
  if (code.length === 4 && code.startsWith('K')) {
    return code.substring(1)
  }
  return code
}

const SummaryStats = ({ stats }) => {
  const { reliability_today, reliability_7_days, reliability_30_days, weather_risk_future } = stats

  // Reliability Color (Today)
  const cancelled = reliability_today.cancelled
  const relColor = cancelled > 0 ? 'var(--status-red)' : 'var(--status-green)'
  const relBg = cancelled > 0 ? 'rgba(239, 68, 68, 0.1)' : 'rgba(34, 197, 94, 0.1)'

  // 7-Day Stats
  const cancelled7 = reliability_7_days.cancelled
  const total7 = reliability_7_days.total
  const rate7 = reliability_7_days.rate
  const rate7Color = rate7 > 10 ? 'var(--status-red)' : (rate7 > 5 ? 'var(--status-orange)' : 'var(--status-green)')
  const rate7Bg = rate7 > 10 ? 'rgba(239, 68, 68, 0.1)' : (rate7 > 5 ? 'rgba(249, 115, 22, 0.1)' : 'rgba(34, 197, 94, 0.1)')

  // 30-Day Rate Color
  const rate = reliability_30_days.rate
  const rateColor = rate > 10 ? 'var(--status-red)' : (rate > 5 ? 'var(--status-orange)' : 'var(--status-green)')
  const rateBg = rate > 10 ? 'rgba(239, 68, 68, 0.1)' : (rate > 5 ? 'rgba(249, 115, 22, 0.1)' : 'rgba(34, 197, 94, 0.1)')

  // Risk Color
  const risks = weather_risk_future.at_risk
  const riskColor = risks > 0 ? 'var(--status-orange)' : 'var(--status-green)'
  const riskBg = risks > 0 ? 'rgba(249, 115, 22, 0.1)' : 'rgba(34, 197, 94, 0.1)'

  return (
    <div className="summary-stats">
      <div className="stat-card" style={{ borderColor: relColor, background: relBg }}>
        <div className="stat-title">Today</div>
        <div className="stat-value" style={{ color: relColor }}>
          {cancelled} / {reliability_today.total}
        </div>
        <div className="stat-desc">Cancelled</div>
      </div>

      <div className="stat-card" style={{ borderColor: rate7Color, background: rate7Bg }}>
        <div className="stat-title">Last 7 Days</div>
        <div className="stat-value" style={{ color: rate7Color }}>
          {cancelled7} / {total7}
        </div>
        <div className="stat-desc">Cancelled</div>
      </div>

      <div className="stat-card" style={{ borderColor: rateColor, background: rateBg }}>
        <div className="stat-title">30-Day Rate</div>
        <div className="stat-value" style={{ color: rateColor }}>
          {rate.toFixed(1)}%
        </div>
        <div className="stat-desc">Cancellation Rate</div>
      </div>

      <div className="stat-card" style={{ borderColor: riskColor, background: riskBg }}>
        <div className="stat-title">Forecast Risk</div>
        <div className="stat-value" style={{ color: riskColor }}>
          {risks} / {weather_risk_future.total}
        </div>
        <div className="stat-desc">Flights at Risk</div>
      </div>
    </div>
  )
}

const FAAStatus = ({ airport, status }) => {
  if (!status) return null

  let color = '#22c55e' // green
  let icon = <CheckCircle size={16} />

  if (status.status === 'Ground Stop') {
    color = '#ef4444'
    icon = <XCircle size={16} />
  } else if (status.status !== 'Normal') {
    color = '#f97316'
    icon = <AlertTriangle size={16} />
  }

  return (
    <div className="faa-item" style={{ color }}>
      <strong>{formatAirport(airport)}</strong>
      {icon}
      <span>{status.status}</span>
    </div>
  )
}

const DataFreshnessIndicator = ({ freshness }) => {
  if (!freshness) return null

  const { flight_data_age_minutes, weather_data_age_minutes, is_stale } = freshness

  const formatAge = (minutes) => {
    if (minutes < 1) return 'Just now'
    if (minutes < 60) return `${minutes}m ago`
    const hours = Math.floor(minutes / 60)
    return `${hours}h ago`
  }

  const flightAge = formatAge(flight_data_age_minutes)
  const weatherAge = formatAge(weather_data_age_minutes)

  const color = is_stale ? '#f97316' : '#22c55e'
  const icon = is_stale ? <AlertTriangle size={16} /> : <CheckCircle size={16} />

  return (
    <div
      className="data-freshness"
      style={{
        marginLeft: 'auto',
        fontSize: '0.8rem',
        color: color,
        display: 'flex',
        alignItems: 'center',
        gap: '6px'
      }}
      title={`Flights: ${flightAge} | Weather: ${weatherAge}`}
    >
      {icon}
      <span>
        Data: {flightAge}
        {is_stale && ' (Stale)'}
      </span>
    </div>
  )
}

const FlightTable = ({ flights, isFuture, onRiskClick }) => {
  if (flights.length === 0) {
    return <div className="loading">No flights found.</div>
  }

  // Group by day
  const groups = flights.reduce((acc, flight) => {
    const dateObj = new Date(flight.scheduled_time)
    const dateKey = dateObj.toLocaleDateString('en-US', {
      weekday: 'short',
      month: 'short',
      day: 'numeric'
    })

    if (!acc[dateKey]) acc[dateKey] = []
    acc[dateKey].push(flight)
    return acc
  }, {})

  return (
    <MotionDiv
      initial={{ opacity: 0, y: 10 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -10 }}
    >
      {Object.entries(groups).map(([date, dayFlights]) => (
        <div key={date} style={{ marginBottom: '32px' }}>
          <div className="date-header">{date}</div>
          <div className="flight-table-container">
            <table className="flight-table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Flight</th>
                  <th>Route</th>
                  <th>Aircraft</th>
                  <th>Status</th>
                  <th>Weather</th>
                  <th style={{ lineHeight: '1.2' }}>Cancel<br/>Chance</th>
                  <th>Prediction</th>
                  {!isFuture && <th>Accuracy</th>}
                </tr>
              </thead>
              <tbody>
                {dayFlights.map((flight) => (
                  <FlightRow
                    key={flight.id}
                    flight={flight}
                    isFuture={isFuture}
                    onRiskClick={onRiskClick}
                  />
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </MotionDiv>
  )
}

const FlightRow = ({ flight, isFuture, onRiskClick }) => {
  const isArrival = flight.type === 'arrival'

  const status = flight.status.toUpperCase()
  let statusClass = 'status-gray'

  if (['LANDED', 'ARRIVED', 'SCHEDULED', 'EXPECTED', 'ACTIVE', 'DEPARTED', 'EN ROUTE'].includes(status)) {
    statusClass = 'status-green'
  } else if (['CANCELLED', 'CANCELED'].includes(status)) {
    statusClass = 'status-red'
  } else if (['DELAYED', 'UNKNOWN', 'UNCONFIRMED', 'CANCELEDUNCERTAIN', 'CANCELLEDUNCERTAIN'].includes(status)) {
    statusClass = 'status-orange'
  }

  // Determine risk border class for upcoming flights
  let riskBorderClass = ''
  if (isFuture && flight.risk_score) {
    const score = flight.risk_score.score
    if (score >= 70) riskBorderClass = 'risk-border-high'
    else if (score >= 40) riskBorderClass = 'risk-border-medium'
  }

  // Aircraft Display
  let aircraftDisplay = flight.aircraft_reg || '--'
  if (!flight.aircraft_reg || flight.aircraft_reg === 'Unknown') {
    aircraftDisplay = "TBA"
  }

  // FlightAware tracking link
  let flightIdent = flight.number.replace(/\s/g, '')
  if (flightIdent.startsWith('AS')) {
    flightIdent = flightIdent.replace('AS', 'ASA')
  } else if (flightIdent.startsWith('DL')) {
    flightIdent = flightIdent.replace('DL', 'DAL')
  } else if (flightIdent.startsWith('UA')) {
    flightIdent = flightIdent.replace('UA', 'UAL')
  }
  const trackUrl = `https://flightaware.com/live/flight/${flightIdent}`

  return (
    <tr className={`flight-row ${statusClass} ${riskBorderClass}`}>
      {/* Time */}
      <td className="time-cell">
        <div className="time-main">{flight.local_time_str}</div>
        {!isFuture && flight.actual_time && (
          <div className="time-sub">
            {new Date(flight.actual_time).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true })}
          </div>
        )}
      </td>

      {/* Flight Number */}
      <td className="flight-cell">
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
          <span className="flight-number">{flight.number}</span>
          <a href={trackUrl} target="_blank" rel="noreferrer" className="track-link" title="Track on FlightAware">
            <ExternalLink size={12} />
          </a>
        </div>
      </td>

      {/* Route */}
      <td className="route-cell">
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
          {isArrival ? <Plane size={14} style={{ transform: 'rotate(90deg)' }} /> : <Plane size={14} style={{ transform: 'rotate(-45deg)' }} />}
          <span>
            {isArrival
              ? `${formatAirport(flight.origin)} → PUW`
              : `PUW → ${formatAirport(flight.destination)}`
            }
          </span>
        </div>
      </td>

      {/* Aircraft */}
      <td className="aircraft-cell">
        <div>{aircraftDisplay}</div>
        {flight.aircraft_model && (
          <div className="aircraft-model">{flight.aircraft_model}</div>
        )}
      </td>

      {/* Status */}
      <td className="status-cell">
        <span
          className={`status-badge ${statusClass}`}
          title={status === 'UNCONFIRMED' || status.includes('UNCERTAIN') ? 'Flight tracking signal lost; outcome unconfirmed' : undefined}
        >
          {flight.status}
        </span>
        {isFuture && flight.inbound_alert && (
          <div style={{ fontSize: '0.75rem', color: '#ef4444', marginTop: '4px', fontWeight: 600 }}>
            ⚠ {flight.inbound_alert}
          </div>
        )}
      </td>

      {/* Weather */}
      <td className="weather-cell">
        {(() => {
          const multiWeather = formatMultiAirportWeather(flight)

          if (multiWeather) {
            // Multi-airport weather display
            return (
              <div style={{
                display: 'flex',
                flexDirection: 'column',
                gap: '2px',
                fontSize: '0.85rem',
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace'
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                  <span style={{ fontWeight: 500, color: 'var(--text-secondary)', width: '35px', textAlign: 'left' }}>PUW</span>
                  <span style={{
                    color: multiWeather.puw.concerning ? '#ef4444' : 'var(--text-primary)',
                    fontWeight: multiWeather.puw.concerning ? 600 : 400
                  }}>
                    {multiWeather.puw.display}
                  </span>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                  <span style={{ fontWeight: 500, color: 'var(--text-secondary)', width: '35px', textAlign: 'left' }}>
                    {multiWeather.other.label}
                  </span>
                  <span style={{
                    color: multiWeather.other.concerning ? '#ef4444' : 'var(--text-primary)',
                    fontWeight: multiWeather.other.concerning ? 600 : 400
                  }}>
                    {multiWeather.other.display}
                  </span>
                </div>
              </div>
            )
          } else if (flight.weather) {
            // Fallback to single airport weather
            return (
              <div className="weather-summary">
                {formatWeatherPlain(flight.weather)}
              </div>
            )
          } else {
            return <span style={{ color: '#64748b' }}>--</span>
          }
        })()}
      </td>

      {/* Cancellation Chance % */}
      <td className="chance-pct-cell" onClick={() => flight.risk_score && onRiskClick(flight)} style={{ cursor: flight.risk_score ? 'pointer' : 'default' }} title={flight.risk_score ? "Click for details" : ""}>
        {flight.risk_score ? (
          <span className="chance-pct">{Math.round(flight.risk_score.score)}%</span>
        ) : (
          <span style={{ color: '#64748b' }}>--</span>
        )}
      </td>

      {/* Prediction Level */}
      <td className="prediction-cell">
        {flight.risk_score ? (
          <span className={`prediction-badge ${flight.risk_score.risk_level.toLowerCase()}`}>
            {formatChanceLevel(flight.risk_score.score).text}
          </span>
        ) : (
          <span style={{ color: '#64748b' }}>--</span>
        )}
      </td>

      {/* Accuracy (Historical only) */}
      {!isFuture && (
        <td className="accuracy-cell">
          {flight.prediction_grade && (
            <span className={`grade-badge-compact ${flight.prediction_grade.toLowerCase().replace(/\s/g, '-')}`}>
              {flight.prediction_grade === "Nailed It" && "🎯 Correct"}
              {flight.prediction_grade === "Smooth" && "✅ Correct"}
              {flight.prediction_grade === "Miss" && "🤥 Missed"}
              {flight.prediction_grade === "False Alarm" && "😅 Missed"}
              {flight.prediction_grade === "Neutral" && "Neutral"}
            </span>
          )}
        </td>
      )}
    </tr>
  )
}

const FlightCard = ({ flight, isFuture, onRiskClick }) => {
  const status = flight.status.toUpperCase()
  let statusClass = 'badge-gray'
  let borderClass = 'status-gray'

  if (['LANDED', 'ARRIVED', 'SCHEDULED', 'EXPECTED', 'ACTIVE', 'DEPARTED', 'EN ROUTE'].includes(status)) {
    statusClass = 'badge-green'
    borderClass = 'status-green'
  } else if (['CANCELLED', 'CANCELED'].includes(status)) {
    statusClass = 'badge-red'
    borderClass = 'status-red'
  } else if (['DELAYED', 'UNKNOWN', 'UNCONFIRMED', 'CANCELEDUNCERTAIN', 'CANCELLEDUNCERTAIN'].includes(status)) {
    statusClass = 'badge-orange'
    borderClass = 'status-orange'
  }

  const isArrival = flight.type === 'arrival'

  // Aircraft Display Logic
  let aircraftDisplay = flight.aircraft_reg || '--'
  let aircraftClass = ''
  if (!flight.aircraft_reg || flight.aircraft_reg === 'Unknown') {
    aircraftDisplay = "To Be Assigned"
    aircraftClass = 'text-gray-500 italic'
  }

  // Tracking URL (FlightAware)
  // Format: https://flightaware.com/live/flight/ASA2054
  // We need to map IATA (AS) to ICAO (ASA)
  let flightIdent = flight.number.replace(/\s/g, '')
  if (flightIdent.startsWith('AS')) {
    flightIdent = flightIdent.replace('AS', 'ASA')
  } else if (flightIdent.startsWith('DL')) {
    flightIdent = flightIdent.replace('DL', 'DAL')
  } else if (flightIdent.startsWith('UA')) {
    flightIdent = flightIdent.replace('UA', 'UAL')
  }

  const trackUrl = `https://flightaware.com/live/flight/${flightIdent}`

  return (
    <div className={`flight-card ${borderClass}`}>
      {/* Time Column */}
      <div className="time-col">
        <div className="time-main">{flight.local_time_str}</div>
        <div className="time-sub">
          {isFuture ? "Sched" : (flight.actual_time ? "Act: " + new Date(flight.actual_time).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true }) : "Sched")}
        </div>
      </div>

      {/* Info Column */}
      <div className="info-col">
        <div className="flight-number-row">
          <div className="flight-number">{flight.airline} {flight.number}</div>
          <a href={trackUrl} target="_blank" rel="noreferrer" className="track-link" title="Track on FlightAware">
            <ExternalLink size={12} />
          </a>
        </div>
        <div className="route">
          {isArrival ? <Plane size={14} style={{ transform: 'rotate(90deg)' }} /> : <Plane size={14} style={{ transform: 'rotate(-45deg)' }} />}
          {isArrival ? `${formatAirportFull(flight.origin)} → Pullman` : `Pullman → ${formatAirportFull(flight.destination)}`}
        </div>
        <div className="details">
          <span className={aircraftClass}>{aircraftDisplay}</span>
          {flight.aircraft_model && <span>• {flight.aircraft_model}</span>}
        </div>
      </div>

      {/* Status Column */}
      <div className="status-col">
        <div className={`status-badge ${statusClass}`}>
          {flight.status}
        </div>

        {/* Prediction Grade Badge (Historical Only) */}
        {!isFuture && flight.prediction_grade && (
          <div className={`grade-badge ${flight.prediction_grade.toLowerCase().replace(/\s/g, '-')}`}>
            {flight.prediction_grade === "Nailed It" && (
              <>🎯 Correct <span className="grade-detail">(High chance → Cancelled)</span></>
            )}
            {flight.prediction_grade === "Smooth" && (
              <>✅ Correct <span className="grade-detail">(Low chance → Landed)</span></>
            )}
            {flight.prediction_grade === "Miss" && (
              <>🤥 Missed <span className="grade-detail">(Low chance → Cancelled)</span></>
            )}
            {flight.prediction_grade === "False Alarm" && (
              <>😅 Missed <span className="grade-detail">(High chance → Landed)</span></>
            )}
            {flight.prediction_grade === "Neutral" && "Neutral"}
          </div>
        )}

        {(() => {
          const multiWeather = formatMultiAirportWeather(flight)

          if (multiWeather) {
            // Multi-airport weather display
            return (
              <div style={{
                fontSize: '0.85rem',
                marginTop: '4px',
                display: 'flex',
                flexDirection: 'column',
                gap: '2px',
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace'
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                  <span style={{ fontWeight: 500, color: 'var(--text-secondary)', width: '35px', textAlign: 'left' }}>PUW</span>
                  <span style={{
                    color: multiWeather.puw.concerning ? '#ef4444' : 'var(--text-secondary)',
                    fontWeight: multiWeather.puw.concerning ? 600 : 400
                  }}>
                    {multiWeather.puw.display}
                  </span>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                  <span style={{ fontWeight: 500, color: 'var(--text-secondary)', width: '35px', textAlign: 'left' }}>
                    {multiWeather.other.label}
                  </span>
                  <span style={{
                    color: multiWeather.other.concerning ? '#ef4444' : 'var(--text-secondary)',
                    fontWeight: multiWeather.other.concerning ? 600 : 400
                  }}>
                    {multiWeather.other.display}
                  </span>
                </div>
              </div>
            )
          } else if (flight.weather) {
            return (
              <div style={{ fontSize: '0.875rem', color: 'var(--text-secondary)', marginTop: '4px' }}>
                {formatWeatherPlain(flight.weather)}
              </div>
            )
          }
          return null
        })()}
        {/* Cancellation Chance */}
        {flight.risk_score && (
          <div
            className={`risk-badge ${flight.risk_score.risk_level.toLowerCase()}`}
            title="Click for details"
            onClick={() => onRiskClick(flight)}
            style={{ cursor: 'pointer', marginTop: '6px' }}
          >
            <div className={`risk-dot ${flight.risk_score.risk_level.toLowerCase()}`}></div>
            <span>
              {Math.round(flight.risk_score.score)}% chance • {formatChanceLevel(flight.risk_score.score).text}
            </span>
          </div>
        )}
      </div>

      {/* Alerts Row */}
      {(flight.inbound_alert || (flight.weather && flight.weather.is_adverse)) && (
        <div className="alert-row">
          {flight.inbound_alert && (
            <div className="alert-item alert-red">
              <AlertTriangle size={14} />
              {flight.inbound_alert}
            </div>
          )}
          {flight.weather && flight.weather.is_adverse && (
            <div className="alert-item alert-orange">
              <AlertTriangle size={14} />
              Weather Risk
            </div>
          )}
        </div>
      )}
    </div>
  )
}

const Scorecard = ({ flights }) => {
  const [showLegend, setShowLegend] = useState(false)

  if (!flights || flights.length === 0) return null

  // Calculate Stats
  let nailed = 0
  let smooth = 0
  let miss = 0
  let falseAlarm = 0
  let totalGraded = 0

  flights.forEach(f => {
    if (f.prediction_grade) {
      totalGraded++
      if (f.prediction_grade === "Nailed It") nailed++
      else if (f.prediction_grade === "Smooth") smooth++
      else if (f.prediction_grade === "Miss") miss++
      else if (f.prediction_grade === "False Alarm") falseAlarm++
    }
  })

  if (totalGraded === 0) return null

  return (
    <div className="scorecard-container">
      <div className="scorecard-header">
        <h3>Prediction Accuracy</h3>
        <button className="legend-toggle" onClick={() => setShowLegend(!showLegend)}>
          {showLegend ? "Hide" : "Show details"}
        </button>
      </div>

      {showLegend && (
        <div className="scorecard-legend">
          <div className="legend-item">
            <span className="emoji">🎯</span> <strong>Correct:</strong> High chance prediction, flight cancelled
          </div>
          <div className="legend-item">
            <span className="emoji">✅</span> <strong>Correct:</strong> Low chance prediction, flight landed
          </div>
          <div className="legend-item">
            <span className="emoji">😅</span> <strong>Missed:</strong> High chance prediction, but flight landed
          </div>
          <div className="legend-item">
            <span className="emoji">🤥</span> <strong>Missed:</strong> Low chance prediction, but flight cancelled
          </div>
        </div>
      )}

      <div className="scorecard-grid">
        <div className="score-item">
          <div className="score-emoji">🎯</div>
          <div className="score-val">{nailed}</div>
          <div className="score-label">Correct</div>
        </div>
        <div className="score-item">
          <div className="score-emoji">✅</div>
          <div className="score-val">{smooth}</div>
          <div className="score-label">Correct</div>
        </div>
        <div className="score-item">
          <div className="score-emoji">😅</div>
          <div className="score-val">{falseAlarm}</div>
          <div className="score-label">Missed</div>
        </div>
        <div className="score-item">
          <div className="score-emoji">🤥</div>
          <div className="score-val">{miss}</div>
          <div className="score-label">Missed</div>
        </div>
      </div>
    </div>
  )
}

const RiskDetailsModal = ({ flight, onClose }) => {
  const dialogRef = useRef(null)
  const pressedOutsideRef = useRef(false)
  const { risk_score, multi_airport_weather } = flight

  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    if (!dialog.open) {
      dialog.showModal()
    }

    const handleClose = () => {
      onClose()
    }
    dialog.addEventListener('close', handleClose)

    // Light-dismiss fallback for browsers lacking <dialog closedby="any"> (e.g. Safari)
    const isOutside = (e) => {
      const r = dialog.getBoundingClientRect()
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
    }
    const onPointerDown = (e) => {
      pressedOutsideRef.current = isOutside(e)
    }
    const onPointerUp = (e) => {
      if (pressedOutsideRef.current && isOutside(e)) {
        dialog.close()
      }
      pressedOutsideRef.current = false
    }

    if (!('closedBy' in HTMLDialogElement.prototype)) {
      dialog.addEventListener('pointerdown', onPointerDown)
      dialog.addEventListener('pointerup', onPointerUp)
    }

    return () => {
      dialog.removeEventListener('close', handleClose)
      dialog.removeEventListener('pointerdown', onPointerDown)
      dialog.removeEventListener('pointerup', onPointerUp)
    }
  }, [onClose])

  if (!risk_score) return null

  const breakdown = risk_score.breakdown || {
    seasonal_baseline: 0,
    weather_score: 0,
    history_adjustment: 0,
    final_score: risk_score.score
  }

  const detailedFactors = risk_score.detailed_factors || []

  // Helper to format weather description including ceiling, gusts, and flight category
  const formatWeather = (weather) => {
    if (!weather) return 'No data'
    const parts = []
    if (weather.flight_category) parts.push(weather.flight_category)
    if (weather.temperature_f != null) parts.push(`${Math.round(weather.temperature_f)}°F`)
    if (weather.visibility_miles != null) parts.push(`Vis: ${Number(weather.visibility_miles).toFixed(1)}mi`)
    if (weather.ceiling_ft != null) parts.push(`Ceil: ${weather.ceiling_ft}ft`)
    if (weather.wind_speed_knots != null) {
      const gustStr = weather.wind_gust_knots ? ` (G${Math.round(weather.wind_gust_knots)})` : ''
      parts.push(`Wind: ${Math.round(weather.wind_speed_knots)}${gustStr}kn`)
    }
    if (weather.conditions) parts.push(weather.conditions)
    return parts.length > 0 ? parts.join(' · ') : 'No data'
  }

  // Helper to determine if weather is concerning
  const isWeatherConcerning = (weather) => {
    if (!weather) return false
    const effWind = weather.wind_gust_knots || weather.wind_speed_knots
    return (weather.visibility_miles != null && weather.visibility_miles < 3) ||
           (weather.ceiling_ft != null && weather.ceiling_ft < 1000) ||
           (effWind != null && effWind > 25)
  }

  return (
    <dialog
      ref={dialogRef}
      className="risk-dialog modal-content"
      aria-labelledby="risk-dialog-title"
      closedby="any"
    >
      <div className="modal-header">
        <h1 id="risk-dialog-title" style={{ margin: 0, fontSize: '1.35rem', color: '#fff' }}>
          Cancellation Chance: {flight.airline} {flight.number}
        </h1>
        <button
          type="button"
          className="close-btn"
          onClick={() => dialogRef.current?.close()}
          aria-label="Close modal"
          autofocus
        >
          <XCircle size={24} />
        </button>
      </div>
      <div className="modal-body">
        <div style={{ display: 'flex', justifyContent: 'center', marginBottom: '20px' }}>
          <div className={`risk-badge large ${risk_score.risk_level.toLowerCase()}`} style={{ fontSize: '1.5rem', padding: '10px 20px' }}>
            {Math.round(risk_score.score)}% chance of cancellation
          </div>
        </div>
        <div style={{ textAlign: 'center', marginBottom: '20px', fontSize: '1.1rem', fontWeight: 600 }}>
          {formatChanceLevel(risk_score.score).text}
        </div>

        {/* Multi-Airport Weather Display */}
        {multi_airport_weather && Object.keys(multi_airport_weather).length > 0 && (
          <div style={{ marginBottom: '24px' }}>
            <h2 style={{ fontSize: '1rem', marginBottom: '12px', color: 'var(--text-primary)' }}>Weather Conditions</h2>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {Object.entries(multi_airport_weather).map(([code, weather]) => {
                const isConcerning = isWeatherConcerning(weather)
                return (
                  <div key={code} style={{
                    padding: '12px',
                    borderRadius: '8px',
                    backgroundColor: isConcerning ? 'rgba(239, 68, 68, 0.1)' : 'var(--bg-secondary)',
                    border: isConcerning ? '1px solid rgba(239, 68, 68, 0.3)' : '1px solid var(--border-default)',
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center'
                  }}>
                    <div>
                      <div style={{ fontWeight: 600, marginBottom: '4px', display: 'flex', alignItems: 'center', gap: '8px' }}>
                        <span>{code} {weather.airport_name && `(${weather.airport_name})`}</span>
                        {weather.source && (
                          <span style={{ fontSize: '0.72rem', padding: '1px 6px', borderRadius: '4px', background: 'rgba(148,163,184,0.15)', color: 'var(--text-secondary)' }}>
                            {weather.source}
                          </span>
                        )}
                      </div>
                      <div style={{ fontSize: '0.9rem', color: 'var(--text-secondary)' }}>
                        {formatWeather(weather)}
                      </div>
                    </div>
                    {isConcerning && (
                      <span style={{ color: '#ef4444', fontSize: '1.2rem' }}>⚠️</span>
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        )}

        <div className="breakdown-table">
          <div className="breakdown-row">
            <span>Seasonal Baseline</span>
            <span>+{breakdown.seasonal_baseline}%</span>
          </div>
          {breakdown.puw_weather_score !== undefined && breakdown.puw_weather_score !== 0 && (
            <div className="breakdown-row">
              <span>PUW Weather</span>
              <span>+{breakdown.puw_weather_score}%</span>
            </div>
          )}
          {breakdown.origin_weather_score !== undefined && breakdown.origin_weather_score !== 0 && (
            <div className="breakdown-row">
              <span>Origin Weather ({flight.origin})</span>
              <span>+{breakdown.origin_weather_score.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.dest_weather_score !== undefined && breakdown.dest_weather_score !== 0 && (
            <div className="breakdown-row">
              <span>Destination Weather ({flight.destination})</span>
              <span>+{breakdown.dest_weather_score.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.inbound_impact !== undefined && breakdown.inbound_impact !== 0 && (
            <div className="breakdown-row highlight">
              <span>Inbound Aircraft Impact</span>
              <span>+{breakdown.inbound_impact.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.trend_impact !== undefined && breakdown.trend_impact !== 0 && (
            <div className="breakdown-row highlight">
              <span>3-Hour Weather Trend</span>
              <span>+{breakdown.trend_impact.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.pirep_impact !== undefined && breakdown.pirep_impact !== 0 && (
            <div className="breakdown-row highlight">
              <span>Pilot Reports (PIREPs)</span>
              <span>+{breakdown.pirep_impact.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.weather_score !== undefined && breakdown.weather_score !== 0 && (
            <div className="breakdown-row">
              <span>Weather Factors</span>
              <span>+{breakdown.weather_score}%</span>
            </div>
          )}
          {breakdown.history_adjustment !== undefined && breakdown.history_adjustment !== 0 && (
            <div className="breakdown-row highlight">
              <span>Historical Adjustment</span>
              <span>{breakdown.history_adjustment > 0 ? '+' : ''}{breakdown.history_adjustment.toFixed(1)}%</span>
            </div>
          )}
          {breakdown.calibration_adjustment !== undefined && Math.abs(breakdown.calibration_adjustment) >= 0.1 && (
            <div className="breakdown-row">
              <span>Historical Calibration</span>
              <span>{breakdown.calibration_adjustment > 0 ? '+' : ''}{breakdown.calibration_adjustment.toFixed(1)}%</span>
            </div>
          )}
          <div className="breakdown-total">
            <span>Cancellation Chance</span>
            <span>{Math.round(risk_score.score)}%</span>
          </div>
        </div>

        <div className="factors-list">
          <h3>Contributing Factors</h3>
          {detailedFactors.length > 0 ? (
            <div className="detailed-factors">
              {detailedFactors.map((f, i) => (
                <div key={i} className={`factor-card ${f.category.toLowerCase()}`}>
                  <div className="factor-header">
                    <span className="factor-cat">{f.category}</span>
                  </div>
                  <div className="factor-desc">{f.description}</div>
                  {f.category.startsWith('Hist') && f.details && (
                    <div className="factor-stats">
                      <div className="stat-pill">
                        <span className="label">Found:</span> {f.details.total_flights} flights
                      </div>
                      <div className="stat-pill highlight">
                        <span className="label">Result:</span> {f.details.cancellation_rate}% Cancelled
                      </div>
                    </div>
                  )}
                </div>
              ))}
            </div>
          ) : (
            risk_score.factors.length > 0 ? (
              <ul>
                {risk_score.factors.map((f, i) => (
                  <li key={i}>{f}</li>
                ))}
              </ul>
            ) : (
              <p style={{ color: '#64748b', fontStyle: 'italic' }}>No significant risk factors detected.</p>
            )
          )}
        </div>
      </div>
    </dialog>
  )
}

export default App
