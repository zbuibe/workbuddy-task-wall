---
name: workbuddy-task-wall
description: 把 WorkBuddy 当前并行运行的多个任务显示成一块"监控电视墙"网页——左侧近期会话栏，右侧按活动任务数自适应铺满宫格，点击/悬停放大，一键跳回对应对话继续聊。支持多机整合（每台 PC 跑 reporter 上报、中央墙合并展示）和 Strata 本地大模型监控（指标内嵌 + 监控台内嵌）。当用户提到"任务监控墙""监控墙""多任务看板""一眼看所有任务进度""并行任务状态""多机监控"或希望不用在侧栏逐个点开查看任务时使用。纯只读，不修改 WorkBuddy 任何文件。
agent_created: true
---

# WorkBuddy 任务监控墙

把 WorkBuddy 的并行任务变成一块可放大、可跳转的本地监控墙网页。这是一个**只读外挂**：只读取 WorkBuddy 落盘的状态快照和对话记录，不写入、不修改客户端任何文件。

支持三种数据源：
1. **本机 WorkBuddy**（必选）：读取本地落盘的任务状态和对话。
2. **多机整合**（可选）：每台远端 PC 跑 reporter.py 上报，中央墙合并展示所有机器的任务。
3. **Strata 本地大模型**（可选）：从 Strata 引擎的监控端点拉取 GPU/CPU/内存/解码速度等指标。

## 数据源

脚本从 WorkBuddy 数据目录（默认 `~/.workbuddy`）读取两类文件：

- `<wb-home>/<userId>/sidebar-list-snapshot.json`：任务标题、状态（working/pending）、工作目录，约每 2 分钟落盘一次。
- `<wb-home>/projects/**/<conversationId>.jsonl`：对话与工具调用，明文结构化、实时追加。`conversationId` 与侧栏任务 id 一致，用于取每个任务的最新进展。

数据目录解析优先级：命令行 `--wb-home` > 环境变量 `WORKBUDDY_HOME` > 默认 `~/.workbuddy`。

## 标准使用流程

### 第一步：自检（首次安装或排查时必做）

```bash
python scripts/task_wall.py --check
```

确认三项就绪：projects 目录存在、找到快照文件、找到 jsonl 索引。若自检失败，多半是 WorkBuddy 数据目录不在默认位置——用 `--wb-home <路径>` 指定后重试。详细排障见 `references/data-sources.md`。

### 第二步：后台启动（中央墙）

```bash
python scripts/start.py
```

`start.py` 会动态发现 Python 解释器（Windows 优先用无窗口的 `pythonw.exe`）、自动检测端口避免重复启动、后台常驻（关闭终端不影响）。常用参数：

- `--host 0.0.0.0`：允许局域网访问（默认仅本机 `127.0.0.1`）。
- `--port 9000`：端口被占用时更换（默认 8765）。
- `--wb-home <路径>`：指定 WorkBuddy 数据目录。
- `--strata-url <url>`：Strata 监控端点（如 `http://192.168.1.100:18500`）。
- `--strata-key <key>`：Strata API key（用于访问 `/metrics` 等需鉴权的端点）。
- `--machine-label <label>`：本机在墙上的标识（默认取主机名）。
- `--stop` / `--status`：停止 / 查看服务。

也可直接前台运行 `python scripts/task_wall.py`（调试用，Ctrl+C 退出）。

### 第三步：访问

浏览器打开 `http://127.0.0.1:8765`。用 `--host 0.0.0.0` 启动时，同局域网手机访问 `http://<本机局域网IP>:8765`（启动器会打印具体地址）。

### 第四步（可选）：多机整合

每台远端 PC 跑一个 reporter，把任务摘要 POST 到中央墙：

1. 在远端 PC 上下载 reporter：
   ```bash
   curl http://<中央墙IP>:8765/reporter.py -o reporter.py
   ```
   或用浏览器打开该 URL 另存为。

2. 在远端 PC 上运行（后台常驻）：
   ```bash
   python reporter.py --hub http://<中央墙IP>:8765 --label <机器标识>
   ```
   - `--hub`：中央墙地址（必填）。
   - `--label`：该机器在墙上的标识（如 `4090`、`laptop`），默认取主机名。
   - `--wb-home`：指定 WorkBuddy 数据目录（可选，默认 `~/.workbuddy`）。
   - `--interval`：上报间隔秒（默认 2）。

3. Windows 后台常驻：用计划任务或开机 Run 键指向 `pythonw.exe reporter.py --hub ... --label ...`（`pythonw` 无控制台窗口）。

4. 中央墙自动合并所有在线机器的任务，顶栏显示"多机 4090✓(2)"等在线状态，侧栏按最近时间混排所有机器的会话（远端条目带机器标签）。

**注意**：远端 PC 必须能访问中央墙的 8765 端口（检查防火墙）。

### 第五步（可选）：Strata 本地大模型监控

若局域网内有 Strata 引擎在跑（默认端口 18500），中央墙可拉取其监控指标：

1. 确认 Strata 监控端点可访问：
   ```bash
   curl http://<Strata机器IP>:18500/health
   ```
   应返回 `{"status":"ok"}`。

2. 启动中央墙时指定 Strata 配置：
   ```bash
   python scripts/start.py --strata-url http://<Strata机器IP>:18500 --strata-key <api-key>
   ```
   或用环境变量 `STRATA_MONITOR_URL` / `STRATA_MONITOR_KEY`。

3. 墙顶会出现蓝色 Strata 卡片，显示 GPU 利用率、显存、温度、功耗、解码速度、CPU、内存等核心指标（8 格指标行），点击放大可查看完整事件流。

**注意**：Strata 的 `/metrics` 端点需要 Bearer key 鉴权；key 不要硬编码在代码里，用 `--strata-key` 或环境变量传入。

## 交互说明

- **宫格自适应**：按活动任务数铺满——1 全屏 / 2 对半 / 3 左大右二 / 4 田字 / 5-6 主格跨行 / 7+ 通用网格末格补齐，无空白无重叠。
- **放大**：点击任一卡片锁定放大；活动任务数 ≥4 时，鼠标悬停也会放大。
- **关闭**：放大层上右键、点"关闭"、或把鼠标移到左侧会话栏，均可退出放大。
- **跳回对话**：放大层里的"在 WorkBuddy 中打开 ↗"用 `workbuddy://chat/<conversationId>` 唤起客户端并定位到该对话（依赖客户端注册的 URL 协议）。远端机器的会话无法跳转（显示提示）。
- **刷新**：前端 500ms 轮询，服务端 1 秒 TTL 缓存兜底，实际读盘 ≤1 次/秒；只读文件尾部，CPU 占用极低。
- **多机状态**：顶栏显示"多机 4090✓(2) laptop✗"等在线状态；侧栏远端条目带蓝色机器标签。

## 边界与兼容性

- 这是"监控墙"而非把多宫格嵌入 WorkBuddy 对话区：显示的是任务状态和对话摘要，要接着聊需走跳转链接。
- 数据源依赖 WorkBuddy 的落盘格式；客户端大版本升级后若字段变化，需按 `references/data-sources.md` 重新核对字段。自检会提示解析情况。
- 多机整合依赖 reporter 脚本与中央墙的 `/api/report` 端点；reporter 版本过旧可能导致时间戳格式不兼容（新版会带 `lastActivityMs` 字段）。
- Strata 监控依赖其内置的 `/metrics` 端点（Strata 引擎 18500 端口）；若 Strata 版本不支持该端点，卡片会显示"暂无数据"。

## 文件结构

- `scripts/task_wall.py`：采集 + HTTP 服务 + 内嵌前端页面（零第三方依赖）。支持多机合并、Strata 监控、机器标签。
- `scripts/start.py`：跨平台后台启动器（动态发现解释器、防重复、可停止）。
- `scripts/reporter.py`：远端 PC 上报器（零依赖，自包含）。把本机 WorkBuddy 任务摘要 POST 到中央墙。
- `scripts/reporter.ps1`：PowerShell 版上报器（Windows 自带，无需 Python）。
- `references/data-sources.md`：数据源字段说明、自检项、常见故障排查。

## 开机自启（Windows）

若希望开机自动启动监控墙（中央墙或 reporter），用任务计划程序：

1. 打开"任务计划程序"（`taskschd.msc`）。
2. 创建任务：
   - 触发器：登录时（或开机时）。
   - 操作：启动程序，填 `pythonw.exe` 的完整路径（如 `C:\Users\<用户名>\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe`）。
   - 添加参数：`<skill路径>/scripts/task_wall.py --host 0.0.0.0`（中央墙）或 `reporter.py --hub http://<中央墙IP>:8765 --label <标识>`（远端）。
3. 条件：取消"只有在计算机使用交流电源时才启动此任务"。
4. 设置：取消"如果任务运行时间超过 3 天，停止任务"。

`pythonw.exe` 无控制台窗口，适合后台常驻。