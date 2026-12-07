# AppData 空间分析器

一个只读的 Windows 空间分析小工具：扫描 `%APPDATA%`（或任意目录），按目录层级统计空间占用，帮你找出“空间大户”。只读取文件信息，不删除、不修改任何文件。

## 功能

![浅色界面](docs/screenshot.png)

![深色界面](docs/screenshot_dark.png)

- 默认扫描整个 AppData 目录（`C:\Users\<用户>\AppData`，含 Local / Roaming / LocalLow——`%APPDATA%` 只是其中的 Roaming，大头通常在 Local）；也可以输入任意路径，支持环境变量（如 `%LOCALAPPDATA%`、`%TEMP%`、`%USERPROFILE%`）。
- 后台线程扫描，界面不卡死；已经扫完的顶级目录会逐步显示出来，随时可以停止（已扫到的部分会保留）。
- 主树按大小列出每个目录和文件，可展开逐层下钻；右侧“内部占用 Top N”条形图列出当前目录里最占空间的项。
- Top N 可用工具栏的 `Top N` 调整（1–500）。空间最大的前 N 项会带底色和名次标记；项目很少的目录只标出较大的一半左右。条形图中橙色的条就是 Top N，蓝色条是列出来但不属于 Top N 的项。
- 可选“按磁盘占用统计”（实验性）：使用 Windows `GetCompressedFileSizeW`，对压缩、稀疏、OneDrive 占位文件更接近实际磁盘占用；默认关闭，按逻辑大小统计。
- 底部三个标签页：
  - **文件类型**：按扩展名汇总占用，可按任意列排序；双击某个扩展名会跳到“大文件”并只看该类型。
  - **大文件**：当前范围内最大的文件，可按扩展名筛选、调整显示数量；双击文件会在资源管理器中定位。
  - **扫描日志**：扫描摘要，以及无法访问的项目清单。
- “导出 CSV”支持三种内容：目录汇总、文件明细、文件类型统计（UTF-8 BOM，Excel 可直接打开）。
- 自动跟随 Windows 的深色 / 浅色主题，运行中切换也会刷新。
- 设置保存在程序目录下的 `settings.ini`（不写注册表）；程序目录不可写时退回 `%LOCALAPPDATA%\AppDataAnalyzer\settings.ini`。

## 安装与运行

要求：Windows 10 或更高版本、Python 3.10+。

```bat
pip install -r requirements.txt
```

然后在产品目录中：

- 双击 `run.bat`（无控制台窗口），或
- 在命令行执行 `python main.py`。

启动后会自动扫描整个 AppData 目录；也可以在“扫描目录”里改成别的路径再点“开始扫描”（快捷键 F5）。下拉框里有整个 AppData、`%APPDATA%`、`%LOCALAPPDATA%` 等常用目录。

### 命令行参数

```bat
python main.py                                  :: 自动扫描整个 AppData
python main.py "%LOCALAPPDATA%"                  :: 启动后扫描指定目录（支持环境变量）
python main.py "%LOCALAPPDATA%" --export dirs    :: 扫描完成后自动导出目录汇总 CSV
python main.py "%LOCALAPPDATA%" --export dirs --export-path D:\out\结果.csv
                                                 :: 导出到指定文件（父目录必须已存在）
```

`--export` 支持 `dirs`（目录汇总）、`files`（文件明细）、`exts`（文件类型统计）。指定了 `--export` / `--export-path` 时按**批处理**模式运行：不弹任何对话框，成功打印路径并以 0 退出、失败写给 stderr 并以 1 退出，方便写脚本；`--help` 查看完整用法。

常用快捷键：

| 快捷键 | 作用 |
|---|---|
| F5 | 开始扫描 |
| Esc | 停止扫描（保留已扫完的部分） |
| Ctrl+O | 选择目录 |
| Ctrl+C | 复制当前选中项的路径（焦点在主树时） |
| Ctrl+E | 导出目录汇总 CSV |

### 工具栏选项

- **硬链接去重**：默认开启，同一份数据只计一次。
- **去重阈值**（1–1024 MB，默认 1 MB）：只对不小于这个大小的文件做硬链接去重。
- **Top N**（1–500）：每一层里突出显示多少项。
- **按磁盘占用统计**（实验性，默认关闭）：改用实际磁盘占用（`GetCompressedFileSizeW`），对压缩、稀疏、OneDrive 占位文件更接近真实占用。

## 打包成 exe（可选）

如果已经安装 PyInstaller（`pip install pyinstaller`），本目录提供两个脚本：

| 脚本 | 产物 | 适合 |
|---|---|---|
| `build_exe.bat`（`--onefile`） | `dist/AppDataAnalyzer.exe` 单文件，约 37 MB | 分发给别人：拷一个文件就行 |
| `build_onedir.bat`（`--onedir`） | `dist_onedir/AppDataAnalyzer/` 整个目录 | 自己日常用：启动不用解包，更快 |

两者都会带上图标和版本信息；打包版把 `settings.ini` 写在 exe 同目录（`--onefile` 的在 `dist/`，`--onedir` 的在 `dist_onedir/AppDataAnalyzer/`）。

## 已知限制

- 默认统计的是**逻辑大小**（文件的 `st_size`），不是实际占用的磁盘空间；可勾选“按磁盘占用统计”改用实际磁盘占用（实验性，API 失败时退回逻辑大小）。
- 目录链接（符号链接、联接点等重解析点目录）一律不跟随，按 0 字节计，以避免循环和重复统计。
- 硬链接去重只对不小于 1 MB 的文件生效；更小的硬链接如果存在多个，会被重复计入。
- 无法访问的目录/文件会被跳过并记录在“扫描日志”里，其内容不计入统计。
- 扫描过程中如果有文件正在创建、删除或修改，结果可能与实际情况略有出入。
- 源码运行需要 Python 和 PySide6；打包版 `dist/AppDataAnalyzer.exe` 可以单文件运行。
- 只在 Windows 10 22H2、Python 3.13、PySide6 6.12.1 上实测过；Windows 11、高 DPI 缩放和更早的 PySide6 版本理论上兼容，但没有逐一实测。

## 说明

本工具的核心承诺是**只读**：所有扫描、统计和导出操作都不会删除或修改被扫描的文件，也不会写注册表或修改系统设置。界面里的“打开所在文件夹”“在资源管理器中定位”只是打开资源管理器让用户自己处理文件，不会自动执行或删除任何内容。
