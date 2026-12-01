"""Разбор правил трансформаций: шаги (RSTRANRULESTEP/RSTRANSTEPROUT, STEPID в RSTRANFIELD),
участники CompositeProvider из XML_UI и совместимость с ранним форматом выгрузки."""

import csv
import io
from pathlib import Path

import pytest

from dbtransfer.importers.bw_csv import _hcpr_participants, import_bw_export
from dbtransfer.model import ObjectType, RuleKind, Severity

TID = "0B6F3C1A9D2E4F5A8B7C6D5E4F3A2B99"


def write(folder: Path, table: str, header: list[str], rows: list[list[str]]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    (folder / f"{table}.csv").write_text(buf.getvalue(), encoding="utf-8")


def write_tran(folder: Path) -> None:
    write(folder, "RSTRAN",
          ["TRANID", "OBJVERS", "SOURCETYPE", "SOURCENAME", "TARGETTYPE", "TARGETNAME"],
          [[TID, "A", "ADSO", "ZSRC", "ADSO", "ZTGT"]])


def test_step_format_with_multistep_rule_and_routine(tmp_path):
    write_tran(tmp_path)
    write(tmp_path, "RSTRANRULE", ["TRANID", "OBJVERS", "RULEID", "SEGID"],
          [[TID, "A", "0001", "0001"], [TID, "A", "0002", "0001"]])
    write(tmp_path, "RSTRANRULESTEP",
          ["TRANID", "OBJVERS", "RULEID", "STEPID", "STEPTYPE", "SET_CONV", "PARAM"],
          [[TID, "A", "0001", "1", "DIRECT", "", ""],
           [TID, "A", "0002", "1", "ROUTINE", "", ""],
           [TID, "A", "0002", "2", "DIRECT", "", ""]])
    write(tmp_path, "RSTRANSTEPROUT",
          ["TRANID", "OBJVERS", "RULEID", "STEPID", "CODEID", "KIND"],
          [[TID, "A", "0002", "1", "CODE1", "NORMAL"]])
    write(tmp_path, "RSAABAP", ["CODEID", "OBJVERS", "LINE_NO", "LINE"],
          [["CODE1", "A", "000001", "RESULT = SOURCE_FIELDS-F_A."]])
    write(tmp_path, "RSTRANFIELD",
          ["TRANID", "OBJVERS", "RULEID", "STEPID", "SEGID", "PARAMTYPE", "PARAMNM", "FIELDNM"],
          [[TID, "A", "0001", "1", "0001", "0", "P001", "F_A"],
           [TID, "A", "0001", "1", "0001", "1", "P002", "F_B"],
           [TID, "A", "0002", "1", "0001", "1", "P001", "F_C"],
           [TID, "A", "0002", "2", "0001", "0", "P001", "F_C"],
           [TID, "A", "0002", "2", "0001", "1", "P002", "F_D"]])

    model = import_bw_export(tmp_path)
    tran = model.transformations[TID]
    assert len(tran.rules) == 3  # правило 0002 из двух шагов даёт два Rule с одним rule_id
    direct = next(r for r in tran.rules if r.rule_id == 1)
    assert direct.kind == RuleKind.DIRECT and direct.source_fields == ["F_A"] and direct.target_fields == ["F_B"]
    rout = next(r for r in tran.rules if r.kind == RuleKind.ROUTINE)
    assert rout.target_fields == ["F_C"] and rout.routine is not None
    assert "RESULT" in rout.routine.code
    second = next(r for r in tran.rules if r.rule_id == 2 and r.kind == RuleKind.DIRECT)
    assert second.source_fields == ["F_C"] and second.target_fields == ["F_D"]
    assert [i for i in model.issues if i.severity == Severity.ERROR and "RSTRANRULESTEP" in i.message] == []


def test_legacy_single_column_format_still_parsed(tmp_path):
    write_tran(tmp_path)
    write(tmp_path, "RSTRANRULE",
          ["TRANID", "OBJVERS", "RULEID", "SEGID", "RULETYPE", "PARAM", "CODEID"],
          [[TID, "A", "0001", "0001", "DIRECT", "", ""],
           [TID, "A", "0002", "0001", "ROUTINE", "", "CODE2"]])
    write(tmp_path, "RSAABAP", ["CODEID", "OBJVERS", "LINE_NO", "LINE"],
          [["CODE2", "A", "000001", "RESULT = 1."]])
    write(tmp_path, "RSTRANFIELD",
          ["TRANID", "OBJVERS", "RULEID", "SEGID", "PARAMTYPE", "PARAMNM", "FIELDNM"],
          [[TID, "A", "0001", "0001", "0", "P001", "F_A"],
           [TID, "A", "0001", "0001", "1", "P002", "F_B"],
           [TID, "A", "0002", "0001", "1", "P001", "F_C"]])
    # Ранний формат RSOHCPR: одна строка на участника
    write(tmp_path, "RSOHCPR", ["HCPRNM", "OBJVERS", "PARTPROV"],
          [["ZCP01", "A", "ZSRC"], ["ZCP01", "A", "ZTGT"]])

    model = import_bw_export(tmp_path)
    tran = model.transformations[TID]
    assert [r.kind for r in tran.rules] == [RuleKind.DIRECT, RuleKind.ROUTINE]
    assert tran.rules[1].routine is not None and "RESULT" in tran.rules[1].routine.code
    cp = next(o for o in model.others if o.type == ObjectType.COMPOSITE_PROVIDER)
    assert [r.name for r in cp.related] == ["ZSRC", "ZTGT"]


def test_rules_without_steps_and_ruletype_are_an_error(tmp_path):
    write_tran(tmp_path)
    write(tmp_path, "RSTRANRULE", ["TRANID", "OBJVERS", "RULEID", "SEGID"],
          [[TID, "A", "0001", "0001"]])
    model = import_bw_export(tmp_path)
    errors = [i for i in model.issues if i.severity == Severity.ERROR]
    assert any("RSTRANRULESTEP" in i.message for i in errors)
    assert model.transformations[TID].rules == []


def test_composite_provider_from_xml_ui(tmp_path):
    write(tmp_path, "RSOHCPR", ["HCPRNM", "OBJVERS", "XML_UI", "PARTPROV"],
          [["ZCP02", "A",
            '<compositeProvider name="ZCP02"><partProviders>'
            '<partProvider name="ZSRC" /><partProvider name="ZTGT" />'
            "</partProviders></compositeProvider>", ""]])
    model = import_bw_export(tmp_path)
    cp = next(o for o in model.others if o.type == ObjectType.COMPOSITE_PROVIDER)
    assert cp.name == "ZCP02" and [r.name for r in cp.related] == ["ZSRC", "ZTGT"]


@pytest.mark.parametrize("xml,expected", [
    ('<compositeProvider><partProviders><partProvider name="ZSRC" /></partProviders></compositeProvider>',
     ["ZSRC"]),
    ("<compositeProvider><partProvider>ZSRC</partProvider></compositeProvider>", ["ZSRC"]),
    ('<entity xmlns:h="urn:x"><h:partProvider h:name="ZSRC" /></entity>', ["ZSRC"]),
    ("not xml at all", []),
    ("<compositeProvider />", []),
])
def test_hcpr_participants_xml_variants(xml, expected):
    assert _hcpr_participants(xml) == expected
