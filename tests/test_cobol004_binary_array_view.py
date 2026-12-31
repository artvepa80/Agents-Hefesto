"""COBOL004: a fixed table of identical big-endian binary cells seen as PIC X bytes.

Issue #233: ``PIC X(160)`` redefined as ``PIC 9(4) BINARY OCCURS 80`` (the
UTF-16 / national buffer idiom: 80 two-byte code units) was reported as a HIGH
reinterpretation. Both views hold the same 160 bytes and every cell is a
big-endian binary of a size every compiler allocates the same way, so no value
is reinterpreted.

The table is exempt only when all of these hold, in either direction:

* every cell is the same BINARY / COMP / COMP-4 PIC. These are big-endian on
  every compiler (GnuCOBOL ``binary-byteorder: big-endian`` in every dialect
  config);
* the cell size is the same under GnuCOBOL ``binary-size`` 2-4-8 (IBM, MVS),
  1-2-4-8 (default, COBOL 85/2002/2014, X/Open, ACU) and 1--8 (Micro Focus):
  2 bytes for (S)9(3) to (S)9(4), 4 bytes for (S)9(8) to (S)9(9);
* the table has a fixed OCCURS (no DEPENDING ON) and no SYNCHRONIZED clause;
* the other view is PIC X bytes of exactly the same total size.

Native byte order (COMP-5, BINARY-SHORT, BINARY-LONG) is COBOL016 instead. Any
other table (mixed cells, packed or float cells, other digit counts, a gap, a
size off by one cell, PIC N) is still COBOL004.

The layouts are compared as runs (cell, count), so a REDEFINES over large
nested OCCURS tables is not expanded cell by cell.
"""

import time
import tracemalloc

import pytest

from hefesto.analyzers.devops.cobol_governance_analyzer import CobolGovernanceAnalyzer

HEADER = [
    "       IDENTIFICATION DIVISION.",
    "       PROGRAM-ID. RDF.",
    "       DATA DIVISION.",
    "       WORKING-STORAGE SECTION.",
]
FOOTER = ["       PROCEDURE DIVISION.", "           GOBACK."]


def _source(*data_lines):
    """Lines are written from column 8; a leading ``|`` marks Area B (column 12)."""
    body = []
    for line in data_lines:
        body.append(("           " + line[1:]) if line.startswith("|") else "       " + line)
    return "\n".join(HEADER + body + FOOTER) + "\n"


def _rules(*data_lines):
    """Rule ids of the COBOL004/COBOL016 findings on these WORKING-STORAGE lines."""
    issues = CobolGovernanceAnalyzer().analyze("RDF.cbl", _source(*data_lines))
    return sorted(i.rule_id for i in issues if i.rule_id in ("COBOL004", "COBOL016"))


def _buffer(cell, count, text="PIC X(160)."):
    """The #233 shape: a PIC X area and a table of ``count`` cells redefining it."""
    return (
        "01  UNICODE-INPUT-BUFFER.",
        f"|03  UIB-STRING          {text}",
        "|03  FILLER REDEFINES UIB-STRING.",
        f"|    05  UIB-ARRAY       {cell} OCCURS {count}.",
    )


# ------------------------------------------------------------ exempt shapes


class TestSameBytesNotReported:
    def test_issue_233_utf16_buffer(self):
        assert _rules(*_buffer("PIC 9(4) BINARY", 80)) == []

    def test_table_redefined_as_text(self):
        assert (
            _rules(
                "01  CODE-UNITS.",
                "|05  CU-CELL          PIC 9(4) COMP OCCURS 80.",
                "01  CODE-TEXT REDEFINES CODE-UNITS PIC X(160).",
            )
            == []
        )

    @pytest.mark.parametrize("pic", ["PIC 9(3)", "PIC 9(4)", "PIC S9(3)", "PIC S9(4)"])
    def test_two_byte_cells(self, pic):
        assert _rules(*_buffer(f"{pic} BINARY", 80)) == []

    @pytest.mark.parametrize("pic", ["PIC 9(8)", "PIC 9(9)", "PIC S9(8)", "PIC S9(9)"])
    def test_four_byte_cells_utf32(self, pic):
        assert _rules(*_buffer(f"{pic} COMP", 40)) == []

    @pytest.mark.parametrize(
        "usage", ["BINARY", "COMP", "COMPUTATIONAL", "COMP-4", "COMPUTATIONAL-4", "USAGE BINARY"]
    )
    def test_big_endian_usages(self, usage):
        assert _rules(*_buffer(f"PIC 9(4) {usage}", 80)) == []

    def test_text_split_into_several_fields(self):
        assert (
            _rules(
                "01  BUF.",
                "|05  BUF-TEXT.",
                "|    10  BUF-HEAD     PIC X(100).",
                "|    10  BUF-TAIL     PIC X(60).",
                "|05  BUF-CELLS REDEFINES BUF-TEXT.",
                "|    10  BUF-CELL     PIC 9(4) BINARY OCCURS 80.",
            )
            == []
        )

    def test_nested_tables_of_the_same_cell(self):
        assert (
            _rules(
                "01  GRID-TEXT         PIC X(160).",
                "01  GRID REDEFINES GRID-TEXT.",
                "|05  GRID-ROW OCCURS 10.",
                "|    10  GRID-CELL    PIC 9(4) COMP OCCURS 8.",
            )
            == []
        )

    def test_group_entry_holding_one_cell(self):
        assert (
            _rules(
                "01  UTF16-TEXT        PIC X(160).",
                "01  UTF16-UNITS REDEFINES UTF16-TEXT.",
                "|05  UTF16-ENTRY OCCURS 80.",
                "|    10  UTF16-UNIT   PIC 9(4) BINARY.",
            )
            == []
        )


# -------------------------------------------------- still COBOL004 (acid cases)


class TestOtherTablesStillReported:
    @pytest.mark.parametrize("text", ["PIC X(158).", "PIC X(162).", "PIC X(80)."])
    def test_size_not_an_exact_match(self, text):
        assert _rules(*_buffer("PIC 9(4) BINARY", 80, text)) == ["COBOL004"]

    @pytest.mark.parametrize(
        "pic, count",
        [
            ("PIC 9(1)", 80),  # 1 or 2 bytes depending on the compiler
            ("PIC 9(2)", 80),
            ("PIC S9(2)", 80),
            ("PIC 9(5)", 40),  # 3 or 4 bytes
            ("PIC 9(6)", 40),
            ("PIC 9(7)", 40),
            ("PIC 9(18)", 20),  # 8-byte cells are out of scope
        ],
    )
    def test_cell_size_differs_between_compilers(self, pic, count):
        assert _rules(*_buffer(f"{pic} COMP", count)) == ["COBOL004"]

    @pytest.mark.parametrize(
        "cell, count",
        [
            ("PIC S9(3) COMP-3", 80),  # packed, 2 bytes per cell
            ("COMP-1", 40),  # float, 4 bytes per cell
            ("PIC S9(4)", 40),  # signed zoned display, 4 bytes per cell
        ],
    )
    def test_cells_that_are_not_binary(self, cell, count):
        assert _rules(*_buffer(cell, count)) == ["COBOL004"]

    def test_mixed_cells(self):
        assert _rules(
            "01  MIX-TEXT          PIC X(160).",
            "01  MIX REDEFINES MIX-TEXT.",
            "|05  MIX-SHORT        PIC 9(4) COMP OCCURS 40.",
            "|05  MIX-LONG         PIC 9(9) COMP OCCURS 20.",
        ) == ["COBOL004"]

    def test_text_gap_between_cells(self):
        assert _rules(
            "01  GAP-TEXT          PIC X(160).",
            "01  GAP REDEFINES GAP-TEXT.",
            "|05  GAP-CELL         PIC 9(4) COMP OCCURS 79.",
            "|05  FILLER           PIC X(2).",
        ) == ["COBOL004"]

    def test_occurs_depending_on(self):
        assert _rules(
            "01  ODO-COUNT         PIC 9(4) COMP.",
            "01  ODO-AREA.",
            "|05  ODO-TEXT         PIC X(160).",
            "|05  ODO-CELLS REDEFINES ODO-TEXT.",
            "|    10  ODO-CELL     PIC 9(4) COMP",
            "|                     OCCURS 1 TO 80 DEPENDING ON ODO-COUNT.",
        ) == ["COBOL004"]

    @pytest.mark.parametrize("sync", ["SYNC", "SYNCHRONIZED", "SYNCHRONIZED RIGHT"])
    def test_synchronized_cells(self, sync):
        assert _rules(*_buffer(f"PIC 9(4) BINARY {sync}", 80)) == ["COBOL004"]

    def test_national_text_is_not_pic_x(self):
        assert _rules(*_buffer("PIC 9(4) BINARY", 80, "PIC N(80).")) == ["COBOL004"]

    def test_table_larger_than_the_area_it_redefines(self):
        # The byte-view exemption compared one cell (2 bytes) with the 2-byte area
        # and ignored OCCURS: 80 cells (160 bytes) over 2 bytes went unreported.
        assert _rules(
            "01  SMALL-AREA        PIC X(2).",
            "01  SMALL-VIEW REDEFINES SMALL-AREA.",
            "|05  SMALL-CELL       PIC 9(4) COMP OCCURS 80.",
        ) == ["COBOL004"]

    def test_text_table_larger_than_the_binary_field(self):
        assert _rules(
            "01  ONE-NUMBER        PIC 9(4) COMP.",
            "01  ITS-BYTES REDEFINES ONE-NUMBER.",
            "|05  ITS-FIRST        PIC X.",
            "|05  ITS-REST         PIC X OCCURS 5.",
        ) == ["COBOL004"]

    def test_bytes_of_one_binary_field_as_a_pic_x_table(self):
        # The CardDemo byte view written with OCCURS: same 2 bytes, not reported.
        assert (
            _rules(
                "01  TWO-BYTES-BINARY  PIC 9(4) BINARY.",
                "01  TWO-BYTES-ALPHA REDEFINES TWO-BYTES-BINARY.",
                "|05  TWO-BYTES        PIC X OCCURS 2.",
            )
            == []
        )


# --------------------------------------------- native byte order: COBOL016


class TestNativeByteOrderIsPlatformDependent:
    @pytest.mark.parametrize(
        "cell, count",
        [
            ("PIC 9(4) COMP-5", 80),
            ("PIC S9(9) COMP-5", 40),
            ("BINARY-SHORT", 80),
            ("BINARY-SHORT UNSIGNED", 80),
            ("BINARY-LONG", 40),
        ],
    )
    def test_native_cells_are_cobol016(self, cell, count):
        assert _rules(*_buffer(cell, count)) == ["COBOL016"]


# ------------------------------------------------------ large nested tables


def _timed_rules(*data_lines):
    start = time.perf_counter()
    rules = _rules(*data_lines)
    return rules, time.perf_counter() - start


class TestLargeNestedTables:
    """A REDEFINES over large nested OCCURS used to expand every cell and join
    PIC X bytes one at a time: 90,000 cells took about 12 s and 9 million did
    not finish. The layouts are now compared as runs."""

    def test_text_grid_over_packed_grid(self):
        rules, elapsed = _timed_rules(
            "01  BIG-AREA.",
            "|05  BIG-ROW OCCURS 3000.",
            "|    10  BIG-CELL OCCURS 3000 PIC X.",
            "01  BIG-VIEW REDEFINES BIG-AREA.",
            "|05  BIG-NUM OCCURS 3000.",
            "|    10  BIG-BIN OCCURS 3000 PIC S9(4) COMP-3.",
        )
        assert rules == ["COBOL004"]
        assert elapsed < 5

    def test_text_grid_over_binary_grid_is_exempt(self):
        rules, elapsed = _timed_rules(
            "01  WIDE-TEXT.",
            "|05  WIDE-ROW OCCURS 3000.",
            "|    10  WIDE-BYTE OCCURS 6000 PIC X.",
            "01  WIDE-UNITS REDEFINES WIDE-TEXT.",
            "|05  WIDE-UROW OCCURS 3000.",
            "|    10  WIDE-UNIT OCCURS 3000 PIC 9(4) BINARY.",
        )
        assert rules == []
        assert elapsed < 5

    def test_alternating_cells_in_a_large_table(self):
        rules, elapsed = _timed_rules(
            "01  ALT-AREA.",
            "|05  ALT-ROW OCCURS 3000.",
            "|    10  ALT-PAIR OCCURS 3000.",
            "|        15  ALT-A    PIC X.",
            "|        15  ALT-B    PIC S9(3) COMP-3.",
            "01  ALT-VIEW REDEFINES ALT-AREA.",
            "|05  ALT-VROW OCCURS 3000.",
            "|    10  ALT-VPAIR OCCURS 3000.",
            "|        15  ALT-VB   PIC S9(3) COMP-3.",
            "|        15  ALT-VA   PIC X.",
        )
        assert rules == ["COBOL004"]
        assert elapsed < 5

    def test_same_table_under_two_names_is_still_the_same_layout(self):
        rules, elapsed = _timed_rules(
            "01  T-AREA.",
            "|05  T-ROW OCCURS 300.",
            "|    10  T-PAIR OCCURS 300.",
            "|        15  T-A      PIC X(3).",
            "|        15  T-B      PIC S9(3) COMP-3.",
            "01  T-VIEW REDEFINES T-AREA.",
            "|05  T-VROW OCCURS 300.",
            "|    10  T-VPAIR OCCURS 300.",
            "|        15  T-VA     PIC XXX.",
            "|        15  T-VB     PIC S999 COMP-3.",
        )
        assert rules == []
        assert elapsed < 5

    def test_huge_pic_x_is_not_spelled_out(self):
        # PIC X(999999999) used to be spelled out one byte per character (about 1 GB).
        tracemalloc.start()
        try:
            rules = _rules(
                "01  HUGE-TEXT         PIC X(999999999).",
                "01  HUGE-NUM REDEFINES HUGE-TEXT PIC S9(9) COMP-3.",
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert rules == ["COBOL004"]
        assert peak < 64 * 1024 * 1024

    def test_twenty_nested_tables(self):
        # 2**20 cells on each side: text bytes over two-byte binary cells.
        levels = [f"{3 + 2 * n:02d}" for n in range(20)]
        text = ["01  DEEP-TEXT."]
        cells = ["01  DEEP-CELLS REDEFINES DEEP-TEXT."]
        for n, level in enumerate(levels):
            text.append(f"|{level}  T{n:02d} OCCURS 2.")
            cells.append(f"|{level}  C{n:02d} OCCURS 2.")
        text.append("|45  T-BYTES           PIC XX.")
        cells.append("|45  C-UNIT            PIC 9(4) BINARY.")
        rules, elapsed = _timed_rules(*text, *cells)
        assert rules == []
        assert elapsed < 5
