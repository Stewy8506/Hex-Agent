"""Provider-key E2EE vault: device-to-device transfer over the peer transport.

Provider API keys never touch the backend database, telemetry, support bundles,
or any replicated store. The vault keeps keys in the OS keychain and moves them
between enrolled devices through the authenticated, encrypted peer session.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .team_mesh import DEVICE_ID_PATTERN

KEY_VAULT_PROTOCOL_VERSION = 1
KEY_VAULT_PAYLOAD_KIND = "hex/key-vault/1"
KEY_VAULT_SERVICE = "hex.provider-keyvault"
PROVIDER_ID_RE_MAX = 32
_MAX_VAULT_KEYS = 8
_MAX_VAULT_KEY_CHARS = 8192
_MAX_VAULT_FRAME_BYTES = 256 * 1024

PROVIDER_IDS = (
    "anthropic", "openai", "gemini", "antigravity", "openrouter", "hex_gateway", "custom",
)
PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class KeyVaultError(ValueError):
    """Provider-key vault validation or keychain failure."""


def _require_keychain():
    from harness_core.storage.vault_keychain import KeychainUnavailable
    from harness_core.storage import vault_keychain

    return vault_keychain, KeychainUnavailable


def validate_provider_id(value: Any) -> str:
    if not isinstance(value, str) or not PROVIDER_ID_PATTERN.fullmatch(value):
        raise KeyVaultError("Provider id must be a short lowercase identifier.")
    return value


def validate_provider_key(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise KeyVaultError("Provider credential must be a non-empty string.")
    if len(value) > _MAX_VAULT_KEY_CHARS:
        raise KeyVaultError(
            f"Provider credential must be at most {_MAX_VAULT_KEY_CHARS} characters."
        )
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise KeyVaultError("Provider credential must not contain whitespace or control characters.")
    if value[0] in ("'", '"') and value[-1] == value[0]:
        raise KeyVaultError("Provider credential must not include wrapping quotes.")
    return value


def store_provider_key(provider_id: str, api_key: str) -> None:
    keychain, KeychainUnavailable = _require_keychain()
    validate_provider_id(provider_id)
    validate_provider_key(api_key)
    try:
        keychain.store_secret(KEY_VAULT_SERVICE, provider_id, api_key)
    except KeychainUnavailable as exc:
        raise KeyVaultError("OS keychain is unavailable for provider keys.") from exc


def get_provider_key(provider_id: str) -> str | None:
    keychain, _ = _require_keychain()
    validate_provider_id(provider_id)
    return keychain.get_secret(KEY_VAULT_SERVICE, provider_id)


def delete_provider_key(provider_id: str) -> bool:
    keychain, _ = _require_keychain()
    validate_provider_id(provider_id)
    return keychain.delete_secret(KEY_VAULT_SERVICE, provider_id)


def stored_provider_ids() -> list[str]:
    return [provider_id for provider_id in PROVIDER_IDS if get_provider_key(provider_id)]


def validate_provider_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > _MAX_VAULT_KEYS:
        raise KeyVaultError(
            f"Provider list must contain 1 to {_MAX_VAULT_KEYS} entries."
        )
    return [validate_provider_id(entry) for entry in value]


def export_vault_payload(device_id: str, provider_ids: list[str]) -> dict[str, Any]:
    """Build the E2EE vault payload; missing keys are skipped, never invented."""
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise KeyVaultError("Vault payload requires a valid device id.")
    providers = validate_provider_list(provider_ids)
    keys: dict[str, str] = {}
    for provider_id in providers:
        secret = get_provider_key(provider_id)
        if secret is not None:
            keys[provider_id] = secret
    return {
        "kind": KEY_VAULT_PAYLOAD_KIND,
        "from_device": device_id,
        "keys": keys,
    }


def import_vault_payload(
    payload: Any,
    *,
    from_device: str | None = None,
) -> dict[str, Any]:
    """Validate a received vault payload and store its keys in the OS keychain."""
    if not isinstance(payload, dict) or payload.get("kind") != KEY_VAULT_PAYLOAD_KIND:
        raise KeyVaultError("Vault payload is malformed.")
    sender = payload.get("from_device")
    if not isinstance(sender, str) or not DEVICE_ID_PATTERN.fullmatch(sender):
        raise KeyVaultError("Vault payload has an invalid sender device.")
    if from_device is not None and sender != from_device:
        raise KeyVaultError("Vault payload does not match the authenticated peer.")
    keys = payload.get("keys")
    if not isinstance(keys, dict) or not keys or len(keys) > _MAX_VAULT_KEYS:
        raise KeyVaultError(
            f"Vault payload must carry 1 to {_MAX_VAULT_KEYS} provider keys."
        )
    validated: dict[str, str] = {}
    for provider_id, api_key in keys.items():
        validate_provider_id(provider_id)
        validated[provider_id] = validate_provider_key(api_key)
    imported: list[str] = []
    for provider_id, api_key in validated.items():
        store_provider_key(provider_id, api_key)
        imported.append(provider_id)
    return {"imported": sorted(imported), "from_device": sender}


def build_key_vault_hello(
    device_id: str,
    purpose: str,
    providers: list[str],
) -> dict[str, Any]:
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise KeyVaultError("Key vault hello requires a valid device id.")
    if purpose not in ("push", "pull"):
        raise KeyVaultError("Key vault purpose must be push or pull.")
    return {
        "protocol_version": KEY_VAULT_PROTOCOL_VERSION,
        "type": "key_vault_hello",
        "device_id": device_id,
        "purpose": purpose,
        "providers": validate_provider_list(providers),
    }


def encode_frame(value: dict[str, Any]) -> bytes:
    try:
        encoded = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise KeyVaultError("Key vault frame is not serializable.") from exc
    if len(encoded) > _MAX_VAULT_FRAME_BYTES:
        raise KeyVaultError("Key vault frame exceeds the size limit.")
    return encoded


def decode_frame(raw: bytes | None) -> dict[str, Any]:
    if raw is None or not raw or len(raw) > _MAX_VAULT_FRAME_BYTES:
        raise KeyVaultError("Key vault frame is missing or oversized.")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise KeyVaultError("Key vault frame is not valid JSON.") from exc
    if not isinstance(value, dict):
        raise KeyVaultError("Key vault frame must be a JSON object.")
    return value
