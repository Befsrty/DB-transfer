"""Дифф структуры таблицы: модель (генератор) против развёрнутой базы (поставка 1В).

Чистая логика сравнения отделена от запросов к базе: diff_columns и alter_statements
не требуют подключения и покрыты модульными тестами. Чтение структуры — через
pg_catalog (format_type), одинаково работает на Greengage 6 (PG 9.4) и Greengage 7 (PG 12).

Безопасными считаются только изменения без потери и без перекодирования данных:
добавление колонки (без NOT NULL), удаление колонки (с пометкой о потере её данных),
расширение varchar/char, расширение numeric по точности и шкале, повышение целого
(smallint -> integer -> bigint), varchar -> text. Всё остальное (смена типа, первичного
ключа) требует пересоздания таблицы с переливом данных. Переименование колонки неотличимо
от пары «удалить + добавить» без стабильных идентификаторов полей и трактуется как она.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import psycopg

from dbtransfer.generator.sql import ident

# Канонические имена типов: к чему приводятся и типы генератора, и format_type из базы
_TYPE_ALIASES = {
    "character varying": "varchar",
    "character": "char",
    "int": "integer",
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "bool": "boolean",
    "float4": "real",
    "float8": "double precision",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
    "time without time zone": "time",
    "time with time zone": "timetz",
}

_TYPE_RE = re.compile(r"^([a-z][a-z0-9 ]*?)\s*(?:\((\d+)(?:,\s*(\d+))?\))?$")


def canon_type(sql_type: str) -> str:
    """Канонический вид типа: «character varying(60)» -> «varchar(60)», без регистра и лишних пробелов."""
    t = re.sub(r"\s+", " ", sql_type.strip().lower()).rstrip(";")
    m = _TYPE_RE.match(t)
    if not m:
        return t
    base, a, b = _TYPE_ALIASES.get(m.group(1).strip(), m.group(1).strip()), m.group(2), m.group(3)
    if a is None:
        return base
    return f"{base}({a},{b})" if b is not None else f"{base}({a})"


def _parse(sql_type: str) -> tuple[str, int | None, int | None]:
    m = _TYPE_RE.match(canon_type(sql_type))
    if not m:
        return canon_type(sql_type), None, None
    base, a, b = m.group(1), m.group(2), m.group(3)
    return base, int(a) if a else None, int(b) if b else None


# Повышение целых типов без потерь
_INT_UPGRADE = {("smallint", "integer"), ("smallint", "bigint"), ("integer", "bigint")}


def safe_widen(old: str, new: str) -> bool:
    """True, если старый тип без потерь приводится к новому обычным ALTER COLUMN TYPE."""
    old_base, old_a, old_b = _parse(old)
    new_base, new_a, new_b = _parse(new)
    if (old_base, old_a, old_b) == (new_base, new_a, new_b):
        return True
    if old_base == new_base == "varchar" or old_base == new_base == "char":
        return new_a is None or (old_a is not None and new_a >= old_a)
    if (old_base, new_base) in _INT_UPGRADE:
        return True
    if old_base == "varchar" and new_base == "text":
        return True
    if old_base == new_base == "numeric":
        if new_a is None:  # numeric без точности вмещает любой numeric(p,s)
            return True
        if old_a is None:
            return False  # numeric -> numeric(p,s) сужает
        old_scale, new_scale = old_b or 0, new_b or 0
        return new_scale >= old_scale and (new_a - new_scale) >= (old_a - old_scale)
    return False


@dataclass
class TableDiff:
    """Различия структуры таблицы: модель -> развёрнутая база."""

    adds: list[tuple[str, str]] = field(default_factory=list)      # (колонка, тип)
    drops: list[str] = field(default_factory=list)                 # колонки
    widens: list[tuple[str, str, str]] = field(default_factory=list)  # (колонка, было, стало)
    unsafe: list[str] = field(default_factory=list)                # описания несовместимых изменений

    @property
    def changed(self) -> bool:
        return bool(self.adds or self.drops or self.widens or self.unsafe)

    @property
    def safe(self) -> bool:
        """Все изменения выражаются безопасными ALTER-командами."""
        return not self.unsafe


def diff_columns(model_cols: list[tuple[str, str]], db_cols: list[tuple[str, str]],
                 model_pk: list[str] | None = None, db_pk: list[str] | None = None) -> TableDiff:
    """Сравнить колонки и первичный ключ. Порядок колонок значения не имеет."""
    diff = TableDiff()
    model_by_name = {n: t for n, t in model_cols}
    db_by_name = {n: t for n, t in db_cols}
    for name, sql_type in model_cols:
        if name not in db_by_name:
            diff.adds.append((name, sql_type))
        elif canon_type(db_by_name[name]) != canon_type(sql_type):
            if safe_widen(db_by_name[name], sql_type):
                diff.widens.append((name, canon_type(db_by_name[name]), canon_type(sql_type)))
            else:
                diff.unsafe.append(f"тип колонки {name}: {canon_type(db_by_name[name])} -> "
                                   f"{canon_type(sql_type)} требует пересоздания")
    for name in db_by_name:
        if name not in model_by_name:
            diff.drops.append(name)
    if model_pk is not None and db_pk is not None and list(model_pk) != list(db_pk):
        diff.unsafe.append(f"первичный ключ: ({', '.join(db_pk)}) -> ({', '.join(model_pk)}) "
                           "требует пересоздания")
    return diff


def describe(diff: TableDiff) -> str:
    """Человекочитаемое описание изменений для плана и журнала."""
    parts = []
    if diff.adds:
        parts.append("добавить колонки: " + ", ".join(n for n, _ in diff.adds))
    if diff.drops:
        parts.append("удалить колонки (их данные будут потеряны): " + ", ".join(diff.drops))
    if diff.widens:
        parts.append("тип: " + ", ".join(f"{n} {old} -> {new}" for n, old, new in diff.widens))
    parts.extend(diff.unsafe)
    return "; ".join(parts)


def alter_statements(qname: str, diff: TableDiff) -> list[str]:
    """ALTER-команды для безопасного диффа. Новые колонки без NOT NULL: таблица может быть с данными."""
    if not diff.safe:
        raise ValueError(f"диф содержит изменения, требующие пересоздания: {diff.unsafe}")
    stmts = [f"ALTER TABLE {qname} ADD COLUMN {ident(name)} {sql_type};" for name, sql_type in diff.adds]
    stmts += [f"ALTER TABLE {qname} ALTER COLUMN {ident(n)} TYPE {new};" for n, _, new in diff.widens]
    stmts += [f"ALTER TABLE {qname} DROP COLUMN {ident(name)};" for name in diff.drops]
    return stmts


# --- чтение структуры развёрнутой базы ---

def read_db_columns(cur: psycopg.Cursor, qname: str) -> list[tuple[str, str]]:
    """Колонки таблицы из pg_catalog: (имя, тип в виде format_type)."""
    rows = cur.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) "
        "FROM pg_attribute a WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY a.attnum", (qname,)).fetchall()
    return [(name, canon_type(sql_type)) for name, sql_type in rows]


def read_primary_key(cur: psycopg.Cursor, qname: str) -> list[str]:
    """Колонки первичного ключа в порядке определения (пусто, если ключа нет)."""
    rows = cur.execute(
        "SELECT a.attname FROM pg_constraint c "
        "JOIN unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) ON true "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
        "WHERE c.conrelid = %s::regclass AND c.contype = 'p' ORDER BY k.ord", (qname,)).fetchall()
    return [r[0] for r in rows]
