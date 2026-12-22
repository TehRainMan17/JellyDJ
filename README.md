<p align="center">
  <img src=".github/images/banner.png" alt="JellyDJ" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/TehRainMan17/JellyDJ/releases/tag/v1.10.1"><img src="https://img.shields.io/badge/release-v1.10.1-5be6f5?style=for-the-badge&labelColor=090b22" alt="v1.10.1" /></a>
  <a href="https://github.com/TehRainMan17/JellyDJ/stargazers"><img src="https://img.shields.io/github/stars/TehRainMan17/JellyDJ?style=for-the-badge&logo=github&color=5be6f5&labelColor=090b22&logoColor=5be6f5" alt="Stars" /></a>
  <a href="https://github.com/TehRainMan17/JellyDJ/network/members"><img src="https://img.shields.io/github/forks/TehRainMan17/JellyDJ?style=for-the-badge&logo=github&color=a28ffb&labelColor=090b22&logoColor=a28ffb" alt="Forks" /></a>
  <a href="https://github.com/TehRainMan17/JellyDJ/issues"><img src="https://img.shields.io/github/issues/TehRainMan17/JellyDJ?style=for-the-badge&logo=github&color=f87171&labelColor=090b22&logoColor=f87171" alt="Issues" /></a>
  <a href="https://github.com/TehRainMan17/JellyDJ/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-a28ffb?style=for-the-badge&labelColor=090b22" alt="License" /></a>
  <a href="https://hub.docker.com/r/562ray/jellydj-backend"><img src="https://img.shields.io/docker/pulls/562ray/jellydj-backend?style=for-the-badge&logo=docker&color=5be6f5&labelColor=090b22&logoColor=5be6f5" alt="Docker Pulls" /></a>
  <a href="https://discord.gg/HdKaQSAaGa"><img src="https://img.shields.io/badge/discord-join-5865f2?style=for-the-badge&logo=discord&labelColor=090b22&logoColor=5865f2" alt="Discord" /></a>
</p>

<p align="center">
  <strong>A self-hosted music recommendation engine that turns your static Jellyfin library into a living, breathing music ecosystem.</strong><br/>
  Taste profiles &nbsp;·&nbsp; Smart playlists &nbsp;·&nbsp; Custom playlist editor &nbsp;·&nbsp; Album discovery &nbsp;·&nbsp; Music Universe Map &nbsp;·&nbsp; Lidarr integration &nbsp;·&nbsp; Playlist import &nbsp;·&nbsp; Playlist backups &nbsp;·&nbsp; YouTube ripping &nbsp;·&nbsp; Audio analysis
</p>

<br/>

---

## 🚀 Quick Start

**Prerequisites:** Docker + Docker Compose, a running [Jellyfin](https://jellyfin.org) instance, and *(optionally)* [Lidarr](https://lidarr.audio) for auto-download.

### 1. Create your compose file

Create a `docker-compose.yml` anywhere on your server:

```yaml
version: "3.9"

services:
  backend:
    image: 562ray/jellydj-backend:latest
    restart: unless-stopped
    env_file: .env
    environment:
      - DATABASE_URL=sqlite:////config/jellydj.db
      - TZ=${TZ:-UTC}
    volumes:
      - jellydj-config:/config
      # YouTube Rips: set YOUTUBE_RIPS_PATH in .env to a folder your Jellyfin
      # music library also watches. JellyDJ writes downloaded MP3s here;
      # Jellyfin picks them up on its next library scan.
      # If YOUTUBE_RIPS_PATH is not set, files land in an anonymous volume
      # that Jellyfin cannot see — configure this for the feature to work.
      - ${YOUTUBE_RIPS_PATH:-jellydj-youtube-rips}:/music/youtube-rips
    networks:
      - jellydj

  frontend:
    image: 562ray/jellydj-frontend:latest
    restart: unless-stopped
    ports:
      - "${JELLYDJ_PORT:-7879}:3000"
    depends_on:
      - backend
    networks:
      - jellydj

volumes:
  jellydj-config:
  jellydj-youtube-rips:    # fallback — replace with YOUTUBE_RIPS_PATH for real use

networks:
  jellydj:
```

### 2. Create your `.env` file

```env
JELLYDJ_PORT=7879
TZ=America/New_York
SECRET_KEY=your_generated_key_here

# YouTube Rip — set to a folder your Jellyfin music library watches.
# JellyDJ writes ripped MP3s here so Jellyfin indexes them automatically.
# Example (Windows host with Docker Desktop): D:/Music/YoutubeRips
# Example (Linux host): /mnt/media/music/youtube-rips
YOUTUBE_RIPS_PATH=/path/to/your/music/youtube-rips

# First-time setup account (remove after Jellyfin is connected — see step 5)
SETUP_USERNAME=admin
SETUP_PASSWORD=your_strong_setup_password_here
```

Generate strong values for `SECRET_KEY` and `SETUP_PASSWORD`:

```bash
python -c "import secrets; print(secrets.token_hex(32))"   # for SECRET_KEY
python -c "import secrets; print(secrets.token_urlsafe(24))"  # for SETUP_PASSWORD
```

> ⚠️ Set `SECRET_KEY` once and don't change it — it encrypts your stored API keys. Changing it later will require re-entering all credentials.

### 3. Launch

```bash
docker compose up -d
```

### 4. Open

```
http://localhost:7879
```

### 5. First-time setup

JellyDJ requires a Jellyfin connection to log in — but you need to log in to configure the Jellyfin connection. The **setup account** breaks this chicken-and-egg problem.

1. On the login page, click **"First time setup? Use setup account"** at the bottom.
2. Sign in with the `SETUP_USERNAME` and `SETUP_PASSWORD` you set in your `.env`.
3. Go to the **Connections** page and enter your Jellyfin URL and API key.
4. Once connected, log out and sign back in with your **Jellyfin** credentials.
5. **Remove `SETUP_USERNAME` and `SETUP_PASSWORD` from your `.env`** and restart:

```bash
docker compose up -d
```

The setup login is automatically disabled once you remove those variables. It is also automatically blocked once Jellyfin is configured, so leaving them in is safe for a brief setup window — but removing them is best practice, especially for internet-facing installs.

> 🔒 **Security note:** The setup account uses `SETUP_PASSWORD` from your `.env` — never the password of any Jellyfin user. Use a strong, randomly generated value and remove it as soon as setup is complete. The setup login endpoint is protected against timing attacks and is automatically rejected once Jellyfin is configured.

Hit **Index Now** on the Settings page after connecting Jellyfin to run your first library scan.

---

## 🪼 Why I Built This

My family moved off Spotify to take back control of our music. No subscriptions, no algorithms selling our data, no content disappearing overnight — just our library, our way.

But my girls missed something real: **the magic of discovery**. That moment when a service just *knows* you well enough to surface an artist you've never heard but somehow immediately love. Spotify and YouTube Music are genuinely great at this, and plain Jellyfin has no answer for it.

So I built JellyDJ to fill that void — with some help from AI along the way.

It watches what everyone in the house listens to, builds taste profiles per person, and quietly surfaces new artists and albums they're likely to love — sending approved ones straight to Lidarr for download. My kid wakes up and there's new music in her library that she didn't have to search for. My wife's playlists update themselves. Nobody has to touch a thing.

**JellyDJ is what Jellyfin's music experience should have been all along.**

<br/>

---

## ❗ Disclaimer
I am not a professional programmer and this is not a professionally created piece of enterprise software.  I'm just a single dude making a thing he wanted.  I don't claim to make a production quality piece of software.  I'm using this project as much as a learning tool for software development and AI assisted code generation as I am genuinely creating a piece of desirable software.  There will be updates that break deployments or features.  I will debug in production.
This is early days on this project and, as such, large portions are unfinished, buggy, or plain missing.  

<br/>

---

## ✨ Features

| | Feature | Description |
|---|---|---|
| 🧠 | **Per-User Taste Profiles** | Affinity scores built from play counts, recency, skips, favorites, and replay signals — per person |
| ✨ | **Smart Mixes** | Spotify-style *Your Mix*, *Daily Mixes* (one per side of your taste, up to 8, named by genre, e.g. *Classic Hard Rock Mix*), *Discover Weekly*, *On Repeat*, *Rediscover*, *New Arrivals* and seasonal *holiday mixes* — rebuilt automatically and pushed to Jellyfin. Driven by the Taste Engine: it learns from what you actually finish vs. skip, rotates tracks so you don't hear the same 50 songs forever, and keeps a steady trickle of new-to-you picks |
| 🎧 | **Web Player** | Listen right in the browser: your mixes, albums, playlists, search and artist radio, with a queue, heart, shuffle/repeat, media keys and resume-after-reload. Web plays and skips teach your mixes just like phone plays |
| 🚗 | **Android app + Android Auto** | Native player with a *For You* home, one-tap mixes, artist radio, voice search ("play Fleetwood Mac") and playlist shuffle in the car. In the car it starts playing the moment you connect — no manual sync, ever. Every play and skip feeds back into your mixes. Download the APK from [Releases](https://github.com/TehRainMan17/JellyDJ/releases) |
| 📋 | **Smart Playlists** | *For You*, *New For You*, *Most Played*, *Recently Played* — auto-generated directly in Jellyfin |
| 🎛️ | **Playlist Customization** | Full block-based playlist editor — mix and chain scoring signals with fine-grained controls |
| 🔭 | **Discovery Queue** | Albums you'll love from three lanes: new artists that several of your favourites point to, loved albums missing from your library, and new releases from artists you love. It learns from what you actually play once an album arrives |
| 📥 | **Auto-Download** | Approved discoveries go straight to Lidarr, one specific album at a time. JellyDJ never makes Lidarr grab an artist's whole catalogue or future releases. Each request shows its live Lidarr status (searching, downloading, import blocked, done) |
| 🔥 | **Billboard Hot 100** | Weekly chart data cross-referenced with your library so you never miss a trending track |
| 📡 | **Webhook Scoring** | Jellyfin playback events update taste profiles in real time — skips count against bad recs |
| 📊 | **Insights** | Full score breakdowns, genre affinities, top artists, skip analysis, and listening stats per user |
| 🌌 | **Music Universe Map** | Interactive zoom-driven graph of your taste — genres, artists, connections, skip signals, drift, and track orbits |
| 🎸 | **Multi-Source Enrichment** | Spotify, Last.fm, Deezer, MusicBrainz, Billboard — layered signals, no single point of failure. Deezer similar-artist and popularity data needs no API key |
| 📥 | **Playlist Import** | Import any Spotify, Tidal, or YouTube Music playlist — JellyDJ matches tracks to your library and flags missing ones for Lidarr |
| 🎵 | **YouTube Rip** | Rip any song straight to a managed folder, with matched metadata and album artwork — one click from the browser extension or the JellyDJ UI |
| 🎛️ | **Audio Analysis** | Tracks are analyzed for BPM, Key, Loudness, Beat Clarity, Time Signature, and Acousticness so you can create that perfect dancing or jogging playlist with powerful new filters |
| 💾 | **Playlist Backups** | Rolling revision history for every JellyDJ playlist — browse, diff, and restore any prior version with one click |
| 🧩 | **Browser Extension** | Clip a Spotify or YouTube Music playlist URL directly from your browser, or rip individual YouTube videos — all sent straight to JellyDJ |
| ⏱️ | **Artist Timeouts** | Skip 5+ songs from the same artist in 2 days and they're benched for a week — escalating to 14d and 30d on repeat offences |
| 🏠 | **Truly Self-Hosted** | No cloud, no accounts, no tracking. Your data stays on your hardware |

---

## 📸 Screenshots

### Dashboard
*Billboard Hot 100, system stats, per-user sync status, and live activity feed*

<p align="center">
  <img src=".github/images/shot-dashboard.png" alt="JellyDJ Dashboard" width="100%" />
</p>

### Discovery Queue &amp; Insights
*Review album recommendations with one tap &nbsp;·&nbsp; Deep dive into your taste profile with full score breakdowns*

<p align="center">
  <img src=".github/images/shot-discovery-insights.png" alt="Discovery Queue and Insights" width="100%" />
</p>

### Music Universe Map
*Your entire music taste visualised as an interactive galaxy — zoom from genre clusters down to individual tracks*

<p align="center">
  <img src=".github/images/screenshot-musicUniverse.PNG" alt="Music Universe Map" width="100%" />
</p>

### Playlist Customization
*Build any playlist you can imagine — chain scoring blocks with AND/OR logic, tune sliders, and let it rip*

<p align="center">
  <img src=".github/images/screenshot-playlists.PNG" alt="Playlist Customization" width="100%" />
</p>

### Automation Settings
*Control every scheduler interval, enable auto-download, and tune enrichment — all from the UI*

<p align="center">
  <img src=".github/images/shot-settings.png" alt="Settings" width="50%" />
</p>

### Playlist Import
*Paste a Spotify, Tidal, or YouTube Music playlist URL — JellyDJ matches tracks to your library and surfaces missing ones*

<p align="center">
  <img src=".github/images/screenshot-ImportPlaylist.PNG" alt="Playlist Import" width="100%" />
</p>

### Playlist Backups
*Every playlist change is versioned — browse the full revision history and restore any prior snapshot*

<p align="center">
  <img src=".github/images/screenshot-PlaylistBackup.PNG" alt="Playlist Backups" width="100%" />
</p>

### Browser Extension
*Clip a playlist URL from Spotify or YouTube Music and send it straight to JellyDJ — or rip individual YouTube videos*

<p align="center">
  <img src=".github/images/screenshot-ChromeExtension.PNG" alt="JellyDJ Browser Extension" width="40%" />
</p>

### Rip to JellyDJ
*Hit the Rip to JellyDJ button on any YouTube watch page — confirm or correct the metadata match, then let JellyDJ handle the rest*

<p align="center">
  <img src=".github/images/RipToJellyDJ_Button.PNG" alt="Rip to JellyDJ Button" width="60%" />
</p>

<p align="center">
  <img src=".github/images/RipToJellyDJ_Matcher.PNG" alt="Rip to JellyDJ Metadata Matcher" width="60%" />
</p>

---

## 🌌 Music Universe Map

The Universe Map is an interactive force-directed graph of your personal music taste, accessible from **Insights → Universe**. It visualises everything JellyDJ knows about your listening in a single zoomable canvas.

### Three zoom levels

| Zoom | View | What you see |
|---|---|---|
| Zoomed out | **Galaxy** | Genre bubbles sized and colored by your affinity — brighter = more listened |
| Mid | **Solar** | Artists emerge inside their genre cluster, sized by plays + affinity |
| Zoomed in | **Star** | Click any artist to see their top tracks orbiting as moons |

### What the visuals mean

| Signal | Visual |
|---|---|
| **Node color** | Affinity heat: grey-blue (low) → teal → purple → gold (high). Stale artists (180+ days unplayed) cool toward grey. Fresh + trending artists glow warmer. |
| **Node size** | Blends affinity score and raw play count |
| **↑ / ↓ arrow** | Artist trending up or down on Last.fm (requires enrichment) |
| **Red arc** | Skip rate — sweeps around the node, longer = higher skip percentage |
| **Dashed white ring** | Cross-genre bridge — this artist has similarity connections into another genre |
| **Purple ring** | Replay boost active — you've been deliberately returning to this artist |
| **★** | You have a favourite track by this artist |

### Interactions

- **Click an artist** — highlights direct connections in gold, second-degree connections in silver, dims everything else. The artist node shrinks to an anchor dot; top tracks orbit around it as moons.
- **Click a track moon** — opens a track detail card showing play count, recommendation score, skip penalty, and cooldown status.
- **Hover an artist** — previews connections at lower intensity without committing to a selection.
- **Search box** — highlights matching artists across the whole graph.
- **Sliders** — filter by minimum affinity or cap artist count without resetting your zoom position.
- **⛶ Full** — expands to a true fullscreen overlay. **Esc** or **✕ Exit** to return.

### Track moons (zoomed in, artist selected)

Each moon represents one of the artist's top tracks. A red arc around the moon indicates skip penalty for that specific track. A `↺` sparkle means replay boost is active. Favourite tracks glow gold.

---

## ✨ Smart Mixes &amp; the Taste Engine

Smart Mixes live under **Listen** and **Smart Mixes** in the sidebar (press ▶ to play them in the browser) and on the **For You** screen of the Android app and Android Auto. *Your Mix* and *Discover Weekly* are also mirrored to Jellyfin as playlists (e.g. *Your Mix - Sam*), plus one shared playlist per in-season holiday (e.g. *Christmas Mix*), so other Jellyfin apps get them too.

| Mix | Refreshes | What it is |
|---|---|---|
| **Your Mix** | every 4 hours | Your favourites, deep cuts, things you haven't played in a while, and a few new-to-you tracks |
| **Daily Mixes** (up to 8) | daily | One mix per side of your taste: *Pop Mix*, *Singer-Songwriter Mix*, *Classic Hard Rock Mix*… Artists are grouped by what you play together, similar-artist links and *distinctive* shared genres, so each mix stays in one lane. Max 3 songs per artist |
| **Discover Weekly** | Mondays | Unheard tracks from your library, by artists similar to ones you love |
| **On Repeat** | daily | What you've been playing most lately |
| **Rediscover** | daily | Songs you loved but haven't played in months |
| **New Arrivals** | daily | Recently added music, best matches first |
| **Holiday mixes** | daily, in season only | Every song tagged for the holiday in Jellyfin, shuffled: *Christmas*, *Halloween*, *Easter*… One mix shared by everyone. Appears when the season starts and disappears when it ends |

**How it picks tracks.** Every track has a "how much do you like this" estimate built from what you *finish*, *skip early*, *skip late*, favourite or dislike. Tracks you've never heard borrow an estimate from their album, artist, similar artists and genres. Picks are sampled from those estimates (so uncertain tracks get a fair chance instead of being ignored), then a separate **fatigue** factor keeps tracks you played heavily this week out of rotation for a while. Tracks JellyDJ *served* in the last few days are held back too (favourites only a little), so tomorrow's mixes aren't a rerun of today's. Plays started by JellyDJ itself count for a bit less than plays you chose, so mixes don't reinforce themselves into a 50-song loop.

**Holiday mixes.** Give songs a genre or tag in Jellyfin that names the holiday (e.g. `Christmas`) and JellyDJ does the rest after its next library scan. The tag has to be on the songs; a tag on just the album isn't read. Only real tags count, so a song merely called "Ghost" won't land in *Halloween*. The mixes show up during these dates (server time zone, `TZ`):

| Holiday | Dates | Holiday | Dates |
|---|---|---|---|
| Christmas | Dec 1 – 31 | Easter | Mar 15 – Apr 30 |
| Hanukkah | Dec 1 – Jan 5 | Valentine's Day | Feb 1 – 14 |
| New Year | Dec 26 – Jan 2 | Halloween | Oct 1 – 31 |
| Thanksgiving | Nov 1 – 30 | | |

**Variety check.** The Smart Mixes page shows how many different tracks were served recently, how many got played, the skip rate, and how many new-to-you tracks you finished, so you can see whether things are improving.

**Voice.** "Hey Google, play Fleetwood Mac on JellyDJ" (or "play classic rock mix on JellyDJ", "play daily mix 2 on JellyDJ", "play music on JellyDJ").

**Web player.** The **Listen** page is the browser version of the app's home screen. Pick a mix, album or playlist, search your library (by song, artist or album), or start a radio from a top artist. The player bar stays at the bottom of every page and has a heart, shuffle, repeat, a seek bar, volume and a queue. It works with your keyboard's media keys and the space bar, and a reload resumes where you were. Audio streams through JellyDJ using a short-lived stream ticket that only opens the stream and artwork proxies.

**Artwork cache.** Album covers are fetched from Jellyfin once, then served from `/config/cache/artwork` for a week (up to 500 MB; change with `ARTWORK_CACHE_MB`). If you replace a cover in Jellyfin and want to see it right away, delete that folder.

**Settings.** Pushing mixes to Jellyfin can be turned off with `smart_mix_push_enabled` in automation settings. *Rebuild now* on the Smart Mixes page forces a refresh.

---

## 🎛️ Playlist Customization

JellyDJ's playlist editor lets you build entirely custom playlists using a block-based scoring system. Every playlist is a chain of **filter blocks** connected by AND/OR logic — combine as many signals as you want and the engine handles the rest.

### How It Works

Each playlist is built from one or more **OR groups**, each containing one or more **AND filter blocks**. A track must satisfy all AND conditions within at least one OR group to be included.

### Available Filter Blocks

| Block | What It Does |
|---|---|
| **Final Score** | Filter by your personal blended score for every track (0–99). Use a high minimum (e.g. 81–99) to get only your most loved songs. |
| **Replay Boost** | Surface tracks you've been deliberately seeking out. Set a low minimum (e.g. 0.1) for any replay signal, or a high maximum (e.g. 2.0) to exclude current obsessions. |
| **Jitter** | Randomize track ordering so every playlist generation feels different. 15% = gentle shuffle; higher values = more chaos. |

### Replay Boost Explained

Replay boost is calculated from deliberate artist volume within 7 days — passive listening doesn't count. This makes it a strong signal for "I keep going back to this" vs. "this came up on shuffle."

- **Low min (e.g. 0.1):** surface mildly-replayed artists
- **High max (e.g. 2.0):** exclude your current obsessions to keep playlists varied
- Requires skip/replay training to have run at least once

### Block Chaining

Blocks can be chained with **AND** (track must match all) or **OR** (track matches any group). This lets you build sophisticated playlists like:

> *(High Final Score AND Low Replay Boost)* **OR** *(High Replay Boost AND Jitter)*

Which would translate to: "Give me songs I love that I haven't been hammering lately, OR my current obsessions in a random order."

### Playlist Templates

Pre-built playlist templates are available for common use cases (*For You*, *New For You*, *Most Played*, *Recently Played*, *I Remember That Song*). You can use these as-is or clone and customize them as a starting point.

---

## 📥 Playlist Import

JellyDJ can import playlists from **Spotify**, **Tidal**, and **YouTube Music** directly into your Jellyfin library. Paste a playlist URL on the **Import** page and JellyDJ will:

1. Fetch the playlist tracks from the source service
2. Match each track against your local library by title and artist
3. Create a Jellyfin playlist with the matched songs
4. Flag any missing tracks so you can send them to Lidarr for download

### Browser Extension

The **JellyDJ Browser Extension** lets you clip a playlist from Spotify or YouTube Music without leaving your browser — hit the extension button on any playlist page, confirm the import, and JellyDJ handles the rest. No copy-pasting URLs required.

The extension also adds a **Rip to JellyDJ** button on any YouTube watch page. See [YouTube Rip](#-rip-from-youtube) below for details.

The extension communicates with your self-hosted JellyDJ instance directly. You configure your server URL and a personal API key (generated in **Settings → API Keys**) once, and it works from then on.

---

## 🎵 Rip from YouTube

JellyDJ can rip any YouTube video to a properly tagged, album-art-matched MP3 and save it directly into your Jellyfin-watched music folder — no third-party tools or manual file moves required.

### How It Works

1. You submit a YouTube URL (via the browser extension's **Rip to JellyDJ** button, or from the JellyDJ UI).
2. JellyDJ downloads the best available audio stream via yt-dlp and re-encodes it to **320 kbps MP3 CBR** using ffmpeg.
3. If you confirmed a MusicBrainz match in the pre-rip modal, JellyDJ fetches proper album art from the **Cover Art Archive** and writes correct ID3 tags (title, artist, album, year, MusicBrainz IDs). Otherwise it falls back to the YouTube thumbnail, center-cropped to a square.
4. The finished MP3 is saved into your configured rips folder, organised as `Artist/Album/Title.mp3` (or `Artist/Title.mp3` when no album is set).
5. A `cover.jpg` is also written alongside the MP3 so Jellyfin finds art via both file-based and tag-based scanning.
6. Jellyfin triggers a library rescan automatically after each successful rip.

> **Audio quality note:** YouTube serves audio at 128–160 kbps. The 320 kbps MP3 output is a re-encode at a higher container bitrate — it does not recover quality that wasn't in the source stream.

### Setup

**1. Point `YOUTUBE_RIPS_PATH` at a folder Jellyfin watches**

Add this to your `.env` — it must be a path that exists on your Docker host **and** is already part of your Jellyfin music library:

```env
# Windows example (Docker Desktop)
YOUTUBE_RIPS_PATH=D:/Music/YoutubeRips

# Linux example
YOUTUBE_RIPS_PATH=/mnt/media/music/youtube-rips
```

**2. Verify your docker-compose mounts that path**

The `docker-compose.yml` already has the binding — just make sure `YOUTUBE_RIPS_PATH` is set before you bring the stack up:

```yaml
volumes:
  - ${YOUTUBE_RIPS_PATH:-jellydj-youtube-rips}:/music/youtube-rips
```

**3. Restart the stack**

```bash
docker compose up -d
```

**4. Verify it's working**

Try a rip from the JellyDJ UI or browser extension. After a successful rip, check that the file appears in your configured folder. Trigger a Jellyfin library scan if the track doesn't appear automatically within a minute.

### Geo-restricted and age-gated videos

Some videos (VEVO, Disney, age-restricted content) require a YouTube login cookie to download. JellyDJ supports this via a standard `cookies.txt` file:

1. While logged into YouTube in your browser, export your cookies using a browser extension such as **Get cookies.txt LOCALLY** (Chrome) or **cookies.txt** (Firefox). Save the file as `cookies.txt`.
2. Copy it into the running container:

```bash
docker cp cookies.txt jellydj-backend:/config/youtube-cookies.txt
```

JellyDJ auto-detects `/config/youtube-cookies.txt` at startup — no restart or env change required. Alternatively, set `YOUTUBE_COOKIES_FILE` in your `.env` to an explicit path inside the container.

> ⚠️ Your cookies.txt grants full access to your YouTube account. Treat it like a password — don't share it and don't commit it to version control.

### Concurrency

JellyDJ allows up to **2 simultaneous rip jobs**. Submitting a third will return an HTTP 429 until a slot opens. Submitting the same URL twice while a job is in progress returns the existing job ID instead of starting a duplicate.

---

## 💾 Playlist Backups

JellyDJ automatically keeps a rolling revision history for every playlist it manages. Every time a playlist is regenerated, a snapshot of its track list is saved.

From the **PL Backups** page you can:

- **Browse** the full version history for any playlist
- **View** exactly which tracks were in each revision and when it was generated
- **Restore** any prior version to Jellyfin with one click
- **Delete** all stored backups for a playlist to free up space

Each backup entry shows the track count and timestamp, making it easy to spot when a playlist changed and roll back if a regeneration produced unexpected results.

---

## 🎛️ Audio Analysis

JellyDJ can analyze every track in your library for a set of acoustic properties, making it possible to build playlists tuned to a specific feeling or activity — not just taste scores.

### What Gets Analyzed

| Property | What It Measures |
|---|---|
| **BPM** | Tempo in beats per minute — filter by range to target workout, chill, or dance playlists |
| **Key** | Musical key (C, D, E … B, in major or minor) — useful for DJ-style harmonic mixing |
| **Loudness** | Integrated loudness in LUFS — distinguish energetic tracks from quiet background listening |
| **Beat Clarity** | How strongly the beat pulse is defined — high clarity = reliable rhythm for workouts |
| **Time Signature** | 3/4, 4/4, 6/8 etc. — filter out waltzes when you want straight-ahead driving music |
| **Acousticness** | Confidence that the track is acoustic vs. electronic/produced (0–1 scale) |

### Using Audio Analysis in Playlists

Once analysis has run, these properties are available as filter blocks in the **Playlist Customization** editor. Chain them with the existing scoring blocks — for example:

> *(BPM 120–160 AND Beat Clarity > 0.7)* **OR** *(Final Score > 85)*

Which would give you: "high-energy tracks at jogging tempo, or anything you love regardless of tempo."

Analysis runs as a background job and can also be triggered manually from the Settings page. Tracks added after initial analysis are picked up on the next scheduled run.

---

## 🏗️ How It Works

<p align="center">
  <img src=".github/images/architecture.png" alt="Architecture" width="100%" />
</p>

JellyDJ runs as two Docker containers (FastAPI backend + React frontend) alongside your existing Jellyfin and Lidarr setup. It **never touches your media files** — it only reads play history via the Jellyfin API and writes back playlist metadata.

Every 6 hours (configurable), JellyDJ:
1. Pulls play history from Jellyfin for each user
2. Rebuilds artist + genre affinity profiles per person
3. Scores every track in the library
4. Regenerates smart playlists in Jellyfin
5. Refreshes the discovery queue with new album recommendations

Approved discoveries are automatically sent to Lidarr for download.

---

## 🧩 Browser Extension

The JellyDJ browser extension adds a **Send to JellyDJ** button to Spotify, Tidal, and YouTube Music playlist pages, and a **Rip to JellyDJ** button on individual YouTube watch pages. It is not published to the Chrome Web Store — install it as an unpacked extension:

### Installation (Chrome / Edge / Brave)

1. Download or clone this repository so you have the `browser-extension/` folder on your machine.
2. Open `chrome://extensions` (or `edge://extensions` / `brave://extensions`).
3. Enable **Developer mode** (toggle in the top-right corner).
4. Click **Load unpacked** and select the `browser-extension/` folder.
5. The JellyDJ icon appears in your toolbar.

### First-time configuration

1. Click the JellyDJ toolbar icon.
2. Enter your **JellyDJ URL** (e.g. `http://192.168.1.100:7879`).
3. Enter your **API key** — generate one in JellyDJ under **Settings → API Keys**.
4. Click **Save settings**. The extension verifies the connection and shows your username if everything is correct.

### What it does on each site

| Site | What happens |
|---|---|
| **Spotify** playlist page | Injects a **Send to JellyDJ** button into the action bar. Click it to scrape the visible track list and send it to JellyDJ for matching against your library. Long playlists are auto-scrolled to capture all tracks. |
| **Tidal** playlist page | Same as Spotify — floating **Send to JellyDJ** button scrapes and sends the track list. |
| **YouTube Music** playlist page | Same as above — works on YTM playlist and album pages. |
| **YouTube** watch page (`/watch`) | Shows a **Rip to JellyDJ** button below the video. Clicking it opens a pre-rip modal where you can confirm or correct the song metadata (title, artist, album, year) via MusicBrainz search before the rip starts. |

---

## ⚙️ Configuration

All settings are managed from the web UI. The `.env` file only needs the secret key, port, and any paths.

| Setting | Default | Description |
|---|---|---|
| `JELLYDJ_PORT` | `7879` | Host port for the web UI |
| `SECRET_KEY` | *(required)* | Encrypts stored credentials — generate once, don't change |
| `TZ` | `UTC` | Timezone for scheduled jobs and display |
| `DATABASE_URL` | `sqlite:////config/jellydj.db` | SQLite (default) or PostgreSQL for larger libraries |
| `YOUTUBE_RIPS_PATH` | *(unset)* | Host path to a folder your Jellyfin music library watches — ripped MP3s are written here |
| `YOUTUBE_COOKIES_FILE` | *(auto-detected)* | Container path to a `cookies.txt` for age-gated / geo-restricted YouTube videos |

### External API Keys *(all optional)*

| Service | Used For | Required? |
|---|---|---|
| **Jellyfin** | Play history, playlist write-back | ✅ Core |
| **Lidarr** | Auto-download approved albums | Optional |
| **Spotify** | Popularity scores, album metadata | Optional |
| **Last.fm** | Artist similarity, tags, enrichment | Optional |
| **Billboard** | Hot 100 chart data | ✅ Free, no key needed |

---

## 🔄 Updating

```bash
docker compose pull
docker compose up -d
```

Your library data and settings live in the `jellydj-config` Docker volume and persist across updates.

---

## 🛠️ Troubleshooting

**View live logs**
```bash
docker compose logs -f
```

**Reset everything** *(destructive — deletes all data)*
```bash
docker compose down -v
```

**Billboard chart not loading**
Billboard has no official API, so JellyDJ reads the public Hot 100 page with its own parser. The first load takes ~10 seconds. If it fails, check that your Docker host has outbound internet access, then use **Test** on the Connections page. The error there says whether billboard.com was unreachable or its page layout changed. Until a refresh succeeds, the dashboard keeps showing the last chart it fetched.

**Playlists not appearing in Jellyfin**
Make sure the Jellyfin API key has write permissions and that at least one library scan has completed successfully.

**Discovery queue is empty**
Run a full index first (Dashboard → Index Now), then trigger a Discovery Refresh from the Settings page.

**YouTube rip fails with "not available" or "geo-restricted"**
Export a `cookies.txt` from your browser while logged into YouTube and copy it into the container:
```bash
docker cp cookies.txt jellydj-backend:/config/youtube-cookies.txt
```
JellyDJ auto-detects it there — no restart needed.

**Ripped MP3s don't appear in Jellyfin**
Check that `YOUTUBE_RIPS_PATH` in your `.env` points to a folder that is already part of a Jellyfin music library. The path must exist on the Docker host before the stack starts. Run a manual library scan in Jellyfin if the file is present but not indexed.

**YouTube rip returns "Too many rips in progress"**
JellyDJ allows 2 concurrent rip jobs. Wait for a current rip to finish before submitting another.

---

## 🔨 Building from Source

Most users should use the prebuilt images above. If you want to build locally (for development or customization):

```bash
git clone https://github.com/TehRainMan17/JellyDJ.git
cd JellyDJ
cp .env.example .env
# edit .env with your SECRET_KEY
docker compose up --build -d
```

Images are automatically rebuilt and published to Docker Hub on every commit to `main`.

---

## 🤝 Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR.

- 🐛 **Bug reports** → [open an issue](https://github.com/TehRainMan17/JellyDJ/issues)
- 💡 **Feature requests** → [open a discussion](https://github.com/TehRainMan17/JellyDJ/discussions)
- 🔧 **Pull requests** → fork, branch off `main`, and submit

---