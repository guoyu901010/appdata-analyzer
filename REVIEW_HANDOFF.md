# 交接：审核 2026-12-05 下午的小修（AppData 空间分析器）

背景在 `HANDOFF.md`，先读第 0 节末尾的改动清单、第 5 节、第 6 节；踩坑记录在第 7 节。
工作区是 `C:\Users\guoyu\.zcode\workspace\af1b412d-d520-45bc-bdee-68a91ab3d45e`，**不是 git 仓库**，所以下面的“审核范围”用改动前的备份目录当基线。

## 目标
对“AppData 空间分析器”（Python + PySide6 的只读空间分析工具）做一批用户已同意的小修：修复运行中切换深 / 浅色后“开始扫描”按钮文字看不清；把主树的 Top N 半数规则和表头排序方向统一到右侧条形图和“文件类型”“大文件”两个标签页；顺带修掉切换配色时“文件类型”页整表被着色的问题，并把验证脚本补强。

## 验收标准
- 深浅色：运行中从浅色切到深色（或反过来）之后，工具栏 6 个按钮的文字色都等于应用调色板里的文字色；窗口创建之前就是深色时同样正确。
- Top N：主树高亮的行、条形图橙色的条、“文件类型”页带底色的行，是按同一条规则算出来的——项数都是 `min(N, max(1, (同级项目数 + 1) // 2))`，且都是同级里按大小最大的那几项。
- 条形图仍然列出最大的前 N 项（信息不减少）；不属于 Top N 的条是蓝色；“其余 N 项”汇总行照旧。
- 标签页表头：“文件类型”“大文件”第一次点文字类的列是升序，点其它列是降序；再点一次反过来；默认仍按大小从大到小。
- 任何操作之后（包括换一个目录、改筛选条件之后），表头的排序指示和实际行序一致。
- 切换配色时“文件类型”页只有 Top N 行带底色。
- 没有回归：扫描、下钻、面包屑、导出 CSV、双击 / 右键定位、取消扫描等原有功能的行为不变。
- 新增的检查必须有效：放到改动前的旧代码上跑，应当恰好有 7 项失败。
- 代码：中文注释，和周围代码风格一致，不引入新依赖；`HANDOFF.md` 的描述和代码一致。

## 审核范围
模板里的 `git diff main...<分支名>` 在这里用不了（没有分支）。基线是改动前的完整副本 `_backup_2026-12-05_before-fixes/`，在工作区根目录执行：

```
git -c core.autocrlf=false diff --no-index --stat _backup_2026-12-05_before-fixes/appdata_analyzer appdata_analyzer
git -c core.autocrlf=false diff --no-index _backup_2026-12-05_before-fixes/appdata_analyzer appdata_analyzer
git -c core.autocrlf=false diff --no-index _backup_2026-12-05_before-fixes/handoff handoff
git -c core.autocrlf=false diff --no-index _backup_2026-12-05_before-fixes/HANDOFF.md HANDOFF.md
```

`--no-index` 在仓库外可用，有差异时退出码是 1。跑过验证脚本之后会多出 `appdata_analyzer/__pycache__`，看 diff 之前先删掉它。

改动的文件，以及各自改了什么：
- `appdata_analyzer/model.py`：新增纯函数 `top_limit(count, top_n)`。
- `appdata_analyzer/treemodel.py`：`TreeModel.is_top` 改为调用 `top_limit`。
- `appdata_analyzer/theme.py`：`Theme.chart_color` 的签名从 `(rank, top_n)` 改成 `(top, rank, top_n)`。
- `appdata_analyzer/barchart.py`：`BarChart._items` 的条目从 4 项变成 5 项，最后一位是“是否 Top N”；`paintEvent` 相应调整。
- `appdata_analyzer/mainwindow.py`：新增 `_PRIMARY_BTN_CSS`；`MainWindow.retheme` 重新套用“开始扫描”的样式表；`_render_chart` 给每个条目带上 `TreeModel.is_top` 的结果。
- `appdata_analyzer/panels.py`：新增 `ROLE_HIGHLIGHT`、`wire_header_sort`、`_on_header_sort`、`resort`。`ExtTab` 和 `FilesTab` 不再开 `setSortingEnabled(True)`，改为在 `ExtTab.show_analysis`、`FilesTab._refill` 填完数据后调用 `resort`；`ExtTab.retheme` 改用 `ROLE_HIGHLIGHT` 判断高亮行。
- `handoff/verify_scan.py`、`handoff/verify_gui.py`：验证脚本，不属于产品。`verify_gui.py` 新增 11 项检查，`verify_scan.py` 的取消测试加强。
- `HANDOFF.md`：文档。

没有改动、也不应该出现在 diff 里的：`scanner.py`、`exporter.py`、`fsutil.py`、`main.py`、`handoff/verify_entry.py`。
已经登记、有意保留的问题在 `HANDOFF.md` 第 6 节，报告之前可以先对照。

## 硬约束
- 只读：产品代码里不能有任何删除文件、修改文件、写注册表、改系统设置的调用。
- 封存协议：界面线程只能在收到 `on_node_ready` 之后读节点；后台线程不碰控件，只 emit 信号。
- 大小语义：`DirNode.size` 严格等于直接子项之和；统计的是逻辑大小。名次 `rank` 永远按大小算，和当前按哪一列排序无关。
- 不新增依赖（`requirements.txt` 只有 `PySide6>=6.5`）；要兼容 Python 3.10+ 和 PySide6 6.5+，但只在 Python 3.13.14 / PySide6 6.12.1 上测过。
- 扫描热路径不能动：`scanner.py`、`fsutil.py`，以及 `model.py` 里遍历和统计的函数。线程模型不变。
- 设置仍然写 INI、不写注册表；三种 CSV 的列和编码（`utf-8-sig`）不变；快捷键、右键菜单、双击行为不变。
- 性能：改 Top N、切换选中项、改标签页筛选时不能有看得出的卡顿（“大文件”最多 1000 行，“文件类型”页的行数等于扩展名种数）。
- 本轮改了两个内部接口：`Theme.chart_color` 的签名、`BarChart._items` 条目的长度。请核对调用点是否都跟着改了。
- 不要删除 `_backup_2026-12-05_before-fixes/`。

## 验证方法
在工作区根目录：

```
ruff check --no-cache --select F,E9,B --ignore E501,E722,B008,B905 appdata_analyzer handoff
python handoff/verify_scan.py
python handoff/verify_gui.py
python handoff/verify_entry.py
```

预期：ruff 输出 `All checks passed!`；三个脚本分别有 18、47、10 项 `ok`，`0 项失败`，退出码都是 0。

- `verify_gui.py` 约 20 秒，会显示一个真实窗口；`verify_entry.py` 会短暂显示窗口并闪现一个系统提示框。如果你的环境不允许在桌面上弹窗口，就不要跑这两个，并在报告里说明哪些验证没有跑。
- 三个脚本都不改系统：夹具、设置文件、导出的 CSV 都在 `%TEMP%` 下并在结束时删除，只留两张截图。跑完会留下 `appdata_analyzer/__pycache__`，审核结束前删掉。
- “新增的检查是否有效”的做法见 `HANDOFF.md` 第 4 节末尾。
- 想自己验证某个现象、又不想弹窗口，可以用不显示窗口的探针，做法见 `HANDOFF.md` 第 7 节“测试技巧”。

## 输出要求
只报告问题，不修改代码。
每条写明：严重程度、文件和行号、触发条件。
没发现问题就直说，不要凑数。
