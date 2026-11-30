#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cobol2py.py — Traductor COBOL → Python (v0.0.4)
Un archivo. Sin dependencias. Solo stdlib.

Cambios v0.0.4 sobre v0.0.3:
    - Patch 1: normalización de `=` a `==` en condiciones.
    - Patch 2: OCCURS DEPENDING ON + default con tamaño fijo.
    - Patch 3: splitter de buffers concatenados por verbos COBOL.
    - Patch 4: ADD con múltiples operandos (A, B TO C → c += a + b).
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

RE_DECIMAL_LITERAL = re.compile(r"[+-]?\d+(?:\.\d+)?")


def decode_cobol_source(data: bytes) -> tuple[str, str]:
    """Decode UTF-8 COBOL sources, falling back to ISO-8859-1 when the source is not UTF-8."""
    try:
        return data.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def apply_cobol_output_encoding(output: str, encoding: str) -> str:
    """Make generated DISPLAY output use the source code page when it is non-UTF-8."""
    normalized = encoding.lower().replace("_", "-")
    if normalized in {"utf-8", "utf8"}:
        return output
    if normalized != "latin-1":
        raise ValueError(f"Unsupported COBOL output encoding: {encoding}")

    lines = output.splitlines()
    insert_at = 1
    if len(lines) > 1 and lines[1].strip() == '"""':
        for index in range(2, len(lines)):
            if lines[index].strip() == '"""':
                insert_at = index + 1
                break
    lines[insert_at:insert_at] = [
        "import sys as _cobol_sys",
        "for _cobol_stream in (_cobol_sys.stdout, _cobol_sys.stderr):",
        "    if hasattr(_cobol_stream, 'reconfigure'):",
        "        _cobol_stream.reconfigure(encoding='latin-1', errors='replace')",
        "",
    ]
    return "\n".join(lines) + ("\n" if output.endswith("\n") else "")


# ============================================================================
# 1. PREPROCESADO
# ============================================================================

def strip_inline_comment(line: str) -> str:
    """Remove a COBOL *> comment only when it appears outside a quoted literal.

    COBOL escapes a quote inside a literal by doubling it ("" or ''). Keeping
    this scan small avoids treating comment markers inside DISPLAY/MOVE strings
    as comments without introducing a dependency or pretending to parse COBOL.
    """
    quote: Optional[str] = None
    i = 0
    while i < len(line):
        char = line[i]
        if quote is not None:
            if char == quote:
                if i + 1 < len(line) and line[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif line.startswith("*>", i):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def preprocess(source: str, source_format: str = "auto") -> list[tuple[int, str]]:
    if source_format not in ("auto", "fixed", "free"):
        raise ValueError("source_format debe ser 'auto', 'fixed' o 'free'")
    lines = source.splitlines()
    # COBOL fixed format uses columns 1-6 for sequence numbers, column 7
    # for the indicator, and columns 8-72 for source. Do not infer free
    # format merely because a fixed-format line has leading spaces.
    def looks_fixed(line: str) -> bool:
        if len(line) < 8 or not re.fullmatch(r"[ 0-9]{6}", line[:6]):
            return False
        return line[6] in (" ", "*", "/", "D", "d", "-")

    # Blank sequence areas make fixed/free format inherently ambiguous. Allow
    # callers to override the heuristic explicitly when source layout is known.
    code_beyond_fixed_area = any(
        len(line) > 72
        and re.search(
            r"\b(?:END-IF|END-PERFORM|END-EVALUATE|DISPLAY|MOVE|COMPUTE|PERFORM|STOP\s+RUN)\b",
            line[72:],
            re.IGNORECASE,
        )
        for line in lines[:20]
    )
    fixed_format = source_format == "fixed" or (
        source_format == "auto"
        and not code_beyond_fixed_area
        and any(looks_fixed(line) for line in lines[:20])
    )

    # DECIMAL-POINT IS COMMA changes the decimal separator for numeric
    # literals. Normalize only commas between digits outside quoted strings;
    # preserve commas in DISPLAY text and other literals.
    def source_code_line(raw: str) -> str:
        if fixed_format and looks_fixed(raw):
            if raw[6] in ("*", "/", "D", "d"):
                return ""
            return raw[7:72]
        return raw

    decimal_comma = any(
        re.search(
            r"\bDECIMAL-POINT\s+IS\s+COMMA\b",
            strip_inline_comment(source_code_line(raw)),
            re.IGNORECASE,
        )
        for raw in lines
    )

    def normalize_decimal_commas(text: str) -> str:
        chars = list(text)
        quote: Optional[str] = None
        i = 0
        while i < len(chars):
            char = chars[i]
            if quote is not None:
                if char == quote:
                    if i + 1 < len(chars) and chars[i + 1] == quote:
                        i += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif (
                char == ","
                and i > 0
                and i + 1 < len(chars)
                and chars[i - 1].isdigit()
                and chars[i + 1].isdigit()
            ):
                chars[i] = "."
            i += 1
        return "".join(chars)

    out: list[tuple[int, str]] = []

    def open_quote_at_end(text: str) -> Optional[str]:
        quote: Optional[str] = None
        i = 0
        while i < len(text):
            char = text[i]
            if quote is not None:
                if char == quote:
                    if i + 1 < len(text) and text[i + 1] == quote:
                        i += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            i += 1
        return quote

    for i, raw in enumerate(lines, 1):
        if not fixed_format:
            line = strip_inline_comment(raw)
            if decimal_comma:
                line = normalize_decimal_commas(line)
            if line.strip():
                out.append((i, line))
            continue
        line = raw.rstrip("\n").ljust(80)
        indicator = line[6] if len(line) > 6 else " "
        if indicator in ("*", "/", "D", "d"):
            continue
        code = line[7:72].rstrip()
        code = strip_inline_comment(code)
        if decimal_comma:
            code = normalize_decimal_commas(code)
        if not code.strip():
            continue
        if indicator == "-" and out:
            # In fixed format, a hyphen in column 7 continues the preceding
            # token or literal. Concatenate source text rather than treating
            # each continuation record as a new COBOL statement. A continued
            # nonnumeric literal repeats its opening quote in column 8; that
            # marker is syntax, not part of the literal's value.
            continuation = code.lstrip()
            previous_line, previous_code = out[-1]
            quote = open_quote_at_end(previous_code)
            if quote and continuation.startswith(quote):
                continuation = continuation[1:]
            out[-1] = (previous_line, previous_code + continuation)
        else:
            out.append((i, code))
    return out

# ============================================================================
# 2. MODELOS
# ============================================================================

@dataclass
class CobolVar:
    level: int
    name: str
    pic: Optional[str] = None
    value: Optional[str] = None
    is_group: bool = False
    is_array: bool = False
    occurs: Optional[int] = None
    depending_on: Optional[str] = None
    indexed_by: Optional[str] = None
    indexed_by_names: list[str] = field(default_factory=list)
    ascending_key: Optional[str] = None
    parent_name: Optional[str] = None
    redefines: Optional[str] = None

    def _base_py_type(self) -> str:
        if self.pic is None:
            return "dict"
        p = self.pic.upper()
        if any(c in p for c in ("X", "A")):
            return "str"
        if "V" in p:
            return "float"
        if "9" in p:
            m = re.search(r"9\((\d+)\)", p)
            n = int(m.group(1)) if m else len(re.findall(r"9", p))
            return "int" if n <= 18 else "str"
        return "str"

    def _base_default(self) -> str:
        return {"int": "0", "float": "0.0", "str": '""', "dict": "{}"}.get(
            self._base_py_type(), "None"
        )

    def py_type(self) -> str:
        if self.is_group:
            return "dict"
        if self.is_array:
            return f"list[{self._base_py_type()}]"
        return self._base_py_type()

    def py_default(self) -> str:
        # Preserve simple VALUE literals. Fixed-width alphanumeric storage
        # starts space-filled and MOVE/VALUE text is padded or truncated.
        initial = translate_literal(self.value) if self.value is not None else self._base_default()
        if self.pic and ("X" in self.pic.upper() or "A" in self.pic.upper()):
            width = pic_character_count(self.pic)
            if width:
                if self.value is None:
                    initial = repr(" " * width)
                else:
                    all_literal = decode_cobol_all_literal(self.value)
                    if all_literal is not None:
                        repeated = (all_literal * width)[:width]
                        initial = repr(repeated)
                    elif self.value.upper() in ("LOW-VALUE", "LOW-VALUES"):
                        initial = repr("\x00" * width)
                    elif self.value.upper() in ("HIGH-VALUE", "HIGH-VALUES"):
                        initial = repr("\xff" * width)
                    elif self.value.upper() in ("SPACE", "SPACES"):
                        initial = repr(" " * width)
                    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", self.value.strip()):
                        # VALUE clauses are literals, not references to other
                        # data-names. Treat an unquoted alphanumeric token as
                        # text rather than emitting an unbound Python variable.
                        initial = repr(self.value.strip())
                        initial = f"{initial}[:{width}].ljust({width})"
                    else:
                        initial = f"str({initial})[:{width}].ljust({width})"
        # Numeric VALUE clauses may use COBOL's leading-zero notation
        # (for example VALUE 01), which is not a valid Python integer literal.
        if (
            self.pic
            and "9" in self.pic.upper()
            and self.value is not None
            and self.value.strip().lstrip("+-").isdigit()
        ):
            initial = str(int(self.value.strip()))
        if self.is_array:
            if self.occurs:
                return f"[{initial}] * {self.occurs}"
            return "[]"
        return initial

    def java_type(self) -> str:
        if self.is_array:
            base = self._base_py_type()
            jb = {"int": "Integer", "float": "Double", "str": "String", "dict": "Object"}.get(base, "Object")
            return f"List<{jb}>"
        return {"int": "int", "float": "double", "str": "String", "dict": "Map<String, Object>"}.get(
            self._base_py_type(), "Object"
        )

    def java_default(self) -> str:
        return "new ArrayList<>()" if self.is_array else {
            "int": "0", "float": "0.0", "str": '""', "dict": "new HashMap<>()"
        }.get(self._base_py_type(), "null")


@dataclass
class Node:
    kind: str
    text: str
    line: int
    then_branch: list["Node"] = field(default_factory=list)
    else_branch: list["Node"] = field(default_factory=list)
    body: list["Node"] = field(default_factory=list)


@dataclass
class Program:
    program_id: str = "PROGRAM"
    variables: list[CobolVar] = field(default_factory=list)
    paragraphs: dict[str, list[Node]] = field(default_factory=dict)
    paragraph_order: list[str] = field(default_factory=list)
    raw_lines: list[tuple[int, str]] = field(default_factory=list)
    unresolved_copybooks: list[str] = field(default_factory=list)
    condition_names: dict[str, tuple[str, list[tuple[str, Optional[str]]]]] = field(default_factory=dict)
    file_specs: dict[str, dict[str, Optional[str]]] = field(default_factory=dict)


# ============================================================================
# 3. PARSEO
# ============================================================================

RE_IDENT = re.compile(r"IDENTIFICATION\s+DIVISION", re.IGNORECASE)
RE_DATA = re.compile(r"DATA\s+DIVISION", re.IGNORECASE)
RE_PROC = re.compile(r"PROCEDURE\s+DIVISION", re.IGNORECASE)
RE_PROGRAM_ID = re.compile(r"PROGRAM-ID\.\s*([A-Za-z0-9_\-]+)", re.IGNORECASE)
RE_WORKING_STORAGE = re.compile(r"WORKING-STORAGE\s+SECTION", re.IGNORECASE)
RE_STORAGE_SECTION = re.compile(r"(?:WORKING-STORAGE|LOCAL-STORAGE|LINKAGE)\s+SECTION", re.IGNORECASE)
RE_VAR = re.compile(r"^\s*(\d{1,2})\s+([A-Za-z0-9_\-]+)\s*(.*?)(?:\.\s*)?$", re.IGNORECASE)
RE_PIC = re.compile(r"PIC(?:TURE)?\s+(?:IS\s+)?([A-Za-z0-9\(\)VSPX]+)", re.IGNORECASE)
RE_VALUE = re.compile(
    # The optional IS is a clause keyword, never a VALUE literal. Keep the
    # negative lookahead after the optional keyword so regex backtracking
    # cannot capture IS itself when a declaration is truncated or continued.
    r"""VALUE\s+(?:IS\s+)?(?!IS\b)((?:ALL\s+)?(?:"(?:[^"]|"")*"|'(?:[^']|'')*'|[+-]?\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]*))""",
    re.IGNORECASE,
)
# Patch 2: OCCURS dinámico
RE_OCCURS = re.compile(
    r"OCCURS\s+(?:\d+\s+TO\s+)?(\d+)(?:\s+TIMES)?"
    r"(?:\s+DEPENDING\s+ON\s+([A-Za-z0-9_\-]+))?",
    re.IGNORECASE,
)
RE_PARAGRAPH = re.compile(r"^(?!END-)([A-Za-z][A-Za-z0-9\-]*)\.\s*$")


def _parse_indexed_by_names(rest: str) -> list[str]:
    """Return every index-name from INDEXED [BY] clauses."""
    match = re.search(
        r"\bINDEXED\s+(?:BY\s+)?(.+?)(?=\s+(?:ASCENDING|DESCENDING|DEPENDING|PIC(?:TURE)?|VALUE|USAGE|SIGN|OCCURS|REDEFINES)\b|$)",
        rest,
        re.IGNORECASE,
    )
    if not match:
        return []
    return list(dict.fromkeys(name.upper() for name in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", match.group(1))))


def parse_variables(lines: list[tuple[int, str]]) -> list[CobolVar]:
    variables: list[CobolVar] = []
    hierarchy: list[CobolVar] = []
    # COBOL permits data clauses such as ASCENDING KEY and INDEXED BY to
    # continue on the next physical line. Fold only recognized clauses into
    # the preceding declaration; do not swallow section headers or arbitrary
    # source lines as part of a variable.
    declarations: list[tuple[int, str]] = []
    continuation = re.compile(
        r"^\s*(?:ASCENDING|DESCENDING|INDEXED|DEPENDING|PIC(?:TURE)?|VALUE|USAGE|SIGN|OCCURS|REDEFINES)\b",
        re.IGNORECASE,
    )
    for line_number, source_line in lines:
        if RE_VAR.match(source_line):
            declarations.append((line_number, source_line))
        elif (
            declarations
            and re.search(r"\bVALUE(?:\s+IS)?\s*$", declarations[-1][1], re.IGNORECASE)
            and re.match(
                r"""^\s*(?:"(?:[^"]|"")*"|'(?:[^']|'')*'|[+-]?\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]*)\s*\.?\s*$""",
                source_line,
            )
        ):
            # COBOL commonly places a VALUE literal on the next physical line.
            prior_number, prior_text = declarations[-1]
            declarations[-1] = (prior_number, prior_text.rstrip() + " " + source_line.strip())
        elif declarations and continuation.match(source_line):
            prior_number, prior_text = declarations[-1]
            declarations[-1] = (prior_number, prior_text.rstrip() + " " + source_line.strip())
    for declaration_line, text in declarations:
        m = RE_VAR.match(text)
        if not m:
            continue
        level = int(m.group(1))
        # COBOL level 77 is a standalone elementary item, not a child of
        # the preceding group. 66/78/88 and invalid level ranges are not
        # ordinary storage declarations for this model.
        if level in (66, 78, 88) or 50 <= level <= 65 or level >= 79:
            continue
        if level == 77:
            hierarchy.clear()
        else:
            while hierarchy and hierarchy[-1].level >= level:
                hierarchy.pop()
        name = m.group(2).upper()
        # FILLER items have storage but are not referenceable COBOL data-names.
        # Give each one a stable synthetic name so repeated FILLER fields do not
        # collide in Python dictionaries or overwrite one another in name maps.
        if name == "FILLER":
            name = f"FILLER-{declaration_line}"
        rest = m.group(3)
        pic_m = RE_PIC.search(rest)
        val_m = RE_VALUE.search(rest)
        occ_m = RE_OCCURS.search(rest)
        is_group = pic_m is None
        parent = None if level == 77 else next(
            (item for item in reversed(hierarchy) if item.is_group), None
        )
        index_names = _parse_indexed_by_names(rest)
        variable = CobolVar(
            level=level,
            name=name,
            pic=pic_m.group(1) if pic_m else None,
            value=val_m.group(1) if val_m else None,
            is_group=is_group,
            is_array=occ_m is not None,
            occurs=int(occ_m.group(1)) if occ_m else None,
            depending_on=occ_m.group(2) if occ_m and occ_m.group(2) else None,
            indexed_by=index_names[0] if index_names else None,
            indexed_by_names=index_names,
            ascending_key=(re.search(r"\bASCENDING\s+KEY\s+(?:IS\s+)?([A-Za-z0-9_-]+)", rest, re.IGNORECASE).group(1).upper()
                           if re.search(r"\bASCENDING\s+KEY\s+(?:IS\s+)?([A-Za-z0-9_-]+)", rest, re.IGNORECASE) else None),
            parent_name=parent.name if parent else None,
            redefines=(re.search(r"\bREDEFINES\s+([A-Za-z0-9_-]+)", rest, re.IGNORECASE).group(1).upper()
                       if re.search(r"\bREDEFINES\s+([A-Za-z0-9_-]+)", rest, re.IGNORECASE) else None),
        )
        variables.append(variable)
        if level != 77:
            hierarchy.append(variable)
    return variables

def _simple_storage_width(
    variable: CobolVar,
    variables: dict[str, CobolVar],
    include_occurs: bool = True,
) -> Optional[int]:
    """Return byte width for the supported DISPLAY subset, including OCCURS."""
    if variable.is_group:
        children = [
            item for item in variables.values()
            if item.parent_name and item.parent_name.upper() == variable.name.upper()
        ]
        widths = [_simple_storage_width(child, variables) for child in children]
        if not widths or any(width is None for width in widths):
            return None
        element_width = sum(width for width in widths if width is not None)
    else:
        if not variable.pic:
            return None
        pic = variable.pic.upper()
        if any(char in pic for char in "SVP"):
            return None
        if "X" in pic or "A" in pic:
            element_width = pic_character_count(pic)
        elif "9" in pic:
            element_width = pic_digit_count(pic)
        else:
            return None

    if variable.is_array and include_occurs:
        if variable.occurs is None or variable.occurs < 1:
            return None
        return element_width * variable.occurs
    return element_width


def _overlay_leaf_initial_value(variable: CobolVar, width: int) -> str:
    """Return one occurrence's initial DISPLAY bytes for an elementary item."""
    pic = (variable.pic or "").upper()
    if "X" in pic or "A" in pic:
        if variable.value is None:
            return " " * width
        value = variable.value.strip()
        all_value = decode_cobol_all_literal(value)
        quoted = decode_cobol_quoted_literal(value)
        if all_value is not None:
            return (all_value * width)[:width]
        if quoted is not None:
            return quoted[:width].ljust(width)
        if value.upper() in ("SPACE", "SPACES"):
            return " " * width
        if value.upper() in ("LOW-VALUE", "LOW-VALUES"):
            return "\x00" * width
        if value.upper() in ("HIGH-VALUE", "HIGH-VALUES"):
            return "\xff" * width
        return " " * width
    if "9" in pic and variable.value and re.fullmatch(r"[+-]?\d+", variable.value.strip()):
        return str(abs(int(variable.value)) % (10 ** width)).zfill(width)
    return "0" * width


def overlay_storage_initial_value(
    variable: CobolVar,
    width: int,
    variables: Optional[dict[str, CobolVar]] = None,
) -> str:
    """Create initial DISPLAY bytes recursively, including nested OCCURS groups."""
    variable_map = variables or {}
    if variable.is_group:
        children = [
            item for item in variable_map.values()
            if item.parent_name and item.parent_name.upper() == variable.name.upper()
        ]
        unit_width = _simple_storage_width(variable, variable_map, include_occurs=False)
        if unit_width is None:
            return " " * width
        unit = "".join(
            overlay_storage_initial_value(
                child, _simple_storage_width(child, variable_map) or 0, variable_map
            )
            for child in children
        )
        if variable.is_array:
            unit = unit * (variable.occurs or 0)
        return unit[:width].ljust(width)

    element_width = _simple_storage_width(variable, variable_map, include_occurs=False)
    if element_width is None:
        return " " * width
    element = _overlay_leaf_initial_value(variable, element_width)
    data = element * (variable.occurs or 0) if variable.is_array else element
    return data[:width].ljust(width)


def build_overlay_layout(
    variables: dict[str, CobolVar],
) -> tuple[dict[str, dict[str, object]], dict[str, int]]:
    """Map supported REDEFINES views, including nested OCCURS, to one byte buffer.

    Each elementary name records its byte offset and the stride for every
    enclosing OCCURS dimension. References can then calculate the same storage
    location through either the original declaration or its redefining view.
    """
    fields: dict[str, dict[str, object]] = {}
    buffers: dict[str, int] = {}

    def children_of(variable: CobolVar) -> list[CobolVar]:
        return [
            item for item in variables.values()
            if item.parent_name and item.parent_name.upper() == variable.name.upper()
        ]

    for overlay in variables.values():
        if not overlay.redefines:
            continue
        base = variables.get(overlay.redefines.upper())
        if base is None or base.parent_name != overlay.parent_name:
            continue
        base_width = _simple_storage_width(base, variables)
        overlay_width = _simple_storage_width(overlay, variables)
        if base_width is None or overlay_width is None:
            continue

        buffer_width = max(base_width, overlay_width)
        buffers[base.name.upper()] = max(buffers.get(base.name.upper(), 0), buffer_width)

        def add_view(
            variable: CobolVar,
            offset: int,
            dimensions: list[tuple[int, int]],
        ) -> int:
            local_dimensions = dimensions
            if variable.is_array:
                element_width = _simple_storage_width(
                    variable, variables, include_occurs=False
                )
                if element_width is None or variable.occurs is None:
                    raise ValueError("unsupported OCCURS layout")
                local_dimensions = dimensions + [(element_width, variable.occurs)]

            if variable.is_group:
                children = children_of(variable)
                if not children:
                    raise ValueError("empty overlay group")
                cursor = offset
                for child in children:
                    cursor = add_view(child, cursor, local_dimensions)
                total_width = _simple_storage_width(variable, variables)
                if total_width is None:
                    raise ValueError("unsupported overlay group width")
                return offset + total_width

            element_width = _simple_storage_width(
                variable, variables, include_occurs=False
            )
            if element_width is None:
                raise ValueError("unsupported overlay field")
            kind = (
                "alpha"
                if variable.pic and any(char in variable.pic.upper() for char in "XA")
                else "numeric"
            )
            fields[variable.name.upper()] = {
                "base": base.name.upper(),
                "offset": offset,
                "width": element_width,
                "kind": kind,
                "strides": [stride for stride, _occurs in local_dimensions],
                "occurs": [occurs for _stride, occurs in local_dimensions],
            }
            total_width = _simple_storage_width(variable, variables)
            if total_width is None:
                raise ValueError("unsupported overlay field width")
            return offset + total_width

        try:
            # Include the original declaration as well as the redefining view:
            # both sets of elementary names must resolve to the shared bytes.
            add_view(base, 0, [])
            add_view(overlay, 0, [])
        except ValueError:
            for name, metadata in list(fields.items()):
                if metadata.get("base") == base.name.upper():
                    fields.pop(name, None)
            buffers.pop(base.name.upper(), None)

    return fields, buffers


# Patch 3: verbos que abren sentencia. Se usan para partir buffers concatenados.
STATEMENT_VERBS = frozenset({
    "MOVE", "DISPLAY", "ACCEPT", "COMPUTE", "ADD", "SUBTRACT", "MULTIPLY",
    "DIVIDE", "PERFORM", "IF", "ELSE", "END-IF", "END-PERFORM",
    "END-EVALUATE", "END-ADD", "END-SUBTRACT", "END-MULTIPLY", "END-DIVIDE",
    "END-STRING", "END-UNSTRING", "END-READ", "END-WRITE", "END-REWRITE",
    "END-DELETE", "END-START", "END-ACCEPT", "END-DISPLAY", "END-COMPUTE",
    "END-CALL", "END-RETURN", "END-RECEIVE", "END-SEND", "END-JSON", "END-XML", "EVALUATE", "STOP", "GOBACK", "EXIT",
    "CALL", "OPEN", "CLOSE", "READ", "WRITE", "REWRITE", "DELETE",
    "START", "STRING", "UNSTRING", "INSPECT", "SET", "INITIALIZE",
    "CONTINUE", "RETURN", "SEARCH", "SORT", "MERGE", "GO", "ALTER",
})

SCOPE_END_NOOPS = frozenset({
    "END-ADD", "END-SUBTRACT", "END-MULTIPLY", "END-DIVIDE", "END-STRING",
    "END-UNSTRING", "END-WRITE", "END-REWRITE", "END-DELETE",
    "END-START", "END-ACCEPT", "END-DISPLAY", "END-COMPUTE", "END-CALL",
    "END-RETURN", "END-RECEIVE", "END-SEND", "END-JSON", "END-XML",
})


def split_concat_statements(text: str) -> list[str]:
    """Split concatenated COBOL statements and preserve SIZE ERROR markers."""
    tokens = re.findall(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|\S+""", text)
    if not tokens:
        return []
    statements: list[str] = []
    current: list[str] = []

    def flush_current() -> None:
        nonlocal current
        if current:
            statements.append(" ".join(current))
            current = []

    i = 0
    while i < len(tokens):
        token = tokens[i]
        clean = token.upper().strip(".,")
        if (
            i + 3 < len(tokens)
            and clean == "NOT"
            and tokens[i + 1].upper().strip(".,") == "ON"
            and tokens[i + 2].upper().strip(".,") == "SIZE"
            and tokens[i + 3].upper().strip(".,") == "ERROR"
        ):
            flush_current()
            statements.append("NOT ON SIZE ERROR")
            i += 4
            continue
        if (
            i + 2 < len(tokens)
            and clean == "ON"
            and tokens[i + 1].upper().strip(".,") == "SIZE"
            and tokens[i + 2].upper().strip(".,") == "ERROR"
        ):
            flush_current()
            statements.append("ON SIZE ERROR")
            i += 3
            continue
        if clean in STATEMENT_VERBS and current:
            flush_current()
        current.append(token)
        i += 1
    flush_current()
    return statements


def split_paragraph_into_units(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    units: list[tuple[int, str]] = []
    buffer: list[str] = []
    buffer_start = 0

    def flush():
        nonlocal buffer, buffer_start
        if not buffer:
            return
        period_terminated = buffer[-1].rstrip().endswith(".")
        text = " ".join(buffer)
        for i, stmt in enumerate(split_concat_statements(text)):
            line = buffer_start + i  # aproximación: numera por offset
            units.append((line, stmt))
        if period_terminated:
            units.append((buffer_start, "__COBOL_PERIOD__"))
        buffer = []

    for num, raw in lines:
        text = raw.strip()
        if not text:
            continue
        upper = text.upper().rstrip(".")

        # SIZE ERROR phrases are standalone scope markers even when fixed-format
        # records place them on a separate physical line without a period.
        if upper in ("ON SIZE ERROR", "NOT ON SIZE ERROR"):
            flush()
            units.append((num, upper))
            continue

        if re.match(r"^PERFORM(?:\s+WITH\s+TEST\s+(?:BEFORE|AFTER))?\s+(?:UNTIL|VARYING)\b", upper):
            flush()
            units.append((num, text.strip()))
            continue

        if upper == "ELSE":
            flush()
            units.append((num, "ELSE"))
            continue

        if upper.startswith("WHEN "):
            flush()
            # EVALUATE/SEARCH WHEN clauses may carry an inline imperative
            # statement on the same source line. Split that action away so
            # the branch condition remains a condition, not invalid Python
            # such as "if subject == 1 perform paragraph:".
            when_units = split_concat_statements(text)
            units.extend((num, unit) for unit in when_units)
            continue

        # Scope terminators must be standalone parser units. Otherwise a
        # preceding DISPLAY without a period can absorb END-IF as an operand.
        if upper in ("END-IF", "END-PERFORM", "END-EVALUATE", "END-SEARCH", "END-READ") or upper in SCOPE_END_NOOPS or upper.startswith("AT END") or upper.startswith("NOT AT END") or upper.startswith("SEARCH ALL "):
            flush()
            units.append((num, upper if upper in ("END-IF", "END-PERFORM", "END-EVALUATE", "END-SEARCH", "END-READ") or upper in SCOPE_END_NOOPS else text.strip()))
            continue

        if not buffer:
            buffer_start = num
        buffer.append(text)

        ends_unit = (
            text.endswith(".")
            or upper in ("END-IF", "END-PERFORM", "END-EVALUATE", "END-SEARCH", "END-READ")
            or upper in SCOPE_END_NOOPS
            or upper.startswith("SEARCH ALL ")
            or upper.startswith("AT END")
            or upper.startswith("NOT AT END")
            or upper.endswith("THEN")
            or upper.startswith("EVALUATE")
            or upper.startswith("WHEN ")
        )
        if ends_unit:
            flush()

    flush()
    return units


RE_IF_OPEN = re.compile(r"^IF\s+(.+?)(?:\s+THEN)?$", re.IGNORECASE | re.DOTALL)
RE_EVALUATE_OPEN = re.compile(r"^EVALUATE\s+(.+)$", re.IGNORECASE)


def build_tree(units: list[tuple[int, str]]) -> list[Node]:
    """Build nested blocks with one stack, so mixed/nested scopes close correctly."""
    root: list[Node] = []
    current_list = root
    # Each frame stores (block kind, opening node, list to resume after closing).
    stack: list[tuple[str, Node, list[Node]]] = []

    for unit_index, (line, text) in enumerate(units):
        normalized = text.strip().rstrip(".").strip()
        upper = normalized.upper()
        next_upper = (
            units[unit_index + 1][1].strip().upper().rstrip(".")
            if unit_index + 1 < len(units) else ""
        )
        if (
            upper.startswith("DIVIDE ")
            and re.search(r"\bINTO\b.*\bGIVING\b", normalized, re.IGNORECASE)
            and next_upper in ("ON SIZE ERROR", "NOT ON SIZE ERROR")
        ):
            node = Node(kind="divide", text=normalized, line=line)
            current_list.append(node)
            stack.append(("divide", node, current_list))
            current_list = node.then_branch
            continue

        if upper in ("ON SIZE ERROR", "NOT ON SIZE ERROR"):
            divide_index = next(
                (i for i in range(len(stack) - 1, -1, -1) if stack[i][0] == "divide"),
                None,
            )
            if divide_index is None:
                current_list.append(Node(kind="malformed", text=f"{upper} without matching DIVIDE", line=line))
            else:
                divide_node = stack[divide_index][1]
                del stack[divide_index + 1:]
                current_list = divide_node.then_branch if upper == "ON SIZE ERROR" else divide_node.else_branch
            continue

        if upper in ("END-DIVIDE", "__COBOL_PERIOD__"):
            divide_index = next(
                (i for i in range(len(stack) - 1, -1, -1) if stack[i][0] == "divide"),
                None,
            )
            if divide_index is not None:
                _, _, parent_list = stack[divide_index]
                del stack[divide_index:]
                current_list = parent_list
            continue

        if upper == "ELSE":
            if stack and stack[-1][0] == "if":
                current_list = stack[-1][1].else_branch
            else:
                current_list.append(Node(kind="malformed", text="ELSE without matching IF", line=line))
            continue

        if upper.startswith("WHEN "):
            if stack and stack[-1][0] in ("evaluate", "search_all"):
                branch = Node(kind="when", text=normalized[5:].strip(), line=line)
                stack[-1][1].body.append(branch)
                current_list = branch.then_branch
            else:
                current_list.append(Node(kind="malformed", text=f"{normalized} without matching EVALUATE/SEARCH", line=line))
            continue

        if upper.startswith("AT END"):
            if stack and stack[-1][0] == "read":
                current_list = stack[-1][1].else_branch
                action = normalized[len("AT END"):].strip()
                if action:
                    current_list.append(Node(kind="stmt", text=action, line=line))
            elif stack and stack[-1][0] == "search_all":
                branch = Node(kind="when", text="AT END", line=line)
                stack[-1][1].body.append(branch)
                current_list = branch.then_branch
            else:
                current_list.append(Node(kind="malformed", text=f"{normalized} without matching READ/SEARCH ALL", line=line))
            continue

        if upper.startswith("NOT AT END"):
            if stack and stack[-1][0] == "read":
                current_list = stack[-1][1].then_branch
                action = normalized[len("NOT AT END"):].strip()
                if action:
                    current_list.append(Node(kind="stmt", text=action, line=line))
            else:
                current_list.append(Node(kind="malformed", text=f"{normalized} without matching READ", line=line))
            continue

        if upper in ("END-IF", "END-PERFORM", "END-EVALUATE", "END-SEARCH", "END-READ"):
            expected = {
                "END-IF": "if",
                "END-PERFORM": "perform",
                "END-EVALUATE": "evaluate",
                "END-SEARCH": "search_all",
                "END-READ": "read",
            }[upper]
            if stack and stack[-1][0] == expected:
                _, _, parent_list = stack.pop()
                current_list = parent_list
            else:
                current_list.append(Node(
                    kind="malformed",
                    text=f"{upper} without matching open block",
                    line=line,
                ))
            continue

        if upper in SCOPE_END_NOOPS:
            # Explicit scope terminators for verbs whose block bodies are
            # translated as ordinary statements, not nested Python blocks.
            continue

        m = RE_IF_OPEN.match(normalized)
        if m:
            node = Node(kind="if", text=normalized, line=line)
            current_list.append(node)
            stack.append(("if", node, current_list))
            current_list = node.then_branch
            continue

        inline_varying = re.match(
            r"^PERFORM(?:\s+WITH\s+TEST\s+(BEFORE|AFTER))?\s+VARYING\s+([A-Za-z0-9_-]+)\s+FROM\s+(.+?)\s+BY\s+(.+?)\s+UNTIL\s+(.+)$",
            normalized,
            re.IGNORECASE,
        )
        if inline_varying:
            node = Node(kind="perform_varying_inline", text=normalized, line=line)
            current_list.append(node)
            stack.append(("perform", node, current_list))
            current_list = node.body
            continue

        inline_until = re.match(
            r"^PERFORM(?:\s+WITH\s+TEST\s+(BEFORE|AFTER))?\s+UNTIL\s+(.+)$",
            normalized,
            re.IGNORECASE,
        )
        if inline_until:
            node = Node(kind="perform_until_inline", text=normalized, line=line)
            current_list.append(node)
            stack.append(("perform", node, current_list))
            current_list = node.body
            continue

        inline_times = re.match(r"^PERFORM\s+(\d+)\s+TIMES$", upper)
        if inline_times:
            node = Node(kind="perform_times_inline", text=normalized, line=line)
            current_list.append(node)
            stack.append(("perform", node, current_list))
            current_list = node.body
            continue

        if (
            upper == "PERFORM"
        ):
            node = Node(kind="perform_inline", text=normalized, line=line)
            current_list.append(node)
            stack.append(("perform", node, current_list))
            current_list = node.body
            continue

        if upper.startswith("READ "):
            node = Node(kind="read", text=normalized, line=line)
            current_list.append(node)
            if not text.strip().endswith(".") and "END-READ" not in upper:
                stack.append(("read", node, current_list))
                current_list = node.then_branch
            continue

        if upper.startswith("SEARCH ALL "):
            node = Node(kind="search_all", text=normalized, line=line)
            current_list.append(node)
            stack.append(("search_all", node, current_list))
            current_list = node.body
            continue

        m = RE_EVALUATE_OPEN.match(normalized)
        if m:
            node = Node(kind="evaluate", text=normalized, line=line)
            current_list.append(node)
            stack.append(("evaluate", node, current_list))
            current_list = node.body
            continue

        current_list.append(Node(kind="stmt", text=normalized, line=line))

    # Preserve malformed/unclosed scopes visibly instead of silently resetting
    # the parser to the root list. Comments remain valid Python output.
    for kind, node, _ in reversed(stack):
        current_list.append(Node(
            kind="malformed",
            text=f"Unclosed {kind.upper()} opened at source line {node.line}",
            line=node.line,
        ))
    return root

def parse_procedure(lines: list[tuple[int, str]]) -> tuple[dict[str, list[Node]], list[str]]:
    paragraph_lines: dict[str, list[tuple[int, str]]] = {}
    order: list[str] = []
    current = "__MAIN__"
    paragraph_lines[current] = []
    order.append(current)

    for num, text in lines:
        stripped = text.strip()
        m = RE_PARAGRAPH.match(stripped)
        if m and m.group(1).upper() not in {"GOBACK", "CONTINUE", "EXIT"}:
            current = m.group(1).upper()
            if current not in paragraph_lines:
                paragraph_lines[current] = []
                order.append(current)
            continue
        paragraph_lines[current].append((num, text))

    paragraphs: dict[str, list[Node]] = {}
    for name, plines in paragraph_lines.items():
        units = split_paragraph_into_units(plines)
        paragraphs[name] = build_tree(units)
    return paragraphs, order


def resolve_copybooks(
    source: str,
    copybook_paths: Optional[list[str | Path]] = None,
    source_path: Optional[str | Path] = None,
) -> tuple[str, list[str]]:
    """Expand COPY directives, including simple pseudo-text REPLACING.

    Search order is the source file's directory, each explicit --copybook-path
    directory, then the current working directory. Library-qualified forms and
    replacement clauses outside the supported pseudo-text form are reported.
    """
    roots: list[Path] = []
    if source_path is not None:
        roots.append(Path(source_path).resolve().parent)
    roots.extend(Path(path).resolve() for path in (copybook_paths or []))
    roots.append(Path.cwd().resolve())
    unique_roots: list[Path] = []
    for root in roots:
        if root not in unique_roots:
            unique_roots.append(root)

    unresolved: list[str] = []

    def record(message: str) -> None:
        if message not in unresolved:
            unresolved.append(message)

    def locate(name: str, search_roots: list[Path]) -> Optional[Path]:
        candidates = [name, name.lower(), name.upper()]
        if not Path(name).suffix:
            candidates.extend([
                name + ".cpy", name + ".CPY", name + ".Cpy",
                name + ".cbl", name + ".CBL", name + ".cob", name + ".COB",
            ])
        seen: set[str] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            for root in search_roots:
                path = root / candidate
                if path.is_file():
                    return path.resolve()
        return None

    def expand(text: str, search_roots: list[Path], stack: list[Path]) -> list[str]:
        output: list[str] = []
        for line in text.splitlines():
            code_line = strip_inline_comment(line)
            # Accept free-format COPY and the common six-column fixed-format
            # sequence prefix. Other COPY syntax is left visible as a warning.
            match = re.match(
                r"^\s*(?:\d{6}[ \t]+)?COPY\s+([A-Za-z0-9_.-]+)(.*?)\s*\.\s*$",
                code_line,
                re.IGNORECASE,
            )
            if not match:
                output.append(line)
                continue
            name, suffix = match.groups()
            # Library-qualified COPY (OF/IN library-name) still resolves by the
            # copybook name through the configured search roots. GnuCOBOL's -I
            # paths commonly contain these files even when the library label is
            # only a logical name in the source.
            suffix = re.sub(
                r"\s+(?:OF|IN)\s+[A-Za-z0-9_.-]+(?=\s+(?:REPLACING\b|$)|$)",
                "",
                suffix,
                flags=re.IGNORECASE,
            )
            suffix = re.sub(r"^\s*SUPPRESS\b\s*", "", suffix, flags=re.IGNORECASE)
            replacements: list[tuple[str, str]] = []
            if suffix.strip():
                clause = re.match(r"^\s*REPLACING\s+(.+?)\s*$", suffix, re.IGNORECASE)
                pair_pattern = re.compile(
                    r"==\s*(.*?)\s*==\s+BY\s+==\s*(.*?)\s*==",
                    re.IGNORECASE,
                )
                if clause:
                    clause_text = clause.group(1)
                    pairs = list(pair_pattern.finditer(clause_text))
                    remainder = pair_pattern.sub("", clause_text).strip()
                    if pairs and not remainder:
                        replacements = [(pair.group(1), pair.group(2)) for pair in pairs]
                    else:
                        record(f"COPYBOOK UNSUPPORTED CLAUSE: {line.strip()}")
                        output.append(f"*> COBOL2PY UNRESOLVED COPYBOOK: {line.strip()}")
                        continue
                else:
                    record(f"COPYBOOK UNSUPPORTED CLAUSE: {line.strip()}")
                    output.append(f"*> COBOL2PY UNRESOLVED COPYBOOK: {line.strip()}")
                    continue
            resolved = locate(name, search_roots)
            if resolved is None:
                record(f"COPYBOOK NOT FOUND: {name} (searched: {', '.join(str(p) for p in search_roots)})")
                output.append(f"*> COBOL2PY UNRESOLVED COPYBOOK: {name}")
                continue
            if resolved in stack:
                chain = " -> ".join(path.name for path in stack + [resolved])
                record(f"COPYBOOK CYCLE: {chain}")
                output.append(f"*> COBOL2PY COPYBOOK CYCLE: {chain}")
                continue
            try:
                nested_source = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                record(f"COPYBOOK READ ERROR: {resolved}: {exc}")
                output.append(f"*> COBOL2PY UNRESOLVED COPYBOOK: {name}")
                continue
            # Apply only explicit pseudo-text pairs. Escaping the old text keeps
            # replacement contents literal rather than interpreting them as regex.
            for old_text, new_text in replacements:
                nested_source = re.sub(re.escape(old_text), lambda _: new_text, nested_source, flags=re.IGNORECASE)
            nested_roots = [resolved.parent] + [root for root in search_roots if root != resolved.parent]
            output.extend(expand(nested_source, nested_roots, stack + [resolved]))
        return output

    return "\n".join(expand(source, unique_roots, [])), unresolved


def parse_condition_names(lines: list[tuple[int, str]]) -> dict[str, tuple[str, list[tuple[str, Optional[str]]]]]:
    """Parse level-88 condition names into their parent field and allowed values."""
    declarations: list[tuple[int, str]] = []
    continuation = re.compile(
        r"^\s*(?:ASCENDING|DESCENDING|INDEXED|DEPENDING|PIC(?:TURE)?|VALUE(?:S)?|USAGE|SIGN|OCCURS|REDEFINES)\b",
        re.IGNORECASE,
    )
    for line_number, source_line in lines:
        if RE_VAR.match(source_line):
            declarations.append((line_number, source_line))
        elif declarations and continuation.match(source_line):
            prior_number, prior_text = declarations[-1]
            declarations[-1] = (prior_number, prior_text.rstrip() + " " + source_line.strip())

    literal_pattern = re.compile(
        r"""ALL\s+(?:"(?:[^"]|"")*"|'(?:[^']|'')*')|"(?:[^"]|"")*"|'(?:[^']|'')*'|[+-]?\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]*""",
        re.IGNORECASE,
    )
    result: dict[str, tuple[str, list[tuple[str, Optional[str]]]]] = {}
    parent_name: Optional[str] = None
    for _, declaration in declarations:
        match = RE_VAR.match(declaration)
        if not match:
            continue
        level = int(match.group(1))
        name = match.group(2).upper()
        rest = match.group(3).strip()
        if level != 88:
            parent_name = name
            continue
        if not parent_name:
            continue
        values_match = re.search(r"\bVALUES?\s+(?:ARE\s+|IS\s+)?(.+)$", rest, re.IGNORECASE)
        if not values_match:
            continue
        raw_values = [token.strip() for token in literal_pattern.findall(values_match.group(1))]
        # OR is a separator in level-88 VALUE lists, not a permitted value.
        # Treating it as data creates a bogus comparison against cobol_or.
        raw_values = [value for value in raw_values if value.upper() not in {"ALL", "OR"}]
        pairs: list[tuple[str, Optional[str]]] = []
        index = 0
        while index < len(raw_values):
            low = raw_values[index]
            if index + 2 < len(raw_values) and raw_values[index + 1].upper() in ("THRU", "THROUGH"):
                pairs.append((low, raw_values[index + 2]))
                index += 3
            else:
                pairs.append((low, None))
                index += 1
        if pairs:
            result[name] = (parent_name, pairs)
    return result


def parse_file_specs(lines: list[tuple[int, str]]) -> dict[str, dict[str, Optional[str]]]:
    """Parse the common SELECT/FD metadata needed by the Python file runtime."""
    control_lines: list[str] = []
    in_file_control = False
    for _line_number, text in lines:
        upper = text.upper()
        if "FILE-CONTROL" in upper:
            in_file_control = True
            continue
        if "DATA DIVISION" in upper:
            break
        if in_file_control:
            control_lines.append(text.strip())

    statements: list[str] = []
    current: list[str] = []
    for text in control_lines:
        if re.match(r"^SELECT\b", text, re.IGNORECASE):
            if current:
                statements.append(" ".join(current))
            current = [text]
        elif current:
            current.append(text)
        if current and text.rstrip().endswith("."):
            statements.append(" ".join(current))
            current = []
    if current:
        statements.append(" ".join(current))

    specs: dict[str, dict[str, Optional[str]]] = {}
    for statement in statements:
        selected = re.search(r"\bSELECT\s+(?:OPTIONAL\s+)?([A-Za-z0-9_-]+)", statement, re.IGNORECASE)
        if not selected:
            continue
        name = selected.group(1).upper()
        assigned = re.search(
            r"""\bASSIGN(?:\s+TO)?\s+(?:"((?:[^"]|"")*)"|'((?:[^']|'')*)'|([A-Za-z0-9_-]+))""",
            statement,
            re.IGNORECASE,
        )
        raw_path = next((value for value in assigned.groups() if value is not None), None) if assigned else None
        if raw_path is not None:
            quote = '"' if assigned.group(1) is not None else ("'" if assigned.group(2) is not None else "")
            if quote:
                raw_path = raw_path.replace(quote + quote, quote)
        organization = re.search(
            r"\bORGANIZATION\s+(?:IS\s+)?(LINE\s+SEQUENTIAL|SEQUENTIAL|INDEXED|RELATIVE)\b",
            statement,
            re.IGNORECASE,
        )
        status = re.search(r"\bFILE\s+STATUS\s+(?:IS\s+)?([A-Za-z0-9_-]+)", statement, re.IGNORECASE)
        specs[name] = {
            "assign": raw_path,
            "organization": re.sub(r"\s+", " ", organization.group(1).upper()) if organization else None,
            "status": status.group(1).upper() if status else None,
            "record": None,
        }
        if re.search(r"\bSELECT\s+OPTIONAL\b", statement, re.IGNORECASE):
            specs[name]["optional"] = True

    in_file_section = False
    current_file: Optional[str] = None
    for _line_number, text in lines:
        upper = text.upper().strip()
        if re.search(r"\bFILE\s+SECTION\b", upper):
            in_file_section = True
            current_file = None
            continue
        if re.search(r"\b[A-Z0-9-]+\s+SECTION\b", upper) and "FILE SECTION" not in upper:
            in_file_section = False
            current_file = None
        if not in_file_section:
            continue
        descriptor = re.match(r"^\s*FD\s+([A-Za-z0-9_-]+)\b", text, re.IGNORECASE)
        if descriptor:
            current_file = descriptor.group(1).upper()
            continue
        if current_file and current_file in specs:
            declaration = RE_VAR.match(text)
            if declaration and int(declaration.group(1)) == 1:
                specs[current_file]["record"] = declaration.group(2).upper()
                current_file = None
    return specs


def parse_cobol(
    source: str,
    source_format: str = "auto",
    copybook_paths: Optional[list[str | Path]] = None,
    source_path: Optional[str | Path] = None,
) -> Program:
    source, unresolved_copybooks = resolve_copybooks(
        source, copybook_paths=copybook_paths, source_path=source_path
    )
    lines = preprocess(source, source_format=source_format)
    prog = Program()
    prog.unresolved_copybooks = unresolved_copybooks
    prog.raw_lines = lines
    prog.file_specs = parse_file_specs(lines)

    idx_ident = idx_data = idx_proc = -1
    for i, (_, t) in enumerate(lines):
        if idx_ident < 0 and RE_IDENT.search(t):
            idx_ident = i
        elif idx_data < 0 and RE_DATA.search(t):
            idx_data = i
        elif idx_proc < 0 and RE_PROC.search(t):
            idx_proc = i

    for _, t in lines:
        m = RE_PROGRAM_ID.search(t)
        if m:
            prog.program_id = m.group(1).upper()
            break

    if idx_data >= 0:
        end_data = idx_proc if idx_proc > 0 else len(lines)
        # File records (FD/SD) are data items too: programs commonly MOVE,
        # compare, or reference these records even when file I/O is only
        # partially supported. Parse each supported DATA DIVISION section
        # independently so the hierarchy from FILE SECTION cannot leak into
        # WORKING-STORAGE or LINKAGE.
        section_header = re.compile(r"^\s*([A-Za-z0-9_-]+)\s+SECTION\b", re.IGNORECASE)
        supported_sections = {"FILE", "WORKING-STORAGE", "LOCAL-STORAGE", "LINKAGE", "SCREEN"}
        current_section: Optional[str] = None
        section_lines: list[tuple[int, str]] = []
        parsed_variables: list[CobolVar] = []
        parsed_conditions: dict[str, tuple[str, list[tuple[str, Optional[str]]]]] = {}

        def finish_data_section() -> None:
            if current_section not in supported_sections or not section_lines:
                return
            parsed_variables.extend(parse_variables(section_lines))
            parsed_conditions.update(parse_condition_names(section_lines))

        for line_number, text in lines[idx_data + 1:end_data]:
            header = section_header.match(text)
            if header:
                finish_data_section()
                current_section = header.group(1).upper()
                section_lines = []
            elif current_section in supported_sections:
                section_lines.append((line_number, text))
        finish_data_section()
        prog.variables = parsed_variables
        prog.condition_names = parsed_conditions

    if idx_proc >= 0:
        proc_lines = lines[idx_proc + 1:]
        prog.paragraphs, prog.paragraph_order = parse_procedure(proc_lines)

    # A few COBOL special registers are implicit and therefore have no
    # declaration in DATA DIVISION. Emit defaults only when the program
    # references one and no explicit data-name shadows it.
    declared_names = {variable.name.upper() for variable in prog.variables}
    source_text = "\n".join(text for _, text in lines)
    special_registers = {
        "DEBUG-LINE": "X(6)",
        "DEBUG-NAME": "X(30)",
        "DEBUG-CONTENTS": "X(10)",
        "LINE-COUNTER": "9(9)",
        "PAGE-COUNTER": "9(9)",
        "LINAGE-COUNTER": "9(9)",
        "RETURN-CODE": "S9(4)",
        "SORT-RETURN": "S9(4)",
    }
    for register_name, picture in special_registers.items():
        if (
            register_name not in declared_names
            and re.search(rf"\b{re.escape(register_name)}\b", source_text, re.IGNORECASE)
        ):
            prog.variables.append(CobolVar(level=77, name=register_name, pic=picture))
            declared_names.add(register_name)

    return prog


# ============================================================================
# 4. TRADUCCIÓN
# ============================================================================

PYTHON_BUILTINS_USED = frozenset({
    "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
    "format", "int", "input", "isinstance", "len", "list", "map", "max",
    "min", "object", "open", "print", "range", "repr", "round", "str",
    "sum", "type", "zip",
})


JAVA_RESERVED_WORDS = frozenset({
    "abstract", "assert", "boolean", "break", "byte", "case", "catch", "char",
    "class", "const", "continue", "default", "do", "double", "else", "enum",
    "extends", "final", "finally", "float", "for", "goto", "if", "implements",
    "import", "instanceof", "int", "interface", "long", "native", "new",
    "package", "private", "protected", "public", "return", "short", "static",
    "strictfp", "super", "switch", "synchronized", "this", "throw", "throws",
    "transient", "try", "void", "volatile", "while", "true", "false", "null",
    "_", "record", "sealed", "permits", "var", "yield",
})


def normalize_identifier(name: str) -> str:
    normalized = name.replace("-", "_").lower()
    # COBOL data-names may begin with digits; Python identifiers may not.
    if normalized and normalized[0].isdigit():
        normalized = "cobol_" + normalized
    if (
        keyword.iskeyword(normalized)
        or normalized in PYTHON_BUILTINS_USED
    ):
        return "cobol_" + normalized
    return normalized


def normalize_java_identifier(name: str) -> str:
    """Normalize a COBOL identifier for Java without leaking Java keywords into Python."""
    normalized = name.replace("-", "_").lower()
    if normalized and normalized[0].isdigit():
        normalized = "cobol_" + normalized
    if normalized in JAVA_RESERVED_WORDS:
        return "cobol_" + normalized
    return normalized


def normalize_java_name(name: str) -> str:
    normalized = re.sub(
        r"(?:[A-Za-z][A-Za-z0-9_-]*|[0-9]+[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*)",
        lambda match: normalize_java_identifier(match.group(0)),
        name,
    )
    def normalize_subscript(match: re.Match[str]) -> str:
        subscript = match.group(1)
        if subscript.isdigit():
            return f"[{int(subscript) - 1}]"
        return f"[{normalize_java_identifier(subscript)} - 1]"
    return re.sub(r"\(([A-Za-z0-9_-]+)\)", normalize_subscript, normalized)


def normalize_name(name: str) -> str:
    # Normalize identifiers for Python only. Java keywords are handled by
    # normalize_java_name so a Java-only keyword cannot rename Python data.
    normalized = re.sub(
        r"(?:[A-Za-z][A-Za-z0-9_-]*|[0-9]+[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*)",
        lambda match: normalize_identifier(match.group(0)),
        name,
    )

    # COBOL table subscripts are 1-based; Python lists are 0-based.
    def normalize_subscript(match: re.Match[str]) -> str:
        subscript = match.group(1)
        if subscript.isdigit():
            return f"[{int(subscript) - 1}]"
        return f"[{normalize_identifier(subscript)} - 1]"

    return re.sub(r"\(([A-Za-z0-9_-]+)\)", normalize_subscript, normalized)

def emit_assignment(target: str, value: str, variables: Optional[dict[str, CobolVar]] = None) -> str:
    """Route supported REDEFINES assignments through the shared storage buffer."""
    variable_map = variables or {}
    match = re.fullmatch(
        r"([A-Za-z0-9_-]+)(?:\s*\(([^()]*)\))?(?:\s+(?:OF|IN)\s+[A-Za-z0-9_-]+)?",
        target.strip(), re.IGNORECASE,
    )
    if match:
        field_name, subscript_text = match.groups()
        field_name = field_name.upper()
        overlay_fields, _ = build_overlay_layout(variable_map)
        if field_name in overlay_fields:
            if not subscript_text:
                return f"_cobol_set({field_name!r}, {value})"
            if ":" not in subscript_text:
                index_args = []
                for subscript in re.split(r"[,;]", subscript_text):
                    subscript = subscript.strip()
                    if subscript.isdigit():
                        index_args.append(str(int(subscript) - 1))
                    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", subscript):
                        index_value = normalize_data_reference(subscript, variable_map)
                        index_args.append(f"int({index_value}) - 1")
                    else:
                        index_args.append(f"({translate_expr(subscript, variable_map)}) - 1")
                raw_subscripts = re.split(r"[,;]", subscript_text)
                if len(raw_subscripts) == 1 and re.search(r"\s", subscript_text.strip()):
                    candidates = re.split(
                        r"(?<![+\-*/])\s+(?=[A-Za-z0-9][A-Za-z0-9_-]*(?:\s|$))",
                        subscript_text.strip(),
                    )
                    if len(candidates) > 1:
                        raw_subscripts = candidates
                index_args = []
                for subscript in raw_subscripts:
                    subscript = subscript.strip()
                    if subscript.isdigit():
                        index_args.append(str(int(subscript) - 1))
                    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", subscript):
                        index_value = normalize_data_reference(subscript, variable_map)
                        index_args.append(f"int({index_value}) - 1")
                    else:
                        index_args.append(f"({translate_expr(subscript, variable_map)}) - 1")
                return f"_cobol_set({field_name!r}, {value}, {', '.join(index_args)})"
    return f"{normalize_data_reference(target, variable_map)} = {value}"


def split_cobol_subscripts(text: str) -> list[str]:
    """Split COBOL subscripts, including mixed comma/space-separated forms.

    Some legacy sources mix explicit commas with adjacent subscript operands,
    e.g. (INDEX1 + 1, 1 INDEX3 - 1). Each comma-delimited segment must still
    be split into its own arithmetic subscript expressions.
    """
    def split_segment(segment: str) -> list[str]:
        tokens = re.findall(
            r"[A-Za-z][A-Za-z0-9_-]*|[+-]?\d+(?:\.\d+)?|[()+*/-]",
            segment.strip(),
        )
        if not tokens:
            return []
        parts: list[list[str]] = [[tokens[0]]]
        operators = {"+", "-", "*", "/"}
        for token in tokens[1:]:
            current = parts[-1]
            if token in operators or current[-1] in operators or token == "(" or current[-1] == "(":
                current.append(token)
            else:
                parts.append([token])
        return [" ".join(part).strip() for part in parts]

    comma_segments = [part.strip() for part in re.split(r"[,;]", text) if part.strip()]
    return [
        subscript
        for segment in comma_segments
        for subscript in split_segment(segment)
    ]


def normalize_data_reference(
    name: str,
    variables: Optional[dict[str, CobolVar]] = None,
    _seen: Optional[set[str]] = None,
) -> str:
    """Map a COBOL data-name (including OF/IN qualification) into nested dicts."""
    text = name.strip()
    # A COBOL qualified reference can name several enclosing records, e.g.
    # FIELD OF GROUP OF RECORD. The nearest qualifier determines the field
    # path when names are unique in the simplified symbol table; discard only
    # the redundant outer qualifiers before applying the normal resolver.
    qualified_chain = re.fullmatch(
        r"([A-Za-z0-9_-]+(?:\s*\([^()]*\))?)\s+(?:OF|IN)\s+"
        r"([A-Za-z0-9_-]+(?:\s*\([^()]*\))?)"
        r"(?:\s+(?:OF|IN)\s+[A-Za-z0-9_-]+(?:\s*\([^()]*\))?)+",
        text,
        re.IGNORECASE,
    )
    qualified_parts = (
        re.split(r"\s+(?:OF|IN)\s+", text, flags=re.IGNORECASE)
        if qualified_chain else None
    )
    has_indexed_qualifier = bool(
        qualified_parts
        and any(re.search(r"\([^()]*\)", part) for part in qualified_parts[1:])
    )
    if qualified_chain and not has_indexed_qualifier:
        text = f"{qualified_chain.group(1)} OF {qualified_chain.group(2)}"
    elif has_indexed_qualifier:
        # Keep all containing groups: each OCCURS qualifier owns its own index.
        text = f"{qualified_chain.group(1)} OF {qualified_chain.group(2)}"
    seen = set() if _seen is None else _seen
    reference_key = text.upper()
    if reference_key in seen:
        return normalize_name(text)
    seen.add(reference_key)
    match = re.fullmatch(
        r"([A-Za-z0-9_-]+)(?:\s*\(((?:[^()]|\((?:[^()]*)\))*)\))?(?:\s+(?:OF|IN)\s+([A-Za-z0-9_-]+)(?:\s*\(((?:[^()]|\((?:[^()]*)\))*)\))?)?",
        text,
        re.IGNORECASE,
    )
    if not match:
        # Some legacy statement paths pass a whole relation to the data-reference
        # normalizer. Do not normalize the COBOL relation word IS as the Python
        # keyword "is" (which becomes cobol_is); hand such expressions to the
        # condition translator instead. Keep data-description clauses untouched.
        has_relation_is = bool(
            re.search(r"(?<![A-Za-z0-9_-])IS(?![A-Za-z0-9_-])", text, re.IGNORECASE)
        )
        is_data_clause = bool(
            re.match(r"^\s*(?:PIC(?:TURE)?|VALUE)\b", text, re.IGNORECASE)
        )
        if has_relation_is and not is_data_clause:
            return translate_condition(text, variables)
        return normalize_name(text)
    field_name, subscript_text, qualifier, qualifier_subscript = match.groups()
    subscripts = split_cobol_subscripts(subscript_text) if subscript_text else []
    variable_map = variables or {}
    overlay_fields, _overlay_buffers = build_overlay_layout(variable_map)
    if not subscripts and field_name.upper() in overlay_fields:
        return f"_cobol_get({field_name.upper()!r})"

    def index_expression(subscript: str) -> str:
        if subscript.isdigit():
            return str(int(subscript) - 1)
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", subscript):
            # A subscript is a COBOL data reference too: it may be nested in a
            # group (e.g. S1 under GRP-SUB), so resolve its storage path before
            # coercing it to an integer for Python's zero-based indexing.
            index_value = normalize_data_reference(subscript, variable_map)
            return f"int({index_value}) - 1"
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*\s*[+*/-]\s*[A-Za-z0-9_-]+(?:\s*[+*/-]\s*[A-Za-z0-9_-]+)*", subscript):
            return f"{translate_expr(subscript, variable_map)} - 1"
        return f"({translate_expr(subscript, variable_map)}) - 1" if re.search(r"[+*/-]", subscript) else f"{normalize_name(subscript)} - 1"

    if (
        field_name.upper() in overlay_fields
        and subscript_text
        and ":" not in subscript_text
    ):
        indices = ", ".join(index_expression(part) for part in subscripts)
        return f"_cobol_get({field_name.upper()!r}, {indices})"

    if qualified_chain and qualified_parts:
        # Preserve every explicit qualifier, not only the nearest one. The
        # name-keyed compatibility map can collapse duplicate data-names, so
        # the source's full qualification is the reliable path disambiguator.
        part_matches = [
            re.fullmatch(r"([A-Za-z0-9_-]+)(?:\s*\(([^()]*)\))?", part.strip())
            for part in qualified_parts
        ]
        if all(part_matches):
            # Some legacy sources place the table subscript after an enclosing
            # qualifier even though the OCCURS item is the qualified field
            # (for example, ITEM OF RECORD(1), where RECORD is not a table).
            # If the indexed qualifier has no OCCURS declaration, attach its
            # index to the nearest preceding OCCURS item instead of indexing a
            # dictionary with an integer and raising KeyError.
            part_matches = [list(match.groups()) for match in part_matches]
            for indexed_pos in range(len(part_matches) - 1, 0, -1):
                indexed_name, indexed_subscript = part_matches[indexed_pos]
                indexed_variable = variable_map.get(indexed_name.upper())
                if indexed_subscript is None or (indexed_variable and indexed_variable.is_array):
                    continue
                for candidate_pos in range(indexed_pos - 1, -1, -1):
                    candidate_name, candidate_subscript = part_matches[candidate_pos]
                    candidate_variable = variable_map.get(candidate_name.upper())
                    if candidate_subscript is None and candidate_variable and candidate_variable.is_array:
                        part_matches[candidate_pos][1] = indexed_subscript
                        part_matches[indexed_pos][1] = None
                        break
            root_name, root_subscript = part_matches[-1]
            root_reference = root_name + (f"({root_subscript})" if root_subscript is not None else "")
            expression = normalize_data_reference(root_reference, variable_map, seen)
            # Build the storage path from the outermost group toward the field.
            for child_name, child_subscript_text in reversed(part_matches[:-1]):
                expression += f"[{normalize_name(child_name)!r}]"
                if child_subscript_text:
                    child_subscripts = split_cobol_subscripts(child_subscript_text)
                    for child_subscript in child_subscripts:
                        expression += f"[{index_expression(child_subscript)}]"
            return expression

    variable = variable_map.get(field_name.upper())
    # In legacy COBOL85 sources the subscript can follow a non-table
    # qualifier (RECORD2 OF TABLE1 (1)) even though RECORD2 is the OCCURS item.
    # Move that subscript to the qualified array field; otherwise the emitted
    # access indexes the containing group dict and raises KeyError: 0.
    qualifier_variable = variable_map.get(qualifier.upper()) if qualifier else None
    if (
        qualifier and qualifier_subscript and variable is not None and variable.is_array
        and qualifier_variable is not None and not qualifier_variable.is_array
    ):
        subscripts = [qualifier_subscript] + subscripts
        subscript_text = qualifier_subscript
        qualifier_subscript = None
    if qualifier:
        parent_reference = qualifier + (f"({qualifier_subscript})" if qualifier_subscript else "")
        parent_expr = normalize_data_reference(parent_reference, variable_map, seen)
        parent_variable = variable_map.get(qualifier.upper())
        if qualifier_subscript:
            # A table subscript may qualify the parent item (CHILD OF TABLE(1)).
            # Resolve that parent row before selecting the child field.
            expr = f"{parent_expr}[{normalize_name(field_name)!r}]"
            for subscript in subscripts:
                expr += f"[{index_expression(subscript)}]"
            return expr
        if parent_variable is not None and parent_variable.is_array and parent_variable.is_group and subscripts:
            expr = f"{parent_expr}[{index_expression(subscripts[0])}][{normalize_name(field_name)!r}]"
            for subscript in subscripts[1:]:
                expr += f"[{index_expression(subscript)}]"
            return expr
        expr = f"{parent_expr}[{normalize_name(field_name)!r}]"
    elif variable is not None and variable.parent_name:
        # A subscript on an elementary item also subscripts any enclosing
        # OCCURS group in its data hierarchy (COBOL 1-based table semantics).
        # Apply those indices to the actual table node, not to the final string
        # or numeric leaf; otherwise generated code indexes a list by field name.
        if subscript_text and ":" not in subscript_text:
            ancestry: list[CobolVar] = [variable]
            parent_name = variable.parent_name
            while parent_name:
                parent = variable_map.get(parent_name.upper())
                if parent is None:
                    break
                ancestry.append(parent)
                parent_name = parent.parent_name
            root_to_leaf = list(reversed(ancestry))
            array_positions = [i for i, item in enumerate(root_to_leaf) if item.is_array]
            has_array_ancestor = any(
                item.is_array for item in ancestry[1:]
            )
            if has_array_ancestor and array_positions:
                root_array_pos = array_positions[0]
                root_array = root_to_leaf[root_array_pos]
                expr = normalize_data_reference(root_array.name, variable_map, seen)
                subscript_index = 0
                if subscripts:
                    expr += f"[{index_expression(subscripts[subscript_index])}]"
                    subscript_index += 1
                for child in root_to_leaf[root_array_pos + 1:]:
                    expr += f"[{normalize_name(child.name)!r}]"
                    if child.is_array and subscript_index < len(subscripts):
                        expr += f"[{index_expression(subscripts[subscript_index])}]"
                        subscript_index += 1
                while subscript_index < len(subscripts):
                    expr += f"[{index_expression(subscripts[subscript_index])}]"
                    subscript_index += 1
                return expr
        parent_expr = normalize_data_reference(variable.parent_name, variable_map, seen)
        parent_variable = variable_map.get(variable.parent_name.upper())
        if parent_variable is not None and parent_variable.is_array and parent_variable.is_group and subscripts:
            expr = f"{parent_expr}[{index_expression(subscripts[0])}][{normalize_name(field_name)!r}]"
            for subscript in subscripts[1:]:
                expr += f"[{index_expression(subscript)}]"
            return expr
        expr = f"{parent_expr}[{normalize_name(field_name)!r}]"
    else:
        expr = normalize_name(field_name)
    if subscript_text and ":" in subscript_text:
        start_text, length_text = (part.strip() for part in subscript_text.split(":", 1))
        start_expr = index_expression(start_text)
        length_expr = normalize_cobol_number(length_text) if re.fullmatch(r"\d+(?:\.\d+)?", length_text) else normalize_name(length_text)
        return f"{expr}[{start_expr}:({start_expr}) + ({length_expr})]"
    for subscript in subscripts:
        expr += f"[{index_expression(subscript)}]"
    return expr


def decode_cobol_all_literal(token: str) -> Optional[str]:
    """Decode ALL followed by a COBOL literal or figurative constant."""
    text = token.strip()
    match = re.fullmatch(
        r"""ALL\s+("(?:[^"]|"")*"|'(?:[^']|'')*')""",
        text,
        re.IGNORECASE,
    )
    if match:
        return decode_cobol_quoted_literal(match.group(1))

    figurative = re.fullmatch(
        r"ALL\s+(QUOTE|QUOTES|SPACE|SPACES|ZERO|ZEROS|ZEROES|LOW-VALUE|LOW-VALUES|HIGH-VALUE|HIGH-VALUES)",
        text,
        re.IGNORECASE,
    )
    if not figurative:
        return None
    value = figurative.group(1).upper()
    if value in ("QUOTE", "QUOTES"):
        return '"'
    if value in ("SPACE", "SPACES"):
        return " "
    if value in ("LOW-VALUE", "LOW-VALUES"):
        return chr(0)
    if value in ("HIGH-VALUE", "HIGH-VALUES"):
        return chr(255)
    return "0"

def decode_cobol_quoted_literal(token: str) -> Optional[str]:
    """Decode a complete COBOL quoted literal, including doubled quote escapes."""
    text = token.strip()
    if len(text) < 2 or text[0] not in ("'", '"') or text[-1] != text[0]:
        return None
    quote = text[0]
    inner = text[1:-1]
    # A matching quote inside a COBOL literal is represented by two copies.
    return inner.replace(quote + quote, quote)


def normalize_cobol_number(token: str) -> str:
    """Normalize COBOL numeric literals to valid Python numeric syntax.

    COBOL source commonly zero-pads integer constants (for example 0007).
    Python rejects those as decimal integer literals, so preserve their numeric
    value while removing redundant leading zeros from the integer part.
    """
    text = token.strip()
    match = re.fullmatch(r"([+-]?)(\d+)(\.\d+)?", text)
    if not match:
        return text
    sign, integer_part, fractional_part = match.groups()
    normalized_integer = str(int(integer_part))
    return f"{sign}{normalized_integer}{fractional_part or ''}"


def translate_literal(
    token: str,
    variables: Optional[dict[str, CobolVar]] = None,
) -> str:
    t = token.strip()
    if not t:
        return '""'
    all_literal = decode_cobol_all_literal(t)
    if all_literal is not None:
        return repr(all_literal)
    hex_literal = re.fullmatch(r"""[Xx](?:'([0-9A-Fa-f]+)'|"([0-9A-Fa-f]+)")""", t)
    if hex_literal:
        digits = hex_literal.group(1) or hex_literal.group(2)
        if len(digits) % 2:
            digits = "0" + digits
        return json.dumps(bytes.fromhex(digits).decode("latin-1"), ensure_ascii=False)
    quoted = decode_cobol_quoted_literal(t)
    if quoted is not None:
        return json.dumps(quoted, ensure_ascii=False)
    parenthesized_number = re.fullmatch(r"\(\s*([+-]?\d+(?:\.\d+)?)\s*\)", t)
    if parenthesized_number:
        return f"({normalize_cobol_number(parenthesized_number.group(1))})"
    if RE_DECIMAL_LITERAL.fullmatch(t):
        return normalize_cobol_number(t)
    if t.upper() in ("SPACES", "SPACE"):
        return json.dumps(" ")
    if t.upper() in ("ZEROS", "ZERO", "ZEROES", "ZEROES"):
        return "0"
    if t.upper() in ("LOW-VALUE", "LOW-VALUES"):
        return repr(chr(0))
    if t.upper() in ("HIGH-VALUE", "HIGH-VALUES"):
        return repr(chr(255))
    if t.upper() == "TRUE":
        return "True"
    if t.upper() == "FALSE":
        return "False"
    if re.fullmatch(r"FUNCTION\s+CURRENT-DATE", t, re.IGNORECASE):
        return "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + f'{_dt.microsecond // 10000:02d}' + _dt.strftime('%z'))(__import__('datetime').datetime.now().astimezone())"
    if re.fullmatch(r"FUNCTION\s+WHEN-COMPILED", t, re.IGNORECASE):
        # DISPLAY operands go through translate_literal directly, not always
        # translate_expr, so handle this alphanumeric intrinsic here too.
        return "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + f'{_dt.microsecond // 10000:02d}')(__import__('datetime').datetime.now())"
    if re.match(r"FUNCTION\s+[A-Z][A-Z0-9-]*\s*(?:\(|\[)", t, re.IGNORECASE) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*\s*\([^()]*:[^()]*\)", t):
        return translate_expr(t, variables)
    if t.upper() in ("QUOTE", "QUOTES"):
        return repr('"')
    return normalize_data_reference(t, variables)


def translate_expr(
    expr: str,
    variables: Optional[dict[str, CobolVar]] = None,
) -> str:
    expr = expr.strip()
    # Protect sliced alphanumeric date intrinsics before the generic reference-
    # modification matcher mistakes CURRENT-DATE(1:16) for a data-name slice.
    # These functions return strings; COBOL's (start:length) is 1-based.
    sliced_date_intrinsics: dict[str, str] = {}

    def protect_sliced_date_intrinsic(match: re.Match[str]) -> str:
        intrinsic, start_text, length_text = match.groups()
        date_expression = (
            "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + "
            "f'{_dt.microsecond // 10000:02d}' + _dt.strftime('%z'))"
            "(__import__('datetime').datetime.now().astimezone())"
            if intrinsic.upper() == "CURRENT-DATE"
            else "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + "
            "f'{_dt.microsecond // 10000:02d}')(__import__('datetime').datetime.now())"
        )
        start_index = int(start_text) - 1
        end_index = start_index + int(length_text)
        token = f"ZZCOBOLDATEINTRINSIC{len(sliced_date_intrinsics)}ZZ"
        sliced_date_intrinsics[token.lower()] = f"({date_expression})[{start_index}:{end_index}]"
        return token

    expr = re.sub(
        r"\bFUNCTION\s+(CURRENT-DATE|WHEN-COMPILED)\s*\(\s*(\d+)\s*:\s*(\d+)\s*\)",
        protect_sliced_date_intrinsic,
        expr,
        flags=re.IGNORECASE,
    )


    # Resolve a whole qualified identifier before the expression tokenizer sees
    # OF/IN as independent words (which would otherwise become invalid Python).
    if re.fullmatch(
        r"[A-Za-z0-9_-]+(?:\s*\([^()]*\))?(?:\s+(?:OF|IN)\s+[A-Za-z0-9_-]+(?:\s*\([^()]*\))?)+",
        expr,
        re.IGNORECASE,
    ):
        return normalize_data_reference(expr, variables)

    # COBOL figurative constants must be recognized before hyphenated words
    # are tokenized as subtraction operators. Rewrite only outside quoted text.
    def replace_figurative_constants(chunk: str) -> str:
        def replacement(match: re.Match[str]) -> str:
            token = match.group(0).upper()
            if token.startswith("LOW-VALUE"):
                return "ZZCOBOLFIGLOWVALUEZZ"
            if token.startswith("HIGH-VALUE"):
                return "ZZCOBOLFIGHIGHVALUEZZ"
            if token.startswith("SPACE"):
                return "ZZCOBOLFIGSPACEZZ"
            return "ZZCOBOLFIGZEROZZ"

        return re.sub(
            r"\b(?:LOW-VALUES?|HIGH-VALUES?|SPACES?|ZERO(?:S|ES)?)\b(?!-[A-Za-z0-9])",
            replacement,
            chunk,
            flags=re.IGNORECASE,
        )

    # ALL literal is a COBOL figurative literal (ALL "A", ALL SPACE, etc.),
    # not a data-name followed by a string. Scan outside existing literals so
    # the quoted operand can be consumed together with its ALL prefix.
    def replace_all_literals(chunk: str) -> str:
        out: list[str] = []
        i = 0
        prefix = re.compile(r"\bALL\s+", re.IGNORECASE)
        keyword = re.compile(
            r"(?:QUOTE|QUOTES|SPACE|SPACES|ZERO|ZEROS|ZEROES|"
            r"LOW-VALUE|LOW-VALUES|HIGH-VALUE|HIGH-VALUES)\b",
            re.IGNORECASE,
        )
        while i < len(chunk):
            char = chunk[i]
            if char in ("'", '"'):
                quote = char
                start_literal = i
                i += 1
                while i < len(chunk):
                    if chunk[i] == quote:
                        if i + 1 < len(chunk) and chunk[i + 1] == quote:
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                out.append(chunk[start_literal:i])
                continue
            match = prefix.match(chunk, i)
            if match:
                operand_start = match.end()
                if operand_start < len(chunk) and chunk[operand_start] in ("'", '"'):
                    quote = chunk[operand_start]
                    j = operand_start + 1
                    while j < len(chunk):
                        if chunk[j] == quote:
                            if j + 1 < len(chunk) and chunk[j + 1] == quote:
                                j += 2
                                continue
                            j += 1
                            break
                        j += 1
                    token = chunk[i:j]
                    value = decode_cobol_all_literal(token)
                    if value is not None:
                        out.append(repr(value))
                        i = j
                        continue
                else:
                    operand = keyword.match(chunk, operand_start)
                    if operand:
                        token = chunk[i:operand.end()]
                        value = decode_cobol_all_literal(token)
                        if value is not None:
                            out.append(repr(value))
                            i = operand.end()
                            continue
            out.append(char)
            i += 1
        return "".join(out)

    expr = replace_all_literals(expr)

    expr = rewrite_outside_literals(expr, replace_figurative_constants)

    # ORD-MIN / ORD-MAX return the 1-based position of the first minimum /
    # maximum argument. Rewrite before generic COBOL subscripts turn calls
    # into chained brackets and lose argument separators.
    def translate_ordinal_intrinsic(match: re.Match[str]) -> str:
        operation, raw_arguments = match.groups()
        arguments = split_cobol_items(raw_arguments)
        if len(arguments) < 2:
            return match.group(0)
        translated_arguments = ", ".join(translate_expr(item, variables) for item in arguments)
        reducer = "min" if operation.upper() == "MIN" else "max"
        # The expression tokenizer treats ordinary names as COBOL data names.
        # Hide the Python keyword until tokenization finishes, then restore it.
        return f"(ZZCOBOLGENERATEDLAMBDAZZ *_values: _values.index({reducer}(_values)) + 1)({translated_arguments})"

    expr = re.sub(
        r"\b(?:FUNCTION\s+)?ORD-(MIN|MAX)\s*\(((?:[^()]|\([^()]*\))*)\)",
        translate_ordinal_intrinsic,
        expr,
        flags=re.IGNORECASE,
    )

    # Rewrite qualified data-names first; protect the generated Python expression
    # from being tokenized again as COBOL (which can corrupt generated int(...) calls).
    qualified_reference_replacements: dict[str, str] = {}

    def protect_qualified_reference(match: re.Match[str]) -> str:
        token = f"ZZCOBOLQUALIFIEDREFERENCE{len(qualified_reference_replacements)}ZZ"
        qualified_reference_replacements[token.lower()] = normalize_data_reference(match.group(0), variables)
        return token

    expr = re.sub(
        r"\b[A-Za-z][A-Za-z0-9_-]*(?:\s*\((?:[^()]|\([^()]*\))*\))?(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*(?:\s*\((?:[^()]|\([^()]*\))*\))?)+",
        protect_qualified_reference,
        expr,
        flags=re.IGNORECASE,
    )
    intrinsic_names = {"NUMVAL", "NUMVAL-C", "LOWER-CASE", "UPPER-CASE", "TRIM", "LENGTH", "ABS", "ACOS", "ASIN", "ATAN", "COS", "EXP", "LOG", "LOG10", "SIN", "SQRT", "TAN", "MIN", "MAX", "MEAN", "MEDIAN", "MIDRANGE", "RANGE", "SUM", "VARIANCE", "STANDARD-DEVIATION", "COBOL-MIN", "COBOL-MAX", "PRESENT-VALUE", "ANNUITY", "TEST-NUMVAL", "INTEGER", "INTEGER-PART", "ORD", "CHAR", "MOD", "REM", "CONCATENATE", "RANDOM", "REVERSE", "FACTORIAL", "STORED-CHAR-LENGTH", "DATE-OF-INTEGER", "INTEGER-OF-DATE", "DAY-OF-INTEGER", "INTEGER-OF-DAY", "SECONDS-PAST-MIDNIGHT", "WHEN-COMPILED", "EXP10"}
    # COBOL reference modification uses 1-based (start:length) positions.
    # Convert the start to a zero-based Python offset and retain the requested
    # character count as the slice end.
    def translate_reference_modification(match: re.Match[str]) -> str:
        base, start, length = match.groups()
        base_expr = normalize_data_reference(base, variables)
        start = start.strip()
        if start.isdigit():
            start_index = str(int(start) - 1)
        elif re.search(r"[+*/]|\s-\s", start):
            start_index = f"({translate_expr(start, variables)}) - 1"
        else:
            start_index = f"{normalize_data_reference(start, variables)} - 1"
        if not length or not length.strip():
            return f"{base_expr}[{start_index}:]"
        length = length.strip()
        length_expr = str(int(length)) if length.isdigit() else normalize_data_reference(length, variables)
        return f"{base_expr}[{start_index}:({start_index}) + ({length_expr})]"

    expr = re.sub(
        r"\b([A-Za-z][A-Za-z0-9_-]*)\s*\(\s*([^():]+)\s*:\s*([^()]*)\)",
        translate_reference_modification,
        expr,
    )
    expr = re.sub(
        r"\b([A-Za-z][A-Za-z0-9_-]*)\s*\(([A-Za-z0-9_,;+*/\s-]+)\)",
        lambda match: match.group(0) if match.group(1).upper() in intrinsic_names
        else normalize_data_reference(match.group(0), variables),
        expr,
    )
    token_pattern = r"""([Xx](?:'[0-9A-Fa-f]+'|"[0-9A-Fa-f]+")|"(?:[^"]|"")*"|'(?:[^']|'')*'|\d+[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*|[A-Za-z][A-Za-z0-9_-]*|\d+(?:\.\d+)?|<=|>=|<>|==|!=|[()+*/=<>&\[\]-]|\s+|.)"""
    tokens = re.findall(token_pattern, expr)
    out = []
    for tok in tokens:
        if re.fullmatch(r"""[Xx](?:'[0-9A-Fa-f]+'|"[0-9A-Fa-f]+")""", tok):
            out.append(translate_literal(tok, variables))
        elif tok.startswith(('"', "'")):
            out.append(translate_literal(tok, variables))
        elif tok.lower() in ("and", "or", "not"):
            out.append(tok.lower())
        elif tok.lower() == "is":
            # IS is a COBOL relation word; if a caller reaches expression
            # translation before condition normalization, preserve its equality
            # meaning instead of emitting the Python identifier cobol_is.
            out.append("==")
        elif tok.upper() in ("TRUE", "FALSE"):
            out.append("True" if tok.upper() == "TRUE" else "False")
        elif tok.upper() in intrinsic_names:
            out.append(tok.lower().replace("-", "_"))
        elif re.fullmatch(r"(?:[A-Za-z][A-Za-z0-9_-]*|\d+[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*)", tok):
            out.append(normalize_data_reference(tok, variables))
        elif re.fullmatch(r"\d+(?:\.\d+)?", tok):
            out.append(normalize_cobol_number(tok))
        else:
            out.append(tok)
    translated = "".join(out).strip()
    translated = translated.replace("zzcobolgeneratedlambdazz", "lambda")
    # The expression tokenizer normally renames Python built-ins that could
    # collide with COBOL data-names. A generated integer-coercion call is
    # unambiguous by its following parenthesis, whether it is used in a normal
    # list subscript or passed as an index to the shared REDEFINES buffer.
    # A COBOL data item named INT remains a bare identifier and is untouched.
    translated = re.sub(r"\bcobol_int(?=\()", "int", translated)

    # Resolve figurative-constant markers after tokenization so the generated
    # Python literal is not misread as a COBOL quoted literal a second time.
    translated = translated.replace("zzcobolfiglowvaluezz", repr(chr(0)))
    translated = translated.replace("zzcobolfighighvaluezz", repr(chr(255)))
    translated = translated.replace("zzcobolfigspacezz", repr(" "))
    translated = translated.replace("zzcobolfigzerozz", "0")

    # COBOL intrinsic functions are tokenized above as ordinary names and
    # subscripts (e.g. FUNCTION NUMVAL(X) -> function numval[x]). Rewrite them
    # after identifier normalization so Python built-ins aren't renamed as
    # COBOL data-names.
    translated = re.sub(
        r"\bfunction\s+current_date\b",
        "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + f'{_dt.microsecond // 10000:02d}' + _dt.strftime('%z'))(__import__('datetime').datetime.now().astimezone())",
        translated,
        flags=re.IGNORECASE,
    )
    # WHEN-COMPILED is an alphanumeric intrinsic with a 16-character
    # compile timestamp. Runtime time is the closest deterministic approximation
    # available to this standalone translator.
    translated = re.sub(
        r"\bfunction\s+when_compiled\b",
        "(lambda _dt: _dt.strftime('%Y%m%d%H%M%S') + f'{_dt.microsecond // 10000:02d}')(__import__('datetime').datetime.now())",
        translated,
        flags=re.IGNORECASE,
    )
    def intrinsic_argument(match: re.Match[str]) -> str:
        return match.group(1) if match.group(1) is not None else match.group(2)

    def intrinsic_argument_list(match: re.Match[str]) -> str:
        """Normalize COBOL intrinsic argument lists that omit separating commas."""
        arguments = intrinsic_argument(match).strip()
        quote: Optional[str] = None
        depth = 0
        parts: list[str] = []
        start = 0
        i = 0
        has_comma = False
        while i < len(arguments):
            char = arguments[i]
            if quote is not None:
                if char == quote:
                    if i + 1 < len(arguments) and arguments[i + 1] == quote:
                        i += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            elif char == "," and depth == 0:
                has_comma = True
            elif char.isspace() and depth == 0:
                end = i
                next_index = i
                while next_index < len(arguments) and arguments[next_index].isspace():
                    next_index += 1
                if next_index < len(arguments) and end > start:
                    previous = arguments[end - 1]
                    following = arguments[next_index]
                    left_word = arguments[start:end].split()[-1].upper()
                    right_match = re.match(r"[A-Za-z][A-Za-z0-9_-]*", arguments[next_index:])
                    right_word = right_match.group(0).upper() if right_match else ""
                    operator_chars = "+-*/=<>,"
                    if (
                        previous not in operator_chars + "([{"
                        and following not in operator_chars + ")]}"
                        and left_word not in {"OF", "IN"}
                        and right_word not in {"OF", "IN"}
                        and (previous.isalnum() or previous in "_)]'\"")
                        and (following.isalnum() or following in "_(['\"")
                    ):
                        parts.append(arguments[start:end].strip())
                        start = next_index
                        i = next_index
                        continue
            i += 1
        if has_comma:
            return arguments
        parts.append(arguments[start:].strip())
        return ", ".join(part for part in parts if part)

    # Small standard intrinsics whose syntax differs from Python.
    translated = re.sub(
        r"\bfunction\s+random\s*(?:\(([^()]*)\))?",
        lambda match: (
            "__import__('random').random()"
            if match.group(1) is None
            else "(lambda _seed: (__import__('random').seed(int(_seed)), __import__('random').random())[1])("
                 + match.group(1) + ")"
        ),
        translated,
        flags=re.IGNORECASE,
    )
    def translate_binary_intrinsic(match: re.Match[str], operation: str) -> str:
        # COBOL permits both comma-separated and space-separated arguments:
        # FUNCTION MOD(I, 2) and FUNCTION MOD(I 2) are equivalent.
        arguments = intrinsic_argument_list(match)
        parts = [part.strip() for part in arguments.split(",")]
        if len(parts) != 2 or not all(parts):
            return match.group(0)
        left, right = parts
        if operation == "mod":
            return f"({left} % ({right}))"
        return f"(lambda _a, _b: _a - int(_a / _b) * _b)({left}, {right})"

    binary_intrinsic_pattern = (
        r"\b(?:function\s+)?(?:rem|mod)\s*"
        r"(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))"
    )
    translated = re.sub(
        binary_intrinsic_pattern,
        lambda match: translate_binary_intrinsic(
            match, "rem" if re.match(r"\s*(?:function\s+)?rem\b", match.group(0), re.IGNORECASE) else "mod"
        ),
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?concatenate\s*\(((?:[^()]|\((?:[^()]*)\))*)\)",
        lambda match: "''.join(str(_item) for _item in [" + intrinsic_argument(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )

    # FUNCTION is a COBOL introducer, not a Python identifier. Remove it
    # before rewriting nested intrinsic calls so an outer function match
    # cannot hide an inner "FUNCTION ASIN(...)" or similar call.
    intrinsic_call_names = (
        r"NUMVAL(?:_C)?|LOWER_CASE|UPPER_CASE|TRIM|LENGTH|ABS|ACOS|ASIN|ATAN|"
        r"COS|EXP|LOG|LOG10|SIN|SQRT|TAN|MIN|MAX|MEAN|MEDIAN|MIDRANGE|RANGE|SUM|VARIANCE|STANDARD_DEVIATION|COBOL_MIN|COBOL_MAX|"
        r"PRESENT_VALUE|ANNUITY|TEST_NUMVAL|INTEGER_PART|INTEGER|ORD|CHAR|MOD|REM|CONCATENATE|RANDOM|REVERSE|FACTORIAL|STORED_CHAR_LENGTH|"
        r"DATE_OF_INTEGER|INTEGER_OF_DATE|DAY_OF_INTEGER|INTEGER_OF_DAY|SECONDS_PAST_MIDNIGHT|EXP10"
    )
    translated = re.sub(
        rf"\bfunction\s+(?=(?:{intrinsic_call_names})\s*(?:\[|\())",
        "",
        translated,
        flags=re.IGNORECASE,
    )

    # Map common numeric COBOL intrinsics to Python's math module. Using
    # __import__ keeps generated programs self-contained without new imports.
    math_intrinsics = {
        "abs": "fabs", "acos": "acos", "asin": "asin", "atan": "atan",
        "cos": "cos", "exp": "exp", "log": "log", "log10": "log10",
        "sin": "sin", "sqrt": "sqrt", "tan": "tan",
    }
    for _intrinsic_pass in range(4):
        for cobol_name, python_name in math_intrinsics.items():
            translated = re.sub(
                rf"(?<!\.)\b(?:function\s+)?{cobol_name}\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
                lambda match, name=python_name: f"__import__('math').{name}({intrinsic_argument(match)})",
                translated,
                flags=re.IGNORECASE,
            )
    translated = re.sub(
        r"\b(?:function\s+)?exp10\s*(?:\[([^\]]*)\]|\(((?:[^()]|\([^()]*\))*)\))",
        lambda match: f"(10 ** ({intrinsic_argument(match)}))",
        translated,
        flags=re.IGNORECASE,
    )
    for cobol_name, python_name in (("min", "min"), ("max", "max"), ("cobol_min", "min"), ("cobol_max", "max")):
        translated = re.sub(
            rf"\b(?:function\s+)?{cobol_name}\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
            lambda match, name=python_name: f"{name}({intrinsic_argument_list(match)})",
            translated,
            flags=re.IGNORECASE,
        )
    translated = re.sub(
        r"\b(?:function\s+)?annuity\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: (
            "(lambda _rate, _periods: (1.0 / float(_periods) if float(_rate) == 0 "
            "else float(_rate) / (1.0 - (1.0 + float(_rate)) ** (-float(_periods)))))("
            + intrinsic_argument(match) + ")"
        ),
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?present_value\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda _rate, *_payments: sum((_payment / ((1 + _rate) ** _period)) for _period, _payment in enumerate(_payments, 1)))(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?integer_part\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "int(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?integer\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('math').floor(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?ord\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(ord(" + intrinsic_argument(match) + ") + 1)",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?char\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "chr(int(" + intrinsic_argument(match) + ") - 1)",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?mean\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('statistics').mean([" + intrinsic_argument_list(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?median\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('statistics').median([" + intrinsic_argument_list(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?midrange\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda *_values: (max(_values) + min(_values)) / 2)(" + intrinsic_argument_list(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?range\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda *_values: max(_values) - min(_values))(" + intrinsic_argument_list(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?sum\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "sum([" + intrinsic_argument_list(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?variance\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('statistics').pvariance([" + intrinsic_argument_list(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?standard_deviation\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('statistics').pstdev([" + intrinsic_argument_list(match) + "])",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?reverse\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "str(" + intrinsic_argument(match) + ")[::-1]",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?factorial\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "__import__('math').factorial(int(" + intrinsic_argument(match) + "))",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?stored_char_length\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "len(str(" + intrinsic_argument(match) + ").rstrip())",
        translated,
        flags=re.IGNORECASE,
    )

    translated = re.sub(
        r"\b(?:function\s+)?test_numval\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: (
            "(lambda _s: (0 if __import__('re').fullmatch(r'\\s*[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)\\s*', str(_s)) "
            "else next((i + 1 for i, _c in enumerate(str(_s)) if _c not in '0123456789+-.' "
            "or (_c in '+-' and i > 0) or (_c == '.' and '.' in str(_s)[:i])), 1)))("
            + intrinsic_argument(match) + ")"
        ),
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?numval_c\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "_cobol_numval_c(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?numval\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "float(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?lower_case\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(" + intrinsic_argument(match) + ").lower()",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?upper_case\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(" + intrinsic_argument(match) + ").upper()",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?trim\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(" + intrinsic_argument(match) + ").strip()",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?length\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "len(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    # Date/ordinal intrinsics use COBOL's day-1 origin of 1601-01-01.
    translated = re.sub(
        r"\b(?:function\s+)?date_of_integer\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "int((__import__('datetime').date(1601, 1, 1) + __import__('datetime').timedelta(days=int(" + intrinsic_argument(match) + ") - 1)).strftime('%Y%m%d'))",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?integer_of_date\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda _d: (_d - __import__('datetime').date(1600, 12, 31)).days)(__import__('datetime').date(int(str(int(" + intrinsic_argument(match) + ")).zfill(8)[:4]), int(str(int(" + intrinsic_argument(match) + ")).zfill(8)[4:6]), int(str(int(" + intrinsic_argument(match) + ")).zfill(8)[6:8])))",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?day_of_integer\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda _n: (lambda _d: _d.year * 1000 + _d.timetuple().tm_yday)(__import__('datetime').date(1601, 1, 1) + __import__('datetime').timedelta(days=int(_n) - 1)))(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?integer_of_day\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))",
        lambda match: "(lambda _n: (lambda _d: (_d - __import__('datetime').date(1600, 12, 31)).days)(__import__('datetime').date(int(str(int(_n)).zfill(7)[:4]), 1, 1) + __import__('datetime').timedelta(days=int(str(int(_n)).zfill(7)[4:]) - 1)))(" + intrinsic_argument(match) + ")",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(
        r"\b(?:function\s+)?seconds_past_midnight\s*(?:\[([^\]]*)\]|\(((?:[^()]|\((?:[^()]*)\))*)\))?",
        "((lambda _dt: _dt.hour * 3600 + _dt.minute * 60 + _dt.second)(__import__('datetime').datetime.now()))",
        translated,
        flags=re.IGNORECASE,
    )

    # Regex-based intrinsic rewriting above intentionally handles common simple
    # forms. Finish calls with deeper nested parentheses using a balanced scan;
    # e.g. FUNCTION TAN(PI + ((2 * PI) / 180)) must not remain a Python name.
    def split_intrinsic_arguments(arguments: str) -> list[str]:
        parts: list[str] = []
        quote: Optional[str] = None
        paren_depth = bracket_depth = 0
        start = 0
        i = 0
        while i < len(arguments):
            char = arguments[i]
            if quote is not None:
                if char == quote:
                    if i + 1 < len(arguments) and arguments[i + 1] == quote:
                        i += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                paren_depth += 1
            elif char == ")":
                paren_depth = max(0, paren_depth - 1)
            elif char == "[":
                bracket_depth += 1
            elif char == "]":
                bracket_depth = max(0, bracket_depth - 1)
            elif char == "," and paren_depth == 0 and bracket_depth == 0:
                parts.append(arguments[start:i].strip())
                start = i + 1
            i += 1
        tail = arguments[start:].strip()
        if tail or parts:
            parts.append(tail)
        return [part for part in parts if part]

    def rewrite_remaining_intrinsics(text: str) -> str:
        intrinsic_names = {
            "abs", "acos", "asin", "atan", "cos", "exp", "log", "log10",
            "sin", "sqrt", "tan", "lower_case", "upper_case", "trim", "length",
            "mod", "rem", "integer", "integer_part", "present_value", "exp10",
            "reverse", "factorial", "day_of_integer", "integer_of_day",
        }
        math_names = {
            "abs": "fabs", "acos": "acos", "asin": "asin", "atan": "atan",
            "cos": "cos", "exp": "exp", "log": "log", "log10": "log10",
            "sin": "sin", "sqrt": "sqrt", "tan": "tan",
        }

        def find_close(source: str, opening: int, opener: str) -> int:
            closer = ")" if opener == "(" else "]"
            depth = 0
            quote: Optional[str] = None
            i = opening
            while i < len(source):
                char = source[i]
                if quote is not None:
                    if char == quote:
                        if i + 1 < len(source) and source[i + 1] == quote:
                            i += 2
                            continue
                        quote = None
                elif char in ("'", '"'):
                    quote = char
                elif char == opener:
                    depth += 1
                elif char == closer:
                    depth -= 1
                    if depth == 0:
                        return i
                i += 1
            return -1

        out: list[str] = []
        i = 0
        while i < len(text):
            char = text[i]
            if char in ("'", '"'):
                quote = char
                start = i
                i += 1
                while i < len(text):
                    if text[i] == quote:
                        if i + 1 < len(text) and text[i + 1] == quote:
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                out.append(text[start:i])
                continue
            if char.isalpha() or char == "_":
                match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i:])
                assert match is not None
                name = match.group(0)
                end_name = i + len(name)
                cursor = end_name
                while cursor < len(text) and text[cursor].isspace():
                    cursor += 1
                if (
                    name.lower() in intrinsic_names
                    and (i == 0 or text[i - 1] != ".")
                    and cursor < len(text)
                    and text[cursor] in "( [".replace(" ", "")
                ):
                    opener = text[cursor]
                    end_call = find_close(text, cursor, opener)
                    if end_call >= 0:
                        raw_args = text[cursor + 1:end_call]
                        args = rewrite_remaining_intrinsics(raw_args)
                        parts = split_intrinsic_arguments(args)
                        key = name.lower()
                        if key in math_names:
                            replacement = f"__import__('math').{math_names[key]}({args})"
                        elif key == "upper_case":
                            replacement = f"({args}).upper()"
                        elif key == "lower_case":
                            replacement = f"({args}).lower()"
                        elif key == "trim":
                            replacement = f"({args}).strip()"
                        elif key == "length":
                            replacement = f"len({args})"
                        elif key in ("mod", "rem") and len(parts) == 2:
                            if key == "mod":
                                replacement = f"({parts[0]} % ({parts[1]}))"
                            else:
                                replacement = (
                                    f"(lambda _a, _b: _a - int(_a / _b) * _b)"
                                    f"({parts[0]}, {parts[1]})"
                                )
                        elif key == "integer":
                            replacement = f"int(__import__('math').floor(float({args})))"
                        elif key == "integer_part":
                            replacement = f"int(float({args}))"
                        elif key == "exp10":
                            replacement = f"(10 ** ({args}))"
                        elif key == "present_value" and len(parts) >= 2:
                            replacement = (
                                "(lambda _rate, *_payments: sum((_payment / "
                                "((1 + _rate) ** _period)) for _period, _payment "
                                "in enumerate(_payments, 1)))(" + ", ".join(parts) + ")"
                            )
                        elif key == "reverse":
                            replacement = "str(" + args + ")[::-1]"
                        elif key == "factorial":
                            replacement = "__import__('math').factorial(int(" + args + "))"
                        elif key == "day_of_integer":
                            replacement = (
                                "(lambda _n: (lambda _d: _d.year * 1000 + _d.timetuple().tm_yday)"
                                "(__import__('datetime').date(1601, 1, 1) + "
                                "__import__('datetime').timedelta(days=int(_n) - 1)))(" + args + ")"
                            )
                        elif key == "integer_of_day":
                            replacement = (
                                "(lambda _n: (lambda _d: (_d - __import__('datetime').date(1600, 12, 31)).days)"
                                "(__import__('datetime').date(int(str(int(_n)).zfill(7)[:4]), 1, 1) + "
                                "__import__('datetime').timedelta(days=int(str(int(_n)).zfill(7)[4:]) - 1)))("
                                + args + ")"
                            )
                        else:
                            replacement = name + opener + args + (")" if opener == "(" else "]")
                        out.append(replacement)
                        i = end_call + 1
                        continue
                out.append(name)
                i = end_name
                continue
            out.append(char)
            i += 1
        return "".join(out)

    translated = rewrite_remaining_intrinsics(translated)

    # A reference modification may follow an already-translated table/group
    # reference, e.g. WS-TEXT(WS-I)(WS-J:1). The earlier source-level matcher
    # only sees a bare COBOL name, so finish the chained slice here.
    def chained_reference_modification(match: re.Match[str]) -> str:
        base, start, length = match.group("base", "start", "length")
        start = start.strip()
        start_index = str(int(start) - 1) if start.isdigit() else f"({start}) - 1"
        length = length.strip()
        if not length:
            return f"{base}[{start_index}:]"
        return f"{base}[{start_index}:({start_index}) + ({length})]"

    translated = re.sub(
        r"(?P<base>[A-Za-z_][A-Za-z0-9_]*(?:\[[^\[\]]+\])*)\s*\(\s*(?P<start>[^():]+)\s*:\s*(?P<length>[^()]*)\)",
        chained_reference_modification,
        translated,
    )
    # Restore protected date-intrinsic slices after tokenization so their
    # generated Python cannot be reinterpreted as COBOL identifiers.
    for token, replacement in sliced_date_intrinsics.items():
        translated = translated.replace(token, replacement)

    # Restore protected qualified references only after all COBOL tokens and
    # intrinsic names have been normalized.
    for token, replacement in qualified_reference_replacements.items():
        translated = translated.replace(token, replacement)

    # Guard against malformed compound comparisons emitted by dialect variants.
    translated = translated.replace(">==", ">=").replace("<==", "<=")
    return translated


# Patch 1: normalización de operadores
def mask_cobol_literal_contents(text: str) -> str:
    """Replace literal contents with a harmless marker while retaining quote delimiters."""
    output: list[str] = []
    i = 0
    while i < len(text):
        if text[i] not in ("'", '"'):
            output.append(text[i])
            i += 1
            continue
        quote = text[i]
        i += 1
        while i < len(text):
            if text[i] == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                i += 1
                break
            i += 1
        output.extend((quote, "X", quote))
    return "".join(output)


def rewrite_outside_literals(text: str, transform) -> str:
    """Rewrite COBOL operators without modifying quoted literal contents."""
    protected: list[str] = []
    literals: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        if text[i] not in ("'", '"'):
            protected.append(text[i])
            i += 1
            continue
        quote = text[i]
        start = i
        i += 1
        while i < len(text):
            if text[i] == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                i += 1
                break
            i += 1
        marker = f"COBOL_LITERAL_TOKEN_{len(literals)}"
        literals.append((marker, text[start:i]))
        protected.append(marker)
    rewritten = transform("".join(protected))
    for marker, literal in literals:
        rewritten = rewritten.replace(marker, literal)
    return rewritten


def translate_condition(
    cond: str,
    variables: Optional[dict[str, CobolVar]] = None,
    condition_names: Optional[dict[str, tuple[str, list[tuple[str, Optional[str]]]]]] = None,
) -> str:
    # Expand COBOL's abbreviated string alternatives before tokenization. Doing
    # this on COBOL tokens avoids the post-translation regex mistaking a padded
    # lhs (for example, ws_flag.ljust(1)) for the next abbreviated literal.
    string_alternatives = re.compile(
        r"""(?P<lhs>[A-Za-z][A-Za-z0-9_-]*(?:\s*\([^()]*\))?(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*)*)"""
        r"""\s*(?P<op>NOT\s*=|NOT\s*<>|NOT\s*!=|NOT\s*<=|NOT\s*>=|NOT\s*<|NOT\s*>|==|=|<>|!=|<=|>=|<|>)\s*"""
        r"""(?P<first>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
        r"""\s+(?P<logic>OR|AND)\s+"""
        r"""(?:(?P<op2>NOT\s*=|NOT\s*<>|NOT\s*!=|NOT\s*<=|NOT\s*>=|NOT\s*<|NOT\s*>|==|=|<>|!=|<=|>=|<|>)\s*)?"""
        r"""(?P<second>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""",
        re.IGNORECASE,
    )

    def normalize_abbreviated_operator(operator: Optional[str], fallback: str) -> str:
        if not operator:
            operator = fallback
        compact = re.sub(r"\s+", "", operator).upper()
        if compact.startswith("NOT"):
            inverse = {"=": "!=", "==": "!=", "<>": "==", "!=": "==",
                       "<": ">=", ">": "<=", "<=": ">", ">=": "<"}
            return inverse.get(compact[3:], compact[3:])
        return {"=": "==", "<>": "!="}.get(compact, compact)

    expanded_string_alternatives = False
    for _ in range(max(1, len(cond.split()))):
        expanded = string_alternatives.sub(
            lambda match: (
                f"{match.group('lhs')} {normalize_abbreviated_operator(match.group('op'), match.group('op'))} {match.group('first')} "
                f"{match.group('logic')} {match.group('lhs')} "
                f"{normalize_abbreviated_operator(match.group('op2'), match.group('op'))} {match.group('second')}"
            ),
            cond,
        )
        if expanded == cond:
            break
        cond = expanded
        expanded_string_alternatives = True

    # Expand level-88 condition names into comparisons against their parent item.
    if condition_names:
        def expand_condition_names(chunk: str) -> str:
            for condition_name, (parent_name, allowed_values) in sorted(
                condition_names.items(), key=lambda item: len(item[0]), reverse=True
            ):
                parent = normalize_data_reference(parent_name, variables)
                alternatives = []
                for low, high in allowed_values:
                    low_expr = translate_literal(low, variables)
                    if high is None:
                        alternatives.append(f"({parent} == {low_expr})")
                    else:
                        high_expr = translate_literal(high, variables)
                        alternatives.append(
                            f"(({parent} >= {low_expr}) and ({parent} <= {high_expr}))"
                        )
                if alternatives:
                    replacement = "(" + " or ".join(alternatives) + ")"
                    # A qualified level-88 reference (NAME OF parent) must
                    # consume its qualifier together with the condition name.
                    # Otherwise the leftover "OF parent" is later tokenized as
                    # part of an invalid expression (e.g. 0_(parent == value)).
                    qualified_pattern = (
                        rf"\b{re.escape(condition_name)}\b\s+(?:OF|IN)\s+"
                        rf"{re.escape(parent_name)}\b"
                    )
                    chunk = re.sub(
                        qualified_pattern,
                        lambda _: replacement,
                        chunk,
                        flags=re.IGNORECASE,
                    )
                    unqualified_pattern = (
                        rf"\b{re.escape(condition_name)}\b"
                        rf"(?!\s+(?:OF|IN)\b)"
                    )
                    chunk = re.sub(
                        unqualified_pattern,
                        lambda _: replacement,
                        chunk,
                        flags=re.IGNORECASE,
                    )
            return chunk
        cond = rewrite_outside_literals(cond, expand_condition_names)

    # Some source forms attach NEXT SENTENCE directly to an IF line. It is a
    # branch action, not part of the Boolean condition.
    cond = re.sub(r"\s+NEXT\s+SENTENCE\s*$", "", cond, flags=re.IGNORECASE)

# Class conditions (IS [NOT] NUMERIC/ALPHABETIC/ALPHANUMERIC) must be
    # protected before the general IS/NOT rewrites below.
    class_condition_replacements: dict[str, str] = {}

    def rewrite_sign_conditions(chunk: str) -> str:
        pattern = (
            r"\b(?!(?:IS|NOT|TO|EQUAL|GREATER|LESS|AND|OR)(?:\s|$))([A-Za-z0-9_-]+(?:\s*\([^()]*\))?"
            r"(?:\s+(?:OF|IN)\s+[A-Za-z0-9_-]+)?)"
            r"\s+(?:IS\s+)?(NOT\s+)?(POSITIVE|NEGATIVE|ZERO)\b"
        )

        def replacement(match: re.Match[str]) -> str:
            operand = translate_expr(match.group(1), variables)
            positive_operator = {
                "POSITIVE": ">",
                "NEGATIVE": "<",
                "ZERO": "==",
            }[match.group(3).upper()]
            negative_operator = {
                "POSITIVE": "<=",
                "NEGATIVE": ">=",
                "ZERO": "!=",
            }[match.group(3).upper()]
            operator = negative_operator if match.group(2) else positive_operator
            expression = f"({operand} {operator} 0)"
            token = f"__COBOL_SIGN_CONDITION_{len(class_condition_replacements)}__"
            class_condition_replacements[token] = expression
            return repr(token)

        return re.sub(pattern, replacement, chunk, flags=re.IGNORECASE)

    # Sign/class-condition recognizers below intentionally accept one qualifier,
    # but COBOL data-names may have several (FIELD OF GROUP OF RECORD).
    # Protect deeper chains first so those recognizers cannot consume only a
    # prefix and leave a dangling OF/IN token to become a Python variable.
    qualified_condition_replacements: dict[str, str] = {}
    qualified_condition_pattern = re.compile(
        r"\b[A-Za-z][A-Za-z0-9_-]*(?:\s*\([^()]*\))?"
        r"(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*(?:\s*\([^()]*\))?){2,}",
        re.IGNORECASE,
    )

    def protect_nested_qualified_condition_reference(match: re.Match[str]) -> str:
        token = f"ZZCOBOLNESTEDQUALIFIED{len(qualified_condition_replacements)}ZZ"
        qualified_condition_replacements[token.lower()] = normalize_data_reference(match.group(0), variables)
        return token

    cond = rewrite_outside_literals(
        cond,
        lambda chunk: qualified_condition_pattern.sub(protect_nested_qualified_condition_reference, chunk),
    )

    cond = rewrite_outside_literals(cond, rewrite_sign_conditions)

    def rewrite_class_conditions(chunk: str) -> str:
        pattern = (
            r"\b([A-Za-z0-9_-]+(?:\s*\([^()]*\))?"
            r"(?:\s+(?:OF|IN)\s+[A-Za-z0-9_-]+)?)"
            r"\s+(?:IS\s+)?(NOT\s+)?"
            r"(ALPHABETIC(?:-(?:LOWER|UPPER))?|ALPHANUMERIC|NUMERIC)\b"
        )

        def replacement(match: re.Match[str]) -> str:
            operand = translate_expr(match.group(1), variables)
            class_name = match.group(3).upper()
            if class_name == "NUMERIC":
                raw_operand = match.group(1).strip()
                variable = (variables or {}).get(raw_operand.upper())
                picture = (getattr(variable, "pic", "") or "").strip().upper()
                # Alphanumeric items must contain digits only; preserve the
                # existing signed-decimal behavior for undeclared/numeric items.
                numeric_pattern = r"\d+" if picture.startswith(("X", "A")) else r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
                expression = (
                    f"(__import__('re').fullmatch({numeric_pattern!r}, "
                    f"str({operand}).strip()) is not None)"
                )
            elif class_name == "ALPHANUMERIC":
                expression = f"all((_char == ' ' or _char.isalnum()) for _char in str({operand}))"
            elif class_name == "ALPHABETIC-LOWER":
                expression = (
                    f"all((_char == ' ' or (_char.isalpha() and _char.islower())) "
                    f"for _char in str({operand}))"
                )
            elif class_name == "ALPHABETIC-UPPER":
                expression = (
                    f"all((_char == ' ' or (_char.isalpha() and _char.isupper())) "
                    f"for _char in str({operand}))"
                )
            else:
                expression = f"all((_char == ' ' or _char.isalpha()) for _char in str({operand}))"
            if match.group(2):
                expression = f"(not ({expression}))"
            token = f"__COBOL_CLASS_CONDITION_{len(class_condition_replacements)}__"
            class_condition_replacements[token] = expression
            return repr(token)

        return re.sub(pattern, replacement, chunk, flags=re.IGNORECASE)

    cond = rewrite_outside_literals(cond, rewrite_class_conditions)

    def rewrite(chunk: str) -> str:
        c = re.sub(r"\bAND\b", "and", chunk, flags=re.IGNORECASE)
        c = re.sub(r"\bOR\b", "or", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+NOT\s+EQUAL\s+TO\b", "!=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bNOT\s+EQUAL\s+TO\b", "!=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+NOT\s+EQUAL\b", "!=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bNOT\s+EQUAL\b", "!=", c, flags=re.IGNORECASE)
        # Negated COBOL relational phrases must be reduced as a whole before
        # the generic GREATER/LESS and NOT rewrites below.
        c = re.sub(r"\b(?:IS\s+)?NOT\s+GREATER\s+(?:THAN\s+)?OR\s+EQUAL(?:\s+TO)?\b", "<", c, flags=re.IGNORECASE)
        c = re.sub(r"\b(?:IS\s+)?NOT\s+LESS\s+(?:THAN\s+)?OR\s+EQUAL(?:\s+TO)?\b", ">", c, flags=re.IGNORECASE)
        c = re.sub(r"\b(?:IS\s+)?NOT\s+GREATER(?:\s+THAN)?\b", "<=", c, flags=re.IGNORECASE)
        c = re.sub(r"\b(?:IS\s+)?NOT\s+LESS(?:\s+THAN)?\b", ">=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+GREATER\s+THAN\s+OR\s+EQUAL(?:\s+TO)?\b", ">=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bGREATER\s+(?:THAN\s+)?OR\s+EQUAL(?:\s+TO)?\b", ">=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bGREATER\s+(?:THAN\s+)?OR\s*=", ">=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+LESS\s+THAN\s+OR\s+EQUAL(?:\s+TO)?\b", "<=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bLESS\s+(?:THAN\s+)?OR\s+EQUAL(?:\s+TO)?\b", "<=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bLESS\s+(?:THAN\s+)?OR\s*=", "<=", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+GREATER\s+THAN\b", ">", c, flags=re.IGNORECASE)
        c = re.sub(r"\bGREATER\s+(?:THAN\s+)?", "> ", c, flags=re.IGNORECASE)
        c = re.sub(r"\bIS\s+LESS\s+THAN\b", "<", c, flags=re.IGNORECASE)
        c = re.sub(r"\bLESS\s+(?:THAN\s+)?", "< ", c, flags=re.IGNORECASE)
        # Handle equality phrases only after compound >= / <= phrases; otherwise
        # "GREATER OR EQUAL" is split into "GREATER OR ==" before it can match.
        c = re.sub(r"\bIS\s+EQUALS?\s+TO\b", "==", c, flags=re.IGNORECASE)
        c = re.sub(r"\bEQUALS?\s+TO\b", "==", c, flags=re.IGNORECASE)
        c = re.sub(r"\bEQUALS?\b", "==", c, flags=re.IGNORECASE)
        c = re.sub(r"\bNOT\b", "not", c, flags=re.IGNORECASE)
        c = re.sub(r"(?<![A-Za-z0-9_-])IS(?![A-Za-z0-9_-])", "==", c, flags=re.IGNORECASE)
        c = re.sub(r"(?<![!<>=])=(?!=)", "==", c)
        c = c.replace("<>", "!=")
        # Some legacy sources express a compound relation with an equality
        # marker immediately before GREATER/LESS OR EQUAL. The compound
        # relation is the operator; retaining both creates invalid "== >=".
        c = re.sub(r"(?<![!<>=])==\s*(>=|<=)", r"\1", c)
        # A few COBOL dialects combine IS and a symbolic relation, producing
        # duplicate comparison tokens after the phrase and symbol rewrites
        # (for example, "FIELD IS = 0" -> "field == == 0"). Collapse the
        # duplicate equality without touching valid chained comparisons.
        c = re.sub(r"(?<![!<>=])==\s*==", "==", c)

        # COBOL permits NOT immediately before a comparison operator (NOT =,
        # NOT <, NOT >). Python does not permit infix "not", so invert the
        # operator instead of emitting invalid expressions such as "x not == y".
        inverse_operator = {"==": "!=", "!=": "==", "<": ">=", ">": "<=", "<=": ">", ">=": "<"}
        c = re.sub(
            r"\bnot\s*(==|!=|<=|>=|<|>)",
            lambda match: inverse_operator[match.group(1)],
            c,
            flags=re.IGNORECASE,
        )
        return c

    c = rewrite_outside_literals(cond.strip(), rewrite)
    translated = translate_expr(c, variables)
    for token, expression in class_condition_replacements.items():
        translated = translated.replace(json.dumps(token), expression)
    for token, expression in qualified_condition_replacements.items():
        translated = re.sub(rf"\b{re.escape(token)}\b", lambda _: expression, translated, flags=re.IGNORECASE)

    # COBOL pads the shorter operand with spaces for alphanumeric comparisons.
    # Match a translated data-name (including a table element) against a literal.
    def pad_literal(match: re.Match[str]) -> str:
        left, operator, literal_token = match.groups()
        try:
            literal = ast.literal_eval(literal_token)
        except (SyntaxError, ValueError):
            return match.group(0)
        if not isinstance(literal, str):
            return match.group(0)
        base = re.match(r"[a-z_][a-z0-9_]*", left)
        if base is None:
            return match.group(0)
        field_keys = re.findall(r"\[['\"]([a-z_][a-z0-9_]*)['\"]\]", left)
        lookup_name = field_keys[-1] if field_keys else base.group(0)
        variable = next(
            (item for item in (variables or {}).values()
             if normalize_name(item.name) == lookup_name),
            None,
        )
        if variable is None or not variable.pic:
            return match.group(0)
        pic = variable.pic.upper()
        if not any(char in pic for char in ("X", "A")):
            return match.group(0)
        width = pic_character_count(pic)
        if not width:
            return match.group(0)
        compare_width = max(width, len(literal))
        padded = literal.ljust(compare_width)
        return f"{left}.ljust({compare_width}) {operator} {padded!r}"

    translated = re.sub(
        r"""([a-z_][a-z0-9_]*(?:\[[^\]]+\])*)\s*(==|!=)\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""",
        pad_literal,
        translated,
    )

    # COBOL abbreviated combined relation conditions may omit the repeated
    # subject and/or relation operator, e.g. FLAG = "S" OR "N" or N > 10 AND < 21.
    # Expand both forms after tokenization so nested group/table references are safe.
    literal_pattern = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
    atom_pattern = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[-+]?\d+(?:\.\d+)?|(?!and\b|or\b|not\b|is\b)[a-z][a-z0-9_]*(?:\[[^\]]+\])*)"""
    abbreviated = re.compile(
        r"(?P<lhs>[a-z][a-z0-9_]*(?:\[[^\]]+\])*(?:\.ljust\(\d+\))?)"
        r"\s*(?P<op>==|!=|<=|>=|<|>)\s*(?P<first>" + atom_pattern + r")"
        r"\s+(?P<logic>and|or)\s+(?P<op2>==|!=|<=|>=|<|>)?\s*(?P<second>" + atom_pattern + r")(?![a-z0-9_])(?!\s*(?:==|!=|<=|>=|<|>))",
        re.IGNORECASE,
    )
    # A condition may abbreviate more than one successive alternative
    # (A = 1 OR 2 OR 3 OR 4). Expand one adjacent pair per pass until stable;
    # a single re.sub pass leaves the trailing alternatives bare.
    for _ in range(0 if expanded_string_alternatives else max(1, len(translated.split()))):
        expanded = abbreviated.sub(
            lambda match: (
                f"{match.group('lhs')} {match.group('op')} {match.group('first')} "
                f"{match.group('logic')} {match.group('lhs')} {match.group('op2') or match.group('op')} {match.group('second')}"
            ),
            translated,
        )
        if expanded == translated:
            break
        translated = expanded
    return translated

def pic_digit_count(pic: str) -> int:
    """Count storage digits in a simple numeric PIC, including repetitions."""
    return sum(
        int(match.group(1)) if match.group(1) else 1
        for match in re.finditer(r"9(?:\((\d+)\))?", pic.upper())
    )


def translate_display_item(token: str, variables: dict[str, CobolVar]) -> str:
    """Emit a string expression matching basic COBOL DISPLAY formatting."""
    base_match = re.match(r"[A-Za-z0-9_-]+", token)
    variable = variables.get(base_match.group(0).upper()) if base_match else None
    if variable is not None and variable.pic:
        pic = variable.pic.upper()
        if "9" in pic:
            digits = pic_digit_count(pic)
            name = normalize_data_reference(token, variables)
            if "V" in pic:
                # GnuCOBOL DISPLAY renders the implied decimal position for
                # numeric items (PIC 9(3)V99 with 234.56 displays "234.56").
                scale = pic_digit_count(pic.split("V", 1)[1])
                if scale:
                    return f"format(float({name}), '0{digits + 1}.{scale}f')"
            if "." in pic:
                # An explicit decimal point in a numeric-edited PIC is printed.
                scale = pic_digit_count(pic.split(".", 1)[1])
                return f"format(float({name}), '0{digits + 1}.{scale}f')"
            return f"str(int(float({name}))).zfill({digits})"
    return f"str({translate_literal(token, variables)})"

def pic_character_count(pic: str) -> int:
    """Count positions in a simple alphanumeric PIC such as X(10) or XX."""
    return sum(
        int(match.group(1)) if match.group(1) else 1
        for match in re.finditer(r"[XA](?:\((\d+)\))?", pic.upper())
    )


def fit_numeric_expression(expression: str, target: str, variables: dict[str, CobolVar]) -> str:
    """Apply the receiving numeric PIC's basic truncation/wrap semantics."""
    target_base = re.match(r"([A-Za-z0-9_-]+)", target)
    variable = variables.get(target_base.group(1).upper()) if target_base else None
    if variable is None or not variable.pic:
        return expression
    pic = variable.pic.upper()
    if "9" not in pic or "P" in pic:
        return expression
    digits = pic_digit_count(pic)
    if not digits:
        return expression
    if "V" in pic:
        scale = pic_digit_count(pic.split("V", 1)[1])
        factor = 10 ** scale
        magnitude = f"(int(abs(float({expression})) * {factor}) % (10 ** {digits}))"
        if "S" in pic:
            return f"(-1 if float({expression}) < 0 else 1) * ({magnitude} / {factor})"
        return f"({magnitude} / {factor})"
    if "S" in pic:
        return (
            f"(-1 if int({expression}) < 0 else 1) * "
            f"(abs(int({expression})) % (10 ** {digits}))"
        )
    # GnuCOBOL's unsigned DISPLAY PIC result preserves magnitude for negative arithmetic.
    return f"abs(int({expression})) % (10 ** {digits})"


def is_subscripted_overlay_reference(target: str, variables: dict[str, CobolVar]) -> bool:
    """Identify an indexed elementary field backed by a REDEFINES byte buffer."""
    match = re.match(r"([A-Za-z0-9_-]+)\s*\(([^()]*)\)", target.strip())
    if match is None:
        return False
    overlay_fields, _overlay_buffers = build_overlay_layout(variables)
    return match.group(1).upper() in overlay_fields


def translate_group_fill_move(source: str, target: str, variables: dict[str, CobolVar]) -> Optional[list[str]]:
    """Translate MOVE of a figurative constant to a group without replacing its structure."""
    figuratives = {
        "SPACE": " ",
        "SPACES": " ",
        "LOW-VALUE": "\x00",
        "LOW-VALUES": "\x00",
        "HIGH-VALUE": "\xff",
        "HIGH-VALUES": "\xff",
        "QUOTE": '"',
        "QUOTES": '"',
        "ZERO": "0",
        "ZEROS": "0",
        "ZEROES": "0",
    }
    fill_char = figuratives.get(source.strip().upper())
    if fill_char is None:
        return None
    target_match = re.match(r"([A-Za-z0-9_-]+)", target.strip())
    if target_match is None:
        return None
    root = variables.get(target_match.group(1).upper())
    if root is None or not root.is_group:
        return None

    assignments: list[str] = []
    target_expr = normalize_data_reference(target, variables)
    # A subscripted group reference names one occurrence. An unsubscripted
    # OCCURS group names the whole table, so fill each row without replacing
    # the list-of-dictionaries storage with a scalar string.
    has_explicit_subscript = bool(re.search(r"\(\s*[^)]*\)", target.strip()))
    if root.is_array and not has_explicit_subscript and not root.occurs:
        return None

    def field_width(variable: CobolVar) -> int:
        if variable.pic:
            width = pic_character_count(variable.pic)
            if width:
                return width
            digits = pic_digit_count(variable.pic)
            if digits:
                return digits
        return 1

    def visit(group: CobolVar, group_expr: str, ancestors: set[str]) -> None:
        if group.name.upper() in ancestors:
            return
        next_ancestors = ancestors | {group.name.upper()}
        children = [
            child for child in variables.values()
            if (child.parent_name or "").upper() == group.name.upper()
        ]
        for child in children:
            child_expr = f"{group_expr}[{normalize_name(child.name)!r}]"
            if child.is_group and not child.is_array:
                visit(child, child_expr, next_ancestors)
                continue
            if child.is_group and child.is_array:
                for index in range(child.occurs or 0):
                    visit(child, f"{child_expr}[{index}]", next_ancestors)
                continue
            value = repr(fill_char * field_width(child))
            if child.is_array:
                value = f"[{value}] * {child.occurs}" if child.occurs else "[]"
            assignments.append(f"{child_expr} = {value}")

    if root.is_array and not has_explicit_subscript:
        for index in range(root.occurs or 0):
            visit(root, f"{target_expr}[{index}]", set())
    else:
        visit(root, target_expr, set())
    return assignments or None


def translate_group_move(source: str, target: str, variables: dict[str, CobolVar]) -> Optional[list[str]]:
    """Move COBOL group bytes while preserving nested Python group dictionaries.

    REDEFINES siblings share storage. Flatten only the non-redefining view and
    route overlay leaves through the shared byte-buffer setter instead of
    replacing a group dictionary with a string or a second dictionary.
    """
    target_match = re.match(r"([A-Za-z0-9_-]+)", target.strip())
    source_match = re.match(r"([A-Za-z0-9_-]+)", source.strip())
    if target_match is None:
        return None
    target_root = variables.get(target_match.group(1).upper())
    if target_root is None or not target_root.is_group:
        return None
    source_root = variables.get(source_match.group(1).upper()) if source_match else None

    def width(variable: CobolVar) -> int:
        if variable.pic:
            if any(char in variable.pic.upper() for char in "XA"):
                return max(1, pic_character_count(variable.pic))
            return max(1, pic_digit_count(variable.pic))
        return 1

    def reference_indices(reference: str) -> tuple[str, ...]:
        match = re.match(r"[A-Za-z0-9_-]+\s*\(([^()]*)\)", reference.strip())
        if match is None:
            return ()
        return tuple(part.strip() for part in re.split(r"[,;]", match.group(1)) if part.strip())

    def leaves(
        group: CobolVar,
        expression: str,
        ancestors: set[str],
        indices: tuple[str, ...] = (),
    ) -> list[tuple[str, CobolVar, str]]:
        if group.name.upper() in ancestors:
            return []
        next_ancestors = ancestors | {group.name.upper()}
        result: list[tuple[str, CobolVar, str]] = []
        children = [
            item for item in variables.values()
            if (item.parent_name or "").upper() == group.name.upper()
        ]
        for child in children:
            # A redefining sibling is another view of bytes already counted
            # through its base item. Including both would double the group size.
            if child.redefines:
                continue
            child_expr = f"{expression}[{normalize_name(child.name)!r}]"
            if child.is_group:
                if child.is_array:
                    for index in range(child.occurs or 0):
                        result.extend(
                            leaves(
                                child,
                                f"{child_expr}[{index}]",
                                next_ancestors,
                                indices + (str(index + 1),),
                            )
                        )
                else:
                    result.extend(leaves(child, child_expr, next_ancestors, indices))
            elif child.is_array:
                for index in range(child.occurs or 0):
                    item_indices = indices + (str(index + 1),)
                    reference = f"{child.name}({', '.join(item_indices)})"
                    result.append((f"{child_expr}[{index}]", child, reference))
            else:
                reference = (
                    f"{child.name}({', '.join(indices)})" if indices else child.name
                )
                result.append((child_expr, child, reference))
        return result

    target_indices = reference_indices(target)
    if target_root.is_array and not target_indices:
        # An unsubscripted OCCURS group denotes the whole table, not one row.
        return None
    target_expression = normalize_data_reference(target, variables)
    target_leaves = leaves(target_root, target_expression, set(), target_indices)
    if not target_leaves:
        return None
    target_width = sum(width(item) for _expression, item, _reference in target_leaves)

    if source_root is not None and source_root.is_group:
        source_bytes = translate_group_bytes(source, variables)
        if source_bytes is None:
            return None
    else:
        all_literal = decode_cobol_all_literal(source.strip())
        if all_literal is not None:
            source_bytes = repr((all_literal * target_width)[:target_width])
        else:
            source_bytes = f"str({translate_expr(source, variables)})"

    statements = [
        f"_cobol_group_move_value = ({source_bytes})[:{target_width}].ljust({target_width})"
    ]
    overlay_fields, _overlay_buffers = build_overlay_layout(variables)
    offset = 0
    for expression, variable, reference in target_leaves:
        item_width = width(variable)
        chunk = f"_cobol_group_move_value[{offset}:{offset + item_width}]"
        if variable.pic and any(char in variable.pic.upper() for char in "XA"):
            value = f"{chunk}.ljust({item_width})"
        else:
            value = f"int(({chunk}).strip() or '0')"
        if variable.name.upper() in overlay_fields:
            statements.append(emit_assignment(reference, value, variables))
        else:
            statements.append(f"{expression} = {value}")
        offset += item_width
    return statements


def translate_group_bytes(source: str, variables: dict[str, CobolVar]) -> Optional[str]:
    """Return a COBOL group's contiguous bytes, using the base of each overlay."""
    source_match = re.match(r"([A-Za-z0-9_-]+)", source.strip())
    if source_match is None:
        return None
    root = variables.get(source_match.group(1).upper())
    if root is None or not root.is_group:
        return None

    def width(variable: CobolVar) -> int:
        if variable.pic and any(char in variable.pic.upper() for char in "XA"):
            return max(1, pic_character_count(variable.pic))
        return max(1, pic_digit_count(variable.pic)) if variable.pic else 1

    def reference_indices(reference: str) -> tuple[str, ...]:
        match = re.match(r"[A-Za-z0-9_-]+\s*\(([^()]*)\)", reference.strip())
        if match is None:
            return ()
        return tuple(part.strip() for part in re.split(r"[,;]", match.group(1)) if part.strip())

    def leaves(
        group: CobolVar,
        expression: str,
        ancestors: set[str],
        indices: tuple[str, ...] = (),
    ) -> list[tuple[str, CobolVar, str]]:
        if group.name.upper() in ancestors:
            return []
        next_ancestors = ancestors | {group.name.upper()}
        result: list[tuple[str, CobolVar, str]] = []
        for child in variables.values():
            if (child.parent_name or "").upper() != group.name.upper():
                continue
            if child.redefines:
                continue
            child_expr = f"{expression}[{normalize_name(child.name)!r}]"
            if child.is_group:
                if child.is_array:
                    for index in range(child.occurs or 0):
                        result.extend(
                            leaves(
                                child,
                                f"{child_expr}[{index}]",
                                next_ancestors,
                                indices + (str(index + 1),),
                            )
                        )
                else:
                    result.extend(leaves(child, child_expr, next_ancestors, indices))
            elif child.is_array:
                for index in range(child.occurs or 0):
                    item_indices = indices + (str(index + 1),)
                    reference = f"{child.name}({', '.join(item_indices)})"
                    result.append((f"{child_expr}[{index}]", child, reference))
            else:
                reference = (
                    f"{child.name}({', '.join(indices)})" if indices else child.name
                )
                result.append((child_expr, child, reference))
        return result

    source_indices = reference_indices(source)
    if root.is_array and not source_indices:
        return None
    expression = normalize_data_reference(source, variables)
    fields = leaves(root, expression, set(), source_indices)
    if not fields:
        return None
    overlay_fields, _overlay_buffers = build_overlay_layout(variables)
    parts: list[str] = []
    for field_expr, variable, reference in fields:
        if variable.name.upper() in overlay_fields:
            field_expr = normalize_data_reference(reference, variables)
        field_width = width(variable)
        if variable.pic and any(char in variable.pic.upper() for char in "XA"):
            parts.append(f"str({field_expr})[:{field_width}].ljust({field_width})")
        else:
            parts.append(f"str({field_expr}).zfill({field_width})[-{field_width}:]")
    return " + ".join(parts)


def translate_move_value(source: str, target: str, variables: dict[str, CobolVar]) -> str:
    """Translate MOVE with basic receiving-field size semantics.

    For alphanumeric PICs, COBOL right-pads short values with spaces and
    truncates values that exceed the receiving field. Other PIC categories
    retain the existing simple assignment behavior.
    """
    group_bytes = translate_group_bytes(source, variables)
    value = group_bytes if group_bytes is not None else translate_literal(source, variables)
    target_base = re.match(r"([A-Za-z0-9_-]+)", target)
    variable = variables.get(target_base.group(1).upper()) if target_base else None
    whole_array = bool(
        variable is not None and variable.is_array and not variable.is_group
        and variable.occurs and "(" not in target
    )

    def fit_array(expression: str) -> str:
        if whole_array and variable is not None and variable.occurs:
            return f"[{expression}] * {variable.occurs}"
        return expression

    if variable is not None and variable.pic:
        pic = variable.pic.upper()
        if "X" in pic or "A" in pic:
            width = pic_character_count(pic)
            if width:
                all_literal = decode_cobol_all_literal(source.strip())
                if all_literal is not None:
                    return fit_array(repr((all_literal * width)[:width]))
                if source.strip().upper() in ("SPACE", "SPACES"):
                    return fit_array(repr(" " * width))
                if source.strip().upper() in ("QUOTE", "QUOTES"):
                    return fit_array(repr('"' * width))
                if source.strip().upper() in ("ZERO", "ZEROS", "ZEROES"):
                    return fit_array(repr("0" * width))
                if source.strip().upper() in ("LOW-VALUE", "LOW-VALUES"):
                    return fit_array(repr("\x00" * width))
                if source.strip().upper() in ("HIGH-VALUE", "HIGH-VALUES"):
                    return fit_array(repr("\xff" * width))
                return fit_array(f"str({value})[:{width}].ljust({width})")
        # Numeric MOVE keeps the low-order receiving digits. For implied
        # decimal pictures, scale first, truncate excess fractional digits,
        # then retain the receiving picture's total digit capacity.
        if "9" in pic and "P" not in pic:
            digits = pic_digit_count(pic)
            if "V" in pic:
                scale = pic_digit_count(pic.split("V", 1)[1])
                if digits:
                    factor = 10 ** scale
                    magnitude = f"int(abs(float({value})) * {factor}) % (10 ** {digits})"
                    sign = f"(-1 if float({value}) < 0 else 1)"
                    return fit_array(f"{sign} * ({magnitude} / {factor})")
            elif digits:
                if "S" in pic:
                    return fit_array(f"(-1 if int({value}) < 0 else 1) * (abs(int({value})) % (10 ** {digits}))")
                return fit_array(f"int({value}) % (10 ** {digits})")
    return fit_array(value)


COBOL_TOKEN_RE = re.compile(
    r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'|[A-Za-z][A-Za-z0-9_-]*(?:\s*\([A-Za-z0-9_-]+\))?(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*)?|,?\s*|(?:\S+)',
    re.IGNORECASE,
)


def split_cobol_items(s: str) -> list[str]:
    """Split DISPLAY operands at top-level whitespace/commas, preserving groups."""
    tokens: list[str] = []
    current: list[str] = []
    depth = 0
    quote: Optional[str] = None
    i = 0
    while i < len(s):
        char = s[i]
        if quote is not None:
            current.append(char)
            if char == quote:
                if i + 1 < len(s) and s[i + 1] == quote:
                    current.append(s[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            # A quote can begin a new DISPLAY operand without intervening
            # whitespace (e.g. WS-DAY'/'WS-MONTH). Keep X'AB' hex literals
            # intact, but split the preceding data-name from the quoted item.
            current_token = "".join(current).strip()
            if (
                current_token
                and not re.fullmatch(r"[XxNnGgDdZz]", current_token)
                and re.fullmatch(r"[A-Za-z0-9_-]+", current_token)
            ):
                tokens.append(current_token)
                current = []
            quote = char
            current.append(char)
        elif (
            current
            and (char.isalnum() or char in "_-")
            and re.fullmatch(
                r"""(?:"(?:[^"]|"")*"|'(?:[^']|'')*')""",
                "".join(current).strip(),
            )
        ):
            # Likewise split a quoted operand from the following data-name.
            tokens.append("".join(current).strip())
            current = []
            current.append(char)
        elif char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth = max(0, depth - 1)
            current.append(char)
        elif depth == 0 and char.isspace() and current and re.fullmatch(r"[A-Za-z0-9_-]+", "".join(current).strip()) and re.match(r"\s*\(", s[i:]):
            # A space before "(" belongs to the COBOL subscript reference:
            # ENTRY (I, J) is one target, not three MOVE receivers.
            current.append(char)
        elif depth == 0 and (char.isspace() or char == ","):
            token = "".join(current).strip()
            if token:
                tokens.append(token)
            current = []
        else:
            current.append(char)
        i += 1
    token = "".join(current).strip()
    if token:
        tokens.append(token)

    # Qualification is part of a COBOL data reference, not a separate DISPLAY
    # operand. Rejoin tokens such as FIELD OF GROUP after top-level splitting.
    combined: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        # FUNCTION is a COBOL introducer, not a separate DISPLAY operand.
        # Keep it attached to the following intrinsic call after top-level
        # splitting (e.g. DISPLAY FUNCTION UPPER-CASE(WS-NAME)).
        if (
            token.upper() == "FUNCTION"
            and i + 1 < len(tokens)
            and re.match(r"^[A-Za-z][A-Za-z0-9_-]*\s*(?:\(|\[)", tokens[i + 1])
        ):
            token = f"{token} {tokens[i + 1]}"
            i += 1
        while i + 2 < len(tokens) and tokens[i + 1].upper() in ("OF", "IN"):
            token = f"{token} {tokens[i + 1]} {tokens[i + 2]}"
            i += 2
        combined.append(token)
        i += 1

    # Some source files wrap a comma-separated DISPLAY operand list in an
    # extra pair of parentheses. Treat that as adjacent DISPLAY operands,
    # not as a Python tuple containing COBOL numeric literals.
    expanded: list[str] = []
    for token in combined:
        wrapped = re.fullmatch(r"\(\s*(.+?)\s*\)", token)
        if wrapped and "," in wrapped.group(1):
            inner_items = split_cobol_items(wrapped.group(1))
            if len(inner_items) > 1:
                expanded.extend(inner_items)
                continue
        expanded.append(token)
    return expanded


DATA_REF_PATTERN = r"[A-Za-z][A-Za-z0-9_-]*(?:\s*\([A-Za-z0-9_,;:+*/\s-]+\)){0,2}(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*(?:\s*\([A-Za-z0-9_,;:+*/\s-]+\)){0,2})*"

# Numeric-leading COBOL data-names are legal. Keep this extension local to
# arithmetic receivers so a numeric literal such as 100 is never a data-name.
ARITHMETIC_DATA_REF_PATTERN = (
    r"(?:[A-Za-z][A-Za-z0-9_-]*|[0-9]+[A-Za-z][A-Za-z0-9_-]*)"
    r"(?:\s*\([A-Za-z0-9_,;:+*/\s-]+\)){0,2}"
    r"(?:\s+(?:OF|IN)\s+"
    r"(?:[A-Za-z][A-Za-z0-9_-]*|[0-9]+[A-Za-z][A-Za-z0-9_-]*)"
    r"(?:\s*\([A-Za-z0-9_,;:+*/\s-]+\)){0,2})*"
)



def emit_reference_modification_move(
    source: str,
    target: str,
    variables: dict[str, CobolVar],
) -> Optional[str]:
    """Translate MOVE into a COBOL reference-modification target.

    COBOL strings are immutable in Python, so replace the receiving field with
    a prefix + padded replacement + suffix instead of assigning to a string
    character/slice. This also works for a table element such as FIELD(1)(2:3).
    """
    match = re.fullmatch(r"(.+?)\s*\(\s*([^():]+)\s*:\s*([^()]*)\)", target.strip())
    if not match:
        return None
    base, start, length = (part.strip() for part in match.groups())
    base_expr = normalize_data_reference(base, variables)
    start_expr = f"(int({translate_expr(start, variables)}) - 1)"
    if length:
        length_expr = f"int({translate_expr(length, variables)})"
    else:
        length_expr = f"(len(str({base_expr})) - {start_expr})"
    value_expr = translate_move_value(source, base, variables)
    replacement_expr = (
        f"str({base_expr})[:{start_expr}] + "
        f"str({value_expr})[:{length_expr}].ljust({length_expr}) + "
        f"str({base_expr})[({start_expr}) + ({length_expr}):]"
    )
    # Route through the common assignment emitter. For a REDEFINES view,
    # normalize_data_reference(base) is a _cobol_get(...) expression and
    # cannot be a Python assignment target; emit_assignment writes the
    # replacement back through _cobol_set while preserving the table indices.
    return emit_assignment(base, replacement_expr, variables)


def emit_corresponding_arithmetic(
    source_group: str,
    target_group: str,
    operator: str,
    variables: Optional[dict[str, CobolVar]] = None,
) -> list[str]:
    """Translate ADD/SUBTRACT CORRESPONDING over matching numeric group leaves."""
    variable_map = variables or {}
    source_root_match = re.match(r"[A-Za-z0-9_-]+", source_group)
    target_root_match = re.match(r"[A-Za-z0-9_-]+", target_group)
    if source_root_match is None or target_root_match is None:
        return []
    source_root = source_root_match.group(0)
    target_root = target_root_match.group(0)

    def leaf_paths(
        group_name: str,
        group_expr: str,
        ancestors: set[str],
    ) -> dict[str, list[tuple[str, CobolVar]]]:
        paths: dict[str, list[tuple[str, CobolVar]]] = {}
        if group_name.upper() in ancestors:
            return paths
        next_ancestors = ancestors | {group_name.upper()}
        for item in variable_map.values():
            if (item.parent_name or "").upper() != group_name.upper():
                continue
            child_expr = f"{group_expr}[{normalize_name(item.name)!r}]"
            if item.is_group:
                for leaf_name, matches in leaf_paths(
                    item.name, child_expr, next_ancestors
                ).items():
                    paths.setdefault(leaf_name, []).extend(matches)
            else:
                paths.setdefault(item.name.upper(), []).append((child_expr, item))
        return paths

    source_paths = leaf_paths(
        source_root, normalize_data_reference(source_group, variable_map), set()
    )
    target_paths = leaf_paths(
        target_root, normalize_data_reference(target_group, variable_map), set()
    )
    assignments: list[str] = []
    for leaf_name in sorted(source_paths.keys() & target_paths.keys()):
        if leaf_name == "FILLER":
            continue
        if len(source_paths[leaf_name]) != 1 or len(target_paths[leaf_name]) != 1:
            continue
        source_expr, source_var = source_paths[leaf_name][0]
        target_expr, target_var = target_paths[leaf_name][0]
        source_pic = (source_var.pic or "").upper()
        target_pic = (target_var.pic or "").upper()
        if (
            "9" not in source_pic
            or "9" not in target_pic
            or any(char in source_pic + target_pic for char in ("X", "A"))
        ):
            continue
        expression = f"{target_expr} {operator} {source_expr}"
        expression = fit_numeric_expression(expression, target_var.name, {target_var.name.upper(): target_var})
        assignments.append(f"{target_expr} = {expression}")
    return assignments


def split_move_clause(text: str) -> Optional[tuple[str, str]]:
    """Split a MOVE body at its TO keyword, ignoring quoted literals and subscripts."""
    quote: Optional[str] = None
    depth = 0
    i = 0
    while i < len(text):
        char = text[i]
        if quote is not None:
            if char == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 2].upper() == "TO":
            before_ok = i > 0 and text[i - 1].isspace()
            after_ok = i + 2 < len(text) and text[i + 2].isspace()
            if before_ok and after_ok:
                source = text[:i].strip()
                targets = text[i + 2:].strip()
                if source and targets:
                    return source, targets
        i += 1
    return None



def _consume_inspect_reference(text: str):
    text = text.lstrip()
    match = re.match(rf"^({DATA_REF_PATTERN})", text, flags=re.IGNORECASE)
    if not match:
        return None, text
    return match.group(1).strip(), text[match.end():].lstrip()


def _consume_inspect_operand(text: str):
    text = text.lstrip()
    literal = re.match(
        r"""^(?:"(?:[^"]|"")*"|'(?:[^']|'')*'|[+-]?\d+(?:\.\d+)?)""",
        text,
    )
    if literal:
        return literal.group(0), text[literal.end():].lstrip()
    return _consume_inspect_reference(text)


def _consume_inspect_range(text: str):
    before = None
    after = None
    remaining = text.strip()
    while True:
        marker = re.match(r"^(BEFORE|AFTER)\s+(?:INITIAL\s+)?", remaining, flags=re.IGNORECASE)
        if not marker:
            break
        operand, tail = _consume_inspect_operand(remaining[marker.end():])
        if operand is None:
            return None
        key = marker.group(1).upper()
        if key == "BEFORE":
            if before is not None:
                return None
            before = operand
        else:
            if after is not None:
                return None
            after = operand
        remaining = tail.strip()
    return before, after, remaining


def _translate_inspect_tally_replace(stmt: str, variables=None):
    """Translate the INSPECT TALLYING/REPLACING phrase subset with ranges."""
    s = stmt.strip().rstrip(".").strip()
    simple_tally = re.fullmatch(
        rf"INSPECT\s+({DATA_REF_PATTERN})\s+TALLYING\s+({DATA_REF_PATTERN})\s+FOR\s+ALL\s+(.+?)(?:\s+END-INSPECT)?",
        s,
        flags=re.IGNORECASE,
    )
    if simple_tally:
        operand, tail = _consume_inspect_operand(simple_tally.group(3))
        if operand is not None and not tail.strip():
            return None
    simple_replace = re.fullmatch(
        r"""INSPECT\s+[A-Za-z0-9-]+\s+REPLACING\s+ALL\s+("(?:[^"]|"")*"|'(?:[^']|'')*')\s+BY\s+("(?:[^"]|"")*"|\'(?:[^\']|\'\')*\')(?:\s+END-INSPECT)?""",
        s,
        flags=re.IGNORECASE,
    )
    if simple_replace:
        return None

    head = re.match(rf"^INSPECT\s+({DATA_REF_PATTERN})\s+(.+)$", s, flags=re.IGNORECASE)
    if not head:
        return None
    source = head.group(1).strip()
    remaining = re.sub(r"\s+END-INSPECT\s*$", "", head.group(2).strip(), flags=re.IGNORECASE).strip()
    tally_entries = []
    replace_entries = []
    variable_map = variables or {}

    if re.match(r"^TALLYING\b", remaining, flags=re.IGNORECASE):
        remaining = re.sub(r"^TALLYING\b", "", remaining, count=1, flags=re.IGNORECASE).strip()
        while remaining:
            counter, tail = _consume_inspect_reference(remaining)
            if counter is None:
                return None
            mode_match = re.match(r"^FOR\s+(CHARACTERS|ALL|LEADING)\b", tail, flags=re.IGNORECASE)
            if not mode_match:
                return None
            mode = mode_match.group(1).upper()
            tail = tail[mode_match.end():].strip()
            operand = None
            if mode != "CHARACTERS":
                operand, tail = _consume_inspect_operand(tail)
                if operand is None:
                    return None
            parsed_range = _consume_inspect_range(tail)
            if parsed_range is None:
                return None
            before, after, remaining = parsed_range
            tally_entries.append((counter, mode, operand, before, after))
            remaining = remaining.strip()
            if not remaining or re.match(r"^REPLACING\b", remaining, flags=re.IGNORECASE):
                break

    if re.match(r"^REPLACING\b", remaining, flags=re.IGNORECASE):
        remaining = re.sub(r"^REPLACING\b", "", remaining, count=1, flags=re.IGNORECASE).strip()
        while remaining:
            mode_match = re.match(r"^(CHARACTERS|ALL|LEADING|FIRST)\b", remaining, flags=re.IGNORECASE)
            if not mode_match:
                return None
            mode = mode_match.group(1).upper()
            tail = remaining[mode_match.end():].strip()
            old_operand = None
            if mode != "CHARACTERS":
                old_operand, tail = _consume_inspect_operand(tail)
                if old_operand is None:
                    return None
            by_match = re.match(r"^BY\b", tail, flags=re.IGNORECASE)
            if not by_match:
                return None
            new_operand, tail = _consume_inspect_operand(tail[by_match.end():])
            if new_operand is None:
                return None
            parsed_range = _consume_inspect_range(tail)
            if parsed_range is None:
                return None
            before, after, remaining = parsed_range
            replace_entries.append((mode, old_operand, new_operand, before, after))
            remaining = remaining.strip()

    if remaining or (not tally_entries and not replace_entries):
        return None

    def expression(raw):
        return translate_literal(raw, variable_map) if raw is not None else "None"

    tally_specs = "[" + ", ".join(
        f"({mode!r}, {expression(operand)}, {expression(before)}, {expression(after)})"
        for _, mode, operand, before, after in tally_entries
    ) + "]"
    replace_specs = "[" + ", ".join(
        f"({mode!r}, {expression(old)}, {expression(new)}, {expression(before)}, {expression(after)})"
        for mode, old, new, before, after in replace_entries
    ) + "]"
    source_expr = translate_literal(source, variable_map)
    lines = [
        f"_cobol_inspect_value, _cobol_inspect_counts = _cobol_inspect(str({source_expr}), {tally_specs}, {replace_specs})"
    ]
    for index, (counter, _, _, _, _) in enumerate(tally_entries):
        counter_expr = normalize_data_reference(counter, variable_map)
        lines.append(emit_assignment(counter, f"int({counter_expr}) + _cobol_inspect_counts[{index}]", variable_map))
    if replace_entries:
        lines.append(emit_assignment(source, "_cobol_inspect_value", variable_map))
    return lines


def translate_statement(
    stmt: str,
    paragraphs: set[str],
    variables: Optional[dict[str, CobolVar]] = None,
    current_paragraph: Optional[str] = None,
    condition_names: Optional[dict[str, tuple[str, list[tuple[str, Optional[str]]]]]] = None,
) -> Optional[list[str]]:
    s = stmt.strip().rstrip(".").strip()
    if not s:
        return None
    upper = s.upper()

    if upper in ("STOP RUN", "STOP RUN."):
        return ["raise _CobolStopRun"]
    open_match = re.fullmatch(r"OPEN\s+(.+)", s, re.IGNORECASE)
    if open_match:
        clauses = re.split(r"(?<![\w-])(INPUT|OUTPUT|EXTEND|I-O)(?![\w-])", open_match.group(1), flags=re.IGNORECASE)
        mode = None
        operations = []
        modifiers = {"WITH", "NO", "REWIND", "LOCK", "SHARING", "ALL", "OTHER", "READ", "ONLY", "REVERSED"}
        for clause in clauses:
            token = clause.strip().upper()
            if token in {"INPUT", "OUTPUT", "EXTEND", "I-O"}:
                mode = token
                continue
            if mode:
                file_names = [name for name in re.findall(r"[A-Za-z0-9_-]+", clause) if name.upper() not in modifiers]
                operations.extend(f"_cobol_open({name.upper()!r}, {mode!r})" for name in file_names)
        if operations:
            return operations
    close_match = re.fullmatch(r"CLOSE\s+(.+)", s, re.IGNORECASE)
    if close_match:
        file_names = re.findall(r"[A-Za-z0-9_-]+", close_match.group(1))
        if file_names:
            return [f"_cobol_close({name.upper()!r})" for name in file_names]
    write_match = re.fullmatch(r"WRITE\s+([A-Za-z0-9_-]+)(?:\s+FROM\s+([A-Za-z0-9_-]+))?", s, re.IGNORECASE)
    if write_match:
        record_name, from_name = write_match.groups()
        return [f"_cobol_write({record_name.upper()!r}, {normalize_name(from_name) if from_name else None!r})"]



    # INITIALIZE resets elementary storage by category, not to its VALUE clause.
    initialize_prefix = re.match(r"INITIALIZE\s+", s, re.IGNORECASE)
    if initialize_prefix:
        target_and_clauses = s[initialize_prefix.end():].strip()
        with_filler = bool(re.search(r"\bWITH\s+FILLER\b", target_and_clauses, re.IGNORECASE))
        target_and_clauses = re.sub(r"\bWITH\s+FILLER\b", "", target_and_clauses, flags=re.IGNORECASE)
        target_and_clauses = re.sub(r"\s+END-INITIALIZE\s*$", "", target_and_clauses, flags=re.IGNORECASE)
        replacing_match = re.search(r"\s+REPLACING\b(.*)$", target_and_clauses, re.IGNORECASE)
        target = target_and_clauses[:replacing_match.start()].strip() if replacing_match else target_and_clauses
        variable_map = variables or {}
        root_name = target.split()[0].split("(")[0].upper()
        root = variable_map.get(root_name)
        if root is None:
            return [f"# INITIALIZE no traducido: {s}"]

        replacing_values: dict[str, str] = {}
        if replacing_match:
            replacement_pattern = re.compile(
                r"""\b(ALPHABETIC|ALPHANUMERIC|NUMERIC|ALPHANUMERIC-EDITED|NUMERIC-EDITED)\s+DATA\s+BY\s+((?:"(?:[^"]|"")*"|'(?:[^']|'')*'|[+-]?\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]*))""",
                re.IGNORECASE,
            )
            for replacement in replacement_pattern.finditer(replacing_match.group(1)):
                replacing_values[replacement.group(1).upper()] = replacement.group(2)

        def initial_storage_value(variable: CobolVar) -> str:
            pic = (variable.pic or "").upper()
            category = "NUMERIC" if "9" in pic else (
                "ALPHABETIC" if "A" in pic and "X" not in pic else "ALPHANUMERIC"
            )
            replacement = replacing_values.get(category)
            if replacement is None and category == "ALPHABETIC":
                replacement = replacing_values.get("ALPHANUMERIC")
            if replacement is not None:
                value = translate_literal(replacement, variable_map)
                if any(char in pic for char in ("X", "A")):
                    width = pic_character_count(pic)
                    return f"str({value})[:{width}].ljust({width})" if width else f"str({value})"
                return value
            if variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
                width = pic_character_count(variable.pic)
                return repr(" " * width) if width else repr("")
            if variable.pic and "V" in variable.pic.upper():
                return "0.0"
            if variable.pic and "9" in variable.pic.upper():
                return "0"
            return "{}"

        target_expr = normalize_data_reference(target, variable_map)
        has_explicit_subscript = bool(re.search(r"\(\s*[^)]*\)", target))
        assignments: list[str] = []
        if not root.is_group:
            value = initial_storage_value(root)
            if root.is_array and not has_explicit_subscript:
                value = f"[{value}] * {root.occurs}" if root.occurs else "[]"
            assignments.append(f"{target_expr} = {value}")
        else:
            def initialize_group(group: CobolVar, group_expr: str, ancestors: set[str]) -> None:
                if group.name.upper() in ancestors:
                    return
                next_ancestors = ancestors | {group.name.upper()}
                children = [
                    child for child in variable_map.values()
                    if child.parent_name and child.parent_name.upper() == group.name.upper()
                ]
                for child in children:
                    # COBOL INITIALIZE skips FILLER unless WITH FILLER is explicit.
                    if child.name.upper().startswith("FILLER-") and not with_filler:
                        continue
                    child_expr = f"{group_expr}[{normalize_name(child.name)!r}]"
                    if child.is_group:
                        if child.is_array:
                            for index in range(child.occurs or 0):
                                initialize_group(child, f"{child_expr}[{index}]", next_ancestors)
                        else:
                            initialize_group(child, child_expr, next_ancestors)
                        continue
                    value = initial_storage_value(child)
                    if child.is_array:
                        value = f"[{value}] * {child.occurs}" if child.occurs else "[]"
                    assignments.append(f"{child_expr} = {value}")

            if root.is_array:
                if has_explicit_subscript:
                    initialize_group(root, target_expr, set())
                else:
                    for index in range(root.occurs or 0):
                        initialize_group(root, f"{target_expr}[{index}]", set())
            else:
                initialize_group(root, target_expr, set())
        return assignments or [f"# INITIALIZE sin campos traducibles: {s}"]
    # The range-aware INSPECT parser performs several regular-expression parses.
    # Keep that cost off every non-INSPECT statement in large COBOL programs.
    if s[:7].upper() == "INSPECT" and (len(s) == 7 or s[7].isspace()):
        inspect_translation = _translate_inspect_tally_replace(s, variables)
        if inspect_translation is not None:
            return inspect_translation

    # INSPECT CONVERTING performs a character-position mapping on the
    # receiving data item. Reverse construction makes the first occurrence
    # of a repeated source character win, rather than Python dict's last one.
    converting_match = re.fullmatch(
        rf"INSPECT\s+({DATA_REF_PATTERN})\s+CONVERTING\s+(.+?)\s+TO\s+(.+?)(?:\s+END-INSPECT)?",
        s,
        re.IGNORECASE,
    )
    if converting_match:
        source, from_operand, to_operand = (
            part.strip() for part in converting_match.groups()
        )
        variable_map = variables or {}
        source_expr = translate_literal(source, variable_map)
        from_expr = translate_literal(from_operand, variable_map)
        to_expr = translate_literal(to_operand, variable_map)
        converted_expr = (
            f"(lambda _s, _f, _t: str(_s).translate("
            f"{{ord(_f[_i]): _t[_i] for _i in range(min(len(_f), len(_t)) - 1, -1, -1)}}))"
            f"({source_expr}, str({from_expr}), str({to_expr}))"
        )
        return [emit_assignment(source, converted_expr, variable_map)]

    # INSPECT TALLYING FOR ALL counts non-overlapping occurrences of one
    # operand and adds that count to the receiving numeric item.
    tally_match = re.fullmatch(
        rf"INSPECT\s+({DATA_REF_PATTERN})\s+TALLYING\s+({DATA_REF_PATTERN})\s+FOR\s+ALL\s+(.+?)(?:\s+END-INSPECT)?",
        s,
        re.IGNORECASE,
    )
    if tally_match:
        source, counter, tally_operand = (part.strip() for part in tally_match.groups())
        variable_map = variables or {}
        source_expr = translate_literal(source, variable_map)
        operand_expr = translate_literal(tally_operand, variable_map)
        counter_expr = normalize_data_reference(counter, variable_map)
        if tally_operand.upper() == "CHARACTERS":
            # CHARACTERS is a COBOL tallying figurative operand, not a data name.
            # Count the complete inspected item, including fixed-width trailing spaces.
            value_expr = f"int({counter_expr}) + len(str({source_expr}))"
        else:
            value_expr = (
                f"int({counter_expr}) + (str({source_expr}).count(str({operand_expr})) "
                f"if str({operand_expr}) else 0)"
            )
        return [emit_assignment(counter, value_expr, variable_map)]

    # ALTER changes the destination of a later GO TO to the altered paragraph.
    m = re.fullmatch(r"ALTER\s+([A-Za-z0-9_-]+)\s+TO\s+PROCEED\s+TO\s+([A-Za-z0-9_-]+)", s, re.IGNORECASE)
    if m:
        altered, target = (part.upper() for part in m.groups())
        if altered in paragraphs and target in paragraphs:
            return [f"_cobol_alter_targets[{altered!r}] = {target!r}"]
        return [f"# COBOL no traducido: {s}"]

    # GO TO ... DEPENDING ON uses ordinal (1-based) selection. An out-of-range
    # selector performs no transfer and execution continues with the next statement.
    m = re.fullmatch(
        r"GO\s+TO\s+([A-Za-z0-9_-]+(?:\s+[A-Za-z0-9_-]+)*)\s+DEPENDING\s+ON\s+([A-Za-z0-9_-]+)",
        s, re.IGNORECASE,
    )
    if m:
        targets = [item.upper() for item in m.group(1).split()]
        selector = normalize_data_reference(m.group(2), variables)
        if targets and all(target in paragraphs for target in targets):
            choices = ", ".join(repr(target) for target in targets)
            return [
                f"if 1 <= int({selector}) <= {len(targets)}:",
                f"raise _CobolGoTo(({choices})[int({selector}) - 1])",
            ]
        return [f"# COBOL no traducido: {s}"]

    m = re.fullmatch(r"GO\s+TO\s+([A-Za-z0-9_-]+)", s, re.IGNORECASE)
    if m:
        target = m.group(1).upper()
        if target in paragraphs:
            # ALTER redirects the unconditional GO TO inside the altered
            # paragraph, not every GO TO whose target happens to be that paragraph.
            source = current_paragraph.upper() if current_paragraph else ""
            return [f"raise _CobolGoTo(_cobol_alter_targets.get({source!r}, {target!r}))"]
        return [f"# COBOL no traducido: {s}"]
    if upper == "EXIT PARAGRAPH":
        return ["return"]

    if upper.startswith("EXIT PROGRAM") or upper == "GOBACK":
        return ["return"]
    if upper in ("CONTINUE", "EXIT"):
        return ["pass"]

    # Basic UNSTRING support for a single delimiter and multiple receiving fields.
    if upper.startswith("UNSTRING "):
        unstring_text = re.sub(r"\s+END-UNSTRING\s*$", "", s, flags=re.IGNORECASE).strip()
        delimiter_match = re.search(r"\s+DELIMITED\s+BY\s+", unstring_text, re.IGNORECASE)
        if delimiter_match:
            into_match = re.search(
                r"\s+INTO\s+",
                unstring_text[delimiter_match.end():],
                re.IGNORECASE,
            )
            if into_match:
                into_start = delimiter_match.end() + into_match.start()
                source = unstring_text[len("UNSTRING "):delimiter_match.start()].strip()
                delimiter_text = unstring_text[delimiter_match.end():into_start].strip()
                targets_and_options = unstring_text[into_start + into_match.end() - into_match.start():].strip()
                tally_match = re.search(rf"\bTALLYING\s+IN\s+({DATA_REF_PATTERN})", targets_and_options, re.IGNORECASE)
                pointer_match = re.search(rf"\bWITH\s+POINTER\s+({DATA_REF_PATTERN})", targets_and_options, re.IGNORECASE)
                delimiter_in_match = re.search(rf"\bDELIMITER\s+IN\s+({DATA_REF_PATTERN})", targets_and_options, re.IGNORECASE)
                count_in_match = re.search(rf"\bCOUNT\s+IN\s+({DATA_REF_PATTERN})", targets_and_options, re.IGNORECASE)
                targets_text = re.split(
                    r"\s+(?:DELIMITER\s+IN|COUNT\s+IN|TALLYING\s+IN|WITH\s+POINTER|ON\s+OVERFLOW|NOT\s+ON\s+OVERFLOW)\b",
                    targets_and_options,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0].strip()
                targets = split_cobol_items(targets_text)
                if targets:
                    variable_map = variables or {}
                    all_delimiters = bool(re.match(r"^\s*ALL\b", delimiter_text, re.IGNORECASE))
                    delimiter_parts = [
                        part for part in split_cobol_items(
                            re.sub(r"^\s*ALL\s+", "", delimiter_text, flags=re.IGNORECASE)
                        ) if part.upper() != "OR"
                    ]
                    delimiter = delimiter_parts[0] if delimiter_parts else delimiter_text
                    delimiter_exprs = []
                    for delimiter_part in delimiter_parts or [delimiter]:
                        if delimiter_part.upper() in ("SPACE", "SPACES"):
                            delimiter_exprs.append(repr(" "))
                        elif delimiter_part.upper() in ("ZERO", "ZEROS", "ZEROES"):
                            delimiter_exprs.append(repr("0"))
                        else:
                            delimiter_exprs.append(translate_literal(delimiter_part, variable_map))
                    delimiter_expr = delimiter_exprs[0] if delimiter_exprs else "''"
                    source_expr = translate_literal(source, variable_map)
                    if len(delimiter_exprs) > 1:
                        delimiter_list = "[" + ", ".join(delimiter_exprs) + "]"
                        suffix = r")+" if all_delimiters else r")"
                        split_expr = (
                            f"re.split(r'(?:' + '|'.join(re.escape(str(_d)) "
                            f"for _d in {delimiter_list}) + {suffix!r}, str({source_expr}))"
                        )
                        has_delimiter = f"any(str(_d) for _d in {delimiter_list})"
                    elif all_delimiters:
                        split_expr = f"re.split(r'(?:' + re.escape(str({delimiter_expr})) + r')+', str({source_expr}))"
                        has_delimiter = f"str({delimiter_expr})"
                    else:
                        split_expr = f"str({source_expr}).split(str({delimiter_expr}))"
                        has_delimiter = f"str({delimiter_expr})"
                    lines = [
                        f"_cobol_unstring_parts = ({split_expr} "
                        f"if {has_delimiter} else [str({source_expr})])"
                    ]
                    for index, target in enumerate(targets):
                        target_base = re.match(r"[A-Za-z0-9_-]+", target)
                        target_var = variable_map.get(target_base.group(0).upper()) if target_base else None
                        value = f"(_cobol_unstring_parts[{index}] if len(_cobol_unstring_parts) > {index} else '')"
                        if target_var is not None and target_var.pic:
                            pic = target_var.pic.upper()
                            if any(char in pic for char in ("X", "A")):
                                width = pic_character_count(pic)
                                value = f"str({value})[:{width}].ljust({width})"
                            elif "9" in pic:
                                value = f"(int(float({value})) if str({value}).strip() else 0)"
                        lines.append(emit_assignment(target, value, variable_map))
                    if len(targets) == 1 and len(delimiter_exprs) == 1 and not all_delimiters:
                        lines.append(f"_cobol_unstring_source = str({source_expr})")
                        lines.append(f"_cobol_unstring_delimiter = str({delimiter_expr})")
                        lines.append("_cobol_unstring_position = _cobol_unstring_source.find(_cobol_unstring_delimiter) if _cobol_unstring_delimiter else -1")
                        lines.append("_cobol_unstring_count = len(_cobol_unstring_parts[0]) if _cobol_unstring_parts else 0")
                        if delimiter_in_match:
                            delimiter_target = delimiter_in_match.group(1).strip()
                            delimiter_value = "(_cobol_unstring_delimiter if _cobol_unstring_position >= 0 else '')"
                            lines.append(emit_assignment(delimiter_target, delimiter_value, variable_map))
                        if count_in_match:
                            count_target = count_in_match.group(1).strip()
                            lines.append(emit_assignment(count_target, "_cobol_unstring_count", variable_map))
                    if tally_match:
                        tally = normalize_data_reference(tally_match.group(1), variable_map)
                        lines.append(f"{tally} = min(len(_cobol_unstring_parts), {len(targets)})")
                    return lines
        return [f"# UNSTRING no traducido: {s}"]

    # Basic STRING ... DELIMITED BY ... INTO support. Each sending item is
    # copied up to its delimiter (or in full for DELIMITED BY SIZE).
    if upper.startswith("STRING "):
        string_text = re.sub(r"\s+END-STRING\s*$", "", s, flags=re.IGNORECASE).strip()
        into_match = re.search(r"\s+INTO\s+", string_text, re.IGNORECASE)
        if into_match:
            sending_text = string_text[len("STRING "):into_match.start()].strip()
            target_options = string_text[into_match.end():].strip()
            target_match = re.match(rf"({DATA_REF_PATTERN})", target_options, re.IGNORECASE)
            if target_match:
                target = target_match.group(1).strip()
                options = target_options[target_match.end():]
                pointer_match = re.search(
                    rf"\bWITH\s+POINTER\s+({DATA_REF_PATTERN})",
                    options,
                    re.IGNORECASE,
                )
                pointer = pointer_match.group(1).strip() if pointer_match else None
                variable_map = variables or {}
                target_base = re.match(r"[A-Za-z0-9_-]+", target)
                target_var = variable_map.get(target_base.group(0).upper()) if target_base else None

                sending_items: list[tuple[str, str]] = []
                item_pattern = re.compile(
                    r"""(.+?)\s+DELIMITED\s+BY\s+("(?:[^"]|"")*"|'(?:[^']|'')*'|SIZE|SPACES?|ZEROS?|[A-Za-z][A-Za-z0-9_-]*)""",
                    re.IGNORECASE,
                )
                cursor = 0
                for item_match in item_pattern.finditer(sending_text):
                    item_source = item_match.group(1).strip()
                    delimiter = item_match.group(2).strip()
                    if item_source:
                        # COBOL permits several sending operands to share a
                        # trailing DELIMITED BY phrase. Split those operands
                        # individually; otherwise e.g. STRING A " - up"
                        # DELIMITED BY SIZE becomes invalid Python (A " - up").
                        sending_items.extend(
                            (item, delimiter) for item in split_cobol_items(item_source)
                        )
                    cursor = item_match.end()
                if not sending_items:
                    # Keep the permissive fallback safe too: when a source
                    # omits or obscures DELIMITED BY, do not pass adjacent
                    # operands to translate_literal as one malformed token.
                    sending_items.extend(
                        (item, "SIZE") for item in split_cobol_items(sending_text)
                    )
                elif sending_text[cursor:].strip():
                    sending_items.extend(
                        (item, "SIZE")
                        for item in split_cobol_items(sending_text[cursor:].strip())
                    )

                pieces: list[str] = []
                for item_source, delimiter in sending_items:
                    expression = translate_literal(item_source, variable_map)
                    if delimiter.upper() == "SIZE":
                        pieces.append(f"str({expression})")
                    else:
                        if delimiter.upper() in ("SPACE", "SPACES"):
                            delimiter_expr = repr(" ")
                        elif delimiter.upper() in ("ZERO", "ZEROS"):
                            delimiter_expr = repr("\x00")
                        else:
                            delimiter_expr = translate_literal(delimiter, variable_map)
                        pieces.append(
                            f"(str({expression}).split(str({delimiter_expr}), 1)[0] "
                            f"if str({delimiter_expr}) else str({expression}))"
                        )
                value_expr = "''.join([" + ", ".join(pieces) + "])"
                target_expr = normalize_data_reference(target, variable_map)
                if target_var is not None and target_var.pic and any(
                    char in target_var.pic.upper() for char in ("X", "A")
                ):
                    width = pic_character_count(target_var.pic)
                    if pointer:
                        pointer_expr = normalize_data_reference(pointer, variable_map)
                        start_index = f"max(int({pointer_expr}) - 1, 0)"
                        written_length = f"min(len(str({value_expr})), max({width} - {start_index}, 0))"
                        assignment = (
                            f"{target_expr} = str({target_expr})[:{start_index}] + "
                            f"str({value_expr})[:{written_length}] + "
                            f"str({target_expr})[{start_index} + ({written_length}):]"
                        )
                        pointer_assignment = f"{pointer_expr} = int({pointer_expr}) + ({written_length})"
                        return [assignment, pointer_assignment]
                    value_expr = f"str({value_expr})[:{width}].ljust({width})"
                return [emit_assignment(target, value_expr, variable_map)]
        return [f"# STRING no traducido: {s}"]

    m = re.match(r"DISPLAY\s+(.+)", s, re.IGNORECASE)
    if m:
        display_operands = m.group(1).strip()
        # UPON SYSERR/STDERR routes DISPLAY to the process error stream.
        device_match = re.search(r"\s+UPON\s+([A-Za-z0-9_-]+)\s*$", display_operands, re.IGNORECASE)
        device = device_match.group(1).upper() if device_match else ""
        if device_match:
            display_operands = display_operands[:device_match.start()].rstrip()
        no_advancing = bool(
            re.search(r"\s+(?:WITH\s+)?NO\s+ADVANCING\s*$", display_operands, re.IGNORECASE)
        )
        if no_advancing:
            display_operands = re.sub(
                r"\s+(?:WITH\s+)?NO\s+ADVANCING\s*$", "", display_operands, flags=re.IGNORECASE
            ).rstrip()
        screen_match = re.fullmatch(
            r"\(\s*(?P<line>[^,()]+)\s*,\s*(?P<column>[^,()]+)\s*\)\s*(?P<body>.*)",
            display_operands,
            re.IGNORECASE | re.DOTALL,
        )
        if screen_match is None:
            screen_match = re.fullmatch(
                r"\(\s*(?P<line>[^()]+)\s*\)\s+\(\s*(?P<column>[^()]+)\s*\)\s*(?P<body>.*)",
                display_operands,
                re.IGNORECASE | re.DOTALL,
            )
        if screen_match:
            line_expr = translate_literal(screen_match.group("line").strip(), variables)
            column_expr = translate_literal(screen_match.group("column").strip(), variables)
            screen_body = screen_match.group("body").strip()
            erase_mode = None
            erase_match = re.match(
                r"^ERASE(?:\s+(SCREEN|LINE|EOL|EOS|END\s+OF\s+LINE|END\s+OF\s+SCREEN))?(?:\s+|$)",
                screen_body,
                re.IGNORECASE,
            )
            if erase_match:
                raw_erase_mode = (erase_match.group(1) or "SCREEN").upper()
                erase_mode = {
                    "END OF LINE": "EOL",
                    "END OF SCREEN": "EOS",
                }.get(raw_erase_mode, raw_erase_mode)
                screen_body = screen_body[erase_match.end():].strip()
            screen_args = split_cobol_items(screen_body) if screen_body else []
            screen_items = ", ".join(
                translate_display_item(item, variables or {}) for item in screen_args
            )
            screen_value = f"''.join([{screen_items}])" if screen_args else "''"
            return [
                f"_cobol_screen_display({line_expr}, {column_expr}, {screen_value}, {erase_mode!r})"
            ]
        args = split_cobol_items(display_operands)
        # COBOL DISPLAY concatenates operands. Numeric DISPLAY items also
        # retain the zero-filled width specified by their PIC clause.
        items = ", ".join(
            translate_display_item(a, variables or {}) for a in args
        )
        stream = ", file=__import__('sys').stderr" if device in ("SYSERR", "STDERR") else ""
        if no_advancing:
            return [f'print("".join([{items}]), end=""{stream})']
        return [f'print("".join([{items}]){stream})']

    environment_accept = re.fullmatch(
        rf"ACCEPT\s+({DATA_REF_PATTERN})\s+FROM\s+ENVIRONMENT(?:-VALUE)?\s+(.+)",
        s,
        re.IGNORECASE,
    )
    if environment_accept:
        target, environment_name = environment_accept.groups()
        base_match = re.match(r"[A-Za-z0-9_-]+", target)
        target_var = (variables or {}).get(base_match.group(0).upper()) if base_match else None
        if target_var is None or not target_var.pic or not any(
            char in target_var.pic.upper() for char in ("X", "A")
        ):
            return [f"# ACCEPT FROM ENVIRONMENT no traducido (solo PIC X/A): {s}"]
        width = pic_character_count(target_var.pic)
        value_expr = f"__import__('os').environ.get(str({translate_literal(environment_name, variables)}), '')"
        if width:
            value_expr = f"str({value_expr})[:{width}].ljust({width})"
        return [emit_assignment(target, value_expr, variables)]

    m = re.match(rf"ACCEPT\s+({DATA_REF_PATTERN})$", s, re.IGNORECASE)
    if m:
        target = m.group(1)
        target_expr = normalize_data_reference(target, variables)
        base = re.match(r"[A-Za-z0-9_-]+", target)
        variable = variables.get(base.group(0).upper()) if base and variables else None
        if variable is None or not variable.pic:
            return [emit_assignment(target, "_cobol_input()", variables)]
        pic = variable.pic.upper()
        if any(char in pic for char in ("X", "A")):
            width = pic_character_count(pic)
            if width:
                return [emit_assignment(target, f"str(_cobol_input())[:{width}].ljust({width})", variables)]
            return [f"{target_expr} = _cobol_input()"]
        if "9" in pic:
            digits = pic_digit_count(pic)
            if "V" in pic:
                scale = pic_digit_count(pic.split("V", 1)[1])
                factor = 10 ** scale
                value = (
                    f"(-1 if float(_cobol_accept_value) < 0 else 1) * "
                    f"((int(abs(float(_cobol_accept_value)) * {factor}) % (10 ** {digits})) / {factor})"
                )
            elif "S" in pic:
                value = (
                    f"(-1 if int(_cobol_accept_value) < 0 else 1) * "
                    f"(abs(int(_cobol_accept_value)) % (10 ** {digits}))"
                )
            else:
                value = f"int(_cobol_accept_value) % (10 ** {digits})"
            return ["_cobol_accept_value = _cobol_input('0')", emit_assignment(target, value, variables)]
        return [f"{target_expr} = _cobol_input()"]

    # SET can initialize several index-names in one statement (SET I J K TO 1).
    multi_set = re.fullmatch(
        r"SET\s+([A-Za-z][A-Za-z0-9_-]*(?:\s+[A-Za-z][A-Za-z0-9_-]*)+)\s+TO\s+(.+)",
        s, re.IGNORECASE,
    )
    if multi_set:
        targets_text, source = multi_set.groups()
        source_expr = translate_literal(source, variables)
        return [
            emit_assignment(target, source_expr, variables)
            for target in targets_text.split()
        ]

    m = re.fullmatch(r"SET\s+([A-Za-z0-9_-]+)\s+TO\s+TRUE", s, re.IGNORECASE)
    if m and condition_names:
        condition = condition_names.get(m.group(1).upper())
        if condition and condition[1]:
            parent_name, allowed_values = condition
            return [emit_assignment(parent_name, translate_literal(allowed_values[0][0], variables), variables)]

    m = re.fullmatch(r"SET\s+([A-Za-z0-9_-]+)\s+(UP|DOWN)\s+BY\s+(.+)", s, re.IGNORECASE)
    if m:
        target, direction, step = m.groups()
        target_expr = normalize_data_reference(target, variables)
        step_expr = translate_expr(step, variables)
        operator = "+" if direction.upper() == "UP" else "-"
        return [emit_assignment(target, f"({target_expr} {operator} ({step_expr}))", variables)]

    m = re.fullmatch(rf"SET\s+({DATA_REF_PATTERN})\s+TO\s+(.+)", s, re.IGNORECASE)
    if m:
        target, source = m.groups()
        return [emit_assignment(target, translate_literal(source, variables), variables)]

    m = re.match(
        rf"MOVE\s+(?:CORRESPONDING|CORR)\s+({DATA_REF_PATTERN})\s+TO\s+({DATA_REF_PATTERN})$",
        s,
        re.IGNORECASE,
    )
    if m:
        source_group, target_group = m.groups()
        source_root = re.match(r"[A-Za-z0-9_-]+", source_group).group(0)
        target_root = re.match(r"[A-Za-z0-9_-]+", target_group).group(0)
        variable_map = variables or {}

        def leaf_paths(group_name: str, group_expr: str, ancestors: set[str]) -> dict[str, list[tuple[str, CobolVar]]]:
            paths: dict[str, list[tuple[str, CobolVar]]] = {}
            if group_name.upper() in ancestors:
                return paths
            next_ancestors = ancestors | {group_name.upper()}
            for item in variable_map.values():
                if (item.parent_name or "").upper() != group_name.upper():
                    continue
                child_expr = f"{group_expr}[{normalize_name(item.name)!r}]"
                if item.is_group:
                    nested = leaf_paths(item.name, child_expr, next_ancestors)
                    for leaf_name, matches in nested.items():
                        paths.setdefault(leaf_name, []).extend(matches)
                else:
                    paths.setdefault(item.name.upper(), []).append((child_expr, item))
            return paths

        source_paths = leaf_paths(source_root, normalize_data_reference(source_root, variable_map), set())
        target_paths = leaf_paths(target_root, normalize_data_reference(target_root, variable_map), set())
        assignments: list[str] = []
        for leaf_name in sorted(source_paths.keys() & target_paths.keys()):
            if len(source_paths[leaf_name]) != 1 or len(target_paths[leaf_name]) != 1:
                continue
            source_expr, _source_var = source_paths[leaf_name][0]
            target_expr, target_var = target_paths[leaf_name][0]
            value_expr = source_expr
            if target_var.pic and any(char in target_var.pic.upper() for char in ("X", "A")):
                width = pic_character_count(target_var.pic)
                if width:
                    value_expr = f"str({source_expr})[:{width}].ljust({width})"
            else:
                value_expr = fit_numeric_expression(source_expr, target_var.name, variable_map)
            assignments.append(f"{target_expr} = {value_expr}")
        return assignments or [f"# MOVE CORRESPONDING sin campos comunes traducibles: {source_root} TO {target_root}"]

    # COBOL MOVE permits several receiving identifiers: MOVE A TO B C.
    # Expand each receiver independently so PIC-width and group-storage rules
    # are applied exactly as they are for the existing single-target path.
    if upper.startswith("MOVE ") and not re.match(r"^MOVE\s+(?:CORRESPONDING|CORR)\b", s, re.IGNORECASE):
        split_clause = split_move_clause(s[5:].strip())
        if split_clause:
            source, target_text = split_clause
            targets = split_cobol_items(target_text)
            if len(targets) > 1 and all(
                re.fullmatch(DATA_REF_PATTERN, target, re.IGNORECASE)
                for target in targets
            ):
                variable_map = variables or {}
                assignments: list[str] = []
                for target in targets:
                    reference_modification = emit_reference_modification_move(source, target, variable_map)
                    if reference_modification is not None:
                        assignments.append(reference_modification)
                        continue
                    if is_subscripted_overlay_reference(target, variable_map):
                        value = translate_move_value(source, target, variable_map)
                        assignments.append(emit_assignment(target, value, variable_map))
                        continue
                    group_fill = translate_group_fill_move(source, target, variable_map)
                    if group_fill is not None:
                        assignments.extend(group_fill)
                        continue
                    group_move = translate_group_move(source, target, variable_map)
                    if group_move is not None:
                        assignments.extend(group_move)
                        continue
                    value = translate_move_value(source, target, variable_map)
                    assignments.append(emit_assignment(target, value, variable_map))
                return assignments

    m = re.match(rf"MOVE\s+(.+?)\s+TO\s+({DATA_REF_PATTERN})$", s, re.IGNORECASE)
    if m:
        source, target = m.groups()
        variable_map = variables or {}
        reference_modification = emit_reference_modification_move(source, target, variable_map)
        if reference_modification is not None:
            return [reference_modification]
        if is_subscripted_overlay_reference(target, variable_map):
            value = translate_move_value(source, target, variable_map)
            return [emit_assignment(target, value, variable_map)]
        group_fill = translate_group_fill_move(source, target, variable_map)
        if group_fill is not None:
            return group_fill
        group_move = translate_group_move(source, target, variable_map)
        if group_move is not None:
            return group_move
        value = translate_move_value(source, target, variable_map)
        return [emit_assignment(target, value, variables)]

    m = re.match(rf"COMPUTE\s+({DATA_REF_PATTERN})\s*=\s*(.+)", s, re.IGNORECASE)
    if m:
        target = m.group(1)
        target_expr = normalize_data_reference(target, variables)
        expression_source = re.split(
            r"\s+(?:NOT\s+)?ON\s+SIZE\s+ERROR\b",
            m.group(2),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        expression_source = re.sub(r"\s+END-COMPUTE\s*$", "", expression_source, flags=re.IGNORECASE)
        expression = translate_expr(expression_source, variables)
        return [emit_assignment(target, fit_numeric_expression(expression, target, variables or {}), variables)]

    # ADD/SUBTRACT CORRESPONDING operate field-by-field on matching numeric
    # elementary items; treating CORRESPONDING as an identifier silently
    # generates NameError at runtime on common record-processing programs.
    m = re.match(
        rf"ADD\s+(?:CORRESPONDING|CORR)\s+({DATA_REF_PATTERN})\s+TO\s+({DATA_REF_PATTERN})(?:\s+END-ADD)?$",
        s, re.IGNORECASE,
    )
    if m:
        assignments = emit_corresponding_arithmetic(m.group(1), m.group(2), "+", variables)
        return assignments or [f"# ADD CORRESPONDING sin campos numéricos comunes: {m.group(1)} TO {m.group(2)}"]

    m = re.match(
        rf"SUBTRACT\s+(?:CORRESPONDING|CORR)\s+({DATA_REF_PATTERN})\s+FROM\s+({DATA_REF_PATTERN})(?:\s+END-SUBTRACT)?$",
        s, re.IGNORECASE,
    )
    if m:
        assignments = emit_corresponding_arithmetic(m.group(1), m.group(2), "-", variables)
        return assignments or [f"# SUBTRACT CORRESPONDING sin campos numéricos comunes: {m.group(1)} FROM {m.group(2)}"]

    # Patch 4: ADD con múltiples operandos
    # ADD ... TO ... GIVING stores the sum in a separate receiving item.
    m = re.match(
        rf"ADD\s+(.+?)\s+TO\s+({DATA_REF_PATTERN})\s+GIVING\s+({DATA_REF_PATTERN})$",
        s, re.IGNORECASE,
    )
    if m:
        operands = split_cobol_items(m.group(1))
        sum_expr = " + ".join(translate_literal(o, variables) for o in operands)
        receiver = normalize_data_reference(m.group(2), variables)
        target = m.group(3)
        expression = f"{receiver} + ({sum_expr})"
        return [emit_assignment(target, fit_numeric_expression(expression, target, variables or {}), variables)]

    m = re.match(rf"ADD\s+(.+?)\s+TO\s+({DATA_REF_PATTERN})$", s, re.IGNORECASE)
    if m:
        operands = split_cobol_items(m.group(1))
        sum_expr = " + ".join(translate_literal(o, variables) for o in operands)
        target = m.group(2)
        target_expr = normalize_data_reference(target, variables)
        expression = f"{target_expr} + ({sum_expr})"
        return [emit_assignment(target, fit_numeric_expression(expression, target, variables or {}), variables)]

    m = re.match(rf"SUBTRACT\s+(.+?)\s+FROM\s+({DATA_REF_PATTERN})$", s, re.IGNORECASE)
    if m:
        operands = split_cobol_items(m.group(1))
        sum_expr = " + ".join(translate_literal(o, variables) for o in operands)
        target = m.group(2)
        target_expr = normalize_data_reference(target, variables)
        expression = f"{target_expr} - ({sum_expr})"
        return [emit_assignment(target, fit_numeric_expression(expression, target, variables or {}), variables)]

    m = re.match(rf"MULTIPLY\s+(.+?)\s+BY\s+({DATA_REF_PATTERN})$", s, re.IGNORECASE)
    if m:
        target = m.group(2)
        target_expr = normalize_data_reference(target, variables)
        expression = f"{target_expr} * ({translate_literal(m.group(1), variables)})"
        return [emit_assignment(target, fit_numeric_expression(expression, target, variables or {}), variables)]

    # DIVIDE supports INTO/BY, multiple INTO receivers, GIVING and REMAINDER.
    # Snapshot operands before writes: a receiving item may also be the divisor.
    divide_into = re.fullmatch(r"DIVIDE\s+(.+?)\s+INTO\s+(.+?)(?:\s+END-DIVIDE)?", s, re.IGNORECASE)
    if divide_into:
        divisor, receiving_text = divide_into.groups()
        variable_map = variables or {}
        giving = re.fullmatch(
            rf"(.+?)\s+GIVING\s+({ARITHMETIC_DATA_REF_PATTERN})(?:\s+REMAINDER\s+({ARITHMETIC_DATA_REF_PATTERN}))?(\s+ROUNDED)?",
            receiving_text,
            re.IGNORECASE,
        )
        divisor_expr = translate_literal(divisor, variable_map)
        if giving:
            dividend, target, remainder, rounded = giving.groups()
            quotient_expression = (
                "int((float(_cobol_divide_dividend) / float(_cobol_divide_divisor)) + "
                "(0.5 if (_cobol_divide_dividend / _cobol_divide_divisor) >= 0 else -0.5))"
                if rounded else
                "int(float(_cobol_divide_dividend) / float(_cobol_divide_divisor))"
            )
            return_lines = [
                f"_cobol_divide_dividend = {translate_literal(dividend, variable_map)}",
                f"_cobol_divide_divisor = {divisor_expr}",
                f"_cobol_divide_quotient = {quotient_expression}",
                emit_assignment(target, fit_numeric_expression("_cobol_divide_quotient", target, variable_map), variable_map),
            ]
            if remainder:
                remainder_expr = (
                    "int(float(_cobol_divide_dividend)) - "
                    "int(float(_cobol_divide_dividend) / float(_cobol_divide_divisor)) * "
                    "int(float(_cobol_divide_divisor))"
                )
                return_lines.append(
                    emit_assignment(remainder, fit_numeric_expression(remainder_expr, remainder, variable_map), variable_map)
                )
            return return_lines
        targets = split_cobol_items(receiving_text)
        if targets:
            return_lines = [f"_cobol_divide_divisor = {divisor_expr}"]
            for target in targets:
                target_expr = normalize_data_reference(target, variable_map)
                expression = f"int(float({target_expr}) / float(_cobol_divide_divisor))"
                return_lines.append(
                    emit_assignment(target, fit_numeric_expression(expression, target, variable_map), variable_map)
                )
            return return_lines

    divide_by = re.fullmatch(
        rf"DIVIDE\s+(.+?)\s+BY\s+(.+?)\s+GIVING\s+({ARITHMETIC_DATA_REF_PATTERN})(?:\s+REMAINDER\s+({ARITHMETIC_DATA_REF_PATTERN}))?(?:\s+END-DIVIDE)?",
        s,
        re.IGNORECASE,
    )
    if divide_by:
        dividend, divisor, target, remainder = divide_by.groups()
        variable_map = variables or {}
        return_lines = [
            f"_cobol_divide_dividend = {translate_literal(dividend, variable_map)}",
            f"_cobol_divide_divisor = {translate_literal(divisor, variable_map)}",
            "_cobol_divide_quotient = int(float(_cobol_divide_dividend) / float(_cobol_divide_divisor))",
            emit_assignment(target, fit_numeric_expression("_cobol_divide_quotient", target, variable_map), variable_map),
        ]
        if remainder:
            remainder_expr = (
                "int(float(_cobol_divide_dividend)) - "
                "int(float(_cobol_divide_dividend) / float(_cobol_divide_divisor)) * "
                "int(float(_cobol_divide_divisor))"
            )
            return_lines.append(
                emit_assignment(remainder, fit_numeric_expression(remainder_expr, remainder, variable_map), variable_map)
            )
        return return_lines

    # WITH TEST AFTER executes the paragraph/range before checking UNTIL.
    # Model this explicitly instead of translating it as a pre-test while loop.
    m = re.match(
        r"PERFORM\s+([A-Za-z0-9_-]+)(?:\s+(?:THRU|THROUGH)\s+([A-Za-z0-9_-]+))?"
        r"\s+WITH\s+TEST\s+AFTER\s+UNTIL\s+(.+)",
        s,
        re.IGNORECASE,
    )
    if m:
        start, end, condition = m.groups()
        if start.upper() in paragraphs and (end is None or end.upper() in paragraphs):
            action = (
                f"lambda: _cobol_perform_range({start.upper()!r}, {end.upper()!r})"
                if end else f"{normalize_name(start)}"
            )
            return [
                f"while not _cobol_test_after(lambda: ({translate_condition(condition, variables or {}, condition_names)}), {action}):",
                "pass",
            ]

    m = re.match(
        r"PERFORM\s+([A-Za-z0-9_-]+)\s+(?:THRU|THROUGH)\s+([A-Za-z0-9_-]+)\s+UNTIL\s+(.+)",
        s,
        re.IGNORECASE,
    )
    if m and m.group(1).upper() in paragraphs and m.group(2).upper() in paragraphs:
        start, end, condition = m.groups()
        return [
            f"while not ({translate_condition(condition, variables or {}, condition_names)}):",
            f"_cobol_perform_range({start.upper()!r}, {end.upper()!r})",
        ]

    m = re.match(
        r"PERFORM\s+([A-Za-z0-9_-]+)\s+(?:THRU|THROUGH)\s+([A-Za-z0-9_-]+)",
        s,
        re.IGNORECASE,
    )
    if m and m.group(1).upper() in paragraphs and m.group(2).upper() in paragraphs:
        return [f"_cobol_perform_range({m.group(1).upper()!r}, {m.group(2).upper()!r})"]

    m = re.match(r"PERFORM\s+([A-Za-z0-9_\-]+)\s+(\d+)\s+TIMES", s, re.IGNORECASE)
    if m and m.group(1).upper() in paragraphs:
        return [f"for _ in range({int(m.group(2))}):", f"{normalize_name(m.group(1))}()"]

    m = re.match(r"PERFORM\s+([A-Za-z0-9_\-]+)\s+UNTIL\s+(.+)", s, re.IGNORECASE)
    if m and m.group(1).upper() in paragraphs:
        return [
            f"while not ({translate_condition(m.group(2), variables or {}, condition_names)}):",
            f"{normalize_name(m.group(1))}()",
        ]

    m = re.match(r"PERFORM\s+([A-Za-z0-9_\-]+)", s, re.IGNORECASE)
    if m and m.group(1).upper() in paragraphs:
        return [f"{normalize_name(m.group(1))}()"]

    if upper.startswith("PERFORM"):
        return [f"# PERFORM no traducido: {s}"]

    return [f"# COBOL no traducido: {s}"]


def _numeric_pic_size_error_expression(
    value_expression: str,
    target: str,
    variables: dict[str, CobolVar],
) -> str:
    """Return a conservative overflow predicate for a simple numeric DISPLAY PIC."""
    target_match = re.match(r"([A-Za-z0-9_-]+)", target.strip())
    variable = variables.get(target_match.group(1).upper()) if target_match else None
    if variable is None or not variable.pic:
        return "False"
    pic = variable.pic.upper()
    if "9" not in pic or "P" in pic:
        return "False"
    digits = pic_digit_count(pic)
    if not digits:
        return "False"
    scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
    maximum = (10 ** digits - 1) / (10 ** scale)
    return f"(abs(float({value_expression})) > {maximum:.12g})"


def translate_divide_with_size_error(
    stmt: str,
    variables: Optional[dict[str, CobolVar]],
    indent: int,
    scope_id: int,
) -> Optional[list[str]]:
    """Translate DIVIDE INTO ... GIVING with ON/NOT ON SIZE ERROR branches."""
    text = stmt.strip().rstrip(".").strip()
    divide_into = re.fullmatch(
        r"DIVIDE\s+(.+?)\s+INTO\s+(.+?)(?:\s+END-DIVIDE)?",
        text,
        re.IGNORECASE,
    )
    if divide_into is None:
        return None
    divisor, receiving_text = divide_into.groups()
    giving = re.fullmatch(
        rf"(.+?)\s+GIVING\s+({ARITHMETIC_DATA_REF_PATTERN})(?:\s+REMAINDER\s+({ARITHMETIC_DATA_REF_PATTERN}))?(\s+ROUNDED)?",
        receiving_text,
        re.IGNORECASE,
    )
    if giving is None:
        return None

    dividend, target, remainder, rounded = giving.groups()
    variable_map = variables or {}
    suffix = f"_{scope_id}"
    dividend_name = f"_cobol_divide_dividend{suffix}"
    divisor_name = f"_cobol_divide_divisor{suffix}"
    quotient_name = f"_cobol_divide_quotient{suffix}"
    remainder_name = f"_cobol_divide_remainder{suffix}"
    size_error_name = f"_cobol_divide_size_error{suffix}"
    quotient_expression = (
        f"int((float({dividend_name}) / float({divisor_name})) + "
        f"(0.5 if ({dividend_name} / {divisor_name}) >= 0 else -0.5))"
        if rounded
        else f"int(float({dividend_name}) / float({divisor_name}))"
    )
    remainder_expression = (
        f"int(float({dividend_name})) - "
        f"int(float({dividend_name}) / float({divisor_name})) * "
        f"int(float({divisor_name}))"
    )
    overflow_terms = [
        _numeric_pic_size_error_expression(quotient_name, target, variable_map)
    ]
    if remainder:
        overflow_terms.append(
            _numeric_pic_size_error_expression(remainder_name, remainder, variable_map)
        )
    overflow_condition = " or ".join(overflow_terms) if overflow_terms else "False"

    prefix = "    " * indent
    level1 = "    " * (indent + 1)
    level2 = "    " * (indent + 2)
    lines = [
        prefix + f"{size_error_name} = False",
        prefix + f"{dividend_name} = {translate_literal(dividend, variable_map)}",
        prefix + f"{divisor_name} = {translate_literal(divisor, variable_map)}",
        prefix + f"if {divisor_name} == 0:",
        level1 + f"{size_error_name} = True",
        prefix + "else:",
        level1 + f"{quotient_name} = {quotient_expression}",
    ]
    if remainder:
        lines.append(level1 + f"{remainder_name} = {remainder_expression}")
    lines.extend([
        level1 + f"if {overflow_condition}:",
        level2 + f"{size_error_name} = True",
        level1 + "else:",
        level2 + emit_assignment(
            target,
            fit_numeric_expression(quotient_name, target, variable_map),
            variable_map,
        ),
    ])
    if remainder:
        lines.append(level2 + emit_assignment(
            remainder,
            fit_numeric_expression(remainder_name, remainder, variable_map),
            variable_map,
        ))
    return lines


def translate_nodes(
    nodes: list[Node],
    paragraphs: set[str],
    indent: int,
    variables: Optional[dict[str, CobolVar]] = None,
    current_paragraph: Optional[str] = None,
    condition_names: Optional[dict[str, tuple[str, list[tuple[str, Optional[str]]]]]] = None,
) -> list[str]:
    out: list[str] = []
    for node in nodes:
        if node.kind == "divide":
            prefix = "    " * indent
            size_error_name = f"_cobol_divide_size_error_{node.line}"
            lines = translate_divide_with_size_error(node.text, variables, indent, node.line)
            if lines is None:
                out.append(prefix + f"# DIVIDE ON SIZE ERROR no traducido: {node.text}")
                continue
            out.extend(lines)
            if node.then_branch:
                out.append(prefix + f"if {size_error_name}:")
                on_body = translate_nodes(
                    node.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names
                )
                if not on_body or all(not line.strip() or line.strip().startswith("#") for line in on_body):
                    on_body = ["    " * (indent + 1) + "pass"]
                out.extend(on_body)
            if node.else_branch:
                out.append(prefix + f"if not {size_error_name}:")
                not_on_body = translate_nodes(
                    node.else_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names
                )
                if not not_on_body or all(not line.strip() or line.strip().startswith("#") for line in not_on_body):
                    not_on_body = ["    " * (indent + 1) + "pass"]
                out.extend(not_on_body)

        elif node.kind == "stmt":
            lines = translate_statement(node.text, paragraphs, variables, current_paragraph, condition_names)
            if lines:
                opens_block = lines[0].rstrip().endswith(":")
                for i, line in enumerate(lines):
                    line_indent = indent + 1 if opens_block and i > 0 else indent
                    out.append("    " * line_indent + line.strip())

        elif node.kind == "read":
            read_match = re.match(r"^READ\s+([A-Za-z0-9_-]+)", node.text, re.IGNORECASE)
            if not read_match:
                out.append("    " * indent + f"# READ no traducido: {node.text}")
                continue
            file_name = read_match.group(1).upper()
            into_match = re.search(r"\bINTO\s+([A-Za-z0-9_-]+)", node.text, re.IGNORECASE)
            into_arg = repr(normalize_name(into_match.group(1))) if into_match else "None"
            prefix = "    " * indent
            read_result = f"_cobol_read_result_{node.line}"
            out.append(prefix + f"{read_result} = _cobol_read({file_name!r}, {into_arg})")
            out.append(prefix + f"if {read_result} is True:")
            success_body = translate_nodes(node.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
            if not success_body or all(not line.strip() or line.strip().startswith("#") for line in success_body):
                success_body = ["    " * (indent + 1) + "pass"]
            out.extend(success_body)
            out.append(prefix + f"elif {read_result} is False:")
            at_end_body = translate_nodes(node.else_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
            if not at_end_body or all(not line.strip() or line.strip().startswith("#") for line in at_end_body):
                at_end_body = ["    " * (indent + 1) + "pass"]
            out.extend(at_end_body)

        elif node.kind == "if":
            m = RE_IF_OPEN.match(node.text)
            if not m:
                out.append("    " * indent + f"# IF malformado: {node.text}")
                continue
            cond = translate_condition(m.group(1), variables, condition_names)
            out.append("    " * indent + f"if {cond}:")
            then_body = translate_nodes(node.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
            if not then_body:
                then_body = ["    " * (indent + 1) + "pass"]
            elif all(not line.strip() or line.strip().startswith("#") for line in then_body):
                then_body.append("    " * (indent + 1) + "pass")
            out.extend(then_body)
            if node.else_branch:
                out.append("    " * indent + "else:")
                else_body = translate_nodes(node.else_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                if not else_body:
                    else_body = ["    " * (indent + 1) + "pass"]
                elif all(not line.strip() or line.strip().startswith("#") for line in else_body):
                    else_body.append("    " * (indent + 1) + "pass")
                out.extend(else_body)

        elif node.kind == "perform_varying_inline":
            match = re.match(
                r"^PERFORM(?:\s+WITH\s+TEST\s+(BEFORE|AFTER))?\s+VARYING\s+([A-Za-z0-9_-]+)\s+FROM\s+(.+?)\s+BY\s+(.+?)\s+UNTIL\s+(.+)$",
                node.text,
                re.IGNORECASE,
            )
            if match:
                test_mode = match.group(1).upper() if match.group(1) else "BEFORE"
                index_token, start_text, step_text, condition_text = match.group(2, 3, 4, 5)
                index_expr = normalize_data_reference(index_token, variables)
                start_expr = translate_expr(start_text, variables)
                step_expr = translate_expr(step_text, variables)
                condition = translate_condition(condition_text, variables, condition_names)
                prefix = "    " * indent
                out.append(prefix + f"{index_expr} = {start_expr}")
                if test_mode == "AFTER":
                    out.append(prefix + "while True:")
                    body = translate_nodes(node.body, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                    if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
                        body = ["    " * (indent + 1) + "pass"]
                    out.extend(body)
                    increment = fit_numeric_expression(f"({index_expr} + ({step_expr}))", index_token, variables)
                    out.append("    " * (indent + 1) + f"{index_expr} = {increment}")
                    out.append("    " * (indent + 1) + f"if {condition}:")
                    out.append("    " * (indent + 2) + "break")
                else:
                    out.append(prefix + f"while not ({condition}):")
                    body = translate_nodes(node.body, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                    if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
                        body = ["    " * (indent + 1) + "pass"]
                    out.extend(body)
                    increment = fit_numeric_expression(f"({index_expr} + ({step_expr}))", index_token, variables)
                    out.append("    " * (indent + 1) + f"{index_expr} = {increment}")
            else:
                out.append("    " * indent + "# PERFORM VARYING no traducido: cabecera no reconocida")
        elif node.kind == "perform_until_inline":
            match = re.match(
                r"^PERFORM(?:\s+WITH\s+TEST\s+(BEFORE|AFTER))?\s+UNTIL\s+(.+)$",
                node.text,
                re.IGNORECASE,
            )
            test_mode = match.group(1).upper() if match and match.group(1) else "BEFORE"
            condition = translate_condition(match.group(2), variables, condition_names) if match else "True"
            prefix = "    " * indent
            if test_mode == "AFTER":
                out.append(prefix + "while True:")
                body = translate_nodes(node.body, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
                    body = ["    " * (indent + 1) + "pass"]
                out.extend(body)
                out.append("    " * (indent + 1) + f"if {condition}:")
                out.append("    " * (indent + 2) + "break")
            else:
                out.append(prefix + f"while not ({condition}):")
                body = translate_nodes(node.body, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
                    body = ["    " * (indent + 1) + "pass"]
                out.extend(body)

        elif node.kind == "perform_inline":
            # An inline PERFORM without TIMES/UNTIL executes its imperative
            # body once. It does not introduce a Python control-flow block,
            # so the body must retain the surrounding indentation.
            out.append("    " * indent + f"# PERFORM inline: {node.text}")
            body = translate_nodes(node.body, paragraphs, indent, variables, current_paragraph, condition_names)
            out.extend(body)

        elif node.kind == "perform_times_inline":
            match = re.match(r"^PERFORM\s+(\d+)\s+TIMES$", node.text, re.IGNORECASE)
            count = str(int(match.group(1))) if match else "0"
            out.append("    " * indent + f"for _ in range({count}):")
            body = translate_nodes(node.body, paragraphs, indent + 1, variables, condition_names=condition_names)
            if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
                body = ["    " * (indent + 1) + "pass"]
            out.extend(body)

        elif node.kind == "search_all":
            table_match = re.match(r"SEARCH\s+ALL\s+([A-Za-z0-9_-]+)", node.text, re.IGNORECASE)
            table_name = table_match.group(1).upper() if table_match else ""
            table = (variables or {}).get(table_name)
            when_branch = next((branch for branch in node.body if branch.kind == "when" and branch.text.upper() != "AT END"), None)
            at_end_branch = next((branch for branch in node.body if branch.kind == "when" and branch.text.upper() == "AT END"), None)
            key_match = re.match(r"([A-Za-z0-9_-]+)\s*\(\s*([A-Za-z0-9_-]+)\s*\)\s*=\s*(.+)", when_branch.text, re.IGNORECASE) if when_branch else None
            key_name = key_match.group(1).upper() if key_match else (table.ascending_key if table else None)
            index_name = key_match.group(2).upper() if key_match else (table.indexed_by if table else None)
            search_value = key_match.group(3).strip() if key_match else None
            if search_value is not None:
                # NEXT SENTENCE is a branch action, not part of the SEARCH key value.
                search_value = re.sub(
                    r"\s+NEXT\s+SENTENCE\s*$", "", search_value, flags=re.IGNORECASE
                )
            if table is None or not table.is_array or not table.is_group or not table.ascending_key or not key_match or key_name != table.ascending_key or not index_name:
                out.append("    " * indent + f"# SEARCH ALL no traducido: {node.text} (requiere tabla OCCURS con ASCENDING KEY y WHEN soportado)")
            else:
                table_expr = normalize_data_reference(table_name, variables)
                key_expr = lambda index: f"{table_expr}[{index}][{normalize_name(key_name)!r}]"
                target_expr = translate_literal(search_value, variables)
                size_expr = normalize_data_reference(table.depending_on, variables) if table.depending_on else str(table.occurs or 0)
                prefix = "    " * indent
                temp = f"_cobol_search_{node.line}"
                out.append(prefix + f"{temp}_size = min(max(0, int({size_expr})), {table.occurs or 0})")
                out.append(prefix + f"{temp}_lo = 0")
                out.append(prefix + f"{temp}_hi = {temp}_size")
                out.append(prefix + f"while {temp}_lo < {temp}_hi:")
                out.append(prefix + f"    {temp}_mid = ({temp}_lo + {temp}_hi) // 2")
                out.append(prefix + f"    if {key_expr(temp + '_mid')} < {target_expr}:")
                out.append(prefix + f"        {temp}_lo = {temp}_mid + 1")
                out.append(prefix + "    else:")
                out.append(prefix + f"        {temp}_hi = {temp}_mid")
                out.append(prefix + f"if {temp}_lo < {temp}_size and {key_expr(temp + '_lo')} == {target_expr}:")
                out.append(prefix + f"    {normalize_name(index_name)} = {temp}_lo + 1")
                branch_body = translate_nodes(when_branch.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                out.extend(branch_body or [prefix + "    pass"])
                out.append(prefix + "else:")
                end_body = translate_nodes(at_end_branch.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names) if at_end_branch else []
                out.extend(end_body or [prefix + "    pass"])

        elif node.kind == "evaluate":
            subject = node.text[len("EVALUATE"):].strip()
            numeric_test = re.fullmatch(r"(.+?)\s+(NOT\s+)?NUMERIC", subject, re.IGNORECASE)
            is_class_test = numeric_test is not None
            is_boolean = subject.upper() in ("TRUE", "FALSE") or is_class_test
            temp_name = f"_cobol_evaluate_{node.line}"
            numeric_condition = None
            if is_class_test:
                tested_value = translate_expr(numeric_test.group(1), variables)
                numeric_condition = f"str({tested_value}).strip().isdigit()"
                if numeric_test.group(2):
                    numeric_condition = f"not ({numeric_condition})"
            if not is_boolean:
                out.append("    " * indent + f"{temp_name} = {translate_expr(subject, variables)}")
            subject_base = re.match(r"[A-Za-z][A-Za-z0-9-]*", subject)
            subject_var = (variables or {}).get(subject_base.group(0).upper()) if subject_base else None
            subject_width = pic_character_count(subject_var.pic) if subject_var and subject_var.pic and any(ch in subject_var.pic.upper() for ch in ("X", "A")) else 0
            emitted = 0
            for branch in node.body:
                if branch.kind != "when":
                    out.append("    " * indent + f"# COBOL no traducido dentro de EVALUATE: {branch.text}")
                    continue
                choice = branch.text.strip()
                if choice.upper() == "OTHER":
                    condition = "True" if emitted == 0 else None
                    prefix = "if True:" if condition else "else:"
                else:
                    if is_boolean:
                        if is_class_test:
                            condition = numeric_condition or "False"
                            if choice.upper() == "FALSE":
                                condition = f"not ({condition})"
                            elif choice.upper() != "TRUE":
                                condition = translate_condition(choice, variables, condition_names)
                        else:
                            condition = translate_condition(choice, variables, condition_names)
                            if subject.upper() == "FALSE":
                                condition = f"not ({condition})"
                    elif re.search(r"\s+(?:THRU|THROUGH)\s+", choice, re.IGNORECASE):
                        low, high = re.split(r"\s+(?:THRU|THROUGH)\s+", choice, maxsplit=1, flags=re.IGNORECASE)
                        condition = (
                            f"{temp_name} >= {translate_expr(low, variables)} "
                            f"and {temp_name} <= {translate_expr(high, variables)}"
                        )
                    elif re.match(r"^(?:IS\b|NOT\b|EQUAL\b|GREATER\b|LESS\b|[<>=])", choice, re.IGNORECASE):
                        # EVALUATE subject WHEN supports relational selection
                        # objects such as WHEN IS GREATER THAN 5. Translate the
                        # full relation, using a COBOL-safe placeholder for the
                        # already-evaluated subject, then substitute its Python temp.
                        placeholder = f"COBOL-EVALUATE-{node.line}"
                        condition = translate_condition(
                            f"{placeholder} {choice}", variables, condition_names
                        )
                        placeholder_name = normalize_name(placeholder)
                        condition = rewrite_outside_literals(
                            condition,
                            lambda chunk: re.sub(
                                rf"\b{re.escape(placeholder_name)}\b",
                                temp_name,
                                chunk,
                            ),
                        )
                    else:
                        choice_value = decode_cobol_quoted_literal(choice)
                        if subject_width and choice_value is not None:
                            width = max(subject_width, len(choice_value))
                            condition = f"str({temp_name}).ljust({width}) == {choice_value.ljust(width)!r}"
                        else:
                            condition = f"{temp_name} == {translate_literal(choice, variables)}"
                    prefix = ("if " if emitted == 0 else "elif ") + condition + ":"
                out.append("    " * indent + prefix)
                branch_body = translate_nodes(branch.then_branch, paragraphs, indent + 1, variables, current_paragraph, condition_names)
                if not branch_body:
                    branch_body = ["    " * (indent + 1) + "pass"]
                elif all(not line.strip() or line.strip().startswith("#") for line in branch_body):
                    branch_body.append("    " * (indent + 1) + "pass")
                out.extend(branch_body)
                emitted += 1
            if emitted == 0:
                out.append("    " * indent + f"# EVALUATE sin WHEN: {node.text}")

        elif node.kind == "malformed":
            out.append("    " * indent + f"# COBOL estructura malformada: {node.text}")

    return out


def translate_paragraph(
    nodes: list[Node],
    paragraphs: set[str],
    variables: Optional[dict[str, CobolVar]] = None,
    current_paragraph: Optional[str] = None,
    condition_names: Optional[dict[str, tuple[str, list[tuple[str, Optional[str]]]]]] = None,
) -> list[str]:
    return translate_nodes(
        nodes, paragraphs, indent=1, variables=variables,
        current_paragraph=current_paragraph, condition_names=condition_names,
    )


def java_group_class_name(variable: CobolVar, variables: dict[str, CobolVar]) -> str:
    names = [variable.name]
    parent_name = variable.parent_name
    while parent_name and parent_name in variables:
        parent = variables[parent_name]
        names.append(parent.name)
        parent_name = parent.parent_name
    suffix = "".join(
        part[:1].upper() + part[1:].lower()
        for name in reversed(names)
        for part in re.split(r"[-_]+", name)
        if part
    )
    return "CobolGroup" + suffix


def java_data_reference(name: str, variables: dict[str, CobolVar]) -> str:
    text = name.strip()
    match = re.fullmatch(
        r"([A-Za-z0-9_-]+)(?:\(([A-Za-z0-9_-]+)\))?(?:\s+(?:OF|IN)\s+([A-Za-z0-9_-]+))?",
        text,
        re.IGNORECASE,
    )
    if not match:
        return normalize_java_name(text)
    field_name, subscript, qualifier = match.groups()
    if qualifier:
        expr = java_data_reference(qualifier, variables) + "." + normalize_java_name(field_name)
    else:
        variable = variables.get(field_name.upper())
        if variable is not None and variable.parent_name:
            expr = java_data_reference(variable.parent_name, variables) + "." + normalize_java_name(field_name)
        else:
            expr = normalize_java_name(field_name)
    if subscript:
        index = str(int(subscript) - 1) if subscript.isdigit() else f"{normalize_java_name(subscript)} - 1"
        expr += f".get({index})"
    return expr


def java_string_literal(value: str) -> str:
    # Java processes Unicode escapes before tokenization; use an octal escape for NUL.
    return json.dumps(value, ensure_ascii=False).replace(r"\u0000", r"\000")


def translate_java_literal(token: str, variables: dict[str, CobolVar]) -> str:
    t = token.strip()
    if not t:
        return '""'
    all_literal = decode_cobol_all_literal(t)
    if all_literal is not None:
        return java_string_literal(all_literal)
    quoted = decode_cobol_quoted_literal(t)
    if quoted is not None:
        return java_string_literal(quoted)
    if re.match(r"^[+-]?\d+(?:\.\d+)?$", t):
        return t
    if t.upper() in ("SPACE", "SPACES"):
        return java_string_literal(" ")
    if t.upper() in ("ZERO", "ZEROS", "ZEROES"):
        return "0"
    if t.upper() in ("LOW-VALUE", "LOW-VALUES"):
        return java_string_literal("\x00")
    if t.upper() in ("HIGH-VALUE", "HIGH-VALUES"):
        return java_string_literal("\xff")
    if t.upper() in ("QUOTE", "QUOTES"):
        return '"\\\""'
    if t.upper() == "TRUE":
        return "true"
    if t.upper() == "FALSE":
        return "false"
    return java_data_reference(t, variables)


def translate_java_expr(expr: str, variables: dict[str, CobolVar]) -> str:
    expr = re.sub(
        r"\b[A-Za-z][A-Za-z0-9_-]*(?:\([A-Za-z0-9_-]+\))?\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*",
        lambda match: java_data_reference(match.group(0), variables),
        expr,
        flags=re.IGNORECASE,
    )
    expr = re.sub(
        r"\b([A-Za-z][A-Za-z0-9_-]*)\(([A-Za-z0-9_-]+)\)",
        lambda match: java_data_reference(match.group(0), variables),
        expr,
    )
    token_pattern = r"""("(?:[^"]|"")*"|'(?:[^']|'')*'|[A-Za-z][A-Za-z0-9_-]*|\d+(?:\.\d+)?|<=|>=|<>|==|!=|[()+*/=<>&\[\]-]|\s+|.)"""
    out: list[str] = []
    for token in re.findall(token_pattern, expr):
        if token.startswith(('"', "'")):
            out.append(translate_java_literal(token, variables))
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", token):
            out.append(translate_java_literal(token, variables))
        else:
            out.append(token)
    return "".join(out).strip()


def translate_java_condition(condition: str, variables: dict[str, CobolVar]) -> str:
    text = condition.strip()
    string_comparison = re.fullmatch(
        r"""(?:(NOT)\s+)?([A-Za-z][A-Za-z0-9_-]*(?:\([A-Za-z0-9_-]+\))?(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*)?)\s*(IS\s+NOT\s+EQUAL\s+TO|NOT\s+EQUAL\s+TO|IS\s+EQUAL\s+TO|EQUAL\s+TO|==|=|!=|<>)\s*("(?:[^"]|"")*"|'(?:[^']|'')*')""",
        text,
        re.IGNORECASE,
    )
    if string_comparison:
        negation, left, operator, literal_token = string_comparison.groups()
        literal = decode_cobol_quoted_literal(literal_token)
        if literal is None:
            literal = literal_token[1:-1]
        base = re.match(r"[A-Za-z0-9_-]+", left.strip())
        variable = variables.get(base.group(0).upper()) if base else None
        if variable is not None and variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
            width = pic_character_count(variable.pic)
            comparison_width = max(width, len(literal))
            padded = literal.ljust(comparison_width)
            left_expr = java_data_reference(left, variables)
            if comparison_width > width:
                left_expr = f"fit(String.valueOf({left_expr}), {comparison_width})"
            equality = f"Objects.equals({left_expr}, {java_string_literal(padded)})"
            positive = operator in ("=", "==") or operator.upper().split() in (
                ["EQUAL", "TO"], ["IS", "EQUAL", "TO"]
            )
            result = equality if positive else "!(" + equality + ")"
            return "!(" + result + ")" if negation else result

    java_expressions: dict[str, str] = {}
    output_parts: list[str] = []
    code_chunk: list[str] = []
    i = 0
    while i < len(text):
        if text[i] not in ("'", '"'):
            code_chunk.append(text[i])
            i += 1
            continue
        quote = text[i]
        literal_start = i
        i += 1
        while i < len(text):
            if text[i] == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                i += 1
                break
            i += 1
        literal_token = text[literal_start:i]
        prefix = "".join(code_chunk)
        comparison = re.search(
            r"""(?:(NOT)\s+)?(?P<left>[A-Za-z][A-Za-z0-9_-]*(?:\([A-Za-z0-9_-]+\))?(?:\s+(?:OF|IN)\s+[A-Za-z][A-Za-z0-9_-]*)?)\s*(?P<op>IS\s+NOT\s+EQUAL\s+TO|NOT\s+EQUAL\s+TO|IS\s+EQUAL\s+TO|EQUAL\s+TO|IS\s+GREATER\s+THAN|GREATER\s+THAN|IS\s+LESS\s+THAN|LESS\s+THAN|==|=|!=|<>|<=|>=|<|>)\s*$""",
            prefix,
            re.IGNORECASE,
        )
        variable = None
        if comparison:
            base = re.match(r"[A-Za-z][A-Za-z0-9_-]*", comparison.group("left"))
            variable = variables.get(base.group(0).upper()) if base else None
        if comparison and variable and variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
            left = comparison.group("left")
            operator_text = " ".join(comparison.group("op").upper().split())
            negation = bool(comparison.group(1))
            literal = decode_cobol_quoted_literal(literal_token)
            if literal is None:
                literal = literal_token[1:-1]
            width = pic_character_count(variable.pic)
            comparison_width = max(width, len(literal))
            left_expr = java_data_reference(left, variables)
            if comparison_width > width:
                left_expr = f"fit(String.valueOf({left_expr}), {comparison_width})"
            right_expr = java_string_literal(literal.ljust(comparison_width))
            positive = operator_text in ("=", "==", "EQUAL TO", "IS EQUAL TO")
            negative = operator_text in ("!=", "<>", "NOT EQUAL TO", "IS NOT EQUAL TO")
            if positive or negative:
                expression = f"Objects.equals({left_expr}, {right_expr})"
                if negative:
                    expression = "!(" + expression + ")"
            else:
                relation = {
                    "<": "<", "LESS THAN": "<", "IS LESS THAN": "<",
                    ">": ">", "GREATER THAN": ">", "IS GREATER THAN": ">",
                    "<=": "<=", ">=": ">=",
                }.get(operator_text)
                if relation:
                    expression = f"{left_expr}.compareTo({right_expr}) {relation} 0"
                else:
                    expression = f"Objects.equals({left_expr}, {right_expr})"
            if negation:
                expression = "!(" + expression + ")"
            marker = f"COBOLJAVAEXPRTOKEN{len(java_expressions)}"
            java_expressions[marker.lower()] = expression
            output_parts.append(prefix[:comparison.start()])
            output_parts.append(marker)
            code_chunk = []
        else:
            output_parts.append(prefix)
            output_parts.append(literal_token)
            code_chunk = []
    output_parts.append("".join(code_chunk))
    text = "".join(output_parts)

    def rewrite(chunk: str) -> str:
        text = re.sub(r"\bIS\s+NOT\s+EQUAL\s+TO\b|\bNOT\s+EQUAL\s+TO\b", "!=", chunk, flags=re.IGNORECASE)
        text = re.sub(r"\bIS\s+EQUAL\s+TO\b|\bEQUAL\s+TO\b", "==", text, flags=re.IGNORECASE)
        text = re.sub(
            r"\bNOT\s+(.+?)(?=\s+\bAND\b|\s+\bOR\b|$)",
            r"!(\1)",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"\bIS\s+GREATER\s+THAN\b|\bGREATER\s+THAN\b", ">", text, flags=re.IGNORECASE)
        text = re.sub(r"\bIS\s+LESS\s+THAN\b|\bLESS\s+THAN\b", "<", text, flags=re.IGNORECASE)
        text = re.sub(r"\bAND\b", "&&", text, flags=re.IGNORECASE)
        text = re.sub(r"\bOR\b", "||", text, flags=re.IGNORECASE)
        text = re.sub(r"\bNOT\b", "!", text, flags=re.IGNORECASE)
        text = re.sub(r"(?<![!<>=])=(?!=)", "==", text).replace("<>", "!=")
        return text

    text = rewrite_outside_literals(text, rewrite)
    translated = translate_java_expr(text, variables)
    for marker, expression in java_expressions.items():
        translated = translated.replace(marker, expression)
    return translated


def java_type(variable: CobolVar, variables: dict[str, CobolVar]) -> str:
    if variable.is_group:
        base = java_group_class_name(variable, variables)
    elif variable.pic and "V" in variable.pic.upper():
        base = "double"
    elif variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
        base = "String"
    elif variable.pic and "9" in variable.pic.upper():
        base = "int"
    else:
        base = "Object"
    return f"List<{base}>" if variable.is_array else base


def java_field_default(variable: CobolVar, variables: dict[str, CobolVar]) -> str:
    if variable.is_array:
        count = variable.occurs or 0
        if count <= 0:
            return "new ArrayList<>()"
        element = CobolVar(
            level=variable.level,
            name=variable.name,
            pic=variable.pic,
            value=variable.value,
            is_group=variable.is_group,
        )
        item = java_field_default(element, variables)
        return "new ArrayList<>(Arrays.asList(" + ", ".join(item for _ in range(count)) + "))"
    if variable.is_group:
        return f"new {java_group_class_name(variable, variables)}()"
    pic = (variable.pic or "").upper()
    if any(char in pic for char in ("X", "A")):
        width = pic_character_count(pic)
        if variable.value is None:
            value = '""'
        else:
            all_literal = decode_cobol_all_literal(variable.value)
            if all_literal is not None:
                value = java_string_literal((all_literal * width)[:width])
            elif variable.value.upper() in ("SPACE", "SPACES"):
                value = java_string_literal(" " * width)
            elif variable.value.upper() in ("LOW-VALUE", "LOW-VALUES"):
                value = java_string_literal("\x00" * width)
            elif variable.value.upper() in ("HIGH-VALUE", "HIGH-VALUES"):
                value = java_string_literal("\xff" * width)
            else:
                value = translate_java_literal(variable.value, variables)
        return f"fit({value}, {width})" if width else value
    if variable.value is not None:
        return translate_java_literal(variable.value, variables)
    return "0.0" if "V" in pic else "0"


def java_assignment_statement(
    target: str,
    operator: str,
    value: str,
    variables: dict[str, CobolVar],
) -> str:
    """Emit assignment to a scalar field or a 1-based COBOL table element."""
    match = re.fullmatch(
        r"([A-Za-z0-9_-]+)\(([A-Za-z0-9_-]+)\)(?:\s+(?:OF|IN)\s+([A-Za-z0-9_-]+))?",
        target.strip(),
        re.IGNORECASE,
    )
    if not match:
        return f"{java_data_reference(target, variables)} {operator} {value};"
    field_name, subscript, qualifier = match.groups()
    collection_name = field_name + (f" OF {qualifier}" if qualifier else "")
    collection = java_data_reference(collection_name, variables)
    index = str(int(subscript) - 1) if subscript.isdigit() else f"{normalize_java_name(subscript)} - 1"
    if operator == "=":
        result = value
    else:
        symbol = {"+=": "+", "-=": "-", "*=": "*", "/=": "/"}.get(operator, "+")
        result = f"{collection}.get({index}) {symbol} ({value})"
    return f"{collection}.set({index}, {result});"


def translate_java_display_item(token: str, variables: dict[str, CobolVar]) -> str:
    base_match = re.match(r"[A-Za-z0-9_-]+", token)
    variable = variables.get(base_match.group(0).upper()) if base_match else None
    value = translate_java_literal(token, variables)
    if variable is not None and variable.pic and "9" in variable.pic.upper():
        pic = variable.pic.upper()
        digits = pic_digit_count(pic)
        scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
        return f"formatNumeric((double)({value}), {digits}, {scale})"
    return f"String.valueOf({value})"


def translate_java_statement(
    stmt: str,
    paragraphs: set[str],
    variables: dict[str, CobolVar],
) -> list[str]:
    text = stmt.strip().rstrip(".").strip()
    upper = text.upper()
    if not text:
        return []
    if upper == "STOP RUN":
        return ["System.exit(0);"]
    if upper in ("GOBACK", "EXIT PROGRAM"):
        return ["return;"]
    if upper in ("CONTINUE", "EXIT"):
        return [";"]
    if upper.startswith("DISPLAY "):
        args = split_cobol_items(text[len("DISPLAY "):])
        values = ", ".join(translate_java_display_item(arg, variables) for arg in args)
        return [f'System.out.println(String.join("", Arrays.asList({values})));']
    if upper.startswith("ACCEPT "):
        match = re.match(rf"ACCEPT\s+({DATA_REF_PATTERN})$", text, re.IGNORECASE)
        if match:
            target = match.group(1)
            base = re.match(r"[A-Za-z0-9_-]+", target)
            variable = variables.get(base.group(0).upper()) if base else None
            if variable and variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
                width = pic_character_count(variable.pic)
                value = f"fit(SCANNER.nextLine(), {width})" if width else "SCANNER.nextLine()"
                return [java_assignment_statement(target, "=", value, variables)]
            if variable and variable.pic and "9" in variable.pic.upper():
                pic = variable.pic.upper()
                parser = "Double.parseDouble" if "V" in pic else "Integer.parseInt"
                parsed = f"{parser}(SCANNER.nextLine())"
                digits = pic_digit_count(pic)
                scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
                value = f"moveNumeric((double)({parsed}), {digits}, {scale})"
                if "V" not in pic:
                    value = f"(int){value}"
                return [java_assignment_statement(target, "=", value, variables)]
            return [java_assignment_statement(target, "=", "SCANNER.nextLine()", variables)]
    move = re.match(rf"MOVE\s+(.+?)\s+TO\s+({DATA_REF_PATTERN})$", text, re.IGNORECASE)
    if move:
        source, target = move.groups()
        value = translate_java_literal(source, variables)
        base = re.match(r"[A-Za-z0-9_-]+", target)
        variable = variables.get(base.group(0).upper()) if base else None
        target_expr = java_data_reference(target, variables)
        if variable and variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
            width = pic_character_count(variable.pic)
            all_literal = decode_cobol_all_literal(source.strip())
            if all_literal is not None:
                value = java_string_literal((all_literal * width)[:width])
            return [java_assignment_statement(target, "=", f"fit(String.valueOf({value}), {width})", variables)]
        if variable and variable.pic and "9" in variable.pic.upper():
            digits = pic_digit_count(variable.pic)
            scale = pic_digit_count(variable.pic.upper().split("V", 1)[1]) if "V" in variable.pic.upper() else 0
            moved = f"moveNumeric((double)({value}), {digits}, {scale})"
            if "V" not in variable.pic.upper():
                moved = f"(int){moved}"
            return [java_assignment_statement(target, "=", moved, variables)]
        return [java_assignment_statement(target, "=", value, variables)]
    compute = re.match(rf"COMPUTE\s+({DATA_REF_PATTERN})\s*=\s*(.+)", text, re.IGNORECASE)
    if compute:
        return [java_assignment_statement(compute.group(1), "=", translate_java_expr(compute.group(2), variables), variables)]
    for verb, delim, op in (("ADD", "TO", "+="), ("SUBTRACT", "FROM", "-=")):
        match = re.match(rf"{verb}\s+(.+?)\s+{delim}\s+({DATA_REF_PATTERN})$", text, re.IGNORECASE)
        if match:
            operands = split_cobol_items(match.group(1))
            value = " + ".join(translate_java_literal(item, variables) for item in operands)
            return [java_assignment_statement(match.group(2), op, value, variables)]
    match = re.match(rf"MULTIPLY\s+(.+?)\s+BY\s+({DATA_REF_PATTERN})$", text, re.IGNORECASE)
    if match:
        return [java_assignment_statement(match.group(2), "*=", translate_java_literal(match.group(1), variables), variables)]
    match = re.match(rf"DIVIDE\s+(.+?)\s+INTO\s+({DATA_REF_PATTERN})$", text, re.IGNORECASE)
    if match:
        return [java_assignment_statement(match.group(2), "/=", translate_java_literal(match.group(1), variables), variables)]
    match = re.match(r"PERFORM\s+([A-Za-z0-9_-]+)\s+(\d+)\s+TIMES", text, re.IGNORECASE)
    if match and match.group(1).upper() in paragraphs:
        return [f"for (int _i = 0; _i < {match.group(2)}; _i++) {{ {normalize_java_name(match.group(1))}(); }}"]
    match = re.match(r"PERFORM\s+([A-Za-z0-9_-]+)\s+UNTIL\s+(.+)", text, re.IGNORECASE)
    if match and match.group(1).upper() in paragraphs:
        return [f"while (!({translate_java_condition(match.group(2), variables)})) {{ {normalize_java_name(match.group(1))}(); }}"]
    match = re.match(r"PERFORM\s+([A-Za-z0-9_-]+)", text, re.IGNORECASE)
    if match and match.group(1).upper() in paragraphs:
        return [f"{normalize_java_name(match.group(1))}();"]
    return [f"// COBOL no traducido: {text}"]


def translate_java_nodes(
    nodes: list[Node],
    paragraphs: set[str],
    variables: dict[str, CobolVar],
    indent: int = 0,
) -> list[str]:
    out: list[str] = []
    pad = "    " * indent
    for node in nodes:
        if node.kind == "divide":
            header = re.fullmatch(
                r"DIVIDE\s+(.+?)\s+INTO\s+(.+?)(?:\s+END-DIVIDE)?",
                node.text,
                re.IGNORECASE,
            )
            giving = re.fullmatch(
                rf"(.+?)\s+GIVING\s+({ARITHMETIC_DATA_REF_PATTERN})"
                rf"(?:\s+REMAINDER\s+({ARITHMETIC_DATA_REF_PATTERN}))?(\s+ROUNDED)?",
                header.group(2) if header else "",
                re.IGNORECASE,
            )
            if header is None or giving is None:
                out.append(pad + "// DIVIDE ON SIZE ERROR no traducido: " + node.text)
                continue
            divisor, _receiving_text = header.groups()
            dividend, target, remainder, rounded = giving.groups()
            suffix = str(node.line)
            dividend_name = f"_cobolDivideDividend{suffix}"
            divisor_name = f"_cobolDivideDivisor{suffix}"
            raw_name = f"_cobolDivideRaw{suffix}"
            quotient_name = f"_cobolDivideQuotient{suffix}"
            remainder_name = f"_cobolDivideRemainder{suffix}"
            error_name = f"_cobolDivideSizeError{suffix}"
            out.append(pad + f"double {dividend_name} = {translate_java_literal(dividend, variables)};")
            out.append(pad + f"double {divisor_name} = {translate_java_literal(divisor, variables)};")
            out.append(pad + f"boolean {error_name} = ({divisor_name} == 0.0);")
            out.append(pad + f"double {raw_name} = 0.0;")
            out.append(pad + f"double {quotient_name} = 0.0;")
            if remainder:
                out.append(pad + f"double {remainder_name} = 0.0;")
            out.append(pad + f"if (!{error_name}) {{")
            out.append("    " * (indent + 1) + f"{raw_name} = {dividend_name} / {divisor_name};")
            quotient_value = (
                f"Math.copySign(Math.floor(Math.abs({raw_name}) + 0.5), {raw_name})"
                if rounded else f"(long) {raw_name}"
            )
            out.append("    " * (indent + 1) + f"{quotient_name} = {quotient_value};")
            if remainder:
                out.append("    " * (indent + 1) + f"{remainder_name} = {dividend_name} - ((long) {raw_name}) * {divisor_name};")
            overflow_terms = []
            for receiving_name, value_name in ((target, quotient_name), (remainder, remainder_name)):
                if not receiving_name:
                    continue
                base_match = re.match(r"([A-Za-z0-9_-]+)", receiving_name.strip())
                variable = variables.get(base_match.group(1).upper()) if base_match else None
                if variable is None or not variable.pic:
                    continue
                pic = variable.pic.upper()
                if "9" not in pic or "P" in pic:
                    continue
                digits = pic_digit_count(pic)
                scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
                if digits:
                    maximum = (10 ** digits - 1) / (10 ** scale)
                    overflow_terms.append(f"Math.abs({value_name}) > {maximum:.12g}")
            overflow_condition = " || ".join(overflow_terms) if overflow_terms else "false"
            out.append("    " * (indent + 1) + f"if ({overflow_condition}) {{")
            out.append("    " * (indent + 2) + f"{error_name} = true;")
            out.append("    " * (indent + 1) + "} else {")
            target_match = re.match(r"([A-Za-z0-9_-]+)", target.strip())
            target_var = variables.get(target_match.group(1).upper()) if target_match else None
            target_value = quotient_name if target_var and target_var.pic and "V" in target_var.pic.upper() else f"(int) {quotient_name}"
            out.append("    " * (indent + 2) + java_assignment_statement(target, "=", target_value, variables))
            if remainder:
                remainder_match = re.match(r"([A-Za-z0-9_-]+)", remainder.strip())
                remainder_var = variables.get(remainder_match.group(1).upper()) if remainder_match else None
                remainder_value = remainder_name if remainder_var and remainder_var.pic and "V" in remainder_var.pic.upper() else f"(int) {remainder_name}"
                out.append("    " * (indent + 2) + java_assignment_statement(remainder, "=", remainder_value, variables))
            out.append("    " * (indent + 1) + "}")
            out.append(pad + "}")
            if node.then_branch:
                out.append(pad + f"if ({error_name}) {{")
                body = translate_java_nodes(node.then_branch, paragraphs, variables, indent + 1)
                out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
                out.append(pad + "}")
            if node.else_branch:
                out.append(pad + f"if (!{error_name}) {{")
                body = translate_java_nodes(node.else_branch, paragraphs, variables, indent + 1)
                out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
                out.append(pad + "}")

        elif node.kind == "stmt":
            out.extend(pad + line for line in translate_java_statement(node.text, paragraphs, variables))
        elif node.kind == "if":
            match = RE_IF_OPEN.match(node.text)
            if not match:
                out.append(pad + "// IF malformado: " + node.text)
                continue
            out.append(pad + f"if ({translate_java_condition(match.group(1), variables)}) {{")
            body = translate_java_nodes(node.then_branch, paragraphs, variables, indent + 1)
            out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
            if node.else_branch:
                out.append(pad + "} else {")
                body = translate_java_nodes(node.else_branch, paragraphs, variables, indent + 1)
                out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
            out.append(pad + "}")
        elif node.kind in ("perform_inline", "perform_times_inline"):
            if node.kind == "perform_times_inline":
                match = re.match(r"PERFORM\s+(\d+)\s+TIMES", node.text, re.IGNORECASE)
                count = match.group(1) if match else "0"
                out.append(pad + f"for (int _i_{node.line} = 0; _i_{node.line} < {count}; _i_{node.line}++) {{")
            else:
                out.append(pad + "// PERFORM inline body")
                out.append(pad + "{")
            body = translate_java_nodes(node.body, paragraphs, variables, indent + 1)
            out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
            out.append(pad + "}")
        elif node.kind == "evaluate":
            subject = node.text[len("EVALUATE"):].strip()
            boolean_subject = subject.upper() in ("TRUE", "FALSE")
            temp = f"_cobolEvaluate{node.line}"
            if not boolean_subject:
                out.append(pad + f"Object {temp} = {translate_java_expr(subject, variables)};")
            emitted = 0
            for branch in node.body:
                if branch.kind != "when":
                    out.append(pad + "// Unsupported EVALUATE branch: " + branch.text)
                    continue
                choice = branch.text.strip()
                if choice.upper() == "OTHER":
                    prefix = "if (true) {" if emitted == 0 else "} else {"
                else:
                    if boolean_subject:
                        condition = translate_java_condition(choice, variables)
                        if subject.upper() == "FALSE":
                            condition = "!(" + condition + ")"
                        test = condition
                    elif re.search(r"\s+(?:THRU|THROUGH)\s+", choice, re.IGNORECASE):
                        low, high = re.split(r"\s+(?:THRU|THROUGH)\s+", choice, maxsplit=1, flags=re.IGNORECASE)
                        test = f"evalCompare({temp}, {translate_java_literal(low, variables)}) >= 0 && evalCompare({temp}, {translate_java_literal(high, variables)}) <= 0"
                    else:
                        test = f"evalEquals({temp}, {translate_java_literal(choice, variables)})"
                    prefix = ("if (" if emitted == 0 else "} else if (") + test + ") {"
                out.append(pad + prefix)
                body = translate_java_nodes(branch.then_branch, paragraphs, variables, indent + 1)
                out.extend(body if any(line.strip() and not line.strip().startswith("//") for line in body) else body + ["    " * (indent + 1) + ";"])
                emitted += 1
            if emitted:
                out.append(pad + "}")
            else:
                out.append(pad + "// EVALUATE without WHEN: " + node.text)
        elif node.kind == "malformed":
            out.append(pad + "// COBOL structure malformed: " + node.text)
    return out


def emit_java(prog: Program) -> str:
    variables = {variable.name.upper(): variable for variable in prog.variables}
    children_by_parent: dict[str, list[CobolVar]] = {}
    for variable in prog.variables:
        if variable.parent_name:
            children_by_parent.setdefault(variable.parent_name.upper(), []).append(variable)

    lines = [
        "import java.util.*;",
        "",
        "class Cobol2PyProgram {",
        "    private static final Scanner SCANNER = new Scanner(System.in);",
        *[f"    // COPYBOOK RESOLUTION WARNING: {warning}" for warning in prog.unresolved_copybooks],
    ]
    groups = [variable for variable in prog.variables if variable.is_group]
    for group in groups:
        lines.append(f"    private static class {java_group_class_name(group, variables)} {{")
        children = children_by_parent.get(group.name.upper(), [])
        if not children:
            lines.append("        // Empty COBOL group")
        for child in children:
            lines.append(
                f"        {java_type(child, variables)} {normalize_java_name(child.name)} = "
                f"{java_field_default(child, variables)};"
            )
        lines.append("    }")
    if groups:
        lines.append("")
    for variable in prog.variables:
        if variable.parent_name:
            continue
        lines.append(
            f"    private static {java_type(variable, variables)} {normalize_java_name(variable.name)} = "
            f"{java_field_default(variable, variables)};"
        )
    lines.extend([
        "",
        "    private static String fit(String value, int width) {",
        '        String text = value == null ? "" : value;',
        "        if (text.length() > width) return text.substring(0, width);",
        '        return String.format(Locale.ROOT, "%-" + width + "s", text);',
        "    }",
        "",
        "    private static String formatNumeric(double value, int digits, int scale) {",
        '        String text = String.format(Locale.ROOT, "%." + scale + "f", value).replace(".", "");',
        '        return text.length() < digits ? "0".repeat(digits - text.length()) + text : text;',
        "    }",
        "",
        "    private static double moveNumeric(double value, int digits, int scale) {",
        "        double factor = Math.pow(10, scale);",
        "        long magnitude = (long) (Math.abs(value) * factor);",
        "        long modulus = (long) Math.pow(10, digits);",
        "        double result = (magnitude % modulus) / factor;",
        "        return value < 0 ? -result : result;",
        "    }",
        "",
        "    private static boolean evalEquals(Object left, Object right) {",
        "        if (left instanceof Number && right instanceof Number) return ((Number) left).doubleValue() == ((Number) right).doubleValue();",
        "        return Objects.equals(left, right);",
        "    }",
        "",
        "    private static int evalCompare(Object left, Object right) {",
        "        if (left instanceof Number && right instanceof Number) return Double.compare(((Number) left).doubleValue(), ((Number) right).doubleValue());",
        "        return String.valueOf(left).compareTo(String.valueOf(right));",
        "    }",
        "",
    ])
    paragraph_names = set(prog.paragraphs)
    order = [name for name in prog.paragraph_order if name != "__MAIN__"]
    if "__MAIN__" in prog.paragraphs and prog.paragraphs["__MAIN__"]:
        order = ["__MAIN__"] + order
    for paragraph in order:
        method_name = "mainParagraph" if paragraph == "__MAIN__" else normalize_java_name(paragraph)
        lines.append(f"    private static void {method_name}() {{")
        body = translate_java_nodes(prog.paragraphs.get(paragraph, []), paragraph_names, variables, indent=2)
        if not body:
            body = ["        ;"]
        elif all(not line.strip() or line.strip().startswith("//") for line in body):
            body.append("        ;")
        lines.extend(body)
        lines.append("    }")
        lines.append("")
    lines.append("    public static void main(String[] args) {")
    if "__MAIN__" in prog.paragraphs and prog.paragraphs["__MAIN__"]:
        lines.append("        mainParagraph();")
    elif order:
        first = "mainParagraph" if order[0] == "__MAIN__" else normalize_java_name(order[0])
        lines.append(f"        {first}();")
    lines.append("    }")
    lines.append("}")
    return "\n".join(lines)


# ============================================================================
# 5. EMISIÓN
# ============================================================================

COBOL_INSPECT_RUNTIME_SOURCE = """def _cobol_inspect(text, tally_specs, replace_specs):
    text = str(text)

    def bounds(value, before, after):
        start = 0
        end = len(value)
        if after is not None and str(after):
            delimiter = str(after)
            found = value.find(delimiter)
            if found < 0:
                return len(value), len(value)
            start = found + len(delimiter)
        if before is not None and str(before):
            delimiter = str(before)
            found = value.find(delimiter, start)
            if found >= 0:
                end = found
        if end < start:
            end = start
        return start, end

    counts = []
    for mode, operand, before, after in tally_specs:
        start, end = bounds(text, before, after)
        segment = text[start:end]
        needle = str(operand) if operand is not None else ""
        mode = str(mode).upper()
        if mode == "CHARACTERS":
            count = len(segment)
        elif mode == "ALL":
            count = segment.count(needle) if needle else 0
        elif mode == "LEADING":
            count = 0
            offset = 0
            while needle and segment.startswith(needle, offset):
                count += 1
                offset += len(needle)
        else:
            count = 0
        counts.append(count)

    prepared = []
    for mode, old, new, before, after in replace_specs:
        start, end = bounds(text, before, after)
        mode = str(mode).upper()
        old_text = str(old) if old is not None else ""
        new_text = str(new) if new is not None else ""
        first = text.find(old_text, start, end) if mode == "FIRST" and old_text else -1
        leading_end = start
        if mode == "LEADING" and old_text:
            while leading_end + len(old_text) <= end and text.startswith(old_text, leading_end):
                leading_end += len(old_text)
        prepared.append((mode, old_text, new_text, start, end, first, leading_end))

    output = []
    position = 0
    while position < len(text):
        replaced = False
        for mode, old_text, new_text, start, end, first, leading_end in prepared:
            if position < start or position >= end:
                continue
            match_length = 0
            if mode == "CHARACTERS":
                match_length = 1
            elif mode == "ALL" and old_text and position + len(old_text) <= end and text.startswith(old_text, position):
                match_length = len(old_text)
            elif mode == "LEADING" and old_text and position < leading_end and position + len(old_text) <= end and text.startswith(old_text, position):
                match_length = len(old_text)
            elif mode == "FIRST" and old_text and position == first and position + len(old_text) <= end and text.startswith(old_text, position):
                match_length = len(old_text)
            if match_length:
                output.append(new_text[:1] if mode == "CHARACTERS" else new_text)
                position += match_length
                replaced = True
                break
        if not replaced:
            output.append(text[position])
            position += 1
    return "".join(output), counts
"""


def emit_python(prog: Program) -> str:
    lines: list[str] = []
    lines.append("# -*- coding: utf-8 -*-")
    lines.append('"""')
    lines.append("Traducción automática de COBOL a Python.")
    lines.append(f"Programa original: {prog.program_id}")
    lines.append("Generado por cobol2py.py — v0.0.8")
    lines.append('"""')
    lines.append("")
    variables_by_name = {variable.name.upper(): variable for variable in prog.variables}
    overlay_fields, overlay_buffers = build_overlay_layout(variables_by_name)
    lines.append("class _CobolStopRun(Exception):")
    lines.append('    """Internal signal for COBOL STOP RUN; caught by the entry paragraph."""')
    lines.append("    pass")
    lines.append("")
    lines.append("class _CobolGoTo(Exception):")
    lines.append("    def __init__(self, target):")
    lines.append("        super().__init__(target)")
    lines.append("        self.target = target")
    lines.append("")
    lines.append("def _cobol_screen_display(line, column, value='', erase=None):")
    lines.append("    screen = __import__('sys').stdout")
    lines.append("    if not screen.isatty() or not __import__('os').environ.get('TERM'):")
    lines.append("        raise SystemExit(1)")
    lines.append("    if erase == 'SCREEN':")
    lines.append("        screen.write('\\x1b[2J\\x1b[H')")
    lines.append("    else:")
    lines.append("        screen.write(f'\\x1b[{int(line)};{int(column)}H')")
    lines.append("        if erase == 'LINE':")
    lines.append("            screen.write('\\x1b[2K')")
    lines.append("        elif erase == 'EOL':")
    lines.append("            screen.write('\\x1b[K')")
    lines.append("        elif erase == 'EOS':")
    lines.append("            screen.write('\\x1b[J')")
    lines.append("    if value:")
    lines.append("        screen.write(str(value))")
    lines.append("    screen.flush()")
    lines.append("")
    lines.append("def _cobol_input(default=''):")
    lines.append("    try:")
    lines.append("        return input()")
    lines.append("    except EOFError:")
    lines.append("        return default")
    lines.append("")
    lines.append("# NUMVAL-C supports the optional currency-symbol operand.")
    lines.append("def _cobol_numval_c(value, currency=None):")
    lines.append("    text = str(value).strip()")
    lines.append("    if currency is not None and str(currency):")
    lines.append("        text = text.replace(str(currency), '')")
    lines.append("    if not text:")
    lines.append("        return 0.0")
    lines.append("    negative = text.startswith('(') and text.endswith(')')")
    lines.append("    if negative:")
    lines.append("        text = text[1:-1].strip()")
    lines.append("    text = ''.join(char for char in text if char in '0123456789,.+-')")
    lines.append("    if text.endswith(('+', '-')):")
    lines.append("        sign = text[-1]")
    lines.append("        text = text[:-1]")
    lines.append("        if sign == '-':")
    lines.append("            negative = not negative")
    lines.append("    if text.startswith(('+', '-')):")
    lines.append("        if text[0] == '-':")
    lines.append("            negative = not negative")
    lines.append("        text = text[1:]")
    lines.append("    text = text.replace(',', '')")
    lines.append("    number = float(text or '0')")
    lines.append("    return -number if negative else number")
    lines.append("")
    runtime_file_specs: dict[str, dict[str, object]] = {}
    for file_name, file_spec in prog.file_specs.items():
        runtime_spec: dict[str, object] = dict(file_spec)
        status_name = file_spec.get("status")
        status_variable = variables_by_name.get(status_name.upper()) if status_name else None
        status_pic = (status_variable.pic or "").upper() if status_variable else ""
        runtime_spec["status_numeric"] = bool(status_pic and "9" in status_pic and not any(char in status_pic for char in "XA"))
        runtime_spec["status_python_name"] = normalize_name(status_name) if status_name else None
        status_layout: list[dict[str, object]] = []
        status_layout_supported = False
        if status_variable is not None and status_variable.is_group:
            def add_status_fields(variable: CobolVar, path: list[str]) -> bool:
                if variable.is_array:
                    return False
                if variable.is_group:
                    children = [
                        child for child in variables_by_name.values()
                        if child.parent_name and child.parent_name.upper() == variable.name.upper()
                    ]
                    if not children:
                        return False
                    for child in children:
                        if not add_status_fields(child, path + [normalize_name(child.name)]):
                            return False
                    return True
                pic = (variable.pic or "").upper()
                width = pic_character_count(pic) if any(char in pic for char in "XA") else pic_digit_count(pic)
                if width <= 0:
                    return False
                scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
                status_layout.append({
                    "path": path,
                    "width": width,
                    "numeric": bool("9" in pic and not any(char in pic for char in "XA")),
                    "scale": scale,
                })
                return True
            status_layout_supported = add_status_fields(status_variable, [])
        runtime_spec["status_layout"] = status_layout if status_layout_supported else []
        runtime_spec["status_width"] = (
            sum(int(field["width"]) for field in status_layout)
            if status_layout_supported
            else (
                pic_digit_count(status_pic) if runtime_spec["status_numeric"]
                else pic_character_count(status_pic) if status_pic else 0
            )
        )
        record_name = file_spec.get("record")
        record_variable = variables_by_name.get(record_name.upper()) if record_name else None
        runtime_spec["record_width"] = (_simple_storage_width(record_variable, variables_by_name) or 0) if record_variable else 0
        runtime_spec["record_python_name"] = normalize_name(record_name) if record_name else None
        record_layout: list[dict[str, object]] = []
        if record_variable is not None:
            def add_record_fields(variable: CobolVar, path: list[str]) -> None:
                if variable.is_group:
                    for child in variables_by_name.values():
                        if child.parent_name and child.parent_name.upper() == variable.name.upper():
                            add_record_fields(child, path + [normalize_name(child.name)])
                    return
                pic = (variable.pic or "").upper()
                width = pic_character_count(pic) if any(char in pic for char in "XA") else pic_digit_count(pic)
                if width <= 0:
                    return
                scale = pic_digit_count(pic.split("V", 1)[1]) if "V" in pic else 0
                record_layout.append({
                    "path": path,
                    "width": width,
                    "numeric": bool("9" in pic and not any(char in pic for char in "XA")),
                    "scale": scale,
                })
            if record_variable.is_group:
                add_record_fields(record_variable, [])
            else:
                add_record_fields(record_variable, [])
        runtime_spec["record_layout"] = record_layout
        runtime_file_specs[file_name] = runtime_spec
    lines.append("_cobol_file_specs = " + repr(runtime_file_specs))
    lines.append("_cobol_open_files = {}")
    lines.append("_cobol_open_modes = {}")
    lines.append("")
    lines.append("def _cobol_set_file_status(spec, status):")
    lines.append("    name = spec.get('status')")
    lines.append("    if not name:")
    lines.append("        return")
    lines.append("    width = int(spec.get('status_width') or 0)")
    lines.append("    text = str(status)")
    lines.append("    if width:")
    lines.append("        text = text[-width:] if spec.get('status_numeric') else text[:width].ljust(width)")
    lines.append("    layout = spec.get('status_layout') or []")
    lines.append("    if layout:")
    lines.append("        target = globals().get(spec['status_python_name'])")
    lines.append("        if not isinstance(target, dict):")
    lines.append("            target = {}")
    lines.append("        offset = 0")
    lines.append("        for field in layout:")
    lines.append("            field_width = int(field['width'])")
    lines.append("            piece = text[offset:offset + field_width].ljust(field_width)")
    lines.append("            offset += field_width")
    lines.append("            value = int(piece.strip() or '0') if field.get('numeric') else piece")
    lines.append("            path = field.get('path') or []")
    lines.append("            container = target")
    lines.append("            for key_part in path[:-1]:")
    lines.append("                nested = container.get(key_part)")
    lines.append("                if not isinstance(nested, dict):")
    lines.append("                    nested = {}")
    lines.append("                    container[key_part] = nested")
    lines.append("                container = nested")
    lines.append("            if path:")
    lines.append("                container[path[-1]] = value")
    lines.append("        globals()[spec['status_python_name']] = target")
    lines.append("        return")
    lines.append("    globals()[spec['status_python_name']] = int(text or '0') if spec.get('status_numeric') else text")
    lines.append("")
    lines.append("def _cobol_open(name, mode):")
    lines.append("    key = name.upper()")
    lines.append("    spec = _cobol_file_specs.get(key)")
    lines.append("    if spec is None:")
    lines.append("        raise SystemExit(1)")
    lines.append("    path = spec.get('assign') or name")
    lines.append("    python_mode = {'INPUT': 'r', 'OUTPUT': 'w', 'EXTEND': 'a', 'I-O': 'r+'}.get(mode.upper())")
    lines.append("    if python_mode is None:")
    lines.append("        if spec.get('status'):")
    lines.append("            _cobol_set_file_status(spec, '30')")
    lines.append("            return '30'")
    lines.append("        raise SystemExit(1)")
    lines.append("    optional_missing = bool(spec.get('optional')) and mode.upper() != 'OUTPUT' and not __import__('os').path.exists(path)")
    lines.append("    if mode.upper() != 'OUTPUT' and not __import__('os').path.exists(path) and not spec.get('optional'):")
    lines.append("        if spec.get('status'):")
    lines.append("            _cobol_set_file_status(spec, '35')")
    lines.append("            return '35'")
    lines.append("        raise SystemExit(1)")
    lines.append("    if optional_missing and mode.upper() == 'INPUT':")
    lines.append("        handle = __import__('io').StringIO('')")
    lines.append("    else:")
    lines.append("        if optional_missing and mode.upper() == 'I-O':")
    lines.append("            python_mode = 'w+'")
    lines.append("        try:")
    lines.append("            handle = open(path, python_mode, encoding='latin-1', newline='')")
    lines.append("        except OSError:")
    lines.append("            status = '35' if mode.upper() in ('INPUT', 'EXTEND', 'I-O') else '30'")
    lines.append("            if spec.get('status'):")
    lines.append("                _cobol_set_file_status(spec, status)")
    lines.append("                return status")
    lines.append("            raise SystemExit(1)")
    lines.append("    _cobol_open_files[key] = handle")
    lines.append("    _cobol_open_modes[key] = mode.upper()")
    lines.append("    status = '05' if optional_missing else '00'")
    lines.append("    _cobol_set_file_status(spec, status)")
    lines.append("    return status")
    lines.append("")
    lines.append("def _cobol_read(name, into=None):")
    lines.append("    key = name.upper()")
    lines.append("    spec = _cobol_file_specs.get(key, {})")
    lines.append("    handle = _cobol_open_files.get(key)")
    lines.append("    mode = _cobol_open_modes.get(key)")
    lines.append("    if handle is None or mode not in ('INPUT', 'I-O'):")
    lines.append("        if spec.get('status'):")
    lines.append("            _cobol_set_file_status(spec, '47')")
    lines.append("            return None")
    lines.append("        raise SystemExit(1)")
    lines.append("    raw = handle.readline()")
    lines.append("    if raw == '':")
    lines.append("        _cobol_set_file_status(spec, '10')")
    lines.append("        return False")
    lines.append("    record_name = spec.get('record')")
    lines.append("    if record_name:")
    lines.append("        raw_record = raw.rstrip(chr(10)).rstrip(chr(13))")
    lines.append("        record_width = int(spec.get('record_width') or len(raw_record))")
    lines.append("        raw_record = raw_record[:record_width].ljust(record_width)")
    lines.append("        layout = spec.get('record_layout') or []")
    lines.append("        if layout:")
    lines.append("            record_value = {}")
    lines.append("            offset = 0")
    lines.append("            for field in layout:")
    lines.append("                width = int(field['width'])")
    lines.append("                piece = raw_record[offset:offset + width].ljust(width)")
    lines.append("                offset += width")
    lines.append("                if field.get('numeric'):")
    lines.append("                    value = int(piece.strip() or '0')")
    lines.append("                    scale = int(field.get('scale') or 0)")
    lines.append("                    if scale:")
    lines.append("                        value = value / (10 ** scale)")
    lines.append("                else:")
    lines.append("                    value = piece")
    lines.append("                path = field.get('path') or []")
    lines.append("                target = record_value")
    lines.append("                for key_part in path[:-1]:")
    lines.append("                    target = target.setdefault(key_part, {})")
    lines.append("                if path:")
    lines.append("                    target[path[-1]] = value")
    lines.append("                else:")
    lines.append("                    record_value = value")
    lines.append("        else:")
    lines.append("            record_value = raw_record")
    lines.append("        globals()[spec['record_python_name']] = record_value")
    lines.append("        if into:")
    lines.append("            globals()[into] = __import__('copy').deepcopy(record_value)")
    lines.append("    _cobol_set_file_status(spec, '00')")
    lines.append("    return True")
    lines.append("")
    lines.append("def _cobol_write(record_name, from_name=None):")
    lines.append("    spec = next((item for item in _cobol_file_specs.values() if item.get('record') == record_name.upper()), None)")
    lines.append("    if spec is None:")
    lines.append("        raise SystemExit(1)")
    lines.append("    file_name = next(name for name, item in _cobol_file_specs.items() if item is spec)")
    lines.append("    handle = _cobol_open_files.get(file_name)")
    lines.append("    mode = _cobol_open_modes.get(file_name)")
    lines.append("    if handle is None or mode not in ('OUTPUT', 'EXTEND', 'I-O'):")
    lines.append("        if spec.get('status'):")
    lines.append("            _cobol_set_file_status(spec, '48')")
    lines.append("            return False")
    lines.append("        raise SystemExit(1)")
    lines.append("    source_name = from_name or spec.get('record_python_name')")
    lines.append("    record = globals()[source_name]")
    lines.append("    layout = spec.get('record_layout') or []")
    lines.append("    pieces = []")
    lines.append("    for field in layout:")
    lines.append("        value = record")
    lines.append("        for key_part in (field.get('path') or []):")
    lines.append("            value = value[key_part]")
    lines.append("        width = int(field['width'])")
    lines.append("        if field.get('numeric'):")
    lines.append("            scale = int(field.get('scale') or 0)")
    lines.append("            number = int(round(float(value) * (10 ** scale)))")
    lines.append("            piece = str(abs(number)).zfill(width)[-width:]")
    lines.append("        else:")
    lines.append("            piece = str(value)[:width].ljust(width)")
    lines.append("        pieces.append(piece)")
    lines.append("    raw_record = ''.join(pieces) if layout else str(record)")
    lines.append("    if spec.get('organization') == 'LINE SEQUENTIAL':")
    lines.append("        handle.write(raw_record.rstrip() + chr(10))")
    lines.append("    else:")
    lines.append("        handle.write(raw_record)")
    lines.append("    handle.flush()")
    lines.append("    _cobol_set_file_status(spec, '00')")
    lines.append("    return True")
    lines.append("")
    lines.append("def _cobol_close(name):")
    lines.append("    key = name.upper()")
    lines.append("    spec = _cobol_file_specs.get(key, {})")
    lines.append("    handle = _cobol_open_files.pop(key, None)")
    lines.append("    _cobol_open_modes.pop(key, None)")
    lines.append("    if handle is None:")
    lines.append("        if spec.get('status'):")
    lines.append("            _cobol_set_file_status(spec, '42')")
    lines.append("            return '42'")
    lines.append("        raise SystemExit(1)")
    lines.append("    handle.close()")
    lines.append("    _cobol_set_file_status(spec, '00')")
    lines.append("    return '00'")
    lines.append("")
    lines.append("")
    lines.append("def _cobol_test_after(condition, action):")
    lines.append("    action()")
    lines.append("    return bool(condition())")
    lines.append("")
    for warning in prog.unresolved_copybooks:
        lines.append(f"# COPYBOOK RESOLUTION WARNING: {warning}")
    if prog.unresolved_copybooks:
        lines.append("")

    if prog.variables:
        lines.append("# VARIABLES (WORKING-STORAGE)")
        children_by_parent: dict[str, list[CobolVar]] = {}
        for variable in prog.variables:
            if variable.parent_name:
                children_by_parent.setdefault(variable.parent_name.upper(), []).append(variable)

        def nested_default(variable: CobolVar) -> str:
            if not variable.is_group:
                return variable.py_default()
            children = children_by_parent.get(variable.name.upper(), [])
            if not children:
                return "{}"
            fields = ", ".join(
                f"{normalize_name(child.name)!r}: {nested_default(child)}"
                for child in children
            )
            record = "{" + fields + "}"
            if variable.is_array:
                return f"[{record} for _ in range({variable.occurs or 0})]"
            return record

        root_variables = [variable for variable in prog.variables if not variable.parent_name]
        supported_overlay_roots = {
            item.name.upper() for item in root_variables
            if item.redefines and item.redefines.upper() in overlay_buffers
        }
        for variable in root_variables:
            if variable.name.upper() in overlay_buffers or variable.name.upper() in supported_overlay_roots:
                continue
            default = nested_default(variable)
            if variable.is_group:
                lines.append(
                    f"{normalize_name(variable.name)}: dict = {default}  "
                    f"# COBOL group: {variable.level:02d} {variable.name}"
                )
                continue
            comment = f"  # COBOL: {variable.level:02d} {variable.name} PIC {variable.pic}"
            if variable.occurs:
                comment += f" OCCURS {variable.occurs} TIMES"
            if variable.depending_on:
                comment += f" DEPENDING ON {variable.depending_on}"
            if variable.value:
                comment += f" VALUE {variable.value}"
            lines.append(f"{normalize_name(variable.name)}: {variable.py_type()} = {default}{comment}")
        lines.append("")
        emitted_index_names: set[str] = set()
        for variable in prog.variables:
            for index_name in variable.indexed_by_names or ([variable.indexed_by] if variable.indexed_by else []):
                if index_name.upper() in emitted_index_names:
                    continue
                emitted_index_names.add(index_name.upper())
                lines.append(f"{normalize_name(index_name)} = 1  # INDEXED BY {index_name}")
        if emitted_index_names:
            lines.append("")

    para_names = set(prog.paragraphs.keys())
    variables_by_name = {variable.name.upper(): variable for variable in prog.variables}
    overlay_fields, overlay_buffers = build_overlay_layout(variables_by_name)
    # Only paragraphs explicitly modified by ALTER have dynamic GO TO targets.
    alter_targets: dict[str, str] = {}
    lines.append("_cobol_alter_targets = " + repr(alter_targets))
    lines.append("")
    lines.append("_cobol_stopped = False")
    lines.append("")
    initial_buffers = {
        base_name: overlay_storage_initial_value(variables_by_name[base_name], width, variables_by_name)
        for base_name, width in overlay_buffers.items()
    }
    lines.append("_cobol_storage = " + repr(initial_buffers))
    lines.append("_cobol_overlay_fields = " + repr(overlay_fields))
    lines.append("")
    lines.append("def _cobol_field_offset(field, subscripts):")
    lines.append("    strides = field.get('strides', [])")
    lines.append("    if len(subscripts) != len(strides):")
    lines.append("        raise ValueError(f'Wrong number of subscripts for overlay field: expected {len(strides)}, got {len(subscripts)}')")
    lines.append("    return field['offset'] + sum(int(index) * stride for index, stride in zip(subscripts, strides))")
    lines.append("")
    lines.append("def _cobol_get(name, *subscripts):")
    lines.append("    field = _cobol_overlay_fields[name]")
    lines.append("    offset = _cobol_field_offset(field, subscripts)")
    lines.append("    raw = _cobol_storage[field['base']][offset:offset + field['width']]")
    lines.append("    return raw if field['kind'] == 'alpha' else int(raw or '0')")
    lines.append("")
    lines.append("def _cobol_set(name, value, *subscripts):")
    lines.append("    field = _cobol_overlay_fields[name]")
    lines.append("    base = field['base']")
    lines.append("    offset = _cobol_field_offset(field, subscripts)")
    lines.append("    width = field['width']")
    lines.append("    if field['kind'] == 'alpha':")
    lines.append("        text = str(value)[:width].ljust(width)")
    lines.append("    else:")
    lines.append("        text = str(abs(int(value)) % (10 ** width)).zfill(width)")
    lines.append("    raw = _cobol_storage[base]")
    lines.append("    _cobol_storage[base] = raw[:offset] + text + raw[offset + width:]")
    lines.append("    return value")
    lines.append("")
    order = [p for p in prog.paragraph_order if p != "__MAIN__"]
    if "__MAIN__" in prog.paragraphs and prog.paragraphs["__MAIN__"]:
        order = ["__MAIN__"] + order
    entrypoint = (
        "__MAIN__"
        if "__MAIN__" in prog.paragraphs and prog.paragraphs["__MAIN__"]
        else (order[0] if order else None)
    )

    for para_name in order:
        nodes = prog.paragraphs.get(para_name, [])
        if not nodes:
            continue
        lines.append(f"# PÁRRAFO: {para_name}")
        if para_name == "__MAIN__":
            lines.append("def main():")
        else:
            lines.append(f"def {normalize_name(para_name)}():")
        # Working-Storage variables live outside paragraph functions in the
        # generated module. Declare them global so statements mutate shared
        # COBOL storage instead of creating Python locals.
        global_vars = [normalize_name(v.name) for v in prog.variables if not v.parent_name]
        global_vars.extend(
            normalize_name(index_name)
            for variable in prog.variables
            for index_name in (variable.indexed_by_names or ([variable.indexed_by] if variable.indexed_by else []))
            if normalize_name(index_name) not in global_vars
        )
        if global_vars:
            lines.append("    global " + ", ".join(global_vars))
        body = translate_paragraph(
            nodes, para_names, variables_by_name, current_paragraph=para_name,
            condition_names=prog.condition_names,
        )
        # A paragraph containing only comments/blank lines still needs a
        # real Python statement. This is especially important inside the
        # entry-point try/except wrapper, where a comment alone is invalid.
        if not body or all(not line.strip() or line.strip().startswith("#") for line in body):
            body = ["    pass"]
        # Preserve the historical direct-call behavior of the entry function.
        # The dispatcher observes the flag to stop fall-through after STOP RUN.
        if para_name == entrypoint:
            lines.append("    global _cobol_stopped")
            lines.append("    try:")
            lines.extend("    " + line if line else line for line in body)
            lines.append("    except _CobolStopRun:")
            lines.append("        _cobol_stopped = True")
        else:
            lines.extend(body)
        lines.append("")

    dispatch_order = [name for name in order if name in prog.paragraphs]
    dispatch_map = {
        name: ("main" if name == "__MAIN__" else normalize_name(name))
        for name in dispatch_order
        if prog.paragraphs.get(name)
    }
    lines.append("_cobol_paragraph_order = " + repr(dispatch_order))
    lines.append("_cobol_paragraph_functions = {")
    for source_name, function_name in dispatch_map.items():
        lines.append(f"    {source_name!r}: {function_name},")
    lines.append("}")
    lines.append("")
    lines.append("def _cobol_perform_range(entry, through):")
    lines.append("    order = _cobol_paragraph_order")
    lines.append("    if entry not in order or through not in order:")
    lines.append("        raise ValueError(f'Unknown COBOL PERFORM range: {entry} THRU {through}')")
    lines.append("    index = order.index(entry)")
    lines.append("    start = index")
    lines.append("    stop = order.index(through)")
    lines.append("    if stop < start:")
    lines.append("        return")
    lines.append("    while index <= stop:")
    lines.append("        paragraph = order[index]")
    lines.append("        function = _cobol_paragraph_functions.get(paragraph)")
    lines.append("        try:")
    lines.append("            if function is not None:")
    lines.append("                function()")
    lines.append("        except _CobolGoTo as transfer:")
    lines.append("            if transfer.target not in order:")
    lines.append("                raise ValueError(f'Unknown COBOL GO TO target: {transfer.target}')")
    lines.append("            target_index = order.index(transfer.target)")
    lines.append("            if target_index < start or target_index > stop:")
    lines.append("                raise")
    lines.append("            index = target_index")
    lines.append("            continue")
    lines.append("        index += 1")
    lines.append("")
    lines.append("def _cobol_dispatch(entry):")
    lines.append("    global _cobol_stopped")
    lines.append("    _cobol_stopped = False")
    lines.append("    order = " + repr(dispatch_order))
    lines.append("    if entry not in order:")
    lines.append("        raise ValueError(f'Unknown COBOL paragraph: {entry}')")
    lines.append("    index = order.index(entry)")
    lines.append("    while index < len(order):")
    lines.append("        paragraph = order[index]")
    lines.append("        try:")
    lines.append("            function = _cobol_paragraph_functions.get(paragraph)")
    lines.append("            if function is not None:")
    lines.append("                function()")
    lines.append("            if _cobol_stopped:")
    lines.append("                return")
    lines.append("        except _CobolStopRun:")
    lines.append("            return")
    lines.append("        except _CobolGoTo as transfer:")
    lines.append("            if transfer.target not in order:")
    lines.append("                raise ValueError(f'Unknown COBOL GO TO target: {transfer.target}')")
    lines.append("            index = order.index(transfer.target)")
    lines.append("            continue")
    lines.append("        index += 1")
    lines.append("")
    if any("_cobol_inspect(" in line for line in lines):
        lines.append("")
        lines.extend(COBOL_INSPECT_RUNTIME_SOURCE.strip("\n").splitlines())
        lines.append("")
    lines.append('if __name__ == "__main__":')
    if dispatch_order:
        lines.append(f"    _cobol_dispatch({dispatch_order[0]!r})")
    else:
        lines.append("    pass")

    return "\n".join(lines)


def collect_diagnostics(prog: Program, target_language: str = "python") -> list[dict[str, object]]:
    """Return structured diagnostics for unsupported or malformed source constructs."""
    diagnostics: list[dict[str, object]] = []

    for message in prog.unresolved_copybooks:
        diagnostics.append({
            "code": "COPYBOOK_RESOLUTION",
            "severity": "warning",
            "line": None,
            "message": message,
        })

    variables_by_name = {variable.name.upper(): variable for variable in prog.variables}
    _overlay_fields, overlay_buffers = build_overlay_layout(variables_by_name)
    supported_overlay_names = {
        variable.name.upper() for variable in prog.variables
        if variable.redefines and variable.redefines.upper() in overlay_buffers
    }

    for line_number, source_line in prog.raw_lines:
        if re.match(r"^\s*66\s+[A-Za-z0-9_-]+\s+.*\bRENAMES\b", source_line, re.IGNORECASE):
            diagnostics.append({
                "code": "UNSUPPORTED_RENAMES",
                "severity": "warning",
                "line": line_number,
                "message": source_line.strip(),
            })
        if re.match(r"^\s*88\s+[A-Za-z0-9_-]+\b", source_line, re.IGNORECASE):
            diagnostics.append({
                "code": "UNSUPPORTED_CONDITION_NAME_88",
                "severity": "warning",
                "line": line_number,
                "message": source_line.strip(),
            })
        overlay_match = re.match(
            r"^\s*\d{1,2}\s+([A-Za-z0-9_-]+)\s+.*\bREDEFINES\b",
            source_line,
            re.IGNORECASE,
        )
        if overlay_match and overlay_match.group(1).upper() not in supported_overlay_names:
            diagnostics.append({
                "code": "UNSUPPORTED_STORAGE_OVERLAY",
                "severity": "warning",
                "line": line_number,
                "message": source_line.strip(),
            })

    for variable in prog.variables:
        if variable.is_group and variable.is_array and not (variable.indexed_by and variable.ascending_key):
            diagnostics.append({
                "code": "OCCURS_GROUP_UNSUPPORTED",
                "severity": "warning",
                "line": next(
                    (
                        line_number for line_number, source_line in prog.raw_lines
                        if re.search(rf"^\s*0*{variable.level}\s+{re.escape(variable.name)}\b", source_line, re.IGNORECASE)
                    ),
                    None,
                ),
                "message": (
                    f"{variable.name} is a group with OCCURS; repeated nested group storage "
                    "is not represented as a list of records"
                ),
            })
        if variable.depending_on and not (variable.is_group and variable.is_array and variable.indexed_by and variable.ascending_key):
            diagnostics.append({
                "code": "OCCURS_DEPENDING_ON_UNSUPPORTED",
                "severity": "warning",
                "line": next(
                    (
                        line_number for line_number, source_line in prog.raw_lines
                        if re.search(rf"^\s*0*{variable.level}\s+{re.escape(variable.name)}\b", source_line, re.IGNORECASE)
                    ),
                    None,
                ),
                "message": (
                    f"{variable.name} OCCURS DEPENDING ON {variable.depending_on}: "
                    "dynamic active length is not implemented; storage uses the maximum occurrence count"
                ),
            })
        if variable.pic and any(code in variable.pic.upper() for code in ("S", "V", "P")):
            declaration_line = next(
                (
                    line_number for line_number, source_line in prog.raw_lines
                    if re.search(
                        rf"^\s*0*{variable.level}\s+{re.escape(variable.name)}\b",
                        source_line,
                        re.IGNORECASE,
                    )
                ),
                None,
            )
            diagnostics.append({
                "code": "PARTIAL_NUMERIC_PIC_SEMANTICS",
                "severity": "warning",
                "line": declaration_line,
                "message": f"{variable.name} PIC {variable.pic}: sign, scale, or scaling semantics are not generally guaranteed",
            })

    if target_language.lower() == "python":
        normalized_variable_names: dict[str, list[str]] = {}
        for variable in prog.variables:
            normalized_variable_names.setdefault(normalize_name(variable.name), []).append(variable.name)
        variable_names = {
            normalize_name(variable.name)
            for variable in prog.variables
            if not variable.parent_name
        }
        for generated_name, source_names in normalized_variable_names.items():
            if len(source_names) > 1:
                diagnostics.append({
                    "code": "PYTHON_IDENTIFIER_COLLISION",
                    "severity": "warning",
                    "line": next(
                        (
                            line_number
                            for variable in prog.variables
                            if variable.name in source_names
                            for line_number, source_line in prog.raw_lines
                            if re.search(
                                rf"^\s*0*{variable.level}\s+{re.escape(variable.name)}\b",
                                source_line,
                                re.IGNORECASE,
                            )
                        ),
                        None,
                    ),
                    "message": (
                        f"Multiple COBOL data-names map to {generated_name!r}: "
                        + ", ".join(source_names)
                    ),
                })
        generated_paragraph_names: dict[str, list[str]] = {}
        if prog.paragraphs.get("__MAIN__"):
            generated_paragraph_names.setdefault("main", []).append("__MAIN__")
        for paragraph_name in prog.paragraphs:
            if paragraph_name == "__MAIN__":
                continue
            generated_paragraph_names.setdefault(normalize_name(paragraph_name), []).append(paragraph_name)
        for generated_name, source_names in generated_paragraph_names.items():
            if len(source_names) > 1 or generated_name in variable_names:
                diagnostics.append({
                    "code": "PYTHON_IDENTIFIER_COLLISION",
                    "severity": "warning",
                    "line": next(
                        (
                            line_number for line_number, source_line in prog.raw_lines
                            if (match := RE_PARAGRAPH.match(source_line.strip()))
                            and match.group(1).upper() in source_names
                        ),
                        None,
                    ),
                    "message": (
                        f"Generated paragraph name {generated_name!r} collides with "
                        f"another paragraph or a WORKING-STORAGE name: {', '.join(source_names)}"
                    ),
                })

    def visit(nodes: list[Node], paragraph: str) -> None:
        for node in nodes:
            if node.kind == "malformed":
                diagnostics.append({
                    "code": "MALFORMED_CONTROL_FLOW",
                    "severity": "error",
                    "line": node.line,
                    "message": node.text,
                    "paragraph": paragraph,
                })
            elif node.kind == "stmt":
                if re.match(
                    r"^(?:ADD|SUBTRACT|MULTIPLY|DIVIDE|COMPUTE)\b",
                    node.text.strip(),
                    re.IGNORECASE,
                ):
                    diagnostics.append({
                        "code": "ARITHMETIC_SIZE_ERROR_UNSUPPORTED",
                        "severity": "warning",
                        "line": node.line,
                        "message": (
                            f"{node.text}: receiving PIC overflow and ON SIZE ERROR "
                            "semantics are not fully implemented"
                        ),
                        "paragraph": paragraph,
                    })
                translated = translate_statement(
                    node.text,
                    set(prog.paragraphs),
                    {v.name.upper(): v for v in prog.variables},
                ) or []
                if any(
                    line.lstrip().startswith(("# COBOL no traducido:", "# PERFORM no traducido:"))
                    for line in translated
                ):
                    diagnostics.append({
                        "code": "UNSUPPORTED_STATEMENT",
                        "severity": "warning",
                        "line": node.line,
                        "message": node.text,
                        "paragraph": paragraph,
                    })
            elif node.kind == "if":
                match = RE_IF_OPEN.match(node.text)
                condition = match.group(1) if match else ""
                diagnostic_condition = mask_cobol_literal_contents(condition)
                comparison = re.search(
                    r"""([A-Za-z][A-Za-z0-9_-]*(?:\([A-Za-z0-9_-]+\))?)\s*(?:<=|>=|<|>)\s*["']""",
                    diagnostic_condition,
                    re.IGNORECASE,
                )
                if comparison:
                    base = re.match(r"[A-Za-z][A-Za-z0-9_-]*", comparison.group(1))
                    variable = (
                        next(
                            (item for item in prog.variables if item.name.upper() == base.group(0).upper()),
                            None,
                        )
                        if base else None
                    )
                    if variable and variable.pic and any(char in variable.pic.upper() for char in ("X", "A")):
                        diagnostics.append({
                            "code": "ALPHANUMERIC_ORDER_COMPARISON_UNSUPPORTED",
                            "severity": "warning",
                            "line": node.line,
                            "message": node.text,
                            "paragraph": paragraph,
                        })
                field_comparison = re.search(
                    r"\b([A-Za-z][A-Za-z0-9_-]*)\b\s*(?:=|==|!=|<>|<=|>=|<|>)\s*([A-Za-z][A-Za-z0-9_-]*)\b",
                    diagnostic_condition,
                    re.IGNORECASE,
                )
                if field_comparison:
                    left_var = next(
                        (item for item in prog.variables if item.name.upper() == field_comparison.group(1).upper()),
                        None,
                    )
                    right_var = next(
                        (item for item in prog.variables if item.name.upper() == field_comparison.group(2).upper()),
                        None,
                    )
                    if (
                        left_var and right_var
                        and left_var.pic and right_var.pic
                        and any(char in left_var.pic.upper() for char in ("X", "A"))
                        and any(char in right_var.pic.upper() for char in ("X", "A"))
                    ):
                        diagnostics.append({
                            "code": "ALPHANUMERIC_FIELD_COMPARISON_UNSUPPORTED",
                            "severity": "warning",
                            "line": node.line,
                            "message": node.text,
                            "paragraph": paragraph,
                        })
                literal_left_comparison = re.search(
                    r"""("(?:[^"]|"")*"|'(?:[^']|'')*')\s*(?:=|==|!=|<>|<=|>=|<|>)\s*([A-Za-z][A-Za-z0-9_-]*)\b""",
                    diagnostic_condition,
                    re.IGNORECASE,
                )
                if literal_left_comparison:
                    right_var = next(
                        (item for item in prog.variables if item.name.upper() == literal_left_comparison.group(2).upper()),
                        None,
                    )
                    if right_var and right_var.pic and any(char in right_var.pic.upper() for char in ("X", "A")):
                        diagnostics.append({
                            "code": "ALPHANUMERIC_LITERAL_LEFT_COMPARISON_UNSUPPORTED",
                            "severity": "warning",
                            "line": node.line,
                            "message": node.text,
                            "paragraph": paragraph,
                        })
            elif node.kind == "evaluate":
                if not any(child.kind == "when" for child in node.body):
                    diagnostics.append({
                        "code": "EVALUATE_WITHOUT_WHEN",
                        "severity": "warning",
                        "line": node.line,
                        "message": node.text,
                        "paragraph": paragraph,
                    })
                subject = node.text[len("EVALUATE"):].strip()
                also_branch = next(
                    (
                        child.text for child in node.body
                        if child.kind == "when"
                        and re.search(r"\bALSO\b", mask_cobol_literal_contents(child.text), re.IGNORECASE)
                    ),
                    None,
                )
                if re.search(r"\bALSO\b", mask_cobol_literal_contents(subject), re.IGNORECASE) or also_branch:
                    diagnostics.append({
                        "code": "UNSUPPORTED_EVALUATE_ALSO",
                        "severity": "warning",
                        "line": node.line,
                        "message": also_branch or node.text,
                        "paragraph": paragraph,
                    })
                subject_base = re.match(r"[A-Za-z][A-Za-z0-9_-]*", subject)
                subject_variable = (
                    next(
                        (item for item in prog.variables if item.name.upper() == subject_base.group(0).upper()),
                        None,
                    )
                    if subject_base else None
                )
                if (
                    subject_variable and subject_variable.pic
                    and any(char in subject_variable.pic.upper() for char in ("X", "A"))
                ):
                    width = pic_character_count(subject_variable.pic)
                    mismatched_literal = next(
                        (
                            child.text.strip() for child in node.body
                            if child.kind == "when" and child.text.strip().upper() != "OTHER"
                            and (literal := decode_cobol_quoted_literal(child.text.strip())) is not None
                            and len(literal) != width
                        ),
                        None,
                    )
                    if mismatched_literal is not None:
                        diagnostics.append({
                            "code": "EVALUATE_ALPHANUMERIC_PADDING_UNSUPPORTED",
                            "severity": "warning",
                            "line": node.line,
                            "message": (
                                f"{subject}: {mismatched_literal} has a different width from "
                                f"PIC {subject_variable.pic}; COBOL comparison padding is not applied"
                            ),
                            "paragraph": paragraph,
                        })

            visit(node.then_branch, paragraph)
            visit(node.else_branch, paragraph)
            visit(node.body, paragraph)

    for paragraph, nodes in prog.paragraphs.items():
        visit(nodes, paragraph)
    return diagnostics


# ============================================================================
# 6. CLI
# ============================================================================

def main() -> int:
    ap = argparse.ArgumentParser(prog="cobol2py", description="Traductor COBOL → Python/Java v0.1.0")
    ap.add_argument("input", type=Path, help="Archivo .cbl o .cob")
    ap.add_argument("--out", type=Path, default=None, help="Archivo de salida")
    ap.add_argument("--format", dest="source_format", choices=("auto", "fixed", "free"), default="auto", help="Formato fuente COBOL (por defecto: auto)")
    ap.add_argument("--copybook-path", action="append", type=Path, default=[], help="Directorio de copybooks (se puede repetir)")
    ap.add_argument("--lang", choices=("python", "java"), default="python", help="Lenguaje de salida (por defecto: python)")
    ap.add_argument(
        "--strict", action="store_true",
        help="Falla si hay construcciones no soportadas, copybooks sin resolver o semántica de datos/aritmética parcialmente cubierta",
    )
    ap.add_argument(
        "--diagnostics-json", action="store_true",
        help="Emite diagnósticos estructurados JSON por stderr",
    )
    args = ap.parse_args()

    if not args.input.exists():
        print(f"No existe: {args.input}", file=sys.stderr)
        return 1

    source, source_encoding = decode_cobol_source(args.input.read_bytes())
    prog = parse_cobol(
        source,
        source_format=args.source_format,
        copybook_paths=args.copybook_path,
        source_path=args.input,
    )
    diagnostics = collect_diagnostics(prog, target_language=args.lang)
    if args.diagnostics_json:
        sys.stderr.write(json.dumps(diagnostics, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    elif diagnostics and args.strict:
        for diagnostic in diagnostics:
            print(
                f"{diagnostic['severity'].upper()} {diagnostic['code']}"
                f" line={diagnostic['line']}: {diagnostic['message']}",
                file=sys.stderr,
            )
    if args.strict and diagnostics:
        return 2

    output = emit_java(prog) if args.lang == "java" else apply_cobol_output_encoding(emit_python(prog), source_encoding)

    if args.out:
        args.out.write_text(output, encoding="utf-8")
        print(f"Escrito: {args.out}", file=sys.stderr)
    else:
        print(output)

    return 0


if __name__ == "__main__":
    sys.exit(main())

# External benchmark revalidation marker; no runtime behavior change.

# External benchmark revalidation: arithmetic subscripts, ALL group MOVE, and nested qualification.
