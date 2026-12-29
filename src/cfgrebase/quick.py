"""cfgmerge：给两个 git 分支（或提交号）+ 一个路径 yaml，输出合并结果和需要人工判断的清单。

    py cfgmerge.py --paths paths.yaml --repo D:\\code\\my_repo --source feat/A --target master --out D:\\result

基线（两个分支共同的起点）默认用 git merge-base 自动计算；需要时用 --base 指定。
"""
import argparse
import html
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import fnmatch

from .model import fmt
from .snapshot import Profile, _load_yaml_or_json
from . import protomerge as PM

RESOLVABLE = {"VALUE", "ADD_ADD", "DELETE_MODIFY", "STRUCTURAL", "LIST"}

KIND_CN = {
    "VALUE": "两边都改了这个参数，值不同",
    "ADD_ADD": "两边都新增了它，内容不同",
    "DELETE_MODIFY": "一边删除了，另一边修改了",
    "STRUCTURAL": "数组长度在目标中变了（如矩阵扩维），无法按位置对应",
    "LIST": "两边都改了这个列表，其中有同一段元素两边改得不一样",
    "PARENT_MISSING": "目标中已经没有这个参数所在的元素",
    "SCHEMA": "目标的 proto 中找不到对应字段",
    "FROZEN": "目标版本目录被设为冻结",
    "NO_VERSION": "目标中没有这个 XML 版本目录",
    "PROTO": "涉及的 proto 字段有冲突，暂不合并",
}
FIX_HINT = {
    "PROTO": "先按 1.0 处理 proto 冲突，然后用同一条命令重新运行，这条改动会自动重新合并。",
    "PARENT_MISSING": "目标中已删除该参数所在的元素（如某个模式/轴）。确认该元素是否应保留：保留则在目标中补回元素后重新运行；不保留则忽略这条改动。",
    "SCHEMA": "目标版本的 proto 结构已变化。请手工把这条改动落到目标中对应的新字段上；如果只是枚举改名，可在 yaml 的 renames.enums 中配置后重新运行。",
    "FROZEN": "该版本目录被设为冻结，不写入。如确实要改，从 yaml 的 frozen 中去掉它后重新运行。",
    "NO_VERSION": "目标中没有这个版本目录。确认这条改动应该落到目标的哪个版本目录，手工修改。",
    "ORPHAN": "这个 XML 资源在 config 骨架中找不到对应位置（例如对应的模式已被删除）。请确认：删除该 XML 资源，或在 config 中恢复对应的骨架元素。",
    "SHADOWED": "这条 config 改动在运行时不生效：同一位置在 XML 中也有值，运行时以 XML 为准。如需生效，请改 XML 中对应的值。",
    "ONEOF": "oneof 互斥组中同时设置了多个分支，请只保留一个。",
    "UNEXPECTED": "工具内部校验未通过（运行时值出现了预期之外的变化）。请保留输出目录并反馈。",
    "NOT_EFFECTIVE": "工具内部校验未通过（改动没有在运行时值中体现）。请保留输出目录并反馈。",
}


# ======================================================================= git helpers
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)       # no console flashing from the windowed exe
os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")          # never wait for a password on a hidden console


_SHA = re.compile(r"^[0-9a-f]{40}$")
_GIT_CACHE = {}


def git(repo, *args, binary=False):
    """answers about fixed commits (log / ls-tree / merge-base of full commit ids) never change: kept, so a
    re-run after a choice does not ask git again"""
    pos = [a for a in args[1:] if not a.startswith("-")]
    key = None
    if args and args[0] in ("log", "ls-tree", "merge-base") and pos and all(_SHA.match(a) for a in pos):
        key = (repo, args, binary)
        if key in _GIT_CACHE:
            return _GIT_CACHE[key]
    out = _git_run(repo, args, binary)
    if key:
        if len(_GIT_CACHE) > 200:
            _GIT_CACHE.clear()
        _GIT_CACHE[key] = out
    return out


def _git_run(repo, args, binary=False):
    r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, creationflags=NOWIN)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout if binary else r.stdout.decode("utf-8", "replace").strip()


def resolve(repo, ref):
    try:
        return git(repo, "rev-parse", "--verify", ref + "^{commit}")
    except RuntimeError:
        raise SystemExit(f"找不到分支 {ref!r}（请确认提交号/分支名正确，必要时先 git fetch）")


def describe(repo, sha):
    return git(repo, "log", "-1", "--format=%h  %ad  %an  %s", "--date=format:%Y-%m-%d %H:%M", sha)


def export(repo, sha, patterns, dest):
    """export the files matching patterns at commit sha into dest (keeping relative paths)."""
    # full listing ("mode type id<TAB>path"): gitio.submodules() reads the submodules from the same (cached) answer
    rows = git(repo, "ls-tree", "-r", "-z", sha, binary=True).decode("utf-8").split("\0")
    names = [r.partition("\t")[2] for r in rows]
    pick = [n for n in names if n and any(fnmatch.fnmatchcase(n, p) for p in patterns)]
    os.makedirs(dest, exist_ok=True)
    if not pick:
        return []
    data = b""
    for i in range(0, len(pick), 200):  # keep the command line short (Windows)
        chunk = git(repo, "archive", "--format=tar", sha, "--", *pick[i:i + 200], binary=True)
        with tarfile.open(fileobj=io.BytesIO(chunk)) as tf:
            if hasattr(tarfile, "data_filter"):
                tf.extractall(dest, filter="data")
            else:
                tf.extractall(dest)
    return pick


# ======================================================================= paths yaml -> profile
def build_profile(conf, conf_dir):
    def norm(p):
        return str(p).replace("\\", "/").strip("/")

    def need(k):
        if not conf.get(k):
            raise SystemExit(f"路径配置中缺少 {k}")
        return conf[k]

    cfg, proto = norm(need("config")), norm(need("proto_dir"))
    xmls = need("xml")
    xmls = [norm(x) for x in (xmls if isinstance(xmls, list) else [xmls])]
    last = posixpath.basename(cfg)
    if "*" in last or "." in last:          # a glob or a single file
        cdir, cglob = posixpath.dirname(cfg), last
    else:                                   # a directory
        cdir, cglob = cfg, "*.config"
    versioned, single = [], []
    for x in xmls:
        parts = x.split("/")
        if "*" in x:
            i = next(n for n, p in enumerate(parts) if "*" in p)
            xdir, xfile = "/".join(parts[:i]), "/".join(parts[i + 1:])
            if "/" in xfile or not xfile:
                raise SystemExit("xml 路径中的 * 只能代表版本目录，例如 resource/Constants/*/Constants.xml")
            versioned.append([xdir, xfile])
        else:
            single.append(x)
    ext = conf.get("proto_external") or []
    for e in ext:
        if not e.get("name") or not isinstance(e.get("map"), dict):
            raise SystemExit("proto_external 中每一项都需要 name 和 map（import 前缀 -> 子目录）")
    data = {
        "proto": {"dir": proto, "include": conf.get("proto_include"),
                  "compiler": conf.get("proto_compiler", "auto"),
                  "import_map": conf.get("proto_import_map") or {}, "external": ext},
        "config": {"dir": cdir, "glob": cglob, "root": conf.get("config_root")},
        "xml": {"versioned": versioned, "single": single, "frozen": conf.get("frozen", []) or [],
                "effective_version": conf.get("effective_version", "auto"),
                "float_format": conf.get("float_format", "%.14e"),
                "bool_format": conf.get("bool_format", ["true", "false"]),
                "ignore_resources": conf.get("ignore_resources", ["DATA_VER"])},
        "list_keys": conf.get("list_keys", {}) or {},
        "resources": conf.get("resources", {}) or {},
        "renames": conf.get("renames", {}) or {},
        "checks": conf.get("checks", []) or [],
    }
    prof = Profile(data=data, base_dir=conf_dir)
    patterns = [cdir + "/" + cglob] + [f"{d}/*/{f}" for d, f in versioned] + single + [proto + "/*.proto"]
    return prof, patterns


# ======================================================================= external proto dependencies
NODES = ("base", "source", "target")


def parse_ext(items, prof):
    """--ext NAME=SPEC | NAME:NODE=SPEC ; SPEC = directory | git:REPO@REV  ->  {node: {name: spec}}"""
    names = {e["name"] for e in prof.proto.get("external") or []}
    out = {n: {} for n in NODES}
    for it in items or []:
        if "=" not in it:
            raise SystemExit(f"--ext {it!r} 格式不对，应为 名称=目录 或 名称:分支=目录（分支为 base/source/target）")
        k, spec = it.split("=", 1)
        name, _, node = k.partition(":")
        if name not in names:
            raise SystemExit(f"--ext 中的 {name} 没有在路径配置的 proto_external 中登记（已登记：{', '.join(sorted(names)) or '无'}）")
        nodes = [node] if node else list(NODES)
        for n in nodes:
            if n not in NODES:
                raise SystemExit(f"--ext {it!r}：分支只能是 base / source / target")
            if node or name not in out[n]:   # node-specific beats the generic form
                out[n][name] = spec.strip()
    return out


def materialize_ext(prof, specs, work):
    """-> {node: {name: absolute dir}} ; git:REPO@REV specs are exported with git archive."""
    emap = {e["name"]: e for e in prof.proto.get("external") or []}
    cache, out = {}, {n: {} for n in NODES}
    for node, d in specs.items():
        for name, spec in d.items():
            if spec in cache:
                out[node][name] = cache[spec]
                continue
            if spec.startswith("git:"):
                repo_rev = spec[4:]
                if "@" not in repo_rev:
                    raise SystemExit(f"--ext {name}: git 形式应为 git:仓库路径@提交号或分支名")
                repo, rev = repo_rev.rsplit("@", 1)
                sha = resolve(repo, rev)
                dest = os.path.join(work, "ext", f"{name}_{sha[:10]}")
                subs = sorted({(s or ".").replace("\\", "/").strip("/") or "." for s in emap[name]["map"].values()})
                pats = [s + "/*" if s != "." else "*" for s in subs]
                export(repo, sha, pats, dest)
                cache[spec] = dest
            else:
                if not os.path.isdir(spec):
                    raise SystemExit(f"--ext {name}: 目录不存在：{spec}")
                cache[spec] = os.path.abspath(spec)
            out[node][name] = cache[spec]
    return out


# ======================================================================= decisions file
def load_decisions(path):
    """-> {conflict key: choice} where choice is 'feature' | 'target' | {'value': v}"""
    if not path:
        return {}
    if not os.path.exists(path):
        raise SystemExit(f"找不到决议文件 {path}")
    items = _load_yaml_or_json(path) or []
    out = {}
    for it in items:
        ch = (it.get("choice") or "")
        ch = str(ch).strip().lower() if not isinstance(ch, dict) else ch
        if ch in ("source", "来源", "feature"):
            out[it["key"]] = "feature"
        elif ch in ("target", "目标"):
            out[it["key"]] = "target"
        elif ch in ("value", "值"):
            out[it["key"]] = {"value": it.get("value")}
        elif ch:
            raise SystemExit(f"决议文件中 {it.get('id')} 的 choice={ch!r} 无法识别（应为 source / target / value）")
    return out


def write_decisions(path, items, prev):
    try:
        import yaml
    except ImportError:
        yaml = None
    head = ("# 冲突决议：每项的 choice 填 source（用来源的值）/ target（用目标的值）/ value（用下面 value 的值）\n"
            "# 填好后重新运行同一条命令，并加上：--decisions \"" + path + "\"\n")
    rows = []
    for it in items:
        old = prev.get(it["key"])
        choice, value = None, None
        if old == "feature":
            choice = "source"
        elif old == "target":
            choice = "target"
        elif isinstance(old, dict):
            choice, value = "value", old.get("value")
        rows.append({"id": it["id"], "key": it["key"], "位置": it["src"], "参数": it["path"],
                     "原因": it["reason"], "基线": it["base_s"], "来源": it["source_s"], "目标": it["target_s"],
                     "choice": choice, "value": value})
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(head)
        if yaml:
            fh.write(yaml.safe_dump(rows, allow_unicode=True, sort_keys=False, width=200))
        else:
            fh.write(json.dumps(rows, ensure_ascii=False, indent=2))


# ======================================================================= html
CSS = """
body{font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;margin:24px auto;max-width:1280px;color:#1f2328;padding:0 16px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:18px;margin:28px 0 8px;border-bottom:1px solid #d0d7de;padding-bottom:4px}
h3{font-size:15px;margin:18px 0 6px}
table{border-collapse:collapse;width:100%;font-size:13px;margin:6px 0 12px}
th,td{border:1px solid #d0d7de;padding:5px 8px;text-align:left;vertical-align:top}
th{background:#f6f8fa;white-space:nowrap} td.p{font-family:Consolas,monospace;word-break:break-all}
td.v{font-family:Consolas,monospace;white-space:nowrap}
.banner{padding:12px 14px;border-radius:6px;margin:14px 0;font-size:15px}
.ok{background:#dafbe1;border:1px solid #4ac26b}.todo{background:#fff8c5;border:1px solid #d4a72c}
.meta td:first-child{white-space:nowrap;color:#57606a;width:90px}
.tag{display:inline-block;padding:0 6px;border-radius:10px;font-size:12px;background:#eaeef2}
.err{background:#ffebe9}.warn{background:#fff8c5}.muted{color:#57606a;font-size:13px}
details summary{cursor:pointer;margin:8px 0}
code{background:#f6f8fa;padding:1px 4px;border-radius:4px}
"""


def _e(x):
    return html.escape(str(x))


def render_html(ctx):
    H = []
    a = H.append
    a(f"<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'><title>配置合并结果</title><style>{CSS}</style></head><body>")
    a("<h1>配置合并结果</h1>")
    a(f"<div class='muted'>生成时间 {_e(ctx['time'])}</div>")
    a("<table class='meta'>")
    for k in ("来源", "目标", "基线"):
        a(f"<tr><td>{k}</td><td><code>{_e(ctx['nodes'][k])}</code></td></tr>")
    a(f"<tr><td>仓库</td><td><code>{_e(ctx['repo'])}</code></td></tr>")
    for node, used in ctx.get("ext_used", {}).items():
        if used:
            label = {"base": "基线", "source": "来源", "target": "目标"}[node]
            a(f"<tr><td>外部 proto（{label}）</td><td>"
              + "<br>".join(f"{_e(k)}：<code>{_e(v)}</code>" for k, v in sorted(used.items())) + "</td></tr>")
    for k, v in ctx.get("xml_map", {}).items():
        a(f"<tr><td>XML 落点</td><td><code>{_e(k)}</code> → <code>{_e(v)}</code>（--xml-map）</td></tr>")
    a("</table>")

    n_todo = (len(ctx["conflicts"]) + len(ctx["manual"]) + len(ctx["problems"]) + len(ctx["sync"]) + len(ctx["landing"])
              + len(ctx["proto_conflicts"]) + len(ctx["proto_warns"]))
    if n_todo:
        a(f"<div class='banner todo'>有 <b>{n_todo}</b> 项需要人工判断（见下方第 1 节）。"
          f"自动合并 {ctx['n_applied']} 项。</div>")
    else:
        a(f"<div class='banner ok'>没有需要人工判断的项。自动合并 {ctx['n_applied']} 项，"
          f"按决议处理 {ctx['n_resolved']} 项。输出文件可以直接使用。</div>")
    if not ctx.get("checked", True):
        a("<div class='banner warn'>还有没选择的项，所以没有做合并后检查：全部选完后会自动检查。</div>")
    for w in ctx["warnings"]:
        a(f"<div class='banner warn'>{_e(w)}</div>")

    a("<h2>1. 需要人工判断</h2>")
    if ctx["proto_conflicts"] or ctx["proto_warns"]:
        a(f"<h3>1.0 proto 冲突（{len(ctx['proto_conflicts'])} 项）与需确认的 proto 变化（{len(ctx['proto_warns'])} 项）"
          "——请先处理</h3>")
        a("<p>处理方法：打开输出目录 <code>repo</code> 下对应的 proto 文件，改成最终想要的样子"
          + ("（有 <code>&lt;&lt;&lt;&lt;&lt;&lt;&lt;</code> 冲突标记的要删掉标记）" if ctx.get("markers", True) else "") +
          "，保存后<b>用同一条命令重新运行</b>。"
          "工具会以你改好的 proto 为准，重新合并 config / XML。与冲突字段相关的参数改动，"
          "在 proto 处理好之前不会自动合并（列在 1.2 中）。</p>")
        a("<table><tr><th>级别</th><th>文件</th><th>问题</th></tr>")
        for c in ctx["proto_conflicts"]:
            a(f"<tr class='err'><td>冲突</td><td><code>{_e(c['file'])}</code></td><td>{_e(c['msg'])}</td></tr>")
        for c in ctx["proto_warns"]:
            a(f"<tr class='warn'><td>需确认</td><td><code>{_e(c['file'])}</code></td><td>{_e(c['msg'])}</td></tr>")
        a("</table>")
    if ctx["conflicts"]:
        a(f"<h3>1.1 参数冲突（{len(ctx['conflicts'])} 项）——在 <code>决议.yaml</code> 中逐项填写 choice 后重新运行</h3>")
        a("<p class='muted'>输出文件中，这些参数暂时保留目标的值。</p>")
        a("<table><tr><th>编号</th><th>原因</th><th>位置</th><th>参数</th><th>基线</th><th>来源</th><th>目标</th></tr>")
        for c in ctx["conflicts"]:
            a(f"<tr><td>{_e(c['id'])}</td><td>{_e(c['reason'])}"
              + (f"<br><span class='muted'>{_e(c['detail'])}</span>" if c.get("detail") else "")
              + f"</td><td>{_e(c['src'])}</td><td class='p'>{_e(c['path'])}</td>"
              f"<td class='v'>{_e(c['base_s'])}</td><td class='v'>{_e(c['source_s'])}</td><td class='v'>{_e(c['target_s'])}</td></tr>")
        a("</table>")
    if ctx["manual"]:
        a(f"<h3>1.2 无法自动应用的改动（{len(ctx['manual'])} 项）——需要手工处理</h3>")
        a("<table><tr><th>编号</th><th>原因与处理建议</th><th>位置</th><th>参数</th><th>基线</th><th>来源</th></tr>")
        for c in ctx["manual"]:
            a(f"<tr><td>{_e(c['id'])}</td><td><b>{_e(c['reason'])}</b><br>{_e(FIX_HINT.get(c['kind'], ''))}"
              + (f"<br><span class='muted'>{_e(c['detail'])}</span>" if c.get("detail") else "")
              + f"</td><td>{_e(c['src'])}</td><td class='p'>{_e(c['path'])}</td>"
              f"<td class='v'>{_e(c['base_s'])}</td><td class='v'>{_e(c['source_s'])}</td></tr>")
        a("</table>")
    if ctx["problems"]:
        a(f"<h3>1.3 合并后检查发现的问题（{len(ctx['problems'])} 项）——需要手工修改输出文件</h3>")
        a("<table><tr><th>级别</th><th>问题</th><th>处理建议</th></tr>")
        for f in ctx["problems"]:
            cls = "err" if f["level"] == "ERROR" else "warn"
            code = f["code"].split(":")[0]
            a(f"<tr class='{cls}'><td>{'错误' if f['level'] == 'ERROR' else '警告'}</td><td>{_e(f['msg'])}</td>"
              f"<td>{_e(f.get('hint') or FIX_HINT.get(code, '按业务规则确认后手工修改。'))}</td></tr>")
        a("</table>")
    if ctx["sync"]:
        a(f"<h3>1.4 其他 XML 版本目录是否同步（{len(ctx['sync'])} 项）——人工确认，工具未修改</h3>")
        a("<p class='muted'>来源改动了某个版本目录；目标中还有更新的版本目录。"
          "「建议同步」= 该版本里这个参数仍是改动前的旧值（原样继承而来）；「已单独修改」= 该版本里这个参数已有别的值。"
          "需要同步的请手工修改。</p>")
        a("<table><tr><th>版本</th><th>参数</th><th>情况</th><th>改动前</th><th>来源改为</th><th>该版本当前值</th></tr>")
        for s in ctx["sync"]:
            st = "建议同步" if s["status"] == "suggested" else "已单独修改"
            a(f"<tr><td>{_e(s['version'])}</td><td class='p'>{_e(s['path'])}</td><td>{st}</td>"
              f"<td class='v'>{_e(fmt(s['old']))}</td><td class='v'>{_e(fmt(s['new']))}</td>"
              f"<td class='v'>{_e(fmt(s.get('cur', s['old'])))}</td></tr>")
        a("</table>")
    if ctx["landing"]:
        files_ = sorted({x["file"] for x in ctx["landing"]})
        cand = ctx["landing"][0]["cand"]
        ok = sum(1 for x in ctx["landing"] if x["ok"])
        a(f"<h3>1.5 目标中已不存在的 XML 的改动（{len(ctx['landing'])} 项）——候选落点清单，工具未修改任何文件</h3>")
        a(f"<p>来源改了 <code>{_e(', '.join(files_))}</code>，但目标中已没有这个文件（例如目标重构了 XML）。"
          f"下表在目标的 <code>{_e(cand or '（无）')}</code> 中按同一资源、同一字段查找每个改动的位置：其中 <b>{ok}</b> 项可直接落位。</p>")
        if cand:
            a("<p>确认这些改动应该落到该文件后，在命令末尾加上 "
              f"<code>--xml-map {_e(files_[0])}={_e(cand)}</code> 重新运行：可直接落位的会自动写入，"
              "当前值已改过的进入参数冲突（决议.yaml），找不到位置的列入「无法自动应用」。"
              "要在别的版本里查找，用 <code>--xml-candidate 版本名</code>。</p>")
        a("<table><tr><th>来源文件</th><th>参数</th><th>基线</th><th>来源改为</th><th>候选位置当前值</th><th>判断</th></tr>")
        for x in ctx["landing"]:
            cls = "" if x["ok"] else " class='warn'"
            a(f"<tr{cls}><td class='p'>{_e(x['file'])}</td><td class='p'>{_e(x['path'])}</td><td class='v'>{_e(x['base_s'])}</td>"
              f"<td class='v'>{_e(x['source_s'])}</td><td class='v'>{_e(x['cand_s'])}</td><td>{_e(x['verdict'])}</td></tr>")
        a("</table>")
    if not n_todo:
        a("<p>无。</p>")
    for n in ctx["notes"]:
        a(f"<div class='banner warn'>{_e(n)}</div>")

    a("<h2>2. 输出文件</h2>")
    if ctx["files"]:
        a(f"<p>以下文件已写入 <code>{_e(ctx['repo_out'])}</code>，保持仓库中的相对路径。"
          "人工判断处理完后，把它们拷回目标分支对应位置，用导出工具导入并原样导出一次，再提交。</p><ul>")
        for f in ctx["files"]:
            a(f"<li><code>{_e(f)}</code></li>")
        a("</ul>")
    else:
        a("<p>没有文件需要修改。</p>")
    if ctx["deleted"]:
        a("<p><b>以下文件在合并结果中应删除</b>（来源删除了它们，目标未改动）：</p><ul>")
        for f in ctx["deleted"]:
            a(f"<li><code>{_e(f)}</code></li>")
        a("</ul>")

    a("<h2>3. 已自动处理的改动</h2>")
    if ctx["proto_changes"]:
        a(f"<details open><summary>proto（{len(ctx['proto_changes'])} 项，合并后相对目标的变化）</summary><ul>")
        for x in ctx["proto_changes"]:
            a(f"<li>{_e(x)}</li>")
        a("</ul></details>")
    done = ctx["done"]
    a(f"<details{' open' if len(done) <= 30 else ''}><summary>共 {len(done)} 项（点击展开/收起）</summary>")
    a("<table><tr><th>位置</th><th>参数</th><th>改动前</th><th>改动后</th><th>方式</th></tr>")
    for r in done:
        a(f"<tr><td>{_e(r['src'])}</td><td class='p'>{_e(r['path'])}</td><td class='v'>{_e(r['old_s'])}</td>"
          f"<td class='v'>{_e(r['new_s'])}</td><td>{_e(r['how'])}</td></tr>")
    a("</table></details>")
    if ctx["already"]:
        a(f"<p class='muted'>另有 {ctx['already']} 项改动目标中已经包含，无需处理。</p>")
    infos = ctx["infos"]
    if infos:
        a("<details><summary>其他信息</summary><ul>")
        for f in infos:
            a(f"<li>{_e(f['msg'])}</li>")
        a("</ul></details>")
    a("</body></html>")
    return "\n".join(H)


# ======================================================================= main flow
def run(argv=None):
    from .schema import SchemaError
    try:
        return _run(argv)
    except SchemaError as e:
        msg = str(e)
        hint = ""
        import re as _re
        m = _re.search(r"([A-Za-z_][\w.]*)\.[A-Za-z_]\w* 中没有字段|([A-Za-z_][\w.]*) 中没有字段", msg)
        hint = ("\n如果出错的 message 来自外部依赖（例如 LIB.*），通常是 --ext 为该分支指定的版本不对："
                "该分支的 config/XML 用到了这个版本的 proto 里还没有（或已删除）的字段。请核对每个分支的 --ext。")
        raise SystemExit("config/XML 与 proto 对不上：" + msg + hint)


def _run(argv=None):
    from . import engine as E
    ap = argparse.ArgumentParser(prog="cfgmerge", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--paths", required=True, help="路径配置 yaml（写明 config / xml / proto 的相对路径）")
    ap.add_argument("--repo", required=True, help="本地代码仓路径")
    ap.add_argument("--source", required=True, help="来源：要合入的那一边（提交号或分支名）")
    ap.add_argument("--target", required=True, help="目标：合入到哪里（提交号或分支名）")
    ap.add_argument("--base", help="可选：来源的起点。默认 = 来源与目标的分叉点；"
                                   "来源不是从目标拉出来的（如历史版本回迁），写来源所在的原分支名或起点提交号")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--decisions", help="填好的 决议.yaml")
    ap.add_argument("--ext", action="append", metavar="名称[:分支]=目录|git:仓库@提交",
                    help="外部 proto 依赖（proto_external 中登记的名称）在各分支使用的版本，可多次使用")
    ap.add_argument("--xml-map", action="append", metavar="来源XML=目标XML",
                    help="来源的某个 XML 在目标中已不存在时，把它的改动落到目标的哪个 XML（第二步才用）")
    ap.add_argument("--xml-candidate", help="生成候选落点清单时，在目标的哪个 XML 中查找（默认：目标最新的版本目录）")
    ap.add_argument("--keep-work", action="store_true", help="保留中间文件（调试用）")
    ap.add_argument("--target-paths", help="可选：目标分支的文件布局与来源不同时，目标用的路径配置 yaml")
    ap.add_argument("--sdk", action="append", help="依赖包（文件夹 / .tar.gz / .zip），两个分支都用；可多次使用")
    ap.add_argument("--target-sdk", action="append", help="可选：目标单独用的依赖包（版本与来源不同时）")
    a = ap.parse_args(argv)

    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    try:
        opt = E.Options(a.repo, paths=a.paths, source=a.source, target=a.target, base=a.base, ext=a.ext,
                        xml_map=a.xml_map, xml_candidate=a.xml_candidate)
        opt.sdk = list(a.sdk or [])
        opt.target_sdk = list(a.target_sdk) if a.target_sdk else list(opt.sdk)
        if a.target_paths:
            tconf = dict(opt.conf)
            tconf.update(_load_yaml_or_json(os.path.abspath(a.target_paths)) or {})
            opt.target_conf = tconf
        decisions = E.load_decisions(a.decisions)
        # proto files the user fixed by hand in out/repo since the last run (same three nodes only)
        state_path = os.path.join(out, ".cfgmerge_state.json")
        st = {}
        if os.path.exists(state_path):
            try:
                st = json.load(open(state_path, encoding="utf-8"))
            except ValueError:
                st = {}
        nodes = [E.resolve(opt.repo, x) for x in (a.source, a.target)]
        if st.get("nodes") == nodes:
            for rel, h in st.get("proto_written", {}).items():
                p = os.path.join(out, "repo", rel)
                if os.path.exists(p):
                    data = open(p, "rb").read()
                    if PM.sha(data) != h and not PM.has_markers(data):
                        opt.proto_overrides[rel] = data
            for rel, h in st.get("user_files", {}).items():
                p = os.path.join(out, "repo", rel)
                if os.path.exists(p) and rel not in opt.proto_overrides:
                    data = open(p, "rb").read()
                    if PM.sha(data) == h:
                        opt.proto_overrides[rel] = data
        if opt.proto_overrides:
            print(f"使用你在输出目录中修改过的 proto：{', '.join(opt.proto_overrides)}")
        work = tempfile.mkdtemp(prefix="cfgmerge_")
        try:
            R = E.compute(opt, decisions, work=work)
            if R["same_as_source"]:
                print("来源的内容已经全部包含在目标中（或来源就是起点），没有需要合并的改动。")
            paths = E.save(R, out, decisions)
            written = {}
            for rel in R["files"]:
                if rel.endswith(".proto"):
                    p = os.path.join(paths["repo"], rel)
                    if os.path.exists(p):
                        written[rel] = PM.sha(open(p, "rb").read())
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({"nodes": nodes, "proto_written": written,
                           "user_files": {r: PM.sha(d) for r, d in opt.proto_overrides.items() if d is not None}},
                          fh, indent=1)
        finally:
            if not a.keep_work:
                shutil.rmtree(work, ignore_errors=True)
            else:
                print(f"中间文件：{work}")
    except E.EngineError as e:
        raise SystemExit(str(e))

    print()
    for w in R["warnings"]:
        print("注意：" + w)
    if R["proto_changes"]:
        print("proto 变化：" + "；".join(R["proto_changes"][:5]) + (" …" if len(R["proto_changes"]) > 5 else ""))
    print(f"自动合并 {R['n_applied']} 项，按决议 {R['n_resolved']} 项，目标已包含 {R['already']} 项")
    open_ = R["open"]
    np_ = sum(1 for x in open_ if x["cat"] == "proto")
    nv_ = sum(1 for x in open_ if x["cat"] != "proto")
    if R["proto_conflicts"] or R["proto_warns"]:
        print(f"proto：待选择的冲突 {np_} 项，其他问题 {len(R['proto_conflicts']) - np_} 项，需确认 {len(R['proto_warns'])} 项")
    if R["landing"]:
        ok = sum(1 for x in R["landing"] if x["ok"])
        print(f"目标中已不存在的 XML 的改动 {len(R['landing'])} 项：在 {R['landing'][0]['cand']} 中可直接落位 {ok} 项"
              f"（候选清单见报告 1.5；确认后用 --xml-map 重新运行）")
    check = f"合并后检查问题 {len(R['problems'])} 项" if R["checked"] else "合并后检查要全部选完才进行"
    print(f"需要人工判断：参数冲突 {nv_} 项，无法自动应用 {len(R['manual'])} 项，{check}，"
          f"其他版本目录是否同步 {len(R['sync'])} 项")
    print(f"输出文件 {len(R['files'])} 个 -> {paths['repo']}")
    print(f"报告：{paths['html']}")
    if open_:
        print(f"决议：{paths['decisions']}（填好 choice 后加 --decisions \"{paths['decisions']}\" 重新运行）")
    return 1 if R["blocking"] else 0
