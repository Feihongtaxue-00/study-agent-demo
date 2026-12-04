# Study Agent Demo

> 一个**本地优先**的「AI 学习教练」示例：SQLite 错题库 + SM-2 复习调度 + MCP 工具 + 可执行的课程存档流程。
>
> 示例题库、成绩、日志全部是**虚构数据**；你的真实数据保存在 `data/`，不会被 Git 提交。

```text
总题数 10   今日到期 6   累计复习 14
独立完成率 29%   首次正确率 57%   复习准时率 82%
```

## 这个 demo 能做什么

- **错题本**：记录题目、我的答案、标准答案、错因、标签、难度。
- **复习调度**：按 SM-2 变体自动计算下次到期；0/1/2/3 四档评分。
- **到期队列**：按最急优先列出今天该复习什么。
- **学情统计**：总量、到期、分学科、错因分布、薄弱知识点、近 7 天正确率。
- **周复盘三指标**：独立完成率、首次正确率、复习准时率。
- **确定性分析报告**：遗忘曲线、薄弱考点、卡死题、候选行动项。
- **完整课堂闭环**：开课 → 逐题记录 → 检查点 → 下课存档 → 下次续课。
- **MCP 工具面**：23 个工具，可挂到 opencode / Claude Desktop 等支持 MCP 的客户端。
- **两种后端**：官方 MCP SDK；没装 SDK 时用内置 stdio JSON-RPC 后端兜底。

## 30 秒上手

### Windows

```powershell
git clone https://github.com/Feihongtaxue-00/study-agent-demo.git
cd study-agent-demo
.\setup.bat
```

`setup.bat` 会：检查 Python 3.10+ → 创建 `.venv` → 安装 MCP SDK → 生成虚构示例数据 → 跑一次 `stats`。

### macOS / Linux

```bash
git clone https://github.com/Feihongtaxue-00/study-agent-demo.git
cd study-agent-demo
bash setup.sh
```

### 拿到的是 zip

解压后进入 `study-agent-demo/`：

- Windows：双击 `setup.bat`
- macOS / Linux：`bash setup.sh`

### 手动（不想用脚本）

```bash
python -m venv .venv
# Windows: .venv\Scripts\python.exe
# macOS/Linux: .venv/bin/python
python -m pip install -r requirements.txt
python scripts/demo_seed.py
python -m mistake_bank.cli stats
```

> 核心库只依赖 Python 标准库；不装 `mcp` 也能用 `--backend raw` 跑 MCP 服务。

## 先跑一遍 demo

```bash
python scripts/demo_tour.py
```

它会用**临时副本**走一遍典型动线，不会修改 `data/mistakes.db`：

1. 课程入口：未结束单元、上次进度、卡点、下一问、到期题
2. 学情快照：学科 / 错因 / 薄弱知识点
3. 到期队列
4. 复习一道题，自动算下次到期
5. 周复盘三指标
6. 错题分析报告
7. MCP 工具清单

## 挂到 AI 客户端（MCP）

先让脚本按当前目录生成配置：

```bash
python scripts/mcp_config.py
```

### opencode

把输出的 `opencode.jsonc` 片段写进配置（注意新版是 `mcp.servers` 这层）：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "mistake-bank": {
        "type": "local",
        "command": ["<项目目录>/.venv/Scripts/python.exe", "-m", "mistake_bank.mcp_server"],
        "cwd": "<项目目录>",
        "environment": { "MISTAKE_DB": "<项目目录>/data/mistakes.db" },
        "disabled": false
      }
    }
  }
}
```

> 老版本 opencode 的写法是 `"mcp": { "mistake-bank": {...} }`，没有 `servers` 这层。
> 两个版本不通用：配置了却不生效时，先看是哪种结构。

### Claude Desktop

把输出的 `claude_desktop_config.json` 片段合并进配置文件：

```json
{
  "mcpServers": {
    "mistake-bank": {
      "command": "<项目目录>/.venv/Scripts/python.exe",
      "args": ["-m", "mistake_bank.mcp_server"],
      "env": { "MISTAKE_DB": "<项目目录>/data/mistakes.db" }
    }
  }
}
```

改完配置后重启客户端，确认工具列表里出现 `add_mistake`、`get_stats` 等。

### 开始上课

在支持项目 `AGENTS.md` 的 AI 客户端中打开本目录，说 **「开始上课」**。Agent 会先读 `AGENTS.md` 和 `agent.md`，再运行 `lesson status` 查进度。换新对话时再次打开本目录；客户端不会自动加载 `AGENTS.md` 时，显式让它先读。

示例库故意留了一个**未结束单元 #3**（变上限积分），用来演示「续课」；想从空白开始，运行 `python scripts/demo_seed.py --force`，或删掉 `data/` 后 `python -m mistake_bank.cli init`。

## 它是怎么工作的

```mermaid
flowchart LR
    U["学员 / AI 客户端"] -->|"开始上课"| A["Agent<br/>opencode / Claude Desktop"]
    A -->|"MCP stdio"| M["mistake_bank.mcp_server"]
    A -->|"CLI"| C["lesson / cli"]
    M --> DB[("SQLite<br/>data/mistakes.db")]
    C --> DB
    M --> S["SM-2 调度 / 统计 / 分析"]
    C --> F["日志 / week.md / 快照"]
```

一次单元的典型消息流：

```mermaid
sequenceDiagram
    participant U as 学员
    participant A as Agent
    participant M as MCP Server
    participant DB as SQLite
    U->>A: 开始上课
    A->>M: lesson_status
    M->>DB: 查未结束单元 / 到期题
    DB-->>M: 状态与检查点
    M-->>A: JSON
    A->>U: 说明上次做到哪里，问续上还是换科目
    U->>A: 续上
    A->>M: start_unit / list_due
    M->>DB: 建单元 / 取到期题
    A->>U: 讲一段，问一个，等回答
    U->>A: 回答
    A->>M: log_attempt / lesson_checkpoint
    M->>DB: 写作答与检查点
    U->>A: 今天到这里
    A->>M: lesson_finish
    M->>DB: 收尾 + 日志 + 快照
    A->>U: 两句话说明学到哪里、下次从哪接
```

## 目录

```text
study-agent-demo/
├─ agent.md                 # 教学纲领（示例版）
├─ AGENTS.md                # 可执行的开课 / 存档流程
├─ week.md                  # 本周单元清单（示例）
├─ stories.md               # 60–90 秒故事库
├─ maths/
│  ├─ INDEX.md              # 知识索引（网络图 + 知识点表）
│  ├─ 考点.md               # 考点清单 + 掌握度
│  └─ log/2026-12.md        # 单元日志（示例）
├─ programming language/c/  # 同上
├─ mistake_bank/            # 核心代码
│  ├─ store.py              # 错题、调度、单元、作答、统计（零依赖）
│  ├─ lesson.py             # 续课、检查点、日志同步、备份
│  ├─ mcp_server.py         # MCP 服务端（双后端）
│  ├─ cli.py                # 错题库命令行
│  ├─ analysis.py           # 确定性分析报告
│  └─ stdio.py              # Windows/管道 UTF-8
├─ scripts/
│  ├─ demo_seed.py          # 生成虚构示例数据
│  ├─ demo_tour.py          # 临时副本上的演示动线
│  ├─ mcp_config.py         # 打印可粘贴的 MCP 配置
│  ├─ analyze.py            # 分析报告 CLI
│  └─ mcp_smoke.py          # 真跑 stdio 协议的冒烟测试
├─ tests/                   # 113 个单元 / 集成测试
└─ data/                    # SQLite 库与快照（git 忽略）
```

## 核心设计

### 1. 错题 + SM-2

| 评分 | 含义 | 调度 |
|---|---|---|
| 0 忘了 | 完全不会 | 满 24 小时后重来，`lapses+1`，EF −0.20 |
| 1 勉强 | 想很久才对 / 猜对 | 至少 24 小时后，之后 ×1.2，EF −0.15 |
| 2 正常 | 顺利答对 | 满 24 小时 → 72 小时 → 上次间隔 × EF |
| 3 轻松 | 秒答 | ≥4 天，之后 × EF × 1.3，EF +0.15 |

EF 下限 1.3、上限 3.0，间隔上限 365 天；间隔 ≥60 天标记为 `mastered`（仍会到期，只是状态）。

### 2. 单元与作答流水

错题只回答「错在哪」，回答不了「一共做了多少、几道是独立的」。所以 schema v2 加了：

| 表 | 一行是什么 | 谁写 |
|---|---|---|
| `unit` | 一个学习单元（靶点 / 计划与实到时长 / 中断次数 / 事后复述） | Agent 开课时 `start_unit`，收尾 `end_unit` |
| `attempt` | 一道题的作答（对/错、提示级别、是否猜对、是否第一次就对、能否讲清） | Agent 逐题 `log_attempt` |

`independent` 是派生字段，不单独录：

```text
independent = 答对 且 hint_level = 0 且 guessed = 0
```

猜对不算独立完成，而且**必须进错题库**（`log_attempt` 返回 `suggest_mistake: true` 就是在提醒这一步）。

### 3. 两个后端

| 后端 | 触发条件 | 说明 |
|---|---|---|
| `sdk` | 装了 `mcp` 且 23 个工具全部注册成功 | 官方 SDK：mcp 1.x 的 `FastMCP`、2.x 的 `MCPServer` 都支持 |
| `raw` | 没装 SDK / 注册失败 / `--backend raw` | 内置 stdio JSON-RPC，覆盖 `initialize` / `tools/list` / `tools/call` / `ping` |

`--backend auto`（默认）先试 SDK，只要有一个工具注册失败就整体回退，不会出现「服务起来了但工具少一半」。

### 4. 数据与隐私

- `data/`、`*.db`、`analysis/` 都在 `.gitignore` 里；`git clone` 不会带走真实题库。
- 示例数据由 `scripts/demo_seed.py` 生成，全部虚构；`--force` 只会重置 `data/mistakes.db`，不会动 `data/archive/`。
- 分享/换设备：用 `python -m mistake_bank.cli backup` 生成快照，或 `export` 导出 JSON。
- 备份用 SQLite 在线备份 API，生成后做 `PRAGMA integrity_check`，不直接 `cp` WAL 文件。

### 5. 示例数据里有什么

- 高数 / C 各 5 道在用错题，另有 1 道已归档；
- 2 个已完成单元 + 1 个进行中单元（#3，用来演示续课）；
- 14 条复习记录，覆盖 0/1/2/3 四档评分；
- 1 个已归档题，用来演示 archive 过滤。

## 常用命令

```bash
# 错题库
python -m mistake_bank.cli init
python -m mistake_bank.cli add "求 y=sin(2x) 的导数" -a "2cos(2x)" -s maths -t 导数 \
    --my-answer "cos(2x)" -e careless --tags 求导,复合函数 -d 4
python -m mistake_bank.cli due
python -m mistake_bank.cli review 1 2
python -m mistake_bank.cli stats
python -m mistake_bank.cli week

# 课程入口
python -m mistake_bank.lesson status
python -m mistake_bank.lesson due maths
python -m mistake_bank.lesson start maths "一句话靶点"
python -m mistake_bank.lesson attempt 3 "题目" --correct --first --explain
python -m mistake_bank.lesson checkpoint 3 --progress "学到哪" --next-step "下一问"
python -m mistake_bank.lesson finish 3 --progress "做到哪" --next-step "下次从哪接"
python -m mistake_bank.lesson sync 3

# 分析 / 备份
python scripts/analyze.py
python scripts/analyze.py --backup
python -m mistake_bank.cli backup --keep 3 --json
```

## 验证

```bash
python -m unittest discover -s tests -v      # 113 个测试
python scripts/mcp_smoke.py --backend raw    # 内置 stdio 后端
python scripts/mcp_smoke.py --backend sdk    # 官方 SDK 后端（需装 mcp）
```

## 自定义

1. 改 `agent.md` 的 §1 学员档案和 §2 目标。
2. 改 `week.md` 和两科 `考点.md` 的章节、题型、考频。
3. 重置示例数据：`python scripts/demo_seed.py --force`，或删掉 `data/` 后 `python -m mistake_bank.cli init`。
4. 换科目：`lesson.py` 内置 `maths` → `maths/`、`c` → `programming language/c/`；未知科目会落到 `subjects/<slug>/`。
5. 多套题库：用 `MISTAKE_DB` 指向不同文件。

## 说明

- 这是从个人学习项目抽象出来的 **demo 版**；示例学员、成绩、错题、日志均为虚构。
- `agent.md` 是示例纲领，不是唯一答案；你可以按自己的教学偏好替换。
- MCP 工具面保持精简，备份/导出只暴露给 CLI / Python API，避免 Agent 在任意路径写文件。

---

如果这个 demo 对你有用，欢迎 Star / Fork；想改成自己的学习教练，从 `agent.md` 和 `week.md` 开始。
