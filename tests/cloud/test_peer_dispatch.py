"""First-frame protocol dispatch must preserve each protocol session."""

from __future__ import annotations

import unittest

from cloud.peer_dispatch import PeerDispatchError, dispatch_peer_session, read_hello


class _Session:
    def __init__(self, frames: list[bytes | None]) -> None:
        self.frames = list(frames)
        self.remote_device_id = "dev_peer"

    async def receive(self) -> bytes | None:
        return self.frames.pop(0) if self.frames else None


class PeerDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_team_hello_is_replayed_without_losing_following_frame(self) -> None:
        import json

        hello = json.dumps({
            "protocol_version": 1, "type": "team_hello", "device_id": "dev_peer",
            "role": "coordinator", "project_session_id": "proj_team",
            "host_epoch": 1, "committed_turn_seq": 0, "applied_turn_seq": 0,
        }).encode()
        session = _Session([hello, b"next"])
        received = []

        async def teams(session_id, replay, peer):
            received.append((session_id, await replay.receive(), await replay.receive()))
            return "team"

        result = await dispatch_peer_session(session, object(), None, teams)
        self.assertEqual(result, "team")
        self.assertEqual(received, [("proj_team", hello, b"next")])

    async def test_sync_hello_routes_to_personal_sync(self) -> None:
        import json

        hello = json.dumps({
            "protocol_version": 1, "type": "sync_hello", "device_id": "dev_peer",
            "workspace_id": "proj_personal", "capabilities": [],
        }).encode()
        session = _Session([hello])

        async def sync(replay, peer):
            return (await replay.receive(), replay.remote_device_id)

        result = await dispatch_peer_session(session, object(), sync, None)
        self.assertEqual(result, (hello, "dev_peer"))

    async def test_unknown_and_duplicate_hellos_are_rejected(self) -> None:
        with self.assertRaises(PeerDispatchError):
            read_hello(b'{"protocol_version":1,"type":"unknown"}')
        with self.assertRaises(PeerDispatchError):
            read_hello(b'{"protocol_version":1,"protocol_version":1,"type":"sync_hello",'
                       b'"device_id":"d","workspace_id":"w","capabilities":[]}')

    async def test_key_vault_hello_routes_to_vault_handler_with_replay(self) -> None:
        import json

        hello = json.dumps({
            "protocol_version": 1, "type": "key_vault_hello", "device_id": "dev_peer",
            "purpose": "push", "providers": ["anthropic", "openai"],
        }).encode()
        session = _Session([hello, b"payload-frame"])
        received = []

        async def vault(replay, peer, parsed):
            replayed, following = await replay.receive(), await replay.receive()
            received.append((parsed["purpose"], replayed, following))
            return "vault"

        result = await dispatch_peer_session(
            session, object(), None, None, vault_handler=vault
        )

        self.assertEqual(result, "vault")
        self.assertEqual(received, [("push", hello, b"payload-frame")])

    async def test_key_vault_hello_validation_and_missing_handler(self) -> None:
        import json

        def hello(**overrides):
            value = {
                "protocol_version": 1, "type": "key_vault_hello",
                "device_id": "dev_peer", "purpose": "pull",
                "providers": ["anthropic"],
            }
            value.update(overrides)
            return json.dumps(value).encode()

        parsed_type, parsed = read_hello(hello())
        self.assertEqual(parsed_type, "key_vault_hello")
        self.assertEqual(parsed["purpose"], "pull")

        for bad in (
            hello(purpose="sync"),
            hello(providers=[]),
            hello(providers=[""]),
            hello(providers=[42]),
            hello(providers=["a"] * 9),
            hello(device_id="dev_peer", extra="field"),
            b'{"protocol_version":1,"type":"key_vault_hello","device_id":"dev_peer",'
            b'"purpose":"push"}',
        ):
            with self.subTest(bad=bad), self.assertRaises(PeerDispatchError):
                read_hello(bad)

        with self.assertRaises(PeerDispatchError):
            await dispatch_peer_session(_Session([hello()]), object(), None, None)


if __name__ == "__main__":
    unittest.main()
