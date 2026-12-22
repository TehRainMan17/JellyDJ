# Changelog

All notable changes to JellyDJ are documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html)

### Change tiers
Each entry is prefixed with a tier marker used to generate release notes:
- `!!!` **Major** — headline feature or breaking change; gets a full callout in release notes
- `~~` **Minor** — meaningful improvement or non-trivial fix; one-liner in release notes
- *(no prefix)* **Patch** — small fix, housekeeping, copy/label change; grouped or omitted in release notes

---

## [Unreleased]

_Nothing pending._

---

## [1.10.1] — 2026-12-22

### Changed
- `!!!` **Holiday mixes are shared.** Christmas is Christmas, so there is now one mix and one Jellyfin playlist (e.g. *Christmas Mix*) for the whole household instead of one per person. One person's dislikes no longer affect it; excluded albums still stay out. The per-person playlists made by v1.10.0 are removed automatically. A playlist you made yourself is never touched, even if it has the same name.

---

## [1.10.0] — 2026-12-22

### Added
- `!!!` **Holiday mixes.** Songs with a holiday genre or tag in Jellyfin (e.g. `Christmas`) become a mix that reshuffles every day and only exists while the holiday is relevant: Christmas in December, Halloween in October, and so on for Hanukkah, Thanksgiving, Easter, Valentine's Day and New Year. It shows first in the app, Android Auto and the web player, is mirrored to Jellyfin as a playlist (e.g. *Christmas - Sam*), and is removed when the season ends. "Play Christmas music" works by voice.

### Changed
- `!!!` **Album covers are cached.** Covers, playlist art and profile pictures are fetched from Jellyfin once and then served from disk for a week (500 MB cap, `ARTWORK_CACHE_MB`). Pages load faster, Jellyfin does far less work, and at most 6 covers are fetched at a time so music streaming isn't starved. Playlist lists and contents are remembered for a minute.
- `~~` The library scan now reads all of a song's Jellyfin genres and tags when looking for holidays, not just the first genre, so more tagged holiday songs are kept out of other playlists out of season.

### Fixed
- `!!!` **The web player no longer freezes JellyDJ.** Opening Listen asks for 100+ covers at once. Each request held a database connection while waiting for Jellyfin, and once all 15 were taken the whole server stopped, logins included. Requests now give the connection back before talking to Jellyfin, and slow work (database, building your mixes, playback webhooks) no longer runs on the thread that answers everyone.
- `!!!` **A slow server no longer signs you out.** The web app treated any failed session refresh, even a timeout, as an expired login and threw the session away. It now signs you out only when the server says the session has ended, and otherwise retries.
- `~~` Refreshing a Jellyfin playlist with several hundred songs no longer falls back to slowly deleting them one by one; removals are sent in batches of 100.

---

## [1.9.0] — 2026-12-20

### Added
- `!!!` **Web player.** A new **Listen** page plays your music right in the browser, like the Android app. It has your Smart Mixes, Jump back in, Recently added, your playlists, top-artist radios and search. Open any mix, album or playlist to see its songs, or hit Play / Shuffle. The player bar stays at the bottom of every page with a heart, shuffle, repeat, a seek bar, volume and a queue (Play next, Add to queue, Start radio, remove, clear). Your keyboard's media keys and the space bar work. A reload picks up where you left off, paused. Web plays are reported to Jellyfin exactly like phone plays, so they count toward play counts and teach recommendations, skips included. Smart Mixes also get a ▶ button. Streaming uses a new short-lived *stream ticket* (`POST /api/mobile/stream-ticket`), because a browser's audio element can't send a login header. A ticket works only for the stream and artwork proxies and expires after 12 hours.
- `!!` **Shuffle playlists in Android Auto.** Opening a playlist in the car now shows *Shuffle* (Smart Shuffle, which spaces out songs by the same artist or album), *Play in order*, and its songs. Tapping a song plays the playlist from that song. The car's player, the notification and the lock screen also get a shuffle button next to the heart. It shows a dot when shuffle is on, and turning it off goes back to the playlist's order. Tapping a playlist in the car now opens it instead of playing it straight away.
- `~~` Shuffle now always starts from the song that's playing, so it no longer skips songs. Before, turning shuffle on (in the car or in the app) could skip any song the random order had put ahead of the current one. New tests cover the shuffle orders and the car's playlist ids.

### Changed
- `!!!` **One Daily Mix per taste: up to 8, named by genre.** Like Spotify, JellyDJ no longer treats your taste as one blob. It finds the separate sides of what you listen to and gives each its own Daily Mix, e.g. *Pop Mix*, *Rock Mix*, *Singer-Songwriter Mix*, *R&B Mix*, *Classic Hard Rock Mix*. Someone with two tastes gets two; someone with eight gets eight (was capped at 4). How it works:
  - **What you play together counts most.** Artists group together when you play them in the same session, when they're similar artists, and when they share a *distinctive* genre. Sharing "pop" when half your artists are pop says little; sharing "indie folk" says a lot. Artists from very different eras are kept apart.
  - **Names come from real genres only.** Junk tags no longer become titles (no more "Kpop Demon Hunters Mix" or "Funk / Soul / Rhythm & Blues / Pop / Disco Mix"). Clusters of older artists get "Classic …", and two clusters with the same genre are told apart by decade ("2000s Pop Mix" / "2020s Pop Mix") or a number.
  - **Small groups and grab-bags don't get a mix.** Those artists still play in Your Mix. A listener with only one taste gets all their favourite artists in that one Daily Mix.
  - **Small tastes rotate.** A taste with few familiar songs uses about a third of them per day and fills the rest with unheard songs by those artists and their neighbours, so it doesn't repeat half the mix daily.
  - **Voice:** "play classic rock mix" (or just "play classic rock") plays that Daily Mix in Android Auto, ahead of artist matches. "Daily mix 7" works too.
- `!!!` **Daily Mixes are much more varied.** Measured on a real household library, the same artists filled up to 8 of 50 slots and 23–54 % of the tracks repeated from the day before. Now:
  - **No artist takes more than 3 songs** in a Daily Mix (4 only when a taste cluster is too small to fill 50).
  - **Songs served recently are held back.** Each day a song was in a mix counts once, fading over about 3 days, so tomorrow's mixes reach for other songs. Favourites (hearted, or ones you clearly love) are only held back a little, so they still come round every few days instead of disappearing.
  - **Artists who filled more slots than average lately are nudged back** (by at most 25 %), so the line-up rotates.
  - **Familiar picks favour your most-loved songs**, so variety comes from rotating through favourites rather than dropping to so-so tracks.
  - **Clusters draw on your top 60 artists** (was 40), and a bit more of each mix comes from neighbouring artists.

  In a 7-day simulation on that library, day-to-day repeats fell to about 12–22 % and distinct artists per week rose about 1.5×. Most of each person's top-40 favourites still showed up every week. Your Mix gets the same treatment. On Repeat is unchanged (it is *meant* to repeat).

### Fixed
- `~~` Search in the app and the web player now finds songs by **artist or album name**, not just by song title. Jellyfin's song search only matches titles, so searching "Supremes" found nothing. Title matches still come first.
- `~~` The sidebar version (bottom left) always said "v1.0.0" because it was hard-coded. Each build now takes it from `frontend/package.json`, so it always matches the release.

---

## [1.8.0] — 2026-12-17

### Added
- `!!` **Heart songs from the mobile app and Android Auto.** Now Playing has a heart beside the title, and Android Auto, the notification and the lock screen get a heart button. A heart sets the song as a favourite in Jellyfin, as you, and counts toward recommendations right away instead of after the next library scan. It's one heart everywhere: heart a song in the car and the phone shows it. Each new song re-reads its heart from Jellyfin, so hearts set in Jellyfin's own apps show too. If a heart can't be saved it switches back and the app says why. Needs server 1.8.0 and app 0.4.0.
- `~~` New endpoints `GET`/`POST`/`DELETE /api/mobile/favorites/{item_id}`. They use the same stored-token fallback as the stream proxy, try Jellyfin's newer favourites route and then the older per-user one, and accept only Jellyfin item ids. Tests cover both routes, token fallback, the stored-value fallback when Jellyfin is down, and id validation.

---

## [1.7.0] — 2026-12-17

### Added
- `!!` **Mobile app 0.3.0: see the song list of what's playing.** A queue button on Now Playing and in the mini player opens the full queue in the order it will play, Smart Shuffle and shuffle order included. Songs already played are dimmed, the current one is highlighted and scrolled into view, and tapping any song jumps to it without changing the rest of the queue. Now Playing also shows the next song under the controls; tapping it opens the queue.
- `~~` **The playing song is marked in every track list** in the app (playlists, albums, artists, years, smart collections, search and home), so opening the playlist that's playing shows where you are in it.

### Changed
- On small screens the Now Playing artwork shrinks a little so the controls and the "Up next" row stay on screen.

---

## [1.6.4] — 2026-12-17

### Fixed
- `!!!` **Mobile app / Android Auto: songs never started, controls dead.** JellyDJ signed in to Jellyfin with one fixed device ID for every login. Jellyfin revokes a device's old token when that device signs in again, so each JellyDJ login (web or phone) silently killed the Jellyfin token stored with the user's other sessions. The stream proxy then picked the token of whichever session refreshed most recently, usually the phone, which held a dead one. Browsing worked, every song request got 401, and the player sat on "playing". Each login now gets its own Jellyfin device ID. The proxy tries the newest login's token first, and if Jellyfin rejects a token mid-stream it falls back to the user's other stored tokens. If none works it answers 403 "sign in again" instead of a 401 the app could only answer with a pointless refresh. Regression tests cover the token choice.
- `!!` **Mobile app 0.2.2: playback errors are shown and recoverable.** When a track fails the mini player and Now Playing show why ("Jellyfin session expired — sign out and sign in again", "Can't reach the server", …). Play, next and previous re-prepare the player after an error. Before, they did nothing until the app was restarted.

---

## [1.6.3] — 2026-12-16

### Fixed
- `!!!` **Being logged out (and login hanging) while discovery runs.** The queue refill deleted the old pending suggestions first. That opened a database write transaction which stayed open through every Lidarr and Deezer call in the run, often for minutes. SQLite allows one writer at a time, and login and token refresh both write, so they waited 30 s, failed, and the app logged you out. v1.6.2's Deezer release-type check made runs longer and so made this worse. The refill now writes nothing until its picks are ready, then swaps old for new in a single short transaction. A regression test fails if network calls run while a write is pending.
- `!!!` **Discovery refresh is much faster.** Before queuing each candidate, the refill made two lookups through Lidarr's online metadata server, one after another. One of them downloads the artist's entire catalogue with every track. That's up to 3 candidates per queue slot for every user, repeated on every run. The lookups now run 4 at a time before the decisions are made, and the answers are kept for 3 days and shared across users and runs. The Deezer release-type check only runs when Lidarr doesn't know the album. The log now records how long the crawl and each user's refill take.
- `!!!` **Compilations Lidarr knows about are rejected.** The check looked for "Compilation" in Lidarr's *primary* release type, but Lidarr records it as a *secondary* type (the primary stays "Album"). Greatest-hits sets like "Simply the Best" got through. The check now reads secondary types (Compilation, Live, Soundtrack, Remix, …) and also rejects singles. When a single and its album share a name, the album wins.
- `~~` Each suggestion card shows the release type and year ("Thriller · Album · 1982"). An album named after its hit single no longer looks like a song request.
- `~~` Fixed an auth test that failed about 1 run in 16. It tampered with the last character of the token signature, which carries 2 ignored padding bits. Login itself was never affected.

---

## [1.6.2] — 2026-12-16

### Fixed
- `!!!` **Discovery no longer suggests greatest-hits compilations** such as "All the Best". The title filter now also catches "All the Best", "The Best", "Number Ones", "#1s", "The Hits", "Retrospective", "Selected Works", "The Complete …" and box sets. Lidarr's default metadata profile hides compilations, so these suggestions could never be requested.
- `!!!` **Discovery no longer suggests singles as albums** (e.g. Chappell Roan's "The Subway"). Last.fm's "top albums" includes singles. Each suggestion is now checked against the artist's Deezer catalogue before it enters the queue, fetching that catalogue if it isn't cached yet (keyless, 1–2 requests per artist). Titles Deezer lists *only* as a single or compilation are dropped; a title it also lists as an album or EP is kept.
- `~~` A Lidarr timeout no longer shows as a bare "Request failed: 502". The message says Lidarr didn't answer in time (its metadata server is sometimes slow) and to try again. Connection failures are described too, including on auto-download.
- `~~` When an artist is already in Lidarr and Lidarr knows the album but the artist's metadata profile hides that release type, the error says so and names the type (e.g. "Compilation"), instead of "could not find album".

---

## [1.6.1] — 2026-12-16

### Fixed
- `!!!` **Requests to Lidarr download.** New artists were added to Lidarr but their album was never searched. JellyDJ marked the album as wanted straight after adding the artist, and when Lidarr finished its first scan it applied the add settings ("monitor nothing") and un-wanted it again. JellyDJ now finds the album in Lidarr's catalogue first and adds the artist with that one album pre-selected (`albumsToMonitor`). That's the same request Lidarr's own "add album" screen makes. It then waits until Lidarr shows the album as wanted and triggers the search. Nothing is added if Lidarr has no such album.
- `!!!` **New artists use your Lidarr quality profile.** JellyDJ used whichever quality profile Lidarr listed first, which could reject every available release. It now uses a profile named "JellyDJ" if you have one, otherwise your root folder's default, otherwise the profile most of your artists use.
- `~~` The artist is picked by exact name from Lidarr's lookup, not just the first result (tribute and cover acts no longer win). Existing but unmonitored artists are monitored, with new releases still ignored, so the requested album can actually be grabbed.
- `!!!` **Discovery no longer suggests albums you already have.** Ownership checks compared Last.fm/Deezer spellings with Jellyfin tags almost literally, so albums you own kept getting suggested. There is now one spelling-proof check that every path goes through:
  - Artist names match across accents, "&"/"+"/"and", punctuation and a leading "The" (Beyoncé = Beyonce, Florence + the Machine = Florence and the Machine).
  - Album titles match across editions, partial titles and "- EP" suffixes ("Midwest Princess" = "The Rise and Fall of a Midwest Princess"), but never across different numbers ("Vol. 1" ≠ "Vol. 2").
  - An album counts as owned when 60% of its tracks are already in the library under any title. The old threshold was 90%, which let deluxe reissues and compilations through.
  - Lidarr's "already have / already fetching" check uses the same matching. It used to need an exact title.
- `~~` **"I have this" button** on queue cards: hides the album for good and tells discovery the artist is yours, without counting as a rejection.
- `~~` Admin `GET /api/discovery/ownership-check?artist=&album=` explains any "do we have it?" decision.

### Added
- `~~` **Lidarr status per request**: the Approved tab shows what Lidarr is doing with each album. Possible states: not monitored, searching, downloading (with %), *downloaded but import blocked* (with Lidarr's own reason, e.g. "Unable to determine quality"), or downloaded.
- `~~` **Search again** button for requested albums that haven't arrived yet.
- `~~` **Failed requests explain themselves**: Lidarr's own error text is kept (e.g. "Path is already configured for another artist", "metadata server may be down") instead of a bare "400 Bad Request", and is shown on the queue card. When an artist is already in Lidarr but the album isn't listed, the message names the closest albums Lidarr does have and mentions metadata profiles. Auto-download failures are recorded on the item too.

### Changed
- Frontend build pins `electron-to-chromium` to 1.5.509 via npm `overrides`. npm's registry published 1.5.510 without a tarball, which broke every Docker build. Remove the override once upstream is fixed.

---

## [1.6.0] — 2026-12-16

### Fixed
- `!!!` **Lidarr only downloads the album you asked for.** When JellyDJ added an artist to Lidarr, it set them to monitor *future* releases. Lidarr then grabbed every new album those artists released, even with auto-download off. The playlist importer had the same problem in a quieter way: it never set "Monitor New Albums", and Lidarr's default for that is *All*. Every request now adds the artist with nothing monitored and new releases ignored, then monitors and searches only the one matched album. If the album can't be matched exactly, nothing is requested. JellyDJ used to fall back to "the artist's first album" or search the whole artist.
- `~~` **Billboard "download" grabs the song's album.** Chart entries have no album, so the old code downloaded whatever album Lidarr listed first. JellyDJ now looks up which album the song is on (Deezer) and requests that one, or tells you it couldn't.
- `~~` **Discovery endpoints require sign-in.** `/api/discovery/populate`, delete, purge-duplicates, auto-status and the debug endpoints had no authentication.
- Discovery queue sorted scores as text ("9.5" above "85"); it now sorts them as numbers.
- Discovery refresh fetched every Lidarr artist's albums one by one; it now uses a single request. Unmonitored, never-downloaded albums of artists already in Lidarr are no longer treated as "already have it".

### Added
- `!!!` **Discovery Engine v3: suggestions that learn what you love.** Replaces "popular, near your genres" (75% of the old score was popularity) with three lanes:
  - **New artist**: your Taste Engine love scores spread through the combined Last.fm + Deezer similarity graph. Artists that *several* favourites point to rise to the top. Global hubs that everyone is "similar" to are discounted. Neighbours of artists you skip or rejected sink. Each card says why ("3 of your favourites point here: …").
  - **Fill the gap**: the most-played albums you don't own from artists you love.
  - **New release**: new albums and EPs from artists you love, so you get the new albums you want without Lidarr grabbing everything.
- `!!!` **Outcome learning.** Every album JellyDJ requests is tracked after it lands in Jellyfin and judged as *loved*, *liked*, *mostly skipped* or *not played*. Those results set each lane's expected hit rate, which decides how the queue is split, and how much say each favourite gets as a guide. Previously, requested items were **deleted** from the queue on every refresh, so nothing could be learned from them.
- `!!!` **Frontier crawler.** Each refresh spends a small API budget (≈25 artists) expanding only the most promising unexplored artists on your music map. That reaches artists two and three steps from your library without crawling everything. It also refreshes the catalogues of your most-loved artists so new releases are noticed.
- `~~` **"How discovery is learning" panel** on the Discovery page: hit rate per lane, recent delivered albums with their outcomes, your best and least reliable "guide" artists, and how much of the music map is explored.
- `~~` **Lidarr new-release safety check** (admin, same panel): lists Lidarr artists still set to auto-download every new release and turns that off in one click. Albums already wanted stay wanted.
- `~~` Lane and outcome badges on queue cards; "Why this?" shows which favourites led to a pick.
- **Refresh Recs** shows the server's real progress and waits for the run to finish. It used to guess from the pending count.

---

## [1.5.2] — 2026-12-16

### Fixed
- `!!!` **Billboard Hot 100 works again**: billboard.com changed its chart layout, and the third-party `billboard.py` library we used to read it failed on every fetch (`Failed to parse metadata value: last`). The dashboard's Top 5/10 stopped updating and discovery lost its trending signal. JellyDJ now reads the chart with its own parser, which finds last week, peak and weeks-on-chart by their labels instead of by column position, so future layout changes are less likely to break it.
- `~~` **Fewer Billboard requests**: the chart is cached for an hour. Discovery used to download the whole Hot 100 once per artist it checked, and now downloads it once.

### Changed
- `billboard.py` (installed from GitHub) is replaced by `beautifulsoup4` in backend requirements.

---

## [1.5.1] — 2026-12-15

### Changed
- `~~` **Fewer Jellyfin playlists**: only *Your Mix* and *Discover Weekly* are mirrored to Jellyfin for third-party clients. Daily Mixes, On Repeat, Rediscover and New Arrivals stay in the JellyDJ app and Android Auto. Previously pushed extras are removed automatically.

### Added
- `~~` **"Hey Google / Gemini, play … on JellyDJ"** — the app now registers as a voice music provider. It understands artists, albums, songs, "daily mix 2", "discover weekly", or just "play music".

### Fixed
- `!!!` **Android Auto works**: the playback service crashed whenever Android Auto subscribed to a menu, which left the car on an endless loading spinner. Subscriptions are now always accepted and every item handed to the car is fully described. Background errors are logged instead of crashing. An instrumented test (`AndroidAutoBrowseTest`) drives the app the way Android Auto does.
- `~~` **Mobile progress bar and seeking**: tracks in formats the phone can play (MP3, FLAC, AAC/M4A, Ogg/Opus, WAV…) now stream as the original file instead of a live transcode, so duration is known and scrubbing works. The app also shows the library track length until the stream reports one.
- The app falls back to the classic home screen when connected to a server older than 1.5.

---

## [1.5.0] — 2026-12-15

### Added
- `!!!` **Smart Mixes (Taste Engine v2)** — new recommendation core with Your Mix, Daily Mixes (one per taste cluster), Discover Weekly, On Repeat, Rediscover, New Arrivals and a cold-start "Library Hits". Each track gets a per-user like estimate from completions, early and late skips, favourites and dislikes, plus album, artist, similar-artist and genre priors for unheard music. Picks use Thompson sampling with a separate recency-fatigue factor, slot-based mixing (familiar, deep, explore, rediscover, fresh) and artist and album caps. Mixes rebuild on schedule and are pushed to Jellyfin as stable playlists.
- `!!!` **Android Auto, rebuilt** — browse tabs For You, Recent, Artists and Playlists. Every tile is one tap to play. Voice search ("play …") and car search are supported. Music starts automatically on connect: it resumes the last queue if it is under 12 hours old, otherwise it plays a fresh Your Mix. Artwork uses signed URLs so the car can load it.
- `!!` **Android "For You" home** — quick-pick grid, mixes with mosaic covers, Jump back in, New in your library, artist radio bubbles and playlists. Refreshes itself, so no manual sync is needed.
- `!!` **Playback reporting from the app** — the Android app now reports start, progress and stop to Jellyfin, so app and car listening feeds taste learning and skip detection. Each report is tagged with the mix or radio that started it.
- `!!` **Smart Mixes page** in the web UI with per-user mix previews, a "Rebuild now" button and variety and discovery health stats.
- `~~` **Deezer enrichment** — a daily job pulls similar artists and per-artist top tracks from Deezer's free, keyless API. These fill the similarity graph and track-popularity gaps without Last.fm.
- `~~` **Artist and track radio** endpoints (`/api/mixes/radio`, `/api/mobile/radio`).
- `~~` **Mobile home API** (`/api/mobile/home`, mix, album and radio track lists, voice resolution, playback proxy).

### Changed
- `!!` **Template playlists are now taste-ordered**: once a template has filtered its candidates, tracks are sampled by how much you're likely to enjoy them right now instead of uniformly at random.
- `~~` Jellyfin webhook events carry the JellyDJ context (which mix or radio started the track), so self-served plays are weighted less and stop the feedback loop.
- `~~` The mobile app refreshes expired access tokens automatically (fixes 15-minute logouts and empty Android Auto screens). "Remember me" is now on by default.
- Mobile API base URLs respect `X-Forwarded-Proto` behind a reverse proxy.

---

## [1.4.0] — 2026-04-18

### Added
- `!!!` **Rip to JellyDJ** — rip any YouTube music video straight to a managed folder with matched metadata and album artwork. The browser extension's pre-rip modal lets you confirm or correct the MusicBrainz match (title, artist, album, year) before the download starts. Falls back to YouTube thumbnail, center-cropped, when no match is found. Geo-restricted and age-gated videos supported via `cookies.txt`.
- `!!` **Album art matching for ripped tracks** — rips now attempt to match a MusicBrainz release and fetch high-resolution artwork from Cover Art Archive before falling back to the YouTube thumbnail.
- `!!` **DRM / region bypass** — yt-dlp cookie support (`YOUTUBE_COOKIES_FILE`) automatically used when present, enabling ripping of VEVO, Disney, and region-locked content without manual configuration per-rip.
- `!!!` **Audio Analysis** — tracks are analyzed for BPM, Key, Loudness, Beat Clarity, Time Signature, and Acousticness. Analysis results are stored per track and exposed as new filter blocks in the playlist editor, enabling activity-tuned playlists (running, dancing, background listening, harmonic mixing).

### Changed
- YouTube Rip feature row in README updated to lead with the user-facing value ("rip any song straight to a managed folder, with matched metadata and album artwork").

---

## [1.3.0] — 2026-03-26

### Added
- `!!` **Startup security checks** — backend validates JWT signing key and Fernet encryption key on boot. Logs a clear error and exits if either is missing or malformed, preventing silent misconfiguration.
- `~~` **Backdoor detection in setup endpoint** — `GET /setup-status` now returns `backdoor_active: true` when `SETUP_ALLOW_AFTER_CONFIGURE=true` and Jellyfin is already configured, making persistent admin backdoors visible to health checks and monitoring.
- `~~` **Webhook secret warning** — startup logs a warning when `WEBHOOK_SECRET_REQUIRED=false`, surfacing unauthenticated webhook exposure before it becomes a problem.
- `~~` **Stale job watchdog** — hourly scheduler job that resets any job stuck at `running=True` for longer than 4 hours, preventing permanent job deadlock in the daemon-thread fire-and-forget pattern.
- Comprehensive tests for startup security checks (`test_security.py`) and stale job watchdog (`test_stale_watchdog.py`).

### Changed
- Uvicorn reduced from 4 workers to 1 — CPU compute is not the bottleneck; multiple workers introduced race conditions on shared in-process state. Single-worker removes the hazard with no throughput loss.

---

## [1.2.0] — 2026-03-23

### Added
- `!!!` **Artist timeout system** — skip 5+ distinct tracks by the same artist within a 2-day rolling window to trigger a playlist exclusion. Escalates: 7 days → 14 days → 30 days on repeat offences. Active timeouts visible on the Artists insights page with expiry date and cycle count.
- `!!!` **Artists insights page shows all library artists** — previously only showed artists with completed play history. Now uses LibraryTrack as the base so every artist in the library appears. Untracked artists render at the bottom with a "not tracked" badge; profile builds as you listen.
- `!!!` **Playlist Import** — import any Spotify, Tidal, or YouTube Music playlist by URL. Matches tracks to your local library, creates the playlist in Jellyfin, and flags missing tracks for Lidarr.
- `!!!` **Playlist Backups** — rolling revision history for every JellyDJ-managed playlist. Browse, inspect, and restore any prior snapshot from the PL Backups page.
- `!!!` **Browser Extension** — JellyDJ Chrome extension clips playlist URLs from Spotify or YouTube Music and sends them directly to your self-hosted instance for import.
- `~~` **Skip-only artist stubs** — artists with skip data but no play history now appear immediately in insights search without waiting for a re-index.
- New `artist_cooldowns` DB table (auto-created on startup, no migration needed).
- README screenshots and feature detail sections for Playlist Import, Playlist Backups, and Browser Extension.

### Fixed
- `!!!` **Artist skip penalty double-application** — skip rate was being multiplied in twice, halving its actual effect. Now applies in a single full-strength pass.
- `~~` **Unplayed tracks ignoring artist skip signal** — tracks by artists the user has only ever skipped now inherit the artist skip rate during scoring, suppressing them in playlists before a re-index runs.
- `~~` **Artist profile deduplication** — `rebuild_artist_profiles()` now collapses capitalisation variants (e.g. `Cage the Elephant` / `cage the elephant`) into one canonical profile.
- `~~` **Collaboration string detection** — `AlbumArtist` values like `Lady Gaga & Bradley Cooper` now resolve to the primary artist (`Lady Gaga`), preventing duplicate artist entries per collab track.
- `~~` **Case-insensitive affinity lookup** in `rebuild_track_scores()` — capitalisation mismatches between LibraryTrack and ArtistProfile no longer silently zero out affinity.
- Breadth bonus cap — `_breadth_bonus()` now correctly enforces `ARTIST_BREADTH_BONUS_MAX` for artists with 50+ tracks played.

### Changed
- Artists insights header now reads "X artists in library" instead of "X artists tracked".
- `_skip_only` flag renamed to `_no_profile` in artist row response.
- Artist cooldown check runs inline in the webhook handler after every skip event.

---

## [1.1.0] — 2026-03-22

### Added
- `!!!` **Playlist Backups** — initial implementation with rolling revision history.
- `~~` **API Key Management** for JellyDJ Browser Extension — generate and revoke personal API keys from Settings.

### Fixed
- `~~` Added Jellyfin artist ID to database so artist links open the correct Jellyfin artist page. Requires a re-index after update.

---

## [1.0.0] — 2026-03-21

### Added
- `!!!` Initial public release.
- `!!!` Per-user taste profiles (affinity scores from play counts, recency, skips, favorites, replay signals).
- `!!!` Smart playlists auto-generated in Jellyfin (*For You*, *New For You*, *Most Played*, *Recently Played*).
- `!!!` Block-based playlist editor with AND/OR filter chaining.
- `!!!` Discovery Queue with album recommendations ranked by affinity + novelty.
- `!!!` Lidarr integration for auto-download of approved discoveries.
- `~~` Billboard Hot 100 chart data cross-referenced with library.
- `~~` Jellyfin webhook scoring — playback events update taste profiles in real time.
- `~~` Insights dashboard with score breakdowns, genre affinities, top artists, skip analysis.
- `~~` Music Universe Map — interactive force-directed graph of taste (genre → artist → track drill-down).
- `~~` Multi-source enrichment (Spotify, Last.fm, MusicBrainz, Billboard).
- `~~` Direct links to songs, artists, and playlists in Jellyfin.
- Full multi-user support with per-user profiles and admin controls.
