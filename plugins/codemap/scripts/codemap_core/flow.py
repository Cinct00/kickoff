"""Symbol-level call edges, resolved on demand, and call paths between two symbols.

Every edge says how it was resolved, strongest first:
  scip      the compiler said so (codemap scip import)
  typed     receiver type found from a field, parameter, local, `this`/`self` or a static call
  di        interface member -> the implementation registered for it in the DI container (C#)
  dispatch  interface/trait/abstract/virtual member -> implementation (may be one of several)
  name      the only definition of that name in the repository
An ambiguous call yields no edge: a wrong edge costs an agent more than a missing one.
"""
from __future__ import annotations

import re
import sqlite3
from bisect import bisect_right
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
TYPE_BEFORE = re.compile(r"\b([A-Z]\w*)" + GENERIC + r"\??(?:\[\])?\s+$")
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
        self._ext = {}
        self._member, self._types, self._impls, self._di = {}, {}, None, None
        self._text, self._sites, self._scip, self._imports, self._recv = {}, {}, {}, {}, {}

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
        if seen is None:
            key = (type_name, member)
            if key not in self._member:
                self._member[key] = self._find_members(type_name, member, set())
            return self._member[key]
        return self._find_members(type_name, member, seen)

    def _find_members(self, type_name, member, seen):
        if type_name in seen or len(seen) > 12:
            return []
        seen.add(type_name)
        # CROSS JOIN fixes the order: from the few types of that name to their members, never from every `Set` in the repo.
        hit = [r[0] for name in (type_name, *self._dotted_impls().get(type_name, ())) for r in self.db.execute(
            f"SELECT m.id FROM symbols t CROSS JOIN symbols m ON m.parent_id=t.id WHERE t.name=? AND t.kind IN ({TK}) "
            "AND m.name=? AND m.kind IN ('function','method')", (name, member))]
        if hit:
            return hit
        for (base,) in self.db.execute(f"SELECT DISTINCT b.base FROM symbols t CROSS JOIN bases b ON b.symbol_id=t.id WHERE t.name=? "
                                       f"AND t.kind IN ({TK})", (type_name,)).fetchall():
            hit = self._members(base.split(".")[-1].split("<")[0], member, seen)
            if hit:
                return hit
        return []

    def _extensions(self, name):
        """C# extension methods of that name."""
        if name not in self._ext:
            self._ext[name] = [r[0] for r in self.db.execute(
                "SELECT id, signature FROM symbols WHERE name=? AND kind='method' AND signature LIKE '%this %'", (name,))
                if re.search(r"\(\s*this\s", r[1])]
        return self._ext[name]

    def _dotted_impls(self):
        """Rust `impl Sink for sinks::UTF8` is stored as `sinks.UTF8`: {last segment: [full names]}"""
        if self._impls is None:
            self._impls = {}
            for (n,) in self.db.execute("SELECT DISTINCT name FROM symbols WHERE kind='impl' AND name LIKE '%.%'"):
                self._impls.setdefault(n.rsplit(".", 1)[-1], []).append(n)
        return self._impls

    def _is_type(self, name):
        if name not in self._types:
            self._types[name] = self.db.execute(f"SELECT 1 FROM symbols WHERE name=? AND kind IN ({TK}) AND kind!='impl' LIMIT 1",
                                                (name,)).fetchone() is not None
        return self._types[name]

    @staticmethod
    def _type_in(text, var, lang):
        """Declared type of `var` in a declaration, parameter list or initialiser."""
        if var not in text:
            return None
        v = re.escape(var)
        if lang in ("csharp", "java"):
            for m in re.finditer(r"(?<=\s)" + v + r"\b(?=\s*(?:[,)=;{]|$|in\b))", text):  # look back from the name: cheap on long bodies
                d = TYPE_BEFORE.search(text, max(0, m.start() - 200), m.start())
                if d:
                    return d.group(1)
            pats = [r"\b" + v + r"\s*=\s*new\s+([A-Z]\w*)", r"\b" + v + r"\s*=\s*[\w.]+\.Get(?:Required)?(?:Keyed)?Service\s*<\s*([\w.]+)"]
        else:
            pats = [r"\b" + v + r"\s*\??\s*:\s*([^,;=(){}]+(?:<[^;=(){}]*>)?)", r"\b" + v + r"\s*(?::=|=)\s*&?(?:new\s+)?([A-Z]\w*)\s*(?:::|\(|\{)"]
        for p in pats:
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
                got = re.search(r"\.Get(?:Required)?(?:Keyed)?Service\s*<\s*(?:\w+\.)*([A-Z]\w*)" + GENERIC + r"\s*>\s*$", body[max(0, j - 200):j])
                if got:
                    return got.group(1)
                m = re.search(r"(?:\bnew\s+([A-Z]\w*)" + GENERIC + r"|\b([A-Z]\w*)(?:::<[^<>]*>)?::(?:new|default|from|with_\w+))\s*$", body[max(0, j - 200):j])
                return (m.group(1) or m.group(2)) if m else None
        return None

    def _receiver_type(self, s, owner, recv, lang, lines):
        key = (s["id"], recv)
        if key not in self._recv:
            self._recv[key] = self._infer(s, owner, recv, lang, lines)
        return self._recv[key]

    def _infer(self, s, owner, recv, lang, lines):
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
                ext = self._extensions(name) if lang == "csharp" else []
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
            for sid, name in self.db.execute("SELECT s.id, s.name FROM bases b JOIN symbols s ON s.id=b.symbol_id WHERE b.base=?", (n,)).fetchall():
                todo.append(name)
                out += [r[0] for r in self.db.execute("SELECT id FROM symbols WHERE parent_id=? AND name=? AND kind IN ('function','method')",
                                                      (sid, m["name"]))]
        return [i for i in dict.fromkeys(out) if i != m["id"]]

    def _registered(self, m, impls):
        """The implementations of an interface member that the DI container provides: {symbol id: registration}."""
        owner = self._owner(m) if impls and m["lang"] == "csharp" else None
        if owner is None or owner["kind"] not in ("interface", "class"):
            return {}
        if self._di is None:
            from .di import DI
            self._di = DI(self)
        out = {}
        for t, reg in self._di.implementations(owner["name"]).items():
            for i in self._members(t, m["name"]):  # may be inherited from a base class
                if i in impls:
                    out.setdefault(i, reg)
        return out

    def registration(self, caller, impl):
        """`path:line` of the registration behind a di edge."""
        r = self._registered(self.sym(caller), self._implementations(self.sym(caller))).get(impl)
        return f"{r.lifetime} {r.path}:{r.line}" if r else ""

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
        impls = self._implementations(s)
        registered = self._registered(s, impls)
        for impl in [*registered, *(i for i in impls if i not in registered)]:
            if impl not in seen:
                seen.add(impl)
                out.append((impl, self.sym(impl)["line"], "di" if impl in registered else "dispatch"))
        self._sites[sid] = out
        return out

    def _ancestors(self, type_name):
        out, todo = [], [type_name]
        while todo and len(out) < 60:
            n = todo.pop()
            for (b,) in self.db.execute("SELECT DISTINCT b.base FROM symbols t CROSS JOIN bases b ON b.symbol_id=t.id WHERE t.name=?", (n,)):
                if b not in out and b != type_name:
                    out.append(b)
                    todo.append(b)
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
        for sid in targets:  # the interface, trait or base members it implements
            s = self.sym(sid)
            owner = self._owner(s)
            for t in self._ancestors(owner["name"]) if owner is not None else ():
                for (i,) in self.db.execute(f"SELECT m.id FROM symbols t CROSS JOIN symbols m ON m.parent_id=t.id WHERE t.name=? AND t.kind IN ({TK}) "
                                            "AND m.name=? AND m.kind IN ('function','method')", (t, s["name"])).fetchall():
                    if i not in want and sid in self._implementations(self.sym(i)):
                        want[i] = i
        out = []
        for n in names:
            rx = re.compile(r"\b" + re.escape(n) + r"\s*(?:::)?\s*[(<]")
            for (fid,) in self.db.execute("SELECT file_id FROM idents WHERE name=?", (n,)).fetchall():
                lines = self.code(fid)[2]
                spans = self.db.execute("SELECT id, line, end_line, name FROM symbols WHERE file_id=? AND kind IN ('function','method') ORDER BY line, end_line DESC", (fid,)).fetchall()
                begins, declared = [r[1] for r in spans], {r[1] for r in spans if r[3] == n}
                seen = set()
                for ln, text in enumerate(lines, 1):
                    if n not in text:
                        continue
                    hits = len(rx.findall(text))
                    if hits <= (ln in declared):  # only the declaration of a method with that name
                        continue
                    for r in reversed(spans[max(0, bisect_right(begins, ln) - 50):bisect_right(begins, ln)]):
                        if r[2] >= ln:  # latest start that still contains the line: the innermost function
                            seen.add(r[0])
                            break
                for sid in seen:
                    out += [(sid, line, how, t) for t, line, how in self.edges(sid) if t in want and how not in ("di", "dispatch")]
        return list(dict.fromkeys(out))

    def path(self, starts, goals, depth=10, max_nodes=4000):
        """Shortest call path. Where the container registers an implementation, others are tried only if that fails."""
        chain, reached = self._search(starts, goals, depth, max_nodes, True)
        if chain is None and goals and self._skipped:
            return self._search(starts, goals, depth, max_nodes, False)
        return chain, reached

    def _search(self, starts, goals, depth, max_nodes, registered_only):
        self._skipped = False
        prev = {i: None for i in starts}
        todo = deque((i, 0) for i in starts)
        while todo and len(prev) < max_nodes:
            sid, d = todo.popleft()
            if sid in goals:
                return self.chain(prev, sid), prev
            if d < depth:
                edges = self.edges(sid)
                if registered_only and any(e[2] == "di" for e in edges):
                    self._skipped |= any(e[2] == "dispatch" for e in edges)
                    edges = [e for e in edges if e[2] != "dispatch"]
                for t, line, how in edges:
                    if t not in prev:
                        prev[t] = (sid, line, how)
                        todo.append((t, d + 1))
        return None, prev

    @staticmethod
    def chain(prev, sid):
        """[(symbol id, call line, how)] from the start of a search to sid."""
        out = []
        while sid is not None:
            p = prev[sid]
            out.append((sid, p[1] if p else None, p[2] if p else None))
            sid = p[0] if p else None
        return out[::-1]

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
