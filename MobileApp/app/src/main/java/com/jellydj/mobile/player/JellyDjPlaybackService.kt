package com.jellydj.mobile.player

import android.app.PendingIntent
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.util.Log
import androidx.annotation.OptIn
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DataSourceBitmapLoader
import androidx.media3.datasource.cache.CacheDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.exoplayer.source.ShuffleOrder.DefaultShuffleOrder
import androidx.media3.session.CommandButton
import androidx.media3.session.DefaultMediaNotificationProvider
import androidx.media3.session.LibraryResult
import androidx.media3.session.MediaLibraryService
import androidx.media3.session.MediaLibraryService.LibraryParams
import androidx.media3.session.MediaLibraryService.MediaLibrarySession
import androidx.media3.session.MediaSession
import androidx.media3.session.SessionCommand
import androidx.media3.session.SessionResult
import com.google.common.collect.ImmutableList
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture
import com.jellydj.mobile.JellyDjApplication
import com.jellydj.mobile.MainActivity
import com.jellydj.mobile.R
import com.jellydj.mobile.core.debug.AaTelemetry
import com.jellydj.mobile.core.model.Track
import com.jellydj.mobile.core.network.HomeDto
import com.jellydj.mobile.player.CarMediaIds.PLAYLIST_TRACK_PREFIX
import com.jellydj.mobile.player.CarMediaIds.PLAY_ALL_PREFIX
import com.jellydj.mobile.player.CarMediaIds.SHUFFLE_PREFIX
import kotlinx.coroutines.CoroutineExceptionHandler
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.guava.future
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout

/**
 * Playback + Android Auto browse service.
 *
 * Browse tree (Android Auto shows the four root children as tabs):
 *
 *   For You    Smart Mixes (Your Mix, Daily Mixes, Discover Weekly, …) — tap = play
 *   Recent     Jump back in + recently added albums                     — tap = play album
 *   Artists    Your top artists                                         — tap = artist radio
 *   Playlists  Jellyfin playlists                                       — tap = open
 *
 * Every "container" (mix:, album:, artist:) is a *playable* item; when Android Auto hands
 * it back, onAddMediaItems expands it into its tracks. That's what makes the car one-tap:
 * pick a tile, music starts. Playlists are the exception: a playlist opens to "Shuffle",
 * "Play in order" and its songs (ids in CarMediaIds), handled in onSetMediaItems.
 *
 * Shuffle: the player gets a shuffle button beside the heart. Whenever shuffle turns on or
 * the queue is replaced while it is on, the shuffle order is rebuilt to start with the
 * playing song (ShuffleOrders), so no song is skipped.
 *
 * Heart: the playing track gets a heart button (Android Auto, notification, lock screen)
 * that toggles it as a Jellyfin favourite, shared with the app's own heart through
 * FavoritesRepository.
 *
 * Car start: when Android Auto (or a Bluetooth play button) asks to play with an empty
 * queue, onPlaybackResumption resumes the last queue if it's recent, otherwise starts a
 * freshly built "Your Mix".
 */
@OptIn(UnstableApi::class)
class JellyDjPlaybackService : MediaLibraryService() {

    private lateinit var player: ExoPlayer
    private var session: MediaLibrarySession? = null
    private lateinit var resumeStore: PlaybackResumeStore
    private var audioEffects: AudioEffectsController? = null
    private var reporter: PlaybackReporter? = null
    // Never let a background failure (network, parsing) kill the service while a car
    // is attached — log it and carry on.
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main +
        CoroutineExceptionHandler { _, e ->
            Log.w(TAG, "background task failed", e)
            AaTelemetry.log("service_coroutine_error", mapOf("error" to (e.message ?: e.javaClass.name)))
        })

    // mediaId → fully-resolved playable item. Media3 strips URIs when a controller (Android
    // Auto) hands a tapped item back, so we re-attach them in onAddMediaItems.
    private val playableById = mutableMapOf<String, MediaItem>()

    // Playlist tracks, briefly cached: opening a playlist in the car and then tapping
    // "Shuffle" or a song would otherwise fetch the same playlist twice.
    private val playlistCache = mutableMapOf<String, Pair<Long, List<Track>>>()

    // Smart Shuffle order for the queue "Shuffle" is about to set; applied once it lands.
    private var pendingShuffleOrder: IntArray? = null
    private var queueReplaced = false

    private val container get() = (application as JellyDjApplication).appContainer

    override fun onCreate() {
        super.onCreate()
        AaTelemetry.log("service_oncreate")
        resumeStore = PlaybackResumeStore(this)

        val upstream = container.audioDataSourceFactory
        val cache = container.simpleCache
        val sourceFactory = if (cache != null) {
            DefaultMediaSourceFactory(
                CacheDataSource.Factory().setCache(cache).setUpstreamDataSourceFactory(upstream)
                    .setFlags(CacheDataSource.FLAG_IGNORE_CACHE_ON_ERROR)
            )
        } else DefaultMediaSourceFactory(upstream)

        player = ExoPlayer.Builder(this)
            .setMediaSourceFactory(sourceFactory)
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(C.USAGE_MEDIA)
                    .setContentType(C.AUDIO_CONTENT_TYPE_MUSIC)
                    .build(),
                /* handleAudioFocus = */ true
            )
            .setHandleAudioBecomingNoisy(true)
            .build()

        initAudioEffects()
        observeQueueForResume()
        reporter = PlaybackReporter(player, container.api, scope).also { it.attach() }

        // Refresh the session token early so the first car browse doesn't wait on it.
        scope.launch(Dispatchers.IO) {
            if (container.sessionStore.read() != null) {
                runCatching { container.authRepository.refreshSession() }
                runCatching { container.homeRepository.home() }
            }
        }

        val sessionActivity = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).apply { flags = Intent.FLAG_ACTIVITY_SINGLE_TOP },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        session = MediaLibrarySession.Builder(this, player, Callback())
            .setBitmapLoader(DataSourceBitmapLoader(this))   // artwork URLs are signed + token-less
            .setSessionActivity(sessionActivity)
            .build()

        setMediaNotificationProvider(
            DefaultMediaNotificationProvider.Builder(this)
                .setChannelName(R.string.playback_channel_name)
                .build()
                .apply { setSmallIcon(R.drawable.ic_notification) }
        )

        observeFavorites()
        observeShuffle()

        // Keep the car's "For You" tab fresh: when the feed changes, tell browsers.
        scope.launch {
            container.homeRepository.feed.collect { feed ->
                if (feed != null) {
                    session?.notifyChildrenChanged(FOR_YOU_ID, feed.mixes.size, null)
                    session?.notifyChildrenChanged(RECENT_ID, feed.recently_added.size, null)
                }
            }
        }
    }

    // ── Session callback ────────────────────────────────────────────────────

    private inner class Callback : MediaLibrarySession.Callback {

        /** Every controller (Android Auto, the notification, the app) may use heart and shuffle. */
        override fun onConnect(
            session: MediaSession,
            controller: MediaSession.ControllerInfo
        ): MediaSession.ConnectionResult {
            val commands = MediaSession.ConnectionResult.DEFAULT_SESSION_AND_LIBRARY_COMMANDS
                .buildUpon().add(FAVORITE_COMMAND).add(SHUFFLE_COMMAND).build()
            return MediaSession.ConnectionResult.AcceptedResultBuilder(session)
                .setAvailableSessionCommands(commands)
                .setCustomLayout(playerLayout())
                .build()
        }

        override fun onCustomCommand(
            session: MediaSession,
            controller: MediaSession.ControllerInfo,
            customCommand: SessionCommand,
            args: Bundle
        ): ListenableFuture<SessionResult> {
            if (customCommand.customAction == SHUFFLE_ACTION) {
                player.shuffleModeEnabled = !player.shuffleModeEnabled
                AaTelemetry.log("shuffle_toggle", mapOf("caller" to controller.packageName,
                    "on" to player.shuffleModeEnabled))
                return Futures.immediateFuture(SessionResult(SessionResult.RESULT_SUCCESS))
            }
            if (customCommand.customAction != FAVORITE_ACTION) {
                return super.onCustomCommand(session, controller, customCommand, args)
            }
            val id = heartableId()
                ?: return Futures.immediateFuture(SessionResult(SessionResult.RESULT_ERROR_BAD_VALUE))
            AaTelemetry.log("favorite_toggle", mapOf("caller" to controller.packageName))
            scope.launch { container.favoritesRepository.toggle(id) }
            return Futures.immediateFuture(SessionResult(SessionResult.RESULT_SUCCESS))
        }

        override fun onGetLibraryRoot(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            params: LibraryParams?
        ): ListenableFuture<LibraryResult<MediaItem>> {
            AaTelemetry.log("get_root", mapOf("caller" to browser.packageName, "recent" to (params?.isRecent == true)))
            val extras = Bundle().apply {
                putBoolean("android.media.browse.CONTENT_STYLE_SUPPORTED", true)
                putInt("android.media.browse.CONTENT_STYLE_BROWSABLE_HINT", STYLE_GRID)
                putInt("android.media.browse.CONTENT_STYLE_PLAYABLE_HINT", STYLE_LIST)
                putBoolean("android.media.browse.SEARCH_SUPPORTED", true)
            }
            return Futures.immediateFuture(
                LibraryResult.ofItem(rootItem(extras), LibraryParams.Builder().setExtras(extras).build()))
        }

        override fun onGetChildren(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            parentId: String,
            page: Int,
            pageSize: Int,
            params: LibraryParams?
        ): ListenableFuture<LibraryResult<ImmutableList<MediaItem>>> = scope.future {
            try {
                val items = if (parentId == ROOT_ID) rootChildren()
                else withTimeout(BROWSE_TIMEOUT_MS) { children(parentId) }
                LibraryResult.ofItemList(ImmutableList.copyOf(paged(items, page, pageSize)), params)
            } catch (e: Throwable) {
                Log.w(TAG, "browse '$parentId' failed: ${e.message}")
                AaTelemetry.log("browse_error", mapOf("parent" to parentId, "error" to (e.message ?: e.javaClass.name)))
                LibraryResult.ofItemList(ImmutableList.of(messageItem(errorMessage())), params)
            }
        }

        /**
         * Android Auto subscribes to every node it shows. Media3's default onSubscribe
         * looks the node up via onGetItem and *throws* (crashing the service) unless the
         * item declares isBrowsable/isPlayable — that was the endless-spinner bug.
         * So: subscriptions are always accepted, and onGetItem always returns a fully
         * described item or a clean error, never a bare MediaItem.
         */
        override fun onSubscribe(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            parentId: String,
            params: LibraryParams?
        ): ListenableFuture<LibraryResult<Void>> {
            AaTelemetry.log("subscribe", mapOf("caller" to browser.packageName, "parent" to parentId))
            return Futures.immediateFuture(LibraryResult.ofVoid())
        }

        override fun onGetItem(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            mediaId: String
        ): ListenableFuture<LibraryResult<MediaItem>> {
            val item = runCatching { describeItem(mediaId) }.getOrNull()
            return Futures.immediateFuture(
                if (item != null) LibraryResult.ofItem(item, null)
                else LibraryResult.ofError(LibraryResult.RESULT_ERROR_BAD_VALUE)
            )
        }

        override fun onAddMediaItems(
            mediaSession: MediaSession,
            controller: MediaSession.ControllerInfo,
            mediaItems: MutableList<MediaItem>
        ): ListenableFuture<MutableList<MediaItem>> = scope.future {
            val out = mutableListOf<MediaItem>()
            for (item in mediaItems) {
                val query = item.requestMetadata.searchQuery
                try { when {
                    !query.isNullOrBlank() || (item.mediaId.isBlank() && item.localConfiguration == null) ->
                        out += playVoice(query.orEmpty())
                    isContainer(item.mediaId) -> out += expand(item.mediaId)
                    item.mediaId.startsWith(PLAYLIST_TRACK_PREFIX) ->
                        CarMediaIds.parsePlaylistTrack(item.mediaId)?.let { (pid, i) ->
                            playlistItems(pid).getOrNull(i)?.let { out += it }
                        }
                    item.localConfiguration?.uri != null -> out += item
                    else -> playableById[item.mediaId]?.let { out += it }
                } } catch (e: Exception) {
                    AaTelemetry.log("add_items_error", mapOf("id" to item.mediaId, "error" to (e.message ?: e.javaClass.name)))
                }
            }
            AaTelemetry.log("add_items", mapOf("caller" to controller.packageName,
                "requested" to mediaItems.size, "resolved" to out.size))
            out
        }

        /**
         * A playlist's "Shuffle", "Play in order" and songs (CarMediaIds) each set the whole
         * playlist as the queue; they differ in where it starts and in the shuffle mode.
         * Anything else goes the default way, through onAddMediaItems.
         */
        override fun onSetMediaItems(
            mediaSession: MediaSession,
            controller: MediaSession.ControllerInfo,
            mediaItems: MutableList<MediaItem>,
            startIndex: Int,
            startPositionMs: Long
        ): ListenableFuture<MediaSession.MediaItemsWithStartPosition> {
            val id = mediaItems.singleOrNull()?.mediaId.orEmpty()
            if (!id.startsWith(SHUFFLE_PREFIX) && !id.startsWith(PLAY_ALL_PREFIX) &&
                !id.startsWith(PLAYLIST_TRACK_PREFIX)) {
                return super.onSetMediaItems(mediaSession, controller, mediaItems, startIndex, startPositionMs)
            }
            return scope.future {
                AaTelemetry.log("set_playlist", mapOf("caller" to controller.packageName, "id" to id))
                when {
                    id.startsWith(SHUFFLE_PREFIX) -> {
                        val pid = id.removePrefix(SHUFFLE_PREFIX)
                        val items = playlistItems(pid)
                        val order = ShuffleOrders.smart(playlistTracks(pid))
                        // The queue stays in playlist order; the smart order becomes the
                        // shuffle order, so turning shuffle off goes back to the playlist.
                        pendingShuffleOrder = order
                        player.shuffleModeEnabled = true
                        MediaSession.MediaItemsWithStartPosition(items, order.firstOrNull() ?: 0, 0L)
                    }
                    id.startsWith(PLAY_ALL_PREFIX) -> {
                        val items = playlistItems(id.removePrefix(PLAY_ALL_PREFIX))
                        player.shuffleModeEnabled = false
                        MediaSession.MediaItemsWithStartPosition(items, 0, 0L)
                    }
                    else -> {
                        val (pid, index) = CarMediaIds.parsePlaylistTrack(id)
                            ?: error("bad playlist track id: $id")
                        val items = playlistItems(pid)
                        MediaSession.MediaItemsWithStartPosition(
                            items, index.coerceIn(0, (items.size - 1).coerceAtLeast(0)), 0L)
                    }
                }
            }
        }

        override fun onPlaybackResumption(
            mediaSession: MediaSession,
            controller: MediaSession.ControllerInfo
        ): ListenableFuture<MediaSession.MediaItemsWithStartPosition> = scope.future {
            AaTelemetry.log("playback_resumption", mapOf("caller" to controller.packageName))
            val saved = resumeStore.load()
            if (saved != null && System.currentTimeMillis() - saved.savedAtMs < RESUME_WINDOW_MS) {
                MediaSession.MediaItemsWithStartPosition(saved.items, saved.index, saved.positionMs)
            } else {
                val items = runCatching { expand("$MIX_PREFIX$DEFAULT_MIX") }.getOrDefault(emptyList())
                MediaSession.MediaItemsWithStartPosition(items, 0, 0L)
            }
        }

        override fun onSearch(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            query: String,
            params: LibraryParams?
        ): ListenableFuture<LibraryResult<Void>> {
            scope.launch {
                val n = runCatching { searchResults(query).size }.getOrDefault(0)
                session.notifySearchResultChanged(browser, query, n, params)
            }
            return Futures.immediateFuture(LibraryResult.ofVoid())
        }

        override fun onGetSearchResult(
            session: MediaLibrarySession,
            browser: MediaSession.ControllerInfo,
            query: String,
            page: Int,
            pageSize: Int,
            params: LibraryParams?
        ): ListenableFuture<LibraryResult<ImmutableList<MediaItem>>> = scope.future {
            val items = runCatching { searchResults(query) }.getOrDefault(emptyList())
            LibraryResult.ofItemList(ImmutableList.copyOf(paged(items, page, pageSize)), params)
        }
    }

    // ── Browse tree ─────────────────────────────────────────────────────────

    private fun rootItem(extras: Bundle = Bundle()) = MediaItem.Builder()
        .setMediaId(ROOT_ID)
        .setMediaMetadata(
            MediaMetadata.Builder()
                .setTitle("JellyDJ")
                .setIsBrowsable(true)
                .setIsPlayable(false)
                .setMediaType(MediaMetadata.MEDIA_TYPE_FOLDER_MIXED)
                .setExtras(Bundle(extras))
                .build()
        )
        .build()

    /** A fully described item for any id we hand out, or null if unknown. */
    private fun describeItem(id: String): MediaItem? {
        if (id == ROOT_ID) return rootItem()
        rootChildren().firstOrNull { it.mediaId == id }?.let { return it }
        playableById[id]?.let { return it }
        CarMediaIds.parsePlaylistTrack(id)?.let { (pid, i) ->
            val t = playlistCache[pid]?.second?.getOrNull(i) ?: return null
            return playlistTrackItem(pid, i, t)
        }
        if (!isContainer(id)) return null
        val feed = container.homeRepository.cached()
        fun playlistArt(pid: String) = feed?.playlists?.firstOrNull { it.id == pid }?.image_url
        return when {
            id.startsWith(SHUFFLE_PREFIX) -> id.removePrefix(SHUFFLE_PREFIX).let { pid ->
                playableContainer(id, "Shuffle", "Smart Shuffle", playlistArt(pid), MediaMetadata.MEDIA_TYPE_PLAYLIST)
            }
            id.startsWith(PLAY_ALL_PREFIX) -> id.removePrefix(PLAY_ALL_PREFIX).let { pid ->
                playableContainer(id, "Play in order", null, playlistArt(pid), MediaMetadata.MEDIA_TYPE_PLAYLIST)
            }
            id.startsWith(MIX_PREFIX) -> {
                val m = feed?.mixes?.firstOrNull { "$MIX_PREFIX${it.key}" == id }
                playableContainer(id, m?.title ?: "Mix", m?.subtitle, m?.cover_urls?.firstOrNull(),
                    MediaMetadata.MEDIA_TYPE_PLAYLIST)
            }
            id.startsWith(ALBUM_PREFIX) -> {
                val a = feed?.let { it.recently_added + it.jump_back_in }?.firstOrNull { "$ALBUM_PREFIX${it.id}" == id }
                playableContainer(id, a?.name ?: "Album", a?.artist, a?.image_url, MediaMetadata.MEDIA_TYPE_ALBUM)
            }
            id.startsWith(ARTIST_PREFIX) -> {
                val name = id.removePrefix(ARTIST_PREFIX)
                val a = feed?.top_artists?.firstOrNull { it.name == name }
                playableContainer(id, name, "Artist radio", a?.image_url, MediaMetadata.MEDIA_TYPE_ARTIST)
            }
            else -> {
                val p = feed?.playlists?.firstOrNull { "$PLAYLIST_PREFIX${it.id}" == id }
                playlistFolder(id, p?.name ?: "Playlist", null, p?.image_url)
            }
        }
    }

    private fun rootChildren(): List<MediaItem> = listOf(
        folder(FOR_YOU_ID, "For You", MediaMetadata.MEDIA_TYPE_FOLDER_PLAYLISTS, STYLE_GRID),
        folder(RECENT_ID, "Recent", MediaMetadata.MEDIA_TYPE_FOLDER_ALBUMS, STYLE_GRID),
        folder(ARTISTS_ID, "Artists", MediaMetadata.MEDIA_TYPE_FOLDER_ARTISTS, STYLE_GRID),
        folder(PLAYLISTS_ID, "Playlists", MediaMetadata.MEDIA_TYPE_FOLDER_PLAYLISTS, STYLE_GRID),
    )

    private suspend fun feed(): HomeDto? {
        if (container.sessionStore.read() == null) return null
        val repo = container.homeRepository
        val cached = repo.cached()
        return if (cached != null) {
            // Serve instantly; refresh in the background (notifyChildrenChanged on change).
            scope.launch { runCatching { repo.home(CAR_FEED_MAX_AGE_MS) } }
            cached
        } else repo.home(0)
    }

    private suspend fun children(parentId: String): List<MediaItem> {
        val feed = feed() ?: return listOf(messageItem("Open JellyDJ on your phone to sign in"))
        return when {
            parentId == FOR_YOU_ID -> feed.mixes.map { m ->
                playableContainer("$MIX_PREFIX${m.key}", m.title, m.subtitle,
                    m.cover_urls.firstOrNull(), MediaMetadata.MEDIA_TYPE_PLAYLIST)
            }.ifEmpty { listOf(messageItem("Your mixes are being built — check back in a minute")) }

            parentId == RECENT_ID -> {
                val seen = HashSet<String>()
                (feed.jump_back_in.take(8) + feed.recently_added).filter { seen.add(it.id) }.map { a ->
                    playableContainer("$ALBUM_PREFIX${a.id}", a.name, a.artist, a.image_url,
                        MediaMetadata.MEDIA_TYPE_ALBUM)
                }
            }

            parentId == ARTISTS_ID -> feed.top_artists.map { a ->
                playableContainer("$ARTIST_PREFIX${a.name}", a.name, "Artist radio", a.image_url,
                    MediaMetadata.MEDIA_TYPE_ARTIST)
            }

            parentId == PLAYLISTS_ID -> feed.playlists.map { p ->
                playlistFolder("$PLAYLIST_PREFIX${p.id}", p.name,
                    if (p.track_count > 0) "${p.track_count} tracks" else null, p.image_url)
            }

            // Inside a playlist: Shuffle, Play in order, then its songs.
            parentId.startsWith(PLAYLIST_PREFIX) -> {
                val pid = parentId.removePrefix(PLAYLIST_PREFIX)
                val tracks = playlistTracks(pid)
                if (tracks.isEmpty()) return listOf(messageItem("This playlist is empty"))
                val art = feed.playlists.firstOrNull { it.id == pid }?.image_url
                val count = "${tracks.size} track${if (tracks.size != 1) "s" else ""}"
                listOf(
                    playableContainer(CarMediaIds.shuffle(pid), "Shuffle", "Smart Shuffle · $count", art,
                        MediaMetadata.MEDIA_TYPE_PLAYLIST),
                    playableContainer(CarMediaIds.playAll(pid), "Play in order", count, art,
                        MediaMetadata.MEDIA_TYPE_PLAYLIST),
                ) + tracks.mapIndexed { i, t -> playlistTrackItem(pid, i, t) }
            }

            isContainer(parentId) -> expand(parentId)
            else -> emptyList()
        }
    }

    // ── Container expansion (tap a tile → its tracks) ──────────────────────

    private fun isContainer(id: String) =
        id.startsWith(MIX_PREFIX) || id.startsWith(ALBUM_PREFIX) ||
            id.startsWith(ARTIST_PREFIX) || id.startsWith(PLAYLIST_PREFIX) ||
            id.startsWith(SHUFFLE_PREFIX) || id.startsWith(PLAY_ALL_PREFIX)

    private suspend fun expand(id: String): List<MediaItem> {
        val repo = container.homeRepository
        val (tracks, context) = when {
            id.startsWith(MIX_PREFIX) -> id.removePrefix(MIX_PREFIX).let { repo.mixTracks(it) to PlayContext.mix(it) }
            id.startsWith(ALBUM_PREFIX) -> repo.albumTracks(id.removePrefix(ALBUM_PREFIX)) to PlayContext.ALBUM
            id.startsWith(ARTIST_PREFIX) -> repo.artistRadio(id.removePrefix(ARTIST_PREFIX)) to PlayContext.RADIO
            id.startsWith(PLAYLIST_PREFIX) -> return playlistItems(id.removePrefix(PLAYLIST_PREFIX))
            id.startsWith(PLAY_ALL_PREFIX) -> return playlistItems(id.removePrefix(PLAY_ALL_PREFIX))
            id.startsWith(SHUFFLE_PREFIX) -> id.removePrefix(SHUFFLE_PREFIX).let { pid ->
                // Added to a queue rather than set as one: the songs in Smart Shuffle order.
                val items = playlistItems(pid)
                return ShuffleOrders.smart(playlistTracks(pid)).map { items[it] }
            }
            else -> emptyList<Track>() to null
        }
        return remember(tracks.map { it.toPlayableMediaItem(context) })
    }

    private suspend fun playlistTracks(id: String): List<Track> {
        val now = System.currentTimeMillis()
        playlistCache[id]?.let { (at, tracks) -> if (now - at < PLAYLIST_CACHE_MS) return tracks }
        val tracks = container.homeRepository.playlistTracks(id)
        if (playlistCache.size >= 20) playlistCache.clear()
        playlistCache[id] = now to tracks
        return tracks
    }

    private suspend fun playlistItems(id: String): List<MediaItem> =
        remember(playlistTracks(id).map { it.toPlayableMediaItem(PlayContext.PLAYLIST) })

    private suspend fun playVoice(query: String): List<MediaItem> {
        val (_, tracks) = container.homeRepository.voice(query)
        return remember(tracks.map { it.toPlayableMediaItem(PlayContext.VOICE) })
    }

    private suspend fun searchResults(query: String): List<MediaItem> {
        val (_, tracks) = container.homeRepository.voice(query)
        return remember(tracks.take(50).map { it.toPlayableMediaItem(PlayContext.SEARCH) })
    }

    private fun remember(items: List<MediaItem>): List<MediaItem> {
        items.forEach { playableById[it.mediaId] = it }
        if (playableById.size > 3000) playableById.keys.take(1000).forEach { playableById.remove(it) }
        return items
    }

    // ── Item builders ──────────────────────────────────────────────────────

    private fun folder(id: String, title: String, type: Int, style: Int) = MediaItem.Builder()
        .setMediaId(id)
        .setMediaMetadata(
            MediaMetadata.Builder()
                .setTitle(title)
                .setIsBrowsable(true)
                .setIsPlayable(false)
                .setMediaType(type)
                .setExtras(Bundle().apply {
                    putInt("android.media.browse.CONTENT_STYLE_BROWSABLE_HINT", style)
                    putInt("android.media.browse.CONTENT_STYLE_PLAYABLE_HINT", style)
                })
                .build()
        )
        .build()

    private fun playableContainer(id: String, title: String, subtitle: String?, art: String?, type: Int) =
        MediaItem.Builder()
            .setMediaId(id)
            .setMediaMetadata(
                MediaMetadata.Builder()
                    .setTitle(title)
                    .setSubtitle(subtitle)
                    .setArtist(subtitle)
                    .setIsBrowsable(false)
                    .setIsPlayable(true)
                    .setMediaType(type)
                    .setArtworkUri(art?.takeIf { it.isNotBlank() }?.let { Uri.parse(it) })
                    .build()
            )
            .build()

    /** A playlist tile: opens to Shuffle, Play in order and its songs, shown as a list. */
    private fun playlistFolder(id: String, title: String, subtitle: String?, art: String?) =
        MediaItem.Builder()
            .setMediaId(id)
            .setMediaMetadata(
                MediaMetadata.Builder()
                    .setTitle(title)
                    .setSubtitle(subtitle)
                    .setIsBrowsable(true)
                    .setIsPlayable(false)
                    .setMediaType(MediaMetadata.MEDIA_TYPE_PLAYLIST)
                    .setArtworkUri(art?.takeIf { it.isNotBlank() }?.let { Uri.parse(it) })
                    .setExtras(Bundle().apply {
                        putInt("android.media.browse.CONTENT_STYLE_PLAYABLE_HINT", STYLE_LIST)
                    })
                    .build()
            )
            .build()

    /** A song inside a playlist; tapping it plays the playlist from there. */
    private fun playlistTrackItem(playlistId: String, index: Int, track: Track): MediaItem =
        track.toPlayableMediaItem(PlayContext.PLAYLIST).buildUpon()
            .setMediaId(CarMediaIds.playlistTrack(playlistId, index))
            .setUri(null as Uri?)
            .build()

    private fun messageItem(text: String) = MediaItem.Builder()
        .setMediaId("message:${text.hashCode()}")
        .setMediaMetadata(MediaMetadata.Builder().setTitle(text).setIsBrowsable(false).setIsPlayable(false).build())
        .build()

    private fun errorMessage() =
        if (container.sessionStore.read() == null) "Open JellyDJ on your phone to sign in"
        else "Can't reach your JellyDJ server right now"

    private fun <T> paged(items: List<T>, page: Int, pageSize: Int): List<T> {
        if (pageSize <= 0 || pageSize == Int.MAX_VALUE) return items
        val from = (page * pageSize).coerceAtMost(items.size)
        return items.subList(from, (from + pageSize).coerceAtMost(items.size))
    }

    // ── Infrastructure ─────────────────────────────────────────────────────

    private fun initAudioEffects() {
        // Equalizer creation is an AudioFlinger IPC that can block for many seconds while a
        // car is negotiating Bluetooth audio — never do it on the main thread.
        val sessionId = player.audioSessionId
        scope.launch(Dispatchers.IO) {
            val ctrl = runCatching {
                AudioEffectsController(sessionId).also { it.applySettings(container.audioSettingsFlow.value) }
            }.getOrNull()
            withContext(Dispatchers.Main) {
                audioEffects = ctrl
                container.eqBandInfoFlow.value = ctrl?.bands ?: emptyList()
            }
        }
        scope.launch {
            container.audioSettingsFlow.collect { s ->
                val ctrl = audioEffects
                scope.launch(Dispatchers.IO) { ctrl?.applySettings(s) }
            }
        }
    }

    // ── Heart (Jellyfin favourite) ──────────────────────────────────────────

    /** The playing track's id, if it is a track that can be hearted. */
    private fun heartableId(): String? =
        player.currentMediaItem?.mediaId?.takeIf { it.isNotBlank() && !isContainer(it) }

    /** The player's extra buttons: heart (for a track) and shuffle (whenever there's a queue). */
    private fun playerLayout(): ImmutableList<CommandButton> {
        val buttons = mutableListOf<CommandButton>()
        heartableId()?.let { id ->
            val hearted = container.favoritesRepository.favorites.value[id] == true
            buttons += CommandButton.Builder()
                .setDisplayName(if (hearted) "Remove from favourites" else "Add to favourites")
                .setIconResId(if (hearted) R.drawable.ic_heart else R.drawable.ic_heart_outline)
                .setSessionCommand(FAVORITE_COMMAND)
                .build()
        }
        if (player.mediaItemCount > 0) {
            val on = player.shuffleModeEnabled
            buttons += CommandButton.Builder()
                .setDisplayName(if (on) "Turn shuffle off" else "Turn shuffle on")
                .setIconResId(if (on) R.drawable.ic_shuffle_on else R.drawable.ic_shuffle)
                .setSessionCommand(SHUFFLE_COMMAND)
                .build()
        }
        return ImmutableList.copyOf(buttons)
    }

    private fun observeFavorites() {
        val favorites = container.favoritesRepository
        player.addListener(object : Player.Listener {
            override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) {
                session?.setCustomLayout(playerLayout())
                // Re-read from the server: it may have been hearted in another Jellyfin app.
                heartableId()?.let { id -> scope.launch { favorites.refresh(id) } }
            }
        })
        scope.launch { favorites.favorites.collect { session?.setCustomLayout(playerLayout()) } }
        heartableId()?.let { id -> scope.launch { favorites.refresh(id) } }
    }

    // ── Shuffle ─────────────────────────────────────────────────────────────

    private fun observeShuffle() {
        player.addListener(object : Player.Listener {
            override fun onShuffleModeEnabledChanged(shuffleModeEnabled: Boolean) {
                if (shuffleModeEnabled) shuffleFromCurrent() else pendingShuffleOrder = null
                session?.setCustomLayout(playerLayout())
            }

            override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) {
                if (reason == Player.MEDIA_ITEM_TRANSITION_REASON_PLAYLIST_CHANGED) queueReplaced = true
            }

            // Runs after the batch of changes a new queue causes, so the timeline is final.
            override fun onEvents(player: Player, events: Player.Events) {
                if (!queueReplaced) return
                queueReplaced = false
                val pending = pendingShuffleOrder
                pendingShuffleOrder = null
                if (!player.shuffleModeEnabled || player.mediaItemCount == 0) return
                val count = player.mediaItemCount
                val current = player.currentMediaItemIndex
                if (pending != null && ShuffleOrders.isValid(pending, count) && pending[0] == current) {
                    setShuffleOrder(pending)
                } else if (player.currentTimeline.getFirstWindowIndex(true) != current) {
                    shuffleFromCurrent()
                }
            }
        })
    }

    /** A fresh random shuffle order that starts with the playing song. */
    private fun shuffleFromCurrent() {
        val count = player.mediaItemCount
        if (count < 2) return
        setShuffleOrder(ShuffleOrders.currentFirst(count, player.currentMediaItemIndex))
    }

    private fun setShuffleOrder(order: IntArray) {
        player.setShuffleOrder(DefaultShuffleOrder(order, System.nanoTime()))
    }

    private fun observeQueueForResume() {
        player.addListener(object : Player.Listener {
            override fun onEvents(player: Player, events: Player.Events) {
                if (player.mediaItemCount == 0) return
                val items = List(player.mediaItemCount) { player.getMediaItemAt(it) }
                resumeStore.save(items, player.currentMediaItemIndex, player.currentPosition)
            }
        })
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaLibrarySession? = session

    override fun onTaskRemoved(rootIntent: Intent?) {
        if (!player.playWhenReady || player.mediaItemCount == 0) stopSelf()
    }

    override fun onDestroy() {
        reporter?.detach()
        audioEffects?.let { fx -> Thread { fx.release() }.start() }
        audioEffects = null
        scope.cancel()
        session?.run {
            player.release()
            release()
        }
        session = null
        super.onDestroy()
    }

    companion object {
        private const val TAG = "JellyDjService"
        private const val ROOT_ID = "jellydj_root"
        private const val FOR_YOU_ID = "for_you"
        private const val RECENT_ID = "recent"
        private const val ARTISTS_ID = "artists"
        private const val PLAYLISTS_ID = "playlists"

        const val MIX_PREFIX = "mix:"
        const val ALBUM_PREFIX = "album:"
        const val ARTIST_PREFIX = "artist:"
        const val PLAYLIST_PREFIX = "playlist:"
        const val DEFAULT_MIX = "your_mix"

        const val FAVORITE_ACTION = "com.jellydj.mobile.TOGGLE_FAVORITE"
        private val FAVORITE_COMMAND = SessionCommand(FAVORITE_ACTION, Bundle.EMPTY)
        const val SHUFFLE_ACTION = "com.jellydj.mobile.TOGGLE_SHUFFLE"
        private val SHUFFLE_COMMAND = SessionCommand(SHUFFLE_ACTION, Bundle.EMPTY)
        private const val PLAYLIST_CACHE_MS = 5 * 60_000L

        private const val STYLE_LIST = 1
        private const val STYLE_GRID = 2
        private const val BROWSE_TIMEOUT_MS = 8_000L
        private const val CAR_FEED_MAX_AGE_MS = 2 * 60_000L
        private const val RESUME_WINDOW_MS = 12 * 60 * 60_000L
    }
}
