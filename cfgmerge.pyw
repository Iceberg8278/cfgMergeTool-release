"""启动界面。平时双击 Run-Windows.bat（它会装好依赖再运行这里）；直接双击本文件则用本机的 Python，缺依赖时转去 Run-Windows.bat。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
try:
    import tkinter  # noqa: F401

    import yaml  # noqa: F401
    from google.protobuf.message_factory import GetMessageClass  # noqa: F401  (protobuf 4.22+)
except ImportError:
    from cfgrebase import updater
    updater.launch()
    sys.exit()

from cfgrebase.gui import main  # noqa: E402

main()
