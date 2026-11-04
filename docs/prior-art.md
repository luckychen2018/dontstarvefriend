# 别人做到哪了，我们该抄什么

调研范围：所有公开可查的、让 AI 玩《饥荒》的实现，以及四个通用游戏 agent 框架。
代码都拉下来看过（`refs/`，已 gitignore），下面写的都是我读到的那一行，不是 README 转述。

---

## 一、先把成绩单摆出来

| 实现 | 方法 | 平均存活 | 场景 |
|---|---|---|---|
| **Artificial Wilson**（KingofTown/DS-AI） | 纯行为树，70+ 节点，5300 行 Lua | **8.9 天** | 单机版，禁怪物禁天灾，30 次均值 |
| FAtiMA-Walter（学生用 MCTS 改进） | MCTS，跑 2000 次迭代/20 秒 | ~5 天 | 同上 |
| FAtiMA-Walter（原版） | 19 条决策规则 + OCC 情绪模型 | **1.8 天** | 同上 |
| **PhyAgentOS**（2026） | 裸 LLM 直连 | **1.02 天** | 单机版，秋季第 0 天，10 局 |
| PhyAgentOS（加了外壳） | LLM + LESSONS.md/SKILL.md 固化 | **2.10 天** | 同上 |
| PADL 2025 ASP 方案 | 答案集编程做常识推理 | "超过新手" | 未给具体天数 |
| 我们 v1（规则版） | 扁平 if 链 + 技能层 | 模拟器 42 天（3/3 死亡） | **模拟器，非真机** |
| 我们 v2（策略器） | 目标栈 + 阶段树 | 模拟器 60 天+（0/3 死亡） | **模拟器，非真机** |

**上面两行加粗的数字，是整个调研里最重要的事实：**

行为树 8.9 天，裸 LLM 1.02 天，差 8.7 倍。

这不是"LLM 不够聪明"。PhyAgentOS 的死亡归因写得很清楚：**90% 的裸 LLM 死在第一天的黑夜**，死因是 Charlie（黑暗里的那只爪子）。也就是它白天该做的事都做了，只是没意识到"天黑前必须有光，否则 20 秒内必死"。

这是**知识问题，不是推理问题**。而知识可以被枚举、被验证、被写死。

所以第一个结论：

> 饥荒的存活曲线由**结构性先验**决定，不由推理能力决定。
> 把"活下去"交给模型现场推理，是最贵的错法。

---

## 二、逐个拆：能抄的和别抄的

### 1. KingofTown/DS-AI —— 最值得抄的一个

单机版，纯 Lua 行为树，和我们同一款游戏。它活 8.9 天靠的不是聪明，是四个结构：

**（a）阶段分离。** 它是 `WhileNode(IsDay)` / `IsDusk` / `IsNight` 三棵**独立的树**，不是一棵树里加 `if night`：

```lua
local day  = WhileNode(clock:IsDay(),  "IsDay",  PriorityNode{...}, .25)
local dusk = WhileNode(clock:IsDusk(), "IsDusk", PriorityNode{...}, .2)
local dusk2= WhileNode(clock:IsDusk() and MidwayThroughDusk(), "IsDusk2", ...)
local night= WhileNode(clock:IsNight(),"IsNight", ...)
```

连黄昏都被切成两半（前半段还允许干活，后半段必须回家）。理由很实在：**三种时段的失效方式不同**。白天犯错是"效率低"，夜晚犯错是"死"。混写在一棵链里，一个夜间分支插错位置，整晚都会执行白天的规则。

我们 v1 就真的这样了——夜晚的 `rest` 分支排在饥饿判断之前，它饿着肚子在火边坐了一整夜。修了一次，但根因是结构。

**（b）`IsBusy` 门控。** 每个采集分支都套 `IfNode(not IsBusy(inst))`。动作没做完就不重新决策。

这直接解决我们模拟里那个"决策空转"——失败的动作不消耗时间，于是同样的决策重复了 4000 次，日志刷屏、CPU 空转。

**（c）`gather list` + 搜索半径递增。**

```lua
IfNode(not IsBusy, "nothing_to_do",
    NotDecorator(ActionNode(function() return self:IncreaseSearchDistance() end)))
```

注意这个 `NotDecorator`：它包一个**必然失败**的动作，保证这一层永远不抢占，只产生副作用。找不到东西就扩大半径，到 `MAX_SEARCH_DISTANCE` 才换策略（找虫洞、换地方）。固定半径的表现是"在一小片空地里反复转圈"。

**（d）`ignore_list` 带坐标。** 不是"禁止砍树"，而是"这棵树在这个位置砍过，30 格内别再试"：

```lua
function Prioritizer:OnIgnoreList(prefab)
   for k,v in pairs(self.ignore_list[prefab].posTable) do
      if self.inst:GetDistanceSqToPoint(v) <= self.try_ignore_dist^2 then return true end
   end
end
```

这个比我们 v1 的"技能失败 3 次就封禁 40 轮"精确得多。我们的问题是**按技能名封禁**：某一丛草走不到，就把 `gather` 整个封了，然后饿死。

**别抄的部分**：它是纯反应式的，没有目标层。它不知道"我要建农场"，只会"看到草就薅"。做直播内容不够。

---

### 2. Cradle（BAAI）—— 接口值得抄，智能程度不值得

我原本以为这是最强的参考，读代码之后改主意了。

它的架构确实漂亮，六个模块：`InformationGathering` / `SelfReflection` / `TaskInference` / `ActionPlanning` / `SuccessDetection` / `SkillCuration`，有基类、有输入输出契约、有 `BasePlanner` 抽象。还有专门的 `stardew_planner.py`（星露谷，995 行）。

但每个模块内部都是同一件事：

```python
def __call__(self, input):
    message_prompts = self.llm_provider.assemble_prompt(template_str=self.template, params=input)
    response, info = self.llm_provider.create_completion(message_prompts)
    processed_response = parse_semi_formatted_text(response)
    return dict(flag=flag, input=input, res_dict=processed_response)
```

`SelfReflection`、`TaskInference`、`ActionPlanning`、`SuccessDetection` —— 四个类的 `__call__` 逐字相同，只有 prompt 模板不同。**所谓"自我反思"就是一次额外调用。**

更关键的是主循环：

```python
self.gm.pause_game()          # ← 每一步之前，暂停游戏
while not success:
    self.run_information_gathering()
    self.run_self_reflection()
    self.run_task_inference()
    self.run_skill_curation()
    self.run_action_planning()
```

**每步 5 次 LLM 调用，而且靠暂停游戏来争取时间。** RDR2 可以暂停，直播不能——画面一停，观众就走。这条路在我们这里直接堵死。

值得抄的是三样：
- **模块化的 IO 契约**（谁产出什么字段，谁消费什么字段）
- **`success_detection` 是独立模块**，不是内联判断——它得能回答"这一步到底做成了没有"
- **技能库的检索方式**：按任务描述做 embedding 检索 top-k 技能注入 prompt

---

### 3. dst-agent-brain —— 一个反面教材，但反得很有代表性

唯一一个直接做 DST 的 LLM 项目。用 ReAct + tool_use，mod 通过 HTTP POST 推感知、Python 端返回决策。

它的 `Task` 类是标准的 ReAct 循环，每次工具返回结果就递归：

```python
result = self.toolExecutor.executeTool(content_blocks)
if result and not self.abort_event.is_set():
    self.append_to_messages({"role": "user", "content": result})
    self._processStreamInternal()      # ← 递归，又一轮 LLM
```

问题有三个，都是结构性的：

1. **一个动作 = 至少一次 LLM 调用**（执行前一次，拿到结果后又一次）。饥荒白天约 8 分钟，按这个速度一整天只能做几十个动作。
2. **历史无限膨胀，靠 summarize 压缩**。`MAX_MESSAGE_LENGTH` 触发总结，产出"近期行动回顾/当前局势/下阶段目标"三段。这是**记忆压缩**，不是**经验积累**——总结完还是从零想，没有东西沉淀下来。
3. **没有反射层**。`Health` 只是 prompt 里的一个字段。模型想 5 秒，角色就站着挨打 5 秒。

它的感知也很浪费：把整个 Vision 数组塞进 prompt，每个实体带 GUID + 坐标 + 十来个布尔属性。几十个实体就是几千 token，而且大部分是"这丛草不可砍、不可挖、不可锤"这种废话。

---

### 4. PhyAgentOS —— 唯一的量化对照，指出了正确的分层位置

2026 年的论文，直接在 DST 上跑了 10 局。它的结论对我们最有价值，因为它做了**消融**：

| | 裸 LLM | + PhyAgentOS |
|---|---|---|
| 平均存活 | 1.02 天 | 2.10 天 |
| 活过第 3 天 | 0% | 30% |
| 死于黑暗 | 90% | 80% |

翻倍靠的是两个机制：`LESSONS.md`（把死因固化成规则）和 `SKILL.md`（把成功序列固化成技能），外加一个 `SessionVerifier` 做验收。

注意它的架构词：**"解耦认知规划与物理执行"**。这跟我们四层分层的判断一致，但它的实测给出了更有力的证据——**光有认知层不够，得有"把认知结果固化下来"的那一层**。

它自己也承认：80% 还是死于黑暗。说明那个固化机制还不够狠。

---

### 5. FAtiMA-DST —— 情绪模型对"好看"有用，对"活着"没用

里斯本大学的工作，把 FAtiMA 的 OCC 情绪评估模型接进 DST。19 条规则 + 情绪状态 + 自传体记忆 + 社会关系（Social Importance）。

成绩：1.8 天。比行为树差 5 倍。

但它的 MCTS 变体（学生做的）能到 5 天，代价是要**自己写一个 DST 世界模拟器**——因为游戏不提供"假设我这么做会怎样"的接口，MCTS 无法前向模拟。

这件事对我们是重要提醒：**MCTS/前向规划在饥荒里成本极高**，得先有个足够准的世界模型。短期内不值得碰。

但它的**情绪 / 社会关系层**恰恰是我们做直播需要的：`Social Importance` 管"愿不愿意听某个人的"，`Comme-il-Faut` 管社交惯例。做弹幕互动时，这套东西比我们自己拍脑袋设计"信任度"更系统。

---

### 6. PADL 2025 的 ASP 方案

用答案集编程（s(CASP)）写常识推理规则，Lua mod 把世界状态转成谓词事实，ASP 引擎算出最优动作。声称"超过新手玩家"，没给具体天数。

值得记一笔的理由：它证明了**逻辑规则 + 游戏状态**这条路在饥荒里是可行的，而且规则是可读、可审查、可解释的。对直播来说，"它为什么这么做"能讲出来，是好内容。

但工程上，给 Python 生态接一个 ASP 引擎、还要维护谓词映射，成本比直接写规则树高。

---

## 三、综合判断

把这六份实现叠起来看，能看出一个很清楚的分工：

```
存活 ← 结构（阶段树、门控、搜索半径、坐标记忆）
内容 ← 模型（目标选择、对话、临场反应）
积累 ← 固化（技能库、死亡归因）
```

**三者不能混。** 混在一起就会出现：模型在算"天黑前还有几秒该不该跑"，而它算的这 5 秒正是它死掉的原因。

具体到我们的策略器，v2 已经落实了四条：

| 抄自 | 结构 | 解决的 v1 问题 |
|---|---|---|
| DS-AI | 阶段树（day/dusk/night 三套候选） | 夜间分支排错位，饿着守夜 |
| DS-AI | 目标持有（Goal + ttl + 产出判死） | 每轮重新投票，采两个草就被打断 |
| DS-AI | 搜索半径递增 | 固定半径，在空地反复转圈 |
| PhyAgentOS | 死亡归因（下一步） | 死了不知道为什么死 |

**还没做的，也是接下来最该做的两件：**

1. **坐标级 ignore_list**（DS-AI 的 `prioritizer`）—— 现在还是按技能名封禁，粒度太粗。
2. ~~死亡归因~~ 已实现，见 `agent/lessons.py`。

---

## 三·五、换掉决策层之后的实测

> ⚠️ 下表数据来自已移除的离线模拟器（`tools/compare.py`），是手写假引擎的产物，
> 结论不可信，仅作历史留档。策略好坏一律以真机日志为准。

同一套技能层、同一套反射层、同一批世界种子，只换决策层（`tools/compare.py`）：

| 决策层 | 平均存活 | 死局 | 指令/轮 | 目标切换 |
|---|---|---|---|---|
| v1 扁平 if 链 | **42.0 天** | 3/3 | 1.53 | — |
| v2 目标栈 + 阶段树 | **61.0 天**（跑满未死） | 0/3 | 1.19 | 2351 |

三个种子全部从"39–46 天饿死"变成"跑满 60 天"。

**但有一栏是 v2 更差的：指令/轮 1.19 vs 1.53。** 它每轮产出的动作更少，因为
目标切换更频繁（约 39 次/天）。所以 v2 不是"更高效"，而是"更不容易走进死路"。

这个区别重要：v1 的指令/轮 1.53 是靠"一条 if 链闷头干到底"堆出来的，代价是
一旦方向错了，它会把一整天高效地用在错的地方。v2 宁可多换几次念头。

而 v1 的死因归因很能说明问题——`strategy`，背包里 20 草、20 枝、20 燧石，**食物 0**：

```
死因：starvation · 责任层：strategy · 存粮断了，采集安排得不够
```

它不是采不到，是被"攒材料"的规则挤掉了。**规则之间互相覆盖**，这正是加规则
解决规则冲突的必然结局。

---

## 四、LLM 该放在哪

不是"要不要用 LLM"，是**放在哪一层**。根据上面的证据，答案很明确：

| 层 | 谁做 | 多久一次 | 理由 |
|---|---|---|---|
| 反射（保命） | Lua | 100ms | 等模型 = 死 |
| 战术（怎么做到） | 规则/技能 | 1–3s | 已验路径，不需要推理 |
| 策略（做什么） | **LLM** | 30–60s 或事件触发 | 需要取舍、需要"想干点有意思的" |
| 说话 | **LLM** | 事件触发 | 唯一的自由文本出口 |

LLM 的输出必须是**从枚举里选目标**，不是自由文本命令：

```json
{"goal": "stockpile", "params": {"item": "log", "qty": 20},
 "why": "入冬前得攒够木头", "say": "二十根。够烧一阵了。"}
```

不能让模型输出坐标。它会在关键时刻编一个走不到的点——这是 Voyager 论文里明确记载的失败模式之一（"code writer sometimes uses invalid game logic"）。

而且每 30–60 秒一次调用，正好落在直播的节奏上：观众看到的不是延迟，是**主播在想**。中间那几十秒由战术层填满（继续做上个计划），再配一句过渡台词。

---

## 参考

- KingofTown/DS-AI — <https://github.com/KingofTown/DS-AI>（单机版行为树，5297 行 Lua）
- BAAI-Agents/Cradle — <https://github.com/BAAI-Agents/Cradle>（`cradle/planner/planner.py`）
- johnturner108/dst-agent-brain — <https://github.com/johnturner108/dst-agent-brain>（`src/core/task.py`）
- PhyAgentOS — arXiv:2607.16636（DST 对照实验在 5.1.4 节）
- FAtiMA-DST — Almeida 硕士论文 + FAtiMA Toolkit 论文 arXiv:2103.03020
- ASP 方案 — PADL 2025, "Automated Playing of Survival Video Games with Commonsense Reasoning"
- Voyager — arXiv:2305.16291（技能库与自我验证消融）
