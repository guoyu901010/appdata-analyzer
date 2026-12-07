# AppData 空间分析器

一个只读的 Windows 桌面工具：扫描 `%APPDATA%`（默认是整个 `AppData` 目录），按目录层级统计空间占用，快速找出"空间大户"。Python + PySide6，除 PySide6 外没有第三方依赖。

**只读**：不删除、不修改任何被扫描的文件，不写注册表。

![浅色界面](appdata_analyzer/docs/screenshot.png)

![深色界面](appdata_analyzer/docs/screenshot_dark.png)

## 功能

- 默认扫描整个 AppData（`C:\Users\<用户>\AppData`，含 Local / Roaming / LocalLow），也可选任意目录，支持环境变量
- 后台线程扫描，界面不卡；已扫完的顶级目录逐步出现，随时可停止（保留部分结果）
- 主树逐层下钻 + 右侧"内部占用 Top N"条形图
- Top N 半数规则：项目少的目录只标出较大的一半，主树 / 条形图 / "文件类型"页三处保持一致
- 底部三个标签页：文件类型（按扩展名汇总）、大文件（可按类型筛选）、扫描日志（含无法访问清单）
- 三种 CSV 导出（目录汇总 / 文件明细 / 文件类型统计，UTF-8 BOM，Excel 直接打开）
- 跟随系统深色 / 浅色主题，运行中切换也会刷新
- 可选：硬链接去重（阈值可调）、按磁盘占用统计（`GetCompressedFileSizeW`，实验性）

## 下载即用

不想装 Python：到 [Releases](https://github.com/guoyu901010/appdata-analyzer/releases) 下载 `AppDataAnalyzer.exe`，放到任意可写目录双击运行即可（单文件，无需安装）。同页附 `SHA256SUMS.txt` 可校验。

## 从源码运行

要求 Windows 10+、Python 3.10+。

```bat
pip install -r appdata_analyzer\requirements.txt
cd appdata_analyzer
python main.py
```

也可以双击 `appdata_analyzer\run.bat`。完整使用说明见 [appdata_analyzer/README.md](appdata_analyzer/README.md)。

## 命令行

```bat
python main.py                                     :: 扫描整个 AppData
python main.py "%LOCALAPPDATA%"                     :: 扫描指定目录
python main.py "%LOCALAPPDATA%" --export dirs       :: 扫描后导出到默认导出目录
python main.py "%LOCALAPPDATA%" --export dirs --export-path D:\out\结果.csv
                                                   :: 导出到指定文件（批处理模式：成功 0 / 失败 1）
```

## 打包

```bat
cd appdata_analyzer
build_exe.bat      :: 单文件 dist\AppDataAnalyzer.exe（分发用）
build_onedir.bat   :: 目录版 dist_onedir\AppDataAnalyzer\（启动更快，日常用）
```

需要先 `pip install pyinstaller`。构建产物已在 `.gitignore` 中排除。

## 验证

仓库自带五个可重复运行的离线验证脚本（都不修改系统；带窗口的只有 `verify_gui` / `verify_entry`）：

```bat
ruff check --no-cache --select F,E9,B --ignore E501,E722,B008,B905 appdata_analyzer handoff
python handoff\verify_scan.py      :: 扫描引擎：硬链接 / junction / 深路径 / 取消 / 无权限
python handoff\verify_gui.py       :: 界面：下钻、深浅色、表头排序、导出（会显示真实窗口）
python handoff\verify_entry.py     :: 入口：真实启动 main()（会显示真实窗口）
python handoff\verify_features.py  :: 新功能 + 命令行端到端
python handoff\verify_theme.py     :: 深浅色像素级核对（不显示窗口）
```

全部应输出 `0 项失败`、退出码 0。

## 目录结构

```
appdata_analyzer/     产品源码
  main.py             入口（含命令行解析）
  fsutil.py           文件系统底层（长路径、重解析点、磁盘占用）
  model.py            数据模型 + 离线统计（不依赖 Qt）
  scanner.py          扫描引擎（后台线程）
  treemodel.py        主树模型 / 委托 / 视图
  barchart.py         右侧 Top N 条形图（自绘）
  panels.py           概览、面包屑、底部标签页
  mainwindow.py       主窗口
  theme.py            深浅色配色
  exporter.py         CSV 导出
  docs/               截图
handoff/              验证脚本
HANDOFF.md            详细的开发交接文档（架构、语义、坑、验证记录）
```

## 已知限制

- 统计的是**逻辑大小**（`st_size`），不是磁盘占用；可勾选"按磁盘占用统计"改用 `GetCompressedFileSizeW`（实验性）
- 目录链接（符号链接 / 联接点）一律不跟随，按 0 计，避免循环和重复统计
- 硬链接去重默认只对 ≥ 1 MB 的文件生效（阈值可调）
- 无法访问的目录/文件会跳过并记录在"扫描日志"里
- 未打包时需自己装 Python + PySide6
- 只在 Windows 10 22H2 / Python 3.13 / PySide6 6.12.1 上实测过

详见 [HANDOFF.md](HANDOFF.md) 第 6 节。
