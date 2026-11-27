from __future__ import annotations

import os

import pytest

from app.services import secret_service
from app.services.secret_service import (
    SecretServiceError,
    _get_backend,
    decrypt_secret,
    delete_secret,
    encrypt_secret,
)


class _FakeBackend:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def encrypt(self, plaintext: str) -> str:
        return f"enc:{plaintext}"

    def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("enc:")

    def delete(self, ciphertext: str) -> None:
        self.deleted.append(ciphertext)


def test_secret_empty_value_returns_empty_ciphertext_and_plaintext() -> None:
    assert encrypt_secret("") == ""
    assert decrypt_secret("") == ""


def test_encrypt_secret_delegates_to_selected_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_service, "_backend", _FakeBackend())

    assert encrypt_secret("direct-provider-secret") == "enc:direct-provider-secret"


def test_decrypt_secret_delegates_to_selected_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_service, "_backend", _FakeBackend())

    assert decrypt_secret("enc:direct-provider-secret") == "direct-provider-secret"


@pytest.mark.skipif(os.name != "nt", reason="DPAPI 仅在 Windows 可用")
def test_secret_round_trip_returns_original_value() -> None:
    encrypted = encrypt_secret("direct-provider-secret")

    assert encrypted
    assert encrypted != "direct-provider-secret"
    assert decrypt_secret(encrypted) == "direct-provider-secret"


@pytest.mark.skipif(os.name != "nt", reason="DPAPI 仅在 Windows 可用")
def test_secret_invalid_ciphertext_raises_configuration_error() -> None:
    with pytest.raises(SecretServiceError, match="DPAPI"):
        decrypt_secret("not-a-valid-dpapi-blob")


def test_encrypt_secret_with_replaces_calls_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBackend()
    monkeypatch.setattr(secret_service, "_backend", fake)

    old_cipher = "enc:old"
    new_cipher = encrypt_secret("new", replaces=old_cipher)

    assert new_cipher == "enc:new"
    assert fake.deleted == ["enc:old"]


def test_delete_secret_skips_foreign_backend_ciphertext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """delete_secret 遇到非本后端格式密文时静默跳过，不抛错。"""
    monkeypatch.setattr(secret_service, "_backend", _FakeBackend())

    delete_secret("any-ciphertext")

    # 空值同样是无操作。
    delete_secret("")


def test_get_backend_raises_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "posix")
    with pytest.raises(SecretServiceError, match="当前系统不支持直接填写 API Key"):
        _get_backend()
