"""Two ready-to-run cases (built into the app: menu 生成演示用例; or  py -m cfgrebase.demo <dir>).

用例1_特性合入主干   feature/fast-scan -> master
    3 个 config 各对应不同的 message、带主键的列表、XML 版本目录；两边都改了 proto（来源加字段/枚举值，
    目标把 maxAcc 改名为 maxAccel）。几十处参数改动中只有 2 处需要人判断。
用例2_proto冲突      feature/descriptor -> master
    proto 两边同时改：map 值类型、default、packed、reserved 与字段相撞、同一编号被两边各自占用（可都保留）。
"""
import os
import subprocess
import sys

# ----------------------------------------------------------------------- case 1
COMMON = '''syntax = "proto2";
package APP;

// 轴编号
enum AxisIdT {
  APP_AX_X = 0;
  APP_AX_Y = 1;
  APP_AX_Z = 2;
}

// 控制模式
enum CtrlModeIdT {
  APP_CM_POS = 0;
  APP_CM_VEL = 1;
}
'''
COMMON_SRC = COMMON.replace("  APP_CM_VEL = 1;\n", "  APP_CM_VEL = 1;\n  APP_CM_SCAN = 2;   // 新增：扫描模式\n")

Constants = '''syntax = "proto2";
package Constants;
import "App_Common.proto";

message FilterParams {
  repeated double num = 1;
  repeated double den = 2;
}

message CtrlModeParams {
  required APP.CtrlModeIdT ctrlModeName = 1;
  optional double kp = 2;
  optional double ki = 3;
  optional FilterParams filter = 4;
}

message AxisParams {
  required APP.AxisIdT axisName = 1;
  optional double maxVel = 2;
  optional double maxAcc = 3;     // 最大加速度
  repeated CtrlModeParams ctrlModeParams = 4;
}

message AxisConfig {
  repeated AxisParams axisParams = 1;
}

message SafetyConfig {
  optional double tempLimit = 1;
  optional int32 watchdogMs = 2;
  repeated int32 errorCodes = 3;
}

message StageConfig {
  optional string stageName = 1;
  optional double settleTime = 2;
  optional bool enableLog = 3;
}
'''
Constants_SRC = Constants.replace("  repeated CtrlModeParams ctrlModeParams = 4;\n",
                          "  repeated CtrlModeParams ctrlModeParams = 4;\n  optional double jerkLimit = 5;  // 新增：加加速度限制\n")
Constants_TGT = Constants.replace("  optional double maxAcc = 3;     // 最大加速度",
                          "  optional double maxAccel = 3;   // 最大加速度（改名）") \
                 .replace("  optional bool enableLog = 3;\n", "  optional bool enableLog = 3;\n  optional int32 retryCount = 4;\n")


def _axis_json(v):
    def cm(name, kp, ki, num=None):
        d = {"ctrlModeName": name, "kp": kp, "ki": ki}
        if num:
            d["filter"] = {"num": num, "den": [1.0, -0.5]}
        return d
    acc_key = v.get("acc_key", "maxAcc")
    axes = []
    for ax, vel, acc, cms in v["axes"]:
        a = {"axisName": ax, "maxVel": vel, acc_key: acc, "ctrlModeParams": [cm(*c) for c in cms]}
        if ax in v.get("jerk", {}):
            a["jerkLimit"] = v["jerk"][ax]
        axes.append(a)
    import json
    return json.dumps({"axisParams": axes}, indent=2, ensure_ascii=False) + "\n"


BASE_AX = {"axes": [
    ("APP_AX_X", 0.5, 2.0, [("APP_CM_POS", 8.0, 0.2, [0.25, 0.25]), ("APP_CM_VEL", 3.0, 0.1)]),
    ("APP_AX_Y", 0.5, 2.0, [("APP_CM_POS", 10.0, 0.2, [0.25, 0.25]), ("APP_CM_VEL", 3.0, 0.1)]),
    ("APP_AX_Z", 0.2, 1.0, [("APP_CM_POS", 6.0, 0.1)]),
]}
SRC_AX = {"jerk": {"APP_AX_X": 50.0}, "axes": [
    ("APP_AX_X", 0.6, 2.0, [("APP_CM_POS", 8.0, 0.2, [0.3, 0.2]), ("APP_CM_VEL", 3.0, 0.1),
                            ("APP_CM_SCAN", 5.0, 0.05)]),
    ("APP_AX_Y", 0.5, 2.0, [("APP_CM_POS", 12.0, 0.2, [0.25, 0.25]), ("APP_CM_VEL", 3.0, 0.1)]),
    ("APP_AX_Z", 0.2, 1.0, [("APP_CM_POS", 6.0, 0.1)]),
]}
TGT_AX = {"acc_key": "maxAccel", "axes": [
    ("APP_AX_X", 0.5, 2.0, [("APP_CM_POS", 8.0, 0.2, [0.25, 0.25]), ("APP_CM_VEL", 3.0, 0.1)]),
    ("APP_AX_Y", 0.5, 2.0, [("APP_CM_POS", 11.0, 0.2, [0.25, 0.25]), ("APP_CM_VEL", 3.5, 0.1)]),
    ("APP_AX_Z", 0.25, 1.0, [("APP_CM_POS", 6.0, 0.1)]),
]}

SAFETY = {"base": '{\n  "tempLimit": 45.0,\n  "watchdogMs": 100,\n  "errorCodes": [\n    1,\n    2\n  ]\n}\n',
          "source": '{\n  "tempLimit": 42.0,\n  "watchdogMs": 100,\n  "errorCodes": [\n    1,\n    2,\n    7\n  ]\n}\n',
          "target": '{\n  "tempLimit": 45.0,\n  "watchdogMs": 80,\n  "errorCodes": [\n    1,\n    2,\n    9\n  ]\n}\n'}
STAGE = {"base": '{\n  "stageName": "demo-stage",\n  "settleTime": 0.01,\n  "enableLog": false\n}\n',
         "source": '{\n  "stageName": "demo-stage",\n  "settleTime": 0.008,\n  "enableLog": false\n}\n',
         "target": '{\n  "stageName": "demo-stage-v2",\n  "settleTime": 0.01,\n  "enableLog": false,\n  "retryCount": 3\n}\n'}


def _xml(axes, acc_tag="maxAcc", gain=1.0):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<ROOT>"]
    for ax, vel, acc in axes:
        out.append(f'  <RS_{ax}_PARAMS type="Constants.AxisParams">')
        n = {"APP_AX_X": 0, "APP_AX_Y": 1, "APP_AX_Z": 2}[ax]
        out.append(f'    <axisName type="APP.AxisIdT" enumType="True" enumVal="{ax}">{n}</axisName>')
        out.append(f'    <maxVel type="double">{vel:.14e}</maxVel>')
        out.append(f'    <{acc_tag} type="double">{acc:.14e}</{acc_tag}>')
        out.append("  </RS_" + ax + "_PARAMS>")
    out.append(f'  <RS_SAFETY type="Constants.SafetyConfig">')
    out.append(f'    <tempLimit type="double">{45.0 * gain:.14e}</tempLimit>')
    out.append("  </RS_SAFETY>")
    out.append("</ROOT>")
    return "\n".join(out) + "\n"


XML_BASE = [("APP_AX_X", 0.5, 2.0), ("APP_AX_Y", 0.5, 2.0)]
XML_SRC = [("APP_AX_X", 0.5, 2.5), ("APP_AX_Y", 0.5, 2.0)]


def case1_files():
    old = _xml(XML_BASE)
    return {
        "base": {"proto/app/App_Common.proto": COMMON, "proto/app/Constants.proto": Constants,
                 "config/app_axis.config": _axis_json(BASE_AX), "config/app_safety.config": SAFETY["base"],
                 "config/app_stage.config": STAGE["base"],
                 "resource/Constants/1_0_0/Constants.xml": old, "resource/Constants/1_1_0/Constants.xml": old},
        "source": {"proto/app/App_Common.proto": COMMON_SRC, "proto/app/Constants.proto": Constants_SRC,
                   "config/app_axis.config": _axis_json(SRC_AX), "config/app_safety.config": SAFETY["source"],
                   "config/app_stage.config": STAGE["source"],
                   "resource/Constants/1_0_0/Constants.xml": old, "resource/Constants/1_1_0/Constants.xml": _xml(XML_SRC)},
        "target": {"proto/app/App_Common.proto": COMMON, "proto/app/Constants.proto": Constants_TGT,
                   "config/app_axis.config": _axis_json(TGT_AX), "config/app_safety.config": SAFETY["target"],
                   "config/app_stage.config": STAGE["target"],
                   "resource/Constants/1_0_0/Constants.xml": _xml(XML_BASE, "maxAccel"),
                   "resource/Constants/1_1_0/Constants.xml": _xml(XML_BASE, "maxAccel"),
                   "resource/Constants/1_2_0/Constants.xml": _xml(XML_BASE, "maxAccel")},
    }


CASE1_YAML = """# 用例1 的路径配置（路径相对于代码仓根目录）
config: config/*.config            # 3 个 config，各对应不同的 message（自动识别）
xml: resource/Constants/*/Constants.xml    # * = 版本目录
proto_dir: proto/app
frozen: [1_0_0]                    # 历史版本目录不改
"""

# ----------------------------------------------------------------------- case 2
SET = '''syntax = "proto2";
package DEMO;

enum Mode {
  MODE_OFF = 0;
  MODE_RUN = 1;
}

message Settings {
  optional double threshold = 1;
  optional int32 timeout = 2;
  optional Mode mode = 3;
  optional bool enabled = 4;
  map<string, int32> labels = 30;
  optional int32 retry = 31 [default = 1];
  repeated int32 bins = 32 [packed = false];
}

message ConfigParams {
  optional Settings settings = 1;
}
'''
SET_SRC = SET.replace("map<string, int32> labels = 30;", "map<string, string> labels = 30;") \
             .replace("[default = 1]", "[default = 2]").replace("[packed = false]", "[packed = true]") \
             .replace("  map<string, string> labels = 30;\n",
                      "  map<string, string> labels = 30;\n  reserved 40, 42 to 44;\n  reserved \"retired\";\n") \
             .replace("  repeated int32 bins = 32 [packed = true];\n",
                      "  repeated int32 bins = 32 [packed = true];\n  optional int32 scan_rate = 50;\n")
SET_TGT = SET.replace("map<string, int32> labels = 30;", "map<string, bool> labels = 30;") \
             .replace("[default = 1]", "[default = 3]") \
             .replace("  repeated int32 bins = 32 [packed = false];\n",
                      "  repeated int32 bins = 32 [packed = false];\n  optional bool retired = 40;\n"
                      "  optional string owner = 50;\n")


def _cfg(threshold, timeout, enabled, label, extra=""):
    lab = '"warm"' if label == "s" else ("true" if label == "t" else "12")
    return ('{\n  "settings": {\n'
            f'    "threshold": {threshold},\n    "timeout": {timeout},\n    "mode": "MODE_OFF",\n'
            f'    "enabled": {enabled},\n    "labels": {{\n      "demo": {lab}\n    }}{extra}\n  }}\n}}\n')


def case2_files():
    return {
        "base": {"proto/Settings.proto": SET, "config/settings.config": _cfg(1.25, 10, "true", "b")},
        "source": {"proto/Settings.proto": SET_SRC,
                   "config/settings.config": _cfg(1.5, 10, "false", "s", ',\n    "scanRate": 200')},
        "target": {"proto/Settings.proto": SET_TGT,
                   "config/settings.config": _cfg(1.25, 20, "true", "t", ',\n    "owner": "teamB"')},
    }


CASE2_YAML = """# 用例2 的路径配置（路径相对于代码仓根目录）
config: config/settings.config
xml: resource/*/Constants.xml          # 本用例没有 XML
proto_dir: proto
config_root: DEMO.ConfigParams
"""

REPO = "demo_repo"            # folder of the example repository in its case

CASES = [
    ("用例1_特性合入主干", case1_files, CASE1_YAML, "feature/fast-scan", "master",
     "3 个 config（各对应不同 message）+ XML 版本目录；两边都改了 proto。预期：自动合并绝大多数改动，"
     "只有 2 项需要判断——Y 轴 kp（来源 12、目标 11）和 errorCodes（两边各追加了一个，可“都保留”）。"
     "来源对 maxAcc 的修改会自动落到目标改名后的 maxAccel 上。"),
    ("用例2_proto冲突", case2_files, CASE2_YAML, "feature/descriptor", "master",
     "proto 两边同时改：labels 的 map 值类型、retry 的 default、reserved 40 与目标新字段 retired 相撞、"
     "编号 50 被两边各自占用（可“都保留”，来源字段自动换编号）；bins 的 packed 只有来源改，自动采用。"
     "proto 选完后，labels 的值再让你选一次，其余参数自动合并。"),
]


def _git(repo, *args):
    subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=cfgmerge-demo",
                    "-c", "user.email=demo@example.invalid", "-C", repo] + list(args),
                   check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _write(repo, files):
    for rel, text in files.items():
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)


def make(root):
    """create both cases under root -> [(name, repo, yaml, source, target, desc)]"""
    out = []
    for name, files_fn, yaml_text, src, tgt, desc in CASES:
        d = os.path.join(root, name)
        repo = os.path.join(d, REPO)
        if os.path.exists(repo):
            raise FileExistsError(f"{repo} 已存在，请换一个目录")
        os.makedirs(repo)
        files = files_fn()
        _git(repo, "init", "-q", "-b", tgt)
        _write(repo, files["base"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "基线：两个分支的共同起点")
        _git(repo, "switch", "-q", "-c", src)
        _git(repo, "rm", "-q", "-r", "--", ".")
        _write(repo, files["source"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "特性分支的修改")
        _git(repo, "switch", "-q", tgt)
        _git(repo, "rm", "-q", "-r", "--", ".")
        _write(repo, files["target"])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "主干上的并行修改")
        y = os.path.join(d, "路径配置.yaml")
        with open(y, "w", encoding="utf-8") as fh:
            fh.write(yaml_text)
        with open(os.path.join(d, "说明.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"{name}\n\n代码仓：{repo}\n路径配置：{y}\n来源：{src}\n目标：{tgt}\n\n{desc}\n")
        out.append((name, repo, y, src, tgt, desc))
    return out


if __name__ == "__main__":
    for row in make(sys.argv[1] if len(sys.argv) > 1 else "cfgmerge_demo"):
        print(row[0], row[1])
