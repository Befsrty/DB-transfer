"""ALTER-развёртывание (поставка 1В): дифф модели и развёрнутой базы.

Безопасные изменения (добавление и удаление колонок, расширение типа) выполняются
ALTER-командами с сохранением данных; изменения, требующие пересоздания с переливом
(здесь — смена первичного ключа), блокируют развёртывание с понятным сообщением.

Источник — схема altsrc, которую тест создаёт сам; на обычном PostgreSQL тоже идёт.
Запуск: uv run pytest -m db
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dbtransfer.config import load_db_settings
from dbtransfer.db import DbError, connect, server_dialect
from dbtransfer.deploy import ALTER, KEEP, RECREATE_COPY, DeployError, deploy, make_plan
from dbtransfer.generator import TypeRules, generate
from dbtransfer.importers import greenplum

pytestmark = pytest.mark.db

ROOT = Path(__file__).parents[2]
SRC = "altsrc"
PREFIX = "dbtal"
TARGET = f"{PREFIX}_{SRC}"

SOURCE = f"""
CREATE SCHEMA {SRC};
CREATE TABLE {SRC}.items (id integer PRIMARY KEY, name varchar(10), qty integer);
"""


def _target():
    try:
        return connect(load_db_settings(ROOT / ".env"), timeout=5)
    except DbError as e:
        pytest.skip(str(e))


def _drop(conn, *schemas):
    conn.rollback()
    with conn.cursor() as cur:
        for s in schemas:
            cur.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
    conn.commit()


def one(conn, sql: str):
    value = conn.execute(sql).fetchone()[0]
    conn.rollback()
    return value


@pytest.fixture
def db():
    conn = _target()
    _drop(conn, SRC, *(f"{PREFIX}_{x}" for x in ("stg", "md", "dwh", "mart", "meta", SRC)))
    with conn.cursor() as cur:
        cur.execute(SOURCE)
    conn.commit()
    yield conn
    _drop(conn, SRC, *(f"{PREFIX}_{x}" for x in ("stg", "md", "dwh", "mart", "meta", SRC)))
    conn.close()


def _package(conn, rules):
    model = greenplum.import_greenplum(conn=conn, schemas=[SRC])
    model.schema_prefix = PREFIX
    return generate(model, rules, server_dialect(conn))


def test_alter_deploy_keeps_data_and_blocks_unsafe(db):
    rules = TypeRules.load()
    result = deploy(db, _package(db, rules), recreate=True)
    assert result.ok, result.error
    db.execute(f"INSERT INTO {TARGET}.items VALUES (1, 'abc', 5)")
    db.commit()

    # Повторное развёртывание без изменений: всё остаётся как есть, ничего не блокирует
    plan = make_plan(db, _package(db, rules))
    assert not plan.blocked and {i.action for i in plan.items if i.obj.kind == "table"} == {KEEP}

    # Безопасные изменения в источнике: новая колонка, расширение varchar, колонка удалена
    db.execute(f"ALTER TABLE {SRC}.items ADD COLUMN price numeric(10,2), "
               f"ALTER COLUMN name TYPE varchar(40), DROP COLUMN qty")
    db.commit()
    plan = make_plan(db, _package(db, rules))
    item = next(i for i in plan.items if i.obj.name.endswith(".items"))
    assert item.action == ALTER and not plan.blocked
    assert "price" in item.note and "qty" in item.note and "потеряны" in item.note
    result = deploy(db, _package(db, rules))
    assert result.ok, result.error
    cols = {r[0]: r[1] for r in db.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE table_schema = '{TARGET}' AND table_name = 'items'").fetchall()}
    db.rollback()
    assert set(cols) == {"id", "name", "price"} and cols["name"] == "character varying"
    assert one(db, f"SELECT character_maximum_length FROM information_schema.columns "
                   f"WHERE table_schema = '{TARGET}' AND table_name = 'items' AND column_name = 'name'") == 40
    assert one(db, f"SELECT name FROM {TARGET}.items WHERE id = 1") == "abc"  # данные на месте

    # Изменение первичного ключа требует пересоздания с переливом: развёртывание блокируется
    db.execute(f"ALTER TABLE {SRC}.items DROP CONSTRAINT items_pkey, ADD PRIMARY KEY (id, price)")
    db.commit()
    package = _package(db, rules)
    plan = make_plan(db, package)
    item = next(i for i in plan.items if i.obj.name.endswith(".items"))
    assert item.action == RECREATE_COPY and plan.blocked and "первичный ключ" in item.note
    with pytest.raises(DeployError, match="пересоздания таблиц с переливом данных"):
        deploy(db, package)
