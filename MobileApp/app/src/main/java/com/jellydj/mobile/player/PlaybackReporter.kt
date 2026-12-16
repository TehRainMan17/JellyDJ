package com.jellydj.mobile.player

import android.util.Log
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import com.jellydj.mobile.core.network.JellyDjApi
import com.jellydj.mobile.core.network.PlaybackReportDto
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.UUID

/**
 * Reports playback (start / progress / stop) to JellyDJ, which forwards it to Jellyfin.
 *
 * This is what makes the app *learn*: Jellyfin updates play counts (visible in every
 * client) and fires its webhook, which JellyDJ turns into completion/skip evidence for the
 * taste model. Each start carries a context ("jellydj:mix:your_mix") so plays of tracks
 * JellyDJ itself served can be weighted differently from things you searched for.
 *
 * Before this existed, nothing played in the app — or in the car — was ever recorded.
 */
class PlaybackReporter(
    private val player: Player,
    private val api: JellyDjApi,
    private val scope: CoroutineScope,
) : Player.Listener {

    private var currentId: String? = null
    private var currentDurationMs: Long = 0
    private var lastPositionMs: Long = 0
    private var playSessionId: String = UUID.randomUUID().toString()
    private var ticker: Job? = null

    fun attach() {
        player.addListener(this)
        player.currentMediaItem?.let { if (player.isPlaying) begin(it) }
    }

    fun detach() {
        player.removeListener(this)
        finish(lastPositionMs)
        ticker?.cancel()
    }

    override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) {
        // A track that auto-advanced was listened to the end.
        val endPos = if (reason == Player.MEDIA_ITEM_TRANSITION_REASON_AUTO && currentDurationMs > 0)
            currentDurationMs else lastPositionMs
        finish(endPos)
        if (mediaItem != null) begin(mediaItem)
    }

    override fun onIsPlayingChanged(isPlaying: Boolean) {
        val id = currentId
        if (id == null) {
            if (isPlaying) player.currentMediaItem?.let { begin(it) }
            return
        }
        lastPositionMs = player.currentPosition
        send("progress", id, lastPositionMs, paused = !isPlaying)
        if (isPlaying) startTicker() else ticker?.cancel()
    }

    override fun onPlaybackStateChanged(playbackState: Int) {
        if (playbackState == Player.STATE_ENDED) finish(if (currentDurationMs > 0) currentDurationMs else lastPositionMs)
    }

    private fun begin(item: MediaItem) {
        if (item.mediaId.isBlank() || item.mediaId == currentId) return
        currentId = item.mediaId
        currentDurationMs = player.duration.takeIf { it > 0 } ?: 0
        lastPositionMs = 0
        playSessionId = UUID.randomUUID().toString()
        val context = item.mediaMetadata.extras?.getString(EXTRA_CONTEXT)
        send("start", item.mediaId, 0, context = context)
        startTicker()
    }

    private fun finish(positionMs: Long) {
        val id = currentId ?: return
        currentId = null
        ticker?.cancel()
        send("stop", id, positionMs)
    }

    private fun startTicker() {
        ticker?.cancel()
        ticker = scope.launch {
            var n = 0
            while (isActive) {
                delay(TICK_MS)
                lastPositionMs = player.currentPosition
                player.duration.takeIf { it > 0 }?.let { currentDurationMs = it }
                if (++n % (PROGRESS_EVERY_MS / TICK_MS).toInt() == 0) {
                    currentId?.let { send("progress", it, lastPositionMs, paused = !player.isPlaying) }
                }
            }
        }
    }

    private fun send(kind: String, id: String, positionMs: Long, paused: Boolean = false, context: String? = null) {
        val body = PlaybackReportDto(item_id = id, position_ms = positionMs, is_paused = paused,
            context = context, play_session_id = playSessionId)
        scope.launch(Dispatchers.IO) {
            try {
                when (kind) {
                    "start" -> api.playbackStart(body)
                    "progress" -> api.playbackProgress(body)
                    else -> api.playbackStop(body)
                }
            } catch (e: Exception) {
                Log.d(TAG, "playback $kind report failed: ${e.message}")
            }
        }
    }

    companion object {
        const val EXTRA_CONTEXT = "jellydj_context"
        private const val TAG = "PlaybackReporter"
        private const val TICK_MS = 2_000L
        private const val PROGRESS_EVERY_MS = 14_000L
    }
}
