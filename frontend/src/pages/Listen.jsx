/**
 * Listen — the web player's home, mirroring the Android app's "For You" screen.
 *
 * One call to GET /api/mobile/home (the same endpoint the app uses) gives:
 *   Smart Mixes · Jump back in · Recently added · Your playlists · Top artists
 * plus a search box (GET /api/mobile/search).  Cards open a detail page
 * (/listen/mix|album|playlist/:id); their ▶ button plays straight away.
 * Top artists start an instant artist radio.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Headphones, Search, Play, Loader2, X, RefreshCw } from 'lucide-react'
import { api } from '../lib/api.js'
import { usePlayer } from '../contexts/PlayerContext.jsx'
import Artwork from '../components/player/Artwork.jsx'
import TrackList from '../components/player/TrackList.jsx'

/** Fetch a collection's tracks: { kind: 'mix'|'album'|'playlist', id } */
export function tracksUrl(kind, id) {
  const e = encodeURIComponent(id)
  if (kind === 'mix') return `/api/mobile/mixes/${e}/tracks`
  if (kind === 'album') return `/api/mobile/albums/${e}/tracks`
  return `/api/mobile/playlists/${e}/tracks`
}

/** Context tag reported with plays (the taste model discounts JellyDJ-served mixes). */
export function contextFor(kind, id) {
  if (kind === 'mix') return `jellydj:mix:${id}`
  return kind === 'album' ? 'jellydj:album' : 'jellydj:playlist'
}

function Section({ title, children, right }) {
  return (
    <section className="mb-8">
      <div className="flex items-center mb-3">
        <h2 className="flex-1" style={{ fontSize: 18, fontWeight: 700, color: 'var(--text-primary)', margin: 0 }}>{title}</h2>
        {right}
      </div>
      {children}
    </section>
  )
}

function Row({ children }) {
  return <div className="flex gap-4 overflow-x-auto pb-2" style={{ scrollbarWidth: 'thin' }}>{children}</div>
}

function Card({ title, subtitle, art, urls, round, onOpen, onPlay, busy, width = 160 }) {
  return (
    <div className="group flex-shrink-0 cursor-pointer" style={{ width }} onClick={onOpen}>
      <div className="relative">
        <Artwork url={art} urls={urls} size={width} radius={round ? 0 : 12} round={round} icon={round ? 'user' : 'music'} />
        {onPlay && (
          <button onClick={e => { e.stopPropagation(); onPlay() }} aria-label={`Play ${title}`}
                  className="jdj-card-play absolute right-2 bottom-2 flex items-center justify-center rounded-full"
                  style={{ width: 44, height: 44, background: 'var(--accent)', color: 'var(--bg)', boxShadow: '0 6px 18px rgba(0,0,0,0.4)' }}>
            {busy ? <Loader2 size={18} className="animate-spin" /> : <Play size={18} fill="currentColor" style={{ marginLeft: 2 }} />}
          </button>
        )}
      </div>
      <div className="mt-2 truncate" style={{ fontSize: 14, fontWeight: 600, color: 'var(--text-primary)', textAlign: round ? 'center' : 'left' }}>{title}</div>
      {subtitle && (
        <div style={{ fontSize: 12, color: 'var(--text-secondary)', textAlign: round ? 'center' : 'left',
                      display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>
          {subtitle}
        </div>
      )}
    </div>
  )
}

function SearchBox() {
  const [q, setQ] = useState('')
  const [results, setResults] = useState(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const seq = useRef(0)

  useEffect(() => {
    const term = q.trim()
    if (!term) { setResults(null); setErr(null); return }
    const my = ++seq.current
    const id = setTimeout(async () => {
      setBusy(true)
      try {
        const r = await api.get(`/api/mobile/search?q=${encodeURIComponent(term)}&limit=50`)
        if (my === seq.current) { setResults(r.tracks || []); setErr(null) }
      } catch (e) {
        if (my === seq.current) setErr(e.message || 'Search failed')
      } finally {
        if (my === seq.current) setBusy(false)
      }
    }, 300)
    return () => clearTimeout(id)
  }, [q])

  return (
    <div className="mb-8">
      <div className="flex items-center gap-2 px-3 rounded-xl"
           style={{ height: 44, background: 'var(--bg-elevated)', border: '1px solid var(--border)', maxWidth: 560 }}>
        {busy ? <Loader2 size={16} className="animate-spin" style={{ color: 'var(--text-muted)' }} />
              : <Search size={16} style={{ color: 'var(--text-muted)' }} />}
        <input value={q} onChange={e => setQ(e.target.value)} placeholder="Search songs, artists, albums…"
               aria-label="Search your library"
               className="flex-1 bg-transparent outline-none text-sm" style={{ color: 'var(--text-primary)' }} />
        {q && <button onClick={() => setQ('')} aria-label="Clear search" style={{ color: 'var(--text-muted)' }}><X size={14} /></button>}
      </div>
      {err && <div className="mt-2 text-sm" style={{ color: 'var(--danger)' }}>{err}</div>}
      {results && (
        <div className="mt-3 card" style={{ padding: 8 }}>
          {results.length === 0
            ? <div className="p-3 text-sm" style={{ color: 'var(--text-secondary)' }}>No songs match “{q}”.</div>
            : <TrackList tracks={results} context="jellydj:search" />}
        </div>
      )}
    </div>
  )
}

export default function Listen() {
  const navigate = useNavigate()
  const player = usePlayer()
  const [home, setHome] = useState(null)
  const [error, setError] = useState(null)
  const [busyKey, setBusyKey] = useState(null)

  const load = useCallback(async () => {
    setError(null)
    try { setHome(await api.get('/api/mobile/home')) }
    catch (e) { setError(e.message || 'Could not load'); setHome({ mixes: [], recently_added: [], jump_back_in: [], top_artists: [], playlists: [] }) }
  }, [])
  useEffect(() => { load() }, [load])

  const playCollection = async (kind, id, opts = {}) => {
    setBusyKey(`${kind}:${id}`)
    try {
      const tracks = await api.get(tracksUrl(kind, id))
      player.playTracks(tracks, 0, contextFor(kind, id), opts)
    } catch (e) { setError(e.message || 'Could not start playback') }
    setBusyKey(null)
  }

  const playRadio = async artist => {
    setBusyKey(`radio:${artist}`)
    try { await player.startRadio({ artist }) }
    catch (e) { setError(e.message || 'Could not start radio') }
    setBusyKey(null)
  }

  const open = (kind, id, meta) => navigate(`/listen/${kind}/${encodeURIComponent(id)}`, { state: meta })

  return (
    <div style={{ maxWidth: 1300, margin: '0 auto' }}>
      <div className="flex items-center gap-3 mb-5">
        <Headphones size={24} style={{ color: 'var(--accent)' }} />
        <h1 className="flex-1" style={{ fontSize: 26, fontWeight: 800, color: 'var(--text-primary)', margin: 0 }}>Listen</h1>
        <button onClick={load} className="p-2 rounded-lg hover:bg-white/5" aria-label="Refresh" title="Refresh" style={{ color: 'var(--text-secondary)' }}>
          <RefreshCw size={16} />
        </button>
      </div>

      <SearchBox />

      {error && <div className="mb-4 text-sm" style={{ color: 'var(--danger)' }}>{error}</div>}
      {!home && <Loader2 size={22} className="animate-spin" style={{ color: 'var(--text-muted)' }} />}

      {home?.mixes?.length > 0 && (
        <Section title="Made for you">
          <Row>
            {home.mixes.map(m => (
              <Card key={m.key} title={m.title} subtitle={m.subtitle} urls={m.cover_urls}
                    onOpen={() => open('mix', m.key, { title: m.title, subtitle: m.subtitle, urls: m.cover_urls })}
                    onPlay={() => playCollection('mix', m.key)} busy={busyKey === `mix:${m.key}`} />
            ))}
          </Row>
        </Section>
      )}

      {home?.jump_back_in?.length > 0 && (
        <Section title="Jump back in">
          <Row>
            {home.jump_back_in.map(a => (
              <Card key={a.id} title={a.name} subtitle={a.artist} art={a.image_url} width={150}
                    onOpen={() => open('album', a.id, { title: a.name, subtitle: a.artist, art: a.image_url, year: a.year })}
                    onPlay={() => playCollection('album', a.id)} busy={busyKey === `album:${a.id}`} />
            ))}
          </Row>
        </Section>
      )}

      {home?.top_artists?.length > 0 && (
        <Section title="Your top artists" right={<span className="text-xs" style={{ color: 'var(--text-muted)' }}>Tap to start a radio</span>}>
          <Row>
            {home.top_artists.map(a => (
              <Card key={a.name} title={a.name} subtitle="Artist radio" art={a.image_url} round width={130}
                    onOpen={() => playRadio(a.name)} onPlay={() => playRadio(a.name)} busy={busyKey === `radio:${a.name}`} />
            ))}
          </Row>
        </Section>
      )}

      {home?.recently_added?.length > 0 && (
        <Section title="Recently added">
          <Row>
            {home.recently_added.map(a => (
              <Card key={a.id} title={a.name} subtitle={a.artist} art={a.image_url} width={150}
                    onOpen={() => open('album', a.id, { title: a.name, subtitle: a.artist, art: a.image_url, year: a.year })}
                    onPlay={() => playCollection('album', a.id)} busy={busyKey === `album:${a.id}`} />
            ))}
          </Row>
        </Section>
      )}

      {home?.playlists?.length > 0 && (
        <Section title="Your playlists">
          <Row>
            {home.playlists.map(pl => (
              <Card key={pl.id} title={pl.name} subtitle={`${pl.track_count} tracks`} art={pl.image_url} width={150}
                    onOpen={() => open('playlist', pl.id, { title: pl.name, subtitle: `${pl.track_count} tracks`, art: pl.image_url })}
                    onPlay={() => playCollection('playlist', pl.id)} busy={busyKey === `playlist:${pl.id}`} />
            ))}
          </Row>
        </Section>
      )}

      {home && !error && !home.mixes?.length && !home.recently_added?.length && !home.playlists?.length && (
        <div className="text-sm" style={{ color: 'var(--text-secondary)' }}>
          Nothing here yet. Once your library has been scanned and you've played a few songs, your mixes will appear here.
        </div>
      )}
    </div>
  )
}
