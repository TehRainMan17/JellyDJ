import { useState, useEffect, useCallback } from 'react'
import { Sparkles, RefreshCw, Loader2, Music2, ChevronDown, ChevronUp, Activity, Play } from 'lucide-react'
import { api } from '../lib/api.js'
import { useAuth } from '../contexts/AuthContext.jsx'
import { usePlayer } from '../contexts/PlayerContext.jsx'

// Smart Mixes — Taste Engine v2.
// Shows each person's auto-built mixes (Your Mix, Daily Mixes, Discover Weekly…)
// plus "echo chamber" health numbers so you can see whether variety is improving.

function Mosaic({ urls, size = 148 }) {
  const cell = size / 2
  const box = {
    width: size, height: size, borderRadius: 12, overflow: 'hidden', flexShrink: 0,
    background: 'linear-gradient(135deg, var(--accent-dim, #1d3b4a), var(--bg-overlay))',
    display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'center',
    border: '1px solid var(--border)',
  }
  if (!urls || urls.length === 0) {
    return <div style={box}><Music2 size={size * 0.3} style={{ color: 'var(--text-muted)' }} /></div>
  }
  if (urls.length < 4) {
    return <div style={box}><img src={urls[0]} alt="" style={{ width: '100%', height: '100%', objectFit: 'cover' }} /></div>
  }
  return (
    <div style={box}>
      {urls.slice(0, 4).map((u, i) => (
        <img key={i} src={u} alt="" style={{ width: cell, height: cell, objectFit: 'cover' }} />
      ))}
    </div>
  )
}

function Stat({ label, value, hint }) {
  return (
    <div style={{ padding: '12px 14px', borderRadius: 12, background: 'var(--bg-elevated)', border: '1px solid var(--border)', minWidth: 140 }}>
      <div style={{ fontSize: 11, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: 0.5 }}>{label}</div>
      <div style={{ fontSize: 22, fontWeight: 700, color: 'var(--text-primary)', marginTop: 2 }}>{value ?? '—'}</div>
      {hint && <div style={{ fontSize: 11, color: 'var(--text-secondary)', marginTop: 2 }}>{hint}</div>}
    </div>
  )
}

const pct = v => (v == null ? null : `${Math.round(v * 100)}%`)

function MixCard({ mix, userId }) {
  const [open, setOpen] = useState(false)
  const [tracks, setTracks] = useState(null)
  const [starting, setStarting] = useState(false)
  const player = usePlayer()
  // Only your own mixes are playable here (an admin viewing someone else's
  // mixes would otherwise skew that person's taste model with their plays).
  const canPlay = !!player && !userId

  const play = async e => {
    e.stopPropagation()
    setStarting(true)
    try {
      const t = await api.get(`/api/mobile/mixes/${encodeURIComponent(mix.key)}/tracks`)
      player.playTracks(t, 0, `jellydj:mix:${mix.key}`)
    } catch { /* surfaced by the player bar on stream errors */ }
    setStarting(false)
  }

  const toggle = async () => {
    const next = !open
    setOpen(next)
    if (next && !tracks) {
      const q = userId ? `?user_id=${encodeURIComponent(userId)}` : ''
      try {
        const d = await api.get(`/api/mixes/${mix.key}${q}`)
        setTracks(d.tracks || [])
      } catch { setTracks([]) }
    }
  }

  return (
    <div style={{ borderRadius: 16, background: 'var(--bg-surface, var(--bg-elevated))', border: '1px solid var(--border)', padding: 14 }}>
      <div style={{ display: 'flex', gap: 14, alignItems: 'center', cursor: 'pointer' }} onClick={toggle}>
        <Mosaic urls={mix.cover_urls} size={96} />
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 16, fontWeight: 700, color: 'var(--text-primary)' }}>{mix.title}</div>
          <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 2 }}>{mix.subtitle}</div>
          <div style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 6 }}>
            {mix.track_count} tracks
            {mix.generated_at && <> · refreshed {new Date(mix.generated_at + 'Z').toLocaleString()}</>}
          </div>
        </div>
        {canPlay && (
          <button onClick={play} aria-label={`Play ${mix.title}`} title="Play"
            style={{ width: 38, height: 38, borderRadius: '50%', border: 'none', background: 'var(--accent)', color: 'var(--bg)', display: 'flex', alignItems: 'center', justifyContent: 'center', cursor: 'pointer', flexShrink: 0 }}>
            {starting ? <Loader2 size={16} className="animate-spin" /> : <Play size={16} fill="currentColor" style={{ marginLeft: 2 }} />}
          </button>
        )}
        {open ? <ChevronUp size={18} style={{ color: 'var(--text-muted)' }} /> : <ChevronDown size={18} style={{ color: 'var(--text-muted)' }} />}
      </div>
      {open && (
        <div style={{ marginTop: 12, maxHeight: 360, overflowY: 'auto', borderTop: '1px solid var(--border)' }}>
          {!tracks && <div style={{ padding: 12 }}><Loader2 size={16} className="animate-spin" /></div>}
          {tracks && tracks.map((t, i) => (
            <div key={t.id + i} style={{ display: 'flex', gap: 10, padding: '7px 4px', borderBottom: '1px solid var(--border)', fontSize: 13 }}>
              <span style={{ width: 22, color: 'var(--text-muted)', textAlign: 'right' }}>{i + 1}</span>
              <span style={{ flex: 1, minWidth: 0, color: 'var(--text-primary)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{t.title}</span>
              <span style={{ flex: 1, minWidth: 0, color: 'var(--text-secondary)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{t.artist}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export default function Mixes() {
  const { user } = useAuth() || {}
  const isAdmin = !!user?.is_admin
  const [users, setUsers] = useState([])
  const [userId, setUserId] = useState('')
  const [mixes, setMixes] = useState(null)
  const [diag, setDiag] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  const q = userId ? `?user_id=${encodeURIComponent(userId)}` : ''

  const load = useCallback(async () => {
    setError(null)
    try {
      const [m, d] = await Promise.all([api.get(`/api/mixes${q}`), api.get(`/api/mixes/diagnostics${q}`)])
      setMixes(m); setDiag(d)
    } catch (e) { setError(e.message || 'Failed to load mixes'); setMixes([]) }
  }, [q])

  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (isAdmin) api.get('/api/insights/users').then(setUsers).catch(() => {})
  }, [isAdmin])

  const rebuild = async () => {
    setBusy(true)
    try {
      const sep = q ? '&' : '?'
      await api.post(`/api/mixes/refresh${q}${sep}force=true`)
      await load()
    } catch (e) { setError(e.message || 'Rebuild failed') }
    setBusy(false)
  }

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: '8px 4px 40px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap', marginBottom: 6 }}>
        <Sparkles size={22} style={{ color: 'var(--accent)' }} />
        <h1 style={{ fontSize: 24, fontWeight: 800, color: 'var(--text-primary)', margin: 0, flex: 1 }}>Smart Mixes</h1>
        {isAdmin && users.length > 0 && (
          <select value={userId} onChange={e => setUserId(e.target.value)}
            style={{ background: 'var(--bg-elevated)', color: 'var(--text-primary)', border: '1px solid var(--border)', borderRadius: 10, padding: '7px 10px', fontSize: 13 }}>
            <option value="">Me</option>
            {users.map(u => <option key={u.jellyfin_user_id} value={u.jellyfin_user_id}>{u.username}</option>)}
          </select>
        )}
        <button onClick={rebuild} disabled={busy}
          style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '8px 14px', borderRadius: 10, border: '1px solid var(--border-mid, var(--border))', background: 'var(--bg-elevated)', color: 'var(--text-primary)', fontSize: 13, cursor: 'pointer' }}>
          {busy ? <Loader2 size={14} className="animate-spin" /> : <RefreshCw size={14} />} Rebuild now
        </button>
      </div>
      <p style={{ fontSize: 13, color: 'var(--text-secondary)', marginTop: 0, marginBottom: 18 }}>
        Built automatically from what you actually finish, skip and favourite. Your Mix refreshes every few hours,
        Daily Mixes daily, Discover Weekly every Monday. They're also pushed to Jellyfin as playlists.
      </p>

      {error && <div style={{ color: 'var(--danger)', fontSize: 13, marginBottom: 12 }}>{error}</div>}

      {diag && (
        <div style={{ marginBottom: 22 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
            <Activity size={14} /> Variety &amp; discovery (last {diag.days} days)
          </div>
          <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
            <Stat label="Different tracks served" value={diag.surfaced_unique} hint={diag.repeat_ratio ? `${diag.repeat_ratio}× repeats each` : null} />
            <Stat label="Served → played" value={pct(diag.played_share)} />
            <Stat label="Skip rate on served" value={pct(diag.skip_rate_on_surfaced)} hint="lower is better" />
            <Stat label="New-to-you share" value={pct(diag.discovery_share)} />
            <Stat label="Discoveries finished" value={pct(diag.discovery_hit)} hint="new tracks played through" />
            {diag.model && <Stat label="Tracks you like" value={diag.model.liked_tracks} hint={`of ${diag.model.heard_tracks} heard`} />}
          </div>
        </div>
      )}

      {mixes === null && <Loader2 size={20} className="animate-spin" />}
      {mixes && mixes.length === 0 && !error && (
        <div style={{ color: 'var(--text-secondary)', fontSize: 14 }}>No mixes yet — hit <b>Rebuild now</b>, or wait a few minutes for the first automatic build.</div>
      )}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 12 }}>
        {mixes && mixes.map(m => <MixCard key={m.key} mix={m} userId={userId} />)}
      </div>
    </div>
  )
}
