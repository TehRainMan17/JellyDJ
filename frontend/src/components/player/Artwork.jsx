/**
 * Artwork — album/mix/artist art with a graceful placeholder.
 *
 * Accepts the URLs the mobile API returns (signed /api/mobile/art, or the
 * /api/mobile/image proxy which needs the stream ticket) and makes them
 * same-origin via the player's imageUrl().  Falls back to a music-note tile
 * when there is no URL or the image fails to load.
 *
 *   <Artwork url={track.image_url} size={48} />
 *   <Artwork urls={mix.cover_urls} size={160} />      // 2×2 mosaic for mixes
 */
import { useState } from 'react'
import { Music2, User } from 'lucide-react'
import { usePlayer } from '../../contexts/PlayerContext.jsx'

export default function Artwork({ url, urls, size = 48, radius = 8, round = false, icon = 'music', style }) {
  const player = usePlayer()
  const fix = u => (player ? player.imageUrl(u) : u)
  // Failed URLs are dropped one by one, so one missing cover doesn't blank a mosaic.
  const [failed, setFailed] = useState(() => new Set())
  const markFailed = u => setFailed(prev => new Set(prev).add(u))
  const box = {
    width: size, height: size, borderRadius: round ? '50%' : radius, overflow: 'hidden',
    flexShrink: 0, background: 'linear-gradient(135deg, var(--bg-overlay), var(--bg-elevated))',
    display: 'flex', alignItems: 'center', justifyContent: 'center', flexWrap: 'wrap',
    border: '1px solid var(--border)', ...style,
  }
  const list = (urls || []).filter(u => u && !failed.has(u))
  if (list.length >= 4) {
    return (
      <div style={box}>
        {list.slice(0, 4).map(u => (
          <img key={u} src={fix(u)} alt="" loading="lazy" onError={() => markFailed(u)}
               style={{ width: '50%', height: '50%', objectFit: 'cover' }} />
        ))}
      </div>
    )
  }
  const single = (url && !failed.has(url)) ? url : list[0]
  if (single) {
    return (
      <div style={box}>
        <img src={fix(single)} alt="" loading="lazy" onError={() => markFailed(single)}
             style={{ width: '100%', height: '100%', objectFit: 'cover' }} />
      </div>
    )
  }
  const Icon = icon === 'user' ? User : Music2
  return <div style={box}><Icon size={Math.max(14, size * 0.35)} style={{ color: 'var(--text-muted)' }} /></div>
}
