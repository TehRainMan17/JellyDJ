/**
 * PlayerBar — the "now playing" bar pinned to the bottom of every page.
 *
 * Hidden until something has been queued.  Layout:
 *   [art · title / artist · ♥]   [⤮ ⏮ ⏯ ⏭ ↻  + seek bar]   [queue · volume]
 * On narrow screens it collapses to art, title, heart, play/pause and next,
 * with the seek bar as a thin progress line across the top.
 */
import { useState } from 'react'
import {
  Play, Pause, SkipBack, SkipForward, Shuffle, Repeat, Repeat1, Heart, ListMusic,
  Volume2, VolumeX, Loader2, X,
} from 'lucide-react'
import { usePlayer } from '../../contexts/PlayerContext.jsx'
import { formatTime } from '../../lib/playerQueue.js'
import Artwork from './Artwork.jsx'

function IconBtn({ onClick, label, active, children, size = 34, disabled, primary }) {
  return (
    <button onClick={onClick} aria-label={label} title={label} disabled={disabled}
            className="flex items-center justify-center rounded-full transition-all disabled:opacity-40"
            style={{
              width: size, height: size, flexShrink: 0,
              color: primary ? 'var(--bg)' : active ? 'var(--accent)' : 'var(--text-secondary)',
              background: primary ? 'var(--accent)' : 'transparent',
            }}
            onMouseEnter={e => { if (!primary) e.currentTarget.style.color = 'var(--text-primary)' }}
            onMouseLeave={e => { if (!primary) e.currentTarget.style.color = active ? 'var(--accent)' : 'var(--text-secondary)' }}>
      {children}
    </button>
  )
}

function SeekBar({ position, duration, onSeek, thin }) {
  const [drag, setDrag] = useState(null)
  const max = duration > 0 ? duration : 0
  const value = drag ?? Math.min(position, max)
  const pct = max ? (value / max) * 100 : 0
  return (
    <input type="range" min={0} max={max || 1} step={0.5} value={value}
           aria-label="Seek"
           disabled={!max}
           onChange={e => setDrag(Number(e.target.value))}
           onMouseUp={() => { if (drag != null) { onSeek(drag); setDrag(null) } }}
           onTouchEnd={() => { if (drag != null) { onSeek(drag); setDrag(null) } }}
           onKeyUp={() => { if (drag != null) { onSeek(drag); setDrag(null) } }}
           className="jdj-range w-full"
           style={{ '--pct': `${pct}%`, height: thin ? 3 : undefined }} />
  )
}

export default function PlayerBar() {
  const p = usePlayer()
  if (!p || !p.current) return null
  const t = p.current
  const RepeatIcon = p.repeat === 'one' ? Repeat1 : Repeat

  return (
    <div className="flex-shrink-0 relative"
         style={{ borderTop: '1px solid var(--border)', background: 'var(--bg-surface)' }}>
      {p.error && (
        <div className="flex items-center gap-2 px-4 py-1.5 text-xs"
             style={{ background: 'rgba(248,113,113,0.1)', color: 'var(--danger)', borderBottom: '1px solid rgba(248,113,113,0.2)' }}>
          <span className="flex-1">{p.error}</span>
          <button onClick={p.clearError} aria-label="Dismiss"><X size={12} /></button>
        </div>
      )}

      {/* Mobile: thin progress line */}
      <div className="md:hidden absolute left-0 right-0 top-0" style={{ height: 2, background: 'var(--border)' }}>
        <div style={{ height: 2, width: `${p.duration ? (p.position / p.duration) * 100 : 0}%`, background: 'var(--accent)' }} />
      </div>

      <div className="flex items-center gap-3 px-3 md:px-4" style={{ height: 72 }}>
        {/* Left: now playing */}
        <div className="flex items-center gap-3 min-w-0 flex-1 md:flex-none md:w-[28%]">
          <Artwork url={t.image_url} size={48} radius={8} />
          <div className="min-w-0">
            <div className="truncate" style={{ fontSize: 14, fontWeight: 600, color: 'var(--text-primary)' }}>{t.title}</div>
            <div className="truncate" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>{t.artist}</div>
          </div>
          <IconBtn onClick={p.toggleFavorite} label={p.favorite ? 'Remove from favourites' : 'Add to favourites'} active={p.favorite} size={30}>
            <Heart size={16} fill={p.favorite ? 'currentColor' : 'none'} />
          </IconBtn>
        </div>

        {/* Centre: transport + seek (desktop) */}
        <div className="hidden md:flex flex-col items-center flex-1 min-w-0 gap-1">
          <div className="flex items-center gap-2">
            <IconBtn onClick={p.toggleShuffle} label={p.shuffle ? 'Shuffle on' : 'Shuffle off'} active={p.shuffle}><Shuffle size={16} /></IconBtn>
            <IconBtn onClick={p.prev} label="Previous"><SkipBack size={18} fill="currentColor" /></IconBtn>
            <IconBtn onClick={p.toggle} label={p.playing ? 'Pause' : 'Play'} primary size={38}>
              {p.buffering && p.playing ? <Loader2 size={18} className="animate-spin" />
                : p.playing ? <Pause size={18} fill="currentColor" /> : <Play size={18} fill="currentColor" style={{ marginLeft: 2 }} />}
            </IconBtn>
            <IconBtn onClick={p.next} label="Next"><SkipForward size={18} fill="currentColor" /></IconBtn>
            <IconBtn onClick={p.cycleRepeat} label={`Repeat: ${p.repeat}`} active={p.repeat !== 'off'}><RepeatIcon size={16} /></IconBtn>
          </div>
          <div className="flex items-center gap-2 w-full max-w-xl">
            <span style={{ fontSize: 11, color: 'var(--text-muted)', width: 40, textAlign: 'right' }}>{formatTime(p.position)}</span>
            <SeekBar position={p.position} duration={p.duration} onSeek={p.seek} />
            <span style={{ fontSize: 11, color: 'var(--text-muted)', width: 40 }}>{formatTime(p.duration)}</span>
          </div>
        </div>

        {/* Mobile transport */}
        <div className="flex md:hidden items-center gap-1">
          <IconBtn onClick={p.toggle} label={p.playing ? 'Pause' : 'Play'} primary size={38}>
            {p.playing ? <Pause size={18} fill="currentColor" /> : <Play size={18} fill="currentColor" style={{ marginLeft: 2 }} />}
          </IconBtn>
          <IconBtn onClick={p.next} label="Next"><SkipForward size={18} fill="currentColor" /></IconBtn>
          <IconBtn onClick={() => p.setQueueOpen(!p.queueOpen)} label="Queue" active={p.queueOpen}><ListMusic size={18} /></IconBtn>
        </div>

        {/* Right: queue + volume (desktop) */}
        <div className="hidden md:flex items-center justify-end gap-2 md:w-[28%]">
          <IconBtn onClick={() => p.setQueueOpen(!p.queueOpen)} label="Queue" active={p.queueOpen}><ListMusic size={18} /></IconBtn>
          <IconBtn onClick={p.toggleMute} label={p.muted ? 'Unmute' : 'Mute'}>
            {p.muted || p.volume === 0 ? <VolumeX size={18} /> : <Volume2 size={18} />}
          </IconBtn>
          <input type="range" min={0} max={1} step={0.01} value={p.muted ? 0 : p.volume}
                 onChange={e => p.setVolume(Number(e.target.value))} aria-label="Volume"
                 className="jdj-range" style={{ width: 100, '--pct': `${(p.muted ? 0 : p.volume) * 100}%` }} />
        </div>
      </div>
    </div>
  )
}
