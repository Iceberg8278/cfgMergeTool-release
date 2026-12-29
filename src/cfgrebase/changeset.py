"""Change sets: extract (base -> head), translate across schema versions, apply onto a target."""
import hashlib
import json

from .model import (MsgV, KeyedV, RawXml, diff, enc, dec, parse_path, path_str, same, navigate, merge3,
                    is_unit_list)
from .jsondoc import ParentMissing
from .schema import AutoKeyClash, SchemaError, SCALARS
from .snapshot import version_key, is_versioned

FORMAT = "cfgrebase.changeset/1"


# ======================================================================= extract
def extract(base, head, meta=None):
    ops = []
    whole = set()

    def add(src, path, old, new, rtype=None, base_tree=None, head_tree=None):
        if head_tree is not None:
            for j in range(len(path) - 1):
                if path[j][0] == "k" and (is_unit_list(navigate(base_tree, path[:j])) or
                                          is_unit_list(navigate(head_tree, path[:j]))):
                    # pe[PE8].acIn.acId -> pe[PE8]: an element of a name-keyed list is one unit
                    prefix = path[:j + 1]
                    k = (src, path_str(prefix))
                    if k in whole:
                        return
                    whole.add(k)
                    path, old, new = prefix, navigate(base_tree, prefix), navigate(head_tree, prefix)
                    break
        lens = list_lengths(base_tree, path)
        if lens and head_tree is not None:
            # an edit addressed by position (pe[5].x): positions shift when the other side inserts elements, so
            # the change is recorded for the whole list and merged element by element when applied
            prefix = path[:lens[0][0]]
            k = (src, path_str(prefix))
            if k in whole:
                return
            whole.add(k)
            path, old, new, lens = prefix, navigate(base_tree, prefix), navigate(head_tree, prefix), None
        op = {"id": len(ops) + 1, "src": src, "path": path_str(path), "old": enc(old), "new": enc(new)}
        if rtype:
            op["rtype"] = rtype
        if lens:
            op["lens"] = lens
        if old is None and new is not None and path and path[-1][0] == "k" and head_tree is not None:
            # a new element of a keyed list: remember the elements before it, to insert it at the same place
            par = navigate(head_tree, path[:-1])
            if isinstance(par, KeyedV) and not str(par.key_field).startswith("@"):
                keys = list(par.keys())
                if path[-1][1] in keys:
                    op["after"] = keys[:keys.index(path[-1][1])][::-1][:50]
        ops.append(op)

    # base and head may use different protos (the feature changed proto): express the base data in the
    # head's proto first (fields matched by name, else by number), so a renamed field is not seen as
    # "one parameter deleted + another added".
    norm = None
    if base.schema.fingerprint() != head.schema.fingerprint():
        norm = Translator(base.schema.mini(), head.schema, {}, lenient=True)

    out = []
    bconf = base.config.canonical()
    if norm:
        bconf = norm.value(bconf, bconf.type)
    hconf = head.config.canonical()
    diff(bconf, hconf, [], out)
    n0 = len(ops)
    for p, a, b in out:
        add("config", p, a, b, base_tree=bconf, head_tree=hconf)
    _pair_renames(ops, n0, "config", bconf, hconf)

    notes = []
    bv, hv = set(base.versions()), set(head.versions())
    for v in sorted(bv | hv, key=version_key):
        if v not in hv:
            notes.append(f"来源删除了 XML {v}（未生成改动，请人工确认）")
            continue
        if v in bv:
            with open(base.xml_path(v), "rb") as f1, open(head.xml_path(v), "rb") as f2:
                if f1.read() == f2.read():
                    continue                      # untouched file: skip parsing (large XMLs)
        hdoc = head.xml(v)
        bcan = base.xml(v).canonical() if v in bv else MsgV("$resources")
        if norm:
            bcan = MsgV("$resources", {k: (norm.value(x, x.type) if isinstance(x, MsgV) else x)
                                       for k, x in bcan.items()})
        if v not in bv:
            notes.append(f"来源新增了 XML {v}：其全部资源作为新增改动记录")
        out = []
        n0 = len(ops)
        hcan = hdoc.canonical()
        diff(bcan, hcan, [], out)
        for p, a, b in out:
            rt = hdoc.resource_type(p[0][1]) or (base.xml(v).resource_type(p[0][1]) if v in bv else None)
            add(f"xml:{v}", p, a, b, rt, base_tree=bcan, head_tree=hcan)
        _pair_renames(ops, n0, f"xml:{v}", bcan, hcan)

    cs = {
        "format": FORMAT,
        "meta": meta or {},
        "base": {"label": base.label, "schema": base.schema.fingerprint(), "xml_versions": sorted(bv, key=version_key)},
        "head": {"label": head.label, "schema": head.schema.fingerprint(), "xml_versions": sorted(hv, key=version_key)},
        "source_schema": head.schema.mini(),
        "notes": notes,
        "ops": ops,
    }
    return cs


def _gap(keys, i, common):
    """the nearest elements before / after position i that both versions have"""
    prev = next((keys[j] for j in range(i - 1, -1, -1) if keys[j] in common), None)
    nxt = next((keys[j] for j in range(i + 1, len(keys)) if keys[j] in common), None)
    return prev, nxt


def _without_key(v, kf):
    if isinstance(v, MsgV):
        w = MsgV(v.type, v)
        w.pop(kf, None)
        return w
    return v


def _rename_pairs(bl, hl):
    """elements of a name-keyed list whose name changed: [(old key, new key)] - a removed and an added element
    with the same content apart from the name, or the only removed and the only added one at the same place"""
    bk, hk = list(bl.keys()), list(hl.keys())
    common = set(bk) & set(hk)
    gone, new = [k for k in bk if k not in common], [k for k in hk if k not in common]
    pairs = []
    # removed and added at the same place (between the same untouched elements), as many of each: in order
    gaps_d, gaps_a = {}, {}
    for d in gone:
        gaps_d.setdefault(_gap(bk, bk.index(d), common), []).append(d)
    for a in new:
        gaps_a.setdefault(_gap(hk, hk.index(a), common), []).append(a)
    for g, ds in gaps_d.items():
        if len(ds) == len(gaps_a.get(g, [])):
            pairs += list(zip(ds, gaps_a[g]))
    # the rest: the same content apart from the name, when that is unambiguous
    pd, pa = {d for d, _ in pairs}, {a for _, a in pairs}
    rd, ra = [d for d in gone if d not in pd], [a for a in new if a not in pa]
    sig = lambda v, kf: repr(sorted(_without_key(v, kf).items(), key=lambda x: x[0]))
    sd = {d: sig(bl[d], bl.key_field) for d in rd}
    sa = {a: sig(hl[a], hl.key_field) for a in ra}
    for d in rd:
        ms = [a for a in ra if sa[a] == sd[d]]
        if len(ms) == 1 and [x for x in rd if sd[x] == sd[d]] == [d]:
            pairs.append((d, ms[0]))
    return pairs


def _pair_renames(ops, n0, src, btree, htree):
    """delete pe[A] + add pe[B] where B is A renamed -> one op on pe[A] with "rename": B"""
    groups = {}
    for op in ops[n0:]:
        if op["src"] != src:
            continue
        p = parse_path(op["path"])
        if p and p[-1][0] == "k" and (op["old"] is None) != (op["new"] is None):
            groups.setdefault(path_str(p[:-1]), []).append(op)
    drop = set()
    for ppath, lst in groups.items():
        pp = parse_path(ppath)
        bl, hl = navigate(btree, pp), navigate(htree, pp)
        if not (is_unit_list(bl) and is_unit_list(hl)):
            continue
        by_key = {parse_path(o["path"])[-1][1]: o for o in lst}
        common = set(bl) & set(hl)
        for d, a in _rename_pairs(bl, hl):
            od, oa = by_key.get(d), by_key.get(a)
            if not od or not oa or od["new"] is not None or oa["old"] is not None:
                continue
            od["new"], od["rename"] = oa["new"], a
            od["after"] = oa.get("after", [])
            od["base_keys"], od["head_keys"] = list(bl.keys()), list(hl.keys())
            drop.add(id(oa))
    if drop:
        ops[n0:] = [o for o in ops[n0:] if id(o) not in drop]


def list_lengths(tree, path):
    """For every positional segment, the length of that list in the base: [[segment_pos, len], ...].
    Applying an index-addressed change is only safe if the target list still has that length."""
    out = []
    for k, (kind, _) in enumerate(path):
        if kind == "i":
            lst = navigate(tree, path[:k])
            if isinstance(lst, list):
                out.append([k, len(lst)])
    return out


def check_lengths(doc, tpath, lens):
    """-> None if ok, else a description of the structural change on the target."""
    for k, n in lens or []:
        cur = doc.get(tpath[:k])
        if isinstance(cur, list) and len(cur) != n:
            return f"{path_str(tpath[:k])} 在基线中长度为 {n}，目标中为 {len(cur)}（目标侧改变了数组结构）"
    return None


def save(cs, path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cs, fh, ensure_ascii=False, indent=2)


def load(path):
    cs = json.load(open(path, encoding="utf-8"))
    if cs.get("format") != FORMAT:
        raise ValueError(f"{path} 不是 {FORMAT} 格式的改动清单")
    return cs


# ======================================================================= translation (cross schema)
class Translator:
    """Maps paths/values written against the source schema (mini form) to the target Schema.
    Fields are matched by field number; enum value names / message names via profile renames."""

    def __init__(self, src_mini, dst, renames, lenient=False):
        self.src, self.dst, self.lenient = src_mini, dst, lenient
        self.identity = src_mini["fingerprint"] == dst.fingerprint()
        self.enum_ren = (renames or {}).get("enums", {}) or {}
        self.msg_ren = (renames or {}).get("messages", {}) or {}

    def ren_enum(self, s):
        return s if self.identity else self.enum_ren.get(s, s)

    def ren_resource(self, name):
        if self.identity:
            return name
        for old, new in sorted(self.enum_ren.items(), key=lambda kv: -len(kv[0])):
            name = name.replace(old, new)
        return name

    def _dst_msg(self, src_type):
        return self.dst.message(self.msg_ren.get(src_type, src_type))

    def _field(self, src_type, name):
        """-> (dst Field, src field type) ; raises SchemaError.
        Same name wins; otherwise the same field number (= the field was renamed)."""
        smsg = self.src["messages"].get(src_type, {})
        sf = smsg.get(name)
        if sf is None:
            raise SchemaError(f"源 schema 中 {src_type} 没有字段 {name}")
        num, stype = sf
        dm = self._dst_msg(src_type)
        f = dm.by_name.get(name)
        if f is None:
            g = dm.by_number.get(num)
            if g is not None and g.name not in smsg:
                f = g
        if f is None:
            raise SchemaError(f"目标 schema 中 {dm.full_name} 没有字段 {name}（编号 {num}）")
        return f, stype

    def path(self, path, start_type):
        """start_type: message full name at path[0] level (root type for config; None for xml root)."""
        if self.identity:
            return path, start_type
        out, cur, i = [], start_type, 0
        if cur is None:  # xml: first segment is a resource
            out.append(("f", self.ren_resource(path[0][1])))
            i = 1
        rt = None
        while i < len(path):
            kind, v = path[i]
            if kind == "f":
                if cur is None:
                    raise SchemaError("资源类型未知，无法换算路径")
                f, stype = self._field(cur, v)
                out.append(("f", f.name))
                cur = stype if stype not in SCALARS else None
            elif kind == "k":
                out.append(("k", self.ren_enum(v)))
            else:
                out.append((kind, v))
            i += 1
        return out, rt

    def value(self, v, src_type):
        """translate a canonical value whose (message or enum) type in the source is src_type."""
        if self.identity or v is None:
            return v
        if isinstance(v, MsgV):
            try:
                dm = self._dst_msg(v.type or src_type)
            except AutoKeyClash:
                raise
            except SchemaError:
                if self.lenient:
                    return v
                raise
            out = MsgV(dm.full_name)
            for k, x in v.items():
                try:
                    f, stype = self._field(v.type or src_type, k)
                except AutoKeyClash:
                    raise
                except SchemaError:
                    if self.lenient:      # field removed in the destination schema: drop it
                        continue
                    raise
                out[f.name] = self.value(x, stype)
            return out
        if isinstance(v, KeyedV):
            return KeyedV(v.key_field, {self.ren_enum(k): self.value(x, src_type) for k, x in v.items()})
        if isinstance(v, list):
            return [self.value(x, src_type) for x in v]
        if isinstance(v, str) and not isinstance(v, RawXml) and src_type in self.src["enums"]:
            return self.ren_enum(v)
        return v

    def leaf_type(self, path, start_type):
        """source type (message/enum/scalar) of the value at path."""
        cur, i = start_type, 0
        last = cur
        while i < len(path):
            kind, v = path[i]
            if kind == "f":
                sf = self.src["messages"].get(cur, {}).get(v)
                if sf is None:
                    return None
                last = sf[1]
                cur = sf[1] if sf[1] not in SCALARS else None
            i += 1
        return last


# ======================================================================= apply
def conflict_key(op_src, path, old, new, cur):
    h = hashlib.sha1(json.dumps([op_src, path, enc(old), enc(new), enc(cur)], sort_keys=True,
                                default=str).encode()).hexdigest()
    return h[:16]


def classify(old, new, cur):
    if old is None and new is not None and cur is not None:
        return "ADD_ADD"
    if new is None or cur is None:
        return "DELETE_MODIFY"
    if isinstance(new, list) and isinstance(cur, list) and isinstance(old, list):
        return "LIST"
    return "VALUE"


KIND_TEXT = {
    "VALUE": "双方把同一参数改成了不同的值",
    "ADD_ADD": "双方新增了同一个元素/字段，内容不同",
    "DELETE_MODIFY": "一方删除、另一方修改",
    "STRUCTURAL": "数组长度变化（无 ID 数组），无法按位置对齐",
    "LIST": "双方改了列表中同一段元素",
    "PARENT_MISSING": "目标侧已不存在该参数所在的元素",
    "SCHEMA": "跨版本换算失败（目标 schema 中找不到对应字段）",
    "FROZEN": "目标版本目录已冻结",
    "NO_VERSION": "目标中不存在对应的 XML 版本目录",
}


def _blocked_reason(schema, start_type, tpath, blocked, value=None):
    """If the path (or the new value) touches a field/message with an unresolved proto conflict -> reason."""
    if not blocked or not start_type:
        return None
    msgs = blocked.get("messages", {})
    fields = blocked.get("fields", {})
    if not schema.has_message(start_type):
        return None
    msg = schema.message(start_type)
    if msg.full_name in msgs:
        return msgs[msg.full_name]
    for kind, v in tpath:
        if kind != "f":
            continue
        f = msg.by_name.get(v)
        if f is None:
            return None
        if f.full_name in fields:
            return fields[f.full_name]
        if not f.is_message:
            break
        msg = schema.sub(f)
        if msg.full_name in msgs:
            return msgs[msg.full_name]

    def walk(x):
        if isinstance(x, MsgV):
            if x.type in msgs:
                return msgs[x.type]
            for k, y in x.items():
                why = fields.get(f"{x.type}.{k}") or walk(y)
                if why:
                    return why
        elif isinstance(x, (KeyedV, list)):
            for y in (x.values() if isinstance(x, KeyedV) else x):
                why = walk(y)
                if why:
                    return why
        return None
    return walk(value)


def apply(cs, target, *, version_map=None, resolutions=None, propagate=False, log=print, blocked=None):
    """Mutates the target snapshot's documents (call target.save_dirty() afterwards)."""
    version_map = version_map or {}
    resolutions = resolutions or {}
    prof = target.profile
    tr = Translator(cs["source_schema"], target.schema, prof.renames)
    root_type = prof.config["root"]
    results, conflicts, suggestions = [], [], []
    touched_versions = set()
    target_versions = target.versions()                # (reads directories; does not change while applying)
    mapped_cs_versions = {version_map.get(x, x) for x in
                          {o["src"].split(":", 1)[1] for o in cs["ops"] if o["src"] != "config"}}

    for op in cs["ops"]:
        src = op["src"]
        path = parse_path(op["path"])
        old, new = dec(op["old"]), dec(op["new"])
        r = {"id": op["id"], "src": src, "path": op["path"], "old": old, "new": new}
        results.append(r)

        # ---- pick document
        if src == "config":
            doc, start, tsrc = target.config, root_type, "config"
        else:
            v = src.split(":", 1)[1]
            tv = version_map.get(v, v)
            tsrc = f"xml:{tv}"
            r["target_src"] = tsrc
            if tv in prof.frozen:
                _conflict(r, conflicts, "FROZEN", None)
                continue
            if tv not in target_versions:
                _conflict(r, conflicts, "NO_VERSION", None)
                continue
            doc, start = target.xml(tv), None
            touched_versions.add(tv)

        # ---- translate across schema versions
        try:
            if src == "config":
                stype = tr.leaf_type(path, root_type)
                tpath, _ = tr.path(path, root_type)
            else:
                rtype = op.get("rtype")
                stype = tr.leaf_type(path[1:], rtype) if len(path) > 1 else rtype
                tpath = [("f", tr.ren_resource(path[0][1]))]
                if len(path) > 1:
                    sub, _ = tr.path(path[1:], rtype)
                    tpath += sub
            told, tnew = tr.value(old, stype), tr.value(new, stype)
        except AutoKeyClash:
            raise
        except SchemaError as e:
            r["detail"] = str(e)
            _conflict(r, conflicts, "SCHEMA", None)
            continue
        r["path"], r["old"], r["new"] = path_str(tpath), told, tnew
        r["tpath"], r["doc"] = tpath, doc
        if blocked:
            if src == "config":
                why_b = _blocked_reason(target.schema, root_type, tpath, blocked, tnew)
            else:
                rt = doc.resource_type(tpath[0][1]) or op.get("rtype")
                why_b = _blocked_reason(target.schema, rt, tpath[1:], blocked, tnew)
            if why_b:
                r["detail"] = why_b
                _conflict(r, conflicts, "SCHEMA", None)
                continue

        if op.get("rename"):
            try:
                _apply_rename(r, op, doc, tpath, told, tnew, tsrc, conflicts, resolutions)
            except ParentMissing:
                _conflict(r, conflicts, "PARENT_MISSING", None)
            continue

        # ---- precondition check
        try:
            why = check_lengths(doc, tpath, op.get("lens"))
            cur = doc.get(tpath)
        except ParentMissing:
            _conflict(r, conflicts, "PARENT_MISSING", None)
            continue
        except AutoKeyClash:
            raise
        except SchemaError as e:
            r["detail"] = str(e)
            _conflict(r, conflicts, "SCHEMA", None)
            continue
        r["cur"] = cur
        if why:
            r["detail"] = why
            key = conflict_key(tsrc, r["path"], told, tnew, cur)
            if key in resolutions:
                _resolve(r, doc, tpath, resolutions[key], op, cur)
            else:
                _conflict(r, conflicts, "STRUCTURAL", cur, key)
        elif same(cur, tnew):
            r["status"] = "already"
        elif same(cur, told):
            _set(doc, tpath, tnew, op)
            r["status"] = "applied"
        elif isinstance(told, list) and isinstance(tnew, list) and isinstance(cur, list) and \
                (merged := merge3(told, tnew, cur)[0]) is not None:
            # both changed the list, at different elements: both changes are kept
            _set(doc, tpath, merged, op)
            r["status"], r["final"], r["list_merged"] = "applied", merged, True
        elif told is None and type(cur) is type(tnew) and isinstance(tnew, (MsgV, KeyedV)) and \
                not _unit_elem(doc, tpath):
            # both sides added the same block: merge it field by field (base = empty)
            r["status"] = "expanded"
            _merge_added(r, op, doc, tpath, tnew, src, tsrc, results, conflicts, resolutions)
        else:
            kind = classify(told, tnew, cur)
            if _unit_elem(doc, tpath):
                nm = tpath[-1][1]
                r["detail"] = {"ADD_ADD": f"两边都新增了 {nm}，内容不同",
                               "DELETE_MODIFY": f"一边删除了 {nm}，另一边修改了它"}.get(
                    kind, f"两边都改了 {nm}") + "；按整个元素选择用哪一边"
            key = conflict_key(tsrc, r["path"], told, tnew, cur)
            res = resolutions.get(key)
            if res is not None:
                _resolve(r, doc, tpath, res, op, cur)
            else:
                _conflict(r, conflicts, kind, cur, key)

        # ---- propagation along the XML version chain
        if src != "config" and r.get("status") in ("applied", "already", "resolved") and \
                is_versioned(version_map.get(src.split(":", 1)[1], src.split(":", 1)[1])):
            tv = src.split(":", 1)[1]
            tv = version_map.get(tv, tv)
            for w in target_versions:
                if not is_versioned(w) or version_key(w) <= version_key(tv) or w in prof.frozen or w in mapped_cs_versions:
                    continue
                wdoc = target.xml(w)
                try:
                    wcur = wdoc.get(tpath)
                except AutoKeyClash:
                    raise
                except (ParentMissing, SchemaError):
                    continue
                if same(wcur, told) and not same(told, tnew):
                    s = {"version": w, "path": r["path"], "old": told, "new": tnew, "from": tv}
                    if propagate:
                        _set(wdoc, tpath, tnew, op)
                        s["status"] = "propagated"
                        touched_versions.add(w)
                    else:
                        s["status"] = "suggested"
                    suggestions.append(s)
                elif not same(wcur, tnew):
                    suggestions.append({"version": w, "path": r["path"], "old": told, "new": tnew, "from": tv,
                                        "cur": wcur, "status": "diverged"})
    return {"results": results, "conflicts": conflicts, "suggestions": suggestions,
            "touched_versions": sorted(touched_versions, key=version_key)}


def _unit_elem(doc, tpath):
    """tpath is an element of a name-keyed list (pe[PE8])"""
    if not tpath or tpath[-1][0] != "k":
        return False
    try:
        return is_unit_list(doc.get(tpath[:-1]))
    except (ParentMissing, SchemaError):
        return False


def _apply_rename(r, op, doc, tpath, told, tnew, tsrc, conflicts, resolutions):
    """the source renamed element A (tpath) to B, perhaps changing it too"""
    a_name, b_name = tpath[-1][1], op["rename"]
    lst = doc.get(tpath[:-1])
    if not isinstance(lst, KeyedV):
        raise ParentMissing()
    b_path = tpath[:-1] + [("k", b_name)]
    cur, at = lst.get(a_name), tpath
    if cur is not None:
        if same(cur, told):                      # untouched in the target: rename it there (same place)
            _set(doc, tpath, tnew, op)
            r.update(status="applied", path=path_str(b_path), renamed_from=path_str(tpath))
            return
        why = f"分支一把 {a_name} 改名为 {b_name}，分支二修改了 {a_name}"
    elif b_name in lst:
        cur, at = lst[b_name], b_path
        if same(cur, tnew):
            r.update(status="already", path=path_str(b_path))
            return
        why = f"两边都把 {a_name} 改名为 {b_name}，内容不同"
    else:
        # renamed in the target too? the target's new element at the place where A was
        bl = list(op.get("base_keys") or [])
        bk, tk = set(bl), list(lst.keys())
        common = bk & set(tk) & set(op.get("head_keys") or [])       # untouched on all sides
        gap = _gap(bl, bl.index(a_name), common) if a_name in bk else None
        hk = set(op.get("head_keys") or [])
        new_t = [k for k in tk if k not in bk and k not in hk]             # added / renamed by the target
        cands = [k for k in new_t if _gap(tk, tk.index(k), common) == gap]
        if len(cands) != 1:
            cands = [k for k in new_t
                     if same(_without_key(lst[k], lst.key_field), _without_key(told, lst.key_field))]
        if len(cands) == 1:
            cur, at = lst[cands[0]], tpath[:-1] + [("k", cands[0])]
            if same(cur, tnew):
                r.update(status="already", path=path_str(at))
                return
            why = f"分支一把 {a_name} 改名为 {b_name}，分支二把它改名为 {cands[0]}"
        else:
            why = f"分支一把 {a_name} 改名为 {b_name}，分支二删除了 {a_name}"
            at = b_path
    r["path"], r["cur"], r["detail"] = path_str(at), cur, why + "；按整个元素选择用哪一边"
    r["node_paths"] = {"base": path_str(tpath), "source": path_str(b_path)}     # its name in each node
    key = conflict_key(tsrc, r["path"], told, tnew, cur)
    res = resolutions.get(key)
    if res is None:
        _conflict(r, conflicts, classify(told, tnew, cur), cur, key)
        return
    _resolve(r, doc, at, res, op, cur)
    if r.get("choice") == "feature":
        r["vpath"] = path_str(b_path)
        if at != b_path:
            r["renamed_from"] = path_str(at)


def _merge_added(r, op, doc, tpath, tnew, src, tsrc, results, conflicts, resolutions):
    n = [0]

    def walk(path, new):
        cur = doc.get(path)
        if same(cur, new):
            st = "already"
        elif cur is None:
            _set(doc, path, new, op)
            st = "applied"
        elif type(cur) is type(new) and isinstance(new, (MsgV, KeyedV)):
            items = new.items()
            seg = "f" if isinstance(new, MsgV) else "k"
            for k, v in items:
                walk(path + [(seg, k)], v)
            return
        else:
            st = None
        n[0] += 1
        r2 = {"id": f"{op['id']}.{n[0]}", "src": src, "path": path_str(path), "old": None, "new": new, "cur": cur}
        if src != "config":
            r2["target_src"] = tsrc
        results.append(r2)
        if st:
            r2["status"] = st
            return
        key = conflict_key(tsrc, r2["path"], None, new, cur)
        if key in resolutions:
            _resolve(r2, doc, path, resolutions[key], op, cur)
        else:
            _conflict(r2, conflicts, "ADD_ADD", cur, key)

    walk(tpath, tnew)


def _set(doc, tpath, value, op):
    if hasattr(doc, "version"):
        doc.set(tpath, value, resource_type=op.get("rtype"))
    elif op.get("after") is not None and value is not None:
        doc.set(tpath, value, after=op["after"])
    else:
        doc.set(tpath, value)


def _conflict(r, conflicts, kind, cur, key=None):
    r["status"] = "conflict"
    r["kind"] = kind
    c = {"key": key or conflict_key(r.get("target_src", r["src"]), r["path"], r.get("old"), r.get("new"), cur),
         "kind": kind, "reason": KIND_TEXT.get(kind, kind), "src": r.get("target_src", r["src"]),
         "path": r["path"], "base": enc(r.get("old")), "feature": enc(r.get("new")), "target": enc(cur),
         "choice": None}
    if r.get("detail"):
        c["detail"] = r["detail"]
    if r.get("node_paths"):
        c["node_paths"] = r["node_paths"]
    conflicts.append(c)


def both_value(old, new, cur):
    """value keeping both sides' additions; None when that has no meaning (a scalar has one value)"""
    if isinstance(new, list) and isinstance(cur, list):
        o = old if isinstance(old, list) else []
        if not isinstance(old, list) and new[:len(o)] == o and cur[:len(o)] == o:
            return cur + [x for x in new[len(o):] if x not in cur[len(o):]]
        # element-wise: where both changed the same elements, the target's version, then the source's
        merged, n = merge3(o, new, cur, prefer="both")
        if merged is None or same(merged, cur) or same(merged, new):
            return None
        return merged
    return None


def _resolve(r, doc, tpath, res, op, cur):
    choice = res["choice"] if isinstance(res, dict) and "choice" in res else res
    if choice in ("feature", "target") and isinstance(r["old"], list) and isinstance(r["new"], list) \
            and isinstance(cur, list):
        # a list both sides changed: only the elements both changed take the chosen side, the other
        # changes of both sides are kept
        val = merge3(r["old"], r["new"], cur, prefer="a" if choice == "feature" else "b")[0]
        _set(doc, tpath, val, op)
        r["final"], r["status"], r["choice"] = val, "resolved", choice
        return
    if choice == "feature":
        _set(doc, tpath, r["new"], op)
        r["final"] = r["new"]
    elif choice == "target":
        r["final"] = cur
    elif choice == "both":
        val = both_value(r["old"], r["new"], cur)
        if val is None:
            raise ValueError(f"{r['path']} 无法“都保留”（同一个参数只能有一个值）")
        _set(doc, tpath, val, op)
        r["final"] = val
    elif isinstance(choice, dict) and "value" in choice:
        val = dec(choice["value"])
        _set(doc, tpath, val, op)
        r["final"] = val
    else:
        raise ValueError(f"无法识别的冲突决议: {choice!r}（应为 feature / target / {{value: ...}}）")
    r["status"] = "resolved"
    r["choice"] = choice if isinstance(choice, str) else "value"
