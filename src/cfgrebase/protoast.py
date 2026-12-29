"""Structural 3-way merge of .proto files.

The merge is decided on the *structure* (like descriptors: fields identified by number, enum values by name,
messages/enums by name, imports by the directory they point to), and written back as *minimal edits on the
target's text*, so comments, formatting and import style of the target are kept and the output differs from
the target only where something really changed.

Only lines are edited, so a file where two elements share a line (e.g. `message A { int32 x = 1; }`) is
reported as "not line-structured" and the caller falls back to a plain text merge.
"""
import re

_TOK = re.compile(r'(?P<ws>\s+)|(?P<lc>//[^\n]*)|(?P<bc>/\*.*?\*/)|(?P<str>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
                  r'|(?P<id>\.?[A-Za-z_][\w.]*)|(?P<num>-?(?:0[xX][0-9a-fA-F]+|\d[\w.+-]*))|(?P<p>\S)', re.S)


class ParseFail(Exception):
    pass


def tokenize(text):
    out, line, last = [], 0, 0
    for m in _TOK.finditer(text):
        line += text.count("\n", last, m.start())
        last = m.start()
        k = m.lastgroup
        if k in ("ws", "lc", "bc"):
            continue
        out.append((m.group(), line))
    return out


class E:
    """one element of a .proto file"""
    __slots__ = ("kind", "key", "name", "start", "end", "open", "close", "sig", "raw", "children", "full", "toks", "first")

    def __init__(self, kind, key, name=None):
        self.kind, self.key, self.name = kind, key, name
        self.start = self.end = self.open = self.close = None
        self.first = None
        self.sig, self.raw, self.children, self.full, self.toks = "", "", [], "", []

    @property
    def block(self):
        return self.kind in ("message", "enum", "oneof")


class FileAST:
    def __init__(self, text, import_key=None):
        self.text = text
        self.lines = text.splitlines(keepends=True)
        self.nl = "\r\n" if "\r\n" in text else "\n"
        self.import_key = import_key or (lambda s: s)
        self.toks = tokenize(text)
        self.i = 0
        self.package = ""
        self.used_lines = {}
        self.root = E("file", ("file",))
        self.root.close = len(self.lines)
        self.root.children = self._container("file", "")
        if self.package:                                # package is only known after parsing it
            def fix(e):
                if e.full:
                    e.full = self.package + "." + e.full
                for c in e.children:
                    fix(c)
            for c in self.root.children:
                fix(c)

    # ---------------- token helpers
    def peek(self, k=0):
        j = self.i + k
        return self.toks[j][0] if j < len(self.toks) else None

    def next(self):
        if self.i >= len(self.toks):
            raise ParseFail("意外的文件结尾")
        t = self.toks[self.i]
        self.i += 1
        return t

    def _stmt_tokens(self):
        """tokens up to and including ';' (balanced brackets) -> list[(tok, line)]"""
        out, depth = [], 0
        while True:
            t = self.next()
            out.append(t)
            if t[0] in "[({<":
                depth += 1
            elif t[0] in "])}>":
                depth -= 1
            elif t[0] == ";" and depth <= 0:
                return out

    def _claim(self, a, b, owner):
        for ln in range(a, b + 1):
            prev = self.used_lines.get(ln)
            if prev is not None and prev is not owner:
                raise ParseFail(f"第 {ln + 1} 行上有多个定义（不是按行排布的写法）")
            self.used_lines[ln] = owner

    def _lead(self, line):
        """comment lines above `line` up to the previous element (blank lines in between included, so a comment
        block separated by an empty line still travels with the element below it)"""
        s = line
        while s > 0 and (s - 1) not in self.used_lines:
            t = self.lines[s - 1].strip()
            if not t or t.startswith(("//", "/*", "*")) or t.endswith("*/"):
                s -= 1
            else:
                break
        while s < line and not self.lines[s].strip():
            s += 1
        if not any(self.lines[k].strip() for k in range(s, line)):
            return line
        return s

    def _finish(self, e, toks, first_line, last_line):
        e.toks = [t for t, _ in toks]
        e.sig = " ".join(e.toks)
        e.first = first_line
        e.start = self._lead(first_line)
        e.end = last_line
        e.raw = "\n".join(l.strip() for l in self.lines[e.start:e.end + 1])

    # ---------------- grammar
    def _container(self, kind, prefix):
        items = []
        while True:
            tok = self.peek()
            if tok is None:
                if kind != "file":
                    raise ParseFail("缺少 }")
                return items
            if tok == "}":
                if kind == "file":
                    raise ParseFail("多余的 }")
                return items
            if tok == ";":
                self.next()
                continue
            items.append(self._element(kind, prefix))

    def _element(self, ckind, prefix):
        tok, line = self.toks[self.i]
        if tok in ("message", "enum") or (tok == "oneof" and ckind == "message"):
            return self._block(tok, prefix)
        if tok in ("extend", "service"):
            return self._generic_block(tok)
        if ckind == "file":
            toks = self._stmt_tokens()
            words = [t for t, _ in toks]
            if words[0] == "import":
                path = next((w for w in words if w[:1] in "\"'"), "").strip("\"'")
                mods = [w for w in words[1:] if w in ("public", "weak")]
                e = E("import", ("i", self.import_key(path)), path)
                self._finish(e, toks, line, toks[-1][1])
                e.sig = " ".join(["import"] + mods + [self.import_key(path)])
            elif words[0] == "package":
                e = E("stmt", ("h", "package"))
                self._finish(e, toks, line, toks[-1][1])
                self.package = "".join(words[1:-1])
            elif words[0] in ("syntax", "edition"):
                e = E("stmt", ("h", words[0]))
                self._finish(e, toks, line, toks[-1][1])
            elif words[0] == "option":
                eq = words.index("=") if "=" in words else len(words) - 1
                e = E("stmt", ("h", "option " + "".join(words[1:eq])))
                self._finish(e, toks, line, toks[-1][1])
            else:
                raise ParseFail(f"第 {line + 1} 行：不支持的写法 {tok!r}")
            self._claim(e.start if e.start == line else line, e.end, e)
            return e
        if ckind == "enum":
            toks = self._stmt_tokens()
            words = [t for t, _ in toks]
            if words[0] in ("option", "reserved"):
                e = E("stmt", ("s", " ".join(words)))
            else:
                e = E("enumval", ("v", words[0]), words[0])
            self._finish(e, toks, line, toks[-1][1])
            self._claim(line, e.end, e)
            return e
        # message / oneof body
        toks = self._stmt_tokens()
        words = [t for t, _ in toks]
        if words[0] in ("option", "reserved", "extensions"):
            e = E("stmt", ("s", " ".join(words)))
        elif words[0] == "group":
            raise ParseFail("不支持 group")
        else:
            if "=" not in words:
                raise ParseFail(f"第 {line + 1} 行：无法识别的字段 {' '.join(words)}")
            eq = words.index("=")
            try:
                num = int(words[eq + 1], 0)
            except (ValueError, IndexError):
                raise ParseFail(f"第 {line + 1} 行：字段编号无法识别")
            e = E("field", ("f", num), words[eq - 1])
        self._finish(e, toks, line, toks[-1][1])
        self._claim(line, e.end, e)
        return e

    def _block(self, kw, prefix):
        _, line = self.next()
        name, _ = self.next()
        e = E("message" if kw == "message" else kw, ({"message": "m", "enum": "e", "oneof": "o"}[kw], name), name)
        e.full = f"{prefix}.{name}" if prefix else name
        t, open_line = self.next()
        if t != "{":
            raise ParseFail(f"第 {line + 1} 行：{kw} {name} 后面应为 {{")
        e.open = open_line
        e.first = line
        child_prefix = e.full if kw == "message" else prefix
        e.children = self._container("message" if kw == "oneof" else kw, child_prefix)
        t, close_line = self.next()
        e.close = close_line
        e.start, e.end = self._lead(line), close_line
        for c in e.children:
            if c.start <= open_line or c.end >= close_line:
                raise ParseFail(f"{name}：内容与 {{ 或 }} 在同一行（不是按行排布的写法）")
        self._claim(line, open_line, e)
        self._claim(close_line, close_line, e)
        e.sig = " ".join([kw, name, "{"] + [c.sig for c in e.children] + ["}"])
        e.raw = "\n".join(l.strip() for l in self.lines[e.start:e.end + 1])
        return e

    def _generic_block(self, kw):
        start_i = self.i
        _, line = self.toks[self.i]
        depth, toks = 0, []
        while True:
            t = self.next()
            toks.append(t)
            if t[0] == "{":
                depth += 1
            elif t[0] == "}":
                depth -= 1
                if depth == 0:
                    break
        if self.peek() == ";":
            toks.append(self.next())
        words = [t for t, _ in toks]
        e = E("stmt", ("x", " ".join(words[:2])), words[1] if len(words) > 1 else kw)
        self._finish(e, toks, line, toks[-1][1])
        self._claim(line, e.end, e)
        return e


# ======================================================================= merge
#
# Decided like descriptors are: fields by number, enum values / messages / enums by name, imports by the
# directory they point to. A field changed on both sides is merged attribute by attribute (label, type, name,
# each option such as default / packed / json_name), so only an attribute both sides set differently is a
# conflict. Every conflict carries the texts of its possible outcomes ("source" / "target" / sometimes "both");
# a decision picks one of them (or gives the text) and the merge is simply re-run with it.
import hashlib

LABELS = ("optional", "required", "repeated")


def _same(a, b):
    if a is None or b is None:
        return a is b
    return a.sig == b.sig


def field_attrs(e):
    """field element -> {label, type, name, number, opts} ; None if it can't be read as a field"""
    if e is None or e.kind != "field":
        return None
    w = e.toks
    if "=" not in w or w[-1] != ";":
        return None
    eq = w.index("=")
    if eq < 2:
        return None
    head = w[:eq - 1]
    label = head[0] if head[0] in LABELS else ""
    typ = "".join(head[1:] if label else head)
    rest = w[eq + 2:-1]
    opts = {}
    if rest:
        if rest[0] != "[" or rest[-1] != "]":
            return None
        cur = []
        for tok in rest[1:-1] + [","]:
            if tok == ",":
                if "=" in cur:
                    i = cur.index("=")
                    opts["".join(cur[:i])] = " ".join(cur[i + 1:])
                elif cur:
                    return None
                cur = []
            else:
                cur.append(tok)
    return {"label": label, "type": typ, "name": w[eq - 1], "number": w[eq + 1], "opts": opts}


def render_field(a):
    s = (a["label"] + " " if a["label"] else "") + a["type"].replace(",", ", ") + f" {a['name']} = {a['number']}"
    if a["opts"]:
        s += " [" + ", ".join(f"{k} = {v}" for k, v in a["opts"].items()) + "]"
    return s + ";"


def _m3(b, s, t):
    """-> (value, conflict)"""
    if s == b:
        return t, False
    if t == b or s == t:
        return s, False
    return None, True


ATTR_CN = {"label": "标签", "type": "类型", "name": "字段名"}


def merge_attrs(ab, as_, at):
    """-> (merged attrs with conflicting attrs taken from the target, [conflicting attr names])"""
    ab = ab or {"label": None, "type": None, "name": None, "number": None, "opts": {}}
    out, bad = {"number": at["number"], "opts": {}}, []
    for k in ("label", "type", "name"):
        v, c = _m3(ab[k], as_[k], at[k])
        out[k] = at[k] if c else v
        if c:
            bad.append(k)
    for k in dict.fromkeys(list(at["opts"]) + list(as_["opts"]) + list(ab["opts"])):
        v, c = _m3(ab["opts"].get(k), as_["opts"].get(k), at["opts"].get(k))
        if c:
            bad.append("opt:" + k)
            v = at["opts"].get(k)
        if v is not None:
            out["opts"][k] = v
    return out, bad


def _attr_desc(k, ab, as_, at):
    def g(a):
        if a is None:
            return "无"
        if k.startswith("opt:"):
            return a["opts"].get(k[4:], "未设置")
        return a[k] or "未写"
    name = k[4:] if k.startswith("opt:") else ATTR_CN.get(k, k)
    return f"{name}：基线 {g(ab)} / 来源 {g(as_)} / 目标 {g(at)}"


def _text(lines):
    return "".join(lines)


class _Merger:
    def __init__(self, B, S, T, file_id="", decisions=None, by_name=False):
        self.B, self.S, self.T = B, S, T
        self.by_name = by_name   # fields are identified by name (a constants proto): numbers are renumbered freely
        self.taken = set()       # (container, number) given to renumbered fields
        self.file_id = file_id
        self.decisions = decisions or {}
        self.edits = []          # (start, end_excl, lines, seq, conflict)
        self.conflicts = []      # see _conflict
        self.applied = []        # descriptions
        self.seq = 0
        self.numbers = {}        # container full name -> field numbers used by any side (for renumbering)

    def _lines(self, F, e):
        out = list(F.lines[e.start:e.end + 1])
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] += self.T.nl
        return out

    def _edit(self, start, end, lines, conflict=False):
        self.seq += 1
        self.edits.append((start, end, lines, self.seq, conflict))

    def _insert_pos(self, s_elem, s_list, t_map, t_container):
        idx = next(n for n, x in enumerate(s_list) if x is s_elem)
        for x in reversed(s_list[:idx]):
            if x.key in t_map:
                return t_map[x.key].end + 1
        for x in s_list[idx + 1:]:
            if x.key in t_map:
                return t_map[x.key].start
        return t_container.close

    def _rewrite_import(self, s_elem):
        """render a new import in the target's prefix style for the same directory"""
        lines = self._lines(self.S, s_elem)
        key = s_elem.key[1]
        for t in self.T.root.children:
            if t.kind == "import" and t.name and key != t.name:
                tk = t.key[1]
                if tk.rsplit("/", 1)[0] == key.rsplit("/", 1)[0] and "/" in tk:
                    t_prefix = t.name[: len(t.name) - len(tk.rsplit("/", 1)[1])]
                    new_path = t_prefix + key.rsplit("/", 1)[1]
                    return [l.replace(s_elem.name, new_path) for l in lines]
        return lines

    # ---- comments: merged on their own (leading comment block and trailing comment of one-line statements)
    def _fix(self, lines):
        nl = self.T.nl
        return [l.rstrip("\r\n") + nl if l.endswith(("\n", "\r")) else l for l in lines]

    @staticmethod
    def _lead_of(F, e):
        return list(F.lines[e.start:e.first]) if e is not None and e.first is not None else []

    @staticmethod
    def _tail_of(F, e):
        if e is None or e.block or e.first != e.end:
            return None
        line = F.lines[e.end].rstrip("\r\n")
        i = line.find(";")
        return line[i + 1:] if i >= 0 else ""

    @staticmethod
    def _n(x):
        if x is None:
            return None
        return "\n".join(l.strip() for l in x if l.strip()) if isinstance(x, list) else x.strip()

    def _merge_lead(self, b, s, t, label):
        lb, ls, lt = self._lead_of(self.B, b), self._lead_of(self.S, s), self._lead_of(self.T, t)
        n = self._n
        if n(ls) == n(lb) or n(ls) == n(lt):
            return lt
        if n(lt) == n(lb):
            return self._fix(ls)
        seen = {l.strip() for l in lt}
        self.applied.append(f"{label}：两边都改了注释，已把两边的注释都保留")
        return lt + self._fix([l for l in ls if l.strip() and l.strip() not in seen])

    def _merge_tail(self, b, s, t, label):
        tb, ts, tt = self._tail_of(self.B, b), self._tail_of(self.S, s), self._tail_of(self.T, t)
        if ts is None or tt is None:
            return tt
        n = self._n
        if n(ts) == n(tb if tb is not None else "") or n(ts) == n(tt):
            return tt
        if n(tt) == n(tb if tb is not None else ""):
            return ts
        self.applied.append(f"{label}：两边都改了行尾注释，已都保留")
        return tt.rstrip() + "  " + ts.strip()

    def _with_tail(self, line, tail):
        """line of a one-line statement with its trailing comment replaced"""
        body = line.rstrip("\r\n")
        i = body.find(";")
        return (body[: i + 1] if i >= 0 else body) + (tail or "") + self.T.nl

    def _compose(self, b, s, t, label, body_F, body_e, body_line=None):
        """merged lead comment + body (from body_F/body_e, or body_line) with merged trailing comment"""
        lead = self._merge_lead(b, s, t, label)
        if body_line is not None:
            body = [body_line]
        else:
            body = self._fix(list(body_F.lines[body_e.first:body_e.end + 1]))
            if body and not body[-1].endswith(("\n", "\r")):
                body[-1] += self.T.nl
        tail = self._merge_tail(b, s, t, label)
        if tail is not None and len(body) == 1:
            body = [self._with_tail(body[0], tail)]
        return lead + body

    # ---- field lines rendered in the target's layout (indentation, lead comments, trailing comment)
    def _field_lines(self, F, e, attrs, lead=None, tail=None):
        line = F.lines[e.end]
        indent = line[: len(line) - len(line.lstrip())]
        semi = line.find(";")
        if tail is None:
            tail = line[semi + 1:].rstrip("\r\n") if semi >= 0 else ""
        if lead is None:
            lead = list(F.lines[e.start:e.end])
        nl = self.T.nl
        return lead + [indent + render_field(attrs) + tail + nl]

    @staticmethod
    def _stmt_one_line(e):
        return getattr(e, "first", e.end) == e.end

    def _free_number(self, where, *containers):
        used = set()
        for c in containers:
            for x in (c.children if c else []):
                if x.kind == "field":
                    try:
                        used.add(int(x.key[1]))
                    except (TypeError, ValueError):
                        pass
                elif x.kind == "oneof":
                    used |= {int(y.key[1]) for y in x.children if y.kind == "field"}
                elif x.kind == "stmt" and x.toks and x.toks[0] == "reserved":
                    for lo, hi in _reserved_items(x)[0]:
                        if hi - lo < 10000:
                            used |= set(range(lo, hi + 1))
        used |= {x for w, x in self.taken if w == where}
        n = max(used or {0}) + 1
        while n in used or 19000 <= n <= 19999:
            n += 1
        self.taken.add((where, n))
        return n

    # ---- conflicts
    def _cid(self, label, b, s, t):
        h = hashlib.sha1("\x1f".join([self.file_id, label, b.sig if b else "", s.sig if s else "",
                                      t.sig if t else ""]).encode("utf-8")).hexdigest()
        return "P" + h[:11]

    def _conflict(self, label, desc, owner, b, s, t, options, pos, kind="ELEMENT"):
        """options: {"source": lines, "target": lines, "both": lines?} ; pos: (start, end_excl) in target"""
        cid = self._cid(label, b, s, t)
        fields = []
        if kind in ("FIELD", "TAG") and owner:
            fields = sorted({f"{owner}.{x.name}" for x in (s, t) if x is not None and x.kind == "field"})
        c = {"id": cid, "kind": kind, "label": label, "msg": desc, "messages": [owner] if owner else [],
             "fields": fields,
             "base_text": _text(self._lines(self.B, b)) if b else "",
             "source_text": _text(self._lines(self.S, s)) if s else "",
             "target_text": _text(self._lines(self.T, t)) if t else "",
             "options": {k: _text(v) for k, v in options.items()}, "choice": None}
        d = self.decisions.get(cid)
        if d is not None:
            if isinstance(d, dict) and "text" in d:
                lines = d["text"].splitlines(keepends=True)
                if lines and not lines[-1].endswith(("\n", "\r")):
                    lines[-1] += self.T.nl
                c["choice"] = "text"
            elif d in options:
                lines, c["choice"] = options[d], d
            else:
                lines = None
            if lines is not None:
                c["resolved"] = True
                self.conflicts.append(c)
                self._edit(pos[0], pos[1], lines)
                self.applied.append(f"{label}：按你的选择（{ {'source': '用来源', 'target': '用目标', 'both': '都保留', 'text': '手工编辑'}[c['choice']] }）")
                return
        self.conflicts.append(c)
        nl = self.T.nl
        block = ["<<<<<<< 目标" + nl] + (self._lines(self.T, t) if t else [])
        block += ["||||||| 基线" + nl] + (self._lines(self.B, b) if b else [])
        block += ["=======" + nl] + (self._lines(self.S, s) if s else [])
        block += [">>>>>>> 来源" + nl]
        self._edit(pos[0], pos[1], block, conflict=True)

    def merge(self, cb, cs, ct, where):
        """cb/cs/ct: container elements (file / message / enum / oneof) of base / source / target"""
        bl, sl, tl = (cb.children if cb else []), cs.children, ct.children
        bm, sm, tm = {x.key: x for x in bl}, {x.key: x for x in sl}, {x.key: x for x in tl}
        keys = list(dict.fromkeys([x.key for x in sl] + [x.key for x in tl] + [x.key for x in bl]))
        for k in keys:
            b, s, t = bm.get(k), sm.get(k), tm.get(k)
            label = self._label(k, s or t or b, where)
            if s and t and s.block and t.block and s.kind == t.kind and (b is None or (b.block and b.kind == s.kind)):
                lead = self._merge_lead(b, s, t, label)
                if self._n(lead) != self._n(self._lead_of(self.T, t)):
                    self._edit(t.start, t.first, lead)
                    self.applied.append(f"{label}：合入注释")
                self.merge(b, s, t, s.full or where)        # (both added the same block: merged element-wise)
                continue
            if _same(s, b):
                if s and t and not s.block and not t.block and s.kind != "import":
                    new = self._compose(b, s, t, label, self.T, t)        # source changed only comments
                    if [l.strip() for l in new] != [l.strip() for l in self.T.lines[t.start:t.end + 1]]:
                        self._edit(t.start, t.end + 1, new)
                        self.applied.append(f"{label}：合入注释")
                continue
            if _same(t, b):                                   # only the source changed it
                if s is None:
                    self._edit(t.start, t.end + 1, [])
                    self.applied.append(f"{label}：删除")
                elif t is None:
                    if self.by_name and s.kind == "field" and any(
                            x.kind == "field" and x.name == s.name for x in tl):
                        self.applied.append(f"{label}：目标已有同名字段 {s.name}（编号不同），保留目标的")
                        continue
                    pos = self._insert_pos(s, sl, tm, ct)
                    lines = self._rewrite_import(s) if s.kind == "import" else self._lines(self.S, s)
                    if s.kind in ("message", "enum") or s.key[0] == "x":
                        prev_blank = pos == 0 or not self.T.lines[pos - 1].strip()
                        if not prev_blank:
                            lines = [self.T.nl] + lines
                    self._edit(pos, pos, lines)
                    self.applied.append(f"{label}：新增")
                else:
                    if s.block or t.block:
                        self._edit(t.start, t.end + 1, self._lines(self.S, s))
                    else:
                        self._edit(t.start, t.end + 1, self._compose(b, s, t, label, self.S, s))
                    self.applied.append(f"{label}：修改")
                continue
            if _same(s, t):
                continue
            owner = (t or s or b).full if (t or s or b).kind == "message" else where
            # ---- a field changed on both sides: merge attribute by attribute
            fa_s, fa_t = field_attrs(s), field_attrs(t)
            if fa_s and fa_t and self._stmt_one_line(t) and (b is None or field_attrs(b)) and \
                    (b is not None or fa_s["name"] == fa_t["name"]):
                fa_b = field_attrs(b)
                merged, bad = merge_attrs(fa_b, fa_s, fa_t)
                c_lead, c_tail = self._merge_lead(b, s, t, label), self._merge_tail(b, s, t, label)
                if not bad:
                    new = self._field_lines(self.T, t, merged, c_lead, c_tail)
                    if merged != fa_t or [l.strip() for l in new] != [l.strip() for l in self.T.lines[t.start:t.end + 1]]:
                        self._edit(t.start, t.end + 1, new)
                        self.applied.append(f"{label}：两边的修改逐项合并（{render_field(merged).rstrip(';')}）")
                    continue
                pick_s = dict(merged, opts=dict(merged["opts"]))
                for a_ in bad:
                    if a_.startswith("opt:"):
                        v = fa_s["opts"].get(a_[4:])
                        if v is None:
                            pick_s["opts"].pop(a_[4:], None)
                        else:
                            pick_s["opts"][a_[4:]] = v
                    else:
                        pick_s[a_] = fa_s[a_]
                desc = f"{label}：" + "；".join(_attr_desc(a_, fa_b, fa_s, fa_t) for a_ in bad)
                opts = {"source": self._field_lines(self.T, t, pick_s), "target": self._field_lines(self.T, t, merged)}
                self._conflict(label, desc, owner, b, s, t, opts, (t.start, t.end + 1), kind="FIELD")
                continue
            # ---- both added a different field with the same number: offer to keep both (source renumbered)
            if b is None and fa_s and fa_t and fa_s["name"] != fa_t["name"] and self._stmt_one_line(s):
                n = self._free_number(where, cs, ct)
                ren = self._field_lines(self.S, s, dict(fa_s, number=str(n)))
                desc = (f"{label}：两边都新增了编号 {fa_t['number']} 的字段，目标为 {fa_t['name']}，来源为 {fa_s['name']}"
                        f"（选“都保留”时来源的 {fa_s['name']} 改用编号 {n}）")
                opts = {"source": self._lines(self.S, s), "target": self._lines(self.T, t),
                        "both": self._lines(self.T, t) + ren}
                if self.by_name and not self.decisions.get(self._cid(label, b, s, t)):
                    # constants proto: both new constants are kept, the source's gets a free number
                    if any(x.kind == "field" and x.name == fa_s["name"] for x in tl):
                        self.applied.append(f"{label}：目标已有同名字段 {fa_s['name']}（编号不同），保留目标的")
                        continue
                    self._edit(t.start, t.end + 1, opts["both"])
                    self.applied.append(f"{label}：两边都新增了编号 {fa_t['number']} 的常数，都保留："
                                        f"{fa_t['name']} 用 {fa_t['number']}，{fa_s['name']} 改用 {n}")
                    continue
                self._conflict(label, desc, owner, b, s, t, opts, (t.start, t.end + 1), kind="TAG")
                continue
            # ---- anything else
            if b is None:
                desc = f"{label}：两边都新增了，定义不同"
            elif s is None:
                desc = f"{label}：来源删除了它，目标修改了它"
            elif t is None:
                desc = f"{label}：目标删除了它，来源修改了它"
            else:
                desc = f"{label}：两边改得不一样"
            desc += f"（目标：{self._short(t)}；来源：{self._short(s)}）"
            opts = {"source": self._lines(self.S, s) if s else [], "target": self._lines(self.T, t) if t else []}
            pos = (t.start, t.end + 1) if t is not None else (self._insert_pos(s, sl, tm, ct),) * 2
            self._conflict(label, desc, owner, b, s, t, opts, pos)

    @staticmethod
    def _short(e):
        if e is None:
            return "无"
        if e.block:
            return f"{e.kind} {e.name} {{…}}"
        s = e.sig.rstrip(" ;")
        return s if len(s) <= 80 else s[:77] + "…"

    @staticmethod
    def _label(k, e, where):
        kind, v = k[0], k[1]
        w = where or "文件"
        if kind == "f":
            return f"{w} 的字段编号 {v}（{e.name}）"
        if kind == "v":
            return f"{w} 的枚举值 {v}"
        if kind == "m":
            return f"message {e.full or v}"
        if kind == "e":
            return f"enum {where + '.' + str(v) if where else v}"
        if kind == "o":
            return f"{w} 的 oneof {v}"
        if kind == "i":
            return f"import {e.name}"
        if kind == "s":
            return f"{w} 的 {v}"
        return str(v)

    def render(self, with_conflicts):
        lines = list(self.T.lines)
        for start, end, new, seq, conflict in sorted(self.edits, key=lambda e: (e[0], e[3]), reverse=True):
            if conflict and not with_conflicts:
                continue
            lines[start:end] = new
        return "".join(lines)


# ----------------------------------------------------------------------- reserved
def _reserved_items(e):
    """reserved statement -> ([(lo, hi)], [names])"""
    w = [x for x in e.toks[1:-1] if x != ","]
    ranges, names, i = [], [], 0
    while i < len(w):
        t = w[i]
        if t[:1] in "\"'":
            names.append(t.strip("\"'"))
            i += 1
            continue
        try:
            lo = hi = int(t, 0)
        except ValueError:
            i += 1
            continue
        if i + 2 < len(w) + 0 and i + 1 < len(w) and w[i + 1] == "to" and i + 2 < len(w):
            hi = 536870911 if w[i + 2] == "max" else int(w[i + 2], 0)
            i += 3
        else:
            i += 1
        ranges.append((lo, hi))
    return ranges, names


def _render_reserved(ranges, names):
    parts = []
    for lo, hi in ranges:
        parts.append(str(lo) if lo == hi else f"{lo} to {'max' if hi == 536870911 else hi}")
    if ranges and names:
        return ["reserved " + ", ".join(parts) + ";", "reserved " + ", ".join(f'"{n}"' for n in names) + ";"]
    if ranges:
        return ["reserved " + ", ".join(parts) + ";"]
    if names:
        return ["reserved " + ", ".join(f'"{n}"' for n in names) + ";"]
    return []


def _containers(e):
    yield e
    for c in e.children:
        if c.kind == "message":
            yield from _containers(c)


def reserved_check(text, T, file_id, decisions, import_key=None):
    """Fields of the merged text that hit a reserved number / name of the same message.
    -> (text with decisions applied (unresolved: field kept, number/name taken out of reserved),
        output text (unresolved ones shown with conflict markers), conflicts)"""
    try:
        R = FileAST(text, import_key)
    except ParseFail:
        return text, text, []
    nl = R.nl
    sch, out, conflicts = [], [], []        # edits (start, end_excl, lines)
    t_sigs = set()
    for c in _containers(T.root):
        for x in c.children:
            if x.kind == "stmt" and x.toks and x.toks[0] == "reserved":
                t_sigs.add((c.full, x.sig))
    for c in _containers(R.root):
        if c.kind != "message":
            continue
        res = [x for x in c.children if x.kind == "stmt" and x.toks and x.toks[0] == "reserved"]
        if not res:
            continue
        fields = [x for x in c.children if x.kind == "field"] + \
                 [y for x in c.children if x.kind == "oneof" for y in x.children if y.kind == "field"]
        drop_n, drop_name = set(), set()
        for f in fields:
            a = field_attrs(f)
            if not a:
                continue
            try:
                num = int(a["number"], 0)
            except ValueError:
                continue
            hits = []
            for r in res:
                rg, nm = _reserved_items(r)
                if any(lo <= num <= hi for lo, hi in rg):
                    hits.append(f"编号 {num}")
                if a["name"] in nm:
                    hits.append(f"名称 \"{a['name']}\"")
            if not hits:
                continue
            by_target = all((c.full, r.sig) in t_sigs for r in res if any(
                lo <= num <= hi for lo, hi in _reserved_items(r)[0]) or a["name"] in _reserved_items(r)[1])
            keep_field, drop_field = ("target", "source") if not by_target else ("source", "target")
            label = f"{c.full} 的字段 {a['name']} = {num}"
            desc = (f"{label}：与 reserved 冲突（{'、'.join(dict.fromkeys(hits))}）。"
                    f"{'来源' if not by_target else '目标'}把它们设为保留，"
                    f"{'目标' if not by_target else '来源'}却在使用")
            h = hashlib.sha1("\x1f".join([file_id, "reserved", c.full, a["name"], str(num)]).encode()).hexdigest()
            cid = "P" + h[:11]
            field_text = "".join(R.lines[f.start:f.end + 1])
            cf = {"id": cid, "kind": "RESERVED", "label": label, "msg": desc, "messages": [c.full],
                  "fields": [f"{c.full}.{a['name']}"],
                  "base_text": "", "source_text": "", "target_text": field_text,
                  "options": {keep_field: field_text + "（保留字段，从 reserved 中去掉它的编号和名称）",
                              drop_field: "（删除这个字段，保留 reserved）"}, "choice": None}
            d = decisions.get(cid)
            if d == drop_field:
                sch.append((f.start, f.end + 1, []))
                out.append((f.start, f.end + 1, []))
                cf["choice"], cf["resolved"] = d, True
            else:
                drop_n.add(num)
                drop_name.add(a["name"])
                if d == keep_field:
                    cf["choice"], cf["resolved"] = d, True
                else:
                    out.append((f.start, f.end + 1, ["<<<<<<< 保留字段（与 reserved 冲突）" + nl] +
                                list(R.lines[f.start:f.end + 1]) + ["=======" + nl, ">>>>>>> 删除字段、保留 reserved" + nl]))
            conflicts.append(cf)
        if drop_n or drop_name:
            for r in res:
                rg, nm = _reserved_items(r)
                new_rg = []
                for lo, hi in rg:
                    cur = lo
                    for n in sorted(x for x in drop_n if lo <= x <= hi):
                        if cur <= n - 1:
                            new_rg.append((cur, n - 1))
                        cur = n + 1
                    if cur <= hi:
                        new_rg.append((cur, hi))
                new_nm = [x for x in nm if x not in drop_name]
                if (new_rg, new_nm) == (rg, nm):
                    continue
                line = R.lines[r.end]
                indent = line[: len(line) - len(line.lstrip())]
                lines = list(R.lines[r.start:r.end]) + [indent + x + nl for x in _render_reserved(new_rg, new_nm)]
                if not _render_reserved(new_rg, new_nm):
                    lines = []
                sch.append((r.start, r.end + 1, lines))
                out.append((r.start, r.end + 1, lines))

    def apply(edits):
        lines = list(R.lines)
        for start, end, new in sorted(edits, key=lambda e: e[0], reverse=True):
            lines[start:end] = new
        return "".join(lines)
    return apply(sch), apply(out), conflicts


def struct_merge(b_text, s_text, t_text, import_key=None, file_id="", decisions=None, by_name=False):
    """-> dict(schema_text, output_text, conflicts=[...], applied=[str]) ; raises ParseFail
    conflicts: {id, kind, label, msg, messages, base_text, source_text, target_text, options{choice: text},
                choice, resolved?}"""
    decisions = decisions or {}
    B = FileAST(b_text or "", import_key)
    S = FileAST(s_text, import_key)
    T = FileAST(t_text, import_key)
    m = _Merger(B, S, T, file_id, decisions, by_name)
    m.merge(B.root, S.root, T.root, T.package or S.package)
    schema_text, output_text = m.render(False), m.render(True)
    sch2, out2, rconf = reserved_check(schema_text, T, file_id, decisions, import_key)
    if rconf:
        schema_text = sch2
        if not any(not c.get("resolved") for c in m.conflicts):
            output_text = out2
        for c in rconf:
            if c.get("resolved"):
                m.applied.append(f"{c['label']}：按你的选择处理 reserved 冲突")
    return {"schema_text": schema_text, "output_text": output_text,
            "conflicts": m.conflicts + rconf, "applied": m.applied}




def make_import_key(import_map):
    """import string -> '<dir>/<file>' using the {prefix: dir} map (longest prefix first)."""
    items = sorted((import_map or {}).items(), key=lambda kv: -len(kv[0] or ""))

    def key(path):
        for prefix, d in items:
            prefix = prefix or ""
            if path.startswith(prefix):
                rest = path[len(prefix):]
                if prefix == "" and "/" in rest:
                    continue              # "" only covers bare file names
                return d.rstrip("/") + "/" + rest
        return path
    return key
