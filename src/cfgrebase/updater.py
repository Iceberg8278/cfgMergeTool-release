"""Check for a newer version of this tool, and update it.

The tool is a git checkout: check() fetches the upstream of the current branch and counts the commits this copy does
not have; update() is `git pull --ff-only`, so it never merges and never overwrites files changed here (git refuses).
git never opens a window and never asks for a password: without access the check just says so.
A copy unpacked from GitHub's ZIP has no .git: launcher/version.txt tells its commit, check() prepares a git directory
for it in .runtime, and update() moves that to .git, which makes the folder an ordinary checkout.
"""
import os
import re
import subprocess
import sys

from .gitio import NOWIN

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FETCH_S, PULL_S = 30, 180
# for a ZIP copy: the public repository made by tools/publish.py, which needs no sign-in
URLS = ("https://github.com/Iceberg8278/cfgMergeTool-release.git",)
VERSION = os.path.join("launcher", "version.txt")
ZIP_GIT = os.path.join(ROOT, ".runtime", "update.git")


def _is_checkout():
    return os.path.exists(os.path.join(ROOT, ".git"))


def _git(*args, timeout=15):
    """(exit code, stdout, stderr); exit code None when git did not run"""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", LC_ALL="C")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=8")
    try:
        where = [] if _is_checkout() else ["--git-dir=" + ZIP_GIT, "--work-tree=" + ROOT]
        r = subprocess.run(["git", "-C", ROOT, *where, *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                           env=env, creationflags=NOWIN)
    except FileNotFoundError:
        return None, "", "没有找到 git"
    except subprocess.TimeoutExpired:
        return None, "", f"git {args[0]} 超过 {timeout} 秒没有完成"
    except OSError as e:
        return None, "", str(e)
    return r.returncode, r.stdout.decode("utf-8", "replace").strip(), r.stderr.decode("utf-8", "replace").strip()


def _reason(err):
    lines = [x.strip() for x in err.splitlines() if x.strip()]
    return lines[0] if lines else "没有回应"


def relaunch(argv):
    """start the program again; through the launcher when the update brought other packages than the running ones"""
    frozen = getattr(sys, "frozen", False)
    # the launcher keeps Python in <12 hex digits of the lock file>/python
    m = re.search(r"[\\/]([0-9a-f]{12})[\\/]python[\\/]", sys.executable)
    if m and not frozen:
        name = "windows-x86_64.lock" if sys.platform == "win32" else "linux-x86_64.lock"
        try:
            with open(os.path.join(ROOT, "launcher", name), encoding="utf-8") as f:
                new = f.readline().split()[1]
        except (OSError, IndexError):
            new = m[1]
        if new != m[1]:
            return launch()
    subprocess.Popen([sys.executable, *(["-s", "-E"] if m and not frozen else []), os.path.abspath(argv[0]), *argv[1:]])


def launch():
    """the launcher installs what is missing, then opens the program"""
    if sys.platform == "win32":
        os.startfile(os.path.join(ROOT, "Run-Windows.bat"))
    else:
        subprocess.Popen(["sh", os.path.join(ROOT, "launcher", "start.sh")], cwd=ROOT, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, start_new_session=True)


def _prepare_zip():
    """the git directory of a ZIP copy: its branch at the commit the ZIP was made from. Changes no file of the tool.
    -> why it is not possible, or None"""
    try:
        with open(os.path.join(ROOT, VERSION), encoding="utf-8") as f:
            commit = f.read().strip()
    except OSError:
        commit = ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return "这份工具里没有版本信息，没法检查更新：请重新下载 ZIP，或用 git clone 获取"
    try:
        os.makedirs(os.path.dirname(ZIP_GIT), exist_ok=True)
        r = subprocess.run(["git", "init", "--quiet", "--bare", ZIP_GIT], capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=15, creationflags=NOWIN)
    except FileNotFoundError:
        return "没有找到 git"
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"工具所在的文件夹不能写入：{e}"
    if r.returncode:
        return _reason(r.stderr.decode("utf-8", "replace"))
    # the files are as in the ZIP: no conversion of line ends, no executable bits
    for k, v in (("core.bare", "false"), ("core.autocrlf", "false"), ("core.fileMode", "false"),
                 ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")):
        _git("config", k, v)
    known = _git("config", "--get", "remote.origin.url")[1]
    why = []
    for url in sorted(URLS, key=lambda u: u != known):       # the one that worked last time first
        code, out, err = _git("ls-remote", "--symref", url, "HEAD", timeout=FETCH_S)
        if code == 0:
            break
        why.append(_reason(err))
    else:
        return f"连不上 GitHub 上的更新仓库：{why[0]}\n需要代理的网络，请设置环境变量 https_proxy 后重新打开工具"
    m = re.search(r"ref: refs/heads/(\S+)\s+HEAD", out)
    main = m[1] if m else "main"
    _git("config", "remote.origin.url", url)
    code, _, err = _git("fetch", "--quiet", "--prune", "origin", timeout=PULL_S)
    if code != 0:
        return f"连不上远端仓库：{_reason(err)}"
    has = _git("for-each-ref", "--format=%(refname:lstrip=3)", "--contains", commit, "refs/remotes/origin")[1].split("\n")
    if not has[0]:
        return "远端仓库里找不到这份工具的版本，没法更新：请重新下载 ZIP"
    branch = main if main in has else has[0]
    for a in (("update-ref", "refs/heads/" + branch, commit), ("symbolic-ref", "HEAD", "refs/heads/" + branch),
              ("config", f"branch.{branch}.remote", "origin"), ("config", f"branch.{branch}.merge", "refs/heads/" + branch),
              ("read-tree", "HEAD")):
        code, _, err = _git(*a)
        if code != 0:
            return _reason(err)
    return None


def _adopt_zip():
    """the prepared git directory becomes .git -> why not, or None"""
    try:
        os.rename(ZIP_GIT, os.path.join(ROOT, ".git"))
    except OSError as e:
        return f"工具所在的文件夹不能写入：{e}"
    code, _, err = _git("checkout", "--quiet", "--", VERSION.replace(os.sep, "/"))    # the ZIP has the commit in it
    return None if code == 0 else _reason(err)


def check():
    """{"state": "behind" | "latest" | "ahead" | "diverged" | "error", "message": one line,
        "behind": number of new commits, "log": their messages, newest first}"""
    def error(message):
        return {"state": "error", "message": message, "behind": 0, "log": ""}
    if getattr(sys, "frozen", False):
        return error("打包的 exe 不能自动更新：请用 Run-Windows.bat 启动，或拉取代码后运行 build.bat 重新打包")
    unpacked = not _is_checkout()
    if unpacked:
        why = _prepare_zip()
        if why:
            return error(why)
    else:
        code, top, err = _git("rev-parse", "--show-toplevel")
        if code is None:
            return error(err)
        if code or os.path.normcase(os.path.realpath(top)) != os.path.normcase(os.path.realpath(ROOT)):
            return error("这份工具的 .git 不能用，没法检查更新")
    code, up, err = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code:
        return error("当前分支没有对应的远端分支，没法检查更新")
    remote = _git("config", "--get", f"branch.{_git('rev-parse', '--abbrev-ref', 'HEAD')[1]}.remote")[1] or "origin"
    code, _, err = (0, "", "") if unpacked else _git("fetch", "--quiet", remote, timeout=FETCH_S)
    if code != 0:
        return error(f"连不上远端仓库：{_reason(err)}")
    code, out, err = _git("rev-list", "--left-right", "--count", "HEAD...@{u}")
    try:
        ahead, behind = (int(n) for n in out.split())
    except ValueError:
        return error(_reason(err))
    log = _git("log", "--no-merges", "--date=short", "--format=● %ad  %s%n%n%b", "HEAD..@{u}")[1] if behind else ""
    state = "diverged" if ahead and behind else "behind" if behind else "ahead" if ahead else "latest"
    message = {"latest": "已经是最新版本", "ahead": f"没有新版本（本地有 {ahead} 个提交还没推送）",
               "behind": f"有新版本：{up} 上有 {behind} 个新提交",
               "diverged": f"{up} 上有 {behind} 个新提交，但本地也有 {ahead} 个没推送的提交，需要在命令行里处理"}[state]
    return {"state": state, "message": message, "behind": behind, "log": log}


def update():
    """fast-forward to the upstream -> (ok, why not)"""
    if not _is_checkout():
        why = _adopt_zip()
        if why:
            return False, why
    code, out, err = _git("pull", "--ff-only", timeout=PULL_S)
    if code == 0:
        return True, ""
    if "would be overwritten" in err or "local changes" in err:
        return False, "这台电脑上改过工具的文件，git 不会覆盖它们。请先提交或还原这些改动，再更新。\n\n" + err
    if "fast-forward" in err or "diverg" in err.lower():
        return False, "本地有没推送的提交，和远端分叉了，不能直接更新。请在命令行里处理。\n\n" + err
    return False, err or out or "git pull 没有成功"
