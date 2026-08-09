"""
Matrix E2EE management for FMatrix.

This module keeps all Matrix encryption-related functionality out of bot.py.

The bot deliberately operates in an "automatic trust" mode by default:
newly discovered Matrix devices are marked as trusted without requiring
interactive verification.

IMPORTANT:
This is NOT equivalent to cryptographically verifying that the device belongs
to the person you expect. It means the bot accepts the device's keys and allows
Matrix-nio to share encryption keys with it. This behavior is intentional for
a fully unattended bot.
"""

import asyncio
import logging
from typing import Optional

from nio import AsyncClient
from nio.events import (
MegolmEvent,
RoomKeyRequest,
RoomKeyRequestCancellation,
ToDeviceEvent,
)
from nio.exceptions import LocalProtocolError

from config import Config

logger = logging.getLogger(**name**)

class MatrixCryptoManager:
"""
Manage Matrix E2EE state and automatic device trust.

```
matrix-nio does the actual Olm/Megolm cryptographic operations. This class
is responsible for making sure that:

- the persistent crypto store is initialized;
- the bot's device keys are uploaded;
- discovered devices are automatically trusted;
- room-key requests from trusted devices are accepted;
- missing room keys can be requested;
- undecryptable events can be retried after keys become available.
"""

def __init__(
    self,
    client: AsyncClient,
    config: Config,
):
    self.client = client
    self.config = config

    self.initialized = False
    self._device_trust_lock = asyncio.Lock()

async def initialize(self) -> None:
    """
    Initialize the E2EE subsystem.

    The persistent store itself is loaded by AsyncClient.load_store().
    At this point the client is expected to already have:

        user_id
        device_id
        access_token

    configured.
    """

    logger.info("Initializing Matrix E2EE")

    try:
        # matrix-nio normally performs this automatically from sync_forever,
        # but our bot uses a custom sync loop, so make sure keys are uploaded
        # before starting normal operation when necessary.
        if self.client.should_upload_keys:
            try:
                response = await self.client.keys_upload()

                logger.info(
                    "Matrix device keys uploaded: %s",
                    response,
                )

            except LocalProtocolError as exc:
                # This is harmless when another sync/upload already handled
                # the keys.
                if "No key upload needed" in str(exc):
                    logger.info(
                        "Matrix device keys are already up to date"
                    )
                else:
                    raise

        self.initialized = True

        logger.info(
            "Matrix E2EE initialized successfully"
        )

    except Exception:
        logger.exception(
            "Failed to initialize Matrix E2EE"
        )
        raise

def trust_device(
    self,
    user_id: str,
    device_id: str,
) -> bool:
    """
    Mark one known device as trusted.

    Returns True if the trust state changed.
    """

    if not self.config.matrix_trust_all_devices:
        return False

    if not self.client.device_store:
        logger.debug(
            "Device store is empty; cannot trust %s/%s",
            user_id,
            device_id,
        )
        return False

    try:
        device = self.client.device_store[user_id][device_id]
    except KeyError:
        logger.debug(
            "Device %s for %s is not currently in the device store",
            device_id,
            user_id,
        )
        return False

    # Never attempt to modify the trust state of our own device.
    if (
        user_id == self.client.user_id
        and device_id == self.client.device_id
    ):
        return False

    changed = self.client.verify_device(device)

    if changed:
        logger.info(
            "Automatically trusted Matrix device %s for %s",
            device_id,
            user_id,
        )

    return changed

def trust_all_devices(
    self,
    user_id: Optional[str] = None,
) -> int:
    """
    Trust all currently known devices.

    If user_id is supplied, only that user's devices are processed.

    Returns the number of devices whose trust state changed.
    """

    if not self.config.matrix_trust_all_devices:
        return 0

    changed = 0

    device_store = self.client.device_store

    if not device_store:
        return 0

    users = (
        [user_id]
        if user_id is not None
        else list(device_store.keys())
    )

    for current_user_id in users:
        try:
            devices = device_store[current_user_id]
        except KeyError:
            continue

        for device_id in list(devices.keys()):
            try:
                if self.trust_device(
                    current_user_id,
                    device_id,
                ):
                    changed += 1
            except Exception:
                logger.exception(
                    "Failed to trust device %s for %s",
                    device_id,
                    current_user_id,
                )

    if changed:
        logger.info(
            "Automatically trusted %d Matrix device(s)",
            changed,
        )

    return changed

async def on_sync(self) -> None:
    """
    Run E2EE maintenance after a successful sync.

    Device information is populated by sync, so this is the appropriate
    point to automatically trust newly discovered devices.
    """

    if not self.initialized:
        return

    async with self._device_trust_lock:
        try:
            self.trust_all_devices()
        except Exception:
            logger.exception(
                "Error while automatically trusting Matrix devices"
            )

async def handle_to_device_event(
    self,
    event: ToDeviceEvent,
) -> None:
    """
    Handle a Matrix to-device event.

    Most cryptographic to-device processing is already performed internally
    by matrix-nio. We only need to deal with events that require explicit
    application handling, such as room-key requests.

    Verification events are intentionally not treated as a manual
    verification flow because this bot is designed to run unattended.
    """

    try:
        if isinstance(event, RoomKeyRequest):
            await self.handle_key_request(event)
            return

        if isinstance(
            event,
            RoomKeyRequestCancellation,
        ):
            logger.debug(
                "Received room-key request cancellation from %s",
                event.sender,
            )
            return

        logger.debug(
            "Received Matrix to-device event: %s",
            type(event).__name__,
        )

    except Exception:
        logger.exception(
            "Error handling Matrix to-device event"
        )

async def handle_key_request(
    self,
    event: RoomKeyRequest,
) -> None:
    """
    Automatically handle a request for a room encryption key.

    matrix-nio normally pauses key sharing when the requesting device is
    untrusted. Since this bot intentionally trusts all devices, we mark the
    requesting device as trusted and continue any pending key-share request.
    """

    if not self.config.matrix_auto_accept_key_requests:
        logger.info(
            "Ignoring room-key request because automatic key requests "
            "are disabled"
        )
        return

    user_id = event.sender
    device_id = event.requesting_device_id

    logger.info(
        "Received room-key request from %s on device %s "
        "for room %s",
        user_id,
        device_id,
        event.room_id,
    )

    if self.config.matrix_trust_all_devices:
        self.trust_device(
            user_id,
            device_id,
        )

    try:
        active_requests = self.client.get_active_key_requests(
            user_id,
            device_id,
        )
    except Exception:
        logger.exception(
            "Failed to obtain active key requests for %s/%s",
            user_id,
            device_id,
        )
        return

    for request in active_requests:
        try:
            continued = self.client.continue_key_share(request)

            logger.info(
                "Continued room-key sharing for %s/%s: %s",
                user_id,
                device_id,
                continued,
            )

        except Exception:
            logger.exception(
                "Failed to continue room-key sharing for %s/%s",
                user_id,
                device_id,
            )

async def handle_megolm_event(
    self,
    event: MegolmEvent,
) -> None:
    """
    Handle an undecrypted Megolm event.

    This does not attempt to implement crypto itself. matrix-nio owns the
    encryption state and key requests.

    If we don't have the session key, ask another device for it. Once the
    key arrives, matrix-nio will be able to decrypt the event.
    """

    try:
        logger.info(
            "Requesting missing room key for room %s "
            "(session %s)",
            event.room_id,
            event.session_id,
        )

        response = await self.client.request_room_key(event)

        logger.debug(
            "Room-key request response: %s",
            response,
        )

    except LocalProtocolError as exc:
        # This commonly means a request for this exact session is already
        # outstanding.
        logger.debug(
            "Could not request room key for %s: %s",
            event.session_id,
            exc,
        )

    except Exception:
        logger.exception(
            "Failed requesting room key for Megolm session %s",
            event.session_id,
        )

async def ensure_room_keys(
    self,
    room_id: str,
) -> None:
    """
    Make sure an encrypted room has a group session available.

    room_send() already performs this work automatically. This helper is
    useful when the bot wants to proactively prepare a room for encrypted
    communication.
    """

    try:
        room = self.client.rooms.get(room_id)

        if room is None:
            logger.warning(
                "Cannot prepare encryption for unknown room %s",
                room_id,
            )
            return

        if not room.encrypted:
            return

        # Trust all currently known devices before sharing the room key.
        if self.config.matrix_trust_all_devices:
            self.trust_all_devices()

        # room_send() normally handles session sharing automatically.
        # Calling share_group_session here is only useful when a session
        # needs to be proactively established.
        if self.client.olm and self.client.olm.should_share_group_session(
            room_id
        ):
            try:
                response = await self.client.share_group_session(
                    room_id,
                    ignore_unverified_devices=False,
                )

                logger.debug(
                    "Prepared encryption session for %s: %s",
                    room_id,
                    response,
                )

            except LocalProtocolError as exc:
                logger.debug(
                    "Room-key sharing was not required for %s: %s",
                    room_id,
                    exc,
                )

    except Exception:
        logger.exception(
            "Failed preparing encryption for room %s",
            room_id,
        )

async def request_missing_key(
    self,
    event: MegolmEvent,
) -> None:
    """Request a missing Megolm room key."""

    await self.handle_megolm_event(event)

async def shutdown(self) -> None:
    """
    Shut down the crypto manager.

    matrix-nio persists the crypto store as part of its normal store
    handling; there is no separate crypto database to close here.
    """

    self.initialized = False

    logger.info(
        "Matrix E2EE manager shut down"
    )

