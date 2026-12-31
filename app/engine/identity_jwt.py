"""JWT 身份适配器（C-14）。

定位：**只负责认证**，回答"你是谁"。本适配器返回的 :class:`Identity` 里 ``principal``
恒为 ``None``，token 里自称的 ``role`` / ``scope`` / 权限等声明一律不读进权限。要用于
问数，必须由上层的成员绑定（``MemberBoundIdentityProvider``）推导服务端 Scope 与治理权限。

**不连外部服务。** 只支持用本地密钥离线验签（HS256 / RS256 / ES256 / EdDSA），默认不拉
JWKS。配置了 ``jwks_url`` 会直接报配置错误，绝不静默忽略或发起网络请求。
"""

from __future__ import annotations

from collections.abc import Sequence

import jwt

from app.engine.control.repository import SqliteControlRepository
from app.engine.identity import Identity, IdentityError, IdentityRequest

#: 允许登记的算法。``none`` 不在其中，任何大小写变体都会被拒绝。
ALLOWED_JWT_ALGORITHMS = frozenset({"HS256", "RS256", "ES256", "EdDSA"})

_UNRESOLVED_MESSAGE = "身份凭据无效或缺失。"


def _unresolved() -> IdentityError:
    # 统一固定文案：不带令牌原文、不带验签失败原因，避免把内部信息或凭据带给客户端。
    return IdentityError("IDENTITY_UNRESOLVED", _UNRESOLVED_MESSAGE)


def _family(algorithm: str) -> str:
    if algorithm.startswith("HS"):
        return "hmac"
    if algorithm.startswith("RS"):
        return "rsa"
    if algorithm.startswith("ES"):
        return "ec"
    return "ed"


class JwtIdentityProvider:
    """从 ``Authorization: Bearer <token>`` 解析可信 subject。

    参数均为服务端配置：``key`` 为 HMAC 密钥或公钥（PEM 字符串/字节）；``algorithms``
    是显式允许的算法列表（同一密钥类型族内）；``issuer`` / ``audience`` 配了就强制校验，
    不配则不强制。``exp`` 与 ``sub`` 永远必填。
    """

    #: 告诉页面应走 Bearer Token 输入而不是 X-Principal 下拉框。
    frontend_auth_mode = "jwt"

    def __init__(
        self,
        *,
        key: str | bytes,
        algorithms: Sequence[str] = ("RS256",),
        issuer: str | None = None,
        audience: str | None = None,
        control: SqliteControlRepository | None = None,
        jwks_url: str | None = None,
        leeway_s: float = 0,
    ) -> None:
        if jwks_url is not None and jwks_url != "":
            raise IdentityError("IDENTITY_CONFIG_INVALID", "JWKS 拉取未实现，只支持本地密钥验签。")
        if not isinstance(key, (str, bytes)) or not key.strip():
            raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT 验签密钥不能为空。")
        if not isinstance(algorithms, (list, tuple)) or not algorithms:
            raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT algorithms 不能为空。")
        names: list[str] = []
        for algorithm in algorithms:
            if not isinstance(algorithm, str) or algorithm not in ALLOWED_JWT_ALGORITHMS:
                raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT algorithm 不在允许清单内。")
            names.append(algorithm)
        if len({_family(name) for name in names}) != 1:
            # 防止 HMAC 密钥被当成非对称公钥用之类的算法混淆。
            raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT algorithms 不能混用不同密钥类型。")
        if _family(names[0]) == "hmac":
            raw_key = key.encode("utf-8") if isinstance(key, str) else key
            if len(raw_key) < 32:
                raise IdentityError("IDENTITY_CONFIG_INVALID", "HMAC 密钥长度不能少于 32 字节。")
        for value in (issuer, audience):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT issuer/audience 必须是非空字符串。")
        if type(leeway_s) not in (int, float) or leeway_s < 0:
            raise IdentityError("IDENTITY_CONFIG_INVALID", "JWT leeway_s 必须是非负数。")
        self._key = key
        self._algorithms = tuple(names)
        self._issuer = issuer
        self._audience = audience
        self._leeway_s = float(leeway_s)
        self._control = control

    def resolve(self, request: IdentityRequest) -> Identity:
        raw = request.header("Authorization").strip()
        scheme, _, token = raw.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token or any(ch.isspace() for ch in token):
            raise _unresolved()
        try:
            claims = jwt.decode(
                token,
                key=self._key,
                algorithms=list(self._algorithms),
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway_s,
                options={
                    "require": ["exp", "sub"],
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iss": self._issuer is not None,
                    "verify_aud": self._audience is not None,
                    "verify_signature": True,
                },
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            raise _unresolved() from None
        if not isinstance(claims, dict):
            raise _unresolved()
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise _unresolved()
        subject_id = subject.strip()
        memberships = self._control.memberships_for_subject(subject_id) if self._control is not None else ()
        # principal 恒为 None：查询 Scope 不来自 token，也不由认证层凭空生成。
        return Identity(subject_id=subject_id, memberships=memberships, principal=None)
