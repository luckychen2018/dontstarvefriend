"""AI 饥荒 · 悬浮操作台。

形态取舍：
- 用**普通窗口**而不是无边框 HUD：普通窗口才有任务栏图标和最小化，
  切到别的程序时能收进任务栏，不会变成一块关不掉的浮层。
- 置顶是可开关的：默认压在游戏上面，但挡视线时可以取消勾选。
- 半透明只做一点点（0.95）。再低文字就开始糊，而这块面板的价值
  全在"扫一眼就知道现在什么情况"。

面板上放四样东西，从上到下按"看的时候眼睛会先落在哪"排：
1. 现在的身体状态（饿不饿、有没有光）
2. AI 此刻在做什么、嘴里在说什么
3. 手动干预的按钮
4. 滚动日志（含 AI 每一步的调用）

用法:
    pythonw tools/console.py      # 无控制台窗口，推荐
    python  tools/console.py      # 带控制台，能看报错
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from bridge import FileBridge, GAME_MOD_DIR  # noqa: E402

AGENT_LOG = ROOT / "logs" / "agent.log"
CONFIG_PATH = ROOT / "config" / "llm.json"
PLAY_CFG = ROOT / "config" / "play.json"

# 面板是 pythonw 启动的（没有控制台）。从这里 spawn 任何命令行程序，
# 系统都会给它新建一个控制台窗口——于是屏幕上每隔两秒黑框一闪。
# 所有子进程调用都必须带这个标志。
# CREATE_NO_WINDOW 硬编码成标准值，不依赖 getattr：老 Python/异常环境下
# getattr 会退回 0，那 taskkill/tasklist 就会弹出 cmd 黑窗——用户看到的
# "点暂停后疯狂闪 cmd 窗口"就可能从这里来。
_NO_WINDOW = 0x08000000


def retire_pid_file(path) -> None:
    """把 pid 登记文件标记为失效（写 "0"），**绝不删除**。

    这是「点停止 AI 就多一个透明黑框窗口」的根治。真机抓现行：
    面板删 .pid 文件时，WorkBuddy 的安全删除钩子会启动一个
    `node.exe safe-delete-bulk-guard.cjs` 控制台进程做校验，而它没带
    CREATE_NO_WINDOW —— Win11 默认终端（Windows Terminal）就为它开一个
    窗口；校验进程秒退，留下一个中间透明、只剩边框的空窗口。
    每次点停止删一个 pid 文件 = 屏幕上多一摞。

    写 "0" 不是删除，钩子完全不触发。读取端看到 pid<=0 直接跳过，
    语义与"文件不存在"等价，而且不会误杀被 Windows 重用的 pid。
    """
    try:
        path.write_text("0", encoding="utf-8")
    except OSError:
        pass


def pid_start_time(pid: int) -> float | None:
    """进程创建时间（epoch 秒）。拿不到返回 None。

    用来识别 Windows **PID 复用**：内核被强杀后 logs/kernel.pid 里留着旧
    pid，系统很快把同一个号发给别的进程（pythonw、node、甚至游戏本体）。
    面板只看「这个 pid 活着」就会以为内核还在，点「开始」直接返回
    "AI 已在运行（由外部启动）"——用户看到的就是点了没反应。
    真内核写 pid 文件的瞬间进程才创建，所以创建时间不会晚于文件时间太多；
    晚很多就说明这个号已经被别人占了，登记文件作废。
    """
    if pid <= 0:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created = ctypes.c_ulonglong()
        exited = ctypes.c_ulonglong()
        kern = ctypes.c_ulonglong()
        user = ctypes.c_ulonglong()
        ok = kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                      ctypes.byref(exited), ctypes.byref(kern),
                                      ctypes.byref(user))
        if not ok:
            return None
        # FILETIME：1601-01-01 起的 100 纳秒
        return created.value / 1e7 - 11644473600.0
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """进程还在不在。

    用 OpenProcess 而不是 tasklist：后者每次要起一个 cmd 进程，
    而面板每两秒就要判一次活——那正是"屏幕上疯狂弹 cmd 窗口"的来源。
    这里纯 Win32 调用，不开进程、不闪窗、也快得多。
    """
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)

# ---------------------------------------------------------------------------
# 配色：深灰底 + 高对比文字，叠在游戏画面上不刺眼
# ---------------------------------------------------------------------------
BG = "#14181e"
PANEL = "#1e242c"
EDGE = "#2f3843"
FG = "#e6edf5"
DIM = "#8b96a5"
ACCENT = "#58a6ff"
OK = "#3fb950"
WARN = "#d29922"
DANGER = "#f85149"

FONT = ("Microsoft YaHei UI", 9)
FONT_SMALL = ("Microsoft YaHei UI", 8)
FONT_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_BIG = ("Microsoft YaHei UI", 11, "bold")
FONT_MONO = ("Consolas", 8)

PHASE = {"day": "白天", "dusk": "黄昏", "night": "黑夜"}

# kernel 的输出格式： 计划 gather(product=cutgrass target=4) —— 草 0 根
PLAN_RE = re.compile(r"计划\s+(\w+)\((.*?)\)\s*(?:——\s*(.*))?$")
SAY_RE = re.compile(r"「(.+?)」")
ACK_RE = re.compile(r"->\s*(完成|未完成)：(.*)")


class Console:
    def __init__(self) -> None:
        self.bridge = FileBridge(GAME_MOD_DIR)
        self.last_ack_seq = 0
        self.proc: subprocess.Popen | None = None
        self.log_pos = 0
        self.ai_state = ""
        self.plan_key = ""
        # 决策模式：coast = 覆盖式海岸 mission（L0/L1/L2，默认）；
        # drive/llm 仍保留给旧内核对照。用户 2026-11-28：探路必须用
        # CoverageMap + 持久 target，而不是旧 mode 的定距海岸巡线。
        self.agent_mode = "coast"
        # 代码指纹：agent/*.py 一改就自动重启内核（不用我手动杀进程）
        self._code_sig = ""
        self._code_check_at = 0.0
        self._code_changed_at = 0.0
        self._mod_sig = ""
        self.http_srv = None
        # 用户按过停止没有。热更新不能把用户主动停掉的 AI 又拉起来。
        self.ai_stopped = False
        # 上一轮内核是否活着：用来发现"内核自己死了"并让游戏收手
        self._was_alive = False
        # watchdog：内核意外退出（崩溃/被外部杀掉）时自动重启的限流计数。
        # 不设限流的话，代码一旦坏了会"崩→自动拉起→再崩"无限循环。
        self._auto_restart_at = 0.0
        self._auto_restart_count = 0
        # 内核重启中标志：杀进程是异步的（后台线程），期间再触发就跳过，
        # 否则死亡时 watchdog + 热更新一起触发，会并发杀/起多个内核。
        self._restarting = False
        # 「停止」是异步的：taskkill 在后台线程跑，点下去的那一刻 self.proc
        # 还活着。用户在几百毫秒内又点「开始」，start_agent 看到 proc 活着
        # 就 return「AI 已经在跑了」，紧接着后台把进程杀掉——结果是想启动
        # 却没启动，面板也不报错。这正是"点停止再点开始，没反应"的根因。
        # 所以停止期间记两个标志：正在停(_stopping)、停完要启动(_pending_start)。
        self._stopping = False
        self._pending_start = False
        # 外部内核查询的缓存（tasklist 不便宜，refresh 0.7 秒一轮）
        self._ext_check_at = 0.0
        self._ext_alive = False
        self._ext_pid: int | None = None
        # 冷启动自动载入的当前档位（0 = 关）
        self._autoload_slot = self._read_autoload()

        # ---- 实时标注层（tools/overlay.py）----
        # 用户看到的「矩形框转瞬即逝」不是渲染 bug，是进程生命周期：
        # 以前所有演示脚本都带 --frames N，跑满 N 帧就 return，finally 里
        # DestroyWindow 把窗口销毁；而且 main() 退出时把采样从 0.25 还原成
        # 2.0，重开又变稀疏。现在只有操作台能拉起它，且不带 --frames =
        # 常驻（run() 里 resident = not frames）。
        self.overlay_proc: subprocess.Popen | None = None
        self._ov_pid: int | None = None
        self._ov_alive = False
        self._ov_check_at = 0.0
        # 用户主动按了「停止标注」：看门狗不能把它又拉起来
        self._ov_stop_requested = False
        self._ov_was_alive = False
        self._ov_restart_at = 0.0
        self._ov_restart_count = 0
        self._ov_label = ""
        # 识别周期（秒）。mod 侧 start_sampling() 用 DoPeriodicTask(interval)
        # 自己按这个频率写 state.json，所以只需要发一次命令，不是我们反复推。
        # 允许 0.5 / 0.3 / 0.1 —— 用户明确要这三档。
        self.sample_period = self._load_period()

        self.root = tk.Tk()
        self.root.title("AI 饥荒操作台")
        self.root.configure(bg=BG)
        # 置顶 + 轻微透明。用普通窗口而不是 overrideredirect，
        # 这样任务栏有图标、能最小化，切走时不会变成关不掉的浮层。
        self.topmost = tk.BooleanVar(value=True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.95)
        self.root.geometry(self._default_geometry())
        self.root.minsize(340, 420)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._build()
        self.refresh_mode()
        # HTTP 服务要在界面建好之后启动：它启动时会往日志控件里写一行，
        # 而那个控件是 _build() 造出来的。顺序反了就是 pythonw 下静默退出。
        self._start_http()
        self.refresh()

    # ---------------------------------------------------------------- 后台能力
    def _start_http(self, port: int = 8765) -> None:
        """把观测服务并进本进程。

        原来 serve.py 是第三个进程，三个进程各起各的、各自被判活，
        出问题要同时看三处日志。现在它只是本进程的一个守护线程：
        面板活着，观测就在；面板关掉，端口也就释放了。
        （内核仍然是子进程——那是刻意的隔离：它崩了不该把界面带走。）
        """
        try:
            sys.path.insert(0, str(ROOT / "tools"))
            import serve
            from http.server import ThreadingHTTPServer
            import threading

            self.http_srv = ThreadingHTTPServer(("127.0.0.1", port), serve.Handler)
            # 把自己注册给 serve：REST 端点才能反过来控制「开始/暂停 AI」。
            serve.set_controller(self)
            threading.Thread(target=self.http_srv.serve_forever, daemon=True).start()
            self.log(f"观测服务已就绪：http://127.0.0.1:{port}/", "ok")
        except OSError as e:
            # 端口被占：多半是单独的 serve.py 还在跑，不致命
            self.log(f"观测服务未启动（{e}），可能是 serve.py 已在运行", "err")
        except Exception as e:  # noqa: BLE001
            self.log(f"观测服务异常：{e}", "err")

    def _watch_code(self) -> None:
        """盯 agent/*.py 的修改时间，稳定后自动重启内核。

        这就是"热更新"：改完代码不用手动杀进程、也不用喊用户点按钮。
        为什么用"重启子进程"而不是 importlib.reload：
        决策循环正跑在某个技能里，reload 会把模块级状态（Ctx、brain、缓存）
        换成半新半旧的组合，难查。子进程重启是干净的，代价只有 1~2 秒。

        两重保护，避免"改到一半就被热重启"炸内核：
          1. 消抖：签名变化后要连续 3 秒不再变才重启，一连串编辑合并成一次；
          2. 预检：重启前 ast.parse 全部 agent/*.py，有语法错就暂停并提示。
        """
        now = time.time()
        if now - self._code_check_at < 2.0:
            return
        self._code_check_at = now

        files = sorted((ROOT / "agent").glob("*.py"))
        # ★ 逐个容错（用户 2026-11-07 19:26 真机：操作台日志突然不刷）。
        #   glob 拿到文件名后、stat 之前，文件可能正被编辑器/热更新替换
        #   （原子写会先移走再落新文件），此时 f.stat() 抛 FileNotFoundError。
        #   这本来只是"这一轮跳过这个文件的 mtime"，旧写法却让整个
        #   _watch_code() 抛异常 → refresh() 的 root.after 重调度被打断 →
        #   面板定时循环彻底死掉（日志/状态/热更新全停，窗口还在但一动不动）。
        parts = []
        for f in files:
            try:
                parts.append(f"{f.name}:{int(f.stat().st_mtime)}")
            except OSError:
                continue          # 本轮跳过，下一轮（2s 后）它多半已回来
        sig = "|".join(parts)
        if self._code_sig and sig != self._code_sig:
            self._code_changed_at = now
        self._code_sig = sig

        if self._code_changed_at and now - self._code_changed_at >= 3.0:
            running = (self.proc is not None and self.proc.poll() is None) or \
                      self._external_kernel() is not None
            self.log("检测到决策代码变更", "info")
            self._code_changed_at = 0.0  # 重置，避免每 2 秒重启一次
            # 用户主动停掉的不能自动拉起——那等于「停止」按了没用。
            if running and not self.ai_stopped and self._code_ok():
                self._restart_kernel()

        # mod 改了热不了：Lua 是游戏启动时加载的，只能提示
        mod = ROOT / "probe" / "modmain.lua"
        if mod.exists():
            msig = str(int(mod.stat().st_mtime))
            if self._mod_sig and msig != self._mod_sig:
                self.log("mod 已更新 —— 需要重启游戏才会生效", "err")
            self._mod_sig = msig

    def _code_ok(self) -> bool:
        """重启前预检：所有 agent/*.py 都要能解析，少一个坏的就暂停重启。"""
        import ast
        for f in sorted((ROOT / "agent").glob("*.py")):
            try:
                ast.parse(f.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                self.log(f"热更新暂停：{f.name} 语法错误（{e}），修好后再重启", "err")
                return False
        return True

    def _restart_kernel(self) -> None:
        """重启内核。杀旧进程会阻塞（terminate/taskkill 可能卡几秒），必须放
        后台线程——它在 refresh 循环（Tk 主线程）里被 watchdog / 热更新触发，
        同步执行会卡死 UI，正是用户报的"死亡/取消勾选时面板卡死"。"""
        if self._restarting:
            return
        self._restarting = True
        threading.Thread(target=self._restart_kernel_bg, daemon=True).start()

    def _cleanup_pid_files(self, pid: int) -> None:
        """清掉某个内核 pid 的登记文件。Windows 上 terminate/kill 都是强杀、
        内核的 finally 不会执行，pid 文件就残留下来。累积几十个死 pid 文件后，
        下次点「停止」_kill_kernels 遍历它们，把被 Windows 重用了 pid 的无关进程
        误杀——那才是"停止按了没反应 / 误杀"的真凶。所以强杀后必须手动清。"""
        for p in (ROOT / "logs" / "kernel.pid",
                  ROOT / "logs" / "kernels" / f"{pid}.pid"):
            try:
                if p.exists() and p.read_text(encoding="utf-8").strip() == str(pid):
                    retire_pid_file(p)
            except OSError:
                pass

    def _restart_kernel_bg(self) -> None:
        """后台：杀旧进程（可能阻塞），杀完回主线程 spawn + 记日志。"""
        try:
            was = (self.proc is not None and self.proc.poll() is None)
            if was:
                old_pid = self.proc.pid
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    try:
                        self.proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                # 强杀后手动清 pid 登记，别让死文件累积到下次误杀无关进程。
                self._cleanup_pid_files(old_pid)
            else:
                ext = self._external_kernel()
                if ext is not None:
                    subprocess.run(["taskkill", "/PID", str(ext), "/F"],
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace",
                                   creationflags=_NO_WINDOW)
                    self._cleanup_pid_files(ext)
            self.proc = None
        except Exception:  # noqa: BLE001
            pass
        # 注意：_restarting 不能在这里复位。杀完到 finish 拉起新内核之间有个
        # 空窗（self.proc=None、pid 文件刚清），这时用户点「开始」会看到
        # "没在跑"→ 再拉一个内核，而 finish 马上又拉一个 = 双内核抢 cmd.json。
        # 复位交给 finish（主线程、新内核已经就位之后）。

        def finish() -> None:
            self.log_pos = 0
            self._spawn_kernel()
            if self.proc is not None:
                self.log(f"内核已热重启（{self.agent_mode}，pid {self.proc.pid}）", "ok")
            self._restarting = False
            # 热重启期间用户按过「开始」：新内核已经在了，清掉挂起的意图，
            # 别留到下一次停止时莫名多启动一次。
            if self._pending_start:
                self._pending_start = False
                self.log("AI 已按你的要求重新接管", "ok")

        try:
            self.root.after(0, finish)
        except Exception:  # noqa: BLE001 - 面板已关，after 会抛
            self._restarting = False

    def _should_auto_restart(self) -> bool:
        """内核意外退出时，要不要自动拉起。三道闸防误拉/防死循环：

        1. 阵亡（退出码 2）不拉——游戏里人死了，拉起内核它也会立刻再退；
        2. 代码坏了不拉——ast 预检不过，起来还会再崩；
        3. 限流——60 秒内最多自动重启 3 次，超过就停下等人，避免崩溃死循环。
        """
        if self.proc is not None and self.proc.returncode == 2:
            return False
        if not self._code_ok():
            self.log("内核退出且决策代码有语法错误，暂停自动重启", "err")
            return False
        now = time.time()
        if now - self._auto_restart_at > 60.0:
            self._auto_restart_at = now
            self._auto_restart_count = 0
        self._auto_restart_count += 1
        if self._auto_restart_count > 3:
            self.log("内核 60 秒内反复崩溃，已暂停自动重启，请检查代码", "err")
            return False
        return True

    def _work_area(self) -> tuple[int, int, int, int]:
        """主屏可用区域 (left, top, right, bottom)，已排除任务栏。

        为什么不用 winfo_screenheight()：它把任务栏也算进屏幕高度，
        窗口按它拉满，底下会有一条永远被任务栏盖住（日志最后几行看不到）。
        SPI_GETWORKAREA 直接问系统"我能用多大"，这才是对的。
        """
        try:
            import ctypes

            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            r = RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(r), 0)   # SPI_GETWORKAREA
            if ok and r.right > r.left and r.bottom > r.top:
                return int(r.left), int(r.top), int(r.right), int(r.bottom)
        except Exception:  # noqa: BLE001  非 Windows / 权限异常时退回 Tk 的值
            pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _default_geometry(self) -> str:
        """默认停在主屏最右侧，高度留出余量。

        宽度保持窄条（游戏开最大化时只占右边一条）。高度不再吃满整个
        工作区——用户实测：拉满时底部按钮被任务栏盖住（控件实际渲染
        高度比工作区高出一截，pack 布局的内容总高 > 窗口高时 Tk 会把
        窗口撑回去）。留出 90px 余量，宁可短一点，也别让底部被裁掉。
        """
        w = 372
        left, top, right, bottom = self._work_area()
        h = max(420, (bottom - top) - 90)
        x = max(left, right - w)      # 贴右边
        return f"{w}x{h}+{x}+{top}"

    # ------------------------------------------------------------------ 布局
    def _build(self) -> None:
        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=8, pady=8)

        # ---------- 1. 身体状态 ----------
        st = tk.Frame(outer, bg=PANEL, highlightbackground=EDGE, highlightthickness=1)
        st.pack(fill="x")

        head = tk.Frame(st, bg=PANEL)
        head.pack(fill="x", padx=8, pady=(6, 0))
        self.dot = tk.Label(head, text="●", fg=DANGER, bg=PANEL, font=FONT_SMALL)
        self.dot.pack(side="left")
        self.lbl_when = tk.Label(head, text="未连接", fg=FG, bg=PANEL, font=FONT_BIG)
        self.lbl_when.pack(side="left", padx=(5, 0))
        self.lbl_ai = tk.Label(head, text="AI 空闲", fg=WARN, bg=PANEL, font=FONT_SMALL)
        self.lbl_ai.pack(side="right", padx=(0, 8))
        tk.Button(head, text="设置", command=self.open_settings, fg=DIM, bg=PANEL,
                  activebackground=EDGE, activeforeground=FG, bd=0,
                  font=FONT_SMALL, cursor="hand2").pack(side="right", padx=(0, 6))
        # 重启面板自己（不杀游戏/AI/标注层）。找不到启动批处理时点这里。
        tk.Button(head, text="↻ 重启", command=self.restart_self, fg=DIM, bg=PANEL,
                  activebackground=EDGE, activeforeground=FG, bd=0,
                  font=FONT_SMALL, cursor="hand2").pack(side="right", padx=(0, 6))

        self.lbl_vitals = tk.Label(st, text="—", fg=FG, bg=PANEL,
                                   font=FONT_MONO, anchor="w")
        self.lbl_vitals.pack(fill="x", padx=8, pady=(2, 0))
        self.lbl_where = tk.Label(st, text="—", fg=DIM, bg=PANEL,
                                  font=FONT_MONO, anchor="w")
        self.lbl_where.pack(fill="x", padx=8, pady=(0, 2))

        # 模式必须常驻显示。之前把"规则模式（无密钥）"混在日志里，
        # 结果看的人以为 AI 在决策，其实是 if 链在跑。
        self.lbl_mode = tk.Label(st, text="检查配置…", fg=DIM, bg=PANEL,
                                 font=FONT_SMALL, anchor="w")
        self.lbl_mode.pack(fill="x", padx=8, pady=(0, 6))

        # ---------- 2. AI 此刻 ----------
        now = tk.Frame(outer, bg=PANEL, highlightbackground=EDGE, highlightthickness=1)
        now.pack(fill="x", pady=(6, 0))
        tk.Label(now, text="正在做", fg=DIM, bg=PANEL, font=FONT_SMALL,
                 anchor="w").pack(fill="x", padx=8, pady=(5, 0))
        self.lbl_plan = tk.Label(now, text="（等待 AI 启动）", fg=ACCENT, bg=PANEL,
                                 font=FONT_BIG, anchor="w", justify="left",
                                 wraplength=330)
        self.lbl_plan.pack(fill="x", padx=8)
        self.lbl_why = tk.Label(now, text="", fg=DIM, bg=PANEL, font=FONT_SMALL,
                                anchor="w", justify="left", wraplength=330)
        self.lbl_why.pack(fill="x", padx=8)
        self.lbl_say = tk.Label(now, text="", fg=WARN, bg=PANEL, font=FONT,
                                anchor="w", justify="left", wraplength=330)
        self.lbl_say.pack(fill="x", padx=8, pady=(2, 6))

        # ---------- 3. 托管开关 ----------
        ctl = tk.Frame(outer, bg=BG)
        ctl.pack(fill="x", pady=(6, 0))
        self.btn_start = tk.Button(ctl, text="▶  开始 AI", command=self.start_agent,
                                   fg="#0d1117", bg=OK, activebackground="#56d364",
                                   bd=0, font=FONT_BOLD, cursor="hand2")
        self.btn_start.pack(side="left", fill="x", expand=True, ipady=5)
        self.btn_stop = tk.Button(ctl, text="■  停止", command=self.stop_agent,
                                  fg="white", bg="#4a2020", activebackground=DANGER,
                                  bd=0, font=FONT_BOLD, cursor="hand2")
        self.btn_stop.pack(side="left", padx=(5, 0), ipady=5)
        # 覆盖式探索：不和旧 drive 的 coast 定时巡线混用；target/visited 持久。
        self.btn_coast = tk.Button(ctl, text="覆盖探索", command=self.start_coverage,
                                   fg="#0d1117", bg=ACCENT, activebackground="#79c0ff",
                                   bd=0, font=FONT_SMALL, cursor="hand2")
        self.btn_coast.pack(side="left", padx=(5, 0), ipady=5)

        # ---- 启动游戏 ----
        # 放在这里是因为它属于"把 AI 跑起来"这条流程的第一步：
        # 开游戏 → 进世界 → 点开始 AI。崩过一次之后这条流程要能自己走完，
        # 不用再切到 Steam 去点。
        gamerow = tk.Frame(outer, bg=BG)
        gamerow.pack(fill="x", pady=(4, 0))
        self.btn_launch = tk.Button(gamerow, text="启动游戏", command=self.launch_game,
                                    fg=FG, bg=PANEL, activebackground=EDGE,
                                    activeforeground=FG, bd=0, font=FONT,
                                    cursor="hand2")
        self.btn_launch.pack(side="left", fill="x", expand=True, ipady=4)
        tk.Button(gamerow, text="关闭游戏", command=self.close_game, fg=DIM, bg=PANEL,
                  activebackground=EDGE, activeforeground=FG, bd=0, font=FONT_SMALL,
                  cursor="hand2").pack(side="left", padx=(5, 0), ipady=4)
        tk.Button(gamerow, text="重载采样", command=self.resample, fg=DIM, bg=PANEL,
                  activebackground=EDGE, bd=0, font=FONT_SMALL,
                  cursor="hand2").pack(side="left", padx=(5, 0), ipady=4)

        # ---- 实时标注层（图像识别框）----
        # 用户的原话：「要在 AI 饥荒操作台里来实时触发，实时分析周围事物，
        # 然后支持 0.5s、0.3s、0.1s 调节」。所以开关和档位都必须在这里，
        # 不能靠命令行跑演示脚本——那种跑满帧就退出的方式正是"框转瞬即逝"
        # 的根因。这里拉起的是常驻进程（不带 --frames），关面板才停。
        ovrow = tk.Frame(outer, bg=BG)
        ovrow.pack(fill="x", pady=(4, 0))
        self.btn_overlay = tk.Button(ovrow, text="◉  启动标注", command=self.toggle_overlay,
                                     fg="#0d1117", bg=ACCENT, activebackground="#79c0ff",
                                     bd=0, font=FONT_BOLD, cursor="hand2")
        self.btn_overlay.pack(side="left", fill="x", expand=True, ipady=5)
        self.btn_ovshot = tk.Button(ovrow, text="截图", command=self.overlay_shot,
                                    fg=FG, bg=PANEL, activebackground=EDGE,
                                    activeforeground=FG, bd=0, font=FONT_SMALL,
                                    cursor="hand2")
        self.btn_ovshot.pack(side="left", padx=(5, 0), ipady=5)

        # 识别周期三档。数字就是 mod 的采样间隔秒数，发的是 sample y=<秒>。
        prow = tk.Frame(outer, bg=BG)
        prow.pack(fill="x", pady=(3, 0))
        tk.Label(prow, text="识别周期", fg=DIM, bg=BG, font=FONT_SMALL).pack(side="left")
        self._period_btns: dict[float, tk.Button] = {}
        for sec in (0.5, 0.3, 0.1, 0.05):
            b = tk.Button(prow, text=f"{sec:g}s",
                          command=lambda s=sec: self.set_period(s),
                          fg=DIM, bg=PANEL, activebackground=EDGE,
                          activeforeground=FG, bd=0, font=FONT_SMALL, width=5,
                          cursor="hand2")
            b.pack(side="left", padx=(5, 0), ipady=3)
            self._period_btns[sec] = b
        self.lbl_ovstat = tk.Label(prow, text="标注未启动", fg=DIM, bg=BG,
                                   font=FONT_SMALL, anchor="e")
        self.lbl_ovstat.pack(side="right")

        # ---- 加载存档 ----
        # 全自动闭环的补位：游戏冷启动停在主菜单时，点这个直接进指定存档。
        loadrow = tk.Frame(outer, bg=BG)
        loadrow.pack(fill="x", pady=(4, 0))
        tk.Button(loadrow, text="加载存档1", command=lambda: self.load_game(1),
                  fg=FG, bg=PANEL, activebackground=EDGE, activeforeground=FG,
                  bd=0, font=FONT, cursor="hand2").pack(side="left", fill="x", expand=True, ipady=4)
        self.btn_autoload = tk.Button(loadrow, text=self._autoload_label(),
                                      command=self._toggle_autoload, fg=DIM,
                                      bg=PANEL, activebackground=EDGE, activeforeground=FG,
                                      bd=0, font=FONT_SMALL, cursor="hand2")
        self.btn_autoload.pack(side="left", padx=(5, 0), ipady=4)

        # ---- 死后行为 ----
        # 死亡后：勾上则 5 秒后先看角色有没有复活（复活石/肉块雕像），
        # 复活了就接着这一世；没复活就自动开下一局——走游戏死亡屏「重试」
        # 按钮同一条路（DeleteSlot 保留设置 + StartNextInstance 重新生成），
        # 不是以前手写 StartSurvivalMode({}) 那个崩 worldgen 的老路。
        deathrow = tk.Frame(outer, bg=BG)
        deathrow.pack(fill="x", pady=(4, 0))
        self.var_auto = tk.BooleanVar(value=bool(self.play_cfg().get("auto_reincarnate")))
        tk.Checkbutton(
            deathrow, text="死后 5 秒自动继续（复活则续命，否则开下一局）", variable=self.var_auto,
            command=self.save_play_cfg, fg=FG, bg=BG, selectcolor=PANEL,
            activebackground=BG, activeforeground=FG, bd=0,
            font=FONT_SMALL, cursor="hand2", highlightthickness=0,
        ).pack(side="left")

        # ---------- 4. 手动动作 ----------
        grid = tk.Frame(outer, bg=BG)
        grid.pack(fill="x", pady=(6, 0))
        acts = [
            ("探索", lambda: self.send("explore", legs=3)),
            ("草", lambda: self.send("gather", kind="cutgrass", radius=22)),
            ("树枝", lambda: self.send("gather", kind="twigs", radius=22)),
            ("砍树", lambda: self.send("chop", radius=18)),
            ("捡东西", lambda: self.send("pickup", kind="any", radius=12)),
            ("生火", lambda: self.send("craft", name="campfire")),
            ("火把", lambda: self.send("craft", name="torch")),
            ("吃", lambda: self.send("eat", kind="any")),
            ("停下", lambda: self.send("stop")),
        ]
        for i, (text, fn) in enumerate(acts):
            tk.Button(grid, text=text, command=fn, fg=FG, bg=PANEL,
                      activebackground=EDGE, activeforeground=FG, bd=0,
                      font=FONT, cursor="hand2").grid(
                row=i // 3, column=i % 3, sticky="ew", padx=2, pady=2)
        for c in range(3):
            grid.columnconfigure(c, weight=1, uniform="btn")

        # ---------- 5. 指令 ----------
        row = tk.Frame(outer, bg=BG)
        row.pack(fill="x", pady=(4, 0))
        self.entry = tk.Entry(row, bg=PANEL, fg=FG, insertbackground=FG,
                              relief="flat", font=FONT_MONO)
        self.entry.pack(side="left", fill="x", expand=True, ipady=5)
        self.entry.bind("<Return>", lambda _e: self.send_raw())
        tk.Button(row, text="发送", command=self.send_raw, fg="#0d1117", bg=ACCENT,
                  activebackground="#79b8ff", bd=0, font=FONT, padx=12,
                  cursor="hand2").pack(side="left", padx=(5, 0))

        # ---------- 6. 日志 ----------
        bottom = tk.Frame(outer, bg=BG)
        bottom.pack(fill="both", expand=True, pady=(6, 0))
        head2 = tk.Frame(bottom, bg=BG)
        head2.pack(fill="x")
        tk.Label(head2, text="运行日志", fg=DIM, bg=BG, font=FONT_SMALL).pack(side="left")
        tk.Checkbutton(head2, text="置顶", variable=self.topmost,
                       command=self.toggle_topmost, fg=DIM, bg=BG,
                       activebackground=BG, activeforeground=FG, selectcolor=PANEL,
                       font=FONT_SMALL, bd=0,
                       highlightthickness=0).pack(side="right")
        tk.Button(head2, text="清空", command=self.clear_log, fg=DIM, bg=BG,
                  activebackground=BG, activeforeground=FG, bd=0,
                  font=FONT_SMALL, cursor="hand2").pack(side="right", padx=6)

        wrap = tk.Frame(bottom, bg=PANEL)
        wrap.pack(fill="both", expand=True)
        self.text = tk.Text(wrap, bg=PANEL, fg=DIM, font=FONT_MONO, bd=0,
                            wrap="word", state="disabled", height=8)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("ok", foreground=OK)
        self.text.tag_configure("err", foreground=DANGER)
        self.text.tag_configure("info", foreground=ACCENT)
        self.text.tag_configure("say", foreground=WARN)

        # 建完再点亮周期档位（按钮字典在那之前还不存在）
        self._paint_period_buttons()
        self._paint_overlay_state()

    # ------------------------------------------------------------------ 行为
    def toggle_topmost(self) -> None:
        self.root.attributes("-topmost", bool(self.topmost.get()))

    def log(self, msg: str, tag: str = "") -> None:
        stamp = time.strftime("%H:%M:%S")
        self.text.config(state="normal")
        self.text.insert("end", f"{stamp} {msg}\n", tag)
        if int(self.text.index("end-1c").split(".")[0]) > 400:
            self.text.delete("1.0", "120.0")
        self.text.see("end")
        self.text.config(state="disabled")
        # 面板自身消息（观测服务就绪、代码变更、存档失败等）也进统一事件流，
        # web 观察台才能和控制台看到同一份"系统消息"（用户 2026-11-07 要求
        # 两视图日志严格统一）。kind=panel 与 kernel 的 log 区分来源；
        # 写失败吞掉——面板显示链路坏了不能影响面板本身。
        try:
            import events as _events
            if msg.strip():
                _events.emit("panel", text=msg)
        except Exception:
            pass

    def send(self, cmd: str, **fields) -> None:
        try:
            self.bridge.send(cmd, **fields)
            args = " ".join(f"{k}={v}" for k, v in fields.items())
            self.log(f"→ {cmd} {args}", "info")
        except Exception as e:  # noqa: BLE001 - 面板不能因为一次发送失败就死
            self.log(f"发送失败：{e}", "err")

    def send_raw(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        parts = text.split()
        cmd, fields = parts[0], {}
        for item in parts[1:]:
            if "=" in item:
                k, v = item.split("=", 1)
                fields[k] = v
        self.entry.delete(0, "end")
        self.send(cmd, **fields)

    def _load_period(self) -> float:
        """上次选的识别周期，存在 play.json 里，重启面板不用重选。"""
        try:
            v = float(self.play_cfg().get("sample_period") or 0.5)
        except Exception:  # noqa: BLE001
            v = 0.5
        return v if v in (0.5, 0.3, 0.1, 0.05) else 0.5

    def resample(self) -> None:
        """把当前周期重新发一遍。

        原来这里是 self.send("sample", v=0.5)：mod 侧解析的是 y=<秒>，
        参数名不对，这条按钮一直是空的。顺手改成发当前选中的周期。
        """
        self.set_period(self.sample_period, announce=False)
        self.log(f"已重发采样周期 {self.sample_period:g}s", "info")

    def set_period(self, sec: float, announce: bool = True) -> None:
        """切换识别周期：0.5s / 0.3s / 0.1s / 0.05s。

        只发一次命令。mod 的 poll_command 挂在 0.5 秒的周期任务上，所以
        从发命令到生效最多晚半秒；之后 mod 自己按 DoPeriodicTask(sec) 写盘，
        稳态频率不再受命令轮询限制——0.1s 档不会变成 0.5s。
        """
        try:
            sec = float(sec)
        except Exception:  # noqa: BLE001
            return
        if sec not in (0.5, 0.3, 0.1, 0.05):
            return
        self.sample_period = sec
        # 写进 play.json：面板重启 / 覆盖层重启都不用再选一次
        try:
            cfg = self.play_cfg()
            cfg["sample_period"] = sec
            PLAY_CFG.parent.mkdir(parents=True, exist_ok=True)
            PLAY_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        # 参数名必须是 v：modmain.lua:2670 是 start_sampling(tonumber(c.v) or 0.5)。
        # 以前这里发的是 y=，mod 取到 nil 后静默回落到 0.5，回执还照样写
        # "采样间隔设为 0.50 秒"——三档按钮点了永远只有 0.5，且看不出来。
        self.bridge.send("sample", v=f"{sec:g}")
        self._paint_period_buttons()
        if announce:
            self.log(f"识别周期 → {sec:g}s（mod 会按这个频率写 state.json）", "info")

    def _paint_period_buttons(self) -> None:
        """把当前选中的档位点亮。"""
        try:
            for sec, b in self._period_btns.items():
                on = abs(sec - self.sample_period) < 1e-6
                b.config(fg="#0d1117" if on else DIM,
                         bg=ACCENT if on else PANEL,
                         font=FONT_BOLD if on else FONT_SMALL)
        except Exception:  # noqa: BLE001
            pass

    # -------------------------------------------------------------- 标注层
    def _overlay_pid(self) -> int | None:
        """标注层进程还活着吗。两秒缓存，别在 0.7s 刷新里反复查进程表。"""
        now = time.time()
        if now - self._ov_check_at < 2.0 and self._ov_pid is not None:
            return self._ov_pid if self._ov_alive else None
        self._ov_check_at = now
        pid = self._ov_pid
        # 自己 Popen 的用 poll() 判，最准
        if self.overlay_proc is not None:
            if self.overlay_proc.poll() is None:
                self._ov_pid = self.overlay_proc.pid
                self._ov_alive = True
                return self._ov_pid
            self._ov_alive = False
            self._ov_pid = None
            self.overlay_proc = None
            return None
        # 别人拉起的（比如命令行自己跑了一个）：靠 pid 文件
        path = ROOT / "logs" / "overlay.pid"
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            pid = 0
        if pid > 0 and pid_alive(pid):
            self._ov_pid = pid
            self._ov_alive = True
            return pid
        self._ov_pid = None
        self._ov_alive = False
        return None

    def _spawn_overlay(self) -> None:
        """常驻拉起覆盖层。

        三个坑，全都踩过：
        1. 绝不能带 --frames —— 那会跑满 N 帧就 return，finally 里
           DestroyWindow 销毁窗口，用户看到的就是"矩形框转瞬即逝"。
           不带 = run() 里 resident = not frames，窗口一直在。
        2. 必须带 --no-sample —— overlay 的 main() 默认 --sample 0.25，
           退出时还会 --restore-sample 2.0。要是让它自己改采样，用户在
           这里选的 0.1s 会被它启动时的 0.25s 冲掉，退出时又被打回 2.0s。
           采样周期只由操作台这一条路决定。
        3. 必须 pythonw + _NO_WINDOW —— 面板本身是 pythonw 起的，子进程
           漏一个标志就在屏幕上闪一个黑框。
        """
        try:
            AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
            out = open(AGENT_LOG, "a", encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            exe = sys.executable
            if os.name == "nt" and not exe.lower().endswith("pythonw.exe"):
                cand = Path(exe).with_name("pythonw.exe")
                if cand.exists():
                    exe = str(cand)
            self.overlay_proc = subprocess.Popen(
                [exe, str(ROOT / "tools" / "overlay.py"), "--focus", "--no-sample",
                 "--fps", "30"],
                cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                env=env, creationflags=_NO_WINDOW,
            )
            self._ov_pid = self.overlay_proc.pid
            self._ov_alive = True
            self._ov_check_at = time.time()
            self._ov_stop_requested = False
            self._ov_was_alive = True
            self._ov_restart_count = 0
            try:
                (ROOT / "logs" / "overlay.pid").write_text(
                    str(self.overlay_proc.pid), encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
            self.log(f"标注层已启动（pid {self.overlay_proc.pid}），常驻不会自己退出", "ok")
            # 周期唯一来源是操作台：起来之后立刻把选中的档位发过去
            self.root.after(600, lambda: self.set_period(self.sample_period,
                                                         announce=False))
        except Exception as e:  # noqa: BLE001
            self.log(f"标注层启动失败：{e}", "err")

    def toggle_overlay(self) -> None:
        """启动 / 停止标注层。"""
        if self._overlay_pid() is not None:
            self.stop_overlay()
        else:
            self._spawn_overlay()
            self._paint_overlay_state()

    def overlay_api(self, on: str = "") -> None:
        """REST /api/overlay/toggle 的落点。

        不传 on 就切换（跟按钮一致）；on=1/0 则幂等——自动化验收要能
        反复调而不把状态翻来翻去。注意 stop_overlay() 会置
        _ov_stop_requested=True 让看门狗闭嘴，所以 on=1 重新拉起时必须
        把它清掉，否则看门狗永远不再兜底。
        """
        want = on in ("1", "true", "on", "yes")
        if on in ("0", "false", "off", "no"):
            if self._overlay_pid() is not None:
                self.stop_overlay()
            else:
                self._ov_stop_requested = True
                self._paint_overlay_state()
            return
        if not on:
            self.toggle_overlay()
            return
        if want:
            self._ov_stop_requested = False
            self._ov_restart_count = 0
            if self._overlay_pid() is None:
                self._spawn_overlay()
            self._paint_overlay_state()

    def stop_overlay(self) -> None:
        """用户主动停止：记住这个意图，看门狗不许再拉起来。"""
        self._ov_stop_requested = True
        pid = self._ov_pid
        if self.overlay_proc is not None and self.overlay_proc.poll() is None:
            try:
                self.overlay_proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        elif pid:
            # taskkill 会阻塞几百毫秒，别卡 Tk 主线程
            threading.Thread(target=self._kill_pid_bg, args=(pid,),
                             daemon=True).start()
        self._ov_pid = None
        self._ov_alive = False
        self.overlay_proc = None
        self._ov_was_alive = False
        try:
            (ROOT / "logs" / "overlay.pid").write_text("0", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        self.log("标注层已停止", "info")
        self._paint_overlay_state()

    def _kill_pid_bg(self, pid: int) -> None:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, text=True, timeout=5,
                           encoding="utf-8", errors="replace",
                           creationflags=_NO_WINDOW)
        except Exception:  # noqa: BLE001
            pass

    def overlay_shot(self) -> None:
        """存一张现场图，给"框到底在不在"留证据。"""
        try:
            out = ROOT / "logs" / "overlay_shot.png"
            code = ("import sys; sys.path.insert(0, r'%s');"
                    "import overlay; overlay.main(['--frames','2','--shot',r'%s',"
                    "'--no-sample','--print'])" % (str(ROOT / "tools"), str(out)))
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=20,
                           encoding="utf-8", errors="replace",
                           env=env, creationflags=_NO_WINDOW)
            self.log(f"已截图 logs/overlay_shot.png", "info")
        except Exception as e:  # noqa: BLE001
            self.log(f"截图失败：{e}", "err")

    def _paint_overlay_state(self) -> None:
        """顶栏那一行：标注在不在跑、周期多少、数据多新。"""
        try:
            pid = self._overlay_pid()
            if pid:
                self.btn_overlay.config(text="◉  停止标注", bg="#4a2020", fg="white",
                                        activebackground=DANGER)
                self.lbl_ovstat.config(
                    text=f"标注中 · {self.sample_period:g}s", fg=OK)
            else:
                self.btn_overlay.config(text="◉  启动标注", bg=ACCENT, fg="#0d1117",
                                        activebackground="#79c0ff")
                self.lbl_ovstat.config(text="标注未启动", fg=DIM)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 模型
    def _llm_status(self) -> tuple[str, str]:
        """当前到底是谁在做决定。这一行比任何日志都重要。"""
        try:
            from llm import LLMClient

            c = LLMClient.load()
        except Exception as e:  # noqa: BLE001
            return f"配置读取失败：{e}", DANGER

        if c.provider == "local" and c.available:
            return f"AI 模式 · 本地 {c.model}（{c.base_url}）", OK
        if c.available:
            return f"AI 模式 · {c.model}（密钥来自{c.key_source}）", OK
        return "规则模式 · 未配置密钥，不会调用模型", WARN

    def refresh_mode(self) -> None:
        text, color = self._llm_status()
        self.lbl_mode.config(text=text, fg=color)

    def open_settings(self) -> None:
        """模型设置弹窗。改完要重启 AI 才生效——内核是启动时读配置的。"""
        cfg: dict = {}
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass

        win = tk.Toplevel(self.root)
        win.title("模型设置")
        win.configure(bg=BG)
        win.transient(self.root)
        win.grab_set()

        # ttk 的默认主题在深色背景下是白底黑字，很刺眼
        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TCombobox", fieldbackground=PANEL, background=PANEL,
                        foreground=FG, arrowcolor=DIM)

        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(12, 6))
        body.columnconfigure(1, weight=1)

        vars_: dict[str, tk.StringVar] = {}
        rows = [
            ("provider", "服务商"),
            ("model", "模型"),
            ("base_url", "接口地址"),
            ("api_key", "API Key"),
            ("timeout", "超时（秒）"),
        ]
        for i, (key, label) in enumerate(rows):
            tk.Label(body, text=label, fg=DIM, bg=BG, font=FONT_SMALL,
                     anchor="w").grid(row=i, column=0, sticky="w", pady=3)
            var = tk.StringVar(value=str(cfg.get(key) or ""))
            vars_[key] = var
            if key == "provider":
                w: tk.Widget = ttk.Combobox(body, textvariable=var, state="readonly",
                                            values=["deepseek", "openai", "local"])
            else:
                w = tk.Entry(body, textvariable=var, bg=PANEL, fg=FG,
                             insertbackground=FG, relief="flat", font=FONT_MONO,
                             show="*" if key == "api_key" else "")
            w.grid(row=i, column=1, sticky="ew", pady=3, padx=(8, 0), ipady=3)

        # 切换服务商时带出默认值，省得用户去查 base_url
        presets = {
            "deepseek": ("https://api.deepseek.com", "deepseek-chat"),
            "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
            "local": ("http://127.0.0.1:11434/v1", "qwen2.5:14b"),
        }

        def on_provider(*_a) -> None:
            p = vars_["provider"].get()
            if p in presets:
                vars_["base_url"].set(presets[p][0])
                vars_["model"].set(presets[p][1])

        vars_["provider"].trace_add("write", on_provider)

        tip = tk.Label(body, text="密钥保存在 config/llm.json（仅本机），环境变量优先。",
                       fg=DIM, bg=BG, font=FONT_SMALL, anchor="w", justify="left",
                       wraplength=330)
        tip.grid(row=len(rows), column=0, columnspan=2, sticky="w", pady=(8, 0))

        status = tk.Label(win, text="", fg=DIM, bg=BG, font=FONT_SMALL,
                          anchor="w", justify="left", wraplength=360)
        status.pack(fill="x", padx=14)

        def collect() -> dict:
            out: dict = {}
            for k, v in vars_.items():
                val = v.get().strip()
                if k == "timeout":
                    try:
                        val = int(float(val or 45))
                    except ValueError:
                        val = 45
                out[k] = val
            return out

        def do_test() -> None:
            status.config(text="正在连接…", fg=DIM)
            win.update_idletasks()
            payload = collect()

            def work() -> None:
                try:
                    from llm import LLMClient

                    # api_key_env 置空：测试时只用界面上填的那个，
                    # 免得环境变量里的旧密钥把结果盖掉，测了个寂寞
                    c = LLMClient({**payload, "api_key_env": "", "timeout": 20})
                    if not c.available:
                        raise RuntimeError("没有密钥（本地 provider 可忽略）")
                    resp = c.chat([{"role": "user", "content": "回复一个字：好"}])
                    txt = resp["choices"][0]["message"]["content"][:24]
                    msg, color = f"连接成功：{txt}", OK
                except Exception as e:  # noqa: BLE001
                    msg, color = f"失败：{e}", DANGER
                self.root.after(0, lambda: status.config(text=msg, fg=color))

            threading.Thread(target=work, daemon=True).start()

        def do_save() -> None:
            cfg.update(collect())
            try:
                CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
                CONFIG_PATH.write_text(
                    json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError as e:
                status.config(text=f"保存失败：{e}", fg=DANGER)
                return
            self.refresh_mode()
            self.log("设置已保存。重启 AI 才会生效（内核在启动时读配置）", "ok")
            win.destroy()

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=14, pady=(8, 12))
        tk.Button(btns, text="测试连接", command=do_test, fg=FG, bg=PANEL,
                  activebackground=EDGE, bd=0, font=FONT, padx=12,
                  cursor="hand2").pack(side="left", ipady=4)
        tk.Button(btns, text="保存", command=do_save, fg="#0d1117", bg=ACCENT,
                  activebackground="#79b8ff", bd=0, font=FONT_BOLD, padx=18,
                  cursor="hand2").pack(side="right", ipady=4)
        tk.Button(btns, text="取消", command=win.destroy, fg=DIM, bg=BG,
                  activebackground=BG, bd=0, font=FONT,
                  cursor="hand2").pack(side="right", padx=8)

        win.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - win.winfo_width()) // 2
        y = self.root.winfo_y() + 70
        win.geometry(f"+{max(0, x)}+{max(0, y)}")

    # ------------------------------------------------------------------ 游戏
    def _game_running(self) -> bool:
        """查进程而不是查窗口：窗口可能被最小化，进程才是真的。
        用 bytes 比较，绕开 tasklist 的中文输出编码问题。"""
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq dontstarve_steam.exe", "/NH"],
                capture_output=True, timeout=6,
                creationflags=_NO_WINDOW,
            ).stdout
            return b"dontstarve" in out.lower()
        except Exception:  # noqa: BLE001
            return False

    def launch_game(self) -> None:
        if self._game_running():
            self.log("游戏已经在跑了", "info")
            return
        try:
            os.startfile("steam://rungameid/219740")  # noqa: S606 - 拉起 Steam 协议
        except OSError as e:
            self.log(f"启动失败：{e}", "err")
            return
        self.log("已请求 Steam 启动。通常 30~90 秒（Steam 要先查一次着色器清单）", "info")
        self.log("等它进世界之后，再点「开始 AI」", "info")

    def load_game(self, slot: int = 1) -> None:
        """加载指定存档槽进世界（不删档）。全自动闭环的"冷启动补位"：
        游戏起来停在主菜单时，用这条命令直接进第一个存档，不用人点。"""
        slot = int(slot) if slot is not None else 1
        if not self._game_running():
            self.log("游戏没在跑，先点「启动游戏」", "err")
            return
        # 停在主菜单时 state.json 可能还没写，直接发指令（mod 冷启动也会轮询 cmd）
        self.send("loadgame", slot=slot)
        self.log(f"已请求加载存档 slot {slot}，等世界生成……", "info")

    def _read_autoload(self) -> int:
        try:
            raw = (Path(GAME_MOD_DIR) / "autoload.txt").read_text(encoding="utf-8").strip()
            m = re.search(r"\d+", raw)
            return int(m.group()) if m else 0
        except (OSError, ValueError):
            return 0

    def _autoload_label(self) -> str:
        return f"自动载入:slot{self._autoload_slot}" if self._autoload_slot else "自动载入:关"

    def _toggle_autoload(self) -> None:
        """切换冷启动自动载入：关 ↔ 自动加载 slot 1。"""
        self._autoload_slot = 0 if self._autoload_slot else 1
        self.set_autoload(self._autoload_slot)
        self.btn_autoload.config(text=self._autoload_label(),
                                 fg=OK if self._autoload_slot else DIM)

    def set_autoload(self, slot: int = 0) -> None:
        """写 autoload.txt：冷启动自动加载哪个存档（0/off = 关）。"""
        try:
            path = Path(GAME_MOD_DIR) / "autoload.txt"
            val = "off" if not slot else str(int(slot))
            path.write_text(val, encoding="utf-8")
            state = "关（冷启动停在主菜单）" if not slot else f"开（冷启动自动加载 slot {slot}）"
            self.log(f"冷启动自动载入已设为 —— {state}", "ok")
        except OSError as e:
            self.log(f"写 autoload.txt 失败：{e}", "err")

    def _clear_session_files(self) -> None:
        """关游戏后清掉上一局的状态/地图交换文件。

        state/fog/coast/mapapi 都是“一局”的数据，不是跨局知识；不删的话，
        新游戏第一帧还没写出来时，overlay/AI 会读到上一局的框、雾图和海岸线。
        autoload/cmd/ack/seq 不动——它们属于控制通道，不是世界数据。
        """
        for name in ("state.json", "fog.json", "coast.json",
                     "mapapi.json", "death.json"):
            try:
                (GAME_MOD_DIR / name).unlink()
            except FileNotFoundError:
                pass
            except OSError as e:  # noqa: BLE001
                self.log(f"清理 {name} 失败：{e}", "warn")
        self.log("已清理上一局的状态/雾图/海岸数据", "info")

    def close_game(self) -> None:
        """关掉游戏。就一件事，不做别的。"""
        if not self._game_running():
            self.log("游戏本来就没在跑", "info")
            return
        # 先停 AI：游戏进程没了它还发指令，会刷一屏"无回执"。
        if (self.proc is not None and self.proc.poll() is None) or self._external_kernel():
            self.stop_agent()
        try:
            subprocess.run(["taskkill", "/IM", "dontstarve_steam.exe", "/F"],
                           capture_output=True, text=True, timeout=8,
                           encoding="utf-8", errors="replace",
                           creationflags=_NO_WINDOW)
        except Exception as e:  # noqa: BLE001
            self.log(f"关闭失败：{e}", "err")
            return
        self._clear_session_files()
        self.log("已关闭游戏（存档由游戏自己保存）", "info")

    def clear_log(self) -> None:
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.config(state="disabled")

    def on_close(self) -> None:
        try:
            if self.http_srv is not None:
                self.http_srv.shutdown()
        except Exception:  # noqa: BLE001
            pass
        """关面板就顺手停掉 AI。

        反过来做（面板关了但 AI 还在后台跑）最容易出事故：
        人以为停了，实际上角色还在自己走，而你没有任何观察窗口。
        标注层同理：它是个置顶穿透窗口，面板关了它还挂在屏幕上就是
        一层没人管的框，必须一起收掉。
        """
        self.stop_agent()
        try:
            self._ov_stop_requested = True
            if self.overlay_proc is not None and self.overlay_proc.poll() is None:
                self.overlay_proc.terminate()
            else:
                # 面板重启后 overlay 是"外部进程"（只有 pid 文件），
                # 关面板也得能收掉它，否则置顶穿透窗会留在桌面上。
                pid = self._ov_pid
                if pid is None:
                    try:
                        pid = int((ROOT / "logs" / "overlay.pid")
                                  .read_text(encoding="utf-8").strip())
                    except Exception:  # noqa: BLE001
                        pid = 0
                if pid and pid_alive(pid):
                    threading.Thread(target=self._kill_pid_bg, args=(pid,),
                                     daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
        self.root.destroy()

    def restart_self(self) -> None:
        """重启操作台面板本身，但**不杀游戏 / AI / 标注层**。

        做法：先拉一个 detached 的新面板进程，旧进程只关 HTTP / Tk 后退出。
        新面板在 __main__ 里看到 PLAYSTARVE_RELAUNCH_AFTER，会先等旧 PID
        退出（单实例互斥体和 8765 端口都是随进程释放的），再正常启动。
        AI 内核和 overlay 有 kernel.pid / overlay.pid 登记，新面板会按
        "外部进程"接管，不需要重启它们。
        """
        exe = sys.executable
        if os.name == "nt" and not exe.lower().endswith("pythonw.exe"):
            cand = Path(exe).with_name("pythonw.exe")
            if cand.exists():
                exe = str(cand)
        env = dict(os.environ)
        env["PLAYSTARVE_RELAUNCH_AFTER"] = str(os.getpid())
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        try:
            log = open(ROOT / "logs" / "console_restart.log", "a", encoding="utf-8")
            subprocess.Popen(
                [exe, str(Path(__file__).resolve())],
                cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
                # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：旧面板退出后
                # 新面板继续跑，不跟父进程一起收走。
                creationflags=0x00000008 | 0x00000200,
                close_fds=True,
            )
        except Exception as e:  # noqa: BLE001
            self.log(f"重启失败：{e}", "err")
            return
        self.log("操作台重启中…（AI / 标注层保持运行）", "info")
        try:
            if self.http_srv is not None:
                self.http_srv.shutdown()
                self.http_srv.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    def _external_kernel(self) -> int | None:
        """内核是不是已经被别人拉起来了（比如我从命令行直接启动）。

        面板自己启动的进程有 self.proc 可查，但外部启动的没有。
        没有这层判断，用户在面板再点一次「开始 AI」就会跑出第二个内核，
        两个内核同时往 cmd.json 塞指令——看起来像抽搐，很难查。
        """
        path = ROOT / "logs" / "kernel.pid"
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            return None
        if not pid_alive(pid):
            return None
        # PID 复用校验（见 pid_start_time 注释）。容差 30 秒足够宽——内核
        # 写文件就在启动那一两秒内，而时钟/文件系统精度差异也吃不掉 30 秒。
        started = pid_start_time(pid)
        try:
            stamp = path.stat().st_mtime
        except OSError:
            stamp = None
        if started is not None and stamp is not None and started > stamp + 30:
            retire_pid_file(path)
            return None
        return pid

    def _focus_game_window(self) -> None:
        """点「开始 AI」后把游戏切回前台。

        覆盖层只在游戏前台时显示；焦点留在 Tk 面板上会让框整层隐藏，
        看起来就像"开始 AI 后标注没了"。这里只 SetForegroundWindow，
        只有最小化才 SW_RESTORE，绝不改游戏窗口大小。
        """
        try:
            import ctypes
            from ctypes import wintypes

            u = ctypes.windll.user32
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def cb(h, _l):
                n = u.GetWindowTextLengthW(h)
                if n > 0:
                    b = ctypes.create_unicode_buffer(n + 1)
                    u.GetWindowTextW(h, b, n + 1)
                    t = b.value or ""
                    if "Starve" in t and "PlayStarve" not in t:
                        found.append(h)
                return True

            u.EnumWindows(cb, 0)
            if not found:
                return
            h = found[0]
            if u.IsIconic(h):
                u.ShowWindow(h, 9)        # 仅从最小化恢复
            u.SetForegroundWindow(h)
            self.log("已把游戏切回前台（标注层恢复显示）", "info")
        except Exception:  # noqa: BLE001
            pass

    def start_coverage(self) -> None:
        """启动覆盖式海岸任务（L0/L1/L2），不再用旧 drive 的定距巡线。"""
        self.agent_mode = "coast"
        if ((self.proc is not None and self.proc.poll() is None)
                or self._external_kernel()):
            self.log("先停掉旧 AI，停稳后自动启动覆盖探索", "info")
            self.stop_agent()
            # stop_agent 会清 _pending_start；这里在它之后重新排队，
            # _kill_kernels_bg 的 report() 停稳后会 start_agent。
            self._pending_start = True
            return
        self.log("启动覆盖探索（CoverageMap + 持久 target）", "info")
        self.start_agent()

    def start_agent(self) -> None:
        self.ai_stopped = False
        # 先排一次切前台：即使 AI 已经在跑，用户点「开始」也应当看到标注层。
        try:
            self.root.after(350, self._focus_game_window)
        except Exception:  # noqa: BLE001
            pass
        # 停止/热重启还在后台跑时点「开始」：此刻 self.proc 还活着（或正被替换），
        # 走下面的判断会得到"AI 已经在跑了"并直接返回，随后后台把进程杀掉——
        # 想启动却被自己拦下，用户看到的就是「点开始没反应」。
        # 正确做法是记下意图，等后台收尾时自动接着启动。
        if self._stopping or self._restarting:
            self._pending_start = True
            self.lbl_plan.config(text="正在切换…", fg=DIM)
            self.log("内核正在切换，稳下来之后立刻启动…", "info")
            return
        # 人手动的启动优先：清掉 watchdog 的限流计数，否则连续几次手动
        # 停/开之后，_should_auto_restart 会以「60 秒内崩溃 3 次」为由拒绝，
        # 面板上就变成了"点了没反应"。
        self._auto_restart_count = 0
        if self.proc is not None and self.proc.poll() is None:
            self.log("AI 已经在跑了", "info")
            return
        # 自己那个 Popen 已经退了：清掉，免得后面的 returncode 误判文案
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
        ext = self._external_kernel()
        if ext is not None:
            self.log(f"AI 已在运行（内核 PID {ext}），不会重复启动", "info")
            return

        try:
            st = self.bridge.read_state()
        except Exception:  # noqa: BLE001
            st = None
        if not st:
            # 这条以前只是往日志里塞一行，面板主标签还停在「AI 已停止」，
            # 看上去和"点了没反应"一模一样。把原因顶到标签上。
            self.lbl_plan.config(text="未读到游戏状态", fg=WARN)
            self.log("还没读到游戏状态：先在游戏里进世界，确认 mod 已加载", "err")
            return

        # 启动前先说实话。没有密钥的时候它照样会动，但那是规则在动，
        # 不是模型在动——不说清楚，看的人会以为在看 AI 决策。
        try:
            from llm import LLMClient

            if not LLMClient.load().available:
                self.log("注意：未配置密钥，这次是规则模式，不会调用模型。点「设置」可配置。", "err")
        except Exception:  # noqa: BLE001
            pass

        AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        try:
            AGENT_LOG.write_text("", encoding="utf-8")
        except OSError:
            pass
        self.log_pos = 0
        # 清掉 UI 里上一轮（可能是修复前）的旧失败日志，避免用户把历史
        # 的 "✗ 半径15内没有..." 当成当前还在卡。
        self.clear_log()
        self.lbl_plan.config(text="启动中…", fg=DIM)
        self.lbl_why.config(text="")
        self.lbl_say.config(text="")

        self._spawn_kernel()
        if self.proc is not None:
            self.log(f"AI 已接管（pid {self.proc.pid}）", "ok")
        try:
            self.root.after(900, self._focus_game_window)
        except Exception:  # noqa: BLE001
            pass

    def _spawn_kernel(self) -> None:
        """拉起决策内核。启动、手动重启、代码热重启共用这一段。"""
        try:
            AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
            out = open(AGENT_LOG, "a", encoding="utf-8")
            # 双保险：kernel 自己会 reconfigure 成 UTF-8，这里再从环境变量
            # 压一层。任何一个环节漏了，中文都会变成一屏问号。
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            # 内核必须用 pythonw（无控制台）启动。sys.executable 在面板被
            # python.exe（有控制台）拉起时会指向 python.exe，那样每拉起一个
            # 内核就弹一个 cmd 黑框——"死亡开下一局跳出很多 cmd"就是它。
            # 所以这里强制换成同目录的 pythonw.exe，没有才退回 sys.executable。
            exe = sys.executable
            if os.name == "nt" and not exe.lower().endswith("pythonw.exe"):
                cand = Path(exe).with_name("pythonw.exe")
                if cand.exists():
                    exe = str(cand)
            self.proc = subprocess.Popen(
                ([exe, "-u", str(ROOT / "tools" / "coast_mission.py"),
                  "--minutes", "240", "--legs", "1000", "--no-stop-ai", "--retry"]
                 if self.agent_mode == "coast" else
                 [exe, str(ROOT / "agent" / "kernel.py"), "--agent", self.agent_mode]),
                cwd=str(ROOT),
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=_NO_WINDOW,
            )
        except Exception as e:  # noqa: BLE001
            self.log(f"启动失败：{e}", "err")

    def stop_agent(self) -> None:
        """停止 AI：先断决策源，再让游戏停手。

        只杀进程是不够的。砍树连挥是 mod 侧自己排的（最多 30 斧），
        走位是引擎已经接下的 WALKTO——内核死了这些还会跑十几秒，
        看起来就是"按了停止，人物还在动"。
        所以顺序必须是：先把决策源断干净，再发 stop 让游戏取消动作。

        关键：_kill_kernels 里有 taskkill（会阻塞几百毫秒到几秒），必须在
        后台线程跑，否则点「暂停 AI」时 Tk 主线程被卡住、UI 假死——
        这正是"点暂停就卡死"的根因。UI 先立即返回，杀进程在后台进行。
        """
        self.ai_stopped = True
        self._was_alive = False
        # 停止期间禁止"已在运行"的短路判断，见 start_agent 注释。
        self._stopping = True
        # 用户按了停止就是要停，撤销之前排队的启动意图。
        self._pending_start = False
        # 让游戏自己停手：取消排队动作 + 停住走位 + 让连挥让位。
        self.send("stop")
        self.lbl_plan.config(text="（已停止）", fg=DIM)
        self.lbl_say.config(text="")
        self.log("正在停止 AI……", "info")
        threading.Thread(target=self._kill_kernels_bg, daemon=True).start()
        # 确认游戏真的停下来了，而不是只在面板上显示「已停止」
        self.root.after(900, self._confirm_stop)

    def _kill_kernels_bg(self) -> None:
        """后台杀掉内核，杀完回主线程补一句日志。"""
        killed = self._kill_kernels()

        def report() -> None:
            self._stopping = False
            if killed:
                self.log(f"AI 已停止（内核 {'/'.join(str(k) for k in killed)}）", "info")
            else:
                self.log("AI 本来就没在跑，已让游戏取消当前动作", "info")
            # 停→开 在几百毫秒内连续点的情况：这时候才真正安全启动，
            # 早了会被上面正在死的旧进程挡住（见 start_agent 注释）。
            if self._pending_start:
                self._pending_start = False
                self.log("旧内核已停稳，继续启动 AI", "info")
                self.start_agent()

        try:
            self.root.after(0, report)
        except Exception:  # noqa: BLE001 - 面板都关了的话 after 会抛
            pass

    def _kill_kernels(self) -> list[int]:
        """杀掉所有在跑的内核，返回被杀掉的 PID。

        三条来源都要查：面板自己拉起的、kernel.pid 记的、logs/kernels/*.pid 登记的。
        只查前两个的话，某个 pid 文件被覆盖或删除时就会漏——
        漏一个的表现正是"停止按了没反应"，而且没有任何报错。
        """
        pids: list[int] = []
        if self.proc is not None and self.proc.poll() is None:
            pids.append(self.proc.pid)
        ext = self._external_kernel()
        if ext is not None:
            pids.append(ext)

        reg_dir = ROOT / "logs" / "kernels"
        cutoff = time.time() - 2 * 3600  # 登记文件超过 2 小时一律作废
        for f in reg_dir.glob("*.pid"):
            try:
                pid = int(f.read_text(encoding="utf-8").strip())
            except Exception:  # noqa: BLE001
                retire_pid_file(f)
                continue
            # 已标记失效（retire_pid_file 写 0）：跳过，别再尝试删除——
            # 删除会触发安全删除钩子、弹一个透明终端窗口。
            if pid <= 0:
                continue
            # 太老的登记文件：内核早不可能是这个 pid（Windows 会重用 PID），
            # 拿它去 taskkill 可能误杀重用了这个 PID 的无关进程——直接清掉。
            try:
                stale = f.stat().st_mtime < cutoff
            except OSError:
                stale = True
            if stale:
                retire_pid_file(f)
                continue
            if self._pid_alive(pid):
                pids.append(pid)
            else:
                # 崩溃/强杀留下的残牌，顺手标记失效，免得下次又白查一遍
                retire_pid_file(f)

        done: list[int] = []
        for pid in sorted(set(pids)):
            if pid == os.getpid():
                continue
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, text=True, timeout=5,
                               encoding="utf-8", errors="replace",
                               creationflags=_NO_WINDOW)
                done.append(pid)
            except Exception:  # noqa: BLE001
                pass
            # taskkill /F 不会走内核的 finally，登记文件得这边标记失效，
            # 否则下次点停止还要先花一次 tasklist 去验尸。
            # 用写 0 而不是 unlink：删文件会触发安全删除钩子弹透明终端窗口。
            retire_pid_file(reg_dir / f"{pid}.pid")
            # logs/kernel.pid 同样要清。它是"最后启动的那个内核"的登记，
            # 停止后留着旧号码，Windows 一旦把该 PID 发给别的进程
            # （游戏、node、下一个 pythonw 都有可能），_external_kernel 就会
            # 误判"内核还在跑"，用户点「开始」直接被拦住，表现为点了没反应。
            kp = ROOT / "logs" / "kernel.pid"
            try:
                if kp.read_text(encoding="utf-8").strip() == str(pid):
                    retire_pid_file(kp)
            except OSError:
                pass
        # 自己那个 Popen 对象要收尾，否则 poll() 仍报"在跑"
        if self.proc is not None and self.proc.pid in done:
            try:
                self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        self.proc = None
        return done

    def _pid_alive(self, pid: int) -> bool:
        return pid_alive(pid)

    def _confirm_stop(self) -> None:
        """读回执确认游戏侧真的停了。"""
        try:
            ack = self.bridge.read_ack()
        except Exception:  # noqa: BLE001
            ack = None
        if ack and "停" in str(ack[2]):
            self.log(f"游戏已确认停下：{ack[2]}", "ok")
        elif ack:
            self.log(f"最近一条回执：{ack[2]}", "info")

    # ---------------------------------------------------------------- 死后行为
    def play_cfg(self) -> dict:
        """玩法开关（死后是否自动重来）。

        存文件而不是只放内存：内核是长跑子进程，它自己在死亡那一刻读这个文件。
        面板只管写，内核只管读，两边不需要通信协议。
        """
        try:
            return json.loads(PLAY_CFG.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def save_play_cfg(self) -> None:
        cfg = self.play_cfg()
        cfg["auto_reincarnate"] = bool(self.var_auto.get())
        cfg.setdefault("delay_sec", 5)
        try:
            PLAY_CFG.parent.mkdir(parents=True, exist_ok=True)
            PLAY_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            state = "勾上：死后复活则续命，否则自动开下一局" if cfg["auto_reincarnate"] else "取消勾选：死后一律停下等你"
            self.log(f"死后行为已更新 —— {state}", "info")
        except Exception as e:  # noqa: BLE001
            self.log(f"保存失败：{e}", "err")

    def _tail_agent(self) -> None:
        """增量读取 kernel 输出，并把"计划 / 理由 / 台词"提到面板上。"""
        try:
            if not AGENT_LOG.exists():
                return
            size = AGENT_LOG.stat().st_size
            if size < self.log_pos:
                self.log_pos = 0
            if size <= self.log_pos:
                return
            with open(AGENT_LOG, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self.log_pos)
                chunk = f.read(30000)
                self.log_pos = f.tell()
        except Exception:  # noqa: BLE001
            return

        for ln in chunk.splitlines():
            line = ln.rstrip()
            if not line.strip():
                continue
            self.log("  " + line.strip()[:120])

            m = PLAN_RE.search(line)
            if m:
                skill, args, why = m.group(1), m.group(2), (m.group(3) or "")
                key = f"{skill}({args})"
                if key != self.plan_key:
                    self.plan_key = key
                    self.lbl_plan.config(text=f"{skill}({args})", fg=ACCENT)
                self.lbl_why.config(text=why)
                continue

            s = SAY_RE.search(line)
            if s:
                self.lbl_say.config(text=f"「{s.group(1)}」")
                continue

            a = ACK_RE.search(line)
            if a:
                ok = a.group(1) == "完成"
                self.lbl_why.config(
                    text=f"{'✓' if ok else '✗'} {a.group(2)[:40]}",
                    fg=DIM if ok else DANGER,
                )

    # ------------------------------------------------------------------ 刷新
    def refresh(self) -> None:
        # ★ 先排下一轮，再干活（用户 2026-11-07 19:26 真机：操作台日志
        #   突然不刷）。旧写法把 root.after 放在函数末尾，任何一步抛异常
        #   （实测 _watch_code 里 f.stat() 撞上文件替换的竞态）都会让 Tk
        #   回调中断 → 重调度再也排不上 → 整个 0.7s 刷新循环静默死掉，
        #   窗口还在、进程还活，但日志/状态/热更新全冻结。
        #   先 after 是架构护栏：单个非关键子系统的异常不能拖垮整个面板。
        self.root.after(700, self.refresh)
        try:
            st = self.bridge.read_state()
        except Exception:  # noqa: BLE001
            st = None

        if not st:
            self.dot.config(fg=DANGER)
            self.lbl_when.config(text="未连接", fg=DANGER)
            self.lbl_vitals.config(text="等待游戏写入 state.json")
            self.lbl_where.config(text="请先在游戏里进入世界")
        else:
            p = st.get("player") or {}
            w = st.get("world") or {}
            self.dot.config(fg=OK)

            day = w.get("day")
            ph = PHASE.get(str(w.get("phase")), str(w.get("phase")))
            season = {"autumn": "秋", "winter": "冬", "spring": "春", "summer": "夏"}.get(
                str(w.get("season")), "")
            self.lbl_when.config(text=f"第 {day} 天 · {ph} {season}".strip(), fg=FG)

            hp, hmax = p.get("health") or 0, p.get("health_max") or 1
            hu, humax = p.get("hunger") or 0, p.get("hunger_max") or 1
            sa, samax = p.get("sanity") or 0, p.get("sanity_max") or 1
            self.lbl_vitals.config(
                text=f"血 {hp:3.0f}/{hmax:.0f}   饿 {hu:3.0f}/{humax:.0f}   智 {sa:3.0f}/{samax:.0f}"
            )

            x, z = p.get("x") or 0, p.get("z") or 0
            counts = p.get("counts") or {}
            slots = len(p.get("inventory") or [])
            parts = [f"({x:.0f}, {z:.0f})", f"包 {slots}/15"]
            if p.get("equipped"):
                fuel = p.get("hand_fuel")
                tag = p["equipped"]
                if fuel is not None:
                    tag += f" {fuel:.0%}"
                parts.append(f"手持 {tag}")
            bag = " ".join(f"{k}×{v}" for k, v in list(counts.items())[:3])
            if bag:
                parts.append(bag)
            self.lbl_where.config(text="   ".join(parts))

        # 回执
        try:
            ack = self.bridge.read_ack()
        except Exception:  # noqa: BLE001
            ack = None
        if ack and ack[0] > self.last_ack_seq:
            seq, result, detail = ack
            self.last_ack_seq = seq
            self.log(f"{'✓' if result == 'ok' else '✗'} {detail}",
                     "ok" if result == "ok" else "err")

        # AI 状态
        alive, kpid = self._kernel_alive()
        if self._was_alive and not alive and not self.ai_stopped:
            # 内核自己没了（崩了/被外部杀掉），但游戏侧可能还在执行它最后发的动作。
            # 这种情况下用户看到的是"AI 明明停了，人物还在走"——顺手收掉。
            self.send("stop")
            # watchdog：意外退出（非阵亡、非代码坏、限流内）自动拉起。
            if self._should_auto_restart():
                self.log("内核意外退出，watchdog 自动重启", "warn")
                self._restart_kernel()
            else:
                self.log("内核已退出，已让游戏取消当前动作", "info")
        self._was_alive = alive

        if alive:
            text, color = f"AI 运行中 · {kpid}", OK
        elif self.ai_stopped:
            text, color = "AI 已停止", DIM
        elif self.proc is not None and self.proc.returncode == 2:
            # 内核用退出码 2 表示"人死了，我停下了"。这不是故障，
            # 所以文案要说清楚下一步该做什么，而不是丢一个数字给用户。
            text, color = "已阵亡 · 重开游戏进世界后点「开始 AI」", WARN
        elif self.proc is not None:
            text, color = f"AI 已退出 · {self.proc.returncode}", DIM
        else:
            text, color = "AI 空闲", WARN
        if text != self.ai_state:
            self.ai_state = text
            self.lbl_ai.config(text=text, fg=color)

        if alive:
            self._tail_agent()
        self._watch_code()
        # 标注层：状态回填 + 意外退出时拉起来（用户没按停止才拉）
        self._paint_overlay_state()
        self._overlay_watchdog()

    def _overlay_watchdog(self) -> None:
        """标注层意外退出就拉回来。

        用户要的是"框一直显示"。覆盖层自己已经改成常驻（run() 里
        resident = not frames，找不到游戏窗口就死等、窗口丢了清屏重试），
        但进程还是可能被别的东西杀掉。这里补最后一道：
        它掉了就重拉，除非用户亲手按了「停止标注」。

        限流跟内核 watchdog 一致：60 秒内最多 3 次，避免它一启动就崩时
        变成无限重启风暴。
        """
        try:
            if self._ov_stop_requested:
                return
            if self._overlay_pid() is not None:
                self._ov_was_alive = True
                return
            if not self._ov_was_alive:
                return          # 从来没启动过，别自作主张拉起来
            now = time.time()
            if now < self._ov_restart_at:
                return
            if now - self._ov_restart_at > 60:
                self._ov_restart_count = 0
            if self._ov_restart_count >= 3:
                if now - self._ov_restart_at > 60:
                    self._ov_restart_count = 0
                else:
                    return
            self._ov_restart_count += 1
            self._ov_restart_at = now
            self.log(f"标注层意外退出，第 {self._ov_restart_count} 次自动重启", "warn")
            self._spawn_overlay()
        except Exception:  # noqa: BLE001
            pass

    def _kernel_alive(self) -> tuple[bool, int | None]:
        """内核在不在跑，附带 PID。

        面板自己拉起的看 self.proc；外部拉起的（我从命令行启动的那种）只能看 pid 文件。
        外部查询要跑一次 tasklist，而 refresh 是 0.7 秒一轮，所以缓存 2 秒。
        """
        if self.proc is not None:
            if self.proc.poll() is None:
                return True, self.proc.pid
            return False, None
        now = time.time()
        if now - self._ext_check_at < 2.0:
            return self._ext_alive, self._ext_pid
        self._ext_check_at = now
        pid = self._external_kernel()
        self._ext_alive, self._ext_pid = (pid is not None), pid
        return self._ext_alive, self._ext_pid


def _log_crash(exc, val, tb) -> None:
    """Tkinter 回调里的异常在 pythonw 下会被静默吞掉，窗口直接消失。

    没有这个钩子，下次崩了就只能猜。错误落到 logs/console_error.log。
    """
    import traceback

    try:
        path = ROOT / "logs" / "console_error.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(traceback.format_exception(exc, val, tb)), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _single_instance() -> bool:
    """命名互斥体做单实例。

    之前用"占一个本地端口"，问题是进程被强杀之后端口可能还占着一会儿，
    新实例 bind 失败就静默退出——用户看到的是"双击没反应"，
    这比多开一个窗口难查得多。互斥体随进程结束自动释放，没有这个尾巴。
    """
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW(None, False, "Local\\AIPlayStarveConsole")
        return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001 - 非 Windows 或 ctypes 不可用时不拦
        return True


if __name__ == "__main__":
    # 从「重启操作台」按钮拉起时：先等旧面板进程退出。单实例互斥体
    # （Local\AIPlayStarveConsole）和 8765 端口都随旧进程释放，必须等。
    _relaunch = os.environ.pop("PLAYSTARVE_RELAUNCH_AFTER", "")
    if _relaunch:
        try:
            _old = int(_relaunch)
        except ValueError:
            _old = 0
        if _old > 0:
            for _ in range(150):        # 最多等 15 秒
                if not pid_alive(_old):
                    break
                time.sleep(0.1)
            time.sleep(0.2)             # 让互斥体/端口彻底释放
    if not _single_instance():
        sys.exit(0)

    app = Console()
    app.root.report_callback_exception = _log_crash

    # ---- 本地层：每 10 分钟自检一次（截图 + 量化报告）----
    # WorkBuddy 的定时任务最小粒度是 1 小时，没法把 AI 叫起来 10 分钟一次；
    # 但面板本来就常驻，用 Tk 的 after 做 10 分钟节拍毫无成本。
    # 每 10 分钟生成一份快照（logs/selfcheck/slot_0..5.png/.md 循环覆盖），
    # AI 分析体每小时来一次就能复盘过去 6 个时刻的小地图与移动质量。
    # 这里只观测、不控制：不碰 cmd.json、不改策略、不发游戏指令。
    def _selfcheck_10min() -> None:
        try:
            subprocess.run(
                [sys.executable, str(ROOT / "tools" / "selfcheck.py")],
                cwd=str(ROOT), capture_output=True, timeout=90,
                creationflags=_NO_WINDOW,
            )
        except Exception:  # noqa: BLE001 - 自检失败不能拖垮面板
            pass
        app.root.after(600_000, _selfcheck_10min)

    app.root.after(600_000, _selfcheck_10min)
    app.root.mainloop()
