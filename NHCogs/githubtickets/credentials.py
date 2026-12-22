from __future__ import annotations

import asyncio
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from .github_app import GitHubAppCredentials

_TOKEN_SERVICE = "githubtickets"
_MAX_SECRET_BYTES = 1024 * 1024
_PRIVATE_KEY_PATH = Path("secrets/github-app.pem")
_ORG_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class InvalidGitHubAppCredentials(ValueError):
    def __init__(self, message: str, *, field: str | None = None) -> None:
        self.field = field
        super().__init__(message)


def validate_private_key_pem(raw: str | bytes) -> bytes:
    """Validate and normalize a GitHub App RSA private key in PEM format."""
    if isinstance(raw, str):
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        pem_bytes = normalized.encode("utf-8")
    else:
        pem_bytes = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").strip()
    if not pem_bytes or len(pem_bytes) > _MAX_SECRET_BYTES:
        raise InvalidGitHubAppCredentials(
            "GitHub App private key is invalid", field="private_key"
        )
    try:
        key = serialization.load_pem_private_key(pem_bytes, password=None)
    except Exception:
        raise InvalidGitHubAppCredentials(
            "GitHub App private key is invalid", field="private_key"
        ) from None
    if not isinstance(key, RSAPrivateKey):
        raise InvalidGitHubAppCredentials(
            "GitHub App private key must be an RSA key", field="private_key"
        )
    return pem_bytes


def parse_github_app_credentials(
    *,
    organization: str,
    app_id: str,
    installation_id: str,
    private_key_pem: str,
    client_id: str | None = None,
) -> GitHubAppCredentials:
    org = organization.strip()
    if not org or not _ORG_PATTERN.fullmatch(org) or "--" in org:
        raise InvalidGitHubAppCredentials(
            "GitHub organization name is invalid", field="organization"
        )
    parsed_app_id = _parse_positive_int(app_id, field="app_id")
    parsed_installation_id = _parse_positive_int(
        installation_id, field="installation_id"
    )
    cleaned_client_id = client_id.strip() if isinstance(client_id, str) else None
    if cleaned_client_id == "":
        cleaned_client_id = None
    pem_bytes = validate_private_key_pem(private_key_pem)
    return GitHubAppCredentials(
        organization=org,
        app_id=parsed_app_id,
        installation_id=parsed_installation_id,
        private_key=pem_bytes,
        client_id=cleaned_client_id,
    )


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


async def save_github_app_credentials(
    bot: Any,
    data_path: Path,
    credentials: GitHubAppCredentials,
) -> None:
    set_tokens = getattr(bot, "set_shared_api_tokens", None)
    if not callable(set_tokens):
        raise InvalidGitHubAppCredentials("Shared API token storage is unavailable")
    pem_bytes = await asyncio.to_thread(validate_private_key_pem, credentials.private_key)
    secret_path = data_path / _PRIVATE_KEY_PATH
    previous_pem = await asyncio.to_thread(_read_optional_secret_file, secret_path)
    get_tokens = getattr(bot, "get_shared_api_tokens", None)
    previous_raw = await get_tokens(_TOKEN_SERVICE) if callable(get_tokens) else None
    previous_tokens = (
        {str(k): str(v) for k, v in previous_raw.items() if v is not None}
        if isinstance(previous_raw, Mapping)
        else {}
    )
    await asyncio.to_thread(_write_secret_file, secret_path, pem_bytes)
    try:
        remove_services = getattr(bot, "remove_shared_api_services", None)
        if callable(remove_services):
            await remove_services(_TOKEN_SERVICE)
        tokens: dict[str, str] = {
            "organization": credentials.organization,
            "app_id": str(credentials.app_id),
            "installation_id": str(credentials.installation_id),
        }
        if credentials.client_id:
            tokens["client_id"] = credentials.client_id
        await set_tokens(_TOKEN_SERVICE, **tokens)
    except BaseException:
        await _rollback_credentials(
            secret_path, previous_pem, set_tokens, previous_tokens
        )
        raise


async def _rollback_credentials(
    secret_path: Path,
    previous_pem: bytes | None,
    set_tokens: Any,
    previous_tokens: Mapping[str, str],
) -> None:
    async def _restore() -> None:
        if previous_pem is None:
            await asyncio.to_thread(_delete_secret_file, secret_path)
        else:
            await asyncio.to_thread(_write_secret_file, secret_path, previous_pem)
        if previous_tokens:
            try:
                await set_tokens(_TOKEN_SERVICE, **previous_tokens)
            except Exception:
                pass

    task = asyncio.create_task(_restore())
    while True:
        try:
            await asyncio.shield(task)
            return
        except asyncio.CancelledError:
            if task.done():
                return


async def clear_github_app_credentials(
    bot: Any,
    data_path: Path,
) -> None:
    remove_services = getattr(bot, "remove_shared_api_services", None)
    if callable(remove_services):
        await remove_services(_TOKEN_SERVICE)
    await asyncio.to_thread(_delete_secret_file, data_path / _PRIVATE_KEY_PATH)


def _required_text(values: Mapping[str, object], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidGitHubAppCredentials(
            "GitHub App credentials are incomplete", field=name
        )
    return value.strip()


def _optional_text(values: Mapping[str, object], name: str) -> str | None:
    value = values.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidGitHubAppCredentials(
            "GitHub App credentials are invalid", field=name
        )
    cleaned = value.strip()
    return cleaned or None


def _positive_integer(values: Mapping[str, object], name: str) -> int:
    value = values.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise InvalidGitHubAppCredentials(
            "GitHub App credentials are incomplete", field=name
        )
    return _parse_positive_int(str(value), field=name)


def _parse_positive_int(raw: str, *, field: str) -> int:
    cleaned = raw.strip()
    if not cleaned.isdigit():
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid", field=field)
    parsed = int(cleaned)
    if parsed <= 0:
        raise InvalidGitHubAppCredentials("GitHub App credentials are invalid", field=field)
    return parsed


async def _secret_file(secret_path: Path) -> bytes:
    try:
        secret = await asyncio.to_thread(_read_secret_file, secret_path)
    except (OSError, ValueError):
        raise InvalidGitHubAppCredentials(
            "GitHub App secret file is unavailable", field="private_key"
        ) from None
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


def _write_secret_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".github-app-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content + b"\n")
            handle.flush()
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_optional_secret_file(path: Path) -> bytes | None:
    try:
        return _read_secret_file(path)
    except (OSError, ValueError):
        return None


def _delete_secret_file(path: Path) -> None:
    path.unlink(missing_ok=True)
