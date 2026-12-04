"""
Configuration management for the bot.
Reads from environment variables; an optional .env-format config file
(see .env.example) can override env vars. Config file path can be set via
CONFIG_FILE or the --config command line argument.
"""

import os
from pathlib import Path


def _load_env_file(path: Path) -> dict[str, str]:
    """Parse a .env-style file (KEY=VALUE per line). Returns dict of key -> value."""
    result = {}
    if not path.exists():
        return result
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if key:
                result[key] = value
    return result


def _get(key: str, file_config: dict[str, str], default: str | None = None) -> str | None:
    """Get config value: file overrides env, then default."""
    if key in file_config and file_config[key] != "":
        return file_config[key]
    return os.getenv(key, default)


class Config:
    """Bot configuration."""

    def __init__(self, config_path: Path | str | None = None):
        path = None
        if config_path is not None:
            path = Path(config_path)
        elif os.getenv("CONFIG_FILE"):
            path = Path(os.getenv("CONFIG_FILE"))
        file_config = _load_env_file(path) if path else {}

        # Set SSL_CERT_FILE from config file if present (for SSL connections to work)
        if "SSL_CERT_FILE" in file_config and file_config["SSL_CERT_FILE"]:
            os.environ["SSL_CERT_FILE"] = file_config["SSL_CERT_FILE"]

        # Matrix Configuration
        self.matrix_homeserver = _get(
            "MATRIX_HOMESERVER",
            file_config,
            "https://matrix.org",
        )

        self.matrix_user_id = _get(
            "MATRIX_USER_ID",
            file_config,
            "@fmbot:matrix.org",
        )

        self.matrix_password = _get(
            "MATRIX_PASSWORD",
            file_config,
        )

        self.matrix_access_token = _get(
            "MATRIX_ACCESS_TOKEN",
            file_config,
        )

        self.matrix_device_id = _get(
            "MATRIX_DEVICE_ID",
            file_config,
            "FMBOT001",
        )

        # Matrix E2EE configuration
        self.matrix_store_path = _get(
            "MATRIX_STORE_PATH",
            file_config,
            "/data/matrix-store",
        )

        self.matrix_trust_all_devices = (
            (_get(
                "MATRIX_TRUST_ALL_DEVICES",
                file_config,
                "true",
            )).lower() == "true"
        )

        self.matrix_auto_verify = (
            (_get(
                "MATRIX_AUTO_VERIFY",
                file_config,
                "true",
            )).lower() == "true"
        )

        self.matrix_auto_accept_key_requests = (
            (_get(
                "MATRIX_AUTO_ACCEPT_KEY_REQUESTS",
                file_config,
                "true",
            )).lower() == "true"
        )

        # If the homeserver rejects the bot's encryption keys because keys
        # for its device already exist (e.g. the crypto store was lost),
        # create a fresh device automatically. Needs MATRIX_PASSWORD.
        self.force_reset_keys = (
            (_get(
                "FORCE_RESET_KEYS",
                file_config,
                "false",
            )).lower() == "true"
        )

        # Sign the bot's own sessions with cross-signing keys, so clients
        # don't warn "Encrypted by a device not verified by its owner".
        self.matrix_cross_signing = (
            (_get(
                "MATRIX_CROSS_SIGNING",
                file_config,
                "true",
            )).lower() == "true"
        )

        self.matrix_encrypt_dms = (
            (_get(
                "MATRIX_ENCRYPT_DMS",
                file_config,
                "true",
            )).lower() == "true"
        )

        # ListenBrainz / MusicBrainz Configuration (no credentials required)
        self.listenbrainz_api_url = _get(
            "LISTENBRAINZ_API_URL", file_config, "https://api.listenbrainz.org"
        )
        # Optional bot token; only raises ListenBrainz rate limits.
        self.listenbrainz_token = _get("LISTENBRAINZ_TOKEN", file_config)
        self.musicbrainz_api_url = _get(
            "MUSICBRAINZ_API_URL", file_config, "https://musicbrainz.org/ws/2"
        )
        # MusicBrainz asks clients to identify themselves with a contact.
        self.user_agent = _get(
            "USER_AGENT",
            file_config,
            "fmatrix/0.2.0 ( https://github.com/marissa999/fmatrix )",
        )

        # Discogs Configuration
        self.discogs_user_token = _get("DISCOGS_USER_TOKEN", file_config)

        # Spotify Configuration
        self.spotify_client_id = _get("SPOTIFY_CLIENT_ID", file_config)
        self.spotify_client_secret = _get("SPOTIFY_CLIENT_SECRET", file_config)

        # Bot Configuration
        self.command_prefix = _get("COMMAND_PREFIX", file_config, "!")
        self.log_level = _get("LOG_LEVEL", file_config, "INFO")
        self.chart_font_path = _get("CHART_FONT_PATH", file_config)

        # Room Configuration - comma-separated list of room IDs or aliases to join
        rooms_str = _get("AUTO_JOIN_ROOMS", file_config) or ""
        self.auto_join_rooms = [room.strip()
                                for room in rooms_str.split(",") if room.strip()]

        # Database Configuration
        data_dir = Path(_get("DATA_DIR", file_config, "./data"))
        data_dir.mkdir(exist_ok=True)
        self.db_path = str(data_dir / "fmatrix.db")

        # Validate required configuration
        if (not self.matrix_password and not self.matrix_access_token):
            raise ValueError(
                "Either MATRIX_PASSWORD or MATRIX_ACCESS_TOKEN must be configured.")
