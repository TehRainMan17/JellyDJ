package com.jellydj.mobile.core.network

import android.util.Log
import com.jellydj.mobile.core.session.SessionStore
import okhttp3.Authenticator
import okhttp3.HttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.Route
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Refreshes the 15-minute JellyDJ access token whenever any request — Retrofit API call
 * *or* an ExoPlayer audio stream — comes back 401, then retries it once.
 *
 * Without this, playback silently died ~15 minutes into a drive: queued stream URLs kept
 * the stale JWT, every next track 401'd, and Android Auto spun forever.
 *
 * Refreshes are serialized; a request whose token was already replaced by a concurrent
 * refresh just retries with the new token instead of refreshing again.
 */
class TokenAuthenticator(
    private val sessionStore: SessionStore,
    private val baseUrl: () -> HttpUrl?,
) : Authenticator {

    private val lock = Any()
    private val plainClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()

    override fun authenticate(route: Route?, response: Response): Request? {
        if (response.request.url.encodedPath.endsWith("/api/auth/refresh")) return null
        if (responseCount(response) >= 2) return null

        val sentToken = response.request.header("Authorization")?.removePrefix("Bearer ")?.trim()
        synchronized(lock) {
            val current = sessionStore.read() ?: return null
            val token = if (current.accessToken != sentToken) {
                current.accessToken          // someone else already refreshed
            } else {
                refreshBlocking(current.refreshToken) ?: return null
            }
            return response.request.newBuilder()
                .header("Authorization", "Bearer $token")
                .build()
        }
    }

    /** Returns the new access token, or null if the refresh token is no longer valid. */
    fun refreshBlocking(refreshToken: String): String? {
        val base = baseUrl() ?: return null
        val url = base.newBuilder().addPathSegments("api/auth/refresh").build()
        val body = JSONObject().put("refresh_token", refreshToken).toString()
            .toRequestBody("application/json".toMediaType())
        return try {
            plainClient.newCall(Request.Builder().url(url).post(body).build()).execute().use { resp ->
                if (!resp.isSuccessful) {
                    Log.w(TAG, "Token refresh failed: HTTP ${resp.code}")
                    return null
                }
                val json = JSONObject(resp.body?.string().orEmpty())
                val access = json.optString("access_token").takeIf { it.isNotBlank() } ?: return null
                val newRefresh = json.optString("refresh_token").takeIf { it.isNotBlank() && it != "null" }
                val current = sessionStore.read() ?: return null
                sessionStore.save(current.copy(accessToken = access, refreshToken = newRefresh ?: current.refreshToken))
                access
            }
        } catch (e: Exception) {
            Log.w(TAG, "Token refresh error: ${e.message}")
            null
        }
    }

    private fun responseCount(response: Response): Int {
        var r: Response? = response
        var n = 1
        while (r?.priorResponse != null) { n++; r = r.priorResponse }
        return n
    }

    companion object { private const val TAG = "TokenAuthenticator" }
}
