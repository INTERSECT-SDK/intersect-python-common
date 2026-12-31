"""End-to-end encryption of userspace message payloads.

Only the payload is encrypted. Headers always remain readable, because they are needed to route the message and to know how to decrypt it.

The `RSA_AES_2048` scheme is a hybrid scheme: every payload is encrypted with a new AES-256-GCM key, and that key is encrypted with the recipient's RSA public key
(OAEP with SHA-256). RSA keys must have at least 2048 bits. An encrypted payload has this binary layout:

  1 byte    format version (currently 1)
  2 bytes   length of the encrypted AES key (big endian)
  N bytes   encrypted AES key
  12 bytes  nonce
  rest      ciphertext, followed by the 16 byte GCM tag

Public keys are exchanged as the Base64 encoding of their DER SubjectPublicKeyInfo (a PEM without its header, footer, and newlines),
as some protocols do not allow newlines in headers.

NOTE: this protects payloads from anything which can read messages on the broker or in the data store. It does not prove who sent a message;
the broker's access control is responsible for this.
"""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .exceptions import IntersectError

_FORMAT_VERSION = 1
_KEY_START = 3
_NONCE_BYTES = 12
_TAG_BYTES = 16
_MINIMUM_RSA_BITS = 2048
_OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


class IntersectInvalidKeyError(IntersectError):
    """A public or private key could not be used."""


class IntersectDecryptionError(IntersectError):
    """A payload could not be decrypted.

    The reason is deliberately not specified, because details can help an attacker.
    """

    def __init__(self) -> None:
        """Always use the same message."""
        super().__init__('Unable to decrypt payload')


def _generate_private_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=_MINIMUM_RSA_BITS)


def _check_rsa_key(key: object, expected_type: type) -> None:
    if not isinstance(key, expected_type):
        msg = 'Key must be an RSA key'
        raise IntersectInvalidKeyError(msg)
    if key.key_size < _MINIMUM_RSA_BITS:  # type: ignore[attr-defined]
        msg = f'RSA key must have at least {_MINIMUM_RSA_BITS} bits'
        raise IntersectInvalidKeyError(msg)


def _load_private_key(pem: bytes, password: bytes | None) -> rsa.RSAPrivateKey:
    try:
        key = serialization.load_pem_private_key(pem, password=password)
    except (ValueError, TypeError, UnsupportedAlgorithm) as e:
        msg = 'Unable to load private key, make sure it is in PEM format and that its password is correct'
        raise IntersectInvalidKeyError(msg) from e
    _check_rsa_key(key, rsa.RSAPrivateKey)
    return key  # type: ignore[return-value]


def _load_public_key(public_key: str) -> rsa.RSAPublicKey:
    try:
        key = serialization.load_der_public_key(base64.b64decode(public_key, validate=True))
    except (ValueError, binascii.Error, UnsupportedAlgorithm) as e:
        msg = 'Invalid public key'
        raise IntersectInvalidKeyError(msg) from e
    _check_rsa_key(key, rsa.RSAPublicKey)
    return key  # type: ignore[return-value]


class IntersectKeyRing:
    """The private keys of one application: the current key, and the one it replaced (if any).

    Keeping the previous key means that messages encrypted just before a rotation can still be read.
    """

    def __init__(self) -> None:
        """Generate a new private key, which only exists for as long as this object does."""
        self._set_keys((_generate_private_key(),))

    @classmethod
    def from_pem(cls, pem: bytes, password: bytes | None = None) -> 'IntersectKeyRing':
        """Use an existing RSA private key.

        Raises:
          IntersectInvalidKeyError - if the key can't be loaded, or is too weak
        """
        keyring = cls.__new__(cls)
        keyring._set_keys((_load_private_key(pem, password),))  # noqa: SLF001 (alternate constructor)
        return keyring

    def _set_keys(self, keys: tuple[rsa.RSAPrivateKey, ...]) -> None:
        # both the private keys and the public key are replaced in one assignment, so other threads never see a mix of old and new
        public_der = (
            keys[0]
            .public_key()
            .public_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        self._state = (base64.b64encode(public_der).decode(), keys)

    @property
    def public_key(self) -> str:
        """The current public key, which can be shared with anybody."""
        return self._state[0]

    def rotate(self, pem: bytes | None = None, password: bytes | None = None) -> None:
        """Start using a different private key: either the provided one, or a newly generated one.

        Raises:
          IntersectInvalidKeyError - if the provided key can't be used. The current key remains in use.
        """
        new_key = _generate_private_key() if pem is None else _load_private_key(pem, password)
        self._set_keys((new_key, self._state[1][0]))

    def _unwrap(self, encrypted_key: bytes) -> list[bytes]:
        """Decrypt an AES key with every private key which is able to."""
        candidates = []
        for private_key in self._state[1]:
            try:
                candidates.append(private_key.decrypt(encrypted_key, _OAEP))
            except ValueError:
                continue
        return candidates


def encrypt_payload(payload: bytes, recipient_public_key: str, context: bytes) -> bytes:
    """Encrypt a payload so that only the owner of the public key can read it.

    Params:
      payload: the data to encrypt
      recipient_public_key: public key, in the format of IntersectKeyRing.public_key
      context: not secret and not part of the result, but decryption only succeeds with an identical value. This prevents an encrypted payload from being reused in a different message.

    Raises:
      IntersectInvalidKeyError - if the public key can't be used
    """
    public_key = _load_public_key(recipient_public_key)
    aes_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(_NONCE_BYTES)
    encrypted_key = public_key.encrypt(aes_key, _OAEP)
    return b''.join(
        (
            bytes([_FORMAT_VERSION]),
            len(encrypted_key).to_bytes(2, 'big'),
            encrypted_key,
            nonce,
            AESGCM(aes_key).encrypt(nonce, payload, context),
        )
    )


def decrypt_payload(encrypted: bytes, keyring: IntersectKeyRing, context: bytes) -> bytes:
    """Decrypt the result of encrypt_payload().

    Raises:
      IntersectDecryptionError - if the payload was not encrypted for this keyring, was modified, or belongs to a different message
    """
    nonce_start = _KEY_START + int.from_bytes(encrypted[1:_KEY_START], 'big')
    data_start = nonce_start + _NONCE_BYTES
    if encrypted[:1] != bytes([_FORMAT_VERSION]) or len(encrypted) < data_start + _TAG_BYTES:
        raise IntersectDecryptionError
    for aes_key in keyring._unwrap(encrypted[_KEY_START:nonce_start]):  # noqa: SLF001
        try:
            return AESGCM(aes_key).decrypt(
                encrypted[nonce_start:data_start], encrypted[data_start:], context
            )
        except (InvalidTag, ValueError):
            continue
    raise IntersectDecryptionError
