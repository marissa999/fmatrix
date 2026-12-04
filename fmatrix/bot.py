"""
Main Matrix Bot Implementation
"""

import asyncio
import hashlib
import json
import os
import logging
import secrets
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
    MegolmEvent,
    ReactionEvent,
    RoomMessage,
)
from nio.responses import (
    ErrorResponse,
    LoginResponse,
    SyncResponse,
    WhoamiResponse,
)

from bot_commands import CommandHandler
from config import Config
from cross_signing import CrossSigning
from database import Database
from discogs_client import DiscogsClient
from listenbrainz_client import ListenBrainzClient
from lyrics_client import LyricsClient
from musicbrainz_client import MusicBrainzClient
from spotify_client import SpotifyClient


logger = logging.getLogger(__name__)


class FMatrixBot:
    """Matrix bot for ListenBrainz stats and leaderboards."""

    def __init__(self, config_path=None):
        self.config = Config(config_path=config_path)

        self.client: Optional[AsyncClient] = None
        self.db: Optional[Database] = None
        self.command_handler: Optional[CommandHandler] = None

        self.listenbrainz = ListenBrainzClient(
            self.config.listenbrainz_api_url,
            token=self.config.listenbrainz_token,
            user_agent=self.config.user_agent,
        )

        self.musicbrainz = MusicBrainzClient(
            self.config.musicbrainz_api_url,
            user_agent=self.config.user_agent,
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
        # monotonic time before which a failed key upload is not retried
        self._key_upload_retry_at = 0.0
        # set when the server rejects our keys because they already exist
        self._key_conflict = False
        self._key_conflict_reported = False
        self._device_resets = 0
        self._reset_failed = False
        # client the event callbacks were registered on
        self._callbacks_client = None
        # client whose sessions were cross-signed at startup
        self._cross_signed_client = None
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

    # Records the device created by an automatic key reset, so restarts
    # keep using it. Only honoured while MATRIX_DEVICE_ID and
    # MATRIX_ACCESS_TOKEN are unchanged. In access-token mode it also holds
    # the new device's access token, so it is written with mode 0600 (the
    # crypto store next to it is just as sensitive).
    DEVICE_STATE_FILE = "fmatrix_device.json"

    def _device_state_path(self) -> Path:
        return Path(self.config.matrix_store_path) / self.DEVICE_STATE_FILE

    def _configured_token_hash(self) -> Optional[str]:
        token = self.config.matrix_access_token
        if not token:
            return None
        return hashlib.sha256(token.encode()).hexdigest()

    def _load_device_state(self) -> dict:
        """The saved reset device, if it still matches the configuration."""
        try:
            state = json.loads(self._device_state_path().read_text())
        except FileNotFoundError:
            return {}
        except Exception as e:
            logger.warning("Ignoring unreadable device state file: %s", e)
            return {}

        if (
            state.get("configured_device_id") == self.config.matrix_device_id
            and state.get("configured_token_sha256") == self._configured_token_hash()
            and state.get("device_id")
        ):
            return state
        return {}

    def _save_device_state(self, device_id: str, access_token: Optional[str]):
        path = self._device_state_path()
        data = json.dumps({
            "configured_device_id": self.config.matrix_device_id,
            "configured_token_sha256": self._configured_token_hash(),
            "device_id": device_id,
            "access_token": access_token,
        })
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(data)

    def active_device_id(self) -> str:
        """Device to use: a reset device if there is one, else the configured one."""
        return (
            self._load_device_state().get("device_id")
            or self.config.matrix_device_id
        )

    def active_access_token(self) -> Optional[str]:
        """Access token to use: a reset device's token, else the configured one."""
        if not self.config.matrix_access_token:
            return None
        return (
            self._load_device_state().get("access_token")
            or self.config.matrix_access_token
        )

    async def setup_client(self, device_id: Optional[str] = None):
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

        device_id = device_id or self.active_device_id()

        self.client = AsyncClient(
            self.config.matrix_homeserver,
            self.config.matrix_user_id,
            device_id=device_id,
            store_path=str(store_path),
            config=client_config,
            ssl=ssl_context,
        )

        logger.info(
            "Matrix client initialized for %s (device %s)",
            self.config.matrix_user_id,
            device_id,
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
        persistent matrix-nio store. Key upload/query/claim happens in
        crypto_maintenance(), which the sync loop runs on every pass.
        """

        access_token = self.active_access_token()

        if access_token:
            logger.info(
                "Using Matrix access token"
            )

            self.client.user_id = self.config.matrix_user_id
            self.client.access_token = access_token
            expected_device_id = self.client.device_id

            # whoami() also updates client.device_id to the token's device.
            response = await self.client.whoami()

            if not isinstance(
                response,
                WhoamiResponse,
            ):
                logger.error(
                    "Access token validation failed: %s",
                    response,
                )
                return False

            # An access token belongs to exactly one device. Use that
            # device's crypto store, whatever MATRIX_DEVICE_ID says.
            device_id = response.device_id or expected_device_id
            if device_id != expected_device_id:
                logger.warning(
                    "The access token belongs to device %s, not %s; "
                    "using %s",
                    device_id,
                    expected_device_id,
                    device_id,
                )
            self.client.device_id = device_id

            # Must be set before loading the persistent store.
            # load_store() is synchronous.
            self.client.load_store()

            logger.info(
                "Access token verified for %s (device %s)",
                response.user_id,
                device_id,
            )

            return True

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

    async def crypto_maintenance(self):
        """
        Do the E2EE housekeeping that AsyncClient.sync_forever() would do.

        The bot runs its own sync loop with plain client.sync(), which does
        none of this by itself. Without it, the bot never uploads its device
        and one-time keys, so other clients cannot share Megolm room keys
        with it and its messages fail with "no session found".
        """

        if not self.client or not self.client.olm:
            return

        steps = []

        loop_time = asyncio.get_running_loop().time()
        if (
            self.client.should_upload_keys
            and loop_time >= self._key_upload_retry_at
        ):
            steps.append(("upload keys", self.client.keys_upload()))

        if self.client.should_query_keys:
            steps.append(("query keys", self.client.keys_query()))

        if self.client.should_claim_keys:
            steps.append((
                "claim keys",
                self.client.keys_claim(
                    self.client.get_users_for_key_claiming()
                ),
            ))

        for name, coro in steps:
            try:
                response = await coro
            except Exception as e:
                response = e

            if isinstance(response, (ErrorResponse, Exception)):
                # nio reports server errors as ErrorResponse objects;
                # log the server's actual reply (errcode + message).
                logger.warning("E2EE %s failed: %r", name, response)
                if name == "upload keys":
                    # Don't hammer the server on every sync.
                    self._key_upload_retry_at = loop_time + 300
                    message = str(getattr(response, "message", response))
                    if "already exists" in message.lower():
                        self._key_conflict = True
            else:
                logger.debug("E2EE %s: %s", name, response)

        try:
            await self.client.send_to_device_messages()
        except Exception as e:
            logger.warning(
                "Sending to-device messages failed: %s", e
            )

    def _should_reset_device(self) -> bool:
        """Whether the sync loop should stop so the device can be reset."""

        if not self._key_conflict:
            return False

        can_reset = (
            self.config.force_reset_keys
            and self._device_resets == 0
        )

        if can_reset:
            return True

        if not self._key_conflict_reported:
            self._key_conflict_reported = True
            if self._reset_failed:
                hint = (
                    "The automatic reset failed (see the errors above); "
                    "continuing on the old device. Encrypted rooms won't "
                    "work until the device is replaced."
                )
            elif self._device_resets:
                hint = (
                    "A key reset was already done in this run; "
                    "not resetting again."
                )
            elif not self.config.force_reset_keys:
                hint = (
                    "Set FORCE_RESET_KEYS=true to let the bot create a "
                    "fresh device automatically."
                )
            else:
                hint = "Check the earlier errors from the key reset."
            logger.error(
                "The homeserver already has different encryption keys for "
                "device %s, so the bot cannot decrypt messages. %s",
                self.client.device_id,
                hint,
            )

        return False

    async def _request_login_token(self) -> Optional[str]:
        """
        Get a short-lived login token from the current session.

        Uses POST /login/get_token (Matrix v1.7, MSC3882), which lets an
        access token log in a new device. Servers may disable it or demand
        re-authentication; Synapse needs `login_via_existing_session`
        enabled with `require_ui_auth: false` for a password-less bot.
        """

        paths = [
            "/_matrix/client/v1/login/get_token",
            "/_matrix/client/unstable/org.matrix.msc3882/login/token",
        ]
        headers = {"Authorization": f"Bearer {self.client.access_token}"}
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        timeout = aiohttp.ClientTimeout(total=15)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            for path in paths:
                url = self.config.matrix_homeserver.rstrip("/") + path
                try:
                    async with session.post(
                        url, json={}, headers=headers, ssl=ssl_context
                    ) as resp:
                        body = await resp.json(content_type=None)

                        if resp.status == 200 and body.get("login_token"):
                            return body["login_token"]

                        if resp.status in (404, 405) or (
                            body or {}
                        ).get("errcode") == "M_UNRECOGNIZED":
                            continue  # try the unstable endpoint

                        if resp.status == 401 and "flows" in (body or {}):
                            logger.error(
                                "The homeserver requires re-authentication "
                                "to log in a new device with an access "
                                "token. Configure MATRIX_PASSWORD, or "
                                "(Synapse) set login_via_existing_session: "
                                "{enabled: true, require_ui_auth: false}."
                            )
                            return None

                        logger.error(
                            "Requesting a login token failed (%s): %s",
                            resp.status,
                            body,
                        )
                        return None

                except Exception as e:
                    logger.error("Requesting a login token failed: %s", e)
                    return None

        logger.error(
            "The homeserver does not offer login/get_token, so a new "
            "device can't be logged in with the access token alone. On "
            "Synapse this is off by default; enable it with "
            "login_via_existing_session: {enabled: true, "
            "require_ui_auth: false}. Or set MATRIX_PASSWORD."
        )
        return None

    async def reset_device(self) -> bool:
        """
        Replace the bot's device with a fresh one with new keys.

        Used when the homeserver rejects our keys because keys for this
        device already exist (typically after the crypto store was lost).
        Logs in as a new device (with the password, or with a login token
        obtained from the current access token), then logs the old device
        out, which deletes it on the server, and moves its local crypto
        store aside.
        """

        self._device_resets += 1
        old_client = self.client
        old_device_id = old_client.device_id
        store_path = Path(self.config.matrix_store_path)
        token_mode = bool(self.config.matrix_access_token)

        new_device_id = (
            f"{self.config.matrix_device_id}_{secrets.token_hex(3).upper()}"
        )

        logger.warning(
            "FORCE_RESET_KEYS: replacing device %s with new device %s",
            old_device_id,
            new_device_id,
        )

        login_token = None
        if token_mode:
            login_token = await self._request_login_token()
            if not login_token and self.config.matrix_password:
                logger.info(
                    "Falling back to MATRIX_PASSWORD for the new device"
                )
        if not login_token and not self.config.matrix_password:
            logger.error(
                "Automatic key reset is not possible: set MATRIX_PASSWORD, "
                "or replace the device manually (see README, Encryption)."
            )
            return False

        await self.setup_client(device_id=new_device_id)

        if login_token:
            response = await self.client.login(token=login_token)
        else:
            response = await self.client.login(self.config.matrix_password)

        if not isinstance(response, LoginResponse):
            logger.error(
                "Login as new device %s failed: %s", new_device_id, response
            )
            await self.client.close()
            self.client = old_client
            return False

        self.client.device_id = response.device_id
        self._save_device_state(
            response.device_id,
            response.access_token if token_mode else None,
        )

        # Logging out deletes the old device (and its keys) on the server.
        try:
            logout = await old_client.logout()
            logger.info("Logged out old device %s: %s", old_device_id, logout)
        except Exception as e:
            logger.warning(
                "Could not log out old device %s: %s. Remove it manually "
                "from the bot's sessions.",
                old_device_id,
                e,
            )
        await old_client.close()

        # The old crypto store belongs to a dead device. Keep it, renamed,
        # rather than deleting it.
        old_store = store_path / f"{self.config.matrix_user_id}_{old_device_id}.db"
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(old_store) + suffix)
            if path.exists():
                path.rename(Path(str(path) + ".old"))

        self._key_conflict = False
        self._key_conflict_reported = False
        self._key_upload_retry_at = 0.0

        logger.info(
            "Device reset complete; now using device %s", response.device_id
        )
        return True

    async def verify_own_sessions(self):
        """Cross-sign all sessions of the bot account (see cross_signing.py)."""

        if not self.config.matrix_cross_signing or not self.client.olm:
            return

        try:
            await CrossSigning(self.client, self.config).ensure()
        except Exception:
            logger.exception("Verifying the bot's own sessions failed")

    async def megolm_event_callback(
        self,
        room: MatrixRoom,
        event: MegolmEvent,
    ):
        """
        An encrypted message could not be decrypted.

        Messages sent before the bot joined, or encrypted for an old device
        of the bot, can never be decrypted; that is expected. No room key
        request is sent: matrix-nio only sends those to the bot's own
        devices, so the bot would just receive its own request again
        ("Failed to re-share key ... No session found"), and other users'
        clients do not answer key requests from other accounts anyway.
        """

        logger.info(
            "Could not decrypt event %s in %s from %s (session %s)",
            event.event_id,
            room.room_id,
            event.sender,
            event.session_id,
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

        await self.listenbrainz.close()

        await self.musicbrainz.close()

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
            self.listenbrainz,
            self.musicbrainz,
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

            while True:
                result = await self.sync_with_invite_handling()

                if result != "reset":
                    break

                if not await self.reset_device():
                    # Keep running on the old device: unencrypted rooms
                    # still work, and exiting would only cause a restart
                    # loop that tries the same reset again.
                    self._reset_failed = True
                    self._key_conflict_reported = False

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

                self.listenbrainz.purge_cache()

                await self.verify_own_sessions()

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

        # Upload our device keys before the first sync so other
        # clients can start sharing room keys with this device.
        await self.crypto_maintenance()

        if self._should_reset_device():
            return "reset"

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

        await self.crypto_maintenance()

        if self._cross_signed_client is not self.client:
            self._cross_signed_client = self.client
            await self.verify_own_sessions()

        # Register callbacks after the initial sync so old events
        # aren't accidentally processed as new bot commands. This method
        # runs again after a failed device reset: register once per client.
        if self._callbacks_client is not self.client:
            self._callbacks_client = self.client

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

            self.client.add_event_callback(
                self.megolm_event_callback,
                MegolmEvent,
            )

        logger.info(
            "Bot ready - processing messages"
        )

        while True:

            try:

                await self.accept_pending_invites()

                await self.crypto_maintenance()

                if self._should_reset_device():
                    return "reset"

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
