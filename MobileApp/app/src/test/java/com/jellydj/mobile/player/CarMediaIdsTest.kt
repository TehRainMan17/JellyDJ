package com.jellydj.mobile.player

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class CarMediaIdsTest {

    @Test
    fun playlistTrack_roundTrips() {
        val id = CarMediaIds.playlistTrack("abc123", 7)
        assertEquals("ptrack:abc123:7", id)
        assertEquals("abc123" to 7, CarMediaIds.parsePlaylistTrack(id))
    }

    @Test
    fun playlistTrack_playlistIdMayContainColons() {
        assertEquals("a:b" to 3, CarMediaIds.parsePlaylistTrack(CarMediaIds.playlistTrack("a:b", 3)))
    }

    @Test
    fun parsePlaylistTrack_rejectsMalformedIds() {
        assertNull(CarMediaIds.parsePlaylistTrack("playlist:abc"))
        assertNull(CarMediaIds.parsePlaylistTrack("ptrack:abc"))
        assertNull(CarMediaIds.parsePlaylistTrack("ptrack::4"))
        assertNull(CarMediaIds.parsePlaylistTrack("ptrack:abc:x"))
        assertNull(CarMediaIds.parsePlaylistTrack("ptrack:abc:-1"))
    }

    @Test
    fun shuffleAndPlayAllIds() {
        assertEquals("shuffle:abc", CarMediaIds.shuffle("abc"))
        assertEquals("playall:abc", CarMediaIds.playAll("abc"))
    }
}
