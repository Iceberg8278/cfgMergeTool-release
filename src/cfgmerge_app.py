"""cfgmerge 桌面程序入口：  py cfgmerge_app.py   （打包后即 cfgmerge.exe）
带参数运行时是命令行模式，参数与 cfgmerge.py 相同：  cfgmerge.exe --paths ... --repo ... --source ... --target ... --out ..."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _attach_console():
    """the packaged exe has no console window: print into the terminal it was started from"""
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        import ctypes
        if ctypes.windll.kernel32.AttachConsole(-1):
            sys.stdout = open("CONOUT$", "w", encoding="gbk", errors="replace")
            sys.stderr = sys.stdout


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1].startswith("--"):
        _attach_console()
        from cfgrebase.quick import run
        sys.exit(run())
    from cfgrebase.gui import main
    main()
