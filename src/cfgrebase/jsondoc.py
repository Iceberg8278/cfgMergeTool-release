"""Config (JSON) documents: canonical view + in-place edits that keep untouched text as-is."""
import json
import os
import re

from .model import MsgV, KeyedV, UNSET, key_str, element_keys, is_named_key
from .schema import FLOAT_TYPES, INT_TYPES, SchemaError, AutoKeyClash


class Num(float):
    """float that remembers its original token text."""
    def __new__(cls, text):
        o = float.__new__(cls, float(text))
        o.text = text
        return o


class IntT(int):
    def __new__(cls, text):
        o = int.__new__(cls, int(text))
        o.text = text
        return o


class ParentMissing(Exception):
    pass


def _loads(text):
    return json.loads(text, parse_float=Num, parse_int=IntT)


class Style:
    """layout details taken from the original file, so rewritten parts look like the rest of it"""

    def __init__(self, raw=""):
        m = re.search(r'"\s*(:\s*)', raw)
        self.colon = m.group(1).replace("\r", "").replace("\n", "") if m else ": "
        # arrays of plain values written on one line: [1, 2, 3]
        self.inline = bool(re.search(r'\[[ \t]*[-\d"tfn][^\n\[\]{}]*\]', raw))
        m = re.search(r'\[[ \t]*[^\s\]][^\n\]]*?,( *)\S', raw)
        self.item_sep = "," + (m.group(1) if m else " ")
        self.tab = "\t" if re.search(r"\n\t+\S", raw) else " "


_PLAIN = (str, int, float, bool, type(None))


def _dump(v, indent, level=0, style=None):
    st = style or Style()
    unit = st.tab * (1 if st.tab == "\t" else indent)
    pad, pad1 = unit * level, unit * (level + 1)
    if isinstance(v, dict):
        if not v:
            return "{}"
        items = [f'{pad1}{json.dumps(k, ensure_ascii=False)}{st.colon}{_dump(x, indent, level + 1, st)}'
                 for k, x in v.items()]
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(v, list):
        if not v:
            return "[]"
        if st.inline and all(isinstance(x, _PLAIN) for x in v):
            return "[" + st.item_sep.join(_dump(x, indent, level + 1, st) for x in v) + "]"
        return "[\n" + ",\n".join(pad1 + _dump(x, indent, level + 1, st) for x in v) + "\n" + pad + "]"
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (Num, IntT)):
        return v.text
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, int):
        return str(v)
    return json.dumps(v, ensure_ascii=False)


class JsonFile:
    def __init__(self, path, rel):
        self.path, self.rel = path, rel
        with open(path, encoding="utf-8", newline="") as fh:
            self.raw = fh.read()
        self.bom = self.raw.startswith("\ufeff")
        if self.bom:
            self.raw = self.raw[1:]
        self.crlf = "\r\n" in self.raw
        self.obj = _loads(self.raw)
        m = re.search(r"\n( +)\S", self.raw)
        self.indent = len(m.group(1)) if m else 2
        self.dirty = False

    def render(self):
        out = _dump(self.obj, self.indent, 0, Style(self.raw)) + ("\n" if self.raw.endswith("\n") else "")
        return out.replace("\n", "\r\n") if self.crlf else out

    def roundtrip_ok(self):
        return self.render() == self.raw

    def save(self, path=None):
        with open(path or self.path, "w", encoding="utf-8-sig" if self.bom else "utf-8", newline="") as fh:
            fh.write(self.render())


class ConfigDoc:
    """All *.config files of one snapshot, seen as one root message (each file holds some top-level fields)."""

    def __init__(self, schema, root_type, files, file_roots=None):
        self.schema, self.root = schema, schema.message(root_type)
        self.files = files                       # list[JsonFile]
        self.owner = {}                          # top-level field name -> JsonFile
        # multi-root mode: every file is one field of the synthetic root ("$Configs"), typed by the file's own
        # message. Paths start with the file's field name: <file>.settings.timeout
        self.multi = file_roots is not None
        if self.multi:
            self.file_roots = {}                 # field name -> (JsonFile, Message)
            by_rel = {jf.rel: jf for jf in files}
            for name, (rel, t) in file_roots.items():
                jf = by_rel.get(rel)
                if jf is not None:
                    self.file_roots[name] = (jf, schema.message(t))
                    self.owner[name] = jf
            return
        for jf in files:
            for k in jf.obj:
                f = self.root.by_json.get(k) or self.root.by_name.get(k) or self.root.by_lower.get(k.lower())
                if f is None:
                    raise SchemaError(f"{jf.rel}: 顶层字段 {k} 不属于 {self.root.full_name}")
                if f.name in self.owner:
                    raise SchemaError(f"顶层字段 {k} 同时出现在 {self.owner[f.name].rel} 和 {jf.rel}")
                self.owner[f.name] = jf

    @classmethod
    def load(cls, schema, root_type, base_dir, rels, file_roots=None):
        return cls(schema, root_type, [JsonFile(os.path.join(base_dir, r), r) for r in rels], file_roots)

    # ---------------- canonical
    def canonical(self):
        v = MsgV(self.root.full_name)
        if self.multi:
            for name, (jf, msg) in self.file_roots.items():
                v[name] = self._msg(jf.obj, msg)
            return v
        for jf in self.files:
            v.update(self._msg(jf.obj, self.root))
        return v

    def _msg(self, obj, msg):
        v = MsgV(msg.full_name)
        for k, x in obj.items():
            f = msg.by_json.get(k) or msg.by_name.get(k) or msg.by_lower.get(k.lower())
            if f is None:
                raise SchemaError(f"{msg.full_name} 中没有 JSON 字段 {k}")
            v[f.name] = self._field(x, f)
        return v

    def _field(self, x, f):
        if f.is_map:
            if not isinstance(x, dict):
                raise SchemaError(f"{f.full_name} 是 map，应写成 JSON 对象")
            vf = f.map_entry.by_number[2]
            return KeyedV("@map", {key_str(k): self._field(v, vf) for k, v in x.items()})
        if f.repeated:
            if f.is_message:
                sub, kf = self.schema.sub(f), self.schema.key_field(f)
                items = [self._msg(i, sub) for i in x]
                if kf is None:
                    return items
                out = KeyedV(kf.name)
                if self.schema.key_tolerant(f, kf):
                    for k, it in zip(element_keys([it.get(kf.name) for it in items]), items):
                        out[k] = it
                    return out
                for it in items:
                    key = it.get(kf.name)
                    if key is None:
                        if self.schema.key_is_guessed(f):
                            raise AutoKeyClash(f.full_name, "（缺失）", self.schema.alt_key(f))
                        raise SchemaError(f"{f.full_name} 的元素缺少主键 {kf.json_name}")
                    key = key_str(key)
                    if key in out:
                        if self.schema.key_is_guessed(f):
                            raise AutoKeyClash(f.full_name, key, self.schema.alt_key(f))
                        raise SchemaError(f"{f.full_name} 中主键 {key} 重复（这是在高级设置“列表主键”里指定的，请确认）")
                    out[key] = it
                return out
            return [self._scalar(i, f) for i in x]
        if f.is_message:
            return self._msg(x, self.schema.sub(f))
        return self._scalar(x, f)

    def _scalar(self, x, f):
        if f.is_enum:
            return self.schema.enum_name(f, x)
        if f.type in FLOAT_TYPES:
            return float(x)
        if f.type in INT_TYPES:
            return int(x)
        if f.type == "bool":
            return bool(x)
        return str(x)

    # ---------------- canonical -> json
    def to_json(self, v, f):
        if f.is_map:
            vf = f.map_entry.by_number[2]
            return {str(k): self.to_json(x, vf) for k, x in v.items()}
        if f.repeated:
            sub = self.schema.sub(f) if f.is_message else None
            items = list(v.values()) if isinstance(v, KeyedV) else v
            return [self._msg_json(i, sub) if sub else self._scalar_json(i, f) for i in items]
        if f.is_message:
            return self._msg_json(v, self.schema.sub(f))
        return self._scalar_json(v, f)

    def _uses_names(self):
        """True when the config files write the proto field names (RS_A_B) rather than the JSON names (RSAB):
        decided by the first key that is spelt differently in the two"""
        hit = self.__dict__.get("_names")
        if hit is not None:
            return hit

        def walk(obj, msg, depth=0):
            if not isinstance(obj, dict) or msg is None or depth > 6:
                return None
            for k, x in obj.items():
                f = msg.by_name.get(k)
                if f is not None and f.json_name != f.name:
                    return True
                g = msg.by_json.get(k)
                if g is not None and g.json_name != g.name:
                    return False
            for k, x in obj.items():
                f = msg.by_name.get(k) or msg.by_json.get(k)
                if f is None or not f.is_message or f.is_map:
                    continue
                try:
                    sub = self.schema.sub(f)
                except SchemaError:
                    continue
                for y in (x if isinstance(x, list) else [x]):
                    r = walk(y, sub, depth + 1)
                    if r is not None:
                        return r
            return None
        res = None
        pairs = list(self.file_roots.values()) if self.multi else [(jf, self.root) for jf in self.files]
        for jf, m in pairs:
            res = walk(jf.obj, m)
            if res is not None:
                break
        self._names = bool(res)
        return self._names

    def _new_key(self, obj, msg, f):
        """spelling of a key the object does not have yet: like its other keys, else like the rest of the files"""
        for k in obj if isinstance(obj, dict) else ():
            g = msg.by_name.get(k)
            if g is not None and g.json_name != g.name:
                return f.name
            g = msg.by_json.get(k)
            if g is not None and g.json_name != g.name:
                return f.json_name
        return f.name if self._uses_names() else f.json_name

    def _msg_json(self, v, msg):
        out = {}
        for f in sorted(msg.fields, key=lambda x: x.number):
            if f.name in v and v[f.name] is not None:
                out[self._new_key(out, msg, f) if f.json_name != f.name else f.name] = self.to_json(v[f.name], f)
        return out

    def _scalar_json(self, v, f):
        if f.type in FLOAT_TYPES:
            return float(v)
        if f.type in INT_TYPES:
            return int(v)
        return v

    # ---------------- locate / get / set
    def _locate(self, path):
        """-> (container, slot, field, item_sel, msg_of_container)
        container is a dict (slot = json key) or a list (slot = index or None if absent)."""
        if not path or path[0][0] != "f":
            raise SchemaError(f"非法路径 {path}")
        if self.multi:
            hit = self.file_roots.get(path[0][1])
            if hit is None:
                raise ParentMissing()
            if len(path) == 1:
                raise SchemaError(f"{path[0][1]}：整个 config 文件的新增/删除按文件处理")
            jf, msg = hit
            obj, i = jf.obj, 1
        else:
            top = self.root.field(path[0][1])
            jf = self.owner.get(top.name)
            if jf is None:
                jf = self.files[0]
                self.owner[top.name] = jf
            obj, msg, i = jf.obj, self.root, 0
        while True:
            kind, name = path[i]
            f = msg.field(name)
            jkey = f.json_name if f.json_name in obj or f.name not in obj else f.name
            if jkey not in obj:                  # written in another case in this file: keep the file's spelling
                jkey = next((k for k in obj if k.lower() in (f.name.lower(), f.json_name.lower())), None)
                if jkey is None:                 # a new key: spelt like the keys around it
                    jkey = self._new_key(obj, msg, f) if f.json_name != f.name else f.name
            if i == len(path) - 1:
                return obj, jkey, f, None, jf
            if jkey not in obj:
                raise ParentMissing()
            val = obj[jkey]
            if f.is_map:
                k2, sel = path[i + 1]
                vf = f.map_entry.by_number[2]
                if not isinstance(val, dict) or k2 != "k":
                    raise SchemaError(f"{f.full_name} 是 map，路径应为 {f.name}[键]")
                if i + 1 == len(path) - 1:
                    return val, str(sel), vf, ("map", sel), jf
                if str(sel) not in val or not vf.is_message:
                    raise ParentMissing()
                obj, msg, i = val[str(sel)], self.schema.sub(vf), i + 2
                continue
            if f.repeated:
                k2, sel = path[i + 1]
                idx = None
                if k2 == "k":
                    kf = self.schema.key_field(f)
                    idx = self._key_index(val, kf).get(str(sel))
                    if idx is None or (not is_named_key(kf.name) and not self._key_is(val[idx], kf, sel)):
                        idx = self._key_index(val, kf, fresh=True).get(str(sel))
                elif sel < len(val):
                    idx = sel
                if i + 1 == len(path) - 1:
                    return val, idx, f, sel, jf
                if idx is None:
                    raise ParentMissing()
                obj, msg, i = val[idx], self.schema.sub(f), i + 2
            else:
                if not f.is_message:
                    raise SchemaError(f"路径穿过了标量字段 {f.full_name}")
                obj, msg, i = val, self.schema.sub(f), i + 1

    def _key_is(self, it, kf, sel):
        raw = it.get(kf.json_name, it.get(kf.name)) if isinstance(it, dict) else None
        return raw is not None and key_str(self._scalar(raw, kf)) == str(sel)

    def _key_index(self, val, kf, fresh=False):
        """key -> position in a keyed list; kept while the list is unchanged (a big list is looked up for every
        change in it)"""
        cache = self.__dict__.setdefault("_kidx", {})
        hit = None if fresh else cache.get(id(val))
        if hit is not None and hit[0] is val and hit[1] == len(val):
            return hit[2]
        out, raws = {}, []
        for n, it in enumerate(val):
            raw = it.get(kf.json_name, it.get(kf.name)) if isinstance(it, dict) else None
            raws.append(None if raw is None else key_str(self._scalar(raw, kf)))
        if is_named_key(kf.name):
            out = {k: n for n, k in enumerate(element_keys(raws))}
        else:
            for n, k in enumerate(raws):
                if k is not None:
                    out.setdefault(k, n)
        cache[id(val)] = (val, len(val), out)
        return out

    def get(self, path):
        cont, slot, f, sel, _ = self._locate(path)
        if isinstance(sel, tuple):           # map entry: cont is the JSON object, f the value field
            return self._field(cont[slot], f) if slot in cont else UNSET
        if sel is not None:  # an element of a repeated field
            if slot is None:
                return UNSET
            x = cont[slot]
            return self._msg(x, self.schema.sub(f)) if f.is_message else self._scalar(x, f)
        if slot not in cont:
            return UNSET
        return self._field(cont[slot], f)

    def set(self, path, value, after=None):
        """after: for a new element of a keyed list, the keys of the elements before it (nearest first)"""
        cont, slot, f, sel, jf = self._locate(path)
        jf.dirty = True
        if isinstance(cont, list):                     # the list itself changes: its key index is redone
            self.__dict__.get("_kidx", {}).pop(id(cont), None)
        if isinstance(sel, tuple):
            if value is None:
                cont.pop(slot, None)
            else:
                cont[slot] = self.to_json(value, f)
            return
        if sel is not None:
            if value is None:
                if slot is not None:
                    del cont[slot]
                return
            jv = self._msg_json(value, self.schema.sub(f)) if f.is_message else self._scalar_json(value, f)
            if slot is None:
                if isinstance(sel, int):
                    raise ParentMissing()
                pos = len(cont)
                if after is not None and f.is_message:
                    kf = self.schema.key_field(f)
                    idx = self._key_index(cont, kf, fresh=True) if kf is not None else {}
                    pos = next((idx[k] + 1 for k in after if k in idx), 0 if not after else len(cont))
                    if after and not any(k in idx for k in after):
                        pos = len(cont)
                self.__dict__.get("_kidx", {}).pop(id(cont), None)
                cont.insert(pos, jv)
            else:
                cont[slot] = jv
            return
        if value is None:
            cont.pop(slot, None)
            return
        jv = self.to_json(value, f)
        if slot in cont:
            cont[slot] = jv
            return
        # insert respecting field-number order
        owner = f.owner
        items = list(cont.items())
        pos = 0
        for n, (k, _) in enumerate(items):
            g = owner.by_json.get(k) or owner.by_name.get(k)
            if g is not None and g.number < f.number:
                pos = n + 1
        items.insert(pos, (slot, jv))
        cont.clear()
        cont.update(items)
