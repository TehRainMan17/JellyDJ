/**
 * api.js — Centralized fetch wrapper for JellyDJ.
 *
 * Attaches Authorization: Bearer {accessToken} to every request.
 * On 401: attempts one silent token refresh, retries the request.
 * If the server says the session is over (error.expired): calls logout() and throws.
 * If the refresh failed for any other reason (server busy, restarting, offline) the
 * user stays signed in and only this request fails.
 *
 * Usage:
 *   import { api } from '../lib/api.js'
 *   const data = await api.get('/api/user-playlists')
 *   const data = await api.post('/api/auth/login', { username, password })
 */

// We need access to the auth context from outside React.
// We do this via a small module-level store that AuthProvider populates.
let _getToken = () => null
let _refresh = async () => { throw new Error('no refresh') }
let _logout = async () => {}

/** Called once by AuthProvider to wire up the auth callbacks. */
export function _wireAuth({ getToken, refresh, logout }) {
  _getToken = getToken
  _refresh = refresh
  _logout = logout
}

async function request(method, path, body) {
  const doFetch = (token) => {
    const headers = { 'Content-Type': 'application/json' }
    if (token) headers['Authorization'] = `Bearer ${token}`
    return fetch(path, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    })
  }

  let token = _getToken()
  let resp = await doFetch(token)

  // 401 → try one refresh + retry
  if (resp.status === 401) {
    try {
      token = await _refresh()
      resp = await doFetch(token)
    } catch (e) {
      if (!e?.expired) throw new Error("JellyDJ isn't responding right now. Try again in a moment.")
      await _logout()
      throw new Error('Session expired — please log in again.')
    }
  }

  if (!resp.ok) {
    let errMsg = `Request failed: ${resp.status}`
    try {
      const errBody = await resp.json()
      errMsg = errBody.detail || errBody.message || errMsg
    } catch { /* ignore */ }
    throw new Error(errMsg)
  }

  // Some endpoints return 204 No Content
  if (resp.status === 204) return null

  return resp.json()
}

const REFRESH_TIMEOUT_MS = 20_000

/**
 * Trade a refresh token for a new access token: POST /api/auth/refresh.
 * Only a missing token or the server's own 401 sets `expired` on the error;
 * timeouts, 5xx and network errors must never sign anyone out.
 */
export async function requestRefresh(refreshToken) {
  const fail = (msg, expired) => Object.assign(new Error(msg), { expired })
  if (!refreshToken) throw fail('No refresh token', true)
  const resp = await fetch('/api/auth/refresh', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: refreshToken }),
    signal: AbortSignal.timeout(REFRESH_TIMEOUT_MS),
  })
  if (!resp.ok) throw fail(`Refresh failed: ${resp.status}`, resp.status === 401)
  return resp.json()
}

/** Wrap an async function so calls made while one is running share its result. */
export function singleFlight(fn) {
  let running = null
  return () => {
    running ??= fn().finally(() => { running = null })
    return running
  }
}

export const api = {
  get:    (path)        => request('GET',    path),
  post:   (path, body)  => request('POST',   path, body),
  put:    (path, body)  => request('PUT',    path, body),
  patch:  (path, body)  => request('PATCH',  path, body),
  delete: (path)        => request('DELETE', path),
}

// ── apiFetch / setApiToken — aliases for components that call fetch directly ──
//
// Some components (useJobStatus, AutomationPanel, IndexerSettingsPanel,
// WebhookSetupPanel) use apiFetch() instead of the api.get/post helpers.
// These are thin wrappers over the same token store so both patterns stay
// in sync — no separate state.
//
// setApiToken() is not needed when _wireAuth() is used (App.jsx path), but
// is exported for components that call it directly (e.g. tests, Storybook).
export function setApiToken(token) {
  // No-op: token is managed via _wireAuth / _getToken closure above.
  // Exported for interface compatibility only.
}

/** Returns true when an access token is available for API calls. */
export function hasToken() {
  return !!_getToken()
}

/**
 * Drop-in fetch replacement that injects Authorization: Bearer.
 * Use for raw fetch calls that need auth but don't use the api.get/post helpers.
 */
export async function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {})
  const token = _getToken()
  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`)
  }
  return fetch(url, { ...options, headers })
}
