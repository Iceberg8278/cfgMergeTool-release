"""cfgrebase command line.

  check    接入自检：schema 解析、repeated 字段对齐方式、文件往返一致性、资源命名规则覆盖率
  dump     把一个快照展开成"参数地址 = 值"清单
  diff     两个快照之间的参数级差异
  extract  提取特性改动清单（base -> head）
  apply    把改动清单应用到目标快照（输出到新目录），报告冲突，并在运行时生效值上做校验
  verify   单独校验：目标 vs 结果
  flatten  单文件展开（git diff 的 textconv）
  merge3   git 合并驱动（单文件三方合并）

快照参数（--base/--head/--target/--a/--b/--root）可以是目录，也可以是 git:<提交>（配合 --repo）。
"""
import argparse
import json
import os
import shutil
import sys

from . import changeset as CS
from .model import flatten, fmt, diff, path_str, dec, enc, same
from .snapshot import Profile, Snapshot, materialize
from .verify import verify, render_report
from .effective import Resolver, build_effective
from .jsondoc import ConfigDoc, JsonFile, ParentMissing
from .xmldoc import XmlDoc


def _snap(prof, spec, repo, label=None, temps=None):
    root, tmp = materialize(spec, prof, repo)
    if tmp and temps is not None:
        temps.append(tmp)
    return Snapshot(prof, root, label or spec)


def _parse_vmap(items):
    out = {}
    for it in items or []:
        a, b = it.split("=", 1)
        out[a.strip()] = b.strip()
    return out


def _load_resolutions(paths):
    res = {}
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        d = json.load(open(p, encoding="utf-8"))
        if isinstance(d, dict) and "conflicts" in d:
            d = d["conflicts"]
        if isinstance(d, list):
            for c in d:
                if c.get("choice") is not None:
                    res[c["key"]] = c["choice"]
        else:
            res.update({k: v for k, v in d.items() if v is not None})
    return res


# ----------------------------------------------------------------- commands
def cmd_check(a):
    prof = Profile(a.profile)
    s = _snap(prof, a.root, a.repo)
    sc = s.schema
    print(f"schema: {len(sc.messages)} 个 message, {len(sc.enums)} 个 enum, 指纹 {sc.fingerprint()}")
    keyed, pos = [], []
    for m in sc.messages.values():
        for f in m.fields:
            if f.repeated:
                kf = sc.key_field(f)
                if f.is_message and kf:
                    keyed.append(f"{f.full_name}  按 {kf.name}({kf.json_name}) 对齐")
                else:
                    pos.append(f"{f.full_name}  按位置（{'message' if f.is_message else f.type}）")
    print(f"\n[repeated 字段] 按 ID 对齐 {len(keyed)} 个，按位置 {len(pos)} 个"
          f"（如需修改，在 profile 的 list_keys 中覆盖）")
    for x in keyed + pos:
        print("  " + x)
    print("\n[文件往返一致性]（解析后不做修改直接写回，应与原文件逐字节一致）")
    bad = 0
    for jf in s.config.files:
        ok = jf.roundtrip_ok()
        bad += not ok
        print(f"  {'OK ' if ok else '差异'} config/{jf.rel}")
    for v in s.versions():
        d = s.xml(v)
        ok = d.roundtrip_ok()
        bad += not ok
        d.canonical()
        print(f"  {'OK ' if ok else '差异'} xml/{v}" + ("  (冻结)" if v in prof.frozen else ""))
        for w in d.warnings:
            print("     ! " + w)
    if bad:
        print("  -> 有差异的文件，写回时格式可能与导出工具不同；最终以导出工具导入导出为准。")
    ev = s.effective_version()
    eff = build_effective(s, Resolver(sc, prof.config["root"], prof.resources))
    print(f"\n[资源 -> 骨架]（运行时生效版本 {ev}）挂上 {len(eff.resource_paths)} 个，"
          f"无规则 {len(eff.unmapped)} 个，挂不上 {len(eff.orphans)} 个")
    for n, p in list(eff.resource_paths.items())[: a.limit]:
        print(f"  {n}  ->  {p}")
    for n in eff.unmapped[: a.limit]:
        print(f"  {n}  ->  (无规则)")
    for n, why in eff.orphans.items():
        print(f"  {n}  ->  挂不上：{why}")
    return 0


def cmd_dump(a):
    prof = Profile(a.profile)
    s = _snap(prof, a.root, a.repo)
    lines = []
    for k, v in sorted(flatten(s.config.canonical()).items()):
        lines.append(f"config  {k} = {fmt(v)}")
    for ver in s.versions():
        for k, v in sorted(flatten(s.xml(ver).canonical()).items()):
            lines.append(f"xml:{ver}  {k} = {fmt(v)}")
    if a.effective:
        eff = build_effective(s, Resolver(s.schema, prof.config["root"], prof.resources))
        for k, v in sorted(flatten(eff.tree).items()):
            src = eff.xml_leaves.get(k)
            lines.append(f"effective  {k} = {fmt(v)}    [{('xml:' + src) if src else 'config'}]")
    text = "\n".join(lines) + "\n"
    if a.output:
        open(a.output, "w", encoding="utf-8").write(text)
        print(f"{len(lines)} 行 -> {a.output}")
    else:
        sys.stdout.write(text)
    return 0


def cmd_diff(a):
    prof = Profile(a.profile)
    temps = []
    sa, sb = _snap(prof, a.a, a.repo, temps=temps), _snap(prof, a.b, a.repo, temps=temps)
    cs = CS.extract(sa, sb)
    if cs["base"]["schema"] != cs["head"]["schema"]:
        print(f"注意：两边 proto 不同（{cs['base']['schema']} vs {cs['head']['schema']}）")
    for n in cs["notes"]:
        print("注意：" + n)
    for op in cs["ops"]:
        print(f"{op['src']:<12} {op['path']}\n{'':12}   {fmt(dec(op['old']))}  ->  {fmt(dec(op['new']))}")
    print(f"\n共 {len(cs['ops'])} 处参数级差异")
    for t in temps:
        shutil.rmtree(t, ignore_errors=True)
    return 0


def cmd_extract(a):
    prof = Profile(a.profile)
    temps = []
    base = _snap(prof, a.base, a.repo, temps=temps)
    head = _snap(prof, a.head, a.repo, temps=temps)
    cs = CS.extract(base, head, meta={"name": a.name or os.path.splitext(os.path.basename(a.output))[0]})
    CS.save(cs, a.output)
    by = {}
    for op in cs["ops"]:
        by[op["src"]] = by.get(op["src"], 0) + 1
    print(f"改动清单 -> {a.output}：共 {len(cs['ops'])} 条  " + "  ".join(f"{k}:{v}" for k, v in by.items()))
    for n in cs["notes"]:
        print("注意：" + n)
    for t in temps:
        shutil.rmtree(t, ignore_errors=True)
    return 0


def cmd_apply(a):
    prof = Profile(a.profile)
    cs = CS.load(a.changes)
    temps = []
    troot, ttmp = materialize(a.target, prof, a.repo)
    if ttmp:
        temps.append(ttmp)
    out = a.out
    if a.in_place:
        out = troot
        pristine = os.path.join(os.path.abspath(a.out or "."), ".cfgrebase_before")
        shutil.rmtree(pristine, ignore_errors=True)
        shutil.copytree(troot, pristine)
        before_root = pristine
        temps.append(pristine)
    else:
        if not out:
            raise SystemExit("需要 --out 输出目录（或 --in-place）")
        if os.path.exists(out):
            if not a.force:
                raise SystemExit(f"{out} 已存在（加 --force 覆盖）")
            shutil.rmtree(out)
        shutil.copytree(troot, out)
        before_root = troot

    target = Snapshot(prof, out, a.target)
    rr = a.rr_cache
    resolutions = _load_resolutions([rr] + list(a.resolutions or []))
    res = CS.apply(cs, target, version_map=_parse_vmap(a.version_map), resolutions=resolutions,
                   propagate=a.propagate)
    written = target.save_dirty()

    # verify on freshly parsed files
    before = Snapshot(prof, before_root, a.target)
    after = Snapshot(prof, out, out)
    findings = verify(before, after, res)

    rep_dir = a.report_dir or out
    os.makedirs(rep_dir, exist_ok=True)
    cpath = os.path.join(rep_dir, "conflicts.json")
    with open(cpath, "w", encoding="utf-8") as fh:
        json.dump({"changes": a.changes, "conflicts": res["conflicts"]}, fh, ensure_ascii=False, indent=2)
    rpath = os.path.join(rep_dir, "cfgrebase_report.md")
    with open(rpath, "w", encoding="utf-8") as fh:
        fh.write(render_report(cs, res, findings, a.target, out))
    if rr:
        cache = {}
        if os.path.exists(rr):
            cache = json.load(open(rr, encoding="utf-8"))
        cache.update(_load_resolutions(list(a.resolutions or [])))
        with open(rr, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=2)

    st = lambda s: sum(1 for r in res["results"] if r.get("status") == s)
    errs = [f for f in findings if f["level"] == "ERROR"]
    warns = [f for f in findings if f["level"] == "WARN"]
    print(f"应用 {st('applied')}  已包含 {st('already')}  按决议 {st('resolved')}  "
          f"冲突 {len(res['conflicts'])}  校验错误 {len(errs)}  警告 {len(warns)}")
    print(f"修改文件 {len(written)} 个；报告 {rpath}；冲突清单 {cpath}")
    for f in errs + warns:
        print(f"  [{f['level']}] {f['code']}: {f['msg']}")
    for t in temps:
        shutil.rmtree(t, ignore_errors=True)
    return 1 if (res["conflicts"] or errs) else 0


def cmd_verify(a):
    prof = Profile(a.profile)
    temps = []
    before = _snap(prof, a.before, a.repo, temps=temps)
    after = _snap(prof, a.after, a.repo, temps=temps)
    findings = verify(before, after, None)
    for f in findings:
        print(f"[{f['level']}] {f['code']}: {f['msg']}")
    if not findings:
        print("[OK] 未发现问题")
    return 1 if any(f["level"] == "ERROR" for f in findings) else 0


def _kind_of(prof, rel):
    rel = rel.replace("\\", "/")
    cdir = prof.config.get("dir", "").rstrip("/")
    xdir = prof.xml.get("dir", "").rstrip("/")
    import fnmatch
    if rel.startswith(cdir + "/") and fnmatch.fnmatch(os.path.basename(rel), prof.config.get("glob", "*.config")):
        return "config", None
    if rel.startswith(xdir + "/") and os.path.basename(rel) == prof.xml_file():
        return "xml", rel[len(xdir) + 1:].split("/")[0]
    return None, None


def _single_doc(prof, schema, kind, path, ver):
    if kind == "config":
        return ConfigDoc(schema, prof.config["root"], [JsonFile(path, os.path.basename(path))])
    x = prof.xml
    return XmlDoc(schema, path, ver, x.get("float_format", "%.14e"), tuple(x.get("bool_format", ["true", "false"])),
                  x.get("ignore_resources", []))


def cmd_flatten(a):
    """textconv：git 传入的是临时文件，按内容判断是 XML 还是 JSON。"""
    prof = Profile(a.profile)
    text = open(a.file, encoding="utf-8").read()
    kind = "xml" if text.lstrip().startswith("<") else "config"
    try:
        snap = Snapshot(prof, a.root)
        doc = _single_doc(prof, snap.schema, kind, a.file, "file")
        items = flatten(doc.canonical())
    except Exception as e:  # never break `git diff`
        sys.stdout.write(f"# cfgrebase flatten 失败（{e}），显示原文\n" + text)
        return 0
    for k, v in sorted(items.items()):
        print(f"{k} = {fmt(v, 10_000)}")
    return 0


def cmd_merge3(a):
    """git merge driver:  cfgrebase merge3 --profile P %O %A %B %P   (result written to %A)"""
    prof = Profile(a.profile)
    kind, ver = _kind_of(prof, a.path)
    if kind is None:
        print(f"cfgrebase: {a.path} 不在 profile 管理范围内", file=sys.stderr)
        return 2
    snap = Snapshot(prof, a.root)
    try:
        B = _single_doc(prof, snap.schema, kind, a.base, ver)
        O = _single_doc(prof, snap.schema, kind, a.ours, ver)
        T = _single_doc(prof, snap.schema, kind, a.theirs, ver)
        ops = []
        diff(B.canonical(), T.canonical(), [], ops)
    except Exception as e:  # cannot parse -> let git fall back to a textual conflict
        print(f"cfgrebase: 无法解析 {a.path}（{e}），请手工处理", file=sys.stderr)
        return 2
    conflicts = []
    btree = B.canonical()
    for p, old, new in ops:
        try:
            if CS.check_lengths(O, p, CS.list_lengths(btree, p)):
                conflicts.append(("STRUCTURAL", p, old, new, O.get(p)))
                continue
            cur = O.get(p)
        except ParentMissing:
            conflicts.append(("PARENT_MISSING", p, old, new, None))
            continue
        if same(cur, new):
            continue
        if same(cur, old):
            O.set(p, new)
        else:
            conflicts.append((CS.classify(old, new, cur), p, old, new, cur))
    if O.__class__ is ConfigDoc:
        for jf in O.files:
            jf.save(a.ours)
    else:
        O.save(a.ours)
    if conflicts:
        d = os.path.join(a.root, ".cfgrebase", "conflicts")
        os.makedirs(d, exist_ok=True)
        fn = os.path.join(d, a.path.replace("/", "__") + ".json")
        json.dump([{"kind": k, "path": path_str(p), "base": enc(o), "theirs": enc(n), "ours": enc(c)}
                   for k, p, o, n, c in conflicts], open(fn, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print(f"cfgrebase: {a.path} 有 {len(conflicts)} 处参数冲突（文件中暂保留 ours 的值），详见 {fn}",
              file=sys.stderr)
        for k, p, o, n, c in conflicts:
            print(f"  [{k}] {path_str(p)}: base={fmt(o)} ours={fmt(c)} theirs={fmt(n)}", file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cfgrebase", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True, help="子系统 profile.yaml")
    ap.add_argument("--repo", default=".", help="git 仓库路径（快照参数用 git:<提交> 时）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check"); p.add_argument("--root", required=True); p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("dump"); p.add_argument("--root", required=True); p.add_argument("-o", "--output")
    p.add_argument("--effective", action="store_true", help="同时输出运行时生效值及其来源")
    p = sub.add_parser("diff"); p.add_argument("--a", required=True); p.add_argument("--b", required=True)
    p = sub.add_parser("extract"); p.add_argument("--base", required=True); p.add_argument("--head", required=True)
    p.add_argument("-o", "--output", required=True); p.add_argument("--name")
    p = sub.add_parser("apply")
    p.add_argument("--changes", required=True); p.add_argument("--target", required=True)
    p.add_argument("--out"); p.add_argument("--in-place", action="store_true"); p.add_argument("--force", action="store_true")
    p.add_argument("--version-map", action="append", metavar="特性版本=目标版本")
    p.add_argument("--resolutions", action="append", help="填好 choice 的 conflicts.json")
    p.add_argument("--rr-cache", help="冲突决议缓存文件（重复 rebase 时自动复用）")
    p.add_argument("--propagate", action="store_true", help="把改动同步到版本链上更新的、值仍为旧值的版本目录")
    p.add_argument("--report-dir")
    p = sub.add_parser("verify"); p.add_argument("--before", required=True); p.add_argument("--after", required=True)
    p = sub.add_parser("flatten"); p.add_argument("file"); p.add_argument("--root", default=".")
    p = sub.add_parser("merge3"); p.add_argument("base"); p.add_argument("ours"); p.add_argument("theirs")
    p.add_argument("path"); p.add_argument("--root", default=".")

    a = ap.parse_args(argv)
    return {"check": cmd_check, "dump": cmd_dump, "diff": cmd_diff, "extract": cmd_extract,
            "apply": cmd_apply, "verify": cmd_verify, "flatten": cmd_flatten, "merge3": cmd_merge3}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
