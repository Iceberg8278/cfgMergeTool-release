"""Finding the line of a parameter in a config (JSON) or XML file, so a conflict can say
"分支一 config/app_axis.config 第 42 行". Works on the text alone (no schema): field names are matched loosely
(camelCase / snake_case / case), keyed list elements by the value of one of their scalar fields."""
import re
import xml.parsers.expat

from .model import parse_path


def _norm(s):
    return str(s).replace("_", "").lower()


# ------------------------------------------------------------------ JSON with positions
class _J:
    """node: kind ('obj' | 'arr' | 'val'), line, items (obj: [(key, key_line, node)], arr: [node]), value"""
    __slots__ = ("kind", "line", "items", "value", "end")

    def __init__(self, kind, line, items=None, value=None):
        self.kind, self.line, self.items, self.value, self.end = kind, line, items, value, line


_TOK = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]]|//[^\n]*|/\*.*?\*/|[^\s,:{}\[\]"/]+|/', re.S)
_CACHE = {}                 # (kind, length, hash) of a file's text -> its tree, oldest first
_CACHE_FILES = 24           # always kept; more files are kept while their text stays below _CACHE_CHARS
_CACHE_CHARS = 16_000_000


def _remember(key, tree):
    """a merge looks up every conflict in the same files of four nodes: dropping only the oldest trees (rather than
    all of them) keeps those files from being parsed again for each conflict"""
    _CACHE[key] = tree
    total = sum(k[1] for k in _CACHE)
    while len(_CACHE) > _CACHE_FILES and total > _CACHE_CHARS:
        old = next(iter(_CACHE))
        total -= old[1]
        del _CACHE[old]
    return tree


def _json_tree(text):
    """the file as nested _J nodes with line numbers; parsed once per file content (cached)"""
    key = ("j", len(text), hash(text))
    if key in _CACHE:
        return _CACHE[key]
    import json
    root, stack, pend_key = None, [], None
    line, last = 1, 0
    for m in _TOK.finditer(text):
        tok = m.group(0)
        st = m.start()
        line += text.count("\n", last, st)
        last = st
        c = tok[0]
        if c == "/" and len(tok) > 1 and tok[1] in "/*":
            continue
        if c in "{[":
            node = _J("obj" if c == "{" else "arr", line, [])
        elif c in "}]":
            if stack:
                done = stack.pop()
                done.end = line
            continue
        else:
            if c == '"':
                v = tok[1:-1]
                if "\\" in v:
                    try:
                        v = json.loads(tok)
                    except ValueError:
                        pass
            else:
                v = tok
            if stack and stack[-1].kind == "obj" and pend_key is None:
                pend_key = (v, line)                  # a member name
                continue
            node = _J("val", line, value=v)
        if not stack:
            root = node
        elif stack[-1].kind == "obj":
            k, kl = pend_key if pend_key else ("", line)
            stack[-1].items.append((k, kl, node))
            pend_key = None
        else:
            stack[-1].items.append(node)
        if node.kind != "val":
            stack.append(node)
    if root is None:
        root = _J("val", 1)
    return _remember(key, root)


def _scalar_text(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _elem_matches(node, sel):
    """a keyed list element: one of its scalar fields (the first one preferred) has the key value"""
    if node.kind != "obj":
        return node.kind == "val" and _scalar_text(node.value) == str(sel)
    return any(ch.kind == "val" and _scalar_text(ch.value) == str(sel) for _, _, ch in node.items)


def json_line(text, path):
    """-> (line, exact): line of the addressed value's key (or its deepest existing parent, exact=False)"""
    ln, ok, _ = json_span(text, path)
    return ln, ok


def json_span(text, path):
    """-> (first line, exact, last line) of the addressed member (its key line .. the end of its value)"""
    try:
        node = _json_tree(text)
    except Exception:
        return None, False, None
    line = node.line
    for kind, sel in parse_path(path) if isinstance(path, str) else path:
        nxt = None
        if node.kind == "obj":
            if kind == "f":
                for k, kl, ch in node.items:
                    if k == sel or _norm(k) == _norm(sel):
                        nxt, line_ = ch, kl
                        break
            else:                                    # map entry
                for k, kl, ch in node.items:
                    if str(k) == str(sel):
                        nxt, line_ = ch, kl
                        break
        elif node.kind == "arr":
            if kind == "i":
                if sel < len(node.items):
                    nxt = node.items[sel]
            elif kind == "k":
                # prefer a match on the element's first field
                firsts = [ch for ch in node.items if ch.kind == "obj" and ch.items and ch.items[0][2].kind == "val"
                          and _scalar_text(ch.items[0][2].value) == str(sel)]
                nxt = firsts[0] if firsts else next((ch for ch in node.items if _elem_matches(ch, sel)), None)
            if nxt is not None:
                line_ = nxt.line
        if nxt is None:
            return line, False, None
        node, line = nxt, line_
    return line, True, node.end


# ------------------------------------------------------------------ XML with positions
class _X:
    __slots__ = ("tag", "attrs", "line", "kids", "text", "end")

    def __init__(self, tag, attrs, line):
        self.tag, self.attrs, self.line, self.kids, self.text, self.end = tag, attrs, line, [], "", line


def _xml_tree(text):
    key = ("x", len(text), hash(text))
    if key in _CACHE:
        return _CACHE[key]
    return _remember(key, _xml_tree_parse(text))


def _xml_tree_parse(text):
    p = xml.parsers.expat.ParserCreate()
    root = _X("#doc", {}, 1)
    stack = [root]

    def start(tag, attrs):
        e = _X(tag, attrs, p.CurrentLineNumber)
        stack[-1].kids.append(e)
        stack.append(e)

    def end(tag):
        stack.pop().end = p.CurrentLineNumber

    def data(d):
        stack[-1].text += d
    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, data
    p.Parse(text.encode("utf-8") if isinstance(text, str) else text, True)
    return root.kids[0] if root.kids else root


def xml_line(text, path):
    """path starts with the resource name; -> (line, exact)"""
    ln, ok, _ = xml_span(text, path)
    return ln, ok


def xml_span(text, path):
    """-> (first line, exact, last line); a repeated field without a selector spans all its elements"""
    try:
        node = _xml_tree(text)
    except Exception:
        return None, False, None
    segs = parse_path(path) if isinstance(path, str) else path
    if not segs:
        return node.line, True, node.end
    # the resource: an element whose tag or name attribute is the first segment, anywhere below the root
    first = segs[0][1]
    todo, res = [node], None
    while todo and res is None:
        e = todo.pop(0)
        for k in e.kids:
            if k.tag == first or k.attrs.get("name") == first:
                res = k
                break
            todo.append(k)
    if res is None:
        return node.line, False, None
    node, line, end = res, res.line, res.end
    i = 1
    while i < len(segs):
        kind, sel = segs[i]
        if kind != "f":
            i += 1
            continue
        same = [k for k in node.kids if k.tag == sel or _norm(k.tag) == _norm(sel)]
        if not same:
            return line, False, None
        hit = same[0]
        end = max(e.end for e in same)
        if i + 1 < len(segs) and segs[i + 1][0] in ("k", "i"):
            k2, s2 = segs[i + 1]
            if k2 == "i":
                byidx = sorted(same, key=lambda e: int(e.attrs.get("index", 0)) if str(e.attrs.get("index", "0")).isdigit() else 0)
                hit = byidx[s2] if s2 < len(byidx) else None
            else:
                def is_key(c):
                    return c.text.strip() == str(s2) or c.attrs.get("enumVal") == str(s2)
                hit = next((e for e in same if e.kids and is_key(e.kids[0])), None) or \
                    next((e for e in same if any(is_key(c) for c in e.kids)), None) or \
                    next((e for e in same if is_key(e)), None)
            i += 1
            end = hit.end if hit is not None else None
        if hit is None:
            return line, False, None
        node, line = hit, hit.line
        i += 1
    return line, True, end


# ------------------------------------------------------------------ proto: where a conflicting block is
def text_line(text, snippet):
    """first line of `snippet` (its first non-blank, non-comment line) in text -> line or None"""
    if not text or not snippet:
        return None
    want = None
    for l in snippet.splitlines():
        s = l.strip()
        if s and not s.startswith(("//", "/*", "*", "<<<<<<<", ">>>>>>>", "=======", "|||||||")):
            want = " ".join(s.split())
            break
    if not want:
        return None
    for n, l in enumerate(text.splitlines(), 1):
        if " ".join(l.split()) == want:
            return n
    for n, l in enumerate(text.splitlines(), 1):
        if want in " ".join(l.split()):
            return n
    return None


def excerpt(text, line, around=3):
    """lines line-around .. line+around with their numbers -> (text, index of the marked line within it)"""
    if not text or not line:
        return "", None
    ls = text.splitlines()
    a, b = max(1, line - around), min(len(ls), line + around)
    w = len(str(b))
    out = [f"{n:>{w}}  {ls[n - 1]}" for n in range(a, b + 1)]
    return "\n".join(out), line - a
