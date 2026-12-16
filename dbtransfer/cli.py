"""Командная строка dbtransfer (ТЗ, раздел 4.4.2). Команды добавляются по шагам плана."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer

from dbtransfer import __version__
from dbtransfer.analysis.assessment import assess
from dbtransfer.analysis.excel import write_complexity, write_import_check
from dbtransfer.analysis.graph import ScopeError, scope_from
from dbtransfer.analysis.lineage import DOWN, UP, LineageError, lineage, render
from dbtransfer.config import load_db_settings, source_tables
from dbtransfer.db import DbError, check_connection, connect, server_dialect
from dbtransfer.deploy import ACTION_TEXT, DeployError, deploy, deployed_versions, revert
from dbtransfer.generator import DEFAULT_DIALECT, DIALECTS, Package, RulesError, TypeRules, generate
from dbtransfer.importers import greenplum, teradata
from dbtransfer.importers.bw_csv import ImportFailed
from dbtransfer.importers.sources import SOURCES, export_help, import_model, source_kind
from dbtransfer.model import Model, Severity
from dbtransfer.project import Project, ProjectError, find_project, init_project
from dbtransfer.reconcile import STATUSES, ReconcileError, reconcile
from dbtransfer.runtime import LoadError, RunError, load_file, rollback_load, run_load
from dbtransfer.scenario import ScenarioError, run_demo
from dbtransfer.transfer import TransferError, compare_tables, export_data, transfer_data

# Коды возврата по ТЗ: 0 успех, 1 ошибка данных, 2 ошибка подключения или окружения
EXIT_DATA_ERROR = 1
EXIT_ENV_ERROR = 2


app = typer.Typer(
    help="DB-transfer: перенос структуры хранилища SAP BW в Greenplum/Arenadata DB.",
    no_args_is_help=True,
    add_completion=False,
)
db_app = typer.Typer(help="Работа с целевой базой.", no_args_is_help=True)
app.add_typer(db_app, name="db")

ProjectOption = Annotated[
    Path | None,
    typer.Option("--project", "-p", help="Папка проекта. По умолчанию текущая папка или demo/."),
]


def _version(value: bool) -> None:
    if value:
        typer.echo(f"dbtransfer {__version__}")
        raise typer.Exit()


def _fail(message: str, code: int = EXIT_DATA_ERROR) -> typer.Exit:
    typer.secho(f"Ошибка: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _project(option: Path | None) -> Project:
    try:
        return find_project(option)
    except ProjectError as e:
        raise _fail(str(e), EXIT_ENV_ERROR) from None


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Показать версию.")
    ] = False,
) -> None:
    pass


@app.command("init")
def init_cmd(
    folder: Annotated[Path, typer.Argument(help="Папка нового проекта.")],
    name: Annotated[str | None, typer.Option(help="Название проекта.")] = None,
) -> None:
    """Создать проект: project.yaml, папка bw_export для выгрузок и data для тестовых данных."""
    try:
        project = init_project(folder, name)
    except ProjectError as e:
        raise _fail(str(e)) from None
    typer.echo(f"Проект создан: {project.config_path}, схемы в базе: {project.config.schema_prefix}_*")
    typer.echo(f"Положите CSV-выгрузки BW в {project.bw_export_dir} (список таблиц: dbtransfer tables) "
               f"и выполните: dbtransfer import -p {folder}")


SourceOption = Annotated[
    str, typer.Option("--source", "-s", help=f"Источник: {', '.join(f'{k} — {v[1]}' for k, v in SOURCES.items())}.")
]


@app.command("tables")
def tables_cmd(source: SourceOption = "bw") -> None:
    """Список таблиц для выгрузки (BW через SE16, словарь Oracle, MS SQL Server, Teradata, каталог Greenplum)."""
    try:
        specs = source_tables(source_kind(source))
    except ImportFailed as e:
        raise _fail(str(e)) from None
    group = None
    for spec in specs.values():
        if spec.group != group:
            group = spec.group
            typer.secho(f"\n{group}", bold=True)
        mark = "обязательная" if spec.required else "желательная"
        hyp = ", состав полей — гипотеза" if spec.hypothesis else ""
        typer.echo(f"  {spec.name:<12} {mark}{hyp}. {spec.purpose}")
        typer.echo(f"  {'':<12} поля: {', '.join(spec.required_columns)}")
    typer.echo("\n" + export_help(source))


@app.command("import")
def import_cmd(
    folder: Annotated[Path | None, typer.Argument(help="Папка с CSV-выгрузками. По умолчанию из project.yaml.")] = None,
    project: ProjectOption = None,
    encoding: Annotated[str | None, typer.Option(help="Кодировка вручную, например cp1251 или utf-8.")] = None,
    delimiter: Annotated[str | None, typer.Option(help="Разделитель вручную: ';', ',' или 'tab'.")] = None,
    language: Annotated[str, typer.Option(help="Язык текстов SAP: R русский, E английский.")] = "R",
    source: SourceOption = "bw",
    url: Annotated[str | None, typer.Option(
        help="Oracle, MS SQL Server, Greenplum и Teradata: подключение вместо папки, oracle://user@host:1521/service, "
             "mssql://user@host:1433/база, greenplum://user@host:5432/база или teradata://user@host/?logmech=LDAP. "
             "Пароль — из переменной DBT_SRC_PASSWORD.")] = None,
    schemas: Annotated[str | None, typer.Option(
        help="Oracle, MS SQL Server, Greenplum и Teradata: схемы (базы Teradata) через запятую. "
             "По умолчанию все, кроме служебных.")] = None,
    target: Annotated[str, typer.Option(
        help="Реляционные источники: table — таблица 1:1 с исходным именем (по умолчанию), "
             "adso — поток как в BW: входная таблица, ADSO, трансформация, активация.")] = "table",
    system: Annotated[str | None, typer.Option(
        help="Oracle и MS SQL Server: имя исходной системы у входных таблиц (по умолчанию ORACLE или имя базы).")
    ] = None,
    scripts: Annotated[Path | None, typer.Option(
        help="Teradata: папка скриптов BTEQ, FastLoad, MultiLoad, TPT для отчёта о сложности "
             "(по умолчанию подпапка bteq или scripts папки выгрузки).")] = None,
) -> None:
    """Импорт и проверка выгрузок: модель в model.json, проверка файлов в out/import_check.xlsx."""
    proj = _project(project)
    where = url or folder or proj.bw_export_dir
    try:
        model = import_model(source, None if url else where, url=url, password=os.environ.get("DBT_SRC_PASSWORD"),
                             schemas=schemas.split(",") if schemas else None, system=system, language=language,
                             target=target, scripts=scripts,
                             encoding=encoding, delimiter="\t" if delimiter == "tab" else delimiter)
    except ImportFailed as e:
        raise _fail(str(e)) from None
    proj.save_model(model)
    check = write_import_check(model, proj.out_dir / "import_check.xlsx")

    typer.echo(f"Импорт из {where}")
    if model.is_bw:
        typer.echo(f"  InfoObject: {len(model.info_objects)}, ADSO: {len(model.adsos)}, "
                   f"DataSource: {len(model.datasources)}, трансформации: {len(model.transformations)}, "
                   f"DTP: {len(model.dtps)}, прочие объекты: {len(model.others)}")
    else:
        keyless = sum(1 for a in [*model.adsos.values(), *model.tables.values()] if not a.key)
        parted = sum(1 for t in model.tables.values() if t.partitioning)
        typer.echo(f"  {model.source_label}: таблиц {len(model.adsos) + len(model.tables)} (без ключа {keyless}"
                   + (f", секционированных {parted}" if parted else "") + "), "
                   f"прочих объектов (представления, код) {len(model.others)}")
    if model.inactive:
        typer.echo(f"  Пропущены неактивные: {', '.join(o.name for o in model.inactive)}")
    errors = [i for i in model.issues if i.severity == Severity.ERROR]
    warnings = [i for i in model.issues if i.severity == Severity.WARNING]
    for i in errors + warnings:
        where = f"{i.file}, строка {i.line}: " if i.file and i.line else (f"{i.file}: " if i.file else "")
        color = typer.colors.RED if i.severity == Severity.ERROR else typer.colors.YELLOW
        typer.secho(f"  {where}{i.message}", fg=color)
    typer.echo(f"Модель: {proj.model_path}")
    typer.echo(f"Проверка файлов: {check}")
    if errors:
        raise _fail(f"при импорте {len(errors)} ошибок, модель неполная; подробности в {check.name}")


@app.command("report")
def report_cmd(project: ProjectOption = None) -> None:
    """Отчёт о сложности в out/complexity.xlsx."""
    proj = _project(project)
    try:
        model = proj.load_model()
    except ProjectError as e:
        raise _fail(str(e)) from None
    report = assess(model)
    try:
        package = generate(model, TypeRules.load(proj.root))
        sql_lines, db_objects = package.sql_lines, package.db_objects
    except RulesError:
        sql_lines = db_objects = None
    path = write_complexity(model, report, proj.out_dir / "complexity.xlsx", sql_lines, db_objects)
    typer.echo(f"Объектов: {report.total}; уровень 1: {report.by_level[1]} ({report.level1_share:.0%}), "
               f"уровень 2: {report.by_level[2]}, уровень 3: {report.by_level[3]}")
    typer.echo(f"Ручная работа по нормам: {report.hours:g} ч")
    for line in translation_lines(report):
        typer.echo(line)
    for r in report.routines:
        typer.echo(f"  Рутина: {r.kind}, {r.lines} строк, {r.source} → {r.target}")
    typer.echo(f"Отчёт: {path}")


@app.command("scope")
def scope_cmd(
    from_: Annotated[str | None, typer.Option("--from", help="Объект, от которого берётся поток.")] = None,
    project: ProjectOption = None,
) -> None:
    """Задать или показать состав переноса: поток от объекта вниз до источников."""
    proj = _project(project)
    try:
        model = proj.load_model()
    except ProjectError as e:
        raise _fail(str(e)) from None
    name = from_ or proj.config.scope_from
    if not name:
        raise _fail("состав переноса не задан: dbtransfer scope --from <объект>")
    try:
        scope = scope_from(model, name)
    except ScopeError as e:
        raise _fail(str(e)) from None
    if from_:
        proj.set_scope(from_)
        typer.echo(f"Состав переноса сохранён в {proj.config_path.name}: поток от {from_}")
    typer.echo(f"Объекты ({len(scope.objects)}): {' → '.join(r.name for r in scope.objects)}")
    typer.echo(f"Трансформации: {len(scope.transformations)}, DTP: {len(scope.dtps)}, "
               f"InfoObject: {len(scope.info_objects)}")


@app.command("lineage")
def lineage_cmd(
    target: Annotated[str, typer.Argument(help="Поле в виде ОБЪЕКТ.ПОЛЕ, например ZSD_A02.0NETVAL_INV.")],
    up: Annotated[bool, typer.Option("--up", help="Куда идёт поле.")] = False,
    down: Annotated[bool, typer.Option("--down", help="Откуда пришло поле (по умолчанию).")] = False,
    project: ProjectOption = None,
) -> None:
    """Lineage поля: откуда пришло (--down) или куда идёт (--up)."""
    if up and down:
        raise _fail("укажите что-то одно: --up или --down")
    if "." not in target:
        raise _fail("поле указывается как ОБЪЕКТ.ПОЛЕ, например ZSD_A02.0NETVAL_INV")
    obj, field_name = target.split(".", 1)
    proj = _project(project)
    try:
        model = proj.load_model()
        direction = UP if up else DOWN
        tree = lineage(model, obj, field_name, direction)
    except (ProjectError, ScopeError, LineageError) as e:
        raise _fail(str(e)) from None
    typer.echo(render(tree, direction))


@app.command("generate")
def generate_cmd(
    project: ProjectOption = None,
    dialect: Annotated[str, typer.Option(help=f"Диалект SQL: {', '.join(DIALECTS)}. greenplum7 — ADB 7.5 / "
                                           "Greengage 7, greenplum — ADB 6.x / Greengage 6 / Yandex MPP.")
    ] = DEFAULT_DIALECT,
    scope: Annotated[bool, typer.Option("--scope", help="Только состав переноса из project.yaml.")] = False,
) -> None:
    """Сгенерировать пакет SQL в out/sql/: DDL, функции активации и трансформаций."""
    if dialect not in DIALECTS:
        raise _fail(f"диалект {dialect} неизвестен, допустимо: {', '.join(DIALECTS)}")
    proj = _project(project)
    try:
        model = proj.load_model()
        rules = TypeRules.load(proj.root)
        if scope and not proj.config.scope_from:
            raise _fail("состав переноса не задан: dbtransfer scope --from <объект>")
        package = generate(model, rules, dialect, scope=proj.config.scope_from if scope else None)
    except (ProjectError, RulesError, ScopeError) as e:
        raise _fail(str(e)) from None
    out = proj.out_dir / "sql"
    paths = package.write(out)
    kinds = package.counts()
    lines = sum(p.read_text(encoding="utf-8").count("\n") for p in paths if p.name[0].isdigit())
    typer.echo(f"Схем: {kinds.get('schema', 0)}, таблиц: {kinds.get('table', 0)}, "
               f"функций: {kinds.get('function', 0)}"
               + (f", пошаговых скриптов: {kinds['steps']}" if kinds.get("steps") else "") + f"; строк SQL: {lines}")
    for o in package.stubs:
        typer.secho(f"  Заготовка, требует ручной доработки: {o.bw_object} ({'; '.join(o.stub)})",
                    fg=typer.colors.YELLOW)
    for w in package.warnings:
        typer.secho(f"  {w}", fg=typer.colors.YELLOW)
    if package.translations:
        auto = sum(1 for t in package.translations if t.type.value == "VIEW" and t.auto)
        views = sum(1 for t in package.translations if t.type.value == "VIEW")
        routines = len(package.translations) - views
        typer.echo(f"Представлений переведено автоматически: {auto} из {views} (080_views.sql); черновики: "
                   f"drafts_views.sql — {views - auto}, drafts_routines.sql — процедур {routines}")
    typer.echo(f"Пакет SQL: {out} (всё одним файлом: deploy_all.sql)")


def translation_lines(report) -> list[str]:
    """Строки сводки переводчика SQL для отчёта о сложности."""
    s = report.translation
    if s is None:
        return []
    lines = [f"Переводчик SQL ({s.dialect}): доля кода, переведённого автоматически, {s.auto_share:.0%}; "
             f"ручная работа по представлениям и процедурам {s.hours_manual:g} ч → {s.hours_left:g} ч"]
    if s.views:
        lines.append(f"  Представлений: {s.views}, автоматически {s.views_auto} ({s.views_share:.0%}), "
                     f"черновиков {s.views_draft}")
    if s.routines:
        lines.append(f"  Процедур и функций: {s.routines}, операторов без TODO {s.routine_statements_auto} из "
                     f"{s.routine_statements} ({s.statements_share:.0%}), пометок TODO {s.todos}")
    if s.no_text:
        lines.append(f"  Без текста в выгрузке (переводить нечего): {s.no_text}")
    return lines


@app.command("translate")
def translate_cmd(
    file: Annotated[Path, typer.Argument(help="Файл с запросом, представлением или процедурой.")],
    source: Annotated[str, typer.Option("--from", help="Диалект источника: oracle, tsql, teradata.")] = "oracle",
    dialect: Annotated[str, typer.Option(help=f"Диалект цели: {', '.join(DIALECTS)}.")] = DEFAULT_DIALECT,
) -> None:
    """Перевести один файл SQL (запрос, CREATE VIEW, процедуру) без проекта: результат и TODO на экран.
    Для всего проекта перевод делает dbtransfer generate (080_views.sql, drafts_*.sql)."""
    from dbtransfer.model import Model, ObjectType, OtherObject, SourceKind
    from dbtransfer.translate import translate_query
    from dbtransfer.translate.routines import translate_routines
    from dbtransfer.translate.views import split_view

    kinds = {"oracle": SourceKind.ORACLE, "tsql": SourceKind.MSSQL, "teradata": SourceKind.TERADATA}
    if source not in kinds:
        raise _fail(f"источник {source} неизвестен, допустимо: {', '.join(kinds)}")
    if dialect not in DIALECTS:
        raise _fail(f"диалект {dialect} неизвестен, допустимо: {', '.join(DIALECTS)}")
    text = file.read_text(encoding="utf-8-sig")
    if re.match(r"^\s*(CREATE\s+(OR\s+(REPLACE|ALTER)\s+)?|REPLACE\s+)?(PROC|PROCEDURE|FUNCTION|MACRO|PACKAGE)\b",
                text, re.I):
        model = Model(source_kind=kinds[source])
        model.others.append(OtherObject(type=ObjectType.DB_ROUTINE, name=f"SRC.{file.stem}", text=text,
                                        schema_name="SRC"))
        results = translate_routines(model, dialect)
        for r in results:
            typer.echo(r.sql)
        todos = [t for r in results for t in r.todos]
    else:
        query, _ = split_view(text)
        r = translate_query(query, source, dialect)
        if r.error:
            raise _fail(r.error)
        typer.echo(r.sql + ";")
        todos = r.todos
    for t in todos:
        typer.secho(f"TODO: {t}", fg=typer.colors.YELLOW)


EnvOption = Annotated[Path, typer.Option("--env-file", help="Файл с параметрами подключения.")]


def _connect(env_file: Path):
    try:
        return connect(load_db_settings(env_file))
    except DbError as e:
        raise _fail(str(e), EXIT_ENV_ERROR) from None


def _model_package(proj: Project, conn) -> tuple[Model, TypeRules, Package]:
    try:
        model = proj.load_model()
        rules = TypeRules.load(proj.root)
        return model, rules, generate(model, rules, server_dialect(conn))
    except (ProjectError, RulesError) as e:
        raise _fail(str(e)) from None


@app.command("deploy")
def deploy_cmd(
    project: ProjectOption = None,
    recreate: Annotated[bool, typer.Option("--recreate", help="Пересоздать таблицы (тестовые данные удалятся).")]
    = False,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Развернуть пакет SQL в базе: схемы, таблицы, функции. Журнал — meta.deploy_log."""
    proj = _project(project)
    with _connect(env_file) as conn:
        model, rules, package = _model_package(proj, conn)
        package.write(proj.out_dir / "sql")
        typer.echo(f"Диалект: {package.dialect}, хеш пакета {package.sql_hash}")
        try:
            result = deploy(conn, package, recreate, out_dir=proj.out_dir)
        except DeployError as e:
            raise _fail(str(e)) from None
    counts = result.plan.counts()
    typer.echo("План: " + ", ".join(f"{ACTION_TEXT[a]} {n}" for a, n in sorted(counts.items())))
    for item in result.items:
        if item.action in ("create", "recreate") and item.obj.kind == "table" \
                or item.action in ("alter", "recreate_copy"):
            typer.echo(f"  {ACTION_TEXT[item.action]}: {item.obj.name}" + (f" ({item.note})" if item.note else ""))
    if result.log_file:
        typer.echo(f"Журнал: {result.log_file}")
    if not result.ok:
        raise _fail(f"развёртывание отменено, {result.error}")
    typer.secho(f"Развёрнуто, номер развёртывания {result.deploy_id}", fg=typer.colors.GREEN)


@app.command("versions")
def versions_cmd(
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Версии структуры: успешные развёртывания со снимком (meta.deploy_objects)."""
    proj = _project(project)
    with _connect(env_file) as conn:
        _, _, package = _model_package(proj, conn)
        versions = deployed_versions(conn, package)
    if not versions:
        typer.echo("Версий пока нет: выполните dbtransfer deploy.")
        return
    typer.echo(f"{'версия':>8}  {'развёрнуто':<20}  {'объектов':>8}  {'таблиц':>7}")
    for i, v in enumerate(versions):
        mark = "  <- текущая" if i == 0 else ""
        typer.echo(f"{v.deploy_id:>8}  {v.deployed_at:<20.20}  {v.objects:>8}  {v.tables:>7}{mark}")


@app.command("revert")
def revert_cmd(
    deploy_id: Annotated[int | None, typer.Option(
        "--to", help="Номер версии из dbtransfer versions. По умолчанию — предыдущая.")] = None,
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Откатить структуру на версию развёртывания: данные общих колонок сохраняются."""
    proj = _project(project)
    with _connect(env_file) as conn:
        _, _, package = _model_package(proj, conn)
        try:
            target, result = revert(conn, package, deploy_id, out_dir=proj.out_dir)
        except DeployError as e:
            raise _fail(str(e)) from None
    for item in result.items:
        if item.action in ("alter", "recreate_copy"):
            typer.echo(f"  {ACTION_TEXT[item.action]}: {item.obj.name}" + (f" ({item.note})" if item.note else ""))
    if not result.ok:
        raise _fail(f"откат не выполнен, {result.error}")
    typer.secho(f"Структура возвращена к версии {target} (развёртывание {result.deploy_id})",
                fg=typer.colors.GREEN)


@app.command("load")
def load_cmd(
    obj: Annotated[str, typer.Argument(help="DataSource (ZSALES_FF) или признак-справочник (0MATERIAL).")],
    file: Annotated[Path, typer.Argument(help="CSV-файл: первая строка — имена полей.")],
    force: Annotated[bool, typer.Option("--force", help="Загрузить файл, даже если он уже загружался.")] = False,
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Загрузить CSV в базу и вывести номер загрузки (load_id)."""
    proj = _project(project)
    with _connect(env_file) as conn:
        model, rules, _ = _model_package(proj, conn)
        try:
            res = load_file(conn, model, rules, obj, file, force)
        except LoadError as e:
            typer.secho(f"Ошибка: {e}", fg=typer.colors.RED, err=True)
            for err in e.errors:
                typer.secho(f"  {err}", fg=typer.colors.RED, err=True)
            if e.total > len(e.errors):
                typer.secho(f"  … и ещё {e.total - len(e.errors)}", fg=typer.colors.RED, err=True)
            raise typer.Exit(EXIT_DATA_ERROR) from None
    typer.echo(f"Загружено строк: {res.rows} в {res.table}")
    for w in res.warnings:
        typer.secho(f"Предупреждение: {w}", fg=typer.colors.YELLOW)
    typer.secho(f"load_id: {res.load_id}", fg=typer.colors.GREEN)


@app.command("run")
def run_cmd(
    load_id: Annotated[int, typer.Argument(help="Номер загрузки из dbtransfer load.")],
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Прогнать загрузку по потоку состава переноса: трансформации и активации, одной транзакцией."""
    proj = _project(project)
    with _connect(env_file) as conn:
        model, _, package = _model_package(proj, conn)
        try:
            result = run_load(conn, model, package, load_id, proj.config.scope_from,
                              progress=lambda s: typer.echo(f"  {s.title}: {s.rows} строк"))
        except (RunError, ScopeError) as e:
            raise _fail(str(e)) from None
    typer.secho(f"Загрузка {result.load_id} ({result.object_name}) активирована", fg=typer.colors.GREEN)


@app.command("rollback")
def rollback_cmd(
    load_id: Annotated[int, typer.Argument(help="Номер неактивированной загрузки.")],
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Откатить загрузку, которая ещё не прогонялась: удалить её строки из входной таблицы."""
    proj = _project(project)
    with _connect(env_file) as conn:
        try:
            deleted = rollback_load(conn, proj.load_model(), load_id)
        except (RunError, ProjectError) as e:
            raise _fail(str(e)) from None
    typer.echo(f"Загрузка {load_id} откачена, удалено строк: {deleted}")


@app.command("reconcile")
def reconcile_cmd(
    obj: Annotated[str, typer.Argument(help="ADSO, например ZSD_A02.")],
    etalon: Annotated[Path, typer.Argument(help="CSV эталона с колонками по InfoObject.")],
    tolerance: Annotated[float | None, typer.Option(help="Допуск по показателям (по умолчанию 0,01).")] = None,
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Сверить активные данные ADSO с эталоном; протокол в Excel и meta.reconcile_result."""
    proj = _project(project)
    with _connect(env_file) as conn:
        try:
            r = reconcile(conn, proj.load_model(), obj, etalon, proj.out_dir, proj.root, tolerance)
        except (ReconcileError, ProjectError) as e:
            raise _fail(str(e)) from None
    typer.echo(f"Сверка {obj} с {etalon.name}: " + ", ".join(f"{s} {r.count(s)}" for s in STATUSES))
    for _, row in r.problems.head(10).iterrows():
        key = " / ".join(str(row[k]) for k in r.spec.keys)
        diffs = ", ".join(f"{m} {row[f'{m}_diff']:+g}" for m in r.spec.measures if row[f"{m}_diff"])
        typer.echo(f"  {row['status']}: {key}" + (f" ({diffs})" if diffs else ""))
    for lower in r.lower:
        typer.echo(f"Нижний слой {lower.object_name}: " + ("совпал" if lower.ok else "тоже не совпал"))
    typer.echo(f"Протокол: {r.excel}")
    if not r.ok:
        raise typer.Exit(EXIT_DATA_ERROR)


SourceUrlOption = Annotated[str, typer.Option(
    "--url", help="Источник: greenplum://user@host:5432/база или teradata://user@host/?logmech=LDAP, "
                  "пароль — из DBT_SRC_PASSWORD.")]
TablesOption = Annotated[str | None, typer.Option(help="Таблицы через запятую (SALES.ORDERS). По умолчанию все.")]


def _source_connect(url: str):
    try:
        connector = teradata.connect if url.split(":", 1)[0].lower() in ("teradata", "td", "vantage") \
            else greenplum.connect
        return connector(url, os.environ.get("DBT_SRC_PASSWORD"))
    except ImportFailed as e:
        raise _fail(str(e), EXIT_ENV_ERROR) from None
    except Exception as e:  # noqa: BLE001 — ошибки драйверов и сети
        raise _fail(f"нет подключения к источнику: {str(e).strip()}", EXIT_ENV_ERROR) from None


def _names(tables: str | None) -> list[str] | None:
    return [t.strip() for t in tables.split(",") if t.strip()] if tables else None


def _print_checks(checks) -> bool:
    for c in checks:
        if c.ok:
            typer.secho(f"  {c.table}: совпало, строк {c.source_rows}, сумм {len(c.sums)}", fg=typer.colors.GREEN)
        else:
            typer.secho(f"  {c.table}: " + "; ".join(c.problems), fg=typer.colors.RED)
    bad = sum(1 for c in checks if not c.ok)
    typer.echo(f"Сверка источника с целью: таблиц {len(checks)}, расхождений {bad}")
    return bad == 0


@app.command("export-data")
def export_data_cmd(
    url: SourceUrlOption,
    out: Annotated[Path, typer.Option(help="Папка для CSV (по одному файлу на таблицу).")] = Path("out/data"),
    tables: TablesOption = None,
    project: ProjectOption = None,
) -> None:
    """Greenplum и Teradata: выгрузить данные таблиц модели в CSV для dbtransfer load (NULL — \\N)."""
    proj = _project(project)
    with _source_connect(url) as src:
        try:
            paths = export_data(src, proj.load_model(), out, _names(tables),
                                progress=lambda t, p: typer.echo(f"  {t.key_name} -> {p}"))
        except (TransferError, ProjectError) as e:
            raise _fail(str(e)) from None
    typer.secho(f"Выгружено таблиц: {len(paths)} в {out}", fg=typer.colors.GREEN)


@app.command("transfer")
def transfer_cmd(
    url: SourceUrlOption,
    tables: TablesOption = None,
    check: Annotated[bool, typer.Option(help="После переноса сверить число строк и суммы.")] = True,
    chunks: Annotated[int, typer.Option(
        help="Перенос и сверка частями по диапазонам целочисленного ключа; обрыв продолжается "
             "с последней части при повторном запуске.")] = 0,
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Greenplum и Teradata: перенести данные таблиц в развёрнутую цель и сверить число строк и суммы с источником."""
    proj = _project(project)
    with _source_connect(url) as src, _connect(env_file) as conn:
        model, rules, _ = _model_package(proj, conn)
        try:
            transfer_data(src, conn, model, rules, proj.out_dir / "data", _names(tables),
                          progress=lambda r: typer.echo(f"  {r.object_name}: {r.rows} строк в {r.table}"),
                          chunks=chunks or None)
            typer.echo(f"Отчёт о пропускной способности: {proj.out_dir / 'data' / 'transfer_report.json'}")
            checks = compare_tables(src, conn, model, rules, _names(tables), chunks=chunks or None) \
                if check else []
        except TransferError as e:
            raise _fail(str(e)) from None
        except LoadError as e:
            raise _fail(f"{e}; " + "; ".join(str(x) for x in e.errors[:5])) from None
    if check and not _print_checks(checks):
        raise typer.Exit(EXIT_DATA_ERROR)


@app.command("compare")
def compare_cmd(
    url: SourceUrlOption,
    tables: TablesOption = None,
    chunks: Annotated[int, typer.Option(
        help="Сверка по диапазонам целочисленного ключа: расхождение локализуется диапазоном.")] = 0,
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Greenplum и Teradata: сверить число строк и суммы числовых колонок источника и цели по каждой таблице."""
    proj = _project(project)
    with _source_connect(url) as src, _connect(env_file) as conn:
        model, rules, _ = _model_package(proj, conn)
        try:
            checks = compare_tables(src, conn, model, rules, _names(tables), chunks=chunks or None)
        except TransferError as e:
            raise _fail(str(e)) from None
    if not _print_checks(checks):
        raise typer.Exit(EXIT_DATA_ERROR)


@app.command("run-demo")
def run_demo_cmd(
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
) -> None:
    """Сквозной сценарий на демо-наборе: от импорта до сверки, с итоговыми метриками."""
    proj = _project(project)
    with _connect(env_file) as conn:
        try:
            s = run_demo(proj, conn, typer.echo, server_dialect(conn))
        except (ScenarioError, LoadError, RunError, ReconcileError, RulesError, ScopeError) as e:
            raise _fail(f"сценарий остановлен: {e}") from None
    r = s.report
    rows = [
        ("Объектов уровня 1", f"{r.by_level[1]} из {r.total} ({r.level1_share:.0%})"),
        ("Ручная работа по нормам", f"{r.hours:g} ч"),
        ("Строк SQL", str(s.package.sql_lines)),
        ("Объектов БД", str(s.package.db_objects)),
        ("Загрузок", ", ".join(f"{name}: {n} строк" for name, _, n in s.loads)),
        *[(f"Сверка {x.object_name}", f"совпало {x.count('совпало')} из {len(x.detail)}") for x in s.reconciles],
        ("Время", f"{s.seconds:.1f} с"),
    ]
    width = max(len(a) for a, _ in rows)
    typer.echo("\nИтог")
    for a, b in rows:
        typer.echo(f"  {a.ljust(width)}  {b}")
    if not s.ok:
        raise _fail("сверка нашла расхождения")
    typer.secho("Демо прошло: цифры совпали с эталоном", fg=typer.colors.GREEN)


@app.command("ui")
def ui_cmd(
    project: ProjectOption = None,
    env_file: EnvOption = Path(".env"),
    port: Annotated[int, typer.Option("--port", help="Порт веб-интерфейса.")] = 8501,
) -> None:
    """Веб-интерфейс: схема потоков, карточки, сложность, SQL, развёртывание, сверка. Открывается в браузере."""
    proj = _project(project)
    app_file = Path(__file__).parent / "ui" / "app.py"
    command = [sys.executable, "-m", "streamlit", "run", str(app_file), "--server.port", str(port),
               "--browser.gatherUsageStats", "false", "--client.toolbarMode", "minimal",
               "--", "--project", str(proj.root), "--env-file", str(env_file.resolve())]
    typer.echo(f"Веб-интерфейс: http://localhost:{port} (остановить: Ctrl+C)")
    try:
        code = subprocess.call(command)
    except KeyboardInterrupt:
        code = 0
    raise typer.Exit(code)


@db_app.command("check")
def db_check(
    env_file: Annotated[Path, typer.Option("--env-file", help="Файл с параметрами подключения.")] = Path(".env"),
) -> None:
    """Проверить подключение к базе: версия СУБД и право создавать схемы."""
    settings = load_db_settings(env_file)
    typer.echo(f"Подключение: {settings.describe()}")
    try:
        info = check_connection(settings)
    except DbError as e:
        typer.secho(f"Ошибка: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_ENV_ERROR) from None
    typer.echo(f"СУБД: {info.version}")
    if info.can_create_schema:
        typer.secho("Права на создание схем есть. Всё готово.", fg=typer.colors.GREEN)
    else:
        typer.secho(f"У пользователя {settings.user} нет права CREATE в базе {settings.dbname}.", fg=typer.colors.RED)
        raise typer.Exit(EXIT_ENV_ERROR)
