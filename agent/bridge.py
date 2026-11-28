"""与饥荒 Mod 的文件桥接层。

通道设计（为什么不走网络）:
    TheSim:QueryServer 只可靠支持 GET，无法可靠传 POST body；
    文件通道零依赖、可离线复盘、不受沙盒网络限制，是实验阶段的最优解。

方向:
    上行  Mod 每 2 秒覆盖写 state.json   -> 本模块读取
    下行  本模块覆盖写 cmd.json          -> Mod 每 0.5 秒轮询执行
    回执  Mod 执行后写 ack.json          -> 本模块读取并计算延迟
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

# 交换区必须在游戏目录内：引擎的 io.open 会拒绝带盘符的绝对路径
# （实测返回 "invalid filepath"），只认游戏目录下的相对路径。
# Mod 侧用 MODROOT 定位到自己的目录，Python 侧就用这个绝对路径去对。
GAME_MOD_DIR = Path(
    r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe"
)


@dataclass
class Command:
    """一条待下发指令。seq 单调递增，Mod 只执行比上次更大的 seq。"""

    seq: int
    cmd: str
    fields: dict = field(default_factory=dict)
    sent_at: float = 0.0


class FileBridge:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.cmd_path = self.root / "cmd.json"
        self.ack_path = self.root / "ack.json"
        self.seq_path = self.root / ".seq"
        self._seq = self._load_seq()
        self._pending: dict[int, Command] = {}
        self._state_mtime = 0.0
        self._cached_state: dict | None = None

    def _load_seq(self) -> int:
        """序号必须跨进程持久化。

        Mod 会记住本次游戏会话里执行过的最大 seq，小于等于它的指令一律忽略。
        如果 Python 每次启动都从 1 开始，第二次运行就再也发不出任何指令。
        """
        try:
            return int(self.seq_path.read_text(encoding="utf-8").strip() or "0")
        except (FileNotFoundError, ValueError):
            return 0

    def _bump_seq(self) -> int:
        """发指令前重新读盘，取「已知最大序号 + 1」。

        不能只用内存里的 self._seq：内核和面板各自持有一个 FileBridge，
        都在往同一个 .seq 里写。长时间没发过指令的那个实例，内存计数是旧的，
        一写就把 .seq 写小；而 mod 只执行比 .seqseen 更大的序号，
        于是这条指令被**静默丢弃**——表现就是"点了停止，人物继续动"。

        所以三个数取最大：内存计数、.seq（Python 侧计数）、
        .seqseen（mod 实际执行到哪，最权威）。
        """
        self._seq = max(self._seq, self._load_seq(), self._seen_seq()) + 1
        try:
            self.seq_path.write_text(str(self._seq), encoding="utf-8")
        except OSError:
            pass
        return self._seq

    def _seen_seq(self) -> int:
        """mod 已经执行到哪一条。它才是"这条指令会不会被丢"的判据。"""
        try:
            return int((self.root / ".seqseen").read_text(encoding="utf-8").strip() or "0")
        except (FileNotFoundError, ValueError, OSError):
            return 0

    # ---------- 上行 ----------

    def read_state(self, force: bool = False) -> dict | None:
        """读游戏状态。文件没变时返回缓存，避免重复解析。"""
        try:
            mtime = self.state_path.stat().st_mtime
        except FileNotFoundError:
            return None

        if not force and mtime == self._state_mtime:
            return self._cached_state

        raw = None
        for _ in range(3):
            try:
                raw = self.state_path.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw)
                self._state_mtime = mtime
                self._cached_state = data
                return data
            except (json.JSONDecodeError, OSError):
                # Mod 可能正在写，稍等重读
                time.sleep(0.03)
        return self._cached_state

    # ---------- 下行 ----------

    def send(self, cmd: str, **fields) -> Command:
        c = Command(seq=self._bump_seq(), cmd=cmd, fields=fields, sent_at=time.monotonic())
        lines = [f"seq={c.seq}", f"cmd={cmd}"]
        for k, v in fields.items():
            lines.append(f"{k}={v}")
        self._atomic_write(self.cmd_path, "\n".join(lines) + "\n")
        self._pending[c.seq] = c
        # 只保留最近 50 条待确认，防止无限增长
        if len(self._pending) > 50:
            for old in sorted(self._pending)[:-50]:
                self._pending.pop(old, None)
        return c

    def read_ack(self) -> tuple[int, str, str] | None:
        """返回 (seq, result, detail)。"""
        try:
            text = self.ack_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None
        kv = {}
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        try:
            seq = int(kv.get("seq", "0"))
        except ValueError:
            return None
        return seq, kv.get("result", "?"), kv.get("detail", "")

    def resolve_latency(self, seq: int) -> float | None:
        """指令发出到执行确认的耗时（秒）。"""
        c = self._pending.pop(seq, None)
        if c is None:
            return None
        return time.monotonic() - c.sent_at

    # ---------- 工具 ----------

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        # ★ 临时文件名必须每进程唯一：操作台、标注层、覆盖 mission 都可能
        #   同时写 cmd.json；以前固定叫 cmd.json.tmp，两个写者撞上就是
        #   PermissionError: cmd.json.tmp（真机 2026-11-28 切换覆盖任务时）。
        #   唯一 tmp + os.replace 仍然保持原子性，mod 永远只看到完整文件。
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        # ★★ 重试 os.replace（用户 2026-11-07 14:05 真机铁证）：
        #   PermissionError: [WinError 5] 拒绝访问 cmd.json —— 游戏进程
        #   （mod 侧）读到一半时 Windows 会短暂锁住文件，os.replace 撞上
        #   就抛异常，技能中断。这是瞬态竞态，重试几次即可，不该让单条
        #   goto 失败拖垮整个决策。
        for _ in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
        # 重试 5 次还不行：直接覆盖写（去掉原子性换取不中断）
        try:
            path.write_text(text, encoding="utf-8")
        except PermissionError:
            raise
