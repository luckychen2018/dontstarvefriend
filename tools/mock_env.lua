-- 模拟饥荒运行环境，用于在本地跑通 modmain.lua 的逻辑。
-- 只 mock mod 会触碰到的接口，目的是把"语法正确"升级为"逻辑能跑"。

GLOBAL = {}
local G = GLOBAL

-- GLOBAL 在真实游戏里就是 _G，标准库都在上面；mod 侧要靠 G.xxx 取回来
G.pcall = pcall
G.tonumber = tonumber
G.io = io
G.os = os
G.rawget = rawget

__printed = {}
__tasks = {}
__pushed_actions = {}
__cleared = 0
-- mod 对引擎类打的补丁（AddClassPostConstruct）。mock 里没有真实的
-- widget 类，只记录注册，供测试断言"补丁真的挂上了"。
__postconstructs = {}
function AddClassPostConstruct(classpath, fn)
    __postconstructs[classpath] = fn
end

local real_print = print
print = function(...)
    local parts = {}
    for i = 1, select("#", ...) do
        parts[#parts + 1] = tostring((select(i, ...)))
    end
    local line = table.concat(parts, "\t")
    table.insert(__printed, line)
    real_print("[mock] " .. line)
end

local function new_entity(prefab, x, z, comps, tags)
    local e = {
        prefab = prefab,
        components = comps or {},
        _tags = tags or {},
        Transform = {
            GetWorldPosition = function(self) return x, 0, z end,
        },
    }
    function e:IsValid() return true end
    function e:HasTag(t) return self._tags[t] == true end
    -- 砍树循环用 player:DoTaskInTime 排下一斧；真机 entityscript 自带
    function e:DoTaskInTime(t, fn)
        table.insert(__tasks, { interval = t, fn = fn })
        return fn
    end
    -- mod 在 attach_player 里监听死亡/血量事件，真实引擎每个实体都有这个方法
    function e:ListenForEvent(evt, fn)
        self._listeners = self._listeners or {}
        self._listeners[evt] = fn
    end
    -- 「停止」要取消排队中的动作。真机 entityscript:ClearBufferedAction 会 Fail 掉
    -- 当前 bufferedaction；mock 里记一笔，测试据此断言停止真的取消了动作。
    function e:ClearBufferedAction()
        __cleared = (__cleared or 0) + 1
        self.bufferedaction = nil
    end
    return e
end

__tree = new_entity("evergreen", 10.0, 5.0, {
    workable = { action = { id = "CHOP" }, workleft = 5 },
}, { tree = true })

__berry = new_entity("berrybush", 3.0, -2.0, {
    pickable = { canbepicked = true, product = "berries" },
    workable = { action = { id = "DIG" }, workleft = 1 },
}, {})

__grass = new_entity("grass", 2.0, 1.0, {
    pickable = { canbepicked = true, product = "cutgrass" },
}, {})

-- 已经采空的草丛：用来验证"会不会傻站着一遍遍采空草"
__grass_empty = new_entity("grass", 4.0, 1.0, {
    pickable = { canbepicked = false, product = "cutgrass" },
}, {})

__sapling = new_entity("sapling", -2.0, 2.0, {
    pickable = { canbepicked = true, product = "twigs" },
}, {})

-- 地上的掉落物（可拾取），和"草丛"是两件不同的事
__dropped_twigs = new_entity("twigs", 1.0, -1.0, {
    inventoryitem = { owner = nil },
}, {})

__campfire = new_entity("campfire", 1.5, 0.5, {
    cooker = {},
    burnable = {},
    fuel = { fuel = 30 },
}, {})

__all_entities = { __tree, __berry, __grass, __grass_empty, __sapling, __dropped_twigs, __campfire }

__time_scale = 1.0
__queried = {}

G.TheSim = {
    GetGameID = function(self) return "DST_MOCK" end,
    GetTimeScale = function(self) return __time_scale end,
    SetTimeScale = function(self, v) __time_scale = v end,
    QueryServer = function(self, url, cb, method)
        table.insert(__queried, tostring(method) .. " " .. tostring(url))
    end,
    FindEntities = function(self, x, y, z, r, must, cant)
        local out = {}
        for _, e in ipairs(__all_entities) do
            local ok = true
            if cant then
                for _, t in ipairs(cant) do
                    if e:HasTag(t) then ok = false end
                end
            end
            if ok then table.insert(out, e) end
        end
        return out
    end,
}

-- 单机版没有 TheNet，故意不提供，用来验证 game_flavor 判定
G.TheNet = nil

G.EQUIPSLOTS = { HANDS = "hands" }
G.KEY_F8 = 1
G.KEY_F9 = 2
G.KEY_F10 = 3
G.Vector3 = function(x, y, z)
    local v = { x = x or 0, y = y or 0, z = z or 0 }
    return setmetatable(v, {
        __add = function(a, b) return G.Vector3(a.x + b.x, a.y + b.y, a.z + b.z) end,
        __sub = function(a, b) return G.Vector3(a.x - b.x, a.y - b.y, a.z - b.z) end,
    })
end

G.ACTIONS = {
    CHOP = { id = "CHOP", distance = 1.75 },
    PICK = { id = "PICK" },
    PICKUP = { id = "PICKUP" },
    COOK = { id = "COOK" },
    EAT = { id = "EAT" },
    BUILD = { id = "BUILD" },
    DIG = { id = "DIG" },
    WALKTO = { id = "WALKTO" },
    EQUIP = { id = "EQUIP" },
}

G.BufferedAction = function(doer, target, action, invobject, pos, recipe)
    return { doer = doer, target = target, action = action, invobject = invobject, pos = pos, recipe = recipe }
end

-- 开下一局（重试流程）的桩。真实引擎里 DeleteSlot 是异步的、StartNextInstance
-- 会触发世界重载；mock 里同步触发回调并记录参数，供测试断言"走的是重试流程、
-- 不是手写 StartSurvivalMode({})"。
G.RESET_ACTION = { LOAD_FRONTEND = 0, LOAD_SLOT = 1, DO_DEMO = 2 }
__newgame = { deleteslot_calls = 0, deleteslot_save_options = nil, startnext_params = nil }
G.SaveGameIndex = {
    GetCurrentSaveSlot = function() return 1 end,
    DeleteSlot = function(self, slot, cb, save_options)
        __newgame.deleteslot_calls = __newgame.deleteslot_calls + 1
        __newgame.deleteslot_save_options = save_options
        if cb then cb() end
    end,
}
G.StartNextInstance = function(params)
    __newgame.startnext_params = params
end

-- 配方与空地查找：真实游戏里分别来自 recipe.lua 和 simutil.lua
-- 配方表。mod 现在**所有**合成（含火把/斧头）都走引擎 MakeRecipe，
-- 所以 mock 也必须给出这几条配方，否则测的就不是真实路径。
local MOCK_RECIPES = {
    campfire = {
        name = "campfire", product = "campfire",
        placer = "campfire_placer",
        ingredients = { { type = "cutgrass", amount = 3 }, { type = "log", amount = 2 } },
        distance = 2.5,
    },
    torch = {
        name = "torch", product = "torch",
        ingredients = { { type = "cutgrass", amount = 2 }, { type = "twigs", amount = 2 } },
    },
    axe = {
        name = "axe", product = "axe",
        ingredients = { { type = "twigs", amount = 1 }, { type = "flint", amount = 1 } },
    },
}

G.GetRecipe = function(name)
    return MOCK_RECIPES[name]
end

G.FindWalkableOffset = function(pos, angle, radius, attempts)
    return G.Vector3(0, 0, -(radius or 2.5))
end

-- 动作是"同一个对象"而不是"同名对象"：游戏里比较的是引用
__tree.components.workable.action = G.ACTIONS.CHOP
__berry.components.workable.action = G.ACTIONS.DIG
G.json = nil

-- ---------------------------------------------------------------------------
-- 地图桩：单机版 TheWorld.Map
--
-- 迷雾位图 v2 完全建立在 Map 之上（GetSize / GetTileAtPoint），不补这个桩
-- fog.json 就永远写不出来，测的等于空气。
--
-- 坐标系按引擎源码：**世界坐标以地图中心为原点**
--   map/forest_map.lua:380  x = (tile_x - width/2.0) * TILE_SCALE
-- 所以 tile(0,0) 对应世界 (-w/2*4, -h/2*4)。桩必须照这个来，
-- 否则 mock 里"玩家在中心"和"玩家在角落"看起来一样，居中 bug 测不出来。
-- ---------------------------------------------------------------------------
G.GROUND = {
    IMPASSABLE = 1,     -- constants.lua:353，单机版的海/虚空
    GRASS = 2,
    DIRT = 3,
    ROCK = 4,
}

__map_w, __map_h = 200, 200          -- 地图 tile 尺寸（GetSize 返回的就是这个）

-- visited 位图（源 B 的假数据）。模拟"开局送的那圈视野"：
-- 引擎在玩家出生时会点亮周围一片，自建位图（只看玩家走过哪）看不见它。
-- 半径故意做得比自建揭示半径（8 tile）大，这样并集效果才验证得出来。
__visited = {}
local function __seed_visited()
    __visited = {}
    local cx, cz = __map_w / 2, __map_h / 2
    for tz = 0, __map_h - 1 do
        for tx = 0, __map_w - 1 do
            local dx, dz = tx + 0.5 - cx, tz + 0.5 - cz
            if dx * dx + dz * dz <= 20 * 20 then
                __visited[tz * __map_w + tx] = true
            end
        end
    end
end
__seed_visited()

-- 陆地形状：以地图中心为圆心、半径 55 tile 的圆是陆地，圈外是海。
-- 圆形岛对"海岸环线"最友好，也最容易断言（中心必陆、四角必海）。
local function __is_land_tile(tx, tz)
    local cx, cz = __map_w / 2, __map_h / 2
    local dx, dz = tx + 0.5 - cx, tz + 0.5 - cz
    return (dx * dx + dz * dz) <= 55 * 55
end

__map = {
    -- ★ GetSize 返回**多个值**不是表：
    --   mainfunctions.lua:606  w, h = ground.Map:GetSize()
    GetSize = function(self) return __map_w, __map_h end,

    GetTileAtPoint = function(self, x, y, z)
        __tileatpoint_calls = (__tileatpoint_calls or 0) + 1
        local tx = math.floor(x / 4 + __map_w / 2)
        local tz = math.floor(z / 4 + __map_h / 2)
        if __is_land_tile(tx, tz) then return G.GROUND.GRASS end
        return G.GROUND.IMPASSABLE
    end,

    -- 同样返回多值（ambientsoundmixer.lua:259 / locomotor.lua:424 都是 x, y = ...）
    GetTileCoordsAtPoint = function(self, x, y, z)
        return math.floor(x / 4 + __map_w / 2), math.floor(z / 4 + __map_h / 2)
    end,

    GetTile = function(self, tx, tz)
        if __is_land_tile(tx, tz) then return G.GROUND.GRASS end
        return G.GROUND.IMPASSABLE
    end,

    -- 源 B：引擎的"这格访问过没"。
    -- 桩只实现 (x, z) 两参签名——这正是要做的事：让 mod 的探测脚本
    -- 靠"脚下必然已访问"判准去挑签名，其它签名必须自然落选。
    TileVisited = function(self, x, z)
        __tilevisited_calls = (__tilevisited_calls or 0) + 1
        if z == nil then return nil end       -- 单参（索引）签名：不支持
        local tx, tz = math.floor(x), math.floor(z)
        if tx < 0 or tz < 0 or tx >= __map_w or tz >= __map_h then return nil end
        return __visited[tz * __map_w + tx] == true
    end,

    GetNumVisitedTiles = function(self)
        local n = 0
        for _ in pairs(__visited) do n = n + 1 end
        return n
    end,

    -- 交叉验证用：注意 IsWater 收的是 tile 枚举值**不是坐标**
    -- （savegamepatcher.lua:137）。桩照这个语义实现，防止 mod 用错。
    IsLand = function(self, tileid, z)
        if z ~= nil then return nil end       -- 坐标签名不支持
        return tileid ~= nil and tileid ~= G.GROUND.IMPASSABLE
    end,
    IsWater = function(self, tileid)
        return tileid == G.GROUND.IMPASSABLE
    end,

    GetIslandAtPoint = function(self, x, y, z) return 1 end,
}

-- 模拟单机版：没有 TheWorld.state，世界信息挂在 clock / seasonmanager 上
G.TheWorld = {
    Map = __map,
    components = {
        clock = {
            GetNumCycles = function(self) return 3 end,
            IsDay = function(self) return true end,
            IsDusk = function(self) return false end,
            IsNight = function(self) return false end,
        },
        seasonmanager = {
            GetSeason = function(self) return "autumn" end,
        },
    },
    DoPeriodicTask = function(self, interval, fn)
        table.insert(__tasks, { interval = interval, fn = fn, periodic = true })
        return fn
    end,
    DoTaskInTime = function(self, t, fn)
        table.insert(__tasks, { interval = t, fn = fn })
        return fn
    end,
}

__player_ref = nil

-- 背包物品（单机版：物品本身就是实体，组件直接可读）
__axe = new_entity("axe", 0, 0, { equippable = {}, inventoryitem = { owner = "player" } })
__twigs_item = new_entity("twigs", 0, 0, { inventoryitem = { owner = "player" } })
__berries_item = new_entity("berries", 0, 0, {
    inventoryitem = { owner = "player" },
    cookable = { product = "cooked_berries" },
    -- foodtype / hungervalue 是 pick_food 挑食的依据，真机上 edible 组件就有这两个字段
    edible = {
        foodtype = "VEGGIE",
        hungervalue = 9.375,
        GetHunger = function(self) return 9.375 end,
    },
})
__log_item = new_entity("log", 0, 0, { inventoryitem = { owner = "player" } })
-- 草在真机上也有 edible 组件（ROUGHAGE 粗饲料）。留着它是为了守住一条回归：
-- 只检查"有没有 edible"就会把做火把的草当饭吃，那是真机发生过的事故。
__cutgrass_item = new_entity("cutgrass", 0, 0, {
    inventoryitem = { owner = "player" },
    edible = {
        foodtype = "ROUGHAGE",
        hungervalue = 10,
        GetHunger = function(self) return 10 end,
    },
})

local function inv_list()
    -- 每份材料单独占一格，贴近真实背包的堆叠形态
    return {
        __axe, __twigs_item, __berries_item,
        __log_item, __log_item,
        __cutgrass_item, __cutgrass_item, __cutgrass_item,
    }
end

local function inv_has(prefab, amount)
    local n = 0
    for _, it in ipairs(inv_list()) do
        if it.prefab == prefab then n = n + 1 end
    end
    return n >= (amount or 1)
end

-- 玩家实体（单机版形态：没有 replica，一切从 components 读）
local player = new_entity("wilson", 0.0, 0.0, {
    health = { currenthealth = 150, maxhealth = 150 },
    hunger = { current = 120, max = 150 },
    sanity = { current = 180, max = 200 },
    temperature = { current = 22.5 },
    inventory = {
        IsFull = function(self) return false end,
        GetEquippedItem = function(self, slot) return __axe end,
        GetItems = function(self) return inv_list() end,
        Has = function(self, prefab, amount) return inv_has(prefab, amount) end,
        Equip = function(self, item) table.insert(__pushed_actions, { kind = "equip", item = item.prefab }) end,
    },
    locomotor = {
        GoToPoint = function(self, pt, ba, run)
            table.insert(__pushed_actions, { kind = "goto", x = pt.x, z = pt.z })
        end,
        PushAction = function(self, ba, run)
            -- 真实引擎里 WALKTO 会在 PushAction 内部转成 GoToPoint(pos)
            if ba.action ~= nil and ba.action.id == "WALKTO" and ba.pos ~= nil then
                table.insert(__pushed_actions, { kind = "goto", x = ba.pos.x, z = ba.pos.z })
                return
            end
            -- 装备也要照真实流程走：BufferedAction 最终会落到 inventory:Equip。
            -- mod 现在就是用 BufferedAction 装备的（直接调 Equip 会让 HUD 崩），
            -- mock 必须跟上，否则测的是已经不存在的调用路径。
            if ba.action ~= nil and ba.action.id == "EQUIP" and ba.invobject ~= nil then
                table.insert(__pushed_actions, { kind = "equip", item = ba.invobject.prefab })
                return
            end
            -- CHOP 要真的扣 workleft：砍树循环靠 workleft<=0 收尾，
            -- 不扣的话循环会一直排下一斧（最多 30 斧）才停。
            if ba.action ~= nil and ba.action.id == "CHOP"
                and ba.target ~= nil and ba.target.components ~= nil
                and ba.target.components.workable ~= nil then
                local wk = ba.target.components.workable
                if wk.workleft ~= nil and wk.workleft > 0 then
                    wk.workleft = wk.workleft - 1
                end
            end
            table.insert(__pushed_actions, {
                kind = "push_action",
                action = ba.action.id,
                target = ba.target and ba.target.prefab or nil,
                invobject = ba.invobject and ba.invobject.prefab or nil,
            })
        end,
    },
}, { player = true })

player.components.builder = {
    inst = player,
    ingredientmod = 1,
    CanBuild = function(self, name)
        local r = MOCK_RECIPES[name]
        if r == nil then return false end
        for _, ing in ipairs(r.ingredients) do
            if not inv_has(ing.type, ing.amount) then return false end
        end
        return true
    end,
    CanBuildAtPoint = function(self, pt, recipe) return true end,
    MakeRecipe = function(self, recipe, pt, rot)
        -- 非建筑时引擎会自己把 pt 补成玩家位置；mock 里 pt 可能为 nil
        table.insert(__pushed_actions, {
            kind = "craft", name = recipe.name,
            x = pt and pt.x or nil, z = pt and pt.z or nil,
        })
        return true
    end,
}

function player:PushBufferedAction(ba)
    table.insert(__pushed_actions, {
        kind = "buffered",
        action = ba.action.id,
        target = ba.target and ba.target.prefab or nil,
    })
end

__player_ref = player
G.ThePlayer = nil
G.GetPlayer = function() return __player_ref end
G.GetWorld = function() return G.TheWorld end
G.TheInput = nil

-- ---------------------------------------------------------------------------
-- HUD 骨架：只搭 hud_report 会读到的字段
--
-- 初始状态故意做成"坏"的：物品栏自己 shown=false（被 Hide 过），槽位表是空的
-- （Rebuild 没跑过）。rehud 应该能把它修回 shown=true + slots>=1，
-- 这样 HUD 自愈这条路径才真的被测过，而不是等玩家报"背包栏又不见了"。
-- ---------------------------------------------------------------------------
__hud_rebuilds = 0
local hudroot = {
    GetPosition = function() return { Get = function() return 0, -16, 0 end } end,
}
local hud_inv = {
    name = "Inventory",
    shown = false,
    inv = {},
    equip = {},
    toprow = nil,
    rebuild_pending = false,
    root = hudroot,
    inst = { entity = { IsVisible = function() return false end } },
    Rebuild = function(self)
        __hud_rebuilds = __hud_rebuilds + 1
        self.inv = { {}, {}, {} }
        self.equip = { {}, {} }
        self.toprow = {}
    end,
    Refresh = function(self) end,
    Show = function(self)
        self.shown = true
        self.inst.entity.IsVisible = function() return true end
    end,
}
local hud_bottom = { name = "bottom_scale_root", shown = true }
hud_inv.parent = hud_bottom
player.HUD = {
    name = "HUD",
    shown = true,
    controls = { name = "controls", shown = true, inv = hud_inv },
}
__hud_inv = hud_inv

__game_init_cbs = {}
__player_init_cbs = {}

function AddGamePostInit(fn) table.insert(__game_init_cbs, fn) end
function AddPlayerPostInit(fn) table.insert(__player_init_cbs, fn) end

function __run_game_post_init()
    for _, fn in ipairs(__game_init_cbs) do fn() end
end

function __run_player_post_init()
    __player_ref = player
    for _, fn in ipairs(__player_init_cbs) do fn(player) end
end

function __run_tasks()
    -- 一次性任务（DoTaskInTime，如砍树的下一斧）跑完即移除；
    -- 周期任务（DoPeriodicTask，如采样/轮询）保留，每次触发一轮。
    -- 之前不清理，历史任务每次全量重跑——砍树循环一进测试，
    -- 挥斧动作就散不掉，"重复 seq 不执行"这类断言全被误判。
    local keep = {}
    local n = #__tasks
    for i = 1, n do
        local t = __tasks[i]
        local ok, err = pcall(t.fn)
        if not ok then
            table.insert(__printed, "[task-error] " .. tostring(err))
            real_print("[task-error] " .. tostring(err))
        end
        if t.periodic then
            table.insert(keep, t)
        end
    end
    __tasks = keep
end

-- 复刻 Klei 的白名单沙盒（见 data/scripts/mods.lua 的 CreateEnvironment）。
-- 关键点：pcall / io / os / tonumber 故意不提供，
-- 这样"mod 里直接用了标准库"这类错误会在本地就暴露，而不是等进了游戏才被禁用。
__modenv = {
    pairs = pairs,
    ipairs = ipairs,
    print = print,
    math = math,
    table = table,
    type = type,
    string = string,
    tostring = tostring,
    GLOBAL = G,
    MODROOT = __modroot or "experiments/",
    AddGamePostInit = AddGamePostInit,
    AddPlayerPostInit = AddPlayerPostInit,
    AddClassPostConstruct = AddClassPostConstruct,
}

function __run_modmain(src)
    local chunk, err = load(src, "modmain", "t", __modenv)
    if not chunk then error(err) end
    return chunk()
end
