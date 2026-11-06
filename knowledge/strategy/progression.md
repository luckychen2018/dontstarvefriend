# 生存推进链（打蜘蛛 → 怪物肉 → 锅 → 肉丸）

> 数据源：游戏源码 `data/scripts/preparedfoods.lua`、`actions.lua`、
> `prefabs/spider.lua`、`prefabs/cookpot.lua`、`constants.lua`、
> `knowledge/game/base.json`（recipes）。**不靠印象**。
>
> 用户 2026-11-06 17:31 定调：「花不要捡太多。要打蜘蛛获取肉。
> 然后做肉丸吃。」以及前一条「边看边升级一本→二本→带二本去蛛网边
> 放下火坑/肉架/锅」。

## 1. 花：够造花环就停，不是越多越好

- `flowerhat` = **12 片 petals**（`base.json`，tech=NONE）。花环戴上持续回理智。
- 花瓣生吃 1 饱食 / **-5 理智**（`FOODS.petals`），不是食物；`drive.FOOD_PRODUCTS`
  早就把它排除在食物外。
- ★ **上限 = 12**：攒到 12 立刻造花环，超过 12 的部分是纯占格。
  真机 17:32 背包 `petals:3 + petals_evil:2 + flowerhat:1` —— 已经有花环了
  还在捡花瓣，就是「捡太多」。
- `petals_evil`（恶之花）**不能造花环**，是另一种物品，别当花瓣囤。

## 2. 打蜘蛛：稳定肉源，且是"要素"

- 蜘蛛 `spider` 掉落（`prefabs/spider.lua:158-160`）：
  `monstermeat`(1)、`silk`(.5)、`spidergland`(.5)。
- 蜘蛛是 `hostile`（`world.py` 已识别），**该主动打**，不是绕着走。
  但蜘蛛成群、有蜘蛛巢会刷，硬拼会掉血——要先有长矛+护甲，或打1走1。
- 怪物肉 `monstermeat` **生吃 -20 血 / -15 智，烤熟仍掉理智**
  （`FOODS`），**绝对不能直接吃**。唯一正确用途是**下锅**。
- 蛛丝 `silk` → 帐篷/钓竿/高礼帽/捕鸟陷阱；蛛腺 `spidergland` → 回血药膏
  `healingsalve`（2灰+1石+1蛛腺，需一本）。这两样是打蜘蛛的附加收益。

## 3. 肉丸：锅的产物，不是 craft 配方

- `base.json` 的 recipes 里**没有** `meatballs` —— 它不是配方。
- 真值在 `preparedfoods.lua:148`：
  ```
  meatballs = {
      test = function(cooker, names, tags)
          return tags.meat and not tags.inedible
      end,
      priority = -1,
      foodtype = "MEAT",
      hunger = TUNING.CALORIES_SMALL*5,   -- 62.5 饱食
      cooktime = .75,
  }
  ```
  即：**任意 ≥1 份肉（含怪物肉）+ 不能有不可食用物（inedible）** → 肉丸。
  优先吃肉丸而不是生吃怪物肉，是把 -20 血 / -15 智变成 +62.5 饱食的关键。
- ★ **锅 ≠ 火堆**：
  - `campfire`/`firepit` 有 `cooker` 组件，`ACTIONS.COOK` 走
    `CookItem(单个食材)` → 直接出熟食（`actions.lua:486`）。
  - `cookpot` 有 `stewer` 组件、`container.type="cooker"`（`cookpot.lua:240`），
    但**不是 `cooker` 组件**。需要往 4 个格子投料，再 `StartCooking()`
    （`actions.lua:500` 的 `elseif act.target.components.stewer` 分支）。
  - 所以现有 mod 的 `do_cook`（`nearest(cooker~=nil)`）**找不到锅**，
    也不能一次投 4 格。要新增 `cookpot` 指令（改 mod，须重启游戏）。
- 锅配方 `cookpot` = 3 石砖 + 6 木炭 + 6 枝，需 **SCIENCE_ONE**（先有一本）。

## 4. 火坑 / 肉架

- `firepit` = 2 木 + 12 石，tech=NONE（用户说的「石头火区」）。
  营火 `campfire` = 3 草 + 2 木，是临时火堆；火坑是永久光源，过夜更省。
- `meatrack`（肉架/晾肉架）在 `base.json` recipes 里存在，但**本知识库
  未抽取其配方详情**；`dryingrack` 这个名字无配方。用户说的「肉架」
  按 `meatrack` 处理，具体配方待从源码补，不臆测。

## 5. 科技链（与「边看边升级」）

| 步 | 配方 | 材料 | 门槛 |
|---|---|---|---|
| 1 一本 | `researchlab` (prefab `sciencemachine`) | 1金+4木+4石 | NONE |
| 2 长矛 | `spear` | 2枝+1绳+1燧石 | SCIENCE_ONE |
| 3 草甲 | `armor_grass` | （知识库缺配方，待补） | — |
| 4 二本 | `researchlab2` (prefab `alchemymachine`) | 4木板+2石砖+2晶体管 | SCIENCE_ONE |
| 5 锅 | `cookpot` | 3石砖+6木炭+6枝 | SCIENCE_ONE |
| 6 火坑 | `firepit` | 2木+12石 | NONE |

- 二本是**放置型建筑**：在一本旁边造好，走到蛛网边再放下。
- 长矛必须先有一本；`drive.WEAPONS` 里列了 spear 却没有「造长矛」的
  Option —— 这是「不会造长矛、拿斧头挨打」的根因。

## 6. 「什么区域做什么事」（片区，来自 constants.lua:350）

`GROUND` 编号：1 IMPASSABLE(海) / 2 ROAD / 3 ROCKY / 4 DIRT /
5 SAVANNA / 6 GRASS / 7 FOREST / 8 MARSH / 9 WEB。
`state.json` 的 `ground.tiles` 已含 `方向@半径:tile值`（例如 `:3` = ROCKY），
但目前只用来判海/陆，没解析成片区。

| 片区 | 该做的事 |
|---|---|
| ROCKY(3) | 挖矿（rock1/rock2 掉石/金/燧），把一本/火坑的石头凑齐 |
| SAVANNA(5) | 采草、找兔子洞放陷阱、找牛 |
| GRASS(6) | 采草/树枝/浆果/胡萝卜，采花（≤12 就停） |
| FOREST(7) | 砍树（需斧头）、找蜘蛛巢（打蜘蛛得怪物肉→肉丸） |
| MARSH(8) | 触手/鱼人/芦苇；**别在这打硬仗**，路过收芦苇就走 |
| WEB(9) | 蜘蛛巢区：**目标是打蜘蛛、捡蛛丝/蛛腺/怪物肉**，建家点候选 |

★ 片区判定必须**多点投票**：`tiles` 是沿射线逐半径的采样，单个 `:3`
只说明「那个方向 2 格处是 ROCKY」，不代表脚下。混铺/道路/噪声地皮会误判。
