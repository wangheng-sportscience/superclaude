# SuperCompany

**在一个纯终端窗口里，把十几个 Claude Code 与 Agy 会话管成一家昼夜运转的 AI 公司。**

`0` Electron 臃肿外壳 · `0` 第三方 Python 依赖 · `~5,350` 行纯标准库代码 · 单帧刷新 `< 5 ms` · `1,075` 条自动化测试

每个项目是一个**部门**，每个部门有一名 **leader** 和若干名后台**员工**，外加按次呼叫的跨模型**外包**（Agy / Grok / DeepSeek）。你只跟总裁办公室和各部门 leader 说话，leader 自己拆活、派员工、收汇报、把需要你拍板的选择题推到手机网页上；谁在跑命令、谁在改代码、谁在交接上下文、谁停下来等你一句话，左边一栏毫秒级透视。

> **视觉推荐**：搭配 **[Ghostty](https://ghostty.org)**（开启 macOS 原生毛玻璃 `macos-glass-clear`）+ **`Maple Mono NF CN`** 字体（支持中文严格 2:1 等宽与手写斜体），可获得下图的最佳原生观感（配置片段见下文[最佳终端拍档](#最佳终端拍档配合-ghostty-达到满血观感)）。

![SuperCompany 双引擎工作台与三卡阶段检视器（Ghostty 实景演示）](docs/img/ghostty-inspector.png)

---

## 真实界面多场景实拍（Ghostty + Maple Mono NF CN）

### 场景一：`d` 键总裁驾驶舱 —— 按部门分类的全局战情卡片墙
点左上角 `SuperCompany` 像素蟹徽标或按 **`d`** 键，一屏按部门归拢所有 leader 与后台员工的实时微阶段、待拍板事项与最新交账动态；在驾驶舱按 **`⏎ 回车`**（或任意页按 **`z`**）即刻切回总裁办公室对话：

![总裁驾驶舱：按部门分类全局总览](docs/img/ghostty-cockpit.png)

### 场景二：`T` 键双引擎热切三步防漏交接 & `/` 模糊搜索秒跳
跨引擎接替时，左侧任务栏行内实时嵌入 `▰▱▱ 1/3 → ▰▰▱ 2/3 → ▰▰▰ 3/3` 迷你进度条，右侧清晰展示「读旧账写清单 → Grok 交叉对账 → 补漏就绪」三步防漏轨；按 **`/`** 输入关键词即可毫秒级过滤秒跳任意成员：

![跨引擎三步防漏交接与模糊秒跳](docs/img/ghostty-handover.png)

### 场景三：无回显原地跳秒「实时盯梢」& 28 万 Token 自动压缩护航
后台会话正在处理信件时按回车观察，自动关闭终端回显并在底部单行原地刷新计时（连敲回车绝不刷屏）；活跃上下文满 `280k` token 后台轮转自动前置执行 `/compact` 检查点瘦身，左下角支持 **`T` 键二次确认一键全员切引擎**：

![原地无回显实时盯梢与双引擎切换确认](docs/img/ghostty-watch.png)

---

## 为什么做给重度终端（TUI）用户

同时开着十来个 AI 编程会话时，传统「多开终端标签页」很快就会失控：
- **黑盒焦虑**：不知道后台会话到底是在跑长耗时命令、在导入旧上下文交接，还是已经假死卡住；
- **窗口迷航**：十几个窗口来回翻找谁停下来等你，敲错窗口还会打断正在输出的流；
- **长对话烧额度又降智**：单会话聊过 20 万 token 后又慢又贵，重开新窗口又要重讲半小时背景；
- **单引擎额度断粮**：Claude 周额度见底时全线停摆，手动把十几个会话搬去另一套 Agent 引擎几乎不可能；
- **离开电脑就停工**：人在路上没法敲终端，几个 leader 等你拍板的事全堵在本地。

**SuperCompany** 用一套极轻、极快的原生终端 TUI 把整条链路收拢进**一个标签页**：

```text
╭──────────────────────────────┬───────────────────────────────────────────────────────────────╮
│  ▄▄▄  SuperCompany  等你回话2 │  App 开发部 · 后端重构                       Agy ✦ Neon XHigh │
│ ▀███▀ Claude × Agy           │                                                               │
│                              │ ╭─ 当前阶段 ────────────────────────────────────────────────╮ │
│ ⠋ 总裁办公室 · Agy ✦    在忙 │ │ ● 正在干活 · 跑命令（本轮已运行 4m12s）                   │ │
│                              │ │   ✓ 接单就绪 ───▸ ✓ 读码摸底 ───▸ ◉ 跑命令 ───▸ ○ 写汇报 │ │
│ App 开发部 · Agy ✦           │ ╰───────────────────────────────────────────────────────────╯ │
│   ▹ leader            等回话 │ ╭─ 本轮任务 & 实时动作 ─────────────────────────────────────╮ │
│   ⠋ 后端重构   在忙·跑命令4m │ │ 目标：压测连接池并修复并发泄漏，跑通全套回归单测          │ │
│   ▹ 接口联调          做完了 │ │ 09:11  读文件  src/pool/manager.py                        │ │
│   ⠋ 文档整理   ▰▰▱ 2/3 · 1m │ │ 09:12  改文件  src/pool/manager.py                        │ │
│                              │ │ 09:13  跑命令  pytest tests/test_pool.py -q               │ │
│ 数据组 · Claude ✻            │ ╰───────────────────────────────────────────────────────────╯ │
│   ▹ leader            等验收 │ ╭─ 最新汇报摘要 ────────────────────────────────────────────╮ │
│                              │ │ 状态：做完了  ｜  更新时间：12-18 08:50                   │ │
│ ┄┄┄ 外包 · 按次叫 ┄┄┄┄┄┄┄┄┄┄ │ │ 已定位连接归还竞态，补齐锁保护与 6 条并发回归测试。       │ │
│   ▹ ⬡ Grok build             │ ╰───────────────────────────────────────────────────────────╯ │
│   ▹ ◆ DeepSeek               │                                                               │
│   ▹ ✦ Agy                    │  [ ⏎ 回车 ] 进入实时对话  [ d ] 驾驶舱  [ / ] 秒跳  [ T ] 切引擎│
╰──────────────────────────────┴───────────────────────────────────────────────────────────────╯
```

---

## 核心 TUI 体验亮点

### 1. 可视化阶段流水线 & 三卡会话检视器（Session Inspector）
选中左侧任意成员，无需先挂入沉重的交互终端，右栏在 **`0.2 ms`** 内直出三张结构化卡片（Claude 与 Agy 双引擎完全一致）：
- **当前阶段流水线轨**：一眼区分是在跑**日常四步轨**（`✓ 接单就绪 ───▸ ✓ 读码摸底 ───▸ ◉ 跑命令 ───▸ ○ 写汇报交账`），还是在跑**换引擎三步交接轨**（`✓ ① 读旧账写清单 ───▸ ◉ ② Grok交叉对账 ───▸ ○ ③ 补漏就绪`），彻底告别「它到底在干活还是在导上下文」的困惑；
- **本轮任务 & 实时动作流**：自动剥离系统提示词尾巴与冗长 `file://` 前缀，只留干净的任务目标与最近 4 步带时间戳的工具调用；
- **最新汇报摘要**：自适应终端高度折叠封顶，绝不把顶栏顶出屏幕；
- **原地无回显跳秒看板**：会话正在后台处理信件时按回车观察，自动关闭终端回显并在底部单行原地刷新计时（`\r\033[K`），连按回车也绝不刷屏。

### 2. 任务栏实时微阶段透视 & 行内 HUD 进度条
- 左侧任务栏直接透视每个后台会话此刻正在执行的动作：`在忙·读代码`、`在忙·改文件`、`在忙·跑命令 4m`、`在忙·查资料`、`在忙·派子代理`，或员工通过 `supercompany note "压测第2轮"` 主动上报的自定义短状态；
- 跨引擎交接进度直接以紧凑三格进度条（`▰▱▱ 1/3` → `▰▰▱ 2/3` → `▰▰▰ 3/3`）嵌在成员名字右侧，十几个成员同时交接也井然有序。

### 3. 全键盘单键直达（左右面板焦点通吃）
无论当前焦点在左栏任务栏还是右栏卡片屏，单键即刻响应：
- **`d` — 总裁驾驶舱（按部门分类总览）**：一屏以四边闭合卡片聚合「需你拍板 / 异常关注」「各部门实时会话总览（按部门分组对齐展示每个岗位的实时状态与一句话进展）」「最近交账动态」；在驾驶舱按**回车**即刻回到总裁办公室对话；
- **`z` — 直达总裁办公室**：在任意面板一键切回全局总控对话页；
- **`/` — 模糊搜索秒跳（Quick Jump）**：输入编号、岗位名或部门关键词，实时过滤并一键跳入目标会话；
- **`T` — 全员一键热切双引擎（Claude ⇄ Agy）**：二次确认后全公司切换主力引擎，自动继承全部记忆与岗位台账；
- **`Enter` / `Ctrl+Z`**：按回车秒接进实时对话；聊完按 `Ctrl+Z` 退回卡片屏，后台会话继续全速运转。

### 4. Claude × Agy 双引擎热切 & 三步防漏交接
- **按岗位自动分层配模**：总裁办公室用重装旗舰模型把关，部门 leader 用高推理主力模型拆活验收，普通员工用高性价比主力模型快跑，外包走只读跨模型审查；Claude 与 Agy 各自拥有独立的三档模型与推理强度规划表；
- **跨模型对账防漏**：引擎接替时自动执行「① 新任读台账与旧对话写《接手清单》 → ② 呼叫 Grok（失败自动降级 DeepSeek）对照整段旧对话逐条挑漏纠错 → ③ 补齐岗位文件后正式接单」，杜绝换引擎丢上下文或篡改约定数字；
- **28 万 Token 自动无损压缩**：无需苦等百万上下文封顶烧额度——后台 Agy 会话活跃上下文满 `280k` token 自动前置执行 `/compact` 检查点瘦身，右侧检视屏顶栏实时展示每个会话的活跃上下文体积（如 `Agy ✦ Neon XHigh · 131k`）。

### 5. 工业级后台可靠性（零幽灵、零假死、合盖免疫）
- **macOS `CLOCK_UPTIME_RAW` 纯醒着计时**：自动剔除笔记本合盖睡眠时长，合盖过夜唤醒后绝不误判超时；
- **三路活性看门狗**：同时监测「进程存活 + 对话账本字节增长 + 子进程树活跃度」，把长耗时编译/远端计算与真死锁精准区分开；
- **交账期豁免 + 自动断点续跑 + Leader 兜底**：已写完汇报进入收尾期绝不误杀；意外中断自动同会话断点续跑 1 次；真卡死自动发信上报所属部门 leader 接手处置；
- **闲置面板休眠 & 3 秒零重启热更新**：切走未激活的标签页自动休眠释放 PTY，消灭幽灵会话抢锁；系统源码更新合入主线后，运行中的 UI 与面板在 **3 秒内通过 `os.execv` 原地无感热重载**，无需手动重开窗口。

### 6. 手机拍板页 & 跨模型外包四道闸
<img src="docs/img/paiban.png" width="320" alt="拍板页（演示数据）">

- **拍板页（Cloudflare Worker）**：leader 用 `supercompany ask` 把选择题推上网页，写清背景、选项与推荐理由；你在手机上点选后，回话自动投递回该 leader 信箱唤醒它继续推进；
- **跨模型外包（`supercompany assist agy|grok|deepseek`）**：机械活派外包写初稿，代码审查强制「写审不同家」只读交叉核验，派出前自动过额度、分支、材料体积、工作目录四道安全闸。

---

## 它是怎么转起来的

![谁叫谁、话怎么传](docs/img/flow.png)

| 角色 | 是什么 | 做什么 |
|---|---|---|
| **总裁办公室** | 全局总控会话（Claude / Agy） | 汇总谁在等你、维护花名册、跨部门传话、巡查硬盘与系统健康、演进本系统 |
| **部门 leader** | 每个部门一个主会话 | 跟你对齐目标、拆解任务、`supercompany call` 派员工、验收汇报、`ask` 上报拍板事项 |
| **部门员工** | leader 按需拉起的后台会话 | 专心干完一件具体任务，落盘状态汇报并 `tell` 通知 leader |
| **外包团队** | Agy / Grok / DeepSeek 命令行 | 独立工作树写初稿或只读沙箱交叉审查，省主力额度、防同模型盲区 |

所有状态都是 `~/agent-company-data/` 下的纯文本文件，随时可查、可手改、可 Git 备份：
- `roster.json`：部门、人员、所属引擎与当前会话 ID；
- `posts/<编号>.md`：岗位职责、现状、下一步、踩过的坑（换班与换引擎的唯一权威交接台账）；
- `reports/<编号>/<时间>.md`：首行固定四态之一（`做完了` / `等回答` / `等验收` / `卡住了`），任务栏毫秒级增量读取。

---

## 最佳终端拍档：配合 Ghostty 达到满血观感

SuperCompany 大量运用了 **24-bit TrueColor 渐变额度条**、**像素级圆角四边闭合卡片（`╭─╮│╰╯`）**、**Nerd Font 引擎徽标（`✦ ✻ ⬢ ◗`）** 以及 **手写体斜体区分岗位层级（leader / 员工 / 外包）**。强烈推荐搭配 **[Ghostty](https://ghostty.org)**（macOS Metal GPU 加速终端）与 **[Maple Mono NF CN](https://github.com/subframe7536/maple-font)** 字体使用，观感与响应速度最佳：

- **中英严格 2:1 等宽 + 无缝圆角框线**：`Maple Mono NF CN` 原生内置中文、Nerd Font 图标与优雅的手写斜体，四边闭合卡片右边框严丝合缝零错位；
- **macOS 原生毛玻璃沉浸背景**：Ghostty 的 `macos-glass-clear` 高斯模糊配合 Catppuccin Mocha 柔和配色，长时间盯十几个并发会话也不刺眼；
- **亚毫秒级 GPU 渲染**：结合 SuperCompany `< 4 ms` 的单帧增量绘制，滚动、秒跳与光标旋转丝滑零撕裂。

参考 `~/.config/ghostty/config` 配置片段：

```ini
# 字体：推荐 Maple Mono NF CN Light（兼顾中文等宽、Nerd Font 图标与斜体区分度）
font-family = "Maple Mono NF CN Light"
font-size = 13
window-inherit-font-size = false

# macOS 毛玻璃半透明沉浸外观（Ghostty 1.3+）
background = #0c0c0c
foreground = #ededed
background-opacity = 0.75
background-blur = macos-glass-clear
macos-non-native-fullscreen = true

# 暖橙粗体高亮与洋红高辨识度光标
bold-color = #f4a744
cursor-color = #ff00ff
cursor-text = #0c0c0c
```

---

## 环境要求

- **macOS**（使用原生 `CLOCK_UPTIME_RAW`、PTY 与终端控制接口）。
- 系统自带 `/usr/bin/python3`（3.9+），**零第三方 pip 依赖**。
- [zellij](https://zellij.dev) `0.44+`（承载左右双栏原生终端布局）。
- 主力引擎（至少装其一，都装可按 `T` 随时热切）：
  - [Claude Code](https://claude.com/claude-code) CLI（支持后台会话 `claude --bg` / `claude agents`）
  - Agy CLI（支持交互会话与 `-p --mode auto` 后台轮转）
- 可选：Grok CLI、DeepSeek Harness CLI（启用跨模型交接对账与外包审查时使用）；Cloudflare `wrangler`（部署手机拍板页时使用）。

---

## 快速安装

> 若某一步与本机环境不一致，运行 `supercompany 自检` 会逐项点名提示。

**1. 克隆仓库并把 `supercompany` 放进 `PATH`**

```bash
git clone <本仓库克隆地址> ~/agent-company
mkdir -p ~/.local/bin
ln -s ~/agent-company/bin/supercompany ~/.local/bin/supercompany
ln -s ~/agent-company/bin/superclaude  ~/.local/bin/superclaude   # 兼容旧脚本别名
```

**2. 配置 Claude Code「开工卡」钩子（使用 Claude 引擎时）**

在 `~/.claude/settings.json` 中加入（花名册以外的普通会话零输出、零干扰）：

```json
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/agent-company/bin/supercompany card 2>/dev/null || true"}]}
    ]
  }
}
```

**3. 接入额度状态栏数据（可选，用于左下角实时额度条与到限自动续接）**

新建 `~/.claude/save-statusline.sh` 并 `chmod +x`：

```bash
#!/bin/bash
input=$(cat)
case "$input" in *'"rate_limits"'*)
  out="$HOME/.claude/statusline-last.json"
  { printf '%s' "$input" > "$out.$$" && mv -f "$out.$$" "$out"; } 2>/dev/null ;;
esac
printf '%s' "$input" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get("model", {}).get("display_name", ""))'
```

在 `~/.claude/settings.json` 中指向它：

```json
{"statusLine": {"type": "command", "command": "bash \"$HOME/.claude/save-statusline.sh\""}}
```

**4. 自检并启动工作台**

```bash
supercompany 自检    # 检查引擎、zellij、钩子、花名册与额度源
supercompany         # 在普通终端标签页中一键拉起 SuperCompany TUI
```

---

## 第一次上手

1. 首次启动会自动将示例花名册 `seed/roster.json` 初始化到 `~/agent-company-data/roster.json`。
2. 编辑 `~/agent-company-data/roster.json`，改成你自己的部门，并删掉示例成员的 `sid` 与 `session` 字段（保存后左栏 3 秒内自动热刷新）。
3. 选中「总裁办公室」按回车唤醒总控会话——以后加部门、加人、传话、查进度都可以直接吩咐它。
4. 选中某部门 `leader` 按回车交代目标，由它自行调用 `supercompany call` 拉起后台员工并发推进。
5. 随时按 `Ctrl+Z` 从对话退回三卡检视屏，按 `d` 看全局驾驶舱，按 `/` 秒跳任意成员，按 `T` 全员切换 Claude / Agy。

> 会话里默认称呼你为「老板」；想改成自己的名字，全局替换 `company/`、`web/paiban/` 与 `tests/` 中的「老板」即可。

---

## 常用命令速查

`supercompany` 与 `superclaude` 完全等价，支持中文与英文子命令：

| 命令 | 作用 |
|---|---|
| `supercompany` | 打开或接回 SuperCompany 终端工作台 |
| `supercompany 重开` | 重建终端工作台布局（后台跑着的 Agent 会话不受影响） |
| `supercompany inbox` | 同步拍板页并在终端打印「等你的事」全局清单 |
| `supercompany call <名字> "<任务>"` | leader 呼叫本部门员工在后台开工（新员工自动登记上栏） |
| `supercompany tell <编号> "<话>" [--in 分钟]` | 跨会话发信唤醒同事，或设定延时自唤醒提醒 |
| `supercompany note "<简短进度>"` | 员工在长任务中途更新任务栏实时微状态，不打断他人 |
| `supercompany assist <agy\|grok\|deepseek> <编号> <任务单>` | 派跨模型外包写初稿或做只读交叉审查 |
| `supercompany ask <编号> <事项.json>` | 把待拍板选择题推上手机拍板页 |
| `supercompany answers [编号]` | 取回你在拍板页点选的正式批复 |
| `supercompany 换班 [编号]` | 长对话一键换新会话接力，旧会话安全归档 |
| `supercompany 收工 <编号>` | 验收完毕的员工从任务栏归档下线 |
| `supercompany 续接 [--list]` | 额度恢复后批量唤醒到限暂停的后台会话 |
| `supercompany 自检` | 全面体检外部 CLI、钩子、花名册与运行环境 |

每条命令的参数细节、退出码约定与边界行为详见 [docs/手册.md](docs/手册.md)。

---

## 可选：部署手机拍板页

拍板页基于 Cloudflare Worker + D1 + KV，源码位于 `web/paiban/`：

1. 运行 `wrangler d1 create supercompany-paiban` 与 `wrangler kv namespace create FILES`，将 ID 填入 `web/paiban/wrangler.toml`，配置你的自定义域名或开启 `workers_dev = true`。
2. 运行 `wrangler d1 execute supercompany-paiban --remote --file schema.sql` 初始化表结构。
3. 生成 64 位十六进制密钥（`openssl rand -hex 32`），存入本机 `~/.superclaude_paiban_key`（`chmod 600`），并执行 `wrangler secret put KEY` 写入同一密钥。
4. 执行 `wrangler deploy` 部署，并在 `~/.zshenv` 中设置 `export COMPANY_PAIBAN_URL="https://你的拍板页域名"`。

不部署拍板页也完全可用：所有 `ask` 事项会自动落盘本机并汇总在 `d` 键总裁驾驶舱里，直接在对应 leader 会话中口头拍板即可。

---

## 性能与测试体系

```bash
# 全量单元测试（1,075 条，零网络、零额度消耗，不碰真实会话）
cd ~/agent-company && /usr/bin/python3 -m unittest discover -s tests -p 'test_*.py'

# 真实 Zellij PTY 端到端界面测试（12 条，仅操作 gongsi-test-* 临时会话）
cd ~/agent-company && /usr/bin/python3 -m unittest discover -s tests/e2e -p 'test_*.py'
```

- **极致轻量与速度**：核心代码（`bin/` + `company/*.py`）精简至 **`~5,350` 行纯 Python 标准库**；引入目录/账本 `mtime_ns` 增量缓存与无锁只读花名册快路径后，30 帧「全量快照 + 任务栏渲染 + 总裁驾驶舱」基准耗时仅 **`~139 ms`（单帧 `< 4.7 ms`）**，右侧三卡检视屏单次渲染仅 **`~0.2 ms`**。
- `tests/gate/` 下另附 15 项真实引擎端到端关卡脚本，覆盖双引擎派活、跨模型交接、锁竞争与拍板回传全链路。

---

## 目录结构

| 路径 | 说明 |
|---|---|
| `bin/supercompany` / `bin/superclaude` | 命令行主入口（双指令无缝兼容） |
| `company/` | 核心实现：双栏 TUI、三卡检视屏、驾驶舱、双引擎调度、三步交接、三路看门狗、拍板与外包 |
| `web/paiban/` | 手机拍板页 Cloudflare Worker、前端界面与 D1 表结构 |
| `seed/roster.json` | 首次启动自动复制的示例花名册 |
| `zellij/config.kdl` | 专为工作台定制的极简 Zellij 键位与样式配置 |
| `tests/` | `1,075` 条单测、`12` 条 PTY 端到端测试、模拟桩 `fakes/` 与真实引擎关卡 `gate/` |
| `docs/手册.md` | 完整命令参考手册与排障指南 |

---

## 说明与许可

- 本项目最初由作者为管理个人高并发研发任务流打造并持续实战打磨，界面、提示词与文档均为原生中文。
- 这是独立个人开源项目，与 Anthropic 或 Google 无关，亦非 [SuperClaude Framework](https://github.com/SuperClaude-Org/SuperClaude_Framework)。
- 基于 [MIT License](LICENSE) 开源。
