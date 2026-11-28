-- AI Probe: 饥荒 AI 化可行性探针
-- 目的不是"玩"，而是把感知 / 动作 / 时钟三类接口逐个打点，
-- 用真实运行结果回答"这条路能不能走"。

-- 能直接吃的采集产物。饥荒里作物没有统一 tag，只能列清单。
local FOOD_PRODUCTS = {
    berries = true, berries_juicy = true, carrot = true, corn = true,
    pumpkin = true, eggplant = true, dragonfruit = true, pomegranate = true,
    durian = true, mushroom = true, red_cap = true, green_cap = true,
    blue_cap = true, cactus_flower = true, lichen = true, petals = true,
}

local PROBE_VERSION = "0.1.0"
local TAG = "[AIPROBE]"
-- 20 不是 10 的翻倍炫技：Python 侧的威胁判断按“hound 10格/秒 × 采样滞后”
-- 需要 ~18 格的提前量。感知只有 10 的话，上层一切“提前逃跑”都是空话——
-- 看见它的时候它已经在脸上了。代价是 state.json 变大，实体截断在 30 个兜着。
-- 感知半径（看广）：像真人一样看得很远，威胁、资源在 60 格内都看得见。
-- 之前是 20，等于只盯着眼前一小圈，高脚鸟/猎犬到了 20 格内才被看到，
-- 远处的资源点、威胁全都不知道。
local RADIUS = 60
-- 操作半径（动近）：掉落物只捡近处的。捡木头/金块就捡最近几个，不跑远。
local ACTION_RADIUS = 15
local SAMPLE_INTERVAL = 2.0

-- 引擎的 io.open 不是标准实现：带盘符的绝对路径一律返回 "invalid filepath"，
-- 只接受游戏目录内的相对路径（工作目录是 <游戏>/data）。
-- MODROOT 由 Mod 环境提供，值是 "../mods/aiprobe/"，
-- 所以状态交换区就放在 Mod 自己目录下，Python 侧按绝对路径去读即可。
-- ============================================================
-- 规则边界（硬约束，优先于性能）
--
-- 这个 mod 只做两件事：读状态、把玩家的意图翻译成引擎动作。
-- **绝不替引擎做判定**：不凭空造物、不自己扣材料、不改血量饥饿时间。
-- 所有写操作都走 BufferedAction / MakeRecipe——和玩家点鼠标同一条路，
-- 材料不够、科技没解锁、距离太远，由引擎拒绝，不由我判断。
--
-- 判据一句话：谁来判断"这次操作是否合法"？是引擎，不是我。
-- 详见 docs/rules.md。
-- ============================================================
local EXCHANGE = MODROOT or "./"
local STATE_PATH = EXCHANGE .. "state.json"
local LOG_PATH = EXCHANGE .. "probe_log.txt"

local G = GLOBAL

-- Klei 的 Mod 沙盒是白名单环境（mods.lua 里硬编码的那个 env 表），
-- 只提供 pairs / ipairs / print / math / table / type / string / tostring / GLOBAL。
-- pcall、io、os、tonumber 这些统统不在里面，直接用就是 nil，
-- 而且报错会出现在"加载阶段"，整个 Mod 会被游戏直接禁用。
-- 所以必须显式从 GLOBAL 上把它们摘下来，变成模块内的局部量。
local pcall = G.pcall
local tonumber = G.tonumber
local io = G.io
local os = G.os
local rawget = G.rawget
-- next 同样不在白名单里。它不在"常用"名单上，很容易漏，
-- 漏了就是运行时 attempt to call global 'next' (a nil value)。
local next = G.next
-- select 也不在。它被用在"取 Transform:GetWorldPosition 的第 N 个返回值"里，
-- 唯独在被打的事件监听器里触发——天黑 grue 一攻击就炸，游戏直接退出。
local select = G.select

-- 世界实例标识：重开世界会重新加载 mod，BOOT 必然变。
-- Python 靠它确认"新世界真的起来了"——靠天数猜是不行的：
-- 死在第 1 天和活到第 1 天，天数一模一样。
-- 必须放在 os 摘下来之后：这一行之前 os 还是全局变量，而沙盒里它是 nil。
local BOOT = (os ~= nil and os.time ~= nil and os.time()) or 0

-- ============================================================
-- 引擎 bug 补丁：inventorybar 的装备事件不判空
--
-- widgets/inventorybar.lua 里 OnItemUnequip / OnItemLose 都有判空，
-- 唯独 OnItemEquip 直接 self.equip[slot]:SetTile(item)。
-- 而 self.equip 在 Rebuild 时会先清空再重建（:144），装备事件只要
-- 落在这个间隙，对应槽位还不存在，就抛
--   inventorybar.lua:991: attempt to index field '?' (a nil value)
--
-- 这个错被动作外层的 pcall 吃掉：游戏不崩，但物品栏的刷新链
-- 中途断掉——表现就是"物品栏不见了"，日志里却没有崩溃记录。
-- AI 每次造完工具都会立刻装备，所以必踩。
-- ============================================================
AddClassPostConstruct("widgets/inventorybar", function(self)
    local _old = self.OnItemEquip
    self.OnItemEquip = function(s, item, slot)
        if s ~= nil and s.equip ~= nil and slot ~= nil and s.equip[slot] ~= nil then
            return _old(s, item, slot)
        end
        -- 槽位还没建好：这次刷新放弃，等 Rebuild 完成后自然恢复。
        -- 只损失一次贴图更新，好过把整个物品栏弄挂。
    end
end)

-- 单机版给 _G 装了严格模式：读未声明的全局会抛
-- "variable 'X' is not declared"，而不是返回 nil。
-- 跨版本兼容要判断"某个全局在不在"，只能用 rawget 绕过它的 __index。
local function gv(name)
    local ok, v = pcall(rawget, G, name)
    if ok then return v end
    return nil
end

-- ============================================================
-- 引擎 bug：StartNextInstance 会因为严格模式 _G 直接抛错，换世界永远失败
--
-- mainfunctions.lua:872 里 StartNextInstance 第一件事就是读全局
-- `LOADED_CHARACTER`：
--
--     function StartNextInstance(in_params, send_stats)
--         ...
--         if LOADED_CHARACTER then ...
--
-- 而 `LOADED_CHARACTER` 只在 gamelogic.lua:44 被赋过值（`= nil`），
-- 那是**进过一次世界之后**才会执行的脚本。单机版又给 _G 装了严格模式：
-- 读一个**从未声明**的全局会抛 "variable 'LOADED_CHARACTER' is not declared"，
-- 而不是返回 nil。
--
-- 于是冷启动停在主菜单时（gamelogic 没跑过）调 StartNextInstance，必然抛错：
--     autoload：StartNextInstance ok=false
--       err=...mainfunctions.lua:872: variable 'LOADED_CHARACTER' is not declared
-- 换世界的整条链（autoload / loadgame / newgame 死亡重试）在最需要它的
-- 场景下 100% 失效——而那个场景恰好就是"AI 死光了、需要自动开下一局"。
--
-- 修法：调用 StartNextInstance 之前，用引擎自带的 `global(...)`
-- （strict.lua 提供的官方声明 API，把名字塞进 `mt.__declared`）把这几个
-- 全局先声明掉，再补一个 nil 值。引擎读到的就是它期望的 nil，不会抛错。
--
-- ★ 为什么不能只 `rawset(G, name, nil)`：Lua 里给 nil 赋值等于**删键**，
--   `mt.__index` 仍会判定"未声明"并抛错。必须先声明（进 __declared），
--   值才允许为 nil。这是 strict.lua 的设计。
-- ★ 这不是作弊：只补声明 + nil，值域跟 gamelogic.lua:44 完全一致，
--   不改变任何游戏状态，也不绕过任何判定。
-- ============================================================
local ENGINE_GLOBALS = { "LOADED_CHARACTER" }

local function declare_engine_globals()
    local g = gv("global")            -- strict.lua 导出的声明函数
    if g ~= nil then
        -- ★ 不能写 `pcall(g, unpack(ENGINE_GLOBALS))`：unpack 不在 mod 沙盒
        -- 白名单里（只有 pcall/io/os/tonumber/rawget/next/select/pairs/ipairs），
        -- 求值 unpack 那一行当场抛 "attempt to call a nil value (global
        -- 'unpack')"，把整个 do_load 炸掉——真机表现就是日志停在"延迟检查"、
        -- 永远看不到 "StartNextInstance ok="。逐个调才安全。
        for _, n in ipairs(ENGINE_GLOBALS) do
            pcall(g, n)
        end
        return
    end
    -- 老版本没有 global()：退回直接改 __declared 表。
    -- ★ getmetatable 同样不在白名单，必须从 G 上取，直接写会抛
    -- "variable 'getmetatable' is not declared"。
    pcall(function()
        local gm = G.getmetatable
        if gm == nil then return end
        local mt = gm(G)
        if mt ~= nil and mt.__declared ~= nil then
            for _, n in ipairs(ENGINE_GLOBALS) do mt.__declared[n] = true end
        end
    end)
end

local player = nil
-- 前置声明：execute_command 里要调用它，但定义在文件末尾附近
local start_sampling = nil
local sample_count = 0
-- 迷雾位图增量维护（真函数定义在文件后段"迷雾位图 v2"一节）。
-- 这里先声明成 nil：sample_state 在它之前定义，靠这个 local 的 upvalue
-- 拿到后面赋值的真函数。写成 local function 会解析成全局，运行期 nil。
local fog_step = nil
-- 海岸线识别（真函数定义在"海岸线识别"一节）。sample_state 先声明后调用。
local coast_step = nil

---------------------------------------------------------------------------
-- 基础工具
---------------------------------------------------------------------------

local append_log

local function log(fmt, ...)
    local ok, msg = pcall(string.format, fmt, ...)
    if not ok then msg = tostring(fmt) end
    print(TAG .. " " .. msg)
    if append_log ~= nil then append_log(msg) end
end

local function num(v, digits)
    if v == nil then return "null" end
    if type(v) ~= "number" then return "null" end
    if v ~= v then return "null" end
    return string.format("%." .. tostring(digits or 2) .. "f", v)
end

local function esc(s)
    s = tostring(s)
    s = s:gsub("\\", "\\\\")
    s = s:gsub('"', '\\"')
    s = s:gsub("\n", " ")
    s = s:gsub("\r", " ")
    s = s:gsub("\t", " ")
    return s
end

local function str(s)
    if s == nil then return "null" end
    return '"' .. esc(s) .. '"'
end

local function bool(v)
    if v == nil then return "null" end
    return v and "true" or "false"
end

-- 每次调用都独立 pcall，保证单点失败不污染整条链路
local function safe(fn, default)
    local ok, v = pcall(fn)
    if ok and v ~= nil then return v end
    return default
end

---------------------------------------------------------------------------
-- 版本兼容层
-- 单机版 Don't Starve 与联机版 DST 的全局接口不一样：
--   单机版: GetPlayer() / GetWorld() / components.clock / components.seasonmanager
--   联机版: ThePlayer / TheWorld / TheWorld.state
-- 而且单机版没有 replica 层，组件必须直接从 components 读。
---------------------------------------------------------------------------

local function get_player()
    local p = gv("ThePlayer")
    if p ~= nil then return p end
    local f = gv("GetPlayer")
    if f ~= nil then return safe(f, nil) end
    return nil
end

local function get_world()
    local w = gv("TheWorld")
    if w ~= nil then return w end
    local f = gv("GetWorld")
    if f ~= nil then return safe(f, nil) end
    return nil
end

local function get_inv(p)
    if p == nil then return nil end
    if p.components ~= nil and p.components.inventory ~= nil then
        return p.components.inventory
    end
    if p.replica ~= nil and p.replica.inventory ~= nil then
        return p.replica.inventory
    end
    return nil
end

-- 世界时间信息：两条路径都试，谁有值用谁
local function world_info()
    local info = { day = nil, phase = "?", season = "?", is_day = nil, temperature = nil }
    local w = get_world()
    if w == nil then return info end

    if w.state ~= nil then
        info.day = w.state.cycles
        info.phase = w.state.phase
        info.season = w.state.season
        info.is_day = w.state.isday
        info.temperature = w.state.temperature
        return info
    end

    local clock = safe(function() return w.components.clock end, nil)
    if clock ~= nil then
        info.day = safe(function() return clock:GetNumCycles() end, nil)
        local is_day = safe(function() return clock:IsDay() end, nil)
        info.is_day = is_day
        if is_day == true then
            info.phase = "day"
        elseif safe(function() return clock:IsDusk() end, nil) == true then
            info.phase = "dusk"
        elseif safe(function() return clock:IsNight() end, nil) == true then
            info.phase = "night"
        end
    end

    local sm = safe(function() return w.components.seasonmanager end, nil)
    if sm ~= nil then
        local s = safe(function() return sm:GetSeason() end, nil)
        if s ~= nil then info.season = tostring(s) end
    end

    -- 体温挂在玩家身上，不在世界里
    local temp = safe(function()
        local p = get_player()
        return p ~= nil and p.components.temperature.current or nil
    end, nil)
    info.temperature = temp
    return info
end

---------------------------------------------------------------------------
-- 输出通道：先试文件，退回只打日志
---------------------------------------------------------------------------

local io_ok = (io ~= nil and io.open ~= nil)
local file_writes_ok = 0
local file_write_fail = 0

-- 直写，不做原子 rename，也绝不碰 setvbuf。
-- 2026-11-26 真机崩溃：setvbuf 在这版单机（MSVCR90）上触发 CRT invalid
-- parameter（WER BEX c0000417），进程直接 abort，pcall 拦不住；对已关闭的
-- FILE* 再 close 一次同理。所以 write/close 各只调用一次，失败只记录。
local function write_file(path, content)
    if not io_ok then return false, "io 不可用" end
    local ok, f = pcall(io.open, path, "w")
    if not ok or f == nil then return false, "打开失败" end
    local wok = pcall(function() f:write(content) end)
    local cok = pcall(function() f:close() end)
    if wok and cok then
        file_writes_ok = file_writes_ok + 1
        return true
    end
    file_write_fail = file_write_fail + 1
    return false
end

-- 引擎不支持 "a" 追加模式（只认 "r"/"w"），只能读回来再整文件重写
append_log = function(line)
    if not io_ok then return end
    local old = ""
    local okr, fr = pcall(io.open, LOG_PATH, "r")
    if okr and fr ~= nil and type(fr) ~= "string" then
        pcall(function() old = fr:read("*a") or "" fr:close() end)
    end
    if #old > 60000 then old = string.sub(old, -30000) end
    local okw, fw = pcall(io.open, LOG_PATH, "w")
    if not okw or fw == nil then return end
    pcall(function() fw:write(old .. line .. "\n") fw:close() end)
end

---------------------------------------------------------------------------
-- 阶段一：环境能力探测（进游戏后跑一次）
---------------------------------------------------------------------------

local function environment_report()
    if io_ok then
        pcall(function()
            local f = io.open(LOG_PATH, "w")
            if f ~= nil then f:close() end
        end)
    end
    log("========== 环境探测 v%s ==========", PROBE_VERSION)
    local lines = { "==== AI Probe 环境探测 v" .. PROBE_VERSION .. " ====" }

    local function rec(key, value)
        local line = string.format("%s = %s", key, tostring(value))
        table.insert(lines, line)
        log("%s", line)
    end

    rec("game_version", safe(function() return G.TheSim:GetGameID() end, "?"))
    rec("io_open", tostring(io_ok))
    local jsonlib = gv("json")
    rec("json_lib", tostring(jsonlib ~= nil and jsonlib.encode ~= nil))
    rec("os_time", tostring(os ~= nil and os.time ~= nil))
    local net = gv("TheNet")
    rec("script_env", tostring(net ~= nil and net.GetIsServer ~= nil))
    rec("game_flavor", (net ~= nil) and "DST 联机版" or "DS 单机版")

    rec("sim_SetTimeScale", tostring(safe(function() return G.TheSim.SetTimeScale ~= nil end, false)))
    rec("sim_GetTimeScale", tostring(safe(function() return G.TheSim.GetTimeScale ~= nil end, false)))
    rec("sim_QueryServer", tostring(safe(function() return G.TheSim.QueryServer ~= nil end, false)))
    rec("sim_FindEntities", tostring(safe(function() return G.TheSim.FindEntities ~= nil end, false)))
    -- 覆盖层依赖：把世界坐标投影成屏幕坐标的能力
    rec("sim_GetScreenPos", tostring(safe(function() return G.TheSim.GetScreenPos ~= nil end, false)))
    rec("sim_GetScreenSize", tostring(safe(function() return G.TheSim.GetScreenSize ~= nil end, false)))

    rec("theplayer_global", tostring(gv("ThePlayer") ~= nil))
    rec("getplayer_func", tostring(gv("GetPlayer") ~= nil))
    rec("player_resolved", tostring(get_player() ~= nil))
    rec("world_resolved", tostring(get_world() ~= nil))
    local p0 = get_player()
    rec("has_replica", tostring(p0 ~= nil and p0.replica ~= nil))
    rec("is_dedicated", tostring(safe(function() return net ~= nil and net:IsDedicated() end, nil)))

    local speed = safe(function() return G.TheSim:GetTimeScale() end, nil)
    rec("time_scale_now", tostring(speed))
end

---------------------------------------------------------------------------
-- 阶段二：感知采样
---------------------------------------------------------------------------

local function entity_capabilities(e)
    local caps = {}
    local c = e.components
    if c == nil then return caps end
    if c.workable ~= nil then
        table.insert(caps, "work")
        -- 可锤结构单独标出来：猪头棒、猪人房、箱子。它们和树一样有 workable，
        -- 但动作是 HAMMER 不是 CHOP——上层要能区分"砍"和"锤"。
        if c.workable.action == G.ACTIONS.HAMMER then table.insert(caps, "hammer") end
        -- 砍和挖也要分开：石头的动作是 MINE，用 CHOP 的 BufferedAction
        -- 会被引擎拒掉（表现为"挥了一下，workleft 一点没掉"）。
        if c.workable.action == G.ACTIONS.CHOP then table.insert(caps, "chop") end
        if c.workable.action == G.ACTIONS.MINE then table.insert(caps, "mine") end
    end
    if c.activatable ~= nil and c.activatable.inactive == true then
        table.insert(caps, "activate")   -- 复活石这类"还没激活"的结构
    end
    if c.pickable ~= nil then table.insert(caps, "pick") end
    if c.harvestable ~= nil then table.insert(caps, "harvest") end
    -- 只报"地上能捡的"：活物也有 inventoryitem，但引擎标了 canbepickedup = false，
    -- 报出来上层就会去捡鸟——那是玩家做不到的事。
    if (c.inventoryitem ~= nil and c.inventoryitem.owner == nil
            and c.inventoryitem.canbepickedup ~= false) then
        table.insert(caps, "pickup")
    end
    if c.combat ~= nil and not e:HasTag("player") then table.insert(caps, "attack") end
    if c.edible ~= nil then table.insert(caps, "eat") end
    if c.fuel ~= nil or c.finiteuses ~= nil then table.insert(caps, "resource") end
    if c.cooker ~= nil then table.insert(caps, "cookstation") end
    if c.cookable ~= nil then table.insert(caps, "cookable") end
    return caps
end

-- 单个实体的“可操作细节”：光有 prefab 名不够，必须知道"现在能不能采、采出什么"
local function entity_detail(e)
    local d = {}
    local c = e.components

    if c.pickable ~= nil then
        -- ★ ready 必须 = canbepicked **且** caninteractwith（pickable.lua:295
        --   的 Pick 判定就是这两个一起）。蘑菇类 prefab 在非采集时段
        --   caninteractwith=false（缩在地里，open_time 到了才冒出来，
        --   mushrooms.lua:82），只报 canbepicked 会把"看得见但采不到"的
        --   蘑菇当成 ready=true，AI 白跑一趟——真机踩过：白天去采
        --   green_mushroom，人站那儿半天，包里一个 green_cap 都没有。
        d.pickable = (c.pickable.canbepicked == true
                      and c.pickable.caninteractwith ~= false)
        local prod = c.pickable.product
        if type(prod) == "string" then d.product = prod end
        if c.pickable.cycles_left == 0 then d.barren = true end
    end

    if c.workable ~= nil and c.workable.workleft ~= nil then
        d.work = c.workable.workleft
    end

    -- ★ "有 inventoryitem 且没主人"**不等于**"这是地上的掉落物"。
    --   原版给活着的生物也挂这个组件：butterfly.lua:107 AddComponent("inventoryitem")、
    --   :111 canbepickedup = false，bee.lua:133/:138 同样。它们的 owner 也是 nil，
    --   于是蝴蝶/蜜蜂/知更鸟全被判成 drops，上层交互表就会出现"按空格捡起一只蝴蝶"。
    --   真掉落物的特征：没有 combat，且不是"生来不可拾取"。两条一起排除。
    if c.inventoryitem ~= nil and c.inventoryitem.owner == nil
        and c.combat == nil
        and c.inventoryitem.canbepickedup ~= false then
        d.dropped = true
    end

    if c.cooker ~= nil then d.cooker = true end
    if c.cookable ~= nil then d.cookable = true end
    -- 锅（stewer）：煮好没？上层靠它决定"收成品"还是"投料"。
    -- 没有这个字段，drive 会一直推 cook_meatballs 空转。
    if c.stewer ~= nil then
        d.stewer = true
        if c.stewer.done then d.done = true end
        if c.stewer.cooking then d.cooking = true end
    end

    if c.fuel ~= nil and c.fuel.fuel ~= nil then d.fuel = c.fuel.fuel end
    if c.perishable ~= nil and c.perishable.perishremainingtime ~= nil then
        d.fresh = math.floor(c.perishable.perishremainingtime)
    end
    if c.edible ~= nil then d.food = true end

    -- 采集物本身没有 edible 组件，但它的产物能吃（浆果丛、胡萝卜、蘑菇…）。
    -- 不标出来，上层就分不清“能采的草”和“能采的食物”。
    if d.product ~= nil and FOOD_PRODUCTS[d.product] then d.food = true end

    return d
end

-- 世界坐标 → 屏幕坐标。覆盖层要画框，就必须知道「这个物体现在画在屏幕的哪一点」。
-- 引擎自带投影：TheSim:GetScreenPos(x, y, z) → sx, sy（像素，原点左下、y 向上）。
-- 原生用法见 data/scripts/widgets/followtext.lua:50。不给这个，Python 端只能
-- 靠自己截图猜物体在哪——那是把已经确定的信息丢掉再猜回来。
local function screen_of(x, z)
    return safe(function()
        return { G.TheSim:GetScreenPos(x, 0, z) }
    end, nil)
end

local function screen_size()
    return safe(function()
        local w, h = G.TheSim:GetScreenSize()
        return { w, h }
    end, nil)
end

-- 屏幕包围盒：物体占地是地面上半径 r 的圆，投影到画面是一个椭圆，
-- 取这个椭圆的轴对齐外接矩形。
--
-- 为什么不用「像素大小 ≈ 常数 / 距离」：透视投影下同样 1 格的世界长度
-- 在画面中心和在画面边缘并不相等，距离反比只在正前方近似成立。
--
-- 为什么不是「投影 (x±r, z±r) 两个角」（第一版就是这个，错的）：
-- 镜头绕着竖轴转了约 45° 再俯视，所以世界 x 轴在画面上是**斜的**。
-- 实测（把一堆实体的世界坐标和引擎给的屏幕坐标做最小二乘）：
--     world x → 屏幕方向 (-133.5°)，world z → (-37.7°)，1 格 ≈ 36.9 像素
-- 于是 (±r, ±r) 这两个"对角"点几乎落在同一条屏幕线上，量出来的框
-- 宽度只有几个像素（被 MIN 撑到 14），高度却是一百多像素——全是错的。
-- 对轴对齐矩形来说，只有把 4 个世界角点都投影才是对的，而那样得到的
-- 矩形比物体本大 45%（正方形转 45° 变菱形的外接框）。
--
-- 现在用局部雅可比：半宽 = r·|∂sx/∂(x,z)|，半高 = r·|∂sy/∂(x,z)|。
-- 圆→椭圆在线性映射下是精确的，透视带来的非线性在 eps=0.01 格上可忽略。
-- 代价：每个实体 3 次 GetScreenPos（90 个实体 → 270 次/0.4 秒）。
-- 半径取引擎的物理半径（真值）；没有物理组件的（草丛、地被）退回 0.5 格。
local function screen_box(e, x, z)
    local r = safe(function()
        local p = (e.components ~= nil and e.components.physics) or e.Physics or nil
        return p ~= nil and p.GetRadius ~= nil and p:GetRadius() or nil
    end, nil)
    if r == nil or r <= 0 then r = 0.5 end
    local c = screen_of(x, z)
    if c == nil then return nil end
    local eps = 0.01
    local px = screen_of(x + eps, z)
    local pz = screen_of(x, z + eps)
    if px == nil or pz == nil then return nil end
    local ax, ay = (px[1] - c[1]) / eps, (px[2] - c[2]) / eps
    local bx, by = (pz[1] - c[1]) / eps, (pz[2] - c[2]) / eps
    local hw = r * math.sqrt(ax * ax + bx * bx)
    local hh = r * math.sqrt(ay * ay + by * by)
    if not (hw > 0) or not (hh > 0) then return nil end
    -- 贴地小物件投影后可能只剩三五个像素，撑到能放得下标签的最小尺寸，
    -- 否则画出来是一堆看不清的点，反而分不出"框在哪"。
    local MIN = 14
    if hw * 2 < MIN then hw = MIN * 0.5 end
    if hh * 2 < MIN then hh = MIN * 0.5 end
    return { c[1] - hw, c[2] - hh, c[1] + hw, c[2] + hh }
end

local function collect_entities(px, pz)
    -- "看广、动近"的分层采样：
    --   生物（有 combat）→ 看远（60 格全记），威胁要提前感知
    --   资源点（work/pick/harvest）→ 看远，缺料导航用
    --   掉落物（dropped）→ 动近（15 格内才记），捡东西就近
    --   其他 → 中等（30 格）
    local creatures, resources, nearby = {}, {}, {}
    local ents = safe(function()
        return G.TheSim:FindEntities(px, 0, pz, RADIUS, nil, { "FX", "NOCLICK", "DECOR", "INLIMBO", "player" })
    end, nil)
    if ents == nil then return {} end

    local function has(caps, want)
        for _, c in ipairs(caps) do if c == want then return true end end
        return false
    end

    for _, e in ipairs(ents) do
        if e ~= nil and e:IsValid() and e ~= player then
            local pos = safe(function() return { e.Transform:GetWorldPosition() } end, nil)
            if pos ~= nil and pos[1] ~= nil then
                local dx, dz = pos[1] - px, pos[3] - pz
                local dist = math.sqrt(dx * dx + dz * dz)
                local caps = entity_capabilities(e)
                if #caps > 0 then
                    local detail = entity_detail(e)
                    -- ★ 上报引擎标签（用户 2026-11-07 挑刺）：伙伴保护此前
                    --   在 Python 侧靠维护 prefab 名单，而 DLC/新伙伴会让名单
                    --   过时。引擎标签 companion/chester 才是唯一真源——把
                    --   它随实体上报，Python 直接读 tags 判伙伴，名单降级为
                    --   旧 mod（无 tags 字段）的兜底。只报这两个关心的标签，
                    --   不整包序列化（省 2s 采样的带宽）。
                    local tags = {}
                    if e:HasTag("companion") then table.insert(tags, "companion") end
                    if e:HasTag("chester") then table.insert(tags, "chester") end
                    local sp = screen_of(pos[1], pos[3])
                    local box = screen_box(e, pos[1], pos[3])
                    local rec = {
                        prefab = e.prefab or "?",
                        dist = dist,
                        x = pos[1],
                        z = pos[3],
                        caps = caps,
                        detail = detail,
                        tags = tags,
                        -- 屏幕坐标（像素，y 向上）。on=false 表示这个物体在画面外。
                        sx = sp ~= nil and sp[1] or nil,
                        sy = sp ~= nil and sp[2] or nil,
                        -- 覆盖层画的矩形框：[x1,y1,x2,y2]，同一坐标系（y 向上）
                        box = box,
                    }
                    if has(caps, "attack") then
                        table.insert(creatures, rec)
                    elseif detail.dropped then
                        if dist <= ACTION_RADIUS then table.insert(nearby, rec) end
                    elseif has(caps, "work") or has(caps, "pick") or has(caps, "harvest") then
                        table.insert(resources, rec)
                    elseif dist <= 30 then
                        table.insert(nearby, rec)
                    end
                end
            end
        end
    end

    local function bydist(a, b) return a.dist < b.dist end
    table.sort(creatures, bydist)
    table.sort(resources, bydist)
    table.sort(nearby, bydist)

    -- 合并：生物全记（威胁感知优先），资源记最近的 RESOURCE_MAX 个（导航），
    -- 掉落物/其他就近。总上限 MAX，防 state.json 过大。
    local RESOURCE_MAX, MAX = 40, 90
    local found, n = {}, 0
    for _, r in ipairs(creatures) do n = n + 1; found[n] = r end
    for i, r in ipairs(resources) do
        if i > RESOURCE_MAX then break end
        n = n + 1; found[n] = r
    end
    for _, r in ipairs(nearby) do n = n + 1; found[n] = r end
    local n_before_trim = n
    if n > MAX then
        local trimmed = {}
        for i = 1, MAX do trimmed[i] = found[i] end
        found = trimmed
        n = MAX
    end

    -- ★ 截断必须说出来，不能让上层把"只报了 40 个"当成"方圆 60 格只有 40 个"。
    --   玩家眼睛能看到视野里全部资源点，我们的清单是被上限剪过的——
    --   这是**我们比玩家少**的地方，藏起来就变成假盲区。
    local meta = {
        total = n,                  -- 实际写进 state.json 的条数
        creatures = #creatures,     -- 生物：全记，不截断
        resources_seen = #resources,   -- 视野内真实资源点总数
        resources_shown = math.min(#resources, RESOURCE_MAX),
        nearby_seen = #nearby,      -- 15/30 格内掉落物与杂项
        resource_cap = RESOURCE_MAX,
        total_cap = MAX,
        trimmed = (n_before_trim > MAX),
        cut = (#resources > RESOURCE_MAX) or (n_before_trim > MAX),
    }
    return found, meta
end

-- 海岸线射线扫描：回答"海在哪个方向、多远"，而不是"某个圆环上有没有海"。
--
-- 旧版 sample_sea 只有 8 个方向 × 4 个固定半径（共 32 个点）。大陆边缘是
-- 曲折的，站内陆时这些点很可能全落在陆地上 → sea/sea_far 恒空 →
-- 上层 coast_walk 永远是 None → _heading 里那段沿海切线打分**从未执行过**。
-- 而且单机版没有 TheWorld 全局（DST 才有），旧版写死 gv("TheWorld").Map
-- 直接返回 nil 被 safe 吞掉；半径加到 160 格也白搭，压根没采到地形。
--
-- 现在沿 24 个方向（每 15°）各自从近到远逐段探，找到该方向第一块
-- IMPASSABLE（= GROUND.IMPASSABLE，单机版的海/虚空），记下角度与距离。
-- 240 个点 / 2 秒，GetTileAtPoint 是引擎侧查表，开销可忽略。
-- 同时把 map_ok / ground_ok / 原始 tile 样本写进 state.json，真机能一眼
-- 分辨「Map 没取到」和「采到了但这一带确实没海」，不再靠猜。
-- 参考游戏源码 cartographer.lua:112 / constants.lua:353 (IMPASSABLE=1)。
local function coast_json(px, pz)
    local world = safe(function() return get_world() end, nil)
    local map = safe(function()
        return world ~= nil and world.Map or nil
    end, nil)
    local ground = gv("GROUND")
    if map == nil or ground == nil then
        return string.format(
            '{"sea":[],"sea_far":[],"sea_rays":[],"coast_near":null,"map_ok":%s,'
            .. '"ground_ok":%s,"tiles":[]}',
            (map ~= nil) and "true" or "false",
            (ground ~= nil) and "true" or "false")
    end
    local imp = ground.IMPASSABLE
    -- ★ 近距细档（2/4/6 格）：用户要的是「跟海岸线保持五步距离，一直走到底」，
    -- 旧档位最小只有 8 格，根本测不出 5 格，距离控制也就无从谈起。
    -- 24 方向 × 15 档 = 360 次采样/帧，比原来多一半，但都是本地 C++ 查表。
    -- 注意：改这里必须**重启游戏进程**，运行时重开世界不会重载 modmain.lua。
    local radii = { 2, 4, 6, 8, 12, 16, 24, 32, 48, 72, 104, 144, 200, 264, 340 }
    local near, far, tiles = {}, {}, {}
    -- ★ 24 方向各自"第一块海的距离"（0 = 该方向 340 格内没海）。旧版只输出
    -- coast_near 全局最近一个点，前方岸线的形状信息全在循环里拿到、全扔掉——
    -- Python 端的巡线只能"走一截看一截"（用户 12:24 点破：小凸起收回去时
    -- 人物平走着忽然 90° 拐进内陆，走出去好远才发现要折返）。有了每方向的
    -- 海距，Python 能重建**前方**海岸线（dist≤40 的射线投影误差 ≤10 格），
    -- 把未来 2~3 步的岸形拼进等距线，提前预弯而不是走到凸包顶点才掉头。
    local rays = {}
    local best_deg, best_r = nil, nil
    for i = 0, 23 do
        local deg = i * 15
        local a = deg * 3.14159265 / 180.0
        local ca, sa = math.cos(a), math.sin(a)
        local ray_r = 0
        for _, r in ipairs(radii) do
            local tile = safe(function()
                return map:GetTileAtPoint(px + ca * r, 0, pz + sa * r)
            end, nil)
            if #tiles < 6 then
                table.insert(tiles, string.format('"%d@%d:%s"',
                    deg, r, tostring(tile)))
            end
            if tile ~= nil and tile == imp then
                ray_r = r
                if r <= 8 then table.insert(near, deg) end
                table.insert(far, deg)
                if best_r == nil or r < best_r then
                    best_r, best_deg = r, deg
                end
                break
            end
        end
        rays[#rays + 1] = ray_r
    end
    local near_s = (#near > 0) and table.concat(near, ",") or ""
    local far_s = (#far > 0) and table.concat(far, ",") or ""
    local rays_s = table.concat(rays, ",")
    local cn = "null"
    if best_deg ~= nil then
        cn = string.format('{"dir":%d,"dist":%d}', best_deg, math.floor(best_r))
    end
    return string.format(
        '{"sea":[%s],"sea_far":[%s],"sea_rays":[%s],"coast_near":%s,'
        .. '"map_ok":true,"ground_ok":true,"tiles":[%s]}',
        near_s, far_s, rays_s, cn, (#tiles > 0) and table.concat(tiles, ",") or "")
end


-- 核心配方清单：AI 关心的"可造物"，不是游戏全部配方（那有几百个，每 2 秒
-- 全查一遍没必要）。每次采样对这些调 CanBuild，把"能造 / 未解锁 / 缺什么料"
-- 写进 state.json，让上层第一次能**真实知道"现在能造什么"**——而不是靠
-- Python 侧离线 JSON + limit 截断去猜。
--
-- 这是读状态，不是替引擎判定：能不能造由 builder:CanBuild 说了算，
-- 缺料明细由 inventory:Has 说了算，我一行都不替引擎做决定。
local WATCHED_RECIPES = {
    "torch", "campfire", "firepit", "axe", "pickaxe", "hammer", "trap",
    "flowerhat", "strawhat", "backpack", "spear", "armor_grass", "armor_wood",
    "researchlab", "researchlab2", "cookpot", "icebox", "treasurechest",
    "slow_farmplot", "fast_farmplot", "rope", "boards", "cutstone", "transistor",
    "tent", "pighouse", "birdcage", "dryingrack", "razor", "heatrock",
}

-- 判断 recipe.level 要求的科技树，builder 的 accessible_tech_trees 够不够。
-- recipe.level 是表（如 {SCIENCE=1} 表示要一本），accessible_tech_trees 也是表。
-- 参考 DS-AI 的 CanPrototypeRecipe，但修掉它那个"空 buildertree 短路返回 true"
-- 的 bug：任一科技项不够就必须返回 false，别把"没科技"误判成"能造"。
local function can_prototype(recipetree, buildertree)
    if recipetree == nil then return true end
    if type(recipetree) ~= "table" then return true end  -- 非表（异常结构）保守放行
    for k, v in pairs(recipetree) do
        if type(v) == "number" and v > 0 then
            local bk = nil
            if type(buildertree) == "table" then
                bk = safe(function() return buildertree[tostring(k)] end, nil)
            end
            if bk == nil or (type(bk) == "number" and bk < v) then
                return false
            end
        end
    end
    return true
end

-- 单个配方的可造状态：{ name, ok } 或 { name, ok=false, locked } 或
-- { name, ok=false, need={...} }。GetRecipe 返回 nil = 这个 DLC 没有它，
-- 直接跳过，别把"海难配方"当成"原版缺料"。
--
-- 关键教训（实测踩出来的）：builder:CanBuild 在 DS 单机版**不查科技**，
-- 只查材料。所以 backpack（SCIENCE_ONE，4草4枝）在没科学机器时也会返回
-- true——上一版直接拿 CanBuild 判 ok，结果 D0 开局 AI 以为能造背包、反复
-- MakeRecipe 被引擎拒。科技必须单独用 recipe.level vs accessible_tech_trees
-- 判（KnowsRecipe 或 can_prototype），材料用 inventory:Has 判。
local function recipe_status(builder, name)
    local recipe = safe(function() return G.GetRecipe(name) end, nil)
    if recipe == nil then return nil end

    -- 科技判定先行：没 KnowsRecipe 且科技树不够原型化 → locked。
    local knows = safe(function() return builder:KnowsRecipe(name) end, false)
    if not knows then
        local tech = safe(function() return builder.accessible_tech_trees end, nil)
        if not can_prototype(recipe.level, tech) then
            return { name = name, ok = false, locked = true }
        end
    end

    -- 材料判定：逐个 ingredient 用 inventory:Has 查，缺了就列出明细。
    local inv = safe(function()
        return builder.inst ~= nil and builder.inst.components.inventory or nil
    end, nil)
    local need = {}
    if inv ~= nil then
        for _, ing in pairs(recipe.ingredients or {}) do
            local amt = math.max(1, math.ceil(ing.amount * (builder.ingredientmod or 1)))
            local has = safe(function() return inv:Has(ing.type, amt, true) end, false)
            if not has then
                table.insert(need, string.format("%s x%d", tostring(ing.type), amt))
            end
        end
    end
    if #need > 0 then return { name = name, ok = false, need = need } end
    return { name = name, ok = true }
end


local function sample_state()
    if player == nil or not player:IsValid() then return nil end

    local px, py, pz = 0, 0, 0
    local pos = safe(function() return { player.Transform:GetWorldPosition() } end, nil)
    if pos ~= nil then px, py, pz = pos[1], pos[2], pos[3] end

    -- 迷雾位图 v2：每采样 tick 增量维护（见"迷雾位图 v2"一节）。
    -- 旧实现是 sample_count % 12 才全图重算一次，而且依赖不存在的
    -- map:IsExplored，所以 fog.json 从未生成过。现在改成每 tick 只处理
    -- 玩家揭示圈内的新 cell + 一圈待查地形队列，单 tick 开销有硬上限。
    if fog_step ~= nil then
        safe(fog_step, nil)
    end
    if coast_step ~= nil then
        safe(coast_step, nil)
    end

    local hp = safe(function() return player.components.health.currenthealth end, nil)
    local hp_max = safe(function() return player.components.health.maxhealth end, nil)
    local hunger = safe(function() return player.components.hunger.current end, nil)
    local hunger_max = safe(function() return player.components.hunger.max end, nil)
    local sanity = safe(function() return player.components.sanity.current end, nil)
    local sanity_max = safe(function() return player.components.sanity.max end, nil)

    local inv = get_inv(player)
    local hand = nil
    local hand_fuel = nil
    if inv ~= nil then
        -- 只报"手里拿的是什么"不够：火把烧完是静默的，
        -- 人只会突然站在黑暗里，然后二十秒内死掉。
        -- 上层要能在它还剩一成的时候就准备下一根。
        safe(function()
            local item = inv:GetEquippedItem(G.EQUIPSLOTS.HANDS)
            if item ~= nil then
                hand = item.prefab
                local fueled = item.components.fueled
                if fueled ~= nil then
                    local cur = fueled.currentfuel or 0
                    local max = fueled.maxfuel or 0
                    if max > 0 then hand_fuel = cur / max end
                end
            end
            return true
        end, nil)
    end

    -- 以下三样是"玩家抬头就能看见"、但之前没采的信息：
    --   1) 头/身护甲槽：图标就贴在物品栏右边，图标下一条横杠就是剩余耐久
    --   2) 物品栏容量：底部那一排格子，背包类扩容后格子数会变
    --   3) 体温：人物发抖/擦汗、屏幕边缘结霜/泛红，就是它在推着人受伤
    -- 采集它们的目的不是让 AI 多知道点秘密，而是让"我们看到的"和
    -- "玩家看到的"对齐——差距清单里这三行原本是空的。
    local armor_head, armor_body = nil, nil
    local inv_slots, inv_used = nil, nil
    local hand_uses = nil
    local body_temp, is_freezing, is_overheating = nil, nil, nil
    if inv ~= nil then
        safe(function()
            local function armor_of(eslot)
                local it = inv:GetEquippedItem(eslot)
                if it == nil or it.prefab == nil then return nil end
                local a = it.components.armor
                local pct, absorb = nil, nil
                if a ~= nil then
                    if a.maxcondition ~= nil and a.maxcondition > 0 then
                        pct = (a.condition or 0) / a.maxcondition
                    end
                    absorb = a.absorb_percent
                end
                return { prefab = it.prefab, pct = pct, absorb = absorb }
            end
            armor_head = armor_of(G.EQUIPSLOTS.HEAD)
            armor_body = armor_of(G.EQUIPSLOTS.BODY)
            return true
        end, nil)
        safe(function()
            -- 容量走引擎真值：上层曾经把 15 写死，扩容后就会永远报满
            inv_slots = inv:GetNumSlots()
            if inv_slots == nil then inv_slots = inv.maxslots end
            local n = 0
            if inv.itemslots ~= nil then
                for _ in pairs(inv.itemslots) do n = n + 1 end
            end
            inv_used = n
            return true
        end, nil)
        safe(function()
            local item = inv:GetEquippedItem(G.EQUIPSLOTS.HANDS)
            if item ~= nil and item.components.finiteuses ~= nil then
                local fu = item.components.finiteuses
                if fu.total ~= nil and fu.total > 0 then
                    hand_uses = (fu.current or 0) / fu.total
                end
            end
            return true
        end, nil)
    end
    safe(function()
        local t = player.components.temperature
        if t ~= nil then
            body_temp = t:GetCurrent()
            is_freezing = t:IsFreezing()
            if t.IsOverheating ~= nil then is_overheating = t:IsOverheating() end
        end
        return true
    end, nil)

    local bag = {}
    local counts = {}
    -- 食物属性：prefab -> {health, hunger, sanity, type}。
    -- 之前背包只有名字和数量，上层在"决定吃之前"根本不知道这口吃下去
    -- 是 +20 血还是 -20 血（红蘑菇生吃 -20、蓝蘑菇 +20，都在吃下去那一刻
    -- 才在 do_eat 的返回消息里报一个数字）。这里把 edible 组件的基础值
    -- 直接采上来，同一 prefab 只记一次，开销可忽略。
    local food_stats = {}
    if inv ~= nil then
        safe(function()
            local slots = inv:GetItems(function() return true end)
            if slots ~= nil then
                for _, it in ipairs(slots) do
                    if it ~= nil and it.prefab ~= nil then
                        table.insert(bag, it.prefab)
                        -- 背包是"每格一项"，一堆 20 根草只出现一次。
                        -- 上层问"够不够做火把"要的是数量，不是格子数，
                        -- 所以必须按 stackable 展开求和。
                        local n = safe(function()
                            local st = it.components.stackable
                            if st == nil then return 1 end
                            local v = st:StackSize()
                            if v == nil then v = st.stacksize end
                            return tonumber(v) or 1
                        end, 1) or 1
                        counts[it.prefab] = (counts[it.prefab] or 0) + n
                        if food_stats[it.prefab] == nil then
                            safe(function()
                                local ed = it.components.edible
                                if ed ~= nil then
                                    local ft = ed.foodtype or "GENERIC"
                                    -- 只记"真正能当食物"的。DS 的 edible 组件
                                    -- 默认 healthvalue/hungervalue 都是 10，草和
                                    -- 树枝（ROUGHAGE）没覆盖默认值，读出来就是
                                    -- 10/10——但那不是"吃草回 10 血"，是材料。
                                    -- 这些 foodtype 一律当非食物跳过，别污染上层。
                                    if ft ~= "ROUGHAGE" and ft ~= "WOOD"
                                            and ft ~= "ELEMENTAL" and ft ~= "HORRIBLE" then
                                        food_stats[it.prefab] = {
                                            health = ed.healthvalue or 0,
                                            hunger = ed.hungervalue or 0,
                                            sanity = ed.sanityvalue or 0,
                                            ftype = ft,
                                        }
                                    end
                                end
                                return true
                            end, nil)
                        end
                    end
                end
            end
            return true
        end, nil)
    end

    local wi = world_info()

    local parts = {}
    table.insert(parts, "{")
    table.insert(parts, string.format('"ts":%d,', os.time ~= nil and os.time() or 0))
    table.insert(parts, string.format('"boot":%d,', BOOT))
    table.insert(parts, '"player":{')
    table.insert(parts, string.format('"prefab":%s,', str(safe(function() return player.prefab end, "?"))))
    table.insert(parts, string.format('"x":%s,"y":%s,"z":%s,', num(px), num(py), num(pz)))
    table.insert(parts, string.format('"health":%s,"health_max":%s,', num(hp, 1), num(hp_max, 1)))
    table.insert(parts, string.format('"hunger":%s,"hunger_max":%s,', num(hunger, 1), num(hunger_max, 1)))
    table.insert(parts, string.format('"sanity":%s,"sanity_max":%s,', num(sanity, 1), num(sanity_max, 1)))
    table.insert(parts, string.format('"equipped":%s,"hand_fuel":%s,', str(hand), num(hand_fuel, 3)))
    table.insert(parts, string.format('"hand_uses":%s,', num(hand_uses, 3)))
    table.insert(parts, string.format('"inv_slots":%s,"inv_used":%s,', num(inv_slots, 0), num(inv_used, 0)))
    table.insert(parts, string.format('"body_temp":%s,"is_freezing":%s,"is_overheating":%s,',
        num(body_temp, 1), bool(is_freezing), bool(is_overheating)))
    table.insert(parts, '"armor":{')
    table.insert(parts, string.format('"head":%s,"body":%s', (function()
        if armor_head == nil then return "null" end
        return string.format('{"prefab":%s,"percent":%s,"absorb":%s}',
            str(armor_head.prefab), num(armor_head.pct, 3), num(armor_head.absorb, 3))
    end)(), (function()
        if armor_body == nil then return "null" end
        return string.format('{"prefab":%s,"percent":%s,"absorb":%s}',
            str(armor_body.prefab), num(armor_body.pct, 3), num(armor_body.absorb, 3))
    end)()))
    table.insert(parts, '},')
    table.insert(parts, string.format('"inventory":[%s]', (function()
        local out = {}
        for i, v in ipairs(bag) do out[i] = '"' .. esc(v) .. '"' end
        return table.concat(out, ",")
    end)()))
    table.insert(parts, string.format(',"counts":{%s}', (function()
        local out = {}
        for k, v in pairs(counts) do
            table.insert(out, '"' .. esc(k) .. '":' .. string.format("%d", v))
        end
        return table.concat(out, ",")
    end)()))
    table.insert(parts, string.format(',"food_stats":{%s}', (function()
        local out = {}
        for k, v in pairs(food_stats) do
            table.insert(out, string.format('"%s":{"health":%s,"hunger":%s,"sanity":%s,"type":%s}',
                esc(k), num(v.health, 1), num(v.hunger, 1), num(v.sanity, 1), str(v.ftype)))
        end
        return table.concat(out, ",")
    end)()))
    table.insert(parts, "},")

    table.insert(parts, '"world":{')
    table.insert(parts, string.format('"day":%s,', num(wi.day, 0)))
    table.insert(parts, string.format('"phase":%s,', str(wi.phase)))
    table.insert(parts, string.format('"season":%s,', str(wi.season)))
    table.insert(parts, string.format('"is_day":%s,', bool(wi.is_day)))
    table.insert(parts, string.format('"temperature":%s,', num(wi.temperature, 1)))
    table.insert(parts, string.format('"time_scale":%s', num(safe(function() return G.TheSim:GetTimeScale() end, nil), 2)))
    table.insert(parts, "},")

    -- 地形采样（两档）：
    --   sea（8 格）：贴没贴海岸——近处就有海，说明已经在海边，沿海绕。
    --   sea_far（60 格）：海在哪个方向——离海几十格也能看见，主动朝海走。
    -- 之前只有 8 格这一档：角色站内陆时 8 格内没海、sea 恒为空，沿海绕
    -- 的代码永远不触发，于是"沿海画大圈"一直没跑起来——不是做不了，是
    -- 眼睛太近视，看不见海在哪。补一档远采样，先把海岸线方向告诉上层。
    -- 地形/海岸线：24 方向射线扫描，直接给出"海在哪个方向、多远"。
    -- 兼容旧字段 sea（8 格内贴岸）/ sea_far（有海的方向），另给
    -- coast_near（最近海点的 dir+dist）与 map_ok/ground_ok/tiles 诊断位。
    table.insert(parts, '"ground":' .. coast_json(px, pz) .. ",")

    -- 核心配方可造状态：上层第一次能真实知道"现在能造什么"，而不是靠
    -- 离线 JSON + limit 截断猜。每个配方给出 ok（能造）/ locked（科技没解锁）
    -- / need（缺哪些料）。全读 builder 组件，不碰任何写操作。
    local builder = safe(function() return player.components.builder end, nil)
    if builder ~= nil then
        local rec_parts = {}
        for _, rname in ipairs(WATCHED_RECIPES) do
            local st = recipe_status(builder, rname)
            if st ~= nil then
                local extra = {}
                if st.locked then table.insert(extra, '"locked":true') end
                if st.need ~= nil and #st.need > 0 then
                    local needstr = {}
                    for _, s in ipairs(st.need) do
                        needstr[#needstr + 1] = str(s)
                    end
                    table.insert(extra, '"need":[' .. table.concat(needstr, ",") .. ']')
                end
                rec_parts[#rec_parts + 1] = string.format('{"name":%s,"ok":%s%s}',
                    str(st.name), st.ok and "true" or "false",
                    (#extra > 0 and ("," .. table.concat(extra, ",")) or ""))
            end
        end
        table.insert(parts, string.format('"recipes":[%s],', table.concat(rec_parts, ",")))
    end

    local ents, ent_meta = collect_entities(px, pz)
    local vscr = screen_size()
    local pscr = screen_of(px, pz)
    local ent_parts = {}
    for i, e in ipairs(ents) do
        local cap_parts = {}
        for j, c in ipairs(e.caps) do cap_parts[j] = '"' .. esc(c) .. '"' end

        -- 把“能不能采、还剩多少工作量、采出什么”一并写进去，
        -- 否则上层只能看到 "grass" 三个字母，无从判断它是不是空的
        local extra = {}
        local d = e.detail or {}
        if d.pickable ~= nil then table.insert(extra, '"ready":' .. tostring(d.pickable)) end
        if d.product ~= nil then table.insert(extra, '"product":' .. str(d.product)) end
        if d.barren ~= nil then table.insert(extra, '"barren":true') end
        if d.work ~= nil then table.insert(extra, '"work":' .. num(d.work, 0)) end
        -- 这里曾经写 d.dropped ~= nil：只要键存在就报 true。判据本身已经修好，
        -- 但"存在即真"仍是错误写法，留着迟早再坑一次。
        if d.dropped then table.insert(extra, '"dropped":true') end
        if d.cooker ~= nil then table.insert(extra, '"cooker":true') end
        if d.cookable ~= nil then table.insert(extra, '"cookable":true') end
        if d.stewer ~= nil then table.insert(extra, '"stewer":true') end
        if d.done ~= nil then table.insert(extra, '"done":true') end
        if d.cooking ~= nil then table.insert(extra, '"cooking":true') end
        if d.fuel ~= nil then table.insert(extra, '"fuel":' .. num(d.fuel, 1)) end
        if d.fresh ~= nil then table.insert(extra, '"fresh":' .. num(d.fresh, 0)) end
        if d.food ~= nil then table.insert(extra, '"food":true') end

        -- ★ tags 一定要打，哪怕为空：空数组和"没有这个键"是两回事——
        --   前者是"查过了，这个实体没有 companion/chester 标签"，后者是
        --   "旧 mod 根本没采"。上层靠键是否存在来决定是报盲区还是报空值。
        local tag_parts = {}
        for j, t in ipairs(e.tags or {}) do tag_parts[j] = '"' .. esc(t) .. '"' end

        ent_parts[i] = string.format(
            -- ★ 占位符必须和下面的实参一一对齐：Lua 5.1 的 string.format
            --   会**静默丢掉**多出来的实参，不报错。这里原来只有两个 %s，
            --   于是 box 那一整段（第 9 个实参）被丢掉，state.json 里永远
            --   没有 box 字段，覆盖层一层框都画不出来。
            '{"prefab":%s,"dist":%s,"x":%s,"z":%s,"caps":[%s],"tags":[%s]%s%s%s}',
            str(e.prefab), num(e.dist, 2), num(e.x, 2), num(e.z, 2), table.concat(cap_parts, ","),
            table.concat(tag_parts, ","),
            (#extra > 0 and ("," .. table.concat(extra, ",")) or ""),
            -- 屏幕坐标：覆盖层直接拿它画矩形，不用再猜
            (e.sx ~= nil and e.sy ~= nil
                and string.format(',"sx":%s,"sy":%s', num(e.sx, 1), num(e.sy, 1))
                or ""),
            -- 包围盒（左上-右下，y 仍向上）。没有就整段不写，让上层区分
            -- "采到了是 0×0"和"旧 mod 没采"。
            (e.box ~= nil
                and string.format(',"box":[%s,%s,%s,%s]',
                    num(e.box[1], 1), num(e.box[2], 1),
                    num(e.box[3], 1), num(e.box[4], 1))
                or "")
        )
    end
    table.insert(parts, string.format('"entities":[%s]', table.concat(ent_parts, ",")))
    -- 截断口径随包上报：上层要能区分"视野里就这么多"和"被我们剪掉了"。
    if ent_meta ~= nil then
        table.insert(parts, string.format(
            ',"view":{"total":%s,"creatures":%s,"resources_seen":%s,"resources_shown":%s,"nearby_seen":%s,"resource_cap":%s,"total_cap":%s,"trimmed":%s,"cut":%s,"screen":{"w":%s,"h":%s},"player_screen":{"x":%s,"y":%s}}',
            num(ent_meta.total, 0), num(ent_meta.creatures, 0),
            num(ent_meta.resources_seen, 0), num(ent_meta.resources_shown, 0),
            num(ent_meta.nearby_seen, 0), num(ent_meta.resource_cap, 0),
            num(ent_meta.total_cap, 0),
            ent_meta.trimmed and "true" or "false", ent_meta.cut and "true" or "false",
            num(vscr and vscr[1], 0), num(vscr and vscr[2], 0),
            num(pscr and pscr[1], 1), num(pscr and pscr[2], 1)))
    end
    table.insert(parts, "}")

    return table.concat(parts, ""), #ents
end

-- ============================================================
-- 展示用视野：把镜头拉远一点，方便看它到底在干什么。
--
-- 这是**展示设置，不是玩法能力**：改变的是画在哪、不是世界状态。
-- 玩家自己也能滚轮缩放，只是引擎把范围限制在 mindist~maxdist。
-- 注意：拉远确实会看到更多地图，所以做"公平性对照"时应关掉（zoom d=0）。
--
-- 需要守卫：游戏在切状态时会自己改距离（SGwilson 里 SetDistance(14/20)），
-- 所以只在采样时顺带校正一次，不硬顶。
-- ============================================================
local ZOOM_TARGET = 46
local last_zoom_at = 0

local function apply_zoom(force)
    if ZOOM_TARGET == nil or ZOOM_TARGET <= 0 then return end
    local cam = G.TheCamera
    if cam == nil then return end
    local now = os.time() or 0
    if not force and now - last_zoom_at < 2 then return end
    last_zoom_at = now
    safe(function()
        -- 只抬高上限，不改下限；玩家滚轮仍然能拉近
        if cam.maxdist ~= nil and cam.maxdist < ZOOM_TARGET then
            cam.maxdist = ZOOM_TARGET
        end
        cam:SetDistance(ZOOM_TARGET)
    end, nil)
end

local function do_sample(verbose)
    if player == nil then return end
    sample_count = sample_count + 1
    local payload, n = sample_state()
    if payload == nil then
        if verbose then log("采样失败：状态不可读") end
        return
    end
    -- 顺带把镜头拉回展示距离（游戏会在动作切换时改回 14/20）
    apply_zoom(false)
    local wrote, err = write_file(STATE_PATH, payload)
    if verbose then
        log("采样 #%d：周围可交互实体 %d 个，写入=%s %s", sample_count, n, tostring(wrote), err or "")
        local hp = safe(function() return player.components.health.currenthealth end, 0)
        local hunger = safe(function() return player.components.hunger.current end, 0)
        local sanity = safe(function() return player.components.sanity.current end, 0)
        log("三围 hp=%.0f hunger=%.0f sanity=%.0f", hp or 0, hunger or 0, sanity or 0)
    end
end

---------------------------------------------------------------------------
-- 阶段三：动作与时钟的主动测试
---------------------------------------------------------------------------

local paused_by_probe = false

local function test_action()
    log("---- F9 动作测试 ----")
    if player == nil or not player:IsValid() then
        log("结果：玩家实体不可用")
        return
    end
    local pos = safe(function() return { player.Transform:GetWorldPosition() } end, nil)
    if pos == nil then log("结果：取不到坐标") return end

    local ents = safe(function()
        return G.TheSim:FindEntities(pos[1], 0, pos[3], 12,
            { "tree" }, { "FX", "NOCLICK", "INLIMBO" })
    end, nil)

    if ents == nil or #ents == 0 then
        log("结果：12 格内没有树，换个位置再试（附近要有一棵树）")
        return
    end

    local tree = ents[1]
    local ok, err = pcall(function()
        local ba = G.BufferedAction(player, tree, G.ACTIONS.CHOP)
        player:PushBufferedAction(ba)
    end)
    if ok then
        log("结果：已向最近的一棵树(%s)下发 CHOP 动作，观察角色是否自己走过去砍", tostring(tree.prefab))
    else
        log("结果：动作下发失败 -> %s", tostring(err))
    end
end

---------------------------------------------------------------------------
-- 阶段五：语义动作能力（采集 / 拾取 / 建造 / 烹饪 / 进食 / 装备）
---------------------------------------------------------------------------

-- 这里是整个方案最容易被写错的一行：
-- PushBufferedAction 只负责"做"，不负责"走过去"；
-- 真正会先寻路、到位后再执行的是 locomotor:PushAction。
local function perform(ba)
    if ba == nil then return false, "动作构造失败" end
    local loco = player.components.locomotor
    if loco == nil then
        player:PushBufferedAction(ba)
        return true, "无 locomotor，直接执行"
    end
    loco:PushAction(ba, true)
    return true, "已排队"
end

local function player_pos()
    return safe(function() return { player.Transform:GetWorldPosition() } end, { 0, 0, 0 })
end

-----------------------------------------------------------------------------
-- 迷雾位图 v2：自建已探位图 + 地形缓存
--
-- 契约：docs/explore-contract.md 第 1、2、3 节。改接口先改契约，四方同步。
--
-- 【为什么必须重做】
-- 旧实现靠 map.explored / map:IsExplored。单机版引擎二进制里**根本没有**
-- 这两个符号（strings dontstarve_steam.exe | grep -i explor → 0 命中），
-- 所以 fog_api 永远是 nil，map_fog 第一行就 return，fog.json 从未生成过。
-- 上一整轮"迷雾导航"是死代码。
--
-- 【新方案：自己造位图】
-- 引擎不告诉我们"哪块探明了"，但我们知道"玩家走过哪、站在哪看得见多远"。
--   源 A（永远可用）：玩家世界坐标 + 揭示半径 FOG_REVEAL_TILES → 标已探
--   源 B（探测成功才启用）：map:TileVisited(...) 扫掠补全
-- rev = A ∪ B，谁先有证据谁标。只读玩家坐标和地形查询，不改任何游戏状态。
--
-- 【★ 硬保证：rev[i]=='1' ⟹ ter[i]~='2'】
-- 不是靠约定，是靠数据结构：rev 唯一的置 '1' 路径在 fog_pump_terrain 和
-- fog_claim 里，两处都要求 ter 已知才允许置位；ter 未知的格子只进查询队列，
-- rev 保持 '0'。所以 Python 侧 A* 可以无条件信任"已探 = 有地形"。
--
-- 【★ 坐标系：地图以中心为原点】（v1 契约的 bug）
-- 世界坐标 (0,0) 不是西南角，是地图中心。
--   map/forest_map.lua:380  x = (tile_x - width/2.0) * TILE_SCALE
--   map/forest_map.lua:510  tile_x = world_x/TILE_SCALE + map_width/2.0
-- 旧公式漏了 -w/2.0，实测把玩家 (-177.89,177.89) 算成 cell(-6,5)——网格外。
-- 正确：world → tile: tx = wx/TILE_SIZE + w/2.0
--       cell  → world: wx = (gx*cell + cell/2 - w/2.0) * TILE_SIZE （cell 中心）
-----------------------------------------------------------------------------

-- DS 的 TILE_SCALE（data/scripts/constants.lua:5）。世界坐标 = tile × 4。
local TILE_SIZE = 4

local FOG_CELL = 8            -- 每 cell 的 tile 数
local FOG_REVEAL_TILES = 8    -- 揭示半径（tile）= 32 世界单位
local FOG_TERRAIN_BUDGET = 256 -- 单 tick 最多几次 GetTileAtPoint（护帧率）
local FOG_FILL_BUDGET = 128   -- 全图粗地形补全预算（一次性，约 16 tick 扫完 44×44）
local FOG_SCAN_BUDGET = 256   -- 单 tick 最多几次 TileVisited 扫掠
local FOG_TV_MAX_PASSES = 3   -- 全图最多扫几遍就停（防永久后台开销）
local FOG_WRITE_EVERY = 5     -- 每几个采样 tick 写一次 fog.json（0.4s×5=2s）
local FOG_MAX_CELLS = 40000   -- 网格上限，防异常 GetSize 把内存撑爆

local FOG_PATH = EXCHANGE .. "fog.json"
local MAPAPI_PATH = EXCHANGE .. "mapapi.json"

-- 位图状态。世界切换（StartNextInstance）会重建 Lua 状态，这里自然重置。
local fog_state = nil

-- GetSize 返回的是**多个值**，不是表：
--   mainfunctions.lua:606  save.map.width, save.map.height = ground.Map:GetSize()
-- 旧代码写成 { map:GetSize() } 再取 [1]，那是碰巧也能跑，但语义是错的。
-- 这里两种形态都兼容：多返回值优先，退回表。
local function fog_map_size(map)
    local w, h = nil, nil
    pcall(function()
        local a, b = map:GetSize()
        if type(a) == "table" then
            a, b = a[1], a[2]
        end
        a, b = tonumber(a), tonumber(b)
        if a ~= nil and b ~= nil and a > 0 and b > 0 then
            w, h = math.floor(a), math.floor(b)
        end
    end)
    return w, h
end

-- 世界坐标 → cell 下标（不取整，可能越界；调用方自己判）
local function fog_gx_of(f, wx)
    return math.floor((wx / TILE_SIZE + f.w / 2.0) / f.cell)
end

local function fog_gz_of(f, wz)
    return math.floor((wz / TILE_SIZE + f.h / 2.0) / f.cell)
end

-- cell → 该 cell 中心的世界坐标。GetTileAtPoint 收世界坐标。
-- ★ 越界的 cell（gw=ceil(w/cell) 导致的最后一列/行）会返回 nil——
--   调用方必须把"越界"和"查不到"当成同一种处理：不标 rev。
--   真机抓到过引擎对越界 tile 硬 assert 崩溃（MapComponentBase.cpp:311），
--   GetTileAtPoint 虽然收世界坐标没有 assert，但保持一致的防御姿势。
local function fog_world_of_cell(f, gx, gz)
    local wx = (gx * f.cell + f.cell / 2 - f.w / 2.0) * TILE_SIZE
    local wz = (gz * f.cell + f.cell / 2 - f.h / 2.0) * TILE_SIZE
    return wx, wz
end

-- 这个 cell 的中心 tile 坐标是否落在地图内。越界 cell（ceil 取整多出来的
-- 那圈）不能去查地形/visited——TileVisited 对越界是 C++ assert 直接杀进程。
local function fog_cell_in_bounds(f, gx, gz)
    local half = math.floor(f.cell / 2)
    local tx = gx * f.cell + half
    local tz = gz * f.cell + half
    return tx >= 0 and tx < f.w and tz >= 0 and tz < f.h
end

-- 单点地形查询。返回 nil = 查不到（引擎没这 API / 抛错），调用方必须保留
-- ter='2' 并把格子留在队列里——绝不能在查不到的情况下标 rev，那会破坏硬保证。
local function fog_tile_at(map, wx, wz)
    return safe(function() return map:GetTileAtPoint(wx, 0, wz) end, nil)
end

local function fog_alloc(map)
    local w, h = fog_map_size(map)
    if w == nil or h == nil then return nil end
    local c = FOG_CELL
    local gw = math.ceil(w / c)
    local gh = math.ceil(h / c)
    if gw <= 0 or gh <= 0 or gw * gh > FOG_MAX_CELLS then return nil end

    local ground = gv("GROUND")
    -- GROUND.IMPASSABLE = 1（constants.lua:353）。GROUND 取不到时退回 1：
    -- 常量是引擎公开的固定值，退回它比"把全图当陆地"安全得多。
    local imp = (ground ~= nil and ground.IMPASSABLE ~= nil) and ground.IMPASSABLE or 1

    local f = {
        map = map,
        w = w, h = h,
        cell = c, gw = gw, gh = gh,
        imp = imp,
        rev = {}, ter = {},     -- 1 基数组，每个元素是单字符
        queue = {}, queued = {}, -- 待查地形的 cell 索引（FIFO）
        retry = {},             -- 每格地形查询失败次数（防永久空转）
        dead = 0,               -- 放弃的格数（GetTileAtPoint 多次查不到）
        rev_count = 0,
        ticks = 0,
        fill_cursor = 1,         -- 全图粗地形补全游标（只写 ter，绝不写 rev）
        fill_done = false,
        tv_cursor = 1, tv_passes = 0,
        src = "self",
        tv_call = nil,          -- 探测成功才赋成 function(gx,gz)->bool
    }
    local n = gw * gh
    for i = 1, n do
        f.rev[i] = "0"
        f.ter[i] = "2"
    end
    return f
end

local function fog_index(f, gx, gz)
    return gz * f.gw + gx + 1     -- 契约是 0 基 i = gz*gw+gx，Lua 数组 1 基
end

-- ★ 唯一的"标已探"入口。
-- ter 已知 → 立刻置 rev='1'（硬保证成立：此刻 ter 一定不是 '2'）。
-- ter 未知 → 只排队，rev 保持 '0'，等 fog_pump_terrain 查好地形再一起置位。
local function fog_claim(f, i)
    if f.rev[i] == "1" then return end
    if f.ter[i] ~= "2" then
        f.rev[i] = "1"
        f.rev_count = f.rev_count + 1
    elseif not f.queued[i] then
        f.queued[i] = true
        f.queue[#f.queue + 1] = i
    end
end

-- 源 A：玩家揭示半径内的 cell 全部标已探。
--
-- 判定用"点到 cell 矩形的最短距离 <= 半径"，即揭示圆**碰到**的格子都算看见。
-- 不用"圆心距离"：半径(32 世界单位)正好等于一个 cell 的边长，用圆心距离
-- 会退化成"只有脚下那一格"，白丢相邻格；用矩形距离最坏也就 2×2。
-- 仍然保守：宁可少标（后面补走一圈），不可多标（留下永远发现不了的洞）。
local function fog_reveal(f, px, pz)
    local r = FOG_REVEAL_TILES * TILE_SIZE
    local gx0 = fog_gx_of(f, px - r)
    local gx1 = fog_gx_of(f, px + r)
    local gz0 = fog_gz_of(f, pz - r)
    local gz1 = fog_gz_of(f, pz + r)
    if gx0 < 0 then gx0 = 0 end
    if gz0 < 0 then gz0 = 0 end
    if gx1 > f.gw - 1 then gx1 = f.gw - 1 end
    if gz1 > f.gh - 1 then gz1 = f.gh - 1 end

    local r2 = r * r
    local half_w = f.w / 2.0
    local half_h = f.h / 2.0
    for gz = gz0, gz1 do
        local z0 = (gz * f.cell - half_h) * TILE_SIZE
        local z1 = ((gz + 1) * f.cell - half_h) * TILE_SIZE
        for gx = gx0, gx1 do
            local x0 = (gx * f.cell - half_w) * TILE_SIZE
            local x1 = ((gx + 1) * f.cell - half_w) * TILE_SIZE
            -- 点到轴对齐矩形的距离
            local dx = 0
            if px < x0 then dx = x0 - px elseif px > x1 then dx = px - x1 end
            local dz = 0
            if pz < z0 then dz = z0 - pz elseif pz > z1 then dz = pz - z1 end
            if dx * dx + dz * dz <= r2 then
                fog_claim(f, fog_index(f, gx, gz))
            end
        end
    end
end

-- 地形查询队列：单 tick 最多 FOG_TERRAIN_BUDGET 次，超出的原序留到下个 tick。
-- 查成功的格子：ter 落值 → 同一步里置 rev='1'（或补上之前排队时没置的）。
--
-- ★ 查不到（nil）时不能无限重排：万一 GetTileAtPoint 在这个版本上不可用，
-- 队列会永久空转，每 tick 白烧 256 次 pcall。所以每格记失败次数，
-- 超过 FOG_TERRAIN_MAX_RETRY 就放弃——**ter 保持 '2'、rev 保持 '0'**，
-- 硬保证（rev=='1' ⟹ ter!='2'）依然成立，只是那格永远算"未探明"。
local FOG_TERRAIN_MAX_RETRY = 5

local function fog_pump_terrain(f)
    local q = f.queue
    if #q == 0 then return 0 end
    local rest = {}
    local n = 0
    for k = 1, #q do
        local i = q[k]
        if n >= FOG_TERRAIN_BUDGET then
            rest[#rest + 1] = i              -- 预算用完：原样留到下个 tick
        elseif f.ter[i] ~= "2" then
            f.queued[i] = nil                -- 已经由别的路径查好了，出队
            if f.rev[i] ~= "1" then
                f.rev[i] = "1"
                f.rev_count = f.rev_count + 1
            end
        else
            local gx = (i - 1) % f.gw
            local gz = math.floor((i - 1) / f.gw)
            local wx, wz = fog_world_of_cell(f, gx, gz)
            local tile = fog_tile_at(f.map, wx, wz)
            n = n + 1
            if tile == nil then
                local tries = (f.retry[i] or 0) + 1
                if tries <= FOG_TERRAIN_MAX_RETRY then
                    f.retry[i] = tries
                    rest[#rest + 1] = i      -- 查不到：留队重试，**不置 rev**
                else
                    f.queued[i] = nil        -- 多次查不到：放弃该格，ter 留在 '2'
                    f.dead = (f.dead or 0) + 1
                end
            else
                f.ter[i] = (tile == f.imp) and "1" or "0"
                f.queued[i] = nil
                f.rev[i] = "1"
                f.rev_count = f.rev_count + 1
            end
        end
    end
    f.queue = rest
    return n
end

-- 全图粗地形补全：识别海岸线需要先知道"海在哪"，只靠玩家揭示圈太慢。
-- 只写 ter、不写 rev —— 已探位图仍然只由玩家真实视野决定，分类判据不变。
-- 单 tick 有预算，扫完即停；世界切换时 fog_alloc 重建，自动重扫。
local function fog_fill_terrain(f)
    if f.fill_done then return 0 end
    local total = f.gw * f.gh
    local n = 0
    while n < FOG_FILL_BUDGET and f.fill_cursor <= total do
        local i = f.fill_cursor
        f.fill_cursor = i + 1
        if f.ter[i] == "2" then
            local gx = (i - 1) % f.gw
            local gz = math.floor((i - 1) / f.gw)
            if fog_cell_in_bounds(f, gx, gz) then
                local wx, wz = fog_world_of_cell(f, gx, gz)
                local tile = fog_tile_at(f.map, wx, wz)
                n = n + 1
                if tile ~= nil then
                    f.ter[i] = (tile == f.imp) and "1" or "0"
                end
            end
        end
    end
    if f.fill_cursor > total then f.fill_done = true end
    return n
end

-- 源 B：引擎 visited 位图的扫掠。只在探测成功（f.tv_call ~= nil）时跑。
-- 目的不是"探图"，是补"玩家没走到但引擎说见过"的格子（开局送的视野）。
-- 全图最多 FOG_TV_MAX_PASSES 遍就停：万一引擎对未访问格返回 false 而不是
-- nil，扫掠虽然能收敛，但没必要让它变成永久的后台开销。
--
-- ★ 单位陷阱：TileVisited 收的是 **tile** 坐标（和 GetTileCoordsAtPoint
-- 同一套），不是本文件网格的 cell 下标。这里必须做 cell → tile 换算，
-- 取 cell 中心那一格作为代表。写错过一次：直接把 gx,gz 传下去，
-- 结果扫到的全是地图左上角那一小片，看起来"能用"但数据是错的。
local function fog_sweep_visited(f)
    if f.tv_call == nil then return 0 end
    local total = f.gw * f.gh
    if f.tv_passes >= FOG_TV_MAX_PASSES then return 0 end
    local n = 0
    while n < FOG_SCAN_BUDGET and f.tv_passes < FOG_TV_MAX_PASSES do
        local i = f.tv_cursor
        f.tv_cursor = i + 1
        if f.tv_cursor > total then
            f.tv_cursor = 1
            f.tv_passes = f.tv_passes + 1
        end
        if f.rev[i] ~= "1" then
            local gx = (i - 1) % f.gw
            local gz = math.floor((i - 1) / f.gw)
            -- ★ 硬边界检查（真机抓到的崩溃：MapComponentBase.cpp:311
            --   Assert failure '(0 <= x) && x < mTileGrid->Width()'）。
            --   引擎对越界 tile 是 assert 直接杀进程，pcall 救不了
            --   （assert 不是 Lua 错误，是 C++ 侧的硬断言）。
            --   gw=ceil(w/cell) 时最后一列/行的中心 tile 可能 ≥ w，
            --   比如 w=201 → gw=26，最后一列中心 tile x=204 ≥ 201 就爆。
            if fog_cell_in_bounds(f, gx, gz) then
                local tx = gx * f.cell + math.floor(f.cell / 2)
                local tz = gz * f.cell + math.floor(f.cell / 2)
                local ok, v = pcall(f.tv_call, tx, tz)
                if ok and v == true then
                    fog_claim(f, i)
                end
            end
        end
        n = n + 1
    end
    return n
end

-----------------------------------------------------------------------------
-- 一次性 API 探测：单机版 Map 到底暴露了什么
--
-- 二进制里 grep -i explor → **0 命中**（这就是旧实现的死因）。
-- 但 Map 方法簇里确实有 visited 相关符号（strings 连续区块）：
--   GetTileMap IsLand IsShore IsBuildableWater IsWater IsTileGridValid
--   GetClosestTileDist GetNumWalkableTiles GetNumVisitedTiles GetIslandAtPoint
--   SetNavFromString GetNavStringEncode ... TileVisited ResetVisited VisitTile
--   Replace Fill GetTileCoordsAtPoint GetTileAtPoint GetTile SetTile
-- 这个区块里 GetTileAtPoint/GetTileCoordsAtPoint 是真机已验证在跑的方法，
-- 所以它确实是 Map 类。但**单格** TileVisited 的签名官方脚本里查不到
-- （stats.lua / overseer.lua 只用集总数 GetNumVisitedTiles()），只能实测。
--
-- 只读探测：**绝不调用 VisitTile / ResetVisited**（那是写操作，违反 docs/rules.md）。
-- 判准：玩家脚下的格子必然已访问——哪种读法在那里返回 true，就是它。
-----------------------------------------------------------------------------

local function fog_jval(v)
    if v == nil then return "null" end
    local t = type(v)
    if t == "boolean" then return v and "true" or "false" end
    if t == "number" then return num(v, 0) end
    return str(tostring(v))
end

-- 探测一段函数是否可调用且返回 true。cand 是 thunk（无参闭包）。
local function fog_try_true(cand)
    local ok, v = pcall(cand)
    if ok and v == true then return true, v end
    return false, (ok and v or nil)
end

local function fog_probe(f, px, pz)
    local map = f.map
    local parts = {}
    local function put(k, v) parts[#parts + 1] = string.format('"%s":%s', k, v) end

    put("map_ok", "true")
    put("px", num(px, 2))
    put("pz", num(pz, 2))
    put("size", string.format("[%d,%d]", f.w, f.h))
    put("cell", string.format("%d", f.cell))
    put("gw", string.format("%d", f.gw))
    put("gh", string.format("%d", f.gh))

    -- 玩家所在 tile（用于判准）。GetTileCoordsAtPoint 是真机已验证的调用。
    local tx, tz = nil, nil
    pcall(function()
        local a, b = map:GetTileCoordsAtPoint(px, 0, pz)
        tx, tz = tonumber(a), tonumber(b)
    end)
    if tx == nil or tz == nil then
        -- 兜底：用本文件自己的换算（与引擎公式同一套）
        tx = math.floor(px / TILE_SIZE + f.w / 2.0)
        tz = math.floor(pz / TILE_SIZE + f.h / 2.0)
    end
    put("tile_coords", string.format("[%d,%d]", tx, tz))

    -- 1) 方法存在性（用 type 判断，不调用）
    local names = {
        "GetTileMap", "IsLand", "IsShore", "IsBuildableWater", "IsWater",
        "IsTileGridValid", "GetClosestTileDist", "GetNumWalkableTiles",
        "GetNumVisitedTiles", "GetIslandAtPoint", "GetTileXYAtPoint",
        "GetStringEncode", "GetTileCoordsAtPoint", "GetTileAtPoint",
        "GetTile", "TileVisited", "ResetVisited", "VisitTile",
        "explored", "IsExplored", "IsVisibleAtPoint",
    }
    local present, absent = {}, {}
    for _, nm in ipairs(names) do
        local t = type(safe(function() return map[nm] end, nil))
        if t == "function" then
            present[#present + 1] = string.format('"%s"', nm)
        elseif t ~= "nil" then
            present[#present + 1] = string.format('"%s:%s"', nm, t)
        else
            absent[#absent + 1] = string.format('"%s"', nm)
        end
    end
    put("present", "[" .. table.concat(present, ",") .. "]")
    put("absent", "[" .. table.concat(absent, ",") .. "]")

    -- 2) GetNumVisitedTiles：>0 说明引擎真的在记 visited，这是源 B 的前提
    local nvis = nil
    pcall(function() nvis = tonumber(map:GetNumVisitedTiles()) end)
    put("num_visited", fog_jval(nvis))

    -- 3) 交叉验证地形 API。注意 IsWater 收的是 **tile 枚举值**不是坐标：
    --    savegamepatcher.lua:137  local tile = Map:GetTileAtPoint(...) ; Map:IsWater(tile)
    local tile_here = fog_tile_at(map, px, pz)
    put("tile_at_point", fog_jval(tile_here))
    local land_xy, land_tile = nil, nil
    if tx ~= nil then
        pcall(function() land_xy = map:IsLand(tx, tz) end)
    end
    if tile_here ~= nil then
        pcall(function() land_tile = map:IsLand(tile_here) end)
    end
    put("IsLand_xy", fog_jval(land_xy))
    put("IsLand_tileid", fog_jval(land_tile))
    local water_tile = nil
    if tile_here ~= nil then
        pcall(function() water_tile = map:IsWater(tile_here) end)
    end
    put("IsWater_tileid", fog_jval(water_tile))

    -- 4) TileVisited 签名实测。玩家脚下必然已访问，用它当判准。
    local sigs = {
        { "xy",   function() return map:TileVisited(tx, tz) end },
        { "idx",  function() return map:TileVisited(tx + tz * f.w) end },
        { "xyz",  function() return map:TileVisited(tx, 0, tz) end },
    }
    local v3 = gv("Vector3")
    if v3 ~= nil then
        sigs[#sigs + 1] = { "vec3", function()
            return map:TileVisited(v3(px, 0, pz))
        end }
    end
    local hit_sig, tv_results = nil, {}
    for _, s in ipairs(sigs) do
        local ok, v = fog_try_true(s[2])
        tv_results[#tv_results + 1] = string.format('"%s":%s', s[1], fog_jval(v))
        if ok and hit_sig == nil then hit_sig = s[1] end
    end
    put("tv_here", "{" .. table.concat(tv_results, ",") .. "}")

    -- 5) 反例：一个大概率没访问过的格子，应当返回 false —— 用来区分
    --    "返回 false" 和 "调用不支持"这两种情况。
    local fx, fz = tx + 40, tz
    local tv_far = nil
    pcall(function()
        if hit_sig == "xy" then
            tv_far = map:TileVisited(fx, fz)
        elseif hit_sig == "idx" then
            tv_far = map:TileVisited(fx + fz * f.w)
        elseif hit_sig == "xyz" then
            tv_far = map:TileVisited(fx, 0, fz)
        end
    end)
    put("tv_far", fog_jval(tv_far))

    -- 6) 定论：决定 rev 用不用源 B。
    -- ★ 回调收的是 **tile** 坐标（tx,tz），不是网格 cell 下标。
    -- 签名定名就叫 tx/tz，避免调用方（fog_sweep_visited）再传错单位。
    if hit_sig == "xy" then
        f.tv_call = function(tx, tz) return map:TileVisited(tx, tz) end
    elseif hit_sig == "idx" then
        f.tv_call = function(tx, tz) return map:TileVisited(tx + tz * f.w) end
    elseif hit_sig == "xyz" then
        f.tv_call = function(tx, tz) return map:TileVisited(tx, 0, tz) end
    end
    f.src = (f.tv_call ~= nil) and "tilevisited+self" or "self"
    put("tv_sig", str(hit_sig or "none"))
    put("src", str(f.src))
    put("ver", "2")

    write_file(MAPAPI_PATH, "{" .. table.concat(parts, ",") .. "}")
    log("迷雾 API 探测完成：TileVisited=%s src=%s（详见 mapapi.json）",
        tostring(hit_sig or "不可用"), f.src)
end

-----------------------------------------------------------------------------
-- 落盘：严格按契约第 2 节。rev/ter 等长，i = gz*gw+gx（0 基）
-----------------------------------------------------------------------------

local function fog_write(f, px, pz)
    local ptx = px / TILE_SIZE + f.w / 2.0
    local ptz = pz / TILE_SIZE + f.h / 2.0
    local ox = (-f.w / 2.0) * TILE_SIZE    -- 网格原点(gx=0,gz=0)的世界坐标
    local oz = (-f.h / 2.0) * TILE_SIZE
    local body = string.format(
        '{"ok":true,"ver":2,"src":%s,"cell":%d,"gw":%d,"gh":%d,"w":%d,"h":%d,'
        .. '"ox":%s,"oz":%s,"px":%s,"pz":%s,"ptx":%s,"ptz":%s,'
        .. '"nrev":%d,"dead":%d,"q":%d,'
        .. '"rev":"%s","ter":"%s"}',
        str(f.src), f.cell, f.gw, f.gh, f.w, f.h,
        num(ox, 1), num(oz, 1), num(px, 2), num(pz, 2),
        num(ptx, 1), num(ptz, 1),
        f.rev_count, f.dead or 0, #f.queue,
        table.concat(f.rev), table.concat(f.ter))
    return write_file(FOG_PATH, body)
end

-----------------------------------------------------------------------------
-- 每个采样 tick 的增量维护入口（sample_state 里调用）
-----------------------------------------------------------------------------

fog_step = function()
    -- 未进世界：map 取不到就安静退出，**绝不写坏文件**
    local world = safe(function() return get_world() end, nil)
    if world == nil then return end
    local map = safe(function() return world.Map end, nil)
    if map == nil then return end
    if player == nil or not player:IsValid() then return end

    local f = fog_state
    -- 换世界（新 Map 对象）或尺寸变了 → 位图必须重建。
    -- 契约说"StartNextInstance 会重建 Lua 状态、位图自然重置"，那是最常见路径；
    -- 但同一进程里换世界的路径不止一条，靠对象/尺寸比对兜住，避免拿旧图新图混算。
    if f ~= nil then
        local w2, h2 = fog_map_size(map)
        if f.map ~= map or w2 ~= f.w or h2 ~= f.h then
            f = nil
            fog_state = nil
        end
    end
    if f == nil then
        f = fog_alloc(map)
        if f == nil then return end        -- 尺寸取不到/异常：这一 tick 放弃
        fog_state = f
        local p0 = player_pos()
        fog_probe(f, p0[1], p0[3])         -- 一次性探测，结果落 mapapi.json
    end

    f.ticks = f.ticks + 1
    local p = player_pos()
    local px, pz = p[1], p[3]

    -- 顺序有讲究：先"标已探"（这一步只排队/或对已知地形置位），
    -- 再统一跑地形队列把 ter 落下来。rev 永远不会先于 ter 出现。
    fog_reveal(f, px, pz)
    fog_sweep_visited(f)
    fog_pump_terrain(f)
    fog_fill_terrain(f)

    -- 第一次立刻出文件，之后每 FOG_WRITE_EVERY 个 tick 一次。
    if f.ticks == 1 or (f.ticks % FOG_WRITE_EVERY) == 0 then
        fog_write(f, px, pz)
    end
end

---------------------------------------------------------------------------
-- 海岸线识别：玩家周围 ±COAST_R tile 的 1-tile 地形细网格
--
-- 为什么不复用 fog 的 8-tile cell：8 tile = 32 世界单位，投到屏幕上是一块
-- 半屏大的方块，画不出海岸线。fog 的全图粗地形只负责回答"海在哪个方向"；
-- 这里单独维护一个局部细网格，只认玩家附近，每移动一格增量补齐。
--
-- 判据只用引擎地形（只读）：GetTileAtPoint 取 tile，IsWater 判海，
-- 拿不到 IsWater 时退回 GROUND.IMPASSABLE。绝不改任何世界状态。
-- mask: '0'=陆地，'1'=海，'2'=未知/地图外。
---------------------------------------------------------------------------
local COAST_R = 16                 -- 半径（tile）：33×33，覆盖画面外一圈
local COAST_D = COAST_R * 2 + 1
local COAST_BUDGET = 256           -- 单 tick GetTileAtPoint 次数
local COAST_WRITE_EVERY = 3        -- 每 3 个采样 tick 写一次（约 5Hz）
local COAST_PATH = EXCHANGE .. "coast.json"

local coast_state = nil
local coast_ticks = 0

local function coast_is_sea(map, tile, imp)
    -- 先判引擎的 IMPASSABLE：这版单机（森林）的海就是 GROUND.IMPASSABLE，
    -- 而 IsWater 对这类 tile 返回 false。反过来先问 IsWater 会把整片海判成陆地。
    if tile == imp then return true end
    local w = safe(function() return map:IsWater(tile) end, nil)
    return w == true
end

local function coast_new(map, w, h, ptx, ptz)
    local ox, oz = ptx - COAST_R, ptz - COAST_R
    local c = {
        map = map, w = w, h = h,
        gw = COAST_D, gh = COAST_D, ox = ox, oz = oz,
        mask = {}, queue = {}, qi = 1, ticks = 0, imp = 1,
    }
    local ground = gv("GROUND")
    c.imp = (ground ~= nil and ground.IMPASSABLE ~= nil) and ground.IMPASSABLE or 1
    for i = 1, COAST_D * COAST_D do c.mask[i] = "2" end
    for gz = 0, COAST_D - 1 do
        for gx = 0, COAST_D - 1 do
            local tx, tz = ox + gx, oz + gz
            if tx >= 0 and tx < w and tz >= 0 and tz < h then
                c.queue[#c.queue + 1] = gz * COAST_D + gx + 1
            end
        end
    end
    return c
end

-- 窗口平移：把旧 mask 的重叠部分搬过来，只为新露出的格子排队。
-- 玩家每移动 1 tile 只新增约 2×33 个格子，预算 256 足够一 tick 补完。
local function coast_shift(c, ptx, ptz)
    local ox, oz = ptx - COAST_R, ptz - COAST_R
    if c.ox == ox and c.oz == oz then return end
    local old, old_ox, old_oz = c.mask, c.ox, c.oz
    local mask, queue = {}, {}
    for gz = 0, c.gh - 1 do
        for gx = 0, c.gw - 1 do
            local i = gz * c.gw + gx + 1
            local pgx = ox + gx - old_ox
            local pgz = oz + gz - old_oz
            local v = "2"
            if pgx >= 0 and pgx < c.gw and pgz >= 0 and pgz < c.gh then
                v = old[pgz * c.gw + pgx + 1] or "2"
            end
            mask[i] = v
            local tx, tz = ox + gx, oz + gz
            if v == "2" and tx >= 0 and tx < c.w and tz >= 0 and tz < c.h then
                queue[#queue + 1] = i
            end
        end
    end
    c.mask, c.ox, c.oz, c.queue, c.qi = mask, ox, oz, queue, 1
end

local function coast_pump(c)
    local n = 0
    while n < COAST_BUDGET and c.qi <= #c.queue do
        local i = c.queue[c.qi]
        c.qi = c.qi + 1
        local gx = (i - 1) % c.gw
        local gz = math.floor((i - 1) / c.gw)
        local tx, tz = c.ox + gx, c.oz + gz
        if tx >= 0 and tx < c.w and tz >= 0 and tz < c.h then
            -- tile 中心的世界坐标；越界点已在 coast_new/coast_shift 排除
            local wx = (tx + 0.5 - c.w / 2.0) * TILE_SIZE
            local wz = (tz + 0.5 - c.h / 2.0) * TILE_SIZE
            local tile = safe(function() return c.map:GetTileAtPoint(wx, 0, wz) end, nil)
            n = n + 1
            if tile ~= nil then
                c.mask[i] = coast_is_sea(c.map, tile, c.imp) and "1" or "0"
            else
                c.mask[i] = "2"
            end
        end
    end
    return n
end

local function coast_write(c, px, pz, ptx, ptz)
    local body = string.format(
        '{"ok":true,"ver":1,"ts":%d,"boot":%d,"w":%d,"h":%d,'
        .. '"ox":%d,"oz":%d,"gw":%d,"gh":%d,"px":%s,"pz":%s,"ptx":%d,"ptz":%d,'
        .. '"mask":"%s"}',
        os.time() or 0, tonumber(BOOT) or 0,
        c.w, c.h, c.ox, c.oz, c.gw, c.gh,
        num(px, 2), num(pz, 2), ptx, ptz,
        table.concat(c.mask))
    write_file(COAST_PATH, body)
end

coast_step = function()
    local world = safe(function() return get_world() end, nil)
    if world == nil then return end
    local map = safe(function() return world.Map end, nil)
    if map == nil then return end
    if player == nil or not player:IsValid() then return end

    local w, h = fog_map_size(map)
    if w == nil or h == nil then return end

    local p = player_pos()
    local px, pz = p[1], p[3]
    local ptx = math.floor(px / TILE_SIZE + w / 2.0)
    local ptz = math.floor(pz / TILE_SIZE + h / 2.0)

    local c = coast_state
    if c ~= nil and (c.map ~= map or c.w ~= w or c.h ~= h) then
        c = nil
        coast_state = nil
    end
    if c == nil then
        c = coast_new(map, w, h, ptx, ptz)
        coast_state = c
        coast_ticks = 0
    else
        coast_shift(c, ptx, ptz)
    end

    coast_pump(c)
    c.ticks = c.ticks + 1
    coast_ticks = coast_ticks + 1
    local drained = (#c.queue > 0 and c.qi > #c.queue)
    if coast_ticks >= COAST_WRITE_EVERY or drained then
        coast_ticks = 0
        coast_write(c, px, pz, ptx, ptz)
    end
end

-- 按条件找最近的实体。注意：草、树枝这些采集物身上并没有 "pickable" 标签，
-- 靠标签搜索会永远搜不到，只能用组件判断。
local function nearest(filter, radius)
    local p = player_pos()
    local ents = safe(function()
        return G.TheSim:FindEntities(p[1], 0, p[3], radius or 15, nil,
            { "FX", "NOCLICK", "INLIMBO", "DECOR", "player" })
    end, nil)
    if ents == nil then return nil, nil end

    local best, best_d = nil, nil
    for _, e in pairs(ents) do
        if e ~= nil and e:IsValid() and e ~= player and filter(e) then
            local ep = safe(function() return { e.Transform:GetWorldPosition() } end, nil)
            if ep ~= nil and ep[1] ~= nil then
                local dx, dz = ep[1] - p[1], ep[3] - p[3]
                local d = math.sqrt(dx * dx + dz * dz)
                if best == nil or d < best_d then best, best_d = e, d end
            end
        end
    end
    return best, best_d
end

-- "捡草"到底是捡草还是捡地上的草？统一成产物名，上层不用记 prefab
local GATHER_ALIAS = {
    grass = "cutgrass",
    cutgrass = "cutgrass",
    sapling = "twigs",
    twigs = "twigs",
    berrybush = "berries",
    berries = "berries",
    reeds = "cutreeds",
    carrot = "carrot",
}

local function do_gather(kind, radius)
    local want = GATHER_ALIAS[kind or ""] or kind
    local target, dist = nearest(function(e)
        local pk = e.components.pickable
        if pk == nil or pk.canbepicked ~= true then return false end
        -- ★ 必须同时判 caninteractwith（Pickable:Pick 的判据是两者都为真，
        --   pickable.lua:295）。蘑菇在非 open_time 时段、被采秃正在长的
        --   草丛，都是 canbepicked=true 但 caninteractwith=false ——
        --   PICK 会排进队列、引擎拒绝、角色**站着不动**，Python 侧等
        --   13 秒超时再发一次，永远循环。真机 23:15 铁证：人站在
        --   1.77 格外的 grass(ready=False) 旁边 25 秒零移动。
        --   entity_detail 的 ready 字段早就用对了这个判据，这里漏了，
        --   两处不一致 → Python 知道"采不到"却仍发指令给一个选中它的 mod。
        if pk.caninteractwith == false then return false end
        if want == nil or want == "" or want == "any" then return true end
        return pk.product == want or e.prefab == want
    end, radius)

    if target == nil then
        return false, string.format("半径 %s 内没有可采集的 %s（可能还没长好）",
            tostring(radius or 15), tostring(kind))
    end
    local inv = get_inv(player)
    if inv ~= nil and inv.IsFull ~= nil and inv:IsFull() then
        return false, "背包已满（15/15），采集产物放不下"
    end
    perform(G.BufferedAction(player, target, G.ACTIONS.PICK))
    local prod = safe(function() return target.components.pickable.product end, "?")
    return true, string.format("采集 %s（距离 %.1f，产出 %s）",
        tostring(target.prefab), dist or -1, tostring(prod))
end

local function do_pickup(kind, radius)
    local target, dist = nearest(function(e)
        local ii = e.components.inventoryitem
        if ii == nil or ii.owner ~= nil then return false end
        -- 活物也有 inventoryitem（兔子、鸟、蝴蝶），但它们被标了
        -- canbepickedup = false —— 这是引擎给"玩家用手拿不起来"的标记。
        -- 之前不判这个字段，AI 能直接把鸟捡进背包，等于绕过了规则。
        if ii.canbepickedup == false then return false end
        if kind == nil or kind == "" or kind == "any" then return true end
        return e.prefab == kind
    end, radius)

    if target == nil then
        return false, "附近没有可捡起的 " .. tostring(kind)
    end
    -- 背包 15 格满了以后，PICKUP 动作照样"开始"，但物品进不去。
    -- 早期版本在这里直接返回成功，上层会误以为捡到了，实际什么都没发生。
    local inv = get_inv(player)
    if inv ~= nil and inv.IsFull ~= nil and inv:IsFull() then
        return false, "背包已满（15/15），需要先腾出格子"
    end
    perform(G.BufferedAction(player, target, G.ACTIONS.PICKUP))
    return true, string.format("拾取 %s（距离 %.1f）", tostring(target.prefab), dist or -1)
end

local function missing_ingredients(builder, recipe)
    local missing = {}
    local inv = builder.inst.components.inventory
    for _, ing in pairs(recipe.ingredients or {}) do
        local need = math.max(1, math.ceil(ing.amount * (builder.ingredientmod or 1)))
        if inv == nil or not inv:Has(ing.type, need, true) then
            table.insert(missing, string.format("%s x%d", tostring(ing.type), need))
        end
    end
    return missing
end

local function do_craft(name, count)
    if name == nil or name == "" then return false, "craft 缺少 name" end
    local builder = player.components.builder
    if builder == nil then return false, "玩家没有 builder 组件" end

    local recipe = safe(function() return G.GetRecipe(name) end, nil)
    if recipe == nil then return false, "未知配方 " .. tostring(name) end

    if not builder:CanBuild(name) then
        local missing = missing_ingredients(builder, recipe)
        return false, "材料不足，还缺：" .. (#missing > 0 and table.concat(missing, "、") or "未知")
    end

    -- 一律走引擎的 MakeRecipe。
    --
    -- 它内部做的事是 PushAction(BufferedAction(BUILD))——和玩家在合成栏
    -- 点一下完全同一条路：材料、科技等级、距离、落点朝向全由引擎校验。
    --
    -- 之前为了绕开 HUD 的 OnItemEquip 崩溃（inventorybar.lua:991），
    -- 我们自己 SpawnPrefab + GiveItem，那是玩家做不到的事，等于作弊：
    -- 绕过了引擎对"这次合成是否合法"的全部判断。
    -- 正确做法是给那个崩溃打补丁（AddClassPostConstruct 已做），而不是另开一条路。
    local pt = nil
    if recipe.placer ~= nil then
        -- 只有建筑需要算落点。非建筑传 nil，引擎会默认用玩家脚下。
        local p = player_pos()
        local base = G.Vector3(p[1], 0, p[3])
        local rot = safe(function() return player.Transform:GetRotation() end, 0) or 0
        local radius = recipe.distance or 2.5

        local offset = safe(function()
            return G.FindWalkableOffset(base, math.rad(rot), radius, 12, false, false)
        end, nil)
        if offset ~= nil then pt = base + offset end

        if pt == nil or not builder:CanBuildAtPoint(pt, recipe) then
            for i = 0, 7 do
                local ang = math.rad(rot + i * 45)
                local cand = G.Vector3(p[1] - math.sin(ang) * radius, 0, p[3] - math.cos(ang) * radius)
                if builder:CanBuildAtPoint(cand, recipe) then pt = cand break end
            end
        end
        if pt == nil then return false, "附近没有可放置的空地" end
    end

    local times = math.max(1, tonumber(count) or 1)
    local started = 0
    for _ = 1, times do
        if builder:MakeRecipe(recipe, pt, 0) then started = started + 1 else break end
    end
    if started == 0 then return false, "MakeRecipe 拒绝执行" end
    return true, string.format("开始造 %s x%d（走引擎建造动作）", tostring(name), started)
end

local function do_cookpot(kind, radius)
    -- ★ 锅（cookpot）≠ 火堆（campfire/firepit）：
    --   火堆有 cooker 组件，ACTIONS.COOK 走 CookItem(单个)→直接出熟食；
    --   锅是 stewer 组件（cookpot.lua:240 只有 container.type="cooker"），
    --   要先把 4 格食材 STORE 进 container，再 ACTIONS.COOK 触发
    --   Stewer:StartCooking()（actions.lua:500），最后 HARVEST 收成品。
    --   旧 do_cook 的 nearest(cooker~=nil) 永远找不到锅，肉丸因此做不出来。
    -- 合规：全程走 BufferedAction，与玩家点鼠标同一条路，不直调组件。
    local pot = nearest(function(e)
        return e.components.stewer ~= nil
    end, radius or 12)
    if pot == nil then
        return false, "附近没有锅（cookpot），先造一口"
    end
    local st = pot.components.stewer
    if st.cooking or st.done then
        return false, "锅正在煮 / 已煮好，先 HARVEST"
    end
    local inv = get_inv(player)
    if inv == nil then return false, "背包不可用" end
    local items = safe(function()
        return inv:GetItems(function() return true end)
    end, nil) or {}
    -- 允许上层指定 4 格食材（逗号分隔的 prefab 名）；没给就按"能下锅的"
    -- 顺序自动挑（Python 侧 strategy.meatball_ingredients 已经算好）。
    local wanted = {}
    if kind ~= nil and kind ~= "" and kind ~= "any" then
        for name in string.gmatch(kind, "[^,]+") do
            wanted[#wanted + 1] = name
        end
    end
    local picks = {}
    if #wanted > 0 then
        -- wanted 里允许重复名字（如 monstermeat,berries,berries,berries）。
        -- ★ 每格都**重新查一次背包**：STORE 会把整堆（或 1 个）从 owner
        --   移除，上一格用过的实体引用下一格可能已失效（entityscript.lua
        --   的 RemoveFromOwner）。重新 GetItems 才能拿到还剩下的那份。
        for _, name in ipairs(wanted) do
            local cur = safe(function()
                return inv:GetItems(function() return true end)
            end, nil) or {}
            for _, it in pairs(cur) do
                if it ~= nil and it.prefab == name then
                    picks[#picks + 1] = it
                    break
                end
            end
        end
        if #picks < #wanted then
            -- 背包实际凑不齐 4 格也允许（肉丸 test 只要求 ≥1 肉），
            -- 有多少投多少，别因为少一格就整个失败。
            log("cookpot：指定 %d 格，实际只凑到 %d 格", #wanted, #picks)
        end
    else
        -- 没指定：挑可烹饪的 / 肉 / 常见填充物，最多 4 格
        for _, it in pairs(items) do
            if it ~= nil and (it.components.cookable ~= nil
                    or it.components.edible ~= nil) then
                picks[#picks + 1] = it
                if #picks >= 4 then break end
            end
        end
    end
    if #picks == 0 then
        return false, "背包里没有可下锅的食材"
    end
    -- ★ 4 格必须**分帧**投：loco:PushAction 每次都 self:Clear() 清掉
    --   上一个动作（locomotor.lua:258），player:PushBufferedAction 也会
    --   Fail 掉前一个 bufferedaction（entityscript.lua:891）。同一 tick
    --   连发 4 次 STORE 只有最后一次生效，锅投不满 → CanCook() 为假。
    --   用 DoTaskInTime 串成一条 0.12s 间隔的链（与 start_chop_loop 同款），
    --   最后再 COOK。全程走 BufferedAction，不直调 stewer 组件。
    -- ★ 每一格都**按名字重新查背包**：STORE 会把食材从 owner 移除，
    --   之前缓存的实体引用到下一帧已经失效（尤其同名的 3 份 berries）。
    local names = {}
    for _, it in ipairs(picks) do names[#names + 1] = tostring(it.prefab) end
    local i = 0
    local function store_next()
        i = i + 1
        if i <= #names then
            local cur = safe(function()
                return inv:GetItems(function() return true end)
            end, nil) or {}
            local it = nil
            for _, e2 in pairs(cur) do
                if e2 ~= nil and e2.prefab == names[i] then it = e2 break end
            end
            if it ~= nil then
                perform(G.BufferedAction(player, pot, G.ACTIONS.STORE, it))
            end
            player:DoTaskInTime(0.12, store_next)
        else
            -- 格子都投完了，触发 Stewer:StartCooking()（引擎校验数量、算配方）
            perform(G.BufferedAction(player, pot, G.ACTIONS.COOK))
        end
    end
    store_next()
    return true, string.format("锅开始投 %d 份食材（分帧）并会自动开煮（%s）",
        #picks, table.concat(names, "+"))
end

local function do_harvest_pot(radius)
    -- 煮好后收成品（肉丸）。ACTIONS.HARVEST 走 Stewer:Harvest()，
    -- 引擎 SpawnPrefab(product) 并给玩家，不自己造物。
    local pot = nearest(function(e)
        return e.components.stewer ~= nil and e.components.stewer.done
    end, radius or 12)
    if pot == nil then return false, "附近没有煮好的锅" end
    perform(G.BufferedAction(player, pot, G.ACTIONS.HARVEST))
    return true, "收了锅里的成品"
end

local function do_cook(kind, radius)
    local fire, fdist = nearest(function(e) return e.components.cooker ~= nil end, radius or 12)
    if fire == nil then
        return false, "附近没有可用的火源（需要已点燃的 campfire / firepit）"
    end

    local inv = get_inv(player)
    if inv == nil then return false, "背包不可用" end

    local item = nil
    local items = safe(function() return inv:GetItems(function() return true end) end, nil) or {}
    for _, it in pairs(items) do
        if it ~= nil and it.components.cookable ~= nil then
            if kind == nil or kind == "" or kind == "any" or it.prefab == kind then
                item = it
                break
            end
        end
    end
    if item == nil then
        return false, "背包里没有可烹饪的食材" .. (kind and ("（要求 " .. tostring(kind) .. "）") or "")
    end

    perform(G.BufferedAction(player, fire, G.ACTIONS.COOK, item))
    return true, string.format("把 %s 放到 %s 上烤（火堆距离 %.1f）",
        tostring(item.prefab), tostring(fire.prefab), fdist or -1)
end

-- 有 edible 组件不等于"能吃"。草和树枝都有 edible，foodtype 是 ROUGHAGE，
-- 吃下去顶 10 点饿，代价是做火把的材料没了。
-- 之前 AI 就这么陷进死循环：吃草 → 没材料做火把 → 再去采草 → 又吃掉。
local BAD_FOODTYPE = {
    ROUGHAGE = true,   -- 草、树枝
    WOOD = true,       -- 木头、活木
    ELEMENTAL = true,  -- 宝石、金块这类"可食用"的奇物
    HORRIBLE = true,   -- 怪物料理里的恶心玩意
}

-- 挑一件真的能顶饿的：类型不是材料，且饱食度大于零。
-- 多件可选时挑饱食度最高的，别留着浆果去吃花瓣。
local function pick_food(kind, allow_harm)
    local inv = get_inv(player)
    if inv == nil then return nil end
    local items = safe(function() return inv:GetItems(function() return true end) end, nil) or {}

    -- 两轮挑：先只要"不掉血"的，实在没有才考虑掉血的。
    -- 之前只看饱食度，于是红蘑菇（-血）和怪物肉照吃不误——
    -- 用户看到的就是"吃着吃着血掉下去了，它还在吃"。
    local fallback, fallback_hunger = nil, 0
    local best, best_hunger = nil, 0
    for _, it in pairs(items) do
        if it ~= nil and it.components.edible ~= nil then
            local ed = it.components.edible
            local badtype = ed.foodtype ~= nil and BAD_FOODTYPE[ed.foodtype]
            local hunger = ed.hungervalue or 0
            local health = ed.healthvalue or 0
            local sanity = ed.sanityvalue or 0
            local want = (kind == nil or kind == "" or kind == "any" or it.prefab == kind)
            if want and not badtype then
                -- 掉血 OR 掉大量理智（绿蘑菇生吃 -50 理智）的都算"有害食物"，
                -- 快饿死时才吃。之前只看掉血，绿蘑菇 health=0 不掉血，
                -- 会被当"安全食物"生吃掉 50 理智——理智是隐形的血，掉狠了
                -- 会刷 crawlinghorror。所以这里把"掉理智"也算进去。
                --
                -- ★ 阈值必须与 agent/strategy.py 的 is_safe_food()/
                --   is_harmful_food() 逐条对齐，否则两侧判据打架会造出
                --   永久失败的进食循环：Python 侧 safe_food 认蓝蘑菇能吃
                --   → 生成 cook_and_eat → 这里把蓝蘑菇（+20血/-15智）判成
                --   有害 → 回「背包里没有不掉血的吃的」→ 上层 3 次无进展
                --   转 explore → 回来再试，饱食度一路掉到 0（第 1 世饿死）。
                --   统一规则：
                --     health >= -5 且 sanity >= -10        → 安全
                --     或 health >= 5 且 sanity >= -20       → 安全（明显回血，
                --                                            容忍轻度掉智）
                --   其余（health < -5 或 sanity < -10）    → 有害
                local harmful = (health < -5) or (sanity < -10)
                if harmful and health >= 5 and sanity >= -20 then
                    harmful = false
                end
                if harmful then
                    if hunger > fallback_hunger then
                        fallback, fallback_hunger = it, hunger
                    end
                elseif hunger > best_hunger then
                    best, best_hunger = it, hunger
                end
            end
        end
    end
    if best ~= nil then return best end
    if allow_harm ~= nil and tonumber(allow_harm) == 1 then return fallback end
    return nil
end

local function do_eat(kind, allow_harm)
    local inv = get_inv(player)
    if inv == nil then return false, "背包不可用" end

    local item = pick_food(kind, allow_harm)
    if item == nil then
        if allow_harm == nil or tonumber(allow_harm) ~= 1 then
            return false, "背包里没有不掉血的吃的（快饿死时才吃红蘑菇/怪物肉）"
        end
        return false, "背包里没有能顶饿的东西（草和树枝不算）"
    end

    -- 目标留空，让 EAT.fn 走 invobject 分支
    perform(G.BufferedAction(player, nil, G.ACTIONS.EAT, item))
    local hunger = safe(function() return item.components.edible:GetHunger(player) end, nil)
    local health = safe(function() return item.components.edible:GetHealth(player) end, nil)
    return true, string.format("吃 %s（+%s 饥饿 / %s 血）",
        tostring(item.prefab), tostring(hunger or "?"), tostring(health or "?"))
end

local function do_equip(name)
    local inv = get_inv(player)
    if inv == nil then return false, "背包不可用" end
    -- 同名物品可能有好几件（典型：一堆火把，有的快烧完、有的是新的）。
    -- 以前取第一个就 break，于是"换火把"换到的常常还是最旧那根残渣，
    -- 上层判"燃料还低"、又造一把，草枝白烧。带 fueled 组件的优先取燃料最多的。
    local item = nil
    local best_fuel = -1.0
    for _, it in pairs(safe(function() return inv:GetItems(function() return true end) end, nil) or {}) do
        if it ~= nil and it.prefab == name and it.components.equippable ~= nil then
            local f = 1.0
            if it.components.fueled ~= nil then
                f = safe(function() return it.components.fueled:GetPercent() end, 1.0) or 1.0
            end
            if f > best_fuel then
                best_fuel = f
                item = it
            end
        end
    end
    if item == nil then return false, "背包里没有可装备的 " .. tostring(name) end

    -- 绝对不能直接 inv:Equip(item)。
    -- 那样绕过了 HUD 的槽位记账，inventorybar 在 OnItemEquip 里按槽位查
    -- 会拿到 nil，整个游戏弹警告并崩掉（inventorybar.lua:991）。
    -- 走 BufferedAction 才会走完 UI 那一整套事件。
    perform(G.BufferedAction(player, nil, G.ACTIONS.EQUIP, item))
    return true, "已装备 " .. tostring(name)
end


-- 丢弃背包里的一整堆东西。背包只有 15 格，塞满就**捡不进任何新东西**——
-- 石头、金块全在地上也拿不了，一本的 4 石 1 金永远进不来（真机第 2 世
-- D2 包 15/15，塞的是 pinecone 6 / petals 6 / 毒蘑菇这类占位物）。
-- 走 BufferedAction 而不是直接 RemoveItem：HUD 的槽位记账在动作回调里，
-- 直接删物品会让 inventorybar 拿到 nil 并崩（inventorybar.lua:991 那个坑）。
local function do_drop(name)
    local inv = get_inv(player)
    if inv == nil then return false, "背包不可用" end
    local item = nil
    for _, it in pairs(safe(function() return inv:GetItems(function() return true end) end, nil) or {}) do
        if it ~= nil and it.prefab == name then
            item = it
            break
        end
    end
    if item == nil then return false, "背包里没有 " .. tostring(name) end
    local pos = safe(function() return player:GetPosition() end, nil)
    local ok, err = perform(safe(function()
        return G.BufferedAction(player, nil, G.ACTIONS.DROP, item, pos)
    end, nil))
    if not ok then return false, tostring(err) end
    return true, "丢弃 " .. tostring(name)
end

---------------------------------------------------------------------------
-- 阶段四：下行指令通道（外部写 cmd.json，Mod 轮询执行）
---------------------------------------------------------------------------

local CMD_PATH = EXCHANGE .. "cmd.json"
local ACK_PATH = EXCHANGE .. "ack.json"
local HITLOG_PATH = EXCHANGE .. "hits.jsonl"
local last_seq = 0
local cmd_executed = 0
local cmd_failed = 0
-- last_seq 必须落盘：换世界（StartNextInstance）会销毁 Lua 状态。
-- 只留在内存里的话，新实例的 last_seq 归零，cmd.json 里残留的上一条
-- 指令会被再执行一遍——同一个动作在新世界里莫名重放一次。
local SEQSEEN_PATH = EXCHANGE .. ".seqseen"

local function read_file(path)
    if not io_ok then return nil end
    local ok, f = pcall(io.open, path, "r")
    if not ok or f == nil then return nil end
    local content = nil
    pcall(function() content = f:read("*a") f:close() end)
    return content
end

local function parse_kv(text)
    local t = {}
    for line in string.gmatch(text, "[^\r\n]+") do
        local k, v = string.match(line, "^%s*([%w_]+)%s*=%s*(.-)%s*$")
        if k ~= nil then t[k] = v end
    end
    return t
end

-- 恢复 last_seq（必须在 read_file 定义之后；定义顺序是 Lua 局部函数的硬约束）。
do
    local prev = read_file(SEQSEEN_PATH)
    if prev ~= nil then
        local n = tonumber(string.match(prev, "%d+"))
        if n ~= nil then last_seq = n end
    end
end

local function write_ack(seq, result, detail)
    local body = string.format("seq=%s\nresult=%s\ndetail=%s\nexecuted=%d\nfailed=%d\n",
        tostring(seq), tostring(result), tostring(detail or ""), cmd_executed, cmd_failed)
    write_file(ACK_PATH, body)
end

----------------------------------------------------------------------------
-- 关于"新建世界"：这里**没有**这个能力，而且是故意的。
--
-- 我们曾经用 SaveGameIndex:StartSurvivalMode(slot, "wilson", {}, cb, dlc)
-- 删档重建，第三次参数（世界生成选项）传了空表。空表让 tasks.lua 里的
-- GEN_PARAMETERS 丢掉 ROGEnabled / level_type，于是 require 到
-- map/standard_tasks（原版任务表，没有 Badlands），可关卡文件却是巨人国的
-- survival.lua（任务列表里有 Badlands），worldgen_main.lua:347
-- level.tasks 里找一个不存在的 task，直接 nil 崩，顺手把存档带走。
--
-- 结论：世界的生命周期归人。开哪一档、什么时候重开，都由玩家在
-- 主菜单里决定；AI 只接管"进入世界之后"的操作。
----------------------------------------------------------------------------
-- ============================================================
-- 连续砍树：一条指令砍倒一棵，而不是一刀一个来回
--
-- 之前一条 chop 指令只挥一斧，Python 等 1.7s 再发下一条，
-- 每斧要 2 秒；玩家自己砍只要 0.6 秒一斧。15 斧的大树 = 30 秒。
-- 现在第一条指令把树砍倒（每 0.55 秒一斧，引擎自己排），Python 只等结果。
--
-- chop_gen 是指令代数：任何新指令到来都会 +1，进行中的砍树循环
-- 在下一斧之前让位。这样用户点"停下"、Python 发紧急逃跑，
-- 最多 0.55 秒内就会响应，不会砍着树被猎犬咬死。
-- ============================================================
local chop_gen = 0

local function start_chop_loop(target)
    chop_gen = chop_gen + 1
    local mygen = chop_gen
    local swings = 0
    local function swing()
        if mygen ~= chop_gen then return end  -- 有更新的指令，让位
        if player == nil or not player:IsValid() then return end
        if swings >= 30 then
            log("砍树中止：%s 挥了 30 斧还没倒（workleft 异常）", tostring(target.prefab))
            return
        end
        local wk = target:IsValid() and target.components ~= nil
            and target.components.workable or nil
        if wk == nil or wk.workleft <= 0 then
            log("砍倒 %s，共 %d 斧", tostring(target.prefab), swings)
            return
        end
        perform(G.BufferedAction(player, target, G.ACTIONS.CHOP))
        swings = swings + 1
        player:DoTaskInTime(0.55, swing)
    end
    swing()
end

-- 锤击和砍树一样要连击：猪头棒 3 下、猪人房 4 下，一锤一条指令太慢。
-- 共用 chop_gen：任何新指令都会让正在进行的连锤让位（含"停止"）。
local function start_hammer_loop(target, hammer_item)
    chop_gen = chop_gen + 1
    local mygen = chop_gen
    local swings = 0
    local function swing()
        if mygen ~= chop_gen then return end
        if player == nil or not player:IsValid() then return end
        if swings >= 12 then
            log("锤击中止：%s 锤了 12 下还没坏", tostring(target.prefab))
            return
        end
        local wk = target:IsValid() and target.components ~= nil
            and target.components.workable or nil
        if wk == nil or wk.workleft <= 0 then
            log("锤掉 %s，共 %d 下", tostring(target.prefab), swings)
            return
        end
        perform(G.BufferedAction(player, target, G.ACTIONS.HAMMER, hammer_item))
        swings = swings + 1
        player:DoTaskInTime(0.6, swing)
    end
    swing()
end

-- ============================================================
-- 打1走1（kiting）：猎犬这类近战怪的攻击有前摇，打完立刻后退躲开它
-- 这一口，再翻身打。站桩硬拼会被猎犬（10 格/秒 > 人 6 格/秒）咬掉大半管血。
-- 节奏：打一下 → 0.4s 后退 3.5 格 → 0.6s 再打，约 1 秒一个周期。
-- ============================================================
local function start_kite_loop(target)
    chop_gen = chop_gen + 1
    local mygen = chop_gen
    local hits = 0
    local function strike()
        if mygen ~= chop_gen then return end
        if player == nil or not player:IsValid() then return end
        if target == nil or not target:IsValid() then return end
        local hp = target.components ~= nil and target.components.health or nil
        if hp == nil or hp:IsDead() then
            log("击杀 %s，共 %d 下（打1走1）", tostring(target.prefab), hits)
            return
        end
        if hits >= 30 then
            log("kite 中止：打了 %d 下还没死", hits)
            return
        end
        perform(G.BufferedAction(player, target, G.ACTIONS.ATTACK))
        hits = hits + 1
        player:DoTaskInTime(0.4, retreat)
    end
    local function retreat()
        if mygen ~= chop_gen then return end
        if player == nil or not player:IsValid() then return end
        if target == nil or not target:IsValid() then return end
        local ppos = safe(function() return { player.Transform:GetWorldPosition() } end, nil)
        local tpos = safe(function() return { target.Transform:GetWorldPosition() } end, nil)
        if ppos == nil or tpos == nil then return end
        local dx, dz = ppos[1] - tpos[1], ppos[3] - tpos[3]
        local dist = math.sqrt(dx * dx + dz * dz)
        if dist < 0.01 then dx, dz, dist = 1, 0, 1 end
        dx, dz = dx / dist, dz / dist
        local rx, rz = ppos[1] + dx * 3.5, ppos[3] + dz * 3.5
        perform(G.BufferedAction(player, nil, G.ACTIONS.WALKTO, nil, G.Vector3(rx, 0, rz)))
        player:DoTaskInTime(0.6, strike)
    end
    strike()
end

-- ============================================================
-- 连续挖矿：和砍树同构，只是动作换成 MINE
--
-- 为什么必须是 MINE 而不是复用 CHOP：石头的 workable.action 是 MINE，
-- 拿 CHOP 的 BufferedAction 去打，引擎直接拒（workleft 不动），
-- 表现出来就是"对着石头挥了一晚上，一块石头都没掉"。
-- 上限 40 下：大石头 6~8 下，40 是兜底，防止 workleft 被别的 mod 改坏后死循环。
-- ============================================================
local function start_mine_loop(target)
    chop_gen = chop_gen + 1
    local mygen = chop_gen
    local swings = 0
    local function swing()
        if mygen ~= chop_gen then return end
        if player == nil or not player:IsValid() then return end
        if swings >= 40 then
            log("挖矿中止：%s 挖了 40 下还没碎", tostring(target.prefab))
            return
        end
        local wk = target:IsValid() and target.components ~= nil
            and target.components.workable or nil
        if wk == nil or wk.workleft <= 0 then
            log("挖掉 %s，共 %d 下", tostring(target.prefab), swings)
            return
        end
        perform(G.BufferedAction(player, target, G.ACTIONS.MINE))
        swings = swings + 1
        player:DoTaskInTime(0.55, swing)
    end
    swing()
end

-- ============================================================
-- HUD 体检 / 自愈
--
-- "背包栏不见了"这个症状有三个完全不同的原因，混在一起猜是猜不出来的：
--   1) Lua 层被 Hide 了 —— Widget.shown == false，但引擎实体还画着；
--   2) 引擎实体被 Hide 了 —— Lua 里 shown 还是 true，图元却不上屏；
--   3) 槽位压根没建 —— Rebuild 没跑过，栏是空的（看着就像"不见了"）。
-- 所以这里三样都读：父链的 shown、entity:IsVisible()、槽位计数。
--
-- 修复只做一件事：把被隐藏的逐层 Show() 回来，槽位为 0 就 Rebuild 一次。
-- 这两步都是引擎自己的路径（Rebuild 在 setoverflow 事件里就是这么调的），
-- 不伪造任何物品，也不替玩家决定什么。
-- ============================================================
local function hud_report(fix)
    local hud = player ~= nil and player.HUD or nil
    if hud == nil then return false, "player.HUD 不可用（可能在世界外）" end
    local c = safe(function() return hud.controls end, nil)
    if c == nil then return false, "HUD.controls 不可用" end
    local inv = safe(function() return c.inv end, nil)
    if inv == nil then return false, "controls.inv 不可用（物品栏控件没建）" end

    local out = {}
    local function put(k, v) table.insert(out, k .. "=" .. tostring(v)) end

    -- 1) 父链：谁把物品栏挡住了。名字+shown 一路往上打。
    local chain = {}
    local node, guard = inv, 0
    while node ~= nil and guard < 12 do
        guard = guard + 1
        table.insert(chain, string.format("%s:%s", tostring(node.name), tostring(node.shown)))
        node = node.parent
    end
    put("chain", table.concat(chain, "<-"))

    -- 2) 引擎实体可见性。和 Lua 的 shown 是两套东西，必须分开看。
    put("entity", safe(function() return tostring(inv.inst.entity:IsVisible()) end, "?"))

    -- 3) 槽位建了没有。0 就是"栏是空的"。
    local function count(t)
        local n = 0
        if t ~= nil then for _ in pairs(t) do n = n + 1 end end
        return n
    end
    put("slots", safe(function() return count(inv.inv) end, "?"))
    put("equips", safe(function() return count(inv.equip) end, "?"))
    put("toprow", safe(function() return inv.toprow ~= nil end, "?"))
    put("rebuild_pending", safe(function() return inv.rebuild_pending == true end, "?"))
    put("root_pos", safe(function()
        local x, y = inv.root:GetPosition():Get()
        return string.format("%.0f,%.0f", x, y)
    end, "?"))

    if fix then
        local fixed = {}
        -- 沿父链把被 Hide 的逐层 Show 回来（只处理 shown == false 的）
        local n = inv
        while n ~= nil do
            if n.shown == false then
                safe(function() n:Show() end, nil)
                table.insert(fixed, tostring(n.name) .. ":show")
            end
            n = n.parent
        end
        -- 槽位为 0 说明 Rebuild 没跑过，补一次（setoverflow 用的同一条路）
        local slots = 0
        safe(function() slots = count(inv.inv) end, nil)
        if slots == 0 then
            safe(function() inv:Rebuild() end, nil)
            safe(function() inv:Refresh() end, nil)
            table.insert(fixed, "rebuild")
        end
        -- 兜底：把物品栏自己再显一次（处理实体层被 Hide 的情况）
        safe(function() inv:Show() end, nil)
        put("fixed", #fixed > 0 and table.concat(fixed, ",") or "无需修复")
        put("slots_after", safe(function() return count(inv.inv) end, "?"))
    end

    return true, table.concat(out, " ")
end

local function execute_command(c)
    local cmd = c.cmd
    if cmd == nil then return false, "缺少 cmd 字段" end

    -- 指令表里没有任何"换世界/重开一局"的指令：删档重建会让 worldgen 崩
    -- （worldgen_main.lua:347），连存档一起带走。世界的生命周期归人。

    if player == nil or not player:IsValid() then return false, "玩家实体不可用" end

    if cmd == "goto" then
        local x, z = tonumber(c.x), tonumber(c.z)
        if x == nil or z == nil then return false, "goto 缺少坐标" end
        -- 不能直接调 locomotor:GoToPoint：没有 bufferedaction 时角色状态机不会进入 walk，
        -- 第一步之后就会僵在原地（实测连续 12 段行进位移为 0）。
        -- 正确做法是发一个 WALKTO 动作给 locomotor，让它持有 dest 自己走下去。
        local pos = G.Vector3(x, 0, z)
        perform(G.BufferedAction(player, nil, G.ACTIONS.WALKTO, nil, pos))
        return true, string.format("走向 (%.1f, %.1f)", x, z)

    elseif cmd == "chop" then
        local radius = tonumber(c.radius) or 15
        -- 用 workable.action 判断，比标签可靠：各种树（常青树/桦树/多枝树）都有这个字段
        local target, dist = nearest(function(e)
            local wk = e.components.workable
            return wk ~= nil and wk.action == G.ACTIONS.CHOP and wk.workleft > 0
        end, radius)
        if target == nil then return false, "半径内没有可砍的树" end
        start_chop_loop(target)
        return true, string.format("开始砍 %s（距离 %.1f，还需 %s 下，连挥）",
            tostring(target.prefab), dist or -1, tostring(target.components.workable.workleft))

    elseif cmd == "mine" then
        local radius = tonumber(c.radius) or 15
        -- gold=1 时只挖金矿（prefab=rock2，掉 goldnugget），普通石头是 rock1。
        -- 金块是科技链的硬通货：一本要 1 金、冰箱要 2 金，必须能专门挖金矿。
        local gold = c.gold == 1 or c.gold == "1" or c.gold == true
        local target, dist = nearest(function(e)
            local wk = e.components.workable
            if wk == nil or wk.action ~= G.ACTIONS.MINE or wk.workleft <= 0 then
                return false
            end
            if gold then
                return e.prefab == "rock2"
            end
            return true
        end, radius)
        if target == nil then
            return false, gold and "半径内没有金矿" or "半径内没有可挖的石头"
        end
        -- 没带镐子就明说，别让上层以为"挖了但没掉东西"。
        -- 引擎对 MINE 的工具校验是在动作执行时做的，提前判断能省一次空挥。
        local hand = player.components ~= nil and player.components.inventory ~= nil
            and player.components.inventory:GetEquippedItem(G.EQUIPSLOTS.HANDS) or nil
        if hand == nil or hand.prefab ~= "pickaxe" then
            return false, string.format("需要先装备镐子（当前手上：%s）",
                hand ~= nil and tostring(hand.prefab) or "空手")
        end
        start_mine_loop(target)
        return true, string.format("开始挖 %s（距离 %.1f，还需 %s 下，连挖）",
            tostring(target.prefab), dist or -1, tostring(target.components.workable.workleft))

    elseif cmd == "pick" or cmd == "gather" then
        return do_gather(c.kind, tonumber(c.radius) or 15)

    elseif cmd == "pickup" then
        return do_pickup(c.kind, tonumber(c.radius) or 15)

    elseif cmd == "craft" then
        return do_craft(c.name, tonumber(c.count))

    elseif cmd == "cook" then
        return do_cook(c.kind, tonumber(c.radius) or 12)

    elseif cmd == "cookpot" then
        return do_cookpot(c.kind, tonumber(c.radius) or 12)

    elseif cmd == "harvestpot" then
        return do_harvest_pot(tonumber(c.radius) or 12)

    elseif cmd == "eat" then
        return do_eat(c.kind, c.allow_harm)

    elseif cmd == "hud" then
        -- 只体检，不动手。
        return hud_report(false)

    elseif cmd == "rehud" then
        -- 体检 + 自愈：逐层 Show + 槽位为 0 就 Rebuild。
        return hud_report(true)

    elseif cmd == "unequip" then
        local inv = get_inv(player)
        if inv == nil then return false, "背包不可用" end
        local hand = safe(function()
            return inv:GetEquippedItem(G.EQUIPSLOTS.HANDS)
        end, nil)
        if hand == nil then return true, "手上本来就空着" end
        -- 走引擎的 UNEQUIP 动作，和玩家点一下装备栏完全同一条路。
        -- 直调 inv:Unequip 虽然也能用，但那是我替玩家做的决定，
        -- 而不是把动作交给引擎判定——这条界限要守住。
        perform(G.BufferedAction(player, nil, G.ACTIONS.UNEQUIP, hand))
        return true, "收起 " .. tostring(hand.prefab)

    elseif cmd == "attack" then
        -- 打最近的敌对目标。判定用"有 combat 组件 + hostile 标签"：
        -- 只看 combat 会把兔子和蝴蝶也算进来，AI 就会去砍兔子（浪费斧头耐久）。
        -- hunt=1 时反过来：打"有 combat 但非 hostile"的无害猎物（robin/rabbit），
        -- 这是稳定肉来源——没有它，AI 饿死在知更鸟旁边也不会动手。
        -- ★ 伙伴一律不打（用户 2026-11-07：「彻斯特，是伙伴，不要打他」）：
        --   Chester 有 combat 组件、无 hostile 标签，hunt=1 的"非 hostile 就打"
        --   会把它当最近的猎物砍（真机里它就在 2.13 格）。带 companion /
        --   chester 标签的还有 ro_bin、packim、glommer、abigail、beefalo、
        --   smallbird、doydoy——它们是跟随者/储物伙伴，不是猎物。用引擎标签
        --   判据而非 prefab 名单，新增同类伙伴也自动受保护。
        local radius = tonumber(c.radius) or 10
        local hunt = c.hunt == 1 or c.hunt == "1" or c.hunt == true
        local target, dist = nearest(function(e)
            if e == player or e:HasTag("player") then return false end
            if e:HasTag("companion") or e:HasTag("chester") then return false end
            local h = e.components.health
            if h == nil or h:IsDead() then return false end
            if e.components.combat == nil then return false end
            if hunt then
                return not e:HasTag("hostile")
            end
            return e:HasTag("hostile")
        end, radius)
        if target == nil then
            return false, hunt and "半径内没有可猎的动物" or "半径内没有敌对目标"
        end
        perform(G.BufferedAction(player, target, G.ACTIONS.ATTACK))
        return true, string.format("攻击 %s（距离 %.1f，血 %s）",
            tostring(target.prefab), dist or -1,
            tostring(safe(function() return target.components.health.currenthealth end, "?")))

    elseif cmd == "kite" then
        -- 打1走1（kiting）：打最近的敌对目标，打完后退躲它这一口，再翻身打。
        -- 猎犬 10 格/秒 > 人 6 格/秒，站桩硬拼会被咬掉大半管血。
        local radius = tonumber(c.radius) or 10
        local target, dist = nearest(function(e)
            if e == player or e:HasTag("player") then return false end
            local h = e.components.health
            if h == nil or h:IsDead() then return false end
            return e.components.combat ~= nil and e:HasTag("hostile")
        end, radius)
        if target == nil then return false, "半径内没有敌对目标" end
        start_kite_loop(target)
        return true, string.format("kite %s（距离 %.1f）", tostring(target.prefab), dist or -1)

    elseif cmd == "hammer" then
        -- 锤掉野外的可锤结构（猪头棒、猪人房、箱子…）。
        -- 只认 workable.action == HAMMER：砍树是 CHOP、挖矿是 MINE，别混。
        local radius = tonumber(c.radius) or 12
        local target, dist = nearest(function(e)
            local wk = e.components.workable
            return wk ~= nil and wk.action == G.ACTIONS.HAMMER and wk.workleft > 0
        end, radius)
        if target == nil then return false, "半径内没有可锤的东西" end

        -- 锤子要在背包里：引擎的 HAMMER.fn 靠 invobject 算工具效率，
        -- 没有它这一下等于空手，白费一次动作。
        local inv = get_inv(player)
        local hammer_item = nil
        for _, it in pairs(safe(function() return inv:GetItems(function() return true end) end, nil) or {}) do
            if it ~= nil and it.prefab == "hammer" then hammer_item = it break end
        end
        if hammer_item == nil then return false, "背包里没有锤子" end

        start_hammer_loop(target, hammer_item)
        return true, string.format("锤 %s（距离 %.1f，还需 %s 下，连锤）",
            tostring(target.prefab), dist or -1, tostring(target.components.workable.workleft))

    elseif cmd == "activate" then
        -- 激活可交互结构：复活石、猪人房的门、某些机关。
        -- 判据用引擎自己的 activatable.inactive —— 已激活过的不会再触发。
        local radius = tonumber(c.radius) or 12
        local target, dist = nearest(function(e)
            local a = e.components.activatable
            return a ~= nil and a.inactive == true
        end, radius)
        if target == nil then return false, "半径内没有可激活的东西" end
        perform(G.BufferedAction(player, target, G.ACTIONS.ACTIVATE))
        return true, string.format("激活 %s（距离 %.1f）", tostring(target.prefab), dist or -1)

    elseif cmd == "zoom" then
        local d = tonumber(c.d)
        if d == nil then return false, "zoom 缺少 d（像素距离，0 = 关闭）" end
        ZOOM_TARGET = d
        if d > 0 then apply_zoom(true) end
        return true, "视野距离设为 " .. tostring(d)

    elseif cmd == "equip" then
        return do_equip(c.name)
    elseif cmd == "drop" then
        return do_drop(c.name)

    elseif cmd == "sample" then
        return start_sampling(tonumber(c.v) or 0.5)

    elseif cmd == "stop" then
        -- 「停止」要同时做三件事，少一件都会让人物继续动：
        -- 1) 让连挥循环让位（poll_command 已经 +1，这里再 +1 关掉并发窗口）
        -- 2) 取消排队中的动作——砍树/吃饭/采集都挂在 player.bufferedaction 上，
        --    只 Stop 移动是不会中断它的
        -- 3) 停住走位
        --
        -- ClearBufferedAction 不是我发明的接口：玩家点一下地面取消当前动作时，
        -- 引擎自己走的就是这条路（playercontroller.lua:775）。
        chop_gen = chop_gen + 1
        safe(function() player:ClearBufferedAction() end, nil)
        local loco = player.components.locomotor
        if loco ~= nil then
            safe(function() loco:Stop(true) end, nil)
        end
        return true, "已停下（连挥让位、当前动作取消、走位停止）"

    elseif cmd == "newgame" then
        -- 死后自动开下一局：走游戏死亡屏「重试」按钮同一条路。
        -- 不是我们以前手写的 StartSurvivalMode(slot, "wilson", {}, cb, dlc)——
        -- 那个第三个参数传空表，把 GEN_PARAMETERS 的 ROGEnabled/level_type
        -- 弄丢，worldgen 直接崩（worldgen_main.lua:347），还连存档一起带走。
        -- 重试流程 = DeleteSlot(..., save_options=true)：保留角色/DLC/世界设置，
        -- 只擦掉世界存档文件，再 StartNextInstance(LOAD_SLOT) 重新生成。
        -- 这是引擎自带的、参数完整的一条路，不会踩空表那个坑。
        local SaveGameIndex = gv("SaveGameIndex")
        local StartNextInstance = gv("StartNextInstance")
        local RESET_ACTION = gv("RESET_ACTION")
        if SaveGameIndex == nil or StartNextInstance == nil or RESET_ACTION == nil then
            return false, "重试流程所需的全局不可用（SaveGameIndex/StartNextInstance/RESET_ACTION）"
        end
        local slot = safe(function() return SaveGameIndex:GetCurrentSaveSlot() end, nil)
        if slot == nil then
            return false, "读不到当前存档槽"
        end
        declare_engine_globals()
        -- DeleteSlot 是异步的：回调在新世界生成时触发。这里只负责"发起"，
        -- 成功与否由 Python 侧等新世界（boot 变化）来判定。
        safe(function()
            SaveGameIndex:DeleteSlot(slot, function()
                StartNextInstance({ reset_action = RESET_ACTION.LOAD_SLOT, save_slot = slot })
            end, true)
        end, nil)
        log("newgame：已触发重试流程（slot %s）", tostring(slot))
        return true, "开始下一局（slot " .. tostring(slot) .. "，走重试流程）"

    elseif cmd == "loadgame" then
        -- 加载指定存档槽（不删档）。全自动闭环用它把"冷启动停在主菜单"补上：
        -- 游戏起来后，面板发 loadgame slot=1，直接进第一个存档的世界。
        -- 与 newgame 的区别：newgame 是 DeleteSlot+重建（死亡重试），
        -- loadgame 是纯加载已存在的档，只换世界不碰存档文件。
        local StartNextInstance = gv("StartNextInstance")
        local RESET_ACTION = gv("RESET_ACTION")
        if StartNextInstance == nil or RESET_ACTION == nil then
            return false, "加载存档所需的全局不可用（StartNextInstance/RESET_ACTION）"
        end
        local target = tonumber(c.slot) or tonumber(c.slot_id) or 1
        local SaveGameIndex = gv("SaveGameIndex")
        local cur = nil
        if SaveGameIndex ~= nil then
            cur = safe(function() return SaveGameIndex:GetCurrentSaveSlot() end, nil)
        end
        -- 已经在同一个槽的世界里：再加载一遍等于原地重进，浪费一次 worldgen，
        -- 直接报成功让上层别空转。
        if cur ~= nil and tonumber(cur) == target then
            return true, "已在目标槽 " .. tostring(target) .. " 的世界里"
        end
        declare_engine_globals()
        safe(function()
            StartNextInstance({ reset_action = RESET_ACTION.LOAD_SLOT, save_slot = target })
        end, nil)
        log("loadgame：已触发加载存档（slot %s）", tostring(target))
        return true, "正在加载存档 slot " .. tostring(target)

    elseif cmd == "noop" then
        return true, "空指令"

    else
        return false, "未知指令 " .. tostring(cmd)
    end
end

local function poll_command()
    if not io_ok then return end
    local text = read_file(CMD_PATH)
    if text == nil or text == "" then return end
    local c = parse_kv(text)
    local seq = tonumber(c.seq)
    if seq == nil or seq <= last_seq then return end

    last_seq = seq
    write_file(SEQSEEN_PATH, tostring(seq))
    -- 新指令到来：让进行中的砍树循环让位（最多 0.55 秒后停下）
    chop_gen = chop_gen + 1
    -- pcall 返回 (执行是否无异常, 业务是否成功, 说明)
    local ok, success, detail = pcall(execute_command, c)
    if ok and success then
        cmd_executed = cmd_executed + 1
        log("执行指令 seq=%d cmd=%s 成功：%s", seq, tostring(c.cmd), tostring(detail))
        write_ack(seq, "ok", detail)
    else
        cmd_failed = cmd_failed + 1
        local reason = ok and detail or success
        log("执行指令 seq=%d cmd=%s 失败：%s", seq, tostring(c.cmd), tostring(reason))
        write_ack(seq, "fail", reason)
    end
end

---------------------------------------------------------------------------
-- 挂载
---------------------------------------------------------------------------

local sample_task = nil

-- 代际号：每次 start_sampling 都 +1，旧任务的闭包发现自己的代际过期就自杀。
--
-- 为什么不能只靠 StopTask：`w:StopTask(task)` 返回 nil，而 safe() 的语义是
-- "pcall 成功且返回值非 nil 才采用"，所以 StopTask 是否真的生效**无法判别**。
-- 实测症状：依次设 5 / 1 / 0.2 / 0.05 秒，state.json 的写盘频率变成
-- 10.3 / 16.3 / 19.3 / 30.3 Hz —— 频率确实随档位上升（新任务建成功了），
-- 但 5 秒档居然还有 10.3 Hz（旧任务全没停，历史任务在累积叠加）。
-- 代际号让任务自己退出，不依赖 StopTask 的返回值。
local sample_gen = 0
local sample_tasks = {}   -- gen -> task，用来把泄漏的旧任务逐个停掉

-- 采样频率必须可调：2 秒一次够"观察"，但不够"控制"。
-- 走一段 16 格只要 4 秒，2 秒采样意味着只有 2 个反馈点，卡住也看不出来。
start_sampling = function(interval)
    local w = get_world()
    if w == nil then return false, "世界不可用" end

    -- 先把代际推进，让所有旧任务在下一个 tick 自杀
    sample_gen = sample_gen + 1
    local my_gen = sample_gen

    -- 显式把历史上所有任务逐个停掉（StopTask 可能失败，下面还有代际号兜底）
    -- 先收集再清空：在 pairs 遍历中改表在 Lua 里是未定义行为。
    local stale = {}
    for gen, t in pairs(sample_tasks) do stale[#stale + 1] = t end
    sample_tasks = {}
    for i = 1, #stale do
        local t = stale[i]
        safe(function() return w:StopTask(t) end, nil)
    end
    sample_task = nil

    SAMPLE_INTERVAL = interval
    local task
    task = w:DoPeriodicTask(interval, function()
        -- 关键：闭包里只能引用 task（自己），绝不能引用模块级的 sample_task
        -- ——那个变量早被下一次 start_sampling 覆盖成新任务了，停它会杀掉新任务。
        if my_gen ~= sample_gen then
            safe(function() return w:StopTask(task) end, nil)
            return
        end
        do_sample(false)
    end)
    sample_task = task
    sample_tasks[my_gen] = task
    return true, string.format("采样间隔设为 %.2f 秒", interval)
end

-- 死亡标记文件。Python 侧靠它知道"这一世结束了"。
-- 为什么不让 Python 自己判死：它每 0.4 秒才采一次样，而死亡到
-- DeathScreen 弹出只有 3 秒——采样可能错过。而且 mod 能拿到死亡原因
-- （health 的 death 事件带 cause），比 Python 从快照反推准得多。
local DEATH_PATH = EXCHANGE .. "death.json"

local function write_death(cause)
    -- 天数/时段一律走 world_info()：它已经在 mod 里踩过 clock API 的坑
    -- （GetDayProgress 是进度不是天数，clock 上没有 GetPhase）。
    local info = world_info()
    local days = tonumber(info.day) or 0

    -- HP 读真值，不要写死 0：health 的 death 事件可能在 currenthealth
    -- 归零之前/之后触发，只有现读才能反映那一刻。
    local hp = safe(function()
        return player.components.health.currenthealth
    end, 0)

    -- XP 相关全部现算，常量写死会随 DLC 变（DLC0001~0003 各有一份
    -- progressionconstants.lua，XP_levels 的档位并不一致）。
    -- 依据 gamelogic.lua:195-213 的 CalculatePlayerRewards 与
    -- progressionconstants.lua 的 GetXPCap/GetXPForDays/GetLevelForXP。
    local prog = safe(function() return G.require("progressionconstants") end, nil)
    local xp = safe(function() return player.profile:GetXP() end, nil)
    local xp_cap = safe(function() return prog.GetXPCap() end, nil)
    local xp_for_days = safe(function() return prog.GetXPForDays(days) end, nil)
    -- 屏显的"等级 N"是 GetLevelForXP 的返回值 +1（deathscreen.lua:269），
    -- 这里两个都给，避免下游再猜一次。
    local level = safe(function() return prog.GetLevelForXP(xp) end, nil)
    local level_shown = nil
    if level ~= nil then level_shown = level + 1 end

    -- 注意监听顺序不受我们控制：CalculatePlayerRewards 可能已经跑过、
    -- 也可能还没跑。所以 xp 是"此刻存档里的值"，xp_for_days 是"本局应得"，
    -- 两个都写出去，让 Python 自己判断是结算前还是结算后。
    local payload = string.format(
        '{"ts":%d,"boot":%d,"cause":%s,"day":%d,"phase":%s,"hp":%s,'
        .. '"numcycles":%d,"xp":%s,"xp_for_days":%s,"xp_cap":%s,'
        .. '"level":%s,"level_shown":%s}',
        os.time() or 0,
        -- boot 是这个世界实例的编号。Python 靠它区分"这一世的死亡标记"
        -- 和"上一局残留的标记"——后者会让刚开的一世第一帧就被判死。
        tonumber(BOOT) or 0,
        str(tostring(cause or "unknown")),
        num(days, 0),
        str(tostring(info.phase or "?")),
        num(hp, 1),
        days,
        num(xp, 0),
        num(xp_for_days, 0),
        num(xp_cap, 0),
        num(level, 0),
        num(level_shown, 0))
    write_file(DEATH_PATH, payload)
    log("死亡：cause=%s，day=%s，hp=%s，xp=%s", tostring(cause), tostring(days), tostring(hp), tostring(xp))
end

local function attach_player(p)
    if player ~= nil and player:IsValid() then return end
    player = p
    log("已锁定玩家实体：%s", tostring(p.prefab))

    local w = get_world()
    if w == nil then
        log("世界对象还不可用，暂缓启动采样")
        return
    end
    start_sampling(SAMPLE_INTERVAL)
    w:DoTaskInTime(1.0, function() do_sample(true) end)
    w:DoPeriodicTask(0.5, function() poll_command() end)

    -- 进世界后顺手体检一次 HUD：物品栏在不在，不在就修回来。
    -- 每次都跑，是因为"背包栏不见了"是这游戏的老毛病（引擎 Rebuild 的空窗 +
    -- 装备事件不判空），与其等玩家发现，不如开局就查一遍。
    w:DoTaskInTime(2.0, function()
        local ok2, detail = hud_report(true)
        log("HUD 自检：%s", tostring(detail))
    end)

    -- 看门狗：只在"槽位归零"时动手。
    -- 为什么不检查 shown：物品栏被正常收起时 shown 也会变 false，那是玩家自己
    -- 收的，不该抢回来；但槽位表是 Rebuild 建的，归零只可能是重建没走完。
    -- 20 秒最多修一次，避免和引擎打架刷日志。
    local last_heal = 0
    w:DoPeriodicTask(10.0, function()
        if player == nil or not player:IsValid() then return end
        local hud2 = player.HUD
        if hud2 == nil or hud2.shown == false then return end
        local c2 = safe(function() return hud2.controls end, nil)
        local inv2 = c2 ~= nil and safe(function() return c2.inv end, nil) or nil
        if inv2 == nil then return end
        local n = 0
        for _ in pairs(inv2.inv or {}) do n = n + 1 end
        if n > 0 then return end
        local now = safe(function() return os.time() end, 0) or 0
        if now - last_heal < 20 then return end
        last_heal = now
        local ok3, detail = hud_report(true)
        log("HUD 看门狗：槽位为 0，尝试修复 → %s", tostring(detail))
    end)
    log("采样已启动：每 %.1f 秒写 state.json，每 0.5 秒读 cmd.json", SAMPLE_INTERVAL)

    -- 伤害台账：每次被打都记一条（谁打的、多少伤害、当时血量/位置）。
    -- 这不是给日志看的：Python 拿它统计"死于谁的手"，
    -- 下一世把同样的凶手放进更大的回避半径。学习的第一手数据。
    -- 附加模式不被引擎支持（io.open 只认 "r"/"w"），所以走读回全文再整体写。
    p:ListenForEvent("attacked", function(inst, data)
        local atk = data and data.attacker
        local entry = string.format(
            '{"t":%d,"by":%s,"dmg":%s,"hp":%s,"day":%d,"x":%s,"z":%s}\n',
            os.time() or 0,
            str(tostring(atk ~= nil and atk.prefab or (data and data.weapon) or "unknown")),
            num(tonumber(data and data.damage) or 0, 1),
            num(safe(function() return inst.components.health.currenthealth end, 0), 1),
            num((world_info().day) or 0, 0),
            num(safe(function() return inst.Transform:GetWorldPosition() end, nil)
                and select(1, inst.Transform:GetWorldPosition()) or 0, 1),
            num(safe(function() return select(3, inst.Transform:GetWorldPosition()) end, 0), 1))
        local old = read_file(HITLOG_PATH) or ""
        -- 只留最近 200 条：台账会无限涨，而学习只需要近况
        local lines = {}
        local n = 0
        for line in string.gmatch(old, "[^\r\n]+\n?") do
            n = n + 1
            if n > 200 then break end
            table.insert(lines, line)
        end
        table.insert(lines, entry)
        write_file(HITLOG_PATH, table.concat(lines))
    end)

    -- 死亡事件：写 death.json，让 Python 去做验尸归因和转世。
    -- 注意死亡后世界仍在跑（DeathScreen 是前端叠层，不是暂停），
    -- 所以这个监听和定时器都还活着——这正是自动重试能成立的前提。
    p:ListenForEvent("death", function(inst, data)
        local cause = data and data.cause or "unknown"
        write_death(cause)
        -- 立刻再采一次样：让 Python 看到 hp=0，而不是等下一次采样
        do_sample(false)
    end)
end

AddPlayerPostInit(function(inst)
    if inst == nil then return end
    local p = get_player()
    -- 单机版没有 ThePlayer 全局，靠 GetPlayer() 或"第一个玩家"兜底
    if inst == p or (p == nil and player == nil) then
        attach_player(inst)
    end
end)

-- 输入系统要等游戏初始化完成后才就绪，挂载必须延后
local function attach_keys()
    local KEY_F8 = G.KEY_F8
    local KEY_F9 = G.KEY_F9
    local KEY_F10 = G.KEY_F10
    local input = gv("TheInput")
    if input == nil or input.AddKeyHandler == nil then
        log("输入系统不可用（专用服务器环境属正常）")
        return
    end
    local ok, err = pcall(function()
        input:AddKeyHandler(function(key, down)
            if not down then return end
            if key == KEY_F9 then
                test_action()
            elseif key == KEY_F10 then
                log("F10 手动导出")
                do_sample(true)
            end
        end)
    end)
    if ok then
        log("按键已挂载：F8 时钟测试 / F9 动作测试 / F10 立即导出")
    else
        log("按键挂载失败：%s", tostring(err))
    end
end

-- 前向声明：AddGamePostInit 的回调在这里注册，而 try_autoload 定义在下面。
-- 不先声明 local 的话，回调体里的 try_autoload 会解析成**全局变量**（nil），
-- 真机进世界时 "attempt to call a nil value" —— autoload 从来没真正跑过。
-- 声明成 local 后回调通过 upvalue 拿到后面赋值的真函数。
local try_autoload

AddGamePostInit(function()
    environment_report()
    attach_keys()
    -- mock 回归环境会立即执行这个回调，此时函数还没赋值，容错跳过。
    if try_autoload ~= nil then
        try_autoload()
    end
end)

----------------------------------------------------------------------------
-- 冷启动自动载入存档（autoload）
--
-- 全自动闭环需要"游戏起来后自己进世界"，而不是停在主菜单等人点。
-- 配置放 autoload.txt（mod 目录下，Python 面板可写、Lua 可读）：
--   0 / off / 空  = 关（默认，行为与以前完全一致）
--   1 / 2 / ...   = 冷启动后自动加载该 slot
--
-- 守卫（吸取上一次"自动载入"被删掉的教训，那次是档坏掉会连主菜单都出不来）：
--   1. 只在"没有世界、没有玩家"时触发——一旦玩家手动进了世界，绝不打扰；
--   2. 只尝试一次（加载失败不循环重试），且不删档、不新建，纯 LOAD_SLOT；
--   3. 用 _autoload_tried 防 AddGamePostInit 多次触发重复加载。
-- 最坏情况：档坏/加载失败 → 停留在主菜单，人手动接手，和没开 autoload 一样。
local _autoload_tried = false
local _autoload_scheduled = false
function try_autoload(delay)   -- 给上面的前向声明赋值，别再写成 local function
    if _autoload_tried or _autoload_scheduled then return end
    local raw = read_file(EXCHANGE .. "autoload.txt")
    if raw == nil then return end
    local slot = tonumber(string.match(tostring(raw), "%d+"))
    if slot == nil or slot < 1 then return end
    _autoload_scheduled = true

    -- ★ 判定"是否已在世界"只能看**玩家角色**：主菜单阶段 GetWorld() 会返回
    -- 一个 frontend stub（背景动画用），旧守卫 `get_world() ~= nil` 恒为真，
    -- 于是打印"已在世界中，跳过"，autoload 从来没生效。判断放到延迟回调里
    -- 做，等主菜单 UI 与存档索引就绪再判才准。
    local function do_load()
        if _autoload_tried then return end
        log("autoload：延迟检查 world=%s player=%s",
            tostring(get_world() ~= nil), tostring(get_player() ~= nil))
        if get_player() ~= nil then
            _autoload_tried = true      -- 人已经进了世界，别再打扰
            log("autoload：玩家已在世界中，跳过（slot %d）", slot)
            return
        end
        local StartNextInstance = gv("StartNextInstance")
        local RESET_ACTION = gv("RESET_ACTION")
        if StartNextInstance == nil or RESET_ACTION == nil then
            log("autoload：加载所需全局还没就绪，等主菜单构造后重试")
            _autoload_scheduled = false
            return
        end
        _autoload_tried = true
        -- ★ 必须先补声明：冷启动停在主菜单时 gamelogic.lua 还没跑过，
        -- `LOADED_CHARACTER` 未声明，StartNextInstance 第一行就会抛
        -- "variable 'LOADED_CHARACTER' is not declared"（见 declare_engine_globals）。
        declare_engine_globals()
        -- 不能让 safe() 把错误吞掉：主菜单阶段调用时机若不对，引擎会直接
        -- 抛错，之前只写"已触发"根本看不出到底成没成。
        local oki, erri = pcall(function()
            StartNextInstance({ reset_action = RESET_ACTION.LOAD_SLOT, save_slot = slot })
        end)
        log("autoload：StartNextInstance ok=%s err=%s",
            tostring(oki), tostring(erri))
        if not oki then
            -- 引擎状态还没就绪：允许后面的触发点（主菜单构造）再试一次
            _autoload_tried = false
            _autoload_scheduled = false
        end
    end

    -- ★ 调度方式（这里踩过一次真机坑，别再改回去）：
    -- `DoTaskInTime` **只存在于 EntityScript**（entityscript.lua:835），
    -- TheSim 上根本没有这个方法。旧写法 `sim:DoTaskInTime(...)` 被 safe()
    -- 吞成 nil，于是 do_load **一次都没执行过**——autoload 从来没生效，
    -- 游戏永远停在主菜单。这是"自动进世界"失败的第二个独立原因。
    --
    -- 现在按可用性依次尝试：
    --   1. 已经有实体（主菜单 stub world）→ 用它的 DoTaskInTime 延时；
    --   2. 否则用 TheSim 的线程延时（TheSim:DoTaskInTime 不存在，
    --      但 TheSim:RunOnMainThread / DoTaskInTime 的替代是 scheduler）；
    --   3. 都没有就**立刻执行**——冷启动时存档索引基本已就绪，
    --      失败还有 mainscreen 构造那次兜底。
    local scheduled = false
    local world = safe(function() return get_world() end, nil)
    if world ~= nil and world.DoTaskInTime ~= nil then
        scheduled = safe(function()
            world:DoTaskInTime(delay or 12.0, do_load)
            return true
        end, false) == true
    end
    if not scheduled then
        -- Scheduler 是单机版真正的时间轮（scheduler.lua）。
        local sched = gv("Scheduler")
        local sim = gv("TheSim")
        if sched ~= nil and sim ~= nil then
            scheduled = safe(function()
                local s = sched()
                s:ExecuteInTime(delay or 12.0, do_load)
                return true
            end, false) == true
        end
    end
    if not scheduled then
        -- 实在排不上就立刻试一次；失败也不要紧，主菜单构造时还会再来。
        safe(do_load, nil)
    end
end

-- ★★ 冷启动真正的触发点：mod 加载本身就发生在**主菜单阶段**。
-- AddGamePostInit / AddSimPostInit 都是进世界之后才跑
-- （gamelogic.lua:893 `ModManager:SimPostInit(wilson)`），主菜单阶段没有任何
-- postinit 回调——把 autoload 挂在那两个钩子上，它永远等不到执行。这才是
-- "autoload 从来没生效过"的根因：不是守卫写错，是触发点压根没被调用。
try_autoload()

-- 兜底：主菜单 screen 构造时再给一次机会（防止 mod 加载太早、TheSim 未就绪）。
-- 那个时刻一定还在主菜单、玩家尚未进世界。
if AddClassPostConstruct ~= nil then
    AddClassPostConstruct("screens/mainscreen", function(self)
        _autoload_scheduled = false
        try_autoload(3.0)
    end)
end

----------------------------------------------------------------------------