"""Changes the user types into the merged files.

edits = {file: {"base": the merged text they were made in, "text": the edited text}}. The merge writes its files anew
after every choice, so the edits are carried over: unchanged when the merge gives the same text again, else merged in
(git merge-file). They are written into the result folder, so saving and writing back take them like merged files.
"""
import os
import re

from .compare import fast_opcodes
from .protomerge import merge_file


def read(data):
    """bytes -> (text with \\n, line ending; a list with the ending of every line when they differ), or (text, None) when
    it can't be written back exactly as it was"""
    text = data.decode("utf-8", "replace")
    eol = "\r\n" if "\r\n" in text else "\n"
    plain = text.replace("\r\n", "\n")
    if text.encode("utf-8") != data or "\0" in plain:
        return plain, None
    if plain.replace("\n", eol) == text:
        return plain, eol
    return plain, None if "\r" in plain else re.findall(r"\r?\n", text)


def _with_eol(text, base, eol):
    """text with the line endings of the file it was made from: lines that did not change keep their own"""
    if isinstance(eol, str):
        return text.replace("\n", eol)
    most = max(("\r\n", "\n"), key=eol.count)
    lines = text.split("\n")
    ends = [most] * len(lines)
    for op, i1, i2, j1, j2 in fast_opcodes(base.split("\n"), lines):
        if op == "equal" or i2 - i1 == j2 - j1:
            for i, j in zip(range(i1, i2), range(j1, j2)):
                ends[j] = eol[i] if i < len(eol) else most
    return "".join(a + b for a, b in zip(lines[:-1], ends)) + lines[-1]


def _bytes(p):
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as fh:
        return fh.read()


def _path(R, node, rel):
    return os.path.join(R["work"], node, *rel.split("/"))


def generated(R, rel):
    """the file as the merge made it (bytes, None = there is none), before any edit"""
    keep = R.setdefault("generated", {})
    if rel not in keep:
        keep[rel] = None if rel in R["deleted"] else _bytes(_path(R, "result", rel))
    return keep[rel]


def editable(R, rel):
    """"" or why not"""
    if any(x["cat"] == "proto" and x["file"] == rel for x in R["open"]):
        return "这个 proto 里还有没选的冲突，选完后就能直接编辑"
    data = generated(R, rel)
    if data is None:
        return "合并结果中没有这个文件"
    return "" if read(data)[1] else "文件不是 UTF-8 编码，直接编辑会改到别的地方，所以只能看"


def changed(a, b):
    """[(i1, i2, j1, j2)] of the lines that differ"""
    return [(i1, i2, j1, j2) for op, i1, i2, j1, j2 in fast_opcodes(a, b) if op != "equal"]


def _touch(i1, i2, a, b):
    """does the change of lines i1..i2 (0-based, end excluded) reach into lines a..b (1-based)?"""
    return i1 < b and i2 > a - 1 if i1 < i2 else a - 1 < i1 < b


def map_span(ch, a, b):
    """lines a..b (1-based) of the old text -> the same lines in the new one"""
    na, nb = a, b
    for i1, i2, j1, j2 in ch:
        d = (j2 - j1) - (i2 - i1)
        if i2 <= a - 1:
            na, nb = na + d, nb + d
        elif i1 < b:
            nb += d
    return na, max(na, nb)


def put(R, rel, text, edits):
    """rel now reads `text`: written into the result, remembered in edits; the items it decides count as decided"""
    data = generated(R, rel)
    base, eol = read(data)
    if text == base:
        edits.pop(rel, None)
    else:
        edits[rel] = {"base": base, "text": text}
        data = _with_eol(text, base, eol).encode("utf-8")
    with open(_path(R, "result", rel), "wb") as fh:
        fh.write(data)
    same = _bytes(_path(R, "target", rel)) == data
    if same and rel in R["files"]:
        R["files"].remove(rel)
    elif not same and rel not in R["files"]:
        R["files"] = sorted(R["files"] + [rel])
    ch = changed(base.split("\n"), text.split("\n")) if text != base else []
    for x in R["items"]:
        loc = (x.get("loc") or {}).get("result")
        if x["cat"] != "param" or x.get("out_rel") != rel or not loc or not loc[1]:
            continue
        auto = x.setdefault("auto", (x["resolved"], x.get("choice")))
        hit = loc[2] and any(_touch(i1, i2, loc[1], loc[3] or loc[1]) for i1, i2, _, _ in ch)
        x["resolved"], x["choice"] = (True, "edit") if hit else auto
    R["open"] = [x for x in R["items"] if not x["resolved"]]
    R["edited"] = sorted(edits)


def forget_item(R, x, edits):
    """a choice is made for x: what was typed into its lines gives way, the other edits stay"""
    rel, loc = x.get("out_rel"), (x.get("loc") or {}).get("result")
    e = edits.get(rel)
    if not e or not loc or not loc[1] or not loc[2]:
        return
    a, b = e["base"].split("\n"), e["text"].split("\n")
    for i1, i2, j1, j2 in reversed(changed(a, b)):
        if _touch(i1, i2, loc[1], loc[3] or loc[1]):
            b[j1:j2] = a[i1:i2]
    if a == b:
        del edits[rel]
    else:
        e["text"] = "\n".join(b)


def carry_over(R, edits):
    """after a new merge -> (files where an edit and the new result differ at the same place, files that are gone)"""
    clash, gone = [], []
    for rel, e in list(edits.items()):
        if editable(R, rel):
            gone.append(rel)
            continue
        new = read(generated(R, rel))[0]
        if new == e["base"]:
            continue
        out, n = merge_file(e["text"].encode("utf-8"), e["base"].encode("utf-8"), new.encode("utf-8"))
        if n:
            clash.append(rel)
        else:
            edits[rel] = {"base": new, "text": out.decode("utf-8")}
    return clash, gone
