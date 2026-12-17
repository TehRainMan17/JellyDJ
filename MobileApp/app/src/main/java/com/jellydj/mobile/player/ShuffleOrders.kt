package com.jellydj.mobile.player

import com.jellydj.mobile.core.model.Track
import kotlin.random.Random

/**
 * Shuffle orders for the player's shuffle mode, as arrays of queue indices in the order
 * they will play.
 *
 * ExoPlayer makes a random shuffle order when shuffle is turned on or the queue is
 * replaced, but it does not put the current song first. With repeat off, every song that
 * lands before the current one in that order is silently skipped. These orders always start
 * with the song that is playing, so the whole queue plays.
 */
object ShuffleOrders {

    /** [current] first, then the other indices of a [count]-long queue in random order. */
    fun currentFirst(count: Int, current: Int, random: Random = Random.Default): IntArray {
        if (count <= 0) return IntArray(0)
        val start = current.coerceIn(0, count - 1)
        val rest = (0 until count).filter { it != start }.shuffled(random)
        return (listOf(start) + rest).toIntArray()
    }

    /**
     * Smart Shuffle as an index order: [SmartShuffleEngine] spaces out artists and albums,
     * and this maps its result back to positions in [tracks], so the queue itself can stay
     * in playlist order (turning shuffle off then returns to it).
     */
    fun smart(tracks: List<Track>, seed: Long = System.nanoTime()): IntArray {
        val shuffled = SmartShuffleEngine().shuffle(tracks, seed)
        val unused = tracks.indices.toMutableList()
        val order = ArrayList<Int>(tracks.size)
        for (t in shuffled) {
            // Same object first; equal-but-separate duplicates (a song listed twice) next.
            val pos = unused.indexOfFirst { tracks[it] === t }.takeIf { it >= 0 }
                ?: unused.indexOfFirst { tracks[it] == t }.takeIf { it >= 0 }
                ?: continue
            order += unused.removeAt(pos)
        }
        order += unused  // never drop a song, whatever the engine returned
        return order.toIntArray()
    }

    /** True if [order] is a permutation of 0 until [count]. */
    fun isValid(order: IntArray, count: Int): Boolean =
        order.size == count && order.sorted() == (0 until count).toList()
}
