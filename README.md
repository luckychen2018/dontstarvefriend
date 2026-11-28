# playStarve

饥荒（Don't Starve，单机版）AI 自动游玩可行性实验。

## 这个实验要回答什么

不验证"AI 能不能玩得好"，只验证底层通道是否成立。三个假设，缺任何一个，上层方案都不成立：

| 编号 | 假设 | 判读标准 |
|------|------|----------|
| H1 | Mod 能读到角色的结构化状态 | `state.json` 持续刷新，三围、坐标、周围实体字段正确 |
| H2 | 外部能指挥角色做语义动作 | 写入 `cmd.json` 后角色真的走过去 / 砍树 |
| H3 | 能改变游戏时钟 | `SetTimeScale` 生效，且要搞清暂停后定时器是否停摆 |

H3 是单机版的核心悬念：单机版可以真正暂停（`SetTimeScale(0)`），如果暂停期间 Mod 的定时器还能跑，就意味着能给 LLM 争取无限思考时间——这是单机版相对联机版最大的优势。但如果定时器跟着停摆，暂停就会切断通信、形成死锁，只能退而用低倍速。

## 为什么选单机版

| 维度 | 单机版 | 联机版 |
|------|--------|--------|
| 组件可读性 | 全部明文 `components`，无同步层 | 客户端只有 `replica` 投影 |
| 暂停 | `SetTimeScale(0)` 真暂停 | 服务器照跑，停不下来 |
| 脚本来源 | `data/scripts/` 明文 Lua，可直接读 | 打包容在 `scripts.zip` |
| mod API | `api_version = 6`，`GetPlayer()` 系 | `api_version = 10`，`ThePlayer` 系 |

代价是单机版生态和资料比联机版少，但对"能不能跑通"这个问题，单机版的干扰因素更少。

## 结构

```
probe/          游戏内 Lua Mod：感知上报 + 指令执行（兼容单机/联机两套 API）
agent/          Python 侧：文件桥接 + 规则策略 + 主循环
tools/          面板(console.py) + HTTP(serve.py) + 观察(observe.py) + 测试与工具
docs/           设计文档（架构、探索契约、知识库、LLM 层）
knowledge/      策略知识库（game 引擎数据 + strategy 玩法知识，md+json）
logs/           agent.log、events.jsonl、explore_trace.jsonl、死亡档案
experiments/    运行时交换/演练目录：离线 mock 的 state/cmd、lessons.json、fog.json
```

## 启动（唯一入口）

双击 `start-console.bat`（或 `python tools/console.py`）→ 弹出「AI 饥荒操作台」
tkinter 面板，同时内嵌 web 观察台 **http://127.0.0.1:8765/**。
两个视图读同一份 `logs/agent.log` 与 `state.json`，日志一致。

## 叠层（游戏画面上加一层透明窗）

双击 `start-overlay.bat`（或 `python tools/overlay.py --focus`）→ 一个

- 无边框、置顶、鼠标穿透、逐像素 alpha 的透明窗，压在游戏窗口之上；
- 每个实体一个矩形框 + 一行标签：名字 + 距离 + 动作 + 剩余（`常青树 12.3 砍剩 15`）；
- 左栏五块：**现在该干什么 / 旁边有什么 / 迷雾 / 海岸线 / 画面外**；
- 海岸线：Mod 在玩家 ±16 tile 内按 1-tile 精度查引擎地形（`coast.json`），
  overlay 用实体拟合出的单应投影把陆地/海的公共边画成青色线；全图 8-tile 粗地形
  负责给出"最近海 X格"的方向。数据来自引擎地形而不是截图猜颜色，黄昏/夜晚不漂。
- 顶栏一行自检：分辨率、帧率、画面内/外数量、数据龄（`state.json` 多久没更新）。

数据全部来自 Mod 上报的 `state.json`，坐标用 `TheSim:GetScreenPos` 逐帧换算，
所以人物一走、镜头一推，框跟着动；`--frames N` 只跑 N 帧自检、`--shot x.png` 存一张图。
叠层运行期间不改 Mod 采样；周期由操作台统一控制（0.5 / 0.3 / 0.1 秒）。
0.1s 档实测约 15Hz 写盘、30fps 绘制，`state.json` 新鲜度约 0.05s。

## 通道设计

`TheSim:QueryServer` 是游戏内置 REST 客户端，但只可靠支持 GET，传不了 POST body。所以走文件：

- 上行：Mod 每 2 秒覆盖写 `state.json`
- 下行：Agent 覆盖写 `cmd.json`，Mod 每 0.5 秒轮询
- 回执：Mod 执行后写 `ack.json`，用于测往返延迟

**交换区必须放在游戏目录内。** 游戏的 `io.open` 不是标准实现：带盘符的绝对路径一律返回
`invalid filepath`，只接受相对游戏目录的路径（工作目录是 `<游戏>/data`）。所以文件实际落在
`<游戏>/mods/aiprobe/`，Mod 侧用 `MODROOT` 拼路径，Python 侧用 `bridge.GAME_MOD_DIR` 对应。

另外三个必须绕开的坑：

| 现象 | 原因 | 解法 |
|------|------|------|
| `attempt to call global 'pcall' (a nil value)` | Mod 沙盒是白名单，只有 `pairs/ipairs/print/math/table/type/string/tostring/GLOBAL` | 从 `GLOBAL` 上显式取 `pcall/io/os/tonumber` |
| `variable 'ThePlayer' is not declared` | 单机版给 `_G` 装了严格模式，读不存在的全局会报错而非返回 nil | 用 `rawget` 读可能不存在的全局 |
| 背包永远是空数组 | `Inventory:GetItems()` 不传筛选函数时直接返回空表 | 传 `function() return true end` |
| `probe_log.txt` 从不生成 | 引擎不支持 `io.open` 的 `"a"` 追加模式 | 读回全文再整体写入 |
| `goto` 下发后角色一步不动 | 直接调 `locomotor:GoToPoint` 没有 bufferedaction，状态机不进 walk；第一段之后僵住 | 改发 `BufferedAction(player, nil, ACTIONS.WALKTO, nil, pos)` 给 `PushAction` |
| 拾取返回 `ok` 但背包没变 | 背包 15 格满了，`PICKUP` 照样"开始"但不进包 | 执行前查 `inv:IsFull()`，满包直接返回失败 |

文件通道零依赖、可离线复盘、不受 Lua 沙盒网络限制。链路验证通过后再换 WebSocket 也不迟。

## 感知：怎么"看到"地上的草

不靠截图，靠 `TheSim:FindEntities(x, 0, z, 半径, 必须标签, 排除标签)` 直接向引擎要实体列表，然后逐个读组件。每个实体输出成：

```json
{"prefab":"grass","dist":2.24,"x":2.0,"z":1.0,"caps":["pick"],
 "ready":true,"product":"cutgrass"}
```

- `prefab` 决定"这是什么"
- `caps` 决定"能对它做什么"（pick / work / pickup / cookstation …）
- `ready` 决定"现在做有没有意义"
- `product` 决定"做完得到什么"
- `work` 是树还剩几斧，`fresh` 是食物还剩多少秒腐烂

两个必须记住的坑：

1. **草丛、树苗身上没有 `pickable` 标签。** 用 `FindEntities(..., {"pickable"})` 永远搜不到东西，只能先全量取回再按 `components.pickable ~= nil` 过滤。
2. **标签比组件容易骗人。** 判断"能不能砍"要用 `workable.action == ACTIONS.CHOP`，而不是 `HasTag("tree")`——同一种树有多个 prefab 变体。

## 动作：怎么让它去捡草

所有动作都是"语义动作 + 目标实体"，不是像素点击：

| 指令 | 内部调用 | 说明 |
|------|----------|------|
| `cmd=gather kind=grass` | `BufferedAction(player, 草丛, ACTIONS.PICK)` | 采草，产物 cutgrass |
| `cmd=gather kind=twigs` | 同上，目标换成 sapling | 采树枝 |
| `cmd=pickup kind=twigs` | `ACTIONS.PICKUP` | 捡**地上掉的**树枝，和上面是两回事 |
| `cmd=chop` | `ACTIONS.CHOP` + `workable.action` 过滤 | 砍树 |
| `cmd=craft name=campfire` | `builder:MakeRecipe(recipe, pt)` | 生火（需 cutgrass×3 + log×2） |
| `cmd=cook kind=berries` | `BufferedAction(player, 火堆, ACTIONS.COOK, 浆果)` | 烤食物，目标必须是**点着的**火堆 |
| `cmd=eat kind=berries` | `ACTIONS.EAT` + invobject | 进食 |
| `cmd=equip name=axe` | `inventory:Equip(item)` | 装备工具 |

执行时统一走 `locomotor:PushAction(ba, true)`，**不是** `PushBufferedAction`。前者会先寻路、走到位再执行；后者只负责"做"，站着够不到就静默失败。这是这套方案里最容易踩的坑。

一条完整的"生存链"因此是：`gather grass ×3` → `chop`（拿 2 个 log）→ `craft campfire` → 夜里 `cook berries` → `eat`。

## 自主运行：agent 骨架

分层结构（每层只做一件事，上层改策略、下层执行动作）：

```
agent/drive.py     策略层   utility 打分（当前主力，纯规则、确定性）
agent/llm_brain.py 策略层   模型选意图（走 AI，无密钥时退回规则）
agent/arbiter.py   兜底     目标栈（llm_brain 无密钥时的确定性后备）
agent/skills.py    技能层   意图 → 动作序列，可被打断
      reflex       反射层   血少就跑、快饿死就吃
agent/recipes.py   知识     配方图：材料/科技门槛/依赖序（来自 knowledge/game）
agent/world.py     世界层   state.json 的语义封装
agent/lessons.py   归因     死因 → 哪一层该负责，跨局累积
agent/memory.py    记忆     events → memories/life_NN.jsonl
agent/persona.py   人格     traits → 数值偏置 + 台词库
agent/kernel.py    主循环   读状态 → 决策 → 执行 → 记录
```

```bash
python agent/kernel.py --check                  # 看一眼游戏状态
python agent/kernel.py                          # 真机自主运行，Ctrl+C 停
python tools/regress.py                         # 回归：mock 动作链 + 模型调用链
```

> 不再有离线模拟器。它曾是第三条回归腿，但它是手写的假引擎，跟真机偏差大到
> 自欺欺人，已移除。所有"活没活、学会没有"的结论，只看真机日志。

**一个容易忽略的字段**：`state.json` 的 `inventory` 是"每格一项"，一堆 20 根草只出现一次。
要数量必须读 `counts`（Mod 逐格按堆叠数量展开求和），否则"够不够生火"永远判断错。

## 跑起来

1. Steam 启动《饥荒》（单机版）
2. **建议新建一个世界**做实验——AI 会真的指挥角色乱跑、砍树，别拿主存档冒险
3. 进入世界后看日志有没有 `[AIPROBE]`，并确认 `experiments/state.json` 开始刷新
4. 启动决策侧：

```bash
python tools/send.py gather kind=grass --wait 3   # 手动点测单个动作
```

### 进世界的方式（手动）

**AI 不创建世界、也不自动载入世界。** 启动游戏后，由你在主菜单选存档、进世界，
再点面板上的「开始 AI」——它只做一件事：附到当前正在跑的那个角色身上。

以前这里有过两个"自动化"，都拆了，原因写在 `probe/modmain.lua` 里：

- `newgame`（删档重建）：调 `StartSurvivalMode(slot, "wilson", {}, cb, dlc)`，
  第三个参数是世界生成选项，空表会让 `tasks.lua` 丢掉 `ROGEnabled`/`level_type`，
  于是加载原版任务表却用巨人国关卡，`worldgen_main.lua:347` 拿 nil 崩，存档一起没了。
- `autoload.txt`（自动回档）：接管 `SaveIndex:Load` 跳过主菜单。档一旦坏掉，
  每次冷启动都自动栽进去，玩家连主菜单都出不来。

### 控制频率

状态默认 2 秒写一次，只够"观察"，不够"控制"——走 16 格只要 4 秒，2 秒采样意味着一段路只有两个反馈点，
卡住也看不出来。指挥前先发一条 `sample v=0.4` 把采样压到 0.4 秒，卡死判定才能成立。

命令：`sample v=0.4`（改采样间隔）、`stop`（立刻停下，换向前必须先停，否则旧目标还在生效）。

游戏内热键：

- `F8` 暂停 / 恢复（测 H3：暂停期间 state.json 还刷不刷新）
- `F9` 砍最近的一棵树（测 H2）
- `F10` 立即导出一次状态

## 静态校验

启动游戏前可以先跑，避免把时间浪费在语法错误上：

```bash
python tools/mock_test.py    # 用 mock 环境跑通 Mod 全部逻辑
```

`tools/kb.py` 用于查游戏内置配方/生物数据（已抽取到 `knowledge/game/*.json`）。

## 卸载实验

Mod 通过 `mods/modsettings.lua` 里的 `ForceEnableMod("aiprobe")` 强制加载。删除那一行即可，或用备份还原：

```
mods/modsettings.lua.bak_playstarve
```
