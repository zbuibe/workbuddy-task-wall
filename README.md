# WorkBuddy 任务监控墙

把 WorkBuddy 的并行任务变成一块**可放大、可跳转的本地监控墙网页**——像保安室电视墙一样，一眼看清所有任务在干什么。

这是一个**只读外挂**：只读取 WorkBuddy 落盘的状态快照和对话记录，**不写入、不修改客户端任何文件**。

![监控墙截图](docs/screenshot.png)

多机整合 + Strata 监控完整视图：

![多机监控墙全览](docs/wall-full.jpg)

## 特性

- **只读安全**：纯读取 WorkBuddy 落盘文件，零修改、零侵入
- **零依赖**：纯 Python 标准库，不用装任何第三方包
- **自适应宫格**：按活动任务数自动铺满（1 全屏 / 2 对半 / 3 左大右二 / 4 田字 / 5+ 通用网格）
- **点击放大**：点卡片锁定放大，右键/移开关闭；一键跳回 WorkBuddy 对应对话
- **多机整合**：每台 PC 跑一个 reporter 上报，中央墙合并展示所有机器的任务
- **Strata 监控**（可选）：接入 Strata 本地大模型，GPU/显存/温度/解码速度等指标内嵌显示
- **开机自启**：计划任务 + `pythonw.exe` 无窗口后台常驻

## 快速开始

### 1. 环境要求

- Python 3.8+（Windows 建议用 `pythonw.exe` 无窗口版）
- WorkBuddy 客户端（提供数据源）

### 2. 启动监控墙

```bash
# 本机访问
python scripts/start.py

# 允许局域网访问（手机同 WiFi 可看）
python scripts/start.py --host 0.0.0.0
```

浏览器打开 `http://127.0.0.1:8765`。

### 3. 多机整合（可选）

每台远端 PC 跑一个 reporter，把任务上报到中央墙：

```bash
# 在远端 PC 上
python reporter.py --hub http://<中央墙IP>:8765 --label 4090
```

中央墙自动合并所有在线机器的任务，侧栏按最近时间混排（远端条目带机器标签）。

### 4. Strata 监控（可选）

```bash
python scripts/start.py --strata-url http://<Strata机器IP>:18500 --strata-key <api-key>
```

墙顶出现蓝色 Strata 卡片，显示 GPU/显存/温度/功耗/解码速度等指标。

## 文件结构

```
workbuddy-task-wall/
├── SKILL.md              # Skill 说明（WorkBuddy 识别用）
├── README.md             # 本文件
├── scripts/
│   ├── task_wall.py      # 中央墙主程序（采集 + HTTP 服务 + 内嵌前端）
│   ├── start.py          # 跨平台后台启动器
│   ├── reporter.py       # 远端 PC 上报器（零依赖）
│   └── reporter.ps1      # PowerShell 版上报器（Windows 自带）
└── references/
    └── data-sources.md   # 数据源字段说明、排障指南
```

## 开机自启（Windows）

用任务计划程序让监控墙开机自动启动：

1. 打开"任务计划程序"（`taskschd.msc`）
2. 创建任务：
   - **触发器**：登录时
   - **操作**：启动程序，填 `pythonw.exe` 完整路径
   - **添加参数**：`<skill路径>/scripts/task_wall.py --host 0.0.0.0`
3. 条件：取消"只有在计算机使用交流电源时才启动此任务"
4. 设置：取消"如果任务运行时间超过 3 天，停止任务"

`pythonw.exe` 无控制台窗口，适合后台常驻。

## 排障

见 [references/data-sources.md](references/data-sources.md)。常见问题：

- 自检失败：数据目录不在默认位置，用 `--wb-home` 指定
- 多机不上报：检查防火墙、reporter 版本
- Strata 无数据：检查端点可访问性、API key

## 协议

MIT License（详见 LICENSE 文件）

## 贡献

欢迎 Issue 和 PR。如果是数据源字段变化（WorkBuddy 客户端升级），请按 `references/data-sources.md` 的说明适配后提交。