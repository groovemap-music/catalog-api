"""A malformed Authorization header is a bad credential (401) or anonymous, never a 500."""

import pytest
from fastapi.testclient import TestClient

from api.auth import decode_token


# Non-ASCII in the signature segment: compare_digest raises TypeError on such a str.
_NON_ASCII_BEARER = "Bearer a.b.é".encode("latin-1")

_REQUIRED_AUTH = ["/api/auth/me", "/api/user/app-tokens"]
_OPTIONAL_AUTH = ["/api/search?q=miles", "/api/lookup/barcode/0123456789012", "/api/trends?name=Radiohead&type=artist"]


def test_decode_token_rejects_non_ascii_signature_as_value_error() -> None:
    with pytest.raises(ValueError, match="Invalid token signature"):
        decode_token("a.b.é", "secret")


@pytest.mark.parametrize("path", _REQUIRED_AUTH)
def test_required_auth_routes_answer_401(test_client: TestClient, path: str) -> None:
    response = test_client.get(path, headers={"Authorization": _NON_ASCII_BEARER})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("path", _OPTIONAL_AUTH)
def test_optional_auth_routes_treat_it_as_anonymous(test_client: TestClient, path: str) -> None:
    anonymous = test_client.get(path)
    malformed = test_client.get(path, headers={"Authorization": _NON_ASCII_BEARER})
    assert malformed.status_code == anonymous.status_code
    assert malformed.status_code != 401


@pytest.mark.asyncio
async def test_get_optional_user_is_anonymous_for_a_malformed_bearer() -> None:
    from fastapi.security import HTTPAuthorizationCredentials

    import api.dependencies as dependencies

    original = dependencies._jwt_secret
    dependencies._jwt_secret = "secret"
    try:
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="a.b.é")
        assert await dependencies.get_optional_user(credentials) is None
    finally:
        dependencies._jwt_secret = original
