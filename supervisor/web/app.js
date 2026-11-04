/* 面板逻辑：轮询三个接口，渲染两块内容（状态 / 日志）。
   没有任何构建步骤，改完刷新浏览器即可 —— 这是选网页而不是 Tkinter 的直接好处。 */

const $ = (s) => document.querySelector(s);

const PHASE = { day: "白天", dusk: "黄昏", night: "黑夜" };
const SEASON = { autumn: "秋", winter: "冬", spring: "春", summer: "夏" };

const PLAN_RE = /计划\s+(\w+)\((.*?)\)\s*(?:——\s*(.*))?$/;
const SAY_RE = /「(.+?)」/;
const ACK_RE = /->\s*(完成|未完成)：(.*)/;

let logOffset = 0;
let autoScroll = true;
let lastAckSeq = 0;
let agentRunning = false;

async function api(path, opt = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opt,
  });
  let j;
  try {
    j = await r.json();
  } catch {
    throw new Error(`HTTP ${r.status}：响应不是 JSON`);
  }
  if (!j.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j.data;
}

/* ------------------------------------------------------------------ 渲染 */

function renderHeader(status, state) {
  const age = status.state_age;
  const connected = age >= 0 && age < 6;
  $("#conn").className = "dot " + (connected ? "on" : "off");

  if (state) {
    const w = state.world || {};
    const season = SEASON[w.season] || "";
    $("#when").textContent = `第 ${w.day} 天 · ${PHASE[w.phase] || w.phase} ${season}`;
  } else {
    $("#when").textContent = connected ? "读取中" : "未连接";
  }

  const a = status.agent || {};
  agentRunning = !!a.running;
  const badge = $("#agentState");
  if (a.running) {
    badge.textContent = `AI 运行中 · ${a.uptime}s`;
    badge.className = "badge run";
  } else if (a.last_exit) {
    badge.textContent = "AI 已停止";
    badge.className = "badge";
  } else {
    badge.textContent = "AI 空闲";
    badge.className = "badge";
  }
}

function renderVitals(state, status) {
  if (!state) {
    $("#bars").textContent = "—";
    $("#where").textContent = status.game_running
      ? "游戏在跑，但还没进世界"
      : "游戏没开，点「启动游戏」";
    return;
  }
  const p = state.player || {};
  const n = (v) => (v == null ? 0 : Math.round(v));
  $("#bars").textContent =
    `血 ${n(p.health)}/${n(p.health_max)}   ` +
    `饿 ${n(p.hunger)}/${n(p.hunger_max)}   ` +
    `智 ${n(p.sanity)}/${n(p.sanity_max)}`;

  const counts = p.counts || {};
  const bag = Object.entries(counts).slice(0, 4).map(([k, v]) => `${k}×${v}`).join(" ");
  const parts = [
    `(${n(p.x)}, ${n(p.z)})`,
    `包 ${(p.inventory || []).length}/15`,
  ];
  if (p.equipped) {
    let hand = p.equipped;
    if (p.hand_fuel != null) hand += ` ${Math.round(p.hand_fuel * 100)}%`;
    parts.push(`手持 ${hand}`);
  }
  if (bag) parts.push(bag);
  $("#where").textContent = parts.join("   ");
}

function renderPlan(line) {
  const m = line.match(PLAN_RE);
  if (m) {
    $("#plan").textContent = `${m[1]}(${m[2]})`;
    $("#why").textContent = m[3] || "";
    return true;
  }
  const s = line.match(SAY_RE);
  if (s) {
    $("#say").textContent = `「${s[1]}」`;
    return true;
  }
  const a = line.match(ACK_RE);
  if (a) {
    const good = a[1] === "完成";
    $("#why").textContent = `${good ? "✓" : "✗"} ${a[2].slice(0, 40)}`;
    return true;
  }
  return false;
}

/* ------------------------------------------------------------------ 日志 */

function classify(line) {
  if (PLAN_RE.test(line)) return "l-plan";
  if (SAY_RE.test(line)) return "l-say";
  if (/->\s*完成/.test(line)) return "l-ok";
  if (/->\s*未完成|!!|失败/.test(line)) return "l-err";
  return "";
}

function appendLog(text) {
  const box = $("#log");
  const lines = text.split("\n");
  const frag = document.createDocumentFragment();
  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");
    if (!line) continue;
    const div = document.createElement("div");
    const cls = classify(line);
    if (cls) div.className = cls;
    div.textContent = line;
    frag.appendChild(div);
    renderPlan(line);
  }
  box.appendChild(frag);

  // 只留最近 800 行，挂一整天也不吃内存
  while (box.childElementCount > 800) box.removeChild(box.firstChild);
  if (autoScroll) box.scrollTop = box.scrollHeight;
}

async function pollLog() {
  try {
    const d = await api(`/api/log?offset=${logOffset}`);
    logOffset = d.offset;
    if (d.text) appendLog(d.text);
  } catch {
    /* 日志接口挂了不该影响别的 */
  }
}

/* ------------------------------------------------------------------ 轮询 */

async function tick() {
  let status = null;
  try {
    status = await api("/api/status");
  } catch (e) {
    $("#conn").className = "dot off";
    $("#when").textContent = "壳没响应";
    return;
  }

  let state = null;
  try {
    state = await api("/api/state");
  } catch {
    state = null; // 游戏没进世界，state.json 读不到是正常的
  }

  renderHeader(status, state);
  renderVitals(state, status);
}

/* ------------------------------------------------------------------ 动作 */

const ACTIONS = [
  ["探索", "explore", { legs: "3" }],
  ["草", "gather", { kind: "cutgrass", radius: "22" }],
  ["树枝", "gather", { kind: "twigs", radius: "22" }],
  ["砍树", "chop", { radius: "18" }],
  ["捡东西", "pickup", { kind: "any", radius: "12" }],
  ["生火", "craft", { name: "campfire" }],
  ["火把", "craft", { name: "torch" }],
  ["吃", "eat", { kind: "any" }],
  ["停下", "stop", {}],
];

function buildActions() {
  const box = $("#actions");
  for (const [label, cmd, fields] of ACTIONS) {
    const b = document.createElement("button");
    b.textContent = label;
    b.onclick = () => send(cmd, fields);
    box.appendChild(b);
  }
}

async function send(cmd, fields = {}) {
  try {
    await api("/api/cmd", {
      method: "POST",
      body: JSON.stringify({ cmd, fields }),
    });
    appendLog(`→ ${cmd} ${Object.entries(fields).map(([k, v]) => `${k}=${v}`).join(" ")}`);
  } catch (e) {
    appendLog(`!! 发送失败：${e.message}`);
  }
}

async function post(path, body) {
  return api(path, {
    method: "POST",
    body: body ? JSON.stringify(body) : undefined,
  });
}

/* ------------------------------------------------------------------ 绑定 */

$("#btnStart").onclick = async () => {
  try {
    const d = await post("/api/agent/start");
    appendLog(`AI 已接管（pid ${d.pid}）`);
    logOffset = 0; // 内核会清空日志，这里同步重置读取位置
  } catch (e) {
    appendLog(`!! 启动失败：${e.message}`);
  }
};

$("#btnStop").onclick = async () => {
  try {
    await post("/api/agent/stop");
    appendLog("AI 已停止");
  } catch (e) {
    appendLog(`!! 停止失败：${e.message}`);
  }
};

$("#btnGame").onclick = async () => {
  try {
    await post("/api/game/launch");
    appendLog("已请求 Steam 启动，30~90 秒（Steam 要先查着色器清单）");
  } catch (e) {
    appendLog(`!! ${e.message}`);
  }
};

$("#btnSample").onclick = () => send("sample", { v: "0.5" });

$("#btnSend").onclick = () => {
  const text = $("#cmd").value.trim();
  if (!text) return;
  const [cmd, ...rest] = text.split(/\s+/);
  const fields = {};
  for (const item of rest) {
    const i = item.indexOf("=");
    if (i > 0) fields[item.slice(0, i)] = item.slice(i + 1);
  }
  $("#cmd").value = "";
  send(cmd, fields);
};

$("#cmd").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("#btnSend").click();
});

$("#btnClear").onclick = () => {
  $("#log").innerHTML = "";
};

$("#btnAuto").onclick = () => {
  autoScroll = !autoScroll;
  $("#btnAuto").classList.toggle("on", autoScroll);
  if (autoScroll) {
    const box = $("#log");
    box.scrollTop = box.scrollHeight;
  }
};

// 用户往上翻的时候暂停自动滚动，否则看历史会被一直拽回底部
$("#log").addEventListener("scroll", (e) => {
  const box = e.target;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
  if (!atBottom && autoScroll) {
    autoScroll = false;
    $("#btnAuto").classList.remove("on");
  }
});

/* ------------------------------------------------------------------ 启动 */

buildActions();
tick();
setInterval(tick, 1000);
pollLog();
setInterval(pollLog, 700);
