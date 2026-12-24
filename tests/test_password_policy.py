"""The password policy for new passwords: minimum length and a refusal list of common passwords."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.models import ChangePasswordRequest, RegisterRequest, ResetConfirmModel
from api.password_policy import MIN_PASSWORD_LENGTH, check_new_password, is_common_password
from tests.conftest import TEST_USER_EMAIL


def test_minimum_length_is_at_least_nist_floor() -> None:
    assert MIN_PASSWORD_LENGTH >= 8


@pytest.mark.parametrize("password", ["password", "PASSWORD", "Password123", "qwertyuiop", "letmein123", "iloveyou1", "Password1!", "1q2w3e4r5t"])
def test_common_passwords_are_refused(password: str) -> None:
    assert is_common_password(password)


def test_an_unusual_passphrase_is_accepted() -> None:
    assert check_new_password("correct horse battery staple") is None


def test_short_password_is_refused() -> None:
    with pytest.raises(ValueError, match="at least"):
        check_new_password("x" * (MIN_PASSWORD_LENGTH - 1))


def test_email_as_password_is_refused() -> None:
    with pytest.raises(ValueError, match="email"):
        check_new_password("someone.special@example.com", "someone.special@example.com")


def test_register_model_refuses_password_password() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(email="a@example.com", password="password")  # noqa: S106
    with pytest.raises(ValidationError):
        RegisterRequest(email="a@example.com", password="password1234")  # noqa: S106 -- common, and long enough
    RegisterRequest(email="a@example.com", password="a perfectly fine passphrase")  # noqa: S106


def test_reset_and_change_models_refuse_common_passwords() -> None:
    with pytest.raises(ValidationError):
        ResetConfirmModel(token="t", new_password="letmein123")  # noqa: S106
    with pytest.raises(ValidationError):
        ChangePasswordRequest(current_password="x", new_password="qwerty" + "uiop12")  # noqa: S106


def test_register_endpoint_rejects_the_evidence_password(test_client: TestClient) -> None:
    """The ship-readiness run registered with 'password' and got 201."""
    response = test_client.post("/api/auth/register", json={"email": TEST_USER_EMAIL, "password": "password"})
    assert response.status_code == 422


def test_register_endpoint_rejects_a_common_password_of_sufficient_length(test_client: TestClient) -> None:
    response = test_client.post("/api/auth/register", json={"email": TEST_USER_EMAIL, "password": "password1234"})
    assert response.status_code == 422
    assert "common" in response.text


def test_the_list_is_plain_data_with_its_provenance() -> None:
    from importlib import resources

    text = resources.files("api").joinpath("data/common_passwords.txt").read_text(encoding="utf-8")
    assert text.startswith("# ")
    assert "first-party" in text
