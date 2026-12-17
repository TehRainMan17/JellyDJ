package com.jellydj.mobile.player

import com.jellydj.mobile.core.network.JellyDjApi
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import retrofit2.HttpException

/**
 * Which tracks are hearted (Jellyfin favourites), shared by the app's screens and the
 * playback service, so a heart from the phone, the notification or Android Auto shows
 * everywhere at once. Keys are track ids, which are Jellyfin item ids.
 */
class FavoritesRepository(private val api: JellyDjApi) {

    private val _favorites = MutableStateFlow<Map<String, Boolean>>(emptyMap())
    val favorites: StateFlow<Map<String, Boolean>> = _favorites.asStateFlow()

    /** Short, user-facing messages for hearts that didn't save. */
    private val _errors = MutableSharedFlow<String>(extraBufferCapacity = 4)
    val errors: SharedFlow<String> = _errors.asSharedFlow()

    // One change at a time, so quick taps reach Jellyfin in order.
    private val mutex = Mutex()

    /** Fetch a track's heart from the server (it may have changed in Jellyfin's own apps). */
    suspend fun refresh(itemId: String) {
        mutex.withLock {
            val value = runCatching { api.favorite(itemId).is_favorite }.getOrNull() ?: return
            _favorites.update { it + (itemId to value) }
        }
    }

    /** Flip a track's heart: shows at once, saves to Jellyfin, and reverts if that fails. */
    suspend fun toggle(itemId: String) {
        val before = _favorites.value[itemId] ?: false
        val wanted = !before
        _favorites.update { it + (itemId to wanted) }
        mutex.withLock {
            try {
                val saved = if (wanted) api.addFavorite(itemId) else api.removeFavorite(itemId)
                _favorites.update { it + (itemId to saved.is_favorite) }
            } catch (e: Exception) {
                // Only undo if no later tap has changed it since.
                _favorites.update { if (it[itemId] == wanted) it + (itemId to before) else it }
                _errors.tryEmit(describe(e))
            }
        }
    }

    private fun describe(e: Exception): String {
        val http = e as? HttpException ?: return "Couldn't reach the server — heart not saved"
        return when (http.code()) {
            401, 403 -> "Jellyfin session expired — sign in again to save hearts"
            404 -> {
                // The server's own "not in Jellyfin" answer, or a server too old to have hearts.
                val body = runCatching { http.response()?.errorBody()?.string() }.getOrNull().orEmpty()
                if ("Jellyfin" in body) "Jellyfin doesn't have this track — heart not saved"
                else "Update the JellyDJ server to save hearts"
            }
            else -> "Jellyfin didn't save the heart"
        }
    }
}
