/**
 * ListenDetail — track list for one mix, album or playlist, with Play / Shuffle.
 *
 * Route: /listen/:kind/:id   (kind = mix | album | playlist)
 * Title/artwork arrive via router state when you click a card on Listen; on a
 * direct visit they're derived from the tracks instead.
 */
import { useEffect, useState } from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { ArrowLeft, Play, Shuffle, Loader2 } from 'lucide-react'
import { api } from '../lib/api.js'
import { usePlayer } from '../contexts/PlayerContext.jsx'
import { formatTotal } from '../lib/playerQueue.js'
import Artwork from '../components/player/Artwork.jsx'
import TrackList from '../components/player/TrackList.jsx'
import { contextFor, tracksUrl } from './Listen.jsx'

const KIND_LABEL = { mix: 'Smart Mix', album: 'Album', playlist: 'Playlist' }

export default function ListenDetail() {
  const { kind, id } = useParams()
  const { state: meta } = useLocation()
  const navigate = useNavigate()
  const player = usePlayer()
  const [tracks, setTracks] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    let alive = true
    setTracks(null); setError(null)
    api.get(tracksUrl(kind, id))
      .then(t => { if (alive) setTracks(t) })
      .catch(e => { if (alive) { setError(e.message || 'Could not load tracks'); setTracks([]) } })
    return () => { alive = false }
  }, [kind, id])

  const first = tracks?.[0]
  const title = meta?.title || (kind === 'album' ? first?.album : null) || KIND_LABEL[kind] || 'Tracks'
  const subtitle = meta?.subtitle || (kind === 'album' ? first?.artist : '')
  const context = contextFor(kind, id)

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto' }}>
      <button onClick={() => navigate(-1)} className="flex items-center gap-1.5 mb-4 text-sm hover:underline" style={{ color: 'var(--text-secondary)' }}>
        <ArrowLeft size={14} /> Back
      </button>

      <div className="flex flex-col sm:flex-row gap-5 sm:items-end mb-6">
        <Artwork url={meta?.art || (kind === 'album' ? first?.image_url : null)} urls={meta?.urls} size={180} radius={14} />
        <div className="min-w-0">
          <div className="text-xs uppercase tracking-wide" style={{ color: 'var(--text-muted)' }}>{KIND_LABEL[kind]}</div>
          <h1 style={{ fontSize: 30, fontWeight: 800, color: 'var(--text-primary)', margin: '4px 0' }}>{title}</h1>
          {subtitle && <div style={{ fontSize: 14, color: 'var(--text-secondary)' }}>{subtitle}{meta?.year ? ` · ${meta.year}` : ''}</div>}
          {tracks?.length > 0 && (
            <div className="mt-1" style={{ fontSize: 12, color: 'var(--text-muted)' }}>{tracks.length} tracks · {formatTotal(tracks)}</div>
          )}
          <div className="flex gap-2 mt-4">
            <button className="btn btn-primary flex items-center gap-2" disabled={!tracks?.length}
                    onClick={() => player.playTracks(tracks, 0, context, { shuffle: false })}>
              <Play size={15} fill="currentColor" /> Play
            </button>
            <button className="btn btn-secondary flex items-center gap-2" disabled={!tracks?.length}
                    onClick={() => player.playTracks(tracks, 0, context, { shuffle: true })}>
              <Shuffle size={15} /> Shuffle
            </button>
          </div>
        </div>
      </div>

      {error && <div className="mb-4 text-sm" style={{ color: 'var(--danger)' }}>{error}</div>}
      {!tracks && <Loader2 size={20} className="animate-spin" style={{ color: 'var(--text-muted)' }} />}
      {tracks?.length === 0 && !error && <div className="text-sm" style={{ color: 'var(--text-secondary)' }}>No tracks.</div>}
      {tracks?.length > 0 && (
        <div className="card" style={{ padding: 8 }}>
          <TrackList tracks={tracks} context={context} showArt={kind !== 'album'} showAlbum={kind !== 'album'} />
        </div>
      )}
    </div>
  )
}
