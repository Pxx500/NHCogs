from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .github_app import GitHubAppCredentials

_TOKEN_SERVICE = "githubtickets"
_MAX_SECRET_BYTES = 1024 * 1024
_PRIVATE_KEY_PATH = Path("secrets/github-app.pem")


class InvalidGitHubAppCredentials(ValueError):
    pass


async def load_github_app_credentials(
    bot: Any,
    data_path: Path,
) -> GitHubAppCredentials | None:
    get_tokens = getattr(bot, "get_shared_api_tokens", None)
    if not callable(get_tokens):
        return None
    raw = await get_tokens(_TOKEN_SERVICE)
    if not raw:
        return None
    if not isinstance(raw, Mapping):
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid")
    organization = _required_text(raw, "organization")
    app_id = _positive_integer(raw, "app_id")
    installation_id = _positive_integer(raw, "installation_id")
    client_id = _optional_text(raw, "client_id")
    private_key = await _secret_file(data_path / _PRIVATE_KEY_PATH)
    return GitHubAppCredentials(
        organization=organization,
        app_id=app_id,
        installation_id=installation_id,
        private_key=private_key,
        client_id=client_id,
    )


def _required_text(values: Mapping[str, object], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidGitHubAppCredentials("GitHub App credentials are incomplete")
    return value.strip()


def _optional_text(values: Mapping[str, object], name: str) -> str | None:
    value = values.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid")
    cleaned = value.strip()
    return cleaned or None


def _positive_integer(values: Mapping[str, object], name: str) -> int:
    value = values.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise InvalidGitHubAppCredentials("GitHub App credentials are incomplete")
    try:
        parsed = int(value)
    except ValueError:
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid") from None
    if parsed <= 0:
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid")
    return parsed


async def _secret_file(secret_path: Path) -> bytes:
    try:
        secret = await asyncio.to_thread(_read_secret_file, secret_path)
    except (OSError, ValueError):
        raise InvalidGitHubAppCredentials("GitHub App secret file is unavailable") from None
    return secret


def _read_secret_file(path: Path) -> bytes:
    if path.stat().st_size > _MAX_SECRET_BYTES:
        raise ValueError("secret file is too large")
    value = path.read_bytes()
    if len(value) > _MAX_SECRET_BYTES:
        raise ValueError("secret file is too large")
    value = value.strip()
    if not value:
        raise ValueError("secret file is empty")
    return value
