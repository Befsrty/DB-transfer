"""Версии структуры и откат (поставка 1В, инкремент 3): снимок в meta.deploy_objects,
пакет-призрак из снимка и revert — без базы, на подставном подключении."""

from __future__ import annotations

import pytest

from dbtransfer import deploy as deploy_mod
from dbtransfer.deploy import DeployError, DeployResult, deployed_versions, revert, snapshot_package
from dbtransfer.generator import Package

# Снимок версии 2: схема, таблица с колонками и ключом, функция без структуры
SNAPSHOT_V2 = [
    (0, "dbt_dwh", "schemas", "schema", [], [], "", "CREATE SCHEMA IF NOT EXISTS dbt_dwh;"),
    (5, "dbt_dwh.sales", "adso", "table", [["doc_number", "varchar(10)"], ["net_value", "numeric(15,2)"]],
     ["doc_number"], "(doc_number)", "CREATE TABLE dbt_dwh.sales (...);"),
    (9, "dbt_dwh.activate_sales()", "activation", "function", [], [], "", "CREATE OR REPLACE FUNCTION ...;"),
]
# deploy_id, объектов, таблиц, развёрнуто — как читает deployed_versions
VERSIONS = [(3, 12, 6, "2026-12-04 10:00:00"), (2, 11, 5, "2026-12-03 10:00:00"),
            (1, 10, 5, "2026-12-01 10:00:00")]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        if "to_regclass" in query:
            self.result = [(self.conn.has_snapshot_table,)]
        elif "GROUP BY o.deploy_id" in query:
            self.result = list(self.conn.versions)
        elif "WHERE deploy_id = %s" in query:
            self.result = list(self.conn.snapshots[params[0]])
        else:
            raise AssertionError(f"неожиданный запрос: {query}")
        return self

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result


class FakeConn:
    def __init__(self, versions=(), snapshots=None, has_snapshot_table=True):
        self.versions = versions
        self.snapshots = snapshots or {}
        self.has_snapshot_table = has_snapshot_table

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        pass


def _package() -> Package:
    return Package("demo", "hash", "greenplum")


def test_deployed_versions():
    versions = deployed_versions(FakeConn(VERSIONS), _package())
    assert [v.deploy_id for v in versions] == [3, 2, 1]  # новые первыми
    assert versions[0].objects == 12 and versions[0].tables == 6
    assert versions[0].deployed_at == "2026-12-04 10:00:00"


def test_deployed_versions_without_snapshot_table():
    assert deployed_versions(FakeConn(has_snapshot_table=False), _package()) == []


def test_snapshot_package_restores_structure():
    ghost = snapshot_package(_package(), SNAPSHOT_V2)
    assert [o.kind for o in ghost.objects] == ["schema", "table", "function"]
    table = ghost.objects[1]
    assert table.name == "dbt_dwh.sales" and table.group == "adso"
    assert table.columns == [("doc_number", "varchar(10)"), ("net_value", "numeric(15,2)")]
    assert table.primary_key == ["doc_number"] and table.distribution == "(doc_number)"
    assert table.sql == "CREATE TABLE dbt_dwh.sales (...);"


def test_revert_errors():
    with pytest.raises(DeployError, match="нет развёртываний"):
        revert(FakeConn(), _package())
    with pytest.raises(DeployError, match="только одна версия"):
        revert(FakeConn(VERSIONS[:1]), _package())
    with pytest.raises(DeployError, match="версия 99 не найдена"):
        revert(FakeConn(VERSIONS, {2: SNAPSHOT_V2}), _package(), deploy_id=99)
    with pytest.raises(DeployError, match="текущая"):
        revert(FakeConn(VERSIONS, {3: SNAPSHOT_V2}), _package(), deploy_id=3)


def test_revert_defaults_to_previous_version(monkeypatch):
    deployed = []
    monkeypatch.setattr(deploy_mod, "deploy",
                        lambda conn, package, out_dir=None: deployed.append(package)
                        or DeployResult(4, None, True))
    conn = FakeConn(VERSIONS, {2: SNAPSHOT_V2})
    target, result = revert(conn, _package())
    assert target == 2 and result.ok
    assert [o.name for o in deployed[0].objects] == ["dbt_dwh", "dbt_dwh.sales", "dbt_dwh.activate_sales()"]


def test_revert_to_chosen_version(monkeypatch):
    deployed = []
    monkeypatch.setattr(deploy_mod, "deploy",
                        lambda conn, package, out_dir=None: deployed.append(package)
                        or DeployResult(4, None, True))
    conn = FakeConn(VERSIONS, {2: SNAPSHOT_V2, 1: SNAPSHOT_V2})
    target, _ = revert(conn, _package(), deploy_id=1)
    assert target == 1 and deployed
