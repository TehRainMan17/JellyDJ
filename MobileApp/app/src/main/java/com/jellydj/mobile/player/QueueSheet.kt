package com.jellydj.mobile.player

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.GraphicEq
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp

/**
 * The [com.jellydj.mobile.core.model.Track.id] of the song that is playing, or null.
 * Provided once at the top of the app so any track list can mark the playing song.
 */
val LocalNowPlayingTrackId = compositionLocalOf<String?> { null }

/**
 * The play queue as a bottom sheet: earlier songs dimmed, the playing one highlighted
 * and scrolled into view, then what is up next. Tapping a song jumps to it.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun QueueSheet(
    playerViewModel: PlayerViewModel,
    onDismiss: () -> Unit
) {
    val queue by playerViewModel.queue.collectAsState()
    val state by playerViewModel.uiState.collectAsState()
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    val currentPos = queue.indexOfFirst { it.index == state.currentQueueIndex }
    val listState = rememberLazyListState(
        initialFirstVisibleItemIndex = (currentPos - 1).coerceAtLeast(0)
    )

    // Follow the playing song as it changes, unless it is already on screen.
    LaunchedEffect(currentPos) {
        if (currentPos < 0) return@LaunchedEffect
        val visible = listState.layoutInfo.visibleItemsInfo.map { it.index }
        if (currentPos !in visible) listState.animateScrollToItem((currentPos - 1).coerceAtLeast(0))
    }

    ModalBottomSheet(onDismissRequest = onDismiss, sheetState = sheetState) {
        Column(modifier = Modifier.fillMaxHeight(0.92f)) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp, vertical = 4.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    "Queue",
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.weight(1f)
                )
                if (queue.isNotEmpty() && currentPos >= 0) {
                    Text(
                        "${currentPos + 1} of ${queue.size}",
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            HorizontalDivider(modifier = Modifier.padding(top = 8.dp))

            if (queue.isEmpty()) {
                Text(
                    "Nothing queued",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.padding(20.dp)
                )
                return@Column
            }

            LazyColumn(
                state = listState,
                contentPadding = PaddingValues(bottom = 24.dp)
            ) {
                itemsIndexed(queue, key = { _, entry -> entry.index }) { pos, entry ->
                    Column {
                        if (pos == currentPos + 1 && currentPos >= 0) {
                            Text(
                                "Up next",
                                style = MaterialTheme.typography.labelLarge,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                modifier = Modifier.padding(start = 20.dp, top = 12.dp, bottom = 4.dp)
                            )
                        }
                        QueueRow(
                            entry = entry,
                            isCurrent = pos == currentPos,
                            isPast = currentPos >= 0 && pos < currentPos,
                            isPlaying = state.isPlaying,
                            onClick = { playerViewModel.skipToQueueItem(entry.index) }
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun QueueRow(
    entry: QueueEntry,
    isCurrent: Boolean,
    isPast: Boolean,
    isPlaying: Boolean,
    onClick: () -> Unit
) {
    val highlight = MaterialTheme.colorScheme.primaryContainer.copy(alpha = 0.45f)
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .then(if (isCurrent) Modifier.background(highlight) else Modifier)
            .clickable(onClick = onClick)
            .padding(horizontal = 20.dp, vertical = 8.dp)
            .alpha(if (isPast) 0.5f else 1f),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        AlbumArt(
            artworkUri = entry.artworkUri,
            modifier = Modifier
                .size(44.dp)
                .clip(RoundedCornerShape(6.dp))
        )
        Column(modifier = Modifier.weight(1f)) {
            Text(
                entry.title,
                style = MaterialTheme.typography.bodyLarge,
                fontWeight = if (isCurrent) FontWeight.SemiBold else FontWeight.Normal,
                color = if (isCurrent) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
            if (!entry.artist.isNullOrBlank()) {
                Text(
                    entry.artist,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
        }
        if (isCurrent) {
            Icon(
                Icons.Default.GraphicEq,
                contentDescription = if (isPlaying) "Playing" else "Paused",
                tint = MaterialTheme.colorScheme.primary.copy(alpha = if (isPlaying) 1f else 0.5f),
                modifier = Modifier.size(22.dp)
            )
        } else {
            entry.durationMs?.takeIf { it > 0 }?.let {
                Text(
                    it.toTimeString(),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
    }
}
