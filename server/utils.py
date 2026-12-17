import hashlib
import hmac
import json
import os
from typing import Any, Optional, Tuple

# Password hashing constants
PBKDF2_ITER = 200_000
SALT_LEN = 16
KEY_LEN = 32


def hash_password(password: str, salt: Optional[bytes] = None) -> Tuple[str, str]:
    """
    Trả về (salt_hex, hash_hex) dùng PBKDF2-HMAC-SHA256.
    """
    if salt is None:
        salt = os.urandom(SALT_LEN)
    pwd = password.encode("utf-8")
    dk = hashlib.pbkdf2_hmac("sha256", pwd, salt, PBKDF2_ITER, dklen=KEY_LEN)
    return salt.hex(), dk.hex()

def verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    salt = bytes.fromhex(salt_hex)
    pwd = password.encode("utf-8")
    dk = hashlib.pbkdf2_hmac("sha256", pwd, salt, PBKDF2_ITER, dklen=KEY_LEN)
    return hmac.compare_digest(dk.hex(), hash_hex)

# AES-GCM encryption
AESGCM: Any
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM

    AESGCM = _AESGCM
    CRYPTO_AVAILABLE = True
except Exception:
    AESGCM = None
    CRYPTO_AVAILABLE = False

AES_GCM_NONCE_LEN = 12
AES_GCM_TAG_LEN = 16
AES_GCM_OVERHEAD = AES_GCM_NONCE_LEN + AES_GCM_TAG_LEN

def generate_session_key() -> bytes:
    """Sinh khóa phiên 32 byte (256-bit)."""
    return os.urandom(32)

def aes_encrypt(plaintext: bytes, key: bytes, aad: Optional[bytes] = None) -> bytes:
    """
    Mã hóa AES-GCM. Gói dữ liệu = nonce(12B) | ciphertext | tag(16B).
    """
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("AES unavailable: install 'cryptography'")
    aes = AESGCM(key)
    nonce = os.urandom(AES_GCM_NONCE_LEN)
    ct = aes.encrypt(nonce, plaintext, associated_data=aad)
    return nonce + ct

def aes_decrypt(blob: bytes, key: bytes, aad: Optional[bytes] = None) -> bytes:
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("AES unavailable: install 'cryptography'")
    if len(blob) < AES_GCM_OVERHEAD:
        raise ValueError("Ciphertext too short")
    aes = AESGCM(key)
    nonce, ct = blob[:AES_GCM_NONCE_LEN], blob[AES_GCM_NONCE_LEN:]
    return aes.decrypt(nonce, ct, associated_data=aad)

# JSON helpers
def read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        return default

def write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
