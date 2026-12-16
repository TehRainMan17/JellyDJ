package com.jellydj.mobile.home

import android.content.Context
import com.jellydj.mobile.core.model.Track
import com.jellydj.mobile.core.network.HomeDto
import com.jellydj.mobile.core.network.JellyDjApi
import com.jellydj.mobile.core.network.JellyDjApiClientFactory
import com.jellydj.mobile.core.network.MobileTrackDto
import com.jellydj.mobile.core.session.SessionStore
import com.squareup.moshi.Moshi
import com.squareup.moshi.kotlin.reflect.KotlinJsonAdapterFactory
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull

/**
 * Single source of truth for the "For You" home feed — used by both the phone UI and the
 * Android Auto browse tree, so the car and the phone always show the same mixes.
 *
 * The last successful feed is persisted, so Android Auto can render the home screen the
 * instant the car connects (even before the network is up) and then refresh in place.
 * No manual sync anywhere: the feed refreshes on launch, on resume and every few minutes.
 */
class HomeRepository(
    context: Context,
    private val api: JellyDjApi,
    private val sessionStore: SessionStore,
) {
    private val prefs = context.getSharedPreferences("jellydj_home_cache", Context.MODE_PRIVATE)
    private val adapter = Moshi.Builder().add(KotlinJsonAdapterFactory()).build().adapter(HomeDto::class.java)
    private val mutex = Mutex()
    private var fetchedAtMs: Long = prefs.getLong(KEY_FETCHED_AT, 0L)

    private val _feed = MutableStateFlow(loadCached())
    val feed: StateFlow<HomeDto?> = _feed

    fun cached(): HomeDto? = _feed.value

    /** Returns a fresh feed if the cache is older than [maxAgeMs], else the cached one. */
    suspend fun home(maxAgeMs: Long = DEFAULT_MAX_AGE_MS): HomeDto? = mutex.withLock {
        val cached = _feed.value
        if (cached != null && System.currentTimeMillis() - fetchedAtMs < maxAgeMs) return cached
        return try {
            val fresh = withContext(Dispatchers.IO) { api.home() }.rebased()
            fetchedAtMs = System.currentTimeMillis()
            prefs.edit()
                .putString(KEY_FEED, adapter.toJson(fresh))
                .putLong(KEY_FETCHED_AT, fetchedAtMs)
                .apply()
            _feed.value = fresh
            fresh
        } catch (e: Exception) {
            if (cached == null) throw e
            cached
        }
    }

    suspend fun mixTracks(key: String): List<Track> = io { api.mixTracks(key).map { it.toTrack() } }
    suspend fun artistRadio(artist: String): List<Track> = io { api.radio(artist = artist).map { it.toTrack() } }
    suspend fun trackRadio(itemId: String): List<Track> = io { api.radio(itemId = itemId).map { it.toTrack() } }
    suspend fun albumTracks(albumId: String): List<Track> = io { api.albumTracks(albumId).map { it.toTrack() } }
    suspend fun playlistTracks(id: String): List<Track> = io { api.playlistTracks(id).map { it.toTrack() } }
    suspend fun voice(query: String): Pair<String, List<Track>> = io {
        val r = api.voice(query)
        r.title to r.tracks.map { it.toTrack() }
    }

    private suspend fun <T> io(block: suspend () -> T): T = withContext(Dispatchers.IO) { block() }

    private fun loadCached(): HomeDto? = try {
        prefs.getString(KEY_FEED, null)?.let { adapter.fromJson(it) }
    } catch (_: Exception) {
        null
    }

    // ── URL rebasing ────────────────────────────────────────────────────────
    // The server builds absolute URLs from what it thinks its own address is, which can be
    // wrong behind a reverse proxy (http vs https, internal host). Re-root every /api/ URL
    // onto the server address the user actually configured.

    private fun rebase(url: String?): String? {
        if (url.isNullOrBlank()) return url
        val parsed = url.toHttpUrlOrNull() ?: return url
        val base = JellyDjApiClientFactory.resolveBaseUrl(sessionStore) ?: return url
        val path = parsed.encodedPath
        val idx = path.indexOf("/api/")
        if (idx < 0) return url
        val basePath = base.encodedPath.trimEnd('/')
        return base.newBuilder()
            .encodedPath(basePath + path.substring(idx))
            .encodedQuery(parsed.encodedQuery)
            .build()
            .toString()
    }

    private fun HomeDto.rebased() = copy(
        mixes = mixes.map { m -> m.copy(cover_urls = m.cover_urls.mapNotNull { rebase(it) }) },
        recently_added = recently_added.map { it.copy(image_url = rebase(it.image_url)) },
        jump_back_in = jump_back_in.map { it.copy(image_url = rebase(it.image_url)) },
        top_artists = top_artists.map { it.copy(image_url = rebase(it.image_url)) },
        playlists = playlists.map { it.copy(image_url = rebase(it.image_url)) },
    )

    fun MobileTrackDto.toTrack(): Track = Track(
        id = id,
        title = title,
        artist = artist,
        album = album,
        durationMs = duration_ms,
        streamUrl = rebase(stream_url) ?: stream_url,
        jellyfinItemId = id,
        imageUrl = rebase(image_url),
    )

    companion object {
        private const val KEY_FEED = "feed"
        private const val KEY_FETCHED_AT = "fetched_at"
        const val DEFAULT_MAX_AGE_MS = 5 * 60_000L
    }
}
