"""Proto 文件的三方合并 + 合并后的语义检查。

按结构三方合并（protoast.struct_merge：字段按编号、枚举值按名字、定义按名字、import 按目录），
结果写成对目标文本的最小修改；文件不是按行排布时退回文本三方合并（git merge-file）。
合并后再在解析出的结构上检查剩下的问题（编号重复、编号被另作他用、类型变化 ...）。
"""
import hashlib
import os
import subprocess
import tempfile

MARKERS = (b"<<<<<<< ", b">>>>>>> ")


def has_markers(data):
    return data is not None and any(line.startswith(MARKERS) for line in data.splitlines())


def sha(data):
    return hashlib.sha1(data or b"").hexdigest()


def list_protos(root, proto_dir):
    base = os.path.join(root, proto_dir)
    out = {}
    for d, _, files in os.walk(base):
        for f in files:
            if f.endswith(".proto"):
                p = os.path.join(d, f)
                out[os.path.relpath(p, root).replace(os.sep, "/")] = p
    return out


def _read(p):
    if p is None:
        return None
    with open(p, "rb") as fh:
        return fh.read()


def merge_file(cur, base, other):
    """git merge-file (diff3 style). -> (merged bytes, n_conflicts)"""
    with tempfile.TemporaryDirectory() as td:
        paths = []
        for name, data in (("cur", cur), ("base", base), ("other", other)):
            p = os.path.join(td, name)
            with open(p, "wb") as fh:
                fh.write(data or b"")
            paths.append(p)
        r = subprocess.run(["git", "merge-file", "-p", "--diff3", "-L", "目标", "-L", "基线", "-L", "来源"] + paths,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           capture_output=True)
        if r.returncode < 0 or r.returncode > 127:
            raise RuntimeError("git merge-file 失败：" + r.stderr.decode("utf-8", "replace"))
        return r.stdout, r.returncode


def _header(text, data, nl=b"\n"):
    head = ("<<<<<<< 冲突：" + text + nl.decode() + "=======" + nl.decode() + ">>>>>>> 请删除以上 3 行标记后保存" + nl.decode()).encode("utf-8")
    return head + (data or b"")


def _fid(rel, kind):
    return "P" + hashlib.sha1(f"{rel}{kind}".encode("utf-8")).hexdigest()[:11]


def _dec_text(b):
    return b.decode("utf-8", "replace") if b is not None else ""


def merge_protos(work, proto_dir, resolved=None, import_map=None, decisions=None, by_name=()):
    """proto_dir: one directory for all nodes, or {"base": .., "source": .., "target": ..} when the layouts differ.
    Files are matched by their path below the node's proto directory; results are placed in the target's."""
    dirs = proto_dir if isinstance(proto_dir, dict) else {k: proto_dir for k in ("base", "source", "target")}
    return _merge_protos(work, dirs, resolved, import_map, decisions, by_name)


def _merge_protos(work, dirs, resolved=None, import_map=None, decisions=None, by_name=()):
    """work/{base,source,target}: exported snapshots.
    resolved: {rel: bytes | None} – proto files the user already fixed (None = user deleted it).
    -> dict(schema_files, output_files, conflicts, changes)
       schema_files: rel -> bytes|None  content used to build the merged schema (None = delete)
       output_files: rel -> bytes       content written to the output (may contain conflict markers)
    """
    resolved = resolved or {}
    decisions = decisions or {}
    from .protoast import struct_merge, make_import_key, ParseFail
    ikey = make_import_key(import_map) if import_map else None
    def below(k):
        d = dirs[k].replace("\\", "/").strip("/")
        out = {}
        for rel, p in list_protos(os.path.join(work, k), d).items():
            out[rel[len(d) + 1:] if d and rel.startswith(d + "/") else rel] = p
        return out
    tdir = dirs["target"].replace("\\", "/").strip("/")
    F0 = {k: below(k) for k in ("base", "source", "target")}
    F = {k: {(tdir + "/" + sub if tdir else sub): p for sub, p in v.items()} for k, v in F0.items()}
    rels = sorted(set(F["base"]) | set(F["source"]) | set(F["target"]))
    schema_files, output_files, conflicts, changes = {}, {}, [], []

    def put(rel, data, out=None):
        schema_files[rel] = data
        if out is not None or data is not None:
            output_files[rel] = out if out is not None else data

    def file_conflict(rel, kind, msg, b, s, t, keep, out):
        """whole-file conflict; options: source / target file content (None = file deleted)"""
        cid = _fid(rel, kind)
        c = {"id": cid, "file": rel, "kind": kind, "msg": msg, "label": rel, "messages": [],
             "base_text": _dec_text(b), "source_text": _dec_text(s), "target_text": _dec_text(t),
             "options": {"source": _dec_text(s) if s is not None else "（删除这个文件）",
                         "target": _dec_text(t) if t is not None else "（删除这个文件）"}, "choice": None}
        d = decisions.get(cid)
        if d in ("source", "target"):
            data = s if d == "source" else t
            put(rel, data)
            c["choice"], c["resolved"] = d, True
            changes.append((rel, f"按你的选择：{'用来源' if d == 'source' else '用目标'}"))
        else:
            put(rel, keep, out)
        conflicts.append(c)

    for rel in rels:
        b, s, t = (_read(F[k].get(rel)) for k in ("base", "source", "target"))
        if rel in resolved:
            put(rel, resolved[rel])
            changes.append((rel, "使用你修改后的版本" if resolved[rel] is not None else "按你的处理：删除该文件"))
            continue
        if s == t or s == b:
            put(rel, t)
            continue
        if t == b:
            put(rel, s)
            changes.append((rel, "来源删除了该文件" if s is None else ("来源新增了该文件" if b is None else "合入来源的修改")))
            continue
        # both sides changed
        if b is not None and s is None:
            file_conflict(rel, "DELETE", "来源删除了这个 proto 文件，但目标修改了它", b, s, t, t,
                          _header("来源删除了此文件，目标修改了它。要保留就删除这 3 行标记；要删除就直接删掉这个文件", t))
            conflicts[-1]["deletable"] = True
            continue
        if b is not None and t is None:
            file_conflict(rel, "DELETE", "目标删除了这个 proto 文件，但来源修改了它", b, s, t, s,
                          _header("目标删除了此文件，来源修改了它。要保留就删除这 3 行标记；要删除就直接删掉这个文件", s))
            conflicts[-1]["deletable"] = True
            continue
        # structural 3-way merge (fields by number, enum values by name, ...) written as minimal edits on the
        # target text; falls back to a plain text merge when a file is not line-structured
        try:
            enc = "utf-8"
            import fnmatch
            bn = any(fnmatch.fnmatch(rel.lower(), p.lower()) or fnmatch.fnmatch(rel.rsplit("/", 1)[-1].lower(), p.lower())
                     for p in by_name)
            r = struct_merge(b.decode(enc) if b is not None else "", s.decode(enc), t.decode(enc), ikey,
                             file_id=rel, decisions=decisions, by_name=bn)
            sch, outp = r["schema_text"].encode(enc), r["output_text"].encode(enc)
            put(rel, sch, outp)
            for a_ in r["applied"]:
                changes.append((rel, "结构合并：" + a_))
            if not r["applied"] and not r["conflicts"]:
                changes.append((rel, "结构合并：两边改动已一致"))
            for c in r["conflicts"]:
                conflicts.append(dict(c, file=rel, struct_kind=c["kind"], kind="STRUCT"))
            continue
        except (ParseFail, UnicodeDecodeError) as e:
            changes.append((rel, f"无法按结构合并（{e}），改用文本合并"))
        merged, n = merge_file(t, b, s)
        if n == 0:
            put(rel, merged)
            changes.append((rel, "三方文本合并（无冲突）"))
        else:  # schema falls back to the target's version until the user decides
            file_conflict(rel, "TEXT", ("两边都新增了这个文件，内容不同" if b is None else
                                        f"两边改了同一处内容，有 {n} 处文本冲突"), b, s, t, t, merged)
    return {"schema_files": schema_files, "output_files": output_files, "conflicts": conflicts, "changes": changes}


# ======================================================================= semantic checks
def _sig(f):
    return (f.name, f.type, f.type_name, f.label)


def _tdesc(f):
    t = f.type_name if f.type in ("message", "enum") else f.type
    return f"{f.label} {t}"


def semantic_checks(sb, ss, st, sr, confirmed=(), skip_msgs=()):
    """sb/ss/st/sr: base/source/target/result Schema. confirmed: proto files the user already fixed by hand
    (for those only problems still present in the merged result count).
    -> (issues, blocked_fields)  issues: [{file, level, msg}] ; blocked_fields: {full field name: reason}"""
    issues, blocked, seen = [], {}, set()

    def confirmed_msg(*objs):
        for o in objs:
            f = (getattr(o, "file", None) or "").replace("\\", "/") if o is not None else ""
            if f and any(f.endswith(x) or x.endswith(f) for x in confirmed):
                return True
        return False

    def file_of(*objs):
        for o in objs:
            if o is not None and getattr(o, "file", None):
                return os.path.basename(o.file)
        return ""

    # 1. duplicates in the merged result (text merge kept both lines)
    for m in sr.messages.values():
        for kind, key, names in m.dups:
            if kind == "number":
                msg = f"{m.full_name} 中字段编号 {key} 被重复使用：{' / '.join(names)}"
                for n in names:
                    blocked[f"{m.full_name}.{n}"] = f"proto 冲突：{msg}"
            else:
                msg = f"{m.full_name} 中字段名 {key} 重复（编号 {' / '.join(names)}）"
                blocked[f"{m.full_name}.{key}"] = f"proto 冲突：{msg}"
            seen.add((m.full_name, key))
            issues.append({"file": file_of(m), "level": "ERROR", "msg": msg})
    for e in sr.enums.values():
        for kind, key, names in e.dups:
            what = "编号" if kind == "number" else "值名"
            issues.append({"file": file_of(e), "level": "ERROR",
                           "msg": f"枚举 {e.full_name} 中{what} {key} 重复：{' / '.join(map(str, names))}"})

    # 2. the same field number used differently by the two sides
    for mname in sorted(set(sb.messages) | set(ss.messages) | set(st.messages)):
        if mname in skip_msgs:       # already reported (with location) by the structural merge
            continue
        mb, ms, mt = sb.messages.get(mname), ss.messages.get(mname), st.messages.get(mname)
        nums = set()
        for m in (mb, ms, mt):
            if m:
                nums |= set(m.by_number)
        for n in sorted(nums):
            if (mname, n) in seen:
                continue
            fb = mb.by_number.get(n) if mb else None
            fs = ms.by_number.get(n) if ms else None
            ft = mt.by_number.get(n) if mt else None
            msg = None
            if fb and not ft and fs and mt and _sig(fs) != _sig(fb):
                msg = f"{mname}：目标删除了字段 {fb.name}（编号 {n}），来源却修改/复用了这个编号（{fs.name}）"
            elif fb and not fs and ft and ms and _sig(ft) != _sig(fb):
                msg = f"{mname}：来源删除了字段 {fb.name}（编号 {n}），目标却修改/复用了这个编号（{ft.name}）"
            elif not fb and fs and ft and _sig(fs) != _sig(ft) and not (
                    fs.name != ft.name and sr.messages.get(mname) and
                    {fs.name, ft.name} <= set(sr.messages[mname].by_name) and
                    sr.messages[mname].by_name[fs.name].number != sr.messages[mname].by_name[ft.name].number):
                # (not when the merged proto kept both, one renumbered: config/XML follow fields by name)
                msg = f"{mname}：两边都新增了编号 {n} 的字段，来源为 {fs.name}（{_tdesc(fs)}），目标为 {ft.name}（{_tdesc(ft)}）"
            if msg and confirmed_msg(sr.messages.get(mname)):
                mr = sr.messages.get(mname)
                still = mr and fs and mr.by_name.get(fs.name) and mr.by_name[fs.name].number == n and \
                    ft and ft.name != fs.name and mr.by_name.get(ft.name) and mr.by_name[ft.name].number == n
                if not still:
                    continue
            if msg:
                seen.add((mname, n))
                issues.append({"file": file_of(ms, mt, mb), "level": "ERROR", "msg": msg})
                if fs:
                    blocked[f"{mname}.{fs.name}"] = f"proto 冲突：{msg}"

    # 3. type / label changes of fields the target already uses (values may need conversion)
    for mname, mr in sr.messages.items():
        mt = st.messages.get(mname)
        if not mt:
            continue
        for n, fr in mr.by_number.items():
            ft = mt.by_number.get(n)
            if ft and ft.name == fr.name and (ft.type, ft.type_name, ft.label) != (fr.type, fr.type_name, fr.label):
                issues.append({"file": file_of(mr), "level": "INFO" if confirmed_msg(mr) else "WARN",
                               "msg": f"{mname}.{fr.name} 的类型由 {_tdesc(ft)} 改为 {_tdesc(fr)}，"
                                      f"目标 config/XML 中该字段已有的值请人工确认"})
    return issues, blocked


def schema_changes(st, sr, limit=200):
    """human readable list of what the merged schema adds/changes relative to the target."""
    out = []
    for n in sorted(set(sr.messages) - set(st.messages)):
        out.append(f"新增 message {n}")
    for n in sorted(set(st.messages) - set(sr.messages)):
        out.append(f"删除 message {n}")
    for n in sorted(set(sr.messages) & set(st.messages)):
        mr, mt = sr.messages[n], st.messages[n]
        if mr.dups:
            out.append(f"{n}：存在重复的字段编号/字段名（见 proto 冲突）")
            continue
        for num in sorted(set(mr.by_number) | set(mt.by_number)):
            a, b = mt.by_number.get(num), mr.by_number.get(num)
            if a and not b:
                out.append(f"{n}：删除字段 {a.name} = {num}")
            elif b and not a:
                out.append(f"{n}：新增字段 {b.name} = {num}（{_tdesc(b)}）")
            elif a.name != b.name:
                out.append(f"{n}：字段 {num} 改名 {a.name} → {b.name}")
            elif _sig(a) != _sig(b):
                out.append(f"{n}：字段 {b.name} 类型 {_tdesc(a)} → {_tdesc(b)}")
    for n in sorted(set(sr.enums) | set(st.enums)):
        er, et = sr.enums.get(n), st.enums.get(n)
        if er and not et:
            out.append(f"新增枚举 {n}")
        elif et and not er:
            out.append(f"删除枚举 {n}")
        else:
            for v in sorted(set(er.by_name) - set(et.by_name)):
                out.append(f"枚举 {n}：新增值 {v} = {er.by_name[v]}")
            for v in sorted(set(et.by_name) - set(er.by_name)):
                out.append(f"枚举 {n}：删除值 {v}")
    return out[:limit]


def _msig(m):
    return sorted((f.number, f.name, f.type, f.type_name, f.label, f.oneof) for f in m.fields)


def conflicted_messages(conflicts, ss, st):
    """messages defined in proto files with an unresolved conflict whose definition differs between
    source and target. Until the user fixes the file, parameters inside them are not merged."""
    out = {}
    for c in conflicts:                       # structural conflicts name the affected messages precisely
        if c.get("fields"):                   # ... or just the fields (then only those parameters wait)
            continue
        for m in c.get("messages") or []:
            out[m] = f"{m} 有未解决的 proto 冲突，请先在“需要你判断”中处理它"
    files = [c["file"] for c in conflicts if c.get("kind") != "STRUCT"]

    def in_conflict(m):
        f = (m.file or "").replace("\\", "/")
        return f and any(f.endswith(x) or x.endswith(f) for x in files)

    for name in set(ss.messages) | set(st.messages):
        ms, mt = ss.messages.get(name), st.messages.get(name)
        if not ((ms and in_conflict(ms)) or (mt and in_conflict(mt))):
            continue
        if ms is None or mt is None or _msig(ms) != _msig(mt):
            out[name] = f"{name} 所在的 proto 文件有未解决的冲突，请先在“需要你判断”中处理它"
    return out


def conflicted_fields(conflicts):
    """field-level proto conflicts -> {Message.field: reason}: only these parameters wait for the decision"""
    out = {}
    for c in conflicts:
        for f in c.get("fields") or []:
            out[f] = f"proto 冲突未处理：{c.get('label') or c['msg']}（先在“需要你判断”中选择，这个参数会自动重新合并）"
    return out


# ======================================================================= migrate existing data to the merged proto
_NUMERIC = {"double", "float", "int32", "int64", "uint32", "uint64", "sint32", "sint64", "fixed32", "fixed64",
            "sfixed32", "sfixed64"}


def _same_kind(f, g):
    """a value of f can be read as g. Same number, other name and other kind: not a renamed field but another one
    (both sides had added a field under that number, and the merge kept the other side's)"""
    if f.is_map != g.is_map or f.repeated != g.repeated:
        return False
    if f.is_map:
        return all(_same_kind(f.map_entry.by_number[n], g.map_entry.by_number[n]) for n in (1, 2))
    if f.type in _NUMERIC and g.type in _NUMERIC:
        return True
    return f.type == g.type and (not (f.is_message or f.is_enum) or f.type_name == g.type_name)


def _field_map(tm, rm):
    """target message -> result message: {target field name: result Field or None(removed)}"""
    out = {}
    for f in tm.fields:
        g = rm.by_name.get(f.name)
        if g is None:
            h = rm.by_number.get(f.number)
            g = h if (h is not None and h.name not in tm.by_name and _same_kind(f, h)) else None
        out[f.name] = g
    return out


def migrate_data(snap, st, sr, root_type):
    """Rewrite the target's config/XML (in snapshot `snap`, still parsed as raw text) so that field names
    follow the merged proto sr instead of the target proto st. -> list of change descriptions."""
    from .jsondoc import JsonFile
    import xml.etree.ElementTree as ET
    log = []
    if st.fingerprint() == sr.fingerprint():
        return log
    # nothing renamed or removed -> existing data needs no change (avoid parsing every large XML)
    if not any(g is None or g.name != f for name, tm in st.messages.items() if name in sr.messages
               for f, g in _field_map(tm, sr.messages[name]).items()):
        return log

    def mpair(tname):
        tm = st.messages.get(tname)
        rm = sr.messages.get(tname)
        return tm, rm

    # ---- XML
    def mig_xml(e, tname, where):
        tm, rm = mpair(tname)
        if tm is None or rm is None:
            return
        fmap = _field_map(tm, rm)
        for c in list(e):
            if not isinstance(c.tag, str) or c.tag not in fmap:
                continue
            f, g = tm.by_name[c.tag], fmap[c.tag]
            if g is None:
                e.remove(c)
                log.append(("删除", f"{where}.{c.tag}", "合并后的 proto 中没有该字段，目标中已有的值随之删除"))
                continue
            if g.name != c.tag:
                log.append(("改名", f"{where}.{c.tag}", f"→ {g.name}"))
                c.tag = g.name
            if f.is_message and g.is_message:
                mig_xml(c, f.type_name, f"{where}.{g.name}")

    for v in snap.versions():
        doc = snap.xml(v)
        before = len(log)
        for res in [c for c in doc.root if isinstance(c.tag, str)]:
            t = res.get("type")
            if t in st.messages:
                mig_xml(res, t, f"xml:{v}:{res.tag}")
        if len(log) != before:
            doc.dirty = True

    # ---- config
    def mig_json(obj, tname, where):
        tm, rm = mpair(tname)
        if tm is None or rm is None or not isinstance(obj, dict):
            return obj
        out = {}
        for k, v in obj.items():
            f = tm.by_json.get(k) or tm.by_name.get(k)
            if f is None:
                out[k] = v
                continue
            g = _field_map(tm, rm)[f.name]
            if g is None:
                log.append(("删除", f"{where}.{f.name}", "合并后的 proto 中没有该字段，目标中已有的值随之删除"))
                continue
            key = g.json_name if k == f.json_name else g.name
            if key != k:
                log.append(("改名", f"{where}.{k}", f"→ {key}"))
            if f.is_message and g.is_message:
                if f.repeated and isinstance(v, list):
                    v = [mig_json(x, f.type_name, f"{where}.{key}[]") for x in v]
                else:
                    v = mig_json(v, f.type_name, f"{where}.{key}")
            out[key] = v
        return out

    roots = {r: t for r, t in (snap.file_roots or {}).values()}
    if root_type in st.messages or roots:
        for jf in snap.config.files if snap.config_files() else []:
            before = len(log)
            t = roots.get(jf.rel, root_type)
            if t not in st.messages:
                continue
            new = mig_json(jf.obj, t, f"config:{jf.rel}")
            if len(log) != before:
                jf.obj.clear()
                jf.obj.update(new)
                jf.dirty = True
    return log
