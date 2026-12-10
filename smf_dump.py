"""Read the explicit-column phpMyAdmin INSERT format used by the forum backup."""

import re

HEADER = re.compile(rb"^INSERT INTO `smf_(\w+)` \(([^\r\n]+)\) VALUES\r?\n$")
COLUMN = re.compile(rb"`([a-z_][a-z_0-9]*)`")
VALUE = rb"(?:'(?:[^'\\]|\\[\s\S]|'')*'|0[xX][0-9a-fA-F]+|NULL|-?\d+(?:\.\d+)?)"
ROW = re.compile(rb"\( *(" + VALUE + rb"(?: *, *" + VALUE + rb")*) *\)\s*([,;])\s*")
TOKEN = re.compile(VALUE)
ESCAPES = {b"0": b"\0", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"Z": b"\x1a"}


def decode(value):
    if value == b"NULL":
        return None
    if value.startswith(b"'"):
        raw = re.sub(rb"\\([\s\S])|''", lambda m: ESCAPES.get(m[1], m[1] or b"'"), value[1:-1])
        return raw.decode("utf-8")
    if value[:2].lower() == b"0x":
        return bytes.fromhex(value[2:].decode("ascii")).decode("utf-8")
    return value.decode("ascii")


def read_rows(path, fields):
    table = None
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            header = HEADER.fullmatch(line)
            if header:
                table = header[1].decode("ascii")
                if table not in fields:
                    table = None
                    continue
                columns = [col.decode("ascii") for col in COLUMN.findall(header[2])]
                indexes = {field: columns.index(field) for field in fields[table]}
                continue
            if table is None:
                continue
            row = ROW.fullmatch(line)
            if not row:
                raise ValueError(f"Unsupported {table} INSERT row at line {number}")
            values = TOKEN.findall(row[1])
            if len(values) != len(columns):
                raise ValueError(f"Unexpected {table} column count at line {number}")
            yield table, {key: decode(values[index]) for key, index in indexes.items()}
            if row[2] == b";":
                table = None
    if table is not None:
        raise ValueError(f"Unterminated {table} INSERT")
