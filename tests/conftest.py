"""Shared test fixtures and fakes."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from xplogent.providers.base import (
    Message,
    Provider,
    Role,
    StreamEvent,
    StreamKind,
    ToolSpec,
)


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path_factory, monkeypatch):
    """Point every test at a throwaway data dir so nothing touches the real
    install/home (SOUL.md, MEMORY.md, the DB) or triggers legacy migration.

    Tests that set XPLOGENT_HOME or delenv it still override this (later wins)."""
    home = tmp_path_factory.mktemp("xph")
    monkeypatch.setenv("XPLOGENT_HOME", str(home))
    monkeypatch.setattr("xplogent.core.config._migrated", True, raising=False)
    # Tests must not read or write the developer's real keyring (Windows Credential
    # Manager, macOS Keychain, Secret Service): use a backend that always fails.
    try:
        import keyring
        from keyring.backends.fail import Keyring as _NoKeyring

        monkeypatch.setattr(keyring, "get_password", _NoKeyring().get_password)
        monkeypatch.setattr(keyring, "set_password", _NoKeyring().set_password)
    except ImportError:
        pass
    # FastAPI's TestClient sends `Host: testserver`; the API's DNS-rebinding guard only
    # accepts localhost names unless told otherwise.
    monkeypatch.setenv("XPLOGENT_ALLOWED_HOSTS", "testserver")
    # Wrong-key counts live as long as the process: each test starts with none.
    from xplogent.interfaces.api import throttle

    throttle.reset()
    # No gov.uk download from tests: the bundled bank holidays are used.
    monkeypatch.setenv("XPLOGENT_BANK_HOLIDAYS_URL", "")


class ScriptedProvider(Provider):
    """A provider that replays a predetermined list of assistant messages."""

    name = "scripted"

    def __init__(self, replies: list[Message], embeddings: dict[str, list[float]] | None = None):
        super().__init__(model="scripted")
        self._replies = list(replies)
        self._embeddings = embeddings or {}

    async def stream(  # type: ignore[override]
        self, messages: list[Message], tools: list[ToolSpec] | None = None, **kwargs
    ) -> AsyncIterator[StreamEvent]:
        reply = self._replies.pop(0) if self._replies else Message(role=Role.ASSISTANT, content="done")
        if reply.content:
            yield StreamEvent(kind=StreamKind.TOKEN, text=reply.content)
        yield StreamEvent(kind=StreamKind.DONE, message=reply)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            # deterministic tiny embedding based on word overlap buckets
            vec = [0.0] * 8
            for _i, ch in enumerate(t.lower()):
                vec[ord(ch) % 8] += 1.0
            out.append(vec)
        return out


@pytest.fixture
def ed25519():
    """A Telnyx-style Ed25519 key pair: (public key base64, sign(body, ts))."""
    import base64

    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def sign(body: bytes, ts: int):
        return base64.b64encode(priv.sign(f"{ts}|".encode() + body)).decode()

    return base64.b64encode(pub).decode(), sign
