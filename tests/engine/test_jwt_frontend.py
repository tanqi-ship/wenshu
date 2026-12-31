"""jwt-member 前端令牌入口：identity_mode 暴露、页面令牌框与请求头逻辑测试。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient

from app.engine.control import SqliteControlRepository, WorkspaceMember
from app.engine.identity_binding import MemberBoundIdentityProvider, MemberScopeBinder
from app.engine.identity_jwt import JwtIdentityProvider
from app.engine.principals import demo_principals
from app.engine.semantic.bank_mini import TABLE
from scripts.serve import build_app

SECRET = "jwt-frontend-test-secret-0123456789abcdef-0123456789abcdef-X"


def _jwt_provider(control: SqliteControlRepository) -> MemberBoundIdentityProvider:
    control.save_member(WorkspaceMember("default", "alice", "viewer"))
    binder = MemberScopeBinder(
        control,
        workspace_id="default",
        scopes={item: demo_principals(TABLE).resolve("head-office").scope for item in ("alice",)},
    )
    return MemberBoundIdentityProvider(JwtIdentityProvider(key=SECRET, algorithms=("HS256",)), binder)


def _token(subject: str) -> str:
    now = int(time.time())
    return jwt.encode({"sub": subject, "iat": now, "exp": now + 600}, SECRET, algorithm="HS256")


def test_demo_reports_identity_mode_for_local_and_jwt(tmp_path) -> None:
    control_db = tmp_path / "control.sqlite"
    local_app = build_app(
        catalog_db=tmp_path / "local-cat.sqlite",
        app_db=tmp_path / "local-app.sqlite",
        session_db=tmp_path / "local-sess.sqlite",
        business_db=tmp_path / "local-biz.sqlite",
        control_db=control_db,
    )
    assert TestClient(local_app).get("/api/demo").json()["identity_mode"] == "local"
    assert local_app.state.identity_mode == "local"

    control = SqliteControlRepository(control_db)
    provider = _jwt_provider(control)
    jwt_app = build_app(
        catalog_db=tmp_path / "jwt-cat.sqlite",
        app_db=tmp_path / "jwt-app.sqlite",
        session_db=tmp_path / "jwt-sess.sqlite",
        business_db=tmp_path / "jwt-biz.sqlite",
        control_db=control_db,
        identity=provider,
    )
    assert TestClient(jwt_app).get("/api/demo").json()["identity_mode"] == "jwt"
    assert jwt_app.state.identity_mode == "jwt"


def test_chat_page_has_token_box_and_does_not_persist_token_in_localstorage(tmp_path) -> None:
    client = TestClient(
        build_app(
            catalog_db=tmp_path / "c.sqlite",
            app_db=tmp_path / "a.sqlite",
            session_db=tmp_path / "s.sqlite",
            business_db=tmp_path / "b.sqlite",
            control_db=tmp_path / "ctl.sqlite",
        )
    )
    html = client.get("/").text
    assert 'id="token-box" hidden' in html
    assert 'id="token-input"' in html and 'type="password"' in html
    assert "sessionStorage.setItem(TOKEN_STORAGE_KEY, token)" in html
    assert "sessionStorage.removeItem(TOKEN_STORAGE_KEY)" in html
    assert "localStorage.setItem" not in html and "localStorage.getItem" not in html
    # 跳转链接在 jwt 模式不带 principal 参数（鉴权由 Bearer token 承担）。
    assert 'link.href = "/semantics";' in html
    for page in ("semantics.html", "datasources.html", "scans.html", "governance.html"):
        text = (Path(__file__).resolve().parents[2] / "frontend" / page).read_text(encoding="utf-8")
        assert "wenshu.jwtToken" in text and "Bearer " in text, page


def test_build_auth_headers_behavior_via_node() -> None:
    """直接执行页面里的纯函数 buildAuthHeaders，验证三种场景下的头字段边界。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("没有 node，跳过 JS 请求头行为检查")
    html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", html, re.S)
    assert script is not None
    fn = re.search(r"function buildAuthHeaders\(.*?\n\}", script.group(1), re.S)
    assert fn is not None, "未找到 buildAuthHeaders 纯函数"

    driver = (
        fn.group(0)
        + "\n"
        + """
const cases = {
  jwt_with_token: buildAuthHeaders("jwt", "tok-abc", "head-office", {}),
  jwt_no_token_spoof_principal: buildAuthHeaders("jwt", "", "head-office", {"X-Principal": "evil"}),
  local_with_stale_token: buildAuthHeaders("local", "tok-should-not-leak", "branch-b001", {}),
};
console.log(JSON.stringify(cases));
"""
    )
    result = subprocess.run([node, "-e", driver], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    cases = json.loads(result.stdout.strip())

    assert cases["jwt_with_token"]["Authorization"] == "Bearer tok-abc"
    assert "X-Principal" not in cases["jwt_with_token"]
    assert "Authorization" not in cases["jwt_no_token_spoof_principal"]
    assert "X-Principal" not in cases["jwt_no_token_spoof_principal"]
    assert cases["local_with_stale_token"]["X-Principal"] == "branch-b001"
    assert "Authorization" not in cases["local_with_stale_token"]


def test_bearer_requests_work_and_me_identity_matches_query_owner(tmp_path) -> None:
    control_db = tmp_path / "control.sqlite"
    SqliteControlRepository(control_db).initialize()
    provider = _jwt_provider(SqliteControlRepository(control_db))
    app = build_app(
        catalog_db=tmp_path / "c.sqlite",
        app_db=tmp_path / "a.sqlite",
        session_db=tmp_path / "s.sqlite",
        business_db=tmp_path / "b.sqlite",
        control_db=control_db,
        identity=provider,
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_token('alice')}", "X-Principal": "head-office"}
    me = client.get("/api/control/me/identity", headers=headers)
    assert me.status_code == 200 and me.json()["subject_id"] == "alice"
    assert me.json()["principal_id"] == "alice"

    created = client.post("/api/threads", json={"title": "JWT 会话"}, headers=headers)
    assert created.status_code == 200
    threads = client.get("/api/threads", headers={"Authorization": headers["Authorization"]}).json()[
        "threads"
    ]
    assert [item["title"] for item in threads] == ["JWT 会话"]
    # 错误/过期 token 不回落到 X-Principal 指向的 head-office。
    bad = client.get(
        "/api/threads",
        headers={"Authorization": "Bearer bad.token.value", "X-Principal": "head-office"},
    )
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "IDENTITY_UNRESOLVED"
