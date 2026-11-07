# 变更日志（CHANGELOG）

> 本项目通过 git 管理，每个 commit 都有唯一 hash。本文件按**功能主题**归并，
> 便于快速定位"某块能力是哪次改的、怎么回退"。要精确追溯某一行，用
> `git log -p -- <文件>` 或 `git blame <文件>`。

## 未归档（当前工作区，2026-11-05）

**全自动闭环 + 死亡复盘**：

0. **清理（2026-11-07）**：删除 Go 外置壳全部残留——`supervisor/`（main.go/bridge.go/
   process.go/web）、`start-shell.bat`、`docs/shell.md` 及本地构建产物 `ai-shell.exe`。
   早期"Go 管进程 + 8080 独立面板"方案已被 `tools/console.py`（AI 饥荒操作台，
   8765 内嵌 web）完全取代，且两套日志视图互相不一致，留着重构误导。唯一主入口：
   `start-console.bat` → 面板 + `http://127.0.0.1:8765/`。
   **教训（用户 17:04 实测发现 8080 仍可访问）**：删文件不杀进程——旧壳
   进程（pid 32460）在源文件被删后仍驻留内存、继续占 8080 对外服务
   （Windows 允许已加载的可执行文件进程跑完）。`git rm` 之后必须
   `Get-Process <name>` + `Stop-Process` 清理驻留进程并复核端口：
   `netstat -ano | grep :8080`。同理：改 Python 热更新生效，但**删除**
   工具脚本不会让已运行的旧进程消失。
1. **Lua（probe/modmain.lua，需重启游戏生效）**：
   - 新增 `loadgame` 命令：`StartNextInstance(LOAD_SLOT, save_slot=N)` 加载指定存档，
     不删档、不新建（区别于 newgame 的"删档重建"），用于冷启动停在主菜单时自动进世界。
   - 新增冷启动 autoload：读 `autoload.txt`（0/off=关，N=自动加载 slot N），
     带三重守卫（只在无世界无玩家时触发 / 只试一次 / 纯 LOAD_SLOT 不删档），
     最坏情况回落主菜单，不卡死。
2. **面板（tools/console.py + tools/serve.py）**：
   - 面板加「加载存档1」「自动载入:关」按钮 + `load_game()` / `set_autoload()` 方法；
   - HTTP 接口新增 `POST /api/game/load?slot=N` 和 `POST /api/game/autoload?slot=N`。
3. **编排器（tools/autopilot.py，新增）**：全自动闭环命令行工具，
   复用面板 HTTP 接口做「启游戏→加载存档→启 AI→盯死亡→记录」，不自己管进程。
   `watch` 长驻巡检、`status` 快照、`load` / `autoload` 手动触发。
4. **策略层（agent/world.py）**：`AGGRESSIVE` 威胁名单加 `"frog"`——青蛙与高脚鸟同类
   （领地/激怒型、无 hostile 标签），之前不被识别为威胁，第 32 次死亡被青蛙群磨死。

## v0.1.0 — 2026-11-04（当前归档点）

首个可追溯归档：策略体（drive，无 AI 也能跑）+ 探索/生存/战斗/科技的基础闭环，
以及 REST 远程控制。下面是按主题归并的完整演变史。

### 基础架构（策略体 · 欲望清单 · 自强化）
| commit | 变更 |
|---|---|
| `6631141` | 初始提交：策略体(drive)+欲望清单+自强化L0+探全图+watchdog 的当前完整状态 |
| `859c01e` | 建立策略知识库 `knowledge/strategy/foods.md` + `agent/strategy.py` 查询层，吃食物决策查知识库 |
| `590ce1f` | 归档规范：play.json 运行时配置移出 git 跟踪（留 example 模板） |

### 探索与视野（探全图 · 沿海绕 · 看广动近）
| commit | 变更 |
|---|---|
| `f5ae079` | 修探索原地打转：动量精确分档（持续方向行扫）+ 探图记忆落盘（热重启不丢） |
| `2547eb6` | 探索主策略改为沿海绕圈：撞海贴海岸走一整圈，摸清大陆拓扑轮廓 |
| `123238d` | 修半岛尖卡死：沿海绕时连续撞墙也回撤内陆绕过尖角 |
| `c49bfe8` | 看得见地形：mod 采样周围 8 方向海陆（GetTileAtPoint=IMPASSABLE） |
| `20abfcc` | 探索去没视野的地方：视野圆覆盖(20格)记录已探区 + 往返扫描(割草机式)取代原路折返 |
| `b644fc0` | 看广动近：采样半径 20→60（威胁/资源看远）、掉落物就近 15 格、威胁感知 40 格反应 15 格 |

### 生存与食物（生火 · 烤食 · 储备 · 狩猎）
| commit | 变更 |
|---|---|
| `4167c2e` | 修折返+火把过早：路过采/捡半径收窄、火把只在夜晚点火 |
| `4b4c0e9` | 绿蘑菇回理智：防生吃(掉50理智)、理智低挖绿蘑菇+吃烤绿蘑菇(+15) |
| `328b96c` | 储备意识：金矿看到就挖、草枝底仓 40、木头 8、背包抓紧造 |
| `56c9a35` | 修四大生存缺陷：狩猎(打鸟得肉)、食物储备、火坑不依赖科技提前建家 |

### 战斗与威胁（kiting · 生物识别）
| commit | 变更 |
|---|---|
| `c7e7491` | 打狗 kiting：mod 加 kite 指令（打1走1循环），fight 技能改风筝打法 |
| `a3134ca` | 识别高脚鸟 tallbird 为威胁：threats 加 AGGRESSIVE 补充名单（护巢型无 hostile 标签） |

### 科技与建家（挖矿 · 金块 · 掉落物）
| commit | 变更 |
|---|---|
| `b8f2439` | 敲金子：mine 指令加 gold 参数专挖金矿 rock2 |
| `2021730` | 修挖矿/砍树掉落物捡不干净：新增 `_pickup_kind` 专门捡目标产物捡干净为止 |

### 运行与远程控制（面板 · REST · 进程守护）
| commit | 变更 |
|---|---|
| `11d5c4d` | 修死亡开下一局弹 cmd+暂停卡死：内核强制 pythonw、stop_agent 后台杀进程、残留 pid 作废 |
| `cd1f205` | 修死亡/取消勾选时面板卡死：内核重启也改后台线程异步执行 |
| `5b60c72` | REST 远程控制 AI：`/api/agent/start|stop|status`，面板注册为控制器 |
| `4c018d4` | REST 补全游戏控制端点：`/api/game/close|launch`（统一动作映射重构 do_POST） |

---

## 版本与回退约定

- **版本号** = git commit hash（`git rev-parse --short HEAD`）。重要里程碑打 tag。
- **回退**：`git checkout <hash> -- <文件>` 恢复单个文件；`git checkout <tag>` 回到整版。
- **运行时数据不入库**：`logs/`、`knowledge/interactions.jsonl`、`knowledge/experience.json`、
  `config/llm.json`、`config/play.json`、`memories/`、`experiments/` 均被 `.gitignore` 忽略。
- **提交规范**：一次 commit 一件事，message 说明"改了什么 + 为什么"（含根因），见上方历史。
