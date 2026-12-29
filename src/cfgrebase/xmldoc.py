"""Machine-constant XML (Constants.xml dialect) documents.

Dialect handled (as exported by the MC tool):
  <ROOT>
    <RESOURCE_NAME type="Constants.SomeMessage"> ...fields... </RESOURCE_NAME>
    <field type="double">1.00000000000000e+00</field>
    <enumField type="APP.XxxIdT" enumType="True" enumVal="NAME">3</enumField>
    <repeatedField type="..." index="0" arraySize="N"> ... </repeatedField>   (one element per item)
Edits are applied to the parsed tree in place; untouched parts keep their text.
"""
import re
import xml.etree.ElementTree as ET

from .model import MsgV, KeyedV, RawXml, UNSET, key_str, element_keys
from .schema import FLOAT_TYPES, INT_TYPES, SCALARS, SchemaError, AutoKeyClash
from .jsondoc import ParentMissing


def _kids(e, tag=None):
    return [c for c in e if isinstance(c.tag, str) and (tag is None or c.tag == tag)]


def _idx(e):
    try:
        return int(e.get("index"))
    except (TypeError, ValueError):
        return 0


class XmlDoc:
    def __init__(self, schema, path, version, float_format="%.14e", bool_format=("true", "false"),
                 ignore=()):
        self.schema, self.path, self.version = schema, path, version
        self.float_format, self.bool_format, self.ignore = float_format, bool_format, set(ignore)
        with open(path, encoding="utf-8", newline="") as fh:
            self.raw = fh.read()
        self.crlf = "\r\n" in self.raw
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        self.root = ET.fromstring(self.raw, parser=parser)
        m = re.search(r"<%s[\s>/]" % re.escape(self.root.tag), self.raw)
        self.prolog = self.raw[: m.start()] if m else ""
        end = self.raw.rfind("</%s>" % self.root.tag)
        self.epilog = self.raw[end + len(self.root.tag) + 3:] if end >= 0 else ""
        mi = re.match(r"\r?\n([ \t]+)", self.root.text or "")
        self.step = mi.group(1) if mi else "  "
        self.dirty = False
        self.warnings = []

    # ---------------- io
    def render(self):
        body = ET.tostring(self.root, encoding="unicode")
        if self.crlf:
            body = body.replace("\r\n", "\n").replace("\n", "\r\n")
        return self.prolog + body + self.epilog

    def roundtrip_ok(self):
        return self.render() == self.raw

    def save(self, path=None):
        with open(path or self.path, "w", encoding="utf-8", newline="") as fh:
            fh.write(self.render())

    # ---------------- canonical
    def resource_type(self, name):
        es = _kids(self.root, name)
        return es[0].get("type") if es else None

    def canonical(self):
        v = MsgV("$resources")
        for e in _kids(self.root):
            if e.tag in self.ignore:
                continue
            if e.tag in v:
                self.warnings.append(f"{self.version}: 资源 {e.tag} 重复出现，仅取第一个")
                continue
            v[e.tag] = self._resource(e)
        return v

    def _resource(self, e):
        t = e.get("type") or ""
        if self.schema.has_message(t):
            return self._msg(e, self.schema.message(t))
        if t in SCALARS:
            return self._scalar_text(e.text, t)
        if t and t.lstrip(".") in self.schema.enums:
            return e.get("enumVal") or (e.text or "").strip()
        self.warnings.append(f"{self.version}: 资源 {e.tag} 的类型 {t!r} 不在 schema 中，按整体比较")
        return RawXml(re.sub(r">\s+<", "><", ET.tostring(e, encoding="unicode").strip()))

    def _msg(self, e, msg):
        v = MsgV(msg.full_name)
        groups = {}
        for c in _kids(e):
            groups.setdefault(c.tag, []).append(c)
        for tag, els in groups.items():
            f = msg.by_name.get(tag)
            if f is None:
                raise SchemaError(f"{self.version}: {msg.full_name} 中没有字段 {tag}")
            v[f.name] = self._field(els, f)
        return v

    def _field(self, els, f):
        if f.repeated:
            els = sorted(els, key=_idx)
            if f.is_message:
                sub = self.schema.sub(f)
                items = [self._msg(x, sub) for x in els]
                kf = self.schema.key_field(f)
                if kf is None:
                    return items
                out = KeyedV(kf.name)
                if self.schema.key_tolerant(f, kf):
                    for k, it in zip(element_keys([it.get(kf.name) for it in items]), items):
                        out[k] = it
                    return out
                for it in items:
                    key = it.get(kf.name)
                    key = None if key is None else key_str(key)
                    if key is None or key in out:
                        if self.schema.key_is_guessed(f):
                            raise AutoKeyClash(f.full_name, key, self.schema.alt_key(f))
                        raise SchemaError(f"{self.version}: {f.full_name} 主键 {key} 缺失或重复（这是在高级设置“列表主键”里指定的，请确认）")
                    out[key] = it
                return out
            return [self._scalar(x, f) for x in els]
        if len(els) > 1:
            self.warnings.append(f"{self.version}: 非 repeated 字段 {f.full_name} 出现多次")
        if f.is_message:
            return self._msg(els[0], self.schema.sub(f))
        return self._scalar(els[0], f)

    def _scalar(self, e, f):
        if f.is_enum:
            return e.get("enumVal") or self.schema.enum_name(f, (e.text or "").strip())
        return self._scalar_text(e.text, f.type)

    def _scalar_text(self, text, t):
        s = (text or "").strip()
        if t in FLOAT_TYPES:
            return float(s)
        if t in INT_TYPES:
            return int(s, 0)
        if t == "bool":
            return s.lower() in ("true", "1")
        return s

    def _text(self, v, f_type):
        if f_type in FLOAT_TYPES:
            return self.float_format % v
        if f_type == "bool":
            return self.bool_format[0] if v else self.bool_format[1]
        return str(v)

    # ---------------- element factory
    def _make(self, tag, f, v, depth, msg_type=None):
        e = ET.Element(tag)
        if msg_type or (f is not None and f.is_message):
            mt = msg_type or f.type_name
            e.set("type", mt)
            msg = self.schema.message(mt)
            kids = []
            for g in sorted(msg.fields, key=lambda x: x.number):
                if g.name in v and v[g.name] is not None:
                    kids += self._make_field(g, v[g.name], depth + 1)
            self._indent_children(e, kids, depth)
        elif f.is_enum:
            e.set("type", f.type_name)
            e.set("enumType", "True")
            e.set("enumVal", v)
            e.text = str(self.schema.enum_number(f, v))
        else:
            e.set("type", f.type)
            e.text = self._text(v, f.type)
        return e

    def _make_field(self, f, v, depth):
        if f.repeated:
            items = list(v.values()) if isinstance(v, KeyedV) else list(v)
            out = []
            for i, it in enumerate(items):
                e = self._make(f.name, f, it, depth)
                e.set("index", str(i))
                e.set("arraySize", str(len(items)))
                out.append(e)
            return out
        return [self._make(f.name, f, v, depth)]

    def _indent_children(self, e, kids, depth):
        if not kids:
            return
        inner, outer = "\n" + self.step * (depth + 1), "\n" + self.step * depth
        e.text = inner
        for k in kids:
            e.append(k)
            k.tail = inner
        kids[-1].tail = outer

    # ---------------- whitespace-aware insert/remove
    def _insert(self, parent, pos, new, depth):
        """insert elements at child position pos (position counts all children incl. comments)."""
        inner, outer = "\n" + self.step * (depth + 1), "\n" + self.step * depth
        children = list(parent)
        if not children:
            parent.text = inner
        for n, e in enumerate(new):
            e.tail = inner
            parent.insert(pos + n, e)
        children = list(parent)
        if pos + len(new) == len(children):  # appended at the end
            if pos > 0:
                children[pos - 1].tail = inner
            children[-1].tail = outer

    def _remove(self, parent, e):
        children = list(parent)
        n = children.index(e)
        if n == len(children) - 1 and n > 0:
            children[n - 1].tail = e.tail
        parent.remove(e)
        if not list(parent):
            parent.text = None

    def _renumber(self, parent, tag):
        els = sorted(_kids(parent, tag), key=lambda x: list(parent).index(x))
        for i, e in enumerate(els):
            e.set("index", str(i))
            e.set("arraySize", str(len(els)))

    def _field_pos(self, parent, msg, f):
        pos = 0
        for n, c in enumerate(list(parent)):
            if isinstance(c.tag, str):
                g = msg.by_name.get(c.tag)
                if g is not None and g.number <= f.number:
                    pos = n + 1
        return pos

    # ---------------- locate / get / set
    def _locate(self, path):
        """-> dict(kind=..., ...) describing the slot addressed by path."""
        rname = path[0][1]
        res = _kids(self.root, rname)
        if len(path) == 1:
            return {"kind": "resource", "name": rname, "el": res[0] if res else None}
        if not res:
            raise ParentMissing()
        el = res[0]
        t = el.get("type")
        if not self.schema.has_message(t):
            raise SchemaError(f"{self.version}: 资源 {rname} 类型 {t} 未知，无法定位内部字段")
        msg, i, depth = self.schema.message(t), 1, 1
        while True:
            f = msg.field(path[i][1])
            els = sorted(_kids(el, f.name), key=_idx)
            if i == len(path) - 1:
                return {"kind": "field", "parent": el, "msg": msg, "f": f, "els": els, "depth": depth}
            if f.repeated:
                k2, sel = path[i + 1]
                hit = None
                if k2 == "k":
                    kf = self.schema.key_field(f)
                    for x in els:
                        ke = _kids(x, kf.name)
                        if ke and key_str(self._scalar(ke[0], kf)) == str(sel):
                            hit = x
                            break
                else:
                    hit = els[sel] if sel < len(els) else None
                if i + 1 == len(path) - 1:
                    return {"kind": "item", "parent": el, "msg": msg, "f": f, "el": hit,
                            "sel": sel, "depth": depth, "els": els}
                if hit is None:
                    raise ParentMissing()
                el, msg, i, depth = hit, self.schema.sub(f), i + 2, depth + 1
            else:
                if not els:
                    raise ParentMissing()
                if not f.is_message:
                    raise SchemaError(f"路径穿过了标量字段 {f.full_name}")
                el, msg, i, depth = els[0], self.schema.sub(f), i + 1, depth + 1

    def get(self, path):
        s = self._locate(path)
        if s["kind"] == "resource":
            return UNSET if s["el"] is None else self._resource(s["el"])
        if s["kind"] == "item":
            if s["el"] is None:
                return UNSET
            f = s["f"]
            return self._msg(s["el"], self.schema.sub(f)) if f.is_message else self._scalar(s["el"], f)
        return self._field(s["els"], s["f"]) if s["els"] else UNSET

    def set(self, path, value, resource_type=None):
        s = self._locate(path)
        self.dirty = True
        if s["kind"] == "resource":
            old = s["el"]
            if value is None:
                if old is not None:
                    self._remove(self.root, old)
                return
            if isinstance(value, RawXml):
                new = ET.fromstring(value)
            elif isinstance(value, MsgV):
                new = self._make(s["name"], None, value, 1, msg_type=value.type or resource_type)
            else:
                raise SchemaError(f"无法新建标量资源 {s['name']}（请在导出工具中处理）")
            if old is not None:
                pos = list(self.root).index(old)
                new.tail = old.tail
                self.root.remove(old)
                self.root.insert(pos, new)
            else:
                self._insert(self.root, len(list(self.root)), [new], 0)
            return

        f, parent, depth = s["f"], s["parent"], s["depth"]
        if s["kind"] == "item":
            old = s["el"]
            if value is None:
                if old is not None:
                    self._remove(parent, old)
                    self._renumber(parent, f.name)
                return
            if old is not None and not f.is_message:          # positional scalar: edit text only
                m = re.match(r"(\s*)(.*?)(\s*)$", old.text or "", re.S)
                if f.is_enum:
                    old.set("enumVal", value)
                    old.text = m.group(1) + str(self.schema.enum_number(f, value)) + m.group(3)
                else:
                    old.text = m.group(1) + self._text(value, f.type) + m.group(3)
                return
            new = self._make(f.name, f, value, depth + 1)
            if old is not None:
                pos = list(parent).index(old)
                new.tail = old.tail
                new.set("index", old.get("index", "0"))
                new.set("arraySize", old.get("arraySize", "1"))
                parent.remove(old)
                parent.insert(pos, new)
            else:
                if isinstance(s["sel"], int):
                    raise ParentMissing()
                sib = s["els"]
                pos = list(parent).index(sib[-1]) + 1 if sib else self._field_pos(parent, s["msg"], f)
                self._insert(parent, pos, [new], depth)
                self._renumber(parent, f.name)
            return

        # whole field
        olds = s["els"]
        if (not f.repeated and not f.is_message and len(olds) == 1 and value is not None):
            e = olds[0]                                           # scalar: edit text only
            m = re.match(r"(\s*)(.*?)(\s*)$", e.text or "", re.S)
            if f.is_enum:
                e.set("enumVal", value)
                e.text = m.group(1) + str(self.schema.enum_number(f, value)) + m.group(3)
            else:
                e.text = m.group(1) + self._text(value, f.type) + m.group(3)
            return
        pos = list(parent).index(olds[0]) if olds else self._field_pos(parent, s["msg"], f)
        for e in olds:
            self._remove(parent, e)
        if value is None:
            return
        self._insert(parent, pos, self._make_field(f, value, depth + 1), depth)
