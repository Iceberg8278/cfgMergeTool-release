"""Descriptor view of a parsed schema.

The built-in parser reads every .proto once (by its real path, so a file imported through several prefixes is
not duplicated) and this module turns the result into a real `FileDescriptorSet`. Loading it into a
`DescriptorPool` gives the same reference / numbering checks protoc's linker does, and the message classes of
the pool are used to validate the merged config files with `json_format` (= what the runtime will accept).
"""
import json
import os

from .schema import SCALARS

_TYPES = {"double": 1, "float": 2, "int64": 3, "uint64": 4, "int32": 5, "fixed64": 6, "fixed32": 7, "bool": 8,
          "string": 9, "bytes": 12, "uint32": 13, "sfixed32": 15, "sfixed64": 16, "sint32": 17, "sint64": 18}
_LABELS = {"optional": 1, "required": 2, "repeated": 3}


def available():
    try:
        import google.protobuf  # noqa: F401
        return True
    except ImportError:
        return False


def build(schema, root_dir=None):
    """-> FileDescriptorSet (dependency order). Files are named by their path relative to root_dir."""
    from google.protobuf import descriptor_pb2
    names = {}

    def fname(path):
        if path not in names:
            rel = os.path.relpath(path, root_dir) if root_dir else os.path.basename(path)
            if rel.startswith(".."):
                rel = "ext/" + os.path.basename(path)
            base, n = rel.replace(os.sep, "/"), 1
            while base in names.values():
                n += 1
                base = f"{rel.replace(os.sep, '/')}.{n}"
            names[path] = base
        return names[path]

    def enum_proto(e, out):
        out.name = e.full_name.rsplit(".", 1)[-1]
        for v in e.order:
            ev = out.value.add()
            ev.name, ev.number = v, e.by_name[v]

    def msg_proto(m, out):
        out.name = m.full_name.rsplit(".", 1)[-1]
        if m.is_map_entry:
            out.options.map_entry = True
        oneofs = []
        for f in m.fields:
            fd = out.field.add()
            fd.name, fd.number, fd.label = f.name, f.number, _LABELS[f.label]
            if f.type in SCALARS:
                fd.type = _TYPES[f.type]
            else:
                fd.type = 11 if f.is_message else 14
                fd.type_name = "." + f.type_name
            fd.json_name = f.json_name
            if f.oneof:
                if f.oneof not in oneofs:
                    oneofs.append(f.oneof)
                    out.oneof_decl.add().name = f.oneof
                fd.oneof_index = oneofs.index(f.oneof)
            opt = f.options
            if "default" in opt:
                fd.default_value = opt["default"].strip("\"'")
            if opt.get("packed") in ("true", "false"):
                fd.options.packed = opt["packed"] == "true"
        for lo, hi in m.reserved_ranges:
            r = out.reserved_range.add()
            r.start, r.end = lo, hi + 1
        out.reserved_name.extend(m.reserved_names)
        for n in m.nested:
            if hasattr(n, "fields"):
                msg_proto(n, out.nested_type.add())
            else:
                enum_proto(n, out.enum_type.add())

    order, seen = [], set()

    def visit(path):
        if path in seen:
            return
        seen.add(path)
        for d in schema.files[path]["deps"]:
            visit(d)
        order.append(path)

    for p in schema.files:
        visit(p)
    fds = descriptor_pb2.FileDescriptorSet()
    for p in order:
        info = schema.files[p]
        fp = fds.file.add()
        fp.name, fp.syntax = fname(p), "proto2"
        if info["package"]:
            fp.package = info["package"]
        for d in dict.fromkeys(info["deps"]):
            fp.dependency.append(fname(d))
        for top in info["top"]:
            if hasattr(top, "fields"):
                msg_proto(top, fp.message_type.add())
            else:
                enum_proto(top, fp.enum_type.add())
    return fds


class Validator:
    """DescriptorPool over the merged schema. `errors` lists what the descriptor linker rejected."""

    def __init__(self, schema, root_dir=None):
        self.errors, self.pool = [], None
        if not available() or not schema.files:
            return
        from google.protobuf import descriptor_pool
        try:
            fds = build(schema, root_dir)
        except Exception as e:                       # incomplete schema (e.g. unresolved conflict)
            self.errors.append(f"无法生成 descriptor：{e}")
            return
        pool = descriptor_pool.DescriptorPool()
        for fp in fds.file:
            try:
                pool.Add(fp)
            except Exception as e:
                self.errors.append(f"{fp.name}：{e}")
        self.pool = pool
        self.fds = fds

    def check_json(self, type_name, text):
        """-> error text or None"""
        if self.pool is None or self.errors:
            return None
        from google.protobuf import json_format, message_factory
        try:
            cls = message_factory.GetMessageClass(self.pool.FindMessageTypeByName(type_name))
        except KeyError:
            return f"descriptor 中没有 {type_name}"
        try:
            json_format.Parse(text, cls())
        except Exception as e:
            return (str(e).splitlines() or [repr(e)])[0]
        # required fields are not checked: config is only the skeleton, the runtime fills it from the XML
        return None

    def check_obj(self, type_name, obj):
        return self.check_json(type_name, json.dumps(obj, ensure_ascii=False))
