# 数据源字段与排障参考

本文件供首次安装、跨版本适配、故障排查时查阅。

## WorkBuddy 数据目录定位

脚本按以下优先级解析数据目录（`--check` 输出会标明实际来源）：

1. 命令行参数 `--wb-home <路径>`
2. 环境变量 `WORKBUDDY_HOME`
3. 默认 `~/.workbuddy`（跨平台，`expanduser("~")`）

Windows 下通常是 `C:\Users\<用户名>\.workbuddy`，macOS/Linux 下是 `~/.workbuddy`。

## 快照文件：sidebar-list-snapshot.json

- 位置：`<wb-home>/<userId>/sidebar-list-snapshot.json`（userId 为一段 UUID 样式的目录名）。可能存在多个用户目录，脚本取 mtime 最新的那个。
- 更新频率：约每 2 分钟落盘一次。
- 关键字段：

| 字段 | 用途 |
|---|---|
| `savedAt` | 快照保存时间（毫秒时间戳），前端展示"快照时间" |
| `items[]` | 会话列表 |
| `items[].id` | conversationId，与 jsonl 文件名对应 |
| `items[].title` | 任务标题 |
| `items[].state` | `working` / `pending` / `idle` / `completed` / `failed` / `planning`；只有 working/pending 算"活动" |
| `items[].lastActivityAt` | 最后活跃时间（毫秒），用于排序 |
| `items[].space.name` | 工作目录名 |

## 对话文件：*.jsonl

- 位置：`<wb-home>/projects/<编码后的目录名>/<conversationId>.jsonl`，递归扫描。
- 格式：每行一条 JSON 事件，实时追加。脚本只读文件尾部（默认 256KB，可用 `--tail-kb` 调整），避免扫描几十 MB 的大文件。
- 关心的事件类型：

| `type` | 说明 |
|---|---|
| `message` | 对话消息，`content` 可能是字符串或 `[{type,text}]` 结构，`role` 为 user/assistant |
| `function_call` | 工具调用，`name` 为工具名 |
| `reasoning` | 思考内容 |

脚本据此生成每张卡片的最新事件摘要和放大层的事件流。

## 自检项与判定

`python scripts/task_wall.py --check` 依次报告：

1. Python 版本
2. WB 主目录及解析来源
3. projects 目录是否存在
4. 找到的快照文件数量、最新文件修改时间、state 分布
5. jsonl 索引数量
6. 结论：三项（projects 目录 / 快照 / jsonl 索引）齐全则"可以启动"

## 常见故障

**自检失败：找不到快照文件 / projects 目录**
- WorkBuddy 数据目录不在默认位置：先确认实际路径，用 `--wb-home` 指定，或设 `WORKBUDDY_HOME` 环境变量。
- 客户端从未产生过任务：先让 WorkBuddy 跑一个任务，快照才会落盘。

**页面打开但一直"暂无活动记录"**
- 当前没有 working/pending 任务——正常现象，非故障。
- 快照 state 字段值变化：核对上表，必要时更新 `task_wall.py` 顶部的 `ACTIVE_STATES` / `STATE_LABEL`。

**对话摘要为空**
- jsonl 结构随客户端版本变化：用 `tail -n 5 <某文件.jsonl>` 查看实际字段，核对 `read_conversation()` 里的 type 分支。
- 文件太大且单条消息超过尾部字节数：调大 `--tail-kb`。

**端口被占用**
- 换端口：`--port 9000`（`start.py` 与 `task_wall.py` 都要一致）。
- 或先 `python scripts/start.py --stop`。

**"在 WorkBuddy 中打开"跳转无效**
- 该链接依赖客户端注册的 `workbuddy://` URL 协议。若客户端版本不支持或系统未注册协议，跳转会失效；其余监控功能不受影响。

**多机整合：远端机器不上报**
- 检查远端 PC 能否访问中央墙的 8765 端口：`curl http://<中央墙IP>:8765/api/data` 应返回 JSON。
- 检查防火墙：中央墙的 8765 端口需对局域网开放（Windows 防火墙入站规则）。
- reporter 版本过旧：旧版不带 `lastActivityMs` 字段，可能导致时间戳解析异常。从中央墙重新下载最新版：`curl http://<中央墙IP>:8765/reporter.py -o reporter.py`。

**Strata 监控：卡片显示"暂无数据"**
- 检查 Strata 监控端点是否可访问：`curl http://<Strata机器IP>:18500/health` 应返回 `{"status":"ok"}`。
- 检查 API key：`/metrics` 端点需要 Bearer key 鉴权。用 `--strata-key <key>` 或环境变量 `STRATA_MONITOR_KEY` 传入。
- Strata 版本过旧：若 Strata 引擎不支持 `/metrics` 端点（早期版本），卡片会显示"暂无数据"。升级 Strata 到支持监控端点的版本。

**时间戳格式不兼容**
- 新版 reporter 会带 `lastActivityMs` 字段（完整 Unix 毫秒时间戳），旧版只带 `lastActivityAt`（格式化字符串）。
- 中央墙的 `_recent_ms()` 函数会优先用 `lastActivityMs`，旧版回退解析 `lastActivityAt` 字符串（支持 `MM-DD HH:MM` 和 `HH:MM:SS` 格式）。
- 若时间戳解析异常，检查 reporter 版本并更新到最新版。

## 跨版本适配提示

客户端大版本升级后，若快照文件名、字段或 jsonl 结构变化：用 `--check` 和 `tail` 观察实际结构，按本文件表格更新 `task_wall.py` 顶部常量区与 `collect()` / `read_conversation()` 的字段读取即可。这段逻辑与前端页面分离，改动不影响宫格与交互。
