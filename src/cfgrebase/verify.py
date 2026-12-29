"""Post-apply verification on the effective (runtime) tree + human readable report."""
import importlib.util
import os

from .model import (MsgV, KeyedV, diff, navigate, flatten, path_str, parse_path, ancestors, same, fmt, dec)
from .effective import Resolver, build_effective


def _walk_oneof(v, schema, path, out):
    if isinstance(v, MsgV):
        if v.type and schema.has_message(v.type):
            msg = schema.message(v.type)
            for g, members in msg.oneofs.items():
                on = [m for m in members if v.get(m) is not None]
                if len(on) > 1:
                    out.append((path_str(path), g, on))
        for k, x in v.items():
            _walk_oneof(x, schema, path + [("f", k)], out)
    elif isinstance(v, KeyedV):
        for k, x in v.items():
            _walk_oneof(x, schema, path + [("k", k)], out)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _walk_oneof(x, schema, path + [("i", i)], out)


def load_checks(paths):
    fns = []
    for p in paths:
        spec = importlib.util.spec_from_file_location(os.path.splitext(os.path.basename(p))[0], p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fns.append((os.path.basename(p), mod.check))
    return fns


def verify(before, after, apply_result=None):
    prof = after.profile
    rb = Resolver(before.schema, prof.config["root"], prof.resources)
    ra = Resolver(after.schema, prof.config["root"], prof.resources)
    eb, ea = build_effective(before, rb), build_effective(after, ra)
    F = []

    def add(level, code, msg):
        F.append({"level": level, "code": code, "msg": msg})

    # 1. skeleton <-> resources
    for name, why in ea.orphans.items():
        if name in eb.orphans:
            add("INFO", "ORPHAN_OLD", f"资源 {name} 挂不到骨架上（合并前已存在）：{why}")
        else:
            add("ERROR", "ORPHAN", f"资源 {name} 挂不到骨架上：{why}")
    if ea.unmapped:
        add("INFO", "UNMAPPED", f"{len(ea.unmapped)} 个资源没有匹配的命名规则（按独立资源比较）: "
            + ", ".join(ea.unmapped[:8]) + (" …" if len(ea.unmapped) > 8 else ""))

    # 2. oneof exclusivity
    bad = []
    _walk_oneof(ea.tree, after.schema, [], bad)
    for p, g, on in bad:
        add("ERROR", "ONEOF", f"{p}: oneof {g} 同时设置了 {', '.join(on)}")

    # 3. effect check: runtime change == change set
    ev = after.effective_version()
    expected = []  # (segments, value, label, check_value)
    if apply_result:
        def final(r):
            return r.get("final", r["new"]) if r["status"] == "resolved" or "final" in r else r["new"]
        for r in apply_result["results"]:
            if r.get("status") not in ("applied", "resolved"):
                continue
            if r["src"] == "config":
                segs = parse_path(r.get("vpath", r["path"]))
                if r.get("renamed_from"):                  # (a renamed element is gone under its old name)
                    expected.append((parse_path(r["renamed_from"]), None, "config", True))
                nv = final(r)
                sh = ea.shadowing(list(flatten(nv, r["path"])) if nv is not None else [r["path"]])
                if sh:
                    add("WARN", "SHADOWED", f"config 改动 {r['path']} 在运行时（部分）不生效：被 XML 资源 {', '.join(sh)} 覆盖")
                expected.append((segs, final(r), "config", not sh))
            elif r.get("target_src") == f"xml:{ev}":
                segs = parse_path(r["path"])
                name = segs[0][1]
                base = ea.resource_paths.get(name) or eb.resource_paths.get(name)
                if base is None:
                    full = [("f", "$unmapped"), ("f", name)] + segs[1:]
                else:
                    full = parse_path(base) + segs[1:]
                expected.append((full, final(r), f"xml:{ev}", True))
        for s in apply_result.get("suggestions", []):
            if s.get("status") == "propagated" and s["version"] == ev:
                segs = parse_path(s["path"])
                base = ea.resource_paths.get(segs[0][1])
                if base:
                    expected.append((parse_path(base) + segs[1:], s["new"], f"xml:{ev}", True))

        changed = []
        diff(eb.tree, ea.tree, [], changed)
        exp_str = {path_str(e[0]) for e in expected}
        exp_above = {a for e in exp_str for a in ancestors(e)}
        for p, a, b in changed:
            ps = path_str(p)
            if ps not in exp_above and not any(a in exp_str for a in ancestors(ps)):
                add("ERROR", "UNEXPECTED", f"运行时值发生了改动清单之外的变化: {ps}: {fmt(a)} -> {fmt(b)}")
        for segs, val, label, check in expected:
            if val is None:
                continue
            p = path_str(segs)
            for leaf, lv in flatten(val, p).items():
                if leaf.startswith("$") or (isinstance(lv, str) and lv in ("{}", "[]")):
                    continue
                if label == "config" and any(a in ea.xml_leaves for a in ancestors(leaf)):
                    continue  # overridden by XML at fill time (reported as SHADOWED)
                av = navigate(ea.tree, parse_path(leaf))
                if not same(av, lv):
                    add("ERROR", "NOT_EFFECTIVE", f"{leaf}: 期望运行时值 {fmt(lv)}，实际 {fmt(av)}")
        if not [f for f in F if f["code"] in ("UNEXPECTED", "NOT_EFFECTIVE")]:
            add("OK", "EFFECT", f"运行时生效值的变化与改动清单一致（核对版本 {ev}，{len(expected)} 项）")

    # 4. subsystem specific checks (findings already present before the merge are downgraded to INFO)
    for name, fn in load_checks(prof.checks):
        try:
            prev = {m for _, m in (fn({"effective": eb.tree, "before": eb.tree, "schema": before.schema,
                                       "snapshot": before}) or [])}
            for level, msg in fn({"effective": ea.tree, "before": eb.tree, "schema": after.schema,
                                  "snapshot": after}) or []:
                if msg in prev and level != "OK":
                    add("INFO", f"CHECK:{name}", msg + "（合并前已存在）")
                else:
                    add(level, f"CHECK:{name}", msg)
        except Exception as e:  # a broken check must not hide the rest
            add("ERROR", f"CHECK:{name}", f"校验脚本异常: {e!r}")
    return F


# ======================================================================= report
def render_report(cs, res, findings, target_label, out_dir):
    L = []
    rs = res["results"]
    cnt = lambda s: sum(1 for r in rs if r.get("status") == s)
    errs = [f for f in findings if f["level"] == "ERROR"]
    L.append("# 配置改动迁移报告\n")
    L.append(f"- 改动清单：{cs['meta'].get('name', '')}  base=`{cs['base']['label']}` head=`{cs['head']['label']}`")
    L.append(f"- 目标：`{target_label}`  → 输出：`{out_dir}`")
    if cs["source_schema"]["fingerprint"] != cs["base"]["schema"]:
        L.append("- 注意：base 与 head 的 proto 不同（特性分支自己改了 proto）")
    L.append("")
    L.append("| 结果 | 数量 |\n|---|---|")
    L.append(f"| 自动应用 | {cnt('applied')} |")
    L.append(f"| 目标已包含（跳过） | {cnt('already')} |")
    L.append(f"| 按决议处理 | {cnt('resolved')} |")
    L.append(f"| **待人工处理的冲突** | **{len(res['conflicts'])}** |")
    L.append(f"| 校验错误 | {len(errs)} |\n")
    for n in cs.get("notes", []):
        L.append(f"> {n}")
    if res["conflicts"]:
        L.append("\n## 冲突（需要人工裁决）\n")
        L.append("在 conflicts.json 中把每项的 `choice` 改成 `feature` / `target` / `{\"value\": ...}`，"
                 "然后带 `--resolutions conflicts.json` 重新执行 apply。\n")
        L.append("| # | 类型 | 位置 | 参数 | base | 特性 | 目标当前 |\n|---|---|---|---|---|---|---|")
        for i, c in enumerate(res["conflicts"], 1):
            L.append(f"| {i} | {c['kind']} | {c['src']} | `{c['path']}` | {fmt(dec(c['base']), 40)} | "
                     f"{fmt(dec(c['feature']), 40)} | {fmt(dec(c['target']), 40)} |")
            if c.get("detail"):
                L.append(f"|  |  |  | ↳ {c['detail']} |  |  |  |")
    sug = res.get("suggestions", [])
    if sug:
        L.append("\n## XML 版本链同步\n")
        L.append("特性改动的版本之后，目标中还有更新的版本目录。值仍等于旧值的，说明是原样继承下来的，建议同步。\n")
        L.append("| 版本 | 参数 | 状态 | 说明 |\n|---|---|---|---|")
        for s in sug:
            st = {"suggested": "建议同步（加 --propagate 自动执行）", "propagated": "已同步",
                  "diverged": "该版本已独立修改，未同步"}[s["status"]]
            extra = f"当前 {fmt(s.get('cur'), 30)}" if s["status"] == "diverged" else f"{fmt(s['old'], 30)} → {fmt(s['new'], 30)}"
            L.append(f"| {s['version']} | `{s['path']}` | {st} | {extra} |")
    L.append("\n## 校验结果\n")
    icon = {"ERROR": "❌", "WARN": "⚠️", "INFO": "ℹ️", "OK": "✅"}
    for f in findings:
        L.append(f"- {icon.get(f['level'], '')} [{f['code']}] {f['msg']}")
    applied = [r for r in rs if r.get("status") in ("applied", "resolved")]
    if applied:
        L.append("\n## 已应用的改动\n")
        L.append("| 来源 | 参数 | 旧值 | 新值 | 状态 |\n|---|---|---|---|---|")
        for r in applied:
            L.append(f"| {r.get('target_src', r['src'])} | `{r['path']}` | {fmt(r['old'], 40)} | "
                     f"{fmt(r.get('final', r['new']), 40)} | {r['status']} |")
    L.append("\n## 后续人工步骤\n")
    L.append("1. 处理上面的冲突与校验错误（如有），重新执行 apply 直至冲突为 0。")
    L.append("2. 用导出工具导入输出目录中的 config / XML，再导出一次；导出结果应与输出文件一致"
             "（`cfgrebase diff --a 输出目录 --b 导出目录` 应无差异），同时生成对应的工具数据源。")
    L.append("3. 提交 config、XML 与工具数据源。")
    return "\n".join(L) + "\n"
