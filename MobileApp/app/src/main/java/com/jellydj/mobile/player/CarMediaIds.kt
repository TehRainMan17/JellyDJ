package com.jellydj.mobile.player

/**
 * Media ids for what Android Auto shows inside a playlist. Opening a playlist in the car
 * lists "Shuffle", "Play in order", then its songs:
 *
 *   shuffle:<playlistId>         Smart Shuffle the playlist (shuffle mode turns on)
 *   playall:<playlistId>         the playlist in its own order (shuffle mode turns off)
 *   ptrack:<playlistId>:<index>  play the playlist starting at that song
 *
 * A song inside a playlist gets a ptrack id, not its Jellyfin id, so tapping it plays the
 * whole playlist from there instead of that one song alone.
 */
object CarMediaIds {
    const val SHUFFLE_PREFIX = "shuffle:"
    const val PLAY_ALL_PREFIX = "playall:"
    const val PLAYLIST_TRACK_PREFIX = "ptrack:"

    fun shuffle(playlistId: String) = "$SHUFFLE_PREFIX$playlistId"
    fun playAll(playlistId: String) = "$PLAY_ALL_PREFIX$playlistId"
    fun playlistTrack(playlistId: String, index: Int) = "$PLAYLIST_TRACK_PREFIX$playlistId:$index"

    /** (playlistId, index) from a ptrack id, or null if it isn't a valid one. */
    fun parsePlaylistTrack(id: String): Pair<String, Int>? {
        if (!id.startsWith(PLAYLIST_TRACK_PREFIX)) return null
        val body = id.removePrefix(PLAYLIST_TRACK_PREFIX)
        val colon = body.lastIndexOf(':')
        if (colon <= 0) return null
        val index = body.substring(colon + 1).toIntOrNull()?.takeIf { it >= 0 } ?: return null
        return body.substring(0, colon) to index
    }
}
