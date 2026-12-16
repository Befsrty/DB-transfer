"""Перенос диапазонами ключа (объёмный перенос): разбиение ключа, файл прогресса, отчёт, сверка по частям."""

from __future__ import annotations

import json

from dbtransfer.model import DbTable, FieldDef
from dbtransfer.transfer import (
    ColumnCheck,
    KeyRange,
    RangeCheck,
    _read_progress,
    _write_progress,
    _write_report,
    key_ranges,
    range_key,
)


def fld(name: str, datatype: str, key: bool = False, pos: int = 1) -> FieldDef:
    return FieldDef(name=name, position=pos, datatype=datatype, length=10, is_key=key)


def table(*fields: FieldDef) -> DbTable:
    return DbTable(schema_name="src", name="fact", fields=list(fields))


class FakeCursor:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        return self

    def fetchone(self):
        return self.row


class FakeConn:
    """Минимальное подключение для _min_max: одна строка (min, max)."""

    autocommit = False

    def __init__(self, row):
        self.row = row
        self.rolled_back = False

    def cursor(self):
        return FakeCursor(self.row)

    def rollback(self):
        self.rolled_back = True


def test_range_key():
    t = table(fld("id", "INT8", key=True), fld("amount", "DEC", pos=2))
    assert range_key(t).name == "id"
    # Составной ключ, нечисловой ключ и отсутствие ключа разбить нельзя
    assert range_key(table(fld("a", "INT8", key=True), fld("b", "INT8", key=True, pos=2))) is None
    assert range_key(table(fld("code", "CHAR", key=True))) is None
    assert range_key(table(fld("amount", "DEC"))) is None


def test_key_ranges_split():
    t = table(fld("id", "INT8", key=True))
    conn = FakeConn((1, 100))
    f, ranges = key_ranges(conn, t, 4)
    assert f.name == "id" and conn.rolled_back
    assert ranges == [KeyRange(0, 1, 26), KeyRange(1, 26, 51), KeyRange(2, 51, 76), KeyRange(3, 76, None)]
    assert ranges[0].label == "[1, 26)" and ranges[3].label == "[76, …)"
    assert ranges[0].where('"id"') == '"id" >= 1 AND "id" < 26'
    assert ranges[3].where('"id"') == '"id" >= 76'
    # Диапазоны без дыр и без пересечений покрывают [min, max]
    assert [ranges[0].lo, ranges[-1].hi] == [1, None]
    assert all(ranges[i].hi == ranges[i + 1].lo for i in range(len(ranges) - 1))


def test_key_ranges_degenerate():
    t = table(fld("id", "INT8", key=True))
    assert key_ranges(FakeConn((None, None)), t, 4) is None  # пустая таблица
    assert key_ranges(FakeConn((1, 100)), t, 1) is None  # chunks < 2 — перенос целиком
    # Одна строка: единственный открытый диапазон
    _, ranges = key_ranges(FakeConn((7, 7)), t, 5)
    assert ranges == [KeyRange(0, 7, None)]


def test_progress_roundtrip_and_mismatch(tmp_path):
    t = table(fld("id", "INT8", key=True))
    ranges = [KeyRange(0, 1, 51), KeyRange(1, 51, None)]
    path = tmp_path / "src.fact.csv.progress.json"
    state = {"done": [{"range": 0, "rows": 50, "bytes": 900, "seconds": 0.5}]}
    _write_progress(path, t, ranges, state)
    loaded = _read_progress(path, ranges)
    assert loaded["done"] == state["done"] and loaded["table"] == "src.fact"
    # Другой набор диапазонов — прогресс недействителен, таблица начнётся заново
    assert _read_progress(path, [KeyRange(0, 1, None)]) is None
    assert _read_progress(tmp_path / "missing.progress.json", ranges) is None


def test_report_speed(tmp_path):
    path = _write_report(tmp_path, {"src.fact": {"rows": 1000000, "bytes": 40_000_000, "seconds": 10.0,
                                                 "chunks": 8}})
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["tables"]["src.fact"]["rows_per_second"] == 100000.0
    assert report["tables"]["src.fact"]["mb_per_second"] == 4.0
    assert report["total"]["rows"] == 1000000 and report["total"]["chunks"] == 8


def test_range_check_problems():
    bad = RangeCheck("[1, 51)", 50, 49, [ColumnCheck("amount", 100, 99)])
    assert bad.problems == ["[1, 51): строк 50 в источнике, 49 в цели",
                            "[1, 51): сумма amount: 100 в источнике, 99 в цели"]
    assert RangeCheck("[51, …)", 3, 3).ok
