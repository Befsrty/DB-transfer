"""Дифф структуры таблицы (поставка 1В): канонизация типов, безопасные расширения,
классификация изменений и генерация ALTER-команд."""

import pytest

from dbtransfer.diff import (
    alter_statements,
    canon_distribution,
    canon_type,
    describe,
    diff_columns,
    recreate_copy_statements,
    safe_widen,
)


@pytest.mark.parametrize("raw,canon", [
    ("varchar(60)", "varchar(60)"),
    ("character varying(60)", "character varying(60)".replace("character varying", "varchar")),
    ("CHARACTER VARYING(60)", "varchar(60)"),
    ("char(1)", "char(1)"),
    ("character(10)", "char(10)"),
    ("numeric(15,2)", "numeric(15,2)"),
    ("numeric(15, 2)", "numeric(15,2)"),
    ("NUMERIC", "numeric"),
    ("timestamp without time zone", "timestamp"),
    ("timestamp with time zone", "timestamptz"),
    ("time without time zone", "time"),
    ("int", "integer"),
    ("int4", "integer"),
    ("int8", "bigint"),
    ("bool", "boolean"),
    ("float8", "double precision"),
    ("double precision", "double precision"),
    ("text", "text"),
    ("bytea", "bytea"),
    ("VARCHAR (60)", "varchar(60)"),
])
def test_canon_type(raw, canon):
    assert canon_type(raw) == canon


@pytest.mark.parametrize("old,new", [
    ("varchar(20)", "varchar(40)"),
    ("varchar(20)", "varchar(20)"),
    ("char(5)", "char(8)"),
    ("varchar(20)", "text"),
    ("smallint", "integer"),
    ("smallint", "bigint"),
    ("integer", "bigint"),
    ("numeric(10,2)", "numeric(15,2)"),
    ("numeric(10,2)", "numeric(12,4)"),
    ("numeric(10,2)", "numeric"),
])
def test_safe_widenings(old, new):
    assert safe_widen(old, new)


@pytest.mark.parametrize("old,new", [
    ("varchar(40)", "varchar(20)"),      # сужение
    ("numeric(15,2)", "numeric(10,2)"),  # потеря разрядов целой части
    ("numeric(15,4)", "numeric(20,2)"),  # потеря шкалы
    ("numeric", "numeric(10,2)"),        # сужение неограниченного numeric
    ("bigint", "integer"),
    ("varchar(20)", "date"),
    ("date", "timestamp"),
    ("text", "varchar(20)"),
    ("double precision", "numeric(15,2)"),
])
def test_unsafe_type_changes(old, new):
    assert not safe_widen(old, new)


MODEL = [("doc_number", "varchar(10)"), ("net_value", "numeric(15,2)"), ("calday", "date")]


def test_no_diff():
    diff = diff_columns(MODEL, list(MODEL), ["doc_number"], ["doc_number"])
    assert not diff.changed and diff.safe
    assert alter_statements("s.t", diff) == []


def test_type_aliases_do_not_create_false_diff():
    db = [("doc_number", "character varying(10)"), ("net_value", "numeric(15,2)"), ("calday", "date")]
    assert not diff_columns(MODEL, db).changed


def test_column_order_is_ignored():
    db = [("calday", "date"), ("doc_number", "varchar(10)"), ("net_value", "numeric(15,2)")]
    assert not diff_columns(MODEL, db).changed


def test_add_drop_widen():
    db = [("doc_number", "varchar(10)"), ("net_value", "numeric(10,2)"), ("old_col", "text")]
    model = [("doc_number", "varchar(10)"), ("net_value", "numeric(15,2)"), ("new_col", "bigint")]
    diff = diff_columns(model, db)
    assert diff.changed and diff.safe
    assert diff.adds == [("new_col", "bigint")] and diff.drops == ["old_col"]
    assert diff.widens == [("net_value", "numeric(10,2)", "numeric(15,2)")]
    stmts = alter_statements("dwh.sales", diff)
    assert stmts == [
        "ALTER TABLE dwh.sales ADD COLUMN new_col bigint;",
        "ALTER TABLE dwh.sales ALTER COLUMN net_value TYPE numeric(15,2);",
        "ALTER TABLE dwh.sales DROP COLUMN old_col;",
    ]
    text = describe(diff)
    assert "добавить колонки: new_col" in text and "удалить колонки" in text and "потеряны" in text


def test_unsafe_type_change_blocks_alter():
    db = [("doc_number", "varchar(10)"), ("net_value", "numeric(15,2)"), ("calday", "varchar(8)")]
    diff = diff_columns(MODEL, db)
    assert diff.changed and not diff.safe
    assert diff.unsafe and "calday" in diff.unsafe[0]
    with pytest.raises(ValueError, match="пересоздания"):
        alter_statements("s.t", diff)


def test_primary_key_change_is_unsafe():
    diff = diff_columns(MODEL, list(MODEL), ["doc_number", "calday"], ["doc_number"])
    assert not diff.safe and "первичный ключ" in diff.unsafe[0]
    same = diff_columns(MODEL, list(MODEL), ["doc_number"], ["doc_number"])
    assert not same.changed


def test_quoting_in_alter_statements():
    diff = diff_columns([("select", "integer"), ("plain", "varchar(5)")], [])
    stmts = alter_statements('sch."my table"', diff)
    assert stmts[0] == 'ALTER TABLE sch."my table" ADD COLUMN "select" integer;'
    assert stmts[1] == 'ALTER TABLE sch."my table" ADD COLUMN plain varchar(5);'


# --- распределение и пересоздание с переливом (поставка 1В, инкремент 2) ---

@pytest.mark.parametrize("raw, canon", [
    ("DISTRIBUTED BY (a, b)", "(a, b)"),
    ("DISTRIBUTED BY (a,b)", "(a, b)"),
    ("distributed by (a)", "(a)"),
    ("DISTRIBUTED RANDOMLY", "random"),
    ("DISTRIBUTED REPLICATED", "replicated"),
    ("(a, b)", "(a, b)"),
    ("random", "random"),
    ("replicated", "replicated"),
])
def test_canon_distribution(raw, canon):
    assert canon_distribution(raw) == canon


def test_distribution_change_is_unsafe():
    diff = diff_columns(MODEL, list(MODEL), model_dist="(doc_number)", db_dist="DISTRIBUTED RANDOMLY")
    assert not diff.safe and "распределение" in diff.unsafe[0]
    same = diff_columns(MODEL, list(MODEL), model_dist="(doc_number)", db_dist="DISTRIBUTED BY (doc_number)")
    assert not same.changed
    # Без распределения сравнение не выполняется (не-MPP диалекты)
    plain = diff_columns(MODEL, list(MODEL))
    assert not plain.changed


def test_recreate_copy_statements():
    stmts = recreate_copy_statements(
        "dwh.sales", "CREATE TABLE dwh.sales (id integer, name varchar(10)) PRIMARY KEY (id);\n",
        ["id", "name"])
    assert stmts[0] == "ALTER TABLE dwh.sales RENAME TO sales_dbt_old;"
    # имя неявного индекса PK освобождается до создания новой таблицы (Greengage 6)
    assert stmts[1] == "ALTER INDEX IF EXISTS dwh.sales_pkey RENAME TO sales_dbt_old_pkey;"
    assert stmts[2] == "CREATE TABLE dwh.sales (id integer, name varchar(10)) PRIMARY KEY (id);"
    assert stmts[3] == "INSERT INTO dwh.sales (id, name) SELECT id, name FROM dwh.sales_dbt_old;"
    assert stmts[4] == "DROP TABLE dwh.sales_dbt_old;"


def test_recreate_copy_without_common_columns():
    stmts = recreate_copy_statements("dwh.sales", "CREATE TABLE dwh.sales (id integer);", [])
    assert len(stmts) == 4 and not any("INSERT" in s for s in stmts)


def test_recreate_copy_long_name_truncated():
    qname = "dwh." + "a" * 60
    stmts = recreate_copy_statements(qname, "CREATE TABLE x (id integer);", ["id"])
    old = stmts[0].split("RENAME TO ")[1].strip('";')
    assert len(old) == 63 and old.endswith("_dbt_old")
