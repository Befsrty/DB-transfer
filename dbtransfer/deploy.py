"""Развёртывание пакета SQL в базе (ТЗ, ФП-6): план, изменение, журнал deploy_log, версии и откат.

Порядок объектов задаёт генератор (схемы, служебные таблицы, справочники, входные таблицы,
таблицы ADSO, функции активации, трансформации). Всё выполняется одной транзакцией:
при ошибке база остаётся как была, а в журнал пишется, на каком объекте упало.

Изменения структуры (поставка 1В): дифф модели и развёрнутой базы (dbtransfer.diff)
различает «не изменилось» (KEEP), «безопасно изменить» (ALTER) и «пересоздать с переливом
данных» (RECREATE_COPY). Каждое успешное развёртывание сохраняет снимок структуры
в meta.deploy_objects — по снимкам показываются версии (deployed_versions) и
выполняется откат (revert): развёртывание пакета-призрака из снимка.
"""

from __future__ import annotations

import csv
import getpass
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from dbtransfer import diff as table_diff
from dbtransfer.generator import Package, SqlObject

# Действия над объектом в плане и журнале
CREATE = "create"      # объекта нет, будет создан
KEEP = "keep"          # таблица уже есть и останется как есть (CREATE TABLE IF NOT EXISTS)
REPLACE = "replace"    # функция заменяется (CREATE OR REPLACE)
RECREATE = "recreate"  # пересоздание с потерей данных (--recreate)
ALTER = "alter"        # безопасное изменение структуры: ADD/DROP/ALTER COLUMN (поставка 1В)
RECREATE_COPY = "recreate_copy"  # пересоздание таблицы с переливом данных (смена типа, ПК, распределения)

ACTION_TEXT = {CREATE: "создать", KEEP: "оставить как есть", REPLACE: "заменить", RECREATE: "пересоздать",
               ALTER: "изменить (ALTER)", RECREATE_COPY: "пересоздать с переливом данных"}


class DeployError(Exception):
    """Развёртывание не выполнено; текст понятен пользователю."""


@dataclass
class PlanItem:
    obj: SqlObject
    exists: bool
    action: str
    status: str = ""  # ok, error, skipped — после выполнения
    message: str = ""
    note: str = ""  # описание изменений для действия alter / причина recreate_copy
    alters: list[str] = field(default_factory=list)  # ALTER-команды для действия alter


@dataclass
class DeployPlan:
    items: list[PlanItem]
    new_hash: str
    last_hash: str | None
    recreate: bool

    @property
    def model_changed(self) -> bool:
        return self.last_hash is not None and self.last_hash != self.new_hash

    @property
    def kept_tables(self) -> list[PlanItem]:
        return [i for i in self.items if i.obj.kind == "table" and i.action == KEEP and i.obj.group != "meta"]

    @property
    def recreate_copy_tables(self) -> list[PlanItem]:
        """Таблицы, которые будут пересозданы с переливом данных: дольше ALTER, читается вся таблица."""
        return [i for i in self.items if i.action == RECREATE_COPY]

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for i in self.items:
            result[i.action] = result.get(i.action, 0) + 1
        return result


@dataclass
class DeployResult:
    deploy_id: int | None
    plan: DeployPlan
    ok: bool
    error: str = ""
    items: list[PlanItem] = field(default_factory=list)
    log_file: Path | None = None  # копия журнала в out/
    # Переведённые представления, которые база не приняла: развёртывание остальных объектов прошло
    view_errors: list[PlanItem] = field(default_factory=list)


def _exists(cur: psycopg.Cursor, obj: SqlObject) -> bool:
    if obj.kind == "schema":
        name = obj.name.strip('"')
        return cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (name,)).fetchone() is not None
    if obj.kind == "function":
        return cur.execute("SELECT to_regprocedure(%s) IS NOT NULL", (obj.name,)).fetchone()[0]
    # Последовательности создаются одним блоком: смотрим по первой
    name = obj.name.split(", ")[0]
    return cur.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def last_deployed_hash(conn: psycopg.Connection, package: Package) -> str | None:
    """Хеш пакета последнего успешного развёртывания или None, если развёртываний не было."""
    log = f"{package.meta_schema}.deploy_log"
    with conn.cursor() as cur:
        if not cur.execute("SELECT to_regclass(%s) IS NOT NULL", (log,)).fetchone()[0]:
            return None
        rows = cur.execute(
            f"SELECT deploy_id, bool_and(status = 'ok'), max(model_hash) FROM {log} "
            "GROUP BY deploy_id ORDER BY deploy_id DESC").fetchall()
    return next((h for _, ok, h in rows if ok), None)


def _table_action(cur: psycopg.Cursor, obj: SqlObject) -> tuple[str, str, list[str]]:
    """Действие над существующей таблицей: дифф структуры модели и базы (поставка 1В)."""
    if not obj.columns:
        return KEEP, "", []  # структура неизвестна (объект собран вне генератора таблиц)
    db_cols = table_diff.read_db_columns(cur, obj.name)
    db_pk = table_diff.read_primary_key(cur, obj.name)
    # Распределение есть только у MPP-диалектов; вне Greenplum pg_get_table_distributedby нет
    db_dist = table_diff.read_distribution(cur, obj.name) if obj.distribution else None
    diff = table_diff.diff_columns(obj.columns, db_cols, obj.primary_key, db_pk,
                                   model_dist=obj.distribution or None, db_dist=db_dist)
    if not diff.changed:
        return KEEP, "", []
    if diff.safe:
        return ALTER, table_diff.describe(diff), table_diff.alter_statements(obj.name, diff)
    common = [name for name, _ in obj.columns if name in {db_name for db_name, _ in db_cols}]
    note = (table_diff.describe(diff) + f"; перелив {len(common)} из {len(db_cols)} колонок"
            f", строк примерно {table_diff.read_row_estimate(cur, obj.name)}")
    return RECREATE_COPY, note, table_diff.recreate_copy_statements(obj.name, obj.sql, common)


def make_plan(conn: psycopg.Connection, package: Package, recreate: bool = False) -> DeployPlan:
    """Что будет создано, оставлено, изменено (ALTER) и пересоздано (ФП-6.2, поставка 1В).
    База не меняется."""
    items = []
    with conn.cursor() as cur:
        for obj in package.objects:
            exists = _exists(cur, obj)
            note, alters = "", []
            if obj.kind in ("function", "view"):
                action = REPLACE if exists else CREATE
            elif not exists:
                action = CREATE
            elif obj.kind == "table" and obj.group != "meta":
                if recreate:
                    action = RECREATE
                else:
                    action, note, alters = _table_action(cur, obj)
            else:
                action = KEEP
            items.append(PlanItem(obj, exists, action, note=note, alters=alters))
    conn.rollback()
    return DeployPlan(items, package.sql_hash, last_deployed_hash(conn, package), recreate)


def _drop_data_schemas(cur: psycopg.Cursor, package: Package) -> None:
    """Пересоздание: схемы с данными удаляются целиком, журнал загрузок очищается.
    Журналы развёртываний и сверок остаются для истории."""
    for schema in package.data_schemas:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    log = f"{package.meta_schema}.load_log"
    if cur.execute("SELECT to_regclass(%s) IS NOT NULL", (log,)).fetchone()[0]:
        cur.execute(f"DELETE FROM {log}")


def _write_log(conn: psycopg.Connection, package: Package, plan: DeployPlan, user: str) -> int | None:
    meta = package.meta_schema
    with conn.cursor() as cur:
        if not cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{meta}.deploy_log",)).fetchone()[0]:
            return None  # упали раньше, чем создалась служебная схема
        deploy_id = cur.execute(f"SELECT nextval('{meta}.deploy_id_seq')").fetchone()[0]
        cur.executemany(
            f"INSERT INTO {meta}.deploy_log (deploy_id, model_hash, object_name, action, status, message, "
            "deployed_by, deployed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now())",
            [(deploy_id, plan.new_hash, i.obj.name, i.action, i.status, i.message or None, user)
             for i in plan.items])
    conn.commit()
    return deploy_id


def save_log(result: DeployResult, out_dir: Path, now: datetime | None = None) -> Path:
    """Копия журнала развёртывания в папке проекта (ФП-1.3): out/deploy_<номер>_<время>.csv."""
    now = now or datetime.now()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"deploy_{result.deploy_id or 'failed'}_{now:%Y%m%d_%H%M%S}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["deploy_id", "model_hash", "object_name", "kind", "action", "status", "message", "deployed_at"])
        for i in result.items:
            w.writerow([result.deploy_id or "", result.plan.new_hash, i.obj.name, i.obj.kind, i.action, i.status,
                        i.message, f"{now:%Y-%m-%d %H:%M:%S}"])
    return path


def _deploy_view(cur: psycopg.Cursor, item: PlanItem) -> None:
    """Переведённое представление: ошибка не отменяет развёртывание таблиц и функций, а записывается
    в журнал. Представление остаётся в черновиках, его правят вручную."""
    cur.execute("SAVEPOINT dbt_view")
    try:
        cur.execute(item.obj.sql)
    except psycopg.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT dbt_view")
        item.status, item.message = "error", (e.diag.message_primary or str(e)).strip()
    else:
        cur.execute("RELEASE SAVEPOINT dbt_view")
        item.status = "ok"


def deploy(conn: psycopg.Connection, package: Package, recreate: bool = False,
           progress: Callable[[PlanItem], None] | None = None, out_dir: Path | None = None) -> DeployResult:
    """Развернуть пакет: безопасные изменения — ALTER-ами, несовместимые — пересозданием
    таблицы с переливом данных, всё одной транзакцией (ФП-6.3, поставка 1В).
    С out_dir журнал развёртывания сохраняется и в папку проекта (save_log)."""
    if package.dialect == "clickhouse":
        raise DeployError("пакет ClickHouse развёртывается вручную: clickhouse-client --multiquery "
                          "--queries-file deploy_all.sql; развёртывание из приложения пока только для Greengage")
    plan = make_plan(conn, package, recreate)
    user = getpass.getuser()
    failed = None
    try:
        with conn.cursor() as cur:
            if recreate:
                _drop_data_schemas(cur, package)
            for item in plan.items:
                failed = item
                if item.action in (ALTER, RECREATE_COPY):
                    for stmt in item.alters:
                        cur.execute(stmt)
                    item.status = "ok"
                elif item.obj.kind == "view":
                    _deploy_view(cur, item)
                else:
                    cur.execute(item.obj.sql)
                    item.status = "ok"
                if progress:
                    progress(item)
        conn.commit()
        failed = None
    except psycopg.Error as e:
        conn.rollback()
        message = (e.diag.message_primary or str(e)).strip()
        for item in plan.items:
            item.status = "skipped" if item.status == "" else "rolled back"
        if failed is not None:
            failed.status, failed.message = "error", message
        deploy_id = _write_log(conn, package, plan, user)
        where = f" на объекте {failed.obj.name}" if failed else ""
        result = DeployResult(deploy_id, plan, False, f"ошибка{where}: {message}", plan.items)
    else:
        deploy_id = _write_log(conn, package, plan, user)
        if deploy_id is not None:
            try:
                _snapshot(conn, package, deploy_id)
            except psycopg.Error as e:  # развёртывание уже зафиксировано, сообщаем отдельно
                conn.rollback()
                raise DeployError("развёртывание выполнено, но снимок структуры не записался: "
                                  f"{(e.diag.message_primary or str(e)).strip()}") from e
        result = DeployResult(deploy_id, plan, True, "", plan.items)
        result.view_errors = [i for i in plan.items if i.obj.kind == "view" and i.status == "error"]
    if out_dir is not None:
        result.log_file = save_log(result, out_dir)
    return result


# --- версии структуры и откат (поставка 1В) ---

def _snapshot(conn: psycopg.Connection, package: Package, deploy_id: int) -> None:
    """Снимок структуры успешного развёртывания в meta.deploy_objects: версии и откат."""
    table = f"{package.meta_schema}.deploy_objects"
    with conn.cursor() as cur:
        if not cur.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0]:
            return  # служебная схема старой версии, без таблицы снимков
        cur.executemany(
            f"INSERT INTO {table} (deploy_id, pos, object_name, object_group, kind,"
            " columns, primary_key, distribution, sql) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(deploy_id, pos, o.name, o.group, o.kind, Jsonb(o.columns), Jsonb(o.primary_key),
              o.distribution, o.sql) for pos, o in enumerate(package.objects)])
    conn.commit()


@dataclass
class DeployVersion:
    """Версия структуры: успешное развёртывание со снимком в deploy_objects."""

    deploy_id: int
    deployed_at: str
    objects: int
    tables: int


def deployed_versions(conn: psycopg.Connection, package: Package) -> list[DeployVersion]:
    """Успешные развёртывания со снимком структуры, новые первыми (команда versions, откат)."""
    meta = package.meta_schema
    with conn.cursor() as cur:
        if not cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{meta}.deploy_objects",)).fetchone()[0]:
            conn.rollback()
            return []
        rows = cur.execute(
            f"SELECT o.deploy_id, count(*), count(*) FILTER (WHERE o.kind = 'table'),"
            f" (SELECT max(l.deployed_at) FROM {meta}.deploy_log l WHERE l.deploy_id = o.deploy_id)"
            f" FROM {meta}.deploy_objects o GROUP BY o.deploy_id ORDER BY o.deploy_id DESC").fetchall()
    conn.rollback()
    return [DeployVersion(int(d), str(at), int(n), int(t)) for d, n, t, at in rows]


def snapshot_package(base: Package, snapshot_rows: list[tuple]) -> Package:
    """Пакет-призрак из снимка deploy_objects: структура на момент того развёртывания.
    Откат — обычное развёртывание призрака: дифф вернёт структуру к снимку."""
    ghost = Package(base.model_name, base.model_hash, base.dialect, base.schema_prefix)
    for _pos, name, group, kind, columns, pk, distribution, ddl in snapshot_rows:
        ghost.objects.append(SqlObject(
            group or "", kind or "table", name, ddl or "",
            columns=[tuple(c) for c in (columns or [])],
            primary_key=[str(c) for c in (pk or [])],
            distribution=distribution or ""))
    return ghost


def revert(conn: psycopg.Connection, package: Package, deploy_id: int | None = None,
           out_dir: Path | None = None) -> tuple[int, DeployResult]:
    """Откат структуры на версию deploy_id (по умолчанию — предыдущую успешную).

    Развёртывает пакет-призрак из снимка: безопасные ALTER и пересоздание с переливом
    возвращают структуру к выбранной версии, данные общих колонок сохраняются.
    Объекты, созданные после неё, не затрагиваются. Сам откат — тоже развёртывание:
    пишется в журнал и снимок, поэтому можно откатиться обратно.
    Возвращает (номер версии, на которую откатились, результат развёртывания)."""
    versions = deployed_versions(conn, package)
    if not versions:
        raise DeployError("нет развёртываний со снимком структуры: откат невозможен")
    if deploy_id is None:
        if len(versions) < 2:
            raise DeployError("есть только одна версия структуры: откатывать некуда")
        target = versions[1]
    else:
        target = next((v for v in versions if v.deploy_id == deploy_id), None)
        if target is None:
            known = ", ".join(str(v.deploy_id) for v in versions)
            raise DeployError(f"версия {deploy_id} не найдена (есть: {known})")
        if target.deploy_id == versions[0].deploy_id:
            raise DeployError(f"версия {deploy_id} — текущая: откат не нужен")
    meta = package.meta_schema
    with conn.cursor() as cur:
        rows = cur.execute(
            f"SELECT pos, object_name, object_group, kind, columns, primary_key, distribution, sql"
            f" FROM {meta}.deploy_objects WHERE deploy_id = %s ORDER BY pos", (target.deploy_id,)).fetchall()
    conn.rollback()
    return target.deploy_id, deploy(conn, snapshot_package(package, rows), out_dir=out_dir)
