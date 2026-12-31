"""Chinook 域装配的离线边界：principal 隔离、缺目录/缺 DSN 不回退银行。"""

from __future__ import annotations

import pytest

from app.engine.principals import chinook_principals
from app.engine.semantic.loading import LoadingError
from scripts.serve import build_chinook_app, main


def test_chinook_principals_are_separate_and_scoped() -> None:
    registry = chinook_principals()
    public = registry.public_view()
    assert [item["principal_id"] for item in public] == [
        "chinook-manager",
        "chinook-no-access",
        "chinook-us",
    ]
    assert all("scope" not in item for item in public)
    assert all(not str(item["principal_id"]).startswith("head-office") for item in public)

    manager = registry.resolve("chinook-manager")
    assert manager.can_govern is True
    assert {"invoice", "customer", "employee"} <= set(manager.scope.tables)

    restricted = registry.resolve("chinook-us")
    assert restricted.can_govern is False
    assert {"invoice", "customer"} <= set(restricted.scope.tables)
    policies = restricted.scope.policies_for("customer")
    assert len(policies) == 1
    assert policies[0].column == "country"
    assert policies[0].values == ("USA",)

    no_access = registry.resolve("chinook-no-access")
    assert no_access.can_govern is False
    assert not no_access.scope


def test_chinook_app_requires_a_published_catalog(tmp_path, pg_platform_url) -> None:
    with pytest.raises(LoadingError):
        build_chinook_app(
            catalog_db=tmp_path / "empty.sqlite",
            app_db=tmp_path / "app.sqlite",
            session_db=tmp_path / "session.sqlite",
            dsn="postgresql://example",
            control_url=pg_platform_url,
        )


def test_chinook_startup_requires_dsn(monkeypatch, tmp_path, pg_platform_url) -> None:
    monkeypatch.delenv("WENSHU_CHINOOK_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as error:
        main(["--domain", "chinook", "--control-url", pg_platform_url])
    assert error.value.code == 2


def test_chinook_rejects_business_db_argument(monkeypatch, pg_platform_url) -> None:
    monkeypatch.delenv("WENSHU_CHINOOK_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as error:
        main(
            [
                "--domain",
                "chinook",
                "--control-url",
                pg_platform_url,
                "--business-db",
                "business.sqlite",
            ]
        )
    assert error.value.code == 2
