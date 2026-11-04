package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Bridge 负责和游戏里的 mod 交换文件。
//
// 协议和 Python 侧（agent/bridge.py）完全一致，两边可以混用：
//   state.json  游戏 -> 我们，mod 每 0.4~2 秒整file重写
//   cmd.json    我们 -> 游戏，mod 每 0.5 秒轮询
//   ack.json    执行回执
//
// 为什么是文件而不是 socket：单机版引擎的 io 只认游戏目录内的相对路径，
// 而 TheSim:QueryServer 只可靠支持 GET。文件是唯一稳的通道。
type Bridge struct {
	root string

	mu     sync.Mutex
	seq    int
	lastTs int64
	state  map[string]any
}

func NewBridge(root string) *Bridge {
	b := &Bridge{root: root}
	b.seq = b.loadSeq()
	return b
}

func (b *Bridge) StatePath() string { return filepath.Join(b.root, "state.json") }
func (b *Bridge) cmdPath() string   { return filepath.Join(b.root, "cmd.json") }
func (b *Bridge) ackPath() string   { return filepath.Join(b.root, "ack.json") }
func (b *Bridge) seqPath() string   { return filepath.Join(b.root, ".seq") }

func (b *Bridge) loadSeq() int {
	data, err := os.ReadFile(b.seqPath())
	if err != nil {
		return 0
	}
	n, _ := strconv.Atoi(strings.TrimSpace(string(data)))
	return n
}

// nextSeq 每次都要回读文件，而不是只用内存里的值。
//
// 因为同一个 .seq 可能同时被 Python 内核和这个面板写入（AI 在跑的时候
// 人也可能点按钮）。mod 只执行 seq 大于上次的指令，一旦重复，那条指令
// 会被静默丢弃。回读能把这个窗口压到最小。
func (b *Bridge) nextSeq() int {
	if fileSeq := b.loadSeq(); fileSeq > b.seq {
		b.seq = fileSeq
	}
	b.seq++
	_ = os.WriteFile(b.seqPath(), []byte(strconv.Itoa(b.seq)), 0o644)
	return b.seq
}

// State 返回最近一次快照。文件没变就直接给缓存，
// 前端每秒轮询两次，没必要每次都解析 JSON。
func (b *Bridge) State() (map[string]any, int64, error) {
	info, err := os.Stat(b.StatePath())
	if err != nil {
		return nil, 0, fmt.Errorf("读不到 state.json：游戏可能没进世界")
	}
	ts := info.ModTime().UnixMilli()

	b.mu.Lock()
	defer b.mu.Unlock()
	if ts == b.lastTs && b.state != nil {
		return b.state, ts, nil
	}

	raw, err := os.ReadFile(b.StatePath())
	if err != nil {
		return nil, 0, err
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		return nil, 0, fmt.Errorf("state.json 解析失败：%w", err)
	}

	b.state = data
	b.lastTs = ts
	return data, ts, nil
}

// Send 下发一条指令，返回序号。不等待回执——等待是调用方的事，
// 面板里点按钮不该卡住 UI。
func (b *Bridge) Send(cmd string, fields map[string]string) (int, error) {
	seq := b.nextSeq()

	var sb strings.Builder
	fmt.Fprintf(&sb, "seq=%d\ncmd=%s\n", seq, cmd)
	for k, v := range fields {
		fmt.Fprintf(&sb, "%s=%s\n", k, v)
	}

	// 原子写：先写临时文件再改名。
	// mod 每 0.5 秒读一次，读到写了一半的 JSON 会解析失败。
	tmp := b.cmdPath() + ".tmp"
	if err := os.WriteFile(tmp, []byte(sb.String()), 0o644); err != nil {
		return seq, err
	}
	if err := os.Rename(tmp, b.cmdPath()); err != nil {
		return seq, err
	}
	return seq, nil
}

// Ack 读回执。返回 (seq, result, detail)。
func (b *Bridge) Ack() (int, string, string) {
	raw, err := os.ReadFile(b.ackPath())
	if err != nil {
		return 0, "", ""
	}
	var seq int
	var result, detail string
	for _, line := range strings.Split(string(raw), "\n") {
		k, v, ok := strings.Cut(strings.TrimSpace(line), "=")
		if !ok {
			continue
		}
		switch k {
		case "seq":
			seq, _ = strconv.Atoi(v)
		case "result":
			result = v
		case "detail":
			detail = v
		}
	}
	return seq, result, detail
}

// StateAge 返回状态文件距今多久。前端用它判断"游戏是不是卡住了"，
// 这个数字比任何日志都直观。
func (b *Bridge) StateAge() float64 {
	info, err := os.Stat(b.StatePath())
	if err != nil {
		return -1
	}
	return time.Since(info.ModTime()).Seconds()
}

var errNoState = errors.New("no state")
