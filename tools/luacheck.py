"""Lua 5.1 语法检查（lupa 当编译器用）。

游戏里改 modmain.lua 是"重启才知道错"——一次语法错就白等一次冷启动。
这里用 lupa 的 lua51 运行时只做 load()（编译，不执行），把错误尽早挡在
部署之前。注意：只查语法/编译，不查运行时 API 是否存在。

用法：
    python tools/luacheck.py probe/modmain.lua [...]
"""

from __future__ import annotations

import sys
from pathlib import Path

from lupa import LuaRuntime


def _runtime() -> LuaRuntime:
    """优先真正的 Lua 5.1（游戏是 Lua 5.1/LuaJIT），装不到就退回默认版本。

    lupa 2.8 起不能在 LuaRuntime(...) 里选 runtime，只能 import 对应子模块。
    """
    try:
        from lupa.lua51 import LuaRuntime as L51
        return L51(unpack_returned_tuples=True)
    except Exception:
        pass
    return LuaRuntime(unpack_returned_tuples=True)


def check(path: Path) -> tuple[bool, str]:
    src = path.read_text(encoding="utf-8")
    lua = _runtime()
    # 5.1 只有 loadstring；5.2+ 用 load（同样接受字符串）
    load = lua.eval(
        "function(src, name)"
        "  local f = loadstring or load"
        "  return f(src, name)"
        "end"
    )
    res = load(src, "@" + str(path))
    fn, err = res if isinstance(res, tuple) else (res, "")
    if fn is None:
        return False, str(err)
    return True, ""


def main(argv: list[str]) -> int:
    paths = [Path(p) for p in argv[1:]] or [Path("probe/modmain.lua")]
    bad = 0
    for p in paths:
        ok, err = check(p)
        if ok:
            print(f"[OK]   {p}")
        else:
            bad += 1
            print(f"[FAIL] {p}\n       {err}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
