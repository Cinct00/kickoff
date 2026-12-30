"""One call that answers "how does X work": the best-matching symbols, the call path between them, their source and
their callers, fitted to a token budget.

Two kinds of query, freely mixed: symbol names (`OrderService.Create`), which are looked up exactly, and plain words,
which are ranked by how many different words of the question a symbol's name, type, path and signature account for.
"""
from __future__ import annotations

import math
import re
import sqlite3

from .flow import CALL_KINDS, TYPE_KINDS, Flow
from .util import est_tokens, read_text, safe_path, split_words

STOP = set("""a about after all an and any are as at be been before between by can could decide decides did do does each every
for from get gets given happen happens has have how i if in into is it its make makes me my of on one or our out over show that
the their them then there these they this to us use used uses using was we what when where whether which who why will with work
works would you your code codebase repo repository project function method class file files implemented implementation""".split())
SKIP_KINDS = "('namespace','module','var','field','h1','h2','h3','h4','h5','h6')"
ASIDE = re.compile(r"(^|/)(bench\w*|samples?|examples?|demos?|snippets|docs?)(/|$)", re.I)  # shows the code in use, not how it works
INLINE_TEST = re.compile(r"(^|\.)tests?\.")  # Rust keeps unit tests in a `mod tests` inside the source file
MAX_SEEDS = 20
PER_FILE = 3
CONNECT, CONNECT_WEIGHT = 30, 0.3
AGREEMENT = 0.5
CUTOFF = 0.35  # of the best score
MAX_CALLABLES = 6  # endpoints tried when looking for a call path
FLOW_NODES = 300
MAX_CALLER_FILES = 150  # above this, resolving every caller costs seconds


def _stem(w: str) -> str:
    """Crude prefix stem: 'published', 'publishes' and 'publishing' all become 'publish'."""
    for suf in ("ations", "ation", "ings", "ing", "ies", "ied", "ed", "es", "s", "e"):
        if w.endswith(suf) and len(w) - len(suf) >= (3 if suf == "ing" else 4) and not w.endswith(("ss", "string")):
            w = w[:-len(suf)]
            return w[:-1] if len(w) > 4 and w[-1] == w[-2] and w[-1] not in "ls" else w
    return w


class Explore:
    def __init__(self, q):
        self.q, self.db, self.root = q, q.db, q.s.root
        self.flow = Flow(q)

    # ------------------------------------------------------------------ what the question is about
    def _named(self, token):
        """Symbols for a token that is written like a name; [] for ordinary words."""
        shaped = "::" in token or "." in token.strip(".") or "_" in token.strip("_") or re.search(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]", token)
        if not shaped and not (token[:1].isupper() and token.lower() not in STOP):
            return []
        rows = [r for r in self.q._symbols(token, 12) if not r["kind"].startswith("h") and r["kind"] not in ("namespace", "field", "var")]
        if not shaped:  # a capitalised word may just start the sentence: accept it only as a type's exact name
            rows = [r for r in rows if r["name"] == token and r["kind"] in TYPE_KINDS]
        return [self.flow.sym(r["id"]) for r in rows]

    def _words(self, query):
        out = []
        for w in re.findall(r"[a-z0-9]+", split_words(query).lower()):
            if w not in STOP and len(w) > 1 and _stem(w) not in out:
                out.append(_stem(w))
        return out[:10]

    def _search(self, words, want_tests):
        """[(score, matched words, symbol)] best first."""
        if not words:
            return []
        n = self.db.execute("SELECT COUNT(*) FROM symbols").fetchone()[0] or 1
        idf, cand = {}, {}
        for w in words:
            try:
                rows = self.db.execute("SELECT rowid FROM symbols_fts WHERE symbols_fts MATCH ? ORDER BY bm25(symbols_fts, 10.0, 8.0, 4.0, 1.0, 1.0) "
                                       "LIMIT 1500", (f'"{w}"*',)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            rows += self.db.execute("SELECT id FROM symbols WHERE doc LIKE ? OR doc LIKE ? LIMIT 1500", (w + "%", "% " + w + "%")).fetchall()
            rows = {i for (i,) in rows}
            idf[w] = math.log(1 + n / (1 + len(rows)))
            for i in rows:
                cand[i] = cand.get(i, 0) + idf[w]
        top = sorted(cand, key=lambda i: -cand[i])[:1200]
        out = []
        for k in range(0, len(top), 400):
            ids = ",".join(map(str, top[k:k + 400]))
            for r in self.db.execute(f"SELECT s.*, f.path, f.lang, f.is_test, f.generated, p.name AS pname FROM symbols s JOIN files f ON f.id=s.file_id "
                                     f"LEFT JOIN symbols p ON p.id=s.parent_id WHERE s.id IN ({ids}) AND s.kind NOT IN {SKIP_KINDS} "
                                     "AND f.lang != 'markdown'"):
                fields = ((3.0, r["name"]), (2.0, r["pname"] or ""), (1.0, r["path"].rsplit("/", 1)[-1]), (0.7, r["doc"] or ""),
                          (0.5, r["signature"] or ""), (0.4, r["path"]))
                fields = [(w, split_words(t).lower().split() + re.findall(r"[a-z0-9]+", t.lower())) for w, t in fields]
                score, hit = 0.0, set()
                for w in words:
                    best = max((fw for fw, toks in fields if any(t.startswith(w) for t in toks)), default=0)
                    if best:
                        hit.add(w)
                        score += best * idf[w]
                name_words = len(set(split_words(r["name"]).lower().split())) or 1
                score *= len(hit) ** AGREEMENT / (1 + 0.08 * name_words)  # several words agreeing beats one strong word
                if (r["is_test"] or INLINE_TEST.search(r["qualname"])) and not want_tests:
                    score *= 0.15
                if r["generated"]:
                    score *= 0.2
                if r["kind"] in ("const", "property", "delegate"):
                    score *= 0.3
                elif r["kind"] in ("interface", "enum", "macro", "type"):
                    score *= 0.6
                if (r["end_line"] or 0) - r["line"] < 2:
                    score *= 0.6  # nothing to read
                if ASIDE.search(r["path"]):
                    score *= 0.3
                if r["name"] == r["pname"]:
                    score *= 0.4  # a constructor says little that its type does not
                elif r["kind"] in TYPE_KINDS and not self.db.execute(
                        "SELECT 1 FROM symbols WHERE parent_id=? AND kind IN ('function','method') AND name!=? LIMIT 1", (r["id"], r["name"])).fetchone():
                    score *= 0.5  # data only: no behaviour to explain
                score *= 1 + min((r["rank"] or 0) * 200, 0.5)
                out.append((score, hit, r))
        out.sort(key=lambda t: (-t[0], t[2]["path"], t[2]["line"]))
        return self._connect(out)

    def _connect(self, found):
        """Raise symbols that the other matches call or are called by: the code doing the work sits between them."""
        score = {r["id"]: s for s, _h, r in found}
        sources = [r for _s, _h, r in found if r["kind"] in CALL_KINDS][:CONNECT]
        for r in [r for _s, _h, r in found[:CONNECT] if r["kind"] in TYPE_KINDS]:
            sources += [self.flow.sym(i) for (i,) in self.db.execute(
                "SELECT id FROM symbols WHERE parent_id=? AND kind IN ('function','method') AND name!=? LIMIT 12", (r["id"], r["name"]))]
        gain, seen = {}, set()
        for r in sources:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            edges = self.flow.edges(r["id"])
            for t, _line, _how in edges:
                if t in score:
                    w = 1 / math.sqrt(len(edges))
                    gain[t] = gain.get(t, 0) + w * score.get(r["id"], 0)
                    if r["id"] in score:
                        gain[r["id"]] = gain.get(r["id"], 0) + w * score[t]
        out = [(s + min(CONNECT_WEIGHT * gain.get(r["id"], 0), s), h, r) for s, h, r in found]
        return sorted(out, key=lambda t: (-t[0], t[2]["path"], t[2]["line"]))

    def seeds(self, query):
        """(named symbols, searched symbols, weak?, other matches)"""
        named, rest = [], []
        for tok in re.findall(r"[\w$.:]+", query):
            tok = tok.strip(".:")
            hit = self._named(tok) if tok else []
            if hit:
                named.append((tok, hit))
            else:
                rest.append(tok)
        words = self._words(" ".join(rest))
        found = self._search(words, bool(re.search(r"\btests?\b", query, re.I)))
        picked, per_file, taken = [], {}, {r["id"] for _t, rows in named for r in rows}
        best = found[0][0] if found else 0
        room = max(0, MAX_SEEDS - len(named)) if not named else max(0, 4 - len(named))
        others, names = [], set()
        for score, _hit, r in found:
            if r["id"] in taken or r["qualname"] in names:  # one overload is enough
                continue
            names.add(r["qualname"])
            if len(picked) < room and score >= best * CUTOFF and per_file.get(r["path"], 0) < PER_FILE:
                picked.append(r)
                per_file[r["path"]] = per_file.get(r["path"], 0) + 1
            elif len(others) < 6 and score >= best * CUTOFF / 2:
                others.append(r)
        weak = not named and (not found or (len(words) > 1 and len(found[0][1]) < 2))
        return named, picked, weak, others

    # ------------------------------------------------------------------ call path
    def _path(self, named, picked):
        """Call chain through as many of the symbols as possible: named ones first, in the order given."""
        def callable_ids(rows):
            return [r["id"] for r in rows if r["kind"] in CALL_KINDS]
        groups = [g for g in (callable_ids(rows) for _t, rows in named) if g]
        if len(groups) >= 2:
            chain = []
            for a, b in zip(groups, groups[1:]):
                part, _ = self.flow.path(a, set(b), 10, 4000)
                if part is None:
                    part, _ = self.flow.path(b, set(a), 10, 4000)
                if part is None:
                    continue
                if chain and part[0][0] == chain[-1][0]:
                    part = part[1:]
                chain += part if not chain or part[0][2] else [None] + part
            return chain
        ids = (groups[0][:2] if groups else []) + callable_ids(picked)[:MAX_CALLABLES]
        best, best_key = [], (1, 0)
        for a in ids:
            _, reached = self.flow.path([a], (), 5, FLOW_NODES)
            for b in ids:
                if b != a and b in reached:
                    part = self.flow.chain(reached, b)
                    key = (sum(1 for s in part if s[0] in ids), -len(part))
                    if key > best_key:
                        best, best_key = part, key
        return best

    # ------------------------------------------------------------------ rendering
    def _source(self, r, cap):
        """Source of one symbol within `cap` tokens. A long type becomes its member list, a long method is cut."""
        fp = safe_path(self.root, r["path"])
        text = read_text(fp) if fp else None
        if text is None:
            return None, 0
        lines, start, end = text.split("\n"), r["line"], r["end_line"] or r["line"]
        while start > 1 and re.match(r"^\s*(@|#\[|\[[A-Z])", lines[start - 2]):
            start -= 1
        body = lines[start - 1:end]
        indent = min((len(l) - len(l.lstrip()) for l in body if l.strip()), default=0)
        body = [l[indent:].rstrip() for l in body]
        head = f"{r['path']}:{start}-{end}  {r['qualname']}"
        if est_tokens("\n".join(body)) <= cap:
            return "\n".join([head] + body), end - start + 1
        if r["kind"] in TYPE_KINDS:
            members = self.db.execute("SELECT line, end_line, signature FROM symbols WHERE parent_id=? AND kind NOT IN ('field','var') ORDER BY line",
                                      (r["id"],)).fetchall()
            out, shown = [head + "  (members; show one for its source)", r["signature"]], 0
            for m in members:
                line = f"  {m['line']}-{m['end_line']} {m['signature']}"
                if est_tokens("\n".join(out + [line])) > cap:
                    break
                out.append(line)
                shown += 1
            if shown < len(members):
                out.append(f"  (+{len(members) - shown} more: outline {r['path']})")
            return "\n".join(out), 0
        out = [head]
        for i, l in enumerate(body):
            if est_tokens("\n".join(out + [l])) > cap - 20:
                out.append(f"… cut: show {r['path']}:{start + i}-{end}")
                break
            out.append(l)
        return "\n".join(out), len(out)

    def _used_by(self, r):
        common = self.db.execute("SELECT COUNT(*) FROM idents WHERE name=?", (r["name"],)).fetchone()[0]
        if r["kind"] in CALL_KINDS and common > MAX_CALLER_FILES:
            return f"  {'.'.join(r['qualname'].split('.')[-2:])}: the name '{r['name']}' appears in {common} files (callers {r['qualname']})"
        if r["kind"] in CALL_KINDS:
            rows = self.flow.callers({r["id"]})
            who = list(dict.fromkeys(s for s, *_ in rows))
            syms = [self.flow.sym(i) for i in who]
        else:
            _d, sure, _w = self.q._ref_rows(r["qualname"] if "." in r["qualname"] else r["name"])
            paths = [f["path"] for f, _l in sure if f["file_id"] != r["file_id"]]
            tests = sum(1 for f, _l in sure if f["is_test"])
            return f"  {r['name']}: {len(paths)} files ({tests} test)" + (": " + ", ".join(paths[:3]) if paths else "") + (" …" if len(paths) > 3 else "")
        tested = {i for (i,) in self.db.execute("SELECT id FROM files WHERE is_test=1")} if syms else set()
        code = [s for s in syms if s["file_id"] not in tested]
        short = [f"{'.'.join(s['qualname'].split('.')[-2:])} {s['path'].rsplit('/', 1)[-1]}:{s['line']}" for s in code[:4]]
        return (f"  {'.'.join(r['qualname'].split('.')[-2:])}: {len(code)} callers, {len(syms) - len(code)} in tests"
                + (": " + ", ".join(short) if short else "") + (" …" if len(code) > 4 else ""))

    def run(self, query, budget):
        named, picked, weak, others = self.seeds(query)
        if not named and not picked:
            # Plain text rather than an error: an error on the first call teaches agents to stop using the tool.
            return f"nothing indexed matches '{query}'. Try other words, find <term>, or grep for strings, config keys and comments.", 0
        chain = self._path(named, picked)
        out = []
        if weak:
            out.append("weak match: no symbol covers more than one word of the question. Treat this as a starting point.")
        if chain:
            out.append("call path:")
            for step in chain:
                if step is None:
                    out.append("  (separate path)")
                    continue
                s = self.flow.sym(step[0])
                how = step[2] and (f"di, {self.flow.registration(prev, step[0])}" if step[2] == "di" else f"{step[2]}, line {step[1]}")
                out.append(f"  {'└ ' if how else ''}{s['qualname']}  {s['path']}:{s['line']}" + (f"  [{how}]" if how else ""))
                prev = step[0]
        elif len([1 for _t, rows in named if any(r["kind"] in CALL_KINDS for r in rows)]) > 1:
            out.append("no static call path between the named symbols (flow FROM TO shows where runtime dispatch may break it)")

        # Overloads of a name on the path are noise: when one is, show only that one.
        on_path = [c[0] for c in chain if c]
        order = []
        for _t, rows in named:
            hit = [r for r in rows if r["id"] in on_path]
            order += (hit or rows)[:2]
        order += [self.flow.sym(i) for i in on_path] + picked
        uniq, seen = [], set()
        for r in order:
            if r["id"] not in seen:
                seen.add(r["id"])
                uniq.append(r)
        users = ["used by:"] + [self._used_by(r) for r in uniq[:3]]
        left = budget - est_tokens("\n".join(out + users)) - 60
        out.append("source:")
        shown, files, covered, dropped = 0, set(), [], []
        for r in uniq:
            if any(p == r["path"] and a <= r["line"] and (r["end_line"] or 0) <= b for p, a, b in covered):
                continue  # already printed inside its type
            cap = min(left, max(300, int(budget * (0.35 if shown < 3 else 0.2))))
            if left < 120:
                dropped.append(r)
                continue
            text, n = self._source(r, cap)
            if text is None:
                continue
            out.append(text)
            left -= est_tokens(text) + 1
            shown += 1
            files.add(r["path"])
            if n >= (r["end_line"] or 0) - r["line"] + 1:
                covered.append((r["path"], r["line"], r["end_line"] or r["line"]))
        out += users
        rest = dropped + others
        if rest:
            out.append("also relevant: " + "; ".join(f"{'.'.join(r['qualname'].split('.')[-2:])} {r['path']}:{r['line']}" for r in rest[:6]))
        avoided = sum(r[0] or 0 for r in self.db.execute(f"SELECT tokens FROM files WHERE path IN ({','.join('?' * len(files))})", list(files)))
        text = "\n".join(out)
        return text, max(0, avoided - est_tokens(text))
