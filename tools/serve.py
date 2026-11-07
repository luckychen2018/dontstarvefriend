"""观察接口的 HTTP 版：把 observe.py 读到的数据挂成 REST 端点。

为什么要有它：
  - 命令行只能一个人用一次；HTTP 可以被浏览器、脚本、面板同时读。
  - 增量读取靠字节游标（?since=），客户端不需要自己算偏移。
  - 全部只读：不改游戏、不改配置、不写日志，唯一副作用是进程内缓存。

启动：
  python tools/serve.py --port 8765
然后：
  http://127.0.0.1:8765/               浏览器看板（每 2 秒自刷新）
  http://127.0.0.1:8765/api/state      当前身体/世界状态
  http://127.0.0.1:8765/api/log?since=0 新增决策（返回 next 偏移）
  http://127.0.0.1:8765/api/stats      决策统计
  http://127.0.0.1:8765/api/ack        最近一条指令回执
  http://127.0.0.1:8765/api/health     存活探针
  POST /api/agent/start                远程触发「开始 AI」
  POST /api/agent/stop                 远程触发「暂停 AI」
  GET  /api/agent/status               查询 AI 是否在跑（running/pid）
  POST /api/game/close                 远程关闭游戏（先停 AI 再关）
  POST /api/game/launch                远程启动游戏（走 Steam 协议）
  POST /api/game/load?slot=1           远程加载指定存档槽进世界（不删档）
  POST /api/game/autoload?slot=1       设置冷启动自动载入（slot=0 关）

只用标准库，不引依赖；默认只绑 127.0.0.1，不对外网开放。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import observe  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
import events  # noqa: E402

# 面板（console.py）在启动 HTTP 服务时会把自己注册进来，REST 端点才能
# 反过来控制"AI 开始/暂停"。没有注册（比如 serve.py 单独跑）时，控制端点
# 返回 503。
_controller = None


def set_controller(obj) -> None:
    global _controller
    _controller = obj

PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>AI 饥荒 · 观察台</title>
<style>
 body{background:#14161a;color:#d8dee9;font:13px/1.6 Consolas,"Microsoft YaHei",monospace;margin:0;padding:16px}
 h1{font-size:14px;color:#8fbcbb;margin:0 0 10px;font-weight:600}
 .card{background:#1b1e24;border:1px solid #2b303b;border-radius:8px;padding:12px;margin-bottom:12px}
 .k{color:#5c6370}.ok{color:#98c379}.warn{color:#e5c07b}.bad{color:#e06c75}
 pre{white-space:pre-wrap;margin:0}
</style></head><body>
<h1>AI 饥荒 · 观察台 <span id="beat" class="k">连接中…</span></h1>
<div class="card"><div id="state">—</div></div>
<div class="card"><div class="k">异常</div><pre id="warn">—</pre></div>
<div class="card"><div class="k">日志（最新在底部，同操作台）</div><pre id="log" style="max-height:420px;overflow-y:auto"></pre></div>
<script>
// 两路数据：状态每 2 秒取一次快照（它是"当前值"，天然适合轮询）；
// 事件走 SSE——它是"流水"，服务器有新事件就推，页面不用轮询。
let since = null;
async function tick(){
  try{
    const j = await (await fetch('/api/log?since=' + (since === null ? 'tail' : since))).json();
    since = j.next;
    document.getElementById('beat').textContent = '已连接';
    const s = j.state;
    document.getElementById('state').innerHTML =
      (s.ok ? `<b class="${s.fresh?'ok':'warn'}">D${s.day} ${s.phase}</b> · hp ${s.hp} 饱 ${s.hunger} 智 ${s.sanity}` +
      ` · 手 ${s.equipped||'空'} · 包 ${s.bag_slots}格 · (${s.pos[0]},${s.pos[1]})` +
      `<br><span class="k">内核 ${j.kernel_alive===true?'在跑':(j.kernel_alive===null?'未知':'未运行')}` +
      ` · 决策 ${j.stats.records} 完成 ${j.stats.ok} 未完成 ${j.stats.fail} 反射 ${j.stats.preempt}</span>`
      : '读不到状态');
    const w = document.getElementById('warn');
    w.textContent = j.anomalies.length ? j.anomalies.join('\\n') : '（无）';
    w.className = j.anomalies.length ? 'bad' : 'ok';
  }catch(e){ document.getElementById('beat').textContent = '断开'; }
}
function pushLine(text, cls){
  const box = document.getElementById('log');
  const line = document.createElement('div');
  if(cls) line.className = cls;
  line.textContent = text;
  // 与操作台一致（用户 2026-11-07 要求布局也统一）：新行追加到底部、
  // 自动滚到底——旧版 insertBefore(firstChild) 是倒序（新行在顶），读日志
  // 得从下往上倒着看。超出上限删最旧的行（顶部）。
  box.appendChild(line);
  while(box.childNodes.length > 200) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}
// 首屏回填：since=tail 的 SSE 只推"现在开始"的新事件，页面刚打开是空白，
// 而操作台一打开就能看到最近输出——又不一致了（2026-11-07 挑刺）。
// 先从 /api/log 拉 agent.log 尾部 40 条决策块（与操作台同一份文件），
// 填充完再连 SSE，之后只增不重。
(async () => {
  try{
    const j = await (await fetch('/api/log?since=tail&lines=40')).json();
    for(const r of (j.records||[])){
      const t = r.time ? `[${r.time}] ` : '';
      pushLine(t + r.brief);
      if(r.plan) pushLine(`  计划 ${r.plan}(${r.args}) —— ${r.why||''}`);
      if(r.result) pushLine(`  -> ${r.result}：${r.detail||''}`, r.result==='完成'?'ok':'bad');
      for(const s of (r.says||[])) pushLine(`  「${s}」`);
    }
  }catch(_){/* 回填失败不阻断 SSE */}
})();
const es = new EventSource('/api/stream/sse?since=tail');
es.onmessage = ev => {
  let e; try{ e = JSON.parse(ev.data); }catch(_){ return; }
  // 与控制台严格统一（用户 2026-11-07 要求"日志天生就应该一样"）：
  // kernel 的 _Tee 把 agent.log 每一行都 emit 成 kind=log 事件，这里原样
  // 渲染——web 看到的输出和控制台逐行一致。
  // ★ decision/result 不再渲染成行：它们的内容 kernel 早已 print
  //   （"计划 …"/"-> 完成…"），_Tee 已作为 log 事件推过一遍——两个 kind
  //   都渲染会同一决策显示两遍（2026-11-07 挑刺实测），操作台只有一遍。
  //   结构化事件留给 /api/stream 统计用，不进日志流。
  //   death 也一样：死亡分界（"第 N 世结束…死因：…"）kernel 已 print，
  //   经 _Tee 进 log 事件；events 流里根本没有 death kind（memory.event
  //   写的是 life_XX.jsonl 不是 events.jsonl），此分支是死代码，删。
  if(e.kind === 'log'){
    pushLine(e.text || '');
  }else if(e.kind === 'panel'){
    pushLine('» ' + (e.text || ''));
  }
};
es.onerror = () => { document.getElementById('beat').textContent = '事件流断开'; };
tick(); setInterval(tick, 2000);
</script></body></html>"""


def _payload(since: str | None, lines: int = 20) -> dict:
    """一次请求要的全部东西。since=tail 表示"只给最近几条"。"""
    text = observe._read_text(observe.AGENT_LOG)
    raw = text.encode("utf-8")
    total = len(raw)
    records = observe.parse_records(text)
    state = observe.read_state()
    alive = observe.kernel_alive()

    if since is None or since == "tail" or since == "":
        picked = records[-max(1, lines):]
    else:
        try:
            off = max(0, min(int(since), total))
        except ValueError:
            off = 0
        chunk = raw[off:].decode("utf-8", errors="replace")
        picked = observe.parse_records(chunk)

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kernel_alive": alive,
        "state": state,
        "ack": observe.read_ack(),
        "stats": observe.summarize(records),
        "anomalies": observe.anomalies(records[-40:], state, alive),
        "records": picked,
        "next": total,          # 下次带这个值就能只取新增
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PlayStarveObserve/1.0"

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: object, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if u.path == "/api/health":
                self._json({"ok": True, "time": time.strftime("%Y-%m-%d %H:%M:%S")})
                return
            if u.path == "/api/agent/status":
                if _controller is None:
                    self._json({"error": "面板未注册控制接口"}, 503)
                    return
                alive, pid = _controller._kernel_alive()
                self._json({
                    "running": bool(alive),
                    "pid": pid,
                    "ai_stopped": bool(getattr(_controller, "ai_stopped", False)),
                })
                return
            if u.path == "/api/state":
                self._json(observe.read_state())
                return
            if u.path == "/api/stats":
                self._json(observe.summarize(observe.parse_records(
                    observe._read_text(observe.AGENT_LOG))))
                return
            if u.path == "/api/ack":
                self._json(observe.read_ack())
                return
            if u.path == "/api/stream":
                since = int(q.get("since", ["0"])[0] or 0)
                evs, nxt = events.tail(since)
                self._json({"events": evs, "next": nxt})
                return
            if u.path == "/api/stream/sse":
                self._sse(q.get("since", ["tail"])[0])
                return
            if u.path == "/api/log":
                since = q.get("since", ["tail"])[0]
                lines = int(q.get("lines", ["20"])[0])
                self._json(_payload(since, lines))
                return
            self._json({"error": "unknown endpoint", "path": u.path}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, 500)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        """远程控制：AI 开始/暂停、游戏启动/关闭。

        Tk 不是线程安全的：这些方法里会碰界面控件，直接在这个 HTTP 线程里调会崩。
        所以用 root.after(0, ...) 把动作调度回 Tk 主线程，这里只负责"受理"，
        真正执行在下一帧。
        """
        u = urlparse(self.path)
        # 端点 -> 面板方法名。都是幂等的：已在跑/已关的方法内部会判断并跳过。
        actions = {
            "/api/agent/start": "start_agent",
            "/api/agent/stop": "stop_agent",
            "/api/game/close": "close_game",
            "/api/game/launch": "launch_game",
        }
        # 带参数的端点：load 要 slot、autoload 要 slot(0=关)。用 query 传。
        try:
            q = parse_qs(u.query)
            if u.path == "/api/game/load":
                if _controller is None:
                    self._json({"error": "面板未注册控制接口"}, 503)
                    return
                slot = int((q.get("slot") or ["1"])[0])
                _controller.root.after(0, lambda: _controller.load_game(slot))
                self._json({"ok": True, "action": "load_game", "slot": slot, "dispatched": True})
                return
            if u.path == "/api/game/autoload":
                if _controller is None:
                    self._json({"error": "面板未注册控制接口"}, 503)
                    return
                slot = int((q.get("slot") or ["0"])[0])
                _controller.root.after(0, lambda: _controller.set_autoload(slot))
                self._json({"ok": True, "action": "set_autoload", "slot": slot, "dispatched": True})
                return
            method = actions.get(u.path)
            if method is not None:
                if _controller is None:
                    self._json({"error": "面板未注册控制接口"}, 503)
                    return
                _controller.root.after(0, getattr(_controller, method))
                self._json({"ok": True, "action": method, "dispatched": True})
                return
            self._json({"error": "unknown endpoint", "path": u.path}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, 500)

    def _sse(self, since) -> None:
        """SSE 推送：一条连接持续吐出事件，客户端不用轮询。

        这就是"流水接口"的用途——面板、录播、弹幕叠层各自订阅即可。
        每 0.5 秒看一次文件，有新内容就推；连接断了也能靠 ?since= 断点续传。
        since="tail" 表示从当前文件末尾开始（只推新事件）——历史已达几千条
        （222KB+），新开页面全量重放既慢又把决策框刷满旧账（用户 2026-11-07
        挑刺）；要看历史走 /api/log 轮询，SSE 只负责"现在开始"。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if since == "tail":
            try:
                offset = events.PATH.stat().st_size
            except OSError:
                offset = 0
        else:
            offset = int(since or 0)
        try:
            while True:
                evs, offset = events.tail(offset)
                for e in evs:
                    payload = json.dumps(e, ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                if not evs:
                    # 心跳：让客户端知道连接还活着
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def log_message(self, fmt: str, *args) -> None:  # 静音访问日志
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="观察接口的 HTTP 版")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"观察服务已启动：http://{args.host}:{args.port}/  （Ctrl+C 停止）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
