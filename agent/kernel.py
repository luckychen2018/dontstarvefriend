"""主循环：让 AI 一直玩下去，死了就停下等人。

和一次性脚本的区别不是"更聪明"，是"不会停"：
    - 计划由决策层每轮重算，单条技能失败不影响整体
    - 反射层随时插队，快死的时候不会因为"正在采草"而站着不动
    - 状态文件停止刷新（游戏暂停/崩溃）能被发现并告警

死亡不是退出路径，但**也不重建世界**：
    死 → 验尸归因（lessons.json）→ 归档这一世的记忆（life_NN.jsonl）
      → 停下，等人重开游戏
为什么不再 newgame：那是删档重建，而重建会走 worldgen，实测直接崩
（worldgen_main.lua:417），把用户的存档一起带走。所以死亡只做收尾，
下一局由用户自己进世界、再点「开始 AI」——那时候内核接管的就是当前角色。

用法:
    python agent/kernel.py                 # 一直玩，死了停下
    python agent/kernel.py --minutes 10    # 跑 10 分钟
    python agent/kernel.py --check         # 只看一眼状态，不下指令
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# Windows 下 Python 默认按系统区域编码（GBK）写 stdout。一旦输出被重定向到
# 日志文件、再由别的程序按 UTF-8 读，中文就会全变成乱码。
# 这里强制 UTF-8，谁读都一样。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from bridge import GAME_MOD_DIR, FileBridge  # noqa: E402
import events  # noqa: E402
import ledger  # noqa: E402
from brain import Brain  # noqa: E402
from lessons import Lessons  # noqa: E402
from memory import Memory  # noqa: E402
from persona import Persona  # noqa: E402
from skills import SKILLS, Ctx, Interrupted  # noqa: E402
from world import World  # noqa: E402
STALE_WARN = 20.0      # state.json 超过这么久不刷新就告警
REPORT_EVERY = 60.0

ROOT = Path(__file__).resolve().parent.parent
PLAY_CFG = ROOT / "config" / "play.json"


def _play_cfg() -> dict:
    """面板上的玩法开关。

    用文件而不是参数：勾选框随时能改，而内核是长跑进程——
    参数只在启动时读一次，改了就得多重启一次内核，没必要。
    """
    try:
        return json.loads(PLAY_CFG.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _wait_for_world(bridge: FileBridge, timeout: float = 180.0,
                    not_boot: int | None = None) -> World | None:
    t0 = time.monotonic()
    announced = False
    while time.monotonic() - t0 < timeout:
        w = World(bridge.read_state(force=True))
        if w and (not_boot is None or w.boot != not_boot):
            return w
        if not announced:
            if not_boot is not None:
                print("等待新世界生成 ...（worldgen 需要几秒到十几秒）", flush=True)
            else:
                print("等待游戏写入 state.json ...（请确认游戏已进入世界，mod 已加载）", flush=True)
            announced = True
        time.sleep(1.0)
    print("  提示：进不了世界通常是存档的问题——到主菜单把那个槽删掉、重新「新游戏」，"
          "进世界后再点「开始 AI」。", flush=True)
    return None


def _sync_world(ctx: Ctx, prev_ts: float, timeout: float = 2.0) -> World | None:
    """等 state.json 追上刚做完的动作。

    这一步不是可选的。mod 每 0.4 秒才写一次状态，而一个 craft 动作
    可能 100 毫秒就结束了。不等的话，下一轮会拿着"造火把之前"的快照
    再判断一次，于是刚点着的火把被当成不存在，反复重造、反复失败。
    """
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        w = ctx.refresh(force=True)
        if w and w.ts != prev_ts:
            return w
        time.sleep(0.15)
    return ctx.refresh(force=True)


def _read_death(bridge: FileBridge) -> dict | None:
    """读 mod 写的死亡标记。

    为什么不让 Python 自己判死：采样每 0.4 秒一次，而死亡到
    DeathScreen 弹出只有 3 秒——采样可能整段错过。而且 mod 能拿到
    死亡原因（health 的 death 事件带 cause），比从快照反推准得多。
    """
    path = bridge.root / "death.json"
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        return json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None


def _clear_death(bridge: FileBridge) -> None:
    """清掉死亡标记。

    不清的话，下一世会读到上一世的标记，立刻又去转世——无限循环。
    """
    try:
        (bridge.root / "death.json").unlink()
    except OSError:
        pass


def _recent_events(kind: str, n: int) -> list[dict]:
    """从事实流尾部提取最近 n 条某类事件，打包进死亡信封。

    只扫尾部一段：events.jsonl 会随世数涨到几 MB，而复盘只关心
    「死前它在干什么」，全量读纯浪费。
    """
    try:
        raw = events.PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in raw.splitlines()[-600:]:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("kind") == kind:
            out.append(d)
    return out[-n:]


def _record_death(life: int, snap: dict, lesson: dict, life_log: Path | None = None) -> Path:
    """死亡即触发一次「AI 分析」的信号，带完整上下文落盘。

    每次死亡往 logs/deaths/ 写一个文件，analyzed=false。
    AI 分析体（自动化 / WorkBuddy）扫描到 analyzed=false 的，就做一次
    复盘——读这一世的死因、快照、死前的决策轨迹与指令成败——改完策略
    再标成 analyzed=true。

    信封自包含：AI 读这一个文件就能复盘，不用再去 tail 散落的日志。
    这样「每死一次 → 一次分析」就有了明确契约：死亡不是被每小时盲扫撞见，
    而是一个带 payload 的事件，漏不掉、也不会重复分析。
    """
    d = ROOT / "logs" / "deaths"
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    rec = {
        "life": life,
        "died_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "lived_days": snap.get("day"),
        "phase": snap.get("phase"),
        "cause": lesson.get("cause"),
        "fault": lesson.get("fault"),
        "note": lesson.get("note"),
        "goal": lesson.get("goal"),
        "snap": snap,
        # 死前它在反复干什么、哪些指令失败——这是复盘的现场证据，
        # 和 snap（最后一刻的状态）互补，缺一不可。
        "trail": _recent_events("decision", 40),
        "results": _recent_events("result", 30),
        # 这一世完整日志的独立文件（logs/lives/agent_L{life}_{stamp}.log），
        # 复盘时直接读它，不用再从共用的 agent.log 里 grep 世代分界。
        "life_log": str(life_log) if life_log is not None else None,
        "analyzed": False,
    }
    p = d / f"death_L{life:03d}_{stamp}.json"
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _roll_events(life: int) -> None:
    """把这一世的事实流归档，下一世开新文件（按世分段）。

    目的：当前世的 events.jsonl 永远是干净的，AI 复盘某一世读
    events_L{life}.jsonl，不会和别的世混在一起。归档不删数据，
    rename 是原子的，下一次 emit 会自动建新文件。
    """
    src = events.PATH
    try:
        if not src.exists() or src.stat().st_size == 0:
            return
        archive = ROOT / "logs" / f"events_L{life:03d}.jsonl"
        if archive.exists():
            archive = ROOT / "logs" / f"events_L{life:03d}_{time.strftime('%H%M%S')}.jsonl"
        os.replace(src, archive)
        print(f"  已归档这一世事实流 → {archive.name}", flush=True)
    except OSError as e:
        print(f"  !! 归档事实流失败（不影响继续）：{e}", flush=True)


class _Tee:
    """把 stdout 同时写到两个流：原始 stdout（→ agent.log，面板/observe/serve
    都从它读）和本世专属日志文件（→ logs/lives/agent_L{life}_{stamp}.log）。

    动机：agent.log 是全项目共用的 append 日志，所有内核会话、所有世代的
    输出都堆在里面，排查某一次死亡要靠 grep 捞"第 N 世"分界、还常被 life
    计数器（每个内核进程重启都从 1 重新数）搅混。给每一世落一份独立日志，
    "每死一次 → 一份干净完整的轨迹"，和 death_L*.json 死亡信封一一对应。

    ★ 第三个去向（2026-11-07 用户要求"web 与控制台日志严格统一"）：每一行
    同时 emit 成 events.jsonl 的 "log" 事件。web 观察台订阅 SSE 渲染全部
    kind——这样 web 和 tkinter 面板看到的就是同一份输出，天生一致，不再
    出现"web 只有 decision/result、台词/走向/反射全看不到"的割裂。
    emit 只写文件不打印，不会递归；写入失败内部吞掉，不影响主流程。
    """

    def __init__(self, primary, secondary):
        self.primary = primary
        self.secondary = secondary
        self._pending = ""   # 行缓冲：凑齐一整行才 emit（见 write 注释）

    def write(self, data):
        self.primary.write(data)
        # secondary（本世日志）即时 flush：死亡往往是"最后一条指令失败 → 立刻
        # 判死"，那几条是最关键的复盘证据，不能躺在 Python 缓冲区里随进程
        # 退出一起丢。日志量不大（每轮几条），每次 flush 的开销可忽略。
        self.secondary.write(data)
        self.secondary.flush()
        # 同步进统一事件流——**按行缓冲**。print 会把一段输出拆成多次 write
        # （print('a','b') → ['a', ' ', 'b', '']），逐次 emit 会让 web 上同一行
        # 碎成三条；攒到 \n 再整行 emit，web 与 agent.log 才逐行一致。
        # trailing 残行（无 \n 的最后半行）由 flush() 兜底发出。
        # 异常绝不外抛——观测链路坏不能带走决策。
        try:
            import events as _events
            self._pending += data
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                if line.strip():
                    _events.emit("log", text=line)
        except Exception:
            pass

    def flush(self):
        self.primary.flush()
        self.secondary.flush()
        # 残行兜底：进程退出/显式 flush 时，缓冲里的半行也要落到事件流，
        # 否则死亡前的最后一条输出会丢（复盘证据）。
        try:
            import events as _events
            if self._pending.strip():
                _events.emit("log", text=self._pending)
        except Exception:
            pass
        self._pending = ""

    def __getattr__(self, name):
        # 其余属性/方法（isatty、encoding、reconfigure…）一律透传给主流，
        # 保证 Ctx/events/ledger 里对 sys.stdout 的任何自省都不受影响。
        return getattr(self.primary, name)


def _open_life_log(life: int):
    """为一世打开专属日志文件，返回 (tee, 原 stdout, 文件路径)。
    失败则返回 (None, 原 stdout, None)——绝不因为日志拆不开而影响主流程。"""
    try:
        d = ROOT / "logs" / "lives"
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        p = d / f"agent_L{life:03d}_{stamp}.log"
        f = open(p, "w", encoding="utf-8")
        return _Tee(sys.stdout, f), sys.stdout, p
    except OSError:
        return None, sys.stdout, None


def _close_life_log(tee, orig_stdout):
    """恢复原始 stdout，关掉本世日志。"""
    if tee is None:
        return
    try:
        tee.secondary.close()
    except OSError:
        pass
    sys.stdout = orig_stdout


def _note_result(brain, skill: str, ok: bool, args: dict | None = None) -> None:
    """把一次技能结果告诉决策层。

    四代决策层的 note_result 签名不一致：Brain/Arbiter/LLMBrain 只收
    (skill, ok)，Drive 多一个 args（它要靠 args["name"] 区分 craft 的东西）。
    旧版这里硬写三个参数，只有 --agent drive 能跑，切 brain/arbiter/llm
    直接 TypeError。这里按真实签名适配，谁也不会因为换决策层就炸。

    决策层记账失败不能拖垮主循环——它只是经验统计，丢一条不影响活下去。
    """
    try:
        if args is not None and _accepts_args(brain.note_result):
            brain.note_result(skill, ok, args)
        else:
            brain.note_result(skill, ok)
    except Exception as e:  # noqa: BLE001
        print(f"  !! note_result 失败 {skill}: {type(e).__name__}: {e}")


def _accepts_args(fn) -> bool:
    """这个 note_result 收不收第三个参数（args）。

    ★ 这里拿到的是**类上未绑定**的函数，签名里第一个参数是 self。
    旧写法直接数位置参数，`(self, skill, ok)` 就被数成 3 个、误判成
    "收 args"，于是切到 Brain/Arbiter/LLMBrain 时依旧 TypeError——
    等于没修。先把 self/cls 摘掉再数。
    """
    try:
        positional = [p for p in inspect.signature(fn).parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        variadic = any(p.kind is p.VAR_POSITIONAL
                       for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    if positional and positional[0].name in ("self", "cls"):
        positional = positional[1:]
    # 剩下 >= 3 个 = (skill, ok, args)；只剩 2 个就是老的两参实现。
    return len(positional) >= 3 or variadic


def _build_brain(args, persona, memory):
    """按 --agent 选决策层。三代都保留：v1 做对照，v2 是当前主力，
    llm 是模型选意图 + 规则保底。"""
    if args.agent == "drive":
        from drive import Drive
        return Drive(persona, memory)
    if args.agent == "arbiter":
        from arbiter import Arbiter
        return Arbiter(persona, memory)
    if args.agent == "llm":
        from llm_brain import LLMBrain
        return LLMBrain(persona, memory)
    return Brain(persona, memory)


def _run_life(args, bridge: FileBridge, persona, life: int, lessons_path: Path) -> tuple[str, int]:
    """跑一世。返回 (结局, 活到的天数)。

    一世 = 出生到死亡（或到时限）。死亡时做两件事：归档记忆、验尸归因。
    真正的重开由 main 统一做——因为它要管生命编号，而编号是跨世的连续量。
    """
    # 决策去重打印的跨轮状态（函数对象上挂，避免在热重启时被模块级变量污染）
    _run_life._last_plan_sig = None
    _run_life._last_plan_rep = 0
    # 每世一份独立日志：把这一世所有输出（计划/理由/指令成败/HUD 体检/
    # 跨日摘要）tee 到 logs/lives/agent_L{life}_{stamp}.log，排查某次死亡时
    # 直接打开对应文件，不用再从共用的 agent.log 里 grep 世代分界。
    # 原始 stdout（→ agent.log）保持不变，面板/observe/serve 照常读。
    tee, orig_stdout, life_log = _open_life_log(life)
    if tee is not None:
        sys.stdout = tee

    memory = Memory(life=life)
    brain = _build_brain(args, persona, memory)
    ctx = Ctx(bridge, persona, memory)

    print("=" * 68)
    print(f"  AI 饥荒 · 第 {life} 世 · {persona.name} · 决策 {args.agent}")
    print(f"  {persona.desc}")
    if args.agent == "llm":
        print(f"  模型 {brain.status}")
    try:
        n = len(Lessons(lessons_path).items)
        if n:
            print(f"  带着 {n} 条上世的教训开局")
    except OSError:
        pass
    print("=" * 68)

    w = _wait_for_world(bridge)
    if w is None:
        print("等太久没等到游戏状态，退出。")
        _close_life_log(tee, orig_stdout)
        return "stopped", 0

    # 新的一世：先清掉上一世残留的死亡标记。
    # death.json 会跨会话留着（重启游戏、重开世界都不删它）。不清的话，
    # 刚开的这一世在第一帧就会被判死。23:24 那次就是这么把用户刚进的世界
    # 直接当成"已阵亡"，连带着把存档重开了一遍。
    if _read_death(bridge) is not None:
        print("  清掉上一世残留的死亡标记（否则这一世开局就会被判死）")
        _clear_death(bridge)

    # 2 秒采样只够观察，不够控制。指挥前必须压到 0.4 秒。
    ok, detail = ctx.act("sample", v=0.4, wait=3.0)
    print(f"  采样：{detail}")

    # HUD 体检：物品栏在不在。引擎 Rebuild 有空窗、OnItemEquip 又不判空，
    # 所以"背包栏不见了"是常态故障；mod 那边进世界 2 秒后会自动修一次，
    # 这里再叫一次是为了把结果打在上面板——让"修没修好"变成看得见的事实，
    # 而不是又一个要玩家来报告的猜谜。
    ok, detail = ctx.act("rehud", wait=2.0)
    print(f"  HUD 自检：{detail}")

    print(f"  开局 {w.brief()}")
    ctx.world = w
    ctx.say(persona.line("start"))
    memory.event("spawn", f"出生在第 {w.day} 天", w.day)

    deadline = time.monotonic() + args.minutes * 60 if args.minutes else float("inf")
    last_report = time.monotonic()
    last_day = w.day
    last_ts = w.ts
    stale_since = time.monotonic()
    warned_stale = False
    ticks = 0

    try:
        while time.monotonic() < deadline:
            w = ctx.refresh(force=True)
            if not w:
                time.sleep(0.8)
                continue

            # ---- 状态是否还在刷新 ----
            if w.ts != last_ts:
                last_ts = w.ts
                stale_since = time.monotonic()
                if warned_stale:
                    print("  状态恢复刷新。")
                    warned_stale = False
            elif time.monotonic() - stale_since > STALE_WARN and not warned_stale:
                warned_stale = True
                print(f"  !! state.json 已 {STALE_WARN:.0f}s 未刷新 —— 游戏可能被暂停、卡顿或已崩溃。")
                ctx.act("noop", wait=1.0)  # 探一下还活着吗

            # ---- 死亡 ----
            # 两条判据：血量归零，或者 mod 写了 death.json。
            # 后者更可靠：采样 0.4 秒一次，而死亡到画面弹出只有 3 秒。
            hp = float(w.player.get("health") or 0)
            death_mark = _read_death(bridge)
            # 标记要属于"这个世界"才算数。mod 从现在起会写 boot；
            # 老格式没有 boot 的，就靠开世时那次清理兜底。
            if death_mark is not None and death_mark.get("boot") and w.boot:
                if int(death_mark["boot"]) != int(w.boot):
                    _clear_death(bridge)
                    death_mark = None
            if hp <= 0 or death_mark is not None:
                cause = (death_mark or {}).get("cause") or "unknown"
                print()
                print("=" * 68)
                print(f"  第 {life} 世结束。活到第 {w.day} 天。死因：{cause}")
                print("=" * 68)
                memory.event("death", f"第 {w.day} 天死亡（{cause}）", w.day)
                memory.flush()
                # 归因必须落盘，否则“死一次长一智”只在模拟器里成立，
                # 真机死一万次也是每次都从头再来。
                snap = {
                    "day": w.day, "phase": w.phase,
                    "hunger": float(w.player.get("hunger") or 0),
                    "hp": hp,
                    "counts": w.counts, "fire": bool(w.fire()),
                    "equipped": w.equipped, "pos": w.pos,
                    "threat": bool(w.nearest_threat(18.0)),
                    "cause": cause,
                }
                death_rec = {"cause": cause, "fault": "unknown", "note": "", "goal": ""}
                try:
                    lessons = Lessons(lessons_path)
                    lesson = lessons.autopsy(snap, str(getattr(getattr(brain, "rules", brain), "goal", "") or ""))
                    lessons.record(lesson)
                    death_rec = lesson
                    print(f"  死因：{lesson['cause']} · 责任层：{lesson['fault']} · {lesson['note']}")
                    print(f"  已写入 lessons.json（共 {len(lessons.items)} 条）")
                except Exception as e:  # noqa: BLE001 - 死都死了，别让归因炸掉收尾
                    print(f"  !! 死因归因失败：{type(e).__name__}: {e}")
                # 死亡 = 触发一次 AI 分析。这里落一个待分析标记（analyzed=false），
                # 分析体扫到它就知道"有新死亡该复盘了"，而不是每小时盲扫。
                _record_death(life, snap, death_rec, life_log)
                _clear_death(bridge)
                _close_life_log(tee, orig_stdout)
                return "dead", w.day

            # ---- 换日 ----
            if w.day != last_day:
                digest = memory.day_digest(last_day)
                print(f"  --- 跨日：{digest}")
                memory.event("dawn", f"进入第 {w.day} 天", w.day)
                memory.flush()
                last_day = w.day

            # ---- 决策 ----
            plan = brain.think(w)
            # ★★ 日志精简（用户 2026-11-07 14:29「精简无用日志输出」）：
            #   连续相同的决策（同 skill + 同 args）只在第一次打印，后续
            #   累加计数，直到决策变了才把"已重复 N 次"一次性打出。
            #   events.emit 的结构化日志不受影响（每决策都记，供分析），
            #   只精简 stdout 的人读日志。
            _sig = (plan.skill, tuple(sorted(plan.args.items())))
            if _sig != _run_life._last_plan_sig:
                if _run_life._last_plan_rep > 0:
                    print(f"  （上一决策重复 {_run_life._last_plan_rep} 次）")
                _run_life._last_plan_sig = _sig
                _run_life._last_plan_rep = 0
                print(f"\n[{time.strftime('%H:%M:%S')}] {w.brief()}")
                print(f"  计划 {plan}")
            else:
                _run_life._last_plan_rep += 1
            events.emit("decision", skill=plan.skill, args=plan.args,
                        why=plan.why, say=plan.say,
                        day=w.day, phase=w.phase,
                        hp=round(w.hp, 3), hunger=round(w.hunger, 3),
                        sanity=round(w.sanity, 3), pos=list(w.pos))
            if plan.say:
                ctx.say(plan.say)

            fn = SKILLS.get(plan.skill)
            if fn is None:
                print(f"  !! 未知技能 {plan.skill}")
                time.sleep(1.0)
                continue

            try:
                before_ts = w.ts
                ok, detail = fn(ctx, **plan.args)
                print(f"  -> {'完成' if ok else '未完成'}：{detail}")
                events.emit("result", skill=plan.skill, ok=bool(ok), detail=str(detail)[:200])
                # 台账是跨局的：这一局学到的"什么能吃、什么造不出来"，
                # 下一局开局就能用上。技能日志做不到这一点（它是会话内的）。
                ledger.note(plan.skill,
                            str(plan.args.get("name") or plan.args.get("product")
                                or plan.args.get("kind") or ""),
                            bool(ok), str(detail), w.day, w.phase,
                            float(w.hunger), float(w.hp))
                _note_result(brain, plan.skill, ok, plan.args)
                if ok:
                    # 动作成功但状态没刷新，下一轮会用旧快照重做一遍
                    _sync_world(ctx, before_ts)
            except Interrupted as e:
                # 反射层夺权 = 这次计划作废。旧版只打一行字就完事，
                # 于是 result/ledger/note_result 全部跳过：drive 的 streak
                # 不涨、失败技能不计、台账缺一笔，卡死检测彻底失明
                # （历史上 69 次接管全是静默的）。这里按"未完成"补账。
                # 刻意**不重抛**：外层 except 只接 KeyboardInterrupt，
                # 重抛会把整条主循环带走（一次逃跑就结束这一世）。补完账
                # 交给下一轮决策重新挑计划，才是"接管"该有的语义。
                print(f"  -> 反射层接管：{e}")
                detail = f"被反射层接管：{e}"
                events.emit("result", skill=plan.skill, ok=False, detail=detail,
                            interrupted=True)
                ledger.note(plan.skill,
                            str(plan.args.get("name") or plan.args.get("product")
                                or plan.args.get("kind") or ""),
                            False, detail, w.day, w.phase,
                            float(w.hunger), float(w.hp))
                _note_result(brain, plan.skill, False, plan.args)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001 - 单个技能炸了不能拖垮整场直播
                print(f"  !! 技能异常 {plan.skill}: {type(e).__name__}: {e}")
                # 反复出现的 IndexError 只打类型找不到根因，把栈打出来
                import traceback
                traceback.print_exc()
                _note_result(brain, plan.skill, False)
                time.sleep(0.5)

            ticks += 1
            if time.monotonic() - last_report > REPORT_EVERY:
                last_report = time.monotonic()
                s = ctx.stats
                print(f"--- 已运行 {ticks} 轮 | 指令 {s['acts']} 条 成功 {s['ok']} 失败 {s['fail']} "
                      f"| {w.brief()} ---")
                memory.flush()

    except KeyboardInterrupt:
        print("\n手动停止。")
        memory.flush()
        _close_life_log(tee, orig_stdout)
        return "stopped", last_day

    print("\n到达时间上限，收工。")
    memory.flush()
    _close_life_log(tee, orig_stdout)
    return "timeout", last_day


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(GAME_MOD_DIR))
    ap.add_argument("--persona", default=None)
    ap.add_argument("--life", type=int, default=1, help="起始第几世")
    ap.add_argument("--minutes", type=float, default=0, help="0 表示一直跑")
    ap.add_argument("--agent", choices=("brain", "arbiter", "llm", "drive"),
                    default="drive",
                    help="drive=状态驱动（默认，纯程序策略）；llm=模型选意图+规则兜底（需密钥，可选）；"
                         "arbiter/brain=旧决策层，仅作对照")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    bridge = FileBridge(args.root)

    # 落一个 PID 文件：面板靠它知道"内核已经在跑"，避免我从外部拉起一个、
    # 用户再点一次「开始 AI」，两个内核同时往 cmd.json 里塞指令。
    # 两个内核不会崩，但会互相打架——你看到的是"AI 在抽搐"。
    pid_path = Path(__file__).resolve().parent.parent / "logs" / "kernel.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")

    # 再落一份"按 PID 命名"的登记文件。
    # kernel.pid 只有一个，第二个内核启动就会把它覆盖掉——被覆盖的那个
    # 从此不可见，用户点「停止」时漏杀，表现就是"按了停止，人物还在动"。
    # 一人一个文件，就不会互相遮蔽。
    reg_dir = pid_path.parent / "kernels"
    reg_dir.mkdir(parents=True, exist_ok=True)
    reg_path = reg_dir / f"{os.getpid()}.pid"
    reg_path.write_text(str(os.getpid()), encoding="utf-8")
    try:
        return _main_with_pid(args, bridge)
    finally:
        for p in (pid_path, reg_path):
            try:
                if p.exists() and p.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    p.unlink()
            except Exception:  # noqa: BLE001
                pass


def _main_with_pid(args, bridge) -> int:
    if args.check:
        w = World(bridge.read_state(force=True))
        if not w:
            print("读不到 state.json。游戏没进世界，或 mod 没加载。")
            return 1
        print(w.brief())
        print(f"周边实体 {len(w.entities)} 个：")
        for e in w.entities[:20]:
            print(f"  {e.get('prefab'):<20} d={e.get('dist', 0):>5.1f}  {e.get('caps')}")
        return 0

    persona = Persona.load(args.persona)
    lessons_path = Path(__file__).resolve().parent.parent / "experiments" / "lessons.json"

    life = args.life
    lives_played = 0
    while True:
        outcome, lived = _run_life(args, bridge, persona, life, lessons_path)
        lives_played += 1
        if outcome != "dead":
            return 0

        # ---- 死亡之后：复活则续命，否则自动开下一局 ----
        # 勾了「自动继续」的话，等 delay 秒先看角色有没有被复活（复活石/
        # 肉块雕像）；复活了就接着这一世，没复活就自动开下一局。
        #
        # 开下一局走游戏死亡屏「重试」按钮的同一条路（mod 的 newgame 指令）：
        # DeleteSlot(..., save_options=true) 保留角色/DLC/世界设置、只擦世界存档，
        # 再 StartNextInstance(LOAD_SLOT) 重新生成。以前这里手写
        # StartSurvivalMode({}) 传空表，把 worldgen 参数弄丢直接崩，
        # 现在那条路已经删干净，换成了引擎自带、参数完整的重试流程。
        cfg = _play_cfg()
        delay = float(cfg.get("delay_sec") or 5)
        if cfg.get("auto_reincarnate"):
            print(f"  —— {delay:.0f} 秒后检查角色是否已复活 ——")
            time.sleep(max(0.0, delay))
            w = World(bridge.read_state(force=True))
            if w is not None and float(w.player.get("health") or 0) > 0:
                print("  —— 角色已复活，继续这一世 ——")
                continue
            old_boot = w.boot if w is not None else None
            print("  —— 没有复活，自动开下一局（走游戏重试流程）——")
            bridge.send("newgame")
            w = _wait_for_world(bridge, timeout=120.0, not_boot=old_boot)
            if w is None:
                print("  —— 没等到新世界（worldgen 可能失败），停下 ——")
                return 2
            print(f"  —— 新世界已就绪（boot {w.boot}），进入下一世 ——")
            # 进新一世前：归档这一世的事实流（按世分段），并让世号 +1。
            # 死亡信封（logs/deaths/death_L*.json）在上一世结束时已落盘，
            # 现在清掉这一世的运行时日志，下一世从干净的文件开始。
            _roll_events(life)
            life += 1
            continue
        print("  —— 已停下。重开游戏、进入世界后，再点「开始 AI」。——")
        return 2

if __name__ == "__main__":
    sys.exit(main())
