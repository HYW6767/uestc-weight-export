# uestc-weight-export

[![Release](https://img.shields.io/github/v/release/HYW6767/uestc-weight-export?label=Release)](https://github.com/HYW6767/uestc-weight-export/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows)](https://github.com/HYW6767/uestc-weight-export/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/github/license/HYW6767/uestc-weight-export)](LICENSE)

电子科技大学（UESTC）教务系统（`eams.uestc.edu.cn`）**选课情况与已投权重快照导出工具**。

一键将当前各开放轮次（A / B / C 平台）的客观选课状态、实时人数/容量、报录比与已投权重导出为 Excel（`.xlsx`）或 CSV（`.csv`），并在最后一列预留 **`最后是否选中`**（带 `是 / 否` 下拉框与自动统计公式），方便选课结束后统计各权重区间的中签情况。

> 本工具仅导出你账号下的客观数据并生成事后统计模板：**不自动选课/退课/改权重，不包含任何权重预测或建议投权功能**。

---

## 下载即用（Windows 独立版）

无需安装 Python 环境，直接下载单文件 `.exe` 即可运行：

1. 前往 [Releases 最新版本](https://github.com/HYW6767/uestc-weight-export/releases/latest) 下载 **`uestc-weight-export-v1.0.0.exe`**（约 19.5 MB）。
2. **先关闭其他浏览器里已打开的教务选课页面**（防止同一学号重复登录互踢）。
3. 双击运行 `uestc-weight-export-v1.0.0.exe`，确认数据来源为「打开浏览器登录教务系统」，点击 **「开始抓取并导出」**。
4. 在自动弹出的系统默认浏览器窗口中完成统一身份认证登录，工具会自动抓取全部开放轮次、去重并生成 Excel 表格（默认保存在 `.exe` 同级目录的 `exports/` 文件夹中）。

> 无网络或非选课时间也可以选择「演示数据（离线体验）」先查看导出表格效果。

---

## 功能特点

- **独立原生窗口（GUI）**：基于 `tkinter`，无命令行黑框，支持双击即用与实时日志/预览。
- **自动调用系统默认浏览器**：通过 Windows `AssocQueryStringW` 读取系统默认 `https/http` 浏览器（兼容 Win10 与 Win11 `UserChoiceLatest`）；若默认浏览器不支持 CDP 调试端口（如 Firefox），则自动回退到已安装的 Edge / Chrome。
- **跨电脑兼容优化**：
  - 访问本机调试端口（`127.0.0.1`）时自动绕过系统代理/环境变量代理，避免 Clash / v2ray 等代理软件导致检测不到登录。
  - 使用纯英文独立浏览器配置目录，避免中文用户名或路径引发的启动异常，并在启动器交接退出时自动判定真实 CDP 状态或用临时目录重试。
- **A / B / C 平台智能归属与去重**：按课程类别、名称关键词与课程序号/课程代码前缀识别真实所属平台，跨轮次按 `lesson.id` 去重，保留最完整的已选状态、已投权重与人数数据。
- **开箱即用的统计模板**：导出的 Excel 工作簿内置 `是 / 否` 下拉验证与自动汇总公式。

---

## 导出的 Excel 工作簿结构

默认导出的 `.xlsx` 文件包含 **3 个工作表**：

| 工作表 | 内容说明 |
| :--- | :--- |
| `已选与投权明细` | 当前已选课程与已投权重，最后一列（T 列）为留空的 **`最后是否选中`**（带 `是 / 否` 下拉框） |
| `全部课程快照` | 当前全部开放轮次的课程人数、余量与报录比，最后一列同样预留 **`最后是否选中`** |
| `平台权重与统计汇总` | A / B / C 平台已选门数、已投权重合计、系统剩余权重校验；以及填入 `是 / 否` 后自动更新的中签统计 |

**自动统计指标**（在 `已选与投权明细` 第 T 列填写 `是` 或 `否` 后自动计算）：
- 已选课程总数、已填写结果数
- 最终选中数、最终未中数、整体中签率
- 选中课程平均权重、未中课程平均权重
- 最终选中总学分

### 导出字段一览（共 20 列）

| 列 | 字段名 | 说明 |
| :--- | :--- | :--- |
| A | `导出时间` | 快照抓取时间（`YYYY-MM-DD HH:MM:SS`） |
| B | `平台` | `A平台` / `B平台` / `C平台` |
| C | `选课轮次` | 教务系统原始轮次名称 |
| D | `课程序号` | 如 `A0100920.07` |
| E | `课程代码` | 如 `A0100920` |
| F | `课程名称` | 课程名称 |
| G | `课程性质` | `必修` / `选修` |
| H | `课程类别` | 教务系统课程类别 |
| I | `学分` | 数值型学分 |
| J | `教师` | 授课教师（已去除 HTML 标签） |
| K | `校区` | 清水河校区 / 沙河校区等 |
| L | `上课时间与地点` | 合并去重后的排课时间与教室 |
| M | `当前已选人数` | 抓取时的实时选课人数（`sc`） |
| N | `容量上限` | 课程人数上限（`lc`） |
| O | `余量/超员` | `lc - sc`（负数表示超员人数） |
| P | `报录比` | `sc / lc`（保留两位小数） |
| Q | `当前状态` | `已选` / `未选` |
| R | `已投权重` | 当前你为该课程投入的权重分 |
| S | `备注` | 教务课程备注 |
| T | **`最后是否选中`** | **留空列（`是 / 否` 下拉框），供出结果后填写统计** |

---

## 源码运行

环境要求：Python 3.10+（推荐 Windows）。

```bash
git clone https://github.com/HYW6767/uestc-weight-export.git
cd uestc-weight-export
pip install -r requirements.txt
```

### 启动独立窗口 GUI

```bash
python export_elect_gui.py
```

### 命令行模式（可选）

```bash
# 打开系统默认浏览器登录并导出全部开放轮次为 Excel
python export_elect_snapshot.py --source browser

# 导出为 CSV（UTF-8 BOM，Excel 可直接打开，仅含已选课程）
python export_elect_snapshot.py --source browser --format csv --only-elected

# 使用演示数据测试导出
python export_elect_snapshot.py --source demo
```

### 运行单元测试

```bash
python -m unittest discover -s tests -v
```

---

## 自行打包 `.exe`（Windows）

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name "选课快照导出工具" `
  --exclude-module numpy --exclude-module pandas --exclude-module scipy `
  --exclude-module matplotlib --exclude-module PIL --exclude-module PyQt5 `
  --exclude-module PySide6 --exclude-module IPython --exclude-module jupyter `
  --exclude-module pytest `
  --hidden-import=websocket --hidden-import=openpyxl `
  --hidden-import=json5 --hidden-import=bs4 export_elect_gui.py
```

打包完成后，可执行文件位于 `dist/选课快照导出工具.exe`。

---

## 常见问题（FAQ）

<details>
<summary><b>1. 双击 .exe 时 Windows 提示「已保护你的电脑 / 未知发布者」？</b></summary>

由于个人开源打包的 `.exe` 未购买商业代码签名证书，SmartScreen 可能会弹出提示。点击「更多信息」→「仍要运行」即可；如不放心，也可以直接通过源码运行或自行按上方命令打包。
</details>

<details>
<summary><b>2. 为什么登录后教务页面提示「重复登录 / 已将之前的登录踢出」或抓取失败？</b></summary>

电子科大教务系统同一学号同时只允许一个在线会话。使用本工具前，请先关闭其他浏览器标签页中的教务选课页面，仅在工具弹出的浏览器窗口里完成登录即可。
</details>

<details>
<summary><b>3. 电脑开了 Clash / v2ray 等代理软件会导致登录检测失败吗？</b></summary>

从 `v1.0.0` Release 起，程序访问本地浏览器调试端口（`127.0.0.1`）已强制绕过 HTTP/系统代理，通常无需关闭代理软件。如果弹出的浏览器本身打不开 `eams.uestc.edu.cn`，请确认校外网络已连接校园网 VPN。
</details>

<details>
<summary><b>4. 默认浏览器是 Firefox 或其他非 Chromium 浏览器怎么办？</b></summary>

本工具通过 Chromium DevTools Protocol 读取当前登录页数据。若检测到系统默认浏览器不支持 CDP，程序会自动回退到已安装的 Edge 或 Chrome。
</details>

<details>
<summary><b>5. 导出的 Excel 如何做中签率统计？</b></summary>

选课结果公布后，打开导出的 `.xlsx` 文件，切换到 **`已选与投权明细`** 工作表，在最后一列（T 列 **`最后是否选中`**）的下拉框中逐行选择「是」或「否」。切换回 **`平台权重与统计汇总`** 工作表，即可看到自动计算的中签率、选中/未中平均权重及总学分。
</details>

---

## License

本项目采用 [MIT License](LICENSE) 开源。
