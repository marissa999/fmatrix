"""
Cross-signing for the bot's own devices.

Element and other clients warn "Encrypted by a device not verified by its
owner" when a device is not signed by its account's self-signing key.
matrix-nio has no cross-signing support, so this module does the minimum
itself:

1. create the account's cross-signing keys (master, self-signing,
   user-signing) once, store their private seeds next to the crypto store
   and upload the public keys;
2. sign every device of the bot account with the self-signing key.

Signing all of the bot account's devices is intended: every session of
this account belongs to the bot.
"""

import base64
import json
import logging
import os
import ssl
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import aiohttp
import certifi
# pycryptodome is a hard dependency of matrix-nio. (matrix-nio >= 0.26 uses
# vodozemac instead of python-olm, and vodozemac's Python bindings have no
# standalone Ed25519 signing key.)
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

logger = logging.getLogger(__name__)

STATE_FILE = "fmatrix_cross_signing.json"


def _unpadded_b64(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def _encode_seed(seed: bytes) -> str:
    return _unpadded_b64(seed)


def _decode_seed(seed: str) -> bytes:
    return base64.b64decode(seed + "=" * (-len(seed) % 4))


class Ed25519Signer:
    """Ed25519 key from a 32-byte seed (same scheme as libolm's PkSigning)."""

    def __init__(self, seed: bytes):
        self._key = ECC.construct(curve="Ed25519", seed=seed)
        self.public_key = _unpadded_b64(self._key.public_key().export_key(format="raw"))

    @staticmethod
    def generate_seed() -> bytes:
        return os.urandom(32)

    def sign(self, message: str) -> str:
        signature = eddsa.new(self._key, "rfc8032").sign(message.encode("utf-8"))
        return _unpadded_b64(signature)


def canonical_json(obj: Any) -> str:
    """Matrix canonical JSON (sorted keys, no whitespace, UTF-8)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _signable(obj: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in obj.items() if k not in ("signatures", "unsigned")}


def sign_object(signer, obj: Dict[str, Any]) -> str:
    """Sign a JSON object the Matrix way (without signatures/unsigned)."""
    return signer.sign(canonical_json(_signable(obj)))


def _first_key(key_obj: Optional[Dict[str, Any]]) -> Optional[str]:
    if not key_obj:
        return None
    keys = key_obj.get("keys") or {}
    return next(iter(keys.values()), None)


class CrossSigning:
    """Create cross-signing keys for the bot account and sign its devices."""

    def __init__(self, client, config):
        self.client = client
        self.config = config
        self.state_path = Path(config.matrix_store_path) / STATE_FILE

    # ------------------------------------------------------------------
    # Local key storage (private seeds, mode 0600)
    # ------------------------------------------------------------------

    def _load_seeds(self) -> Optional[Dict[str, str]]:
        try:
            data = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return None
        except Exception as e:
            logger.error("Unreadable cross-signing key file %s: %s", self.state_path, e)
            return None
        if data.get("user_id") != self.client.user_id:
            return None
        return data

    def _save_seeds(self, seeds: Dict[str, str]):
        data = json.dumps({"user_id": self.client.user_id, **seeds})
        fd = os.open(self.state_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(data)

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    async def _request(self, path: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        url = self.config.matrix_homeserver.rstrip("/") + path
        headers = {"Authorization": f"Bearer {self.client.access_token}"}
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.post(url, json=body, headers=headers, ssl=ssl_context) as resp:
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = {}
                return resp.status, data or {}

    # ------------------------------------------------------------------
    # Key creation
    # ------------------------------------------------------------------

    def _build_public_keys(self, seeds: Dict[str, str]) -> Dict[str, Any]:
        user_id = self.client.user_id
        master = self._signer(seeds["master"])
        result = {}
        master_key = {
            "user_id": user_id,
            "usage": ["master"],
            "keys": {f"ed25519:{master.public_key}": master.public_key},
        }
        result["master_key"] = master_key

        for name, usage in (("self_signing", "self_signing_key"), ("user_signing", "user_signing_key")):
            signer = self._signer(seeds[name])
            key = {
                "user_id": user_id,
                "usage": [name],
                "keys": {f"ed25519:{signer.public_key}": signer.public_key},
            }
            key["signatures"] = {
                user_id: {f"ed25519:{master.public_key}": sign_object(master, key)}
            }
            result[usage] = key
        return result

    @staticmethod
    def _signer(seed: str) -> Ed25519Signer:
        return Ed25519Signer(_decode_seed(seed))

    async def _upload_keys(self, public_keys: Dict[str, Any]) -> bool:
        path = "/_matrix/client/v3/keys/device_signing/upload"
        status, data = await self._request(path, public_keys)
        if status == 200:
            return True

        if status == 401 and "flows" in data:
            if not self.config.matrix_password:
                logger.error(
                    "The homeserver wants the bot's password to upload "
                    "cross-signing keys. Set MATRIX_PASSWORD (it is only "
                    "needed for this one-time setup)."
                )
                return False
            body = dict(public_keys)
            body["auth"] = {
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": self.client.user_id},
                "password": self.config.matrix_password,
                "session": data.get("session"),
            }
            status, data = await self._request(path, body)
            if status == 200:
                return True

        logger.error("Uploading cross-signing keys failed (%s): %s", status, data)
        return False

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def ensure(self) -> None:
        """Make sure cross-signing keys exist and all own devices are signed."""
        user_id = self.client.user_id
        status, data = await self._request(
            "/_matrix/client/v3/keys/query", {"device_keys": {user_id: []}}
        )
        if status != 200:
            logger.error("Cross-signing: keys/query failed (%s): %s", status, data)
            return

        server_master = _first_key((data.get("master_keys") or {}).get(user_id))
        server_ssk = _first_key((data.get("self_signing_keys") or {}).get(user_id))
        seeds = self._load_seeds()
        local_master = self._signer(seeds["master"]).public_key if seeds else None

        if server_master and server_master != local_master:
            if not (self.config.force_reset_keys and self.config.matrix_password):
                logger.error(
                    "The bot account already has cross-signing keys that the "
                    "bot does not have, so it cannot verify its sessions. "
                    "Set FORCE_RESET_KEYS=true and MATRIX_PASSWORD to replace "
                    "them (people who verified the bot will see that its "
                    "identity changed)."
                )
                return
            logger.warning("Replacing the bot account's cross-signing keys")
            seeds = None

        if not seeds:
            seeds = {
                name: _encode_seed(Ed25519Signer.generate_seed())
                for name in ("master", "self_signing", "user_signing")
            }
            # Save first: if the upload succeeds, the keys must not be lost.
            self._save_seeds(seeds)

        self_signing = self._signer(seeds["self_signing"])

        if server_master != self._signer(seeds["master"]).public_key or (
            server_ssk != self_signing.public_key
        ):
            public_keys = self._build_public_keys(seeds)
            if not await self._upload_keys(public_keys):
                return
            logger.info("Uploaded cross-signing keys for %s", user_id)

        await self._sign_own_devices(self_signing, data)

    async def _sign_own_devices(self, self_signing, query: Dict[str, Any]) -> None:
        user_id = self.client.user_id
        ssk_id = f"ed25519:{self_signing.public_key}"
        devices = (query.get("device_keys") or {}).get(user_id) or {}

        own_ed25519 = None
        if self.client.olm:
            own_ed25519 = self.client.olm.account.identity_keys.get("ed25519")

        to_upload = {}
        for device_id, device_keys in devices.items():
            if ssk_id in (device_keys.get("signatures") or {}).get(user_id, {}):
                continue  # already signed by the current self-signing key

            if device_id == self.client.device_id and own_ed25519:
                if device_keys.get("keys", {}).get(f"ed25519:{device_id}") != own_ed25519:
                    logger.warning(
                        "Not signing device %s: the server has different keys "
                        "for it than the bot's own store",
                        device_id,
                    )
                    continue

            signed = _signable(device_keys)
            signed["signatures"] = {user_id: {ssk_id: sign_object(self_signing, device_keys)}}
            to_upload[device_id] = signed

        if not to_upload:
            logger.info("Cross-signing: all %d session(s) of %s are verified", len(devices), user_id)
            return

        status, data = await self._request(
            "/_matrix/client/v3/keys/signatures/upload", {user_id: to_upload}
        )
        failures = data.get("failures") or {}
        if status != 200 or failures:
            logger.error("Signing own sessions failed (%s): %s", status, failures or data)
            return

        logger.info(
            "Cross-signing: verified %d session(s) of %s: %s",
            len(to_upload),
            user_id,
            ", ".join(sorted(to_upload)),
        )
