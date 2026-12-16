package com.jellydj.mobile.home

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Menu
import androidx.compose.material.icons.filled.MusicNote
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import coil.compose.AsyncImage
import com.jellydj.mobile.AppContainer
import com.jellydj.mobile.core.model.Track
import com.jellydj.mobile.core.network.HomeAlbumDto
import com.jellydj.mobile.core.network.HomeArtistDto
import com.jellydj.mobile.core.network.HomeMixDto
import com.jellydj.mobile.core.network.HomePlaylistDto
import com.jellydj.mobile.player.PlayContext
import com.jellydj.mobile.player.PlayerViewModel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import retrofit2.HttpException
import java.util.Calendar

/**
 * "For You" home — the Spotify-style landing page.
 *
 *   quick picks grid   Your Mix + top mixes, one tap to play
 *   Made for you       every Smart Mix with a mosaic cover
 *   Jump back in       albums you've been playing
 *   New in your library
 *   Your artists       tap for artist radio
 *   Your playlists
 *
 * Fed by HomeRepository (shared with Android Auto). Refreshes itself on open and every
 * five minutes — there is no "sync" button because nothing should ever need one.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun HomeScreen(
    container: AppContainer,
    playerViewModel: PlayerViewModel,
    onSessionInvalid: () -> Unit,
    onMenuOpen: () -> Unit,
    onPlaylistClick: (id: String, name: String, coverImageUrl: String?) -> Unit,
    onAlbumClick: (artistName: String, albumName: String) -> Unit = { _, _ -> }
) {
    val repo = container.homeRepository
    val feed by repo.feed.collectAsState()
    val scope = rememberCoroutineScope()
    var refreshing by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var busyKey by remember { mutableStateOf<String?>(null) }
    var serverTooOld by remember { mutableStateOf(false) }
    val username = container.sessionStore.read()?.username.orEmpty()

    suspend fun refresh(force: Boolean) {
        try {
            repo.home(if (force) 0 else HomeRepository.DEFAULT_MAX_AGE_MS)
            error = null
        } catch (e: Exception) {
            when ((e as? HttpException)?.code()) {
                401 -> onSessionInvalid()
                // Server predates JellyDJ 1.5 (no /api/mobile/home): use the classic home.
                404 -> serverTooOld = true
                null -> error = "Can't reach your JellyDJ server"
                else -> error = "JellyDJ server error (${(e as HttpException).code()})"
            }
        }
    }

    if (serverTooOld) {
        LegacyHomeScreen(container, playerViewModel, onSessionInvalid, onMenuOpen, onPlaylistClick, onAlbumClick)
        return
    }

    // Load on open, then keep fresh while visible.
    LaunchedEffect(Unit) {
        refresh(force = false)
        while (true) {
            delay(HomeRepository.DEFAULT_MAX_AGE_MS)
            refresh(force = true)
        }
    }

    fun play(key: String, context: String, load: suspend () -> List<Track>) {
        if (busyKey != null) return
        busyKey = key
        scope.launch {
            try {
                val tracks = load()
                if (tracks.isNotEmpty()) playerViewModel.playQueue(tracks, 0, context)
            } catch (e: Exception) {
                error = "Couldn't start playback"
            } finally {
                busyKey = null
            }
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("JellyDJ", fontWeight = FontWeight.Bold) },
                navigationIcon = {
                    IconButton(onClick = onMenuOpen) { Icon(Icons.Default.Menu, contentDescription = "Menu") }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent)
            )
        }
    ) { padding ->
        PullToRefreshBox(
            isRefreshing = refreshing,
            onRefresh = { scope.launch { refreshing = true; refresh(force = true); refreshing = false } },
            modifier = Modifier.padding(padding).fillMaxSize()
        ) {
            val f = feed
            if (f == null) {
                Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    if (error != null) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            Text(error!!, color = MaterialTheme.colorScheme.onBackground)
                            TextButton(onClick = { scope.launch { refresh(force = true) } }) { Text("Retry") }
                        }
                    } else CircularProgressIndicator()
                }
                return@PullToRefreshBox
            }

            LazyColumn(contentPadding = PaddingValues(bottom = 96.dp)) {
                item {
                    Text(
                        "${greetingText()}${if (username.isNotBlank()) ", $username" else ""}",
                        style = MaterialTheme.typography.headlineSmall,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.padding(start = 20.dp, end = 20.dp, top = 4.dp, bottom = 12.dp)
                    )
                }
                if (error != null) {
                    item {
                        Text(error!!, color = MaterialTheme.colorScheme.error,
                            style = MaterialTheme.typography.bodySmall,
                            modifier = Modifier.padding(horizontal = 20.dp, vertical = 4.dp))
                    }
                }

                // Quick picks: 2-column grid of the top mixes.
                val quick = f.mixes.take(6)
                if (quick.isNotEmpty()) {
                    item {
                        Column(Modifier.padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                            quick.chunked(2).forEach { row ->
                                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    row.forEach { m ->
                                        QuickPick(m, busy = busyKey == m.key, modifier = Modifier.weight(1f)) {
                                            play(m.key, PlayContext.mix(m.key)) { repo.mixTracks(m.key) }
                                        }
                                    }
                                    if (row.size == 1) Spacer(Modifier.weight(1f))
                                }
                            }
                        }
                    }
                }

                if (f.mixes.isNotEmpty()) {
                    item { Header("Made for you") }
                    item {
                        LazyRow(contentPadding = PaddingValues(horizontal = 16.dp),
                            horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                            items(f.mixes, key = { it.key }) { m ->
                                MixCard(m, busy = busyKey == m.key) {
                                    play(m.key, PlayContext.mix(m.key)) { repo.mixTracks(m.key) }
                                }
                            }
                        }
                    }
                }

                albumRow("Jump back in", f.jump_back_in, busyKey) { a ->
                    play("album:${a.id}", PlayContext.ALBUM) { repo.albumTracks(a.id) }
                }
                albumRow("New in your library", f.recently_added, busyKey) { a ->
                    play("album:${a.id}", PlayContext.ALBUM) { repo.albumTracks(a.id) }
                }

                if (f.top_artists.isNotEmpty()) {
                    item { Header("Your artists · tap for radio") }
                    item {
                        LazyRow(contentPadding = PaddingValues(horizontal = 16.dp),
                            horizontalArrangement = Arrangement.spacedBy(14.dp)) {
                            items(f.top_artists, key = { it.name }) { a ->
                                ArtistBubble(a, busy = busyKey == "artist:${a.name}") {
                                    play("artist:${a.name}", PlayContext.RADIO) { repo.artistRadio(a.name) }
                                }
                            }
                        }
                    }
                }

                if (f.playlists.isNotEmpty()) {
                    item { Header("Your playlists") }
                    item {
                        LazyRow(contentPadding = PaddingValues(horizontal = 16.dp),
                            horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                            items(f.playlists, key = { it.id }) { p ->
                                PlaylistTile(p) { onPlaylistClick(p.id, p.name, p.image_url) }
                            }
                        }
                    }
                }
            }
        }
    }
}

private fun androidx.compose.foundation.lazy.LazyListScope.albumRow(
    title: String,
    albums: List<HomeAlbumDto>,
    busyKey: String?,
    onClick: (HomeAlbumDto) -> Unit,
) {
    if (albums.isEmpty()) return
    item { Header(title) }
    item {
        LazyRow(contentPadding = PaddingValues(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            items(albums, key = { it.id }) { a -> AlbumTile(a, busy = busyKey == "album:${a.id}") { onClick(a) } }
        }
    }
}

@Composable
private fun Header(text: String) {
    Text(text, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold,
        modifier = Modifier.padding(start = 20.dp, end = 20.dp, top = 24.dp, bottom = 10.dp))
}

@Composable
private fun QuickPick(mix: HomeMixDto, busy: Boolean, modifier: Modifier, onClick: () -> Unit) {
    Surface(
        modifier = modifier.height(56.dp).clip(RoundedCornerShape(6.dp)).clickable(onClick = onClick),
        color = MaterialTheme.colorScheme.surface,
        tonalElevation = 2.dp,
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Art(mix.cover_urls.firstOrNull(), Modifier.size(56.dp))
            Text(mix.title, style = MaterialTheme.typography.labelLarge, fontWeight = FontWeight.SemiBold,
                maxLines = 2, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.padding(horizontal = 10.dp).weight(1f))
            if (busy) CircularProgressIndicator(Modifier.size(18.dp).padding(end = 8.dp), strokeWidth = 2.dp)
        }
    }
}

@Composable
private fun MixCard(mix: HomeMixDto, busy: Boolean, onClick: () -> Unit) {
    Column(Modifier.width(156.dp).clickable(onClick = onClick)) {
        Box {
            Mosaic(mix.cover_urls, Modifier.size(156.dp).clip(RoundedCornerShape(8.dp)))
            Box(
                Modifier.align(Alignment.BottomStart).fillMaxWidth()
                    .background(Brush.verticalGradient(listOf(Color.Transparent, Color(0xCC000000))))
                    .padding(8.dp)
            ) {
                Text(mix.title, color = Color.White, fontWeight = FontWeight.Bold,
                    style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
            Surface(
                shape = CircleShape, color = MaterialTheme.colorScheme.primary,
                modifier = Modifier.align(Alignment.TopEnd).padding(8.dp).size(34.dp)
            ) {
                Box(contentAlignment = Alignment.Center) {
                    if (busy) CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp,
                        color = MaterialTheme.colorScheme.onPrimary)
                    else Icon(Icons.Default.PlayArrow, contentDescription = "Play",
                        tint = MaterialTheme.colorScheme.onPrimary)
                }
            }
        }
        Text(mix.subtitle, style = MaterialTheme.typography.bodySmall, maxLines = 2,
            overflow = TextOverflow.Ellipsis, color = MaterialTheme.colorScheme.onBackground.copy(alpha = 0.7f),
            modifier = Modifier.padding(top = 6.dp))
    }
}

@Composable
private fun AlbumTile(album: HomeAlbumDto, busy: Boolean, onClick: () -> Unit) {
    Column(Modifier.width(132.dp).clickable(onClick = onClick)) {
        Box {
            Art(album.image_url, Modifier.size(132.dp).clip(RoundedCornerShape(6.dp)))
            if (busy) CircularProgressIndicator(Modifier.align(Alignment.Center).size(28.dp))
        }
        Text(album.name, style = MaterialTheme.typography.labelLarge, fontWeight = FontWeight.SemiBold,
            maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
        Text(album.artist, style = MaterialTheme.typography.bodySmall, maxLines = 1,
            overflow = TextOverflow.Ellipsis, color = MaterialTheme.colorScheme.onBackground.copy(alpha = 0.7f))
    }
}

@Composable
private fun ArtistBubble(artist: HomeArtistDto, busy: Boolean, onClick: () -> Unit) {
    Column(Modifier.width(96.dp).clickable(onClick = onClick), horizontalAlignment = Alignment.CenterHorizontally) {
        Box {
            Art(artist.image_url, Modifier.size(96.dp).clip(CircleShape))
            if (busy) CircularProgressIndicator(Modifier.align(Alignment.Center).size(24.dp))
        }
        Text(artist.name, style = MaterialTheme.typography.labelMedium, maxLines = 1,
            overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
    }
}

@Composable
private fun PlaylistTile(p: HomePlaylistDto, onClick: () -> Unit) {
    Column(Modifier.width(132.dp).clickable(onClick = onClick)) {
        Art(p.image_url, Modifier.size(132.dp).clip(RoundedCornerShape(6.dp)))
        Text(p.name, style = MaterialTheme.typography.labelLarge, fontWeight = FontWeight.SemiBold,
            maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
        Text("${p.track_count} tracks", style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onBackground.copy(alpha = 0.7f))
    }
}

/** 2×2 album-art mosaic, like Spotify's mix covers. */
@Composable
private fun Mosaic(urls: List<String>, modifier: Modifier) {
    if (urls.size < 4) {
        Art(urls.firstOrNull(), modifier)
        return
    }
    Column(modifier) {
        Row(Modifier.weight(1f)) {
            Art(urls[0], Modifier.weight(1f).aspectRatio(1f))
            Art(urls[1], Modifier.weight(1f).aspectRatio(1f))
        }
        Row(Modifier.weight(1f)) {
            Art(urls[2], Modifier.weight(1f).aspectRatio(1f))
            Art(urls[3], Modifier.weight(1f).aspectRatio(1f))
        }
    }
}

@Composable
private fun Art(url: String?, modifier: Modifier) {
    Box(modifier.background(
        Brush.linearGradient(listOf(MaterialTheme.colorScheme.secondary.copy(alpha = 0.5f),
            MaterialTheme.colorScheme.primary.copy(alpha = 0.35f)))
    ), contentAlignment = Alignment.Center) {
        Icon(Icons.Default.MusicNote, contentDescription = null, tint = Color.White.copy(alpha = 0.6f))
        if (!url.isNullOrBlank()) {
            AsyncImage(model = url, contentDescription = null, contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxSize())
        }
    }
}

private fun greetingText(): String {
    val hour = Calendar.getInstance().get(Calendar.HOUR_OF_DAY)
    return when {
        hour < 5 -> "Good night"
        hour < 12 -> "Good morning"
        hour < 17 -> "Good afternoon"
        hour < 21 -> "Good evening"
        else -> "Good night"
    }
}
