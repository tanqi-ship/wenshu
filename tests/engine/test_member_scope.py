"""工作区成员绑定权限（C-14）的双轨验证与对抗测试。

轨道 A：全权限 Scope 的语义链路出数基线。
轨道 B：同一问题在受限、无成员、停用成员、跨工作区、伪造权限下按成员绑定结果出数或拒绝。
"""

from __future__ import annotations

import time

import jwt
import pytest
from fastapi.testclient import TestClient

from app.engine.control.models import WorkspaceMember, WorkspaceRecord
from app.engine.control.repository import ControlRepository
from app.engine.identity import LocalIdentityProvider
from app.engine.identity_binding import MemberBoundIdentityProvider, MemberScopeBinder
from app.engine.identity_jwt import JwtIdentityProvider
from app.engine.principals import demo_principals
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE
from scripts import serve_mcp
from scripts.demo_query import AQ_001_QUESTION
from scripts.serve import build_app

SECRET = "member-binding-test-secret-0123456789abcdef-0123456789abcdef-XYZ"  # 仅测试常量


def _token(subject: str, **extra) -> str:
    claims = {"sub": subject, "iat": int(time.time()), "exp": int(time.time()) + 600, **extra}
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _auth(subject: str, **extra) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(subject, **extra)}"}


def _policy(value: str) -> RowPolicy:
    return RowPolicy(table=TABLE, column="org_no", values=(value,))


B001_SCOPE = Scope.of([TABLE], row_policies=(_policy("B001"),))
B002_SCOPE = Scope.of([TABLE], row_policies=(_policy("B002"),))
FULL_SCOPE = Scope.of([TABLE])


@pytest.fixture
def env(tmp_path, pg_platform_url):
    control = ControlRepository(pg_platform_url)
    control.initialize()
    control.save_workspace(WorkspaceRecord("other", "Other workspace"))
    members = {
        "carol": ("default", "governor"),
        "alice": ("default", "viewer"),
        "bob": ("default", "viewer"),
        "erin": ("default", "viewer"),  # 成员但服务端没配 Scope profile
        "dave": ("other", "owner"),  # 别的 workspace 的 owner，有全量 profile 也不是本 workspace 成员
    }
    for subject, (workspace_id, role) in members.items():
        control.save_member(WorkspaceMember(workspace_id, subject, role))

    binder = MemberScopeBinder(
        control,
        workspace_id="default",
        scopes={
            "carol": FULL_SCOPE,
            "alice": B001_SCOPE,
            "bob": B002_SCOPE,
            "dave": FULL_SCOPE,
        },
    )
    provider = MemberBoundIdentityProvider(JwtIdentityProvider(key=SECRET, algorithms=("HS256",)), binder)
    app = build_app(
        catalog_db=tmp_path / "catalog.sqlite",
        app_db=tmp_path / "app.sqlite",
        session_db=tmp_path / "session.sqlite",
        business_db=tmp_path / "business.sqlite",
        control_url=pg_platform_url,
        identity=provider,
    )
    return type("Env", (), {"client": TestClient(app), "control": control, "binder": binder})()


def _ask(env, headers, **extra):
    return env.client.post(
        "/api/ask", json={"question": AQ_001_QUESTION, "debug": True, **extra}, headers=headers
    )


# --- 双轨验证 ---------------------------------------------------------------


def test_track_a_full_scope_baseline_answers(env) -> None:
    response = _ask(env, _auth("carol"))
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "answer", body
    assert body["result"]["rows"][0][0] == 20210000


def test_track_b_scope_follows_member_and_row_policy_not_client(env) -> None:
    carol = _ask(env, _auth("carol")).json()
    alice = _ask(env, _auth("alice")).json()
    bob = _ask(env, _auth("bob")).json()
    assert alice["result"]["rows"][0][0] == 12660000
    assert alice["result"]["rows"][0][0] < carol["result"]["rows"][0][0]
    assert bob["result"]["rows"][0][0] != alice["result"]["rows"][0][0]
    assert "'B001'" in alice["debug"]["sql"] and "'B002'" not in alice["debug"]["sql"]
    assert "'B001'" not in bob["debug"]["sql"]


def test_non_member_and_missing_scope_profile_fail_closed(env) -> None:
    # dave 在 binder 里有全量 Scope profile，但只是 other 工作区的成员：必须拒绝。
    for subject in ("dave", "erin"):
        response = _ask(env, _auth(subject))
        assert response.status_code == 403, subject
        assert "result" not in response.json()
        # 查询身份不存在时连线程列表也打不开，说明没有发生任何会话写入。
        assert env.client.get("/api/threads", headers=_auth(subject)).status_code == 403


def test_unknown_and_spoofed_headers_are_rejected(env) -> None:
    # 没有 token、只有固定演示头：在 JWT 适配器下不被信任。
    assert env.client.get("/api/threads", headers={"X-Principal": "carol"}).status_code == 401
    bad = _token("alice")[:-5] + "abcde"
    response = env.client.get("/api/threads", headers={"Authorization": f"Bearer {bad}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "IDENTITY_UNRESOLVED"
    assert bad not in response.text


# --- 对抗与权限语义 ----------------------------------------------------------


def test_client_cannot_smuggle_scope_subject_or_role(env) -> None:
    response = _ask(
        env,
        {**_auth("alice", role="owner", can_govern=True), "X-Principal": "carol"},
        scope={"tables": [TABLE], "row_policies": []},
        owner_key="carol",
        subject_id="carol",
        can_govern=True,
    )
    assert response.status_code == 200
    assert response.json()["result"]["rows"][0][0] == 12660000
    # token 自称 role=owner / can_govern=true 不改变治理权限。
    assert env.client.get("/api/catalog", headers=_auth("alice", role="owner")).status_code == 403


def test_governance_follows_role_and_runs_before_body_validation(env) -> None:
    assert env.client.get("/api/catalog", headers=_auth("carol")).status_code == 200
    viewer = env.client.get("/api/catalog", headers=_auth("alice"))
    assert viewer.status_code == 403
    invalid_body = env.client.post("/api/drafts", json={"invalid": 1}, headers=_auth("alice"))
    assert invalid_body.status_code == 403, "middleware 必须先拦权限，不能因为非法 body 变成 400"

    # 实时角色变化：无需换 token 即生效。
    env.control.save_member(WorkspaceMember("default", "alice", "governor"))
    assert env.client.get("/api/catalog", headers=_auth("alice")).status_code == 200
    env.control.save_member(WorkspaceMember("default", "carol", "viewer"))
    assert env.client.get("/api/catalog", headers=_auth("carol")).status_code == 403


def test_disabling_member_or_workspace_revokes_immediately(env) -> None:
    assert _ask(env, _auth("alice")).status_code == 200
    env.control.set_member_enabled("default", "alice", False)
    assert _ask(env, _auth("alice")).status_code == 403
    # 成员关系未删除，重新启用后立即恢复（说明读的是实时事实而非缓存/删除）。
    env.control.set_member_enabled("default", "alice", True)
    assert _ask(env, _auth("alice")).status_code == 200

    env.control.save_workspace(WorkspaceRecord("default", "Default", enabled=False))
    assert _ask(env, _auth("carol")).status_code == 403


def test_inner_principal_scope_and_governance_are_discarded(tmp_path, pg_platform_url) -> None:
    """即使内层是本地 PrincipalRegistry，权限也完全由成员绑定决定。"""
    control = ControlRepository(pg_platform_url)
    control.initialize()
    control.save_member(WorkspaceMember("default", "head-office", "viewer"))
    control.save_member(WorkspaceMember("default", "branch-b001", "owner"))
    binder = MemberScopeBinder(
        control,
        workspace_id="default",
        scopes={"head-office": B001_SCOPE, "branch-b001": FULL_SCOPE},
    )
    provider = MemberBoundIdentityProvider(
        LocalIdentityProvider(demo_principals(TABLE, head_office_extra_tables=("dim_org",))), binder
    )
    app = build_app(
        catalog_db=tmp_path / "catalog.sqlite",
        app_db=tmp_path / "app.sqlite",
        session_db=tmp_path / "session.sqlite",
        business_db=tmp_path / "business.sqlite",
        control_url=pg_platform_url,
        identity=provider,
    )
    client = TestClient(app)
    head = {"X-Principal": "head-office"}
    branch = {"X-Principal": "branch-b001"}
    # head-office 本地是治理员+全量，成员角色是 viewer 且 profile 限 B001：按绑定结果。
    assert client.get("/api/catalog", headers=head).status_code == 403
    head_body = client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=head).json()
    assert head_body["result"]["rows"][0][0] == 12660000
    # branch-b001 本地有行策略，成员角色是 owner 且 profile 为全量：按绑定结果。
    assert client.get("/api/catalog", headers=branch).status_code == 200
    branch_body = client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=branch).json()
    assert branch_body["result"]["rows"][0][0] == 20210000


def test_threads_and_owner_keys_are_isolated_across_workspaces(env) -> None:
    thread_id = env.client.post("/api/threads", json={"title": "alice"}, headers=_auth("alice")).json()[
        "thread_id"
    ]
    assert thread_id not in [
        item["thread_id"] for item in env.client.get("/api/threads", headers=_auth("bob")).json()["threads"]
    ]
    # 同一 subject 在不同工作区下的会话归属键不同。
    env.control.save_member(WorkspaceMember("default", "dave", "viewer"))
    other_binder = MemberScopeBinder(env.control, workspace_id="other", scopes={"dave": FULL_SCOPE})
    assert other_binder.bind("dave").owner_key != env.binder.bind("dave").owner_key


def test_me_identity_reports_bound_membership_and_role(env) -> None:
    body = env.client.get("/api/control/me/identity", headers=_auth("alice")).json()
    assert body["subject_id"] == "alice"
    assert body["principal_id"] == "alice"
    assert {"workspace_id": "default", "role": "viewer"} in body["memberships"]
    # 不是绑定工作区成员的 dave：principal_id 为空，但能看到自己的成员事实。
    dave = env.client.get("/api/control/me/identity", headers=_auth("dave")).json()
    assert dave["principal_id"] == ""
    assert dave["memberships"] == [{"workspace_id": "other", "role": "owner"}]


def test_serve_mcp_resolves_principal_via_identity_layer() -> None:
    with pytest.raises(SystemExit) as error:
        serve_mcp.main(["--principal", "intruder"])
    assert error.value.code == 2


# --- CLI 启动模式（jwt-member） ---------------------------------------------


def _cli_args(tmp_path, control_url: str) -> list[str]:
    return [
        "--domain",
        "bank-mini",
        "--control-url",
        control_url,
        "--catalog-db",
        str(tmp_path / "catalog.sqlite"),
        "--app-db",
        str(tmp_path / "app.sqlite"),
        "--session-db",
        str(tmp_path / "session.sqlite"),
        "--business-db",
        str(tmp_path / "business.sqlite"),
    ]


@pytest.mark.parametrize(
    "extra,env_value",
    [
        (["--identity-mode", "jwt-member"], SECRET),  # 缺 --identity-workspace
        (
            ["--identity-mode", "jwt-member", "--identity-workspace", "default"],
            "",  # 缺密钥环境变量
        ),
        (
            ["--identity-mode", "jwt-member", "--identity-workspace", "default"],
            "short-secret",  # 密钥太短
        ),
    ],
)
def test_cli_jwt_member_fails_startup_without_valid_config(
    monkeypatch, tmp_path, pg_platform_url, extra, env_value
):
    monkeypatch.setenv("WENSHU_JWT_SECRET", env_value)
    monkeypatch.setattr("scripts.serve.uvicorn.run", lambda *a, **kw: pytest.fail("不应启动服务"))
    from scripts.serve import main

    with pytest.raises(SystemExit) as error:
        main(_cli_args(tmp_path, pg_platform_url) + extra)
    assert error.value.code == 2


def test_cli_jwt_member_mode_serves_bound_permissions(monkeypatch, tmp_path, pg_platform_url) -> None:
    control = ControlRepository(pg_platform_url)
    control.initialize()
    control.save_member(WorkspaceMember("default", "branch-b001", "viewer"))
    monkeypatch.setenv("WENSHU_JWT_SECRET", SECRET)
    captured = {}
    monkeypatch.setattr("scripts.serve.uvicorn.run", lambda app, **kw: captured.setdefault("app", app))
    from scripts.serve import main

    args = [
        *_cli_args(tmp_path, pg_platform_url),
        "--identity-mode",
        "jwt-member",
        "--identity-workspace",
        "default",
    ]
    assert main(args) == 0
    client = TestClient(captured["app"])
    member = client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=_auth("branch-b001"))
    assert member.status_code == 200
    assert member.json()["result"]["rows"][0][0] == 12660000
    # branch-b002 有服务端 Scope profile 但不是 default 成员：被拒。
    assert client.get("/api/threads", headers=_auth("branch-b002")).status_code == 403
    # 旧演示头无效。
    assert client.get("/api/threads", headers={"X-Principal": "head-office"}).status_code == 401
