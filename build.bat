@echo off
rem 重新打包 cfgmerge.exe（需要 Python 3.9+；首次会在 .venv 中安装 pyinstaller / protobuf / pyyaml / pywinpty / pyte）
cd /d %~dp0
if not exist .venv\Scripts\python.exe (
  py -m venv .venv || exit /b 1
)
rem .venv may exist without the packages: look for them, not for the folder
.venv\Scripts\python -c "import PyInstaller, google.protobuf, yaml, winpty, pyte" 2>nul || (
  .venv\Scripts\python -m pip install pyinstaller protobuf pyyaml pywinpty pyte || exit /b 1
)
.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --name cfgmerge --distpath . --workpath build\work --specpath build ^
  --paths src --hidden-import google.protobuf.descriptor_pool --hidden-import google.protobuf.json_format ^
  --hidden-import google.protobuf.message_factory --hidden-import google.protobuf.descriptor_pb2 --hidden-import yaml --hidden-import pyte --collect-all winpty ^
  --exclude-module PIL --exclude-module numpy src\cfgmerge_app.py
