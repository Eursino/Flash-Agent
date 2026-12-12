"""SecretRef 加密存储（SEC-004）：AES-256-GCM + 外部主密钥 + key_version。

约束（需求 §5.5 / §8.2）：

- SQLite 只保存密文（``encrypted_value``）、``nonce``、``key_version`` 和算法元数据；
- 主密钥由容器外部注入（环境变量 ``FA_MASTER_KEY``），**不写入数据库、不随备份导出**；
- 主密钥可以是 32 字节 base64，也可以是至少 32 字符的口令（用 HKDF-SHA256 派生）；
- 轮换时保留旧版本密钥：``FA_MASTER_KEY_PREVIOUS`` + ``FA_MASTER_KEY_PREVIOUS_VERSION``，
  保证旧密文可读、可被 ``rekey`` 重新加密到新版本。
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ALGORITHM = "AES-256-GCM"
NONCE_BYTES = 12
_HKDF_SALT = b"flashagent-secretbox-v1"
_HKDF_INFO = b"fa_secrets/encryption"


class SecretKeyUnavailable(RuntimeError):
    """未注入主密钥。生产环境必须配置，否则拒绝任何密钥读写。"""


class SecretDecryptError(RuntimeError):
    """密文损坏或主密钥版本不匹配。"""


@dataclass(frozen=True, slots=True)
class MasterKey:
    version: int
    key: bytes


def _derive(raw: str, version: int) -> bytes:
    value = raw.strip()
    if not value:
        raise SecretKeyUnavailable("主密钥为空")
    candidate: bytes | None = None
    try:
        decoded = base64.b64decode(value, validate=True)
        if len(decoded) == 32:
            candidate = decoded
    except (binascii.Error, ValueError):
        candidate = None
    if candidate is None:
        if len(value) < 32:
            raise SecretKeyUnavailable("FA_MASTER_KEY 至少 32 字符（或 32 字节 base64）")
        candidate = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT, info=_HKDF_INFO
        ).derive(value.encode("utf-8"))
    # 用版本号做一次轻量绑定，避免不同版本的派生结果相同（轮换语义更清晰）
    if version == 1:
        return candidate
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT + str(version).encode("ascii"),
        info=_HKDF_INFO,
    ).derive(candidate)


def load_master_keys(environ: dict[str, str] | None = None) -> dict[int, MasterKey]:
    """读取当前与上一版本主密钥；缺失当前密钥时抛 ``SecretKeyUnavailable``。"""
    env = os.environ if environ is None else environ
    current_raw = env.get("FA_MASTER_KEY", "")
    if not current_raw:
        raise SecretKeyUnavailable(
            "未注入 FA_MASTER_KEY（主密钥必须由容器外部提供，不能写入数据库或备份）"
        )
    current_version = int(env.get("FA_MASTER_KEY_VERSION", "1") or 1)
    keys = {current_version: MasterKey(current_version, _derive(current_raw, current_version))}
    previous_raw = env.get("FA_MASTER_KEY_PREVIOUS", "")
    if previous_raw:
        previous_version = int(env.get("FA_MASTER_KEY_PREVIOUS_VERSION", "0") or 0)
        if previous_version <= 0 or previous_version == current_version:
            raise SecretKeyUnavailable("FA_MASTER_KEY_PREVIOUS_VERSION 非法")
        if previous_version > current_version:
            # MINOR-2：上一版密钥的版本号必须**严格小于**当前版本，否则 current_key()
            # 的 max(resolved) 会选中上一版密钥去加密新数据（变相把旧密钥当主密钥用）。
            raise SecretKeyUnavailable(
                "FA_MASTER_KEY_PREVIOUS_VERSION 必须小于 FA_MASTER_KEY_VERSION"
            )
        keys[previous_version] = MasterKey(
            previous_version, _derive(previous_raw, previous_version)
        )
    return keys


@lru_cache(maxsize=1)
def cached_master_keys() -> dict[int, MasterKey]:
    return load_master_keys()


def reset_key_cache() -> None:
    cached_master_keys.cache_clear()


def current_key(keys: dict[int, MasterKey] | None = None) -> MasterKey:
    resolved = keys or cached_master_keys()
    return resolved[max(resolved)]


def encrypt(value: str, *, keys: dict[int, MasterKey] | None = None) -> tuple[bytes, bytes, int]:
    """返回 ``(ciphertext, nonce, key_version)``；每次加密都使用新的随机 nonce。"""
    key = current_key(keys)
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key.key).encrypt(nonce, value.encode("utf-8"), None)
    return ciphertext, nonce, key.version


def decrypt(
    ciphertext: bytes, nonce: bytes, key_version: int, *, keys: dict[int, MasterKey] | None = None
) -> str:
    resolved = keys or cached_master_keys()
    key = resolved.get(key_version)
    if key is None:
        raise SecretDecryptError(
            f"缺少 key_version={key_version} 的主密钥（轮换时需配置 FA_MASTER_KEY_PREVIOUS）"
        )
    try:
        return AESGCM(key.key).decrypt(nonce, ciphertext, None).decode("utf-8")
    except InvalidTag as exc:
        raise SecretDecryptError("密文校验失败（主密钥不匹配或数据被篡改）") from exc
