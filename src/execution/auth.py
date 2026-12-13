"""Polymarket client initialisation.

Required env vars:
  POLYMARKET_API_KEY           — L1 wallet private key (hex string, no 0x prefix)
  POLYMARKET_L2_API_KEY        — L2 API key (from create_or_derive_api_creds)
  POLYMARKET_L2_API_SECRET     — L2 API secret
  POLYMARKET_L2_API_PASSPHRASE — L2 API passphrase
  POLYMARKET_DEPOSIT_WALLET    — ERC-1967 deposit wallet address (CREATE2-derived)
  POLYMARKET_CHAIN_ID          — 137 for Polygon mainnet, 80002 for Amoy testnet
                                  (``get_clob_client()`` only -- the new SDK
                                  resolves chain/contract config itself)
  POLYMARKET_HOST              — https://clob.polymarket.com (default;
                                  ``get_clob_client()`` only)

Issue #1576: the legacy ``py_clob_client_v2`` (1.0.1/1.2.2) signs orders with
a POLY_1271 signature Polymarket stopped accepting -- every live order was
rejected with HTTP 400 "invalid POLY_1271 signature: signature does not
match order hash" (2026-12-12 pilot incident). ``get_secure_client()`` below,
backed by the official ``polymarket-client`` SDK's sync ``SecureClient``, is
now the ONLY path used for placing/cancelling/checking orders and reading
the USDC balance (``src.execution.live_trader.LiveTrader``).
``get_clob_client()`` (``py_clob_client_v2``) is kept only for read paths
that have not been migrated (e.g. dashboard midpoint/orderbook reads).
"""
import logging
import os

import polymarket
from py_clob_client_v2 import ClobClient, SignatureTypeV2
from py_clob_client_v2.clob_types import ApiCreds

log = logging.getLogger(__name__)


def _l1_private_key() -> str:
    """Return the L1 private key with the ``0x`` prefix ``polymarket-client``
    requires.

    ``POLYMARKET_API_KEY`` itself stays stored WITHOUT a 0x prefix (same
    contract as before #1576 -- no server-side env var migration needed).
    """
    key = os.environ["POLYMARKET_API_KEY"]  # Raise if missing -- fail fast
    return key if key.startswith("0x") else f"0x{key}"


def get_secure_client() -> "polymarket.SecureClient":
    """Return a sync ``polymarket-client`` ``SecureClient`` for order
    placement/cancellation/status and balance reads (issue #1576).

    ``wallet=`` is ALWAYS passed explicitly -- never omit it: per the SDK's
    own docs, omitting ``wallet`` defaults to the signer's own Deposit
    Wallet, which can mean deploying/acting on a brand NEW deposit wallet
    instead of the existing, funded one.

    Existing L2 API credentials are passed explicitly (not re-derived) so
    client creation never requests a new API key from the exchange.
    """
    deposit_wallet = os.environ["POLYMARKET_DEPOSIT_WALLET"]  # Raise if missing -- fail fast
    credentials = polymarket.ApiKeyCreds(
        key=os.environ["POLYMARKET_L2_API_KEY"],
        secret=os.environ["POLYMARKET_L2_API_SECRET"],
        passphrase=os.environ["POLYMARKET_L2_API_PASSPHRASE"],
    )
    return polymarket.SecureClient.create(
        private_key=_l1_private_key(),
        wallet=deposit_wallet,
        credentials=credentials,
    )


def get_clob_client() -> ClobClient:
    """Legacy ``py_clob_client_v2`` client -- read paths only (issue #1576)."""
    host = os.environ.get("POLYMARKET_HOST", "https://clob.polymarket.com")
    key = os.environ["POLYMARKET_API_KEY"]       # Raise if missing — fail fast
    chain_id = int(os.environ.get("POLYMARKET_CHAIN_ID", "137"))
    deposit_wallet = os.environ["POLYMARKET_DEPOSIT_WALLET"]
    creds = ApiCreds(
        api_key=os.environ["POLYMARKET_L2_API_KEY"],
        api_secret=os.environ["POLYMARKET_L2_API_SECRET"],
        api_passphrase=os.environ["POLYMARKET_L2_API_PASSPHRASE"],
    )
    return ClobClient(
        host=host,
        key=key,
        chain_id=chain_id,
        creds=creds,
        signature_type=int(SignatureTypeV2.POLY_1271),
        funder=deposit_wallet,
    )


def check_clob_health() -> bool:
    """Return True if the CLOB API is reachable and auth is valid."""
    try:
        client = get_clob_client()
        resp = client.get_ok()
        return resp in (True, "OK") or (isinstance(resp, dict) and resp.get("status") == "OK")
    except Exception as e:
        log.warning("[clob-health] %s", e)
        return False
