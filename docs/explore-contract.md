# 探索契约 v2：真实已探位图 + 海岸环线扫描

> 这份文件是 `probe/modmain.lua`（Lua 侧）、`agent/fog.py`（导航侧）、
> `agent/skills.py`（集成侧）、`tools/explore_check.py`（验证侧）之间的
> **唯一接口约定**。改接口先改这里，四方同步。

## 0. 为什么要重做（根因，勿丢）

上一版把探索改成"从引擎 Map 读 explored 位图 → BFS 找迷雾边界"，思路对，
但**在单机版上从未执行过一次**：

| 事实 | 证据 |
|---|---|
| `fog_api` 只在 `map.explored` / `map:IsExplored` 存在时才被赋值 | `modmain.lua:1069-1080` |
| 单机版引擎二进制里**没有** `IsExplored` | `strings dontstarve_steam.exe \| grep -i explor` → 无结果 |
| 所以 `fog_api == nil` → `map_fog()` 第一行就 return | `modmain.lua:962` |
| 所以 `fog.json` 从未生成 | 游戏目录 `mods/aiprobe/` 实查：**无 fog.json、无 mapapi.json** |
| 所以 `Fog.load()` 永远 False → `_fog_step` 永远不执行 | `fog.py:69-106`、`skills.py:714-734` |

真正在跑的是旧的 `coast_walk` 切线启发式。真机轨迹实测（最近 400 段）：
总路程 6563 格、净位移 555 格（**推进效率 8.5%**）、包围盒 613×837，
>90° 掉头 26 次。就是用户说的"探索一小部分 + 反复折返"。

**结论：位图必须自己造。** 引擎不给我们"哪块探明了"，但我们知道
"玩家走过哪、站在哪看得见多远"。用这个自建位图，完全合规（只读玩家坐标）。

## 1. 位图语义

- **cell = 8 tile**（= 32 世界单位）。DS 的 `TILE_SCALE = 4`
  （`data/scripts/constants.lua:5`），世界坐标 = tile 坐标 × 4。
- 网格 `gw × gh`，行主序：索引 `i = gz * gw + gx`（0 基）。

### ★★★ 坐标系：地图以中心为原点（v1 契约的 bug，必读）

**世界坐标的 (0,0) 不是地图西南角，而是地图中心。** 证据（引擎源码三处互证）：

| 位置 | 代码 |
|---|---|
| `map/forest_map.lua:380` | `x = (tile_x - width/2.0) * TILE_SCALE` |
| `map/forest_map.lua:510`（反向） | `tile_x = world_x/TILE_SCALE + map_width/2.0` |
| `map/graphnode.lua:43` | `c_x = (site_x - map.width/2.0) * TILE_SCALE` |

真机数据佐证：trace 里玩家 `x ∈ [-303, 309]`、`z ∈ [-567, 270]`，大量负值；
state.json 玩家在 `(-179, 177)`。

**唯一正确换算**（`w`/`h` 是地图的 **tile** 尺寸，来自 `map:GetSize()`）：

```
world → tile ：  tx = wx / TILE_SIZE + w/2.0
                 tz = wz / TILE_SIZE + h/2.0
tile  → world：  wx = (tx - w/2.0) * TILE_SIZE
                 wz = (tz - h/2.0) * TILE_SIZE

world → cell ：  gx = int((wx / TILE_SIZE + w/2.0) // cell)
                 gz = int((wz / TILE_SIZE + h/2.0) // cell)
cell  → world：  wx = (gx*cell + cell/2 - w/2.0) * TILE_SIZE     ← cell 中心
                 wz = (gz*cell + cell/2 - h/2.0) * TILE_SIZE
```

**v1 契约错在哪**：写成 `(gx*cell + cell/2) * TILE_SIZE`，漏了 `- w/2.0`。
实测后果：玩家在 `(-177.89, 177.89)` 时旧公式算出 `cell(-6, 5)`——**网格外**，
`route_step` 直接 `return None`，探索当场瘫痪。这不是精度问题，是彻底失效。

**硬性要求**：Lua 侧必须把 `w`/`h` 写进 `fog.json`（已在格式里），
Python 侧必须用它们做换算，**不允许硬编码地图尺寸**。

### `rev`（已探位图）
- `'1'` = 已探明（玩家曾走到该 cell 的揭示半径内）
- `'0'` = 未探明

### `ter`（地形位图，静态缓存）
- `'0'` = 陆地（可走，`GetTileAtPoint ~= GROUND.IMPASSABLE`）
- `'1'` = 海（`== GROUND.IMPASSABLE`，不可走）
- `'2'` = 地形未知（还没查过）

### ★ 硬保证
> **`rev[i] == '1'` ⟹ `ter[i] ~= '2'`**

即：任何已探明的 cell 一定有确定地形。这是 Python 侧 A* 能直接跑在
已探区上的前提。mod 必须在标记已探明之前/同时把地形查好。

## 2. `fog.json` 格式（Lua → Python）

写到 `<游戏>/mods/aiprobe/fog.json`。**不要写入 `experiments/`**——
引擎 `io.open` 只认游戏目录内相对路径（见 README）。

```json
{
  "ok": true,
  "ver": 2,
  "cell": 8,
  "gw": 54,
  "gh": 54,
  "w": 425,
  "h": 425,
  "px": -177.89,
  "pz": 177.89,
  "ptx": -45,
  "ptz": 44,
  "rev": "000111...",
  "ter": "220111..."
}
```

| 字段 | 含义 | 备注 |
|---|---|---|
| `ver` | 格式版本 | 固定 `2`。Python 侧 `ver != 2` 一律判不可用 |
| `cell` | 每 cell 的 tile 数 | 固定 8 |
| `gw`/`gh` | 网格宽高 | `len(rev) == len(ter) == gw*gh` |
| `w`/`h` | 世界尺寸（tile） | 仅信息用途，Python 不依赖 |
| `px`/`pz` | 玩家世界坐标 | 会过期；**导航用 state.json 的实时坐标** |
| `ptx`/`ptz` | 玩家 tile 坐标 | 同上，仅调试 |
| `rev` | 已探位图 | 长度 `gw*gh` |
| `ter` | 地形位图 | 长度 `gw*gh` |

**cell 中心的世界坐标**：见第 1 节的居中公式
`wx = (gx*cell + cell/2 - w/2.0) * TILE_SIZE`。

### `src`（数据来源，可选）
`"tilevisited+self"` / `"self"`。仅供调试与复盘，**Python 侧不得依赖**。
若引擎的 `TileVisited` 实测可用，`rev` 会额外用引擎数据补全（双源并集）；
不可用则退化为纯自建（玩家坐标 + 揭示半径）。两种情况下格式与语义完全一致。

## 3. mod 侧实现约束（`probe/modmain.lua`）

必须**增量维护**，不能每次全图重算：
- 现有 `map_fog` 对 53×53 全格逐个 `GetTileAtPoint`，且依赖不存在的 `fog_api`。
- 新实现：每个采样 tick 只处理玩家揭示圈内的新 cell + 一圈待查地形队列。
- **地形查询预算**：单 tick 最多 `FOG_TERRAIN_BUDGET = 256` 次
  `GetTileAtPoint`，超出的排进队列下一 tick 处理（保护帧率）。
- **写盘频率**：每 `FOG_WRITE_EVERY = 5` 个采样 tick（0.4s×5 = 2s）写一次。
  位图变化慢，2s 足够；`state.json` 的 0.4s 节奏不受影响。
- 揭示半径 `FOG_REVEAL_TILES = 8`（32 世界单位）。宁可保守——
  少标 = 后面补走一圈，多标 = 留下永远发现不了的洞。
- **不再依赖 `fog_api`**。原 `map_probe` / `fog_api` 逻辑整段删除，
  `mapapi.json` 不再产出。
- 世界切换（`StartNextInstance`）会重建 Lua 状态，位图自然重置——正确。
- 必须能在没进世界时安全退出（`map == nil` → return，不写坏文件）。

## 4. `agent/fog.py` 公开 API（导航侧）

```python
TILE_SIZE = 4
MAX_AGE = 25.0          # fog.json 过期判据（游戏暂停/主菜单/退档）

class Fog:
    ok: bool
    reason: str
    cell: int
    gw: int; gh: int
    rev: list[str]      # 每行一个字符串
    ter: list[str]

    def load(self) -> bool
        """读 fog.json。校验 ver==2、长度 gw*gh、rev/ter 等长。失败 ok=False。"""

    def usable(self, now: float) -> bool
        """ok and (now - mtime) < MAX_AGE"""

    def stats(self) -> dict
        """{"land": 已探陆地cell数, "sea": 已探海cell数,
            "unknown": 未探cell数, "frontier": 边界cell数,
            "gw": gw, "gh": gh, "coverage_pct": float}"""

    def summary(self) -> str

    # ---- 单元分类（全部做边界检查，越界按"海/未探"处理）----
    def terrain(self, gx, gz) -> int      # 0 陆 / 1 海 / 2 未知
    def is_explored(self, gx, gz) -> bool
    def is_land(self, gx, gz) -> bool     # terrain==0
    def is_sea(self, gx, gz) -> bool      # terrain==1
    def is_frontier(self, gx, gz) -> bool # 已探陆地 且 4邻域含未探明 cell

    def world_to_cell(self, wx, wz) -> (gx, gz)
    def cell_to_world(self, gx, gz) -> (wx, wz)

    # ---- 核心：规划一段连续的环线路线 ----
    def plan_route(self, wx: float, wz: float, *,
                   bearing: float | None = None,
                   ring_width: int = 4,
                   max_waypoints: int = 24,
                   max_cells: int = 12000) -> list[tuple[float, float, int]] | None
        """
        返回沿"海岸环线"继续前进的**连续航点序列**，None = 已探无可探。

        算法（必须照这个实现，这是"不回头"的来源）：
        1. `dist_from_sea`：对**已知陆地**（ter=='0'）做多源 BFS，源 = 所有
           **已知海** cell（ter=='1'，含 mod 后台补全的全图 8-tile 粗地形）。
           这样整座岛的离岸深度都能算出来，探索优先 0 环海岸；**路径 BFS 仍然
           只走已探陆地**，不会用未探地形抄近路。
        2. `ring(cell) = dist_from_sea // ring_width`。
        3. **frontier 集合** = 所有 `is_frontier()` 为真的 cell。
           每个 frontier 带上自己的 ring 号与 dist_from_sea。
        4. 从玩家位置在**已探陆地**上做 BFS（4 连通），得到可达性与步距。
        5. **环序优先**：取可达 frontier 里 ring 号**最小**的那一档。
           （这一条就是"一圈一圈扫"：外圈没扫完绝不进内圈。）
        6. **朝向连续**（不回头）：若 `bearing is not None`，在步骤 5 的候选里
           优先保留 `|角度差| <= 100°` 的；一个都没有才放开。
        7. 在剩下的候选里取 BFS 步距最近的为目标。
        8. **路径**：回溯 BFS 得到玩家→目标的 cell 路径，转成世界坐标航点，
           按 `cell` 跨度抽样（每 2~3 个 cell 取一个），最多 `max_waypoints` 个。
           航点第三元是"到目标的剩余 cell 数"，仅供调试。
        9. 路径必须只经过 `is_land()` 的 cell。
        """

    # ---- 兼容旧调用的最小面（skills.py 之外的东西还在用）----
    def route_step(self, px, pz, max_nodes=6000) -> tuple[float,float,int] | None
    def nearest_frontier(self, px, pz, heading=None, cone=..., max_ring=...) -> tuple | None
```

`route_step` / `nearest_frontier` 保留旧签名（`tools/selfcheck.py` 在用），
内部可以退化成 `plan_route(..., max_waypoints=1)` 的第一个航点。

## 5. `agent/skills.py` 集成约定

- 新增 `Ctx.route: list[tuple[float,float]] | None`、`Ctx.route_i: int`、
  `Ctx.sweep_bearing: float | None`、`Ctx.route_blocked: int`。
- `explore()` 的每一段：**先取路线上的下一个航点**，`goto` 过去。
  只有满足以下任一条件才重新规划：
  - 路线耗尽（`route_i >= len(route)`）
  - 连续 2 个航点 `goto` 失败
  - `fog.load()` 发现位图 mtime 变了且新出现了**更近的** frontier
    （简化：每 5 段强制重规划一次即可）
- **`goto` 失败不再转 45°**，而是**跳过该航点**（`route_i += 1`）。
  旧的"撞墙→转45°→再撞"锯齿就是折返的来源。
- 航点走通后更新 `ctx.sweep_bearing = 到该航点的方向`。
- **fog 可用时，旧的 `coast_walk` / `expedition` / `scan_dir`（割草机）
  分支全部不参与**（直接 return 路线航点）。这三套是互相打架的来源。
  fog 不可用时保持原样，作为兜底。
- 行军时 `_harvest_passing(limit=1)` / `_pickup_nearby(limit=1)` 保持不变，
  它们已经限制在 ±34° 前方扇区内，不会造成折返。

## 6. 验收标准（`tools/explore_check.py`，离线）

合成地图（至少三种）：圆形岛带两个海湾、细长半岛、两块大陆+窄地峡。

跑模拟：用 Planner 走 N 步，每步揭示半径 8 tile，统计：

| 指标 | 阈值 | 说明 |
|---|---|---|
| 90 步后陆地覆盖率 | **≥ 19.5%** | 见下方「为什么不是 55%/25%」 |
| >120° 掉头占比 | **≤ 3%** | 改动前真机实测已是 3.8%，≤5% 等于没设 |
| 回访率（踩回已走过区域的路程占比） | **≤ 30%** | 改动前 58.7%。这是「反复折返」的直接量化 |
| 环序单调性 | 必须先扫完 ring k 再进 ring k+1 | 允许回到已扫 ring 补洞 |
| 覆盖率随时间单调不减 | 是 | |
| 推进效率 | 只报告，不判定 | 绕圈本来就回起点 |

### 为什么覆盖率阈值是 19.5% 而不是 55%

**55% 是我最初定的，算错了物理量；25% 是修正后的理论上限，也不是合格线。**
推导：

```
揭示半径 REVEAL = 8 tile  ⟹  走过的路径扫出的带宽 = 16 tile
90 步 × 14 tile/步 = 1260 tile 路程
最大可覆盖面积（零重叠理想）= 1260 × 16 = 20160 tile²

圆形合成岛（半径 20 cell × 8 tile = 160 tile）面积 = π×160² ≈ 80425 tile²
→ 理论上限 = 20160 / 80425 = 25.1%
```

**19.5% 是加了两个真实约束后的合格线**：
1. 路径不可能零重叠（拐弯、绕过海、补洞都会重复覆盖）；
2. **旋向锁**（用户 22:50 要求「要么一直顺时针、要么一直逆时针」）
   禁止为了"另一侧前沿更近"就反向，必然牺牲一部分覆盖面。

三张合成图实测 20.0% / 20.4% / 24.5%，所以取 19.5% 作为
「没卡死、确实在推进」的下限。**掉头率、环序、无死锁才是主判据**——
覆盖率只是防止"人一步没走"的兜底。

> 铁律：阈值是物理量的函数，定阈值前先算上限。若实测达不到，先怀疑公式，
> 再怀疑算法——但**不许靠改断言凑 PASS**。本次 25→19.5 是在
> 加入旋向锁后重新推导的，理由与三图实测数字都写在这里。

### 6.2 基线重算（metrics 实测，与上面 6.1 有出入，以此为准）

`tools/explore_check.py` 多窗口实测（口径：总路程 = 相邻两段**起点**位移和；
净位移 = 首段起点 → 末段起点）：

| 窗口 | 段数 | 总路程 | 净位移 | 推进效率 | 包围盒 | 平均转角 | >90° | >120° | 回访率 |
|---|---:|---:|---:|---|---:|---:|---|---:|---:|
| 全部 760 | 760 | 11910.1 | 463.4 | 3.9% | 613×837 | 30.5° | 75 (10.0%) | 34 (4.5%) | 66.3% |
| 最近 400 | 400 | 6563.2 | 554.9 | 8.5% | 613×837 | 28.8° | 29 (7.4%) | 15 (3.8%) | 58.7% |
| 最近 200 | 200 | 3121.9 | 192.5 | 6.2% | 275×351 | 37.8° | 25 (12.9%) | 14 (7.2%) | 60.0% |
| 最近 100 | 100 | 1675.8 | 256.2 | 15.3% | 255×351 | 43.0° | 16 (16.7%) | 11 (11.5%) | 28.0% |

**6.1 里「>90° 掉头 26 次 / 6.5%」作废**——那是 Lead 用单一光滑口径估的，
metrics 在 4 种口径 × 2 种过滤 × 全部 701 个窗口长度上穷举复现不出来。
以本表为准。

### 6.3 三个关键洞察（metrics 挖出来的）

1. **`circuit.sweep = −3590° ≈ −10 个整圈`** —— 不是"没绕圈"，是**绕了十圈但
   半径持续收缩、轨迹反复重叠**。净位移 555 就是这么来的。这是"反复折返"最硬的证据。
2. **>120° 掉头从 3.8% 起就已经达标**，所以它不能当主判据。主判据必须是
   **回访率**（58.7% → ≤30%）——它直接量化"别走回头路"。
3. **轨迹里有瞬移**（死亡重生/换世界），最近 400 段检出 4 次，最大 643.4 格，
   让总路程虚高约 10%。对外报基线用含瞬移的 `total_dist` 作历史锚点，
   但工具两套口径都给。

### 6.4 真机验收（改完后）

1. `fog.json` 出现且 `ver == 2`，`rev` 中 '1' 的比例随时间单调增长；
2. `python tools/explore_check.py --last 100`：>120° 掉头 ≤3%、回访率 ≤30%；
3. 单次 `explore` 决策内航点连续，不再每 14 格换方向；
4. `mapapi.json` 里能看到 `TileVisited` 探测结论（双源是否成功）。

### 6.1 改动前基线（Lead 实测，`logs/explore_trace.jsonl`，2026-11-05）

同一份历史轨迹按不同窗口统计，**权威基线**：

| 窗口 | 段数 | 总路程 | 净位移 | 推进效率 | 包围盒 | >90° 掉头 | >120° 掉头 |
|---|---|---|---|---|---|---|---|
| 全部 | 760 | 11910 格 | 463 格 | **3.9%** | 613×837 | 72 (9.5%) | 34 (4.5%) |
| 最近 400 | 400 | 6563 格 | 555 格 | **8.5%** | 613×837 | 26 (6.5%) | 15 (3.8%) |
| 最近 100 | 100 | 1676 格 | 256 格 | **15.3%** | 255×351 | 11 (11.1%) | 9 (9.1%) |

读法：
- **推进效率 3.9%（全窗口）/ 8.5%（近 400）** —— 走 100 格只有 4~8 格是新地方，这就是"反复折返"的量化证据。
- 最近 100 段效率回升到 15.3%，但**掉头率反而升到 9~11%** —— 说明局部在乱转，只是没转远。
- 注意：绕圈探索走回起点时净位移本来就小，所以**推进效率不是唯一判据**，
  主判据用「陆地覆盖率」+「>120° 掉头率」+「环序单调性」。

对照阈值（契约第 6 节）：90 步后陆地覆盖率 ≥ 55%、>120° 掉头 ≤ 5%。
当前真机连覆盖率都测不出来（没有 fog.json），这是第一个必须解决的前提。
