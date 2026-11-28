"""Provider-key E2EE vault: keychain-backed storage and bounded peer transfer."""

from __future__ import annotations

import unittest
from unittest import mock

from harness_core.storage import vault_keychain

from cloud.key_vault import (
    KEY_VAULT_PAYLOAD_KIND,
    KEY_VAULT_SERVICE,
    KeyVaultError,
    build_key_vault_hello,
    decode_frame,
    delete_provider_key,
    encode_frame,
    export_vault_payload,
    get_provider_key,
    import_vault_payload,
    store_provider_key,
    stored_provider_ids,
    validate_provider_id,
    validate_provider_key,
    validate_provider_list,
)


class _Keychain:
    """In-memory stand-in for the OS keychain; mirrors vault_keychain's API."""

    def __init__(self, *, available: bool = True) -> None:
        self.secrets: dict[tuple[str, str], str] = {}
        self.available = available

    def store_secret(self, service: str, account: str, secret: str) -> None:
        if not self.available:
            raise vault_keychain.KeychainUnavailable("test keychain is locked")
        self.secrets[(service, account)] = secret

    def get_secret(self, service: str, account: str) -> str | None:
        return self.secrets.get((service, account))

    def delete_secret(self, service: str, account: str) -> bool:
        return self.secrets.pop((service, account), None) is not None


class KeyVaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.keychain = _Keychain()
        self._patches = [
            mock.patch.object(vault_keychain, "store_secret", self.keychain.store_secret),
            mock.patch.object(vault_keychain, "get_secret", self.keychain.get_secret),
            mock.patch.object(vault_keychain, "delete_secret", self.keychain.delete_secret),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_provider_identifiers_and_keys_are_bounded(self) -> None:
        for provider_id in ("anthropic", "openai", "custom", "ab", "x" * 32):
            self.assertEqual(validate_provider_id(provider_id), provider_id)
        for bad in ("", "Anthropic", "anthropic-key!", "x" * 33, None, 42):
            with self.subTest(bad=bad), self.assertRaises(KeyVaultError):
                validate_provider_id(bad)

        self.assertEqual(validate_provider_key("sk-abc123XYZ_-"), "sk-abc123XYZ_-")
        for bad in ("", None, 42, "a" * 8193, "has space", "tab\tkey",
                    "line\nbreak", "\x01ctrl", "'quoted'", '"quoted"'):
            with self.subTest(bad=bad), self.assertRaises(KeyVaultError):
                validate_provider_key(bad)

        self.assertEqual(
            validate_provider_list(["anthropic", "openai"]),
            ["anthropic", "openai"],
        )
        for bad in ([], None, "anthropic", ["anthropic"] * 9, ["Bad"], [42]):
            with self.subTest(bad=bad), self.assertRaises(KeyVaultError):
                validate_provider_list(bad)

    def test_keys_round_trip_through_the_os_keychain(self) -> None:
        store_provider_key("anthropic", "sk-anthropic-1")
        store_provider_key("openai", "sk-openai-2")
        self.assertEqual(get_provider_key("anthropic"), "sk-anthropic-1")
        self.assertEqual(stored_provider_ids(), ["anthropic", "openai"])
        self.assertIsNone(get_provider_key("gemini"))
        self.assertTrue(delete_provider_key("openai"))
        self.assertFalse(delete_provider_key("openai"))
        self.assertEqual(stored_provider_ids(), ["anthropic"])

        with self.assertRaises(KeyVaultError):
            get_provider_key("Not/AProvider")
        with self.assertRaises(KeyVaultError):
            store_provider_key("anthropic", "bad key with spaces")

    def test_unavailable_keychain_fails_closed(self) -> None:
        self.keychain.available = False
        with self.assertRaises(KeyVaultError):
            store_provider_key("anthropic", "sk-key")
        with self.assertRaises(KeyVaultError):
            import_vault_payload({
                "kind": KEY_VAULT_PAYLOAD_KIND,
                "from_device": "dev_peer",
                "keys": {"anthropic": "sk-key"},
            })

    def test_export_skips_missing_keys_and_never_invents_them(self) -> None:
        store_provider_key("openai", "sk-openai-1")
        payload = export_vault_payload("dev_sender", ["openai", "gemini"])

        self.assertEqual(payload["kind"], KEY_VAULT_PAYLOAD_KIND)
        self.assertEqual(payload["from_device"], "dev_sender")
        self.assertEqual(payload["keys"], {"openai": "sk-openai-1"})
        with self.assertRaises(KeyVaultError):
            export_vault_payload("bad/device", ["openai"])
        with self.assertRaises(KeyVaultError):
            export_vault_payload("dev_sender", [])

    def test_import_validates_sender_kind_and_bounds(self) -> None:
        store_provider_key("anthropic", "sk-old")
        result = import_vault_payload({
            "kind": KEY_VAULT_PAYLOAD_KIND,
            "from_device": "dev_peer1",
            "keys": {"anthropic": "sk-new", "openai": "sk-openai-9"},
        }, from_device="dev_peer1")

        self.assertEqual(result, {"imported": ["anthropic", "openai"], "from_device": "dev_peer1"})
        self.assertEqual(get_provider_key("anthropic"), "sk-new")
        self.assertEqual(get_provider_key("openai"), "sk-openai-9")

        for payload in (
            None,
            {},
            {"kind": "other", "from_device": "dev_peer1", "keys": {"openai": "sk-1"}},
            {"kind": KEY_VAULT_PAYLOAD_KIND, "from_device": "bad/", "keys": {"openai": "sk-1"}},
            {"kind": KEY_VAULT_PAYLOAD_KIND, "from_device": "dev_peer1", "keys": {}},
            {"kind": KEY_VAULT_PAYLOAD_KIND, "from_device": "dev_peer1"},
            {"kind": KEY_VAULT_PAYLOAD_KIND, "from_device": "dev_peer1", "keys": {"Bad": "sk-1"}},
            {"kind": KEY_VAULT_PAYLOAD_KIND, "from_device": "dev_peer1", "keys": {"openai": "bad key"}},
        ):
            with self.subTest(payload=payload), self.assertRaises(KeyVaultError):
                import_vault_payload(payload, from_device="dev_peer1")

        with self.assertRaises(KeyVaultError):
            import_vault_payload({
                "kind": KEY_VAULT_PAYLOAD_KIND,
                "from_device": "dev_other",
                "keys": {"openai": "sk-1"},
            }, from_device="dev_peer1")

        with self.assertRaises(KeyVaultError):
            import_vault_payload({
                "kind": KEY_VAULT_PAYLOAD_KIND,
                "from_device": "dev_peer1",
                "keys": {str(index): "sk-" + "a" * index for index in range(9)},
            })

    def test_hello_frames_round_trip_within_bounds(self) -> None:
        hello = build_key_vault_hello("dev_sender", "push", ["openai"])
        self.assertEqual(hello["protocol_version"], 1)
        self.assertEqual(hello["type"], "key_vault_hello")
        self.assertEqual(hello["purpose"], "push")
        with self.assertRaises(KeyVaultError):
            build_key_vault_hello("dev_sender", "sync", ["openai"])
        with self.assertRaises(KeyVaultError):
            build_key_vault_hello("bad/", "push", ["openai"])
        with self.assertRaises(KeyVaultError):
            build_key_vault_hello("dev_sender", "push", [])

        frame = encode_frame({"hello": hello})
        self.assertEqual(decode_frame(frame), {"hello": hello})
        for bad in (None, b"", b"{not json", b"[1, 2]", b"x" * (256 * 1024 + 1)):
            with self.subTest(bad=bad), self.assertRaises(KeyVaultError):
                decode_frame(bad)
        with self.assertRaises(KeyVaultError):
            encode_frame({"blob": "x" * (256 * 1024 + 1)})
        with self.assertRaises(KeyVaultError):
            encode_frame({"bad": float("nan")})
        payload = decode_frame(encode_frame({"keys": {"openai": "sk-openai-1"}}))
        self.assertEqual(payload, {"keys": {"openai": "sk-openai-1"}})

    def test_service_name_never_leaks_into_provider_accounts(self) -> None:
        store_provider_key("anthropic", "sk-secret-value")
        self.assertIn((KEY_VAULT_SERVICE, "anthropic"), self.keychain.secrets)
        self.assertNotIn((KEY_VAULT_SERVICE, "sk-secret-value"), self.keychain.secrets)


if __name__ == "__main__":
    unittest.main()
