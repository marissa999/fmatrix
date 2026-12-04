"""
MusicBrainz / Cover Art Archive client.

Used for searching artists, recordings and release groups (to resolve
free-text queries to MBIDs), for metadata such as genres, and for building
Cover Art Archive image URLs.
"""

import asyncio
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://musicbrainz.org/ws/2"
DEFAULT_USER_AGENT = "fmatrix/0.2.0 ( https://github.com/marissa999/fmatrix )"
COVER_ART_BASE_URL = "https://coverartarchive.org"

# MusicBrainz allows one request per second per client.
MIN_REQUEST_INTERVAL = 1.0

_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def lucene_escape(text: str) -> str:
    """Escape Lucene special characters for MusicBrainz search queries."""
    return _LUCENE_SPECIAL.sub(r"\\\1", text)


def artist_credit_name(credits: Optional[List[Dict[str, Any]]]) -> str:
    """Join a MusicBrainz artist-credit list into a display name."""
    if not credits:
        return ""
    parts = []
    for credit in credits:
        name = credit.get("name") or credit.get("artist", {}).get("name", "")
        parts.append(name + (credit.get("joinphrase") or ""))
    return "".join(parts).strip()


def artist_credit_mbids(credits: Optional[List[Dict[str, Any]]]) -> List[str]:
    """Extract artist MBIDs from a MusicBrainz artist-credit list."""
    if not credits:
        return []
    return [c["artist"]["id"] for c in credits if c.get("artist", {}).get("id")]


class MusicBrainzClient:
    """Small async client for the MusicBrainz web service."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, user_agent: str = DEFAULT_USER_AGENT):
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.session: Optional[aiohttp.ClientSession] = None
        self._rate_lock = asyncio.Lock()
        self._last_request = 0.0

    async def get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={"User-Agent": self.user_agent,
                         "Accept": "application/json"}
            )
        return self.session

    async def close(self):
        if self.session:
            await self.session.close()

    async def _throttle(self):
        async with self._rate_lock:
            wait = MIN_REQUEST_INTERVAL - \
                (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()

    async def _request(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict]:
        params = dict(params or {})
        params["fmt"] = "json"
        url = f"{self.base_url}/{path.lstrip('/')}"
        session = await self.get_session()
        timeout = aiohttp.ClientTimeout(total=15)
        max_attempts = 4

        for attempt in range(max_attempts):
            await self._throttle()
            try:
                async with session.get(url, params=params, timeout=timeout) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    if resp.status == 404:
                        return None
                    if resp.status in {429, 500, 502, 503, 504} and attempt < max_attempts - 1:
                        backoff = (1.0 * (2 ** attempt)) + \
                            random.uniform(0, 0.3)
                        logger.warning(
                            "MusicBrainz retryable error %s, retrying in %.2fs", resp.status, backoff
                        )
                        await asyncio.sleep(backoff)
                        continue
                    logger.error("MusicBrainz API error %s for %s",
                                 resp.status, path)
                    return None
            except Exception as e:
                if attempt < max_attempts - 1:
                    backoff = (1.0 * (2 ** attempt)) + random.uniform(0, 0.3)
                    logger.warning(
                        "MusicBrainz exception, retrying in %.2fs: %s", backoff, e)
                    await asyncio.sleep(backoff)
                    continue
                logger.error("Error calling MusicBrainz API: %s", e)
                return None
        return None

    # ------------------------------------------------------------------
    # Search (results are normalized to: mbid, name, artist, score, ...)
    # ------------------------------------------------------------------

    async def search_artists(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        data = await self._request("artist", {"query": lucene_escape(query), "limit": limit})
        results = []
        for artist in (data or {}).get("artists", []):
            results.append({
                "mbid": artist.get("id"),
                "name": artist.get("name", ""),
                "artist": "",
                "score": artist.get("score", 0),
                "disambiguation": artist.get("disambiguation", ""),
            })
        return results

    async def search_recordings(
        self, query: str, artist: Optional[str] = None, limit: int = 10
    ) -> List[Dict[str, Any]]:
        if artist:
            q = f'recording:"{lucene_escape(query)}" AND artist:"{lucene_escape(artist)}"'
        else:
            q = lucene_escape(query)
        data = await self._request("recording", {"query": q, "limit": limit})
        results = []
        for rec in (data or {}).get("recordings", []):
            releases = rec.get("releases") or []
            first_release = releases[0] if releases else {}
            results.append({
                "mbid": rec.get("id"),
                "name": rec.get("title", ""),
                "artist": artist_credit_name(rec.get("artist-credit")),
                "artist_mbids": artist_credit_mbids(rec.get("artist-credit")),
                "release": first_release.get("title", ""),
                "release_mbid": first_release.get("id"),
                "length": rec.get("length"),
                "score": rec.get("score", 0),
            })
        return results

    async def search_release_groups(
        self, query: str, artist: Optional[str] = None, limit: int = 10
    ) -> List[Dict[str, Any]]:
        if artist:
            q = f'releasegroup:"{lucene_escape(query)}" AND artist:"{lucene_escape(artist)}"'
        else:
            q = lucene_escape(query)
        data = await self._request("release-group", {"query": q, "limit": limit})
        results = []
        for rg in (data or {}).get("release-groups", []):
            results.append({
                "mbid": rg.get("id"),
                "name": rg.get("title", ""),
                "artist": artist_credit_name(rg.get("artist-credit")),
                "artist_mbids": artist_credit_mbids(rg.get("artist-credit")),
                "type": rg.get("primary-type", ""),
                "score": rg.get("score", 0),
            })
        return results

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    async def get_artist(self, mbid: str) -> Optional[Dict[str, Any]]:
        return await self._request(f"artist/{mbid}", {"inc": "genres+tags"})

    async def get_recording(self, mbid: str) -> Optional[Dict[str, Any]]:
        return await self._request(
            f"recording/{mbid}", {"inc": "artist-credits+releases+genres+tags"}
        )

    async def browse_release_groups(
        self, artist_mbid: str, primary_type: str = "album", limit: int = 10
    ) -> List[Dict[str, Any]]:
        """List an artist's release groups (unsorted by popularity)."""
        data = await self._request(
            "release-group",
            {"artist": artist_mbid, "type": primary_type, "limit": limit},
        )
        return (data or {}).get("release-groups", [])

    async def cover_exists(self, url: str) -> bool:
        """Check whether a Cover Art Archive URL has an image (CAA redirects if it does)."""
        session = await self.get_session()
        try:
            async with session.head(
                url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                return resp.status in (200, 302, 307)
        except Exception as e:
            logger.debug("Cover Art Archive check failed for %s: %s", url, e)
            return False

    @staticmethod
    def top_genres(entity: Optional[Dict[str, Any]], limit: int = 3) -> List[str]:
        """Return the most-voted genres of an entity, falling back to tags."""
        if not entity:
            return []
        for key in ("genres", "tags"):
            items = entity.get(key) or []
            if items:
                items = sorted(items, key=lambda g: g.get(
                    "count", 0), reverse=True)
                return [g.get("name", "") for g in items[:limit] if g.get("name")]
        return []

    # ------------------------------------------------------------------
    # Cover Art Archive
    # ------------------------------------------------------------------

    @staticmethod
    def cover_art_url(
        release_mbid: Optional[str] = None,
        caa_id: Optional[int] = None,
        release_group_mbid: Optional[str] = None,
        size: int = 250,
    ) -> Optional[str]:
        """Build a Cover Art Archive thumbnail URL (size: 250, 500 or 1200)."""
        if release_mbid and caa_id:
            return f"{COVER_ART_BASE_URL}/release/{release_mbid}/{caa_id}-{size}.jpg"
        if release_mbid:
            return f"{COVER_ART_BASE_URL}/release/{release_mbid}/front-{size}"
        if release_group_mbid:
            return f"{COVER_ART_BASE_URL}/release-group/{release_group_mbid}/front-{size}"
        return None
