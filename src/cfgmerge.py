"""配置合并工具入口。用法见 使用指南.md：

    py cfgmerge.py --paths 路径配置.yaml --repo <代码仓> --source <来源分支> --target <目标分支> --out <输出目录>
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cfgrebase.quick import run  # noqa: E402

if __name__ == "__main__":
    sys.exit(run())
