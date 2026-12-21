/**
 * QueuePanel — slide-over showing what's playing and what's up next.
 *
 * Click a row to jump to it, ✕ to remove it, "Clear" drops everything after
 * the current track.  Opened from the queue button in the PlayerBar.
 */
import { useEffect, useRef } from 'react'
import { X, Volume2 } from 'lucide-react'
import { usePlayer } from '../../contexts/PlayerContext.jsx'
import { formatTime } from '../../lib/playerQueue.js'
import Artwork from './Artwork.jsx'

function Row({ t, i, current, onJump, onRemove }) {
  return (
    <div onClick={() => onJump(i)}
         className="group flex items-center gap-3 px-3 py-1.5 rounded-lg cursor-pointer hover:bg-white/5">
      <Artwork url={t.image_url} size={36} radius={6} />
      <div className="flex-1 min-w-0">
        <div className="truncate" style={{ fontSize: 13, fontWeight: 500, color: current ? 'var(--accent)' : 'var(--text-primary)' }}>
          {current && <Volume2 size={12} style={{ display: 'inline', marginRight: 6 }} />}{t.title}
        </div>
        <div className="truncate" style={{ fontSize: 11, color: 'var(--text-secondary)' }}>{t.artist}</div>
      </div>
      <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>{t.duration_ms ? formatTime(t.duration_ms / 1000) : ''}</span>
      {!current && (
        <button onClick={e => { e.stopPropagation(); onRemove(i) }} aria-label="Remove from queue"
                className="p-1 rounded opacity-0 group-hover:opacity-100 hover:bg-white/10" style={{ color: 'var(--text-secondary)' }}>
          <X size={14} />
        </button>
      )}
    </div>
  )
}

export default function QueuePanel() {
  const p = usePlayer()
  const currentRef = useRef(null)
  useEffect(() => {
    if (p?.queueOpen) currentRef.current?.scrollIntoView({ block: 'center' })
  }, [p?.queueOpen])
  useEffect(() => {
    if (!p?.queueOpen) return
    const onKey = e => { if (e.key === 'Escape') p.setQueueOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [p])
  if (!p || !p.queueOpen || !p.current) return null

  const upcoming = p.queue.slice(p.index + 1)
  const history = p.queue.slice(0, p.index)

  return (
    <div className="fixed inset-0 z-40 flex justify-end" onClick={() => p.setQueueOpen(false)}>
      <div className="absolute inset-0" style={{ background: 'rgba(0,0,0,0.35)' }} />
      <aside onClick={e => e.stopPropagation()}
             className="relative flex flex-col anim-slide-r"
             style={{ width: 380, maxWidth: '92vw', height: 'calc(100% - 72px)', background: 'var(--bg-surface)', borderLeft: '1px solid var(--border)' }}>
        <div className="flex items-center gap-2 px-4" style={{ height: 56, borderBottom: '1px solid var(--border)' }}>
          <div className="flex-1" style={{ fontSize: 15, fontWeight: 700, color: 'var(--text-primary)' }}>Queue</div>
          {upcoming.length > 0 && (
            <button onClick={p.clearUpcoming} className="text-xs px-2 py-1 rounded-lg hover:bg-white/5" style={{ color: 'var(--text-secondary)' }}>
              Clear up next
            </button>
          )}
          <button onClick={() => p.setQueueOpen(false)} aria-label="Close queue" className="p-1.5 rounded-lg hover:bg-white/5" style={{ color: 'var(--text-secondary)' }}>
            <X size={16} />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto py-2">
          {history.length > 0 && (
            <>
              <div className="px-4 pt-1 pb-1 text-xs uppercase tracking-wide" style={{ color: 'var(--text-muted)' }}>Played</div>
              <div style={{ opacity: 0.6 }}>
                {history.map((t, i) => <Row key={`h${i}`} t={t} i={i} onJump={p.jumpTo} onRemove={p.removeFromQueue} />)}
              </div>
            </>
          )}
          <div className="px-4 pt-3 pb-1 text-xs uppercase tracking-wide" style={{ color: 'var(--text-muted)' }}>Now playing</div>
          <div ref={currentRef}><Row t={p.current} i={p.index} current onJump={() => {}} onRemove={() => {}} /></div>
          <div className="px-4 pt-3 pb-1 text-xs uppercase tracking-wide" style={{ color: 'var(--text-muted)' }}>
            Up next {upcoming.length ? `· ${upcoming.length}` : ''}
          </div>
          {upcoming.length === 0 && <div className="px-4 py-2 text-sm" style={{ color: 'var(--text-secondary)' }}>Nothing queued after this track.</div>}
          {upcoming.map((t, k) => {
            const i = p.index + 1 + k
            return <Row key={`u${i}`} t={t} i={i} onJump={p.jumpTo} onRemove={p.removeFromQueue} />
          })}
        </div>
      </aside>
    </div>
  )
}
