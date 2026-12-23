# uestc-weight-export

电子科技大学（UESTC）教务系统（`eams.uestc.edu.cn`）选课情况与已投权重快照导出工具。

将当前各轮次（A/B/C 平台）的**客观选课情况、实时人数/容量、报录比与已投权重**一键导出为 Excel（`.xlsx`）或 CSV（`.csv`），并在末尾预留 **`最后是否选中`** 列，方便选课结束后统计各权重区间的中签率。

> 本工具仅做客观数据导出与事后统计模板生成，**不包含任何权重预测或建议投权功能**。

## 功能特点

- **独立桌面窗口（GUI）**：基于 `tkinter` 原生界面，支持打包为无黑框单文件 `.exe`。
- **调用系统默认浏览器登录**：自动检测 Windows 默认 Chromium 内核浏览器（Edge / Chrome 等；若默认浏览器不支持 CDP 调试端口，则自动回退到 Edge/Chrome）。
- **绕过本地代理冲突**：访问本机浏览器调试端口（`127.0.0.1`）时自动禁用环境 HTTP 代理，并使用纯英文临时/独立配置目录，避免 Clash 等代理软件或中文路径导致连不上浏览器。
- **跨平台自动去重**：按课程真实归属（A/B/C 平台）合并并去重同一门课程，保留最完整的已选状态、已投权重与人数数据。
- **Excel 统计模板（3 个工作表）**：
  1. `已选与投权明细`：当前已选课程及已投权重，最后一列（T 列）为留空的 `最后是否选中`（自带 `是 / 否` 下拉框）。
  2. `全部课程快照`：全部开放课程的人数、余量与报录比，末尾同样预留 `最后是否选中`。
  3. `平台权重与统计汇总`：A/B/C 平台权重合计与剩余校验，以及填写 `最后是否选中` 后自动更新的中签统计公式（已选总数、已填结果数、最终选中/未中数、整体中签率、选中/未中平均权重、最终选中总学分）。
- **离线演示模式**：无网络或非选课时间可用演示数据体验导出流程。

## 导出字段（20 列）

`导出时间` · `平台` · `选课轮次` · `课程序号` · `课程代码` · `课程名称` · `课程性质` · `课程类别` · `学分` · `教师` · `校区` · `上课时间与地点` · `当前已选人数` · `容量上限` · `余量/超员` · `报录比` · `当前状态` · `已投权重` · `备注` · **`最后是否选中`**

## 快速开始

### 1. 安装依赖

需要 Python 3.10+（Windows 推荐）：

```bash
pip install -r requirements.txt
```

### 2. 启动独立窗口 GUI

```bash
python export_elect_gui.py
```

### 3. 命令行导出（可选）

```bash
# 打开系统默认浏览器登录并导出全部开放轮次为 Excel
python export_elect_snapshot.py --source browser

# 导出为 CSV（UTF-8 BOM，仅含已选课程）
python export_elect_snapshot.py --source browser --format csv --only-elected

# 使用演示数据测试
python export_elect_snapshot.py --source demo
```

## 打包为单文件 `.exe`（Windows）

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name "选课快照导出工具" ^
  --exclude-module numpy --exclude-module pandas --exclude-module scipy ^
  --exclude-module matplotlib --exclude-module PIL --exclude-module PyQt5 ^
  --exclude-module PySide6 --exclude-module IPython --exclude-module jupyter ^
  --exclude-module pytest ^
  --hidden-import=websocket --hidden-import=openpyxl ^
  --hidden-import=json5 --hidden-import=bs4 export_elect_gui.py
```

生成的程序位于 `dist/选课快照导出工具.exe`，导出的表格默认保存在 `.exe` 同级目录的 `exports/` 文件夹中。

## 使用注意

- 电子科大教务系统**同一学号仅允许一个在线会话**，点击「开始抓取并导出」前，请先关闭其他浏览器里已打开的选课页面，以免重复登录互踢。
- 校外访问受限时请先连接校园网 VPN，确保弹出的浏览器可以正常打开教务登录页。
- 本工具仅读取你自己的页面数据，**不会**自动选课、退课或修改权重。

## License

[MIT](LICENSE)
