"""密码哈希：Argon2id（SEC-001）。禁止 MD5/SHA 单次哈希。"""

from __future__ import annotations

import functools
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHash, InvalidHashError, VerificationError
from argon2.low_level import Type

# OWASP 推荐参数：m=64MiB, t=3, p=4
_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256


class PasswordPolicyError(ValueError):
    pass


def validate_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"密码至少 {MIN_PASSWORD_LENGTH} 位")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"密码不能超过 {MAX_PASSWORD_LENGTH} 位")
    classes = sum(
        (
            any(char.islower() for char in password),
            any(char.isupper() for char in password),
            any(char.isdigit() for char in password),
            any(not char.isalnum() for char in password),
        )
    )
    if classes < 3:
        raise PasswordPolicyError("密码需包含小写字母、大写字母、数字、符号中的至少三类")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash or not password:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError, InvalidHash):
        # B-01：argon2 的「格式非法 / 解码失败」都是 VerificationError 的子类，
        # 必须与「口令不匹配」一样收敛为 False —— 否则非法哈希会冒泡成 500，
        # 既泄漏异常文本，又形成账号存在性预言机。
        return False


@functools.lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    """时序对齐用的合法 Argon2id 哈希（每个进程只计算一次）。

    B-01：必须由 :func:`hash_password` 真实生成 —— 手工拼接的哈希会在解码阶段
    立即失败，既不做密钥派生（时序对齐失效），又抛 VerificationError。
    """
    return hash_password(secrets.token_urlsafe(32))


def verify_dummy_password(password: str) -> bool:
    """对任意口令做一次真实 Argon2 校验，用于「用户不存在」路径的时序对齐。"""
    return verify_password(dummy_password_hash(), password)


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (InvalidHashError, InvalidHash):
        return True


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
