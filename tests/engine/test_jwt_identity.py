"""JWT 身份适配器（C-14）的离线测试。

只测认证：subject 必须来自验签通过的 token，token 里的角色声明不得变成权限，
失败一律 401 固定文案且不回传令牌原文。权限推导见 test_member_scope.py。
"""

from __future__ import annotations

import base64
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.api.errors import translate
from app.engine.control.models import WorkspaceMember, WorkspaceRecord
from app.engine.control.repository import SqliteControlRepository
from app.engine.identity import IdentityError, IdentityRequest
from app.engine.identity_jwt import JwtIdentityProvider

SECRET = "local-test-secret-key-0123456789abcdef-ABCDEFGH-0123456789-abcdef"  # 仅测试用，非真实凭据


def _now() -> int:
    return int(time.time())


def _claims(**overrides):
    base = {"sub": "alice", "iat": _now(), "exp": _now() + 600}
    base.update(overrides)
    return base


def _b64(payload: dict) -> str:
    raw = json.dumps(payload).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _encode(claims=None, key=SECRET, algorithm="HS256") -> str:
    return jwt.encode(claims or _claims(), key=key, algorithm=algorithm)


def _bearer(token: str) -> IdentityRequest:
    return IdentityRequest({"Authorization": f"Bearer {token}"})


def test_hs256_token_yields_subject_without_granting_scope() -> None:
    provider = JwtIdentityProvider(key=SECRET, algorithms=("HS256",))
    token = _encode(_claims(role="owner", can_govern=True, scope={"tables": ["secret_table"]}))
    identity = provider.resolve(_bearer(token))
    assert identity.subject_id == "alice"
    # 认证层不发查询权限：principal 为空，token 自称的 role/scope 不生效。
    assert identity.principal is None
    with pytest.raises(IdentityError) as error:
        identity.query_principal()
    assert error.value.code == "QUERY_PRINCIPAL_MISSING"


def test_rs256_public_key_verifies_locally_signed_token() -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    provider = JwtIdentityProvider(key=public_pem, algorithms=("RS256",), issuer="wenshu-local")
    token = _encode(_claims(iss="wenshu-local"), key=private_pem, algorithm="RS256")
    assert provider.resolve(_bearer(token)).subject_id == "alice"
    # 缺 iss 但配了 issuer：必须拒绝。
    with pytest.raises(IdentityError) as error:
        provider.resolve(_bearer(_encode(_claims(), key=private_pem, algorithm="RS256")))
    assert error.value.code == "IDENTITY_UNRESOLVED"


def test_bad_tokens_all_fail_closed_without_leaking_token_text() -> None:
    provider = JwtIdentityProvider(
        key=SECRET, algorithms=("HS256",), issuer="wenshu-local", audience="wenshu"
    )
    valid_claims = _claims(iss="wenshu-local", aud="wenshu")
    unsigned_none = _b64({"alg": "none", "typ": "JWT"}) + "." + _b64(valid_claims) + "."
    bad_tokens = [
        _encode(valid_claims, key="wrong-secret-key-0123456789abcdef-0123456789ABCDEFG", algorithm="HS256"),
        _encode(_claims(iss="wenshu-local", aud="wenshu", exp=_now() - 60)),
        _encode({"sub": "alice", "iss": "wenshu-local", "aud": "wenshu"}),  # 缺 exp
        _encode(_claims(iss="wenshu-local", aud="wenshu", sub="   ")),
        _encode(_claims(iss="wenshu-local", aud="wenshu", sub=123)),
        _encode(_claims(iss="wenshu-local", aud="wenshu", nbf=_now() + 3600)),
        _encode(_claims(iss="evil-issuer", aud="wenshu")),
        _encode(_claims(iss="wenshu-local", aud="other-aud")),
        _encode(valid_claims, algorithm="HS512"),  # 未登记的算法
        unsigned_none,
        "not-a-jwt",
        "abc.def",
        "",
    ]
    for token in bad_tokens:
        with pytest.raises(IdentityError) as error:
            provider.resolve(_bearer(token))
        assert error.value.code == "IDENTITY_UNRESOLVED"
        translated = translate(error.value)
        assert translated.status == 401
        if token:
            assert token not in str(error.value)
            assert token not in translated.message

    # 头缺失或不是 Bearer 也拒绝。
    for headers in ({}, {"Authorization": f"Basic {SECRET}"}, {"Authorization": f"Bearer {SECRET} extra"}):
        with pytest.raises(IdentityError) as error:
            provider.resolve(IdentityRequest(headers))
        assert error.value.code == "IDENTITY_UNRESOLVED"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"key": SECRET, "algorithms": ("none",)},
        {"key": SECRET, "algorithms": ()},
        {"key": SECRET, "algorithms": ("HS256", "RS256")},
        {"key": "   ", "algorithms": ("HS256",)},
        {"key": SECRET, "algorithms": ("HS256",), "jwks_url": "https://example.invalid/jwks.json"},
        {"key": SECRET, "algorithms": ("HS256",), "issuer": ""},
        {"key": SECRET, "algorithms": ("HS256",), "leeway_s": -5},
        {"key": "too-short-key", "algorithms": ("HS256",)},
    ],
)
def test_invalid_jwt_configuration_is_rejected(kwargs) -> None:
    with pytest.raises(IdentityError) as error:
        JwtIdentityProvider(**kwargs)
    assert error.value.code == "IDENTITY_CONFIG_INVALID"
    assert translate(error.value).status == 500


def test_memberships_come_from_control_store_not_token(tmp_path) -> None:
    control = SqliteControlRepository(tmp_path / "control.sqlite")
    control.save_workspace(WorkspaceRecord("acme", "Acme"))
    control.save_member(WorkspaceMember("acme", "alice", "viewer"))
    provider = JwtIdentityProvider(key=SECRET, algorithms=("HS256",), control=control)
    identity = provider.resolve(_bearer(_encode(_claims(role="owner"))))
    assert [(m.workspace_id, m.role) for m in identity.memberships] == [("acme", "viewer")]
