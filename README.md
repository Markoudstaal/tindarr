# Tindarr

A Tinder-like interface for cleaning up your Radarr & Sonarr libraries.
Swipe through your movies and series — **keep**, **super like**, or **delete** them with their files.

Integrates with **Tautulli** to show watch history, play counts, and match media between your \*arr apps and Plex.
Optionally integrates with **Maintainerr** to flag items that are already queued for deletion,
and with **Seerr** (or Overseerr/Jellyseerr) to show who requested each title.

> ⚠️ **This project was fully vibecoded. Use at your own risk. Deletion is permanent and irreversible.**

## Setup

### Configure API keys

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
# edit .env with your Radarr/Sonarr/Tautulli URLs and API keys
```

Or set environment variables directly:

```bash
export RADARR_URL=http://localhost:7878
export RADARR_API_KEY=your_key
export SONARR_URL=http://localhost:8989
export SONARR_API_KEY=your_key
export TAUTULLI_URL=http://localhost:8181
export TAUTULLI_API_KEY=your_key
```

Optional public URLs for external links on cards:

```bash
export RADARR_PUBLIC_URL=https://radarr.example.com
export SONARR_PUBLIC_URL=https://sonarr.example.com
export TAUTULLI_PUBLIC_URL=https://tautulli.example.com
```

Optional Maintainerr integration (no API key needed). Cards in an active Maintainerr
collection get a "🗑 Leaving in N days" badge:

```bash
export MAINTAINERR_URL=http://localhost:6246
export MAINTAINERR_PUBLIC_URL=https://maintainerr.example.com
```

Optional Seerr integration (API key from Seerr → Settings → General). Cards for
requested titles show a "🙋 <requester>" badge:

```bash
export SEERR_URL=http://localhost:5055
export SEERR_API_KEY=your_key
export SEERR_PUBLIC_URL=https://seerr.example.com
```

### Option A: Docker Compose (recommended)

Copy the example Compose file and adjust it to your needs:

```bash
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

This builds the image from the included `Dockerfile` (which runs the app with Gunicorn) and starts the container in the background. The `docker-compose.yml` automatically passes your `.env` variables to the container and persists data via a `./data` volume.

### Option B: Run directly with Python

```bash
pip install -r requirements.txt
export $(cat .env | xargs)
python app.py
```

Open **http://localhost:5000** in your browser.

## Controls

| Action | Gesture | Keyboard |
|--------|---------|----------|
| Keep | Swipe right / tap ❤️ | → |
| Delete | Swipe left / tap 🗑️ | ← |
| Super Like | Swipe up / tap ⭐ | ↑ |
| Go Back | Sidebar button | ↓ |

## How it works

- Fetches all movies from Radarr and all series from Sonarr
- Shuffles them into a random deck of cards
- Each card shows the title, year, poster, size, rating, Tautulli watch stats, and (if configured) when Maintainerr will delete it and who requested it in Seerr
- **Swipe right (Keep)**: marks the item as "kept" and moves to the next card
- **Swipe up (Super Like)**: permanently removes the item from the deck so it never appears again
- **Swipe left (Delete)**: after a confirmation prompt, sends a DELETE request to Radarr/Sonarr which removes the entry **and deletes files from disk**

### Deck progress & reset

The deck counts down as you swipe through every movie and series. Once all items have been reviewed, you'll see a "you're all caught up" message. Use the **Start over** button in the left sidebar to reset all kept items and go through the deck again. Super liked and deleted items do not come back.

### Go back

The **Go back** button in the left sidebar (or ↓) undoes your last keep or super like, returning you to the previous card. The action history resets when a deletion occurs (deletions are irreversible) or when the deck is reloaded.

### Tautulli matching

Tindarr automatically matches your Radarr/Sonarr media to Tautulli using external IDs (IMDb, TMDb, TVDB) and title matching. For each matched item, the card displays play count, last watched date, and a direct link to Tautulli.

If a title can't be auto-matched, it shows as **⚠ Unmatched** on the card. Items with no files on disk (not yet released) are marked **⏳ Not available yet** and skip Tautulli matching entirely.

### Manual matching

The right sidebar shows the current match status for every card. From there you can:

- **View** the current Tautulli match (auto or manual), including play stats and a link
- **Unmatch** an incorrect auto-match or manual match
- **Search Tautulli** and pick the correct title to create a manual match
- Manual matches are saved in the database and persist across syncs

> ⚠️ **Deletion is permanent.** Swiping left will delete media files from your disk.
