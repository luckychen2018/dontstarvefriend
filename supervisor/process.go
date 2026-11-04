package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

const gameAppID = "219740" // Don't Starve 单机版

// Supervisor 管三样东西：AI 内核、游戏进程、日志。
//
// 这是整个外置壳存在的理由。Python 那边写得再好，
// 一旦进程被外部杀掉（今天发生了四次），没有东西把它拉起来，
// 直播就定格了。进程管理必须是独立于 AI 之外的一层。
type Supervisor struct {
	root    string
	python  string
	logPath string
	bridge  *Bridge

	mu        sync.Mutex
	agent     *exec.Cmd
	startedAt time.Time
	stopping  bool
	autoRestart bool
	restarts  int
	lastExit  string
}

func NewSupervisor(root, python string, bridge *Bridge) *Supervisor {
	return &Supervisor{
		root:        root,
		python:      python,
		logPath:     filepath.Join(root, "logs", "agent.log"),
		bridge:      bridge,
		autoRestart: true,
	}
}

// ---------------------------------------------------------------- AI 内核

type AgentStatus struct {
	Running   bool   `json:"running"`
	PID       int    `json:"pid"`
	Uptime    int    `json:"uptime"`
	Restarts  int    `json:"restarts"`
	LastExit  string `json:"last_exit"`
	Python    string `json:"python"`
}

func (s *Supervisor) AgentStatus() AgentStatus {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := AgentStatus{Restarts: s.restarts, LastExit: s.lastExit, Python: s.python}
	if s.agent != nil && s.agent.Process != nil {
		st.Running = true
		st.PID = s.agent.Process.Pid
		st.Uptime = int(time.Since(s.startedAt).Seconds())
	}
	return st
}

func (s *Supervisor) StartAgent() (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()

	if s.agent != nil && s.agent.Process != nil {
		return s.agent.Process.Pid, fmt.Errorf("AI 已经在跑（pid %d）", s.agent.Process.Pid)
	}
	if err := os.MkdirAll(filepath.Dir(s.logPath), 0o755); err != nil {
		return 0, err
	}

	// 每次开新会话都清空日志。混着上一次的输出去看"现在在干什么"很误导。
	_ = os.WriteFile(s.logPath, nil, 0o644)
	out, err := os.OpenFile(s.logPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return 0, err
	}

	cmd := exec.Command(s.python, filepath.Join(s.root, "agent", "kernel.py"), "--agent", "llm")
	cmd.Dir = s.root
	cmd.Stdout = out
	cmd.Stderr = out
	// 编码必须从环境变量压死：Windows 默认 GBK，写进日志再由网页按 UTF-8 读
	// 会整屏乱码。kernel 自己也会 reconfigure，这里是第二道保险。
	cmd.Env = append(os.Environ(), "PYTHONIOENCODING=utf-8", "PYTHONUTF8=1")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}

	if err := cmd.Start(); err != nil {
		out.Close()
		return 0, err
	}
	s.agent = cmd
	s.startedAt = time.Now()
	s.stopping = false
	s.lastExit = ""

	go s.watch(cmd, out)
	return cmd.Process.Pid, nil
}

func (s *Supervisor) watch(cmd *exec.Cmd, out *os.File) {
	err := cmd.Wait()
	_ = out.Close()

	s.mu.Lock()
	exitMsg := "正常退出"
	if err != nil {
		exitMsg = err.Error()
	}
	if cmd.ProcessState != nil {
		exitMsg = fmt.Sprintf("%s（code %d）", exitMsg, cmd.ProcessState.ExitCode())
	}
	s.lastExit = exitMsg
	s.agent = nil

	wantRestart := s.autoRestart && !s.stopping && s.restarts < 5
	if wantRestart {
		s.restarts++
	}
	s.mu.Unlock()

	if !wantRestart {
		return
	}
	// 退避一下再拉起来。立刻重启会在配置错误时打出一屏崩溃日志，
	// 而这个循环本身比崩溃更难排查。
	time.Sleep(3 * time.Second)

	s.mu.Lock()
	stillWant := s.autoRestart && !s.stopping
	s.mu.Unlock()
	if !stillWant {
		return
	}

	s.mu.Lock()
	s.agent = nil
	s.mu.Unlock()
	_, _ = s.StartAgent()
}

func (s *Supervisor) StopAgent() error {
	s.mu.Lock()
	cmd := s.agent
	s.stopping = true
	s.autoRestart = false // 手动停了就别再自动拉起来
	s.mu.Unlock()

	if cmd == nil || cmd.Process == nil {
		return nil
	}
	if err := cmd.Process.Kill(); err != nil {
		return err
	}
	return nil
}

// SetAutoRestart 允许前端恢复自动重启。
func (s *Supervisor) SetAutoRestart(on bool) {
	s.mu.Lock()
	s.autoRestart = on
	if on {
		s.restarts = 0
	}
	s.mu.Unlock()
}

// ---------------------------------------------------------------- 日志

// ReadLog 从 offset 读增量。只读新增部分，前端拿 offset 续读，
// 刷新时不会重复刷屏，也不会每次把几 MB 日志重传一遍。
func (s *Supervisor) ReadLog(offset int64) (string, int64) {
	info, err := os.Stat(s.logPath)
	if err != nil {
		return "", 0
	}
	size := info.Size()
	if offset > size { // 文件被重写过
		offset = 0
	}
	if offset == size {
		return "", size
	}
	const maxChunk = 64 << 10
	if size-offset > maxChunk {
		offset = size - maxChunk
	}
	f, err := os.Open(s.logPath)
	if err != nil {
		return "", offset
	}
	defer f.Close()
	if _, err := f.Seek(offset, 0); err != nil {
		return "", offset
	}
	buf := make([]byte, size-offset)
	n, _ := f.Read(buf)
	return string(buf[:n]), size
}

// ---------------------------------------------------------------- 游戏

func (s *Supervisor) GameRunning() bool {
	cmd := exec.Command("tasklist", "/FI", "IMAGENAME eq dontstarve_steam.exe", "/NH")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.Output()
	if err != nil {
		return false
	}
	return strings.Contains(strings.ToLower(string(out)), "dontstarve")
}

func (s *Supervisor) LaunchGame() error {
	if s.GameRunning() {
		return fmt.Errorf("游戏已经在运行")
	}
	// 走 Steam 协议而不是直接跑 exe：直接跑会绕过 Steam 的成就/云存档，
	// 而且实测有时会因为缺少 Steam 初始化直接退出。
	cmd := exec.Command("cmd", "/c", "start", "", "steam://rungameid/"+gameAppID)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd.Start()
}
