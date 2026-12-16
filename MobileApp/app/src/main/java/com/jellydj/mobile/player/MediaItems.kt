package com.jellydj.mobile.player

import android.net.Uri
import android.os.Bundle
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import com.jellydj.mobile.core.model.Track

/** Context strings understood by the backend (services/playback_context.py). */
object PlayContext {
    fun mix(key: String) = "jellydj:mix:$key"
    const val RADIO = "jellydj:radio:artist"
    const val TRACK_RADIO = "jellydj:radio:track"
    const val ALBUM = "jellydj:album"
    const val PLAYLIST = "jellydj:playlist"
    const val VOICE = "jellydj:voice"
    const val SEARCH = "jellydj:search"
    const val LIBRARY = "jellydj:library"
}

/** A fully-resolved, playable MediaItem (URI + metadata + play context). */
fun Track.toPlayableMediaItem(context: String? = null): MediaItem {
    val extras = Bundle().apply {
        putInt("android.media.browse.CONTENT_STYLE_PLAYABLE_HINT", 1)
        if (context != null) putString(PlaybackReporter.EXTRA_CONTEXT, context)
    }
    return MediaItem.Builder()
        .setMediaId(id)
        .setUri(streamUrl)
        .setMediaMetadata(
            MediaMetadata.Builder()
                .setTitle(title)
                .setArtist(artist)
                .setAlbumTitle(album)
                .setSubtitle(artist)
                .setIsBrowsable(false)
                .setIsPlayable(true)
                .setMediaType(MediaMetadata.MEDIA_TYPE_MUSIC)
                .setDurationMs(durationMs.takeIf { it > 0 })
                .setArtworkUri(imageUrl?.takeIf { it.isNotBlank() }?.let { Uri.parse(it) })
                .setExtras(extras)
                .build()
        )
        .build()
}
