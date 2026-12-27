"""Tests for api/auth.py — shared JWT and OAuth encryption utilities."""

import base64
import os
from typing import Any
from unittest.mock import AsyncMock

import pytest


class TestB64UrlEncode:
    """Tests for b64url_encode."""

    def test_encode_no_padding(self) -> None:
        from api.auth import b64url_encode

        result = b64url_encode(b"test")
        assert "=" not in result

    def test_encode_urlsafe_chars(self) -> None:
        from api.auth import b64url_encode

        result = b64url_encode(bytes(range(256)))
        assert "+" not in result
        assert "/" not in result

    def test_encode_decode_roundtrip(self) -> None:
        from api.auth import b64url_decode, b64url_encode

        data = b"hello world \x00\xff"
        assert b64url_decode(b64url_encode(data)) == data


class TestEncryptOauthToken:
    """Tests for encrypt_oauth_token."""

    def test_encrypt_returns_string(self) -> None:
        from cryptography.fernet import Fernet

        from api.auth import encrypt_oauth_token

        key = Fernet.generate_key().decode("ascii")
        result = encrypt_oauth_token("my-token", key)
        assert isinstance(result, str)
        assert result != "my-token"

    def test_encrypt_roundtrip(self) -> None:
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, encrypt_oauth_token

        key = Fernet.generate_key().decode("ascii")
        encrypted = encrypt_oauth_token("secret-token", key)
        assert decrypt_oauth_token(encrypted, key) == "secret-token"

    def test_encrypt_different_each_time(self) -> None:
        """Fernet uses a random IV so each encryption is unique."""
        from cryptography.fernet import Fernet

        from api.auth import encrypt_oauth_token

        key = Fernet.generate_key().decode("ascii")
        assert encrypt_oauth_token("tok", key) != encrypt_oauth_token("tok", key)


class TestDecryptOauthToken:
    """Tests for decrypt_oauth_token."""

    def test_no_key_returns_plaintext(self) -> None:
        from api.auth import decrypt_oauth_token

        assert decrypt_oauth_token("plaintext-token", None) == "plaintext-token"

    def test_decrypt_valid_token(self) -> None:
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, encrypt_oauth_token

        key = Fernet.generate_key().decode("ascii")
        encrypted = encrypt_oauth_token("my-secret", key)
        assert decrypt_oauth_token(encrypted, key) == "my-secret"

    def test_damaged_encrypted_token_raises(self) -> None:
        """A value shaped like a Fernet token that does not decrypt raises ValueError."""
        import pytest
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, encrypt_oauth_token

        key = Fernet.generate_key().decode("ascii")
        damaged = encrypt_oauth_token("secret-token", key)[:-8] + "AAAAAAAA"
        with pytest.raises(ValueError, match="Failed to decrypt OAuth token"):
            decrypt_oauth_token(damaged, key)

    def test_clear_value_is_returned_with_or_without_a_key(self) -> None:
        """A value stored before a key was set is told from ciphertext by its shape, and keeps working."""
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, is_encrypted_token

        key = Fernet.generate_key().decode("ascii")
        assert not is_encrypted_token("AbCdEf0123456789AbCdEf0123456789AbCdEf01")
        assert decrypt_oauth_token("AbCdEf0123456789AbCdEf0123456789AbCdEf01", key) == "AbCdEf0123456789AbCdEf0123456789AbCdEf01"
        assert decrypt_oauth_token("AbCdEf0123456789AbCdEf0123456789AbCdEf01", None) == "AbCdEf0123456789AbCdEf0123456789AbCdEf01"

    def test_encrypted_value_without_a_key_raises(self) -> None:
        """Ciphertext is never handed to a caller as if it were the token."""
        import pytest
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, encrypt_oauth_token, is_encrypted_token

        encrypted = encrypt_oauth_token("t", Fernet.generate_key().decode("ascii"))
        assert is_encrypted_token(encrypted)
        with pytest.raises(ValueError, match="ENCRYPTION_MASTER_KEY"):
            decrypt_oauth_token(encrypted, None)

    def test_master_key_must_be_32_bytes_of_base64(self) -> None:
        import base64

        import pytest

        from api.auth import decode_master_key

        assert len(decode_master_key(base64.urlsafe_b64encode(b"k" * 32).decode())) == 32
        for bad in ("", "not base64!", base64.urlsafe_b64encode(b"k" * 16).decode(), base64.urlsafe_b64encode(b"k" * 33).decode()):
            with pytest.raises(ValueError, match="32 bytes") as caught:
                decode_master_key(bad)
            assert bad not in str(caught.value) or bad == ""

    def test_wrong_key_raises(self) -> None:
        """Wrong key → raises ValueError rather than silently returning garbage."""
        import pytest
        from cryptography.fernet import Fernet

        from api.auth import decrypt_oauth_token, encrypt_oauth_token

        key1 = Fernet.generate_key().decode("ascii")
        key2 = Fernet.generate_key().decode("ascii")
        encrypted = encrypt_oauth_token("secret", key1)
        with pytest.raises(ValueError, match="Failed to decrypt OAuth token"):
            decrypt_oauth_token(encrypted, key2)


class TestHkdfKeyDerivation:
    """Tests for derive_encryption_key, get_oauth_encryption_key, get_totp_encryption_key."""

    def _make_master_key(self) -> str:
        """Generate a random 32-byte master key encoded as urlsafe base64."""
        return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")

    def test_derive_key_returns_valid_fernet_key(self) -> None:
        """Derived key must be accepted by Fernet without error."""
        from cryptography.fernet import Fernet

        from api.auth import derive_encryption_key

        master_key = self._make_master_key()
        derived = derive_encryption_key(master_key, b"test-purpose")
        # Fernet expects a 32-byte url-safe base64 key (44 chars with padding)
        cipher = Fernet(derived.encode("ascii"))
        plaintext = b"synthetic OAuth state"
        assert cipher.decrypt(cipher.encrypt(plaintext)) == plaintext

    def test_different_purposes_produce_different_keys(self) -> None:
        """Same master key with different info strings must produce different keys."""
        from api.auth import derive_encryption_key

        master_key = self._make_master_key()
        key_oauth = derive_encryption_key(master_key, b"oauth-tokens")
        key_totp = derive_encryption_key(master_key, b"totp-secrets")
        assert key_oauth != key_totp

    def test_same_inputs_produce_same_key(self) -> None:
        """Key derivation must be deterministic."""
        from api.auth import derive_encryption_key

        master_key = self._make_master_key()
        key_a = derive_encryption_key(master_key, b"oauth-tokens")
        key_b = derive_encryption_key(master_key, b"oauth-tokens")
        assert key_a == key_b

    def test_get_oauth_encryption_key_none_master(self) -> None:
        """get_oauth_encryption_key returns None when master key is None."""
        from api.auth import get_oauth_encryption_key

        assert get_oauth_encryption_key(None) is None

    def test_get_oauth_encryption_key_with_master(self) -> None:
        """get_oauth_encryption_key returns a non-None string when master key is provided."""
        from api.auth import get_oauth_encryption_key

        master_key = self._make_master_key()
        result = get_oauth_encryption_key(master_key)
        assert result is not None
        assert isinstance(result, str)

    def test_get_totp_encryption_key_none_master(self) -> None:
        """get_totp_encryption_key returns None when master key is None."""
        from api.auth import get_totp_encryption_key

        assert get_totp_encryption_key(None) is None

    def test_get_totp_encryption_key_with_master(self) -> None:
        """get_totp_encryption_key returns a non-None string when master key is provided."""
        from api.auth import get_totp_encryption_key

        master_key = self._make_master_key()
        result = get_totp_encryption_key(master_key)
        assert result is not None
        assert isinstance(result, str)

    def test_oauth_and_totp_keys_differ_for_same_master(self) -> None:
        """OAuth and TOTP derived keys must be different for the same master key."""
        from api.auth import get_oauth_encryption_key, get_totp_encryption_key

        master_key = self._make_master_key()
        assert get_oauth_encryption_key(master_key) != get_totp_encryption_key(master_key)


class TestTotpUtilities:
    """Tests for TOTP secret generation, encryption, and verification."""

    def test_generate_totp_secret_returns_base32(self) -> None:
        import re

        from api.auth import generate_totp_secret

        secret = generate_totp_secret()
        assert isinstance(secret, str)
        assert len(secret) >= 16
        assert re.match(r"^[A-Z2-7]+=*$", secret)

    def test_encrypt_decrypt_totp_secret_roundtrip(self) -> None:
        from cryptography.fernet import Fernet

        from api.auth import decrypt_totp_secret, encrypt_totp_secret

        key = Fernet.generate_key().decode("ascii")
        secret = "JBSWY3DPEHPK3PXP"
        encrypted = encrypt_totp_secret(secret, key)
        assert encrypted != secret
        assert decrypt_totp_secret(encrypted, key) == secret

    def test_verify_totp_code_valid(self) -> None:
        import pyotp

        from api.auth import verify_totp_code

        secret = pyotp.random_base32()
        totp = pyotp.TOTP(secret)
        code = totp.now()
        assert verify_totp_code(secret, code) is True

    def test_verify_totp_code_invalid(self) -> None:
        import pyotp

        from api.auth import verify_totp_code

        secret = pyotp.random_base32()
        assert verify_totp_code(secret, "000000") is False

    def test_generate_recovery_codes(self) -> None:
        from api.auth import generate_recovery_codes

        plaintext, hashes = generate_recovery_codes()
        assert len(plaintext) == 8
        assert len(hashes) == 8
        assert all(len(h) == 64 for h in hashes)
        assert len(set(plaintext)) == 8

    def test_hash_recovery_code_deterministic(self) -> None:
        from api.auth import hash_recovery_code

        code = "test-recovery-code"
        h1 = hash_recovery_code(code)
        h2 = hash_recovery_code(code)
        assert h1 == h2
        assert len(h1) == 64

    def test_decrypt_totp_secret_invalid_data_raises_valueerror(self) -> None:
        """decrypt_totp_secret with garbage data raises ValueError."""
        import pytest
        from cryptography.fernet import Fernet

        from api.auth import decrypt_totp_secret

        key = Fernet.generate_key().decode("ascii")
        with pytest.raises(ValueError, match="Failed to decrypt TOTP secret"):
            decrypt_totp_secret("not-valid-fernet-data", key)

    def test_decrypt_totp_secret_wrong_key_raises_valueerror(self) -> None:
        """decrypt_totp_secret with wrong key raises ValueError."""
        import pytest
        from cryptography.fernet import Fernet

        from api.auth import decrypt_totp_secret, encrypt_totp_secret

        key1 = Fernet.generate_key().decode("ascii")
        key2 = Fernet.generate_key().decode("ascii")
        encrypted = encrypt_totp_secret("JBSWY3DPEHPK3PXP", key1)
        with pytest.raises(ValueError, match="Failed to decrypt TOTP secret"):
            decrypt_totp_secret(encrypted, key2)

    def test_create_challenge_token_format(self) -> None:
        from api.auth import create_challenge_token, decode_token

        token = create_challenge_token("user-123", "test@example.com", "test-secret")
        payload = decode_token(token, "test-secret")
        assert payload["sub"] == "user-123"
        assert payload["email"] == "test@example.com"
        assert payload["type"] == "2fa_challenge"
        assert "jti" in payload
        assert "exp" in payload


class TestSignInRightAfterAPasswordChange:
    """``iat`` and the ``password_changed`` marker carry microseconds (gm-catalog-api-l620).

    With whole seconds, a sign-in in the same second as a change had ``iat == marker`` and the inclusive
    comparison refused it: the new password answered 401 until the clock ticked over.
    """

    USER = "00000000-0000-4000-8000-0000000000d1"

    @staticmethod
    def _valkey(marker: str | None) -> Any:
        valkey = AsyncMock()
        valkey.get = AsyncMock(side_effect=lambda key: marker if "password_changed:" in key else None)
        return valkey

    @pytest.mark.asyncio
    async def test_a_token_stamped_a_moment_after_the_change_in_the_same_second_is_valid(self) -> None:
        from api.auth import credential_timestamp, password_changed_marker_value, token_revocation_reason

        changed = credential_timestamp()
        marker = password_changed_marker_value(changed)
        signed_in = changed + 0.000_5

        assert await token_revocation_reason({"sub": self.USER, "iat": signed_in}, self._valkey(marker)) is None
        assert await token_revocation_reason({"sub": self.USER, "iat": changed}, self._valkey(marker)) == "password_changed"
        assert await token_revocation_reason({"sub": self.USER, "iat": changed - 0.000_5}, self._valkey(marker)) == "password_changed"

    @pytest.mark.asyncio
    async def test_tokens_and_markers_written_in_whole_seconds_still_compare(self) -> None:
        """Markers and tokens from before the change keep working: a whole-second marker still revokes its second."""
        from api.auth import token_revocation_reason

        assert await token_revocation_reason({"sub": self.USER, "iat": 2_000}, self._valkey("2000")) == "password_changed"
        assert await token_revocation_reason({"sub": self.USER, "iat": 2_000.25}, self._valkey("2000")) is None
        assert await token_revocation_reason({"sub": self.USER, "iat": 2_001}, self._valkey("2000.500000")) is None

    @pytest.mark.asyncio
    async def test_an_unreadable_marker_or_iat_revokes_rather_than_grants(self) -> None:
        from api.auth import token_revocation_reason

        assert await token_revocation_reason({"sub": self.USER, "iat": 9_999_999_999}, self._valkey("garbage")) == "password_changed"
        assert await token_revocation_reason({"sub": self.USER, "iat": "soon"}, self._valkey("2000")) == "password_changed"

    def test_new_tokens_carry_sub_second_iat(self) -> None:
        from api.auth import credential_timestamp

        stamps = {credential_timestamp() for _ in range(50)}
        assert any(stamp != int(stamp) for stamp in stamps)
