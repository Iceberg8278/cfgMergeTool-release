"""维护用：升级依赖时修改下面的版本并运行，重新生成 *.lock。锁文件变化后，使用者下次启动会自动下载新依赖。"""
import hashlib
import json
import os
import urllib.request

PYTHON, BUILD = "3.12.16", "20261215"          # Windows 版自带 Tk 8.6，Linux 版自带 Tk 9.0；升级前先核对
GIT = "2.56.1.windows.2"
COMMON = {"protobuf": "7.37.1", "pyyaml": "6.0.5"}
TARGETS = {"linux-x86_64": ("x86_64-unknown-linux-gnu", "manylinux2014_x86_64", COMMON),
           "windows-x86_64": ("x86_64-pc-windows-msvc", "win_amd64",
                              {**COMMON, "pywinpty": "3.1.2", "pyte": "0.8.2", "wcwidth": "0.9.6"})}


def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def write(name, rows):
    text = "".join(" ".join(r) + "\n" for r in rows)
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".lock"), "w", newline="\n") as f:
        f.write(f"id {hashlib.sha256(text.encode()).hexdigest()[:12]}\n{text}")
    print(name, "已更新")


def wheel(name, version, tag):
    files = get(f"https://pypi.org/pypi/{name}/{version}/json")["urls"]
    for key in ("-cp312-cp312-", "-abi3-", "-none-any"):
        for f in files:
            if key in f["filename"] and f["filename"].endswith(".whl") and (key == "-none-any" or tag in f["filename"]):
                path = f["url"].split("/packages/")[1]
                return (name + ".whl", f["digests"]["sha256"], "https://pypi.tuna.tsinghua.edu.cn/packages/" + path, f["url"],
                        "https://mirrors.aliyun.com/pypi/packages/" + path)
    raise SystemExit(f"{name} {version} 没有可用的安装包")


assets = {a["name"]: a for a in get(f"https://api.github.com/repos/astral-sh/python-build-standalone/releases/tags/{BUILD}")["assets"]}
for target, (triple, tag, wheels) in TARGETS.items():
    a = assets[f"cpython-{PYTHON}+{BUILD}-{triple}-install_only_stripped.tar.gz"]
    tail = f"{BUILD}/" + a["name"]
    write(target, [("python.tar.gz", a["digest"].split(":")[1],
                    "https://registry.npmmirror.com/-/binary/python-build-standalone/" + tail, a["browser_download_url"].replace("%2B", "+"),
                    "https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone/" + tail)]
          + [wheel(n, v, tag) for n, v in wheels.items()])

a, = [a for a in get(f"https://api.github.com/repos/git-for-windows/git/releases/tags/v{GIT}")["assets"]
      if a["name"].startswith("MinGit-") and a["name"].endswith("-64-bit.zip") and "busybox" not in a["name"]]
write("windows-git", [("git.zip", a["digest"].split(":")[1],
                       f"https://registry.npmmirror.com/-/binary/git-for-windows/v{GIT}/{a['name']}", a["browser_download_url"],
                       f"https://registry.npmmirror.com/-/binary/git-for-windows/v{GIT}/{a['name']}")])
