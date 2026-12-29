"""Merge engine used by both the command line (quick.py) and the desktop app (app.py).

    r = compute(Options(...), decisions={...})      # read 3 nodes from git, merge, collect what needs a person
    save(r, out_dir)                                 # write the merged files + report

Order of work (the proto decides how the data is read and written):
  1. proto: 3-way merge per file, decided like descriptors (fields by number, options one by one, reserved...)
  2. the target's existing config / XML are migrated to the merged proto (renamed / removed fields)
  3. the source's parameter changes (base -> source, both read with their own proto, base first expressed in
     the source's proto) are applied onto the migrated target: a change is written only where the target still
     has the old value; everything else is a conflict with its possible outcomes
  4. checks: the effective runtime values changed exactly as planned, the merged proto loads as a descriptor
     set, every merged config parses against it

`decisions` maps conflict ids to "source" | "target" | "both" | {"value": v} | {"text": "..."}; running
compute() again with more decisions is how conflicts get resolved (it is deterministic and quick).
"""
import datetime
import json
import os
import posixpath
import hashlib
import re
import shutil
import subprocess
import tempfile

from . import changeset as CS
from . import protomerge as PM
from .model import fmt, dec, enc, merge3, parse_path, path_str, pretty
from .snapshot import Snapshot, _load_yaml_or_json, is_versioned
from .verify import verify
from .descset import Validator
from .schema import AutoKeyClash
from . import quick as Q

RESOLVABLE = Q.RESOLVABLE
NODES = ("base", "source", "target")


class EngineError(Exception):
    pass


class Options:
    def __init__(self, repo, paths=None, conf=None, conf_dir=None, source=None, target=None, base=None,
                 ext=None, xml_map=None, xml_candidate=None, proto_overrides=None, target_conf=None, sdk=None,
                 target_sdk=None):
        self.repo = repo.strip().strip('"') if is_url(repo) else os.path.abspath(repo)
        if conf is None:
            if not paths:
                raise EngineError("缺少路径配置")
            conf = _load_yaml_or_json(os.path.abspath(paths)) or {}
            conf_dir = os.path.dirname(os.path.abspath(paths))
        self.conf, self.conf_dir = conf, conf_dir or os.getcwd()
        # the target branch may keep its files elsewhere: target_conf = the same settings with the target's paths
        self.target_conf = target_conf
        self.sdk = list(sdk or [])            # dependency packages (SDK) of the source side (and the base)
        self.target_sdk = list(sdk or []) if target_sdk is None else list(target_sdk)   # ... of the target side
        self.source, self.target, self.base = source, target, base
        self.ext = list(ext or [])
        self.xml_map = list(xml_map or [])
        self.xml_candidate = xml_candidate
        self.proto_overrides = dict(proto_overrides or {})   # rel -> bytes | None (deleted): proto fixed by hand
        self.markers = True                   # undecided proto conflicts: <<<<<<< in the output (else the target's text)


REPO_CACHE = os.path.join(os.path.expanduser("~"), ".cfgmerge", "repos")
SDK_CACHE = os.path.join(os.path.expanduser("~"), ".cfgmerge", "sdk")
SDK_TAR_EXT = (".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")
_MEMO = {}


def materialize_sdk(specs, log=print):
    """dependency packages (folders or .zip files) -> folders. A zip is unpacked once into ~/.cfgmerge/sdk."""
    out = []
    for sp in specs or []:
        sp = sp.strip().strip('"')
        if not sp:
            continue
        if os.path.isdir(sp):
            out.append(os.path.abspath(sp))
            continue
        low = sp.lower()
        kind = "zip" if low.endswith(".zip") else ("tar" if low.endswith(SDK_TAR_EXT) else None)
        if not os.path.isfile(sp) or kind is None:
            raise EngineError(f"依赖包不存在，或不是文件夹 / .zip / .tar.gz / .tgz / .tar：{sp}")
        st = os.stat(sp)
        key = hashlib.sha1(f"{os.path.abspath(sp)}|{st.st_size}|{st.st_mtime}".encode()).hexdigest()[:10]
        stem = os.path.basename(sp)
        for e in (".zip",) + SDK_TAR_EXT:
            if stem.lower().endswith(e):
                stem = stem[: -len(e)]
                break
        d = os.path.join(SDK_CACHE, f"{stem}_{key}")
        if not os.path.isdir(d):
            log(f"正在解压依赖包 {os.path.basename(sp)} …")
            tmp = d + ".tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp)

            def safe(name):                                # only .proto files, never outside the folder
                parts = name.replace("\\", "/").split("/")
                return name.endswith(".proto") and ".." not in parts and not name.startswith(("/", "\\")) \
                    and ":" not in parts[0]
            try:
                if kind == "zip":
                    import zipfile
                    with zipfile.ZipFile(sp) as z:
                        for m in z.infolist():
                            if safe(m.filename):
                                z.extract(m, tmp)
                else:
                    import tarfile
                    with tarfile.open(sp, "r:*") as t:     # .tar.gz / .tgz / .tar / .tar.bz2 / .tar.xz
                        ms = [m for m in t.getmembers() if m.isfile() and safe(m.name)]
                        if hasattr(tarfile, "data_filter"):
                            t.extractall(tmp, members=ms, filter="data")
                        else:
                            t.extractall(tmp, members=ms)
            except AutoKeyClash:
                raise
            except Exception as e:
                shutil.rmtree(tmp, ignore_errors=True)
                raise EngineError(f"依赖包 {os.path.basename(sp)} 解压失败：{e}")
            os.replace(tmp, d)
        out.append(d)
    return out


def is_url(spec):
    s = (spec or "").strip().strip('"')
    return bool(re.match(r"^(https?|ssh|git|file)://", s) or re.match(r"^[\w.-]+@[\w.-]+:", s))


_REMOTE_REFS = {}


GIT_WHY = (                             # what git / ssh say -> what to do
    (r"Authentication failed|could not read Username|could not read Password|terminal prompts disabled|\b401\b",
     "需要登录这个仓库：先在命令行对这个链接执行一次 git clone 或 git fetch 并完成登录（Git 凭据管理器会记住），然后再试"),
    (r"Permission denied \(publickey|no supported authentication", "服务器不认这台电脑的 ssh 密钥：确认密钥已加到你的账号里"),
    (r"Host key verification failed|HOST IDENTIFICATION HAS CHANGED",
     "这台电脑还没确认过服务器的身份：先在命令行用 ssh 连一次这台服务器，并确认它的指纹"),
    (r"Repository not found|does not appear to be a git repository|project you were looking for|\b404\b",
     "没有这个仓库，或者你的账号看不到它：检查链接，或请管理员加上权限"),
    (r"\b403\b|access denied|not allowed|Permission denied", "账号没有这个仓库的权限：请管理员加上权限"),
    (r"Could not resolve (host|proxy)|Failed to connect|Connection (timed out|refused|reset)|timed out|unreachable|"
     r"Could not connect", "连不上服务器：检查网络、VPN 或代理"),
    (r"SSL|certificate", "服务器的证书没有通过验证：检查代理，或联系管理员"),
)


def explain_git(err):
    """why talking to a remote failed, in words ("" when git's message is none of the known ones)"""
    return next((why for pat, why in GIT_WHY if re.search(pat, err, re.I)), "")


def _git_error(what, err):
    why = explain_git(err)
    return EngineError(f"{what}失败" + (f"：{why}\n\ngit 的原话：{err[-600:]}" if why else f"：{err[-600:]}"))


def branch_names(d, link, refresh=False):
    """branches and tags to choose from, branches first (of a local repository: the latest ones first)"""
    if link:
        refs = remote_refs(d, refresh)
        return sorted(refs, key=lambda n: (not refs[n].startswith("refs/heads/"), n.lower()))
    rows = list_refs(d)
    return [n for k in ("分支", "远程", "标签") for n, kind, *_ in rows if kind == k]


def fetch_local(d):
    """git fetch in the user's repository: only updates origin/... -> False when it has no remote"""
    if not Q.git(d, "remote"):
        return False
    r = subprocess.run(["git", "-C", d, "fetch", "--all", "--quiet"], capture_output=True, stdin=subprocess.DEVNULL,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise _git_error("拉取最新", r.stderr.decode("utf-8", "replace").strip())
    return True


def remote_refs(d, refresh=False):
    """{name: full ref} of the remote (git ls-remote: lists names only, downloads nothing)"""
    if refresh or d not in _REMOTE_REFS:
        r = subprocess.run(["git", "-C", d, "ls-remote", "--heads", "--tags", "origin"], capture_output=True,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            raise _git_error("读取远端分支", r.stderr.decode("utf-8", "replace").strip())
        out = {}
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            ref = line.split("\t", 1)[-1].strip()
            if ref.endswith("^{}"):
                continue
            for pre in ("refs/heads/", "refs/tags/"):
                if ref.startswith(pre):
                    out.setdefault(ref[len(pre):], ref)
        _REMOTE_REFS[d] = out
    return _REMOTE_REFS[d]


def local_repo(spec, log=print, fetch=True, branches=None):
    """a local path is used as it is. A git link gets a local cache in ~/.cfgmerge/repos that holds only the
    branches asked for (history of those branches; file contents are fetched when they are read).
    The user's own working copies are never touched."""
    spec = (spec or "").strip().strip('"')
    if not spec:
        raise EngineError("请填写代码仓（本地路径或 git 链接）")
    if not is_url(spec):
        p = os.path.abspath(spec)
        if not os.path.isdir(p):
            raise EngineError(f"代码仓不存在：{p}")
        try:
            Q.git(p, "rev-parse", "--git-dir")
        except RuntimeError:
            raise EngineError(f"{p} 不是 git 仓库")
        return p
    name = re.sub(r"[^\w.-]+", "_", spec.rstrip("/").split("/")[-1].split(":")[-1])[-40:] or "repo"
    d = os.path.join(REPO_CACHE, f"{name}_{hashlib.sha1(spec.encode()).hexdigest()[:8]}")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    nowin = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def run(args, what):
        r = subprocess.run(args, capture_output=True, env=env, creationflags=nowin)
        if r.returncode != 0:
            raise _git_error(what, r.stderr.decode("utf-8", "replace").strip())

    if not os.path.isdir(os.path.join(d, "objects")):
        os.makedirs(REPO_CACHE, exist_ok=True)
        shutil.rmtree(d, ignore_errors=True)
        run(["git", "init", "-q", "--bare", d], "建立本地缓存")
        run(["git", "-C", d, "remote", "add", "origin", spec], "建立本地缓存")
        run(["git", "-C", d, "config", "remote.origin.promisor", "true"], "建立本地缓存")
        run(["git", "-C", d, "config", "remote.origin.partialclonefilter", "blob:none"], "建立本地缓存")
    if fetch:
        refs = remote_refs(d, refresh=True)
        specs = []
        for b in [x for x in (branches or []) if x]:
            b = b.strip()
            if b.startswith("origin/"):
                b = b[len("origin/"):]
            full = refs.get(b)
            if full:
                specs.append(f"+{full}:{full}")
        if specs:
            log("正在下载所选分支（只取这几个分支的历史，文件内容用到时再取）…")
            run(["git", "-C", d, "fetch", "-q", "--no-tags", "--filter=blob:none", "origin"] + sorted(set(specs)),
                "下载分支")
    return d


def _sys(e):
    return EngineError(str(e)) if not isinstance(e, EngineError) else e


def _git(repo, *a, **k):
    try:
        return Q.git(repo, *a, **k)
    except RuntimeError as e:
        raise EngineError(str(e))


def resolve(repo, ref):
    try:
        return Q.git(repo, "rev-parse", "--verify", ref + "^{commit}")
    except RuntimeError:
        raise EngineError(f"找不到分支 {ref!r}（请确认提交号或分支名，必要时先 git fetch）")


def list_refs(repo):
    """-> [(name, kind, sha, subject)] branches (local, remote), tags; most recent first"""
    out = Q.git(repo, "for-each-ref", "--sort=-committerdate",
                "--format=%(refname)\t%(objectname:short)\t%(committerdate:short)\t%(subject)",
                "refs/heads", "refs/remotes", "refs/tags")
    rows = []
    for line in out.splitlines():
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        ref, sha, date, subj = parts
        if ref.endswith("/HEAD"):
            continue
        for pre, kind in (("refs/heads/", "分支"), ("refs/remotes/", "远程"), ("refs/tags/", "标签")):
            if ref.startswith(pre):
                rows.append((ref[len(pre):], kind, sha, f"{date}  {subj}"))
    return rows


def recent_commits(repo, ref="--all", n=200):
    out = Q.git(repo, "log", ref, f"-{n}", "--format=%h\t%ad\t%an\t%s", "--date=format:%Y-%m-%d %H:%M")
    return [tuple(l.split("\t", 3)) for l in out.splitlines() if l.count("\t") >= 3]


# ======================================================================= compute
def _proto_item(c):
    opts = c.get("options") or {}
    return {"id": c["id"], "cat": "proto", "kind": c.get("struct_kind") or c.get("kind"), "file": c["file"],
            "title": c.get("label") or c["file"], "desc": c["msg"],
            "base_s": c.get("base_text", ""), "source_s": c.get("source_text", ""),
            "target_s": c.get("target_text", ""), "options": opts, "choice": c.get("choice"),
            "resolved": bool(c.get("resolved"))}


MERGE_CHECKS = ("SHADOWED", "UNEXPECTED", "NOT_EFFECTIVE")   # need the merge's own list of changes: not done by recheck


def parse_finding(rel, t, err, text, S):
    """json_format's message about a merged config -> finding with the line, what is wrong and what to do.
    S: {node: Snapshot} of base / source / target / result, to tell where an unknown enum value comes from"""
    from .locate import json_span
    m = re.search(r" at ([\w.\[\]]*\w\]?)\.*$", err)
    where = m[1].partition(".")[2] if m else ""
    segs = [("f", a) if a else ("i", int(k)) if k.isdigit() else ("k", k)
            for k, a in re.findall(r"\[([^\]]*)\]|(\w+)", where)]
    line = None
    if segs:
        ln, exact, _ = json_span(text, segs)
        line = ln if exact else None
    e = re.search(r"Invalid enum value (\S+) for enum type ([\w.]+)", err)
    out = {"level": "ERROR", "code": "DESCRIPTOR", "file": rel, "key": ("DESCRIPTOR", rel, err)}
    if not e:
        why = re.sub(r"^(Failed to parse \w+ field: )+", "", err)[:300]
        return dict(out, line=line, msg=f"{rel}{f' 第 {line} 行' if line else ''}：按合并后的 proto（{t}）解析失败：{why}",
                    hint="config 的内容和合并后的 proto 对不上，请直接修改这里，或修改 proto。")
    val, typ = e[1].strip("\"'"), e[2]
    uses = [i for i, l in enumerate(text.split("\n"), 1) if f'"{val}"' in l]
    line = line or (uses[0] if uses else None)

    def enum(node):
        return S[node].schema.enums.get(typ) if S.get(node) else None
    has = [n for n in ("source", "target") if enum(n) and val in enum(n).by_name]
    res = enum("result")
    f = os.path.realpath(res.file) if res is not None and res.file else ""
    root = os.path.realpath(S["result"].root)
    inside = f.startswith(root + os.sep)
    name = os.path.relpath(f, root).replace(os.sep, "/") if inside else os.path.basename(f)
    if has == ["source"] and not inside:
        hint = (f"来源用的依赖包里有 {val}，目标用的依赖包（{name}）里没有，而合并结果按目标的依赖包检查。"
                "请在「设置」里给目标换成含有这个值的依赖包再合并，或直接把这里改成已有的值。")
    elif has:
        hint = (f"{'来源' if has == ['source'] else '目标' if has == ['target'] else '两个分支'}的 proto 里有 {val}，合并后的 {name} 里没有。"
                f"proto 和参数要选同一边：改选其中一个，或直接修改这里或 {name}。")
    else:
        hint = f"两个分支的 proto 里都没有 {val}。请把这里改成已有的值，或在 {name} 里补上它。"
    return dict(out, line=line, value=val, hint=hint + (f"（这个文件里有 {len(uses)} 行用了它）" if len(uses) > 1 else ""),
                msg=f"{rel}{f' 第 {line} 行' if line else ''}：{where or t} 的值 {val} 不在枚举 {typ} 里")


def item_file(x):
    """the merged file an item belongs to"""
    return x.get("out_rel") or x["file"]


def constants_protos(*profiles):
    """resource/X/*/X.xml -> ["X.proto"]"""
    names = [f for p in profiles for f in [f for _, f in p.xml["versioned"]] + list(p.xml["single"])]
    return sorted({posixpath.splitext(posixpath.basename(f))[0] + ".proto" for f in names})


def compute_with_defaults(opt, decisions, defaults, work=None, log=print):
    """compute(), where undecided items take the side of their file in `defaults` ({file: "source" / "target"},
    "*" = every file not listed, "" = none).
    A None in decisions keeps its item out of it. R["by_default"] = {item: side} of the items decided this way.
    A decided proto can bring up new items, so it goes on until nothing changes."""
    given, auto = {k: v for k, v in decisions.items() if v is not None}, {}

    def side(x):
        return defaults.get(item_file(x), defaults.get("*", ""))
    while True:
        R = compute(opt, {**auto, **given}, work=work, log=log)
        new = {x["id"]: side(x) for x in R["open"]
               if x["id"] not in decisions and x["id"] not in auto and side(x) in x["options"]}
        if not new:
            R["by_default"] = {x["id"]: auto[x["id"]] for x in R["items"] if x["id"] in auto}
            return R
        auto.update(new)


def compute(opt, decisions=None, work=None, log=print):
    """see _compute; lists whose guessed identity key turns out not to be unique are switched to positional
    alignment (for all nodes alike) and the computation is redone"""
    switched = {}                                # field -> key now used ("" = by position)
    for _ in range(100):
        try:
            R = _compute(opt, decisions, work, log)
        except AutoKeyClash as e:
            now = switched.get(e.field)
            if now == "":
                raise EngineError(str(e))
            # first a name-like field of the element (xxxRemark ...), then positions
            nxt = ("~" + e.alt) if now is None and e.alt else ""
            switched[e.field] = nxt
            for c in (opt.conf, opt.target_conf):
                if c is not None:
                    c.setdefault("list_keys", {})
                    c["list_keys"] = dict(c["list_keys"], **{e.field: nxt})
            _MEMO.clear()
            how = f"改为按 {nxt[1:]} 对应" if nxt else "改为按位置对齐"
            log(f"{e.field} 的元素不能按 {e.key if now is None else now[1:]} 对应（有重复或缺失），{how}后重新计算 …")
            continue
        for fld, k in switched.items():
            short = fld.split('.')[-1]
            if k:
                R["warnings"].append(f"{fld}：元素的类型字段有重复值（{short} 里多项是同一类型），已改为按 {k[1:]} "
                                     "对应元素（两边同名的元素相互比较，各自新增的都保留）")
            else:
                R["warnings"].append(f"{fld}：元素没有不重复的身份字段，已改为按位置对齐；"
                                     "如果它有别的身份字段，可在高级设置“列表主键”里指定")
        return R
    raise EngineError("需要改为按位置对齐的列表太多")


def _compute(opt, decisions=None, work=None, log=print):
    """-> result dict (see bottom). `work` = scratch directory (kept; the app shows files from it)."""
    import time as _time
    _t0, _log = _time.time(), log

    def log(m):                                  # every step with the time since the start (in the diagnostics)
        _log(f"{m}  [{_time.time() - _t0:.1f}s]")
    decisions = dict(decisions or {})
    repo = local_repo(opt.repo, log, fetch=True, branches=[opt.source, opt.target, opt.base]) \
        if is_url(opt.repo) else local_repo(opt.repo, log)
    opt.repo = repo
    try:
        prof_s, pats_s = Q.build_profile(opt.conf, opt.conf_dir)
        prof, patterns = Q.build_profile(opt.target_conf or opt.conf, opt.conf_dir)
    except SystemExit as e:
        raise EngineError(str(e))
    for pf, cf in ((prof_s, opt.conf), (prof, opt.target_conf or opt.conf)):
        if cf.get("config_roots"):
            pf.config["roots"] = dict(cf["config_roots"])
    PROF = {"base": prof_s, "source": prof_s, "target": prof, "result": prof}
    if not opt.source or not opt.target:
        raise EngineError("请指定来源和目标分支")
    opt.resolved_nodes = None
    src, tgt = resolve(repo, opt.source), resolve(repo, opt.target)
    try:
        base = _git(repo, "merge-base", src, resolve(repo, opt.base) if opt.base else tgt)
    except EngineError:
        raise EngineError("两个分支没有共同的历史，无法自动确定基线，请指定基线（来源的起点提交）")
    nodes = {"source": (opt.source, src, Q.describe(repo, src)), "target": (opt.target, tgt, Q.describe(repo, tgt)),
             "base": (opt.base or "（自动：分叉点）", base, Q.describe(repo, base))}
    opt.resolved_nodes = nodes
    log(f"来源 {nodes['source'][2]}")
    log(f"目标 {nodes['target'][2]}")
    log(f"基线 {nodes['base'][2]}" + ("（自动计算的分叉点）" if not opt.base else ""))

    work = work or tempfile.mkdtemp(prefix="cfgmerge_")
    for d in ("result", "target_mig"):
        shutil.rmtree(os.path.join(work, d), ignore_errors=True)
    # the three nodes do not change while decisions are made: their files, parsed snapshots and the change
    # list are kept between runs, so a re-run after a choice only redoes the merge itself
    sdk_s, sdk_t = materialize_sdk(opt.sdk, log), materialize_sdk(opt.target_sdk, log)
    prof_s.proto["sdk"], prof.proto["sdk"] = sdk_s, sdk_t
    memo_key = json.dumps([work, base, src, tgt, opt.conf, opt.target_conf, opt.ext, sdk_s, sdk_t],
                          sort_keys=True, default=str)
    memo = _MEMO.get("key") == memo_key and _MEMO.get("val")
    if not memo:
        _MEMO.clear()
        for d in ("base", "source", "target", "ext"):
            shutil.rmtree(os.path.join(work, d), ignore_errors=True)
    proto_rel = {"base": prof_s.proto["dir"], "source": prof_s.proto["dir"], "target": prof.proto["dir"]}
    base_layout = "source"
    R = {"nodes": nodes, "work": work, "repo": repo, "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
         "items": [], "warnings": [], "files": [], "deleted": [], "same_as_source": base == src}

    def has_proto(node, pf):
        d = os.path.join(work, node, pf.proto["dir"])
        return any(f.endswith(".proto") for _, _, fs in os.walk(d) for f in fs) if os.path.isdir(d) else False

    if memo:
        PROF["base"], proto_rel, base_layout = memo["prof_base"], memo["proto_rel"], memo["base_layout"]
        R["warnings"] += memo.get("export_warn", [])
        R["submodules"] = memo.get("submodules", set())
    else:
        log("读取基线和两个分支的文件 ...")
    from . import gitio
    for name, sha in (() if memo else (("base", base), ("source", src), ("target", tgt))):
        for w_ in gitio.export_node(repo, sha, pats_s if name != "target" else patterns, os.path.join(work, name), log):
            R["warnings"].append(w_)
            R.setdefault("export_warn", []).append(w_)
        if gitio.export_node.last_submodules:
            PROF[name].proto["submodules"] = True     # their protos are found through the import lookup
            R.setdefault("submodules", set()).update(gitio.export_node.last_submodules)
        if name == "base" and prof_s.proto["dir"] != prof.proto["dir"] and not has_proto("base", prof_s):
            # the common ancestor still has the other branch's layout
            shutil.rmtree(os.path.join(work, "base"), ignore_errors=True)
            gitio.export_node(repo, sha, patterns, os.path.join(work, "base"), log)
            PROF["base"] = Q.build_profile(opt.target_conf or opt.conf, opt.conf_dir)[0]
            PROF["base"].proto["sdk"] = sdk_s
            proto_rel["base"] = prof.proto["dir"]
            base_layout = "target"
        if not os.listdir(os.path.join(work, name)):
            label = {"base": "基线", "source": "来源", "target": "目标"}[name]
            raise EngineError(f"{label}（{sha[:8]}）中没有匹配到任何文件，请检查{'目标' if name == 'target' else '来源'}的"
                              f" proto 目录 / config 路径 / XML 路径")
    try:
        ext = memo["ext"] if memo else Q.materialize_ext(prof, Q.parse_ext(opt.ext, prof), work)
    except SystemExit as e:
        raise EngineError(str(e))
    ext["result"] = ext["target_mig"] = ext["target"]

    log("合并 proto ...")
    bn = (opt.target_conf or opt.conf or {}).get("proto_by_name")
    # by default the proto that has the name of the XML file: its fields are the constants in there
    bn = constants_protos(prof, prof_s) if bn is None else ([bn] if isinstance(bn, str) else list(bn))
    pm = PM.merge_protos(work, proto_rel, opt.proto_overrides, import_map=prof.proto.get("import_map"),
                         decisions=decisions, by_name=[x for x in bn if x and x != "无"])
    open_pc = [c for c in pm["conflicts"] if not c.get("resolved")]
    shutil.copytree(os.path.join(work, "target"), os.path.join(work, "result"))
    for rel, data in pm["schema_files"].items():
        p = os.path.join(work, "result", rel)
        if data is None:
            if os.path.exists(p):
                os.remove(p)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(data)

    S = {}
    from .schema import SchemaError
    for name in ("base", "source", "target", "result"):
        if memo and name != "result":
            S[name] = memo["S"][name]
            continue
        try:
            S[name] = Snapshot(PROF[name], os.path.join(work, name), name, externals=ext[name])
        except AutoKeyClash:
            raise
        except Exception as e:
            label = {"base": "基线", "source": "来源", "target": "目标", "result": "合并后"}[name]
            raise EngineError(f"{label}的 proto 无法解析：{e}")
        for w in S[name].warnings:
            if w not in R["warnings"]:
                R["warnings"].append(w)
    if not S["target"].config_files():
        R["warnings"].append(f"目标中没有匹配 {patterns[0]} 的 config 文件，请检查路径配置")
    if not S["target"].versions() and (S["source"].versions() or S["base"].versions()):
        R["warnings"].append("目标中没有找到 XML 文件（来源中有），请检查 XML 路径")

    # ---- the merged proto as a real descriptor set
    val = Validator(S["result"].schema, os.path.join(work, "result"))
    desc_errors = list(val.errors)

    # ---- existing target data follows the merged proto
    try:
        mig = PM.migrate_data(S["result"], S["target"].schema, S["result"].schema, prof.config["root"])
    except AutoKeyClash:
        raise
    except Exception as e:
        raise EngineError(f"把目标已有的 config/XML 迁移到合并后的 proto 时失败：{e}")
    if mig:
        S["result"].save_dirty()
        S["result"] = Snapshot(prof, os.path.join(work, "result"), "result", externals=ext["target"])
    shutil.copytree(os.path.join(work, "result"), os.path.join(work, "target_mig"))

    issues, bfields = PM.semantic_checks(S["base"].schema, S["source"].schema, S["target"].schema,
                                         S["result"].schema, confirmed=list(opt.proto_overrides),
                                         skip_msgs={m for c in pm["conflicts"] for m in c.get("messages") or []})
    bfields = dict(bfields)
    bfields.update(PM.conflicted_fields(open_pc))
    blocked = {"fields": bfields, "messages": PM.conflicted_messages(open_pc, S["source"].schema, S["target"].schema)}
    proto_changes = [f"{rel}：{how}" for rel, how in pm["changes"]] + \
        PM.schema_changes(S["target"].schema, S["result"].schema)
    renamed = sum(1 for k, *_ in mig if k == "改名")
    if renamed:
        proto_changes.append(f"因 proto 字段改名，目标已有 config/XML 中同步改了 {renamed} 处字段名")
    for k, where, why in mig:
        if k == "删除":
            issues.append({"file": where, "level": "WARN", "msg": f"{where}：{why}"})

    log("计算来源的改动并应用到目标 ...")
    try:
        for n in ("base", "source", "result"):
            try:
                S[n].config                        # noqa: B018 (loads the config roots into the schema)
            except AutoKeyClash:
                raise
            except (SchemaError, ValueError) as e:
                lab = {"base": "基线", "source": "来源", "result": "目标"}[n]
                raise EngineError(f"读取{lab}的 config 或 XML 失败：{e}\n"
                                  f"通常是{lab}的 config/XML 与它自己的 proto 不一致，请先在对应分支上修正。")
        if memo:
            cs = memo["cs"]
        else:
            cs = CS.extract(S["base"], S["source"], meta={"name": opt.source})
            _MEMO.update(key=memo_key, val={"S": {k: S[k] for k in ("base", "source", "target")}, "cs": cs,
                                            "ext": ext, "prof_base": PROF["base"], "proto_rel": proto_rel,
                                            "export_warn": R.get("export_warn", []),
                                            "submodules": R.get("submodules", set()),
                                            "base_layout": base_layout})
        cs = dict(cs, ops=list(cs["ops"]))      # the cached list stays untouched
    except AutoKeyClash:
        raise
    except (SchemaError, ValueError) as e:
        raise EngineError(f"读取基线/来源的 config 或 XML 失败：{e}\n"
                          "通常是该分支的 config/XML 与它自己的 proto 不一致，请先在对应分支上修正。")

    # ---- whole config files added / deleted by the source (one message per file)
    file_ops, multi = [], S["result"].file_roots is not None
    if multi:
        keep = []
        tnames = set(S["result"].file_roots)
        for o in cs["ops"]:
            p = parse_path(o["path"])
            if o["src"] == "config" and len(p) == 1:
                name = p[0][1]
                if o["old"] is None and name in tnames:            # both added the same file: merge field-wise
                    for k, v in (dec(o["new"]) or {}).items():
                        keep.append(dict(o, id=f"{o['id']}.{k}", path=path_str([("f", name), ("f", k)]),
                                         old=None, new=enc(v)))
                    continue
                file_ops.append(o)
                continue
            keep.append(o)
        cs["ops"] = keep

    # ---- XML files the source changed that the target no longer has
    tv = S["target"].versions()
    xml_map = {}
    for it in opt.xml_map:
        if "=" not in it:
            raise EngineError(f"XML 落点 {it!r} 格式应为 来源XML=目标XML")
        k, v = it.split("=", 1)
        k, v = S["source"].xml_id(k.strip()), S["target"].xml_id(v.strip())
        if v not in tv:
            raise EngineError(f"XML 落点：目标中没有 {v}（目标中有：{', '.join(tv)}）")
        xml_map[k] = v
    missing = sorted({o["src"].split(":", 1)[1] for o in cs["ops"] if o["src"] != "config"} - set(tv) - set(xml_map))
    landing = []
    if missing:
        cand = S["target"].xml_id(opt.xml_candidate) if opt.xml_candidate else \
            next((v for v in reversed(tv) if is_versioned(v) and v not in prof.frozen), None)
        held = [o for o in cs["ops"] if o["src"] != "config" and o["src"].split(":", 1)[1] in missing]
        cs["ops"] = [o for o in cs["ops"] if o not in held]
        if cand and cand in tv:
            probe = Snapshot(prof, os.path.join(work, "target_mig"), "target", externals=ext["target"])
            probe.config                                   # noqa: B018
            dry = CS.apply(dict(cs, ops=held), probe, version_map={m: cand for m in missing}, blocked=blocked)
            how = {"applied": "可直接落位（当前值等于基线）", "already": "已一致（目标中已是来源的值）"}
            for r in dry["results"]:
                st_ = r.get("status")
                if st_ == "expanded":
                    continue
                kind = r.get("kind")
                verdict = how.get(st_) or {"PARENT_MISSING": "未找到同位置", "SCHEMA": "proto 不对应",
                                           "STRUCTURAL": "数组长度在目标中变了，无法按位置对应",
                                           "PROTO": "proto 冲突"}.get(kind, "目标当前值已改过，需人工判断")
                landing.append({"file": r["src"].split(":", 1)[1], "cand": cand, "path": r["path"],
                                "base_s": fmt(r.get("old")), "source_s": fmt(r.get("new")),
                                "cand_s": fmt(r.get("cur")) if "cur" in r else "—", "verdict": verdict,
                                "ok": st_ in ("applied", "already")})
        else:
            for o in held:
                landing.append({"file": o["src"].split(":", 1)[1], "cand": None, "path": o["path"],
                                "base_s": fmt(dec(o["old"])), "source_s": fmt(dec(o["new"])), "cand_s": "—",
                                "verdict": "目标中没有可供查找的版本目录", "ok": False})

    # ---- apply
    resolutions = {}
    for k, v in decisions.items():
        if k.startswith(("P", "F")):
            continue
        if v == "source":
            resolutions[k] = "feature"
        elif v in ("target", "both"):
            resolutions[k] = v
        elif isinstance(v, dict) and "value" in v:
            resolutions[k] = {"value": v["value"]}
    try:
        res = CS.apply(cs, S["result"], version_map=xml_map, resolutions=resolutions, blocked=blocked)
    except AutoKeyClash:
        raise
    except (SchemaError, ValueError) as e:
        raise EngineError(f"读取目标的 config 或 XML 失败：{e}")
    S["result"].save_dirty()
    # the result is checked when everything is decided: before that it is a mix of both sides
    undecided = bool(open_pc) or any(c["kind"] in RESOLVABLE for c in res["conflicts"])
    findings = [] if undecided else verify(
        Snapshot(prof, os.path.join(work, "target_mig"), "target", externals=ext["target"]),
        Snapshot(prof, os.path.join(work, "result"), "result", externals=ext["target"]), res)

    # ---- whole config files (after verify: these are not parameter changes)
    cdir = prof.config.get("dir", "")
    cdir_s = prof_s.config.get("dir", "")
    file_items = []
    for o in file_ops:
        name = parse_path(o["path"])[0][1]
        old, new = dec(o["old"]), dec(o["new"])
        if old is None:                                        # source added the file
            rel = S["source"].config_file_of(name)
            if rel:
                dst = os.path.join(work, "result", cdir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(work, "source", cdir_s, rel), dst)
                proto_changes.append(f"来源新增了 config 文件 {posixpath.join(cdir, rel)}，已生成")
            continue
        rel = S["base"].config_file_of(name)
        if not rel:
            continue
        relp = posixpath.join(cdir, rel)
        tfile = os.path.join(work, "target", cdir, rel)
        if not os.path.exists(tfile):
            continue                                           # gone on both sides
        bfile = os.path.join(work, "base", cdir_s if base_layout == "source" else cdir, rel)
        same_as_base = os.path.exists(bfile) and open(tfile, "rb").read() == open(bfile, "rb").read()
        fid = "F" + CS.conflict_key("file", relp, None, None, None)[:11]
        d = decisions.get(fid)
        if same_as_base or d == "source":
            os.remove(os.path.join(work, "result", cdir, rel))
            R["deleted"].append(relp)
        if not same_as_base:
            file_items.append({"id": fid, "cat": "file", "kind": "DELETE_MODIFY", "file": relp, "title": relp,
                               "desc": "来源删除了这个 config 文件，但目标修改过它",
                               "base_s": "（存在）", "source_s": "（已删除）", "target_s": "（已修改）",
                               "options": {"source": "删除这个文件", "target": "保留目标的文件"},
                               "choice": d if d in ("source", "target") else None,
                               "resolved": d in ("source", "target")})

    if any(not x["resolved"] for x in file_items):
        undecided, findings = True, []

    # ---- config files no message fits (e.g. files published for other teams): not merged, left as they are
    #      in the target; listed so the user knows
    unmapped = {}
    for n in ("base", "source", "target"):
        for rel_, why in (getattr(S[n], "unmapped", None) or {}).items():
            unmapped.setdefault(rel_, why)
    R["skipped"] = []
    for rel_, why in sorted(unmapped.items()):
        relp = posixpath.join(cdir, rel_)
        rd = lambda node, d_: (open(os.path.join(work, node, d_, rel_), "rb").read()
                               if os.path.exists(os.path.join(work, node, d_, rel_)) else None)
        bb = rd("base", cdir_s if base_layout == "source" else cdir)
        sb, tb = rd("source", cdir_s), rd("target", cdir)
        changed = "来源改过这个文件，" if sb != bb and sb != tb else ""
        R["skipped"].append(relp)
        R.setdefault("skip_notes", []).append(
            f"{relp}：没有对应的 proto，已跳过（保持目标中的原样）。{changed}如需合并请手工处理。")

    # ---- descriptor check of every merged config file
    if val.pool is not None and not desc_errors and not undecided:
        rs = S["result"]
        try:
            rs = Snapshot(prof, os.path.join(work, "result"), "result", externals=ext["target"])
            jfs = rs.config.files
        except AutoKeyClash:
            raise
        except Exception as e:
            jfs = []
            desc_errors.append(f"合并后的 config 无法读取：{e}")
        for jf in jfs:
            if rs.file_roots is not None:
                t = next((t for n, (r_, t) in rs.file_roots.items() if r_ == jf.rel), None)
            else:
                t = prof.config["root"]
            if not t:
                continue
            text = open(jf.path, encoding="utf-8").read()
            err = val.check_json(t, text)
            if err:
                findings.append(parse_finding(posixpath.join(cdir, jf.rel), t, err, text, S))

    # ---- changed files
    files = []
    for root, _, fs in os.walk(os.path.join(work, "result")):
        for f in fs:
            p = os.path.join(root, f)
            rel = os.path.relpath(p, os.path.join(work, "result")).replace(os.sep, "/")
            t = os.path.join(work, "target", rel)
            if not os.path.exists(t) or open(t, "rb").read() != open(p, "rb").read():
                files.append(rel)
    out_files = {}
    for rel, data in pm["output_files"].items():
        tf = os.path.join(work, "target", rel)
        same_t = os.path.exists(tf) and open(tf, "rb").read() == data
        has_open = any(c["file"] == rel for c in open_pc)
        if has_open:
            if opt.markers:
                out_files[rel] = data                # with conflict markers
            if rel not in files:
                files.append(rel)
        elif same_t and rel in files:
            files.remove(rel)
    files.sort()
    R["deleted"] += sorted(rel for rel, d in pm["schema_files"].items()
                           if d is None and os.path.exists(os.path.join(work, "target", rel))
                           and not any(c["file"] == rel for c in open_pc))

    # ---- classify
    items = [_proto_item(c) for c in pm["conflicts"]]
    manual, conflicts = [], []
    for c in res["conflicts"]:
        if c["kind"] == "SCHEMA" and ("proto 冲突" in c.get("detail", "") or "未解决的冲突" in c.get("detail", "")):
            c = dict(c, kind="PROTO")
        item = dict(c, base_s=pretty(dec(c["base"])), source_s=pretty(dec(c["feature"])),
                    target_s=pretty(dec(c["target"])), reason=Q.KIND_CN.get(c["kind"], c["reason"]))
        (conflicts if c["kind"] in RESOLVABLE else manual).append(item)
    for r in res["results"]:                              # resolved ones stay visible (so they can be changed)
        if r.get("status") == "resolved":
            key = CS.conflict_key(r.get("target_src", r["src"]), r["path"], r.get("old"), r.get("new"), r.get("cur"))
            conflicts.append({"key": key, "kind": "LIST" if all(isinstance(r.get(k_), list) for k_ in ("old", "new", "cur"))
                              else "VALUE", "src": r.get("target_src", r["src"]), "path": r["path"],
                              "base": enc(r.get("old")), "feature": enc(r.get("new")), "target": enc(r.get("cur")),
                              "base_s": pretty(r.get("old")), "source_s": pretty(r.get("new")),
                              "target_s": pretty(r.get("cur")),
                              "reason": "已按你的选择处理", "resolved": True, "final_s": pretty(r.get("final"))})
    for n, c in enumerate(conflicts, 1):
        c["id"] = f"C{n}"
    for n, c in enumerate(manual, 1):
        c["id"] = f"M{n}"
    for c in conflicts:
        old, new, cur = dec(c["base"]), dec(c["feature"]), dec(c["target"])
        bv = CS.both_value(old, new, cur)
        opts = {"source": c["source_s"], "target": c["target_s"]}
        merged_opts = False
        if c["kind"] == "LIST":
            spots = []
            va, na = merge3(old, new, cur, prefer="a", where=spots)
            vb, _ = merge3(old, new, cur, prefer="b")
            if va is not None and vb is not None:
                opts = {"source": pretty(va), "target": pretty(vb)}
                merged_opts = True
                shown_spots = "、".join(spots[:8]) + ("…" if len(spots) > 8 else "")
                c["reason"] = (f"两边都改了这个列表：两边各自改的元素已经都保留，只有 {na} 处两边改得不一样"
                               f"（基线中的位置：{shown_spots}），下面的选择只决定这几处")
        if bv is not None:
            opts["both"] = pretty(bv)
        d = decisions.get(c["key"])
        choice = d if isinstance(d, str) else ("value" if isinstance(d, dict) else None)
        where, title = c["src"], c["path"]
        if c["src"] == "config" and multi:                       # show the config file, not the virtual root
            p0 = parse_path(c["path"])
            rel = S["result"].config_file_of(p0[0][1]) if p0 else None
            if rel:
                where, title = posixpath.join(cdir, rel), path_str(p0[1:]) or c["path"]
        elif c["src"].startswith("xml:"):
            where = "XML " + c["src"][4:]
        desc = c["reason"]
        if bv is not None and c["kind"] in ("STRUCTURAL", "VALUE") and not merged_opts:
            desc = "两边都往这里加了内容，各加的不一样（可以“都保留”）"
        items.append({"id": c["key"], "cat": "param", "kind": c["kind"], "file": where, "title": title,
                      "_src": c["src"], "_path": c["path"], "_cfg_rel": rel if c["src"] == "config" and multi else None,
                      "_node_paths": c.get("node_paths"),
                      "desc": desc + (f"（{c['detail']}）" if c.get("detail") else ""),
                      "base_s": c["base_s"], "source_s": c["source_s"], "target_s": c["target_s"],
                      "options": opts, "both_value": enc(bv) if bv is not None else None,
                      "merged_opts": merged_opts,
                      "choice": choice, "resolved": bool(c.get("resolved")), "final_s": c.get("final_s"),
                      "num": c["id"]})
    items += file_items

    proto_conflicts = [{"file": c["file"], "level": "ERROR", "msg": c["msg"], "text": True} for c in open_pc] + \
        [dict(i, text=False) for i in issues if i["level"] == "ERROR"]
    proto_warns = [i for i in issues if i["level"] == "WARN"]
    for e in desc_errors:
        if not open_pc:
            proto_conflicts.append({"file": "descriptor", "level": "ERROR", "msg": f"合并后的 proto 不能组成合法的 descriptor：{e}",
                                    "text": False})
    problems = [f for f in findings if f["level"] in ("ERROR", "WARN")]
    infos = [f for f in findings if f["level"] in ("INFO", "OK")]
    done = []
    for r in res["results"]:
        if r.get("status") in ("applied", "resolved"):
            how = "自动合并" if r["status"] == "applied" else {"feature": "按选择：用来源", "target": "按选择：用目标",
                                                              "value": "按选择：指定值"}.get(r.get("choice"), "按选择")
            done.append({"src": r.get("target_src", r["src"]), "path": r["path"], "old_s": fmt(r.get("cur", r["old"])),
                         "new_s": fmt(r.get("final", r["new"])), "how": how})
    sync = [s for s in res["suggestions"] if s["status"] in ("suggested", "diverged")]

    R.update({
        "cs": cs, "pm": pm, "out_files": out_files, "files": files, "items": items,
        "conflicts": [c for c in conflicts if not c.get("resolved")], "manual": manual, "problems": problems,
        "infos": infos, "sync": sync, "proto_conflicts": proto_conflicts, "proto_warns": proto_warns,
        "proto_changes": proto_changes, "landing": landing, "xml_map": xml_map, "notes": R.get("skip_notes", []) + cs.get("notes", []),
        "ext_used": {n: dict(S[n].resolver.used) for n in NODES if S[n].resolver},
        "done": done,
        "n_applied": sum(1 for r in res["results"] if r.get("status") == "applied"),
        "n_resolved": sum(1 for r in res["results"] if r.get("status") == "resolved") +
        sum(1 for c in pm["conflicts"] if c.get("resolved")) + sum(1 for x in file_items if x["resolved"]),
        "already": sum(1 for r in res["results"] if r.get("status") == "already"),
        "config_roots": ({n: t for n, (r_, t) in S["result"].file_roots.items()} if S["result"].file_roots
                         else {"（全部 config）": prof.config["root"]}),
    })
    R["open"] = [x for x in items if not x["resolved"]]
    R["checked"] = not undecided
    R["regen"] = generated_files(repo, tgt, [f for f in files + R["deleted"] if f.endswith(".proto")])
    # where each output file is found in the source layout (for the side-by-side view)
    src_rel = {}
    tp, sp = prof.proto["dir"].strip("/"), prof_s.proto["dir"].strip("/")
    tc, sc = cdir.strip("/"), cdir_s.strip("/")
    for rel in files:
        for a, b in ((tp, sp), (tc, sc)):
            if a != b and a and rel.startswith(a + "/"):
                src_rel[rel] = (b + "/" if b else "") + rel[len(a) + 1:]
        if rel not in src_rel and rel.endswith(".xml"):
            v = S["target"].xml_id(rel)
            if v in S["source"].versions():
                src_rel[rel] = os.path.relpath(S["source"].xml_path(v), S["source"].root).replace(os.sep, "/")
    R["src_rel"] = src_rel
    log("定位各分支中的行号 ...")
    try:
        _locate_items(R, S, work, cdir, cdir_s, base_layout, xml_map, multi, tp, sp)
    except Exception as e:                       # line numbers are a help, never a reason to fail
        log(f"（定位行号失败：{e}）")
    log("计算完成")

    roots = None if S["result"].file_roots is None else list(S["result"].file_roots.values())

    def recheck():
        """the same checks on the files as they are now (after the user edited some) -> [finding], those about the
        proto itself with "proto": True. Not done: MERGE_CHECKS"""
        root = os.path.join(work, "result")
        try:
            rs = Snapshot(prof, root, "result", externals=ext["target"])
            v = Validator(rs.schema, root)
            iss, _ = PM.semantic_checks(S["base"].schema, S["source"].schema, S["target"].schema, rs.schema,
                                        confirmed=list(opt.proto_overrides),
                                        skip_msgs={m for c in pm["conflicts"] for m in c.get("messages") or []})
            out = [dict(i, proto=True) for i in iss if i["level"] == "ERROR"]
            out += [{"level": "ERROR", "file": "descriptor", "proto": True,
                     "msg": f"合并后的 proto 不能组成合法的 descriptor：{e}"} for e in v.errors]
            out += [f for f in verify(Snapshot(prof, os.path.join(work, "target_mig"), "target", externals=ext["target"]),
                                      rs) if f["level"] in ("ERROR", "WARN")]
            # which message a file is comes from the merge: a file that can't be read any more fits none
            for rel, t in ([(rel, prof.config["root"]) for rel in rs.config_files()] if roots is None else roots):
                with open(os.path.join(root, cdir, rel), encoding="utf-8") as fh:
                    text = fh.read()
                err = v.check_json(t, text)
                if err:
                    out.append(parse_finding(posixpath.join(cdir, rel), t, err, text, dict(S, result=rs)))
                elif rel in rs.unmapped:
                    out.append({"level": "ERROR", "code": "EDIT", "msg": f"{posixpath.join(cdir, rel)}：{rs.unmapped[rel]}"})
            for x in rs.versions():
                rs.xml(x)
        except Exception as e:                   # whatever was typed: it is a finding, not a crash
            return [{"level": "ERROR", "code": "EDIT", "msg": f"文件无法读取：{e}"}]
        return out
    R["recheck"], R["markers"] = recheck, opt.markers
    R["blocking"] = bool(R["open"] or manual or proto_conflicts or any(f["level"] == "ERROR" for f in problems))
    return R


def _node_path(segs, sch_a, msg_a, sch_b, msg_b):
    """a path written with the merged proto's field names -> the same path with node b's field names
    (fields are matched by number, so a field renamed in one branch is still found in that branch's file)"""
    out, i = [], 0
    while i < len(segs):
        kind, name = segs[i]
        if kind != "f" or msg_a is None or msg_b is None:
            out.append(segs[i])
            i += 1
            continue
        try:
            fa = msg_a.field(name)
        except Exception:
            return out + segs[i:]
        fb = msg_b.by_number.get(fa.number)
        if fb is None:
            return out + segs[i:]
        out.append(("f", fb.json_name or fb.name))
        i += 1
        if i < len(segs) and segs[i][0] in ("k", "i"):
            out.append(segs[i])
            i += 1
            if fa.is_map:
                va, vb = fa.map_entry.by_number.get(2), fb.map_entry.by_number.get(2) if fb.is_map else None
                fa, fb = va, vb
                if fa is None or fb is None:
                    return out + segs[i:]
        try:
            msg_a = sch_a.sub(fa) if fa.is_message else None
            msg_b = sch_b.sub(fb) if fb.is_message else None
        except Exception:
            msg_a = msg_b = None
    return out


def _locate_items(R, S, work, cdir, cdir_s, base_layout, xml_map, multi, tp, sp):
    """x["loc"] = {node: (repo-relative file, line or None, exact)} for every item; x["out_rel"] = output file"""
    from . import locate as L
    cache = {}

    def text(p):
        if p not in cache:
            cache[p] = open(p, "rb").read().decode("utf-8", "replace") if os.path.isfile(p) else None
        return cache[p]

    def rel_of(node, p):
        return os.path.relpath(p, os.path.join(work, node)).replace(os.sep, "/")

    cdirs = {"source": cdir_s, "target": cdir, "result": cdir, "base": cdir_s if base_layout == "source" else cdir}
    for x in R["items"]:
        loc = {}
        if x["cat"] == "param":
            src, path = x.get("_src") or "", x.get("_path") or x["title"]
            for node in ("base", "source", "target", "result"):
                path = (x.get("_node_paths") or {}).get(node) or x.get("_path") or x["title"]
                if src == "config":
                    segs = parse_path(path)
                    if multi:
                        rel = x.get("_cfg_rel")
                        cands = [os.path.join(work, node, cdirs[node], rel)] if rel else []
                        segs = segs[1:] if rel else segs
                        try:
                            ta = next(t_ for r_, t_ in S["result"].file_roots.values() if r_ == rel)
                            tb = next(t_ for r_, t_ in (S[node].file_roots or {}).values() if r_ == rel)
                            segs = _node_path(segs, S["result"].schema, S["result"].schema.message(ta),
                                              S[node].schema, S[node].schema.message(tb))
                        except Exception:
                            pass
                    else:
                        d = os.path.join(work, node, cdirs[node])
                        cands = [os.path.join(d, f) for f in sorted(os.listdir(d))] if os.path.isdir(d) else []
                    hit = None
                    for p in cands:
                        t = text(p)
                        if t is None:
                            continue
                        ln, ok, end = L.json_span(t, segs)
                        if ok or (hit is None and len(cands) == 1):
                            hit = (rel_of(node, p), ln, ok, end)
                        if ok:
                            break
                    if hit:
                        loc[node] = hit
                elif src.startswith("xml:"):
                    v = src.split(":", 1)[1]
                    sn = S.get(node if node != "result" else "result")
                    vv = xml_map.get(v, v) if node in ("target", "result") else v
                    try:
                        p = sn.xml_path(vv)
                    except Exception:
                        continue
                    t = text(p)
                    if t is not None:
                        ln, ok, end = L.xml_span(t, path)
                        loc[node] = (rel_of(node, p), ln, ok, end)
        elif x["cat"] == "proto":
            rel_t = x["file"]
            rel_s = (sp + "/" + rel_t[len(tp) + 1:]) if tp != sp and tp and rel_t.startswith(tp + "/") else rel_t
            for node, rel, key in (("base", rel_s, "base_s"), ("source", rel_s, "source_s"), ("target", rel_t, "target_s"),
                                   ("result", rel_t, "target_s")):
                if node == "base" and base_layout == "target":
                    rel = rel_t
                t = text(os.path.join(work, node, rel))
                if node == "result":
                    data = R["out_files"].get(rel_t)
                    t = data.decode("utf-8", "replace") if data is not None else t
                if t is None:
                    continue
                snip = x.get(key) or x.get("target_s") or x.get("source_s")
                loc[node] = (rel, L.text_line(t, snip), True, None)
        else:
            loc = {n: (x["file"], None, True, None) for n in ("source", "target")}
        x["loc"] = loc
        x["out_rel"] = loc.get("result", loc.get("target", (x["file"],)))[0]


GEN_SUFFIX = (".pb.h", ".pb.cc", ".pb.c", ".pb-c.h", ".pb-c.c", "_pb2.py", "_pb2_grpc.py", "_pb2.pyi", ".pb.go",
              ".pb.swift", "Pb.java", ".java", ".cs", ".pb.ts", "_pb.js", "_pb.d.ts")
DESC_EXT = (".desc", ".protoset", ".pb", ".dsc")


def generated_files(repo, sha, changed_protos):
    """files in the target that were generated from the changed protos (code, descriptor sets) and are committed:
    they no longer match the merged proto and have to be generated again -> ["path（由 X.proto 生成）"]"""
    if not changed_protos:
        return []
    try:
        names = Q.git(repo, "ls-tree", "-r", "--name-only", sha).splitlines()
    except RuntimeError:
        return []
    stems = {}
    for p in changed_protos:
        stem = posixpath.splitext(posixpath.basename(p))[0]
        stems.setdefault(stem, p)
        stems.setdefault(stem.replace("_", "").lower(), p)         # Java / C# class names: AppCommon.java
    out = []
    for n in names:
        base = posixpath.basename(n)
        if n.endswith(".proto"):
            continue
        if base.lower().endswith(DESC_EXT) and not base.lower().endswith((".pb.h", ".pb.cc")):
            if base.lower().endswith(".pb") and not any(x in n.lower() for x in ("desc", "proto", "schema")):
                continue
            out.append(f"{n}（descriptor 集合，包含全部 proto）")
            continue
        for suf in GEN_SUFFIX:
            if base.endswith(suf):
                stem = base[: -len(suf)]
                src = stems.get(stem) or (stems.get(stem.replace("_", "").lower()) if suf in ("Pb.java", ".java", ".cs")
                                          else None)
                if src and (suf not in (".java", ".cs") or "/generated" in n.lower() or "/gen" in n.lower()
                            or stem.replace("_", "").lower() in stems):
                    out.append(f"{n}（由 {posixpath.basename(src)} 生成）")
                break
    return out


def file_texts(R, rel):
    """(base, source, target, merged) text of one file for side-by-side display; None = file absent"""
    def rd(node):
        p = os.path.join(R["work"], node, R.get("src_rel", {}).get(rel, rel) if node in ("base", "source") else rel)
        if not os.path.exists(p):
            return None
        return open(p, "rb").read().decode("utf-8", "replace")
    merged = R["out_files"].get(rel)
    merged = merged.decode("utf-8", "replace") if merged is not None else rd("result")
    if rel in R["deleted"]:
        merged = None
    return rd("base"), rd("source"), rd("target"), merged


# ======================================================================= save
def save(R, out, decisions=None):
    """write merged files (repo/, keeping repo-relative paths), report, decisions and change list into out."""
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    repo_out = os.path.join(out, "repo")
    tmp = os.path.join(out, ".repo_new")
    shutil.rmtree(tmp, ignore_errors=True)
    for rel in R["files"]:
        data = R["out_files"].get(rel)
        if data is None:
            p = os.path.join(R["work"], "result", rel)
            if not os.path.exists(p):
                continue
            data = open(p, "rb").read()
        dst = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as fh:
            fh.write(data)
    shutil.rmtree(repo_out, ignore_errors=True)
    if os.path.isdir(tmp):
        os.replace(tmp, repo_out)
    else:
        os.makedirs(repo_out, exist_ok=True)
    ctx = dict(R)
    ctx["repo_out"] = repo_out
    typed = {x["id"] for x in R["items"] if x.get("choice") == "edit"}
    ctx["conflicts"] = [c for c in R["conflicts"] if c["key"] not in typed]
    ctx["notes"] = list(R.get("notes", [])) + [f"需要重新生成（由 proto 生成并提交在仓库里，已和合并后的 proto 对不上）：{g}"
                                               for g in R.get("regen", [])] + \
        [f"手动修改过：{rel}" for rel in R.get("edited", [])]
    n = R["nodes"]
    ctx["nodes"] = {"来源": f"{n['source'][0]}  →  {n['source'][2]}", "目标": f"{n['target'][0]}  →  {n['target'][2]}",
                    "基线": n["base"][2] + ("（自动计算的分叉点）" if n["base"][0].startswith("（") else f"（{n['base'][0]}）")}
    html_path = os.path.join(out, "需要人工判断.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(Q.render_html(ctx))
    dec_path = os.path.join(out, "决议.yaml")
    write_decisions(dec_path, R, decisions or {})
    with open(os.path.join(out, "改动清单.json"), "w", encoding="utf-8") as fh:
        json.dump(R["cs"], fh, ensure_ascii=False, indent=2)
    if R["deleted"]:
        with open(os.path.join(out, "应删除的文件.txt"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(R["deleted"]) + "\n")
    return {"repo": repo_out, "html": html_path, "decisions": dec_path}


# ======================================================================= decisions file
def write_decisions(path, R, decisions):
    try:
        import yaml
    except ImportError:
        yaml = None
    rows = []
    for it in R["items"]:
        d = decisions.get(it["id"])
        choice, value = None, None
        if isinstance(d, str):
            choice = d
        elif isinstance(d, dict):
            if "text" in d:
                choice, value = "text", d["text"]
            else:
                choice, value = "value", d.get("value")
        rows.append({"id": it["id"], "类别": {"proto": "proto", "param": "参数", "file": "文件"}[it["cat"]],
                     "位置": it["file"], "内容": it["title"], "说明": it["desc"],
                     "可选": "/".join(it["options"]), "choice": choice, "value": value})
    head = ("# 冲突决议：choice 填 source（用来源）/ target（用目标）/ both（都保留，仅“可选”中有 both 的项）\n"
            "#           value（参数用下面 value 的值）/ text（proto 用下面 value 的文本）\n"
            "# 命令行重新运行时加：--decisions \"" + path + "\"；桌面程序中可直接点选\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(head)
        if not rows:
            fh.write("[]\n")
        elif yaml:
            fh.write(yaml.safe_dump(rows, allow_unicode=True, sort_keys=False, width=200))
        else:
            fh.write(json.dumps(rows, ensure_ascii=False, indent=2))


def load_decisions(path, R=None):
    """决议.yaml -> decisions dict (ids are stable across runs of the same three nodes)"""
    if not path:
        return {}
    if not os.path.exists(path):
        raise EngineError(f"找不到决议文件 {path}")
    items = _load_yaml_or_json(path) or []
    out = {}
    for it in items:
        ch = it.get("choice")
        if ch is None or ch == "":
            continue
        ch = str(ch).strip().lower()
        key = it.get("id") or it.get("key")
        if not key:
            continue
        if ch in ("source", "来源", "feature"):
            out[key] = "source"
        elif ch in ("target", "目标"):
            out[key] = "target"
        elif ch in ("both", "都保留"):
            out[key] = "both"
        elif ch in ("value", "值"):
            out[key] = {"value": it.get("value")}
        elif ch in ("text", "文本"):
            out[key] = {"text": it.get("value") or ""}
        else:
            raise EngineError(f"决议文件中 {key} 的 choice={ch!r} 无法识别（应为 source / target / both / value / text）")
    return out
