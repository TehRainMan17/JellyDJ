/**
 * PlayerContext — the JellyDJ web player (the browser twin of the Android app's player).
 *
 * One <audio> element lives here for the whole signed-in session, so music keeps
 * playing while you move between pages.  It uses the same backend endpoints as
 * the Android app:
 *
 *   POST /api/mobile/stream-ticket        short-lived ticket for <audio src>
 *   GET  /api/mobile/stream/{id}?t=...    the audio (proxied from Jellyfin)
 *   POST /api/mobile/playback/start|progress|stop
 *        → Jellyfin play counts + webhook, so web plays/skips teach the taste
 *          model exactly like phone plays.  `context` ("jellydj:mix:your_mix")
 *          lets the model discount plays of tracks JellyDJ itself served.
 *   GET|POST|DELETE /api/mobile/favorites/{id}   the heart
 *
 * Extras: OS media keys / lock-screen controls (Media Session API), space bar
 * play/pause, and the queue + position are remembered per user in
 * localStorage, so a page reload resumes where you were (paused).
 *
 * Usage:
 *   const player = usePlayer()
 *   player.playTracks(tracks, startIndex, 'jellydj:album')
 *   player.current, player.playing, player.toggle(), player.next(), ...
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../lib/api.js'
import { useAuth } from './AuthContext.jsx'
import {
  insertNext, nextIndex, prevIndex, removeAt, shuffleUpcoming, streamUrl, unshuffle,
  withTicket, localPath,
} from '../lib/playerQueue.js'

const PlayerContext = createContext(null)

const PROGRESS_EVERY_MS = 10_000
const TICKET_REFRESH_MARGIN_S = 30 * 60   // fetch a new ticket 30 min before expiry
const MAX_CONSECUTIVE_ERRORS = 3
const STORE_LIMIT = 500                    // tracks remembered across reloads

const newSessionId = () =>
  (crypto?.randomUUID?.() || Math.random().toString(36).slice(2) + Date.now().toString(36)).replace(/-/g, '')

export function PlayerProvider({ children }) {
  const { user } = useAuth()
  const storeKey = user?.user_id ? `jellydj.player.v1.${user.user_id}` : null

  const audioRef = useRef(null)
  if (!audioRef.current && typeof Audio !== 'undefined') {
    audioRef.current = new Audio()
    audioRef.current.preload = 'auto'
  }

  // ── State (mirrored in a ref so audio event handlers always see the latest) ──
  const [state, setState] = useState({
    queue: [], original: [], index: -1, context: null,
    shuffle: false, repeat: 'off', volume: 1, muted: false,
  })
  const stateRef = useRef(state)
  stateRef.current = state
  const update = useCallback(patch => {
    setState(s => ({ ...s, ...(typeof patch === 'function' ? patch(s) : patch) }))
  }, [])

  const [playing, setPlaying] = useState(false)
  const [buffering, setBuffering] = useState(false)
  const [position, setPosition] = useState(0)
  const [duration, setDuration] = useState(0)
  const [favorite, setFavorite] = useState(false)
  const [error, setError] = useState(null)
  const [ticket, setTicket] = useState(null)
  const [queueOpen, setQueueOpen] = useState(false)

  const ticketRef = useRef({ ticket: null, exp: 0, pending: null })
  const sessionRef = useRef({ itemId: null, playSessionId: null, started: false })
  const errorsRef = useRef({ consecutive: 0, retriedId: null })
  const restoringRef = useRef(null)      // position to seek to after a restore

  // ── Stream ticket ───────────────────────────────────────────────────────────
  const getTicket = useCallback(async (force = false) => {
    const t = ticketRef.current
    const now = Date.now() / 1000
    if (!force && t.ticket && t.exp - now > TICKET_REFRESH_MARGIN_S) return t.ticket
    if (t.pending) return t.pending
    t.pending = api.post('/api/mobile/stream-ticket')
      .then(r => {
        ticketRef.current = { ticket: r.ticket, exp: r.expires_at, pending: null }
        setTicket(r.ticket)
        return r.ticket
      })
      .catch(e => { ticketRef.current.pending = null; throw e })
    return t.pending
  }, [])

  useEffect(() => {
    if (!user) return
    getTicket().catch(() => {})
    const id = setInterval(() => getTicket().catch(() => {}), 10 * 60 * 1000)
    return () => clearInterval(id)
  }, [user, getTicket])

  // ── Playback reporting (fire-and-forget; never blocks playback) ─────────────
  const report = useCallback((kind, extra = {}) => {
    const s = sessionRef.current
    if (!s.itemId) return
    const a = audioRef.current
    api.post(`/api/mobile/playback/${kind}`, {
      item_id: s.itemId,
      position_ms: Math.round((a?.currentTime || 0) * 1000),
      is_paused: a ? a.paused : false,
      context: stateRef.current.context,
      play_session_id: s.playSessionId,
      ...extra,
    }).catch(() => {})
  }, [])

  const endSession = useCallback(() => {
    if (sessionRef.current.started) report('stop')
    sessionRef.current = { itemId: null, playSessionId: null, started: false }
  }, [report])

  // ── Load a queue entry into the <audio> element ─────────────────────────────
  const loadIndex = useCallback(async (i, { autoplay = true, startAt = 0 } = {}) => {
    const a = audioRef.current
    const track = stateRef.current.queue[i]
    if (!a || !track) return
    endSession()
    setError(null)
    setPosition(startAt)
    setDuration((track.duration_ms || 0) / 1000)
    update({ index: i })
    sessionRef.current = { itemId: track.id, playSessionId: newSessionId(), started: false }
    let t = null
    try { t = await getTicket() } catch { /* stream will 401 → error handler */ }
    // A newer loadIndex may have started while we awaited the ticket.
    if (sessionRef.current.itemId !== track.id) return
    a.src = streamUrl(track.id, t)
    restoringRef.current = startAt > 0 ? startAt : null
    if (autoplay) {
      a.play().catch(() => { /* autoplay blocked or load error → handled by 'error' */ })
    }
  }, [endSession, getTicket, update])

  // ── Public controls ─────────────────────────────────────────────────────────
  const playTracks = useCallback((tracks, startIndex = 0, context = null, opts = {}) => {
    if (!tracks?.length) return
    const list = tracks.slice()
    let queue = list, index = Math.max(0, Math.min(startIndex, list.length - 1))
    const shuffle = opts.shuffle ?? stateRef.current.shuffle
    if (shuffle) {
      // Start from the chosen track (or a random one) and shuffle the rest.
      const first = opts.shuffle && startIndex === 0 && !opts.keepStart
        ? Math.floor(Math.random() * list.length) : index
      const rest = list.filter((_, k) => k !== first)
      queue = shuffleUpcoming([list[first], ...rest], 0)
      index = 0
    }
    errorsRef.current = { consecutive: 0, retriedId: null }
    stateRef.current = { ...stateRef.current, queue, original: list, index, context, shuffle }
    update({ queue, original: list, index, context, shuffle })
    loadIndex(index)
  }, [loadIndex, update])

  const toggle = useCallback(() => {
    const a = audioRef.current
    if (!a || stateRef.current.index < 0) return
    if (!a.src) { loadIndex(stateRef.current.index, { startAt: position }); return }
    if (a.paused) a.play().catch(() => {})
    else a.pause()
  }, [loadIndex, position])

  const next = useCallback(() => {
    const s = stateRef.current
    // "Next" always moves on, even with repeat-one.
    const i = nextIndex(s.queue.length, s.index, s.repeat === 'one' ? 'all' : s.repeat)
    if (i >= 0) loadIndex(i)
    else { audioRef.current?.pause(); endSession() }
  }, [loadIndex, endSession])

  const prev = useCallback(() => {
    const s = stateRef.current
    const a = audioRef.current
    const i = prevIndex(s.queue.length, s.index, a?.currentTime || 0, s.repeat)
    if (i < 0) return
    if (i === s.index && a) { a.currentTime = 0; return }
    loadIndex(i)
  }, [loadIndex])

  const seek = useCallback(sec => {
    const a = audioRef.current
    if (!a) return
    a.currentTime = Math.max(0, sec)
    setPosition(a.currentTime)
  }, [])

  const jumpTo = useCallback(i => { loadIndex(i) }, [loadIndex])

  const toggleShuffle = useCallback(() => {
    const s = stateRef.current
    if (!s.shuffle) {
      update({ shuffle: true, queue: shuffleUpcoming(s.queue, s.index) })
    } else {
      const r = unshuffle(s.queue, s.index, s.original)
      update({ shuffle: false, queue: r.queue, index: r.index })
    }
  }, [update])

  const cycleRepeat = useCallback(() => {
    update(s => ({ repeat: s.repeat === 'off' ? 'all' : s.repeat === 'all' ? 'one' : 'off' }))
  }, [update])

  const setVolume = useCallback(v => update({ volume: Math.max(0, Math.min(1, v)), muted: false }), [update])
  const toggleMute = useCallback(() => update(s => ({ muted: !s.muted })), [update])

  const playNext = useCallback(tracks => {
    const list = Array.isArray(tracks) ? tracks : [tracks]
    const s = stateRef.current
    if (s.index < 0) { playTracks(list, 0, 'jellydj:queue'); return }
    update({ queue: insertNext(s.queue, s.index, list), original: [...s.original, ...list] })
  }, [playTracks, update])

  const addToQueue = useCallback(tracks => {
    const list = Array.isArray(tracks) ? tracks : [tracks]
    const s = stateRef.current
    if (s.index < 0) { playTracks(list, 0, 'jellydj:queue'); return }
    update({ queue: [...s.queue, ...list], original: [...s.original, ...list] })
  }, [playTracks, update])

  const removeFromQueue = useCallback(i => {
    const s = stateRef.current
    if (i === s.index) return            // can't remove what's playing
    const r = removeAt(s.queue, s.index, i)
    const gone = s.queue[i]
    update({ queue: r.queue, index: r.index, original: s.original.filter(t => t !== gone) })
  }, [update])

  const clearUpcoming = useCallback(() => {
    const s = stateRef.current
    const kept = s.queue.slice(0, s.index + 1)
    update({ queue: kept, original: kept })
  }, [update])

  /** Start an instant radio from an artist name or a track id. */
  const startRadio = useCallback(async ({ artist, itemId }) => {
    const q = artist ? `artist=${encodeURIComponent(artist)}` : `item_id=${encodeURIComponent(itemId)}`
    const tracks = await api.get(`/api/mobile/radio?${q}`)
    playTracks(tracks, 0, artist ? 'jellydj:radio:artist' : 'jellydj:radio:track', { shuffle: false })
    return tracks
  }, [playTracks])

  const current = state.index >= 0 ? state.queue[state.index] : null

  const toggleFavorite = useCallback(async () => {
    if (!current) return
    const want = !favorite
    setFavorite(want)                       // optimistic
    try {
      const r = want ? await api.post(`/api/mobile/favorites/${current.id}`)
                     : await api.delete(`/api/mobile/favorites/${current.id}`)
      setFavorite(!!r?.is_favorite)
    } catch (e) {
      setFavorite(!want)
      setError(e.message || 'Could not update favourite')
    }
  }, [current, favorite])

  // Heart state follows the current track.
  useEffect(() => {
    setFavorite(false)
    if (!current?.id) return
    let alive = true
    api.get(`/api/mobile/favorites/${current.id}`)
      .then(r => { if (alive) setFavorite(!!r?.is_favorite) })
      .catch(() => {})
    return () => { alive = false }
  }, [current?.id])

  // ── <audio> events ──────────────────────────────────────────────────────────
  useEffect(() => {
    const a = audioRef.current
    if (!a) return
    const onPlay = () => {
      setPlaying(true)
      const s = sessionRef.current
      if (s.itemId && !s.started) { s.started = true; report('start') }
      else report('progress')
    }
    const onPause = () => { setPlaying(false); report('progress', { is_paused: true }) }
    const onTime = () => setPosition(a.currentTime)
    const onMeta = () => {
      if (Number.isFinite(a.duration) && a.duration > 0) setDuration(a.duration)
      if (restoringRef.current) { a.currentTime = restoringRef.current; restoringRef.current = null }
    }
    const onWaiting = () => setBuffering(true)
    const onPlaying = () => { setBuffering(false); errorsRef.current.consecutive = 0 }
    const onEnded = () => {
      endSession()
      const s = stateRef.current
      const i = nextIndex(s.queue.length, s.index, s.repeat)
      if (i >= 0) loadIndex(i)
      else setPlaying(false)
    }
    const onError = async () => {
      if (!a.src) return
      setBuffering(false)
      const s = stateRef.current
      const track = s.queue[s.index]
      const errs = errorsRef.current
      // First failure on a track: maybe the ticket expired — refresh and retry once.
      if (track && errs.retriedId !== track.id) {
        errs.retriedId = track.id
        try {
          const t = await getTicket(true)
          const at = a.currentTime || 0
          a.src = streamUrl(track.id, t)
          restoringRef.current = at > 0 ? at : null
          a.play().catch(() => {})
          return
        } catch { /* fall through */ }
      }
      errs.consecutive += 1
      setPlaying(false)
      setError(errs.consecutive >= MAX_CONSECUTIVE_ERRORS
        ? "Can't play from Jellyfin right now. If this keeps happening, sign out and back in."
        : `Couldn't play "${track?.title || 'this track'}" — skipping.`)
      if (errs.consecutive < MAX_CONSECUTIVE_ERRORS) {
        const i = nextIndex(s.queue.length, s.index, s.repeat === 'one' ? 'all' : s.repeat)
        if (i >= 0 && i !== s.index) setTimeout(() => loadIndex(i), 1200)
      }
    }
    a.addEventListener('play', onPlay)
    a.addEventListener('pause', onPause)
    a.addEventListener('timeupdate', onTime)
    a.addEventListener('loadedmetadata', onMeta)
    a.addEventListener('waiting', onWaiting)
    a.addEventListener('playing', onPlaying)
    a.addEventListener('ended', onEnded)
    a.addEventListener('error', onError)
    return () => {
      a.removeEventListener('play', onPlay)
      a.removeEventListener('pause', onPause)
      a.removeEventListener('timeupdate', onTime)
      a.removeEventListener('loadedmetadata', onMeta)
      a.removeEventListener('waiting', onWaiting)
      a.removeEventListener('playing', onPlaying)
      a.removeEventListener('ended', onEnded)
      a.removeEventListener('error', onError)
    }
  }, [report, endSession, loadIndex, getTicket])

  // Progress reports while playing (Jellyfin shows "now playing"; webhook learns completion).
  useEffect(() => {
    if (!playing) return
    const id = setInterval(() => report('progress'), PROGRESS_EVERY_MS)
    return () => clearInterval(id)
  }, [playing, report])

  // Volume / mute.
  useEffect(() => {
    const a = audioRef.current
    if (!a) return
    a.volume = state.volume
    a.muted = state.muted
  }, [state.volume, state.muted])

  // Stop and report when the provider unmounts (sign-out).
  useEffect(() => () => {
    const a = audioRef.current
    if (sessionRef.current.started) report('stop')
    if (a) { a.pause(); a.removeAttribute('src'); a.load() }
  }, [report])

  // ── Media Session (OS media keys, lock screen, headset buttons) ─────────────
  useEffect(() => {
    if (!('mediaSession' in navigator) || !current) return
    const art = withTicket(current.image_url, ticket)
    try {
      navigator.mediaSession.metadata = new window.MediaMetadata({
        title: current.title, artist: current.artist, album: current.album || '',
        artwork: art ? [{ src: new URL(art, window.location.href).href, sizes: '512x512' }] : [],
      })
    } catch { /* older browsers */ }
  }, [current, ticket])

  useEffect(() => {
    if (!('mediaSession' in navigator)) return
    const ms = navigator.mediaSession
    const set = (action, fn) => { try { ms.setActionHandler(action, fn) } catch { /* unsupported */ } }
    set('play', () => audioRef.current?.play().catch(() => {}))
    set('pause', () => audioRef.current?.pause())
    set('nexttrack', next)
    set('previoustrack', prev)
    set('seekto', d => { if (d.seekTime != null) seek(d.seekTime) })
    return () => ['play', 'pause', 'nexttrack', 'previoustrack', 'seekto'].forEach(a => set(a, null))
  }, [next, prev, seek])

  useEffect(() => {
    if ('mediaSession' in navigator) navigator.mediaSession.playbackState = playing ? 'playing' : 'paused'
  }, [playing])

  // Space bar = play/pause (unless typing).
  useEffect(() => {
    const onKey = e => {
      if (e.code !== 'Space' || e.repeat) return
      const tag = (e.target?.tagName || '').toLowerCase()
      if (['input', 'textarea', 'select', 'button'].includes(tag) || e.target?.isContentEditable) return
      if (stateRef.current.index < 0) return
      e.preventDefault()
      toggle()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [toggle])

  // ── Remember queue + position across reloads (per user) ─────────────────────
  useEffect(() => {
    if (!storeKey) return
    try {
      const saved = JSON.parse(localStorage.getItem(storeKey) || 'null')
      if (saved?.queue?.length && saved.index >= 0 && saved.index < saved.queue.length) {
        update({
          queue: saved.queue, original: saved.original || saved.queue, index: saved.index,
          context: saved.context || null, shuffle: !!saved.shuffle, repeat: saved.repeat || 'off',
          volume: typeof saved.volume === 'number' ? saved.volume : 1,
        })
        setPosition(saved.position || 0)
        setDuration((saved.queue[saved.index]?.duration_ms || 0) / 1000)
      }
    } catch { /* corrupt entry: ignore */ }
  }, [storeKey, update])

  const positionRef = useRef(0)
  positionRef.current = position
  useEffect(() => {
    if (!storeKey) return
    const save = () => {
      const s = stateRef.current
      if (s.index < 0) { localStorage.removeItem(storeKey); return }
      // Keep a window around the current track so huge queues stay small.
      const start = Math.max(0, Math.min(s.index - 50, s.queue.length - STORE_LIMIT))
      const queue = s.queue.slice(start, start + STORE_LIMIT)
      try {
        localStorage.setItem(storeKey, JSON.stringify({
          queue, original: s.original.length <= STORE_LIMIT ? s.original : queue,
          index: s.index - start, context: s.context, shuffle: s.shuffle, repeat: s.repeat,
          volume: s.volume, position: positionRef.current,
        }))
      } catch { /* quota: ignore */ }
    }
    save()
    const id = setInterval(save, 5000)
    window.addEventListener('pagehide', save)
    return () => { clearInterval(id); window.removeEventListener('pagehide', save) }
  }, [storeKey, state.queue, state.index, state.shuffle, state.repeat, state.volume])

  const value = useMemo(() => ({
    ...state, current, playing, buffering, position, duration, favorite, error, ticket,
    queueOpen, setQueueOpen,
    playTracks, toggle, next, prev, seek, jumpTo, toggleShuffle, cycleRepeat,
    setVolume, toggleMute, playNext, addToQueue, removeFromQueue, clearUpcoming,
    startRadio, toggleFavorite, clearError: () => setError(null),
    /** Image URL usable in <img src> (same-origin, ticket added when needed). */
    imageUrl: url => withTicket(localPath(url), ticket),
  }), [state, current, playing, buffering, position, duration, favorite, error, ticket, queueOpen,
       playTracks, toggle, next, prev, seek, jumpTo, toggleShuffle, cycleRepeat, setVolume,
       toggleMute, playNext, addToQueue, removeFromQueue, clearUpcoming, startRadio, toggleFavorite])

  return <PlayerContext.Provider value={value}>{children}</PlayerContext.Provider>
}

/** Access the web player.  Returns null outside <PlayerProvider> (e.g. on /login). */
export function usePlayer() {
  return useContext(PlayerContext)
}
