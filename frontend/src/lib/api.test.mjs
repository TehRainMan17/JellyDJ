/** Session handling in api.js: only the server's own 401 may sign a user out. */
import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { _wireAuth, api, requestRefresh, singleFlight } from './api.js'

const reply = (status, body = {}) => ({ ok: status < 400, status, json: async () => body })
let logouts

beforeEach(() => { logouts = 0 })
const wire = refresh => _wireAuth({ getToken: () => 'old', refresh, logout: async () => { logouts++ } })

for (const [name, respond] of [
  ['504', async () => reply(504)],
  ['500', async () => reply(500)],
  ['network error', async () => { throw new TypeError('fetch failed') }],
]) {
  test(`refresh failing with ${name} keeps the user signed in`, async () => {
    globalThis.fetch = async path => (path === '/api/auth/refresh' ? respond() : reply(401))
    wire(() => requestRefresh('rt'))
    await assert.rejects(api.get('/api/x'), /isn't responding/)
    assert.equal(logouts, 0)
  })
}

test('refresh rejected with 401 signs out', async () => {
  globalThis.fetch = async () => reply(401)
  wire(() => requestRefresh('rt'))
  await assert.rejects(api.get('/api/x'), /Session expired/)
  assert.equal(logouts, 1)
})

test('no refresh token counts as expired', async () => {
  await assert.rejects(requestRefresh(null), e => e.expired === true)
})

test('successful refresh retries the request', async () => {
  globalThis.fetch = async (path, o) => reply(o.headers.Authorization === 'Bearer new' ? 200 : 401, { fine: 1 })
  wire(async () => 'new')
  assert.deepEqual(await api.get('/api/x'), { fine: 1 })
})

test('singleFlight shares one call, then allows another', async () => {
  let n = 0
  const f = singleFlight(async () => { n++; await new Promise(r => setTimeout(r, 5)); return n })
  assert.deepEqual(await Promise.all([f(), f(), f()]), [1, 1, 1])
  assert.equal(await f(), 2)
})
