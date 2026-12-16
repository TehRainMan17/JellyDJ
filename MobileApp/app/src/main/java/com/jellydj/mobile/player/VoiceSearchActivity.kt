package com.jellydj.mobile.player

import android.app.Activity
import android.app.SearchManager
import android.content.ComponentName
import android.content.Intent
import android.os.Bundle
import android.provider.MediaStore
import androidx.media3.common.MediaItem
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken

/**
 * Invisible entry point for "Hey Google / Gemini, play <X> on JellyDJ".
 *
 * Assistant only offers an app as a music provider if it handles
 * MEDIA_PLAY_FROM_SEARCH. We hand the query to the playback service as a
 * search-request MediaItem (its onAddMediaItems resolves it via
 * /api/mobile/voice: artist → radio, album, song → radio, mix name, or
 * Your Mix for "play music"), start playback and close immediately.
 */
class VoiceSearchActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        handle(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handle(intent)
    }

    private fun handle(intent: Intent?) {
        val query = voiceQuery(intent)
        val token = SessionToken(applicationContext, ComponentName(applicationContext, JellyDjPlaybackService::class.java))
        val future = MediaController.Builder(applicationContext, token).buildAsync()
        future.addListener({
            runCatching {
                val controller = future.get()
                controller.setMediaItem(searchItem(query))
                controller.prepare()
                controller.play()
                // Release after the service has had time to resolve + start; it keeps playing.
                android.os.Handler(android.os.Looper.getMainLooper())
                    .postDelayed({ controller.release() }, 15_000)
            }
        }, androidx.core.content.ContextCompat.getMainExecutor(applicationContext))
        finish()
    }

    companion object {
        /** Builds the query from Assistant's extras (query, or artist/album/title focus). */
        fun voiceQuery(intent: Intent?): String {
            if (intent == null) return ""
            val q = intent.getStringExtra(SearchManager.QUERY).orEmpty().trim()
            if (q.isNotEmpty()) return q
            return listOfNotNull(
                intent.getStringExtra(MediaStore.EXTRA_MEDIA_TITLE),
                intent.getStringExtra(MediaStore.EXTRA_MEDIA_ALBUM),
                intent.getStringExtra(MediaStore.EXTRA_MEDIA_ARTIST),
            ).firstOrNull { it.isNotBlank() }.orEmpty().trim()
        }

        fun searchItem(query: String): MediaItem = MediaItem.Builder()
            .setMediaId("")
            .setRequestMetadata(MediaItem.RequestMetadata.Builder().setSearchQuery(query).build())
            .build()
    }
}
