"""Tests for src/execution/auth.py (issue #1292, migrated by issue #1576).

``get_clob_client()`` (legacy ``py_clob_client_v2``, read paths only) pins
signature_type to POLY_1271 (3) -- kept only for config-pinning history;
issue #1576 found Polymarket no longer ACCEPTS POLY_1271-signed orders at
all (every live order rejected 2026-12-12), which is why order placement
now goes through ``get_secure_client()`` instead (below).
"""
from unittest.mock import MagicMock, patch

from py_clob_client_v2 import SignatureTypeV2

from src.execution.auth import get_clob_client, get_secure_client

_ENV = {
    "POLYMARKET_API_KEY": "0x" + "1" * 64,
    "POLYMARKET_L2_API_KEY": "l2-key",
    "POLYMARKET_L2_API_SECRET": "l2-secret",
    "POLYMARKET_L2_API_PASSPHRASE": "l2-passphrase",
    "POLYMARKET_DEPOSIT_WALLET": "0x" + "2" * 40,
}


def test_get_clob_client_uses_poly_1271_signature_type(monkeypatch):
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)

    with patch("src.execution.auth.ClobClient") as mock_clob_client:
        mock_clob_client.return_value = MagicMock()
        get_clob_client()

    assert mock_clob_client.call_count == 1
    _, kwargs = mock_clob_client.call_args
    assert kwargs["signature_type"] == int(SignatureTypeV2.POLY_1271)
    assert kwargs["funder"] == _ENV["POLYMARKET_DEPOSIT_WALLET"]


class TestGetSecureClient:
    """Issue #1576 acceptance criterion: wallet= is ALWAYS passed to
    SecureClient -- omitting it can deploy a new deposit wallet instead of
    acting on the existing, funded one."""

    def test_always_passes_wallet_explicitly(self, monkeypatch):
        for key, value in _ENV.items():
            monkeypatch.setenv(key, value)

        with patch("src.execution.auth.polymarket") as mock_sdk:
            mock_sdk.SecureClient.create.return_value = MagicMock()
            get_secure_client()

        assert mock_sdk.SecureClient.create.call_count == 1
        _, kwargs = mock_sdk.SecureClient.create.call_args
        assert kwargs["wallet"] == _ENV["POLYMARKET_DEPOSIT_WALLET"]
        assert kwargs["wallet"]  # never empty/falsy

    def test_adds_0x_prefix_to_the_private_key(self, monkeypatch):
        env = dict(_ENV)
        env["POLYMARKET_API_KEY"] = "1" * 64  # no 0x prefix, as documented
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        with patch("src.execution.auth.polymarket") as mock_sdk:
            mock_sdk.SecureClient.create.return_value = MagicMock()
            get_secure_client()

        _, kwargs = mock_sdk.SecureClient.create.call_args
        assert kwargs["private_key"] == "0x" + "1" * 64

    def test_does_not_double_prefix_a_key_that_already_has_0x(self, monkeypatch):
        for key, value in _ENV.items():
            monkeypatch.setenv(key, value)

        with patch("src.execution.auth.polymarket") as mock_sdk:
            mock_sdk.SecureClient.create.return_value = MagicMock()
            get_secure_client()

        _, kwargs = mock_sdk.SecureClient.create.call_args
        assert kwargs["private_key"] == _ENV["POLYMARKET_API_KEY"]

    def test_uses_existing_l2_credentials_without_rederiving(self, monkeypatch):
        """Pass existing L2 credentials explicitly rather than letting the
        SDK derive new ones -- client creation should never mint a new API
        key as a side effect."""
        for key, value in _ENV.items():
            monkeypatch.setenv(key, value)

        with patch("src.execution.auth.polymarket") as mock_sdk:
            mock_sdk.SecureClient.create.return_value = MagicMock()
            get_secure_client()

        _, kwargs = mock_sdk.SecureClient.create.call_args
        assert kwargs["credentials"] is mock_sdk.ApiKeyCreds.return_value
        mock_sdk.ApiKeyCreds.assert_called_once_with(
            key="l2-key", secret="l2-secret", passphrase="l2-passphrase",
        )
