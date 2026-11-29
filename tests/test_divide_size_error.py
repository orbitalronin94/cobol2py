import unittest
from contextlib import redirect_stdout
from io import StringIO

import cobol2py


class DivideSizeErrorDigitLeadingNamesTests(unittest.TestCase):
    def run_program(self, divisor, dividend=100, initial_result=7, initial_remainder=6, rounded=False):
        rounded_clause = " ROUNDED" if rounded else ""
        source = f"""IDENTIFICATION DIVISION.
PROGRAM-ID. MAIN.
DATA DIVISION.
WORKING-STORAGE SECTION.
01 25COUNT PIC 9 VALUE {divisor}.
01 25ANS PIC 99 VALUE {initial_result}.
01 25REM PIC 9 VALUE {initial_remainder}.
01 WS-FLAG PIC X VALUE SPACE.
PROCEDURE DIVISION.
MAIN.
    DIVIDE 25COUNT INTO {dividend} GIVING 25ANS REMAINDER 25REM{rounded_clause}
        ON SIZE ERROR
            MOVE "E" TO WS-FLAG
        NOT ON SIZE ERROR
            MOVE "N" TO WS-FLAG
    END-DIVIDE.
    DISPLAY 25ANS 25REM WS-FLAG.
    STOP RUN.
"""
        generated = cobol2py.emit_python(cobol2py.parse_cobol(source, source_format="free"))
        compile(generated, "<divide-size-error-digit-leading>", "exec")
        namespace = {"__name__": "generated_test"}
        exec(generated, namespace)
        output = StringIO()
        with redirect_stdout(output):
            namespace["main"]()
        return output.getvalue(), generated

    def test_numeric_leading_receiver_and_not_on_size_error(self):
        output, generated = self.run_program(divisor=2)
        self.assertEqual(output, "500N\n", generated)

    def test_zero_divisor_runs_only_on_size_error_and_preserves_receivers(self):
        output, generated = self.run_program(divisor=0)
        self.assertEqual(output, "076E\n", generated)

    def test_pic_overflow_runs_on_size_error_and_preserves_receivers(self):
        output, generated = self.run_program(divisor=1)
        self.assertEqual(output, "076E\n", generated)

    def test_rounded_divide_with_digit_leading_receiver(self):
        output, generated = self.run_program(divisor=2, dividend=101, rounded=True)
        self.assertEqual(output, "511N\n", generated)

    def test_period_closes_size_error_scope_without_end_divide(self):
        source = """IDENTIFICATION DIVISION.
PROGRAM-ID. MAIN.
DATA DIVISION.
WORKING-STORAGE SECTION.
01 25COUNT PIC 9 VALUE 0.
01 25ANS PIC 99 VALUE 7.
01 WS-FLAG PIC X VALUE SPACE.
PROCEDURE DIVISION.
MAIN.
    DIVIDE 25COUNT INTO 100 GIVING 25ANS
        ON SIZE ERROR
            MOVE "E" TO WS-FLAG.
    DISPLAY 25ANS WS-FLAG.
    STOP RUN.
"""
        generated = cobol2py.emit_python(cobol2py.parse_cobol(source, source_format="free"))
        compile(generated, "<divide-size-error-period>", "exec")
        namespace = {"__name__": "generated_test"}
        exec(generated, namespace)
        output = StringIO()
        with redirect_stdout(output):
            namespace["main"]()
        self.assertEqual(output.getvalue(), "07E\n", generated)

    def test_nested_divide_keeps_outer_error_flag(self):
        source = """IDENTIFICATION DIVISION.
PROGRAM-ID. MAIN.
DATA DIVISION.
WORKING-STORAGE SECTION.
01 25COUNT PIC 9 VALUE 0.
01 25ANS PIC 99 VALUE 7.
01 25INNER PIC 99 VALUE 1.
01 WS-FLAG PIC X VALUE SPACE.
PROCEDURE DIVISION.
MAIN.
    DIVIDE 25COUNT INTO 100 GIVING 25ANS
        ON SIZE ERROR
            MOVE "E" TO WS-FLAG
            DIVIDE 1 INTO 1 GIVING 25INNER
                ON SIZE ERROR MOVE "I" TO WS-FLAG
            END-DIVIDE
        NOT ON SIZE ERROR
            MOVE "N" TO WS-FLAG
    END-DIVIDE.
    DISPLAY 25ANS WS-FLAG.
    STOP RUN.
"""
        generated = cobol2py.emit_python(cobol2py.parse_cobol(source, source_format="free"))
        compile(generated, "<nested-divide-size-error-digit-leading>", "exec")
        namespace = {"__name__": "generated_test"}
        exec(generated, namespace)
        output = StringIO()
        with redirect_stdout(output):
            namespace["main"]()
        self.assertEqual(output.getvalue(), "07E\n", generated)


if __name__ == "__main__":
    unittest.main()
