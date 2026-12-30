"""Dependency injection registrations in C#: which implementation the container hands out for a service.

Reads Microsoft.Extensions.DependencyInjection calls straight from the source on demand (no index table to keep fresh):
  AddScoped<IFoo, Foo>()   AddSingleton<Foo>()   AddScoped(typeof(IRepo<>), typeof(Repo<>))   TryAdd…   AddKeyed…
  AddSingleton<IFoo>(sp => new Foo(…))   AddSingleton<IFoo>(sp => sp.GetRequiredService<Foo>())
  AddHttpClient<IFoo, Foo>()   AddHostedService<Foo>()   AddDbContext<Foo>()   ServiceDescriptor.Scoped<IFoo, Foo>()
A registration whose implementation is only known at runtime is reported as such, never guessed.
"""
from __future__ import annotations

import re
from collections import namedtuple

LIFETIMES = ("Scoped", "Singleton", "Transient")
OTHER = {"HttpClient": "Transient", "HostedService": "Singleton", "DbContext": "Scoped", "DbContextPool": "Scoped"}
METHODS = [f"{t}Add{k}{l}" for t in ("", "Try") for k in ("", "Keyed") for l in LIFETIMES] + ["Add" + o for o in OTHER]
CALL = re.compile(r"\.\s*(?:Try)?Add(Keyed)?(" + "|".join((*LIFETIMES, *sorted(OTHER, key=len, reverse=True))) + r")\s*(?=[<(])"
                  r"|\bServiceDescriptor\s*\.\s*(Keyed)?(" + "|".join(LIFETIMES) + r")\s*(?=[<(])")
SCAN = re.compile(r"\.\s*(Scan(?=\s*\(\s*\w+\s*=>)|RegisterAssemblyTypes|AddMediatR|AddValidatorsFromAssembly\w*|AddAutoMapper)\s*(?=[<(])")
NAME = r"(?:global::)?([A-Za-z_][\w.]*(?:\s*<[^;{}()]*>)?)"
Reg = namedtuple("Reg", "service impl lifetime path line is_test note")  # impl: None when only known at runtime


def bare(t: str) -> str:
    """`Ns.IRepo<Order>` -> `IRepo`"""
    return re.sub(r"\s*<.*", "", t.strip(), flags=re.S).rsplit(".", 1)[-1].strip()


def _balanced(code, i, open_, close):
    """Text inside the bracket that starts at i, and the index after it."""
    depth = 0
    for j in range(i, min(len(code), i + 20000)):
        c = code[j]
        if c == open_:
            depth += 1
        elif c == close and not (close == ">" and code[j - 1] == "="):
            depth -= 1
            if depth == 0:
                return code[i + 1:j], j + 1
    return "", i


def _split(text):
    """Split on top-level commas."""
    out, depth, cur = [], 0, ""
    for k, c in enumerate(text):
        if c in "<([{":
            depth += 1
        elif c in ")]}" or (c == ">" and text[k - 1:k] != "="):
            depth -= 1
        if c == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += c
    return [p for p in (x.strip() for x in [*out, cur]) if p]


def _produced(expr):
    """[(type or None, note)] built by a factory lambda, an instance expression or a typeof."""
    expr = expr.strip()
    m = re.match(r"typeof\s*\(\s*" + NAME + r"\s*\)$", expr)
    if m:
        return [(m.group(1), "")]
    lam = re.match(r"(?:static\s+)?(?:\w+|\([^()]*\))\s*=>\s*", expr)
    body, results = expr[lam.end():] if lam else expr, []
    if lam and body.startswith("{"):
        exprs = [e.strip() for e in re.findall(r"\breturn\b([^;]*);", body)]
    else:
        exprs = [body]
    for e in exprs:
        n = re.match(r"\(?\s*new\s+" + NAME, e)
        f = re.match(r"\w+\s*\.\s*Get(?:Required)?(?:Keyed)?Service\s*<", e) or re.match(r"ActivatorUtilities\s*\.\s*(?:CreateInstance|GetServiceOrCreateInstance)\s*<", e)
        if n:
            results.append((n.group(1), "factory" if lam else "instance"))
        elif f:
            results.append((_balanced(e, f.end() - 1, "<", ">")[0], "forwards"))
        elif re.match(r"new\s*\(", e):
            results.append(("", "factory" if lam else "instance"))  # target-typed new(): the service itself
        else:
            results.append((None, "chosen at runtime"))
    return results or [(None, "chosen at runtime")]


class DI:
    def __init__(self, flow):
        self.flow, self.db = flow, flow.db
        self._regs = self._scans = self._untyped = None

    def registrations(self):
        if self._regs is None:
            self._regs, self._scans, self._untyped = [], [], []
            marks = ",".join("?" * (len(METHODS) + 6))
            names = [*METHODS, "ServiceDescriptor", "Scan", "RegisterAssemblyTypes", "AddMediatR", "AddValidatorsFromAssembly", "AddAutoMapper"]
            for fid, path, is_test in self.db.execute(
                    f"SELECT DISTINCT f.id, f.path, f.is_test FROM idents i JOIN files f ON f.id=i.file_id WHERE f.lang='csharp' AND i.name IN ({marks}) "
                    "ORDER BY f.path", names).fetchall():
                self._parse("\n".join(self.flow.code(fid)[2]), path, bool(is_test))
        return self._regs

    def scans(self):
        self.registrations()
        return self._scans

    def _parse(self, code, path, is_test):
        for m in SCAN.finditer(code):
            self._scans.append((m.group(1), path, code.count("\n", 0, m.start(1)) + 1))
        for m in CALL.finditer(code):
            kind, keyed = m.group(2) or m.group(4), m.group(1) or m.group(3)
            life, i = OTHER.get(kind, kind), m.end()
            generics = []
            if code[i] == "<":
                inner, i = _balanced(code, i, "<", ">")
                generics = _split(inner)
                while i < len(code) and code[i].isspace():
                    i += 1
            if i >= len(code) or code[i] != "(":
                continue
            args = _split(_balanced(code, i, "(", ")")[0])
            if kind in OTHER and kind != "HostedService" and not generics:
                continue  # AddHttpClient("name"), not a typed registration
            if keyed and args:
                args = args[1:] if generics else [args[0], *args[2:]]  # the key
            if not generics:
                if not args:
                    continue
                first = re.match(r"typeof\s*\(\s*" + NAME + r"\s*\)$", args[0])
                if first:
                    generics, args = [first.group(1)], args[1:]
                elif "=>" in args[0] or args[0].startswith("new "):
                    generics = [t for t, _n in _produced(args[0]) if t][:1]
                if not generics:
                    if not re.match(r"this\s", args[0]):  # not a declaration of the extension method itself
                        self._untyped.append((path, code.count("\n", 0, m.start(2) if m.group(2) else m.start()) + 1))
                    continue
            service = generics[0]
            if len(generics) >= 2 and kind != "HostedService":
                made = [(generics[1], "")]
            elif args and kind not in OTHER:
                made = _produced(args[0])
            else:
                made = [(service, "")]
            for impl, note in dict.fromkeys(made):
                if impl and re.match(r"T([A-Z]\w*)?$", bare(impl)) and not self.flow._is_type(bare(impl)):
                    impl, note = None, f"type parameter {bare(impl)}"  # a generic helper: its callers choose
                note = " ".join(x for x in ("keyed" if keyed else "", note) if x)
                self._regs.append(Reg(service, service if impl == "" else impl, life, path, code.count("\n", 0, m.start()) + 1, is_test, note))

    def _final(self, impl, depth=0):
        """Follow `sp => sp.GetRequiredService<IBar>()` until a type that is not itself registered as something else."""
        nxt = [r for r in self.registrations() if bare(r.service) == impl and r.impl and bare(r.impl) != impl and not r.is_test]
        return [impl] if not nxt or depth > 4 else [x for r in nxt for x in self._final(bare(r.impl), depth + 1)]

    def implementations(self, service):
        """{implementation type: registration} for a service, from non-test code. {} if nothing is registered."""
        out = {}
        for r in self.registrations():
            if r.impl and not r.is_test and bare(r.service) == service:
                for t in self._final(bare(r.impl)) if "forwards" in r.note else [bare(r.impl)]:
                    out.setdefault(t, r)
        return out

    def consumers(self, service):
        """[(type, path, line)] whose constructor takes the service, or that ask the container for it."""
        rx, out = re.compile(r"\b" + re.escape(service) + r"\b"), []
        for fid, path in self.db.execute("SELECT f.id, f.path FROM idents i JOIN files f ON f.id=i.file_id WHERE i.name=? AND f.lang='csharp' "
                                         "ORDER BY f.is_test, f.path", (service,)).fetchall():
            lines = self.flow.code(fid)[2]
            for s in self.db.execute("SELECT s.name, s.kind, s.line, s.end_line, p.name FROM symbols s LEFT JOIN symbols p ON p.id=s.parent_id "
                                     "WHERE s.file_id=? AND (s.kind IN ('class','record','struct') OR (s.kind='method' AND s.name=p.name))", (fid,)).fetchall():
                text = "\n".join(lines[s[2] - 1:min(s[3], s[2] + 60)])
                m = re.search(r"\b" + re.escape(s[0]) + r"\s*(?:<[^<>()]*>)?\s*\(", text.split("{", 1)[0].split(";", 1)[0])
                if m and s[0] != service and rx.search(_balanced(text, m.end() - 1, "(", ")")[0]):  # not its own ILogger<Self>
                    out.append((s[0], path, s[2]))
            for n, l in enumerate(lines, 1):
                if re.search(r"\bGet(?:Required)?(?:Keyed)?Service\s*<\s*(?:[\w.]+\.)?" + re.escape(service) + r"\b", l):
                    enc = self.flow.q._enclosing(fid, n)
                    out.append(((enc["qualname"].split(".")[-1] if enc else "<module>") + " (GetService)", path, n))
        return list(dict.fromkeys(out))

    def report(self, name, limit):
        regs = self.registrations()
        if not regs:
            return "no dependency injection registrations found (C# Microsoft.Extensions.DependencyInjection)"

        def show(r):
            return f"{r.lifetime:9} {r.service} -> {r.impl or '?'}" + (f" [{r.note}]" if r.note else "") + f"  {r.path}:{r.line}" + (" (test)" if r.is_test else "")
        if not name:
            prod = [r for r in regs if not r.is_test]
            out = [f"{len(prod)} registrations ({len(regs) - len(prod)} more in tests)"]
            out += ["  " + show(r) for r in sorted(prod, key=lambda r: (r.path, r.line))[:limit]]
            if len(prod) > limit:
                out.append(f"  (+{len(prod) - limit} more; --limit)")
        else:
            want, exact = bare(name), re.sub(r"\s", "", name) if "<" in name else None
            as_service = [r for r in regs if bare(r.service) == want and (not exact or re.sub(r"\s", "", r.service).endswith(exact))]
            as_impl = [r for r in regs if r.impl and bare(r.impl) == want and r not in as_service]
            if not as_service and not as_impl:
                out = [f"'{want}' is not registered directly"]
            else:
                out = [show(r) for r in as_service[:limit]]
                if len(as_service) > limit:
                    out.append(f"(+{len(as_service) - limit} more; --limit)")
                out += ["provides " + show(r) for r in as_impl[:limit]]
            known = {bare(r.impl) for r in as_service if r.impl}
            others = [r[0] for r in self.db.execute("SELECT DISTINCT s.name FROM bases b JOIN symbols s ON s.id=b.symbol_id JOIN files f ON f.id=s.file_id "
                                                    "WHERE b.base=? AND f.lang='csharp' AND f.is_test=0", (want,)) if r[0] not in known and r[0] != want]
            if others:
                out.append("implements it but not registered for it: " + ", ".join(others[:10]) + (" …" if len(others) > 10 else ""))
            for svc in dict.fromkeys([want, *(bare(r.service) for r in as_impl)]):
                users = self.consumers(svc)
                if users:
                    out.append(f"{svc} injected into ({len(users)}): " + ", ".join(f"{t} {p}:{l}" for t, p, l in users[:12]) + (" …" if len(users) > 12 else ""))
        if self.scans() and (not name or "not registered directly" in out[0]):
            out.append("registered by scanning, not listed here: " + "; ".join(f"{n} {p}:{l}" for n, p, l in self.scans()[:5]))
        if self._untyped and (not name or "not registered directly" in out[0]):
            out.append(f"service type left to the compiler, not listed here ({len(self._untyped)}): " + "; ".join(f"{p}:{l}" for p, l in self._untyped[:5]))
        return "\n".join(out)
