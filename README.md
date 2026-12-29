# ly-OA 收料单日报工具

把纸质收料单照片自动识别成结构化数据，并生成每日 Excel 日报与月度汇总表。

面向工厂/车间的固废填埋收料场景：每天拍摄或收到大量收料单照片后，程序批量 OCR 识别出
**装车日期、车牌、毛重、皮重、净重、编号**等字段，按车间生成日报，并支持按时间段生成汇总统计表。

纯本地运行，不上传图片、不依赖网络服务；提供桌面 GUI 与命令行两种用法。

```
收料单照片（按车间/日期分文件夹）
        │  图像预处理 → 多方向 OCR → 标签锚定 → 字段校验
        ▼
日报 Excel（继承模板样式，异常字段标黄，备注列带原图超链接）
        │  读取各车间日统计表
        ▼
月度 / 时间段汇总表（车数、总净重）
```

## 功能特性

- **批量 OCR 识别**：基于 RapidOCR（ONNX 运行时），纯本地推理；默认 8 线程并行，正向照片优先 0° 识别，仅在字段缺失或置信度不足时才尝试 90°/180°/270° 并择优合并
- **多车间版式**：通过 `workshops/<车间名>.json` 配置标签别名、边界与编号规则，互不干扰
- **日报 Excel**：继承参考模板样式，识别失败/低置信度字段标黄、重复行标红，备注列带原图超链接便于人工核对；写入采用备份 + 原子替换，避免覆盖人工补录内容
- **汇总统计**：按时间段汇总各车间车数与净重，输出整月或自定义区间的统计表
- **照片整理**：按画面内日报表格日期归档散放照片，并可「核对日期」自动归位错放照片；一图多日期时每个日期文件夹各放一份；全程后台执行、可取消、不删除不覆盖
- **桌面 GUI**：圆角卡片式界面，包含「仪表盘 / 照片整理 / 运行日志 / 配置」四页，含 KPI、趋势图、实时日志与 Windows 完成通知
- **定时任务**：支持每天自动跑前一天的日报（Windows `schtasks`），也提供 `scripts/install_task.bat` 与 `scripts/补跑.bat`
- **安全与稳定性**：单元格公式转义、本地路径白名单、图像分批释放、OCR 引擎缓存复用、车间专属 ROI 兜底与重量自洽校验、日志轮转与崩溃摘要脱敏（详见「安全与可靠性设计」）

## 目录结构

```
ly-oa/
├── run.py                      # 入口（也是 exe 打包入口）；无参数打开 GUI，带参数走 CLI
├── config.ini                  # 主配置（数据源、OCR 阈值、并发数等）
├── template.json               # 字段 ROI 模板（标签锚定的兜底）
├── ly-oa.spec                  # PyInstaller 打包配置
├── pyproject.toml              # 依赖清单
├── 使用说明.txt                 # 面向车间操作人员的详细使用说明
├── CHANGELOG.md                # 版本变更记录
├── src/
│   ├── gui.py                  # 桌面界面（tkinter）
│   ├── gui_helpers.py          # GUI 纯逻辑辅助（内容哈希、有界 LRU、日志解析）
│   ├── main.py                 # 主流程：照片 → 分批识别 → 日报
│   ├── ocr.py                  # RapidOCR 封装与引擎缓存
│   ├── locate.py               # 标签锚定的字段定位
│   ├── validate.py             # 字段解析、合理性校验与降标黄
│   ├── preprocess.py           # 尺寸归一、去倾斜、对比度增强
│   ├── image_io.py             # 图像读取
│   ├── excel_io.py             # 日报 Excel 读写、重复行检测、原子写
│   ├── summarize.py            # 月度/区间汇总表生成
│   ├── template.py             # 模板配置加载
│   ├── config.py               # 配置读取、参数范围校验、exe 资源释放
│   ├── safe_io.py              # 公式转义、路径/计划任务白名单、原子文本写
│   ├── log.py                  # 运行日志（轮转）与崩溃摘要
│   ├── notify.py               # Windows 通知
│   └── workshop.py             # 车间版式配置加载
├── workshops/                  # 各车间版式配置（标签别名、边界等）
├── 参考模板/                    # 日报模板与汇总表模板
├── scripts/
│   ├── build_exe.bat           # Windows 侧一键打包 exe
│   ├── install_task.bat        # 注册每天 08:30 定时任务
│   ├── 补跑.bat                # 手动补跑指定日期
│   ├── debug_rois.py           # ROI 调试辅助
│   └── gen_icons.py            # GUI 图标生成脚本
├── src/assets/icons/           # GUI 界面图标
└── tests/                      # unittest 单元测试（71 个用例）
```

## 环境要求

- Windows 10/11（GUI、通知、定时任务与 `os.startfile` 依赖 Windows；OCR 核心为纯 Python）
- Python 3.11+（`pyproject.toml` 要求 `>=3.11`）

核心依赖见 `pyproject.toml`：

```text
numpy, onnxruntime, opencv-python-headless, openpyxl,
pillow, rapidocr-onnxruntime, winotify
```

## 快速开始

### 方式一：源码运行

```powershell
# 安装依赖
pip install -e .

# 打开图形界面
python run.py

# 命令行：跑指定日期（扫描 config.ini 中所有数据源）
python run.py --day 2026-11-02

# 命令行：跑昨天
python run.py --auto

# 命令行：单目录调试
python run.py --input "示例车间A\2026年11月2日" --date 2026-11-02
```

### 方式二：exe 部署（推荐给车间使用）

```powershell
# 需要 PyInstaller（也可用 scripts/build_exe.bat，基于 uv）
pip install pyinstaller
python -m PyInstaller ly-oa.spec
```

产出 `dist/ly-oa.exe`。部署时只需复制这一个文件到目标目录（如 `D:\ly-OA\`），
首次运行会自动释放 `config.ini`、`template.json`、`使用说明.txt`、`参考模板/`、`workshops/`。
在 GUI 的「配置」页设置数据源根目录并保存即可。

打包脚本 `scripts/build_exe.bat` 会检查运行中的 exe 锁文件、使用 `--noconfirm --clean`
并关闭 UPX 压缩（降低安全软件误报、保证构建可复现），且将 ONNX 模型一并打入 exe。

## 数据与输出约定

每个车间一个数据源根目录，下面按日期分文件夹存放照片：

```
示例车间A/                          ← 数据源根目录（一个车间）
└── 2026年11月2日/                  ← 文件夹名须含日期，如 XXXX年X月X日 / YYYY-MM-DD
    ├── IMG_0001.jpg                ← 收料单照片
    └── 固废填埋日统计表1102.xlsx   ← 生成的日报（同目录）
```

- 日报文件名中的 `1102` 对应 11 月 2 日；标题中的车间名取自数据源目录名
- 识别失败也会写一行空记录并附原图超链接，不会丢图；**源图片不会被移动或删除**
- 重复写入日报时，旧文件备份为 `<日报名>.bak.xlsx`（扫描汇总时会自动跳过备份）
- 汇总表文件名：整月为「稀土冶炼厂石膏X月统计（总）.xlsx」，区间为「…X月X日-X月X日统计.xlsx」

## 配置说明

`config.ini`：

```ini
[paths]
reference_xlsx = ./参考模板/固废填埋日统计表0809.xlsx
template = ./template.json
log_dir = ./logs
input_roots = ./示例车间A, ./示例车间B

[ocr]
confidence_threshold = 0.85
workers = 8

[driver]
default_driver_name =

[gui]
auto_open_excel = true
```

| 配置项 | 说明 |
|---|---|
| `input_roots` | 数据源根目录列表（逗号分隔），每个目录对应一个车间；也是自动打开日报与汇总统计的输入范围 |
| `reference_xlsx` / `template` | 日报参考模板与字段 ROI 模板路径 |
| `confidence_threshold` | 置信度阈值，范围 `[0, 1]`，默认 `0.85`；低于阈值标黄提醒人工核对 |
| `workers` | 并行 OCR 线程数，范围 `1~32`，默认 `8`；机器较慢可调至 `2` |
| `default_driver_name` | 司机姓名默认值；为空则与原模板一致留空 |
| `auto_open_excel` | 识别完成后是否自动打开本次新生成的日报；仅允许打开位于 `input_roots` 内的 `.xlsx` |

各车间的小票版式（标签别名、边界、日期来源等）在 `workshops/<车间名>.json` 中配置；
新增车间时参照 `workshops/示例车间A.json` 或 `workshops/示例车间B.json` 添加，并把目录加入 `input_roots`。

## 命令行参数

| 参数 | 说明 |
|---|---|
| （无参数） / `--gui` | 打开图形界面 |
| `--day YYYY-MM-DD` | 跑指定日期，扫描所有数据源 |
| `--auto` | 跑昨天（定时任务用） |
| `--input <目录> [--date YYYY-MM-DD]` | 单目录调试；日期优先取 `--date`，否则从目录名解析 |
| `--no-notify` | 不发送 Windows 完成通知 |
| `--help` / `-h` | 显示帮助（打包后的 windowed exe 使用弹窗展示） |

## 定时任务

- GUI「配置」页可勾选「启用定时任务」并设置时间（默认 `08:30`），任务名为「收料单日报」，每天自动执行 `--auto` 跑前一天日报；覆盖已有任务前会确认
- 也可在 exe 同目录双击 `scripts/install_task.bat` 注册；若定时时刻电脑关机不会补跑，用 `scripts/补跑.bat` 手动补
- 任务目标限定为应用目录下的 `ly-oa.exe` / `run.py`，并拒绝 `%`、`&`、`"` 等 cmd 元字符，避免参数注入

## 安全与可靠性设计

- **Excel 注入防护**：来自 OCR 文本或文件名的单元格内容统一转义 `=` / `+` / `-` / `@` 等公式起始字符，并剔除 XML 非法字符；备注列超链接校验为本机真实文件且位于 `input_roots` 内，拒绝 UNC 路径
- **原子写入**：日报、汇总表与 `config.ini` 均采用「临时文件 → 写入 → `os.replace`」，旧日报自动备份为 `.bak.xlsx`；失败时清理临时文件并保留原文件
- **内存控制**：预处理图像按 24 张/批流式处理并释放；图像放大倍数 ≤3、最长边 ≤4096，防止极端小图导致内存暴涨
- **OCR 引擎管理**：引擎缓存加双检锁 + LRU≤2 并在启动时预热，避免多线程竞态创建多个 ONNX 会话
- **GUI 性能**：日志解析与日报行数统计按文件签名缓存并后台化；缩略图仅渲染可视页、后台降采样解码；缩略图/日期识别缓存均为有界 LRU
- **并发互斥**：识别与汇总共用原子运行槽位，避免并发写同一状态与日报文件
- **日志治理**：运行日志 5MB×3 轮转；`errors.log` 限制行数、脱敏绝对路径并轮转，避免长期运行膨胀与路径信息泄露

## 开发与测试

```powershell
# 语法检查
python -m compileall -q run.py src scripts tests

# 运行全部单元测试（71 个用例，覆盖安全转义、原子写、分批释放、
# 重复检测等价性、配置校验、日志轮转与 GUI 纯逻辑辅助）
python -m unittest discover -s tests -v
```

> 说明：部分环境未安装 `tkinter`，GUI 相关改动通过语法编译与抽取到 `src/gui_helpers.py` 的纯逻辑单测验证。

## 相关文档

- [使用说明.txt](https://github.com/LVSAMA1123/ly-oa/blob/main/%E4%BD%BF%E7%94%A8%E8%AF%B4%E6%98%8E.txt)：面向车间操作人员的分步使用说明与常见问题
- [CHANGELOG.md](https://github.com/LVSAMA1123/ly-oa/blob/main/CHANGELOG.md)：功能变更与版本历史
