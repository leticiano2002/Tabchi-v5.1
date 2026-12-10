"""
Configuration loading and startup validation for the Tabchi bot.

Every deployment-specific value (bot token, owner ID, Telegram API credentials,
database location, and the database encryption key) is read from environment
variables, optionally supplemented by a local `.env` file. The bot fails fast
with a clear, non-secret error message when a required value is missing or
malformed, so misconfiguration is caught before any Telegram connection is made.

Secrets are never echoed: error messages name the variable and the expected
format, but never the value itself.
"""

import os
import re
import sys
from typing import Optional

from dotenv import load_dotenv

# Load a local .env file when present. Variables already set in the real
# environment keep priority over the file (dotenv does not override them).
load_dotenv()

DATABASE_FILE_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "tabchi_data.db")


def _validate_token(value: str) -> Optional[str]:
    """Check the loose shape of a bot token (`<id>:<secret>`); never validates correctness."""
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", value):
        return "expected the BotFather token format `<numeric_id>:<secret>`."
    return None


def _validate_owner_id(value: str) -> Optional[str]:
    """Check that the owner ID is a numeric Telegram user ID."""
    if not re.fullmatch(r"\d{3,}", value):
        return "expected a numeric Telegram user ID (digits only)."
    return None


def _validate_api_id(value: str) -> Optional[str]:
    """Check that the API ID is a positive integer."""
    if not re.fullmatch(r"\d{1,10}", value):
        return "expected a positive integer (the API ID from my.telegram.org)."
    return None


def _validate_api_hash(value: str) -> Optional[str]:
    """Check that the API hash is a 32-character hex string."""
    if not re.fullmatch(r"[0-9a-fA-F]{32}", value):
        return "expected a 32-character hexadecimal string (the API hash from my.telegram.org)."
    return None


def _validate_db_key(value: str) -> Optional[str]:
    """Check that the encryption key is 64 hex characters (32 bytes) and decodable."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return (
            "expected 64 hexadecimal characters (32 bytes). "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    try:
        bytes.fromhex(value)
    except ValueError:
        return "could not be decoded as hexadecimal."
    return None


def _require_env(name: str, validator, description: str) -> str:
    """Read a required environment variable, validate it, and exit clearly on failure.

    The value itself is never printed, so secrets cannot leak through startup errors.
    """
    raw = os.getenv(name)
    if raw is None or raw == "":
        sys.exit(
            f"❌ Missing required environment variable: {name}\n"
            f"   {description}\n"
            f"   See .env.example for the full list of required variables."
        )
    problem = validator(raw)
    if problem:
        sys.exit(
            f"❌ Invalid value for environment variable: {name}\n"
            f"   {problem}\n"
            f"   Fix the value in your environment or .env file and start the bot again."
        )
    return raw


# --- Required configuration -------------------------------------------------
BOT_TOKEN = _require_env(
    "TABCHI_BOT_TOKEN", _validate_token,
    "The bot token issued by @BotFather.",
)
OWNER_ID = _require_env(
    "TABCHI_OWNER_ID", _validate_owner_id,
    "The numeric Telegram user ID of the bot owner.",
)
API_ID = int(_require_env(
    "TABCHI_API_ID", _validate_api_id,
    "The numeric API ID from my.telegram.org.",
))
API_HASH = _require_env(
    "TABCHI_API_HASH", _validate_api_hash,
    "The 32-character API hash from my.telegram.org.",
)
# 32-byte key (64 hex chars) used to encrypt Telethon session strings at rest.
DB_KEY = bytes.fromhex(_require_env(
    "TABCHI_DB_KEY", _validate_db_key,
    "A 32-byte key used to encrypt stored Telethon session strings.",
))

# --- Optional configuration -------------------------------------------------
# Database file location. Default: <project>/database/tabchi_data.db.
# On Railway, set TABCHI_DB_PATH to the mounted volume path (e.g.
# /data/tabchi_data.db) so the database survives deploys and restarts.
DB_PATH = os.getenv("TABCHI_DB_PATH") or DATABASE_FILE_DEFAULT

# Ensure the database directory exists before the storage layer connects.
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)) or ".", exist_ok=True)
