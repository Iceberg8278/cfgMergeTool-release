"""Resource-name resolver and the *effective* tree (= what the runtime ends up with).

Runtime rule (confirmed): config is the skeleton; each XML resource is matched by name to a
position in that skeleton and filled in; when both have a value, the XML value wins.

resources.rules in the profile describe the name -> position mapping, e.g.
    - {pattern: "RS_{AX}_{CM}_{FIELD}", path: "axisParams[{AX}].ctrlModeParams[{CM}].{FIELD}"}
    - {pattern: "RS_{AX}_{FIELD}",      path: "axisParams[{AX}].{FIELD}"}
placeholders map to an enum (any value name of that enum matches); {FIELD} matches the
UPPER_SNAKE form of any message-typed field of the message at that position.
"""
import copy
import re

from .model import MsgV, KeyedV, parse_path, path_str, flatten, ancestors


def upper_snake(name):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).upper()


class Resolver:
    def __init__(self, schema, root_type, cfg, enum_renames=None):
        self.schema, self.root = schema, schema.message(root_type)
        self.rules = []
        ph = cfg.get("placeholders", {}) or {}
        for r in cfg.get("rules", []) or []:
            self.rules.append(self._compile(r["pattern"], r["path"], ph))

    def _container_msg(self, tmpl_segments):
        msg = self.root
        for kind, v in tmpl_segments:
            if kind != "f":
                continue
            f = msg.field(v)
            msg = self.schema.sub(f)
        return msg

    def _compile(self, pattern, path_tmpl, placeholders):
        names = re.findall(r"\{(\w+)\}", pattern)
        rx = re.escape(pattern)
        field_map = {}
        for n in dict.fromkeys(names):
            if n == "FIELD":
                before = path_tmpl.split("{FIELD}")[0].rstrip(".")
                segs = parse_path(re.sub(r"\[\{\w+\}\]", "[X]", before))
                msg = self._container_msg(segs)
                field_map = {upper_snake(f.name): f.name for f in msg.fields}
                alts = sorted(field_map, key=len, reverse=True)
            else:
                enum = self.schema.enums.get(placeholders.get(n, ""))
                if enum is None:
                    raise ValueError(f"占位符 {{{n}}} 未在 resources.placeholders 中定义为枚举")
                alts = sorted(enum.by_name, key=len, reverse=True)
            grp = "(?P<%s>%s)" % (n, "|".join(re.escape(a) for a in alts) or "(?!)")
            rx = rx.replace(re.escape("{%s}" % n), grp, 1)
        return re.compile(rx + r"\Z"), path_tmpl, field_map

    def resolve(self, name):
        for rx, tmpl, fmap in self.rules:
            m = rx.match(name)
            if not m:
                continue
            path = tmpl
            for k, v in m.groupdict().items():
                path = path.replace("{%s}" % k, fmap[v] if k == "FIELD" else v)
            return parse_path(path)
        return None


def _overlay(node, seg, val):
    """put val at node[seg]; XML wins, messages merge field by field."""
    kind, k = seg
    if kind == "i":
        if k < len(node):
            node[k] = _merge(node[k], val)
        return
    cur = node.get(k)
    node[k] = _merge(cur, val)


def _merge(cur, val):
    if isinstance(cur, MsgV) and isinstance(val, MsgV):
        out = copy.deepcopy(cur)
        for k, v in val.items():
            out[k] = _merge(out.get(k), v)
        return out
    if isinstance(cur, KeyedV) and isinstance(val, KeyedV):
        out = copy.deepcopy(cur)
        for k, v in val.items():
            out[k] = _merge(out.get(k), v)
        return out
    return copy.deepcopy(val)


class Effective:
    def __init__(self, tree, xml_leaves, resource_paths, orphans, unmapped):
        self.tree = tree                    # MsgV root
        self.xml_leaves = xml_leaves        # effective leaf path -> resource name
        self.resource_paths = resource_paths  # resource name -> effective path str
        self.orphans = orphans              # resource name -> reason
        self.unmapped = unmapped            # resource names without a rule

    def shadowing(self, config_leaves):
        """XML resources that override any of the given config leaf paths (XML wins at fill time)."""
        hits = set()
        for c in config_leaves:
            hits.update(self.xml_leaves[a] for a in ancestors(c) if a in self.xml_leaves)
        return sorted(hits)


def build_effective(snapshot, resolver):
    tree = snapshot.config.canonical()          # built anew on every call: safe to change
    xml_leaves, rpaths, orphans, unmapped = {}, {}, {}, []
    v = snapshot.effective_version()
    if v is None:
        return Effective(tree, {}, {}, {}, [])
    doc = snapshot.xml(v)
    for name, val in doc.canonical().items():
        path = resolver.resolve(name)
        if path is None:
            unmapped.append(name)
            tree.setdefault("$unmapped", MsgV("$unmapped"))[name] = val
            continue
        node = tree
        ok = True
        for i, (kind, k) in enumerate(path[:-1]):
            nxt = node.get(k) if kind in ("f", "k") and isinstance(node, dict) else (
                node[k] if isinstance(node, list) and k < len(node) else None)
            if nxt is None:
                orphans[name] = f"骨架中不存在 {path_str(path[: i + 1])}"
                ok = False
                break
            node = nxt
        if not ok:
            continue
        _overlay(node, path[-1], val)
        p = path_str(path)
        rpaths[name] = p
        for leaf in flatten(val, p):
            xml_leaves[leaf] = name
    return Effective(tree, xml_leaves, rpaths, orphans, unmapped)
