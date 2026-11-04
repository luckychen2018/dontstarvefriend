# 资源层：把游戏数据变成可查的表

## 为什么不是"塞进 prompt"

全量数据是 835 个 prefab、508 条配方、1988 个常量。塞进 prompt 既装不下，也会把注意力稀释掉。

所以做成两层：

```
knowledge/game/*.json     结构化数据（抽一次，随时查）
        ↑
   tools/kb.py            命令行查询（人用）
   agent/knowledge.py     给决策层用（代码查）
```

模型不需要"记住"饥荒，它需要的是**在需要用的时候能查到**。

## 分 DLC 存，不合并

游戏按 `scripts → DLC0001 → DLC0002 → DLC0003` 的顺序覆盖同名文件，实际加载哪套取决于存档类型。同一个 prefab 在三套里属性可能不同。

| 文件 | DLC | prefab | 配方 | 常量 |
|---|---|---|---|---|
| `base.json` | 巨人国 RoG | 253 | 160 | 1139 |
| `sw.json` | 海难 | 581 | 256 | 1669 |
| `hamlet.json` | 哈姆雷特 | 835 | 508 | 1988 |

合并成一个会把数字搞错——比如火把的燃料时长，两个 DLC 都是 75 秒，但别的属性不一定。

## 抽什么

每个 prefab 抽这几类，都是正则直接扫源码：

| 字段 | 来源 | 例子 |
|---|---|---|
| `components` | `AddComponent("x")` | torch → burnable/equippable/fueled/... |
| `tags` | `AddTag("x")` | hound → hostile/monster/scarytoprey |
| `max_health` | `health:SetMaxHealth(TUNING.X)` | hound → 150 |
| `combat` | `SetDefaultDamage` + `SetAttackPeriod` | hound → 20 伤害 / 2 秒 |
| `edible` | `edible.hungervalue` 等 | 食物三维 + 类型 |
| `workable` | `workable.action` + `workleft` | 树 → CHOP ×5 |
| `loot` | `AddChanceLoot` / `AddLoot` | 掉落表 |
| `regrow_sec` | `pickable.regentime` | 浆果丛再生时间 |

数值里的 `TUNING.X` 会被解析成实际数字；算不出来的（引用了函数调用）一律放弃——**宁可缺一条，不要给模型一个错数**。

## 怎么查

```bash
python tools/kb.py torch              # 一个 prefab 的全部信息
python tools/kb.py --recipe campfire  # 配方
python tools/kb.py --tune TORCH_FUEL  # 常量（模糊匹配）
python tools/kb.py --danger           # 按伤害排序的敌对生物
python tools/kb.py --food             # 按饱食度排序的食物
python tools/kb.py --grep berry       # 按名字搜
python tools/kb.py --stat             # 数据规模
python tools/kb.py --dlc base torch   # 换 DLC 查
```

## 已经接进决策层的地方

`llm_brain._fmt_near()` 会给附近的实体加标注：

```
hound 5格⚠20伤、berrybush 3格、grass 5格
```

依据是 `hostile` 标签 + `combat` 组件。只看 `combat` 不够——兔子也有 combat 组件，但不会主动咬人，那样会把整片草原都标成危险。

## 已知局限（下一步补）

1. **采集产物抽不全**：`grass.lua` 的产物是通过 `makefn(stage, art, product, ...)` 的函数参数传的，静态正则拿不到。现在 `berrybush` 没有 `picks` 字段。
2. **掉落表不全**：部分生物在函数里动态构造 loot，`AddLoot` 抓不到。
3. **代码构造的 prefab**（`MakeMeat(...)` 这类）只能抽到组件，抽不到细粒度数值。

补这些的思路是加"函数参数追踪"：先解析 `local function makefn(a, b, product, ...)` 的签名，再解析 `makefn("a","b","cutgrass")` 的调用，把参数代入。工作量比正则大一个量级，等真需要时再做。

## 重抽

```bash
python tools/extract_full.py            # 三个 DLC 全抽
python tools/extract_full.py --dlc sw   # 只抽一个
```

源码路径写死在 `extract_full.py` 顶部的 `GAME`。游戏更新后重跑一次即可。
