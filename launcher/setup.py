"""解压下载好的依赖并试用一次。由启动脚本调用：python setup.py <临时目录>"""
import os
import subprocess
import sys
import sysconfig
import zipfile

tmp = os.path.abspath(sys.argv[1])
site = sysconfig.get_paths()["purelib"]
files = os.listdir(tmp)
if "git.zip" in files:
    with zipfile.ZipFile(os.path.join(tmp, "git.zip")) as z:
        z.extractall(os.path.join(tmp, "git"))
    subprocess.run([os.path.join(tmp, "git", "cmd", "git.exe"), "--version"], check=True)
else:
    for n in sorted(files):
        if n.endswith(".whl"):
            with zipfile.ZipFile(os.path.join(tmp, n)) as z:
                z.extractall(site)
    need = "tkinter, yaml, google.protobuf.message_factory as m" + (", pyte, winpty" if os.name == "nt" else "")
    subprocess.run([sys.executable, "-I", "-c", "import " + need + "; m.GetMessageClass"], check=True)
for n in files:
    if n.endswith((".whl", ".gz", ".zip", ".ok", ".txt")):
        os.remove(os.path.join(tmp, n))
