from __future__ import annotations

"""Shared base utilities and state for split bot command handlers."""

import asyncio
import logging
import os
import re
import time
from difflib import SequenceMatcher
from io import BytesIO
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, TypeVar

import aiohttp
from nio import AsyncClient, MatrixRoom
from nio.responses import UploadError, UploadResponse
from PIL import Image, ImageDraw, ImageFont

from config import Config
from database import Database
from listenbrainz_client import STATS_RANGES, ListenBrainzClient
from musicbrainz_client import MusicBrainzClient

logger = logging.getLogger(__name__)

T = TypeVar("T")
R = TypeVar("R")

# How many ListenBrainz/image requests one command may have in flight at once.
MAX_CONCURRENT_REQUESTS = 5


async def gather_limited(
    items: Iterable[T],
    func: Callable[[T], Awaitable[R]],
    limit: int = MAX_CONCURRENT_REQUESTS,
) -> List[R]:
    """Run func over items concurrently (at most limit at a time).

    Results are returned in the same order as items.
    """
    semaphore = asyncio.Semaphore(limit)

    async def run(item: T) -> R:
        async with semaphore:
            return await func(item)

    return await asyncio.gather(*(run(item) for item in items))


class PaginationManager:
    """Manages paginated messages with reaction-based navigation."""

    def __init__(self):
        # Store pagination state: event_id -> {room_id, user_id, current_page, total_pages, callback, reaction_event_ids}
        self.paginations: Dict[str, Dict[str, Any]] = {}

    def register(
        self,
        event_id: str,
        room_id: str,
        user_id: str,
        current_page: int,
        total_pages: int,
        callback: Callable,
    ):
        """Register a paginated message."""
        self.paginations[event_id] = {
            "room_id": room_id,
            "user_id": user_id,
            "current_page": current_page,
            "total_pages": total_pages,
            "callback": callback,
            "reaction_event_ids": [],  # Store reaction event IDs for later removal
        }

    def get(self, event_id: str) -> Optional[Dict[str, Any]]:
        """Get pagination state for an event."""
        return self.paginations.get(event_id)

    def update_page(self, event_id: str, new_page: int):
        """Update the current page for a pagination."""
        if event_id in self.paginations:
            self.paginations[event_id]["current_page"] = new_page

    def add_reaction_event_id(self, event_id: str, reaction_event_id: str):
        """Store a reaction event ID for later removal."""
        if event_id in self.paginations:
            self.paginations[event_id]["reaction_event_ids"].append(reaction_event_id)

    def get_reaction_event_ids(self, event_id: str) -> list:
        """Get all reaction event IDs for a message."""
        if event_id in self.paginations:
            return self.paginations[event_id].get("reaction_event_ids", [])
        return []

    def clear_reaction_event_ids(self, event_id: str):
        """Clear stored reaction event IDs."""
        if event_id in self.paginations:
            self.paginations[event_id]["reaction_event_ids"] = []

    def remove(self, event_id: str):
        """Remove a pagination."""
        self.paginations.pop(event_id, None)

    def cleanup_old(self, max_age_seconds: int = 3600):
        """Remove old paginations (if needed in future)."""
        # For now, we'll keep them until explicitly removed
        pass


class CommandHandlerBase:
    """Handles commands from Matrix messages."""

    # Command abbreviations
    COMMAND_ALIASES = {
        "fm": "listenbrainz",
        "listenbrainz": "listenbrainz",
        "lbz": "listenbrainz",
        "ta": "topalbums",
        "tb": "topalbums",
        "tt": "toptracks",
        "tar": "topartists",
        "wk": "whoknows",
        "whoknows": "whoknows",
        "wkt": "whoknowstrack",
        "whoknowstrack": "whoknowstrack",
        "wka": "whoknowsalbum",
        "whoknowsalbum": "whoknowsalbum",
        "c": "chart",
        "chart": "chart",
        "lb": "leaderboard",
        "r": "recent",
        "s": "stats",
        "l": "link",
        "?": "help",
        "discogs": "discogs",
        "dg": "discogs",
        "dgc": "dgcollection",
        "dgw": "dgwantlist",
        "spotify": "spotify",
        "sp": "spotify",
        "lyrics": "lyrics",
        "ly": "lyrics",
    }

    # Period abbreviations -> ListenBrainz stats ranges.
    # ListenBrainz ranges are calendar based: "week" is the last full week,
    # "this_week" is the current (partial) week, and so on.
    PERIOD_ALIASES = {
        "7d": "week",
        "7day": "week",
        "7days": "week",
        "w": "week",
        "lastweek": "week",
        "1m": "month",
        "1month": "month",
        "lastmonth": "month",
        "3m": "quarter",
        "3month": "quarter",
        "q": "quarter",
        "6m": "half_yearly",
        "6month": "half_yearly",
        "halfyear": "half_yearly",
        "12m": "year",
        "12month": "year",
        "1y": "year",
        "y": "year",
        "lastyear": "year",
        "overall": "all_time",
        "all": "all_time",
        "alltime": "all_time",
        "tw": "this_week",
        "thisweek": "this_week",
        "tm": "this_month",
        "thismonth": "this_month",
        "ty": "this_year",
        "thisyear": "this_year",
    }

    # Valid ListenBrainz stats ranges
    VALID_PERIODS = STATS_RANGES

    # Period display names
    PERIOD_NAMES = {
        "all_time": "All Time",
        "year": "Last Year",
        "half_yearly": "Last Half Year",
        "quarter": "Last Quarter",
        "month": "Last Month",
        "week": "Last Week",
        "this_year": "This Year",
        "this_month": "This Month",
        "this_week": "This Week",
    }

    def __init__(
        self,
        db: Database,
        listenbrainz: ListenBrainzClient,
        musicbrainz: MusicBrainzClient,
        discogs,
        spotify,
        lyrics,
        config: Config,
    ):
        self.db = db
        self.listenbrainz = listenbrainz
        self.musicbrainz = musicbrainz
        self.discogs = discogs
        self.spotify = spotify
        self.lyrics = lyrics
        self.config = config
        self.pagination = PaginationManager()
        self._now_playing_cache: Dict[str, Dict[str, Any]] = {}
        self._now_playing_ttl_seconds = 10

    @staticmethod
    def normalize_command(cmd: str) -> str:
        """Convert command abbreviations to full names."""
        return CommandHandlerBase.COMMAND_ALIASES.get(cmd.lower(), cmd.lower())

    @staticmethod
    def normalize_period(period: str) -> str:
        """Convert period abbreviations to full names."""
        return CommandHandlerBase.PERIOD_ALIASES.get(period.lower(), period.lower())

    async def _get_target_user(
        self, room: MatrixRoom, sender: str, client: AsyncClient, args: list = None
    ) -> Optional[str]:
        """Get the ListenBrainz username for a user, with error handling."""
        if args and args[0]:
            return args[0]

        target_user = await self.db.get_listenbrainz_username(sender)
        if not target_user:
            await self.send_message(
                room,
                f"❌ You haven't linked a ListenBrainz account. Use `{self.config.command_prefix}fm link <username>`",
                client,
            )
        return target_user

    async def _validate_period(
        self, room: MatrixRoom, period: str, client: AsyncClient
    ) -> bool:
        """Validate and send error if period is invalid. Returns True if valid."""
        if period in self.VALID_PERIODS:
            return True

        await self.send_message(
            room,
            f"❌ Invalid period '{period}'. Valid options: {', '.join(self.VALID_PERIODS)}",
            client,
        )
        return False

    @staticmethod
    def _split_artist_title(text: str):
        """Split "Artist - Title" into (artist, title); artist is None if no dash."""
        if " - " in text:
            artist, title = text.split(" - ", 1)
            return artist.strip() or None, title.strip()
        return None, text.strip()

    @staticmethod
    def _normalize_fuzzy_text(text: str) -> str:
        if not text:
            return ""
        return re.sub(r"[\W_]+", " ", text.casefold()).strip()

    @staticmethod
    def _normalize_cache_text(text: str) -> str:
        if not text:
            return ""
        return re.sub(r"\s+", " ", text.strip().lower())

    @classmethod
    def _fuzzy_ratio(cls, left: str, right: str) -> float:
        left_norm = cls._normalize_fuzzy_text(left)
        right_norm = cls._normalize_fuzzy_text(right)
        if not left_norm or not right_norm:
            return 0.0
        return SequenceMatcher(None, left_norm, right_norm).ratio()

    @staticmethod
    def _safe_int(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _contains_cyrillic(text: str) -> bool:
        if not text:
            return False
        return any(0x0400 <= ord(ch) <= 0x04FF for ch in text)

    @staticmethod
    def _is_truetype_font(font: ImageFont.ImageFont) -> bool:
        return isinstance(font, ImageFont.FreeTypeFont)

    def _load_chart_font(self, font_size: int) -> ImageFont.ImageFont:
        font_candidates = []
        if self.config.chart_font_path:
            font_candidates.append(os.path.expanduser(self.config.chart_font_path))

        font_candidates.extend(
            [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
                "/Library/Fonts/Arial Unicode.ttf",
                "/Library/Fonts/Arial.ttf",
            ]
        )

        for font_path in font_candidates:
            if not font_path or not os.path.exists(font_path):
                continue
            try:
                return ImageFont.truetype(font_path, font_size)
            except Exception:
                continue

        return ImageFont.load_default()

    def _draw_chart_text(
        self,
        collage: Image.Image,
        x: int,
        y: int,
        tile_size: int,
        artist_name: str,
        album_name: str,
        font: ImageFont.ImageFont,
    ) -> None:
        if not (artist_name or album_name):
            return

        draw = ImageDraw.Draw(collage)

        def truncate_to_width(text: str, max_width: int) -> str:
            if not text:
                return ""
            text_bbox = draw.textbbox((0, 0), text, font=font)
            text_width = text_bbox[2] - text_bbox[0]
            if text_width <= max_width:
                return text

            ellipsis = "..."
            trimmed = text
            while trimmed:
                trimmed = trimmed[:-1]
                text_bbox = draw.textbbox((0, 0), trimmed + ellipsis, font=font)
                if (text_bbox[2] - text_bbox[0]) <= max_width:
                    return trimmed + ellipsis
            return ellipsis

        padding = 5
        line_spacing = 2
        max_text_width = tile_size - (padding * 2)

        lines = []
        if artist_name:
            lines.append(truncate_to_width(artist_name, max_text_width))
        if album_name:
            lines.append(truncate_to_width(album_name, max_text_width))

        lines = [line for line in lines if line]
        if not lines:
            return

        line_metrics = []
        max_line_width = 0
        total_height = 0
        for line in lines:
            text_bbox = draw.textbbox((0, 0), line, font=font)
            line_width = text_bbox[2] - text_bbox[0]
            line_height = text_bbox[3] - text_bbox[1]
            line_metrics.append((line, line_width, line_height))
            max_line_width = max(max_line_width, line_width)
            total_height += line_height

        total_height += line_spacing * (len(lines) - 1)

        block_x = x + (tile_size - max_line_width) // 2
        block_y = y + tile_size - total_height - 10

        line_y = block_y
        for line, line_width, line_height in line_metrics:
            line_x = block_x + (max_line_width - line_width) // 2
            shadow_offset = 1
            draw.text(
                (line_x + shadow_offset, line_y + shadow_offset),
                line,
                fill=(0, 0, 0, 160),
                font=font,
            )
            draw.text((line_x, line_y), line, fill="#FFFFFF", font=font)
            line_y += line_height + line_spacing

    def _select_best_mb_result(
        self, results: list, query: str
    ) -> Optional[Dict[str, Any]]:
        """Pick the MusicBrainz search result closest to the query.

        Results are the normalized dicts from MusicBrainzClient (name,
        artist, score). Fuzzy similarity is weighted against MusicBrainz's
        own search score.
        """
        if not results:
            return None

        best_result = None
        best_score = -1.0
        best_similarity = -1.0

        for result in results:
            name = result.get("name", "")
            artist = result.get("artist", "")
            candidates = [name]
            if artist:
                candidates += [f"{artist} - {name}", f"{name} {artist}"]
            similarity = max(self._fuzzy_ratio(query, c) for c in candidates)
            mb_score = self._safe_int(result.get("score")) / 100.0
            score = (similarity * 0.75) + (mb_score * 0.25)

            if score > best_score or (
                abs(score - best_score) < 1e-6 and similarity > best_similarity
            ):
                best_result = result
                best_score = score
                best_similarity = similarity

        return best_result

    def _get_discogs_popularity(self, result: Dict[str, Any]) -> int:
        community = result.get("community")
        if isinstance(community, dict):
            return self._safe_int(community.get("have")) + self._safe_int(
                community.get("want")
            )
        return 0

    def _select_best_discogs_result(
        self, results: list, query: str
    ) -> Optional[Dict[str, Any]]:
        if not results:
            return None

        max_popularity = max(
            (self._get_discogs_popularity(r) for r in results), default=0
        )
        best_result = None
        best_score = -1.0
        best_similarity = -1.0

        for result in results:
            title = result.get("title", "")
            similarity = self._fuzzy_ratio(query, title)
            popularity = self._get_discogs_popularity(result)
            popularity_score = (popularity / max_popularity) if max_popularity else 0.0
            score = (similarity * 0.8) + (popularity_score * 0.2)

            if score > best_score or (
                abs(score - best_score) < 1e-6 and similarity > best_similarity
            ):
                best_result = result
                best_score = score
                best_similarity = similarity

        return best_result

    def _select_best_spotify_result(
        self, results: list, query: str
    ) -> Optional[Dict[str, Any]]:
        """Select the best Spotify track result using fuzzy matching."""
        if not results:
            return None

        best_result = None
        best_score = -1.0
        best_similarity = -1.0

        for result in results:
            # Build candidate text from track name and artist names
            track_name = result.get("name", "")
            artists = [artist.get("name", "") for artist in result.get("artists", [])]
            candidate = f"{track_name} {' '.join(artists)}"
            similarity = self._fuzzy_ratio(query, candidate)

            # Spotify doesn't have popularity in the same way, so just use similarity
            if similarity > best_score or (
                abs(similarity - best_score) < 1e-6 and similarity > best_similarity
            ):
                best_result = result
                best_score = similarity
                best_similarity = similarity

        return best_result

    def _format_spotify_track(self, track: Dict) -> Dict[str, str]:
        """Format a Spotify track result for display."""
        return {
            "name": track.get("name"),
            "artist": ", ".join(
                [artist.get("name", "") for artist in track.get("artists", [])]
            ),
            "album": track.get("album", {}).get("name"),
            "url": track.get("external_urls", {}).get("spotify"),
            "uri": track.get("uri"),
        }

    def _get_period_name(self, period: str) -> str:
        """Get display name for a period."""
        return self.PERIOD_NAMES.get(period, period)

    # ------------------------------------------------------------------
    # Messaging helpers
    # ------------------------------------------------------------------

    async def send_html(
        self, room: MatrixRoom, body: str, html: str, client: AsyncClient
    ):
        """Send a message with an explicit plain-text body and HTML body."""
        await client.room_send(
            room_id=room.room_id,
            message_type="m.room.message",
            content={
                "msgtype": "m.text",
                "body": body,
                "format": "org.matrix.custom.html",
                "formatted_body": html,
            },
        )

    async def send_message(
        self,
        room: MatrixRoom,
        message: str,
        client: AsyncClient,
    ):
        """Send a message to the room.

        matrix-nio automatically encrypts the message when the room
        has E2EE enabled. Unencrypted rooms continue to receive normal
        m.room.message events.
        """
        response = await client.room_send(
            room_id=room.room_id,
            message_type="m.room.message",
            content={
                "msgtype": "m.text",
                "body": message,
                "format": "org.matrix.custom.html",
                "formatted_body": self._markdown_to_html(message),
            },
        )

        return response.event_id if hasattr(response, "event_id") else None

    async def send_paginated_message(
        self,
        room: MatrixRoom,
        message: str,
        client: AsyncClient,
        user_id: str,
        current_page: int,
        total_pages: int,
        callback: Callable,
    ) -> Optional[str]:
        """Send a message with pagination support."""
        event_id = await self.send_message(room, message, client)
        logger.debug(f"Sent message with event_id: {event_id}")

        if event_id and total_pages > 1:
            logger.debug(
                f"Registering pagination for event {event_id}: page {current_page}/{total_pages}, user {user_id}"
            )
            # Register pagination
            self.pagination.register(
                event_id, room.room_id, user_id, current_page, total_pages, callback
            )
            logger.debug(
                f"Pagination registered. Active paginations: {list(self.pagination.paginations.keys())}"
            )

            # Add initial reaction arrows so users know they can click
            await asyncio.sleep(0.1)  # Small delay to ensure message is processed

            logger.debug(f"Adding ⬅️ reaction to {event_id}")
            await client.room_send(
                room_id=room.room_id,
                message_type="m.reaction",
                content={
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": event_id,
                        "key": "⬅️",
                    }
                },
            )

            logger.debug(f"Adding ➡️ reaction to {event_id}")
            await client.room_send(
                room_id=room.room_id,
                message_type="m.reaction",
                content={
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": event_id,
                        "key": "➡️",
                    }
                },
            )
            logger.debug(f"Initial reactions added to {event_id}")
        else:
            logger.debug(
                f"Not adding pagination - event_id: {event_id}, total_pages: {total_pages}"
            )

        return event_id

    async def edit_message(
        self, room: MatrixRoom, event_id: str, new_message: str, client: AsyncClient
    ):
        """Edit an existing message and keep user reactions."""
        logger.info(f"Editing message {event_id}")

        # Simply edit the message - Matrix will preserve user reactions
        await client.room_send(
            room_id=room.room_id,
            message_type="m.room.message",
            content={
                "msgtype": "m.text",
                "body": f"* {new_message}",
                "format": "org.matrix.custom.html",
                "formatted_body": f"* {self._markdown_to_html(new_message)}",
                "m.new_content": {
                    "msgtype": "m.text",
                    "body": new_message,
                    "format": "org.matrix.custom.html",
                    "formatted_body": self._markdown_to_html(new_message),
                },
                "m.relates_to": {"rel_type": "m.replace", "event_id": event_id},
            },
        )
        logger.info(f"Message edited successfully")

    async def send_image_message(
        self, room: MatrixRoom, image_url: str, artist_name: str, client: AsyncClient
    ):
        """Download an image (e.g. from the Cover Art Archive), upload it to Matrix and send it."""
        try:
            # Download the image
            session = await self.listenbrainz.get_session()
            async with session.get(
                image_url, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    logger.error(f"Failed to download image: HTTP {resp.status}")
                    return

                image_data = await resp.read()
                content_type = resp.headers.get("Content-Type", "image/png")

                logger.info(
                    f"Downloaded image: {len(image_data)} bytes, Content-Type: {content_type}"
                )
                logger.info(f"First 50 bytes: {image_data[:50]}")

                # Verify we got actual image data
                if len(image_data) < 100:
                    logger.error(
                        f"Image data too small ({len(image_data)} bytes), likely not a valid image"
                    )
                    return

                # Check for PNG or JPEG magic bytes
                if not (
                    image_data[:8] == b"\x89PNG\r\n\x1a\n"
                    or image_data[:2] == b"\xff\xd8"
                ):
                    logger.error(
                        f"Invalid image format. Magic bytes: {image_data[:10]}"
                    )
                    return

            # Wrap bytes in BytesIO for nio upload
            image_file = BytesIO(image_data)
            image_file.seek(0)  # Ensure we're at the start
            file_size = len(image_data)

            logger.info(f"Image validated: {file_size} bytes, type: {content_type}")

            # Upload to Matrix
            upload_response, _ = await client.upload(
                image_file,
                content_type=content_type,
                filename=f"{artist_name}.png",
                filesize=file_size,
            )

            logger.info(
                f"Upload response type: {type(upload_response)}, response: {upload_response}"
            )

            if isinstance(upload_response, UploadError):
                logger.error(f"Failed to upload image: {upload_response.message}")
                return

            if (
                not isinstance(upload_response, UploadResponse)
                or not upload_response.content_uri
            ):
                logger.error(
                    f"Failed to upload image to Matrix. Response: {upload_response}"
                )
                return

            # Send the image message with mxc:// URI
            await client.room_send(
                room_id=room.room_id,
                message_type="m.room.message",
                content={
                    "msgtype": "m.image",
                    "url": upload_response.content_uri,
                    "body": f"{artist_name}.png",
                    "info": {
                        "mimetype": content_type,
                    },
                },
            )
            logger.info(
                f"Successfully uploaded and sent image: {upload_response.content_uri}"
            )

        except Exception as e:
            logger.error(f"Error sending image: {e}", exc_info=True)

    @staticmethod
    def _markdown_to_html(text: str) -> str:
        """Convert basic markdown to HTML."""
        # Links - must be before bold/italic to avoid conflicts
        text = re.sub(r"\[(.+?)\]\((.+?)\)", r'<a href="\2">\1</a>', text)
        # Bold
        text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        # Italic
        text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
        # Code - escape HTML entities inside code blocks so <username> etc. render
        def _code_replace(m):
            inner = m.group(1).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            return f"<code>{inner}</code>"
        text = re.sub(r"`(.+?)`", _code_replace, text)
        # Newlines
        text = text.replace("\n", "<br/>")
        return text


CommandHandler = CommandHandlerBase
