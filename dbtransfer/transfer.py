"""Перенос данных из Greenplum (Yandex MPP, Cloudberry) и Teradata и сверка источника с целью.

Данные идут обычным путём загрузчика: выгрузка таблицы в CSV (Greenplum — COPY … TO STDOUT через мастер,
Teradata — SELECT через teradatasql, значения форматирует Python), затем
load_file в таблицу 1:1. Так работают те же проверки типов, журнал загрузок и перезапись по ключу, что и для
Oracle и MS SQL Server. Для сотен гигабайт это медленно — там нужны gpfdist / PXF или gpcopy между кластерами;
здесь цель — проверить перенос структуры на реальных данных и сверить результат.

Объёмный перенос (chunks=N): таблица с целочисленным ключом режется на диапазоны ключа, каждый диапазон
выгружается и загружается отдельной транзакцией, а факт загрузки пишется в файл прогресса рядом с CSV.
Обрыв (сбой процесса, сети, базы) не заставляет начинать заново: повторный запуск продолжает с первого
незавершённого диапазона. Сверка тем же параметром chunks выполняется по диапазонам, расхождение
локализуется диапазоном. Время и скорость каждого запуска пишутся в transfer_report.json.

Сверка: число строк и суммы всех числовых колонок каждой таблицы в источнике и в цели. Целые и numeric
сравниваются точно, real и double precision — с относительным допуском (порядок сложения по сегментам разный).
В Teradata SUM(INTEGER) — тоже INTEGER и переполняется, поэтому суммы считаются в DECIMAL(38).
"""

from __future__ import annotations

import csv
import json
import math
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from dbtransfer import naming
from dbtransfer.generator.sql import ident
from dbtransfer.generator.tables import TableBuilder
from dbtransfer.generator.types import TypeRules
from dbtransfer.model import DbTable, FieldDef, Model, SourceKind
from dbtransfer.runtime import NULL_MARKER, LoadResult, load_file

NUMBER_TYPES = {"INT1", "INT2", "INT4", "INT8", "DEC", "NUMERIC", "CURR", "QUAN", "FLTP"}
FLOAT_TOLERANCE = 1e-9
# Сессия выгрузки: даты ISO, время в UTC, double precision без потери знаков (в Greenplum 6 по умолчанию 15)
EXPORT_SETTINGS = ("SET DateStyle = 'ISO, YMD'", "SET TimeZone = 'UTC'", "SET extra_float_digits = 3",
                   "SET bytea_output = 'hex'")


# Источники, из которых данные читаются напрямую
TRANSFER_SOURCES = {SourceKind.GREENPLUM: "Greenplum", SourceKind.TERADATA: "Teradata"}
FETCH_ROWS = 10000


class TransferError(Exception):
    """Перенос или сверка не выполнены; текст понятен пользователю."""


class TransferInterrupted(Exception):
    """Перенос прерван извне (обрыв процесса, сети, базы). Повторный запуск продолжит с последней части."""


# Целочисленные типы ключа, по которым таблица режется на диапазоны
INT_KEY_TYPES = {"INT1", "INT2", "INT4", "INT8"}
PROGRESS_SUFFIX = ".progress.json"
REPORT_NAME = "transfer_report.json"


@dataclass(frozen=True)
class KeyRange:
    """Полуоткрытый диапазон целочисленного ключа [lo, hi); у последнего диапазона верх открыт (hi=None)."""

    index: int
    lo: int
    hi: int | None

    @property
    def label(self) -> str:
        return f"[{self.lo}, {self.hi})" if self.hi is not None else f"[{self.lo}, …)"

    def where(self, column: str) -> str:
        if self.hi is None:
            return f"{column} >= {self.lo}"
        return f"{column} >= {self.lo} AND {column} < {self.hi}"


def range_key(t: DbTable) -> FieldDef | None:
    """Колонка разбиения: единственный целочисленный ключ таблицы; иначе None (перенос целиком)."""
    if len(t.key) != 1:
        return None
    f = t.field(t.key[0])
    return f if f is not None and f.datatype in INT_KEY_TYPES else None


def key_ranges(conn, t: DbTable, chunks: int, dbapi: bool = False) -> tuple[FieldDef, list[KeyRange]] | None:
    """Диапазоны ключа примерно равного размера: шаг = ceil((max - min + 1) / chunks).

    None — разбивать нечего (нет целочисленного ключа, таблица пуста или chunks < 2)."""
    f = range_key(t)
    if f is None or chunks < 2:
        return None
    lo, hi = _min_max(conn, _q(f.name), t, dbapi)
    if lo is None:
        return None
    step = max(1, math.ceil((hi - lo + 1) / chunks))
    ranges, start = [], lo
    while start <= hi:
        end = start + step
        ranges.append(KeyRange(len(ranges), start, end if end <= hi else None))
        start = end
    return f, ranges


def _min_max(conn, col: str, t: DbTable, dbapi: bool = False) -> tuple[int | None, int | None]:
    sql = f"SELECT min({col}), max({col}) FROM {_source_name(t)}"
    if dbapi:
        with closing(conn.cursor()) as cur:
            cur.execute(sql)
            row = cur.fetchone()
    else:
        with conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
        if not getattr(conn, "autocommit", False):
            conn.rollback()
    return (int(row[0]), int(row[1])) if row and row[0] is not None else (None, None)


def _q(name: str) -> str:
    """Имя источника всегда в кавычках: в каталоге оно записано точно, с регистром."""
    return '"' + name.replace('"', '""') + '"'


def _source_name(t: DbTable) -> str:
    return f"{_q(t.schema_name)}.{_q(t.name)}"


def _tables(model: Model, names: Iterable[str] | None) -> list[DbTable]:
    if model.source_kind not in TRANSFER_SOURCES:
        raise TransferError("Перенос данных напрямую из базы есть только для источников Greenplum и Teradata; для "
                            "других источников выгрузите CSV и загрузите командой dbtransfer load")
    if not model.tables:
        raise TransferError("В модели нет таблиц 1:1: импортируйте каталог с --target table")
    if not names:
        return sorted(model.tables.values(), key=lambda t: t.key_name)
    result = []
    for name in names:
        t = model.find_table(name)
        if t is None:
            raise TransferError(f"Таблицы {name} нет в модели")
        result.append(t)
    return result


def file_name(t: DbTable) -> str:
    return f"{t.schema_name}.{t.name}.csv"


def export_table(conn, t: DbTable, path: Path, kind: SourceKind = SourceKind.GREENPLUM,
                 where: str = "") -> Path:
    """Выгрузить таблицу источника в CSV: заголовок — имена колонок, NULL — \\N, bytea — 0x и hex.
    where — необязательный фильтр (без слова WHERE) для выгрузки диапазона ключа."""
    if kind != SourceKind.GREENPLUM:
        return export_dbapi(conn, t, path, where)
    columns = []
    for f in sorted(t.fields, key=lambda x: x.position):
        col = _q(f.name)
        expr = f"'0x' || encode({col}, 'hex')" if f.datatype == "BINARY" else col  # пустой bytea — 0x, не NULL
        columns.append(f"{expr} AS {col}")
    sql = (f"COPY (SELECT {', '.join(columns)} FROM {_source_name(t)}"
           f"{f' WHERE {where}' if where else ''}) TO STDOUT "
           f"WITH (FORMAT csv, HEADER true, NULL '{NULL_MARKER}')")
    path.parent.mkdir(parents=True, exist_ok=True)
    with conn.cursor() as cur:
        for setting in EXPORT_SETTINGS:
            cur.execute(setting)
        with path.open("wb") as out, cur.copy(sql) as copy:
            for chunk in copy:
                out.write(chunk)
    if not getattr(conn, "autocommit", False):
        conn.rollback()
    return path


def csv_value(value) -> str:
    """Значение из драйвера DB-API (teradatasql) -> текст CSV в форме, которую понимает загрузчик."""
    if value is None:
        return NULL_MARKER
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes | bytearray | memoryview):
        return "0x" + bytes(value).hex()
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")  # без показателя степени: 1E+3 -> 1000
    if isinstance(value, float):
        return repr(value)  # кратчайшая запись без потери знаков
    return str(value)


def export_dbapi(conn, t: DbTable, path: Path, where: str = "") -> Path:
    """Выгрузка через DB-API (Teradata): SELECT всех колонок, значения пишутся порциями по FETCH_ROWS."""
    fields = sorted(t.fields, key=lambda x: x.position)
    sql = (f"SELECT {', '.join(_q(f.name) for f in fields)} FROM {_source_name(t)}"
           f"{f' WHERE {where}' if where else ''}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(conn.cursor()) as cur, path.open("w", encoding="utf-8", newline="") as out:
        cur.execute(sql)
        writer = csv.writer(out)
        writer.writerow([f.name for f in fields])
        while chunk := cur.fetchmany(FETCH_ROWS):
            writer.writerows([csv_value(v) for v in row] for row in chunk)
    return path


def export_data(conn, model: Model, out_dir: Path, names: Iterable[str] | None = None,
                progress: Callable[[DbTable, Path], None] | None = None) -> list[Path]:
    paths = []
    for t in _tables(model, names):
        path = export_table(conn, t, out_dir / file_name(t), model.source_kind)
        paths.append(path)
        if progress:
            progress(t, path)
    return paths


def transfer_data(source_conn, target_conn, model: Model, rules: TypeRules, work_dir: Path,
                  names: Iterable[str] | None = None,
                  progress: Callable[[LoadResult], None] | None = None,
                  chunks: int | None = None,
                  after_chunk: Callable[[DbTable, KeyRange], None] | None = None) -> list[LoadResult]:
    """Перенести данные таблиц: выгрузка из источника и загрузка в развёрнутую цель.

    Без chunks перенос полный: таблица цели очищается в той же транзакции, что и загрузка, поэтому
    повторный запуск не удваивает строки таблиц без ключа, а при ошибке в таблице остаются прежние данные.

    С chunks >= 2 таблицы с целочисленным ключом переносятся диапазонами ключа; каждый диапазон —
    отдельная выгрузка и загрузка с записью в файл прогресса. Обрыв (исключение, сбой процесса) не
    откатывает завершённые диапазоны: повторный запуск с тем же chunks продолжает с первого
    незавершённого. Смена набора диапазонов (другой chunks) начинает таблицу заново."""
    builder = TableBuilder(model, rules)
    results, report = [], {}
    for t in _tables(model, names):
        ranged = key_ranges(source_conn, t, chunks or 0, dbapi=model.source_kind == SourceKind.TERADATA)
        if ranged is None:
            result, stat = _transfer_whole(source_conn, target_conn, model, rules, builder, t, work_dir)
            results.append(result)
            report[t.key_name] = stat
        else:
            result, stat = _transfer_ranged(source_conn, target_conn, model, rules, builder, t, work_dir,
                                            *ranged, progress, after_chunk)
            results.append(result)
            report[t.key_name] = stat
        if progress:
            progress(results[-1])
    _write_report(work_dir, report)
    return results


def _transfer_whole(source_conn, target_conn, model, rules, builder, t, work_dir) -> tuple[LoadResult, dict]:
    """Полный перенос таблицы (прежнее поведение) с замером скорости для отчёта."""
    started = perf_counter()
    path = export_table(source_conn, t, work_dir / file_name(t), model.source_kind)
    try:
        target_conn.execute(f"TRUNCATE {builder.db_table(t).qname}")  # без commit: его делает load_file
        result = load_file(target_conn, model, rules, t.key_name, path, force=True)
    except Exception:
        target_conn.rollback()
        raise
    return result, {"rows": result.rows, "bytes": path.stat().st_size, "seconds": perf_counter() - started,
                    "chunks": 1}


def _transfer_ranged(source_conn, target_conn, model, rules, builder, t: DbTable, work_dir: Path,
                     key: FieldDef, ranges: list[KeyRange],
                     progress: Callable[[LoadResult], None] | None,
                     after_chunk: Callable[[DbTable, KeyRange], None] | None) -> tuple[LoadResult, dict]:
    """Перенос диапазонами ключа с перезапуском: файл прогресса — источник истины о завершённых частях."""
    progress_path = work_dir / f"{file_name(t)}{PROGRESS_SUFFIX}"
    state = _read_progress(progress_path, ranges)
    if state is None:  # новый запуск или другой набор диапазонов: таблицу начинаем с чистого листа
        target_conn.execute(f"TRUNCATE {builder.db_table(t).qname}")
        target_conn.commit()  # точка старта: дальше каждый диапазон фиксируется отдельно
        state = {"done": []}
        _write_progress(progress_path, t, ranges, state)
    done = {d["range"] for d in state["done"]}
    last: LoadResult | None = None
    for r in ranges:
        if r.index in done:
            continue
        started = perf_counter()
        path = work_dir / f"{file_name(t)}.{r.index:04d}.csv"
        export_table(source_conn, t, path, model.source_kind, where=r.where(_q(key.name)))
        size = path.stat().st_size
        try:
            result = load_file(target_conn, model, rules, t.key_name, path, force=True)
        except Exception:
            target_conn.rollback()
            raise
        seconds = perf_counter() - started
        path.unlink()  # диапазон загружен: CSV больше не нужен, диск занимает только текущая часть
        state["done"].append({"range": r.index, "rows": result.rows, "bytes": size,
                              "seconds": round(seconds, 3)})
        _write_progress(progress_path, t, ranges, state)
        last = result
        if progress:
            progress(LoadResult(result.load_id, f"{t.key_name} {r.label}", result.table, result.rows,
                                result.file_name, result.warnings))
        if after_chunk:
            after_chunk(t, r)
    rows = sum(d["rows"] for d in state["done"])
    stat = {"rows": rows, "bytes": sum(d["bytes"] for d in state["done"]),
            "seconds": round(sum(d["seconds"] for d in state["done"]), 3), "chunks": len(ranges),
            "resumed": len(done) > 0}
    progress_path.unlink()  # таблица завершена целиком: прогресс больше не нужен
    qname = builder.db_table(t).qname
    return LoadResult(last.load_id if last else 0, t.key_name, last.table if last else qname, rows,
                      last.file_name if last else ""), stat


def _progress_ranges(ranges: list[KeyRange]) -> list[list[int | None]]:
    return [[r.lo, r.hi] for r in ranges]


def _read_progress(path: Path, ranges: list[KeyRange]) -> dict | None:
    """Состояние прерванного переноса; None, если файла нет или он от другого набора диапазонов."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if state.get("ranges") != _progress_ranges(ranges) or not isinstance(state.get("done"), list):
        return None
    return state


def _write_progress(path: Path, t: DbTable, ranges: list[KeyRange], state: dict) -> None:
    """Атомарная перезапись файла прогресса: обрыв не оставляет полузаписанный файл."""
    payload = {"table": t.key_name, "ranges": _progress_ranges(ranges), **state}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _write_report(work_dir: Path, tables: dict[str, dict]) -> Path:
    """Отчёт о пропускной способности переноса (требование по объёмам): строки, байты, секунды, темп."""
    def stat(s: dict) -> dict:
        seconds = max(s["seconds"], 1e-9)
        return {**s, "rows_per_second": round(s["rows"] / seconds, 1),
                "mb_per_second": round(s["bytes"] / seconds / 1e6, 2)}

    report = {"generated_at": datetime.now().isoformat(timespec="seconds"),
              "tables": {name: stat(s) for name, s in tables.items()}}
    report["total"] = stat({"rows": sum(s["rows"] for s in tables.values()),
                            "bytes": sum(s["bytes"] for s in tables.values()),
                            "seconds": round(sum(s["seconds"] for s in tables.values()), 3),
                            "chunks": sum(s["chunks"] for s in tables.values())})
    path = work_dir / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# --- сверка источника с целью ---

@dataclass
class ColumnCheck:
    column: str
    source: Decimal | float | None
    target: Decimal | float | None
    exact: bool = True

    @property
    def ok(self) -> bool:
        if self.source is None or self.target is None:
            return self.source is None and self.target is None
        if self.exact:
            return Decimal(self.source) == Decimal(self.target)
        a, b = float(self.source), float(self.target)
        return math.isclose(a, b, rel_tol=FLOAT_TOLERANCE, abs_tol=FLOAT_TOLERANCE)


@dataclass
class RangeCheck:
    """Сверка одного диапазона ключа (объёмная сверка по частям)."""

    label: str
    source_rows: int
    target_rows: int
    sums: list[ColumnCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.source_rows == self.target_rows and all(c.ok for c in self.sums)

    @property
    def problems(self) -> list[str]:
        result = []
        if self.source_rows != self.target_rows:
            result.append(f"{self.label}: строк {self.source_rows} в источнике, {self.target_rows} в цели")
        result += [f"{self.label}: сумма {c.column}: {c.source} в источнике, {c.target} в цели"
                   for c in self.sums if not c.ok]
        return result


@dataclass
class TableCheck:
    table: str  # SCHEMA.TABLE в источнике
    target: str  # схема.таблица в цели
    source_rows: int | None = None
    target_rows: int | None = None
    sums: list[ColumnCheck] = field(default_factory=list)
    error: str = ""
    ranges: list[RangeCheck] = field(default_factory=list)  # сверка по диапазонам ключа (chunks)

    @property
    def ok(self) -> bool:
        return (not self.error and self.source_rows == self.target_rows
                and all(c.ok for c in self.sums) and all(r.ok for r in self.ranges))

    @property
    def problems(self) -> list[str]:
        if self.error:
            return [self.error]
        result = []
        if self.source_rows != self.target_rows:
            result.append(f"строк {self.source_rows} в источнике, {self.target_rows} в цели")
        result += [f"сумма {c.column}: {c.source} в источнике, {c.target} в цели" for c in self.sums if not c.ok]
        for r in self.ranges:
            result += r.problems
        return result


def _measures(t: DbTable) -> list[FieldDef]:
    return [f for f in sorted(t.fields, key=lambda x: x.position) if f.datatype in NUMBER_TYPES]


def _teradata_sum(f: FieldDef) -> str:
    """Сумма в Teradata без переполнения: SUM(INTEGER) там INTEGER, SUM(DECIMAL(9,2)) — DECIMAL(15,2)."""
    col = _q(f.name)
    if f.datatype in ("FLTP", "NUMERIC"):
        return f"SUM({col})"
    return f"SUM(CAST({col} AS DECIMAL(38,{f.decimals if f.datatype == 'DEC' else 0})))"


def _totals(conn, table: str, sums: list[str], count: str = "count(*)", dbapi: bool = False,
            where: str = "") -> tuple[int, list]:
    sql = f"SELECT {', '.join([count, *sums])} FROM {table}{f' WHERE {where}' if where else ''}"
    if dbapi:
        with closing(conn.cursor()) as cur:
            cur.execute(sql)
            row = cur.fetchone()
        return int(row[0]), list(row[1:])
    with conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    if not getattr(conn, "autocommit", False):
        conn.rollback()
    return int(row[0]), list(row[1:])


def _sum_expressions(t: DbTable, teradata: bool, target: bool) -> list[str]:
    """Выражения сумм числовых колонок: источник — с именами каталога, цель — с именами генератора."""
    if target:
        return [f"sum({ident(naming.db_name(f.name))})" for f in _measures(t)]
    if teradata:
        return [_teradata_sum(f) for f in _measures(t)]
    return [f"sum({_q(f.name)})" for f in _measures(t)]


def compare_tables(source_conn, target_conn, model: Model, rules: TypeRules,
                   names: Iterable[str] | None = None, chunks: int | None = None) -> list[TableCheck]:
    """Число строк и суммы числовых колонок в источнике и в цели по каждой таблице 1:1.

    С chunks >= 2 таблицы с целочисленным ключом сверяются по диапазонам ключа: итоги таблицы
    собираются из диапазонов, а расхождение локализуется конкретным диапазоном."""
    builder = TableBuilder(model, rules)
    teradata = model.source_kind == SourceKind.TERADATA
    checks = []
    for t in _tables(model, names):
        target = builder.db_table(t)
        check = TableCheck(table=t.key_name, target=target.qname)
        measures = _measures(t)
        try:
            if teradata:
                check.source_rows, source = _totals(source_conn, _source_name(t),
                                                    [_teradata_sum(f) for f in measures],
                                                    "CAST(COUNT(*) AS BIGINT)", dbapi=True)
            else:
                check.source_rows, source = _totals(source_conn, _source_name(t),
                                                    [f"sum({_q(f.name)})" for f in measures])
            check.target_rows, actual = _totals(target_conn, target.qname,
                                                [f"sum({ident(naming.db_name(f.name))})" for f in measures])
            check.sums = [ColumnCheck(f.name, s, a, exact=f.datatype != "FLTP")
                          for f, s, a in zip(measures, source, actual, strict=True)]
            ranged = key_ranges(source_conn, t, chunks or 0, dbapi=teradata)
            if ranged is not None:
                key, ranges = ranged
                check.ranges = _compare_ranges(source_conn, target_conn, t, target.qname, key, ranges,
                                               measures, teradata)
        except Exception as e:  # noqa: BLE001 — ошибки драйверов и сети одинаково попадают в протокол
            for conn in (target_conn,) if teradata else (source_conn, target_conn):
                if not getattr(conn, "autocommit", False):
                    conn.rollback()
            check.error = str(e).strip().splitlines()[0]
        checks.append(check)
    return checks


def _compare_ranges(source_conn, target_conn, t: DbTable, target: str, key: FieldDef,
                    ranges: list[KeyRange], measures: list[FieldDef], teradata: bool) -> list[RangeCheck]:
    """Сверка каждого диапазона: count и суммы по одному и тому же диапазону ключа в обеих базах."""
    source_sums = _sum_expressions(t, teradata, target=False)
    target_sums = _sum_expressions(t, teradata, target=True)
    count = "CAST(COUNT(*) AS BIGINT)" if teradata else "count(*)"
    result = []
    for r in ranges:
        s_rows, s_vals = _totals(source_conn, _source_name(t), source_sums, count, dbapi=teradata,
                                 where=r.where(_q(key.name)))
        t_rows, t_vals = _totals(target_conn, target, target_sums, where=r.where(ident(naming.db_name(key.name))))
        result.append(RangeCheck(r.label, s_rows, t_rows,
                                 [ColumnCheck(f.name, s, a, exact=f.datatype != "FLTP")
                                  for f, s, a in zip(measures, s_vals, t_vals, strict=True)]))
    return result
