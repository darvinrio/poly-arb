"""Ported Hyperliquid L1 action signing (phantom-agent EIP-712).

This is a faithful port of the signing path from ``hyperliquid-python-sdk``
(``hyperliquid/utils/signing.py``): the msgpack action hash, the phantom-agent
EIP-712 payload and ``sign_l1_action``. Signatures are subtle — wrong field
order, trailing zeros or a cased address recover a different signer with no
useful error (``docs/hyperliquid/orders/SigningIssues.md``) — so the algorithm
is copied rather than reinvented.

Only the mainnet L1 path is exercised in v1. The vault and ``expiresAfter``
parameters are kept because they change the hashed bytes; callers pass
``None`` for both.
"""

from typing import Any, Final

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_utils import keccak, to_hex
from msgspec import Struct

CHAIN_ID: Final = 1337
"""Phantom-agent EIP-712 chain id; fixed by the exchange, not the real chain."""

DOMAIN_NAME: Final = "Exchange"
"""EIP-712 domain name for L1 actions."""

DOMAIN_VERSION: Final = "1"
"""EIP-712 domain version for L1 actions."""

VERIFYING_CONTRACT: Final = "0x0000000000000000000000000000000000000000"
"""EIP-712 verifying contract; the zero address for L1 actions."""

SOURCE_MAINNET: Final = "a"
"""Phantom-agent source tag for mainnet."""

SOURCE_TESTNET: Final = "b"
"""Phantom-agent source tag for testnet."""


class Signature(Struct):
    """An L1 action signature in the exchange's wire form.

    ``r`` and ``s`` are ``0x``-prefixed hex strings and ``v`` is the recovery id,
    matching what ``POST /exchange`` expects alongside the action.
    """

    r: str
    s: str
    v: int


def _address_to_bytes(address: str) -> bytes:
    """Decode an EVM address to its 20 raw bytes.

    Args:
        address: Address with or without a ``0x`` prefix.

    Returns:
        The 20 address bytes.
    """
    return bytes.fromhex(address[2:] if address.startswith("0x") else address)


def action_hash(
    action: dict[str, Any],
    vault_address: str | None,
    nonce: int,
    expires_after: int | None,
) -> bytes:
    """Hash an L1 action exactly as the exchange does.

    The action is msgpack-packed in insertion order, then the nonce, the
    vault-address flag (and address) and the optional ``expiresAfter`` are
    appended before keccak. Field order is load-bearing.

    Args:
        action: The action dict, built in the exchange's key order.
        vault_address: Vault address for vault-signed actions; ``None`` in v1.
        nonce: Epoch-millisecond nonce assigned to the action.
        expires_after: Optional expiry timestamp; ``None`` in v1.

    Returns:
        The 32-byte keccak action hash.
    """
    data = msgpack.packb(action)
    data += nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01"
        data += _address_to_bytes(vault_address)
    if expires_after is not None:
        data += b"\x00"
        data += expires_after.to_bytes(8, "big")
    return keccak(data)


def construct_phantom_agent(action_hash: bytes, is_mainnet: bool) -> dict[str, Any]:
    """Build the phantom-agent message embedded in the EIP-712 payload.

    Args:
        action_hash: The 32-byte action hash.
        is_mainnet: Whether the action targets mainnet.

    Returns:
        The ``{"source", "connectionId"}`` phantom agent.
    """
    return {"source": SOURCE_MAINNET if is_mainnet else SOURCE_TESTNET, "connectionId": action_hash}


def l1_payload(phantom_agent: dict[str, Any]) -> dict[str, Any]:
    """Build the full EIP-712 typed-data payload for a phantom agent.

    Args:
        phantom_agent: The phantom-agent message from :func:`construct_phantom_agent`.

    Returns:
        The typed-data dict accepted by ``encode_typed_data``.
    """
    return {
        "domain": {
            "chainId": CHAIN_ID,
            "name": DOMAIN_NAME,
            "verifyingContract": VERIFYING_CONTRACT,
            "version": DOMAIN_VERSION,
        },
        "types": {
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": "Agent",
        "message": phantom_agent,
    }


def sign_inner(account: LocalAccount, data: dict[str, Any]) -> Signature:
    """Sign a full EIP-712 typed-data payload and flatten the signature.

    Args:
        account: The signing account.
        data: Typed data with ``domain``, ``types``, ``primaryType`` and ``message``.

    Returns:
        The signature as ``r``/``s`` hex strings and integer ``v``.
    """
    structured_data = encode_typed_data(full_message=data)
    signed = account.sign_message(structured_data)
    return Signature(r=to_hex(signed.r), s=to_hex(signed.s), v=signed.v)


def sign_l1_action(
    account: LocalAccount,
    action: dict[str, Any],
    vault_address: str | None,
    nonce: int,
    expires_after: int | None,
    is_mainnet: bool,
) -> Signature:
    """Sign an L1 action with the phantom-agent EIP-712 scheme.

    Args:
        account: The signing account.
        action: The action dict, built in the exchange's key order.
        vault_address: Vault address for vault-signed actions; ``None`` in v1.
        nonce: Epoch-millisecond nonce assigned to the action.
        expires_after: Optional expiry timestamp; ``None`` in v1.
        is_mainnet: Whether the action targets mainnet.

    Returns:
        The exchange-ready signature.
    """
    hash = action_hash(action, vault_address, nonce, expires_after)
    phantom_agent = construct_phantom_agent(hash, is_mainnet)
    return sign_inner(account, l1_payload(phantom_agent))


def recover_l1_signer(
    action: dict[str, Any],
    signature: Signature,
    vault_address: str | None,
    nonce: int,
    expires_after: int | None,
    is_mainnet: bool,
) -> str:
    """Recover the address that signed an L1 action.

    Used by ``--selfcheck`` to prove the local signing path is correct without
    touching the exchange: if this does not match the configured address, the
    exchange would also reject the signature.

    Args:
        action: The action dict that was signed.
        signature: The signature to recover from.
        vault_address: Vault address used at signing; ``None`` in v1.
        nonce: Nonce used at signing.
        expires_after: Expiry used at signing; ``None`` in v1.
        is_mainnet: Whether the action targets mainnet.

    Returns:
        The recovered signer address, lowercased.
    """
    hash = action_hash(action, vault_address, nonce, expires_after)
    phantom_agent = construct_phantom_agent(hash, is_mainnet)
    structured_data = encode_typed_data(full_message=l1_payload(phantom_agent))
    address = Account.recover_message(structured_data, vrs=[signature.v, signature.r, signature.s])
    return address.lower()
