# SPDX-License-Identifier: MIT
"""Перевірка підписів охоронців Unit (P-256, поріг 2). Публічні ключі з документації Unit."""
from __future__ import annotations

import base64
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

# Опублікований набір: docs.hyperunit.xyz, guardian signatures. Поріг — два різні охоронці.
MAINNET_GUARDIAN_NODES = [
    {
        "nodeId": "unit-node",
        "publicKey": (
            "04dc6f89f921dc816aa69b687be1fcc3cc1d48912629abc2c9964e807422e104"
            "7e0435cb5ba0fa53cb9a57a9c610b4e872a0a2caedda78c4f85ebafcca93524061"
        ),
    },
    {
        "nodeId": "hl-node",
        "publicKey": (
            "048633ea6ab7e40cdacf37d1340057e84bb9810de0687af78d031e9b07b65ad4"
            "ab379180ab55075f5c2ebb96dab30d2c2fab49d5635845327b6a3c27d20ba4755b"
        ),
    },
    {
        "nodeId": "field-node",
        "publicKey": (
            "04ae2ab20787f816ea5d13f36c4c4f7e196e29e867086f3ce818abb73077a237"
            "f841b33ada5be71b83f4af29f333dedc5411ca4016bd52ab657db2896ef374ce99"
        ),
    },
]

TESTNET_GUARDIAN_NODES = [
    {
        "nodeId": "node-1",
        "publicKey": (
            "04bab844e8620c4a1ec304df6284cd6fdffcde79b3330a7bffb1e4cecfee72d0"
            "2a7c1f3a4415b253dc8d6ca2146db170e1617605cc8a4160f539890b8a24712152"
        ),
    },
    {
        "nodeId": "hl-node-testnet",
        "publicKey": (
            "04502d20a0d8d8aaea9395eb46d50ad2d8278c1b3a3bcdc200d531253612be23"
            "f5f2e9709bf3a3a50d1447281fa81aca0bf2ac2a6a3cb8a12978381d73c24bb2d9"
        ),
    },
    {
        "nodeId": "field-node",
        "publicKey": (
            "04e674a796ff01d6b74f4ee4079640729797538cdb4926ec333ce1bd18414ef7"
            "f22c1a142fd76dca120614045273f30338cd07d79bc99872c76151756aaec0f8e8"
        ),
    },
]

THRESHOLD = 2
_EVM = re.compile(r"^(0x)?[0-9a-fA-F]{40}$")


def nodes_for(environment: str) -> list[dict]:
    if environment == "mainnet":
        return list(MAINNET_GUARDIAN_NODES)
    if environment == "testnet":
        return list(TESTNET_GUARDIAN_NODES)
    return []


def payload_bytes(
    node_id: str,
    *,
    coin_type: str,
    destination_chain: str,
    destination_address: str,
    protocol_address: str,
) -> bytes:
    """Новий payload Unit для coinType ethereum: nodeId:user-coin-dstChain-dstAddr-address."""
    body = "-".join(["user", coin_type, destination_chain, destination_address, protocol_address])
    return f"{node_id}:{body}".encode("utf-8")


def is_evm_address(value: str) -> bool:
    return bool(value) and bool(_EVM.match(value.strip()))


def _decode_sig(signature: str) -> bytes | None:
    try:
        raw = base64.b64decode(signature + "=" * (-len(signature) % 4), validate=False)
    except Exception:
        return None
    if len(raw) != 64:
        return None
    return raw


def _verify_one(public_key_hex: str, message: bytes, signature: str) -> bool:
    try:
        hex_body = public_key_hex[2:] if public_key_hex.lower().startswith("0x") else public_key_hex
        pub = bytes.fromhex(hex_body)
        if len(pub) != 65 or pub[0] != 0x04:
            return False
        raw = _decode_sig(signature)
        if raw is None:
            return False
        r = int.from_bytes(raw[:32], "big")
        s = int.from_bytes(raw[32:], "big")
        der = encode_dss_signature(r, s)
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub)
        key.verify(der, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError):
        return False
    except Exception:
        return False


def verify_guardians(
    signatures,
    *,
    coin_type: str,
    destination_chain: str,
    destination_address: str,
    protocol_address: str,
    environment: str,
) -> bool:
    """True лише якщо підписи зійшлися щонайменше з двома різними опублікованими охоронцями.

    Для ethereum перевіряється лише новий payload. Старіший формат не приймається.
    """
    if not isinstance(signatures, dict) or not signatures:
        return False
    if coin_type != "ethereum":
        return False
    verified: set[str] = set()
    for node in nodes_for(environment):
        node_id = node.get("nodeId") or ""
        signature = signatures.get(node_id)
        if not node_id or not signature or node_id in verified:
            continue
        message = payload_bytes(
            node_id,
            coin_type=coin_type,
            destination_chain=destination_chain,
            destination_address=destination_address,
            protocol_address=protocol_address,
        )
        if _verify_one(node.get("publicKey") or "", message, str(signature)):
            verified.add(node_id)
    return len(verified) >= THRESHOLD
