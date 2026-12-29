"""cfgmerge desktop app (Tkinter, ships with Python: the packaged exe needs nothing else installed but git).

Work flow:
  1. pick the repository, the path configuration, the source and target nodes (branch / tag / commit)
  2. "开始合并": everything that can be merged automatically is merged; the left list shows only what needs a
     person (proto conflicts first, then parameter conflicts), plus the changed files
  3. click an item, choose the left / the right / both between the texts (or edit): the merge is re-run at once with that choice
  4. "保存合并结果" writes the merged files (repo-relative paths) and the report into the chosen folder
"""
import collections
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from tkinter import font as tkfont, ttk, filedialog, messagebox

from . import engine as E
from . import compare, edits as ED, store, term, theme, updater
from . import writeback as WB
from .snapshot import _load_yaml_or_json
from .theme import C, FONT, FONT_B, FONT_L, FONT_LB, MONO, px

APP = "Advanced Config Merger"
STATE = os.path.join(store.DIR, "last_session.json")

EDIT = "E:"                      # edits are kept among the choices under this key + file
DEFAULT = "D:"                   # and what a file takes for its undecided items under this key + file
CHOICE_CN = {"source": "用来源", "target": "用目标", "both": "都保留", "value": "指定值", "text": "手工编辑", "edit": "手动修改"}
NO_COMMIT = "提交号可选，留空 = 分支最新"
CAT_CN = {"proto": "proto", "param": "参数", "file": "文件"}


def git_available():
    return shutil.which("git") is not None


def open_path(p):
    try:
        os.startfile(p)                       # noqa (Windows)
    except AttributeError:
        subprocess.Popen(["xdg-open", p])


# ======================================================================= paths configuration dialog
MAIN_KEYS = ("config", "xml", "proto_dir")
PATH_FIELDS = [
    ("proto_import_map", "import 前缀", "每行：前缀 => 目录；\"\" 表示不带前缀，如  app/pg/ => app/include/pg", True),
    ("config_roots", "config 对应 message", "可选，每行：文件名或通配符 => message，如  app_axis.config => Constants.AxisConfig", True),
    ("list_keys", "列表主键", "可选，每行：Message.字段 => 主键字段（空表示按位置）", True),
]


def _map_lines(d):
    return "\n".join((k or '""') + f" => {v}" for k, v in (d or {}).items())


def _parse_map(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sep = "=>" if "=>" in line else ("=" if "=" in line else ":")
        k, _, v = line.partition(sep)
        k = k.strip()
        out["" if k in ('""', "''") else k] = v.strip()
    return out


ADV_FIELDS = [
    # key, label, explanation, multi-line, placeholder
    ("base", "基线",
     "两个分支的共同起点，用来判断“谁改了什么”。留空 = 自动取两个分支的分叉点（绝大多数情况）。\n"
     "只有分支一不是从分支二拉出来的（例如把老版本上的修改回迁到主干）时才填：填分支一当初拉出来的那个提交号。",
     False, "a1b2c3d"),
    ("frozen", "冻结的 XML 版本目录",
     "这些版本目录不做任何修改（历史版本）。多个用逗号分隔。", False, "1_0_0, 2_0_0"),
    ("xml_map", "XML 落点",
     "分支一改过的某个 XML 在分支二里已经不存在（分支二把它挪走了或改了结构）时，指定这些改动写到分支二的哪个 XML。\n"
     "一般不用填：合并后左侧会给出“候选落点”，点一下就会自动填到这里。每行：分支一的XML = 分支二的版本目录名或XML路径",
     True, "resource/Constants.xml = 3_5_0"),
    ("config_roots", "config 对应的 message",
     "一般自动识别。识别得不对时才填，每行：文件名（可用通配符） => message 全名", True,
     "app_axis.config => Constants.AxisConfig"),
    ("list_keys", "列表主键",
     "repeated 字段按哪个字段对齐（默认用第一个 required 的枚举字段）。每行：Message.字段 => 主键字段（留空表示按位置）", True,
     "Constants.Settings.channels => id"),
    ("proto_by_name", "按常数名合并的 proto",
     "这些 proto 里的字段按名字对应、编号不重要（如机器常数定义）：两边都新增了同一编号的不同常数时两个都保留，"
     "来源的那个自动改用一个空闲编号。多个用逗号分隔，可用通配符。留空 = 和 XML 文件同名的 proto；填“无”表示不启用", False,
     "Constants.proto"),
    ("import_map", "import 前缀",
     "proto 里 import 写的前缀和仓库目录对不上时才填。每行：前缀 => 仓库中的目录（\"\" 表示不带前缀）", True,
     "app/pg/ => app/include/pg"),
    ("externals", "外部 proto 依赖",
     "proto 引用了本仓库以外的 proto（如 core_lib）时填。每行：名称 | import前缀=>依赖里的子目录 | 分支一用的版本 | 分支二用的版本\n"
     "版本写本地目录，或 git:仓库路径@提交号；两个分支用同一版本可以只写一个。", True,
     "core_lib | core/pg/=>core/include/pg | git:D:/code/core_lib@v1.0 | git:D:/code/core_lib@v2.0"),
    ("extra", "其他（yaml）", "很少用：renames、resources、float_format 等，按 yaml 写。", True, ""),
]


def _lines_map(text):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sep = "=>" if "=>" in line else "="
        k, _, v = line.partition(sep)
        k = k.strip()
        out["" if k in ('""', "''") else k] = v.strip()
    return out


def _map_text(d):
    return "\n".join((k or '""') + f" => {v}" for k, v in (d or {}).items())


def adv_to_conf(adv):
    """advanced settings (form values) -> (conf additions, --ext list, xml_map list, base)"""
    conf = {}
    if adv.get("extra", "").strip():
        import yaml
        more = yaml.safe_load(adv["extra"]) or {}
        if not isinstance(more, dict):
            raise E.EngineError("高级设置“其他（yaml）”应为 yaml 键值对")
        conf.update(more)
    if adv.get("import_map", "").strip():
        conf["proto_import_map"] = _lines_map(adv["import_map"])
    if adv.get("config_roots", "").strip():
        conf["config_roots"] = _lines_map(adv["config_roots"])
    if adv.get("list_keys", "").strip():
        conf["list_keys"] = _lines_map(adv["list_keys"])
    if adv.get("proto_by_name", "").strip():
        conf["proto_by_name"] = [x.strip() for x in adv["proto_by_name"].replace("，", ",").split(",") if x.strip()]
    if adv.get("frozen", "").strip():
        conf["frozen"] = [x.strip() for x in adv["frozen"].replace("，", ",").split(",") if x.strip()]
    ext, reg = {1: [], 2: []}, []
    for line in (adv.get("externals") or "").splitlines():
        parts = [x.strip() for x in line.split("|")]
        if not parts or not parts[0] or parts[0].startswith("#"):
            continue
        if len(parts) < 3:
            raise E.EngineError(f"外部 proto 依赖这一行不完整：{line}")
        name = parts[0]
        reg.append({"name": name, "map": {k: v for x in parts[1].split(",") for k, v in _lines_map(x).items()}})
        ext[1].append((name, parts[2]))
        ext[2].append((name, parts[3] if len(parts) > 3 and parts[3] else parts[2]))
    if reg:
        conf["proto_external"] = reg
    xml_map = [f"{k}={v}" for k, v in _lines_map(adv.get("xml_map", "")).items()]
    return conf, ext, xml_map, (adv.get("base") or "").strip()


def conf_to_adv(conf):
    """a path configuration yaml -> advanced settings (the three paths are returned separately)"""
    adv = {}
    if conf.get("proto_import_map"):
        adv["import_map"] = _map_text(conf["proto_import_map"])
    if conf.get("config_roots"):
        adv["config_roots"] = _map_text(conf["config_roots"])
    if conf.get("list_keys"):
        adv["list_keys"] = _map_text(conf["list_keys"])
    if conf.get("frozen"):
        adv["frozen"] = ", ".join(map(str, conf["frozen"]))
    if conf.get("proto_by_name"):
        v = conf["proto_by_name"]
        adv["proto_by_name"] = v if isinstance(v, str) else ", ".join(map(str, v))
    if conf.get("proto_external"):
        adv["externals"] = "\n".join(f"{e['name']} | " + ", ".join(f"{k}=>{v}" for k, v in e.get("map", {}).items()) + " | "
                                     for e in conf["proto_external"])
    rest = {k: v for k, v in conf.items() if k not in ("proto_import_map", "config_roots", "list_keys", "frozen",
                                                       "proto_by_name",
                                                       "proto_external", "config", "xml", "proto_dir", "config_root")}
    if conf.get("config_root"):
        rest["config_root"] = conf["config_root"]
    if rest:
        import yaml
        adv["extra"] = yaml.safe_dump(rest, allow_unicode=True, sort_keys=False)
    return adv


class AdvancedDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("高级设置")
        self.configure(bg=C["panel"])
        self.geometry(f"{px(900)}x{px(760)}")
        self.transient(app)
        outer = ttk.Frame(self, style="Panel.TFrame", padding=(px(16), px(12)))
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="都是可选项，不填也能用。只在对应的情况出现时才需要。", style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        canvas = tk.Canvas(outer, bg=C["panel"], highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        body = ttk.Frame(canvas, style="Panel.TFrame")
        body.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.w = {}
        for key, label, expl, multi, ph in ADV_FIELDS:
            ttk.Label(body, text=label, style="Panel.TLabel", font=FONT_B).pack(anchor="w", pady=(10, 0))
            ttk.Label(body, text=expl, style="Muted.TLabel", wraplength=px(820), justify="left").pack(anchor="w")
            val = app.adv.get(key, "")
            if multi:
                t = tk.Text(body, height=3, font=MONO, relief="flat", bd=0, padx=px(6), pady=px(4), highlightthickness=1,
                            highlightbackground=C["line2"], highlightcolor=C["accent"])
                t.insert("1.0", val)
                t.pack(fill="x", pady=(2, 0))
            else:
                t = ttk.Entry(body, font=MONO)
                t.insert(0, val)
                t.pack(fill="x", pady=(2, 0))
            if ph:
                ttk.Label(body, text="例：" + ph, style="Muted.TLabel", foreground=C["faint"]).pack(anchor="w")
            self.w[key] = (t, multi)
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(px(16), px(10)))
        bar.pack(fill="x")
        ttk.Button(bar, text="从 yaml 载入…", command=self.load_yaml).pack(side="left")
        ttk.Button(bar, text="存为 yaml…", command=self.save_yaml).pack(side="left", padx=6)
        ttk.Button(bar, text="确定", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right", padx=6)
        self.grab_set()

    def values(self):
        out = {}
        for key, (t, multi) in self.w.items():
            v = (t.get("1.0", "end-1c") if multi else t.get()).strip()
            if v:
                out[key] = v
        return out

    def ok(self):
        vals = self.values()
        try:
            adv_to_conf(vals)
        except Exception as e:
            TextDialog(self.app, "高级设置", str(e))
            return
        self.app.adv = vals
        self.app.update_adv_label()
        self.app._sig = None
        self.destroy()

    def load_yaml(self):
        p = filedialog.askopenfilename(parent=self, title="载入路径配置 yaml", filetypes=[("YAML", "*.yaml *.yml")])
        if not p:
            return
        try:
            conf = _load_yaml_or_json(p) or {}
        except Exception as e:
            TextDialog(self.app, "高级设置", f"读取失败：{e}")
            return
        adv = conf_to_adv(conf)
        for key, (t, multi) in self.w.items():
            if key in adv:
                if multi:
                    t.delete("1.0", "end")
                    t.insert("1.0", adv[key])
                else:
                    t.delete(0, "end")
                    t.insert(0, adv[key])
        self.app.fill_paths_from(conf)

    def save_yaml(self):
        p = filedialog.asksaveasfilename(parent=self, title="存为 yaml", defaultextension=".yaml",
                                         filetypes=[("YAML", "*.yaml *.yml")])
        if not p:
            return
        try:
            conf, _, _, _ = adv_to_conf(self.values())
            c1 = self.app.side_paths(1)
            conf = dict(c1, **conf)
            import yaml
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("# cfgmerge 路径配置（路径相对于代码仓根目录）\n")
                fh.write(yaml.safe_dump(conf, allow_unicode=True, sort_keys=False))
        except Exception as e:
            TextDialog(self.app, "高级设置", f"保存失败：{e}")


class BrowseDialog(tk.Toplevel):
    """pick a folder or file from one node's tree in git (no working copy needed)"""

    def __init__(self, app, names, title, want="dir", exts=None):
        super().__init__(app)
        self.result = None
        self.title(title)
        self.configure(bg=C["panel"])
        self.geometry(f"{px(620)}x{px(620)}")
        self.transient(app)
        self.want = want
        f = ttk.Frame(self, style="Panel.TFrame", padding=px(12))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="选择" + ("文件夹" if want == "dir" else "文件") + "（双击确定）", style="Muted.TLabel").pack(anchor="w")
        tv = ttk.Treeview(f, show="tree", selectmode="browse")
        ys = ttk.Scrollbar(f, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=ys.set)
        tv.pack(side="left", fill="both", expand=True, pady=(6, 0))
        ys.pack(side="right", fill="y", pady=(6, 0))
        self.tv = tv
        dirs = set()
        for n in names:
            parts = n.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
        for d in sorted(dirs, key=lambda x: (x.count("/"), x)):
            parent = d.rsplit("/", 1)[0] if "/" in d else ""
            tv.insert(parent, "end", d, text="📁 " + d.rsplit("/", 1)[-1], open=False)
        if want == "file":
            for n in sorted(names):
                if exts and not n.lower().endswith(exts):
                    continue
                parent = n.rsplit("/", 1)[0] if "/" in n else ""
                tv.insert(parent, "end", n, text="   " + n.rsplit("/", 1)[-1])
        tv.bind("<Double-1>", lambda e: self.ok())
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(px(12), px(10)))
        bar.pack(fill="x")
        ttk.Button(bar, text="确定", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right", padx=6)
        self.grab_set()
        self.wait_window()

    def ok(self):
        sel = self.tv.selection()
        if not sel:
            return
        it = sel[0]
        is_file = not self.tv.get_children(it) and not self.tv.item(it, "text").startswith("📁")
        if self.want == "dir" and is_file:
            return
        if self.want == "file" and not is_file:
            self.tv.item(it, open=True)
            return
        self.result = it
        self.destroy()


class PickDialog(tk.Toplevel):
    """a list with a search field; result = the first column of the chosen row"""

    def __init__(self, app, title, columns, rows):
        super().__init__(app)
        self.result, self.rows = None, rows
        self.title(title)
        self.configure(bg=C["panel"])
        self.geometry(f"{px(820)}x{px(560)}")
        self.transient(app)
        f = ttk.Frame(self, style="Panel.TFrame", padding=(px(14), px(12)))
        f.pack(fill="both", expand=True)
        self.find = ttk.Entry(f)
        self.find.pack(fill="x", pady=(0, px(8)))
        self.find.bind("<KeyRelease>", lambda e: self.fill())
        self.find.bind("<Down>", lambda e: self.tv.focus_set())
        self.tv = ttk.Treeview(f, columns=[c for c, _ in columns], show="headings", selectmode="browse")
        for c, w in columns:
            self.tv.heading(c, text=c, anchor="w")
            self.tv.column(c, width=px(w), stretch=c == columns[-1][0])
        ys = ttk.Scrollbar(f, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.tv.pack(fill="both", expand=True)
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(px(14), px(10)))
        bar.pack(fill="x")
        ttk.Button(bar, text="确定", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right", padx=px(6))
        ttk.Label(bar, text="输入文字可以筛选，双击确定", style="Muted.TLabel").pack(side="left")
        self.tv.bind("<Double-1>", lambda e: self.ok())
        self.bind("<Return>", lambda e: self.ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.fill()
        self.find.focus_set()
        self.grab_set()
        self.wait_window()

    def fill(self):
        words = self.find.get().lower().split()
        self.tv.delete(*self.tv.get_children())
        for row in self.rows:
            if all(w in " ".join(row).lower() for w in words):
                self.tv.insert("", "end", values=[" " + x if x.isdigit() else x for x in row])
        first = self.tv.get_children()[:1]
        self.tv.selection_set(first)
        if first:
            self.tv.focus(first[0])

    def ok(self):
        sel = self.tv.selection()
        if sel:
            self.result = str(self.tv.set(sel[0], "#1")).strip()
            self.destroy()


class WriteBackDialog(tk.Toplevel):
    """which branch gets the merged files, and the commit message"""

    def __init__(self, app):
        super().__init__(app)
        self.app, R = app, app.R
        self.title("写回分支")
        self.configure(bg=C["panel"])
        self.geometry(f"{px(640)}x{px(500)}")
        self.transient(app)
        f = ttk.Frame(self, style="Panel.TFrame", padding=(px(20), px(14)))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="把合并结果提交到哪个分支", style="Title.TLabel").pack(anchor="w")
        app._wrap(ttk.Label(f, text="在本地仓库里生成一个提交，只包含合并涉及的文件，不会推送。", style="Muted.TLabel")).pack(
            fill="x", pady=(px(2), px(8)))
        self.kind = tk.StringVar(self)
        self.names = {}
        for kind, i, what in (("target", app.tgt_i, "合入目标"), ("source", app.src_i, "改动来源")):
            name = app.P[i]["branch"].get().strip()
            branch, sha = WB.local_branch(R["repo"], name) if name else ("", "")
            self.names[kind] = branch
            ttk.Radiobutton(f, text=f"{app.NAMES[i]}：{branch}（{what}）" if sha else f"{app.NAMES[i]}没有填，或者填的不是本地分支",
                            variable=self.kind, value=kind, state="normal" if sha else "disabled").pack(anchor="w", pady=px(3))
        rows = {}
        for kind, text in (("other", "其他已有分支"), ("new", f"新建分支（从{app.NAMES[app.tgt_i]}开始）")):
            rows[kind] = row = ttk.Frame(f, style="Panel.TFrame")
            row.pack(fill="x", pady=px(3))
            row.columnconfigure(0, minsize=px(170))
            row.columnconfigure(1, weight=1)
            ttk.Radiobutton(row, text=text, variable=self.kind, value=kind).grid(row=0, column=0, sticky="w")
        self.other = ttk.Combobox(rows["other"], values=[n for n, k, *_ in E.list_refs(R["repo"]) if k == "分支"])
        self.new = ttk.Entry(rows["new"])
        self.new.insert(0, "merge/" + re.sub(r"[^\w.-]+", "-", self.names["source"] or "result").strip("-."))
        for kind, e in (("other", self.other), ("new", self.new)):
            e.grid(row=0, column=1, sticky="ew", padx=(px(10), 0))
            for ev in ("<Button-1>", "<Key>"):
                e.bind(ev, lambda _e, k=kind: self.kind.set(k), add="+")
        self.kind.set("target" if self.names["target"] else "new")
        ttk.Label(f, text="提交说明", style="Panel.TLabel", font=FONT_B).pack(anchor="w", pady=(px(12), px(4)))
        self.msg = tk.Text(f, height=4, font=FONT, relief="flat", bd=0, padx=px(8), pady=px(6), highlightthickness=1,
                           highlightbackground=C["line2"], highlightcolor=C["accent"], undo=True)
        self.msg.insert("1.0", f"合并 {R['nodes']['source'][0]} 到 {R['nodes']['target'][0]}：proto / config / XML 参数")
        self.msg.pack(fill="both", expand=True)
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(px(20), px(10)))
        bar.pack(fill="x")
        ttk.Button(bar, text="提交到分支", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right", padx=px(6))
        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()

    def ok(self):
        app, kind = self.app, self.kind.get()
        branch = {"other": self.other, "new": self.new}[kind].get() if kind in ("other", "new") else self.names[kind]
        try:
            p = WB.plan(app.R, app.R["repo"], kind, branch, other_paths=app._last_opt.target_conf is not None)
            files = [{"A": "新增  ", "D": "删除  "}.get(s, "修改  ") + f for s, f in p["changes"]]
            notes = len(app.R["manual"]) + len(app.R["problems"])
            if not messagebox.askyesno(APP, f"提交到分支 {p['branch']}" + ("" if p["old"] else "（新建）") + f"，共 {len(files)} 个文件：\n\n"
                                       + "\n".join(files[:15]) + ("\n…" if len(files) > 15 else "")
                                       + (f"\n\n{p['folder']} 正在使用这个分支，里面的这些文件会一起更新。" if p["folder"] else "")
                                       + (f"\n\n注意：还有 {notes} 项检查问题或无法自动应用的改动，见左侧列表。" if notes else "")
                                       + "\n\n确定提交吗？", parent=self):
                return
            sha, note = WB.commit(p, self.msg.get("1.0", "end-1c"))
        except WB.WriteError as e:
            messagebox.showwarning(APP, app.tr(str(e)), parent=self)
            return
        self.destroy()
        app.written(p, sha, note)


class TextDialog(tk.Toplevel):
    """an error / message whose text can be selected and copied (system message boxes can't)"""

    def __init__(self, app, title, text, kind="error"):
        super().__init__(app)
        self.app = app
        self.title(title)
        self.configure(bg=C["panel"])
        self.geometry(f"{px(860)}x{px(620)}" if kind == "help" else f"{px(720)}x{px(380)}")
        self.transient(app)
        f = ttk.Frame(self, style="Panel.TFrame", padding=(px(16), px(12)))
        f.pack(fill="both", expand=True)
        head = {"error": ("出错了", C["err"]), "warn": ("请注意", C["warn"]), "info": ("提示", C["text"]),
                "help": ("使用说明", C["text"])}[kind]
        ttk.Label(f, text=head[0], style="Title.TLabel", foreground=head[1]).pack(anchor="w")
        ttk.Label(f, text="" if kind == "help" else "下面的文字可以选中复制；发给别人时点「复制诊断信息」，会附上分支、路径和最近的日志。",
                  style="Muted.TLabel").pack(anchor="w", pady=(2, 8))
        fr, t = make_text(f, height=8)
        t.configure(wrap="word")
        fr.pack(fill="both", expand=True)
        set_text(t, text)
        self.text = text
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(px(16), px(10)))
        bar.pack(fill="x")
        ttk.Button(bar, text="关闭", style="Accent.TButton", command=self.destroy).pack(side="right")
        ttk.Button(bar, text="复制诊断信息", command=self.copy_diag).pack(side="right", padx=6)
        ttk.Button(bar, text="复制", command=self.copy).pack(side="right")
        self.msg = ttk.Label(bar, text="", style="MutedBg.TLabel")
        self.msg.pack(side="left")
        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()
        self.focus_set()

    def copy(self):
        self.app.to_clipboard(self.text)
        self.msg.configure(text="已复制")

    def copy_diag(self):
        self.app.to_clipboard(self.app.diagnostics(self.text))
        self.msg.configure(text="已复制诊断信息")


# ======================================================================= text helpers
def make_text(parent, **kw):
    fr = ttk.Frame(parent, style="Panel.TFrame")
    t = tk.Text(fr, wrap="none", font=MONO, relief="flat", bd=0, padx=px(8), pady=px(6), undo=False,
                background=C["panel"], foreground=C["text"], insertwidth=0, **kw)
    ys = ttk.Scrollbar(fr, orient="vertical", command=t.yview)
    xs = ttk.Scrollbar(fr, orient="horizontal", command=t.xview)
    t.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    t.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    fr.rowconfigure(0, weight=1)
    fr.columnconfigure(0, weight=1)
    for tag, col in (("add", C["add"]), ("del", C["del"]), ("chg", C["chg"]), ("src", C["src"]), ("mark", C["mark"])):
        t.tag_configure(tag, background=col)
    t.tag_configure("cur", background=C["cur"])
    t.tag_configure("dline", background=C["dline"])
    t.tag_configure("dchar", background=C["dchar"], foreground="#000000")
    t.tag_raise("dline")
    t.tag_raise("dchar")
    return fr, t


def sel_label(parent, text, font=None, fg=None):
    """text that looks like a label but can be selected and copied with the mouse"""
    t = tk.Text(parent, height=1, wrap="word", font=font or FONT, relief="flat", bd=0, padx=0, pady=1,
                background=C["panel"], foreground=fg or C["text"], insertwidth=0, highlightthickness=0,
                width=1, cursor="xterm")
    set_text(t, text)

    def fit(e=None):
        try:
            n = t.count("1.0", "end", "displaylines")
            n = n[0] if isinstance(n, tuple) else n
            if n and int(t.cget("height")) != n:
                t.configure(height=n)
        except tk.TclError:
            pass
    t.bind("<Configure>", fit)
    t.after(20, fit)
    return t


def set_text(t, s):
    """read-only text: no typing, but selecting and Ctrl+C / right-click copy work"""
    t.configure(state="normal")
    t.delete("1.0", "end")
    t.insert("1.0", s if s is not None else "")
    if not getattr(t, "_ro", False):
        t._ro = True

        def block(e):
            if (e.state & 0x4) and e.keysym.lower() in ("c", "a", "insert"):
                return None                            # Ctrl+C / Ctrl+A
            if e.keysym in ("Up", "Down", "Left", "Right", "Prior", "Next", "Home", "End"):
                return None
            return "break"
        t.bind("<Key>", block)
        t.bind("<<Paste>>", lambda e=None: "break")
        t.bind("<<Cut>>", lambda e=None: "break")
        t.configure(insertwidth=0)


# ======================================================================= main window
class App(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title(APP)
        theme.apply(self)                                      # (also finds the scaling of high-DPI screens)
        self.minsize(px(1100), px(680))
        self.iconphoto(True, theme.logo(self, 64), theme.logo(self, 32))
        self._win = store.load()["window"]           # size and layout of the last time
        self._restore_window()
        self.R = None
        self._note, self._checking = None, False     # the finding shown above the comparison; is a check on its way?
        self.decisions = {}                          # {item: choice}; None = undecided, whatever its file takes
        self.defaults = {}                           # {file: "source" / "target"} for its undecided items; "*" = all files
        self.work = None
        self.busy = False
        self.q = queue.Queue()
        self.log_lines = collections.deque(maxlen=400)
        self.last_error = ""
        for cls in ("TLabel", "Label", "Text"):
            self.bind_class(cls, "<Button-3>", self._label_menu, add="+")
        self.repo_var, self.out_var = tk.StringVar(), tk.StringVar()
        self.adv = {}                                # 高级设置 (form values)
        self.local = None                            # local git dir of the repository (clone cache for links)
        self.names_cache = {}
        # two branches, each with its own node and its own three paths (like the two sides of a compare tool)
        self.P = {i: {"branch": tk.StringVar(), "ref": tk.StringVar(), "proto": tk.StringVar(),
                      "config": tk.StringVar(), "xml": tk.StringVar(), "sdk": tk.StringVar()} for i in (1, 2)}
        self.fetched = set()                         # branches of a git link already downloaded
        self._refresh_seq = 0
        self.same_var = tk.BooleanVar(self, value=True)    # 分支二 uses the same paths as 分支一
        self._swapping = False
        self.dir12 = True                            # merge direction: 分支一 -> 分支二
        self.proto_overrides = {}
        self.edits = {}                              # what was typed into the merged files (see edits.py)
        self._check_job, self._work_lock = None, threading.Lock()
        self.branches = []                           # branches and tags of the repository, for the lists
        self._form_repo = None                       # the repository the fields below belong to
        self._connected = None                       # the repository connected last
        self._save_job = None
        self._refreshing = False
        self._restored = ""
        self._build()
        self._load_state()
        for v in [self.repo_var, self.out_var, self.same_var] + [v for P in self.P.values() for v in P.values()]:
            v.trace_add("write", self._save_soon)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll)
        self.after(300, self.check_update)
        if not git_available():
            self.after(300, lambda: self.warn("没有找到 git，本程序通过它读取各分支的文件。用 Run-Windows.bat 启动会自动下载，也可以自行安装 Git。"))

    # ------------------------------------------------------------ layout
    def _build(self):
        """pages over one bottom bar: 1 = what to merge and PowerShell, 2 = the result (shown when a
        merge is done)"""
        self.top = ttk.Frame(self)
        self.top.pack(fill="x")
        head = ttk.Frame(self.top, style="Panel.TFrame", padding=(px(10), 0))
        head.pack(fill="x")
        self.tabs = theme.TabBar(head, ("设置", "合并结果"), lambda i: self.show_page(i + 1))
        self.tabs.pack(side="left")
        self.tabs.set(1, enabled=False)
        for icon, txt, cmd in (("help", "使用说明", self.show_help),
                               ("update", "检查更新", lambda: self.check_update(manual=True)),
                               ("save", "保存会话", self.save_session), ("open", "打开会话", self.open_session),
                               ("example", "示例", self.try_example)):
            theme.tool_button(head, icon, txt, cmd).pack(side="right", padx=px(1))
        ttk.Frame(self.top, style="Line.TFrame", height=1).pack(fill="x")
        # ---- shown only when there is a newer version (_update_found)
        self.banner = ttk.Frame(self.top, style="Banner.TFrame", padding=(px(16), px(5)))
        self.banner_lbl = ttk.Label(self.banner, text="", style="Banner.TLabel")
        self.banner_lbl.pack(side="left")
        ttk.Button(self.banner, text="以后再说", style="Banner.TButton", command=self.banner.pack_forget).pack(side="right")
        self.update_btn = ttk.Button(self.banner, text="现在更新", style="Banner.TButton", command=self.run_update)
        self.update_btn.pack(side="right", padx=px(6))
        ttk.Button(self.banner, text="看看改了什么", style="Banner.TButton", command=self.show_changes).pack(side="right")
        self._update, self._updating = None, False

        # ---- bottom bar
        bot = ttk.Frame(self, style="Panel.TFrame", padding=(px(20), px(8)))
        bot.pack(side="bottom", fill="x")          # packed before the main area: always fully visible
        ttk.Frame(self, style="Line.TFrame", height=1).pack(side="bottom", fill="x")
        self.result_bar = ttk.Frame(bot, style="Panel.TFrame")          # page 2 only
        self.save_btn = ttk.Button(self.result_bar, text="保存合并结果", style="Accent.TButton", command=self.save,
                                   state="disabled")
        self.save_btn.pack(side="right")
        self.write_btn = ttk.Button(self.result_bar, text="写回分支…", command=self.write_back, state="disabled")
        self.write_btn.pack(side="right", padx=px(8))
        self.report_btn = ttk.Button(self.result_bar, text="查看报告", command=self.open_report, state="disabled")
        self.report_btn.pack(side="right")
        self.outdir_btn = ttk.Button(self.result_bar, text="打开输出目录", command=lambda: self.out_var.get() and
                                     os.path.isdir(self.out_var.get()) and open_path(self.out_var.get()),
                                     state="disabled")
        self.outdir_btn.pack(side="right", padx=px(8))
        self.status = ttk.Label(bot, text="就绪", style="MutedBg.TLabel")
        self.status.pack(side="left", pady=px(6))
        self.prog = ttk.Progressbar(bot, mode="indeterminate", length=px(160))   # shown only while working

        self.pages = ttk.Frame(self)
        self.pages.pack(fill="both", expand=True)
        self._focused, self.page = False, 0
        self._build_setup()
        self._build_result()
        self.show_page(1)
        for key, cmd in (("<F11>", self.toggle_focus), ("<Escape>", lambda: self._focused and self.toggle_focus()),
                         ("<F5>", self.refresh_repo), ("<F7>", lambda: self.jump(-1)), ("<F8>", lambda: self.jump(1)),
                         ("<Control-f>", self.find), ("<Control-grave>", self.toggle_term),
                         ("<Alt-Key-1>", lambda: self.choose_key(1)), ("<Alt-Key-2>", lambda: self.choose_key(2)),
                         ("<Alt-Key-3>", lambda: self.choose_key(3))):
            self.bind(key, lambda e, c=cmd: (c(), "break")[1])

    # ---- page 1: repository on top, then the two nodes side by side
    def _build_setup(self):
        self.page1 = ttk.Frame(self.pages, style="Setup.TFrame")
        self.page1.grid_propagate(False)             # its size is given; else Tk leaves gaps when the settings are hidden
        card = ttk.Frame(self.page1, style="PageCard.TFrame", padding=(px(16), px(14)))
        card.grid(row=0, column=0, sticky="new", padx=px(14), pady=(px(12), 0))
        self._card, self._term_max = card, False
        self.term = term.TerminalPanel(self.page1, self.work_folder, self._drag_term, self.max_term)          # below it, all the room that is left
        self.term.grid(row=1, column=0, sticky="nsew")
        self._term_h = self._number("term", 0, 0, 5000) or None                # None: the room that is left
        self.page1.bind("<Configure>", lambda e: e.widget is self.page1 and self._place_term())
        self.page1.columnconfigure(0, weight=1)
        self._before_term = 1
        self.after(500, self.term.begin)             # when the window is there and the repository is filled in
        top = ttk.Frame(card, style="Panel.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="代码仓", style="Panel.TLabel", font=FONT_LB).grid(row=0, column=0, padx=(0, px(10)))
        e = ttk.Combobox(top, textvariable=self.repo_var, font=FONT_L)
        e.configure(postcommand=lambda: e.configure(values=store.load()["recent"]))
        e.grid(row=0, column=1, sticky="ew")
        e.bind("<Return>", lambda ev: self.connect())
        e.bind("<FocusOut>", lambda ev: self.connect(quiet=True))
        e.bind("<<ComboboxSelected>>", lambda ev: self.connect())
        e.bind("<Button-3>", self._repo_menu)
        self.repo_entry = e
        for col, text, cmd in ((2, "连接", self.connect), (3, "本地…", self.pick_repo), (4, "刷新", self.refresh_repo)):
            b = ttk.Button(top, text=text, style="Set.TButton", command=cmd)
            b.grid(row=0, column=col, padx=(px(6), px(24) if col == 4 else 0))
        self.fetch_btn = b
        ttk.Label(top, text="结果保存到", style="Panel.TLabel", font=FONT_LB).grid(row=0, column=5, padx=(0, px(10)))
        ttk.Entry(top, textvariable=self.out_var, font=FONT_L).grid(row=0, column=6, sticky="ew")
        ttk.Button(top, text="浏览…", style="Set.TButton", command=self.pick_out).grid(row=0, column=7, padx=(px(6), 0))
        top.columnconfigure(1, weight=3, uniform="path")
        top.columnconfigure(6, weight=2, uniform="path")
        self.repo_info = ttk.Label(top, text="填 git 链接（https://… 或 git@…）或本地仓库路径，回车连接；点右边的箭头选最近用过的",
                                   style="Muted.TLabel")
        self.repo_info.grid(row=1, column=1, columnspan=7, sticky="w", pady=(px(3), 0))

        sides = ttk.Frame(card, style="Panel.TFrame")
        sides.pack(fill="x", pady=px(12))
        self.W = {}
        self.W[1] = self._panel(sides, 1)
        self.W[2] = self._panel(sides, 2)
        sides.columnconfigure(0, weight=1, uniform="node")
        sides.columnconfigure(1, minsize=px(16))
        sides.columnconfigure(2, weight=1, uniform="node")

        bot = ttk.Frame(card, style="Panel.TFrame")
        bot.pack(fill="x")
        ttk.Button(bot, text="高级设置…", style="Set.TButton", command=self.edit_adv).pack(side="left")
        self.run_btn = ttk.Button(bot, text="▶  开始合并", style="SetRun.TButton", command=self.start)
        self.run_btn.pack(side="right")
        self.adv_lbl = ttk.Label(bot, text="", style="Muted.TLabel")
        self.adv_lbl.pack(side="left", padx=(px(12), 0))
        self.update_adv_label()

    # ---- page 2: the list of decisions and files, and the comparison
    def _build_result(self):
        self.page2 = ttk.Frame(self.pages)
        self.result_head = ttk.Frame(self.page2, style="Panel.TFrame")
        self.result_head.pack(fill="x")
        bar = ttk.Frame(self.result_head, style="Panel.TFrame", padding=(px(14), px(4)))
        bar.pack(fill="x")
        ttk.Frame(self.result_head, style="Line.TFrame", height=1).pack(fill="x")
        self.rerun_btn = ttk.Button(bar, text="重新合并", command=self.start)
        self.rerun_btn.pack(side="right")
        stats = ttk.Frame(bar, style="Panel.TFrame")
        stats.pack(side="right", padx=(px(12), 0))
        self.stats = {}
        for key, text in (("auto", "自动合并"), ("open", "待你判断"), ("done", "已按选择处理"), ("files", "结果文件"),
                          ("check", "校验")):
            v = ttk.Label(stats, text="—", style="Stat.TLabel", foreground=C["faint"])
            v.pack(side="left")
            ttk.Label(stats, text=text, style="MutedBg.TLabel").pack(side="left", padx=(px(6), px(22)), pady=(px(5), 0))
            self.stats[key] = v
        box = ttk.Frame(bar, style="Small.TFrame", padding=(px(8), px(4)))
        box.pack(side="left")
        self.dir_names = ["", ""]                    # from, to
        self.dir_lbl = [ttk.Label(box, text="", style="Branch.TLabel", anchor="center") for _ in range(2)]
        self.dir_lbl[0].pack(side="left")
        ttk.Label(box, text="merge to", style="AltMuted.TLabel").pack(side="left", padx=px(18))
        self.dir_lbl[1].pack(side="left")
        for k, w in enumerate(self.dir_lbl):
            theme.hint(w, lambda k=k: self.dir_names[k] if self.dir_lbl[k].cget("text") != self.dir_names[k] else "")
        small = ttk.Frame(bar, style="Small.TFrame", padding=px(2))
        small.pack(side="left", padx=(px(10), 0))
        self.dir_btn = theme.IconButton(small, "swap", "互换", self.swap, bg="alt")
        self.dir_btn.pack()
        self._dir_room = lambda: bar.winfo_width() - stats.winfo_reqwidth() - self.rerun_btn.winfo_reqwidth() - \
            small.winfo_reqwidth() - px(226)         # what the two names may take
        bar.bind("<Configure>", lambda e: self._fit_direction())

        self.pw = pw = ttk.PanedWindow(self.page2, orient="horizontal", style="Setup.TPanedwindow")
        pw.pack(fill="both", expand=True)
        self.left = ttk.Frame(pw, style="Setup.TFrame", padding=(px(14), px(8), 0, px(10)))       # two cards, as on page 1
        pw.add(self.left, weight=1)
        self.left_card = left = ttk.Frame(self.left, style="PageCard.TFrame", padding=(px(12), px(12)))
        left.pack(fill="both", expand=True)
        row = ttk.Frame(left, style="Panel.TFrame")
        row.pack(fill="x", pady=(0, px(8)))
        theme.icon_label(row, "search", C["muted"]).pack(side="left", padx=(0, px(6)))
        self.find_var = tk.StringVar(self)
        self.find_entry = ttk.Entry(row, textvariable=self.find_var)
        self.find_entry.pack(side="left", fill="x", expand=True)
        self.find_entry.bind("<Escape>", lambda e: (self.find_var.set(""), "break")[1])
        self.find_var.trace_add("write", lambda *_: self._filter())
        self._rows, self._groups = [], []
        self.all_bar, self._all_refresh = self._default_row(left, lambda: "*")
        self.list_box = left = ttk.Frame(left, style="Node.TFrame", padding=px(5))
        left.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(left, columns=("st",), show="tree headings", selectmode="browse", style="Alt.Treeview")
        self.tree.heading("#0", text="需要你判断的内容 / 文件", anchor="w")
        self.tree.heading("st", text="状态")
        self.tree.column("#0", width=px(310), minwidth=px(60))
        self.tree.column("st", width=px(self._number("status", 135, 40, 800)), minwidth=px(40), anchor="center", stretch=False)
        ys = ttk.Scrollbar(left, orient="vertical", style="Term.Vertical.TScrollbar", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.border = tk.Canvas(self.tree, width=px(1), bg=C["alt"], highlightthickness=0, bd=0, cursor="sb_h_double_arrow")
        self.border.create_line(0, 0, 0, px(4000), fill=C["muted"], dash=(4, 4), width=px(1))
        self._border_x = None                    # while it is dragged
        self.tree.bind("<Configure>", lambda e: self.after_idle(self._place_border))
        for w in (self.tree, self.border):
            w.bind("<Button-1>", self._border_press, add="+")
            w.bind("<B1-Motion>", self._border_drag, add="+")
            w.bind("<ButtonRelease-1>", self._border_drop, add="+")
        self.tree.bind("<Motion>", lambda e: self.tree.configure(cursor="sb_h_double_arrow" if self._at_border(e) else ""))
        self.tree.tag_configure("open", foreground=C["err"])
        self.tree.tag_configure("done", foreground=C["ok"])
        self.tree.tag_configure("partial", foreground=C["warn"])
        self.tree.tag_configure("info", foreground=C["warn"])
        self.tree.tag_configure("grp", font=FONT_B)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())
        self.tree.bind("<Button-3>", self._tree_menu)
        self.tree.bind("<Control-c>", self.copy_tree)
        self.side = side = ttk.Frame(pw, style="Setup.TFrame", padding=(0, px(8), px(14), px(10)))
        self.right = ttk.Frame(side, style="PageCard.TFrame", padding=(px(4), px(4)))
        self.right.pack(fill="both", expand=True)
        pw.add(side, weight=3)
        # ---- the comparison: node one | the merged result, which can be edited
        self._rel = self._item = self._shown_R = None
        self.cmp_box = box = ttk.Frame(self.right, style="Panel.TFrame", padding=(px(12), px(8)))
        top = ttk.Frame(box, style="Panel.TFrame")
        top.pack(fill="x")
        self.focus_btn = theme.IconButton(top, "full", "放大对比", self.toggle_focus)
        self.focus_btn.pack(side="right", padx=(px(6), 0))
        for text, step in (("▼ 下一处", 1), ("▲ 上一处", -1)):
            ttk.Button(top, text=text, command=lambda d=step: self._go_diff(d)).pack(side="right", padx=(px(6), 0))
        self.diff_lbl = ttk.Label(top, text="", style="Muted.TLabel")
        self.diff_lbl.pack(side="right", padx=px(8))
        self.undo_btn = ttk.Button(top, text="还原手动修改", command=self._undo_edits)
        self.file_lbl = ttk.Label(top, text="", style="Title.TLabel")
        self.file_lbl.pack(side="left")
        # what this file takes for the items nobody decided
        self.def_bar, self._def_refresh = self._default_row(box, lambda: self._rel)
        self.def_bar.pack(fill="x", pady=(px(4), 0))
        self.bar = ttk.Frame(box, style="Panel.TFrame")
        self.bar.pack(fill="x", pady=(px(2), px(8)))
        leg = ttk.Frame(box, style="Panel.TFrame")
        leg.pack(side="bottom", fill="x", pady=(px(4), 0))
        for kind, text in (("open", "待判断"), ("done", "已处理")):
            tk.Label(leg, text="   ", bg=compare.KIND[kind][0]).pack(side="left", padx=(0, px(4)))
            ttk.Label(leg, text=text, style="Muted.TLabel").pack(side="left", padx=(0, px(14)))
        self.cmp = compare.Compare(box, self._edited, self._clicked_item, self.choose)
        self.cmp.pack(fill="both", expand=True)

    # ---- the dashed border between the columns of the list: it can be dragged
    def _place_border(self):
        self.border.place(x=self.tree.column("#0", "width"), y=0, relheight=1)

    def _at_border(self, e):
        return e.widget is self.border or abs(e.x - self.tree.column("#0", "width")) <= px(3)

    def _border_press(self, e):
        if self._at_border(e):
            self._border_x = e.x_root - self.tree.column("#0", "width")
            return "break"

    def _border_drag(self, e):
        if self._border_x is None:
            self._place_border()
            return
        t, all_ = self.tree, self.tree.winfo_width()
        w = max(px(60), min(all_ - px(40), e.x_root - self._border_x))
        t.column("#0", width=w)
        t.column("st", width=all_ - w)
        self._place_border()
        return "break"

    def _border_drop(self, e):
        if self._border_x is not None:
            self._border_x = None
            self._save_soon()
            return "break"
        self.after_idle(self._place_border)

    def show_page(self, n):
        if n == self.page:
            return
        if self._focused:
            self.toggle_focus()
        self.page = n
        self.tabs.select(n - 1)
        for page, i in ((self.page1, 1), (self.page2, 2)):
            if i == n:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()
        if n == 2:
            self.result_bar.pack(side="right")
            if not getattr(self, "_sash_set", False):
                self._sash_set = True
                self.update_idletasks()
                self.pw.sashpos(0, int(self.pw.winfo_width() * self._number("sash", .31, .1, .8)))
        else:
            self.result_bar.pack_forget()

    # ---- window size and layout, kept for the next start
    def _number(self, key, default, lo, hi):
        v = self._win.get(key)
        return min(hi, max(lo, v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else default

    def _restore_window(self):
        m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(self._win.get("geometry") or ""))
        w, h = (int(m[1]), int(m[2])) if m else (px(1400), px(860))
        # the place only when it is still on the main screen (another monitor may be gone)
        here = m and 0 <= int(m[3]) < self.winfo_screenwidth() - px(200) and 0 <= int(m[4]) < self.winfo_screenheight() - px(200)
        self.geometry(f"{w}x{h}" + (f"+{m[3]}+{m[4]}" if here else ""))
        if self._win.get("zoomed", True):
            try:
                self.state("zoomed")
            except tk.TclError:
                pass

    def _window_state(self):
        w = dict(self._win, zoomed=self.state() == "zoomed", term=self._term_h or 0,
                 status=round(self.tree.column("st", "width") / px(100) * 100))
        if self.state() == "normal":
            w["geometry"] = self.geometry()
        if self.page == 2 and not self._focused and self.pw.winfo_width() > 1:
            w["sash"] = round(self.pw.sashpos(0) / self.pw.winfo_width(), 3)
        self._win = w
        return w

    def _clear_right(self):
        self.cmp.flush()
        self._rel = self._item = None
        self.cmp_box.pack_forget()
        for w in self.right.winfo_children():
            if w is not self.cmp_box:
                w.destroy()

    @staticmethod
    def _wrap(label):
        """the text breaks at the width the label really has"""
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(50, e.width - 2)))
        return label

    def toggle_focus(self):
        """page 2: the comparison alone in the window, and back"""
        if self.page != 2:
            return
        self._focused = not self._focused
        if self._focused:
            self._sash = self.pw.sashpos(0)
            self.top.pack_forget()
            self.result_head.pack_forget()
            self.pw.forget(self.left)
        else:
            self.top.pack(fill="x", before=self.pages)
            self.result_head.pack(fill="x", before=self.pw)
            self.pw.insert(0, self.left, weight=1)
            self.update_idletasks()
            self.pw.sashpos(0, self._sash)
        self.side.configure(padding=(px(14) if self._focused else 0, px(8), px(14), px(10)))
        self.focus_btn.show(*(("back", "还原") if self._focused else ("full", "放大对比")))

    # ------------------------------------------------------------ terminal
    def _place_term(self):
        """the settings above, the terminal below: as high as it was pulled, else all that is left"""
        h = None if self._term_max or self._term_h is None else \
            max(px(130), min(px(self._term_h), self.page1.winfo_height() - px(80)))
        self.page1.rowconfigure(0, weight=0 if h is None else 1)
        self.page1.rowconfigure(1, weight=1 if h is None else 0, minsize=h or 0)

    def _drag_term(self, y):
        self._term_h = None if y is None else max(130, round((self.page1.winfo_rooty() + self.page1.winfo_height() - y) / px(100) * 100))
        if self._term_max:
            self.max_term()
        self._place_term()

    def max_term(self):
        """the terminal alone on the page, or the settings again"""
        self._term_max = not self._term_max
        if self._term_max:
            self._card.grid_remove()
        else:
            self._card.grid()
        self.term.maximized(self._term_max)
        self._place_term()
        self.term.grid_configure(row=1)              # Tk lays the page out again

    def toggle_term(self):
        """Ctrl+`: into the terminal below the settings, and back to the page before"""
        if self.page == 1 and self.term.focused():
            self.focus_set()
            self.show_page(self._before_term if self.R else 1)
            return
        self._before_term = self.page
        self.show_page(1)
        self.update_idletasks()
        self.term.show()

    def work_folder(self):
        """where a terminal starts: the local repository; a git link has only a cache, then the output folder"""
        for p in ("" if self.is_link() else self.local or self.repo_var.get().strip(), self.out_var.get().strip()):
            if p and os.path.isdir(p):
                return os.path.normpath(p)
        return os.path.expanduser("~")

    # ------------------------------------------------------------ a newer version of this tool
    def check_update(self, manual=False):
        """in the background; at start only a newer version is shown, a failed check just goes to the log"""
        if self._updating:
            return
        self._updating = True
        if manual:
            self.set_status("正在检查更新 …")
        threading.Thread(target=lambda: self.q.put(("update", (manual, updater.check()))), daemon=True).start()

    def _update_found(self, manual, u):
        self._updating = False
        if u["behind"]:
            self._update = u
            self.banner_lbl.configure(text=u["message"])
            self.update_btn.configure(text="现在更新", command=self.run_update,
                                      state="normal" if u["state"] == "behind" else "disabled")
            self.banner.pack(fill="x")
        if manual:
            self.set_status(u["message"], err=u["state"] == "error")
            if u["state"] == "error":
                self.warn(u["message"])
        else:
            self.log_lines.append(time.strftime("%H:%M:%S ") + "检查更新：" + u["message"])

    def show_changes(self):
        TextDialog(self, "新版本的改动", self._update["log"], "info")

    def run_update(self):
        if self.busy or self._updating:
            self.set_status("正在合并或检查更新，完成后再更新")
            return
        self._updating = True
        self.update_btn.configure(state="disabled")
        self.banner_lbl.configure(text="正在更新 …")
        threading.Thread(target=lambda: self.q.put(("updated", updater.update())), daemon=True).start()

    def _updated(self, ok, why):
        self._updating = False
        self.update_btn.configure(state="normal")
        if not ok:
            self.banner_lbl.configure(text=self._update["message"])
            self.error(why, "更新失败")
            return
        self.banner_lbl.configure(text="已更新，重启后生效")
        self.update_btn.configure(text="现在重启", command=self.restart)

    def restart(self):
        if self.busy:
            self.set_status("正在合并，完成后再重启")
            return
        self.on_close()
        updater.relaunch(sys.argv)

    # ------------------------------------------------------------ pickers
    def pick_repo(self):
        d = filedialog.askdirectory(title="选择本地 git 仓库", initialdir=self.repo_var.get() or None)
        if d:
            self.repo_var.set(d)
            self.connect()

    def edit_adv(self):
        AdvancedDialog(self)

    def update_adv_label(self):
        names = {k: l for k, l, *_ in ADV_FIELDS}
        used = [names[k] for k in names if self.adv.get(k)]
        self._save_soon()
        self.adv_lbl.configure(text=("已设置：" + "、".join(used)) if used else "基线、冻结目录、外部依赖等，一般不用设")

    def fill_paths_from(self, conf):
        """a path configuration yaml fills 分支一's three paths"""
        for k, key in (("proto_dir", "proto"), ("config", "config"), ("xml", "xml")):
            val = conf.get(k)
            if val:
                self.P[1][key].set("; ".join(val) if isinstance(val, list) else str(val))
        self.sync_same()

    def pick_out(self):
        d = filedialog.askdirectory(title="合并结果保存到", initialdir=self.out_var.get() or None)
        if d:
            self.out_var.set(d)

    def add_sdk(self, i, folder):
        if folder:
            p = filedialog.askdirectory(title=f"{self.NAMES[i]}：选择依赖包文件夹")
        else:
            p = filedialog.askopenfilename(title=f"{self.NAMES[i]}：选择依赖包", filetypes=[
                ("压缩包", "*.tar.gz *.tgz *.tar *.zip *.tar.bz2 *.tar.xz"), ("全部", "*.*")])
        if p:
            cur = [x.strip() for x in self.P[i]["sdk"].get().split(";") if x.strip()]
            self._set_path(i, "sdk", "; ".join(dict.fromkeys(cur + [p])))
            self._sig = None

    def sdk_list(self, i):
        k = 1 if (i == 2 and self.same_var.get()) else i
        return [x.strip() for x in self.P[k]["sdk"].get().split(";") if x.strip()]

    def is_link(self):
        return E.is_url(self.repo_var.get())

    def node_ref(self, i):
        """the commit to use for a node: its commit id, or the head of its branch"""
        ref = self.P[i]["ref"].get().strip()
        br = self.P[i]["branch"].get().strip()
        return ref or br

    def connect(self, quiet=False):
        """local repository dir for the given link / path. A link only gets an empty local cache here; the two
        branches are downloaded when they are filled in."""
        spec = self.repo_var.get().strip()
        if not spec:
            return
        if getattr(self, "_connected", None) == spec and self.local:
            return
        self.repo_info.configure(text="正在连接 …", foreground=C["muted"])
        link = E.is_url(spec)

        def job():
            try:
                d = E.local_repo(spec, log=lambda m: self.q.put(("log", m)), fetch=False)
                self.q.put(("connected", (spec, d, E.branch_names(d, link, refresh=True))))
            except E.EngineError as e:
                self.q.put(("connect_err", str(e)))
            except Exception as e:
                self.q.put(("connect_err", f"连接失败：{e}"))
        threading.Thread(target=job, daemon=True).start()

    def _connected_ok(self, spec, d, names):
        if spec != self.repo_var.get().strip():
            return                                   # another one was typed meanwhile
        self.local, self._connected, self.branches = d, spec, names
        self.names_cache, self.fetched = {}, set()
        n = len(names)
        self.repo_info.configure(text=(f"已连接 git 链接：远端共 {n} 个分支 / 标签，只会下载你填写的两个分支"
                                       if E.is_url(spec) else f"已连接本地仓库：{n} 个分支 / 标签"), foreground=C["ok"])
        saved = store.use_repo(spec)["repos"].get(spec)
        other, self._form_repo = spec != self._form_repo, spec
        if other and saved:
            self._apply_fields(saved)
            self.set_status("代码仓已连接，已填回上次在这个代码仓里的设置")
        else:
            self.set_status("代码仓已连接")
        self.refresh()

    def _repo_menu(self, e):
        spec = self.repo_var.get().strip()
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="从最近使用中去掉这个代码仓（连同记住的设置）", command=lambda: self._forget_repo(spec),
                      state="normal" if spec in store.load()["recent"] else "disabled")
        m.tk_popup(e.x_root, e.y_root)

    def _forget_repo(self, spec):
        self._form_repo = None                       # not saved again by the next change
        self._connected = None                       # the repository connected last
        store.forget_repo(spec)
        self.set_status("已从最近使用中去掉")

    def refresh_repo(self):
        """fetch the latest state of the remote; branches of the user's own repository are never moved"""
        if not self.local or getattr(self, "_connected", None) != self.repo_var.get().strip():
            self.connect()
            return
        if self._refreshing or self.busy:
            return
        self._refreshing = True
        self.fetch_btn.configure(state="disabled")
        self.set_status("正在拉取最新 …")
        spec, d, link = self._connected, self.local, self.is_link()
        refs = {i: self.node_ref(i) for i in (1, 2)}
        branches = [self.P[i]["branch"].get().strip() for i in (1, 2)]

        def sha(ref):
            try:
                return E.resolve(d, ref) if ref else None
            except E.EngineError:
                return None

        def job():
            from . import quick as Q
            try:
                before = {i: sha(r) for i, r in refs.items()}
                got = True
                if link:
                    E.local_repo(spec, fetch=True, branches=[b for b in branches if b])
                else:
                    got = E.fetch_local(d)
                out = []
                for i, r in refs.items():
                    a, b = before[i], sha(r)
                    if b and a and a != b:
                        n = Q.git(d, "rev-list", "--count", f"{a}..{b}")
                        out.append(f"{self.NAMES[i]}有 {n} 个新提交")
                text = "这个本地仓库没有远端，已重新读取分支" if not got else \
                    "已拉取最新：" + ("，".join(out) + "，重新合并后生效" if out else "两个分支没有变化")
                self.q.put(("refreshed", (spec, E.branch_names(d, link), text, "")))
            except (E.EngineError, RuntimeError) as e:
                self.q.put(("refreshed", (spec, None, "刷新失败", str(e))))
        threading.Thread(target=job, daemon=True).start()

    def _refreshed(self, spec, names, text, err):
        self._refreshing = False
        self.fetch_btn.configure(state="normal")
        if spec == getattr(self, "_connected", None) and names is not None:
            self.branches = names
            self.names_cache.clear()
            self.fetched |= {self.P[i]["branch"].get().strip() for i in (1, 2)} - {""} if self.is_link() else set()
            self.refresh(quiet=True)
        self.set_status(text, err=bool(err))
        if err:
            self.error(err, "刷新失败")

    def branch_list(self, text):
        """for the drop-down: all, or those containing what was typed"""
        text = text.strip().lower()
        if not text or text in (n.lower() for n in self.branches):
            return self.branches
        return [n for n in self.branches if all(w in n.lower() for w in text.split())]

    def pick_commit(self, i):
        br = self.P[i]["branch"].get().strip()
        try:
            rows = E.recent_commits(self.local, br, 500) if self.local and br else None
        except (E.EngineError, RuntimeError):
            rows = None
        if rows is None:
            messagebox.showinfo(APP, f"请先连接代码仓，并选好{self.NAMES[i]}的分支。"
                                     + ("\n用 git 链接时分支第一次要下载，稍等几秒再点。" if self.is_link() else ""))
            return
        got = PickDialog(self, f"{self.NAMES[i]}：{br} 的提交", (("提交号", 90), ("时间", 140), ("作者", 120), ("说明", 420)),
                         rows).result
        if got:
            self.P[i]["ref"].set(got)
            self.refresh(i)

    def names(self, ref):
        """file list of one node (cached)"""
        if not self.local or not ref:
            return None
        if ref not in self.names_cache:
            from . import quick as Q
            try:
                self.names_cache[ref] = Q.git(self.local, "ls-tree", "-r", "--name-only", ref).splitlines()
            except RuntimeError:
                return None
        return self.names_cache[ref]

    def show_nodes(self):
        self.refresh()

    def check_paths(self, which=None):
        self.refresh(which)

    def refresh(self, which=None, quiet=False):
        """node line (commit, date, author) and "found N files" under each node — computed in the background, so
        typing never waits for git; a git link downloads a node's branch here the first time it is needed"""
        if not hasattr(self, "W"):
            return
        if self.same_var.get():
            for k in ("proto", "config", "xml", "sdk"):
                if self.P[2][k].get() != self.P[1][k].get():
                    self.P[2][k].set(self.P[1][k].get())
        if not self.local:
            return
        jobs = []
        for i in ((which,) if which else (1, 2)):
            try:
                conf, conf_dir = self.side_conf(i)
            except E.EngineError:
                conf, conf_dir = None, None
            jobs.append((i, self.node_ref(i), self.P[i]["branch"].get().strip(), conf, conf_dir))
        spec, link = self.repo_var.get().strip(), self.is_link()
        self._refresh_seq += 1
        seq = self._refresh_seq

        def job():
            from . import quick as Q
            import fnmatch
            out = []
            for i, ref, br, conf, conf_dir in jobs:
                info, col, match, mcol = "", C["muted"], "", C["muted"]
                try:
                    if link and br and br not in self.fetched:
                        self.q.put(("log", f"正在下载分支 {br} …（只取这个分支）"))
                        E.local_repo(spec, fetch=True, branches=[br])
                        self.fetched.add(br)
                        self.names_cache.clear()
                    if ref:
                        try:
                            info = Q.describe(self.local, E.resolve(self.local, ref))
                            if not link and ref == br:
                                try:
                                    up = Q.git(self.local, "rev-parse", "--abbrev-ref", br + "@{u}")
                                    n = Q.git(self.local, "rev-list", "--count", f"refs/heads/{br}..{up}")
                                    if n != "0":
                                        info, col = f"比 {up} 落后 {n} 个提交，要用最新的请选 {up}　" + info, C["warn"]
                                except RuntimeError:
                                    pass                         # not a local branch, or it follows none
                        except Exception:
                            info, col = (f"找不到 {ref}" + ("：用 git 链接时先填分支名" if link and not br else
                                                         "（提交号或分支名不对？）")), C["err"]
                    names = self.names(ref) if ref and col != C["err"] else None
                    if names is not None and conf:
                        prof, pats = Q.build_profile(conf, conf_dir)
                        n_cfg = sum(1 for n in names if fnmatch.fnmatchcase(n, pats[0]))
                        n_xml = sum(1 for n in names if any(fnmatch.fnmatchcase(n, p) for p in pats[1:-1]))
                        pd = prof.proto["dir"].rstrip("/")
                        n_pro = sum(1 for n in names if (n.startswith(pd + "/") or not pd) and n.endswith(".proto"))
                        match = f"在这个分支中找到：proto {n_pro} 个，config {n_cfg} 个，XML {n_xml} 个"
                        mcol = C["ok"] if n_cfg and n_pro else C["err"]
                except (E.EngineError, SystemExit) as e:
                    info, col = str(e).splitlines()[0][:120], C["err"]
                except Exception as e:
                    match, mcol = f"检查失败：{str(e)[:80]}", C["err"]
                out.append((i, info, col, match, mcol))
            self.q.put(("nodes", (seq, out, quiet)))
        threading.Thread(target=job, daemon=True).start()

    NAMES = {1: "分支一", 2: "分支二"}

    def _panel(self, parent, i):
        P = self.P[i]
        lf = ttk.Frame(parent, style="Node.TFrame", padding=(px(14), px(8)))
        head = ttk.Frame(lf, style="Alt.TFrame")
        head.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, px(4)))
        theme.badge(head, str(i), bg="alt").pack(side="left")
        ttk.Label(head, text=self.NAMES[i], style="AltTitle.TLabel").pack(side="left", padx=(px(8), 0))
        lf.grid(row=0, column=0 if i == 1 else 2, sticky="nsew")
        w = {"frame": lf}

        def row(r, label, var, kind):
            ttk.Label(lf, text=label, style="AltForm.TLabel").grid(row=r + 1, column=0, sticky="e", padx=(0, px(8)), pady=px(2))
            e = ttk.Entry(lf, style="Alt.TEntry", textvariable=var, font=FONT_L)
            e.grid(row=r + 1, column=1, sticky="ew", pady=px(2))
            e.bind("<FocusOut>", lambda ev: self.refresh(i))
            b = ttk.Button(lf, style="Alt.TButton", text="选择…", command=lambda: self.pick(i, kind))
            b.grid(row=r + 1, column=2, sticky="w", padx=(px(6), 0))
            return e, [b]

        ttk.Label(lf, text="分支", style="AltForm.TLabel", font=FONT_LB).grid(row=1, column=0, sticky="e", padx=(0, px(8)), pady=px(2))
        cf = ttk.Frame(lf, style="Alt.TFrame")
        cf.grid(row=1, column=1, columnspan=2, sticky="ew", pady=px(2))
        b = ttk.Combobox(cf, style="Alt.TCombobox", textvariable=P["branch"], font=MONO)
        b.configure(postcommand=lambda: b.configure(values=self.branch_list(P["branch"].get())))
        b.bind("<<ComboboxSelected>>", lambda ev: self.refresh(i))
        b.grid(row=0, column=0, sticky="ew")
        e = b
        e.bind("<FocusOut>", lambda ev: self.refresh(i))
        e.bind("<Return>", lambda ev: self.refresh(i))
        ttk.Label(cf, text="提交号", style="AltForm.TLabel").grid(row=0, column=1, padx=(px(10), px(6)))
        e = ttk.Entry(cf, style="Alt.TEntry", textvariable=P["ref"], font=MONO, width=10)
        ttk.Button(cf, style="Alt.TButton", text="…", command=lambda: self.pick_commit(i)).grid(row=0, column=3, padx=(px(6), 0))
        e.grid(row=0, column=2, sticky="ew")
        cf.columnconfigure(0, weight=3)
        cf.columnconfigure(2, weight=1)
        e.bind("<FocusOut>", lambda ev: self.refresh(i))
        e.bind("<Return>", lambda ev: self.refresh(i))
        if i == 2:
            box = tk.Label(head, text=" 路径和依赖包与分支一相同", font=FONT_L, compound="left", bg=C["alt"], bd=0, cursor="hand2")
            box._no_copy = True
            box.pack(side="right")

            def paint(*_):
                on = self.same_var.get()
                box.configure(image=theme.check_image(on), fg=C["accent"] if on else C["text2"])

            def toggle(_e=None):
                self.same_var.set(not self.same_var.get())
                self.sync_same()
            box.bind("<Button-1>", toggle)
            self.same_var.trace_add("write", paint)
            paint()
        w["info"] = ttk.Label(lf, text=NO_COMMIT, style="AltMuted.TLabel")
        w["info"].grid(row=3, column=1, columnspan=2, sticky="w")
        w["proto"] = row(3, "proto 目录", P["proto"], "proto")
        w["config"] = row(4, "config 路径", P["config"], "config")
        w["xml"] = row(5, "XML 路径", P["xml"], "xml")
        ttk.Label(lf, text="依赖包", style="AltForm.TLabel").grid(row=7, column=0, sticky="e", padx=(0, px(8)), pady=px(2))
        e = ttk.Entry(lf, style="Alt.TEntry", textvariable=P["sdk"], font=FONT_L)
        e.grid(row=7, column=1, sticky="ew", pady=px(2))
        bf = ttk.Frame(lf, style="Alt.TFrame")
        bf.grid(row=7, column=2, sticky="w", padx=(px(6), 0))
        b1 = ttk.Button(bf, style="Alt.TButton", text="压缩包…", command=lambda: self.add_sdk(i, False))
        b1.pack(side="left")
        b2 = ttk.Button(bf, style="Alt.TButton", text="文件夹…", command=lambda: self.add_sdk(i, True))
        b2.pack(side="left", padx=(px(6), 0))
        w["sdk"] = (e, [b1, b2])
        w["match"] = ttk.Label(lf, text="可选：依赖包 = proto 引用的仓库外文件（如 SDK 的 .tar.gz / .zip / 文件夹），; 分隔",
                               style="AltMuted.TLabel")
        w["match"].grid(row=8, column=1, columnspan=2, sticky="w")
        lf.columnconfigure(1, weight=1)
        return w

    def sync_same(self):
        """分支二 follows 分支一's paths while the box is ticked"""
        same = self.same_var.get()
        for k in ("proto", "config", "xml", "sdk"):
            if same:
                self.P[2][k].set(self.P[1][k].get())
            e, bs = self.W[2][k]
            e.configure(state="disabled" if same else "normal")
            for b in bs:
                b.configure(state="disabled" if same else "normal")
        self.check_paths(2)

    def flip(self):
        self.dir12 = not self.dir12
        self._sig = None
        self._save_soon()

    def swap(self):
        """the button of the result page: merge the other way round, at once; each direction keeps its own choices"""
        if self.busy:
            return
        self.cmp.flush()
        self._swapping = True
        self.flip()
        self._show_direction()
        self.start()
        if not self.busy:                            # something in the settings is missing
            self._swap_failed()

    def _swap_failed(self):
        if self._swapping:
            self._swapping = False
            self.flip()
            self._show_direction()

    def _show_direction(self):
        self.dir_names = [self.P[i]["branch"].get().strip() or self.node_ref(i) for i in (self.src_i, self.tgt_i)]
        self._fit_direction()

    def _fit_direction(self):
        """both boxes are equally wide, with room for long names; what does not fit loses its middle"""
        one = tkfont.Font(root=self, font=FONT_LB).measure("0")
        most = max(10, min(40, self._dir_room() // 2 // one))
        n = min(most, max([18] + [len(t) + 2 for t in self.dir_names]))
        for w, t in zip(self.dir_lbl, self.dir_names):
            k = (n - 2) // 2
            w.configure(width=n, text=t if len(t) <= n else t[:k] + "…" + t[-k:])

    @property
    def src_i(self):
        return 1 if self.dir12 else 2

    @property
    def tgt_i(self):
        return 2 if self.dir12 else 1

    def choice_label(self, key):
        if key == "source":
            return "用" + self.NAMES[self.src_i]
        if key == "target":
            return "用" + self.NAMES[self.tgt_i]
        return CHOICE_CN[key]

    def role(self, r):
        """display name of a role: 'source' -> 分支一（feature/x）"""
        i = self.src_i if r == "source" else self.tgt_i
        ref = self.node_ref(i)
        return self.NAMES[i] + (f"（{ref}）" if ref else "")

    def tr(self, text):
        """engine texts speak of 来源 / 目标: show them as 分支一 / 分支二"""
        if not isinstance(text, str):
            return text
        text = text.replace("来源分支", "来源").replace("目标分支", "目标")
        return text.replace("来源", self.NAMES[self.src_i]).replace("目标", self.NAMES[self.tgt_i])

    def side_paths(self, i):
        k = 1 if (i == 2 and self.same_var.get()) else i
        P = self.P[k]
        out = {}
        if P["proto"].get().strip():
            out["proto_dir"] = P["proto"].get().strip()
        if P["config"].get().strip():
            out["config"] = P["config"].get().strip()
        xml = [x.strip() for x in P["xml"].get().split(";") if x.strip()]
        if xml:
            out["xml"] = xml
        return out

    def side_conf(self, i):
        """path configuration of one node = 高级设置 + that node's three paths"""
        conf, _, _, _ = adv_to_conf(self.adv)
        conf.update(self.side_paths(i))
        k = 1 if (i == 2 and self.same_var.get()) else i
        for key, t in (("proto_dir", "proto 目录"), ("config", "config 路径"), ("xml", "XML 路径")):
            if not conf.get(key):
                raise E.EngineError(f"请填写{self.NAMES[k]}的 {t}（相对于代码仓根目录，可点「选择…」）")
        return conf, os.getcwd()

    def options(self):
        if not self.repo_var.get().strip():
            raise E.EngineError("请填写代码仓（git 链接或本地路径）")
        if not self.local or getattr(self, "_connected", None) != self.repo_var.get().strip():
            raise E.EngineError("代码仓还没连接上：在代码仓一栏按回车或点「连接」")
        for i in (1, 2):
            if not self.node_ref(i):
                raise E.EngineError(f"请填写{self.NAMES[i]}的分支（或提交号）")
            if self.is_link() and not self.P[i]["branch"].get().strip():
                raise E.EngineError(f"用 git 链接时请填写{self.NAMES[i]}的分支名（只下载这个分支）")
        sconf, conf_dir = self.side_conf(self.src_i)
        tconf, _ = self.side_conf(self.tgt_i)
        _, ext, xml_map, base = adv_to_conf(self.adv)
        ext_args = []
        for side, role in ((self.src_i, ("base", "source")), (self.tgt_i, ("target",))):
            for name, spec in ext[side]:
                for r in role:
                    ext_args.append(f"{name}:{r}={spec}")
        return E.Options(self.local, conf=sconf, conf_dir=conf_dir, target_conf=None if tconf == sconf else tconf,
                         source=self.node_ref(self.src_i), target=self.node_ref(self.tgt_i),
                         base=base or None, ext=ext_args, xml_map=xml_map, proto_overrides=self.proto_overrides,
                         sdk=self.sdk_list(self.src_i), target_sdk=self.sdk_list(self.tgt_i))

    def _optsig(self, opt):
        return (opt.repo, json.dumps([opt.conf, opt.target_conf, opt.sdk, opt.target_sdk],
                                     sort_keys=True, default=str),
                opt.source, opt.target, opt.base)

    def _set_path(self, i, key, val):
        self.P[i][key].set(val)
        if i == 1 and self.same_var.get():
            self.P[2][key].set(val)
        self.check_paths()

    def pick(self, i, kind):
        """choose a path from the node's tree in git"""
        import re as _re
        if not self.local:
            messagebox.showinfo(APP, "请先填写代码仓并连接")
            return
        ref = self.node_ref(i)
        names = self.names(ref) if ref else None
        if names is None:
            messagebox.showinfo(APP, f"请先填写{self.NAMES[i]}的名称（或提交号），路径从这个分支里选。"
                                     + ("\n用 git 链接时分支第一次要下载，稍等几秒再点。" if self.is_link() else ""))
            return
        nm = self.NAMES[i]
        if kind == "proto":
            d = BrowseDialog(self, [n for n in names if n.endswith(".proto")], f"{nm}：proto 所在的文件夹").result
            if d:
                self._set_path(i, "proto", d)
        elif kind == "config":
            # a folder: every *.config file in it is read
            d = BrowseDialog(self, names, f"{nm}：config 所在的文件夹").result
            if d:
                self._set_path(i, "config", d.rstrip("/") + "/*.config")
        else:
            # one XML file, exactly the one chosen
            d = BrowseDialog(self, names, f"{nm}：机器常数 XML 文件", "file", (".xml",)).result
            if d:
                self._set_path(i, "xml", d)

    def start(self, keep_decisions=False):
        if self.busy:
            return
        self.cmp.flush()
        try:
            opt = self.options()
        except E.EngineError as e:
            self.warn(str(e))
            return
        self._last_opt = opt
        sig = self._optsig(opt)
        if not keep_decisions and getattr(self, "_sig", None) != sig:
            self.decisions, self.proto_overrides, self.edits, self.defaults = {}, {}, {}, {}
            opt.proto_overrides = {}
            restore = True
        else:
            restore = False
        self._sig, self._restored = sig, ""
        if self.work is None:
            self.work = tempfile.mkdtemp(prefix="cfgmerge_app_")
        self._stop_check()
        self.cmp.set_editable(False)
        self.busy = True
        for b in (self.run_btn, self.rerun_btn, self.save_btn, self.write_btn):
            b.configure(state="disabled")
        self.dir_btn.enable(False)
        self.prog.pack(side="left", padx=12)
        self.prog.start(12)
        self.set_status("正在合并 …")
        dec, defaults = dict(self.decisions), dict(self.defaults)
        refetch = self.is_link() and not keep_decisions
        spec = self.repo_var.get().strip()
        branches = [self.P[i]["branch"].get().strip() for i in (1, 2)]

        def job():
            try:
                if refetch:              # a new run takes the latest state of the two branches (re-runs don't)
                    E.local_repo(spec, log=lambda m: self.q.put(("log", m)), fetch=True, branches=branches)
                    self.fetched |= set(b for b in branches if b)
                    self.names_cache.clear()
                commits, saved = store.saved_choices(spec, sig) if restore else (None, {})
                if saved:
                    # choices about parameters carry the values they were made for; those about proto and whole files don't
                    same = commits == [E.resolve(opt.repo, opt.source), E.resolve(opt.repo, opt.target)]
                    dec.update({k: v for k, v in saved.items() if same or not k.startswith(("P", "F", DEFAULT))})
                    self.q.put(("restored", (dict(dec), len(saved) - len(dec))))
                    defaults.update({k[len(DEFAULT):]: v for k, v in dec.items() if k.startswith(DEFAULT)})
                    for k in [k for k in dec if k.startswith((EDIT, DEFAULT))]:
                        del dec[k]
                opt.markers = False                  # undecided places show node two, coloured
                with self._work_lock:                # not while the files are still being checked
                    R = E.compute_with_defaults(opt, dec, defaults, work=self.work, log=lambda m: self.q.put(("log", m)))
                self.q.put(("done", R))
            except E.EngineError as e:
                self.q.put(("error", str(e)))
            except Exception as e:
                self.q.put(("error", f"内部错误：{e}\n\n{traceback.format_exc()}"))
        threading.Thread(target=job, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self.set_status(val)

                elif kind == "nodes":
                    seq, rows, quiet = val
                    for i, info, col, match, mcol in rows:
                        self.W[i]["info"].configure(text=info or NO_COMMIT, foreground=col)
                        self.W[i]["match"].configure(text=match, foreground=mcol)
                    if not self.busy and not quiet and self.status.cget("text").startswith("正在"):
                        self.set_status("就绪")
                elif kind in ("connected", "connect_err"):
                    if kind == "connected":
                        self._connected_ok(*val)
                        self.term.moved()
                    else:
                        self.local = None
                        self.repo_info.configure(text=val.splitlines()[0][:160], foreground=C["err"])
                        self.error(val, "连接失败")
                elif kind == "refreshed":
                    self._refreshed(*val)
                elif kind == "restored":
                    got, dropped = val
                    self._take_choices(got)
                    self._restored = f"已接上次的 {self._n_chosen()} 项选择" + \
                        ("和默认选择" if self.defaults else "") + \
                        (f"和 {len(self.edits)} 个文件的手动修改" if self.edits else "") + \
                        (f"（分支有更新，{dropped} 项 proto / 文件选择要重新确认）" if dropped else "") + "。"
                elif kind == "checked":
                    self._checked(*val)
                elif kind == "update":
                    self._update_found(*val)
                elif kind == "updated":
                    self._updated(*val)
                elif kind == "done":
                    self._finished(val)
                elif kind == "error":
                    self.busy = False
                    self.prog.stop()
                    self.prog.pack_forget()
                    self._ready()
                    self._show_state()
                    self._swap_failed()
                    self.set_status("合并失败", err=True)
                    self.error(self.tr(val) + self.node_context(), "合并失败")
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def node_context(self):
        """appended to every merge error: which branch / commit each node was"""
        opt = getattr(self, "_last_opt", None)
        res = getattr(opt, "resolved_nodes", None) or {}
        out = ["", "", "—— 本次合并的分支 ——"]
        for i, role in ((self.src_i, "source"), (self.tgt_i, "target")):
            P = self.P[i]
            br, cm = P["branch"].get().strip(), P["ref"].get().strip()
            what = f"分支 {br or '（未填）'}" + (f"，提交号 {cm}" if cm else "，最新提交")
            r = res.get(role)
            got = f"  →  {r[2]}" if r else ""
            out.append(f"{self.NAMES[i]}（{'改动来源' if role == 'source' else '合入目标'}）：{what}{got}")
        b = res.get("base")
        base_in = (self.adv.get("base") or "").strip()
        out.append(f"基线：{base_in or '自动（两个分支的分叉点）'}" + (f"  →  {b[2]}" if b else ""))
        out.append(f"代码仓：{self.repo_var.get().strip()}")
        return "\n".join(out)

    def set_status(self, text, err=False):
        text = self.tr(text)
        self.status.configure(text=text, foreground=C["err"] if err else C["muted"])
        self.log_lines.append(time.strftime("%H:%M:%S ") + text)

    def error(self, text, title="出错了"):
        self.log_lines.append(time.strftime("%H:%M:%S ") + "错误：" + text)
        self.last_error = text
        TextDialog(self, title, text, "error")

    def warn(self, text, title="请注意"):
        TextDialog(self, title, text, "warn")

    def to_clipboard(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()

    def diagnostics(self, extra=""):
        """everything needed to reproduce a problem, as plain text"""
        out = ["cfgmerge 诊断信息", time.strftime("时间：%Y-%m-%d %H:%M:%S"), f"程序：{sys.executable}"]
        try:
            from . import quick as Q
            out.append("git：" + subprocess.run(["git", "--version"], capture_output=True, text=True,
                                               creationflags=Q.NOWIN).stdout.strip())
        except Exception:
            out.append("git：未找到")
        sess = self.session()
        sess.pop("decisions", None)
        out.append("设置：" + json.dumps(sess, ensure_ascii=False, indent=1))
        if self.R:
            n = self.R["nodes"]
            out.append("分支：" + "；".join(f"{k} {v[0]} -> {v[2]}" for k, v in n.items()))
            out += ["警告：" + w for w in self.R.get("warnings", [])]
        if extra:
            out += ["", "错误内容：", extra]
        out += ["", "最近的日志："] + list(self.log_lines)[-80:]
        return "\n".join(out)

    def _label_menu(self, e):
        """right click on any text in the window: copy it"""
        w = e.widget
        try:
            text = w.get("sel.first", "sel.last") if isinstance(w, tk.Text) and w.tag_ranges("sel") else \
                (w.get("1.0", "end-1c") if isinstance(w, tk.Text) else w.cget("text"))
        except tk.TclError:
            return
        if not text:
            return
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="复制", command=lambda: self.to_clipboard(text))
        if isinstance(w, tk.Text):
            m.add_command(label="全选", command=lambda: (w.tag_add("sel", "1.0", "end-1c"), w.focus_set()))
        m.tk_popup(e.x_root, e.y_root)

    def _ready(self):
        """not merging any more: the buttons again"""
        for b in (self.run_btn, self.rerun_btn):
            b.configure(state="normal")
        self.dir_btn.enable(True)
        for b in (self.save_btn, self.write_btn):
            b.configure(state="normal" if self.R else "disabled")
        self.tabs.set(1, enabled=bool(self.R))

    def _show_state(self):
        """the merge failed: the files shown are those of the last one"""
        if self.R and self._rel:
            self.cmp.set_editable(not ED.editable(self.R, self._rel) and os.path.isdir(os.path.join(self.R["work"], "result")))

    def _finished(self, R):
        self.busy = False
        self.prog.stop()
        self.prog.pack_forget()
        self.R = R
        self._ready()
        self._carry_edits(R)
        self._keep_choices()
        self._swapping = False
        self._show_direction()
        self.show_page(2)
        sel = self.tree.selection()
        sel_id = sel[0] if sel else None
        self._prev_order = self._tree_order()
        y0 = self.tree.yview()[0]             # keep the list where the user scrolled it
        self.fill_tree()
        self.tree.update_idletasks()
        self.tree.yview_moveto(y0)
        n_open = len(R["open"])
        self._checking = False
        if self.edits:
            self._check_soon()
        self._show_stats()
        self._restored += self._default_note()
        found = [] if n_open else self._findings()
        if R["same_as_source"]:
            self.set_status("来源的内容已经全部包含在目标中，没有需要合并的改动。")
        elif n_open:
            self.set_status(f"{self._restored}完成。还有 {n_open} 项需要你判断（左侧红色项）。")
        elif found:
            self.set_status(f"{self._restored}全部选完。合并后检查有 {len(found)} 项问题：{self.tr(found[0]['msg'])}", err=True)
        else:
            self.set_status(f"{self._restored}完成。没有需要判断的项，合并后检查通过，可以保存。" if not self.edits
                            else f"{self._restored}完成。没有需要判断的项，正在检查 …")
        # keep the user where they were, else go to the next open item
        nxt = self._next_open(getattr(self, "_last_item", None))
        if getattr(self, "_advance", False) and nxt:
            self._show_row(nxt)
        elif found and (getattr(self, "_advance", False) or not sel_id):
            self._show_row(next(i for i, (k, x) in self.index.items() if x is found[0]))
        elif sel_id and self.tree.exists(sel_id):
            self._show_row(sel_id)
        elif nxt:
            self._show_row(nxt)
        elif R["files"]:                             # all done: the first merged file, it can still be changed
            self._show_row(f"file:{R['files'][0]}")
        else:
            self.show_summary()
        self._advance = False

    def _show_stats(self):
        R = self.R
        for v in self.stats.values():
            v.configure(foreground=C["text"])
        n_open = len(R["open"])
        if self._all_refresh():
            self.all_bar.pack(fill="x", pady=(0, px(8)), before=self.list_box)
        else:
            self.all_bar.pack_forget()
        self.stats["auto"].configure(text=str(R["n_applied"] + R["already"]))
        self.tabs.set(1, number=str(n_open) if n_open else "")
        self.stats["open"].configure(text=str(n_open), foreground=C["err"] if n_open else C["ok"])
        self.stats["done"].configure(text=str(sum(1 for x in R["items"] if x["resolved"])))
        self.stats["files"].configure(text=str(len(R["files"])))
        bad = len(self._findings()) + len(R["manual"])
        text, color = ("选完后进行", C["muted"]) if n_open else ("检查中", C["muted"]) if self._checking else \
            (f"{bad} 项问题", C["warn"]) if bad else ("通过", C["ok"])
        self.stats["check"].configure(text=text, foreground=color)

    def _findings(self):
        """what the checks found; they are about the finished result, so nothing before all is decided"""
        R = self.R
        return [] if R["open"] else R["problems"] + [p for p in R["proto_conflicts"] if not p.get("text")]

    # ---- what was typed into the merged files
    def _all_choices(self):
        return dict(self.decisions, **{EDIT + rel: e for rel, e in self.edits.items()},
                    **{DEFAULT + rel: side for rel, side in self.defaults.items()})

    def _n_chosen(self):
        return sum(v is not None for v in self.decisions.values())

    def _take_choices(self, d):
        self.decisions = {k: v for k, v in (d or {}).items() if not k.startswith((EDIT, DEFAULT))}
        self.defaults = {k[len(DEFAULT):]: v for k, v in (d or {}).items() if k.startswith(DEFAULT)}
        self.edits = {k[len(EDIT):]: dict(v) for k, v in (d or {}).items() if k.startswith(EDIT)}

    def _keep_choices(self):
        n = self.R["nodes"]
        store.save_choices(self._connected, self._sig, [n["source"][1], n["target"][1]], self._all_choices())

    def _carry_edits(self, R):
        """the merge wrote its files anew: the edits go in again"""
        if not self.edits:
            return
        clash, gone = ED.carry_over(R, self.edits)
        for rel in gone:
            messagebox.showwarning(APP, f"{rel} 现在不能直接编辑（{ED.editable(R, rel)}），之前在里面的手动修改没有用上。")
            del self.edits[rel]
        for rel in clash:
            if messagebox.askyesno(APP, f"{rel}：你的手动修改和新的合并结果改在了同一处。\n\n"
                                        "是：整个文件保留你手动修改后的内容\n否：放弃这个文件的手动修改，用新的合并结果"):
                self.edits[rel]["base"] = ED.read(ED.generated(R, rel))[0]
            else:
                del self.edits[rel]
        for rel, e in list(self.edits.items()):
            ED.put(R, rel, e["text"], self.edits)

    def _edited(self, text):
        """the right side of the comparison was changed"""
        R, rel = self.R, self._rel
        if self.busy or not R or not rel:
            return
        before = {x["id"]: x["resolved"] for x in R["items"]}, list(R["files"]), set(self.edits)
        ED.put(R, rel, text, self.edits)
        self.cmp.states({x["id"]: "done" if x["resolved"] else "open" for x in R["items"]})
        if before != ({x["id"]: x["resolved"] for x in R["items"]}, R["files"], set(self.edits)):
            self.fill_tree(keep=True)
            self._show_stats()
        self._keep_choices()
        self.set_status(f"{rel} 已手动修改" + ("" if R["open"] else "，正在检查 …") if rel in self.edits else f"{rel} 已还原成自动合并的内容")
        self._check_soon()
        self._show_stats()
        self._show_bar()

    def _undo_edits(self):
        rel = self._rel
        self.cmp.flush()
        if rel in self.edits and not self.busy and messagebox.askyesno(APP, f"放弃对 {rel} 的手动修改，还原成自动合并的内容？"):
            ED.put(self.R, rel, self.edits[rel]["base"], self.edits)
            self.show_compare(rel, self._item, keep=True)
            self.fill_tree(keep=True)
            self._keep_choices()
            self._check_soon()
            self._show_stats()

    def _stop_check(self):
        if self._check_job:
            self.after_cancel(self._check_job)
            self._check_job = None

    def _check_soon(self):
        self._stop_check()
        self._checking = bool(self.edits) and not self.R["open"]
        self._check_job = self.after(700, self._check)

    def _check(self):
        """the checks of the merge, on the edited files, in the background; not before everything is decided"""
        self._check_job = None
        R, edits = self.R, dict(self.edits)

        def job():
            with self._work_lock:
                found = R["recheck"]() if edits and not R["open"] and R is self.R and not self.busy else []
            self.q.put(("checked", (R, edits, found)))
        threading.Thread(target=job, daemon=True).start()

    def _checked(self, R, edits, found):
        if R is not self.R or self.busy or edits != self.edits:
            return                                   # changed again meanwhile: another check follows
        self._checking = False
        probs, proto = R.setdefault("auto_checks", (R["problems"], R["proto_conflicts"]))
        old = self._findings()
        if edits and not R["open"]:                  # the files as they are now: what was put right is gone
            probs = [f for f in probs if f.get("code") in E.MERGE_CHECKS] + [f for f in found if not f.get("proto")]
            proto = [p for p in proto if p.get("text")] + [dict(f, text=False) for f in found if f.get("proto")]
        R["problems"], R["proto_conflicts"] = probs, proto
        now = self._findings()
        if [f["msg"] for f in now] != [f["msg"] for f in old]:
            self.fill_tree(keep=True)
        self._show_stats()
        if self._note is not None:
            self._show_bar()
        if R["open"]:
            if edits:
                self.set_status(f"手动修改已生效。还有 {len(R['open'])} 项需要你判断，全部选完后再检查")
        elif now:
            self.set_status(f"合并后检查有 {len(now)} 项问题：{self.tr(now[0]['msg'])}", err=True)
        elif edits:
            self.set_status("手动修改已生效，合并后检查通过，可以保存")

    def _settle(self):
        """before saving / writing back: take what was typed last and check it -> False = the user stops"""
        self.cmp.flush()
        if self.R["open"]:
            return True                              # says so itself
        if self.edits:
            self._stop_check()
            with self._work_lock:
                found = self.R["recheck"]()
            self._checked(self.R, dict(self.edits), found)
        now = self._findings()
        return not now or messagebox.askyesno(APP, f"合并后检查有 {len(now)} 项问题：\n\n" + "\n".join("· " + self.tr(f["msg"]) for f in now[:8])
                                              + "\n\n仍然继续吗？", icon="warning", default="no")

    def _show_row(self, iid):
        if self.find_var.get() and iid not in self._tree_order():
            self.find_var.set("")                    # hidden by the search
        self.tree.selection_set(iid)
        self._see(iid)

    # ---- search and keys
    def find(self):
        if self.page == 2:
            if self._focused:
                self.toggle_focus()
            self.find_entry.focus_set()
            self.find_entry.selection_range(0, "end")

    def _filter(self):
        """show the rows containing every word of the search field"""
        words, t = self.find_var.get().lower().split(), self.tree
        n = {}
        for parent, iid in self._rows:
            kind, x = self.index.get(iid, ("", ""))
            text = " ".join([t.item(iid, "text"), *map(str, t.item(iid, "values"))] +
                            ([x["title"], x["file"], x["desc"]] if kind == "item" else [])).lower()
            if all(w in text for w in words):
                t.move(iid, parent, n.get(parent, 0))
                n[parent] = n.get(parent, 0) + 1
            else:
                t.detach(iid)
        for i, g in enumerate(g for g in self._groups if not (words and not n.get(g)) or t.detach(g)):
            t.move(g, "", i)

    def jump(self, step):
        """to the next / previous item that needs a decision (all items when none is left)"""
        if self.page != 2 or not self.R:
            return
        ids = [i for i in self._tree_order() if i.startswith("item:")]
        ids = [i for i in ids if not self.index[i][1]["resolved"]] or ids
        if ids:
            sel = self.tree.selection()
            at = ids.index(sel[0]) if sel and sel[0] in ids else (-1 if step > 0 else 0)
            self._show_row(ids[(at + step) % len(ids)])

    def choose_key(self, n):
        """Alt+1 / 2 / 3: 用分支一 / 用分支二 / 都保留 for the item shown"""
        sel = self.tree.selection()
        kind, x = self.index.get(sel[0], (None, None)) if sel and self.R and self.page == 2 else (None, None)
        if kind == "item" and not self.busy:
            key = "both" if n == 3 else "source" if n == self.src_i else "target"
            if key in x["options"]:
                self.choose(x, key)

    def clear_choices(self):
        if self._all_choices() and not self.busy and messagebox.askyesno(
                APP, f"清空已做的 {self._n_chosen()} 项选择" + ("、默认选择" if self.defaults else "") + (f"和 {len(self.edits)} 个文件的手动修改" if self.edits else "") + "，重新判断？"):
            self.cmp.flush()
            self.decisions, self.edits, self.defaults = {}, {}, {}
            self.start(keep_decisions=True)

    def _tree_order(self):
        out = []

        def walk(i):
            for c in self.tree.get_children(i):
                out.append(c)
                walk(c)
        walk("")
        return out

    def _see(self, iid):
        """scroll only if the row is not visible already"""
        self.tree.update_idletasks()
        if not self.tree.bbox(iid):
            self.tree.see(iid)

    def _next_open(self, after=None):
        ids = [f"item:{x['id']}" for x in self.R["items"] if not x["resolved"]] if self.R else []
        if not ids:
            return None
        if after:
            # the order the user saw before the choice (a resolved item moves to another group)
            all_ids = list(getattr(self, "_prev_order", None) or [])
            if after not in all_ids:
                all_ids = [f"item:{x['id']}" for x in self.R["items"]]
            if after in all_ids:
                i = all_ids.index(after)
                for x in all_ids[i + 1:] + all_ids[:i]:
                    if x in ids:
                        return x
        return ids[0]

    # ------------------------------------------------------------ tree
    def fill_tree(self, keep=False):
        """keep: the selection stays, nothing is opened"""
        t, R = self.tree, self.R
        sel, y0 = t.selection(), t.yview()[0]
        t.delete(*[i for i in [i for _, i in self._rows] + self._groups if t.exists(i)])     # hidden by the search too
        self._rows, self._groups = [], []
        t.delete(*t.get_children())
        self.index = {}
        open_items = [x for x in R["items"] if not x["resolved"]]
        done_items = [x for x in R["items"] if x["resolved"]]
        g = t.insert("", "end", "grp:open", text=f"需要你判断（{len(open_items)}）", open=True, tags=("grp",))
        if not open_items:
            t.insert(g, "end", "none", text="没有了 ✓", tags=("done",))
        for x in open_items:
            self._tree_item(g, x, "待选择", "open")
        if done_items:
            g = t.insert("", "end", "grp:done", text=f"已按你的选择处理（{len(done_items)}）", open=True, tags=("grp",))
            for x in done_items:
                by = "（默认）" if self._by_default(x) else ""
                self._tree_item(g, x, self.choice_label(x["choice"]) + by if x.get("choice") in CHOICE_CN else "已处理", "done")
        infos = [("regen", "需要重新生成的文件", [{"msg": g} for g in R.get("regen", [])]),
                 ("skipped", "已跳过（没有对应的 proto）", [{"msg": g} for g in R.get("skipped", [])]),
                 ("manual", "无法自动应用", R["manual"]), ("problems", "合并后检查", [] if open_items else R["problems"]),
                 ("pwarn", "proto 需确认", R["proto_warns"]), ("pother", "proto 检查", [] if open_items else [p for p in R["proto_conflicts"] if not p.get("text")]),
                 ("sync", "其他版本目录是否同步", R["sync"]), ("landing", self.tr("目标中已不存在的 XML（候选落点）"), R["landing"])]
        for key, title, lst in infos:
            if not lst:
                continue
            g = t.insert("", "end", f"grp:{key}", text=f"{title}（{len(lst)}）",
                         open=key in ("manual", "problems", "pother", "landing", "regen"),
                         tags=("grp",))
            for i, x in enumerate(lst):
                iid = f"{key}:{i}"
                self.index[iid] = (key, x)
                label = x.get("path") or x.get("msg") or ""
                t.insert(g, "end", iid, text=self._short(self.tr(label)),
                         values=("可修改" if key in ("problems", "pother") and self._note_file(x) else "查看",), tags=("info",))
        pending = {}
        for x in open_items:
            r_ = x.get("out_rel") or x["file"]
            pending[r_] = pending.get(r_, 0) + 1
        g = t.insert("", "end", "grp:files", text=f"合并结果文件（{len(R['files'])}）", open=True, tags=("grp",))
        for rel in R["files"]:
            new = not os.path.exists(os.path.join(R["work"], "target", rel))
            if rel in pending:
                st = f"部分合并 · {pending[rel]} 处待判断"
            elif rel in self.edits:
                st = "已手动修改"
            else:
                st = "新增，已合并" if new else "已合并"
            if self.defaults.get(rel):
                st += " · 默认" + self.choice_label(self.defaults[rel])
            self.index[f"file:{rel}"] = ("file", rel)
            t.insert(g, "end", f"file:{rel}", text=rel, values=(st,),
                     tags=("partial",) if rel in pending else ())
        for rel in R["deleted"]:
            self.index[f"del:{rel}"] = ("deleted", rel)
            t.insert(g, "end", f"del:{rel}", text=rel, values=("应删除",), tags=("info",))
        self._groups = list(t.get_children())
        self._rows = [(g, i) for g in self._groups for i in t.get_children(g)]
        if self.find_var.get():
            self._filter()
        if keep:
            self._quiet = True                       # the row is selected again, the comparison stays as it is
            t.selection_set([i for i in sel if t.exists(i)])
            t.yview_moveto(y0)
            self.update_idletasks()
            self.after_idle(lambda: setattr(self, "_quiet", False))

    @staticmethod
    def _short(s, n=60):
        s = " ".join(str(s).split())
        return s if len(s) <= n else s[: n - 1] + "…"

    def _tree_item(self, parent, x, st, tag):
        iid = f"item:{x['id']}"
        self.index[iid] = ("item", x)
        prefix = {"proto": "[proto] ", "param": "", "file": "[文件] "}[x["cat"]]
        where = os.path.basename(x["file"]) if x["cat"] == "param" else x["file"]
        text = prefix + self._short(x["title"], 52)
        self.tree.insert(parent, "end", iid, text=text, values=(st,), tags=(tag,))
        if x["cat"] == "param":
            self.tree.item(iid, text=f"{text}   · {where}")

    def _src_rel(self, rel):
        """the file of node one that belongs to a merged file"""
        got = self.R.get("src_rel", {}).get(rel)
        return got or next((x["loc"]["source"][0] for x in self.R["items"]
                            if x.get("out_rel") == rel and (x.get("loc") or {}).get("source")), rel)

    def on_select(self):
        sel = self.tree.selection()
        if not sel or not self.R or getattr(self, "_quiet", False):
            return
        iid = sel[0]
        if iid.startswith("grp:") or iid == "none":
            if iid == "grp:open":
                self.show_summary()
            return
        kind, x = self.index.get(iid, (None, None))
        self._last_item = iid
        if kind == "item":
            self.show_compare(x.get("out_rel") or x["file"], x)
        elif kind == "file":
            self.show_compare(x)
        elif kind == "deleted":
            self.show_info("应删除的文件", f"{x}\n\n来源删除了这个文件，目标中它与基线相同。请在目标分支中删除它。"
                                         "\n（输出目录中会生成「应删除的文件.txt」）")
        elif kind:
            self.show_info_item(kind, x)

    # ------------------------------------------------------------ right side views
    def show_summary(self):
        R = self.R
        self._clear_right()
        f = ttk.Frame(self.right, style="Panel.TFrame", padding=(px(20), px(14)))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="合并概况", style="Title.TLabel").pack(anchor="w")
        n = R["nodes"]
        a, b = self.NAMES[self.src_i], self.NAMES[self.tgt_i]
        ttk.Label(f, text=f"合并方向：{a} → {b}（把{a}的改动合到{b}上）", style="Panel.TLabel").pack(anchor="w", pady=2)
        for k, lab in (("source", a), ("target", b), ("base", "基线")):
            ttk.Label(f, text=f"{lab}：{n[k][0]}   {n[k][2]}", style="Panel.TLabel").pack(anchor="w", pady=2)
        roots = "；".join(f"{k} → {v}" for k, v in R["config_roots"].items())
        ttk.Label(f, text=f"config 对应的 message：{roots}", style="Muted.TLabel", wraplength=px(820),
                  justify="left").pack(anchor="w", pady=(8, 2))
        for node, used in R["ext_used"].items():
            if used:
                ttk.Label(f, text=f"外部 proto（{node}）：" + "，".join(f"{a}={b}" for a, b in used.items()),
                          style="Muted.TLabel", wraplength=px(820), justify="left").pack(anchor="w")
        notes = R["warnings"] + R["notes"] + [f"需要重新生成：{g}" for g in R.get("regen", [])]
        if notes:
            nfr, nt = make_text(f, height=min(8, len(notes) + 1))
            nt.configure(wrap="word", foreground=C["warn"])
            nfr.pack(fill="x", pady=(6, 2))
            set_text(nt, "\n".join("注意：" + self.tr(w) for w in notes))
        ttk.Label(f, text="已自动处理", style="Title.TLabel").pack(anchor="w", pady=(16, 4))
        fr, t = make_text(f, height=16)
        fr.pack(fill="both", expand=True)
        lines = [f"proto：{x}" for x in R["proto_changes"]]
        lines += [f"{d['how']}  {d['src']}  {d['path']}：{d['old_s']} → {d['new_s']}" for d in R["done"]]
        if R["already"]:
            lines.append(f"另有 {R['already']} 项改动目标中已经包含")
        set_text(t, self.tr("\n".join(lines)) or "（无）")

    def show_info(self, title, text):
        self._clear_right()
        f = ttk.Frame(self.right, style="Panel.TFrame", padding=(px(20), px(14)))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=title, style="Title.TLabel").pack(anchor="w", pady=(0, 8))
        fr, t = make_text(f, height=20)
        t.configure(wrap="word", font=FONT)
        fr.pack(fill="both", expand=True)
        set_text(t, self.tr(text))

    def show_info_item(self, kind, x):
        from .quick import FIX_HINT
        if kind in ("problems", "pother") and self._note_file(x):
            self.show_compare(self._note_file(x), note=x)
        elif kind == "manual":
            text = (f"{x['reason']}\n\n位置：{x['src']}\n参数：{x['path']}\n基线：{x['base_s']}\n来源：{x['source_s']}\n\n"
                    f"处理建议：{FIX_HINT.get(x['kind'], '')}" + (f"\n\n详情：{x['detail']}" if x.get("detail") else ""))
            self.show_info("无法自动应用的改动", text)
        elif kind == "landing":
            self.show_landing(x)
        elif kind == "sync":
            from .model import fmt
            st = "建议同步（该版本里仍是改动前的旧值）" if x["status"] == "suggested" else "已单独修改（该版本里已有别的值）"
            self.show_info("其他版本目录是否同步", f"版本：{x['version']}\n参数：{x['path']}\n情况：{st}\n改动前：{fmt(x['old'])}\n"
                                              f"来源改为：{fmt(x['new'])}\n该版本当前值：{fmt(x.get('cur', x['old']))}\n\n"
                                              "工具不会自动修改其他版本目录，需要同步的请手工修改。")
        elif kind == "regen":
            self.show_info("需要重新生成的文件", f"{x['msg']}\n\n这个文件是由 proto 生成后提交进仓库的。合并改动了对应的 proto，"
                                          "它已经和合并后的 proto 对不上，请用你们平时的生成命令（protoc 或编译脚本）重新生成后一起提交。"
                                          "\n工具不会修改它。")
        elif kind == "skipped":
            self.show_info("已跳过的 config", f"{x['msg']}\n\n这个 config 没有对应的 proto（例如提供给外部使用的配置），"
                                         "工具没有合并它，合并结果中保持目标中的原样。如果来源也改了它，请手工合并。")
        else:
            code = (x.get("code") or "").split(":")[0]
            self.show_info({"problems": "合并后检查", "pwarn": "proto 需确认", "pother": "proto 检查"}[kind],
                           x.get("msg", "") + ("\n\n处理建议：" + FIX_HINT[code] if code in FIX_HINT else ""))

    def show_landing(self, x):
        self._clear_right()
        f = ttk.Frame(self.right, style="Panel.TFrame", padding=(px(20), px(14)))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=self.tr("目标中已不存在的 XML：候选落点"), style="Title.TLabel").pack(anchor="w")
        lst = self.R["landing"]
        ok = sum(1 for y in lst if y["ok"])
        ttk.Label(f, text=self.tr(f"来源改了 {x['file']}，但目标中已经没有这个文件。在目标的 {x['cand']} 中按同一资源、同一字段查找，")
                  + 
                          f"{len(lst)} 项中 {ok} 项可以直接落位。", style="Panel.TLabel", wraplength=px(820),
                  justify="left").pack(anchor="w", pady=8)
        tv = ttk.Treeview(f, columns=("path", "base", "src", "cand", "v"), show="headings", height=14)
        for c, t_, w in (("path", "参数", 380), ("base", "基线", 110), ("src", self.tr("来源改为"), 110), ("cand", "候选位置当前值", 120),
                         ("v", "判断", 220)):
            tv.heading(c, text=t_)
            tv.column(c, width=px(w))
        for y in lst:
            tv.insert("", "end", values=(y["path"], y["base_s"], y["source_s"], y["cand_s"], y["verdict"]))
        tv.pack(fill="both", expand=True)
        if x["cand"]:
            def use():
                cur = [l for l in (self.adv.get("xml_map") or "").splitlines() if l.strip()]
                cur.append(f"{x['file']} = {x['cand']}")
                self.adv["xml_map"] = "\n".join(dict.fromkeys(cur))
                self.update_adv_label()
                self.start(keep_decisions=True)
            ttk.Button(f, text=f"确认落到 {x['cand']}，重新合并", style="Accent.TButton", command=use).pack(anchor="e", pady=10)

    # ---- the comparison
    def _note_file(self, f):
        """the merged file a finding of the checks is about, or None"""
        name, root = (f.get("file") or "").replace("\\", "/"), os.path.join(self.R["work"], "result")
        if not name or os.path.isfile(os.path.join(root, *name.split("/"))):
            return name or None
        got = [os.path.relpath(os.path.join(d, n), root).replace("\\", "/")      # the checks of the proto give the name only
               for d, _, names in os.walk(root) for n in names if n == name]
        return got[0] if len(got) == 1 else None

    def show_compare(self, rel, x=None, keep=False, note=None):
        """rel: a file of the merge result; x: the item in it to go to; note: a finding of the checks to go to"""
        R = self.R
        if not keep:
            self._note = note
        if rel != self._rel or keep or R is not self._shown_R:
            same = keep or rel == self._rel
            if not self.cmp_box.winfo_manager():
                self._clear_right()
                self.cmp_box.pack(fill="both", expand=True)
                self.update_idletasks()              # the height is needed to go to a line
            elif not same:
                self.cmp.flush()
            self._rel, self._shown_R = rel, R
            self._load_compare(rel, same)
        self._item = x
        self.cmp.focus_x = x
        if x is not None:
            self.cmp.show_item(x)
        elif note is not None and note.get("line"):
            self.cmp.go_line(note["line"], note.get("value", ""))
        elif not keep:
            self.cmp.right.text.mark_set("insert", "1.0")
            self._go_diff(1, first=True)
            self._item = self.cmp.focus_x
        self._show_bar()

    def _load_compare(self, rel, keep):
        R = self.R
        p = os.path.join(R["work"], "source", *self._src_rel(rel).split("/"))
        source = ED.read(open(p, "rb").read())[0] if os.path.isfile(p) else None
        data = ED.generated(R, rel)
        merged = ED.read(data)[0] if data is not None else None
        why = ED.editable(R, rel)
        xs = [x for x in R["items"] if (x.get("out_rel") or x["file"]) == rel]
        if source is None and merged is None and xs:            # no such file: the values alone
            source, merged = xs[0]["source_s"], xs[0]["target_s"]
        text, ch = merged, []
        if rel in self.edits:
            text = self.edits[rel]["text"]
            ch = ED.changed(merged.split("\n"), text.split("\n"))
        items = []
        for x in xs:
            loc, spans = x.get("loc") or {}, []
            for node, key in (("source", "source_s"), ("result", "target_s")):
                l = loc.get(node)
                if not l or not l[1] or not l[2]:
                    spans.append(None)
                    continue
                n = max(1, len((x.get(key) or "").strip("\n").split("\n"))) if x["cat"] == "proto" else 1
                spans.append((l[1], l[3] or l[1] + n - 1))
            if spans[1] and ch:
                spans[1] = ED.map_span(ch, *spans[1])
            items.append((x, "done" if x["resolved"] else "open", *spans))
        a, b = self.role("source"), self.role("target")
        self.cmp.tips = {"source": f"用{self.NAMES[self.src_i]}的内容", "target": f"保留{self.NAMES[self.tgt_i]}的内容",
                         "both": "两边都保留", None: "撤销选择"}
        self.cmp.load(source or "", text or "", items,
                      (a + ("　·　没有这个文件" if source is None else ""),
                       f"{b}　·　合并结果，" + (why if why else "可以直接修改")), not why and not self.busy, keep=keep)

    def _go_diff(self, step, first=False):
        if first:                                    # the first one, also when it is in the first line
            self.cmp.right.text.mark_set("insert", "end")
        k, n = self.cmp.go(step)
        self.diff_lbl.configure(text=f"{k} / {n}" if n else self._no_items())
        if n and not first:
            self._clicked_item(self.cmp.focus_x)

    def _no_items(self):
        return "" if self.cmp.items else "没有需要判断的内容"

    def _clicked_item(self, x):
        """a difference of an item was clicked in the texts: its choices, its row in the list"""
        self._item, self._note = x, None
        self._show_bar()
        iid = f"item:{x['id']}"
        if iid in self._tree_order():
            self._quiet, self._last_item = True, iid
            self.tree.selection_set(iid)
            self._see(iid)
            self.after_idle(lambda: setattr(self, "_quiet", False))

    def _show_bar(self):
        """above the texts: the file, and the choices for the item at hand"""
        rel, x = self._rel, self._item
        self.file_lbl.configure(text=rel)
        if rel in self.edits:
            self.undo_btn.pack(side="right", before=self.diff_lbl)
        else:
            self.undo_btn.pack_forget()
        if any(E.item_file(y) == rel for y in self.R["items"]) and self._def_refresh():
            self.def_bar.pack(fill="x", pady=(px(4), 0), before=self.bar)
        else:
            self.def_bar.pack_forget()
        ids = [b[5]["id"] for b in self.cmp.places()]
        at = ids.index(x["id"]) + 1 if x is not None and x["id"] in ids else 0
        self.diff_lbl.configure(text=f"{at} / {len(ids)}" if at else f"共 {len(ids)} 处" if ids else self._no_items())
        for w in self.bar.winfo_children():
            w.destroy()
        if self._note is not None:
            f, same = self._note, lambda g: g.get("key", g["msg"]) == f.get("key", f["msg"])
            now = next((g for g in self._findings() if same(g)), None) or \
                next((g for g in self._findings() if self._note_file(g) == rel), None)      # the next one in this file
            self._note = now or f
            if self._checking:
                sel_label(self.bar, "正在重新检查 …", fg=C["text2"]).pack(fill="x")
            elif now is None:
                sel_label(self.bar, "这个问题已经解决 ✓", fg=C["ok"]).pack(fill="x")
            else:
                sel_label(self.bar, "合并后检查：" + self.tr(now["msg"]), fg=C["err"]).pack(fill="x")
                sel_label(self.bar, self.tr(now.get("hint") or "可以直接在右边修改，改完会自动重新检查。"), fg=C["text2"]).pack(fill="x")
            return
        if x is None:
            return
        vals = {self.src_i: x["source_s"], self.tgt_i: x["target_s"]}
        if x["cat"] in ("param", "proto") and any(str(v or "").strip() for v in vals.values()):
            hint = f"当前选定值 {self._now(x)}　　分支一原始值 {self._one_line(vals[1])}　　分支二原始值 {self._one_line(vals[2])}"
        else:
            hint = self.tr(x["desc"])
        sel_label(self.bar, f"{x['title']}　·　{hint}", fg=C["text2"]).pack(fill="x")

    @staticmethod
    def _one_line(v):
        v = " ".join(str(v or "").split()) or "（无）"
        return v if len(v) <= 60 else v[:59] + "…"

    def _now(self, x):
        """what is in the result for an item now"""
        if not x["resolved"]:
            return "未选定"
        cur = x.get("choice")
        if cur in ("source", "target"):
            return self._one_line(x[cur + "_s"])
        v = self.decisions.get(x["id"])
        if cur == "value" and isinstance(v, dict):
            return self._one_line(json.dumps(v["value"], ensure_ascii=False))
        v = " ".join(self.cmp.value(x).split())
        if x["cat"] == "param":                      # "name": value,   or   <name>value</name>
            m = re.match(r'"[^"]*"\s*:\s*(.*?),?$', v) or re.match(r"<[^>]*>(.*)</[^>]*>$", v)
            v = m[1] if m else v
            v = re.sub(r"^\[ | \]$", lambda t: t[0].strip(), v)
        return self._one_line(v)

    def copy_tree(self, e=None):
        sel = self.tree.selection() or ([self.tree.identify_row(e.y)] if e is not None and hasattr(e, "y") else [])
        rows = []
        for iid in sel:
            if not iid:
                continue
            vals = self.tree.item(iid, "values")
            rows.append(self.tree.item(iid, "text") + ("\t" + "\t".join(str(v) for v in vals) if vals else ""))
            for c in self.tree.get_children(iid):            # a group: its rows too
                v2 = self.tree.item(c, "values")
                rows.append("  " + self.tree.item(c, "text") + ("\t" + "\t".join(str(v) for v in v2) if v2 else ""))
        if rows:
            self.to_clipboard("\n".join(rows))
            self.set_status("已复制")

    def copy_tree_all(self):
        rows = []

        def walk(iid, depth):
            for c in self.tree.get_children(iid):
                vals = self.tree.item(c, "values")
                rows.append("  " * depth + self.tree.item(c, "text") + ("\t" + "\t".join(str(v) for v in vals) if vals else ""))
                walk(c, depth + 1)
        walk("", 0)
        self.to_clipboard("\n".join(rows))
        self.set_status("左侧列表已全部复制")

    def _tree_menu(self, e):
        iid = self.tree.identify_row(e.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="复制这一行", command=self.copy_tree)
        m.add_command(label="复制整个列表", command=self.copy_tree_all)
        m.add_separator()
        kind, x = self.index.get(iid, (None, None))
        rel = E.item_file(x) if kind == "item" else x if kind == "file" else None
        if rel and not self.busy and any(E.item_file(y) == rel for y in self.R["items"]):
            var = tk.StringVar(m, self._side(rel))
            m.var = var                              # kept as long as the menu
            m.add_command(label=f"{os.path.basename(rel)} 没单独选过的 {len(self._rest(rel))} 处：", state="disabled")
            for i, side in ((0, ""), *sorted(((self.src_i, "source"), (self.tgt_i, "target")))):
                m.add_radiobutton(label="    逐项判断" if not i else "    用" + self.NAMES[i], variable=var, value=side,
                                  command=lambda s=side: self.set_default(rel, s))
            m.add_separator()
        m.add_command(label="清空所有选择…", command=self.clear_choices, state="normal" if self._all_choices() else "disabled")
        m.tk_popup(e.x_root, e.y_root)

    def choose(self, x, key):
        if self.busy:
            return
        self._drop_edit(x)
        if key is None:
            if self._side(E.item_file(x)):
                self.decisions[x["id"]] = None       # undecided again, not back to what the file takes
            else:
                self.decisions.pop(x["id"], None)
        else:
            self.decisions[x["id"]] = key
        self._advance = key is not None
        self.start(keep_decisions=True)

    def _side(self, rel):
        """what the undecided items of a file take: "source" / "target" / "" """
        return self.defaults.get(rel, self.defaults.get("*", ""))

    def _by_default(self, x):
        return x["id"] in self.R["by_default"] and x.get("choice") != "edit"

    def _rest(self, rel):
        """the items a default for rel ("*" = all files) is about: those nobody decided one by one"""
        return [x for x in self.R["items"] if rel in ("*", E.item_file(x)) and
                (not x["resolved"] or self._by_default(x) and not (rel == "*" and self.defaults.get(E.item_file(x))))]

    def set_default(self, rel, side):
        """the items of a file (rel "*": of all files) that nobody decided take one side; side "" = one by one again.
        Choices already made stay; items undone since the last time are taken in again."""
        if self.busy or not self.R or not (side or self._side(rel)):
            return
        self.cmp.flush()
        if rel == "*" and side and not self._confirm_all(side):
            return
        for x in self.R["items"]:
            f, k = E.item_file(x), x["id"]
            if rel not in ("*", f):
                continue
            own = self.defaults.get(f) if rel == "*" else None
            if side and x.get("choice") == "edit":   # typed by hand: the default must not change the lines below it
                self.decisions.setdefault(k, None)
            elif self.decisions.get(k, 0) is None:
                if own and side:                     # undone in a file with a side of its own: this one only
                    self.decisions[k] = side
                elif not own:
                    del self.decisions[k]
        if rel == "*":
            self.defaults = {f: d for f, d in self.defaults.items() if d and f != "*"}
        if side or (rel != "*" and "*" in self.defaults):
            self.defaults[rel] = side
        else:
            self.defaults.pop(rel, None)
        self._default_set = rel
        self.start(keep_decisions=True)

    def _confirm_all(self, side):
        xs = self._rest("*")
        both, own = sum("both" in x["options"] for x in xs), len(self.R["items"]) - len(xs)
        return messagebox.askyesno(APP, f"剩下的 {len(xs)} 项（{len({E.item_file(x) for x in xs})} 个文件）都{self.choice_label(side)}？\n\n"
                                   + (f"· 已经处理过的 {own} 项不变\n" if own else "")
                                   + (f"· 其中 {both} 项也可以“都保留”，用一边会丢掉另一边新增的内容\n" if both else "")
                                   + ("· 处理 proto 后如果出现新的冲突，也用这一边\n" if any(x["cat"] == "proto" for x in xs) else "")
                                   + "· 处理后仍可逐项改，选回「逐项判断」就撤销")

    def _default_note(self):
        """what the default just chosen did, for the status line"""
        rel, self._default_set = getattr(self, "_default_set", None), None
        if not rel:
            return ""
        name = "所有文件" if rel == "*" else rel
        if not self._side(rel):
            return f"{name} 改回逐项判断。"
        xs = [x for x in self._rest(rel) if x["resolved"]]
        own = sum(x["resolved"] for x in self.R["items"] if rel in ("*", E.item_file(x))) - len(xs)
        both = sum("both" in x["options"] for x in xs)
        return f"{name}：剩下的 {len(xs)} 处都{self.choice_label(self._side(rel))}" + (f"，已处理过的 {own} 处不变" if own else "") + \
            (f"；其中 {both} 处也可以“都保留”，需要的话单独改" if both else "") + "。"

    def _default_row(self, parent, rel):
        """逐项判断 / 用分支一 / 用分支二 for the items left; rel() = the file or "*" -> (frame, refresh)"""
        f = ttk.Frame(parent, style="Panel.TFrame")
        lbl, var, btn = ttk.Label(f, style="Panel.TLabel"), tk.StringVar(self), {}
        lbl.pack(side="left") if parent is not self.left_card else lbl.pack(anchor="w")

        def clicked():
            side = var.get()
            var.set(self._side(rel()))               # shown as chosen when the merge is done
            self.set_default(rel(), side)
        for i in (0, 1, 2):
            btn[i] = ttk.Radiobutton(f, variable=var, command=clicked, text="逐项判断" if not i else "用" + self.NAMES[i])
            btn[i].pack(side="left", padx=(px(4), px(8)))

        def refresh():
            """-> is there anything to choose here?"""
            n = len(self._rest(rel()))
            lbl.configure(text=("所有文件" if rel() == "*" else "这个文件") + f"没单独选过的 {n} 处：")
            for i, side in ((0, ""), (self.src_i, "source"), (self.tgt_i, "target")):
                btn[i].configure(value=side)
            var.set(self._side(rel()))
            return bool(n or self._side(rel()))
        f.btn = btn
        return f, refresh

    def _drop_edit(self, x):
        self.cmp.flush()
        ED.forget_item(self.R, x, self.edits)

    # ------------------------------------------------------------ save
    def save(self):
        if not self.R:
            return
        out = self.out_var.get().strip()
        if not out:
            self.pick_out()
            out = self.out_var.get().strip()
            if not out:
                return
        if not self._settle():
            return
        n_open = len(self.R["open"])
        if n_open and not messagebox.askyesno(APP, f"还有 {n_open} 项没有选择。\n未选择的地方保留{self.NAMES[self.tgt_i]}的内容"
                                                   "。\n合并后检查要全部选完才进行，这次保存的结果没有检查过。\n\n仍然保存吗？"):
            return
        if os.path.isdir(os.path.join(out, "repo")) and os.listdir(os.path.join(out, "repo")):
            if not messagebox.askyesno(APP, f"{out} 中已有上次保存的结果（repo 目录），将被覆盖。继续吗？"):
                return
        try:
            paths = E.save(self.R, out, {**self.R["by_default"], **{k: v for k, v in self.decisions.items() if v is not None}})
        except Exception as e:
            self.error(f"保存失败：{e}")
            return
        self.last_paths = paths
        try:
            h = open(paths["html"], encoding="utf-8").read()
            with open(paths["html"], "w", encoding="utf-8") as fh:
                fh.write(self.tr(h))
        except OSError:
            pass
        self.report_btn.configure(state="normal")
        self.outdir_btn.configure(state="normal")
        self._save_state()
        self.set_status(f"已保存到 {out}")
        if messagebox.askyesno(APP, f"已保存：\n\n合并后的文件：{paths['repo']}\n报告：{paths['html']}\n\n"
                                    f"文件保持仓库中的相对路径，确认后拷回{self.role('target')}即可。\n\n现在打开输出目录吗？"):
            open_path(out)

    def write_back(self):
        if not self.R or self.busy:
            return
        if E.is_url(self._connected or ""):
            self.warn("代码仓填的是 git 链接，本机只有一份缓存，没有可以写回的仓库。\n\n"
                      "把代码仓改成你电脑上的本地仓库路径再合并，就能写回它的分支。")
        elif not self._settle():
            return
        elif self.R["open"]:
            self.warn(f"还有 {len(self.R['open'])} 项没有选择。全部选完才能写回分支。")
        else:
            WriteBackDialog(self)

    def written(self, p, sha, note):
        self.set_status(f"已提交到分支 {p['branch']}：{sha[:8]}")
        self.names_cache.clear()
        if p["branch"] not in self.branches:
            self.branches = [p["branch"]] + self.branches
        self.refresh(quiet=True)
        TextDialog(self, "已写回分支", f"分支 {p['branch']} 上新增了提交 {sha[:8]}，共 {len(p['changes'])} 个文件，没有推送。\n\n"
                   f"看改动：git show {sha[:8]}\n推送：git push origin {p['branch']}" + (f"\n\n{note}" if note else ""), "info")

    def open_report(self):
        p = getattr(self, "last_paths", {}).get("html")
        if p and os.path.exists(p):
            open_path(p)

    # ------------------------------------------------------------ sessions
    def session(self):
        return {"repo": self.repo_var.get(), "out": self.out_var.get(), "advanced": self.adv,
                "same_paths": self.same_var.get(), "direction": "12" if self.dir12 else "21",
                "nodes": {str(i): {k: v.get() for k, v in self.P[i].items()} for i in (1, 2)},
                "decisions": self._all_choices()}

    def apply_session(self, s):
        self.repo_var.set(s.get("repo", "") or "")
        self._form_repo = self.repo_var.get().strip()
        self._apply_fields(s)
        self._take_choices(s.get("decisions"))
        if self.repo_var.get().strip():
            self.connect(quiet=True)

    def _apply_fields(self, s):
        """everything of a session but the repository and the choices"""
        self.out_var.set(s.get("out", "") or "")
        if s.get("sdk") and not (s.get("nodes", {}).get("1") or {}).get("sdk"):
            self.P[1]["sdk"].set(s["sdk"])              # sessions saved before 依赖包 was per node
        self.adv = dict(s.get("advanced") or {})
        for i in (1, 2):
            for k, v in (s.get("nodes", {}).get(str(i)) or {}).items():
                if k in self.P[i]:
                    self.P[i][k].set(v or "")
        self.same_var.set(bool(s.get("same_paths", True)))
        if (s.get("direction", "12") == "12") != self.dir12:
            self.flip()
        self._sig = None
        self.update_adv_label()
        self.sync_same()

    def _save_soon(self, *_):
        """a setting changed: keep it, once the typing stops"""
        if getattr(self, "pages", None) is None:
            return
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(800, self._save_state)

    def _save_state(self):
        if self._save_job:
            self.after_cancel(self._save_job)
            self._save_job = None
        s = self.session()
        try:
            store.write_json(STATE, s)
        except OSError:
            pass
        spec, win = s["repo"].strip(), self._window_state()
        mine = spec and spec == self._form_repo and spec == getattr(self, "_connected", None)

        def change(d):
            d["window"] = win
            if mine:
                d["repos"][spec] = {k: v for k, v in s.items() if k not in ("repo", "decisions")}
        store.update(change)

    def _load_state(self):
        try:
            s = json.load(open(STATE, encoding="utf-8"))
        except (OSError, ValueError):
            return
        if "nodes" not in s:                 # older layout
            return
        s.pop("decisions", None)
        self.apply_session(s)

    def save_session(self):
        p = filedialog.asksaveasfilename(title="保存会话", defaultextension=".cfgmerge.json",
                                         filetypes=[("cfgmerge 会话", "*.json")])
        if p:
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(self.session(), fh, ensure_ascii=False, indent=1)
            self.set_status(f"会话已保存：{p}（含已做的选择，下次打开可接着做）")

    def open_session(self):
        p = filedialog.askopenfilename(title="打开会话", filetypes=[("cfgmerge 会话", "*.json")])
        if not p:
            return
        try:
            s = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError) as e:
            self.error(f"打开失败：{e}")
            return
        dec = s.get("decisions") or {}
        self.apply_session(s)
        self._take_choices(dec)
        try:
            opt = self.options()
            self._sig = self._optsig(opt)
        except E.EngineError:
            pass
        self.start(keep_decisions=True)

    def example_dir(self):
        base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else \
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(base, "用例")

    def try_example(self):
        """fill in the bundled example 1 (created on first use next to the program)"""
        from . import demo
        root = self.example_dir()
        name, _, yaml_text, n1, n2, desc = demo.CASES[0]
        repo = os.path.join(root, name, demo.REPO)
        if not os.path.isdir(repo):
            try:
                os.makedirs(root, exist_ok=True)
                demo.make(root)
            except Exception as e:
                self.error(f"生成示例失败：{e}")
                return
        self.show_page(1)
        if self._term_max:
            self.max_term()
        self.repo_var.set(repo)
        self.out_var.set(os.path.join(root, name, "合并结果"))
        self.adv = {"frozen": "1_0_0"}
        for i in (1, 2):
            for k in ("proto", "config", "xml"):
                self.P[i][k].set("")
        if not self.dir12:
            self.flip()
        self.same_var.set(True)
        self._sig = None
        self.decisions, self.edits, self.defaults = {}, {}, {}
        self.P[1]["sdk"].set("")
        self.P[1]["branch"].set(n1)
        self.P[2]["branch"].set(n2)
        self.P[1]["ref"].set("")
        self.P[2]["ref"].set("")
        self.local, self._connected = repo, repo         # local example: no download needed
        self.names_cache, self.fetched = {}, set()
        self.repo_info.configure(text="已连接本地仓库（示例）", foreground=C["ok"])
        self.term.moved()
        self._form_repo, self.branches = repo, E.branch_names(repo, False)
        self.P[1]["proto"].set("proto/app")
        self.P[1]["config"].set("config/*.config")
        self.P[1]["xml"].set("resource/Constants/*/Constants.xml")
        self.update_adv_label()
        self.sync_same()
        self.show_nodes()
        self.check_paths()
        self.set_status("示例已填好，点「▶ 开始合并」")

    def show_help(self):
        TextDialog(self, "使用说明", HELP, "help")

    def on_close(self):
        self.cmp.flush()
        self._save_state()
        self.term.stop_all()
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
        self.destroy()


HELP = """合并顺序（为什么只需要判断少数几项）——以默认方向「分支一 → 分支二」为例

1. proto 先合并。按 descriptor 的方式对应：字段按编号，枚举值、message、enum 按名字，import 按它指向的目录。
   同一个字段两边都改了时逐个属性合并（标签、类型、字段名、default、packed、json_name 等各算各的），
   只有两边把同一个属性改成不同值才需要你选。
   两边各自占用了同一个编号时，可以选「都保留」：分支一的字段自动换一个空闲编号。
   reserved 与字段冲突时，可以选保留字段或保留 reserved。
2. 合并后的 proto 决定 config / XML 怎么读、怎么写：
   - 分支二已有的 config / XML 先迁移到合并后的 proto（字段改名、删除）；
   - 分支一的每一处参数改动（基线 → 分支一，基线先换算成分支一的 proto 结构）带着旧值落到分支二：
     分支二当前值等于旧值才写入，已经是新值就跳过，其他情况才列为冲突。
   - 有 ID 的列表按主键对齐，数组按位置对齐；两边往同一个数组末尾追加时可以「都保留」。
3. 校验（全部选完后才进行，手动修改后自动重做）：合并后的 proto 能组成合法的 descriptor；每个合并后的 config 都能按它解析；
   运行时生效值的变化正好等于改动清单。

界面

· 左侧红色项是需要你判断的；点一项，在两列中间点 ➜ 用左边的、✓ 保留右边的、＋ 都保留（能都保留时才有），或者直接改右边，
  工具立即按你的选择重新合并，并跳到下一项。
· 「合并结果文件」下可以逐个查看左右对比，用 ▲ ▼ 在需要判断的地方之间跳转。
· 「保存合并结果」把有变化的文件按仓库相对路径写到输出目录的 repo 下，同时生成报告和决议记录。
· 上方切换「设置」「合并结果」两个页面，合并完自动跳到结果，数字是还没判断的项数。「下一处」右边的对角箭头（F11）只看对比，再点一次还原。
· 结果界面左右对比：左边是改动来源，右边是合入目标的合并结果，可以直接修改。红色待判断；两列中间点 ➜ 用左边的，点 ✓ 保留右边的，再点一次撤销。
· 左上角两个框是「从哪个分支 merge to 哪个分支」，点双向箭头互换，马上重新合并；两个方向各记各的选择。
· 手动修改会自动保存并重新检查，Ctrl+Z 撤销；「还原手动修改」回到自动合并的内容。
· 路径、分支、窗口布局和做过的选择都会自动记住，每个代码仓各记一份；关掉再打开接着做。
· 「刷新」（F5）拉取远端最新。本地仓库只更新 origin/… ，不会动你的分支和文件。
· 快捷键：Alt+1 / 2 / 3 选用分支一 / 用分支二 / 都保留，F7 / F8 上一项 / 下一项，Ctrl+F 搜索列表，Ctrl+` 到设置下方的 PowerShell，再按一次回来。
· 「写回分支」把合并结果提交到你选的本地分支（分支一、分支二、其他分支或新建），不会推送。
· 启动时会检查工具有没有新版本，有就在顶部提示，点「现在更新」拉取代码并重启；也可以随时点「检查更新」。
· 「保存会话」会记下分支和你做过的选择，下次打开接着做。

最后一步：把 repo 下的文件拷回分支二分支，用导出工具导入并原样导出一次，再提交。
"""


def main():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
