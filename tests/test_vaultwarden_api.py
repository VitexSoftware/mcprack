"""Native read-only Vaultwarden client and its fallback to the bw CLI."""

import base64
import hashlib
import hmac
import json
import os
from unittest.mock import patch

import httpx2
import pytest
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from mcprack import vaultwarden
from mcprack import vaultwarden_api as api

SERVER = "https://vault.example.org"
EMAIL = "Bot@Example.org"
PASSWORD = "master-password"
ITERATIONS = 1000

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(data):
    return base64.b64encode(data).decode()


def _enc(plain, key):
    if isinstance(plain, str):
        plain = plain.encode()
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(key[0]), modes.CBC(iv)).encryptor()
    data = encryptor.update(padder.update(plain) + padder.finalize()) + encryptor.finalize()
    mac = hmac.new(key[1], iv + data, hashlib.sha256).digest()
    return f"2.{_b64(iv)}|{_b64(data)}|{_b64(mac)}"


def _new_key():
    raw = os.urandom(64)
    return raw, (raw[:32], raw[32:])


class FakeVaultwarden:
    def __init__(self):
        self.requests = []
        self.unauthorized = 0
        account_raw, self.account = _new_key()
        org_raw, org = _new_key()
        item_raw, item = _new_key()
        master = api.derive_master_key(PASSWORD, EMAIL, api.KDF_PBKDF2, ITERATIONS)
        der = _PRIVATE_KEY.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        oaep = rsa_padding.OAEP(
            mgf=rsa_padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None
        )
        self.profile = {
            "email": EMAIL,
            "key": _enc(account_raw, api.stretch_master_key(master)),
            "privateKey": _enc(der, self.account),
            "organizations": [
                {"id": "org", "key": "4." + _b64(_PRIVATE_KEY.public_key().encrypt(org_raw, oaep))}
            ],
        }
        self.ciphers = [
            self.note("1", "personal", "A=1", self.account),
            self.note("2", "shared", "B=2", org, organizationId="org"),
            # Protocol keys are matched regardless of letter case.
            {k.capitalize(): v for k, v in self.note(
                "3", "itemkey", "C=3", item, Key=_enc(item_raw, self.account)).items()},
            self.note("4", "trashed", "D=4", self.account, deletedDate="2026-01-01T00:00:00Z"),
            {"id": "5", "type": 1, "name": "not readable", "notes": "not readable"},
        ]

    @staticmethod
    def note(item_id, name, text, key, **extra):
        return {"id": item_id, "type": 2, "name": _enc(name, key), "notes": _enc(text, key), **extra}

    def handle(self, request):
        path = request.url.path
        self.requests.append(path)
        if path == "/identity/connect/token":
            return httpx2.Response(200, json={"access_token": "t", "expires_in": 7200})
        if path == "/identity/accounts/prelogin":
            assert json.loads(request.content) == {"email": EMAIL}
            return httpx2.Response(200, json={"kdf": 0, "kdfIterations": ITERATIONS})
        if self.unauthorized:
            self.unauthorized -= 1
            return httpx2.Response(401)
        return httpx2.Response(200, json={"profile": self.profile, "ciphers": self.ciphers})

    def client(self, password=PASSWORD):
        return api.Client(
            SERVER, "user.id", "client-secret", password,
            transport=httpx2.MockTransport(self.handle),
        )


@pytest.fixture
def server():
    return FakeVaultwarden()


def test_reads_personal_organization_and_item_key_notes(server):
    snapshot = server.client().fetch_notes()

    assert snapshot.by_name() == {
        "personal": ("1", "A=1"),
        "shared": ("2", "B=2"),
        "itemkey": ("3", "C=3"),
    }


def test_snapshot_prefers_id_then_name():
    snapshot = api.NoteSnapshot([("1", "a", "first"), ("2", "b", "second")])

    assert snapshot.get("a", "2") == "second"
    assert snapshot.get("a", "unknown") == "first"
    assert snapshot.get("missing") == ""


def test_token_and_account_key_are_reused(server):
    client = server.client()
    client.fetch_notes()
    client.fetch_notes()

    assert server.requests.count("/identity/connect/token") == 1
    assert server.requests.count("/identity/accounts/prelogin") == 1
    assert server.requests.count("/api/sync") == 2


def test_every_request_names_the_client_version(server):
    """Vaultwarden 1.38 refuses a login without the header."""
    versions = {}

    def handle(request):
        versions[request.url.path] = request.headers.get("Bitwarden-Client-Version")
        return server.handle(request)

    api.Client(
        SERVER, "user.id", "client-secret", PASSWORD,
        transport=httpx2.MockTransport(handle),
    ).fetch_notes()

    assert versions == dict.fromkeys(
        ("/identity/connect/token", "/api/sync", "/identity/accounts/prelogin"),
        "2026.10.1",
    )


def test_logs_in_again_once_after_401(server):
    server.unauthorized = 1

    assert server.client().fetch_notes().get("personal") == "A=1"
    assert server.requests.count("/identity/connect/token") == 2


def test_persistent_401_fails(server):
    server.unauthorized = 5

    with pytest.raises(api.ApiError, match="HTTP 401"):
        server.client().fetch_notes()


def test_tampered_note_fails_the_whole_read(server):
    notes = server.ciphers[0]["notes"]
    server.ciphers[0]["notes"] = notes[:-6] + ("AAAA" if notes[-6:-2] != "AAAA" else "BBBB") + notes[-2:]

    with pytest.raises(api.ApiError):
        server.client().fetch_notes()


def test_wrong_password_fails_without_leaking_it(server):
    with pytest.raises(api.ApiError) as error:
        server.client(password="not-the-password").fetch_notes()

    assert "not-the-password" not in str(error.value)
    assert "client-secret" not in str(error.value)


def _configure(app, backend):
    app.config.update(
        BW_BACKEND=backend,
        BW_SERVER=SERVER,
        BW_CLIENTID="user.id",
        BW_CLIENTSECRET="client-secret",
        BW_PASSWORD=PASSWORD,
    )


def test_api_backend_does_not_run_bw(app, server):
    with app.app_context():
        _configure(app, "api")
        with patch.object(api, "client_for", return_value=server.client()), \
             patch.object(vaultwarden, "unlock") as unlock:
            with vaultwarden.read_session() as source:
                assert vaultwarden.get_notes(source, "personal") == {"A": "1"}
                assert vaultwarden.list_notes(source)["shared"] == ("2", "B=2")

    unlock.assert_not_called()


@pytest.mark.parametrize("backend,calls_api", [("api", True), ("cli", False)])
def test_bw_is_used_for_cli_backend_and_after_api_failure(app, backend, calls_api):
    with app.app_context():
        _configure(app, backend)
        with patch.object(api, "client_for", side_effect=api.ApiError("/api/sync: HTTP 500")) as client_for, \
             patch.object(vaultwarden, "unlock", return_value="session-token") as unlock, \
             patch.object(vaultwarden, "lock") as lock:
            with vaultwarden.read_session() as source:
                assert source == "session-token"

    assert client_for.called is calls_api
    unlock.assert_called_once()
    lock.assert_called_once()
