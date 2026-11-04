# 规则边界：不靠 mod 作弊

这是一条硬约束，优先于性能。**AI 只能做玩家用鼠标键盘能做的事。**

## 判据

一个操作合规，当且仅当：**它走的是引擎为玩家准备的动作通道，由引擎判定成功与否。**

```lua
-- 合规：和玩家点一下完全同一条路
perform(BufferedAction(player, target, G.ACTIONS.CHOP))
perform(BufferedAction(player, target, G.ACTIONS.ATTACK))
perform(BufferedAction(player, nil, G.ACTIONS.WALKTO, nil, pos))
builder:MakeRecipe(recipe, pt, rot)          -- 内部就是 BufferedAction(BUILD)
```

```lua
-- 不合规：绕开判定，直接改世界状态
inst = SpawnPrefab("torch"); inv:GiveItem(inst)   -- 凭空造物
inv:ConsumeByName("cutgrass", 3)                  -- 自己扣料
health:SetVal(100) / hunger:DoDelta(50)           -- 直接改数值
TheSim:SetTimeScale(0)                            -- 改游戏速度
```

差别不在于"结果像不像"，而在于**谁来判断合法性**。前者把意图交给引擎，
材料不够、科技没解锁、距离太远、目标不可达，引擎自己会拒绝；
后者是我先认定"应该能成"，再替引擎把结果写进去——一旦我的判断错了，
游戏规则就被绕过去了，而且看不出来。

## 已经移除的越界能力

| 能力 | 之前怎么做的 | 现在 |
|---|---|---|
| 合成火把/斧头 | `SpawnPrefab` + `GiveItem`，自己扣料（`craft_direct`） | `builder:MakeRecipe`，引擎校验材料与科技 |
| 改游戏速度 | `cmd=timescale` + F8 热键调 `SetTimeScale` | 已删除；mock 里有断言守着，回来就红 |
| 卸下装备 | 直调 `inv:Unequip` | `ACTIONS.UNEQUIP` 动作 |

## 为什么当初会走偏

`MakeRecipe` 造出可装备物品后会自动装备，而引擎的 `inventorybar.OnItemEquip`
（`inventorybar.lua:991`）没判空，会抛错并把物品栏刷新链打断。

当时的处理是"绕开它"——自己造物、自己入包。那是把**引擎的 bug 变成了我的特权**：
崩溃没了，但 AI 从此拥有了玩家没有的能力。

正确做法是给那个 bug 打补丁：

```lua
AddClassPostConstruct("widgets/inventorybar", function(self)
    local _old = self.OnItemEquip
    self.OnItemEquip = function(s, item, slot)
        if slot ~= nil and s.equip ~= nil and s.equip[slot] ~= nil then
            return _old(s, item, slot)
        end
        -- 槽位还没建好，跳过这次贴图刷新
    end
end)
```

补上之后，`MakeRecipe` 这条路就通了，作弊的理由也就不存在了。

## 仍然保留的"读"能力

读状态不是作弊：`FindEntities`、组件字段、背包内容，玩家自己也能看见
（虽然要一个个点）。区别在于**写**——所有写操作必须走动作。

## 视野缩放属于"展示设置"

`probe/modmain.lua` 里有一个 `ZOOM_TARGET`（默认 46），把镜头拉远，
方便看它在干什么。判定它合规的理由：

- 改变的是**画在哪**，不是世界状态：血量、饥饿、物品、怪物位置一个字节都没动。
- 玩家自己也能用滚轮缩放，只是引擎限制在 `mindist ~ maxdist`。
  我们只是把这个上限抬高。

**但要说清楚一件事**：拉远确实会看到更多地图，等于提前发现猎犬。
这在对局公平性上算优势。所以：
- 做"公平性对照 / 基线测试"时，把它关掉：`zoom d=0`
- 平时直播展示，开着更直观

代码里有个守卫：游戏切状态会自己改距离（`SGwilson` 里 `SetDistance(14/20)`），
所以每次采样顺带校正一次（最多 2 秒一次），不去硬顶每一帧。
