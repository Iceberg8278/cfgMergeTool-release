"""Proto schema model.

Sources, in order of preference:
  1. a FileDescriptorSet (.desc) produced by
         protoc --include_imports --descriptor_set_out=x.desc ...
  2. .proto files compiled on the fly with `protoc` if it is on PATH
  3. a built-in parser for the proto2 subset used by config protos
     (message / enum / oneof / nested types / json_name). Fallback only.
"""
import functools
import hashlib
import os
import re
import shutil
import subprocess
import tempfile

SCALARS = {
    "double", "float", "int32", "int64", "uint32", "uint64", "sint32", "sint64",
    "fixed32", "fixed64", "sfixed32", "sfixed64", "bool", "string", "bytes",
}
FLOAT_TYPES = {"double", "float"}
INT_TYPES = SCALARS - FLOAT_TYPES - {"bool", "string", "bytes"}

# FieldDescriptorProto.Type -> scalar name
_DESC_TYPES = {
    1: "double", 2: "float", 3: "int64", 4: "uint64", 5: "int32", 6: "fixed64",
    7: "fixed32", 8: "bool", 9: "string", 12: "bytes", 13: "uint32",
    15: "sfixed32", 16: "sfixed64", 17: "sint32", 18: "sint64",
}


class SchemaError(Exception):
    pass


class AutoKeyClash(SchemaError):
    """the guessed identity key of a list is not unique (e.g. a type enum): the list must be aligned by position"""

    def __init__(self, field, key, alt=None):
        super().__init__(f"{field} 中主键 {key} 重复")
        self.field, self.key, self.alt = field, key, alt


def default_json_name(name):
    out, up = [], False
    for ch in name:
        if ch == "_":
            up = True
        elif up:
            out.append(ch.upper())
            up = False
        else:
            out.append(ch)
    return "".join(out)


class Field:
    def __init__(self, name, number, label, type_, type_name=None, json_name=None, oneof=None):
        self.name = name
        self.number = number
        self.label = label            # optional | required | repeated
        self.type = type_             # scalar name | 'enum' | 'message'
        self.type_name = type_name    # full name for enum/message
        self.json_name = json_name or default_json_name(name)
        self.oneof = oneof
        self.owner = None             # Message
        self.options = {}             # field options as written: {"default": "3", "packed": "true", ...}
        self.map_entry = None         # for map<K, V>: the synthetic entry Message (key = 1, value = 2)

    repeated = property(lambda s: s.label == "repeated")
    is_map = property(lambda s: s.map_entry is not None)
    is_message = property(lambda s: s.type == "message")
    is_enum = property(lambda s: s.type == "enum")

    @property
    def full_name(self):
        return f"{self.owner.full_name}.{self.name}"


class Message:
    def __init__(self, full_name, file=None):
        self.full_name = full_name
        self.file = file
        self.fields = []
        self.by_name, self.by_json, self.by_number = {}, {}, {}
        self.by_lower = {}                # lower-case name / json name -> Field (config keys written in another case)
        self.oneofs = {}
        self.dups = []   # (kind, key, [names]) found while parsing (protoc would reject these)
        self.reserved_ranges = []     # [(lo, hi)] inclusive
        self.reserved_names = []
        self.parent = None            # enclosing Message for nested types
        self.is_map_entry = False
        self.nested = []              # nested Message / Enum, in source order

    def is_reserved(self, number=None, name=None):
        if number is not None and any(lo <= number <= hi for lo, hi in self.reserved_ranges):
            return True
        return name is not None and name in self.reserved_names

    def add(self, f):
        f.owner = self
        if f.number in self.by_number:
            self.dups.append(("number", f.number, [self.by_number[f.number].name, f.name]))
        if f.name in self.by_name:
            self.dups.append(("name", f.name, [str(self.by_name[f.name].number), str(f.number)]))
        self.fields.append(f)
        self.by_name[f.name] = f
        self.by_json[f.json_name] = f
        self.by_number[f.number] = f
        self.by_lower.setdefault(f.name.lower(), f)
        self.by_lower.setdefault(f.json_name.lower(), f)
        if f.oneof:
            self.oneofs.setdefault(f.oneof, []).append(f.name)

    def field(self, name):
        f = self.by_name.get(name) or self.by_json.get(name)
        if f is None:
            raise SchemaError(f"{self.full_name} 没有字段 {name}")
        return f


class Enum:
    def __init__(self, full_name, file=None):
        self.full_name = full_name
        self.file = file
        self.by_name, self.by_number = {}, {}
        self.dups = []
        self.parent = None
        self.order = []

    def add(self, name, number):
        if name in self.by_name:
            self.dups.append(("name", name, [str(self.by_name[name]), str(number)]))
        elif number in self.by_number:
            self.dups.append(("number", number, [self.by_number[number], name]))
        self.by_name[name] = number
        self.by_number.setdefault(number, name)
        self.order.append(name)


class Schema:
    def __init__(self):
        self.messages, self.enums = {}, {}
        self.list_key_overrides = {}  # "Msg.field" -> key field name or "" (positional)
        self.files = {}               # path -> {"package", "deps": [paths], "top": [Message|Enum]}

    # ---------- lookups ----------
    def message(self, name):
        name = name.lstrip(".")
        m = self.messages.get(name)
        if m is None:
            raise SchemaError(f"schema 中没有 message {name}")
        return m

    def has_message(self, name):
        return name and name.lstrip(".") in self.messages

    def enum(self, name):
        return self.enums[name.lstrip(".")]

    def sub(self, f):
        return self.message(f.type_name)

    def key_field(self, f):
        """Identity key of a repeated-message field, or None (positional)."""
        if not (f.repeated and f.is_message) or f.is_map:
            return None
        ov = self.list_key_overrides.get(f.full_name)
        m = self.sub(f)
        if ov is not None:
            if ov.startswith("~"):              # a second guess (the first one had repeated values)
                return m.field(ov[1:])
            return m.field(ov) if ov else None
        first = min(m.fields, key=lambda x: x.number) if m.fields else None
        if first is not None and first.label == "required" and first.is_enum:
            return first
        # no type enum first: an element-name field (itemName) identifies the elements
        named = [g for g in m.fields if not g.repeated and g.type == "string" and g.name.lower().endswith("remark")]
        return min(named, key=lambda g: g.number) if named else None

    def key_tolerant(self, f, kf):
        """a name key (itemName): missing / repeated names get their own identity instead of making the whole
        list positional"""
        from .model import is_named_key
        return kf is not None and is_named_key(kf.name)

    def key_is_guessed(self, f):
        ov = self.list_key_overrides.get(f.full_name)
        return ov is None or ov.startswith("~")

    def alt_key(self, f):
        """second guess at a list's identity when the first (a type enum) repeats: a single string field
        naming the element (xxxRemark, name, xxxName, id); None if there is none"""
        try:
            m = self.sub(f)
        except SchemaError:
            return None
        cands = [g for g in m.fields if not g.repeated and g.type == "string"]
        for test in (lambda n: n.endswith("remark"), lambda n: n == "name", lambda n: n.endswith("name"),
                     lambda n: n == "id" or n.endswith("id")):
            hit = [g for g in cands if test(g.name.lower())]
            if hit:
                return min(hit, key=lambda g: g.number).name
        return None

    def enum_name(self, f, raw):
        """Normalize an enum value (name or number) to its name."""
        e = self.enum(f.type_name)
        if isinstance(raw, str) and raw in e.by_name:
            return raw
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return str(raw)  # unknown name: keep it, verify will complain
        return e.by_number.get(n, str(n))

    def enum_number(self, f, name):
        e = self.enum(f.type_name)
        if name in e.by_name:
            return e.by_name[name]
        raise SchemaError(f"枚举 {f.type_name} 中没有 {name}")

    def fingerprint(self):
        h = hashlib.sha1()
        for n in sorted(self.messages):
            for f in sorted(self.messages[n].fields, key=lambda x: x.number):
                h.update(f"{n}.{f.name}={f.number}:{f.label}:{f.type}:{f.type_name}:{f.oneof}:"
                         f"{sorted(f.options.items())};".encode())
        for n in sorted(self.enums):
            for k, v in sorted(self.enums[n].by_name.items()):
                h.update(f"{n}.{k}={v};".encode())
        return h.hexdigest()[:12]

    def mini(self):
        """Compact, JSON-able schema embedded in change sets (for cross-version translation)."""
        return {
            "fingerprint": self.fingerprint(),
            "messages": {n: {f.name: [f.number, f.type if f.type in SCALARS else f.type_name]
                             for f in m.fields} for n, m in self.messages.items()},
            "enums": {n: dict(e.by_name) for n, e in self.enums.items()},
        }

    def resolve_type_names(self, pending):
        """pending: list of (field, raw_type, scope) from the builtin parser."""
        for f, raw, scope in pending:
            target = self._resolve(raw, scope)
            if target is None:
                raise SchemaError(f"无法解析类型 {raw}（字段 {scope}.{f.name}）")
            f.type_name = target
            f.type = "message" if target in self.messages else "enum"

    def _resolve(self, raw, scope):
        if raw.startswith("."):
            n = raw[1:]
            return n if n in self.messages or n in self.enums else None
        parts = scope.split(".") if scope else []
        for i in range(len(parts), -1, -1):
            cand = ".".join(parts[:i] + [raw])
            if cand in self.messages or cand in self.enums:
                return cand
        return None


# ---------------------------------------------------------------- loaders
def load_schema(entry_files, include_dirs, desc=None, compiler="auto", warn=None, resolver=None):
    """entry_files/include_dirs: absolute paths.
    resolver(import_string) -> absolute path | None : maps virtual import paths (e.g. "app/pg/X.proto")
    to real files. When given, the built-in parser is used: files are de-duplicated by their real path, so the
    same file imported through different prefixes is read only once (protoc would see two files)."""
    if resolver is not None:
        return _parse_proto_files(entry_files, include_dirs, resolver)
    if compiler == "auto":
        try:
            return load_schema(entry_files, include_dirs, desc, "auto-protoc", warn)
        except SchemaError as e:
            if desc or not shutil.which("protoc"):
                raise
            if warn:
                warn("protoc 编译失败，改用内置解析器。protoc 输出：" + str(e).strip()[:500])
            return _parse_proto_files(entry_files, include_dirs)
    if desc:
        return _from_desc_bytes(open(desc, "rb").read())
    protoc = shutil.which("protoc")
    if compiler == "protoc" and not protoc:
        raise SchemaError("profile 要求使用 protoc，但 PATH 中找不到 protoc")
    if protoc and compiler in ("auto-protoc", "protoc"):
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "s.desc")
            cmd = [protoc, "--include_imports", f"--descriptor_set_out={out}"]
            cmd += [f"-I{d}" for d in include_dirs] + list(entry_files)
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise SchemaError("protoc 失败:\n" + r.stderr)
            return _from_desc_bytes(open(out, "rb").read())
    return _parse_proto_files(entry_files, include_dirs)


def _from_desc_bytes(data):
    from google.protobuf import descriptor_pb2  # needs the `protobuf` package
    fds = descriptor_pb2.FileDescriptorSet()
    fds.ParseFromString(data)
    s = Schema()
    labels = {1: "optional", 2: "required", 3: "repeated"}

    def walk_enum(ed, prefix, fname):
        e = Enum(prefix + ed.name, fname)
        for v in ed.value:
            e.add(v.name, v.number)
        s.enums[e.full_name] = e

    def walk_msg(md, prefix, fname):
        m = Message(prefix + md.name, fname)
        for fd in md.field:
            if fd.type in (11, 14):
                t, tn = ("message" if fd.type == 11 else "enum"), fd.type_name.lstrip(".")
            else:
                t, tn = _DESC_TYPES.get(fd.type, "bytes"), None
            oneof = md.oneof_decl[fd.oneof_index].name if fd.HasField("oneof_index") else None
            f = Field(fd.name, fd.number, labels[fd.label], t, tn,
                      fd.json_name if fd.HasField("json_name") else None, oneof)
            if fd.HasField("default_value"):
                f.options["default"] = fd.default_value
            if fd.options.HasField("packed"):
                f.options["packed"] = "true" if fd.options.packed else "false"
            m.add(f)
        m.is_map_entry = md.options.map_entry
        m.reserved_ranges = [(r.start, r.end - 1) for r in md.reserved_range]
        m.reserved_names = list(md.reserved_name)
        s.messages[m.full_name] = m
        for n in md.nested_type:
            walk_msg(n, m.full_name + ".", fname)
        for en in md.enum_type:
            walk_enum(en, m.full_name + ".", fname)

    for fd in fds.file:
        prefix = fd.package + "." if fd.package else ""
        for md in fd.message_type:
            walk_msg(md, prefix, fd.name)
        for ed in fd.enum_type:
            walk_enum(ed, prefix, fd.name)
    for m in s.messages.values():
        for f in m.fields:
            if f.is_message and f.repeated and s.messages.get(f.type_name) and s.messages[f.type_name].is_map_entry:
                f.map_entry = s.messages[f.type_name]
    return s


# ---------------------------------------------------------------- builtin parser
_TOK = re.compile(r'\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|'
                  r'\.?[A-Za-z_][\w.]*|-?(?:0[xX][0-9a-fA-F]+|\d[\w.+-]*)|\S', re.S)


@functools.lru_cache(maxsize=512)
def _tokens_lines(text):
    """tokens and the line (1-based) each one starts on. The same file is parsed for several snapshots of one
    merge, so the result is kept per file content (shared: callers must not change the lists)"""
    toks, lines, line, last = [], [], 1, 0
    for m in _TOK.finditer(text):
        line += text.count("\n", last, m.start())
        last = m.start()
        t = m.group()
        if t.isspace() or t.startswith("//") or t.startswith("/*"):
            continue
        toks.append(t)
        lines.append(line)
    return toks, lines


class _P:
    def __init__(self, toks, path, lines=None):
        self.t, self.i, self.path = toks, 0, path
        self.lines = lines or []

    def where(self):
        k = min(self.i, len(self.t)) - 1
        ln = self.lines[k] if 0 <= k < len(self.lines) else None
        return f"{self.path}" + (f" 第 {ln} 行" if ln else "")

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self):
        tok = self.peek()
        if tok is None:
            raise SchemaError(f"{self.path}: 意外的文件结尾")
        self.i += 1
        return tok

    def expect(self, v):
        tok = self.next()
        if tok != v:
            raise SchemaError(f"{self.where()}：期望 {v!r}，得到 {tok!r}（这一行的写法内置解析器还不认识，请把这一行发给工具维护人）")

    def skip_stmt(self):
        depth = 0
        while True:
            tok = self.next()
            if tok == "{":
                depth += 1
            elif tok == "}":
                depth -= 1
                if depth == 0:
                    return
            elif tok == ";" and depth == 0:
                return

    def skip_block(self):
        while self.next() != "{":
            pass
        depth = 1
        while depth:
            tok = self.next()
            depth += (tok == "{") - (tok == "}")


def _parse_proto_files(entry_files, include_dirs, resolver=None):
    s = Schema()
    pending, seen = [], set()

    def find(imp, cur_dir, importer=""):
        if resolver is not None:
            p = resolver(imp)
            if p:
                return os.path.abspath(p)
            raise SchemaError(f"找不到 import \"{imp}\"（在 {importer} 中）。"
                              f"请检查路径配置的 proto_import_map / proto_external，或用 --ext 指定外部依赖的目录")
        for d in [cur_dir] + list(include_dirs):
            p = os.path.join(d, imp)
            if os.path.exists(p):
                return os.path.abspath(p)
        raise SchemaError(f"找不到 import 的文件 {imp}。如果它来自本仓库以外（如 SDK），"
                          "请在界面上「依赖包」里加入含有它的文件夹或压缩包（.tar.gz / .zip）")

    def parse_file(path):
        if path in seen:
            return
        seen.add(path)
        toks, lines = _tokens_lines(open(path, encoding="utf-8-sig", errors="replace").read())
        p = _P(toks, path, lines)
        pkg = ""
        info = s.files.setdefault(path, {"package": "", "deps": [], "top": []})
        while p.peek() is not None:
            tok = p.next()
            if tok in ("syntax", "edition"):
                p.skip_stmt()
            elif tok == "package":
                pkg = p.next()
                info["package"] = pkg
                p.expect(";")
            elif tok == "import":
                nxt = p.next()
                if nxt in ("public", "weak"):
                    nxt = p.next()
                p.expect(";")
                dep = find(nxt.strip("\"'"), os.path.dirname(path), path)
                info["deps"].append(dep)
                parse_file(dep)
            elif tok == "message":
                info["top"].append(parse_message(p, pkg + "." if pkg else ""))
            elif tok == "enum":
                info["top"].append(parse_enum(p, pkg + "." if pkg else ""))
            elif tok in ("extend", "service"):
                p.skip_block()
            elif tok == "option":
                p.skip_stmt()
            elif tok == ";":
                pass
            else:
                raise SchemaError(f"{p.where()}：不支持的语法 {tok!r}（请把这一行发给工具维护人）")

    def parse_enum(p, prefix):
        e = Enum(prefix + p.next(), p.path)
        p.expect("{")
        while True:
            tok = p.next()
            if tok == "}":
                break
            if tok in ("option", "reserved"):
                p.skip_stmt()
                continue
            if tok == ";":
                continue
            p.expect("=")
            num = int(p.next(), 0)
            if p.peek() == "[":
                while p.next() != "]":
                    pass
            p.expect(";")
            e.add(tok, num)
        s.enums[e.full_name] = e
        return e

    def parse_options(p):
        """[a = 1, (ext).b = "x"] -> {"a": "1", "(ext).b": "x"}"""
        opts = {}
        if p.peek() != "[":
            return opts
        p.next()
        cur = []
        while True:
            tok = p.next()
            if tok in ("]", ","):
                if "=" in cur:
                    i = cur.index("=")
                    opts["".join(cur[:i])] = " ".join(cur[i + 1:])
                cur = []
                if tok == "]":
                    return opts
            else:
                cur.append(tok)

    def parse_field(p, m, label, oneof, typ=None):
        typ = typ or p.next()
        name = p.next()
        while p.peek() not in ("=", None, ";", "{", "}"):     # type name written in several pieces
            typ, name = typ + name, p.next()
        p.expect("=")
        num = int(p.next(), 0)
        opts = parse_options(p)
        json_name = opts.get("json_name", "").strip("\"'") or None
        p.expect(";")
        f = Field(name, num, label, typ if typ in SCALARS else "?", None, json_name, oneof)
        f.options = opts
        m.add(f)
        if typ not in SCALARS:
            pending.append((f, typ, m.full_name))
        return f

    def parse_map(p, m):
        p.expect("<")
        kt = p.next()
        p.expect(",")
        vt = p.next()
        p.expect(">")
        name = p.peek()
        entry = Message(f"{m.full_name}.{default_json_name('_' + name)}Entry", p.path)
        entry.is_map_entry, entry.parent = True, m
        s.messages[entry.full_name] = entry
        m.nested.append(entry)
        for fname, num, t in (("key", 1, kt), ("value", 2, vt)):
            g = Field(fname, num, "optional", t if t in SCALARS else "?")
            entry.add(g)
            if t not in SCALARS:
                pending.append((g, t, m.full_name))
        f = parse_field(p, m, "repeated", None, typ="string")
        f.type, f.type_name, f.map_entry = "message", entry.full_name, entry
        f.options["$map"] = f"map<{kt}, {vt}>"

    def parse_reserved(p, m):
        cur = []
        while True:
            tok = p.next()
            if tok == ";":
                break
            if tok != ",":
                cur.append(tok)
        i = 0
        while i < len(cur):
            t = cur[i]
            if t[:1] in "\"'":
                m.reserved_names.append(t.strip("\"'"))
                i += 1
                continue
            lo = hi = int(t, 0)
            if i + 2 < len(cur) and cur[i + 1] == "to":
                hi = 536870911 if cur[i + 2] == "max" else int(cur[i + 2], 0)
                i += 3
            else:
                i += 1
            m.reserved_ranges.append((lo, hi))

    def parse_message(p, prefix, parent=None):
        m = Message(prefix + p.next(), p.path)
        m.parent = parent
        s.messages[m.full_name] = m
        p.expect("{")
        while True:
            tok = p.next()
            if tok == "}":
                return m
            if tok == ";":
                continue
            if tok == "message":
                m.nested.append(parse_message(p, m.full_name + ".", m))
            elif tok == "enum":
                e = parse_enum(p, m.full_name + ".")
                e.parent = m
                m.nested.append(e)
            elif tok == "reserved":
                parse_reserved(p, m)
            elif tok in ("option", "extensions"):
                p.skip_stmt()
            elif tok == "extend":
                p.skip_block()
            elif tok == "oneof":
                og = p.next()
                p.expect("{")
                while p.peek() != "}":
                    if p.peek() == "option":
                        p.next()
                        p.skip_stmt()
                        continue
                    parse_field(p, m, "optional", og)
                p.next()
            elif tok in ("optional", "required", "repeated"):
                parse_field(p, m, tok, None)
            elif tok == "map":
                parse_map(p, m)
            elif tok == "group":
                raise SchemaError("内置解析器不支持 group，请安装 protoc")
            else:  # field without label (proto3 style) – treat as optional
                p.i -= 1
                parse_field(p, m, "optional", None)

    for f in entry_files:
        parse_file(os.path.abspath(f))
    s.resolve_type_names(pending)
    return s
