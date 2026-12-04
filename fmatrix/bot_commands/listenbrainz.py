from __future__ import annotations

import html
import logging
import time
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp
from nio import AsyncClient, MatrixRoom
from nio.responses import UploadResponse
from PIL import Image

from .base import gather_limited

logger = logging.getLogger(__name__)

LB_WEB_URL = "https://listenbrainz.org"
MB_WEB_URL = "https://musicbrainz.org"
LB_SETTINGS_URL = f"{LB_WEB_URL}/settings/"

NO_STATS_MESSAGE = (
    "ListenBrainz hasn't calculated statistics for this period yet "
    "(stats are updated daily)."
)


def _user_url(username: str) -> str:
    return f"{LB_WEB_URL}/user/{quote(username)}/"


def _mb_url(kind: str, mbid: Optional[str]) -> Optional[str]:
    return f"{MB_WEB_URL}/{kind}/{mbid}" if mbid else None


def _fmt_count(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "N/A"


def _fmt_length(ms: Any) -> Optional[str]:
    try:
        seconds = int(ms) // 1000
    except (TypeError, ValueError):
        return None
    return f"{seconds // 60}:{seconds % 60:02d}"


class ListenBrainzCommandsMixin:
    # ------------------------------------------------------------------
    # Help
    # ------------------------------------------------------------------

    async def show_help(self, room: MatrixRoom, client: AsyncClient):
        """Show help message."""
        p = self.config.command_prefix
        discogs_info = ""
        if self.discogs:
            discogs_info = f"\n\n**Discogs Integration:**\nUse `{p}discogs help` (dg help) for Discogs commands"

        spotify_info = ""
        if self.spotify:
            spotify_info = (
                f"\n\n**Spotify Commands:**\n"
                f"`{p}spotify` (sp) - Get Spotify link for your current track\n"
                f"`{p}spotify <artist> - <track>` (sp) - Search and get Spotify link for a specific track\n"
                f"`{p}fm spotify` - Get Spotify link from within the fm command"
            )

        lyrics_info = (
            f"\n\n**Lyrics Commands:**\n"
            f"`{p}lyrics` (ly) - Show lyrics for your current track\n"
            f"`{p}lyrics <artist> - <track>` (ly) - Show lyrics for a specific track\n"
            f"`{p}fm lyrics` - Show lyrics from within the fm command"
        )

        help_text = f"""
FMatrix Bot - ListenBrainz Stats & Leaderboards

**Main Commands:**
`{p}fm` - Show your current track (or `{p}fm <username>`)
`{p}fm link <username>` (l) - Link your ListenBrainz account
`{p}fm stats [username]` (s) - Show listening stats
`{p}fm topartists [period]` (tar) - Show top artists
`{p}fm topalbums [period]` (ta/tb) - Show top albums
`{p}fm toptracks [period]` (tt) - Show top tracks
`{p}fm recent` (r) - Show recent listens

**Track Commands:**
`{p}fm track <artist> - <track>` - Show track info (MusicBrainz + ListenBrainz)
`{p}fm loved [username] [limit]` - Show loved tracks
`{p}fm love [<artist> - <track>]` - Love a track (defaults to your current track; needs a token)
`{p}fm unlove [<artist> - <track>]` - Remove a love (needs a token)
`{p}fm token <token>` - Save your ListenBrainz user token (send this in a DM with the bot!)
`{p}fm logout` - Forget your stored token

**Room Commands:**
`{p}fm whoknows [artist]` (wk) - Who in this room knows this artist (defaults to your current artist)
`{p}fm whoknowstrack [track]` (wkt) - Who in this room knows this track (defaults to your current track)
`{p}fm whoknowsalbum [album]` (wka) - Who in this room knows this album (defaults to your current album)
`{p}fm chart [size] [period] [flags]` (c) - Generate album collage
`{p}fm leaderboard [listens|artistcount|albumcount|trackcount]` (lb) - Show room leaderboard

`{p}fm help` (?) - Show this help

**Periods:**
week/7d, month/1m, quarter/3m, half_yearly/6m, year/12m, all_time/overall,
this_week/tw, this_month/tm, this_year/ty

**Token setup (for love/unlove):**
1. Copy your user token from {LB_SETTINGS_URL}
2. Open a DM with the bot and send: `{p}fm token <your token>`

**Examples:**
`{p}fm` - Your current track
`{p}fm link rob` - Link the ListenBrainz account "rob"
`{p}fm ta 7d` - Top albums last week
`{p}fm track The Beatles - Hey Jude` - Get Hey Jude info
`{p}fm love Black Sabbath - Iron Man` - Love Iron Man

**GitHub:** [Source Code](https://github.com/marissa999/fmatrix){discogs_info}{spotify_info}{lyrics_info}
        """
        await self.send_message(room, help_text, client)

    # ------------------------------------------------------------------
    # Account linking
    # ------------------------------------------------------------------

    async def link_user(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Link a Matrix user to a ListenBrainz account."""
        p = self.config.command_prefix
        if not args:
            await self.send_message(room, f"Usage: `{p}fm link <username>`", client)
            return

        username = args[0]
        logger.info(f"Linking {sender} to ListenBrainz user {username}")
        if not await self.listenbrainz.user_exists(username):
            await self.send_message(
                room, f"❌ ListenBrainz user '{username}' not found", client
            )
            return

        if not await self.db.link_user(sender, username):
            await self.send_message(room, "❌ Failed to link account", client)
            return

        await self.send_message(
            room,
            f"✅ Linked {sender} to ListenBrainz user **{username}**\n\n"
            f"To love/unlove tracks, copy your user token from {LB_SETTINGS_URL} "
            f"and send `{p}fm token <token>` to me in a **direct message**.",
            client,
        )

    async def set_token(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Store a ListenBrainz user token (needed for love/unlove)."""
        p = self.config.command_prefix
        if not args:
            await self.send_message(
                room,
                f"Usage: `{p}fm token <your_token>` (in a DM with the bot)\n\n"
                f"Find your token at {LB_SETTINGS_URL}",
                client,
            )
            return

        # Refuse tokens posted in shared rooms: everyone there can read them.
        if len(room.users) > 2:
            await self.send_message(
                room,
                "⚠️ Don't post your ListenBrainz token in a shared room! "
                f"Please reset it at {LB_SETTINGS_URL} and send the new one "
                "to me in a direct message instead. The token was **not** saved.",
                client,
            )
            return

        token = args[0]
        username = await self.listenbrainz.validate_token(token)
        if not username:
            await self.send_message(room, "❌ That token is not valid.", client)
            return

        if not await self.db.link_user(sender, username, token=token):
            await self.send_message(room, "❌ Failed to save token", client)
            return

        await self.send_message(
            room,
            f"✅ Token saved and linked to ListenBrainz user **{username}**.\n\n"
            f"🎵 You can now use `{p}fm love` and `{p}fm unlove`.",
            client,
        )

    async def clear_token(self, room: MatrixRoom, sender: str, client: AsyncClient):
        """Forget a user's stored ListenBrainz token."""
        if await self.db.clear_listenbrainz_token(sender):
            await self.send_message(room, "✅ Your ListenBrainz token was removed.", client)
        else:
            await self.send_message(room, "❌ Failed to remove token", client)

    # ------------------------------------------------------------------
    # Lookup helpers
    # ------------------------------------------------------------------

    async def _get_current_track_context(
        self, room: MatrixRoom, sender: str, client: AsyncClient, args: list = None
    ) -> Optional[Tuple[str, Dict[str, Any], bool]]:
        """Return (username, track, is_playing_now) or None (error already sent)."""
        target_user = await self._get_target_user(room, sender, client, args)
        if not target_user:
            return None

        track, playing_now = await self.listenbrainz.get_current_track(target_user)
        if not track:
            await self.send_message(
                room, f"❌ Could not find a current or recent listen for {target_user}", client
            )
            return None
        return target_user, track, playing_now

    async def _resolve_recording(
        self, query: str, artist: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Resolve a track query to a MusicBrainz recording."""
        if artist is None:
            artist, query = self._split_artist_title(query)
        full_query = f"{artist} - {query}" if artist else query
        results = []
        if artist:
            results = await self.musicbrainz.search_recordings(query, artist=artist, limit=10)
        if not results:
            results = await self.musicbrainz.search_recordings(full_query, limit=10)
        return self._select_best_mb_result(results, full_query)

    async def _resolve_release_group(
        self, query: str, artist: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Resolve an album query to a MusicBrainz release group."""
        if artist is None:
            artist, query = self._split_artist_title(query)
        full_query = f"{artist} - {query}" if artist else query
        results = []
        if artist:
            results = await self.musicbrainz.search_release_groups(query, artist=artist, limit=10)
        if not results:
            results = await self.musicbrainz.search_release_groups(full_query, limit=10)
        return self._select_best_mb_result(results, full_query)

    async def _resolve_artist(self, query: str) -> Optional[Dict[str, Any]]:
        results = await self.musicbrainz.search_artists(query, limit=10)
        return self._select_best_mb_result(results, query)

    async def _room_lb_users(self, room: MatrixRoom) -> Dict[str, str]:
        return await self.db.get_all_users_in_room(room.room_id, list(room.users.keys()))

    async def _send_who_knows(
        self,
        room: MatrixRoom,
        client: AsyncClient,
        title_html: str,
        title_text: str,
        listeners: List[Dict[str, Any]],
    ):
        """Render a "who knows" leaderboard."""
        medals = ["👑", "🥈", "🥉"]
        html_parts = [title_html]
        body_lines = [title_text]
        if listeners:
            html_parts.append("<br/>")
            body_lines.append("")
            for i, listener in enumerate(listeners[:5], 1):
                medal = medals[i - 1] if i <= 3 else f"{i}."
                user = listener["user"]
                url = _user_url(user)
                html_parts.append(
                    f"<br/>{medal} <a href='{url}'>{html.escape(user)}</a> · {listener['plays']:,}"
                )
                body_lines.append(
                    f"{medal} {user} ({url}) · {listener['plays']:,}")
        await self.send_html(room, "\n".join(body_lines), "\n".join(html_parts), client)

    async def _collect_listeners(self, usernames: List[str], fetch) -> List[Dict[str, Any]]:
        async def run(username: str):
            try:
                plays = await fetch(username)
                if plays > 0:
                    return {"user": username, "plays": plays}
            except Exception as e:
                logger.error(
                    f"Error fetching listen count for {username}: {e}")
            return None

        listeners = [e for e in await gather_limited(usernames, run) if e]
        listeners.sort(key=lambda x: x["plays"], reverse=True)
        return listeners

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    async def show_stats(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show a user's ListenBrainz stats."""
        target_user = await self._get_target_user(room, sender, client, args)
        if not target_user:
            return

        stats = await self.listenbrainz.get_user_stats(target_user)
        if not stats:
            await self.send_message(
                room, f"❌ Could not fetch stats for {target_user}", client
            )
            return

        message = f"""
**{stats["username"]}**'s ListenBrainz Stats:
🎧 Listens: {_fmt_count(stats["listen_count"])}
🎤 Artists: {_fmt_count(stats["artist_count"])}
💿 Albums: {_fmt_count(stats["album_count"])}
🎵 Tracks: {_fmt_count(stats["track_count"])}
        """
        await self.send_message(room, message, client)

    async def _show_top(
        self,
        room: MatrixRoom,
        sender: str,
        args: list,
        client: AsyncClient,
        entity: str,
        title: str,
    ):
        period = self.normalize_period(args[0]) if args else "all_time"
        if not await self._validate_period(room, period, client):
            return

        target_user = await self._get_target_user(room, sender, client)
        if not target_user:
            return

        entries = await self.listenbrainz.get_top(target_user, entity, period, count=10)
        if entries is None:
            await self.send_message(
                room, f"❌ Could not fetch {title.lower()} for {target_user}", client
            )
            return
        if not entries:
            await self.send_message(room, f"❌ {NO_STATS_MESSAGE}", client)
            return

        message = f"**{title} ({self._get_period_name(period)})**\n\n"
        for i, entry in enumerate(entries, 1):
            plays = _fmt_count(entry.get("listen_count"))
            if entity == "artists":
                line = entry.get("artist_name", "Unknown")
            elif entity == "release_groups":
                line = f"{entry.get('release_group_name', 'Unknown')} by {entry.get('artist_name', 'Unknown')}"
            else:
                line = f"{entry.get('track_name', 'Unknown')} by {entry.get('artist_name', 'Unknown')}"
            message += f"{i}. {line} - {plays} listens\n"

        await self.send_message(room, message, client)

    async def show_top_artists(self, room, sender, args, client):
        """Show a user's top artists."""
        await self._show_top(room, sender, args, client, "artists", "Top Artists")

    async def show_top_albums(self, room, sender, args, client):
        """Show a user's top albums."""
        await self._show_top(room, sender, args, client, "release_groups", "Top Albums")

    async def show_top_tracks(self, room, sender, args, client):
        """Show a user's top tracks."""
        await self._show_top(room, sender, args, client, "recordings", "Top Tracks")

    async def show_recent_tracks(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show a user's recent listens."""
        target_user = await self._get_target_user(room, sender, client, args)
        if not target_user:
            return

        tracks = await self.listenbrainz.get_listens(target_user, count=7)
        if not tracks:
            await self.send_message(room, "❌ Could not fetch recent listens", client)
            return

        message = f"**Recent Listens - {target_user}**\n\n"
        for i, track in enumerate(tracks, 1):
            message += f"{i}. {track['track'] or 'Unknown'} by {track['artist'] or 'Unknown'}\n"

        await self.send_message(room, message, client)

    async def show_now_playing(
        self, room: MatrixRoom, sender: str, client: AsyncClient, args: list = None
    ):
        """Show a user's current (or last) track."""
        target_user = await self._get_target_user(room, sender, client, args)
        if not target_user:
            return

        cache_key = target_user.lower()
        cached_entry = self._now_playing_cache.get(cache_key)
        if cached_entry:
            age = time.monotonic() - cached_entry["timestamp"]
            if age < self._now_playing_ttl_seconds:
                await self.send_message(room, cached_entry["message"], client)
                return

        track, playing_now = await self.listenbrainz.get_current_track(target_user)
        if not track:
            await self.send_message(
                room, f"❌ Could not find a current or recent listen for {target_user}", client
            )
            return

        name = track["track"] or "Unknown"
        artist_name = track["artist"] or "Unknown"
        album_name = track["album"]

        plays = await self.listenbrainz.get_user_recording_listens(
            target_user, name, artist_name, track.get("recording_mbid")
        )

        header = "🎵 **Now Playing" if playing_now else "🕒 **Last Played"
        message = f"{header} - {target_user}**\n\n"
        message += f"**{name}**\n"
        message += f"by *{artist_name}*\n"
        if album_name:
            message += f"on {album_name}\n"
        message += f"Plays: {plays:,}"

        self._now_playing_cache[cache_key] = {
            "timestamp": time.monotonic(),
            "message": message,
        }
        await self.send_message(room, message, client)

    # ------------------------------------------------------------------
    # Spotify / lyrics
    # ------------------------------------------------------------------

    async def show_spotify_link(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show a Spotify link for a track.

        No args: use the sender's current ListenBrainz track.
        Args: search for "<artist> - <track>" or a free-text song name.
        """
        if not args:
            context = await self._get_current_track_context(room, sender, client)
            if not context:
                return
            _, track, _ = context
            track_name = track["track"]
            artist_name = track["artist"]
        else:
            artist_name, track_name = self._split_artist_title(" ".join(args))

        if not track_name:
            await self.send_message(room, "❌ Could not determine track name", client)
            return

        search_query = f"{artist_name} {track_name}" if artist_name else track_name

        spotify_results = await self.spotify.search_track(search_query, limit=10)
        if not spotify_results:
            await self.send_message(
                room, f"❌ Could not find '{search_query}' on Spotify", client
            )
            return

        best_track = self._select_best_spotify_result(
            spotify_results, search_query)
        if not best_track or not best_track.get("external_urls", {}).get("spotify"):
            await self.send_message(
                room, f"❌ Could not find '{search_query}' on Spotify", client
            )
            return

        spotify_track = self._format_spotify_track(best_track)

        message = "🎵 **Spotify Link**\n\n"
        message += f"**{spotify_track['name']}**\n"
        message += f"by *{spotify_track['artist']}*\n"
        if spotify_track.get("album"):
            message += f"on {spotify_track['album']}\n"
        message += f"\n🔗 [Open on Spotify]({spotify_track['url']})"

        await self.send_message(room, message, client)

    async def show_lyrics(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show lyrics for a track.

        No args: use the sender's current ListenBrainz track.
        Args: "<artist> - <track>", or a free-text query resolved via MusicBrainz.
        """
        track_name = None
        artist_name = None

        if not args:
            context = await self._get_current_track_context(room, sender, client)
            if not context:
                return
            _, track, _ = context
            track_name = track["track"]
            artist_name = track["artist"]
        else:
            args_str = " ".join(args)
            artist_name, track_name = self._split_artist_title(args_str)
            if not artist_name:
                best = await self._resolve_recording(args_str)
                if best:
                    track_name = best.get("name") or args_str
                    artist_name = best.get("artist") or None

        if not track_name:
            await self.send_message(room, "❌ Could not determine track name.", client)
            return

        result = await self.lyrics.get_lyrics(artist=artist_name or "", track=track_name)

        if not result or not result.get("plain"):
            query_display = (
                f"**{track_name}** by *{artist_name}*" if artist_name else f"**{track_name}**"
            )
            await self.send_message(room, f"❌ No lyrics found for {query_display}", client)
            return

        lyrics_artist = result.get("artist") or artist_name or "Unknown"
        lyrics_track = result.get("track") or track_name or "Unknown"
        lyrics_album = result.get("album", "")
        plain_lyrics = result["plain"]

        # Truncate if too long for a single message (Matrix has limits)
        max_len = 4000
        truncated = False
        if len(plain_lyrics) > max_len:
            plain_lyrics = plain_lyrics[:max_len].rsplit("\n", 1)[0]
            truncated = True

        message = f"📝 **Lyrics: {lyrics_track}**\n"
        message += f"by *{lyrics_artist}*\n"
        if lyrics_album:
            message += f"on {lyrics_album}\n"
        message += f"\n{plain_lyrics}"
        if truncated:
            message += "\n\n*(lyrics truncated — too long for a single message)*"
        message += "\n\n*Powered by [lrclib.net](https://lrclib.net)*"

        await self.send_message(room, message, client)

    # ------------------------------------------------------------------
    # Tracks & feedback
    # ------------------------------------------------------------------

    async def show_track_info(self, room: MatrixRoom, args: list, client: AsyncClient):
        """Show track information from MusicBrainz and ListenBrainz."""
        p = self.config.command_prefix
        query = " ".join(args).strip()
        if not query:
            await self.send_message(
                room, f"❌ Usage: {p}fm track <artist> - <track>", client
            )
            return

        best = await self._resolve_recording(query)
        if not best:
            await self.send_message(room, f"❌ Could not find track: {query}", client)
            return

        mbid = best["mbid"]
        recording = await self.musicbrainz.get_recording(mbid)
        popularity = await self.listenbrainz.get_recording_popularity(mbid)

        genres = self.musicbrainz.top_genres(recording, limit=5)
        length = _fmt_length((recording or {}).get(
            "length") or best.get("length"))
        album = best.get("release")

        message = f"🎵 **Track Info: {best['name']}**\n\n"
        message += f"**Artist:** {best.get('artist') or 'Unknown'}\n"
        if album:
            message += f"**Album:** {album}\n"
        if length:
            message += f"**Length:** {length}\n"
        if popularity and popularity.get("total_user_count") is not None:
            message += f"**ListenBrainz listeners:** {_fmt_count(popularity.get('total_user_count'))}\n"
        if popularity and popularity.get("total_listen_count") is not None:
            message += f"**Total listens:** {_fmt_count(popularity.get('total_listen_count'))}\n"
        message += f"**Genres:** {', '.join(genres) if genres else 'None'}\n"
        message += f"🔗 [MusicBrainz]({_mb_url('recording', mbid)})"

        await self.send_message(room, message, client)

    async def show_loved_tracks(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show a user's loved tracks."""
        limit = 10
        user_args = []
        for arg in args:
            if arg.isdigit():
                limit = max(1, min(int(arg), 50))
            else:
                user_args.append(arg)

        target_user = await self._get_target_user(room, sender, client, user_args)
        if not target_user:
            return

        tracks = await self.listenbrainz.get_loved_tracks(target_user, count=limit)
        if tracks is None:
            await self.send_message(
                room, f"❌ Could not fetch loved tracks for {target_user}", client
            )
            return
        if not tracks:
            await self.send_message(room, f"❤️ {target_user} hasn't loved any tracks yet.", client)
            return

        message = f"❤️ **Loved Tracks - {target_user}**\n\n"
        for i, track in enumerate(tracks, 1):
            message += f"{i}. {track['track'] or 'Unknown'} by {track['artist'] or 'Unknown'}\n"

        await self.send_message(room, message, client)

    async def _feedback_command(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient, score: int
    ):
        p = self.config.command_prefix
        token = await self.db.get_listenbrainz_token(sender)
        if not token:
            await self.send_message(
                room,
                "❌ You haven't saved a ListenBrainz token. Copy it from "
                f"{LB_SETTINGS_URL} and send `{p}fm token <token>` to me in a direct message.",
                client,
            )
            return

        if args:
            best = await self._resolve_recording(" ".join(args))
            if not best:
                await self.send_message(
                    room, f"❌ Could not find a track matching '{' '.join(args)}'", client
                )
                return
            recording_mbid = best["mbid"]
            track_name, artist_name = best["name"], best.get(
                "artist") or "Unknown"
        else:
            username = await self.db.get_listenbrainz_username(sender)
            track, _ = await self.listenbrainz.get_current_track(username)
            if not track:
                await self.send_message(room, "❌ No current or recent listen found", client)
                return
            track_name, artist_name = track["track"], track["artist"]
            recording_mbid = track.get("recording_mbid")
            if not recording_mbid:
                best = await self._resolve_recording(track_name, artist=artist_name)
                recording_mbid = best["mbid"] if best else None
            if not recording_mbid:
                await self.send_message(
                    room,
                    f"❌ Could not find **{track_name}** by {artist_name} on MusicBrainz",
                    client,
                )
                return

        success = await self.listenbrainz.submit_feedback(token, recording_mbid, score)
        if success:
            emoji, verb = ("❤️", "Loved") if score == 1 else ("💔", "Unloved")
            await self.send_message(room, f"{emoji} {verb}: **{track_name}** by {artist_name}", client)
        else:
            verb = "love" if score == 1 else "unlove"
            await self.send_message(
                room,
                f"❌ Failed to {verb} **{track_name}** by {artist_name}. "
                f"If your token was reset, send a new one with `{p}fm token`.",
                client,
            )

    async def love_track_command(self, room, sender, args, client):
        """Love a track (requires a ListenBrainz token)."""
        await self._feedback_command(room, sender, args, client, score=1)

    async def unlove_track_command(self, room, sender, args, client):
        """Remove a love from a track (requires a ListenBrainz token)."""
        await self._feedback_command(room, sender, args, client, score=0)

    # ------------------------------------------------------------------
    # Room commands
    # ------------------------------------------------------------------

    async def show_leaderboard(self, room: MatrixRoom, args: list, client: AsyncClient):
        """Show a leaderboard of room members' ListenBrainz stats."""
        stat_type = args[0].lower() if args else "listens"
        stat_types = {
            "listens": ("listen_count", "Listens"),
            "playcounts": ("listen_count", "Listens"),
            "artistcount": ("artist_count", "Artists"),
            "albumcount": ("album_count", "Albums"),
            "trackcount": ("track_count", "Tracks"),
        }
        if stat_type not in stat_types:
            await self.send_message(
                room,
                "❌ Unknown stat type. Use: listens, artistcount, albumcount, trackcount",
                client,
            )
            return
        stat_key, stat_display = stat_types[stat_type]

        user_mapping = await self._room_lb_users(room)
        if not user_mapping:
            await self.send_message(
                room, "❌ No one in this room has linked a ListenBrainz account", client
            )
            return

        usernames = list(user_mapping.values())
        all_stats = await gather_limited(usernames, self.listenbrainz.get_user_stats)
        leaderboard = [
            (username, stats[stat_key])
            for username, stats in zip(usernames, all_stats)
            if stats and stats.get(stat_key) is not None
        ]
        if not leaderboard:
            await self.send_message(room, "❌ Could not fetch stats", client)
            return

        leaderboard.sort(key=lambda x: x[1], reverse=True)

        message = f"**🏆 Room Leaderboard - {stat_display}**\n\n"
        medals = ["🥇", "🥈", "🥉"]
        for i, (username, value) in enumerate(leaderboard[:10], 1):
            medal = medals[i - 1] if i <= 3 else f"{i}."
            message += f"{medal} {username}: {value:,}\n"

        await self.send_message(room, message, client)

    async def _artist_image_url(self, artist_mbid: str) -> Optional[str]:
        """Album cover to illustrate an artist (MusicBrainz has no artist photos)."""
        # ListenBrainz knows the artist's most popular albums, but this
        # endpoint requires an auth token.
        if self.listenbrainz.token:
            for item in await self.listenbrainz.get_top_release_groups_for_artist(artist_mbid):
                for key in ("release_group", "release"):
                    info = item.get(key) or {}
                    if info.get("caa_id") and info.get("caa_release_mbid"):
                        return self.musicbrainz.cover_art_url(
                            info["caa_release_mbid"], info["caa_id"], size=250
                        )

        # Fallback: first album with cover art on the Cover Art Archive.
        release_groups = await self.musicbrainz.browse_release_groups(artist_mbid, limit=10)
        release_groups.sort(key=lambda rg: rg.get(
            "first-release-date") or "9999")
        for rg in release_groups[:3]:
            url = self.musicbrainz.cover_art_url(
                release_group_mbid=rg.get("id"), size=250)
            if url and await self.musicbrainz.cover_exists(url):
                return url
        return None

    async def who_knows(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show who in the room listens to an artist."""
        artist_mbid = None
        if not args:
            context = await self._get_current_track_context(room, sender, client)
            if not context:
                return
            _, track, _ = context
            artist_name = track["artist"]
            if not artist_name:
                await self.send_message(room, "❌ No artist found for your current track", client)
                return
            if len(track.get("artist_mbids") or []) == 1:
                artist_mbid = track["artist_mbids"][0]
        else:
            artist_name = " ".join(args)

        if not artist_mbid:
            best = await self._resolve_artist(artist_name)
            if best:
                artist_mbid = best["mbid"]
                artist_name = best["name"] or artist_name
            elif args:
                await self.send_message(
                    room, f"❌ No artists found matching '{artist_name}'", client
                )
                return

        genre = "Unknown"
        image = None
        if artist_mbid:
            artist_info = await self.musicbrainz.get_artist(artist_mbid)
            if artist_info:
                artist_name = artist_info.get("name") or artist_name
                genres = self.musicbrainz.top_genres(artist_info, limit=3)
                if genres:
                    genre = ", ".join(genres)
            image = await self._artist_image_url(artist_mbid)

        user_mapping = await self._room_lb_users(room)
        listeners = await self._collect_listeners(
            list(user_mapping.values()),
            lambda u: self.listenbrainz.get_user_artist_listens(
                u, artist_name, artist_mbid),
        )

        if image:
            await self.send_image_message(room, image, artist_name, client)

        url = _mb_url("artist", artist_mbid)
        name_html = html.escape(artist_name)
        title_html = f"<b><a href='{url}'>{name_html}</a></b>" if url else f"<b>{name_html}</b>"
        title_html += f"<br/>{html.escape(genre)}"
        title_text = f"{artist_name}" + \
            (f" - {url}" if url else "") + f"\n{genre}"

        await self._send_who_knows(room, client, title_html, title_text, listeners)

    async def who_knows_track(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show who in the room listens to a track."""
        recording_mbid = None
        if not args:
            context = await self._get_current_track_context(room, sender, client)
            if not context:
                return
            _, track, _ = context
            track_name, artist_name = track["track"], track["artist"]
            recording_mbid = track.get("recording_mbid")
            if not track_name:
                await self.send_message(room, "❌ No track found for your current listen", client)
                return
        else:
            query = " ".join(args)
            best = await self._resolve_recording(query)
            if not best:
                await self.send_message(room, f"❌ No tracks found matching '{query}'", client)
                return
            track_name, artist_name = best["name"], best.get("artist") or ""
            recording_mbid = best["mbid"]

        user_mapping = await self._room_lb_users(room)
        if not user_mapping:
            await self.send_message(
                room, "❌ No users in this room have linked their ListenBrainz accounts", client
            )
            return

        listeners = await self._collect_listeners(
            list(user_mapping.values()),
            lambda u: self.listenbrainz.get_user_recording_listens(
                u, track_name, artist_name, recording_mbid
            ),
        )
        if not listeners:
            await self.send_message(
                room,
                f"❌ No one in this room has listened to '{track_name}' by {artist_name}",
                client,
            )
            return

        url = _mb_url("recording", recording_mbid)
        name_html = html.escape(track_name)
        title_html = (
            f"<b><a href='{url}'>{name_html}</a></b>" if url else f"<b>{name_html}</b>"
        ) + f" by {html.escape(artist_name)}"
        title_text = f"{track_name} by {artist_name}" + \
            (f" - {url}" if url else "")

        await self._send_who_knows(room, client, title_html, title_text, listeners)

    async def who_knows_album(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Show who in the room listens to an album."""
        release_group_mbid = None
        if not args:
            context = await self._get_current_track_context(room, sender, client)
            if not context:
                return
            _, track, _ = context
            album_name, artist_name = track["album"], track["artist"]
            release_group_mbid = track.get("release_group_mbid")
            if not album_name:
                await self.send_message(room, "❌ No album found for your current track", client)
                return
            if not artist_name:
                await self.send_message(room, "❌ No artist found for your current track", client)
                return
            if not release_group_mbid:
                best = await self._resolve_release_group(album_name, artist=artist_name)
                if best and self._fuzzy_ratio(best["name"], album_name) > 0.8:
                    release_group_mbid = best["mbid"]
        else:
            query = " ".join(args)
            best = await self._resolve_release_group(query)
            if not best:
                await self.send_message(room, f"❌ No albums found matching '{query}'", client)
                return
            album_name, artist_name = best["name"], best.get("artist") or ""
            release_group_mbid = best["mbid"]

        user_mapping = await self._room_lb_users(room)
        if not user_mapping:
            await self.send_message(
                room, "❌ No users in this room have linked their ListenBrainz accounts", client
            )
            return

        listeners = await self._collect_listeners(
            list(user_mapping.values()),
            lambda u: self.listenbrainz.get_user_release_group_listens(
                u, album_name, artist_name, release_group_mbid
            ),
        )
        if not listeners:
            await self.send_message(
                room,
                f"❌ No one in this room has listened to '{album_name}' by {artist_name}",
                client,
            )
            return

        url = _mb_url("release-group", release_group_mbid)
        name_html = html.escape(album_name)
        title_html = (
            f"<b><a href='{url}'>{name_html}</a></b>" if url else f"<b>{name_html}</b>"
        ) + f" by {html.escape(artist_name)}"
        title_text = f"{album_name} by {artist_name}" + \
            (f" - {url}" if url else "")

        await self._send_who_knows(room, client, title_html, title_text, listeners)

    # ------------------------------------------------------------------
    # Chart
    # ------------------------------------------------------------------

    async def generate_chart(
        self, room: MatrixRoom, sender: str, args: list, client: AsyncClient
    ):
        """Generate a collage chart of top albums."""
        size = "3x3"
        period = "week"
        skip_empty = False
        show_titles = True

        filtered_args = []
        for arg in args:
            if arg.lower() in ["--skipempty", "--skip-empty", "-s"]:
                skip_empty = True
            elif arg.lower() in ["--notitles", "--no-titles", "--notitle", "-n"]:
                show_titles = False
            else:
                filtered_args.append(arg)

        if filtered_args:
            # Check if first arg is a size (NxN format)
            if "x" in filtered_args[0].lower():
                size = filtered_args[0].lower()
                if len(filtered_args) > 1:
                    period = self.normalize_period(filtered_args[1])
            else:
                period = self.normalize_period(filtered_args[0])
                if len(filtered_args) > 1 and "x" in filtered_args[1].lower():
                    size = filtered_args[1].lower()

        try:
            rows, cols = map(int, size.split("x"))
            if rows < 2 or rows > 10 or cols < 2 or cols > 10:
                await self.send_message(
                    room, "❌ Chart size must be between 2x2 and 10x10", client
                )
                return
        except ValueError:
            await self.send_message(
                room,
                f"❌ Invalid size format '{size}'. Use format like 3x3, 4x4, 5x5",
                client,
            )
            return

        if not await self._validate_period(room, period, client):
            return

        username = await self._get_target_user(room, sender, client)
        if not username:
            return

        await self.send_message(room, f"⏳ Generating {size} chart for {username}...", client)

        total_albums = rows * cols
        albums = await self.listenbrainz.get_top(
            username, "release_groups", period, count=total_albums
        )
        if albums is None:
            await self.send_message(room, f"❌ Could not fetch albums for {username}", client)
            return
        if not albums:
            await self.send_message(
                room, f"❌ No albums found for {username} in this period. {NO_STATS_MESSAGE}", client
            )
            return

        cyrillic_needed = any(
            self._contains_cyrillic(a.get("release_group_name") or "")
            or self._contains_cyrillic(a.get("artist_name") or "")
            for a in albums
        )

        tile_size = 300
        album_tiles = []  # (image, album_name, artist_name, has_cover)
        session = await self.listenbrainz.get_session()

        async def _download_cover(album) -> Optional[Image.Image]:
            image_url = self.musicbrainz.cover_art_url(
                release_mbid=album.get("caa_release_mbid"),
                caa_id=album.get("caa_id"),
                release_group_mbid=album.get("release_group_mbid"),
                size=500,
            )
            if not image_url:
                return None
            try:
                async with session.get(
                    image_url, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 200:
                        img = Image.open(BytesIO(await resp.read()))
                        return img.resize((tile_size, tile_size), Image.Resampling.LANCZOS)
            except Exception as e:
                logger.warning(f"Failed to download album image: {e}")
            return None

        candidate_albums = albums[:total_albums]
        covers = await gather_limited(candidate_albums, _download_cover, limit=8)

        for album, cover in zip(candidate_albums, covers):
            album_name = album.get("release_group_name") or "Unknown"
            artist_name = album.get("artist_name") or "Unknown"
            if cover is not None:
                album_tiles.append((cover, album_name, artist_name, True))
            elif not skip_empty:
                placeholder = Image.new(
                    "RGBA", (tile_size, tile_size), color=(0, 0, 0, 0))
                album_tiles.append(
                    (placeholder, album_name, artist_name, False))

        if not skip_empty:
            while len(album_tiles) < total_albums:
                placeholder = Image.new(
                    "RGBA", (tile_size, tile_size), color=(0, 0, 0, 0))
                album_tiles.append((placeholder, "", "", False))

        if not album_tiles:
            await self.send_message(room, "❌ No album covers found for this period", client)
            return

        # Shrink the grid if empty tiles were skipped
        if skip_empty and len(album_tiles) < total_albums:
            actual_count = len(album_tiles)
            cols = min(cols, actual_count)
            rows = (actual_count + cols - 1) // cols

        collage_width = cols * tile_size
        collage_height = rows * tile_size
        collage = Image.new(
            "RGBA", (collage_width, collage_height), color=(13, 13, 13, 0))

        font = self._load_chart_font(14)
        if cyrillic_needed and not self._is_truetype_font(font):
            logger.warning(
                "Cyrillic text detected, but no TrueType font was loaded. Set CHART_FONT_PATH to a Cyrillic-capable font."
            )

        for idx, (img, album_name, artist_name, has_cover) in enumerate(album_tiles):
            if idx >= rows * cols:
                break
            x = (idx % cols) * tile_size
            y = (idx // cols) * tile_size
            if img.mode != "RGBA":
                img = img.convert("RGBA")
            collage.paste(img, (x, y), img)
            if show_titles and (album_name or artist_name):
                self._draw_chart_text(
                    collage, x, y, tile_size, artist_name, album_name, font)

        period_name = self._get_period_name(period)

        image_buffer = BytesIO()
        collage.save(image_buffer, format="PNG")
        image_buffer.seek(0)

        try:
            upload_response, _ = await client.upload(
                image_buffer,
                content_type="image/png",
                filename=f"{username}_{size}_{period}_chart.png",
                filesize=len(image_buffer.getvalue()),
            )

            if isinstance(upload_response, UploadResponse):
                await client.room_send(
                    room_id=room.room_id,
                    message_type="m.room.message",
                    content={
                        "msgtype": "m.image",
                        "body": f"{size} {period_name} chart for {username}",
                        "url": upload_response.content_uri,
                        "info": {
                            "mimetype": "image/png",
                            "size": len(image_buffer.getvalue()),
                            "w": collage_width,
                            "h": collage_height,
                        },
                    },
                )
                logger.info(f"Chart sent successfully for {username}")
            else:
                await self.send_message(room, "❌ Failed to upload chart image", client)
                logger.error(f"Upload failed: {upload_response}")
        except Exception as e:
            await self.send_message(room, f"❌ Error generating chart: {str(e)}", client)
            logger.error(f"Chart generation error: {e}", exc_info=True)
