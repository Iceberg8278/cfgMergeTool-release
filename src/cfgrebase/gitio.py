"""Reading one node's files out of git, including what plain `git archive` leaves out:

* submodules: a submodule directory is only a pointer ("this folder is repository X at commit Y"); its files are
  taken from that repository (the local clone's .git/modules, a checked-out submodule, or the submodule's URL,
  downloading only that commit's history)
* Git LFS: a large file stored with LFS is a 3-line pointer in git; the real content comes from the local LFS
  store, or `git lfs smudge` (needs git-lfs; downloads from the LFS server)
"""
import fnmatch
import os
import posixpath
import re
import subprocess

from . import quick as Q

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LFS_HEAD = b"version https://git-lfs.github.com/spec/v1"


def _run(args, cwd=None, data=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(args, cwd=cwd, input=data, capture_output=True, env=env, creationflags=NOWIN)


def _has_commit(repo, sha):
    return _run(["git", "-C", repo, "cat-file", "-e", sha + "^{commit}"]).returncode == 0


def submodules(repo, sha):
    """-> [(path, name, url, commit)] of the submodules recorded at `sha`"""
    out = []
    try:                                  # the listing Q.export() has just read (cached): mostly no submodule at all
        if b"160000 commit " not in Q.git(repo, "ls-tree", "-r", "-z", sha, binary=True):
            return out
    except RuntimeError:
        pass
    r = _run(["git", "-C", repo, "ls-tree", "-r", sha])
    links = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[0] == "160000":
            links[path] = parts[2]
    if not links:
        return out
    r = _run(["git", "-C", repo, "show", f"{sha}:.gitmodules"])
    conf = r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
    mods, cur = {}, None
    for line in conf.splitlines():
        m = re.match(r'\s*\[submodule\s+"(.+)"\]', line)
        if m:
            cur = mods.setdefault(m.group(1), {})
            continue
        m = re.match(r"\s*(path|url)\s*=\s*(.+?)\s*$", line)
        if m and cur is not None:
            cur[m.group(1)] = m.group(2)
    by_path = {v.get("path"): (k, v.get("url")) for k, v in mods.items()}
    for path, commit in links.items():
        name, url = by_path.get(path, (path, None))
        out.append((path, name, url, commit))
    return out


def _resolve_url(repo, url):
    """relative submodule URLs (../x.git) are relative to the main repository's remote"""
    if not url or not url.startswith(("./", "../")):
        return url
    r = _run(["git", "-C", repo, "config", "--get", "remote.origin.url"])
    base = r.stdout.decode().strip() if r.returncode == 0 else repo
    if re.match(r"^[\w.-]+@[\w.-]+:", base):                     # git@host:group/repo.git
        host, _, p = base.partition(":")
        return host + ":" + posixpath.normpath(posixpath.join(p, url))
    if "://" in base:
        pre, _, p = base.partition("://")
        host, _, p = p.partition("/")
        return f"{pre}://{host}/" + posixpath.normpath(posixpath.join(p, url))
    return os.path.normpath(os.path.join(base, url))


def submodule_repo(repo, name, path, url, commit, log=print):
    """a local git dir that contains `commit` of the submodule, or raises RuntimeError with the reason"""
    cands = []
    r = _run(["git", "-C", repo, "rev-parse", "--git-common-dir"])
    if r.returncode == 0:
        gd = r.stdout.decode().strip()
        gd = gd if os.path.isabs(gd) else os.path.join(repo, gd)
        cands.append(os.path.join(gd, "modules", name))
        cands.append(os.path.join(gd, "modules", path))
    cands.append(os.path.join(repo, path))                          # a checked-out submodule
    for c in cands:
        if os.path.isdir(c) and _has_commit(c, commit):
            return c
    full = _resolve_url(repo, url)
    if not full:
        raise RuntimeError(f"子模块 {path} 在 .gitmodules 里没有记录地址")
    from .engine import local_repo, EngineError
    try:
        d = local_repo(full, log=log, fetch=False)
    except EngineError as e:
        raise RuntimeError(str(e))
    if not _has_commit(d, commit):
        log(f"正在下载子模块 {path} 的提交 {commit[:8]} …")
        r = _run(["git", "-C", d, "fetch", "-q", "--no-tags", "--filter=blob:none", "origin", commit])
        if r.returncode != 0 or not _has_commit(d, commit):         # server refuses a bare commit id
            r = _run(["git", "-C", d, "fetch", "-q", "--no-tags", "--filter=blob:none", "origin",
                      "+refs/heads/*:refs/heads/*"])
    if not _has_commit(d, commit):
        err = r.stderr.decode("utf-8", "replace").strip()[-300:] if r.returncode else ""
        raise RuntimeError(f"子模块 {path}（{full}）里找不到提交 {commit[:8]}。{err}")
    return d


def lfs_fix(repo, root, files, log=print):
    """replace Git LFS pointer files below root by their real content -> [problems]"""
    problems = []
    gd, asked = None, False
    for rel in files:
        p = os.path.join(root, rel)
        try:
            with open(p, "rb") as fh:
                head = fh.read(200)
        except OSError:
            continue
        if not head.startswith(LFS_HEAD):
            continue
        if not asked:                     # only when there is an LFS file at all
            asked = True
            r = _run(["git", "-C", repo, "rev-parse", "--git-common-dir"])
            if r.returncode == 0:
                gd = r.stdout.decode().strip()
                gd = gd if os.path.isabs(gd) else os.path.join(repo, gd)
        with open(p, "rb") as fh:
            ptr = fh.read()
        m = re.search(rb"oid sha256:([0-9a-f]{64})", ptr)
        data = None
        if m and gd:
            oid = m.group(1).decode()
            local = os.path.join(gd, "lfs", "objects", oid[:2], oid[2:4], oid)
            if os.path.isfile(local):
                data = open(local, "rb").read()
        if data is None:
            log(f"正在从 LFS 取 {rel} …")
            r = _run(["git", "-C", repo, "lfs", "smudge", "--", rel], data=ptr)
            if r.returncode == 0 and not r.stdout.startswith(LFS_HEAD):
                data = r.stdout
            else:
                err = r.stderr.decode("utf-8", "replace").strip()
                why = "没有安装 git-lfs（请安装 Git LFS）" if "lfs" in err and ("not a git command" in err or
                                                                         "不是" in err) else err[-300:]
                problems.append(f"{rel} 是 Git LFS 管理的文件，取不到真实内容：{why}")
                continue
        with open(p, "wb") as fh:
            fh.write(data)
    return problems


def export_node(repo, sha, patterns, dest, log=print):
    """export the files of one node (submodules and LFS included) -> list of problems (warnings)"""
    picked = Q.export(repo, sha, patterns, dest)
    problems = lfs_fix(repo, dest, picked, log)
    export_node.last_submodules = []
    for path, name, url, commit in submodules(repo, sha):
        sub_pats = ["*.proto"]                       # its protos (for imports) + whatever the paths point into
        for pt in patterns:
            if pt.startswith(path + "/"):
                sub_pats.append(pt[len(path) + 1:])
            elif fnmatch.fnmatchcase(path + "/x", pt.rsplit("/", 1)[0] + "/x") and "*" in pt:
                sub_pats.append(pt.rsplit("/", 1)[-1])
        try:
            sub = submodule_repo(repo, name, path, url, commit, log)
        except RuntimeError as e:
            if any(pt.startswith(path + "/") for pt in patterns):
                problems.append(f"{e}。请把子模块 {path} 当作依赖包加入（文件夹或压缩包）")
            continue
        sub_dest = os.path.join(dest, path)
        got = Q.export(sub, commit, sorted(set(sub_pats)), sub_dest)
        problems += lfs_fix(sub, sub_dest, got, log)
        if got:
            export_node.last_submodules.append(path)
    return problems
