"""
Matrix client helpers for FMatrix.

This module provides a small abstraction around matrix-nio's AsyncClient so
commands do not need to know whether a room is encrypted.

For encrypted rooms, matrix-nio's room_send() automatically encrypts the
event using the room's Megolm session. For unencrypted rooms, it sends the
normal m.room.message event.
"""

import logging
from typing import Any, Optional

from nio import AsyncClient, MatrixRoom

from matrix_crypto import MatrixCryptoManager

logger = logging.getLogger(**name**)

class MatrixClient:
"""
High-level Matrix messaging helper.

```
The underlying matrix-nio client remains available through ``client`` for
operations that are not related to sending messages.
"""

def __init__(
    self,
    client: AsyncClient,
    crypto: Optional[MatrixCryptoManager] = None,
):
    self.client = client
    self.crypto = crypto

async def send_text(
    self,
    room: MatrixRoom,
    message: str,
    formatted_body: Optional[str] = None,
) -> Optional[str]:
    """
    Send a text message to a room.

    The same method works for encrypted and unencrypted rooms.
    matrix-nio determines whether encryption is required from the room
    state.

    ``formatted_body`` may contain Matrix HTML formatting.
    """

    content: dict[str, Any] = {
        "msgtype": "m.text",
        "body": message,
    }

    if formatted_body is not None:
        content["format"] = "org.matrix.custom.html"
        content["formatted_body"] = formatted_body

    return await self._room_send(
        room=room,
        message_type="m.room.message",
        content=content,
    )

async def send_html(
    self,
    room: MatrixRoom,
    message: str,
    html: str,
) -> Optional[str]:
    """
    Send a text message with Matrix HTML formatting.
    """

    return await self.send_text(
        room=room,
        message=message,
        formatted_body=html,
    )

async def send_notice(
    self,
    room: MatrixRoom,
    message: str,
    formatted_body: Optional[str] = None,
) -> Optional[str]:
    """
    Send an m.notice event.

    Works in both encrypted and unencrypted rooms.
    """

    content: dict[str, Any] = {
        "msgtype": "m.notice",
        "body": message,
    }

    if formatted_body is not None:
        content["format"] = "org.matrix.custom.html"
        content["formatted_body"] = formatted_body

    return await self._room_send(
        room=room,
        message_type="m.room.message",
        content=content,
    )

async def send_reaction(
    self,
    room: MatrixRoom,
    event_id: str,
    reaction: str,
) -> Optional[str]:
    """
    Send a reaction to an event.

    matrix-nio handles encryption when the room is encrypted.
    """

    content = {
        "m.relates_to": {
            "rel_type": "m.annotation",
            "event_id": event_id,
            "key": reaction,
        }
    }

    return await self._room_send(
        room=room,
        message_type="m.reaction",
        content=content,
    )

async def _room_send(
    self,
    room: MatrixRoom,
    message_type: str,
    content: dict[str, Any],
) -> Optional[str]:
    """
    Internal room_send wrapper.

    Before sending an encrypted message, make sure newly discovered
    devices have been trusted.

    The actual encryption remains entirely inside matrix-nio.
    """

    if room.encrypted and self.crypto is not None:
        await self.crypto.on_sync()
        await self.crypto.ensure_room_keys(room.room_id)

    try:
        response = await self.client.room_send(
            room_id=room.room_id,
            message_type=message_type,
            content=content,
        )

    except Exception as exc:
        logger.error(
            "Failed sending %s to %s: %s",
            message_type,
            room.room_id,
            exc,
            exc_info=True,
        )
        raise

    event_id = getattr(response, "event_id", None)

    if event_id:
        logger.debug(
            "Sent %s to %s as %s",
            message_type,
            room.room_id,
            event_id,
        )

    return event_id

async def ensure_encrypted(
    self,
    room_id: str,
) -> bool:
    """
    Ensure a room is encrypted.

    This does not attempt to change an existing room from encrypted to
    unencrypted or vice versa.

    Returns True if the room is already encrypted or was successfully
    configured as encrypted.
    """

    room = self.client.rooms.get(room_id)

    if room is None:
        logger.warning(
            "Cannot configure encryption for unknown room %s",
            room_id,
        )
        return False

    if room.encrypted:
        if self.crypto is not None:
            await self.crypto.ensure_room_keys(room_id)

        return True

    logger.info(
        "Room %s is not encrypted",
        room_id,
    )

    return False

async def send_to_room_id(
    self,
    room_id: str,
    message: str,
    formatted_body: Optional[str] = None,
) -> Optional[str]:
    """
    Send a text message when only a room ID is available.
    """

    room = self.client.rooms.get(room_id)

    if room is None:
        raise ValueError(
            f"Unknown Matrix room: {room_id}"
        )

    return await self.send_text(
        room=room,
        message=message,
        formatted_body=formatted_body,
    )

def get_room(
    self,
    room_id: str,
) -> Optional[MatrixRoom]:
    """Return a cached Matrix room."""

    return self.client.rooms.get(room_id)

