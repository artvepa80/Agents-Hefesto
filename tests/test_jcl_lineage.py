"""JCL lineage (``--lineage``): jobs, steps, datasets, programs and ASSIGN DD names."""

import json
from pathlib import Path
from typing import Dict, List

import pytest
from click.testing import CliRunner

from hefesto.analyzers.devops.jcl_reader import build_model
from hefesto.cli.main import cli


def fixed(*lines: str) -> str:
    return "\n".join(f"000100 {line}" for line in lines) + "\n"


def prog(name: str, *body: str, files: str = "") -> str:
    env = []
    if files:
        env = [
            "ENVIRONMENT DIVISION.",
            "INPUT-OUTPUT SECTION.",
            "FILE-CONTROL.",
            *files.splitlines(),
        ]
    return fixed(
        "IDENTIFICATION DIVISION.",
        f"PROGRAM-ID. {name}.",
        *env,
        "DATA DIVISION.",
        "WORKING-STORAGE SECTION.",
        "01 WS-DD PIC X(8).",
        "PROCEDURE DIVISION.",
        *body,
        "    GOBACK.",
    )


def jcl(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def write(root: Path, files: Dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def run(root: Path, *extra: str) -> dict:
    result = CliRunner().invoke(cli, ["analyze", str(root), "--output", "json", "--quiet", *extra])
    assert result.exit_code in (0, 1), result.output
    return json.loads(result.output[result.output.index("{") :])


def lineage(tmp_path: Path, files: Dict[str, str]) -> dict:
    return run(write(tmp_path, files), "--lineage")["lineage"]


def edges(lin: dict, kind: str) -> List[tuple]:
    return sorted(
        (e["from"], e["to"], e.get("dd", ""), e.get("via", ""))
        for e in lin["edges"]
        if e["kind"] == kind
    )


def refs(lin: dict, kind: str) -> List[tuple]:
    return sorted(
        (r["from"], r["class"], r["target"], r.get("via", ""))
        for r in lin["references"]
        if r["kind"] == kind
    )


def unresolved(lin: dict) -> List[tuple]:
    return sorted((u["kind"], u["from"], u["expression"], u["reason"]) for u in lin["unresolved"])


def node_ids(lin: dict, kind: str) -> List[str]:
    return sorted(n["id"] for n in lin["nodes"] if n["kind"] == kind)


JOB = "//PAYJOB   JOB (ACCT),'PAY',CLASS=A"


# ------------------------------------------------------------ JCL without COBOL


def test_jcl_without_cobol_has_jobs_steps_and_datasets(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "jcl/pay.jcl": jcl(
                JOB,
                "//* a comment line",
                "//STEP1    EXEC PGM=IEFBR14",
                "//OUT      DD DSN=PAY.MASTER.FILE,DISP=SHR",
                "//STEP2    EXEC PGM=PAYCALC",
            )
        },
    )
    path = str(tmp_path / "jcl/pay.jcl")
    assert node_ids(lin, "jcl_job") == [f"jcl_job:PAYJOB@{path}"]
    assert node_ids(lin, "jcl_step") == [
        f"jcl_step:PAYJOB.STEP1@{path}",
        f"jcl_step:PAYJOB.STEP2@{path}",
    ]
    assert node_ids(lin, "dataset") == ["dataset:PAY.MASTER.FILE"]
    assert edges(lin, "DD_DATASET") == [
        (f"jcl_step:PAYJOB.STEP1@{path}", "dataset:PAY.MASTER.FILE", "OUT", "")
    ]
    # No COBOL in the tree: utilities are system, the rest external, never an edge.
    assert edges(lin, "EXEC_PGM") == []
    assert refs(lin, "EXEC_PGM") == [
        (f"jcl_step:PAYJOB.STEP1@{path}", "system", "IEFBR14", ""),
        (f"jcl_step:PAYJOB.STEP2@{path}", "external", "PAYCALC", ""),
    ]
    step = [e for e in lin["edges"] if e["kind"] == "DD_DATASET"][0]
    assert (step["source_file"], step["line"]) == (path, 4)


def test_without_the_flag_jcl_changes_nothing(tmp_path):
    root = write(tmp_path, {"pay.jcl": jcl(JOB, "//S1 EXEC PGM=IEFBR14"), "m.py": "x = 1\n"})
    plain = run(root)
    assert "lineage" not in plain
    assert [f["file"] for f in plain["files"]] == [str(root / "m.py")]
    flagged = run(root, "--lineage")
    flagged.pop("lineage")
    for data in (plain, flagged):
        data.pop("timestamp", None)
        data.get("summary", {}).pop("duration_seconds", None)
        data.get("meta", {}).pop("duration_seconds", None)
    strip = [{k: v for k, v in f.items() if k != "duration_ms"} for f in plain["files"]]
    assert [{k: v for k, v in f.items() if k != "duration_ms"} for f in flagged["files"]] == strip
    assert flagged["summary"]["total_issues"] == plain["summary"]["total_issues"]


def test_no_jcl_and_no_cobol_still_has_no_lineage(tmp_path):
    assert "lineage" not in run(write(tmp_path, {"m.py": "x = 1\n"}), "--lineage")


def test_only_jcl_extensions_are_read(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "a.jcl": jcl(JOB, "//S1 EXEC PGM=IEFBR14"),
            "b.template": jcl("//OTHER JOB", "//S1 EXEC PGM=IEFBR14"),
            "node_modules/c.jcl": jcl("//VENDOR JOB", "//S1 EXEC PGM=IEFBR14"),
        },
    )
    assert [n["name"] for n in lin["nodes"] if n["kind"] == "jcl_job"] == ["PAYJOB"]


# ------------------------------------------------------------ statements


def test_continuation_column_72_and_inline_comments(tmp_path):
    long = "//IN       DD DSN=PAY.INPUT.DATA,          A COMMENT AFTER THE OPERANDS"
    lin = lineage(
        tmp_path,
        {
            "a.jcl": jcl(
                JOB,
                "//S1       EXEC PGM=SORT,",
                "//            PARM='X'",
                long,
                "//            DISP=SHR" + " " * 51 + "SEQ00001",
            )
        },
    )
    assert node_ids(lin, "dataset") == ["dataset:PAY.INPUT.DATA"]
    assert [r["target"] for r in lin["references"]] == ["SORT"]


def test_in_stream_data_is_not_read_as_statements(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "a.jcl": jcl(
                JOB,
                "//S1       EXEC PGM=IEBGENER",
                "//SYSUT1   DD DATA,DLM=$$",
                "//S9       EXEC PGM=NOTREAL",
                "//X        DD DSN=NOT.A.DATASET",
                "$$",
                "//SYSIN    DD *",
                "  GENERATE MAXFLDS=1",
                "/*",
                "//SYSUT2   DD DSN=PAY.COPY,DISP=SHR",
            )
        },
    )
    assert [r["target"] for r in lin["references"]] == ["IEBGENER"]
    assert node_ids(lin, "dataset") == ["dataset:PAY.COPY"]


def test_symbols_temporary_and_referback_are_never_edges(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "a.jcl": jcl(
                JOB,
                "//S1       EXEC PGM=&PGMNAME",
                "//IN       DD DSN=&HLQ..PAY.DATA,DISP=SHR",
                "//TMP      DD DSN=&&WORK,DISP=(NEW,PASS)",
                "//S2       EXEC PGM=*.S1.SYSLMOD",
                "//NUL      DD DUMMY",
                "//OUT      DD SYSOUT=*",
            ),
        },
    )
    s1 = f"jcl_step:PAYJOB.S1@{tmp_path / 'a.jcl'}"
    s2 = f"jcl_step:PAYJOB.S2@{tmp_path / 'a.jcl'}"
    assert lin["edges"] == []
    assert node_ids(lin, "dataset") == []
    assert unresolved(lin) == [
        ("DD_DATASET", s1, "&&WORK", "temporary"),
        ("DD_DATASET", s1, "&HLQ..PAY.DATA", "symbol"),
        ("EXEC_PGM", s1, "&PGMNAME", "symbol"),
        ("EXEC_PGM", s2, "*.S1.SYSLMOD", "referback"),
    ]


def test_in_repo_program_is_an_edge_and_wins_over_the_utility_table(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "cbl/PAYCALC.cbl": prog("PAYCALC"),
            "cbl/SORT.cbl": prog("SORT"),
            "a.jcl": jcl(JOB, "//S1 EXEC PGM=PAYCALC", "//S2 EXEC PGM=SORT"),
        },
    )
    path = tmp_path / "a.jcl"
    assert edges(lin, "EXEC_PGM") == [
        (f"jcl_step:PAYJOB.S1@{path}", "program:PAYCALC", "", ""),
        (f"jcl_step:PAYJOB.S2@{path}", "program:SORT", "", ""),
    ]
    assert lin["references"] == []


# ------------------------------------------------------------ indirect programs


def test_ikjeft01_run_program_in_stream(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "a.jcl": jcl(
                JOB,
                "//S1       EXEC PGM=IKJEFT01",
                "//SYSTSIN  DD *",
                "  DSN SYSTEM(DB2P)",
                "  RUN PROGRAM(B) PLAN(BPLAN)",
                "  RUN PROGRAM(DSNTIAD) PLAN(X)",
                "  END",
                "/*",
                "//S2       EXEC PGM=IKJEFT1B",
                "//SYSTSIN  DD DSN=PAY.CNTL(RUNB),DISP=SHR",
            ),
        },
    )
    path = tmp_path / "a.jcl"
    s1, s2 = (f"jcl_step:PAYJOB.{s}@{path}" for s in ("S1", "S2"))
    assert edges(lin, "EXEC_PGM") == [(s1, "program:B", "", "IKJEFT01")]
    assert refs(lin, "EXEC_PGM") == [
        (s1, "system", "DSNTIAD", "IKJEFT01"),
        (s1, "system", "IKJEFT01", ""),
        (s2, "system", "IKJEFT1B", ""),
    ]
    assert unresolved(lin) == [("EXEC_PGM", s2, "PAY.CNTL(RUNB)", "systsin_not_inline")]
    run_edge = [e for e in lin["edges"] if e["kind"] == "EXEC_PGM"][0]
    assert run_edge["line"] == 5


def test_dfsrrc00_second_parm_operand(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "a.jcl": jcl(
                JOB,
                "//S1 EXEC PGM=DFSRRC00,PARM='DLI,B,BPSB'",
                "//S2 EXEC PGM=DFSRRC00,PARM=(BMP,&MBR,PSB)",
                "//S3 EXEC PGM=DFSRRC00,PARM='ULU,DFSURGU0,DBD'",
            ),
        },
    )
    path = tmp_path / "a.jcl"
    s1, s2, s3 = (f"jcl_step:PAYJOB.{s}@{path}" for s in ("S1", "S2", "S3"))
    assert edges(lin, "EXEC_PGM") == [(s1, "program:B", "", "DFSRRC00")]
    assert (s3, "system", "DFSURGU0", "DFSRRC00") in refs(lin, "EXEC_PGM")
    assert unresolved(lin) == [("EXEC_PGM", s2, "&MBR", "symbol")]


# ------------------------------------------------------------ PROCs and INCLUDE


def test_cataloged_proc_is_expanded_and_override_replaces_its_dd(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "proc/PAYPROC.prc": jcl(
                "//PAYPROC  PROC",
                "//RUN      EXEC PGM=B",
                "//IN       DD DSN=PAY.DEFAULT.IN,DISP=SHR",
                "//LOG      DD DSN=PAY.LOG,DISP=SHR",
                "//         PEND",
            ),
            "a.jcl": jcl(
                JOB,
                "//CALL1    EXEC PAYPROC",
                "//RUN.IN   DD DSN=PAY.OVERRIDE.IN,DISP=SHR",
                "//CALL2    EXEC PROC=MISSING",
            ),
        },
    )
    path = tmp_path / "a.jcl"
    step = f"jcl_step:PAYJOB.CALL1.RUN@{path}"
    assert edges(lin, "EXEC_PGM") == [(step, "program:B", "", "")]
    assert edges(lin, "DD_DATASET") == [
        (step, "dataset:PAY.LOG", "LOG", ""),
        (step, "dataset:PAY.OVERRIDE.IN", "IN", ""),
    ]
    assert unresolved(lin) == [
        ("EXEC_PROC", f"jcl_step:PAYJOB.CALL2@{path}", "MISSING", "proc_not_found")
    ]
    exec_edge = [e for e in lin["edges"] if e["kind"] == "EXEC_PGM"][0]
    assert exec_edge["source_file"] == str(tmp_path / "proc/PAYPROC.prc")


def _dds(model, path: str) -> List[tuple]:
    (resolved,) = [r for r in model.steps if r.path == path]
    return [(d.name, d.dsn) for d in resolved.step.dds]


def test_overrides_replace_in_place_add_new_dds_and_skip_unknown_steps():
    # z/OS: an override changes the procedure DD of that name; a new name adds a DD.
    proc = jcl(
        "//PAYPROC  PROC",
        "//RUN      EXEC PGM=B",
        "//IN       DD DSN=PAY.IN,DISP=SHR",
        "//LOG      DD DSN=PAY.LOG,DISP=SHR",
        "//OUT      DD DSN=PAY.OUT,DISP=SHR",
        "//OTHER    EXEC PGM=C",
        "//X        DD DSN=PAY.X,DISP=SHR",
        "//         PEND",
    )
    job = jcl(
        JOB,
        "//CALL1    EXEC PAYPROC",
        "//RUN.LOG  DD DSN=PAY.LOG2,DISP=SHR",
        "//RUN.NEW  DD DSN=PAY.NEW,DISP=SHR",
        "//NOPE.Y   DD DSN=PAY.Y,DISP=SHR",
        "//OTHER.X  DD DSN=PAY.X2,DISP=SHR",
    )
    model = build_model([("proc/PAYPROC.prc", proc), ("a.jcl", job)])
    assert [r.path for r in model.steps] == ["PAYJOB.CALL1.RUN", "PAYJOB.CALL1.OTHER"]
    assert _dds(model, "PAYJOB.CALL1.RUN") == [
        ("IN", "PAY.IN"),
        ("LOG", "PAY.LOG2"),
        ("OUT", "PAY.OUT"),
        ("NEW", "PAY.NEW"),
    ]
    assert _dds(model, "PAYJOB.CALL1.OTHER") == [("X", "PAY.X2")]


def _places(model, path: str) -> List[tuple]:
    (resolved,) = [r for r in model.steps if r.path == path]
    return [(d.name, d.dsn, Path(d.file).name, d.line) for d in resolved.step.dds]


# IBM, z/OS MVS JCL Reference, "Examples of procedures", Example 3: the job and its
# cataloged procedure WRIT35, with the in-stream data shortened to one line.
WRIT35 = jcl(
    "//       PROC",
    "//PSTEP1 EXEC PGM=WT1,TIME=(,50)",
    "//DD1    DD   DSNAME=DATA1,DISP=(NEW,DELETE),SPACE=(TRK,(10,2)),",
    "//        UNIT=3390,VOL=SER=1095",
    "//DD2    DD   DSNAME=&&WORK,UNIT=SYSDA,SPACE=(CYL,(10,1)),",
    "//        DISP=(,PASS)",
    "//PSTEP2 EXEC PGM=WT2,TIME=(,30)",
    "//DD3    DD   DSNAME=*.PSTEP1.DD2,DISP=(OLD,DELETE)",
    "//PSTEP3 EXEC PGM=UPDT,TIME=(,45),RD=RNC",
    "//DD4    DD   SYSOUT=*",
    "//DD5    DD   DSNAME=DATA3,UNIT=3390,DISP=OLD,",
    "//        VOLUME=SER=335006",
    "//DD6    DD   DSNAME=QOUT,UNIT=3390",
    "//DD7    DD   SYSOUT=H",
    "//DD8    DD   DSNAME=A.B,DISP=(NEW,CATLG,DELETE),",
    "//            SPACE=(TRK,(1)),EXPDT=92365,UNIT=SYSDA",
)
JOBB = jcl(
    "//JOBB        JOB  ACCT23,'G. HILL'",
    "//STEPB       EXEC PROC=WRIT35,COND.PSTEP3=(4,GT,PSTEP1),RD=R",
    "//PSTEP1.DD1  DD   VOLUME=SER=,UNIT=SYSDA,DISP=(NEW,CATLG)",
    "//PSTEP1.INDS DD   *",
    "              (data)",
    "/*",
    "//PSTEP2.DD3  DD   DISP=(OLD,KEEP)",
    "//PSTEP3.DD5  DD   DUMMY",
    "//PSTEP3.DD6  DD   DSNAME=A.B.C",
    "//PSTEP3.DD8  DD   EXPDT=",
)


def test_an_override_merges_with_the_proc_dd_as_in_ibm_example_3():
    # IBM: "The override operation merges the parameters from an overriding statement
    # with those in the overridden statement." DD1, DD3 and DD8 keep their data sets
    # (and the PROC line that names them), DUMMY nullifies DD5, DSNAME replaces DD6's
    # and INDS is added. "DD2, DD4, and DD7 were not modified."
    model = build_model([("proclib/WRIT35.prc", WRIT35), ("jobb.jcl", JOBB)])
    assert _places(model, "JOBB.STEPB.PSTEP1") == [
        ("DD1", "DATA1", "WRIT35.prc", 3),
        ("DD2", "&&WORK", "WRIT35.prc", 5),
        ("INDS", None, "jobb.jcl", 4),
    ]
    assert _places(model, "JOBB.STEPB.PSTEP2") == [("DD3", "*.PSTEP1.DD2", "WRIT35.prc", 8)]
    assert _places(model, "JOBB.STEPB.PSTEP3") == [
        ("DD4", None, "WRIT35.prc", 10),
        ("DD5", None, "jobb.jcl", 8),
        ("DD6", "A.B.C", "jobb.jcl", 9),
        ("DD7", None, "WRIT35.prc", 14),
        ("DD8", "A.B", "WRIT35.prc", 15),
    ]
    (step1,) = [r.step for r in model.steps if r.path == "JOBB.STEPB.PSTEP1"]
    assert step1.dds[2].data == [(5, "              (data)")]


def test_ibm_example_3_lineage_keeps_the_data_sets_the_overrides_do_not_replace(tmp_path):
    lin = lineage(tmp_path, {"proclib/WRIT35.prc": WRIT35, "jobb.jcl": JOBB})
    s1, s2, s3 = (
        f"jcl_step:JOBB.STEPB.{p}@{tmp_path / 'jobb.jcl'}" for p in ("PSTEP1", "PSTEP2", "PSTEP3")
    )
    assert edges(lin, "DD_DATASET") == [
        (s1, "dataset:DATA1", "DD1", ""),
        (s3, "dataset:A.B", "DD8", ""),
        (s3, "dataset:A.B.C", "DD6", ""),
    ]
    assert unresolved(lin) == [
        ("DD_DATASET", s1, "&&WORK", "temporary"),
        ("DD_DATASET", s2, "*.PSTEP1.DD2", "referback"),
    ]
    places = {
        e["dd"]: (Path(e["source_file"]).name, e["line"])
        for e in lin["edges"]
        if e["kind"] == "DD_DATASET"
    }
    assert places == {"DD1": ("WRIT35.prc", 3), "DD6": ("jobb.jcl", 9), "DD8": ("WRIT35.prc", 15)}


# An in-stream PROC whose SYSUT1 concatenates two data sets.
MIEP = (
    "//MIEP     PROC",
    "//ST       EXEC PGM=IDCAMS",
    "//SYSUT1   DD DSN=NL58.FILE1,DISP=SHR",
    "//         DD DSN=NL58.FILE2,DISP=SHR",
    "//SYSIN    DD DSN=NL58.CTL,DISP=SHR",
    "//         PEND",
)


def _miep_dds(*overrides: str) -> List[tuple]:
    job = jcl("//NL58JOB  JOB", *MIEP, "//ST1      EXEC MIEP", *overrides)
    return _dds(build_model([("a.jcl", job)]), "NL58JOB.ST1.ST")


@pytest.mark.parametrize(
    "overrides, sysut1",
    [
        ((), ["NL58.FILE1", "NL58.FILE2"]),
        # "To override the first DD statement in a concatenation, code only one
        # overriding DD statement."
        (("//ST.SYSUT1 DD DSN=NL58.FILE3,DISP=SHR",), ["NL58.FILE3", "NL58.FILE2"]),
        (("//ST.SYSUT1 DD DISP=OLD",), ["NL58.FILE1", "NL58.FILE2"]),
        # "To leave a concatenated statement unchanged, code its corresponding
        # overriding DD statement with a blank operand (or parameter) field."
        (("//ST.SYSUT1 DD", "//         DD DSN=NL58.FILE3,DISP=SHR"), ["NL58.FILE1", "NL58.FILE3"]),
        # Overriding DDs past the end of the concatenation are added to it.
        (
            ("//ST.SYSUT1 DD", "//         DD", "//         DD DSN=NL58.FILE3,DISP=SHR"),
            ["NL58.FILE1", "NL58.FILE2", "NL58.FILE3"],
        ),
    ],
)
def test_concatenation_overrides_go_position_by_position(overrides, sysut1):
    dds = _miep_dds(*overrides)
    assert [dsn for name, dsn in dds if name == "SYSUT1"] == sysut1
    assert dds[-1] == ("SYSIN", "NL58.CTL")


def test_an_added_concatenation_keeps_every_dd():
    assert _miep_dds("//ST.SYSLIB DD DSN=NL58.LIB1,DISP=SHR", "//         DD DSN=NL58.LIB2") == [
        ("SYSUT1", "NL58.FILE1"),
        ("SYSUT1", "NL58.FILE2"),
        ("SYSIN", "NL58.CTL"),
        ("SYSLIB", "NL58.LIB1"),
        ("SYSLIB", "NL58.LIB2"),
    ]


@pytest.mark.parametrize(
    "override, sysin",
    [
        # Codes where the data comes from: the PROC's data set is replaced or dropped.
        ("//ST.SYSIN DD DSNAME=NL58.CTL2,DISP=SHR", "NL58.CTL2"),
        ("//ST.SYSIN DD DSN=NULLFILE", "NULLFILE"),
        ("//ST.SYSIN DD DSN=,DISP=SHR", None),
        ("//ST.SYSIN DD DUMMY", None),
        ("//ST.SYSIN DD SYSOUT=*", None),
        ("//ST.SYSIN DD PATH='/u/nl58/ctl',PATHOPTS=ORDONLY", None),
        ("//ST.SYSIN DD DDNAME=MYIN", None),
        ("//ST.SYSIN DD *", None),
        ("//ST.SYSIN DD DATA,DLM=$$", None),
        # Codes none of them: the PROC's data set stays.
        ("//ST.SYSIN DD DISP=OLD", "NL58.CTL"),
        ("//ST.SYSIN DD UNIT=SYSDA,VOL=SER=", "NL58.CTL"),
        ("//ST.SYSIN DD", "NL58.CTL"),
    ],
)
def test_an_override_replaces_the_data_set_only_when_it_codes_one(override, sysin):
    assert _miep_dds(override)[-1] == ("SYSIN", sysin)


# A DD with no procedure step name after an EXEC of a PROC. IBM, "Adding an OUTPUT JCL or DD
# statement": "the statement is added to the step named in the previous OUTPUT JCL or DD
# statement that named a step. If no previous statements named steps, the statement is added
# to the first step in the procedure." It is added even when the step has a DD of that name:
# z/OS then allocates both and "directs all references to the first DD statement in the step"
# ("Name field").
TWOP = (
    "//TWOP     PROC",
    "//PS1      EXEC PGM=IDCAMS",
    "//SYSIN    DD DSN=TWO.CTL,DISP=SHR",
    "//PS2      EXEC PGM=IEBGENER",
    "//SYSUT1   DD DSN=TWO.IN,DISP=SHR",
    "//         PEND",
)


def _twop(*dds: str):
    return build_model([("a.jcl", jcl("//TWOJOB   JOB", *TWOP, "//S1       EXEC TWOP", *dds))])


def test_a_dd_with_no_proc_step_name_goes_to_the_step_named_before_it_or_the_first():
    model = _twop(
        "//V        DD DSN=TWO.V,DISP=SHR",
        "//PS2.X    DD DSN=TWO.X,DISP=SHR",
        "//Y        DD DSN=TWO.Y,DISP=SHR",
        "//         DD DSN=TWO.Y2,DISP=SHR",
        "//PS1.Z    DD DSN=TWO.Z,DISP=SHR",
        "//W        DD DSN=TWO.W,DISP=SHR",
    )
    assert _dds(model, "TWOJOB.S1.PS1") == [
        ("SYSIN", "TWO.CTL"),
        ("V", "TWO.V"),
        ("Z", "TWO.Z"),
        ("W", "TWO.W"),
    ]
    assert _dds(model, "TWOJOB.S1.PS2") == [
        ("SYSUT1", "TWO.IN"),
        ("X", "TWO.X"),
        ("Y", "TWO.Y"),
        ("Y", "TWO.Y2"),
    ]


def test_a_dd_with_no_proc_step_name_is_added_even_when_the_step_has_that_name():
    # With the step name it overrides the PROC's DD; without it, it is added after it.
    assert _dds(_twop("//PS1.SYSIN DD DSN=TWO.CTL2"), "TWOJOB.S1.PS1") == [("SYSIN", "TWO.CTL2")]
    assert _dds(_twop("//SYSIN    DD DSN=TWO.CTL2"), "TWOJOB.S1.PS1") == [
        ("SYSIN", "TWO.CTL"),
        ("SYSIN", "TWO.CTL2"),
    ]


def test_dds_of_a_proc_call_that_is_not_expanded_stay_on_the_calling_step():
    job = jcl(
        "//TWOJOB   JOB",
        "//S1       EXEC PROC=MISSING",
        "//X        DD DSN=TWO.X,DISP=SHR",
        "//         DD DSN=TWO.X2,DISP=SHR",
        "//PS.Y     DD DSN=TWO.Y,DISP=SHR",
    )
    assert _dds(build_model([("a.jcl", job)]), "TWOJOB.S1") == [("X", "TWO.X"), ("X", "TWO.X2")]


def test_loadtbl_adds_its_dds_to_the_only_step_of_dsnuproc(tmp_path):
    # The shape of LOADTBL in the COBOL Programming Course: DSNUPROC has one step and no
    # TBLRECS or SYSIN DD, and the job codes both without a procedure step name.
    lin = lineage(
        tmp_path,
        {
            "jclproc/DSNUPROC.jcl": jcl(
                "//DSNUPROC PROC LIB='DSNC10.SDSNLOAD',SYSTEM=DBCG",
                "//DSNUPROC EXEC PGM=DSNUTILB,PARM='&SYSTEM'",
                "//STEPLIB  DD   DSN=&LIB,DISP=SHR",
                "//SYSPRINT DD   SYSOUT=*",
            ),
            "jcl/LOADTBL.jcl": jcl(
                "//LOADTBL JOB 1,NOTIFY=&SYSUID",
                "//LOAD    EXEC DSNUPROC,PARM='DBCG,Z99'",
                "//TBLRECS  DD  DSN=ZOS.PUBLIC.SEQ.DATA,DISP=SHR",
                "//SYSIN    DD  *",
                "  LOAD DATA INDDN(TBLRECS) INTO TABLE T",
                "/*",
            ),
        },
    )
    step = f"jcl_step:LOADTBL.LOAD.DSNUPROC@{tmp_path / 'jcl/LOADTBL.jcl'}"
    assert edges(lin, "DD_DATASET") == [(step, "dataset:ZOS.PUBLIC.SEQ.DATA", "TBLRECS", "")]
    (edge,) = [e for e in lin["edges"] if e["kind"] == "DD_DATASET"]
    assert (Path(edge["source_file"]).name, edge["line"]) == ("LOADTBL.jcl", 3)


def test_an_unprefixed_systsin_reaches_the_tso_step_of_the_proc(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "proc/TSOP.prc": jcl(
                "//TSOP     PROC", "//TSO      EXEC PGM=IKJEFT01", "//SYSTSPRT DD SYSOUT=*"
            ),
            "a.jcl": jcl(
                JOB, "//S1       EXEC TSOP", "//SYSTSIN  DD *", "  RUN PROGRAM(B) PLAN(BP)", "/*"
            ),
        },
    )
    step = f"jcl_step:PAYJOB.S1.TSO@{tmp_path / 'a.jcl'}"
    assert edges(lin, "EXEC_PGM") == [(step, "program:B", "", "IKJEFT01")]


def test_jobs_are_cut_at_job_cards():
    # A JOB card starts a job; one with no name takes the file's name. Statements before the
    # first JOB card belong to no job.
    text = jcl(
        "//STRAY    EXEC PGM=IEFBR14",
        "//JOBA     JOB (ACCT)",
        "//A1       EXEC PGM=IEFBR14",
        "//A2       EXEC PGM=IEFBR14",
        "//         JOB (ACCT)",
        "//B1       EXEC PGM=IEFBR14",
    )
    model = build_model([("jcl/twojobs.jcl", text)])
    assert [(j.name, j.line, [s.name for s in j.steps]) for j in model.jobs] == [
        ("JOBA", 2, ["A1", "A2"]),
        ("TWOJOBS", 5, ["B1"]),
    ]
    assert [r.path for r in model.steps] == ["JOBA.A1", "JOBA.A2", "TWOJOBS.B1"]


def test_in_stream_proc_and_include(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "inc/DDLIB.jcl": jcl("//EXTRA    DD DSN=PAY.EXTRA,DISP=SHR"),
            "a.jcl": jcl(
                JOB,
                "//LIB      JCLLIB ORDER=(PAY.PROCLIB)",
                "//LOCAL    PROC",
                "//P1       EXEC PGM=IEFBR14",
                "//         PEND",
                "//S1       EXEC LOCAL",
                "//S2       EXEC PGM=IEBGENER",
                "//         INCLUDE MEMBER=DDLIB",
                "//         INCLUDE MEMBER=NOPE",
            ),
        },
    )
    path = tmp_path / "a.jcl"
    assert node_ids(lin, "jcl_step") == [
        f"jcl_step:PAYJOB.S1.P1@{path}",
        f"jcl_step:PAYJOB.S2@{path}",
    ]
    assert edges(lin, "DD_DATASET") == [
        (f"jcl_step:PAYJOB.S2@{path}", "dataset:PAY.EXTRA", "EXTRA", "")
    ]
    assert unresolved(lin) == [("INCLUDE", f"jcl_job:PAYJOB@{path}", "NOPE", "include_not_found")]


def test_recursive_proc_stops(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "LOOP.prc": jcl("//LOOP PROC", "//X EXEC LOOP"),
            "a.jcl": jcl(JOB, "//S1 EXEC LOOP"),
        },
    )
    assert [u["reason"] for u in lin["unresolved"]] == ["proc_recursion"]


# ------------------------------------------------------------ ASSIGN TO


def test_assign_dd_one_edge_set_per_step(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog(
                "B",
                "    EXEC CICS ASSIGN USERID(WS-DD) END-EXEC.",
                files=(
                    "    SELECT IN-FILE ASSIGN TO UT-S-INFILE.\n"
                    "    SELECT OUT-FILE\n"
                    "        ASSIGN TO OUTFILE\n"
                    "        ORGANIZATION IS SEQUENTIAL.\n"
                    "    SELECT VAR-FILE ASSIGN TO WS-DD."
                ),
            ),
            "a.jcl": jcl(
                JOB,
                "//S1       EXEC PGM=B",
                "//INFILE   DD DSN=PAY.IN,DISP=SHR",
                "//OUTFILE  DD DSN=PAY.OUT,DISP=SHR",
                "//S2       EXEC PGM=B",
                "//INFILE   DD DSN=PAY.IN2,DISP=SHR",
            ),
        },
    )
    path = tmp_path / "a.jcl"
    s1, s2 = (f"jcl_step:PAYJOB.{s}@{path}" for s in ("S1", "S2"))
    assert edges(lin, "ASSIGN_DD") == [
        ("program:B", s1, "INFILE", ""),
        ("program:B", s1, "OUTFILE", ""),
        ("program:B", s2, "INFILE", ""),
    ]
    assert unresolved(lin) == [
        ("ASSIGN_DD", "program:B", "OUTFILE", "dd_not_found"),
        ("ASSIGN_DD", "program:B", "WS-DD", "variable_target"),
    ]
    by_dd = {(e["to"], e["dd"]): e for e in lin["edges"] if e["kind"] == "ASSIGN_DD"}
    assert by_dd[(s1, "INFILE")]["source_file"] == str(tmp_path / "B.cbl")
    assert by_dd[(s1, "INFILE")]["line"] == 6


def test_assign_without_jcl_adds_nothing(tmp_path):
    lin = lineage(tmp_path, {"B.cbl": prog("B", files="    SELECT F ASSIGN TO INFILE.")})
    assert [e for e in lin["edges"] if e["kind"] == "ASSIGN_DD"] == []
    assert lin["unresolved"] == []


# ------------------------------------------------------------ invariants


def test_every_exec_pgm_is_classified_once(tmp_path):
    lin = lineage(
        tmp_path,
        {
            "B.cbl": prog("B"),
            "a.jcl": jcl(
                JOB,
                "//S1 EXEC PGM=B",
                "//S2 EXEC PGM=IDCAMS",
                "//S3 EXEC PGM=EXTPGM",
                "//S4 EXEC PGM=&X",
            ),
        },
    )
    seen = [e["from"] for e in lin["edges"] if e["kind"] == "EXEC_PGM"]
    seen += [r["from"] for r in lin["references"] if r["kind"] == "EXEC_PGM"]
    seen += [u["from"] for u in lin["unresolved"] if u["kind"] == "EXEC_PGM"]
    assert sorted(seen) == sorted(node_ids(lin, "jcl_step"))
    assert not any("&" in e["to"] for e in lin["edges"])


def test_output_is_deterministic(tmp_path):
    files = {
        "B.cbl": prog("B", files="    SELECT F ASSIGN TO INFILE."),
        "z.jcl": jcl("//ZJOB JOB", "//S1 EXEC PGM=B", "//INFILE DD DSN=Z.IN"),
        "a.jcl": jcl(JOB, "//S1 EXEC PGM=B", "//INFILE DD DSN=A.IN"),
    }
    first = lineage(tmp_path / "one", files)
    second = lineage(tmp_path / "two", dict(reversed(list(files.items()))))
    text = json.dumps(first).replace(str(tmp_path / "one"), "R")
    assert text == json.dumps(second).replace(str(tmp_path / "two"), "R")


def test_cataloged_proc_is_found_by_member_name_not_by_its_label(tmp_path):
    # A cataloged PROC is a library member: EXEC calls the member (file) name.
    lin = lineage(
        tmp_path,
        {
            "proc/BUILDONL.prc": jcl("//BLDONL   PROC", "//COB      EXEC PGM=IGYCRCTL"),
            "a.jcl": jcl(JOB, "//S1 EXEC BUILDONL", "//S2 EXEC BLDONL"),
        },
    )
    path = tmp_path / "a.jcl"
    assert node_ids(lin, "jcl_step") == [
        f"jcl_step:PAYJOB.S1.COB@{path}",
        f"jcl_step:PAYJOB.S2@{path}",
    ]
    assert unresolved(lin) == [
        ("EXEC_PROC", f"jcl_step:PAYJOB.S2@{path}", "BLDONL", "proc_not_found")
    ]


# ------------------------------------------------------- ids relative to the root


def _jcl_checkout(base: Path) -> Path:
    """A git checkout with a job whose step runs a COBOL program and has an unresolved DSN."""
    repo = base / "repo"
    (repo / ".git").mkdir(parents=True)
    write(
        repo,
        {
            "src/PAYROLL.cbl": prog("PAYROLL"),
            "jcl/NIGHTLY.jcl": jcl(
                "//NIGHTLY JOB (ACCT),'X'",
                "//STEP1   EXEC PGM=PAYROLL",
                "//IN      DD DSN=&HLQ..IN,DISP=SHR",
            ),
        },
    )
    return repo


def _jcl_lineage(repo: Path, monkeypatch) -> dict:
    monkeypatch.chdir(repo)
    return run(repo, "--lineage")["lineage"]


def test_jcl_ids_are_relative_to_the_root(tmp_path, monkeypatch):
    section = _jcl_lineage(_jcl_checkout(tmp_path), monkeypatch)
    ids = {n["id"] for n in section["nodes"] if n["kind"].startswith("jcl_")}
    assert ids == {"jcl_job:NIGHTLY@jcl/NIGHTLY.jcl", "jcl_step:NIGHTLY.STEP1@jcl/NIGHTLY.jcl"}
    froms = {u["from"] for u in section["unresolved"]}
    assert froms == {"jcl_step:NIGHTLY.STEP1@jcl/NIGHTLY.jcl"}


def test_jcl_ids_are_the_same_in_two_checkouts(tmp_path, monkeypatch):
    first = _jcl_lineage(_jcl_checkout(tmp_path / "one"), monkeypatch)
    second = _jcl_lineage(_jcl_checkout(tmp_path / "two"), monkeypatch)
    for key in ("nodes", "edges", "unresolved"):
        a = [{k: v for k, v in e.items() if k not in ("file", "source_file")} for e in first[key]]
        b = [{k: v for k, v in e.items() if k not in ("file", "source_file")} for e in second[key]]
        assert a == b, key


def test_jcl_node_file_keeps_the_report_path(tmp_path, monkeypatch):
    repo = _jcl_checkout(tmp_path)
    section = _jcl_lineage(repo, monkeypatch)
    job = next(n for n in section["nodes"] if n["kind"] == "jcl_job")
    assert Path(job["file"]).resolve() == (repo / "jcl/NIGHTLY.jcl").resolve()


def test_jcl_outside_the_root_keeps_an_absolute_id(tmp_path, monkeypatch):
    repo = _jcl_checkout(tmp_path)
    outside = write(tmp_path / "elsewhere", {"J2.jcl": jcl("//J2 JOB (A)", "//S EXEC PGM=IEFBR14")})
    monkeypatch.chdir(repo)
    section = run(repo, str(outside), "--lineage")["lineage"]
    absolute = (outside / "J2.jcl").resolve().as_posix()
    assert f"jcl_job:J2@{absolute}" in {n["id"] for n in section["nodes"]}


def _old_id_path(path: str, root) -> str:
    """The pathlib form the cached id path must match exactly."""
    resolved = Path(path).resolve()
    if root is not None:
        try:
            return resolved.relative_to(root).as_posix()
        except ValueError:
            pass
    return resolved.as_posix()


def test_id_path_matches_the_pathlib_form(tmp_path, monkeypatch):
    from hefesto.analyzers.devops import cobol_lineage

    root = tmp_path / "repo"
    (root / "jcl").mkdir(parents=True)
    (root / "jcl" / "A.jcl").write_text("//A JOB\n")
    outside = tmp_path / "out"
    outside.mkdir()
    (outside / "B.jcl").write_text("//B JOB\n")
    (root / "link.jcl").symlink_to(outside / "B.jcl")
    (root / "inlink").symlink_to(root / "jcl")
    (tmp_path / "repo2").mkdir()
    monkeypatch.chdir(root)
    cases = [
        str(root / "jcl" / "A.jcl"),
        "jcl/A.jcl",
        "./jcl//A.jcl",
        "jcl/../jcl/A.jcl",
        "jcl/A.jcl/",
        "link.jcl",
        "inlink/A.jcl",
        str(outside / "B.jcl"),
        "../out/B.jcl",
        "../repo2/x.jcl",
        "missing/Z.jcl",
        str(root),
        ".",
        "",
    ]
    resolved_root = root.resolve()
    for root_arg in (resolved_root, None, Path("/")):
        graph = cobol_lineage._Graph(root_arg)
        for case in cases:
            assert graph.id_path(case) == _old_id_path(case, root_arg), (case, root_arg)


def test_id_path_is_computed_once_per_distinct_file(tmp_path, monkeypatch):
    from hefesto.analyzers.devops import cobol_lineage

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    files = {"src/PAYROLL.cbl": prog("PAYROLL"), "src/OTHER.cbl": prog("OTHER")}
    for j in range(3):
        files[f"jcl/J{j}.jcl"] = jcl(
            f"//J{j} JOB (ACCT),'X'",
            "//S1 EXEC PGM=PAYROLL",
            "//IN DD DSN=A.B,DISP=SHR",
            "//S2 EXEC PGM=OTHER",
            "//S3 EXEC PGM=IEFBR14",
        )
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    calls: List[str] = []
    real = cobol_lineage._compute_id_path

    def counting(path, root):
        calls.append(path)
        return real(path, root)

    monkeypatch.setattr(cobol_lineage, "_compute_id_path", counting)
    section = _jcl_lineage(repo, monkeypatch)
    assert any(n["kind"] == "jcl_step" for n in section["nodes"])
    assert len(calls) == len(set(calls))
    assert len(set(calls)) <= 3


def test_lineage_leaves_the_collector_as_it_found_it(tmp_path, monkeypatch):
    import gc

    repo = _jcl_checkout(tmp_path)
    assert gc.isenabled()
    _jcl_lineage(repo, monkeypatch)
    assert gc.isenabled()
    gc.disable()
    try:
        _jcl_lineage(repo, monkeypatch)
        assert not gc.isenabled()
    finally:
        gc.enable()
