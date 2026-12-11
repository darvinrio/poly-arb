"""Ported Hyperliquid L1 action signing (phantom-agent EIP-712)."""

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
    """An L1 action signature in the exchange's wire form."""

    r: str
    s: str
    v: int


def _address_to_bytes(address: str) -> bytes:
    """Decode an EVM address to its 20 raw bytes."""
    return bytes.fromhex(address[2:] if address.startswith("0x") else address)


def action_hash(
    action: dict[str, Any],
    vault_address: str | None,
    nonce: int,
    expires_after: int | None,
) -> bytes:
    """Hash an L1 action exactly as the exchange does."""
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
    """Build the phantom-agent message embedded in the EIP-712 payload."""
    return {"source": SOURCE_MAINNET if is_mainnet else SOURCE_TESTNET, "connectionId": action_hash}


def l1_payload(phantom_agent: dict[str, Any]) -> dict[str, Any]:
    """Build the full EIP-712 typed-data payload for a phantom agent."""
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
    """Sign a full EIP-712 typed-data payload and flatten the signature."""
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
    """Sign an L1 action with the phantom-agent EIP-712 scheme."""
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
    """Recover the address that signed an L1 action."""
    hash = action_hash(action, vault_address, nonce, expires_after)
    phantom_agent = construct_phantom_agent(hash, is_mainnet)
    structured_data = encode_typed_data(full_message=l1_payload(phantom_agent))
    address = Account.recover_message(structured_data, vrs=[signature.v, signature.r, signature.s])
    return address.lower()
