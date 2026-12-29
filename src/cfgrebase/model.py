"""Canonical in-memory model shared by config(JSON) and XML.

  MsgV    message:            dict field_name -> value  (absent key == field not set)
  KeyedV  repeated message with an identity key: dict key(enum name) -> MsgV  (order-insensitive)
  list    repeated scalar / repeated message without key (positional)
  scalar  float / int / bool / str ; enums are their *name* (str)
  None    UNSET (field not present)

Paths are lists of segments: ('f', field) | ('k', key) | ('i', index)
  string form:  axisParams[AX_X].modeParams[CM_POS].limit.upper
                RS_AX_X_FILTER.modes[CM_POS].params.num[1]
"""
import copy
import json
import math
import re

UNSET = None


class MsgV(dict):
    def __init__(self, type_name, *a, **k):
        super().__init__(*a, **k)
        self.type = type_name

    def __deepcopy__(self, memo):
        return MsgV(self.type, {k: copy.deepcopy(v, memo) for k, v in self.items()})


class KeyedV(dict):
    def __init__(self, key_field, *a, **k):
        super().__init__(*a, **k)
        self.key_field = key_field

    def __deepcopy__(self, memo):
        return KeyedV(self.key_field, {k: copy.deepcopy(v, memo) for k, v in self.items()})


def is_named_key(name):
    """lists keyed by an element-name field (items => itemName): each element is one unit (a change anywhere in it
    is a change of the element; both sides changing one element is one conflict, decided per element)"""
    return str(name or "").lower().endswith("remark")


def is_unit_list(v):
    return isinstance(v, KeyedV) and is_named_key(v.key_field)


def element_keys(raw):
    """identity of each element of a name-keyed list: its name; the elements without a name are "#1", "#2" ..., a
    repeated name gets "#2", "#3" ... (such lists are never aligned by position as a whole)"""
    out, seen, nameless = [], {}, 0
    for k in raw:
        if k is None or k == "":
            nameless += 1
            out.append(f"#{nameless}")
            continue
        k = str(k)
        seen[k] = seen.get(k, 0) + 1
        out.append(k if seen[k] == 1 else f"{k}#{seen[k]}")
    return out


class RawXml(str):
    """Opaque XML fragment for resources whose type is unknown to the schema."""


# ------------------------------------------------------------------ paths
_SEG = re.compile(r'([A-Za-z_][\w]*)|\["((?:[^"\\]|\\.)*)"\]|\[([^\]]+)\]')
_PLAIN_KEY = re.compile(r"[A-Za-z_][\w.]*\Z")


def parse_path(s):
    """keyed segments whose key is not a plain name are quoted: channels["3"] (an index is channels[3])"""
    out = []
    for m in _SEG.finditer(s or ""):
        if m.group(1):
            out.append(("f", m.group(1)))
        elif m.group(2) is not None:
            out.append(("k", re.sub(r"\\(.)", r"\1", m.group(2))))
        else:
            v = m.group(3)
            out.append(("i", int(v)) if v.isdigit() else ("k", v))
    return out


def path_str(path):
    s = ""
    for kind, v in path:
        if kind == "f":
            s += ("." if s else "") + v
        elif kind == "k" and not _PLAIN_KEY.match(str(v)):
            s += '["' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"]'
        else:
            s += f"[{v}]"
    return s


def key_str(v):
    """identity keys (keyed lists and maps) are always strings: int ids, bool and string map keys alike"""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def is_prefix(a, b):
    """path string a is a prefix (ancestor-or-self) of path string b."""
    return b == a or b.startswith(a + ".") or b.startswith(a + "[")


def ancestors(p):
    """p itself and every path string that is_prefix() of it: looking these up in a set / dict replaces testing
    is_prefix() against each of its members"""
    return [p] + [p[:i] for i, ch in enumerate(p) if ch in ".["]


# ------------------------------------------------------------------ equality / diff
def same(a, b):
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if type(a) in (bool,) or type(b) in (bool,):
        return type(a) is type(b) and a == b
    return a == b


def diff(a, b, path, out):
    """Minimal list of (path, old, new) turning a into b. Paths never overlap."""
    if same(a, b):
        return
    if isinstance(a, MsgV) and isinstance(b, MsgV):
        for k in list(a) + [k for k in b if k not in a]:
            diff(a.get(k), b.get(k), path + [("f", k)], out)
    elif isinstance(a, KeyedV) and isinstance(b, KeyedV):
        for k in list(a) + [k for k in b if k not in a]:
            diff(a.get(k), b.get(k), path + [("k", k)], out)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i in range(len(a)):
            diff(a[i], b[i], path + [("i", i)], out)
    else:
        out.append((path, a, b))


class _Clash(Exception):
    pass


def _ckey(x):
    return json.dumps(enc(x), sort_keys=True, ensure_ascii=False, default=str)


def merge3(o, a, b, prefer=None, where=None):
    """three-way merge of one value: base o, side a, side b. Changes on different parts are combined.
    Where both changed the same part differently: prefer = "a" / "b" takes that side, "both" keeps both
    (lists: b's elements, then a's); None raises _Clash. -> (merged, number of places both changed)"""
    n = [0]

    def m(o, a, b, p=""):
        if same(a, b):
            return a
        if same(o, a):
            return b
        if same(o, b):
            return a
        if isinstance(a, MsgV) and isinstance(b, MsgV) and (o is None or isinstance(o, MsgV)):
            o2 = o or MsgV(a.type)
            out = MsgV(b.type)
            for k in list(b) + [k for k in a if k not in b]:
                v = m(o2.get(k), a.get(k), b.get(k), f"{p}.{k}" if p else k)
                if v is not None:
                    out[k] = v
            return out
        if isinstance(a, KeyedV) and isinstance(b, KeyedV) and (o is None or isinstance(o, KeyedV)):
            o2 = o if o is not None else KeyedV(a.key_field)
            out = KeyedV(b.key_field)
            for k in list(b) + [k for k in a if k not in b]:
                v = m(o2.get(k), a.get(k), b.get(k), f"{p}[{k}]")
                if v is not None:
                    out[k] = v
            return out
        if isinstance(a, list) and isinstance(b, list) and (o is None or isinstance(o, list)):
            return ml(o or [], a, b, p)
        n[0] += 1
        if where is not None:
            where.append(p or "（整个值）")
        if prefer == "a":
            return a
        if prefer in ("b", "both"):
            return b
        raise _Clash()

    def hunks(o, x):
        import difflib
        sm = difflib.SequenceMatcher(None, [_ckey(v) for v in o], [_ckey(v) for v in x], autojunk=False)
        return [(i1, i2, x[j1:j2]) for op, i1, i2, j1, j2 in sm.get_opcodes() if op != "equal"]

    def ml(o, a, b, p=""):
        ha, hb = hunks(o, a), hunks(o, b)
        out, pos = [], 0
        ia = ib = 0
        while ia < len(ha) or ib < len(hb):
            # the next group of overlapping changes: ranges that share base elements, or two insertions at the
            # same place (an insertion right before / after the other side's change does not overlap it)
            def over(h, s, e):
                i1, i2 = h[0], h[1]
                if i1 == i2 and s == e:
                    return i1 == s
                if i1 == i2:
                    return s < i1 < e
                if s == e:
                    return i1 < s < i2
                return i1 < e and i2 > s
            heads = ([("a", ha[ia])] if ia < len(ha) else []) + ([("b", hb[ib])] if ib < len(hb) else [])
            who, first = min(heads, key=lambda t: (t[1][0], t[1][1]))
            ga, gb = ([first], []) if who == "a" else ([], [first])
            if who == "a":
                ia += 1
            else:
                ib += 1
            start, end = first[0], first[1]
            grew = True
            while grew:
                grew = False
                while ia < len(ha) and over(ha[ia], start, end):
                    ga.append(ha[ia]); end = max(end, ha[ia][1]); ia += 1; grew = True
                while ib < len(hb) and over(hb[ib], start, end):
                    gb.append(hb[ib]); end = max(end, hb[ib][1]); ib += 1; grew = True
            out += o[pos:start]
            pos = end

            def side(g):            # the group's range as that side has it
                r, p = [], start
                for i1, i2, rep in g:
                    r += o[p:i1] + list(rep)
                    p = i2
                return r + o[p:end]
            if not gb:
                out += side(ga)
            elif not ga:
                out += side(gb)
            else:
                sa, sb = side(ga), side(gb)
                if [_ckey(v) for v in sa] == [_ckey(v) for v in sb]:
                    out += sa
                elif len(sa) == len(sb) == end - start and end > start:
                    out += [m(o[start + k], sa[k], sb[k], f"{p}[{start + k}]") for k in range(end - start)]   # same elements edited
                else:
                    n[0] += 1
                    if where is not None:
                        where.append(f"{p}[{start}]" if end - start <= 1 else f"{p}[{start}–{end - 1}]")
                    if prefer == "a":
                        out += sa
                    elif prefer == "b":
                        out += sb
                    elif prefer == "both":
                        kb = {_ckey(v) for v in sb}
                        out += sb + [v for v in sa if _ckey(v) not in kb]
                    else:
                        raise _Clash()
        return out + o[pos:]

    try:
        return m(o, a, b), n[0]
    except _Clash:
        return None, None


def navigate(tree, path):
    """Return value at path in a canonical tree, or None."""
    cur = tree
    for kind, v in path:
        if cur is None:
            return None
        if kind == "f":
            cur = cur.get(v) if isinstance(cur, dict) else None
        elif kind == "k":
            cur = cur.get(v) if isinstance(cur, KeyedV) else None
        else:
            cur = cur[v] if isinstance(cur, list) and v < len(cur) else None
    return cur


def flatten(v, prefix="", out=None):
    out = {} if out is None else out
    if isinstance(v, (MsgV, KeyedV)):
        sep = "." if isinstance(v, MsgV) else ""
        if not v:
            out[prefix] = "{}"
        for k, x in v.items():
            key = (prefix + sep + k if prefix else k) if isinstance(v, MsgV) else f"{prefix}[{k}]"
            flatten(x, key, out)
    elif isinstance(v, list):
        if not v:
            out[prefix] = "[]"
        for i, x in enumerate(v):
            flatten(x, f"{prefix}[{i}]", out)
    else:
        out[prefix] = v
    return out


def fmt(v, limit=90):
    if v is None:
        return "<未设置>"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, RawXml):
        return "<xml>" + re.sub(r"\s+", " ", v)[: limit - 5]
    if isinstance(v, (MsgV, KeyedV)):
        n = len(flatten(v))
        return f"{{… {n} 个参数}}"
    if isinstance(v, list):
        s = "[" + ", ".join(fmt(x) for x in v) + "]"
        return s if len(s) <= limit else s[: limit - 4] + " …]"
    return str(v)


def pretty(v, ind=0):
    """the full value, written out like the config file (nothing summarized): messages field by field,
    lists element by element; lists of plain values stay on one line"""
    pad, sub = " " * ind, " " * (ind + 2)
    if v is None:
        return "<未设置>"
    if isinstance(v, RawXml):
        return str(v)
    if isinstance(v, KeyedV) and v.key_field == "@map":
        if not v:
            return "{}"
        return "{\n" + ",\n".join(f'{sub}"{k}": {pretty(x, ind + 2)}' for k, x in v.items()) + f"\n{pad}}}"
    if isinstance(v, MsgV):
        if not v:
            return "{}"
        return "{\n" + ",\n".join(f'{sub}"{k}": {pretty(x, ind + 2)}' for k, x in v.items()) + f"\n{pad}}}"
    if isinstance(v, (KeyedV, list)):
        xs = list(v.values()) if isinstance(v, KeyedV) else v
        if not xs:
            return "[]"
        if all(not isinstance(x, (MsgV, KeyedV, list)) for x in xs):
            return "[" + ", ".join(pretty(x) for x in xs) + "]"
        return "[\n" + ",\n".join(sub + pretty(x, ind + 2) for x in xs) + f"\n{pad}]"
    if isinstance(v, str) and not isinstance(v, RawXml):
        return json.dumps(v, ensure_ascii=False)
    return fmt(v)


# ------------------------------------------------------------------ JSON encoding for change sets
def enc(v):
    if isinstance(v, MsgV):
        d = {"@type": v.type}
        d.update({k: enc(x) for k, x in v.items()})
        return d
    if isinstance(v, KeyedV):
        return {"@keyed": v.key_field, "@items": [[k, enc(x)] for k, x in v.items()]}
    if isinstance(v, RawXml):
        return {"@rawxml": str(v)}
    if isinstance(v, list):
        return [enc(x) for x in v]
    if isinstance(v, float):
        return float(v)
    if isinstance(v, int) and not isinstance(v, bool):
        return int(v)
    return v


def dec(o):
    if isinstance(o, dict):
        if "@rawxml" in o:
            return RawXml(o["@rawxml"])
        if "@keyed" in o:
            return KeyedV(o["@keyed"], {k: dec(x) for k, x in o["@items"]})
        return MsgV(o.get("@type"), {k: dec(x) for k, x in o.items() if k != "@type"})
    if isinstance(o, list):
        return [dec(x) for x in o]
    return o
