"""The ``password_changed`` marker must outlive every token it revokes, whatever ``JWT_EXPIRE_MINUTES`` is.

Admin tokens last a fixed 30 minutes, so with a shorter user-token lifetime the marker used to expire
first and an admin token issued before the password change passed ``token_revocation_reason`` again.
Fakes only: no live Valkey.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import fakeredis
import pytest

import api.routers.auth as auth_router
from api.admin_auth import ADMIN_TOKEN_EXPIRE_MINUTES, create_admin_token, longest_token_lifetime_seconds
from api.auth import REASON_CREDENTIALS_CHANGED, decode_token, token_revocation_reason
from api.valkey_keys import REVOKED_FALLBACK_TTL_SECONDS, valkey_key


_SECRET = "s" * 32
_USER = "11111111-1111-1111-1111-111111111111"


def test_lifetime_is_the_longest_of_user_admin_and_fallback() -> None:
    assert longest_token_lifetime_seconds(5) == max(ADMIN_TOKEN_EXPIRE_MINUTES * 60, REVOKED_FALLBACK_TTL_SECONDS)
    assert longest_token_lifetime_seconds(24 * 60) == 24 * 60 * 60


@pytest.mark.asyncio
async def test_admin_token_issued_before_password_change_is_rejected_at_minute_29(monkeypatch: pytest.MonkeyPatch) -> None:
    valkey = fakeredis.FakeAsyncValkey(decode_responses=True)
    monkeypatch.setattr(auth_router, "_valkey", valkey)
    monkeypatch.setattr(auth_router, "_config", SimpleNamespace(jwt_expire_minutes=5))

    token, _ = create_admin_token(_USER, "a@example.com", _SECRET)
    payload = decode_token(token, _SECRET)
    time.sleep(1.1)  # the marker is stamped after the token's iat second
    await auth_router._write_password_changed_marker(_USER)

    assert await token_revocation_reason(payload, valkey) == REASON_CREDENTIALS_CHANGED
    assert await valkey.ttl(valkey_key(f"password_changed:{_USER}")) >= ADMIN_TOKEN_EXPIRE_MINUTES * 60 - 1

    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 29 * 60)
    assert payload["exp"] > time.time()  # the token itself is still live at minute 29
    assert await token_revocation_reason(payload, valkey) == REASON_CREDENTIALS_CHANGED
