"""Who is using the Studio, when the engine sits behind Cloudflare Access.

Cloudflare Access sends every request with a signed token (header Cf-Access-Jwt-Assertion, RS256). With
NDIM_ACCESS_TEAM_DOMAIN (e.g. still-wave-0ed9.cloudflareaccess.com) and NDIM_ACCESS_AUD (the application's audience
tag) set, the engine checks that token against the team's public keys and takes the signed-in email from it. The
plain Cf-Access-Authenticated-User-Email header is never trusted on its own.

Without those settings there is no identity: everything works as before (one shared space).

The person's chats are then theirs (agent.py: a new chat records its owner; others' chats are not listed or opened).
Chats made before identities existed have no owner and stay visible to everyone.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import os
import re
import threading
import time

import httpx

from . import engine_store as store
from .storage import app_paths

current_email: contextvars.ContextVar[str | None] = contextvars.ContextVar('ndim_user_email', default=None)

_keys: dict[str, tuple[int, int]] = {}
_keys_at = 0.0
_lock = threading.Lock()
KEY_TTL = 3600
LEEWAY = 60
# DER prefix of a SHA-256 DigestInfo (RFC 8017, section 9.2 note 1).
SHA256_PREFIX = bytes.fromhex('3031300d060960864801650304020105000420')


def configured() -> bool:
    return bool(os.getenv('NDIM_ACCESS_TEAM_DOMAIN', '').strip() and os.getenv('NDIM_ACCESS_AUD', '').strip())


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))


def _int(part: str) -> int:
    return int.from_bytes(_b64(part), 'big')


def _load_keys(force=False):
    global _keys, _keys_at
    with _lock:
        if _keys and not force and time.time() - _keys_at < KEY_TTL:
            return _keys
        team = os.getenv('NDIM_ACCESS_TEAM_DOMAIN', '').strip().removeprefix('https://').rstrip('/')
        data = httpx.get(f'https://{team}/cdn-cgi/access/certs', timeout=10).json()
        _keys = {k['kid']: (_int(k['n']), _int(k['e'])) for k in data.get('keys', []) if k.get('kty') == 'RSA'}
        _keys_at = time.time()
        return _keys


def _rs256_ok(signing_input: bytes, signature: bytes, n: int, e: int) -> bool:
    size = (n.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    em = pow(int.from_bytes(signature, 'big'), e, n).to_bytes(size, 'big')
    digest = SHA256_PREFIX + hashlib.sha256(signing_input).digest()
    expected = b'\x00\x01' + b'\xff' * (size - len(digest) - 3) + b'\x00' + digest
    return len(expected) == size and em == expected


def verify(token: str | None) -> str | None:
    """The verified email in a Cloudflare Access token, or None."""
    if not token or not configured() or token.count('.') != 2:
        return None
    try:
        head_b64, body_b64, sig_b64 = token.split('.')
        header = json.loads(_b64(head_b64))
        if header.get('alg') != 'RS256':
            return None
        keys = _load_keys()
        if header.get('kid') not in keys:
            keys = _load_keys(force=True)  # keys rotate
        key = keys.get(header.get('kid'))
        if not key or not _rs256_ok(f'{head_b64}.{body_b64}'.encode(), _b64(sig_b64), *key):
            return None
        claims = json.loads(_b64(body_b64))
        aud = claims.get('aud')
        aud = aud if isinstance(aud, list) else [aud]
        now = time.time()
        if os.getenv('NDIM_ACCESS_AUD', '').strip() not in aud:
            return None
        if claims.get('exp', 0) + LEEWAY < now or claims.get('nbf', 0) - LEEWAY > now:
            return None
        email = str(claims.get('email') or '').strip().lower()
        return email if re.fullmatch(r'[^@\s]+@[^@\s]+', email) else None
    except Exception:  # bad token, bad key, network: no identity
        return None


# ---------------------------------------------------------------- display names (the person can change theirs)
def _profiles_path():
    return app_paths()['data'] / 'profiles.json'


def _profiles() -> dict:
    try:
        return json.loads(_profiles_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def default_name(email: str) -> str:
    local = email.split('@')[0]
    first = re.split(r'[._\-+0-9]', local)[0] or local
    return first[:1].upper() + first[1:]


def profile(email: str) -> dict:
    saved = _profiles().get(email) or {}
    return {'email': email, 'name': saved.get('name') or default_name(email), 'name_set': bool(saved.get('name'))}


def set_name(email: str, name: str) -> dict:
    with _lock:
        data = _profiles()
        data[email] = {**data.get(email, {}), 'name': name, 'updated_at': store.now()}
        store.atomic_write(_profiles_path(), data)
    return profile(email)
