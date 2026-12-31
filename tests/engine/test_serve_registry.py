"""批次 5：`--domain <domain_id>` 走控制注册表的装配路径。

重点：注册表命中与未命中两条路径、启动失败不回退银行、principal 集合
按 `principal_set` 选择、显式路径参数仍走旧硬编码（向后兼容）。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.engine.control import (
    ControlError,
    ControlRepository,
    DataSourceConnection,
    DomainRecord,
)
from app.engine.principals import PrincipalError, chinook_principals, demo_principals
from app.engine.semantic.loading import LoadingError
from scripts.bootstrap_demo import bootstrap as bootstrap_bank
from scripts.seed_sqlite_business import seed_business
from scripts.serve import (
    DEFAULT_CASSETTES,
    PRINCIPAL_SETS,
    build_registered_app,
    main,
)

HEAD = {"X-Principal": "head-office"}
B001 = {"X-Principal": "branch-b001"}


def _register_bank(tmp_path: Path, control_url: str, *, cassettes=DEFAULT_CASSETTES) -> SimpleNamespace:
    """在临时平台 PG 库里注册一个完整的 bank-mini 域，返回可拼装配的参数。"""
    catalog_db = tmp_path / "catalog.sqlite"
    assert bootstrap_bank(catalog_db, target=control_url) == 0
    business_db = tmp_path / "business.sqlite"
    seed_business(business_db)
    control = ControlRepository(control_url)
    control.initialize()
    control.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="银行演示域",
            domain_code="bank-mini",
            catalog_db=str(catalog_db),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
            cassettes=tuple(str(path) for path in cassettes),
        )
    )
    control.save_connection(
        DataSourceConnection(
            source_id="demo-domain",
            domain_id="bank-mini",
            kind="sqlite",
            dsn=str(business_db),
            default_schema="main",
        )
    )
    return SimpleNamespace(control_url=control_url, control=control, catalog_db=catalog_db)


def _build(env: SimpleNamespace):
    record = env.control.domain("bank-mini")
    connection = env.control.connection(record.source_id)
    return build_registered_app(
        domain=record,
        connection=connection,
        cassettes=[Path(path) for path in record.cassettes],
        control=env.control,
    )


# --- 注册表命中 ---------------------------------------------------------------


def test_registry_hit_assembles_from_record(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    app = _build(env)
    client = TestClient(app)
    demo = client.get("/api/demo").json()
    assert demo["catalog_revision"] == "bank-mini-v1"
    assert demo["domain"] == "bank-mini"
    # 聊天页对 questions 直接 forEach；缺键会让整页在浏览器里崩掉。
    assert isinstance(demo["questions"], list) and demo["questions"]
    assert all({"question", "note"} <= set(item) for item in demo["questions"])
    response = client.post("/api/ask", json={"question": "2026年4月末全行贷款余额是多少？"}, headers=HEAD)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["rows"] == [[20210000.0]]


def test_registered_app_requires_the_callers_control_repository(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    record = env.control.domain("bank-mini")
    connection = env.control.connection(record.source_id)
    with pytest.raises(ValueError, match="control"):
        build_registered_app(
            domain=record,
            connection=connection,
            cassettes=[Path(path) for path in record.cassettes],
        )


def test_demo_questions_cover_both_domains_and_unknown_is_empty() -> None:
    from scripts.serve import _demo_questions

    chinook = _demo_questions("chinook")
    assert chinook[0]["question"] == "2021年1月1日至2025年12月31日销售额是多少？"
    assert _demo_questions("bank-mini")
    assert _demo_questions("some-new-domain") == []


def test_registry_principal_set_selects_factory() -> None:
    assert PRINCIPAL_SETS["demo-bank"]().resolve("head-office").can_govern is True
    chinook = PRINCIPAL_SETS["chinook"]()
    assert chinook.resolve("chinook-manager").can_govern is True
    with pytest.raises(PrincipalError):
        chinook.resolve("head-office")


def test_registry_rejects_principal_set_mismatch(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    record = env.control.domain("bank-mini")
    bad = replace(record, principal_set="unknown-set")
    connection = env.control.connection(record.source_id)
    with pytest.raises(ValueError, match="principal_set"):
        build_registered_app(domain=bad, connection=connection, cassettes=DEFAULT_CASSETTES)


def test_registry_rejects_source_id_mismatch(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    record = env.control.domain("bank-mini")
    bad = replace(record, source_id="wrong-source")
    connection = env.control.connection(record.source_id)
    with pytest.raises(ValueError, match="source_id"):
        build_registered_app(domain=bad, connection=connection, cassettes=DEFAULT_CASSETTES)


# --- 启动失败：不回退银行 -----------------------------------------------------


def test_registry_fails_when_catalog_not_published(tmp_path, pg_platform_url) -> None:
    """未发布语义：注册表路径必须报错，不能回退或自动 bootstrap。"""
    catalog_db = tmp_path / "catalog.sqlite"
    control = ControlRepository(pg_platform_url)
    control.initialize()
    control.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="银行演示域",
            domain_code="bank-mini",
            catalog_db=str(catalog_db),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
            cassettes=tuple(str(path) for path in DEFAULT_CASSETTES),
        )
    )
    control.save_connection(
        DataSourceConnection(
            source_id="demo-domain",
            domain_id="bank-mini",
            kind="sqlite",
            dsn=str(tmp_path / "business.sqlite"),
            default_schema="main",
        )
    )
    record = control.domain("bank-mini")
    with pytest.raises(LoadingError, match="NO_CURRENT_REVISION"):
        build_registered_app(
            domain=record,
            connection=control.connection("demo-domain"),
            cassettes=DEFAULT_CASSETTES,
            control=control,
        )


def test_registry_fails_when_cassette_missing(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    record = env.control.domain("bank-mini")
    with pytest.raises(RuntimeError, match="cassette"):
        build_registered_app(
            domain=record,
            connection=env.control.connection("demo-domain"),
            cassettes=[tmp_path / "missing-cassette.json"],
            control=env.control,
        )


def test_main_registry_hits_control_db(tmp_path, pg_platform_url, monkeypatch) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    started = {}

    def fake_uvicorn(app, **kwargs):
        started["app"] = app

    monkeypatch.setattr("scripts.serve.uvicorn.run", fake_uvicorn)
    # 不带任何 --*-db 参数：应走注册表。
    code = main(["--domain", "bank-mini", "--control-url", env.control_url])
    assert code == 0
    client = TestClient(started["app"])
    assert client.get("/api/demo").json()["domain"] == "bank-mini"


def test_main_unknown_domain_without_registry_is_rejected(tmp_path, pg_platform_url) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--domain", "not-a-domain", "--control-url", pg_platform_url])
    assert error.value.code == 2


def test_main_explicit_db_paths_bypass_registry(tmp_path, pg_platform_url, monkeypatch) -> None:
    """显式给了 --catalog-db 等路径时走旧的硬编码装配，注册表里的记录不影响它。"""
    env = _register_bank(tmp_path, pg_platform_url)
    started = {}

    def fake_uvicorn(app, **kwargs):
        started["app"] = app

    monkeypatch.setattr("scripts.serve.uvicorn.run", fake_uvicorn)
    alt_dir = tmp_path / "alt"
    alt_dir.mkdir()
    code = main(
        [
            "--domain",
            "bank-mini",
            "--control-url",
            env.control_url,
            "--catalog-db",
            str(alt_dir / "catalog.sqlite"),
            "--app-db",
            str(alt_dir / "app.sqlite"),
            "--session-db",
            str(alt_dir / "session.sqlite"),
            "--business-db",
            str(alt_dir / "business.sqlite"),
        ]
    )
    assert code == 0
    # 旧路径会自动 bootstrap 并 seed 业务库，说明确实没走注册表里的那条目录。
    client = TestClient(started["app"])
    assert client.get("/api/demo").json()["catalog_revision"] == "bank-mini-v1"


def test_main_fails_when_registered_domain_disabled(tmp_path, pg_platform_url) -> None:
    env = _register_bank(tmp_path, pg_platform_url)
    record = env.control.domain("bank-mini")
    disabled = replace(record, enabled=False)
    env.control.save_domain(disabled)
    with pytest.raises(SystemExit) as error:
        main(["--domain", "bank-mini", "--control-url", env.control_url])
    assert error.value.code == 2


def test_registered_domain_lookup_fails_closed_when_platform_db_unmigrated() -> None:
    from scripts.serve import _registered_domain

    # 指向不存在的 database：平台库不可用时绝不静默回退到内置演示域。
    bad_url = (
        "postgresql+psycopg://wenshu:wenshu_local_password@127.0.0.1:5435/wenshu_missing_db_never_exists"
    )
    repo = ControlRepository(bad_url)
    try:
        with pytest.raises(ControlError):
            _registered_domain(repo, "bank-mini")
    finally:
        repo.close()


def test_registry_chinook_principals_are_domain_specific(tmp_path) -> None:
    assert chinook_principals().resolve("chinook-manager").can_govern is True
    with pytest.raises(PrincipalError):
        demo_principals("qa_loan_acc_detail").resolve("chinook-manager")
