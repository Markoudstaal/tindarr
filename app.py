import os
import random
import re
import sqlite3
import threading
import time
import requests
from datetime import datetime
from flask import Flask, jsonify, render_template, request
from config import (RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY,
                    TAUTULLI_URL, TAUTULLI_API_KEY,
                    RADARR_PUBLIC_URL, SONARR_PUBLIC_URL, TAUTULLI_PUBLIC_URL)

app = Flask(__name__)

DB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DB_DIR, exist_ok=True)
DB_PATH = os.path.join(DB_DIR, "tindarr.db")

SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL", 300))  # seconds between syncs

# ── In-memory card cache ────────────────────────────────────────
_cache_lock = threading.Lock()
_card_cache = []        # list of card dicts, ready to serve
_cache_ready = False    # True after first successful sync
_cache_syncing = False  # True while a sync is in progress
_last_sync = None       # datetime of last successful sync


def _get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS superliked ("
        "  media_type TEXT NOT NULL,"
        "  media_id   INTEGER NOT NULL,"
        "  title      TEXT,"
        "  created_at TEXT DEFAULT (datetime('now')),"
        "  PRIMARY KEY (media_type, media_id)"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deleted ("
        "  id         INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  media_type TEXT NOT NULL,"
        "  media_id   INTEGER NOT NULL,"
        "  title      TEXT,"
        "  size_gb    REAL DEFAULT 0,"
        "  deleted_at TEXT DEFAULT (datetime('now'))"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS manual_match ("
        "  media_type TEXT NOT NULL,"
        "  media_id   INTEGER NOT NULL,"
        "  tautulli_title TEXT NOT NULL,"
        "  rating_key TEXT DEFAULT '',"
        "  PRIMARY KEY (media_type, media_id)"
        ")"
    )
    # Migration: add rating_key column to existing manual_match tables
    try:
        conn.execute("ALTER TABLE manual_match ADD COLUMN rating_key TEXT DEFAULT ''")
    except Exception:
        pass  # column already exists
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kept ("
        "  media_type TEXT NOT NULL,"
        "  media_id   INTEGER NOT NULL,"
        "  title      TEXT,"
        "  created_at TEXT DEFAULT (datetime('now')),"
        "  PRIMARY KEY (media_type, media_id)"
        ")"
    )
    conn.commit()
    return conn


def _get_superliked_ids():
    conn = _get_db()
    rows = conn.execute("SELECT media_type, media_id FROM superliked").fetchall()
    conn.close()
    return {(r[0], r[1]) for r in rows}


def _get_kept_ids():
    conn = _get_db()
    rows = conn.execute("SELECT media_type, media_id FROM kept").fetchall()
    conn.close()
    return {(r[0], r[1]) for r in rows}


def _get_manual_matches():
    conn = _get_db()
    rows = conn.execute("SELECT media_type, media_id, tautulli_title, COALESCE(rating_key, '') FROM manual_match").fetchall()
    conn.close()
    return {(r[0], r[1]): {"title": r[2], "ratingKey": r[3]} for r in rows}


def _headers(api_key):
    return {"X-Api-Key": api_key}


# ── Radarr helpers ──────────────────────────────────────────────

def radarr_get_movies():
    resp = requests.get(
        f"{RADARR_URL}/api/v3/movie",
        headers=_headers(RADARR_API_KEY),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def radarr_delete_movie(movie_id):
    resp = requests.delete(
        f"{RADARR_URL}/api/v3/movie/{int(movie_id)}",
        headers=_headers(RADARR_API_KEY),
        params={"deleteFiles": "true", "addImportExclusion": "false"},
        timeout=120,
    )
    resp.raise_for_status()


# ── Sonarr helpers ──────────────────────────────────────────────

def sonarr_get_series():
    resp = requests.get(
        f"{SONARR_URL}/api/v3/series",
        headers=_headers(SONARR_API_KEY),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def sonarr_delete_series(series_id):
    resp = requests.delete(
        f"{SONARR_URL}/api/v3/series/{int(series_id)}",
        headers=_headers(SONARR_API_KEY),
        params={"deleteFiles": "true"},
        timeout=120,
    )
    resp.raise_for_status()


# ── Normalise into a unified card format ────────────────────────

def _poster_url(item, base_url):
    """Extract a usable poster URL from a Radarr/Sonarr item."""
    for img in item.get("images", []):
        if img.get("coverType") == "poster":
            url = img.get("remoteUrl") or img.get("url", "")
            if url.startswith("/"):
                url = f"{base_url}{url}"
            return url
    return ""


# ── Tautulli helpers ───────────────────────────────────────

def _normalize_title(title):
    """Normalize a title for fuzzy matching: lowercase, strip punctuation & articles."""
    t = (title or "").lower().strip()
    t = re.sub(r"\(\d{4}\)$", "", t).strip()
    t = re.sub(r"^(the|a|an)\s+", "", t)
    t = re.sub(r"[^a-z0-9 ]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _extract_ids_from_guids(guids):
    """Extract external IDs from Tautulli/Plex guids list.
    Handles formats like:
      'imdb://tt1234567', 'tmdb://12345', 'tvdb://12345',
      'com.plexapp.agents.imdb://tt1234567?lang=en',
      'com.plexapp.agents.thetvdb://12345/...'
    """
    ids = {}
    for g in (guids if isinstance(guids, list) else []):
        g = g if isinstance(g, str) else str(g.get("id", "") if isinstance(g, dict) else g)
        g_lower = g.lower()
        m = re.search(r"imdb://(tt\d+)", g_lower)
        if m:
            ids["imdb"] = m.group(1)
        m = re.search(r"tmdb://(\d+)", g_lower)
        if m:
            ids["tmdb"] = m.group(1)
        m = re.search(r"(?:tvdb|thetvdb)://(\d+)", g_lower)
        if m:
            ids["tvdb"] = m.group(1)
    return ids


def tautulli_get_watch_stats():
    """Fetch watch stats from Tautulli.
    Returns (by_id, by_exact, by_normalized, by_title_year, by_rating_key) dicts.
    """
    if not TAUTULLI_API_KEY:
        return {}, {}, {}, {}, {}

    by_id = {}          # "imdb:tt1234567" or "tmdb:12345" or "tvdb:12345"
    by_exact = {}       # exact lowercase title
    by_normalized = {}  # normalized title
    by_title_year = {}  # "normalized_title|year"
    by_rating_key = {}  # rating_key string
    try:
        libs_resp = requests.get(
            f"{TAUTULLI_URL}/api/v2",
            params={"apikey": TAUTULLI_API_KEY, "cmd": "get_libraries"},
            timeout=15,
        )
        libs_resp.raise_for_status()
        libraries = libs_resp.json().get("response", {}).get("data", [])

        for lib in libraries:
            section_id = lib.get("section_id")
            section_type = lib.get("section_type")
            if section_type not in ("movie", "show"):
                continue

            media_resp = requests.get(
                f"{TAUTULLI_URL}/api/v2",
                params={
                    "apikey": TAUTULLI_API_KEY,
                    "cmd": "get_library_media_info",
                    "section_id": section_id,
                    "length": 10000,
                },
                timeout=30,
            )
            media_resp.raise_for_status()
            items = media_resp.json().get("response", {}).get("data", {}).get("data", [])

            for item in items:
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                play_count = int(item.get("play_count") or 0)
                last_played = item.get("last_played") or ""
                year = str(item.get("year", "")).strip()
                last_played_str = ""
                if last_played:
                    try:
                        last_played_str = datetime.fromtimestamp(
                            int(last_played)
                        ).strftime("%b %d, %Y")
                    except (ValueError, TypeError, OSError):
                        pass

                entry = {
                    "playCount": play_count,
                    "lastWatched": last_played_str,
                    "addedAt": item.get("added_at", ""),
                    "tautulliTitle": title,
                    "ratingKey": str(item.get("rating_key", "")),
                }

                # Try to extract external IDs from guid fields
                guids = item.get("guids", [])
                guid = item.get("guid", "")
                all_guids = list(guids) if guids else []
                if guid:
                    all_guids.append(guid)
                ext_ids = _extract_ids_from_guids(all_guids)
                for id_type, id_val in ext_ids.items():
                    by_id[f"{id_type}:{id_val}"] = entry

                # Also fetch metadata per rating_key to get GUIDs (if guids empty)
                rating_key = item.get("rating_key", "")
                if rating_key and not ext_ids:
                    try:
                        meta_resp = requests.get(
                            f"{TAUTULLI_URL}/api/v2",
                            params={
                                "apikey": TAUTULLI_API_KEY,
                                "cmd": "get_metadata",
                                "rating_key": rating_key,
                            },
                            timeout=10,
                        )
                        meta_resp.raise_for_status()
                        meta = meta_resp.json().get("response", {}).get("data", {})
                        meta_guids = meta.get("guids", [])
                        meta_guid = meta.get("guid", "")
                        all_meta_guids = list(meta_guids) if meta_guids else []
                        if meta_guid:
                            all_meta_guids.append(meta_guid)
                        meta_ids = _extract_ids_from_guids(all_meta_guids)
                        for id_type, id_val in meta_ids.items():
                            by_id[f"{id_type}:{id_val}"] = entry
                    except Exception:
                        pass

                rk = str(item.get("rating_key", ""))
                if rk:
                    by_rating_key[rk] = entry
                by_exact[title.lower()] = entry
                norm = _normalize_title(title)
                if norm:
                    by_normalized[norm] = entry
                if norm and year:
                    by_title_year[f"{norm}|{year}"] = entry
    except Exception:
        pass

    return by_id, by_exact, by_normalized, by_title_year, by_rating_key


def _find_watch_stats(title, year, ext_ids, by_id, by_exact, by_normalized, by_title_year):
    """Try multiple strategies to match to Tautulli watch stats.
    ext_ids is a dict like {"imdb": "tt123", "tmdb": "456", "tvdb": "789"} from Radarr/Sonarr.
    """
    # 1. Match by external ID (most reliable)
    for id_type in ("imdb", "tmdb", "tvdb"):
        id_val = ext_ids.get(id_type)
        if id_val:
            stats = by_id.get(f"{id_type}:{id_val}")
            if stats:
                return stats

    # 2. Exact lowercase title match
    stats = by_exact.get(title.lower())
    if stats:
        return stats

    # 3. Normalized title + year
    norm = _normalize_title(title)
    year_str = str(year).strip() if year else ""
    if norm and year_str:
        stats = by_title_year.get(f"{norm}|{year_str}")
        if stats:
            return stats

    # 4. Normalized title only
    if norm:
        stats = by_normalized.get(norm)
        if stats:
            return stats

    # 5. Substring match: check if normalized title is contained in a Tautulli title or vice versa
    if norm:
        for taut_norm, entry in by_normalized.items():
            if norm in taut_norm or taut_norm in norm:
                return entry

    return {}


def _search_tautulli(title):
    """Use Tautulli's search API as a fallback to find watch stats for a title."""
    if not TAUTULLI_API_KEY or not title:
        return {}
    try:
        resp = requests.get(
            f"{TAUTULLI_URL}/api/v2",
            params={"apikey": TAUTULLI_API_KEY, "cmd": "search", "query": title, "limit": 5},
            timeout=8,
        )
        resp.raise_for_status()
        results_list = resp.json().get("response", {}).get("data", {}).get("results_list", {})
        if not isinstance(results_list, dict):
            return {}
        q_norm = _normalize_title(title)
        best = None
        best_score = 0
        for media_key, items in results_list.items():
            if media_key in ("episode", "track", "artist", "album"):
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                t = (item.get("title") or "").strip()
                if not t:
                    continue
                t_norm = _normalize_title(t)
                if t_norm == q_norm:
                    score = 100
                elif t_norm.startswith(q_norm) or q_norm.startswith(t_norm):
                    score = 80
                elif q_norm in t_norm or t_norm in q_norm:
                    score = 60
                else:
                    q_words = set(q_norm.split())
                    t_words = set(t_norm.split())
                    overlap = len(q_words & t_words)
                    total = len(q_words | t_words)
                    score = int((overlap / total) * 50) if total else 0
                if score > best_score:
                    best_score = score
                    play_count = int(item.get("play_count") or 0)
                    last_played = item.get("last_played") or ""
                    last_played_str = ""
                    if last_played:
                        try:
                            last_played_str = datetime.fromtimestamp(
                                int(last_played)
                            ).strftime("%b %d, %Y")
                        except (ValueError, TypeError, OSError):
                            pass
                    best = {
                        "playCount": play_count,
                        "lastWatched": last_played_str,
                        "addedAt": item.get("added_at", ""),
                        "tautulliTitle": t,
                        "ratingKey": str(item.get("rating_key", "")),
                    }
        # Only return if we got a decent match (>= starts-with level)
        if best and best_score >= 60:
            return best
    except Exception:
        pass
    return {}


def _fetch_stats_by_rating_key(rating_key):
    """Fetch play count and last watched directly from Tautulli using a rating_key."""
    if not TAUTULLI_API_KEY or not rating_key:
        return {}
    play_count = 0
    last_watched = ""
    # 1. Try get_metadata — has Plex's authoritative play_count
    try:
        resp = requests.get(
            f"{TAUTULLI_URL}/api/v2",
            params={
                "apikey": TAUTULLI_API_KEY,
                "cmd": "get_metadata",
                "rating_key": rating_key,
            },
            timeout=10,
        )
        resp.raise_for_status()
        meta = resp.json().get("response", {}).get("data", {})
        play_count = int(meta.get("play_count") or 0)
        lp = meta.get("last_played") or ""
        if lp:
            try:
                last_watched = datetime.fromtimestamp(int(lp)).strftime("%b %d, %Y")
            except (ValueError, TypeError, OSError):
                pass
    except Exception:
        pass
    # 2. Fall back to get_history if metadata didn't have plays
    if not play_count:
        try:
            resp = requests.get(
                f"{TAUTULLI_URL}/api/v2",
                params={
                    "apikey": TAUTULLI_API_KEY,
                    "cmd": "get_history",
                    "rating_key": rating_key,
                    "length": 1,
                },
                timeout=10,
            )
            resp.raise_for_status()
            hist_data = resp.json().get("response", {}).get("data", {})
            play_count = int(hist_data.get("recordsFiltered") or 0)
            hist_rows = hist_data.get("data", [])
            if hist_rows and not last_watched:
                try:
                    last_watched = datetime.fromtimestamp(
                        int(hist_rows[0].get("date", 0))
                    ).strftime("%b %d, %Y")
                except (ValueError, TypeError, OSError):
                    pass
        except Exception:
            pass
    if play_count or last_watched:
        return {
            "playCount": play_count,
            "lastWatched": last_watched,
            "ratingKey": str(rating_key),
        }
    return {}


def _format_movie(m):
    size_bytes = m.get("sizeOnDisk") or (m.get("movieFile") or {}).get("size", 0)
    added = m.get("added", "")
    return {
        "id": m["id"],
        "type": "movie",
        "title": m.get("title", "Unknown"),
        "year": m.get("year", ""),
        "overview": m.get("overview", ""),
        "poster": _poster_url(m, RADARR_URL),
        "rating": m.get("ratings", {}).get("imdb", {}).get("value", ""),
        "sizeGB": round(size_bytes / (1024 ** 3), 2),
        "hasFile": m.get("hasFile", False),
        "addedAt": added,
        "titleSlug": m.get("titleSlug", ""),
        "_extIds": {
            "imdb": m.get("imdbId", ""),
            "tmdb": str(m.get("tmdbId", "")) if m.get("tmdbId") else "",
        },
    }


def _format_series(s):
    stats = s.get("statistics", {})
    added = s.get("added", "")
    return {
        "id": s["id"],
        "type": "series",
        "title": s.get("title", "Unknown"),
        "year": s.get("year", ""),
        "overview": s.get("overview", ""),
        "poster": _poster_url(s, SONARR_URL),
        "rating": s.get("ratings", {}).get("value", ""),
        "sizeGB": round(stats.get("sizeOnDisk", 0) / (1024 ** 3), 2),
        "hasFile": stats.get("episodeFileCount", 0) > 0,
        "seasons": stats.get("seasonCount", 0),
        "episodes": f'{stats.get("episodeFileCount", 0)}/{stats.get("totalEpisodeCount", 0)}',
        "addedAt": added,
        "titleSlug": s.get("titleSlug", ""),
        "_extIds": {
            "imdb": s.get("imdbId", ""),
            "tvdb": str(s.get("tvdbId", "")) if s.get("tvdbId") else "",
        },
    }


# ── Routes ──────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html",
                           radarr_public_url=RADARR_PUBLIC_URL,
                           sonarr_public_url=SONARR_PUBLIC_URL,
                           tautulli_public_url=TAUTULLI_PUBLIC_URL)


def _build_cards():
    """Fetch all cards from Radarr/Sonarr, merge Tautulli stats. Returns list of card dicts."""
    cards = []
    by_id, by_exact, by_normalized, by_title_year, by_rating_key = tautulli_get_watch_stats()

    try:
        movies = radarr_get_movies()
        cards.extend(_format_movie(m) for m in movies)
    except Exception:
        pass

    try:
        series = sonarr_get_series()
        cards.extend(_format_series(s) for s in series)
    except Exception:
        pass

    manual_matches = _get_manual_matches()
    unmatched = []
    for card in cards:
        ext_ids = card.pop("_extIds", {})

        # Skip Tautulli matching for items with no files (not released yet)
        if not card.get("hasFile", True):
            card["matched"] = "not_available"
            card["playCount"] = 0
            card["lastWatched"] = ""
            card["ratingKey"] = ""
            continue

        mm = manual_matches.get((card["type"], card["id"]))
        if mm:
            mm_title = mm["title"]
            mm_rk = mm["ratingKey"]
            stats = {}
            # 1. Try rating_key in bulk data
            if mm_rk:
                stats = by_rating_key.get(mm_rk, {})
            # 2. Fall back to title-based lookups
            if not stats.get("playCount"):
                stats = (by_exact.get(mm_title.lower())
                         or by_normalized.get(_normalize_title(mm_title))
                         or {})
            # Always mark as matched when there's a manual match
            card["matched"] = True
            card["matchType"] = "manual"
            card["tautulliTitle"] = mm_title
            card["playCount"] = stats.get("playCount", 0)
            card["lastWatched"] = stats.get("lastWatched", "")
            card["ratingKey"] = mm_rk or stats.get("ratingKey", "")
            tautulli_added = stats.get("addedAt", "")
            if tautulli_added:
                try:
                    card["addedAt"] = datetime.fromtimestamp(
                        int(tautulli_added)
                    ).isoformat()
                except (ValueError, TypeError, OSError):
                    pass
        else:
            stats = _find_watch_stats(
                card["title"], card.get("year", ""), ext_ids,
                by_id, by_exact, by_normalized, by_title_year,
            )
            if stats:
                card["matched"] = True
                card["matchType"] = "auto"
                card["tautulliTitle"] = stats.get("tautulliTitle", "")
                card["playCount"] = stats.get("playCount", 0)
                card["lastWatched"] = stats.get("lastWatched", "")
                card["ratingKey"] = stats.get("ratingKey", "")
                tautulli_added = stats.get("addedAt", "")
                if tautulli_added:
                    try:
                        card["addedAt"] = datetime.fromtimestamp(
                            int(tautulli_added)
                        ).isoformat()
                    except (ValueError, TypeError, OSError):
                        pass
            else:
                unmatched.append(card)

    for card in unmatched[:10]:
        stats = _search_tautulli(card["title"])
        card["matched"] = bool(stats)
        card["matchType"] = "auto" if stats else ""
        card["tautulliTitle"] = stats.get("tautulliTitle", "") if stats else ""
        card["playCount"] = stats.get("playCount", 0)
        card["lastWatched"] = stats.get("lastWatched", "")
        card["ratingKey"] = stats.get("ratingKey", "")
        tautulli_added = stats.get("addedAt", "")
        if tautulli_added:
            try:
                card["addedAt"] = datetime.fromtimestamp(
                    int(tautulli_added)
                ).isoformat()
            except (ValueError, TypeError, OSError):
                pass

    # Mark remaining unmatched cards that didn't go through fallback search
    for card in unmatched[10:]:
        card["matched"] = False

    # For matched cards with a ratingKey but no play stats, ask Tautulli directly.
    # Cap to avoid overwhelming Tautulli and slowing down sync.
    zero_play_cards = [c for c in cards if c.get("ratingKey") and not c.get("playCount")]
    for card in zero_play_cards[:25]:
        rk_stats = _fetch_stats_by_rating_key(card["ratingKey"])
        if rk_stats.get("playCount"):
            card["playCount"] = rk_stats["playCount"]
            if rk_stats.get("lastWatched"):
                card["lastWatched"] = rk_stats["lastWatched"]

    return cards


def _sync_cards():
    """Run a full sync and update the in-memory cache."""
    global _card_cache, _cache_ready, _cache_syncing, _last_sync
    with _cache_lock:
        if _cache_syncing:
            return
        _cache_syncing = True
    try:
        cards = _build_cards()
        with _cache_lock:
            _card_cache = cards
            _cache_ready = True
            _last_sync = datetime.now()
    finally:
        with _cache_lock:
            _cache_syncing = False


def _sync_loop():
    """Background thread: sync immediately, then every SYNC_INTERVAL seconds."""
    _sync_cards()
    while True:
        time.sleep(SYNC_INTERVAL)
        _sync_cards()


# Start the background sync thread (once per process)
_sync_thread = threading.Thread(target=_sync_loop, daemon=True)
_sync_thread.start()


@app.route("/api/cards")
def api_cards():
    """Return a shuffled batch of movies + series from the cache."""
    with _cache_lock:
        ready = _cache_ready
        cards = list(_card_cache)

    if not ready:
        return jsonify({"syncing": True, "cards": []}), 202

    superliked = _get_superliked_ids()
    kept = _get_kept_ids()
    total = len([c for c in cards if (c["type"], c["id"]) not in superliked])
    cards = [c for c in cards if (c["type"], c["id"]) not in superliked
             and (c["type"], c["id"]) not in kept]
    random.shuffle(cards)
    return jsonify({"cards": cards, "total": total, "remaining": len(cards)})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    """Trigger a manual re-sync in the background."""
    with _cache_lock:
        syncing = _cache_syncing
    if syncing:
        return jsonify({"ok": True, "message": "Sync already in progress"})
    threading.Thread(target=_sync_cards, daemon=True).start()
    return jsonify({"ok": True, "message": "Sync started"})


@app.route("/api/sync/status")
def api_sync_status():
    """Return current sync status."""
    with _cache_lock:
        return jsonify({
            "ready": _cache_ready,
            "syncing": _cache_syncing,
            "lastSync": _last_sync.isoformat() if _last_sync else None,
            "cardCount": len(_card_cache),
        })


@app.route("/api/keep", methods=["POST"])
def api_keep():
    """Save a movie or series as kept (swiped right)."""
    data = request.get_json(force=True)
    media_type = data.get("type")
    media_id = data.get("id")
    title = data.get("title", "")
    if media_type not in ("movie", "series") or not isinstance(media_id, int):
        return jsonify({"error": "Invalid payload"}), 400
    conn = _get_db()
    conn.execute(
        "INSERT OR IGNORE INTO kept (media_type, media_id, title) VALUES (?, ?, ?)",
        (media_type, media_id, title),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/restart", methods=["POST"])
def api_restart():
    """Clear the kept table so all non-superliked items reappear."""
    conn = _get_db()
    conn.execute("DELETE FROM kept")
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/undo", methods=["POST"])
def api_undo():
    """Undo a keep or superlike action."""
    data = request.get_json(force=True)
    media_type = data.get("type")
    media_id = data.get("id")
    action = data.get("action")  # "keep" or "superlike"
    if media_type not in ("movie", "series") or not isinstance(media_id, int):
        return jsonify({"error": "Invalid payload"}), 400
    conn = _get_db()
    if action == "superlike":
        conn.execute("DELETE FROM superliked WHERE media_type = ? AND media_id = ?", (media_type, media_id))
    else:
        conn.execute("DELETE FROM kept WHERE media_type = ? AND media_id = ?", (media_type, media_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/superlike", methods=["POST"])
def api_superlike():
    """Save a movie or series as super-liked so it won't appear again."""
    data = request.get_json(force=True)
    media_type = data.get("type")
    media_id = data.get("id")
    title = data.get("title", "")
    if media_type not in ("movie", "series") or not isinstance(media_id, int):
        return jsonify({"error": "Invalid payload"}), 400
    conn = _get_db()
    conn.execute(
        "INSERT OR IGNORE INTO superliked (media_type, media_id, title) VALUES (?, ?, ?)",
        (media_type, media_id, title),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/superlikes")
def api_superlikes_list():
    """Return all super-liked items."""
    conn = _get_db()
    rows = conn.execute(
        "SELECT media_type, media_id, title, created_at FROM superliked ORDER BY created_at DESC"
    ).fetchall()
    conn.close()
    return jsonify([
        {"type": r[0], "id": r[1], "title": r[2], "createdAt": r[3]}
        for r in rows
    ])


@app.route("/api/delete/<media_type>/<int:media_id>", methods=["DELETE"])
def api_delete(media_type, media_id):
    """Delete a movie or series (including files on disk)."""
    try:
        if media_type == "movie":
            radarr_delete_movie(media_id)
        elif media_type == "series":
            sonarr_delete_series(media_id)
        else:
            return jsonify({"error": "Invalid media type"}), 400
    except requests.exceptions.Timeout:
        return jsonify({"error": "Upstream server timed out"}), 504
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 502

    # Record the deletion for stats
    body = request.get_json(silent=True) or {}
    title = body.get("title", "")
    size_gb = body.get("sizeGB", 0)
    conn = _get_db()
    conn.execute(
        "INSERT INTO deleted (media_type, media_id, title, size_gb) VALUES (?, ?, ?, ?)",
        (media_type, media_id, title, size_gb),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/stats")
def api_stats():
    """Return deletion, superlike, and disk usage stats."""
    conn = _get_db()
    row = conn.execute(
        "SELECT"
        "  COALESCE(SUM(CASE WHEN media_type='movie' THEN 1 ELSE 0 END), 0),"
        "  COALESCE(SUM(CASE WHEN media_type='series' THEN 1 ELSE 0 END), 0),"
        "  COALESCE(SUM(size_gb), 0)"
        " FROM deleted"
    ).fetchone()
    sl = conn.execute("SELECT COUNT(*) FROM superliked").fetchone()
    conn.close()

    # Gather disk usage from Radarr & Sonarr diskspace API
    disks = {}
    for label, url, key in [
        ("radarr", RADARR_URL, RADARR_API_KEY),
        ("sonarr", SONARR_URL, SONARR_API_KEY),
    ]:
        if not key:
            continue
        try:
            resp = requests.get(
                f"{url}/api/v3/diskspace",
                headers=_headers(key),
                timeout=8,
            )
            resp.raise_for_status()
            for d in resp.json():
                path = d.get("path") or d.get("label") or label
                free = d.get("freeSpace", 0)
                total = d.get("totalSpace", 0)
                if path not in disks and (total > 0 or free > 0):
                    disks[path] = {"free": free, "total": total}
        except Exception:
            pass
    # Fallback: try rootfolder endpoint if diskspace returned nothing
    if not disks:
        for label, url, key in [
            ("radarr", RADARR_URL, RADARR_API_KEY),
            ("sonarr", SONARR_URL, SONARR_API_KEY),
        ]:
            if not key:
                continue
            try:
                resp = requests.get(
                    f"{url}/api/v3/rootfolder",
                    headers=_headers(key),
                    timeout=8,
                )
                resp.raise_for_status()
                for rf in resp.json():
                    path = rf.get("path", label)
                    free = rf.get("freeSpace", 0)
                    total = rf.get("totalSpace", 0)
                    if path not in disks and (total > 0 or free > 0):
                        disks[path] = {"free": free, "total": total}
            except Exception:
                pass

    disk_list = []
    for path, info in disks.items():
        total = info["total"]
        free = info["free"]
        if total > 0:
            total_gb = round(total / (1024 ** 3), 1)
            free_gb = round(free / (1024 ** 3), 1)
            used_gb = round(total_gb - free_gb, 1)
            pct = round((used_gb / total_gb) * 100, 1)
        else:
            # Only free space known
            free_gb = round(free / (1024 ** 3), 1)
            total_gb = 0
            used_gb = 0
            pct = 0
        disk_list.append({
            "path": path,
            "totalGB": total_gb,
            "usedGB": used_gb,
            "freeGB": free_gb,
            "pct": pct,
        })

    return jsonify({
        "deletedMovies": row[0],
        "deletedSeries": row[1],
        "clearedGB": round(row[2], 2),
        "superliked": sl[0],
        "disks": disk_list,
    })


@app.route("/api/match/search")
def api_match_search():
    """Search Tautulli library for close matches to a title."""
    q = (request.args.get("q") or "").strip()
    if not q or not TAUTULLI_API_KEY:
        return jsonify([])
    q_norm = _normalize_title(q)
    results = []

    # 1. Use Tautulli's search endpoint (same as web UI search bar)
    try:
        search_resp = requests.get(
            f"{TAUTULLI_URL}/api/v2",
            params={"apikey": TAUTULLI_API_KEY, "cmd": "search", "query": q, "limit": 25},
            timeout=15,
        )
        search_resp.raise_for_status()
        search_data = search_resp.json().get("response", {}).get("data", {})

        # results_list is a dict keyed by media type: {"movie": [...], "show": [...], ...}
        results_list = search_data.get("results_list", {})
        if isinstance(results_list, dict):
            for media_key, items in results_list.items():
                if media_key in ("episode", "track", "artist", "album"):
                    continue
                if not isinstance(items, list):
                    continue
                for item in items:
                    title = (item.get("title") or "").strip()
                    if not title:
                        continue
                    t_norm = _normalize_title(title)
                    if t_norm == q_norm:
                        score = 100
                    elif t_norm.startswith(q_norm) or q_norm.startswith(t_norm):
                        score = 80
                    elif q_norm in t_norm or t_norm in q_norm:
                        score = 60
                    else:
                        q_words = set(q_norm.split())
                        t_words = set(t_norm.split())
                        overlap = len(q_words & t_words)
                        score = min(50, overlap * 20) if overlap >= 1 else 30
                    year = item.get("year", "")
                    play_count = int(item.get("play_count") or 0)
                    rating_key = item.get("rating_key", "")
                    last_played = item.get("last_played") or ""
                    last_watched = ""
                    if last_played:
                        try:
                            last_watched = datetime.fromtimestamp(
                                int(last_played)
                            ).strftime("%b %d, %Y")
                        except (ValueError, TypeError, OSError):
                            pass
                    # search endpoint often doesn't return play_count; try multiple methods
                    if not play_count and rating_key:
                        # Try get_metadata first
                        try:
                            meta_resp = requests.get(
                                f"{TAUTULLI_URL}/api/v2",
                                params={
                                    "apikey": TAUTULLI_API_KEY,
                                    "cmd": "get_metadata",
                                    "rating_key": rating_key,
                                },
                                timeout=8,
                            )
                            meta_resp.raise_for_status()
                            meta = meta_resp.json().get("response", {}).get("data", {})
                            play_count = int(meta.get("play_count") or 0)
                        except Exception:
                            pass
                    if not play_count and rating_key:
                        # Fall back to watch history count
                        try:
                            hist_resp = requests.get(
                                f"{TAUTULLI_URL}/api/v2",
                                params={
                                    "apikey": TAUTULLI_API_KEY,
                                    "cmd": "get_history",
                                    "rating_key": rating_key,
                                    "length": 1,
                                },
                                timeout=8,
                            )
                            hist_resp.raise_for_status()
                            hist_data = hist_resp.json().get("response", {}).get("data", {})
                            play_count = int(hist_data.get("recordsFiltered") or 0)
                            # Get last watched date from most recent history entry
                            hist_rows = hist_data.get("data", [])
                            if hist_rows and not last_watched:
                                try:
                                    last_watched = datetime.fromtimestamp(
                                        int(hist_rows[0].get("date", 0))
                                    ).strftime("%b %d, %Y")
                                except (ValueError, TypeError, OSError):
                                    pass
                        except Exception:
                            pass
                    results.append({
                        "title": title,
                        "year": year,
                        "playCount": play_count,
                        "lastWatched": last_watched,
                        "ratingKey": rating_key,
                        "score": score,
                        "type": media_key,
                    })
    except Exception:
        import traceback
        traceback.print_exc()

    # 2. Also scan library media info for play counts and additional matches
    try:
        libs_resp = requests.get(
            f"{TAUTULLI_URL}/api/v2",
            params={"apikey": TAUTULLI_API_KEY, "cmd": "get_libraries"},
            timeout=15,
        )
        libs_resp.raise_for_status()
        libraries = libs_resp.json().get("response", {}).get("data", [])
        for lib in libraries:
            section_id = lib.get("section_id")
            if lib.get("section_type") not in ("movie", "show"):
                continue
            media_resp = requests.get(
                f"{TAUTULLI_URL}/api/v2",
                params={
                    "apikey": TAUTULLI_API_KEY,
                    "cmd": "get_library_media_info",
                    "section_id": section_id,
                    "search": q,
                    "length": 50,
                },
                timeout=30,
            )
            media_resp.raise_for_status()
            items = media_resp.json().get("response", {}).get("data", {}).get("data", [])
            for item in items:
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                t_norm = _normalize_title(title)
                if t_norm == q_norm:
                    score = 100
                elif t_norm.startswith(q_norm) or q_norm.startswith(t_norm):
                    score = 80
                elif q_norm in t_norm or t_norm in q_norm:
                    score = 60
                else:
                    q_words = set(q_norm.split())
                    t_words = set(t_norm.split())
                    overlap = len(q_words & t_words)
                    score = min(50, overlap * 20) if overlap >= 1 else 30
                year = item.get("year", "")
                play_count = int(item.get("play_count") or 0)
                rating_key = str(item.get("rating_key", ""))
                last_played = item.get("last_played") or ""
                last_watched = ""
                if last_played:
                    try:
                        last_watched = datetime.fromtimestamp(
                            int(last_played)
                        ).strftime("%b %d, %Y")
                    except (ValueError, TypeError, OSError):
                        pass
                results.append({
                    "title": title,
                    "year": year,
                    "playCount": play_count,
                    "lastWatched": last_watched,
                    "ratingKey": rating_key,
                    "score": score,
                    "type": lib.get("section_type"),
                })
    except Exception:
        import traceback
        traceback.print_exc()

    # Deduplicate by title (keep highest score / play count)
    seen = {}
    for r in results:
        key = r["title"].lower()
        if key not in seen or r["score"] > seen[key]["score"] or r["playCount"] > seen[key]["playCount"]:
            if key in seen:
                r["score"] = max(r["score"], seen[key]["score"])
                r["playCount"] = max(r["playCount"], seen[key]["playCount"])
                r["lastWatched"] = r.get("lastWatched") or seen[key].get("lastWatched", "")
                r["ratingKey"] = r.get("ratingKey") or seen[key].get("ratingKey", "")
            seen[key] = r
    results = sorted(seen.values(), key=lambda r: r["score"], reverse=True)
    return jsonify(results[:15])


@app.route("/api/match/save", methods=["POST"])
def api_match_save():
    """Store a manual Tautulli match for a media item."""
    data = request.get_json(force=True)
    media_type = data.get("type")
    media_id = data.get("id")
    tautulli_title = (data.get("tautulliTitle") or "").strip()
    rating_key = str(data.get("ratingKey") or "").strip()
    if media_type not in ("movie", "series") or not isinstance(media_id, int) or not tautulli_title:
        return jsonify({"error": "Invalid payload"}), 400
    conn = _get_db()
    conn.execute(
        "INSERT OR REPLACE INTO manual_match (media_type, media_id, tautulli_title, rating_key) VALUES (?, ?, ?, ?)",
        (media_type, media_id, tautulli_title, rating_key),
    )
    conn.commit()
    conn.close()

    # Trigger a cache re-sync so the match takes effect immediately
    threading.Thread(target=_sync_cards, daemon=True).start()

    # Look up Tautulli stats for the matched title
    stats = {}
    if rating_key:
        stats = _fetch_stats_by_rating_key(rating_key)
    if not stats:
        stats = _search_tautulli(tautulli_title) or {}
    resp = {"ok": True}
    resp["playCount"] = stats.get("playCount", 0)
    resp["lastWatched"] = stats.get("lastWatched", "")
    resp["ratingKey"] = rating_key or stats.get("ratingKey", "")

    return jsonify(resp)


@app.route("/api/match/unmatch", methods=["POST"])
def api_match_unmatch():
    """Remove a manual match for a media item."""
    data = request.get_json(force=True)
    media_type = data.get("type")
    media_id = data.get("id")
    if media_type not in ("movie", "series") or not isinstance(media_id, int):
        return jsonify({"error": "Invalid payload"}), 400
    conn = _get_db()
    conn.execute(
        "DELETE FROM manual_match WHERE media_type = ? AND media_id = ?",
        (media_type, media_id),
    )
    conn.commit()
    conn.close()
    threading.Thread(target=_sync_cards, daemon=True).start()
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
