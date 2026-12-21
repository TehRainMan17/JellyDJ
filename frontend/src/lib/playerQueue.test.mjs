/**
 * Unit tests for playerQueue.js — run with `npm test` (Node's built-in runner,
 * no extra dependencies).
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  shuffled, shuffleUpcoming, unshuffle, nextIndex, prevIndex, insertNext, removeAt,
  localPath, withTicket, streamUrl, formatTime, formatTotal,
} from './playerQueue.js'

const T = (...ids) => ids.map(id => ({ id, duration_ms: 60000 }))
const ids = q => q.map(t => t.id)

// Deterministic RNG for shuffle tests.
function seeded(seed) {
  let s = seed
  return () => ((s = (s * 1103515245 + 12345) % 2147483648) / 2147483648)
}

test('shuffled keeps every element exactly once', () => {
  const q = T('a', 'b', 'c', 'd', 'e', 'f')
  const s = shuffled(q, seeded(1))
  assert.deepEqual(ids(s).sort(), ids(q).sort())
  assert.equal(q[0].id, 'a', 'input not mutated')
})

test('shuffleUpcoming keeps history and current in place, never drops songs', () => {
  const q = T('a', 'b', 'c', 'd', 'e', 'f', 'g')
  const s = shuffleUpcoming(q, 2, seeded(3))
  assert.deepEqual(ids(s.slice(0, 3)), ['a', 'b', 'c'])
  assert.deepEqual(ids(s).sort(), ids(q).sort())
  assert.equal(s.length, q.length)
})

test('shuffleUpcoming with nothing playing shuffles everything', () => {
  const q = T('a', 'b', 'c')
  assert.deepEqual(ids(shuffleUpcoming(q, -1, seeded(2))).sort(), ['a', 'b', 'c'])
})

test('unshuffle restores original order at the current track', () => {
  const original = T('a', 'b', 'c', 'd')
  const shuffledQ = T('a', 'd', 'b', 'c')
  const r = unshuffle(shuffledQ, 1, original)       // playing "d"
  assert.deepEqual(ids(r.queue), ['a', 'b', 'c', 'd'])
  assert.equal(r.index, 3)
})

test('unshuffle keeps tracks added while shuffled, right after current', () => {
  const original = T('a', 'b', 'c')
  const q = T('b', 'x', 'a', 'c')                   // "x" added via Play next
  const r = unshuffle(q, 0, original)               // playing "b"
  assert.deepEqual(ids(r.queue), ['a', 'b', 'x', 'c'])
  assert.equal(r.index, 1)
})

test('unshuffle when the current track was itself added later', () => {
  const r = unshuffle(T('a', 'x', 'b'), 1, T('a', 'b'))
  assert.equal(r.queue[r.index].id, 'x')
  assert.deepEqual(ids(r.queue).sort(), ['a', 'b', 'x'])
})

test('nextIndex honours repeat modes', () => {
  assert.equal(nextIndex(3, 0, 'off'), 1)
  assert.equal(nextIndex(3, 2, 'off'), -1)
  assert.equal(nextIndex(3, 2, 'all'), 0)
  assert.equal(nextIndex(3, 1, 'one'), 1)
  assert.equal(nextIndex(0, -1, 'all'), -1)
})

test('prevIndex restarts after 3 s, else goes back / wraps', () => {
  assert.equal(prevIndex(3, 2, 10, 'off'), 2)
  assert.equal(prevIndex(3, 2, 1, 'off'), 1)
  assert.equal(prevIndex(3, 0, 1, 'off'), 0)
  assert.equal(prevIndex(3, 0, 1, 'all'), 2)
  assert.equal(prevIndex(0, -1, 0, 'off'), -1)
})

test('insertNext puts tracks right after current', () => {
  assert.deepEqual(ids(insertNext(T('a', 'b', 'c'), 0, T('x', 'y'))), ['a', 'x', 'y', 'b', 'c'])
  assert.deepEqual(ids(insertNext([], -1, T('x'))), ['x'])
})

test('removeAt keeps the current track pointed at', () => {
  const q = T('a', 'b', 'c', 'd')
  assert.deepEqual(removeAt(q, 2, 0), { queue: T('b', 'c', 'd'), index: 1 })
  assert.deepEqual(removeAt(q, 2, 3), { queue: T('a', 'b', 'c'), index: 2 })
  assert.equal(removeAt(q, 3, 3).index, 2)            // removed current at end
  assert.equal(removeAt(T('a'), 0, 0).index, -1)       // emptied
  assert.equal(removeAt(q, 1, 9).queue, q)             // out of range: unchanged
})

test('localPath strips origin from API URLs only', () => {
  assert.equal(localPath('http://10.0.0.2:8000/api/mobile/art/x?s=1'), '/api/mobile/art/x?s=1')
  assert.equal(localPath('https://dj.example.com/api/mobile/stream/x'), '/api/mobile/stream/x')
  assert.equal(localPath('https://cdn.example.com/img.png'), 'https://cdn.example.com/img.png')
  assert.equal(localPath(null), null)
})

test('withTicket only touches stream and image proxy URLs', () => {
  assert.equal(withTicket('http://h/api/mobile/stream/abc', 'T1'), '/api/mobile/stream/abc?t=T1')
  assert.equal(withTicket('/api/mobile/image/abc', 'a b'), '/api/mobile/image/abc?t=a%20b')
  assert.equal(withTicket('/api/mobile/art/abc?s=9', 'T1'), '/api/mobile/art/abc?s=9')
  assert.equal(withTicket('/api/mobile/stream/abc', null), '/api/mobile/stream/abc')
  assert.equal(streamUrl('id/x', 'T'), '/api/mobile/stream/id%2Fx?t=T')
})

test('formatTime and formatTotal', () => {
  assert.equal(formatTime(0), '0:00')
  assert.equal(formatTime(187.9), '3:07')
  assert.equal(formatTime(3723), '1:02:03')
  assert.equal(formatTime(NaN), '0:00')
  assert.equal(formatTotal(T('a', 'b')), '2 min')
  assert.equal(formatTotal(Array(70).fill({ duration_ms: 60000 })), '1 hr 10 min')
})
