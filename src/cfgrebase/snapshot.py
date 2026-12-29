"""Profile (per subsystem) + Snapshot (one version of proto+config+xml, from a directory or a git revision)."""
from .schema import AutoKeyClash
import fnmatch
import io
import os
import shutil
import subprocess
import tarfile
import tempfile

import re
import zlib

from .schema import load_schema, SchemaError, Message, Field
from .jsondoc import ConfigDoc
from .xmldoc import XmlDoc


def _load_yaml_or_json(path):
    text = open(path, encoding="utf-8").read()
    try:
        import yaml
        return yaml.safe_load(text)
    except ImportError:
        import json
        return json.loads(text)


def version_key(v):
    out = []
    for part in v.replace("-", "_").replace(".", "_").split("_"):
        out.append((0, int(part), "") if part.isdigit() else (1, 0, part))
    return out


class Profile:
    def __init__(self, path=None, data=None, base_dir=None):
        if data is None:
            self.path = os.path.abspath(path)
            self.dir = os.path.dirname(self.path)
            d = _load_yaml_or_json(path) or {}
        else:
            self.path, self.dir, d = None, base_dir or os.getcwd(), data
        self.name = d.get("subsystem", "subsystem")
        self.proto = d.get("proto", {})
        self.config = d.get("config", {})
        self.xml = d.get("xml", {})
        self.list_keys = d.get("list_keys", {}) or {}
        self.resources = d.get("resources", {}) or {}
        self.renames = d.get("renames", {}) or {}
        self.checks = [os.path.join(self.dir, c) for c in (d.get("checks") or [])]
        self.frozen = set(self.xml.get("frozen", []) or [])
        if "versioned" not in self.xml:   # old profiles: a single "dir/<ver>/file" layout
            self.xml["versioned"] = [[self.xml["dir"], self.xml_file()]] if self.xml.get("dir") else []
        self.xml.setdefault("single", [])

    def xml_file(self):
        """old profiles: the name of the file in every version directory, by default that of the folder (X/<ver>/X.xml)"""
        return self.xml.get("file") or os.path.basename(self.xml.get("dir", "").rstrip("/\\")) + ".xml"

    def repo_paths(self):
        ps = list(self.proto.get("include", [])) + list(self.proto.get("entry", []))
        if self.proto.get("desc"):
            ps.append(self.proto["desc"])
        ps += [self.config.get("dir", ""), self.xml.get("dir", "")]
        return sorted({p for p in ps if p})


def is_versioned(xid):
    """XML ids: a version directory name ("3_5_0") or, for a stand-alone file, its relative path."""
    return "/" not in xid


class ProtoIndex:
    """all .proto files below some folders; finds an import by its path, or by the longest matching tail"""

    def __init__(self, roots):
        self.files = {}                       # relative path -> absolute path (first root wins)
        self.roots = list(roots)
        self.root_of = {}
        for r in self.roots:
            for d, _, fs in os.walk(r):
                for f in fs:
                    if f.endswith(".proto"):
                        p = os.path.join(d, f)
                        rel = os.path.relpath(p, r).replace(os.sep, "/")
                        if rel not in self.files:
                            self.files[rel] = p
                            self.root_of[p] = r
        self.by_name = {}
        for rel, p in self.files.items():
            self.by_name.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)

    def find(self, imp):
        if imp in self.files:
            return self.files[imp]
        parts = imp.split("/")
        cands = self.by_name.get(parts[-1], [])
        best, score = None, -1
        for rel in cands:                     # longest common tail wins: app/pg/X.proto ~ sdk/include/pg/X.proto
            rp = rel.split("/")
            n = 0
            while n < min(len(rp), len(parts)) and rp[-1 - n] == parts[-1 - n]:
                n += 1
            if n > score:
                best, score = rel, n
            elif n == score:
                best = None if len(rel) == len(best or "") else min(best or rel, rel, key=len)
        return self.files.get(best) if best else None


class ImportResolver:
    """virtual import path -> real file, per snapshot.
    import_map: {prefix: dir relative to the snapshot root}; externals: [(name, {prefix: subdir}, abs dir|None)]
    Anything not found that way is looked up in the node's own proto folder and in the dependency packages."""

    def __init__(self, root, import_map, externals, label, local_dirs=(), sdk=()):
        self.label = label
        self.local = ProtoIndex(list(local_dirs)) if local_dirs else None
        self.sdk = ProtoIndex(list(sdk)) if sdk else None
        self.cands = []
        for prefix, rel in (import_map or {}).items():
            self.cands.append((prefix or "", os.path.join(root, rel), None))
        self.missing = {}
        for name, mp, d in externals:
            for prefix, sub in (mp or {}).items():
                if d:
                    self.cands.append((prefix or "", os.path.normpath(os.path.join(d, sub or ".")), name))
                else:
                    self.missing[prefix or ""] = name
        self.cands.sort(key=lambda c: -len(c[0]))
        self.used = {}

    def __call__(self, imp):
        imp = imp.replace("\\", "/")
        for prefix, base, name in self.cands:
            if imp.startswith(prefix):
                p = os.path.join(base, imp[len(prefix):])
                if os.path.isfile(p):
                    if name:
                        self.used[name] = base
                    return p
        for prefix, name in sorted(self.missing.items(), key=lambda kv: -len(kv[0])):
            if imp.startswith(prefix):
                raise SchemaError(f"{self.label}：import \"{imp}\" 属于外部依赖 {name}，但没有为这个分支指定它的目录。"
                                  f"请加参数 --ext {name}:{self.label}=<目录> 或 --ext {name}=<目录>")
        for idx, what in ((self.local, None), (self.sdk, "依赖包")):
            if idx is not None:
                p = idx.find(imp)
                if p:
                    if what:
                        self.used[what] = idx.root_of.get(p, "")
                    return p
        raise SchemaError(f"{self.label}：找不到 import \"{imp}\"。如果它来自本仓库以外（如 SDK），"
                          "请在界面上「依赖包」里加入含有它的文件夹或 zip")


class Snapshot:
    def __init__(self, profile, root, label=None, externals=None):
        self.profile, self.root = profile, os.path.abspath(root)
        self.label = label or root
        p = profile.proto
        self.warnings = []
        self.resolver = None
        if p.get("import_map") or p.get("external") or p.get("sdk") or p.get("submodules"):
            entry, _ = scan_proto_dir(self.root, p["dir"], [])
            if not entry:
                raise FileNotFoundError(f"{self.label}: {p['dir']} 下没有 .proto 文件")
            ext = [(e["name"], e.get("map", {}), (externals or {}).get(e["name"]) or e.get("path"))
                   for e in (p.get("external") or [])]
            self.resolver = ImportResolver(self.root, p.get("import_map"), ext, self.label,
                                           local_dirs=[os.path.join(self.root, p["dir"]), self.root],
                                           sdk=p.get("sdk") or [])
            self.schema = load_schema(entry, [], resolver=self.resolver)
            self.schema.list_key_overrides = dict(profile.list_keys)
            self._config, self._xml = None, {}
            self._setup_config_roots()
            return
        if p.get("dir"):
            entry, inc = scan_proto_dir(self.root, p["dir"], p.get("include"))
            if not entry:
                raise FileNotFoundError(f"{self.label}: {p['dir']} 下没有 .proto 文件")
        else:
            inc = [os.path.join(self.root, x) for x in p.get("include", [])]
            entry = [os.path.join(self.root, x) for x in p.get("entry", [])]
        desc = os.path.join(self.root, p["desc"]) if p.get("desc") else None
        self.schema = load_schema(entry, inc, desc=desc, compiler=p.get("compiler", "auto"),
                                  warn=self.warnings.append)
        self.schema.list_key_overrides = dict(profile.list_keys)
        self._config, self._xml = None, {}
        self._setup_config_roots()

    def _setup_config_roots(self):
        """one root message for all config files (config_root given, or detected), or one message per file
        (config_roots given, or no single message fits all files)."""
        c = self.profile.config
        self.file_roots = None
        self.unmapped = {}
        if c.get("root") and c.get("root") != MULTI_ROOT:
            return
        if not c.get("root") and not c.get("roots"):
            try:
                c["root"] = detect_config_root(self)
                return
            except AutoKeyClash:
                raise
            except ValueError:
                if not self.config_files():
                    raise
        c["root"] = MULTI_ROOT
        self.file_roots = {}
        self.unmapped = {}                # config files no message fits -> reason (merged as plain text instead)
        m = Message(MULTI_ROOT)
        for rel in self.config_files():
            try:
                t = file_root(self, rel)
            except AutoKeyClash:
                raise
            except ValueError as e:
                self.unmapped[rel] = str(e)
                continue
            name = config_field_name(rel)
            f = Field(name, zlib.crc32(name.encode()) % 100000000 + 1, "optional", "message", t, json_name=name)
            m.add(f)
            self.file_roots[name] = (rel, t)
        self.schema.messages[MULTI_ROOT] = m

    def config_file_of(self, name):
        """multi-root mode: field name -> config file (relative to the config dir)"""
        return (self.file_roots or {}).get(name, (None,))[0]

    # ---------------- config
    def config_files(self):
        c = self.profile.config
        d = os.path.join(self.root, c.get("dir", ""))
        if not os.path.isdir(d):
            return []
        pat = c.get("glob", "*.config")
        return sorted(f for f in os.listdir(d) if fnmatch.fnmatch(f, pat))

    @property
    def config(self):
        if self._config is None:
            c = self.profile.config
            rels = self.config_files() if self.file_roots is None else [r for r, _ in self.file_roots.values()]
            self._config = ConfigDoc.load(self.schema, c["root"], os.path.join(self.root, c.get("dir", "")),
                                          rels, self.file_roots)
        return self._config

    # ---------------- xml
    def versions(self):
        """version directory names (sorted) followed by stand-alone XML files (relative paths)."""
        x = self.profile.xml
        vs = []
        for d0, f in x.get("versioned", []):
            d = os.path.join(self.root, d0)
            if os.path.isdir(d):
                vs += [v for v in os.listdir(d) if os.path.isfile(os.path.join(d, v, f))]
        out = sorted(set(vs), key=version_key)
        out += [rel for rel in x.get("single", []) if os.path.isfile(os.path.join(self.root, rel))]
        return out

    def xml_path(self, v):
        if not is_versioned(v):
            return os.path.join(self.root, v)
        for d0, f in self.profile.xml.get("versioned", []):
            p = os.path.join(self.root, d0, v, f)
            if os.path.isfile(p):
                return p
        d0, f = self.profile.xml["versioned"][0]
        return os.path.join(self.root, d0, v, f)

    def xml_id(self, text):
        """accept a version name, a relative path of a stand-alone XML, or a path inside a version dir."""
        t = text.replace("\\", "/").strip("/")
        if t in self.versions() or t in self.profile.xml.get("single", []):
            return t
        for d0, f in self.profile.xml.get("versioned", []):
            pre = d0.strip("/") + "/"
            if t.startswith(pre) and t.endswith("/" + f):
                return t[len(pre):-len(f) - 1]
        return t

    def xml(self, v):
        if v not in self._xml:
            x = self.profile.xml
            bf = x.get("bool_format", ["true", "false"])
            self._xml[v] = XmlDoc(self.schema, self.xml_path(v), v, x.get("float_format", "%.14e"),
                                  tuple(bf), x.get("ignore_resources", []))
        return self._xml[v]

    def effective_version(self):
        """the XML used together with config at runtime: 'auto' = the stand-alone file if there is one,
        otherwise the latest (non-frozen) version directory."""
        ev = self.profile.xml.get("effective_version", "auto")
        allv = self.versions()
        vs = [v for v in allv if is_versioned(v) and v not in self.profile.frozen]
        if ev == "auto":
            singles = [v for v in allv if not is_versioned(v)]
            if singles:
                return singles[0]
            return vs[-1] if vs else None
        if ev != "latest":
            ev = self.xml_id(ev)
            return ev if ev in allv else None
        return vs[-1] if vs else None

    def save_dirty(self):
        written = []
        for jf in self.config.files if self._config else []:
            if jf.dirty:
                jf.save()
                written.append(jf.path)
        for doc in self._xml.values():
            if doc.dirty:
                doc.save()
                written.append(doc.path)
        return written


def scan_proto_dir(root, rel, include=None):
    """all .proto files under root/rel; include dirs = given ones, else every dir holding a .proto
    (deepest first) followed by rel and its parents up to root."""
    base = os.path.join(root, rel)
    entry, dirs = [], set()
    for d, _, files in os.walk(base):
        for f in files:
            if f.endswith(".proto"):
                entry.append(os.path.join(d, f))
                dirs.add(d)
    entry.sort()
    if include:
        return entry, [os.path.join(root, x) for x in include]
    inc = sorted(dirs, key=lambda x: (-x.count(os.sep), x))
    cur = os.path.abspath(base)
    stop = os.path.abspath(root)
    while True:
        if cur not in inc:
            inc.append(cur)
        if cur == stop or len(cur) <= len(stop):
            break
        cur = os.path.dirname(cur)
    return entry, inc


MULTI_ROOT = "$Configs"


def config_field_name(rel):
    stem = os.path.splitext(os.path.basename(rel))[0]
    name = re.sub(r"\W", "_", stem)
    return "_" + name if name[:1].isdigit() or not name else name


def file_root(snap, rel):
    """message of one config file: config_roots (file name or pattern -> message), else detected."""
    for pat, t in (snap.profile.config.get("roots") or {}).items():
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
            if t.lstrip(".") not in snap.schema.messages:
                raise ValueError(f"config_roots 中 {pat} 对应的 message {t} 不存在")
            return t.lstrip(".")
    return detect_config_root(snap, files=[rel])


def detect_config_root(snap, files=None):
    """the message whose fields cover every top-level key of every config file (or of `files`)."""
    import json
    keys = set()
    c = snap.profile.config
    d = os.path.join(snap.root, c.get("dir", ""))
    bad = []
    for f in (files if files is not None else snap.config_files()):
        try:
            obj = json.load(open(os.path.join(d, f), encoding="utf-8-sig"))
            if isinstance(obj, dict):
                keys |= set(obj.keys())
            else:
                bad.append(f)
        except (ValueError, OSError):
            bad.append(f)
    if not keys:
        raise ValueError(("读不懂这个 config（不是 JSON 对象）" if bad else "没有读到 config 文件")
                         + "，无法识别它对应的 proto message")

    def has(m, k):
        return k in m.by_json or k in m.by_name or k.lower() in m.by_lower
    msgs = [m for m in snap.schema.messages.values() if m.full_name != MULTI_ROOT and not m.is_map_entry]
    cands = [m for m in msgs if all(has(m, k) for k in keys)]
    if not cands:
        near = sorted(msgs, key=lambda m: -sum(1 for k in keys if has(m, k)))[:3]
        near = [f"{m.full_name}（对上 {sum(1 for k in keys if has(m, k))}/{len(keys)} 个）" for m in near
                if any(has(m, k) for k in keys)]
        raise ValueError(f"已读取的 proto 里没有 message 能对上这些顶层字段：{', '.join(sorted(keys)[:6])}"
                         + (f"{' 等' if len(keys) > 6 else ''}。最接近的：{'；'.join(near)}" if near else "")
                         + "。可能是定义它的 proto 不在 proto 目录里，或要在「高级设置 → config 对应的 message」里指定")
    cands.sort(key=lambda m: (not m.full_name.endswith("ConfigParams"), len(m.fields), m.full_name))
    if len(cands) > 1:
        what = f"{files[0]} 对应的 message" if files else "config 根 message"
        snap.warnings.append(f"{what}自动识别为 {cands[0].full_name}"
                             f"（候选还有 {', '.join(x.full_name for x in cands[1:4])}），如不对请在「高级设置 → config 对应的 message」里指定")
    return cands[0].full_name


def materialize(spec, profile, repo=".", workdir=None):
    """spec: a directory, or 'git:<rev>' (exported with `git archive` into a temp dir)."""
    if not spec.startswith("git:"):
        return spec, None
    rev = spec[4:]
    td = tempfile.mkdtemp(prefix="cfgrebase_", dir=workdir)
    cmd = ["git", "-C", repo, "archive", "--format=tar", rev, "--"] + profile.repo_paths()
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        shutil.rmtree(td, ignore_errors=True)
        raise RuntimeError(f"git archive {rev} 失败: {r.stderr.decode(errors='replace')}")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tf:
        tf.extractall(td, filter="data") if hasattr(tarfile, "data_filter") else tf.extractall(td)
    return td, td
