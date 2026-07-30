"""
Main Matrix Bot Implementation
"""

from pathlib import Path

import asyncio
import logging
import ssl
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
        if self.config.spotify_client_id and self.config.spotify_client_secret:
            self.spotify = SpotifyClient(
                self.config.spotify_client_id,
                self.config.spotify_client_secret,
            )

        self.lyrics = LyricsClient()
        self.command_handler: Optional[CommandHandler] = None

    async def init_db(self):
        """Initialize the database."""
        self.db = Database(self.config.db_path)
        await self.db.init()
        logger.info("Database initialized")

    async def setup_client(self):
        """Set up Matrix client with persistent E2EE store."""

        Path(self.config.matrix_store_path).mkdir(
            parents=True,
            exist_ok=True,
        )

        client_config = AsyncClientConfig(
            request_timeout=120,
            max_timeouts=10,
        )

        ssl_context = ssl.create_default_context(
            cafile=certifi.where()
        )

        self.client = AsyncClient(
            self.config.matrix_homeserver,
            self.config.matrix_user_id,
            device_id=self.config.matrix_device_id,
            store_path=self.config.matrix_store_path,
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

    async def login(self):
        """
        Authenticate with Matrix.

        Prefer an existing access token.
        Fall back to password login if no token exists.
        """

        access_token = self.config.matrix_access_token

        if access_token:
            logger.info("Using Matrix access token")

            # Required before load_store()
            self.client.user_id = self.config.matrix_user_id
            self.client.device_id = self.config.matrix_device_id

            self.client.load_store()

            self.client.access_token = access_token

            response = await self.client.whoami()

            if isinstance(response, WhoamiResponse):
                logger.info(
                    "Access token verified for %s",
                    response.user_id,
                )

                await self.initialize_e2ee()
                return True

            logger.error(
                "Access token validation failed: %s",
                response,
            )

            return False

            
        if access_token:
            logger.info(
                "Using Matrix access token"
            )

            self.client.access_token = access_token
            self.client.user_id = (
                self.config.matrix_user_id
            )

            response = await self.client.whoami()

            if isinstance(response, WhoamiResponse):
                logger.info(
                    "Access token verified for %s",
                    response.user_id,
                )

                await self.initialize_e2ee()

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

        if isinstance(response, LoginResponse):

            logger.info(
                "Logged in successfully. Device ID: %s",
                response.device_id,
            )

            await self.initialize_e2ee()

            return True

        logger.error(
            "Login failed: %s",
            response,
        )

        return False

    
    async def initialize_e2ee(self):
        """
        Initialize Matrix encryption.

        nio handles key management internally. We only ensure
        that pending keys are uploaded if needed.
        """

        logger.info(
            "Initializing Matrix E2EE"
        )

        try:
            response = await self.client.keys_upload()

            logger.info(
                "Device keys uploaded: %s",
                response,
            )

        except Exception as e:
            if "No key upload needed" in str(e):
                logger.info(
                    "No device keys need uploading"
                )
                return

            logger.error(
                "E2EE initialization failed: %s",
                e,
                exc_info=True,
            )
            raise    

    async def join_configured_rooms(self):
        """Join pre-configured rooms."""

        if not self.config.auto_join_rooms:

            logger.warning(
                "No rooms configured in AUTO_JOIN_ROOMS"
            )

            return

        for room in self.config.auto_join_rooms:

            try:

                response = await self.client.join(room)

                if hasattr(response, "room_id"):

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
        Accept pending invites.

        Encrypted rooms will be handled automatically by nio
        after joining.
        """

        for room_id in list(
            self.client.invited_rooms
        ):

            try:

                response = await self.client.join(
                    room_id
                )

                if hasattr(response, "room_id"):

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
        """
        Automatically join invited rooms.
        """

        room_id = room.room_id

        logger.info(
            "Received invite to room: %s",
            room_id,
        )

        try:

            response = await self.client.join(
                room_id
            )

            if hasattr(response, "room_id"):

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

    async def message_callback(
        self,
        room: MatrixRoom,
        event: RoomMessage,
    ):
        """
        Handle incoming messages.

        matrix-nio decrypts encrypted room messages before
        delivering them here, so this works for both:
        - m.room.message
        - m.room.encrypted -> decrypted m.room.message
        """

        try:

            # Ignore our own messages
            if event.sender == self.config.matrix_user_id:
                return

            if not event.body.startswith(
                self.config.command_prefix
            ):
                return

            await self.command_handler.handle_command(
                room=room,
                sender=event.sender,
                message=event.body,
                client=self.client,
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

            await self.command_handler.handle_reaction(
                room=room,
                event=event,
                sender=event.sender,
                client=self.client,
            )

        except Exception as e:

            logger.error(
                "Error handling reaction: %s",
                e,
                exc_info=True,
            )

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
            "Starting sync loop..."
        )

        try:

            await self.sync_with_invite_handling()

        finally:

            await self.close()

        return True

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

    async def sync_with_invite_handling(self):
        """
        Sync loop.

        Encryption handling is performed by matrix-nio.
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

        # Message callbacks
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
