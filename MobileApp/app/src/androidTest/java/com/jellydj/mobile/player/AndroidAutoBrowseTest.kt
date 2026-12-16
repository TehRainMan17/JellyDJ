package com.jellydj.mobile.player

import android.content.ComponentName
import android.media.MediaMetadata
import android.media.browse.MediaBrowser
import android.media.session.MediaController
import android.media.session.PlaybackState
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * Drives the playback service exactly the way Android Auto does: through the
 * framework MediaBrowser (the legacy MediaBrowserService protocol), including
 * subscribe() on every node — the call that used to crash the service and leave
 * the car on an endless spinner.
 */
@RunWith(AndroidJUnit4::class)
class AndroidAutoBrowseTest {

    private val ctx = InstrumentationRegistry.getInstrumentation().targetContext
    private val main = Handler(Looper.getMainLooper())
    private lateinit var browser: MediaBrowser
    private val suspended = AtomicBoolean(false)

    @Before
    fun connect() {
        val connected = CountDownLatch(1)
        val failed = AtomicBoolean(false)
        val hints = Bundle().apply { putBoolean("android.service.media.extra.RECENT", false) }
        main.post {
            browser = MediaBrowser(ctx, ComponentName(ctx, JellyDjPlaybackService::class.java),
                object : MediaBrowser.ConnectionCallback() {
                    override fun onConnected() = connected.countDown()
                    override fun onConnectionFailed() { failed.set(true); connected.countDown() }
                    override fun onConnectionSuspended() { suspended.set(true) }
                }, hints)
            browser.connect()
        }
        assertTrue("service never connected", connected.await(20, TimeUnit.SECONDS))
        assertTrue("connection failed", !failed.get())
    }

    @After
    fun disconnect() {
        main.post { browser.disconnect() }
    }

    private fun children(parentId: String): List<MediaBrowser.MediaItem>? {
        val done = CountDownLatch(1)
        val result = AtomicReference<List<MediaBrowser.MediaItem>?>(null)
        main.post {
            browser.subscribe(parentId, object : MediaBrowser.SubscriptionCallback() {
                override fun onChildrenLoaded(id: String, items: MutableList<MediaBrowser.MediaItem>) {
                    result.set(items.toList()); done.countDown()
                }
                override fun onError(id: String) = done.countDown()
            })
        }
        done.await(25, TimeUnit.SECONDS)
        main.post { runCatching { browser.unsubscribe(parentId) } }
        return result.get()
    }

    private fun item(id: String): Boolean {
        val done = CountDownLatch(1)
        main.post {
            browser.getItem(id, object : MediaBrowser.ItemCallback() {
                override fun onItemLoaded(item: MediaBrowser.MediaItem?) = done.countDown()
                override fun onError(itemId: String) = done.countDown()
            })
        }
        return done.await(10, TimeUnit.SECONDS)
    }

    @Test
    fun rootHasFourTabsAndEveryNodeCanBeSubscribed() {
        val root = browser.root
        assertNotNull(root)
        val tabs = children(root)
        assertNotNull("root children never loaded", tabs)
        assertEquals(listOf("for_you", "recent", "artists", "playlists"), tabs!!.map { it.mediaId!! })
        assertTrue(tabs.all { it.isBrowsable })

        for (tab in tabs) {
            val kids = children(tab.mediaId!!)
            assertNotNull("tab ${tab.mediaId} never loaded", kids)
            // getItem on tabs + first children must answer (not crash)
            assertTrue(item(tab.mediaId!!))
            kids!!.take(3).forEach { assertTrue(item(it.mediaId!!)) }
        }
        assertTrue(item(root))
        assertTrue(item("does-not-exist"))
        Thread.sleep(1500)
        assertTrue("service crashed during browse", !suspended.get() && browser.isConnected)
    }

    /** Only meaningful on a signed-in device: tap a mix the way the car does. */
    @Test
    fun tappingAMixStartsPlayback() {
        val forYou = children("for_you") ?: emptyList()
        val mix = forYou.firstOrNull { it.isPlayable && it.mediaId!!.startsWith("mix:") }
        assumeTrue("not signed in / no mixes on this device", mix != null)

        val state = AtomicReference<Int>(PlaybackState.STATE_NONE)
        val started = CountDownLatch(1)
        val title = AtomicReference<String?>(null)
        main.post {
            val controller = MediaController(ctx, browser.sessionToken)
            controller.registerCallback(object : MediaController.Callback() {
                override fun onPlaybackStateChanged(s: PlaybackState?) {
                    state.set(s?.state ?: PlaybackState.STATE_NONE)
                    if (s?.state == PlaybackState.STATE_PLAYING) started.countDown()
                }
                override fun onMetadataChanged(m: MediaMetadata?) {
                    title.set(m?.getString(MediaMetadata.METADATA_KEY_TITLE))
                }
            }, main)
            controller.transportControls.playFromMediaId(mix!!.mediaId, null)
        }
        assertTrue("mix never started playing (last state ${state.get()})", started.await(30, TimeUnit.SECONDS))
        assertNotNull(title.get())
        main.post { MediaController(ctx, browser.sessionToken).transportControls.pause() }
        Thread.sleep(500)
        assertTrue("service crashed after tap", !suspended.get())
    }
}
