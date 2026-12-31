"""Tests of the encryption utilities, using real keys and ciphers."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from intersect_sdk_common.encryption import (
    IntersectDecryptionError,
    IntersectInvalidKeyError,
    IntersectKeyRing,
    decrypt_payload,
    encrypt_payload,
)

AAD = b'request-1|Capability.operation'


def _pem(key, password: bytes | None = None) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption(),
    )


@pytest.mark.parametrize(
    'payload',
    [b'', b'null', b'{"a": 1}', 'ünïcode ✓'.encode(), bytes(range(256)) * 5000],
    ids=['empty', 'null', 'json', 'unicode', 'large'],
)
def test_round_trip(payload: bytes) -> None:
    keys = IntersectKeyRing()
    encrypted = encrypt_payload(payload, keys.public_key, AAD)
    if payload:
        assert payload not in encrypted
    assert decrypt_payload(encrypted, keys, AAD) == payload


def test_encrypting_twice_gives_different_ciphertext() -> None:
    keys = IntersectKeyRing()
    assert encrypt_payload(b'x', keys.public_key, AAD) != encrypt_payload(
        b'x', keys.public_key, AAD
    )


def test_only_the_recipient_can_decrypt() -> None:
    encrypted = encrypt_payload(b'secret', IntersectKeyRing().public_key, AAD)
    with pytest.raises(IntersectDecryptionError):
        decrypt_payload(encrypted, IntersectKeyRing(), AAD)


def test_tampering_anywhere_is_detected() -> None:
    keys = IntersectKeyRing()
    encrypted = encrypt_payload(b'secret', keys.public_key, AAD)
    # first byte (version), key length, wrapped key, nonce, ciphertext, tag
    for index in (0, 2, 10, 3 + 256, len(encrypted) - 17, len(encrypted) - 1):
        tampered = bytearray(encrypted)
        tampered[index] ^= 1
        with pytest.raises(IntersectDecryptionError):
            decrypt_payload(bytes(tampered), keys, AAD)


def test_payload_cannot_be_moved_to_another_message() -> None:
    keys = IntersectKeyRing()
    encrypted = encrypt_payload(b'secret', keys.public_key, AAD)
    with pytest.raises(IntersectDecryptionError):
        decrypt_payload(encrypted, keys, b'request-2|Capability.other_operation')


@pytest.mark.parametrize('garbage', [b'', b'\x01', b'\x01\xff\xff', b'"plain json"', b'\x01' * 40])
def test_garbage_is_rejected(garbage: bytes) -> None:
    with pytest.raises(IntersectDecryptionError):
        decrypt_payload(garbage, IntersectKeyRing(), AAD)


def test_public_key_is_safe_for_every_protocol_header() -> None:
    # MQTT5 user properties must not contain control characters, so no PEM newlines
    public_key = IntersectKeyRing().public_key
    assert public_key.isascii()
    assert public_key.isprintable()


@pytest.mark.parametrize('key', ['', 'not base64!', 'AAAA'])
def test_invalid_public_key(key: str) -> None:
    with pytest.raises(IntersectInvalidKeyError):
        encrypt_payload(b'x', key, AAD)


def test_load_own_private_key() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    first = IntersectKeyRing.from_pem(_pem(private_key))
    second = IntersectKeyRing.from_pem(_pem(private_key, b'hunter2'), b'hunter2')
    assert first.public_key == second.public_key
    assert decrypt_payload(encrypt_payload(b'x', first.public_key, AAD), second, AAD) == b'x'


def test_unusable_private_keys() -> None:
    good = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505
    with pytest.raises(IntersectInvalidKeyError, match='2048'):
        IntersectKeyRing.from_pem(_pem(weak))
    with pytest.raises(IntersectInvalidKeyError, match='RSA'):
        IntersectKeyRing.from_pem(_pem(ec.generate_private_key(ec.SECP256R1())))
    with pytest.raises(IntersectInvalidKeyError):
        IntersectKeyRing.from_pem(_pem(good, b'hunter2'), b'wrong')
    with pytest.raises(IntersectInvalidKeyError):
        IntersectKeyRing.from_pem(b'not a key')


def test_rotation_keeps_previous_key_for_messages_in_flight() -> None:
    keys = IntersectKeyRing()
    old_public = keys.public_key
    encrypted = encrypt_payload(b'in flight', old_public, AAD)

    keys.rotate()
    assert keys.public_key != old_public
    assert decrypt_payload(encrypted, keys, AAD) == b'in flight'
    assert decrypt_payload(encrypt_payload(b'new', keys.public_key, AAD), keys, AAD) == b'new'

    # only one previous key is kept
    keys.rotate()
    with pytest.raises(IntersectDecryptionError):
        decrypt_payload(encrypted, keys, AAD)


def test_rotate_to_a_supplied_key() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = IntersectKeyRing()
    keys.rotate(_pem(private_key))
    assert keys.public_key == IntersectKeyRing.from_pem(_pem(private_key)).public_key
