package com.jellydj.mobile.player

import android.app.Application
import android.content.ComponentName
import android.net.Uri
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.Timeline
import androidx.media3.datasource.HttpDataSource
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import com.google.common.util.concurrent.ListenableFuture
import com.jellydj.mobile.JellyDjApplication
import com.jellydj.mobile.core.model.Track
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

data class PlayerUiState(
    val currentTitle: String? = null,
    val currentArtist: String? = null,
    val currentAlbumTitle: String? = null,
    val currentArtworkUri: String? = null,
    val isPlaying: Boolean = false,
    val positionMs: Long = 0L,
    val durationMs: Long = 0L,
    val hasMedia: Boolean = false,
    val shuffleEnabled: Boolean = false,
    val repeatMode: Int = Player.REPEAT_MODE_OFF,
    val queueSize: Int = 0,
    val currentQueueIndex: Int = 0,
    /** The playing item's media id, which is its [Track.id]; null when nothing is loaded. */
    val currentMediaId: String? = null,
    /** Why playback stopped, when it stopped on an error; null otherwise. */
    val errorMessage: String? = null
)

/** One item of the play queue, as the queue list shows it. */
data class QueueEntry(
    /** Position in the player's item list: what [PlayerViewModel.skipToQueueItem] takes. */
    val index: Int,
    val mediaId: String,
    val title: String,
    val artist: String?,
    val artworkUri: String?,
    val durationMs: Long?
)

class PlayerViewModel(app: Application) : AndroidViewModel(app) {

    private val _uiState = MutableStateFlow(PlayerUiState())
    val uiState: StateFlow<PlayerUiState> = _uiState.asStateFlow()

    /** The queue in the order it will play (shuffle order when shuffle is on). */
    private val _queue = MutableStateFlow<List<QueueEntry>>(emptyList())
    val queue: StateFlow<List<QueueEntry>> = _queue.asStateFlow()

    private val favorites = (app as JellyDjApplication).appContainer.favoritesRepository

    /** Whether the playing track is hearted (a Jellyfin favourite). */
    val isCurrentFavorite: StateFlow<Boolean> =
        combine(_uiState.map { it.currentMediaId }.distinctUntilChanged(), favorites.favorites) { id, favs ->
            id != null && favs[id] == true
        }.stateIn(viewModelScope, SharingStarted.Eagerly, false)

    /** Messages for hearts that didn't save. */
    val favoriteErrors: SharedFlow<String> = favorites.errors

    private var controller: MediaController? = null
    private lateinit var controllerFuture: ListenableFuture<MediaController>
    private var positionJob: Job? = null

    private val playerListener = object : Player.Listener {
        override fun onIsPlayingChanged(isPlaying: Boolean) {
            controller?.let { syncState(it) }
            if (isPlaying) startPositionPolling() else stopPositionPolling()
        }
        override fun onMediaItemTransition(item: MediaItem?, reason: Int) {
            controller?.let { syncState(it) }
        }
        override fun onPlaybackStateChanged(playbackState: Int) {
            controller?.let { syncState(it) }
        }
        override fun onShuffleModeEnabledChanged(shuffleModeEnabled: Boolean) {
            controller?.let { syncState(it); syncQueue(it) }
        }
        override fun onTimelineChanged(timeline: Timeline, reason: Int) {
            controller?.let { syncState(it); syncQueue(it) }
        }
        override fun onRepeatModeChanged(repeatMode: Int) {
            controller?.let { syncState(it) }
        }
        override fun onPlayerErrorChanged(error: PlaybackException?) {
            controller?.let { syncState(it) }
        }
    }

    init {
        connectToService()
    }

    private fun connectToService() {
        val ctx = getApplication<Application>().applicationContext
        val token = SessionToken(ctx, ComponentName(ctx, JellyDjPlaybackService::class.java))
        controllerFuture = MediaController.Builder(ctx, token).buildAsync()
        controllerFuture.addListener({
            try {
                val mc = controllerFuture.get()
                controller = mc
                mc.addListener(playerListener)
                syncState(mc)
                syncQueue(mc)
                if (mc.isPlaying) startPositionPolling()
            } catch (_: Exception) { }
        }, ContextCompat.getMainExecutor(ctx))
    }

    private fun syncState(mc: MediaController) {
        val meta = mc.mediaMetadata
        _uiState.value = PlayerUiState(
            currentTitle = meta.title?.toString(),
            currentArtist = meta.artist?.toString(),
            currentAlbumTitle = meta.albumTitle?.toString(),
            currentArtworkUri = meta.artworkUri?.toString(),
            isPlaying = mc.isPlaying,
            positionMs = mc.currentPosition.coerceAtLeast(0L),
            durationMs = durationOf(mc),
            hasMedia = mc.mediaItemCount > 0,
            shuffleEnabled = mc.shuffleModeEnabled,
            repeatMode = mc.repeatMode,
            queueSize = mc.mediaItemCount,
            currentQueueIndex = mc.currentMediaItemIndex,
            currentMediaId = mc.currentMediaItem?.mediaId,
            errorMessage = mc.playerError?.let(::describePlaybackError)
        )
    }

    private fun syncQueue(mc: MediaController) {
        val timeline = mc.currentTimeline
        if (timeline.isEmpty) {
            _queue.value = emptyList()
            return
        }
        val shuffle = mc.shuffleModeEnabled
        val order = ArrayList<Int>(timeline.windowCount)
        var i = timeline.getFirstWindowIndex(shuffle)
        while (i != C.INDEX_UNSET && order.size < timeline.windowCount) {
            order += i
            i = timeline.getNextWindowIndex(i, Player.REPEAT_MODE_OFF, shuffle)
        }
        _queue.value = order.map { idx ->
            val item = mc.getMediaItemAt(idx)
            val meta = item.mediaMetadata
            QueueEntry(
                index = idx,
                mediaId = item.mediaId,
                title = meta.title?.toString() ?: "Unknown track",
                artist = meta.artist?.toString(),
                artworkUri = meta.artworkUri?.toString(),
                durationMs = meta.durationMs
            )
        }
    }

    /**
     * After an error the player sits in STATE_IDLE and ignores play/skip until
     * it is prepared again — which made every control look dead.
     */
    private fun recoverIfFailed(mc: MediaController) {
        if (mc.playbackState == Player.STATE_IDLE && mc.mediaItemCount > 0) mc.prepare()
    }

    /**
     * Player duration once the stream reports it; until then (or for transcoded
     * streams that never do) the track length from the library metadata.
     */
    private fun durationOf(mc: MediaController): Long {
        val d = mc.duration
        if (d != C.TIME_UNSET && d > 0) return d
        return mc.mediaMetadata.durationMs ?: 0L
    }

    private fun startPositionPolling() {
        positionJob?.cancel()
        positionJob = viewModelScope.launch {
            while (isActive) {
                delay(500)
                val mc = controller ?: break
                if (!mc.isPlaying) break
                _uiState.update {
                    it.copy(positionMs = mc.currentPosition.coerceAtLeast(0L), durationMs = durationOf(mc))
                }
            }
        }
    }

    private fun stopPositionPolling() {
        positionJob?.cancel()
    }

    fun togglePlayPause() {
        val mc = controller ?: return
        if (mc.isPlaying) mc.pause() else { recoverIfFailed(mc); mc.play() }
    }

    fun next() {
        val mc = controller ?: return
        val nextIndex = mc.nextMediaItemIndex
        if (nextIndex != C.INDEX_UNSET) {
            mc.getMediaItemAt(nextIndex).mediaMetadata.let { meta ->
                _uiState.update { s ->
                    s.copy(
                        currentTitle = meta.title?.toString() ?: s.currentTitle,
                        currentArtist = meta.artist?.toString() ?: s.currentArtist,
                        currentAlbumTitle = meta.albumTitle?.toString() ?: s.currentAlbumTitle,
                        currentArtworkUri = meta.artworkUri?.toString(),
                        currentQueueIndex = nextIndex,
                        currentMediaId = mc.getMediaItemAt(nextIndex).mediaId,
                        positionMs = 0L
                    )
                }
            }
        }
        mc.seekToNextMediaItem()
        recoverIfFailed(mc)
    }

    fun previous() {
        val mc = controller ?: return
        val prevIndex = mc.previousMediaItemIndex
        if (prevIndex != C.INDEX_UNSET && mc.currentPosition <= 3000L) {
            mc.getMediaItemAt(prevIndex).mediaMetadata.let { meta ->
                _uiState.update { s ->
                    s.copy(
                        currentTitle = meta.title?.toString() ?: s.currentTitle,
                        currentArtist = meta.artist?.toString() ?: s.currentArtist,
                        currentAlbumTitle = meta.albumTitle?.toString() ?: s.currentAlbumTitle,
                        currentArtworkUri = meta.artworkUri?.toString(),
                        currentQueueIndex = prevIndex,
                        currentMediaId = mc.getMediaItemAt(prevIndex).mediaId,
                        positionMs = 0L
                    )
                }
            }
        } else {
            _uiState.update { it.copy(positionMs = 0L) }
        }
        mc.seekToPreviousMediaItem()
        recoverIfFailed(mc)
    }

    fun seekTo(ms: Long) = controller?.seekTo(ms)

    /** Heart or un-heart the playing track in Jellyfin. */
    fun toggleFavorite() {
        val id = _uiState.value.currentMediaId?.takeIf { it.isNotBlank() } ?: return
        viewModelScope.launch { favorites.toggle(id) }
    }

    /** Jump to an item already in the queue, keeping the rest of the queue as it is. */
    fun skipToQueueItem(index: Int) {
        val mc = controller ?: return
        if (index !in 0 until mc.mediaItemCount) return
        mc.seekToDefaultPosition(index)
        recoverIfFailed(mc)
        mc.play()
    }

    fun toggleShuffle() {
        val mc = controller ?: return
        mc.shuffleModeEnabled = !mc.shuffleModeEnabled
    }

    fun toggleRepeat() {
        val mc = controller ?: return
        mc.repeatMode = when (mc.repeatMode) {
            Player.REPEAT_MODE_OFF -> Player.REPEAT_MODE_ALL
            Player.REPEAT_MODE_ALL -> Player.REPEAT_MODE_ONE
            else -> Player.REPEAT_MODE_OFF
        }
    }

    fun playQueue(tracks: List<Track>, startIndex: Int, context: String? = PlayContext.LIBRARY) {
        val mc = controller ?: return
        val items = tracks.filter { it.streamUrl.isNotBlank() }.map { it.toPlayableMediaItem(context) }
        if (items.isEmpty()) return
        val idx = startIndex.coerceIn(0, items.lastIndex)
        mc.stop()
        mc.setMediaItems(items, idx, 0L)
        mc.prepare()
        mc.play()
    }

    fun playNow(track: Track) = playQueue(listOf(track), 0)

    override fun onCleared() {
        stopPositionPolling()
        controller?.removeListener(playerListener)
        if (::controllerFuture.isInitialized) {
            MediaController.releaseFuture(controllerFuture)
        }
    }
}

/** A short, user-facing reason for a playback failure. */
internal fun describePlaybackError(error: PlaybackException): String {
    var cause: Throwable? = error
    while (cause != null) {
        if (cause is HttpDataSource.InvalidResponseCodeException) {
            return when (cause.responseCode) {
                403 -> "Jellyfin session expired — sign out and sign in again to play music"
                401 -> "Signed out — sign in again to play music"
                404 -> "Track not found on the server"
                else -> "Server error ${cause.responseCode} loading this track"
            }
        }
        cause = cause.cause
    }
    return when (error.errorCode) {
        PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_FAILED,
        PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_TIMEOUT -> "Can't reach the server"
        else -> "Couldn't play this track"
    }
}

internal fun Track.toMediaItem(): MediaItem = toPlayableMediaItem(PlayContext.LIBRARY)
