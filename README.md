# ly-OA 收料单日报工具

把纸质收料单照片自动识别成结构化数据，并生成每日 Excel 日报与月度汇总表。

面向工厂/车间的收料单（固废填埋）场景：每天拍摄/收到大量收料单照片后，程序批量 OCR 识别出
**日期、车牌、毛重、皮重、净重**等字段，按车间生成日报，并支持按时间段生成汇总统计。

## 功能特性

- 批量 OCR 识别收料单照片（基于 RapidOCR / PaddleOCR 模型，纯本地运行，无需联网）
- 自动判断照片方向（0°/90°/180°/270°），正向照片秒级识别
- 按车间生成每日日报 Excel（继承模板样式，识别失败字段标黄、备注列带原图超链接）
- 识别完自动打开当天生成的日报表
- 按月/时间段生成汇总统计表（车数、总净重）
- 支持 Windows 定时任务，每天自动跑前一天的日报
- 桌面 GUI（圆角卡片式界面：仪表盘 / 照片整理 / 运行日志 / 配置）+ 命令行两种用法
- 照片整理：按画面内日报表格日期归档根目录散放照片（「按日期整理」），并可核对已归档日期文件夹、自动归位错放照片（「核对日期」）；一图多日期时每个日期文件夹各放一份
- 识别过程多图并行，默认 8 并发，速度较串行提升约 4.2 倍

## 目录结构

```
ly-oa/
├── run.py                  # 入口（打包 exe 用）；无参数打开 GUI，带参数走 CLI
├── src/
│   ├── main.py             # 主流程：照片 → 日报
│   ├── gui.py              # 桌面界面（tkinter）
│   ├── ocr.py              # RapidOCR 封装
│   ├── locate.py           # 标签锚定的字段提取
│   ├── validate.py         # 字段解析与校验
│   ├── preprocess.py       # 图像预处理（旋转校正、对比度增强）
│   ├── excel_io.py         # 日报 Excel 读写
│   ├── summarize.py        # 月度汇总表
│   ├── config.py           # 配置读取
│   ├── log.py              # 日志
│   ├── notify.py           # Windows 通知
│   └── ...
├── config.ini              # 主配置（数据源、阈值等）
├── template.json           # 字段 ROI 模板（label 锚定的兜底）
├── workshops/              # 各车间的版式配置（标签别名、边界等）
├── 参考模板/                # Excel 模板（日报模板 + 汇总模板）
├── scripts/                # 打包 / 安装定时任务等脚本
├── ly-oa.spec              # PyInstaller 打包配置
└── pyproject.toml          # 依赖清单
```

## 环境要求

- Windows 10/11
- Python 3.11+（本项目在 3.14 上开发测试）

依赖见 `pyproject.toml`，核心为：

```text
numpy, onnxruntime, opencv-python-headless, openpyxl,
pillow, rapidocr-onnxruntime, winotify
```

## 本地运行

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
python run.py --input "环保车间\2026年11月2日" --date 2026-11-02
```

## 打包成 exe

```powershell
# 需要 PyInstaller
pip install pyinstaller

# 用项目自带的 spec 打包（单文件、无控制台窗口）
python -m PyInstaller ly-oa.spec

# 产物在 dist/ly-oa.exe，部署时只需复制这一个文件
# 首次运行会自动释放 config.ini / template.json / 参考模板 / workshops
```

## 配置说明

`config.ini`：

```ini
[paths]
reference_xlsx = ./参考模板/固废填埋日统计表0809.xlsx
template = ./template.json
log_dir = ./logs
input_roots = ./环保车间, ./六车间

[ocr]
confidence_threshold = 0.85
workers = 8            # 并行 OCR 线程数（1-8），机器慢可调小

[driver]
default_driver_name = 

[gui]
auto_open_excel = true  # 识别完只打开本次新生成的日报
```

- `input_roots`：数据源根目录（每个车间一个），下面按 `2026年11月2日` / `2026.11.2` 等格式分天存放照片。
- `workers`：并行识别张数，默认 8（范围 1-8），核少可调到 2，核多保持 8。
- `auto_open_excel`：识别完成后只自动打开本次运行新生成的 Excel，不需要可设为 `false`。

各车间的小票版式（标签别名、边界、编号格式等）在 `workshops/<车间名>.json` 中配置，
新增车间时参照现有 json 添加即可。

## 命令行参数

| 参数 | 说明 |
|---|---|
| （无参数） | 打开图形界面 |
| `--day YYYY-MM-DD` | 跑指定日期，扫描所有数据源 |
| `--auto` | 跑昨天（定时任务用） |
| `--input <目录> [--date YYYY-MM-DD]` | 单目录调试 |
| `--no-notify` | 不发 Windows 完成通知 |

## 说明

- 识别结果中，低置信度 / 识别失败的字段会在 Excel 里标黄，并保留原图超链接便于人工核对。
- 源图片不会被移动或删除。
