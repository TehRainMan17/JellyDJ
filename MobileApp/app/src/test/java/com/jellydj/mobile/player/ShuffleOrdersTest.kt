package com.jellydj.mobile.player

import com.jellydj.mobile.core.model.Track
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.random.Random

class ShuffleOrdersTest {

    private fun track(id: String, artist: String, album: String = "Album$id") =
        Track(id, "T$id", artist, album, 180_000, "url://$id", "jf$id")

    private val playlist = (1..12).map { track("$it", "Artist${it % 4}") }

    // ── currentFirst ────────────────────────────────────────────────────────

    @Test
    fun currentFirst_startsWithCurrentAndCoversEveryIndex() {
        for (current in 0 until 10) {
            val order = ShuffleOrders.currentFirst(10, current, Random(current.toLong()))
            assertEquals(current, order[0])
            assertTrue(ShuffleOrders.isValid(order, 10))
        }
    }

    @Test
    fun currentFirst_restIsShuffled() {
        val order = ShuffleOrders.currentFirst(30, 0, Random(7))
        assertNotEquals((0 until 30).toList(), order.toList())
    }

    @Test
    fun currentFirst_edgeCases() {
        assertArrayEquals(IntArray(0), ShuffleOrders.currentFirst(0, 0))
        assertArrayEquals(intArrayOf(0), ShuffleOrders.currentFirst(1, 0))
        // An out-of-range current (e.g. C.INDEX_UNSET) is clamped, never dropped.
        val clamped = ShuffleOrders.currentFirst(5, -1, Random(1))
        assertEquals(0, clamped[0])
        assertTrue(ShuffleOrders.isValid(clamped, 5))
        assertEquals(4, ShuffleOrders.currentFirst(5, 99, Random(1))[0])
    }

    // ── smart ──────────────────────────────────────────────────────────────

    @Test
    fun smart_isAPermutationOfThePlaylist() {
        val order = ShuffleOrders.smart(playlist, seed = 42L)
        assertTrue(ShuffleOrders.isValid(order, playlist.size))
    }

    @Test
    fun smart_matchesSmartShuffleEngineOrder() {
        val engine = SmartShuffleEngine().shuffle(playlist, seed = 42L).map { it.id }
        val order = ShuffleOrders.smart(playlist, seed = 42L).map { playlist[it].id }
        assertEquals(engine, order)
    }

    @Test
    fun smart_keepsDuplicateSongs() {
        // The same song listed twice (equal Track values) must play twice.
        val dupes = listOf(track("1", "A"), track("2", "B"), track("1", "A"), track("3", "C"))
        val order = ShuffleOrders.smart(dupes, seed = 3L)
        assertTrue(ShuffleOrders.isValid(order, dupes.size))
    }

    @Test
    fun smart_smallAndEmptyPlaylists() {
        assertArrayEquals(IntArray(0), ShuffleOrders.smart(emptyList()))
        assertArrayEquals(intArrayOf(0), ShuffleOrders.smart(listOf(track("1", "A"))))
        assertTrue(ShuffleOrders.isValid(ShuffleOrders.smart(playlist.take(2), seed = 1L), 2))
    }

    // ── isValid ────────────────────────────────────────────────────────────

    @Test
    fun isValid_rejectsWrongSizeRepeatsAndOutOfRange() {
        assertTrue(ShuffleOrders.isValid(intArrayOf(2, 0, 1), 3))
        assertFalse(ShuffleOrders.isValid(intArrayOf(0, 1), 3))
        assertFalse(ShuffleOrders.isValid(intArrayOf(0, 0, 1), 3))
        assertFalse(ShuffleOrders.isValid(intArrayOf(0, 1, 3), 3))
    }
}
