"""Commit a merge result to a branch of the user's repository, without touching anything else.

The commit is built with an index of its own on top of the branch's last commit, so neither the user's index nor other
branches are involved. When the branch is checked out somewhere, the changed files there are updated too, but only
if none of them has local changes. Nothing is ever pushed.
"""
import os
import posixpath
import subprocess
import time
import tempfile

from .gitio import NOWIN


class WriteError(Exception):
    pass


def _run(repo, *args, env=None, data=None, ok=(0,)):
    for wait in (.1, .2, .4, .8, 0):
        r = subprocess.run(["git", "--literal-pathspecs", "-C", repo, "-c", "core.quotepath=false", *args], input=data,
                           capture_output=True, env=dict(os.environ, GIT_TERMINAL_PROMPT="0", **(env or {})),
                           creationflags=NOWIN)
        if r.returncode in ok or not wait or b"index.lock" not in r.stderr:
            break
        time.sleep(wait)                         # git is busy in a terminal in this folder: again in a moment
    if r.returncode not in ok:
        raise WriteError(f"git {args[0]} 失败：{r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


def _paths(names):
    return "\0".join(names).encode("utf-8")


def _sha(repo, ref):
    return _run(repo, "rev-parse", "--verify", "-q", ref + "^{commit}", ok=(0, 1, 128)).strip()


def _tree(repo, commit):
    """{path: (mode, blob)} (a submodule has mode 160000)"""
    out = {}
    for row in _run(repo, "ls-tree", "-r", "-z", commit).split("\0"):
        if row:
            meta, _, path = row.partition("\t")
            mode, _, blob = meta.split()
            out[path] = (mode, blob)
    return out


def _files(root):
    out = set()
    for d, _, names in os.walk(root):
        rel = os.path.relpath(d, root).replace("\\", "/")
        out.update(n if rel == "." else posixpath.join(rel, n) for n in names)
    return out


def local_branch(repo, name):
    """(branch, commit it is at or would be created at): origin/x stands for the local branch x"""
    name = (name or "").strip()
    sha = _sha(repo, "refs/heads/" + name)
    if sha:
        return name, sha
    remote = _sha(repo, "refs/remotes/" + name)
    if remote and "/" in name:
        short = name.split("/", 1)[1]
        return short, _sha(repo, "refs/heads/" + short) or remote
    return name, ""


def _checked_out(repo, branch):
    """the folder that has the branch checked out, or None"""
    where = None
    for line in _run(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            where = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return where
    return None


def plan(R, repo, kind, branch, other_paths=False):
    """what writing the result R to a branch would do; raises WriteError when it can't be done safely.
    kind: "target" / "source" (the branch of that node), "other" (another existing one), "new" (made from the target)
    other_paths: the two nodes keep their files in different folders"""
    if R["open"]:
        raise WriteError(f"还有 {len(R['open'])} 项没有选择。全部选完才能写回分支。")
    src, tgt, base = (R["nodes"][k][1] for k in ("source", "target", "base"))
    branch = branch.strip()
    if not branch:
        raise WriteError("请填写分支名。")
    if kind == "new":
        if _run(repo, "check-ref-format", "--branch", branch, ok=(0, 1, 128)).strip() != branch:
            raise WriteError(f"“{branch}”不能用作分支名。")
        if _sha(repo, "refs/heads/" + branch):
            raise WriteError(f"分支 {branch} 已经存在。请换个名字，或者选「其他已有分支」。")
        parent, old = tgt, ""
    else:
        branch, parent = local_branch(repo, branch)
        if not parent:
            raise WriteError(f"没有找到分支 {branch}。")
        old = _sha(repo, "refs/heads/" + branch)
    if kind == "source" and other_paths:
        raise WriteError("两个分支的文件放在不同的目录，合并结果是按合入目标的目录写的，不能写回改动来源的分支。")

    trees = {k: _tree(repo, c) for k, c in (("source", src), ("target", tgt), ("base", base), ("branch", parent))}
    result, work = os.path.join(R["work"], "result"), R["work"]
    if kind == "source":
        # the source branch lacks what only the target changed: every merged file goes there
        write = sorted((_files(result) & set(trees["target"])) | set(R["files"]))
        gone = {p for p in _files(os.path.join(work, "source")) if p in trees["source"]
                and trees["base"].get(p) == trees["source"][p] and p not in trees["target"]}
        remove = sorted((gone | set(R["deleted"])) - set(write))
        same_as = trees["source"]
    else:
        write, remove, same_as = sorted(R["files"]), sorted(R["deleted"]), trees["target"]
    write = [p for p in write if os.path.isfile(os.path.join(result, p))]
    links = [p for p, (mode, _) in trees["branch"].items() if mode == "160000"]
    inside = [p for p in write + remove if any(p.startswith(x + "/") for x in links)]
    if inside:
        raise WriteError("下面的文件在子模块里，要到子模块自己的仓库中提交：\n" + "\n".join(inside[:20]))
    lost = [p for p in write + remove if trees["branch"].get(p) != same_as.get(p)]
    if lost:
        what = "参与合并的版本" if old else "合入目标"
        raise WriteError(f"分支 {branch} 上的这些文件和{what}不一样，写回会盖掉那里的改动，所以没有写：\n"
                         + "\n".join(lost[:20]) + ("\n…" if len(lost) > 20 else "")
                         + "\n\n如果这个分支刚有更新，先点「刷新」重新合并，再写回。")

    fd, index = tempfile.mkstemp(prefix="cfgmerge_index_")
    os.close(fd)
    os.remove(index)                           # git wants to create it
    env = {"GIT_INDEX_FILE": index}
    try:
        _run(repo, "read-tree", parent, env=env)
        if write:
            # line endings follow the repository's own settings, exactly like a normal git add
            _run(repo, "--work-tree=" + result, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                 env=dict(env, GIT_DIR=_run(repo, "rev-parse", "--absolute-git-dir").strip()), data=_paths(write))
        here = [p for p in remove if p in trees["branch"]]
        if here:
            _run(repo, "update-index", "--force-remove", "-z", "--stdin", env=env, data=_paths(here))
        tree = _run(repo, "write-tree", env=env).strip()
    finally:
        for p in (index, index + ".lock"):
            if os.path.exists(p):
                os.remove(p)
    row = _run(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-status", parent, tree).split("\0")
    changes = list(zip(row[::2], row[1::2]))
    if not changes:
        raise WriteError(f"分支 {branch} 上已经是合并后的内容，没有需要提交的改动。")
    extra = {p for _, p in changes} - set(write) - set(remove)
    if extra:
        raise WriteError("内部检查没通过：提交会改到合并以外的文件，已停止。\n" + "\n".join(sorted(extra)[:20]))

    folder = _checked_out(repo, branch) if old else None
    if folder:
        git_dir = _run(folder, "rev-parse", "--absolute-git-dir").strip()
        if any(os.path.exists(os.path.join(git_dir, x)) for x in
               ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")):
            raise WriteError(f"{folder} 里有没做完的 merge / rebase，请先处理完。")
        dirty = [x[3:] for x in _run(folder, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", "--",
                                     *[p for _, p in changes]).split("\0") if x]
        dirty += [p for s, p in changes if s == "A" and p not in dirty and os.path.exists(os.path.join(folder, p))]
        if dirty:
            raise WriteError(f"分支 {branch} 正在 {folder} 中使用，下面的文件有没提交的改动，写回会覆盖它们。"
                             "请先提交或还原：\n" + "\n".join(dirty[:20]))
    return {"repo": repo, "branch": branch, "parent": parent, "old": old, "tree": tree, "changes": changes,
            "folder": folder}


def commit(p, message):
    """-> (commit id, a note when the checked-out files could not be updated)"""
    if not message.strip():
        raise WriteError("请填写提交说明。")
    sha = _run(p["repo"], "commit-tree", p["tree"], "-p", p["parent"], "-F", "-",
               data=message.strip().encode("utf-8") + b"\n").strip()
    # only if the branch is still where the plan found it ("" = it must not exist)
    _run(p["repo"], "update-ref", "-m", "cfgmerge: 写回合并结果", "refs/heads/" + p["branch"], sha, p["old"] or "0" * 40)
    if p["folder"]:
        try:
            files = [f for s, f in p["changes"] if s != "D"]
            gone = [f for s, f in p["changes"] if s == "D"]
            for args, names in ((("checkout", "HEAD"), files), (("rm", "-q", "-f"), gone)):
                if names:
                    _run(p["folder"], *args, "--pathspec-from-file=-", "--pathspec-file-nul", data=_paths(names))
        except WriteError as e:
            return sha, f"已经提交，但 {p['folder']} 里的文件没能全部更新（可能被别的程序占用）：\n{e}"
    return sha, ""
