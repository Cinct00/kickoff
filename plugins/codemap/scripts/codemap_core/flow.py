"""Symbol-level call edges, resolved on demand, and call paths between two symbols.

Every edge says how it was resolved, strongest first:
  scip      the compiler said so (codemap scip import)
  typed     receiver type found from a field, parameter, local, `this`/`self` or a static call
  dispatch  interface/trait/abstract/virtual member -> implementation (may be one of several)
  name      the only definition of that name in the repository
An ambiguous call yields no edge: a wrong edge costs an agent more than a missing one.
"""
from __future__ import annotations

import re
import sqlite3
from collections import deque

from .extract import mask
from .lexer import mask_csharp, mask_rust
from .util import read_text, safe_path

TYPE_KINDS = ("class", "struct", "interface", "trait", "enum", "record", "impl", "union", "type", "protocol", "object")
CALL_KINDS = ("function", "method")
TK = ",".join(f"'{k}'" for k in TYPE_KINDS)
GENERIC = r"(?:<[^<>;(){}]*(?:<[^<>;(){}]*(?:<[^<>;(){}]*>[^<>;(){}]*)*>[^<>;(){}]*)*>)?"
CALL_RX = re.compile(r"(?:\b([A-Za-z_]\w*)" + GENERIC + r"\s*(?:[?!]?\.|::)\s*|([)\]?])\s*(?:[?!]?\.)\s*)?"
                     r"\b([A-Za-z_]\w*)\s*(?:::)?" + GENERIC + r"\s*\(")
SELF = {"this", "self", "base", "super", "Self"}
WRAPPERS = {"Arc", "Rc", "Box", "Option", "Mutex", "RwLock", "RefCell", "Lazy", "Nullable", "Pin"}
BOUNDARIES = (  # where a static path really ends: say so instead of guessing (idea from CodeGraph/SpannerCG)
    ("reflection", re.compile(r"\bActivator\.CreateInstance|\.GetMethod\s*\(|\.DynamicInvoke\s*\(|\bMethodInfo\b")),
    ("typed message", re.compile(r"\.(?:Send|Publish|Dispatch)(?:Async)?\s*(?:<[^<>\n]*>)?\s*\(\s*new\s+(\w+)")),
    ("event/delegate", re.compile(r"\b\w+\s*\??\.\s*Invoke\s*\(|\b[A-Z]\w*\s*\+=\s*(?:[A-Z]\w*\s*;|\(|\w+\s*=>)")),
    ("channel/queue", re.compile(r"\.(?:Writer\.)?(?:TryWrite|WriteAsync|TryEnqueue|Enqueue|TryPublish|try_send|send)\s*\(")),
    ("DI lookup", re.compile(r"\.Get(?:Required)?(?:Keyed)?Service\s*(?:<\s*(\w+))?")),
)


class Flow:
    def __init__(self, q):
        self.q, self.db, self.root = q, q.db, q.s.root
        self._text, self._sites, self._scip, self._imports = {}, {}, {}, {}

    # ------------------------------------------------------------------ source
    def code(self, fid):
        """(path, lang, code lines with comments and strings blanked)"""
        if fid not in self._text:
            path, lang = self.db.execute("SELECT path, lang FROM files WHERE id=?", (fid,)).fetchone()
            fp = safe_path(self.root, path)
            text = (read_text(fp) if fp else None) or ""
            code = (mask_csharp(text)[0] if lang == "csharp" else mask_rust(text)[0] if lang == "rust"
                    else mask(text, "python_fallback" if lang == "python" else lang)[0])
            self._text[fid] = (path, lang, code.split("\n"))
        return self._text[fid]

    def sym(self, sid):
        return self.db.execute("SELECT s.*, f.path, f.lang FROM symbols s JOIN files f ON f.id=s.file_id WHERE s.id=?",
                               (sid,)).fetchone()

    def _visible(self, fid):
        if fid not in self._imports:
            self._imports[fid] = {fid} | {r[0] for r in self.db.execute(
                "SELECT target_id FROM imports WHERE file_id=? AND target_id IS NOT NULL", (fid,))}
        return self._imports[fid]

    def _owner(self, s):
        """Nearest enclosing type of a symbol."""
        pid = s["parent_id"]
        while pid is not None:
            p = self.db.execute("SELECT * FROM symbols WHERE id=?", (pid,)).fetchone()
            if p is None or p["kind"] in TYPE_KINDS:
                return p
            pid = p["parent_id"]
        return None

    # ------------------------------------------------------------------ resolution
    def _members(self, type_name, member, seen=None):
        """Methods called `member` on a type, or on the closest base type that has one."""
        seen = seen if seen is not None else set()
        if type_name in seen or len(seen) > 12:
            return []
        seen.add(type_name)
        hit = [r[0] for r in self.db.execute(
            f"SELECT m.id FROM symbols m JOIN symbols t ON t.id=m.parent_id WHERE m.name=? AND m.kind IN ('function','method') "
            f"AND t.kind IN ({TK}) AND (t.name=? OR t.name LIKE ?)", (member, type_name, "%." + type_name))]
        if hit:
            return hit
        for (base,) in self.db.execute(f"SELECT DISTINCT b.base FROM bases b JOIN symbols t ON t.id=b.symbol_id WHERE t.name=? "
                                       f"AND t.kind IN ({TK})", (type_name,)).fetchall():
            hit = self._members(base.split(".")[-1].split("<")[0], member, seen)
            if hit:
                return hit
        return []

    def _is_type(self, name):
        return self.db.execute(f"SELECT 1 FROM symbols WHERE name=? AND kind IN ({TK}) AND kind!='impl' LIMIT 1",
                               (name,)).fetchone() is not None

    @staticmethod
    def _type_in(text, var, lang):
        """Declared type of `var` in a declaration, parameter list or initialiser."""
        v = re.escape(var)
        if lang in ("csharp", "java"):
            pats = [r"\b([A-Z]\w*)" + GENERIC + r"\??\s+" + v + r"\b\s*(?:[,)=;{]|$|\bin\b)", r"\b" + v + r"\s*=\s*new\s+([A-Z]\w*)"]
        else:
            pats = [r"\b" + v + r"\s*\??\s*:\s*([^,;=(){}]+(?:<[^;=(){}]*>)?)", r"\b" + v + r"\s*(?::=|=)\s*&?(?:new\s+)?([A-Z]\w*)\s*(?:::|\(|\{)"]
        for i, p in enumerate(pats):
            m = re.search(p, text)
            if m:
                names = [n for n in re.findall(r"\b[A-Z]\w*", m.group(1)) if n not in WRAPPERS]
                if names:
                    return names[0]
        return None

    @staticmethod
    def _constructed(body, pos):
        """Type built by the call that ends just before pos: `new T(...).Run()`, `T::new(...).run()`."""
        i = body.rfind(")", 0, pos)
        depth = 0
        for j in range(i, max(-1, i - 4000), -1):
            depth += (body[j] == ")") - (body[j] == "(")
            if depth == 0:
                m = re.search(r"(?:\bnew\s+([A-Z]\w*)" + GENERIC + r"|\b([A-Z]\w*)(?:::<[^<>]*>)?::(?:new|default|from|with_\w+))\s*$", body[max(0, j - 200):j])
                return (m.group(1) or m.group(2)) if m else None
        return None

    def _receiver_type(self, s, owner, recv, lang, lines):
        t = self._type_in("\n".join(lines[s["line"] - 1:s["end_line"]]), recv, lang)
        if not t and owner is not None:
            for f in self.db.execute("SELECT f.signature FROM symbols f JOIN symbols t ON t.id=f.parent_id WHERE f.name=? AND "
                                     "f.kind IN ('field','property','var','const') AND t.name=?", (recv, owner["name"])):
                t = t or self._type_in(f[0], recv, lang)
            if not t:  # Rust/TS/Go fields are not symbols: read them from the type's own body
                for d in self.db.execute(f"SELECT file_id, line, end_line FROM symbols WHERE name=? AND kind IN ({TK}) AND kind!='impl' "
                                         "LIMIT 4", (owner["name"].split(".")[-1],)).fetchall():
                    t = t or self._type_in("\n".join(self.code(d[0])[2][d[1] - 1:d[2]]), recv, lang)
        if t and lang == "rust" and not self._is_type(t):  # generic parameter: use its trait bound
            m = re.search(r"\b" + re.escape(t) + r"\s*:\s*(?:&?'\w+\s*\+\s*)?([A-Z]\w*)", "\n".join(lines))
            t = m.group(1) if m else t
        return t

    def _scip_target(self, s, line, name):
        """Compiler-resolved target ids, [] when the compiler saw no in-repo target, None when the file is not covered."""
        path = s["path"]
        if path not in self._scip:
            try:
                r = self.db.execute("SELECT 1 FROM scip_files c JOIN files f ON f.path=c.path AND f.hash=c.hash WHERE c.path=?", (path,)).fetchone()
            except sqlite3.OperationalError:
                r = None
            self._scip[path] = bool(r)
        if not self._scip[path]:
            return None
        out = []
        for dp, dl in self.db.execute("SELECT dst_path, dst_line FROM scip_refs WHERE path=? AND line=? AND name=?", (path, line, name)):
            r = self.db.execute("SELECT s.id FROM symbols s JOIN files f ON f.id=s.file_id WHERE f.path=? AND s.kind IN ('function','method','const','var') "
                                "AND s.line<=? AND s.end_line>=? ORDER BY abs(s.line-?), s.end_line-s.line LIMIT 1", (dp, dl, dl, dl)).fetchone()
            if r:
                out.append(r[0])
        return out

    def _resolve(self, s, owner, recv, chained, name, line, lang, lines, built=None):
        hit = self._scip_target(s, line, name)
        if hit is not None:
            return hit, "scip"
        if recv in SELF or (recv is None and not chained and owner is not None):
            hit = self._members(owner["name"].split(".")[-1], name) if owner is not None else []
            if hit:
                return hit, "typed"
            if recv in SELF:
                return [], ""
        elif recv is not None or built:
            # A C# property is often named after its type (`Basket Basket`), so a declaration wins over the type name.
            t = built or self._receiver_type(s, owner, recv, lang, lines) or (recv if self._is_type(recv) else None)
            hit = self._members(t, name) if t else []
            if hit:
                return hit, "typed"
            if t or recv[:1].isupper():  # type known, or external (`File.Open`): only a C# extension method can still match
                ext = [r[0] for r in self.db.execute("SELECT id, signature FROM symbols WHERE name=? AND kind='method'", (name,))
                       if lang == "csharp" and re.search(r"\(\s*this\s", r[1] or "")]
                return (ext, "name") if len(ext) == 1 else ([], "")
        want_free = recv is None and not chained
        rows = self.db.execute("SELECT s.id, s.kind, s.file_id, s.signature, p.kind FROM symbols s LEFT JOIN symbols p ON p.id=s.parent_id "
                               "WHERE s.name=? AND s.kind IN ('function','method') LIMIT 40", (name,)).fetchall()
        if want_free:
            ctor = [r[0] for r in rows if self.db.execute("SELECT 1 FROM symbols WHERE id=(SELECT parent_id FROM symbols WHERE id=?) AND name=?",
                                                          (r[0], name)).fetchone()]
            if ctor:
                return ctor[:4], "typed"
            rows = [r for r in rows if r[4] not in TYPE_KINDS]
            rows = [r for r in rows if r[2] == s["file_id"]] or rows
        else:  # `x.f()` with x unknown can only be a member (C# extension methods are members of a static class)
            rows = [r for r in rows if r[4] in TYPE_KINDS]
        return ([rows[0][0]], "name") if len(rows) == 1 and len(name) > 3 else ([], "")

    def _implementations(self, m):
        """Overrides of an interface, trait, abstract or virtual member."""
        t = self._owner(m)
        if t is None or not (t["kind"] in ("interface", "trait", "protocol") or re.search(r"\b(abstract|virtual|override)\b", m["signature"] or "")):
            return []
        out, todo, seen = [], [t["name"]], set()
        while todo and len(out) < 40:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            for sid, name in self.db.execute("SELECT s.id, s.name FROM bases b JOIN symbols s ON s.id=b.symbol_id WHERE b.base=? OR b.base LIKE ?",
                                             (n, n + "<%")).fetchall():
                todo.append(name)
                out += [r[0] for r in self.db.execute("SELECT id FROM symbols WHERE parent_id=? AND name=? AND kind IN ('function','method')",
                                                      (sid, m["name"]))]
        return [i for i in dict.fromkeys(out) if i != m["id"]]

    def edges(self, sid):
        """[(target id, line, how)] for the calls made in a symbol's body."""
        if sid in self._sites:
            return self._sites[sid]
        s = self.sym(sid)
        _path, lang, lines = self.code(s["file_id"])
        owner = self._owner(s)
        body = "\n".join(lines[s["line"] - 1:s["end_line"]])
        out, seen, first = [], set(), True
        for m in CALL_RX.finditer(body):
            recv, chained, name = m.group(1), bool(m.group(2)), m.group(3)
            if first and name == s["name"]:  # the declaration itself
                first = False
                continue
            line = s["line"] + body.count("\n", 0, m.start(3))
            built = self._constructed(body, m.start(3)) if chained else None
            hits, how = self._resolve(s, owner, recv, chained, name, line, lang, lines, built)
            if len(hits) > 1:  # same type name in several namespaces: keep the ones this file can see
                visible = [h for h in hits if self.sym(h)["file_id"] in self._visible(s["file_id"])]
                hits = visible or hits
            for h in hits:
                if h != sid and h not in seen:
                    seen.add(h)
                    out.append((h, line, how))
        for impl in self._implementations(s):
            if impl not in seen:
                out.append((impl, self.sym(impl)["line"], "dispatch"))
        self._sites[sid] = out
        return out

    def callers(self, targets):
        """[(caller id, line, how, called id)]: calls that resolve to a target, or to the interface member it implements."""
        want, names = {}, set()
        for sid in targets:
            s = self.sym(sid)
            names.add(s["name"])
            owner = self._owner(s)
            if owner is not None and s["name"] == owner["name"]:
                names.add(owner["name"])
            want[sid] = sid
        for n in names:  # every member of that name whose implementations include a target
            for (i,) in self.db.execute("SELECT id FROM symbols WHERE name=? AND kind IN ('function','method')", (n,)).fetchall():
                if i not in want and any(x in targets for x in self._implementations(self.sym(i))):
                    want[i] = i
        out = []
        for n in names:
            rx = re.compile(r"\b" + re.escape(n) + r"\b")
            for (fid,) in self.db.execute("SELECT file_id FROM idents WHERE name=?", (n,)).fetchall():
                lines = self.code(fid)[2]
                spans = self.db.execute("SELECT id, line, end_line FROM symbols WHERE file_id=? AND kind IN ('function','method')", (fid,)).fetchall()
                seen = set()
                for ln, text in enumerate(lines, 1):
                    if rx.search(text):
                        inner = [r for r in spans if r[1] <= ln <= r[2]]
                        if inner:
                            seen.add(min(inner, key=lambda r: r[2] - r[1])[0])
                for sid in seen:
                    out += [(sid, line, how, t) for t, line, how in self.edges(sid) if t in want and how != "dispatch"]
        return list(dict.fromkeys(out))

    def path(self, starts, goals, depth=10, max_nodes=4000):
        prev = {i: None for i in starts}
        todo = deque((i, 0) for i in starts)
        while todo and len(prev) < max_nodes:
            sid, d = todo.popleft()
            if sid in goals:
                chain = []
                while sid is not None:
                    p = prev[sid]
                    chain.append((sid, p[1] if p else None, p[2] if p else None))
                    sid = p[0] if p else None
                return chain[::-1], prev
            if d < depth:
                for t, line, how in self.edges(sid):
                    if t not in prev:
                        prev[t] = (sid, line, how)
                        todo.append((t, d + 1))
        return None, prev

    def boundaries(self, sids, limit=8):
        out = []
        for sid in sids:
            s = self.sym(sid)
            path, _lang, lines = self.code(s["file_id"])
            for n in range(s["line"], s["end_line"] + 1):
                for label, rx in BOUNDARIES:
                    if rx.search(lines[n - 1]):
                        out.append(f"  {label}: {path}:{n} in {s['qualname']}: {lines[n - 1].strip()[:110]}")
                        break
                if len(out) >= limit:
                    return out
        return out
