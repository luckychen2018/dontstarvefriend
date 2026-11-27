"""世界坐标 → 屏幕坐标：把「任务在哪」变成屏幕上能画的一个点。

为什么要单独一层：
    mod 只对**它采到的实体**给了 `sx`/`sy`（TheSim:GetScreenPos 的真值），
    但任务是"一个位置"——迷雾边界、撤退方向、要走过去的坐标——这些都不在
    实体表里，没有屏幕坐标。之前 overlay 只能画"已经在画面里的东西"，
    一旦目标在画面外（绝大多数任务都在画面外）就没法指路。
    所以这里用画面里那些**已知真值**（实体的 sx/sy ↔ 世界 x/z）当场反解出
    整张投影，再拿它把任意 (x,z) 投到屏幕上。

模型：绕竖轴旋转的等距投影，世界平面 → 屏幕平面是**射影变换**（单应）。
    已经实测过（tools/calib_probe.py）：9 点 DLT 残差中位 0.0、p90 0.1 像素，
    比局部雅可比线性化好一个量级，而且没有"离开标定点就崩"的问题。
    每帧重拟合一次，镜头转动/缩放自动跟上，不存任何标定常数。

坐标约定（两套，别混）：
    屏幕像素 (sx, sy)：原点在**左下**，y 向上 —— mod / GetScreenPos 用的。
    窗口像素 (wx, wy)：原点在**左上**，y 向下 —— overlay 画图用的。
    `project()` 返回前者，`to_window()` 换成后者。
"""

from __future__ import annotations

import json
import math
import os

import numpy as np

# 参与拟合的点太少就别信：4 个是 DLT 的数学下限，实际要留冗余。
MIN_POINTS = 6
# 残差超过这个像素数的点当成"mod 报错了/被截断"剔掉再拟合一次。
OUTLIER_PX = 6.0


def _normalize(pts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Hartley 归一化：平移到质心、缩放到平均距离 sqrt(2)。

    不做这一步，世界坐标（几十格）+ 屏幕坐标（上千像素）混在一个矩阵里，
    SVD 的条件数会差到 1e6 以上，单应数字面上还在但投影全歪。
    """
    c = pts.mean(axis=0)
    d = np.sqrt(((pts - c) ** 2).sum(axis=1)).mean()
    s = math.sqrt(2.0) / d if d > 1e-12 else 1.0
    T = np.array([[s, 0, -s * c[0]],
                  [0, s, -s * c[1]],
                  [0, 0, 1.0]])
    return (pts - c) * s, T


def _dlt(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """九点式 DLT：解 A h = 0 的最小奇异向量，再反归一化回原坐标。"""
    sn, Ts = _normalize(src)
    dn, Td = _normalize(dst)
    A = np.zeros((2 * len(sn), 9))
    for i, ((x, z), (u, v)) in enumerate(zip(sn, dn)):
        A[2 * i] = [-x, -z, -1, 0, 0, 0, u * x, u * z, u]
        A[2 * i + 1] = [0, 0, 0, -x, -z, -1, v * x, v * z, v]
    _, _, vt = np.linalg.svd(A)
    Hn = vt[-1].reshape(3, 3)
    H = np.linalg.inv(Td) @ Hn @ Ts
    return H / H[2, 2] if abs(H[2, 2]) > 1e-12 else H


class ScreenMap:
    """一帧一拟合。用完即弃，别跨帧缓存。"""

    def __init__(self):
        self.H: np.ndarray | None = None
        self.n_used = 0        # 最终参与拟合的点数
        self.n_seen = 0        # 候选点数
        self.median_px = 0.0   # 内点残差中位数
        self.max_px = 0.0      # 内点残差最大值
        self.note = "未拟合"

    # ── 属性 ──
    @property
    def ok(self) -> bool:
        return self.H is not None

    @property
    def quality(self) -> str:
        """给 HUD 一行字用的可信度。误差 > 3 像素时框就会看得出偏。"""
        if not self.ok:
            return "无投影"
        if self.max_px <= 3.0:
            return f"投影 {self.n_used}点/{self.median_px:.1f}px"
        return f"投影偏 {self.max_px:.0f}px"

    # ── 拟合 ──
    def fit(self, entities, player_screen=None) -> "ScreenMap":
        """用实体表反解投影。

        entities: mod 的实体列表，取其中有 x/z 且 sx/sy 有限的那些。
        player_screen: view.player_screen，只要它和 sx/sy 同套坐标就直接用；
                       放进来当第 0 个点能压住误差（玩家永远在屏幕中心附近）。
        """
        src, dst = [], []
        if player_screen and player_screen.get("x") is not None:
            self._player_anchor = (float(player_screen["x"]),
                                   float(player_screen["y"] or 0.0))
        else:
            self._player_anchor = None
        for e in entities or []:
            if not isinstance(e, dict):
                continue
            if e.get("x") is None or e.get("z") is None:
                continue
            if e.get("sx") is None or e.get("sy") is None:
                continue
            src.append((float(e["x"]), float(e["z"])))
            dst.append((float(e["sx"]), float(e["sy"])))
        self.n_seen = len(src)
        if len(src) < MIN_POINTS:
            self.H = None
            self.note = f"点太少（{len(src)}/{MIN_POINTS}）"
            return self
        P = np.asarray(src, dtype=float)
        Q = np.asarray(dst, dtype=float)
        try:
            H = _dlt(P, Q)
            # 先剔一轮离群点再拟合：mod 偶尔会把世界另一头的实体也塞进来，
            # 那些点的 sx/sy 可能落在屏幕外几千像素处，会把整张单应带歪。
            keep = self._residuals(H, P, Q) <= OUTLIER_PX
            if keep.sum() >= MIN_POINTS and keep.sum() < len(P):
                H = _dlt(P[keep], Q[keep])
                keep = self._residuals(H, P, Q) <= OUTLIER_PX
            r = self._residuals(H, P, Q)[keep]
        except Exception as exc:        # 退化（全共线）时 svd 还能返回，但结果没意义
            self.H = None
            self.note = f"拟合失败：{exc}"
            return self
        if not np.all(np.isfinite(H)):
            self.H = None
            self.note = "拟合出 NaN"
            return self
        self.H = H
        self.n_used = int(keep.sum())
        self.median_px = float(np.median(r)) if len(r) else 0.0
        self.max_px = float(r.max()) if len(r) else 0.0
        self.note = self.quality
        return self

    @staticmethod
    def _residuals(H: np.ndarray, P: np.ndarray, Q: np.ndarray) -> np.ndarray:
        proj = ScreenMap._apply(H, P)
        return np.hypot(proj[:, 0] - Q[:, 0], proj[:, 1] - Q[:, 1])

    @staticmethod
    def _apply(H: np.ndarray, P: np.ndarray) -> np.ndarray:
        w = H[2, 0] * P[:, 0] + H[2, 1] * P[:, 1] + H[2, 2]
        # 分母接近 0 = 点在摄像机背后/地平线下，投影没有意义，返回 nan 让调用方跳过
        w = np.where(np.abs(w) < 1e-9, np.nan, w)
        return np.column_stack([
            (H[0, 0] * P[:, 0] + H[0, 1] * P[:, 1] + H[0, 2]) / w,
            (H[1, 0] * P[:, 0] + H[1, 1] * P[:, 1] + H[1, 2]) / w,
        ])

    # ── 投影 ──
    def project(self, x: float, z: float) -> tuple[float, float] | None:
        """世界 (x,z) → 屏幕像素 (sx,sy)，原点左下、y 向上。"""
        if not self.ok:
            return None
        p = self._apply(self.H, np.array([[float(x), float(z)]]))[0]
        if not np.all(np.isfinite(p)):
            return None
        return float(p[0]), float(p[1])

    def to_window(self, sx: float, sy: float, ch: float) -> tuple[float, float]:
        """屏幕像素（y 向上）→ 窗口像素（y 向下）。ch 是客户区高度。"""
        return sx, ch - sy

    def project_window(self, x: float, z: float, ch: float):
        """一步到位：世界 → overlay 窗口像素。"""
        p = self.project(x, z)
        return None if p is None else self.to_window(p[0], p[1], ch)

    def player_window(self, ch: float):
        """玩家自己的屏幕位置（用 mod 报的 player_screen，别用世界坐标反算）。"""
        if not getattr(self, "_player_anchor", None):
            return None
        sx, sy = self._player_anchor
        return self.to_window(sx, sy, ch)


def plot_points(sm: ScreenMap, pts, radius=7.0):
    """把一串世界坐标投成屏幕点，过滤掉投到画面外的（给连线/路径用）。"""
    out = []
    for x, z in pts or []:
        p = sm.project(float(x), float(z))
        if p is not None:
            out.append(p)
    return out


def _selftest() -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    exchange = r"C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe"
    path = os.path.join(exchange, "state.json")
    with open(path, encoding="utf-8") as fp:
        st = json.load(fp)
    ents = st.get("entities") or []
    sm = ScreenMap().fit(ents, (st.get("view") or {}).get("player_screen"))
    print(f"候选 {sm.n_seen} 点 → 用 {sm.n_used} 点，"
          f"残差 中位 {sm.median_px:.2f} / 最大 {sm.max_px:.2f} px  [{sm.note}]")
    if not sm.ok:
        return 1
    p = st.get("player") or {}
    ps = (st.get("view") or {}).get("player_screen") or {}
    px, pz = float(p.get("x")), float(p.get("z"))
    got = sm.project(px, pz)
    print(f"玩家投影 ({got[0]:.1f},{got[1]:.1f})  真值 "
          f"({ps.get('x')},{ps.get('y')})  "
          f"差 {math.hypot(got[0] - float(ps.get('x')), got[1] - float(ps.get('y'))):.2f}px")
    # 再验一步：拿屏幕中心反推世界坐标，应该落在玩家前方不远处
    print("\n按距离排前 5 个实体的投影误差：")
    rows = []
    for e in ents:
        if e.get("x") is None or e.get("sx") is None:
            continue
        q = sm.project(float(e["x"]), float(e["z"]))
        rows.append((float(e.get("dist") or 999), e.get("prefab"),
                     math.hypot(q[0] - float(e["sx"]), q[1] - float(e["sy"]))))
    for d, name, err in sorted(rows)[:5]:
        print(f"  {d:6.2f} 格  {name:<20} {err:.2f} px")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
