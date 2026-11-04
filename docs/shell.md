# 外置壳：Go 管进程，Python 管决策

## 一、为什么分成两部分

决策逻辑留在 Python，理由是迭代速度——策略层是靠"改一行、立刻跑"调出来的，
换成编译型语言会把那个循环变成"改一行、等编译、再跑"。

但有三件事 Python 做起来别扭，正好是 Go 的长处：

| 职责 | 归宿 | 原因 |
|---|---|---|
| 进程管理（游戏/AI 内核/崩溃自愈） | Go | 需要独立于被管理对象存在，Python 写起来像在拽自己头发 |
| HTTP 服务、静态资源、将来的弹幕接入 | Go | 并发模型和单二进制分发 |
| 决策、技能、LLM、知识库 | Python | 改一改就能跑，不需要编译 |
| mod（游戏内） | Lua | 唯一能跑在引擎里的语言 |

分界线是：**壳可以死，脑子不能丢逻辑；脑子可以崩，壳要能把它拉起来。**

## 二、目录

```
supervisor/           Go 外壳
  main.go             入口、路由、静态托管（web 用 embed 打进二进制）
  bridge.go           文件桥接：读写 state.json / cmd.json / ack.json
  process.go          AI 内核与游戏进程的生命周期
  web/                面板（原生 HTML/JS，无构建步骤）
    index.html
    app.js
    style.css
agent/                Python 决策内核（不变）
probe/modmain.lua     游戏内探针（不变）
```

## 三、跑起来

```bash
# 开发
cd supervisor && go run .

# 产出单文件
cd supervisor && go build -o ../ai-shell.exe .
```

双击 `start-shell.bat`：先查 8080 是否已在监听，没起就拉起 `ai-shell.exe`，
然后用默认浏览器打开面板。

## 四、HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/status` | 游戏是否在跑、状态文件延迟、AI 内核状态 |
| GET | `/api/state` | 游戏状态快照（原样透传 state.json） |
| GET | `/api/log?offset=N` | 增量日志，返回新 offset |
| GET | `/api/ack` | 最近一条执行回执 |
| POST | `/api/agent/start` | 启动 Python 内核 |
| POST | `/api/agent/stop` | 停止 |
| POST | `/api/agent/autorestart` | `{"on":true}` 开关自动重启 |
| POST | `/api/game/launch` | 走 Steam 协议启动游戏 |
| POST | `/api/cmd` | `{"cmd":"gather","fields":{"kind":"berries"}}` |

所有响应统一 `{"ok":true,"data":...}` 或 `{"ok":false,"error":"..."}`。

## 五、几个刻意的决定

**seq 每次回读文件。** 同一个 `.seq` 可能同时被 Python 内核（AI 在跑）和面板
（人点按钮）写入。mod 只执行 seq 更大的指令，重复的那条会被静默丢弃。
所以 `nextSeq()` 每次都重新读文件再 +1，把冲突窗口压到最小。

**cmd.json 用临时文件 + rename。** mod 每 0.5 秒读一次，读到写了一半的内容
会解析失败，那一条指令就丢了。

**启动 AI 前先查状态文件有多新。** `state_age > 30` 直接拒绝。
否则会出现"AI 启动了、连不上、你在网页上看着它一动不动"的情况。
这个门槛现在由一个数字统一把关，比在界面文案里解释更可靠。

**自动重启带退避和上限。** 内核异常退出后 3 秒重拉，连续 5 次失败就停手。
配置写错时立刻重启会打出一屏一样的崩溃日志，比崩溃本身更难排查。

**编码在三个地方压死 UTF-8。** Go 侧给子进程设 `PYTHONIOENCODING`，
Python 侧 `sys.stdout.reconfigure`，网页按 UTF-8 读。
Windows 默认 GBK 的坑今天已经踩过一次，值得三道保险。

## 六、已知限制

- **网页做不到系统级置顶。** 想要"永远压在游戏上面"的体验，
  用浏览器的小窗模式：`chrome --app=http://127.0.0.1:8080 --window-size=420,820`，
  它会变成一个没有地址栏的独立窗口，可以自己摆到游戏旁边。
- **半透明只在页面内部有效**（CSS 背景），窗口本身的透明度由浏览器决定。
- 旧的 Tkinter 面板（`tools/console.py` + `start-console.bat`）保留可用，
  两条路互不干扰——它和网页读的是同一批文件。
