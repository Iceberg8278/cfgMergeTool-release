# Advanced Config Merger（cfgmerge）

把一个 git 分支上对 proto / config / 机器常数 XML 的改动，按**参数**合并到另一个分支。能自动合并的自动处理，只列出需要人判断的冲突。

- 完整说明：[使用说明.md](使用说明.md)

## 启动

下载代码（`git clone`，或在 GitHub 页面选 Code → Download ZIP 并解压），然后在文件夹里双击：

| 系统 | 双击 |
|---|---|
| Windows 10（1803）及以上，64 位 | **`Run-Windows.bat`** |
| Linux，64 位 x86 | **`Run-Linux`**（也可在终端运行 `./Run-Linux`；需要先装好 git，内嵌 PowerShell 不可用） |

- **首次启动**：自动下载依赖（Windows 约 25 MB，Linux 约 35 MB），完成后打开界面。不需要事先安装 Python，也不改动系统。
- **没有 git 的 Windows 电脑**：再自动下载一份只给本工具用的便携版（约 50 MB）。它不含 Git LFS，仓库用到 LFS 时请自行安装。
- **之后启动**：直接打开，不联网下载依赖。只有更新代码后依赖版本变了，才会重新下载。

点界面右上方的「示例」会自动生成演示代码仓。命令行用法：`Run-Windows.bat --help`。

<details><summary>启动遇到问题</summary>

- 下载依次尝试国内镜像和官方地址，文件按固定的 SHA-256 校验。需要代理时设置环境变量 `https_proxy`。
- 依赖放在工具目录的 `.runtime`，目录不可写时放在用户缓存目录。删除它会在下次启动时重新下载。
- 不能联网的电脑：在同系统的联网电脑上启动一次，再把整个文件夹（含 `.runtime`）复制过去。
- Windows 提示“已保护你的电脑”时，点“更多信息 → 仍要运行”。
- 想用本机的 Python（3.9+）：`py -m pip install "protobuf>=4.22" pyyaml pywinpty pyte`，再双击 `cfgmerge.pyw`。

</details>

维护者升级依赖：修改 `launcher/update_lock.py` 里的版本并运行。

## 更新工具

工具会在启动时检查新版本，`git clone` 和下载 ZIP 解压的都可以，有新提交时在窗口顶部提示，点「现在更新」再重启即可，依赖有变化时会自动补装（只快进，不会覆盖本机改过的文件）。ZIP 解压的工具第一次更新时会在文件夹里建立 `.git`，之后和 `git clone` 的一样。更新不需要登录，能访问 GitHub 就行。打包的 `cfgmerge.exe` 不能自动更新，需要重新打包。

## 打包 exe

仓库不包含 `cfgmerge.exe`，运行 `build.bat` 生成（缺少的打包依赖会自动装到 `.venv`）。
