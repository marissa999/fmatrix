"""
ListenBrainz API client.

Docs: https://listenbrainz.readthedocs.io/en/latest/users/api/index.html
"""

import asyncio
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.listenbrainz.org"
DEFAULT_USER_AGENT = "fmatrix/0.2.0 ( https://github.com/marissa999/fmatrix )"

# Stats ranges supported by ListenBrainz.
STATS_RANGES = [
    "all_time",
    "year",
    "half_yearly",
    "quarter",
    "month",
    "week",
    "this_year",
    "this_month",
    "this_week",
]

# Stat entity -> (URL path segment, payload list key, payload total key)
STAT_ENTITIES = {
    "artists": ("artists", "artists", "total_artist_count"),
    "releases": ("releases", "releases", "total_release_count"),
    "release_groups": ("release-groups", "release_groups", "total_release_group_count"),
    "recordings": ("recordings", "recordings", "total_recording_count"),
}

# How many all-time stat entries to load per user for "who knows" lookups.
# ListenBrainz only computes the top 1000 all-time recordings anyway.
MAX_LOOKUP_ENTRIES = 1000
STATS_PAGE_SIZE = 1000
STATS_CACHE_TTL_SECONDS = 3600


def normalize_name(text: Optional[str]) -> str:
    """Normalize a name for loose comparisons (case/punctuation-insensitive)."""
    if not text:
        return ""
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


def listen_to_track(listen: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten a ListenBrainz listen into the fields the bot uses."""
    meta = listen.get("track_metadata") or {}
    mapping = meta.get("mbid_mapping") or {}
    info = meta.get("additional_info") or {}

    artist_mbids = mapping.get(
        "artist_mbids") or info.get("artist_mbids") or []
    if not artist_mbids and mapping.get("artists"):
        artist_mbids = [a.get("artist_mbid")
                        for a in mapping["artists"] if a.get("artist_mbid")]

    return {
        "track": meta.get("track_name") or "",
        "artist": meta.get("artist_name") or "",
        "album": meta.get("release_name") or "",
        "recording_mbid": mapping.get("recording_mbid") or info.get("recording_mbid"),
        "release_mbid": mapping.get("release_mbid") or info.get("release_mbid"),
        "release_group_mbid": info.get("release_group_mbid"),
        "artist_mbids": artist_mbids,
        "caa_id": mapping.get("caa_id"),
        "caa_release_mbid": mapping.get("caa_release_mbid"),
        "listened_at": listen.get("listened_at"),
    }


class ListenBrainzClient:
    """Async client for the ListenBrainz API."""

    def __init__(
        self,
        api_url: str = DEFAULT_API_URL,
        token: Optional[str] = None,
        user_agent: str = DEFAULT_USER_AGENT,
    ):
        self.api_url = api_url.rstrip("/")
        self.token = token  # optional bot token, only used for higher rate limits
        self.user_agent = user_agent
        self.session: Optional[aiohttp.ClientSession] = None
        # (username lower, entity) -> (timestamp, entries)
        self._stats_cache: Dict[Tuple[str, str],
                                Tuple[float, List[Dict[str, Any]]]] = {}

    async def get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={"User-Agent": self.user_agent})
        return self.session

    async def close(self):
        if self.session:
            await self.session.close()

    def purge_cache(self):
        """Drop expired entries from the in-memory stats cache."""
        now = time.monotonic()
        expired = [
            key for key, (ts, _) in self._stats_cache.items()
            if now - ts > STATS_CACHE_TTL_SECONDS
        ]
        for key in expired:
            self._stats_cache.pop(key, None)

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        token: Optional[str] = None,
    ) -> Tuple[int, Optional[Any]]:
        """Make a request. Returns (status, parsed JSON or None)."""
        url = f"{self.api_url}/1/{path.lstrip('/')}"
        headers = {}
        auth_token = token or self.token
        if auth_token:
            headers["Authorization"] = f"Token {auth_token}"

        session = await self.get_session()
        timeout = aiohttp.ClientTimeout(total=15)
        max_attempts = 3

        for attempt in range(max_attempts):
            try:
                async with session.request(
                    method, url, params=params, json=json_body, headers=headers, timeout=timeout
                ) as resp:
                    if resp.status == 200:
                        return resp.status, await resp.json(content_type=None)
                    if resp.status == 204:
                        return resp.status, None

                    if resp.status in {429, 500, 502, 503, 504} and attempt < max_attempts - 1:
                        backoff = (0.5 * (2 ** attempt)) + \
                            random.uniform(0, 0.2)
                        if resp.status == 429:
                            reset_in = resp.headers.get("X-RateLimit-Reset-In")
                            if reset_in and reset_in.isdigit():
                                backoff = max(backoff, min(
                                    float(reset_in), 10.0))
                        logger.warning(
                            "ListenBrainz retryable error %s, retrying in %.2fs", resp.status, backoff
                        )
                        await asyncio.sleep(backoff)
                        continue

                    if resp.status != 404:
                        body = await resp.text()
                        logger.error(
                            "ListenBrainz API error %s for %s: %s", resp.status, path, body[:300]
                        )
                    return resp.status, None
            except Exception as e:
                if attempt < max_attempts - 1:
                    backoff = (0.5 * (2 ** attempt)) + random.uniform(0, 0.2)
                    logger.warning(
                        "ListenBrainz exception, retrying in %.2fs: %s", backoff, e)
                    await asyncio.sleep(backoff)
                    continue
                logger.error("Error calling ListenBrainz API: %s", e)
                return 0, None
        return 0, None

    # ------------------------------------------------------------------
    # Users & listens
    # ------------------------------------------------------------------

    async def get_listen_count(self, username: str) -> Optional[int]:
        """Total number of listens, or None if the user does not exist."""
        status, data = await self._request("GET", f"user/{username}/listen-count")
        if status == 200 and data:
            return int(data.get("payload", {}).get("count", 0))
        return None

    async def user_exists(self, username: str) -> bool:
        return await self.get_listen_count(username) is not None

    async def get_listens(self, username: str, count: int = 10) -> List[Dict[str, Any]]:
        status, data = await self._request(
            "GET", f"user/{username}/listens", params={"count": count}
        )
        if status == 200 and data:
            return [listen_to_track(l) for l in data.get("payload", {}).get("listens", [])]
        return []

    async def get_playing_now(self, username: str) -> Optional[Dict[str, Any]]:
        status, data = await self._request("GET", f"user/{username}/playing-now")
        if status == 200 and data:
            listens = data.get("payload", {}).get("listens", [])
            if listens:
                return listen_to_track(listens[0])
        return None

    async def get_current_track(self, username: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Return (track, is_playing_now). Falls back to the most recent listen."""
        track = await self.get_playing_now(username)
        if track:
            return track, True
        listens = await self.get_listens(username, count=1)
        if listens:
            return listens[0], False
        return None, False

    async def validate_token(self, token: str) -> Optional[str]:
        """Validate a user token. Returns the ListenBrainz username if valid."""
        status, data = await self._request("GET", "validate-token", token=token)
        if status == 200 and data and data.get("valid"):
            return data.get("user_name")
        return None

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------

    async def get_user_stats_page(
        self, username: str, entity: str, range_: str = "all_time", count: int = 10, offset: int = 0
    ) -> Optional[Dict[str, Any]]:
        """Fetch one page of user statistics.

        Returns the payload dict, {} if stats have not been calculated yet,
        or None on error / unknown user.
        """
        path_segment, _, _ = STAT_ENTITIES[entity]
        status, data = await self._request(
            "GET",
            f"stats/user/{username}/{path_segment}",
            params={"range": range_, "count": count, "offset": offset},
        )
        if status == 204:
            return {}
        if status == 200 and data:
            return data.get("payload", {})
        return None

    async def get_top(
        self, username: str, entity: str, range_: str = "all_time", count: int = 10
    ) -> Optional[List[Dict[str, Any]]]:
        """Top artists/releases/release_groups/recordings for a user.

        Returns a list (possibly empty when stats are not calculated yet),
        or None on error.
        """
        payload = await self.get_user_stats_page(username, entity, range_, count=count)
        if payload is None:
            return None
        _, list_key, _ = STAT_ENTITIES[entity]
        return payload.get(list_key, [])

    async def get_user_stats(self, username: str) -> Optional[Dict[str, Any]]:
        """Overall stats: listens and unique artist/album/track counts."""
        listen_count = await self.get_listen_count(username)
        if listen_count is None:
            return None

        async def total(entity: str) -> Optional[int]:
            payload = await self.get_user_stats_page(username, entity, "all_time", count=1)
            if not payload:
                return None
            _, _, total_key = STAT_ENTITIES[entity]
            value = payload.get(total_key)
            return int(value) if value is not None else None

        artists, albums, tracks = await asyncio.gather(
            total("artists"), total("release_groups"), total("recordings")
        )
        return {
            "username": username,
            "listen_count": listen_count,
            "artist_count": artists,
            "album_count": albums,
            "track_count": tracks,
        }

    async def _get_all_time_entries(self, username: str, entity: str) -> List[Dict[str, Any]]:
        """All-time stat entries for a user (up to MAX_LOOKUP_ENTRIES), cached."""
        key = (username.lower(), entity)
        cached = self._stats_cache.get(key)
        if cached and time.monotonic() - cached[0] < STATS_CACHE_TTL_SECONDS:
            return cached[1]

        _, list_key, total_key = STAT_ENTITIES[entity]
        entries: List[Dict[str, Any]] = []
        offset = 0
        while len(entries) < MAX_LOOKUP_ENTRIES:
            payload = await self.get_user_stats_page(
                username, entity, "all_time", count=STATS_PAGE_SIZE, offset=offset
            )
            if not payload:
                break
            page = payload.get(list_key, [])
            if not page:
                break
            entries.extend(page)
            offset += len(page)
            if offset >= int(payload.get(total_key) or 0):
                break

        entries = entries[:MAX_LOOKUP_ENTRIES]
        self._stats_cache[key] = (time.monotonic(), entries)
        return entries

    @staticmethod
    def _entry_artist_mbids(entry: Dict[str, Any]) -> List[str]:
        mbids = entry.get("artist_mbids") or []
        if entry.get("artist_mbid"):
            mbids = list(mbids) + [entry["artist_mbid"]]
        return mbids

    async def get_user_artist_listens(
        self, username: str, artist_name: str, artist_mbid: Optional[str] = None
    ) -> int:
        """How often a user listened to an artist (from all-time stats)."""
        entries = await self._get_all_time_entries(username, "artists")
        target = normalize_name(artist_name)
        total = 0
        for entry in entries:
            if artist_mbid and artist_mbid in self._entry_artist_mbids(entry):
                total += int(entry.get("listen_count", 0))
            elif normalize_name(entry.get("artist_name")) == target:
                total += int(entry.get("listen_count", 0))
        return total

    async def get_user_recording_listens(
        self,
        username: str,
        track_name: str,
        artist_name: str,
        recording_mbid: Optional[str] = None,
    ) -> int:
        """How often a user listened to a recording (from all-time stats)."""
        entries = await self._get_all_time_entries(username, "recordings")
        track_norm = normalize_name(track_name)
        artist_norm = normalize_name(artist_name)
        total = 0
        for entry in entries:
            if recording_mbid and entry.get("recording_mbid") == recording_mbid:
                total += int(entry.get("listen_count", 0))
            elif (
                normalize_name(entry.get("track_name")) == track_norm
                and normalize_name(entry.get("artist_name")) == artist_norm
            ):
                total += int(entry.get("listen_count", 0))
        return total

    async def get_user_release_group_listens(
        self,
        username: str,
        album_name: str,
        artist_name: str,
        release_group_mbid: Optional[str] = None,
    ) -> int:
        """How often a user listened to an album (release group, all-time stats)."""
        entries = await self._get_all_time_entries(username, "release_groups")
        album_norm = normalize_name(album_name)
        artist_norm = normalize_name(artist_name)
        total = 0
        for entry in entries:
            if release_group_mbid and entry.get("release_group_mbid") == release_group_mbid:
                total += int(entry.get("listen_count", 0))
            elif (
                normalize_name(entry.get("release_group_name")) == album_norm
                and normalize_name(entry.get("artist_name")) == artist_norm
            ):
                total += int(entry.get("listen_count", 0))
        return total

    # ------------------------------------------------------------------
    # Popularity (sitewide)
    # ------------------------------------------------------------------

    async def get_recording_popularity(self, recording_mbid: str) -> Optional[Dict[str, Any]]:
        status, data = await self._request(
            "POST", "popularity/recording", json_body={"recording_mbids": [recording_mbid]}
        )
        if status == 200 and isinstance(data, list) and data:
            return data[0]
        return None

    async def get_artist_popularity(self, artist_mbid: str) -> Optional[Dict[str, Any]]:
        status, data = await self._request(
            "POST", "popularity/artist", json_body={"artist_mbids": [artist_mbid]}
        )
        if status == 200 and isinstance(data, list) and data:
            return data[0]
        return None

    async def get_top_release_groups_for_artist(self, artist_mbid: str) -> List[Dict[str, Any]]:
        status, data = await self._request(
            "GET", f"popularity/top-release-groups-for-artist/{artist_mbid}"
        )
        if status == 200 and isinstance(data, list):
            return data
        return []

    # ------------------------------------------------------------------
    # Feedback (loved tracks)
    # ------------------------------------------------------------------

    async def get_loved_tracks(self, username: str, count: int = 10) -> Optional[List[Dict[str, Any]]]:
        status, data = await self._request(
            "GET",
            f"feedback/user/{username}/get-feedback",
            params={"score": 1, "count": count, "metadata": "true"},
        )
        if status != 200 or not data:
            return None
        tracks = []
        for item in data.get("feedback", []):
            meta = item.get("track_metadata") or {}
            tracks.append({
                "track": meta.get("track_name") or "",
                "artist": meta.get("artist_name") or "",
                "album": meta.get("release_name") or "",
                "recording_mbid": item.get("recording_mbid"),
            })
        return tracks

    async def submit_feedback(self, user_token: str, recording_mbid: str, score: int) -> bool:
        """Love (1), hate (-1) or clear (0) feedback for a recording."""
        status, _ = await self._request(
            "POST",
            "feedback/recording-feedback",
            json_body={"recording_mbid": recording_mbid, "score": score},
            token=user_token,
        )
        return status == 200
