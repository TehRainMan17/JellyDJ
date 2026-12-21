/**
 * playerQueue.js — pure helpers for the web player's queue.
 *
 * Kept free of React and the DOM so they can be unit-tested with Node's built-in
 * test runner (`npm test`, see playerQueue.test.mjs).  Every function returns a
 * NEW array/object; nothing is mutated in place.
 *
 * Vocabulary
 *   queue    array of tracks ({ id, title, artist, album, duration_ms, image_url, ... })
 *   index    position of the current track in `queue` (-1 when empty)
 *   repeat   'off' | 'all' | 'one'
 */

/** Fisher–Yates shuffle of a copy of `arr`, using `rng` (defaults to Math.random). */
export function shuffled(arr, rng = Math.random) {
  const out = arr.slice()
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(rng() * (i + 1))
    ;[out[i], out[j]] = [out[j], out[i]]
  }
  return out
}

/**
 * Turn shuffle on: keep everything up to and including the current track where
 * it is (so "previous" still walks back through what you heard) and shuffle
 * only what's still to come.  Every track stays in the queue exactly once, so
 * shuffling never skips songs.
 */
export function shuffleUpcoming(queue, index, rng = Math.random) {
  if (index < 0) return shuffled(queue, rng)
  return [...queue.slice(0, index + 1), ...shuffled(queue.slice(index + 1), rng)]
}

/**
 * Turn shuffle off: go back to the original order, positioned on the track
 * that is playing now.  Tracks added to the queue while shuffled (not in the
 * original) are kept, after the current track.
 */
export function unshuffle(queue, index, original) {
  const current = queue[index]
  const ids = new Set(original.map(t => t.id))
  const extras = queue.filter(t => !ids.has(t.id))
  let base = original.slice()
  let at = current ? base.findIndex(t => t.id === current.id) : -1
  if (at < 0 && current) {          // current was an "extra": put it first
    base = [current, ...base]
    at = 0
  }
  const extrasAfter = extras.filter(t => !current || t.id !== current.id)
  base = [...base.slice(0, at + 1), ...extrasAfter, ...base.slice(at + 1)]
  return { queue: base, index: at }
}

/** Index to play after `index` finishes, or -1 to stop. */
export function nextIndex(length, index, repeat) {
  if (length === 0) return -1
  if (repeat === 'one') return index
  if (index + 1 < length) return index + 1
  return repeat === 'all' ? 0 : -1
}

/**
 * Index for the "previous" button.  Like every music app: more than 3 s into
 * a track restarts it (returns the same index); otherwise go back one, or
 * wrap to the end with repeat-all.
 */
export function prevIndex(length, index, positionSec, repeat) {
  if (length === 0) return -1
  if (positionSec > 3 || (index <= 0 && repeat !== 'all')) return Math.max(0, index)
  return index - 1 >= 0 ? index - 1 : length - 1
}

/** Insert tracks right after the current one ("Play next"). */
export function insertNext(queue, index, tracks) {
  const at = index + 1
  return [...queue.slice(0, at), ...tracks, ...queue.slice(at)]
}

/** Remove the track at `removeAt`; returns the new queue and current index. */
export function removeAt(queue, index, removeAtIdx) {
  if (removeAtIdx < 0 || removeAtIdx >= queue.length) return { queue, index }
  const q = [...queue.slice(0, removeAtIdx), ...queue.slice(removeAtIdx + 1)]
  let i = index
  if (removeAtIdx < index) i = index - 1
  else if (removeAtIdx === index) i = Math.min(index, q.length - 1)
  return { queue: q, index: q.length ? i : -1 }
}

/**
 * Make an API URL same-origin.  The backend builds absolute URLs from the Host
 * header (for the Android app), which may name a different host or port than
 * the page; a relative /api/... path always goes through this page's proxy.
 */
export function localPath(url) {
  if (!url) return url
  const m = /^https?:\/\/[^/]+(\/api\/.*)$/i.exec(url)
  return m ? m[1] : url
}

/**
 * Add the stream ticket to URLs that need one (/api/mobile/stream and
 * /api/mobile/image).  Signed artwork (/api/mobile/art?s=) needs no ticket.
 */
export function withTicket(url, ticket) {
  const path = localPath(url)
  if (!path || !ticket || !/^\/api\/mobile\/(stream|image)\//.test(path)) return path
  return path + (path.includes('?') ? '&' : '?') + 't=' + encodeURIComponent(ticket)
}

/** Stream URL for a track id (ticket appended). */
export function streamUrl(id, ticket) {
  return withTicket(`/api/mobile/stream/${encodeURIComponent(id)}`, ticket)
}

/** 3:07 / 1:02:03 style time from seconds. */
export function formatTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '0:00'
  const s = Math.floor(sec % 60)
  const m = Math.floor(sec / 60) % 60
  const h = Math.floor(sec / 3600)
  const ss = String(s).padStart(2, '0')
  return h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`
}

/** Total duration of a track list as "1 hr 23 min" / "42 min". */
export function formatTotal(tracks) {
  const min = Math.round(tracks.reduce((a, t) => a + (t.duration_ms || 0), 0) / 60000)
  if (min >= 60) return `${Math.floor(min / 60)} hr ${min % 60} min`
  return `${min} min`
}
