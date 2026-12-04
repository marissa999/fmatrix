"""
Main Matrix Bot Implementation
"""

import asyncio
import logging
import ssl
from pathlib import Path
from typing import Optional

import aiohttp
import certifi
from nio import (
    AsyncClient,
    AsyncClientConfig,
    InviteEvent,
    MatrixRoom,
    ReactionEvent,
    RoomMessage,
)
from nio.responses import (
    LoginResponse,
    SyncResponse,
    WhoamiResponse,
)

from bot_commands import CommandHandler
from config import Config
from database import Database
from discogs_client import DiscogsClient
from lastfm_client import LastfmClient
from lyrics_client import LyricsClient
from spotify_client import SpotifyClient


logger = logging.getLogger(__name__)


class FMatrixBot:
    """Matrix bot for Last.fm stats and leaderboards."""

    def __init__(self, config_path=None):
        self.config = Config(config_path=config_path)

        self.client: Optional[AsyncClient] = None
        self.db: Optional[Database] = None
        self.command_handler: Optional[CommandHandler] = None

        self.lastfm = LastfmClient(
            self.config.lastfm_api_key,
            self.config.lastfm_api_secret,
        )

        self.discogs = None
        if self.config.discogs_user_token:
            self.discogs = DiscogsClient(
                self.config.discogs_user_token,
            )

        self.spotify = None
        if (
            self.config.spotify_client_id
            and self.config.spotify_client_secret
        ):
            self.spotify = SpotifyClient(
                self.config.spotify_client_id,
                self.config.spotify_client_secret,
            )

        self.lyrics = LyricsClient()

        # matrix-nio awaits event callbacks inside client.sync(), so a slow
        # command would stall the sync loop. Commands are therefore run as
        # background tasks. A per-room lock keeps events of one room handled
        # one after another, in the order they arrived.
        self._room_locks: dict[str, asyncio.Lock] = {}
        self._background_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------

    async def init_db(self):
        """Initialize the database."""
        self.db = Database(self.config.db_path)
        await self.db.init()

        logger.info("Database initialized")

    # ------------------------------------------------------------------
    # Matrix client
    # ------------------------------------------------------------------

    async def setup_client(self):
        """Set up Matrix client with persistent E2EE store."""

        store_path = Path(
            self.config.matrix_store_path
        )

        store_path.mkdir(
            parents=True,
            exist_ok=True,
        )

        client_config = AsyncClientConfig(
            request_timeout=120,
            max_timeouts=10,
            encryption_enabled=True,
            store_sync_tokens=True,
        )

        ssl_context = ssl.create_default_context(
            cafile=certifi.where()
        )

        self.client = AsyncClient(
            self.config.matrix_homeserver,
            self.config.matrix_user_id,
            device_id=self.config.matrix_device_id,
            store_path=str(store_path),
            config=client_config,
            ssl=ssl_context,
        )

        logger.info(
            "Matrix client initialized for %s (device %s)",
            self.config.matrix_user_id,
            self.config.matrix_device_id,
        )

    async def check_homeserver(self):
        """Probe the homeserver to surface connectivity errors early."""

        url = (
            f"{self.config.matrix_homeserver}"
            "/_matrix/client/versions"
        )

        timeout = aiohttp.ClientTimeout(total=10)

        try:
            ssl_context = ssl.create_default_context(
                cafile=certifi.where()
            )

            async with aiohttp.ClientSession(
                timeout=timeout
            ) as session:

                async with session.get(
                    url,
                    ssl=ssl_context,
                ) as resp:

                    logger.info(
                        "Homeserver probe OK: %s (status %s)",
                        url,
                        resp.status,
                    )

        except Exception as e:
            logger.error(
                "Homeserver probe failed: %s (%s)",
                url,
                e,
            )

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def login(self):
        """
        Authenticate with Matrix.

        Prefer an existing access token.
        Fall back to password login if no token exists.

        E2EE is initialized through AsyncClientConfig and the
        persistent matrix-nio store. No manual keys_upload() or
        keys_query() call is required here.
        """

        access_token = self.config.matrix_access_token

        if access_token:
            logger.info(
                "Using Matrix access token"
            )

            # These must be set before loading the persistent store.
            self.client.user_id = (
                self.config.matrix_user_id
            )
            self.client.device_id = (
                self.config.matrix_device_id
            )

            # load_store() is synchronous.
            self.client.load_store()

            self.client.access_token = access_token

            response = await self.client.whoami()

            if isinstance(
                response,
                WhoamiResponse,
            ):
                logger.info(
                    "Access token verified for %s",
                    response.user_id,
                )

                return True

            logger.error(
                "Access token validation failed: %s",
                response,
            )

            return False

        logger.info(
            "Using Matrix password login"
        )

        response = await self.client.login(
            self.config.matrix_password
        )

        if isinstance(
            response,
            LoginResponse,
        ):
            logger.info(
                "Logged in successfully. Device ID: %s",
                response.device_id,
            )

            # If the homeserver assigned a device ID, make sure
            # the client knows about it.
            self.client.device_id = response.device_id

            return True

        logger.error(
            "Login failed: %s",
            response,
        )

        return False

    # ------------------------------------------------------------------
    # E2EE / device trust
    # ------------------------------------------------------------------

    def trust_all_known_devices(self):
        """
        Trust every known device belonging to other users.

        This must only be called after a sync has populated
        matrix-nio's device store.

        The bot's own device is deliberately skipped.
        """

        if not self.config.matrix_trust_all_devices:
            logger.info(
                "Automatic device trust is disabled"
            )
            return

        if not self.client.olm:
            logger.warning(
                "matrix-nio encryption support is unavailable"
            )
            return

        device_store = self.client.device_store

        if not device_store:
            logger.info(
                "No devices currently present in device store"
            )
            return

        trusted_count = 0
        already_trusted_count = 0

        for user_id, devices in self.client.device_store.items():
            for device_id, device in devices.items():

                if (
                    user_id == self.config.matrix_user_id
                    and device_id == self.config.matrix_device_id
                ):
                    continue

                if device.verified:
                    already_trusted_count += 1
                    continue

                try:
                    self.client.verify_device(device)

                    if device.verified:
                        trusted_count += 1

                        logger.info(
                            "Automatically trusted device %s for user %s",
                            device_id,
                            user_id,
                        )

                except Exception:
                    logger.exception(
                        "Failed to trust device %s for %s",
                        device_id,
                        user_id,
                    )

        if trusted_count or already_trusted_count:
            logger.info(
                "E2EE device trust update complete: "
                "%d newly trusted, %d already trusted",
                trusted_count,
                already_trusted_count,
            )

    async def initialize_e2ee(self):
        """
        Initialize E2EE state after the first sync.

        matrix-nio performs the actual key management internally.
        We only apply the bot's configured automatic trust policy.
        """

        if not self.client:
            return

        logger.info(
            "Matrix E2EE enabled"
        )

        if not self.client.olm:
            logger.error(
                "matrix-nio E2EE support is not available. "
                "Check that matrix-nio[e2e] and libolm are installed."
            )
            return

        if self.config.matrix_trust_all_devices:
            logger.info(
                "Automatic trust of all known devices is enabled"
            )

        if self.config.matrix_auto_accept_key_requests:
            logger.info(
                "Automatic key-request handling is enabled"
            )

    # ------------------------------------------------------------------
    # Room handling
    # ------------------------------------------------------------------

    async def join_configured_rooms(self):
        """Join pre-configured rooms."""

        if not self.config.auto_join_rooms:
            logger.warning(
                "No rooms configured in AUTO_JOIN_ROOMS"
            )
            return

        for room in self.config.auto_join_rooms:

            try:
                response = await self.client.join(
                    room
                )

                if hasattr(
                    response,
                    "room_id",
                ):
                    logger.info(
                        "Successfully joined room: %s",
                        room,
                    )

                else:
                    logger.error(
                        "Failed to join room %s: %s",
                        room,
                        response,
                    )

            except Exception as e:
                logger.error(
                    "Failed to join room %s: %s",
                    room,
                    e,
                )

    async def accept_pending_invites(self):
        """
        Accept all pending room invites.
        """

        for room_id in list(
            self.client.invited_rooms
        ):

            try:
                response = await self.client.join(
                    room_id
                )

                if hasattr(
                    response,
                    "room_id",
                ):
                    logger.info(
                        "Accepted invite to %s",
                        room_id,
                    )

                else:
                    logger.error(
                        "Failed to accept invite %s: %s",
                        room_id,
                        response,
                    )

            except Exception as e:
                logger.error(
                    "Failed accepting invite %s: %s",
                    room_id,
                    e,
                )

    async def invite_callback(
        self,
        room: MatrixRoom,
        event: InviteEvent,
    ):
        """Automatically join invited rooms."""

        room_id = room.room_id

        logger.info(
            "Received invite to room: %s",
            room_id,
        )

        try:
            response = await self.client.join(
                room_id
            )

            if hasattr(
                response,
                "room_id",
            ):
                logger.info(
                    "Joined invited room: %s",
                    room_id,
                )

            else:
                logger.error(
                    "Failed joining %s: %s",
                    room_id,
                    response,
                )

        except Exception as e:
            logger.error(
                "Failed joining invited room %s: %s",
                room_id,
                e,
            )

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    def _spawn_in_room(self, room_id: str, coro):
        """Run coro in the background, serialized with other work in the room."""

        lock = self._room_locks.get(room_id)
        if lock is None:
            lock = self._room_locks[room_id] = asyncio.Lock()

        async def runner():
            async with lock:
                try:
                    await coro
                except Exception as e:
                    logger.error(
                        "Error handling event in %s: %s",
                        room_id,
                        e,
                        exc_info=True,
                    )

        task = asyncio.create_task(runner())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def message_callback(
        self,
        room: MatrixRoom,
        event: RoomMessage,
    ):
        """
        Handle incoming messages.

        matrix-nio decrypts E2EE messages before delivering the
        resulting RoomMessage event to this callback.

        The same callback therefore handles both encrypted and
        unencrypted rooms.
        """

        try:

            # Ignore our own messages.
            if event.sender == self.config.matrix_user_id:
                return

            if not event.body.startswith(
                self.config.command_prefix
            ):
                return

            self._spawn_in_room(
                room.room_id,
                self.command_handler.handle_command(
                    room=room,
                    sender=event.sender,
                    message=event.body,
                    client=self.client,
                ),
            )

        except Exception as e:
            logger.error(
                "Error handling message: %s",
                e,
                exc_info=True,
            )

    async def reaction_callback(
        self,
        room: MatrixRoom,
        event: ReactionEvent,
    ):
        """Handle reaction events."""

        try:

            logger.info(
                "Reaction callback triggered - Sender: %s",
                event.sender,
            )

            if event.sender == self.config.matrix_user_id:
                return

            self._spawn_in_room(
                room.room_id,
                self.command_handler.handle_reaction(
                    room=room,
                    event=event,
                    sender=event.sender,
                    client=self.client,
                ),
            )

        except Exception as e:
            logger.error(
                "Error handling reaction: %s",
                e,
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def close(self):
        """Close resources."""

        await self.lastfm.close()

        if self.discogs:
            await self.discogs.close()

        await self.lyrics.close()

        if self.db:
            await self.db.close()

        if self.client:
            await self.client.close()

    # ------------------------------------------------------------------
    # Main run loop
    # ------------------------------------------------------------------

    async def run(self):
        """Run the bot."""

        await self.setup_client()

        await self.check_homeserver()

        await self.init_db()

        self.command_handler = CommandHandler(
            self.db,
            self.lastfm,
            self.discogs,
            self.spotify,
            self.lyrics,
            self.config,
        )

        logged_in = await self.login()

        if not logged_in:
            logger.error(
                "Matrix login failed; exiting."
            )

            await self.close()

            return False

        await self.join_configured_rooms()

        await self.accept_pending_invites()

        asyncio.create_task(
            self.cache_cleanup_loop()
        )

        logger.info(
            "Starting initial sync..."
        )

        try:

            await self.sync_with_invite_handling()

        finally:

            await self.close()

        return True

    # ------------------------------------------------------------------
    # Cache cleanup
    # ------------------------------------------------------------------

    async def cache_cleanup_loop(self):
        """Periodically clean old cache entries."""

        runs = 0

        while True:

            try:

                await asyncio.sleep(
                    3600
                )

                logger.info(
                    "Running cache cleanup..."
                )

                await self.db.clear_old_cache(
                    max_age_hours=24
                )

                await self.db.clear_old_playcount_cache(
                    max_age_hours=24
                )

                await self.db.clear_old_auth_tokens(
                    max_age_hours=24
                )

                runs += 1

                if runs % 24 == 0:
                    await self.db.optimize()

                logger.info(
                    "Cache cleanup completed"
                )

            except asyncio.CancelledError:
                raise

            except Exception as e:
                logger.error(
                    "Error during cache cleanup: %s",
                    e,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    async def sync_with_invite_handling(self):
        """
        Run the Matrix sync loop.

        The first full-state sync is important for E2EE because it
        populates the device store and room encryption state.

        After the initial sync we automatically trust all known
        devices according to the configured trust policy.
        """

        logger.info(
            "Initial sync - establishing connection..."
        )

        initial_sync = await self.client.sync(
            timeout=30000,
            full_state=True,
        )

        if not isinstance(
            initial_sync,
            SyncResponse,
        ):
            logger.warning(
                "Initial sync failed: %s",
                initial_sync,
            )
            return

        logger.info(
            "Initial sync completed"
        )

        # The first sync populates the device store.
        #
        # This is deliberately done AFTER sync. The matrix-nio
        # documentation notes that the device store is populated
        # through syncing and that devices can then be trusted.
        self.trust_all_known_devices()

        await self.initialize_e2ee()

        # Register callbacks after the initial sync so old events
        # aren't accidentally processed as new bot commands.
        self.client.add_event_callback(
            self.message_callback,
            RoomMessage,
        )

        self.client.add_event_callback(
            self.invite_callback,
            InviteEvent,
        )

        self.client.add_event_callback(
            self.reaction_callback,
            ReactionEvent,
        )

        logger.info(
            "Bot ready - processing messages"
        )

        while True:

            try:

                await self.accept_pending_invites()

                sync_response = await self.client.sync(
                    timeout=10000,
                )

                if not isinstance(
                    sync_response,
                    SyncResponse,
                ):
                    logger.warning(
                        "Sync failed: %s",
                        sync_response,
                    )
                    continue

                # Every sync can reveal new devices.

                if self.config.matrix_trust_all_devices:
                    self.trust_all_known_devices()

            except asyncio.CancelledError:
                raise

            except Exception as e:
                logger.error(
                    "Error in Matrix sync loop: %s",
                    e,
                    exc_info=True,
                )

                # Avoid a tight restart loop if the homeserver
                # temporarily fails.
                await asyncio.sleep(5)
