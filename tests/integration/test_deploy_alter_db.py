"""ALTER-развёртывание (поставка 1В): дифф модели и развёрнутой базы.

Безопасные изменения (добавление и удаление колонок, расширение типа) выполняются
ALTER-командами с сохранением данных; несовместимые (здесь — смена первичного ключа) —
пересозданием таблицы с переливом данных общих колонок. Каждое успешное развёртывание
пишет снимок структуры в meta.deploy_objects: по ним показываются версии и делается
откат на предыдущую версию (revert).

Источник — схема altsrc, которую тест создаёт сам; на обычном PostgreSQL тоже идёт.
Запуск: uv run pytest -m db
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dbtransfer.config import load_db_settings
from dbtransfer.db import DbError, connect, server_dialect
from dbtransfer.deploy import ALTER, KEEP, RECREATE_COPY, deploy, deployed_versions, make_plan, revert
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


def test_alter_deploy_keeps_data(db):
    rules = TypeRules.load()
    result = deploy(db, _package(db, rules), recreate=True)
    assert result.ok, result.error
    db.execute(f"INSERT INTO {TARGET}.items VALUES (1, 'abc', 5)")
    db.commit()

    # Повторное развёртывание без изменений: всё остаётся как есть
    plan = make_plan(db, _package(db, rules))
    assert {i.action for i in plan.items if i.obj.kind == "table"} == {KEEP}

    # Безопасные изменения в источнике: новая колонка, расширение varchar, колонка удалена
    db.execute(f"ALTER TABLE {SRC}.items ADD COLUMN price numeric(10,2), "
               f"ALTER COLUMN name TYPE varchar(40), DROP COLUMN qty")
    db.commit()
    plan = make_plan(db, _package(db, rules))
    item = next(i for i in plan.items if i.obj.name.endswith(".items"))
    assert item.action == ALTER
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


def test_recreate_copy_keeps_common_columns(db):
    rules = TypeRules.load()
    result = deploy(db, _package(db, rules), recreate=True)
    assert result.ok, result.error
    db.execute(f"INSERT INTO {TARGET}.items VALUES (1, 'abc', 5)")
    db.commit()

    # Смена первичного ключа: пересоздание с переливом, данные общих колонок сохраняются.
    # DROP и ADD отдельными командами: Greengage 6 в одном ALTER сначала создаёт индекс
    # нового ключа на сегментах и падает на совпадении имени items_pkey.
    db.execute(f"ALTER TABLE {SRC}.items DROP CONSTRAINT items_pkey")
    db.execute(f"ALTER TABLE {SRC}.items ADD PRIMARY KEY (id, qty)")
    db.commit()
    package = _package(db, rules)
    plan = make_plan(db, package)
    item = next(i for i in plan.items if i.obj.name.endswith(".items"))
    assert item.action == RECREATE_COPY and "первичный ключ" in item.note
    assert "перелив 3 из 3 колонок" in item.note
    result = deploy(db, package)
    assert result.ok, result.error
    assert one(db, f"SELECT name FROM {TARGET}.items WHERE id = 1") == "abc"
    pk = [r[0] for r in db.execute(
        "SELECT a.attname FROM pg_constraint c"
        " JOIN unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) ON true"
        " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum"
        f" WHERE c.conrelid = '{TARGET}.items'::regclass AND c.contype = 'p' ORDER BY k.ord").fetchall()]
    db.rollback()
    assert pk == ["id", "qty"]
    # Снимок структуры записан: в нём и таблица items с новым ключом
    rows = one(db, f"SELECT count(*) FROM {PREFIX}_meta.deploy_objects"
                   f" WHERE deploy_id = {result.deploy_id} AND object_name LIKE '%.items'")
    assert rows > 0


def test_versions_and_revert(db):
    rules = TypeRules.load()
    first = deploy(db, _package(db, rules), recreate=True)
    assert first.ok, first.error
    db.execute(f"INSERT INTO {TARGET}.items VALUES (1, 'abc', 5)")
    db.commit()

    # Вторая версия: расширили name, добавили price
    db.execute(f"ALTER TABLE {SRC}.items ADD COLUMN price numeric(10,2), ALTER COLUMN name TYPE varchar(40)")
    db.commit()
    package = _package(db, rules)
    second = deploy(db, package)
    assert second.ok, second.error

    versions = deployed_versions(db, package)
    assert [v.deploy_id for v in versions] == [second.deploy_id, first.deploy_id]
    assert all(v.objects > 0 and v.tables > 0 for v in versions)

    # Откат на предыдущую версию: price исчезает, name снова varchar(10), данные на месте
    target, result = revert(db, package)
    assert target == first.deploy_id and result.ok, result.error
    cols = {r[0]: r[1] for r in db.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE table_schema = '{TARGET}' AND table_name = 'items'").fetchall()}
    db.rollback()
    assert set(cols) == {"id", "name", "qty"}
    assert one(db, f"SELECT character_maximum_length FROM information_schema.columns "
                   f"WHERE table_schema = '{TARGET}' AND table_name = 'items' AND column_name = 'name'") == 10
    assert one(db, f"SELECT name FROM {TARGET}.items WHERE id = 1") == "abc"
    # Откат — тоже развёртывание со снимком: версий стало три, текущая совпадает по составу с первой
    assert len(deployed_versions(db, package)) == 3
