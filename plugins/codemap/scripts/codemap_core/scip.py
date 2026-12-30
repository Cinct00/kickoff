"""Import compiler-resolved references from a SCIP index (scip-dotnet, rust-analyzer, scip-typescript, ...).

codemap keeps producing the symbols; SCIP only answers "which definition does the name on this line refer to?".
Rows are keyed by file hash, so editing a file silently retires its rows and codemap falls back to inference.
Stdlib only: SCIP is protobuf, and the few fields needed here take a small wire reader.
Schema: https://github.com/scip-code/scip/blob/main/scip.proto
"""
from __future__ import annotations

import re
from pathlib import Path

from .util import read_text, safe_path

SCIP_SCHEMA = """
CREATE TABLE IF NOT EXISTS scip_files(path TEXT PRIMARY KEY, hash TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS scip_refs(path TEXT, line INT, name TEXT, dst_path TEXT, dst_line INT,
  PRIMARY KEY(path, line, name, dst_path, dst_line)) WITHOUT ROWID;
"""
DEFINITION = 1  # SymbolRole bit
MAX_SCIP_BYTES = 2_000_000_000


class ScipError(Exception):
    pass


def _varint(b, i):
    out = shift = 0
    while True:
        c = b[i]
        i += 1
        out |= (c & 0x7F) << shift
        if c < 0x80:
            return out, i
        shift += 7
        if shift > 63:
            raise ScipError("malformed SCIP index (varint too long)")


def _fields(b):
    """Yield (field number, value) from one protobuf message. Values are ints or memoryviews."""
    i, n = 0, len(b)
    while i < n:
        key, i = _varint(b, i)
        wire = key & 7
        if wire == 0:
            v, i = _varint(b, i)
        elif wire == 2:
            ln, i = _varint(b, i)
            if i + ln > n:
                raise ScipError("malformed SCIP index (truncated)")
            v = b[i:i + ln]
            i += ln
        elif wire in (1, 5):
            i += 8 if wire == 1 else 4
            continue
        else:
            raise ScipError(f"malformed SCIP index (wire type {wire})")
        yield key >> 3, v


def _occurrence(b):
    line = col = 0
    symbol, roles = "", 0
    for f, v in _fields(b):
        if f == 1 and not isinstance(v, int):  # packed [startLine, startChar, ...]
            line, i = _varint(v, 0)
            col, _ = _varint(v, i)
        elif f in (8, 9) and not isinstance(v, int):  # single_line_range / multi_line_range
            sub = {k: x for k, x in _fields(v)}
            line, col = sub.get(1, 0), sub.get(2, 0)
        elif f == 2:
            symbol = str(v, "utf-8", "replace")
        elif f == 3 and isinstance(v, int):
            roles = v
    return line, col, symbol, roles


def symbol_name(symbol: str):
    """Bare name of a SCIP symbol's last descriptor; None for locals, packages and parameters."""
    if symbol.startswith("local "):
        return None
    m = re.search(r"(?:`((?:[^`]|``)+)`|([\w$+\-]+))(?:\([^()]*\)\.|#|\.|!)$", symbol)
    if not m:
        return None
    name = m.group(1) or m.group(2)
    if name in (".ctor", "<constructor>", "constructor"):  # name the type instead, as call sites do
        owner = re.search(r"(?:`([^`]+)`|([\w$]+))#(?:`[^`]*`|[\w$]+)(?:\([^()]*\))?\.$", symbol)
        name = (owner.group(1) or owner.group(2)) if owner else name
    return name.split("`")[0].rstrip("+0123456789") if re.search(r"[`+]\d+$", name) else name


def documents(data):
    for f, v in _fields(data):
        if f == 2:
            path, occ = "", []
            for g, w in _fields(v):
                if g == 1:
                    path = str(w, "utf-8", "replace").replace("\\", "/")
                elif g == 2:
                    occ.append(_occurrence(w))
            yield path, occ


def import_scip(store, scip_path: Path, prefix: str = "") -> dict:
    """Load a .scip file. prefix: directory of the indexed project, if its paths are relative to a subfolder."""
    if scip_path.stat().st_size > MAX_SCIP_BYTES:
        raise ScipError("SCIP index too large")
    docs = list(documents(memoryview(scip_path.read_bytes())))
    prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
    known = {r[0]: r[1] for r in store.db.execute("SELECT path, hash FROM files WHERE hash IS NOT NULL")}
    defs, fresh, stale = {}, [], 0
    for path, occ in docs:
        path = prefix + path
        if path not in known:
            continue
        fp = safe_path(store.root, path)
        text = read_text(fp) if fp else None
        if text is None:
            continue
        lines = text.split("\n")
        ok = bad = 0
        named = []
        for line, col, symbol, roles in occ:
            name = symbol_name(symbol)
            if not name:
                continue
            m = re.match(r"[@`]?([A-Za-z_$][\w$]*)", lines[line][col:]) if line < len(lines) else None
            # The artifact must describe this version of the file, or line numbers would point at the wrong code.
            if m and m.group(1) == name:
                ok += 1
            elif roles & DEFINITION and name.isidentifier():
                bad += 1
            named.append((line + 1, m.group(1) if m else name, symbol, roles))
        if bad and bad > ok * 0.1:
            stale += 1
            continue
        fresh.append((path, named))
        for line, _n, symbol, roles in named:
            if roles & DEFINITION:
                defs.setdefault(symbol, (path, line))
    store.db.executescript(SCIP_SCHEMA)
    rows = 0
    store.db.execute("BEGIN")
    for path, named in fresh:
        store.db.execute("DELETE FROM scip_refs WHERE path=?", (path,))
        store.db.execute("INSERT OR REPLACE INTO scip_files VALUES(?,?)", (path, known[path]))
        batch = {(path, line, name, *defs[symbol]) for line, name, symbol, roles in named
                 if symbol in defs and not roles & DEFINITION}
        store.db.executemany("INSERT OR IGNORE INTO scip_refs VALUES(?,?,?,?,?)", batch)
        rows += len(batch)
    store.db.execute("COMMIT")
    return {"documents": len(docs), "matched": len(fresh), "stale": stale, "references": rows}
