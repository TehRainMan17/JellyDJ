/**
 * TrackList — a playable list of tracks (mix, album, playlist, search results).
 *
 * Clicking a row plays the whole list from that row (so "next" continues
 * through the list), tagged with `context` for the taste model.  The row that
 * is playing now is highlighted.  The ⋯ menu offers Play next, Add to queue and
 * Start radio — the same actions as the Android app's long-press menu.
 *
 *   <TrackList tracks={tracks} context="jellydj:album" showArt={false} />
 */
import { useEffect, useRef, useState } from 'react'
import { MoreHorizontal, Play, ListPlus, ListEnd, Radio, Volume2 } from 'lucide-react'
import { usePlayer } from '../../contexts/PlayerContext.jsx'
import { formatTime } from '../../lib/playerQueue.js'
import Artwork from './Artwork.jsx'

function RowMenu({ track, onClose }) {
  const player = usePlayer()
  const ref = useRef(null)
  useEffect(() => {
    const away = e => { if (ref.current && !ref.current.contains(e.target)) onClose() }
    document.addEventListener('mousedown', away)
    return () => document.removeEventListener('mousedown', away)
  }, [onClose])
  const item = (Icon, label, fn) => (
    <button onClick={e => { e.stopPropagation(); fn(); onClose() }}
            className="flex items-center gap-2 w-full text-left px-3 py-2 text-sm hover:bg-white/5"
            style={{ color: 'var(--text-primary)' }}>
      <Icon size={14} style={{ color: 'var(--text-secondary)' }} /> {label}
    </button>
  )
  return (
    <div ref={ref} className="absolute right-0 top-8 z-30 rounded-xl py-1 anim-scale-in"
         style={{ width: 180, background: 'var(--bg-overlay)', border: '1px solid var(--border-mid)', boxShadow: '0 12px 32px rgba(0,0,0,0.45)' }}>
      {item(ListPlus, 'Play next', () => player.playNext(track))}
      {item(ListEnd, 'Add to queue', () => player.addToQueue(track))}
      {item(Radio, 'Start radio', () => player.startRadio({ itemId: track.id }).catch(() => {}))}
    </div>
  )
}

export default function TrackList({ tracks, context, showArt = true, showAlbum = true, numbered = true }) {
  const player = usePlayer()
  const [menuFor, setMenuFor] = useState(null)
  if (!tracks?.length) return null
  const currentId = player?.current?.id

  return (
    <div role="list">
      {tracks.map((t, i) => {
        const isCurrent = t.id === currentId
        return (
          <div key={`${t.id}-${i}`} role="listitem"
               onClick={() => player?.playTracks(tracks, i, context, { keepStart: true })}
               onDoubleClick={e => e.preventDefault()}
               className="group flex items-center gap-3 px-2 py-1.5 rounded-lg cursor-pointer hover:bg-white/5 relative"
               title={`Play ${t.title}`}>
            {numbered && (
              <div style={{ width: 26, textAlign: 'right', fontSize: 12, color: isCurrent ? 'var(--accent)' : 'var(--text-muted)' }}>
                {isCurrent && player.playing
                  ? <Volume2 size={14} style={{ display: 'inline' }} />
                  : <>
                      <span className="group-hover:hidden">{i + 1}</span>
                      <Play size={12} className="hidden group-hover:inline" />
                    </>}
              </div>
            )}
            {showArt && <Artwork url={t.image_url} size={38} radius={6} />}
            <div className="flex-1 min-w-0">
              <div className="truncate" style={{ fontSize: 14, fontWeight: 500, color: isCurrent ? 'var(--accent)' : 'var(--text-primary)' }}>
                {t.title}
              </div>
              <div className="truncate" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                {t.artist}{showAlbum && t.album ? <> · {t.album}</> : null}
              </div>
            </div>
            <div style={{ fontSize: 12, color: 'var(--text-muted)', width: 44, textAlign: 'right' }}>
              {t.duration_ms ? formatTime(t.duration_ms / 1000) : ''}
            </div>
            <div className="relative">
              <button onClick={e => { e.stopPropagation(); setMenuFor(menuFor === i ? null : i) }}
                      className="p-1.5 rounded-lg opacity-60 group-hover:opacity-100 hover:bg-white/10"
                      aria-label="More actions" style={{ color: 'var(--text-secondary)' }}>
                <MoreHorizontal size={16} />
              </button>
              {menuFor === i && <RowMenu track={t} onClose={() => setMenuFor(null)} />}
            </div>
          </div>
        )
      })}
    </div>
  )
}
