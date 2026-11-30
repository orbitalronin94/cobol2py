import unittest

import cobol2py


class DivideSizeErrorFixedFormatTests(unittest.TestCase):
    def run_fixed_program(self, lines):
        source = "\n".join(f"{index:06d} {line}" for index, line in enumerate(lines, 1))
        generated = cobol2py.emit_python(
            cobol2py.parse_cobol(source, source_format="fixed")
        )
        compile(generated, "<divide-size-error-fixed-format>", "exec")
        namespace = {"__name__": "generated_test"}
        exec(generated, namespace)
        namespace["main"]()
        return namespace, generated

    def test_numeric_leading_receivers_and_size_error_scope_in_fixed_format(self):
        namespace, generated = self.run_fixed_program([
            "IDENTIFICATION DIVISION.",
            "PROGRAM-ID. MAIN.",
            "DATA DIVISION.",
            "WORKING-STORAGE SECTION.",
            "77 25COUNT PIC 999 VALUE ZERO.",
            "77 25ANS PIC 99 VALUE 7.",
            "77 25REM PIC 99 VALUE 6.",
            "77 WS-FLAG PIC X VALUE SPACE.",
            "PROCEDURE DIVISION.",
            "MAIN.",
            "    DIVIDE 25COUNT INTO 100 GIVING 25ANS REMAINDER 25REM",
            "        ON SIZE ERROR",
            '            MOVE "E" TO WS-FLAG',
            "        NOT ON SIZE ERROR",
            '            MOVE "N" TO WS-FLAG',
            "    END-DIVIDE.",
            "    STOP RUN.",
        ])
        self.assertEqual(namespace["cobol_25ans"], 7, generated)
        self.assertEqual(namespace["cobol_25rem"], 6, generated)
        self.assertEqual(namespace["ws_flag"], "E", generated)

    def test_numeric_leading_giving_receivers_without_size_error(self):
        namespace, generated = self.run_fixed_program([
            "IDENTIFICATION DIVISION.",
            "PROGRAM-ID. MAIN.",
            "DATA DIVISION.",
            "WORKING-STORAGE SECTION.",
            "77 25COUNT PIC 9 VALUE 3.",
            "77 25ANS PIC 99 VALUE ZERO.",
            "77 25REM PIC 99 VALUE ZERO.",
            "PROCEDURE DIVISION.",
            "MAIN.",
            "    DIVIDE 25COUNT INTO 100 GIVING 25ANS REMAINDER 25REM.",
            "    STOP RUN.",
        ])
        self.assertEqual(namespace["cobol_25ans"], 33, generated)
        self.assertEqual(namespace["cobol_25rem"], 1, generated)

    def test_decimal_rounded_overflow_preserves_receiver_in_fixed_format(self):
        namespace, generated = self.run_fixed_program([
            "IDENTIFICATION DIVISION.",
            "PROGRAM-ID. MAIN.",
            "DATA DIVISION.",
            "WORKING-STORAGE SECTION.",
            "77 DIV8 PIC 99V9 VALUE ZERO.",
            '77 WS-FLAG PIC X VALUE "B".',
            "PROCEDURE DIVISION.",
            "MAIN.",
            "    DIVIDE 1.0051 INTO 100.50 GIVING DIV8 ROUNDED",
            "        ON SIZE ERROR",
            '            MOVE "Q" TO WS-FLAG',
            "    END-DIVIDE.",
            "    STOP RUN.",
        ])
        self.assertEqual(namespace["div8"], 0, generated)
        self.assertEqual(namespace["ws_flag"], "Q", generated)


if __name__ == "__main__":
    unittest.main()
