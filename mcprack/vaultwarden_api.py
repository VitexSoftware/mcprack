"""Read-only client for the Vaultwarden (Bitwarden) HTTP API.

The server only ever holds ciphertext, so what the `bw` CLI does locally is
done here: log in with the API key, derive the master key from the master
password, unwrap the account and organization keys and decrypt the Secure
Notes. Nothing is written to disk and nothing decrypted is logged or put
into an exception message.

Writing is deliberately not implemented; mcprack keeps using `bw` for it.

Self-hosted layout only: {server}/identity and {server}/api.
"""

import base64
import hashlib
import hmac
import threading
import time
import uuid

from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand

KDF_PBKDF2 = 0
KDF_ARGON2ID = 1
SECURE_NOTE = 2

# Bitwarden's device type for a Linux CLI client.
_DEVICE_TYPE = 25
_DEVICE_NAME = "mcprack"
# Vaultwarden 1.38 refuses a login without this header; 2026.10.1 is the oldest
# version it accepts for accounts with v2 encryption.
_CLIENT_VERSION = "2026.10.1"
# Renew the access token this long before it expires.
_TOKEN_MARGIN_SECONDS = 60


class ApiError(RuntimeError):
    """Anything that went wrong. The message never carries vault content."""


class NoteSnapshot:
    """Every Secure Note the account can read, decrypted, as of one sync."""

    def __init__(self, notes):
        """`notes` is an iterable of (item id, name, notes text)."""
        self._by_id = {}
        self._by_name = {}
        for item_id, name, text in notes:
            self._by_id[item_id] = text
            self._by_name[name] = (item_id, text)

    def get(self, name, item_id=None):
        """Notes text of the item, by id first, then by exact name; "" if
        there is no such item."""
        if item_id and item_id in self._by_id:
            return self._by_id[item_id]
        return self._by_name.get(name, (None, ""))[1]

    def by_name(self):
        """{item name: (item id, notes text)}"""
        return dict(self._by_name)


# --- crypto -----------------------------------------------------------------


def _field(mapping, name):
    """Case-insensitive lookup: Vaultwarden versions differ between
    `privateKey` and `PrivateKey`."""
    if not isinstance(mapping, dict):
        return None
    if name in mapping:
        return mapping[name]
    wanted = name.lower()
    for key, value in mapping.items():
        if key.lower() == wanted:
            return value
    return None


def _split_key(raw):
    """64 bytes -> (AES key, HMAC key)."""
    if len(raw) != 64:
        raise ApiError("unsupported key length")
    return raw[:32], raw[32:]


def _parse_enc_string(value):
    head, sep, body = (value or "").partition(".")
    if not sep or not head.isdigit():
        raise ApiError("malformed encrypted value")
    try:
        parts = [base64.b64decode(p, validate=True) for p in body.split("|")]
    except ValueError as exc:
        raise ApiError("malformed encrypted value") from exc
    return int(head), parts


def decrypt_symmetric(value, key):
    """Decrypt an EncString of type 2 (AES-256-CBC + HMAC-SHA256). The MAC
    is checked before anything is decrypted."""
    enc_type, parts = _parse_enc_string(value)
    if enc_type != 2 or len(parts) != 3:
        raise ApiError(f"unsupported encryption type {enc_type}")
    iv, data, mac = parts
    enc_key, mac_key = key
    if not hmac.compare_digest(hmac.new(mac_key, iv + data, hashlib.sha256).digest(), mac):
        raise ApiError("message authentication failed")
    try:
        decryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
        unpadder = padding.PKCS7(128).unpadder()
        plain = unpadder.update(decryptor.update(data) + decryptor.finalize())
        return plain + unpadder.finalize()
    except ValueError as exc:
        raise ApiError("decryption failed") from exc


def _decrypt_text(value, key):
    if not value:
        return ""
    try:
        return decrypt_symmetric(value, key).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError("decrypted value is not text") from exc


def _decrypt_rsa(value, private_key):
    """Organization keys: RSA-OAEP, types 3 (SHA-256) and 4 (SHA-1)."""
    enc_type, parts = _parse_enc_string(value)
    digest = {3: hashes.SHA256, 4: hashes.SHA1}.get(enc_type)
    if digest is None:
        raise ApiError(f"unsupported organization key type {enc_type}")
    oaep = rsa_padding.OAEP(
        mgf=rsa_padding.MGF1(algorithm=digest()), algorithm=digest(), label=None
    )
    try:
        return private_key.decrypt(parts[0], oaep)
    except ValueError as exc:
        raise ApiError("could not unwrap an organization key") from exc


def _argon2id(password, salt, iterations, memory_kib, parallelism):
    try:
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    except ImportError:
        pass
    else:
        return Argon2id(
            salt=salt, length=32, iterations=iterations,
            lanes=parallelism, memory_cost=memory_kib,
        ).derive(password)
    try:
        from argon2.low_level import Type, hash_secret_raw
    except ImportError as exc:
        raise ApiError(
            "the account uses Argon2id: install python3-argon2 "
            "(or python3-cryptography >= 44)"
        ) from exc
    return hash_secret_raw(
        password, salt, time_cost=iterations, memory_cost=memory_kib,
        parallelism=parallelism, hash_len=32, type=Type.ID,
    )


def derive_master_key(password, email, kdf, iterations, memory_mib=None, parallelism=None):
    salt = email.strip().lower().encode("utf-8")
    secret = password.encode("utf-8")
    if kdf == KDF_PBKDF2:
        return hashlib.pbkdf2_hmac("sha256", secret, salt, iterations, 32)
    if kdf == KDF_ARGON2ID:
        if not memory_mib or not parallelism:
            raise ApiError("incomplete Argon2id parameters")
        return _argon2id(
            secret, hashlib.sha256(salt).digest(), iterations, memory_mib * 1024, parallelism
        )
    raise ApiError(f"unsupported key derivation function {kdf}")


def stretch_master_key(master_key):
    return tuple(
        HKDFExpand(algorithm=hashes.SHA256(), length=32, info=info).derive(master_key)
        for info in (b"enc", b"mac")
    )


# --- client -----------------------------------------------------------------


class Client:
    """One account on one server. Keeps the access token and the derived key
    in memory, so only the first sync pays for login and key derivation."""

    def __init__(self, server, client_id, client_secret, password, timeout=12.0,
                 transport=None):
        import httpx2  # only Recommends in the Debian package

        self._server = server.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._password = password
        self._http = httpx2.Client(
            timeout=timeout, transport=transport,
            headers={"Bitwarden-Client-Version": _CLIENT_VERSION},
        )
        self._lock = threading.Lock()
        self._token = None
        self._token_expires = 0.0
        # (encrypted account key it was derived for, unwrapped account key)
        self._account_key = None

    def _request(self, method, path, **kwargs):
        import httpx2

        try:
            return self._http.request(method, self._server + path, **kwargs)
        except httpx2.HTTPError as exc:
            raise ApiError(f"{path}: {type(exc).__name__}") from exc

    def _json(self, response, path):
        if response.status_code != 200:
            raise ApiError(f"{path}: HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ApiError(f"{path}: not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(f"{path}: unexpected response")
        return body

    def _login(self):
        path = "/identity/connect/token"
        response = self._request("POST", path, data={
            "grant_type": "client_credentials",
            "scope": "api",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            # Stable, so the server sees one device and not one per process.
            "deviceIdentifier": str(uuid.uuid5(uuid.NAMESPACE_URL, f"mcprack:{self._client_id}")),
            "deviceName": _DEVICE_NAME,
            "deviceType": str(_DEVICE_TYPE),
        })
        body = self._json(response, path)
        token = _field(body, "access_token")
        if not token:
            raise ApiError(f"{path}: no access token")
        lifetime = _field(body, "expires_in") or 0
        self._token = token
        self._token_expires = time.monotonic() + lifetime - _TOKEN_MARGIN_SECONDS

    def _sync(self):
        path = "/api/sync"
        for attempt in (1, 2):
            if not self._token or time.monotonic() >= self._token_expires:
                self._login()
            response = self._request(
                "GET", path, params={"excludeDomains": "true"},
                headers={"Authorization": f"Bearer {self._token}"},
            )
            if response.status_code == 401 and attempt == 1:
                self._token = None
                continue
            return self._json(response, path)

    def _unwrap_account_key(self, profile):
        wrapped = _field(profile, "key")
        if self._account_key and self._account_key[0] == wrapped:
            return self._account_key[1]
        email = _field(profile, "email")
        if not wrapped or not email:
            raise ApiError("sync: profile has no account key")
        path = "/identity/accounts/prelogin"
        params = self._json(self._request("POST", path, json={"email": email}), path)
        master_key = derive_master_key(
            self._password, email,
            _field(params, "kdf"), _field(params, "kdfIterations"),
            _field(params, "kdfMemory"), _field(params, "kdfParallelism"),
        )
        key = _split_key(decrypt_symmetric(wrapped, stretch_master_key(master_key)))
        self._account_key = (wrapped, key)
        return key

    def _organization_keys(self, profile, account_key):
        organizations = _field(profile, "organizations") or []
        if not organizations:
            return {}
        der = decrypt_symmetric(_field(profile, "privateKey"), account_key)
        try:
            private_key = serialization.load_der_private_key(der, password=None)
        except ValueError as exc:
            raise ApiError("could not load the account private key") from exc
        return {
            _field(org, "id"): _split_key(_decrypt_rsa(_field(org, "key"), private_key))
            for org in organizations
            if _field(org, "key")
        }

    def fetch_notes(self):
        """One sync -> NoteSnapshot. Any note that cannot be decrypted fails
        the whole call: silently leaving it out would look like "no
        credentials stored" to the caller."""
        with self._lock:
            body = self._sync()
            profile = _field(body, "profile")
            account_key = self._unwrap_account_key(profile)
            org_keys = self._organization_keys(profile, account_key)
        notes = []
        for item in _field(body, "ciphers") or []:
            if _field(item, "type") != SECURE_NOTE or _field(item, "deletedDate"):
                continue
            org_id = _field(item, "organizationId")
            key = org_keys.get(org_id) if org_id else account_key
            if key is None:
                raise ApiError("an item belongs to an organization without a usable key")
            if _field(item, "key"):
                key = _split_key(decrypt_symmetric(_field(item, "key"), key))
            notes.append((
                _field(item, "id"),
                _decrypt_text(_field(item, "name"), key),
                _decrypt_text(_field(item, "notes"), key),
            ))
        return NoteSnapshot(notes)

    def close(self):
        self._http.close()


_clients = {}
_clients_lock = threading.Lock()


def client_for(server, client_id, client_secret, password, timeout=12.0):
    """The process-wide client for these credentials."""
    fingerprint = hashlib.sha256(
        "\0".join((server, client_id, client_secret, password, str(timeout))).encode("utf-8")
    ).hexdigest()
    with _clients_lock:
        if fingerprint not in _clients:
            _clients[fingerprint] = Client(server, client_id, client_secret, password, timeout)
        return _clients[fingerprint]
