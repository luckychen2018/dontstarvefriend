// AI 饥荒 · 外置壳
//
// 为什么要有这一层：决策逻辑留在 Python（改起来快），
// 但"把进程管住、把界面搬到浏览器、将来接弹幕"这些事 Python 做起来别扭。
// Go 负责壳，Python 负责脑子，两边通过同一套文件协议通信。
//
// 用法:
//   go run .                       # 默认 127.0.0.1:8080
//   go build -o ai-shell.exe .     # 单文件，双击即用
package main

import (
	"embed"
	"encoding/json"
	"flag"
	"io/fs"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

//go:embed web
var webFS embed.FS

type Server struct {
	root string
	sup  *Supervisor
	br   *Bridge
}

// resolveRoot 找项目根目录。
//
// 不能只靠当前工作目录：从资源管理器双击 exe 时，CWD 往往是 System32。
// 所以先看 flag，再往上找"有 agent/kernel.py"的那一级。
func resolveRoot(explicit string) string {
	if explicit != "" {
		return explicit
	}
	candidates := []string{}
	if wd, err := os.Getwd(); err == nil {
		candidates = append(candidates, wd)
	}
	if exe, err := os.Executable(); err == nil {
		candidates = append(candidates, filepath.Dir(exe), filepath.Dir(filepath.Dir(exe)))
	}
	for _, c := range candidates {
		dir := c
		for i := 0; i < 4; i++ {
			if _, err := os.Stat(filepath.Join(dir, "agent", "kernel.py")); err == nil {
				return dir
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	wd, _ := os.Getwd()
	return wd
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func ok(w http.ResponseWriter, data any) {
	writeJSON(w, 200, map[string]any{"ok": true, "data": data})
}

func fail(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]any{"ok": false, "error": msg})
}

func main() {
	addr := flag.String("addr", "127.0.0.1:8080", "监听地址")
	root := flag.String("root", "", "项目根目录（默认自动推断）")
	python := flag.String("python", defaultPython(), "Python 解释器路径")
	moddir := flag.String("moddir", defaultModDir(), "mod 交换目录（必须是游戏目录内的相对路径根）")
	flag.Parse()

	projectRoot := resolveRoot(*root)
	if _, err := os.Stat(filepath.Join(projectRoot, "agent", "kernel.py")); err != nil {
		log.Printf("警告：%s 下没找到 agent/kernel.py，启动 AI 会失败", projectRoot)
	}

	br := NewBridge(*moddir)
	s := &Server{
		root: projectRoot,
		sup:  NewSupervisor(projectRoot, *python, br),
		br:   br,
	}

	mux := http.NewServeMux()

	// ---- 状态 ----
	mux.HandleFunc("GET /api/status", func(w http.ResponseWriter, r *http.Request) {
		ok(w, map[string]any{
			"game_running": s.sup.GameRunning(),
			"state_age":    s.br.StateAge(),
			"agent":        s.sup.AgentStatus(),
			"root":         s.root,
			"mod_dir":      *moddir,
		})
	})

	mux.HandleFunc("GET /api/state", func(w http.ResponseWriter, r *http.Request) {
		st, _, err := s.br.State()
		if err != nil {
			fail(w, 503, err.Error())
			return
		}
		ok(w, st)
	})

	mux.HandleFunc("GET /api/ack", func(w http.ResponseWriter, r *http.Request) {
		seq, result, detail := s.br.Ack()
		ok(w, map[string]any{"seq": seq, "result": result, "detail": detail})
	})

	// ---- 日志 ----
	mux.HandleFunc("GET /api/log", func(w http.ResponseWriter, r *http.Request) {
		offset, _ := strconv.ParseInt(r.URL.Query().Get("offset"), 10, 64)
		text, next := s.sup.ReadLog(offset)
		ok(w, map[string]any{"text": text, "offset": next})
	})

	// ---- AI ----
	mux.HandleFunc("POST /api/agent/start", func(w http.ResponseWriter, r *http.Request) {
		if age := s.br.StateAge(); age < 0 || age > 30 {
			fail(w, 409, "还没读到游戏状态：先在游戏里进世界，再启动 AI")
			return
		}
		pid, err := s.sup.StartAgent()
		if err != nil {
			fail(w, 500, err.Error())
			return
		}
		ok(w, map[string]any{"pid": pid})
	})

	mux.HandleFunc("POST /api/agent/stop", func(w http.ResponseWriter, r *http.Request) {
		if err := s.sup.StopAgent(); err != nil {
			fail(w, 500, err.Error())
			return
		}
		ok(w, map[string]any{"stopped": true})
	})

	mux.HandleFunc("POST /api/agent/autorestart", func(w http.ResponseWriter, r *http.Request) {
		var body struct{ On bool `json:"on"` }
		_ = json.NewDecoder(r.Body).Decode(&body)
		s.sup.SetAutoRestart(body.On)
		ok(w, map[string]any{"auto_restart": body.On})
	})

	// ---- 游戏 ----
	mux.HandleFunc("POST /api/game/launch", func(w http.ResponseWriter, r *http.Request) {
		if err := s.sup.LaunchGame(); err != nil {
			fail(w, 500, err.Error())
			return
		}
		ok(w, map[string]any{"launched": true})
	})

	// ---- 手动指令 ----
	mux.HandleFunc("POST /api/cmd", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Cmd    string            `json:"cmd"`
			Fields map[string]string `json:"fields"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Cmd == "" {
			fail(w, 400, "需要 {\"cmd\":\"gather\",\"fields\":{...}}")
			return
		}
		if body.Fields == nil {
			body.Fields = map[string]string{}
		}
		seq, err := s.br.Send(body.Cmd, body.Fields)
		if err != nil {
			fail(w, 500, err.Error())
			return
		}
		ok(w, map[string]any{"seq": seq})
	})

	// ---- 静态页面 ----
	static, err := fs.Sub(webFS, "web")
	if err != nil {
		log.Fatal(err)
	}
	mux.Handle("GET /", http.FileServer(http.FS(static)))

	srv := &http.Server{
		Addr:              *addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	log.Printf("AI 饥荒壳已启动  http://%s", *addr)
	log.Printf("  项目根  %s", projectRoot)
	log.Printf("  交换目录 %s", *moddir)
	log.Printf("  Python  %s", *python)
	if err := srv.ListenAndServe(); err != nil {
		log.Fatalf("HTTP 服务退出：%v", err)
	}
}

func defaultPython() string {
	// 优先用带 tkinter 的 3.11；哪怕内核不需要 GUI，
	// 保持和旧面板一致能少一类"这边能跑那边不能跑"的问题。
	candidates := []string{
		`C:\Users\ch\AppData\Local\Programs\Python\Python311\python.exe`,
		"python",
	}
	for _, c := range candidates {
		if strings.Contains(c, `\`) {
			if _, err := os.Stat(c); err == nil {
				return c
			}
			continue
		}
		return c
	}
	return "python"
}

func defaultModDir() string {
	return `C:\Program Files (x86)\Steam\steamapps\common\dont_starve\mods\aiprobe`
}
