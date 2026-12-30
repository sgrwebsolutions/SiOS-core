package main

import (
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
)

type JobState struct {
	mu      sync.Mutex
	Running bool   `json:"running"`
	Stage   string `json:"stage"`
	Percent int    `json:"percent"`
	Message string `json:"message"`
	Done    bool   `json:"done"`
	Notice  string `json:"notice"`
	Error   string `json:"error"`
	SHA256  string `json:"sha256"`
}

func (j *JobState) update(stage string, pct int, msg string) {
	j.mu.Lock()
	defer j.mu.Unlock()
	j.Stage = stage
	j.Percent = pct
	j.Message = msg
}

func (j *JobState) fail(err error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	j.Running = false
	j.Stage = "error"
	j.Error = err.Error()
	j.Message = err.Error()
}

func (j *JobState) succeed(sha string) {
	j.mu.Lock()
	defer j.mu.Unlock()
	j.Running = false
	j.Done = true
	j.Stage = "done"
	j.Percent = 100
	j.SHA256 = sha
	j.Message = "Done! Plug it into any PC and restart."
}

func (j *JobState) snapshot() map[string]any {
	j.mu.Lock()
	defer j.mu.Unlock()
	return map[string]any{
		"running": j.Running,
		"stage":   j.Stage,
		"percent": j.Percent,
		"message": j.Message,
		"done":    j.Done,
		"error":   j.Error,
		"notice":  j.Notice,
		"sha256":  j.SHA256,
	}
}

type startRequest struct {
	Device string `json:"device"`
	Source string `json:"source"` // "github" | "local" | "url"
	Repo   string `json:"repo"`
	Token  string `json:"token"`
	ISO    string `json:"iso"`
	URL    string `json:"url"`
	SHA256 string `json:"sha256"`
}

func openBrowser(url string) {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "darwin":
		cmd = exec.Command("open", url)
	case "windows":
		cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
	default:
		cmd = exec.Command("xdg-open", url)
	}
	_ = cmd.Start()
}

func runWebUI(defaultRepo, defaultISO string, noOpen bool) error {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return err
	}
	addr := "http://" + ln.Addr().String()
	job := &JobState{Stage: "idle", Message: "Plug in a USB stick and choose it below."}

	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		page := strings.ReplaceAll(uiHTML, "__DEFAULT_REPO__", defaultRepo)
		page = strings.ReplaceAll(page, "__DEFAULT_ISO__", defaultISO)
		_, _ = w.Write([]byte(page))
	})

	mux.HandleFunc("/api/drives", func(w http.ResponseWriter, r *http.Request) {
		drives, err := ListUSBDrives()
		w.Header().Set("Content-Type", "application/json")
		if err != nil {
			_ = json.NewEncoder(w).Encode(map[string]any{"drives": []USBDrive{}, "error": err.Error()})
			return
		}
		if drives == nil {
			drives = []USBDrive{}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"drives": drives})
	})

	mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(job.snapshot())
	})

	mux.HandleFunc("/api/start", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "POST required", http.StatusMethodNotAllowed)
			return
		}
		var req startRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		job.mu.Lock()
		if job.Running {
			job.mu.Unlock()
			http.Error(w, "already running", http.StatusConflict)
			return
		}
		job.Running = true
		job.Notice = ""
		job.Done = false
		job.Error = ""
		job.Stage = "starting"
		job.Percent = 2
		job.Message = "Checking USB drive..."
		job.mu.Unlock()

		go func() {
			drives, err := ListUSBDrives()
			if err != nil {
				job.fail(err)
				return
			}
			if err := ValidateTargetDrive(req.Device, drives, false); err != nil {
				job.fail(err)
				return
			}
			isoPath := strings.TrimSpace(req.ISO)
			expectedSHA := strings.ToLower(strings.TrimSpace(req.SHA256))

			beta := betaEnabled("", "")
			betaDownload := beta && (req.Source == "github" || (req.Source == "" && isoPath == "" && req.URL == "") || (req.Source == "url" && req.URL != ""))
			if betaDownload {
				repo := req.Repo
				if repo == "" {
					repo = defaultRepo
				}
				directURL := ""
				if req.Source == "url" {
					directURL = req.URL
				}
				job.update("download", 5, "Downloading the latest official SiOS beta from GitHub...")
				var err error
				isoPath, expectedSHA, err = downloadBetaISO(repo, directURL, expectedSHA, func(done, total int64) {
					pct := 10
					if total > 0 {
						pct += int(float64(done) / float64(total) * 40)
					}
					job.update("download", pct, fmt.Sprintf("Downloading SiOS (%s / %s)...", formatBytes(uint64(done)), formatBytes(uint64(total))))
				})
				if err != nil {
					job.fail(err)
					return
				}
			} else if req.Source == "github" || (req.Source == "" && isoPath == "" && req.URL == "") {
				repo := req.Repo
				if repo == "" {
					repo = defaultRepo
				}
				job.update("download", 5, "Looking up latest SiOS release on GitHub...")
				rel, err := FetchLatestRelease(repo, req.Token)
				if err != nil {
					job.fail(err)
					return
				}
				if rel.SHA256URL != "" && expectedSHA == "" {
					job.update("download", 8, "Fetching SHA-256 checksum...")
					if sha, serr := FetchSHA256FromURL(rel.SHA256URL, req.Token); serr == nil {
						expectedSHA = sha
					}
				}
				cacheDir := filepath.Join(os.TempDir(), "sios-usb-maker")
				isoPath = filepath.Join(cacheDir, rel.ISOName)
				job.update("download", 10, fmt.Sprintf("Downloading %s...", rel.ISOName))
				FetchDetachedSignature(rel.SigURL, req.Token, isoPath)
				gotSHA, err := DownloadFile(rel.ISOURL, req.Token, isoPath, func(done, total int64) {
					pct := 10
					if total > 0 {
						pct = 10 + int(float64(done)/float64(total)*40)
					}
					job.update("download", pct, fmt.Sprintf("Downloading %s (%s / %s)...", rel.ISOName, formatBytes(uint64(done)), formatBytes(uint64(total))))
				})
				if err != nil {
					job.fail(err)
					return
				}
				if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
					job.fail(fmt.Errorf("downloaded ISO checksum mismatch: expected %s, got %s", expectedSHA, gotSHA))
					return
				}
				expectedSHA = gotSHA
			} else if req.Source == "url" && req.URL != "" {
				cacheDir := filepath.Join(os.TempDir(), "sios-usb-maker")
				isoPath = filepath.Join(cacheDir, "sios.iso")
				job.update("download", 10, "Downloading SiOS image...")
				gotSHA, err := DownloadFile(req.URL, req.Token, isoPath, func(done, total int64) {
					pct := 10
					if total > 0 {
						pct = 10 + int(float64(done)/float64(total)*40)
					}
					job.update("download", pct, fmt.Sprintf("Downloading (%s)...", formatBytes(uint64(done))))
				})
				if err != nil {
					job.fail(err)
					return
				}
				if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
					job.fail(fmt.Errorf("downloaded ISO checksum mismatch: expected %s, got %s", expectedSHA, gotSHA))
					return
				}
				expectedSHA = gotSHA
			} else {
				if isoPath == "" {
					job.fail(fmt.Errorf("please choose a local ISO file or GitHub release"))
					return
				}
				job.update("verify", 25, "Checking ISO SHA-256...")
				if expectedSHA == "" {
					if raw, err := os.ReadFile(isoPath + ".sha256"); err == nil {
						if parsed, perr := parseSHA256Text(string(raw)); perr == nil {
							expectedSHA = parsed
						}
					}
				}
				gotSHA, _, err := ComputeFileSHA256(isoPath, func(done, total int64) {
					pct := 25 + int(float64(done)/float64(total)*25)
					job.update("verify", pct, "Verifying ISO SHA-256...")
				})
				if err != nil {
					job.fail(err)
					return
				}
				if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
					job.fail(fmt.Errorf("local ISO checksum mismatch: expected %s, got %s", expectedSHA, gotSHA))
					return
				}
				expectedSHA = gotSHA
			}

			writeSHA := ""
			if beta {
				writeSHA = expectedSHA
			}
			if err := EnforceSignedImageBeforeWrite(isoPath, writeSHA); err != nil {
				job.fail(err)
				return
			}
			if beta {
				job.mu.Lock()
				job.Notice = betaNotice
				job.mu.Unlock()
			}
			job.update("write", 55, "Writing SiOS to USB and verifying (approve the one-time system prompt if asked)...")
			if err := RunElevatedWriteHelper(isoPath, req.Device, expectedSHA, false); err != nil {
				job.fail(err)
				return
			}
			job.succeed(expectedSHA)
		}()

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"started": true})
	})

	fmt.Printf("SiOS USB Maker running at %s (Press Ctrl+C to quit)\n", addr)
	if !noOpen {
		openBrowser(addr)
	}
	return http.Serve(ln, mux)
}

const uiHTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SiOS USB Maker</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --border:#262d38; --text:#eef2f7; --muted:#95a2b3; --accent:#68d5ff; --ok:#4ade80; --err:#f87171; }
  * { box-sizing:border-box; }
  body { margin:0; min-height:100vh; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:radial-gradient(circle at 20% 10%, #162235 0%, var(--bg) 60%); color:var(--text); display:flex; align-items:center; justify-content:center; padding:24px; }
  .card { width:100%; max-width:540px; background:var(--card); border:1px solid var(--border); border-radius:20px; padding:28px; box-shadow:0 24px 60px rgba(0,0,0,0.45); }
  .orb { width:36px; height:36px; border-radius:50%; background:radial-gradient(circle at 35% 35%, #b8f2ff, #38bdf8 55%, #1d4ed8); box-shadow:0 0 28px rgba(104,213,255,0.45); margin-bottom:14px; }
  h1 { margin:0 0 6px; font-size:24px; font-weight:650; }
  p.sub { margin:0 0 22px; color:var(--muted); font-size:14px; line-height:1.45; }
  label { display:block; font-size:13px; color:var(--muted); margin:14px 0 6px; }
  select, input { width:100%; padding:11px 12px; border-radius:10px; border:1px solid var(--border); background:#0f141c; color:var(--text); font-size:14px; }
  .row { display:flex; gap:8px; align-items:center; }
  button.ghost { padding:10px 14px; border-radius:10px; border:1px solid var(--border); background:#111722; color:var(--text); cursor:pointer; }
  button.primary { width:100%; margin-top:20px; padding:14px; border-radius:12px; border:0; background:linear-gradient(135deg, #38bdf8, #3b82f6); color:#07131f; font-size:16px; font-weight:700; cursor:pointer; }
  button.primary:disabled { opacity:0.5; cursor:not-allowed; }
  .bar-wrap { margin-top:18px; height:10px; background:#0f141c; border-radius:999px; overflow:hidden; border:1px solid var(--border); }
  .bar { height:100%; width:0%; background:linear-gradient(90deg, #38bdf8, #4ade80); transition:width 0.25s ease; }
  .status { margin-top:10px; font-size:14px; color:var(--muted); min-height:20px; }
  .status.ok { color:var(--ok); font-weight:600; }
  .status.err { color:var(--err); }
  details { margin-top:14px; font-size:13px; color:var(--muted); }
  summary { cursor:pointer; }
</style>
</head>
<body>
<div class="card">
  <div class="orb"></div>
  <h1>SiOS USB Maker</h1>
  <p class="sub">Only removable USB drives are shown — your computer's hard disk is never listed.</p>

  <label>1. Choose your USB stick</label>
  <div class="row">
    <select id="drive"></select>
    <button class="ghost" type="button" onclick="loadDrives()">Refresh</button>
  </div>

  <label>2. SiOS image source</label>
  <select id="source" onchange="toggleSource()">
    <option value="github">Download latest from GitHub (__DEFAULT_REPO__)</option>
    <option value="local">Use a local .iso file on this PC</option>
  </select>

  <div id="localBox" style="display:none">
    <label>Path to SiOS .iso file</label>
    <input id="iso" value="__DEFAULT_ISO__" placeholder="/path/to/sios-0.1.0-amd64.iso" />
  </div>

  <details>
    <summary>Advanced (private repo token or custom repo)</summary>
    <label>GitHub repo</label>
    <input id="repo" value="__DEFAULT_REPO__" />
    <label>Optional GitHub token (only needed while repo is private)</label>
    <input id="token" type="password" placeholder="ghp_..." />
  </details>

  <button id="go" class="primary" onclick="start()">Make SiOS USB</button>
  <div class="bar-wrap"><div id="bar" class="bar"></div></div>
  <div id="status" class="status">Ready.</div>
  <div id="notice" class="status"></div>
</div>
<script>
async function loadDrives() {
  const sel = document.getElementById('drive');
  const res = await fetch('/api/drives');
  const data = await res.json();
  sel.innerHTML = '';
  if (!data.drives || data.drives.length === 0) {
    const o = document.createElement('option');
    o.value = '';
    o.textContent = 'No USB stick detected — plug one in and click Refresh';
    sel.appendChild(o);
    return;
  }
  for (const d of data.drives) {
    const o = document.createElement('option');
    o.value = d.path;
    o.textContent = d.model + ' (' + d.size_human + ') — ' + d.path;
    sel.appendChild(o);
  }
}
function toggleSource() {
  document.getElementById('localBox').style.display = document.getElementById('source').value === 'local' ? 'block' : 'none';
}
async function start() {
  const device = document.getElementById('drive').value;
  if (!device) { alert('Please plug in and select a USB drive first.'); return; }
  if (!confirm('This will erase all data on ' + device + ' and write SiOS to it. Continue?')) return;
  document.getElementById('go').disabled = true;
  const body = {
    device,
    source: document.getElementById('source').value,
    repo: document.getElementById('repo').value,
    token: document.getElementById('token').value,
    iso: document.getElementById('iso').value
  };
  await fetch('/api/start', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
  poll();
}
async function poll() {
  const res = await fetch('/api/status');
  const s = await res.json();
  document.getElementById('bar').style.width = (s.percent || 0) + '%';
  const el = document.getElementById('status');
  el.textContent = s.message || '';
  document.getElementById('notice').textContent = s.notice || '';
  el.className = 'status' + (s.done ? ' ok' : s.error ? ' err' : '');
  if (s.running) setTimeout(poll, 400);
  else document.getElementById('go').disabled = false;
}
loadDrives();
</script>
</body>
</html>`
