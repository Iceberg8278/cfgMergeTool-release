"""What the window remembers between starts, in ~/.cfgmerge/settings.json:

  recent   the repositories used last, newest first
  repos    {repository: its settings (nodes, paths, output folder, advanced, direction)}
  choices  {repository: {merge: the choices made in it}}, so closing the window loses none
  window   size, position and layout

Two windows may be open: update() reads the file again before it writes, so each changes only its own part.
"""
import hashlib
import json
import os
import time

DIR = os.path.join(os.path.expanduser("~"), ".cfgmerge")
RECENT_MAX, MERGES_MAX = 12, 10


def _path():
    return os.path.join(DIR, "settings.json")


def load():
    try:
        with open(_path(), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    for key, empty in (("recent", []), ("repos", {}), ("choices", {}), ("window", {})):
        if not isinstance(d.get(key), type(empty)):
            d[key] = empty
    return d


def write_json(path, data):
    """complete or not at all: a crash while writing leaves the old file"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def update(change):
    """change(settings) edits them in place; a full or read-only disk only means nothing is remembered"""
    d = load()
    change(d)
    try:
        write_json(_path(), d)
    except OSError:
        pass
    return d


def use_repo(spec):
    def change(d):
        d["recent"] = ([spec] + [x for x in d["recent"] if x != spec])[:RECENT_MAX]
    return update(change)


def forget_repo(spec):
    def change(d):
        d["recent"] = [x for x in d["recent"] if x != spec]
        d["repos"].pop(spec, None)
        d["choices"].pop(spec, None)
    return update(change)


def _merge_id(sig):
    return hashlib.sha1(json.dumps(sig, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _same_merge(sig):
    """the merge without its dependency packages: with other packages it goes on with the same choices"""
    repo, conf, *nodes = sig
    a, b = json.loads(conf)[:2]
    return _merge_id([repo, a, b or a, nodes])


def save_choices(spec, sig, commits, choices):
    of = _same_merge(sig)

    def change(d):
        m = d["choices"].setdefault(spec, {})
        if choices:
            m[_merge_id(sig)] = {"time": time.time(), "commits": commits, "choices": choices, "of": of}
        else:
            for k in [k for k, e in m.items() if k == _merge_id(sig) or e.get("of") == of]:
                del m[k]
        for k in sorted(m, key=lambda k: m[k].get("time", 0))[:-MERGES_MAX]:
            del m[k]
    update(change)


def saved_choices(spec, sig):
    """-> (commits they were made for, choices)"""
    m, of = load()["choices"].get(spec, {}), _same_merge(sig)
    e = max((e for k, e in m.items() if k == _merge_id(sig) or e.get("of") == of), key=lambda e: e.get("time", 0), default={})
    return e.get("commits"), dict(e.get("choices") or {})
