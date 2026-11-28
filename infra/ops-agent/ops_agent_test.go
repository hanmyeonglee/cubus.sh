package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func encodeStdCopyFrame(stream byte, payload string) []byte {
	out := make([]byte, 8+len(payload))
	out[0] = stream
	binary.BigEndian.PutUint32(out[4:8], uint32(len(payload)))
	copy(out[8:], payload)
	return out
}

func TestConfigValidation(t *testing.T) {
	getenv := func(m map[string]string) func(string) string {
		return func(k string) string { return m[k] }
	}
	if _, err := loadConfig(getenv(map[string]string{"ADMIN_BIND_CIDR": "0.0.0.0/0"})); err == nil {
		t.Fatal("expected error for /0 ADMIN_BIND_CIDR")
	}
	if _, err := loadConfig(getenv(map[string]string{
		"ADMIN_BIND_CIDR":    "172.31.0.0/24",
		"DEV_LOOPBACK_TOKEN": "dev-secret",
	})); err == nil {
		t.Fatal("expected error when DEV_LOOPBACK_TOKEN combined with ADMIN_BIND_CIDR")
	}
	cfg, err := loadConfig(getenv(map[string]string{"ADMIN_BIND_CIDR": "172.31.0.0/24"}))
	if err != nil || cfg.AdminPort != 9091 || cfg.AllowedService != "admin" {
		t.Fatalf("unexpected valid config: %+v err=%v", cfg, err)
	}
}

func TestHostMetricParsersAndRing(t *testing.T) {
	s1, err := parseProcStatLine("cpu  100 0 50 850 0 0 0 0 0 0")
	if err != nil {
		t.Fatal(err)
	}
	s2, err := parseProcStatLine("cpu  200 0 100 1200 0 0 0 0 0 0")
	if err != nil {
		t.Fatal(err)
	}
	// total delta = 500, idle delta = 350 -> 30% busy
	if got := round1(computeCPUDeltaPct(s1, s2)); got != 30.0 {
		t.Fatalf("expected 30.0%% CPU, got %.1f%%", got)
	}

	mem := parseMemInfo("MemTotal:       16000000 kB\nMemAvailable:    4000000 kB\nSwapTotal:       2000000 kB\nSwapFree:        1500000 kB\n")
	if mem.UsagePct != 75.0 || mem.SwapUsedBytes != 500000*1024 {
		t.Fatalf("unexpected meminfo parse: %+v", mem)
	}

	// NVIDIA CSV tolerating [N/A] / [Not Supported]
	devs := parseNVIDIASMICSV("0, NVIDIA GeForce RTX 4090, GPU-123, 42, 18, 4096, 24564, 58, [N/A], [Not Supported], 570.86\n")
	if len(devs) != 1 || devs[0].Name != "NVIDIA GeForce RTX 4090" || *devs[0].UtilPct != 42 || devs[0].PowerDrawW != nil || devs[0].PowerLimitW != nil {
		t.Fatalf("unexpected nvidia-smi parse: %+v", devs)
	}

	// Ring buffer wrap-around preserves chronological order.
	ring := NewMetricRing(3)
	for i := 1; i <= 5; i++ {
		ring.Record(SystemSnapshot{CPU: CPUStats{UsagePct: float64(i * 10)}}, MetricPoint{CPUPct: float64(i * 10)})
	}
	snap, ok := ring.Snapshot()
	if !ok || len(snap.History) != 3 || snap.History[0].CPUPct != 30 || snap.History[2].CPUPct != 50 {
		t.Fatalf("unexpected ring snapshot: ok=%v history=%+v", ok, snap.History)
	}
}

func TestLogDemuxSanitizeRedactAndSearch(t *testing.T) {
	// 1. Multiplexed stdcopy framing (stdout + stderr)
	var frames bytes.Buffer
	frames.Write(encodeStdCopyFrame(1, "2026-11-22T12:00:01Z {\"host\":\"artifact.cubus.sh\",\"status\":502,\"request\":\"GET /mcp HTTP/2\",\"request_time\":0.123,\"cf_connecting_ip\":\"203.0.113.5\",\"user_agent\":\"sqlmap/1.8\",\"referer\":\"https://probe.example/\"}\n"))
	frames.Write(encodeStdCopyFrame(2, "2026-11-22T12:00:02Z \x1b[31mERROR\x1b[0m connect postgres://svc_art:supersecret@postgres:5432/svc_art Authorization: Bearer tok_abc123\n"))

	var lines []LogEntry
	_, err := ReadDockerLogStream(&frames, false, maxLogScanBytes, func(stream, line string) bool {
		lines = append(lines, ParseDockerLogLine("nginx-proxy", stream, line))
		return true
	})
	if err != nil || len(lines) != 2 {
		t.Fatalf("expected 2 demuxed lines, got %d err=%v", len(lines), err)
	}
	if lines[0].Structured == nil || lines[0].Structured.Status != 502 || lines[0].Level != "error" || lines[0].Structured.UserAgent != "sqlmap/1.8" || lines[0].Structured.Referer != "https://probe.example/" {
		t.Fatalf("expected parsed nginx 502 log with ua/referer, got %+v", lines[0])
	}
	if strings.Contains(lines[1].Message, "supersecret") || strings.Contains(lines[1].Message, "tok_abc123") || strings.Contains(lines[1].Message, "\x1b") {
		t.Fatalf("secrets or ANSI codes leaked: %q", lines[1].Message)
	}

	// 2. Overlong TTY line (> 64 KiB) must not fail with bufio.ErrTooLong.
	hugeLine := strings.Repeat("x", 80<<10) + "\nshort\n"
	var ttyLines []string
	_, err = ReadDockerLogStream(strings.NewReader(hugeLine), true, maxLogScanBytes, func(_, line string) bool {
		ttyLines = append(ttyLines, line)
		return true
	})
	if err != nil || len(ttyLines) != 2 || len(ttyLines[0]) != maxLogLineBytes || ttyLines[1] != "short" {
		t.Fatalf("unexpected overlong TTY handling: len=%d first=%d err=%v", len(ttyLines), len(ttyLines[0]), err)
	}

	// 3. Overlong non-TTY stdcopy line split across two frames must discard tail until '\n' (no fake extra entry).
	var splitFrames bytes.Buffer
	splitFrames.Write(encodeStdCopyFrame(1, strings.Repeat("a", maxLogLineBytes+100)))
	splitFrames.Write(encodeStdCopyFrame(1, "tail-to-discard\n2026-11-22T12:00:05Z next line\n"))
	var nonTTY []string
	_, err = ReadDockerLogStream(&splitFrames, false, maxLogScanBytes, func(_, line string) bool {
		nonTTY = append(nonTTY, line)
		return true
	})
	if err != nil || len(nonTTY) != 2 || len(nonTTY[0]) != maxLogLineBytes || nonTTY[1] != "2026-11-22T12:00:05Z next line" {
		t.Fatalf("unexpected split non-TTY overlong line handling: len=%d lines=%q err=%v", len(nonTTY), nonTTY, err)
	}

	// 4. JSON log with Bearer token + JSON-escaped ANSI/secret stays valid JSON and gets re-sanitized after unmarshal.
	jsonLine := `2026-11-22T12:00:03Z {"level":"ERROR","msg":"Authorization: Bearer secretTok99 \u001b[31mboom password=mysecret"}`
	parsed := ParseDockerLogLine("artifact", "stdout", jsonLine)
	if parsed.Level != "error" ||
		strings.Contains(parsed.Message, "secretTok99") ||
		strings.Contains(parsed.Message, "mysecret") ||
		strings.Contains(parsed.Message, "\x1b") ||
		!strings.Contains(parsed.Message, "[REDACTED]") {
		t.Fatalf("JSON redaction/re-sanitization failed: %+v", parsed)
	}

	// 5. Escaped quotes inside attacker-controlled password=... field must NOT break JSON unmarshal.
	escapedQuoteJSON := `2026-11-26T00:00:01Z {"host":"cubus.sh","status":404,"client_ip":"198.51.100.7","cf_connecting_ip":"203.0.113.99","request":"GET /search?password=x\"y&id=1%20UNION%20SELECT%201,2,3-- HTTP/2","user_agent":"password=a\"b sqlmap/1.8","referer":"https://admin.cubus.sh/auth/google/callback?code=oauth_code_123&api_key=k_999&authorization=Bearer%20tok_url_77"}`
	escParsed := ParseDockerLogLine("nginx-proxy", "stdout", escapedQuoteJSON)
	if escParsed.Structured == nil {
		t.Fatalf("expected structured nginx log despite escaped quotes in password field, got %+v", escParsed)
	}
	// Prefer nginx real_ip-validated client_ip over raw cf_connecting_ip header.
	if escParsed.Structured.ClientIP != "198.51.100.7" {
		t.Fatalf("expected real_ip-validated client_ip 198.51.100.7, got %q", escParsed.Structured.ClientIP)
	}
	if !strings.Contains(escParsed.Structured.Request, "UNION%20SELECT") || !strings.Contains(escParsed.Structured.UserAgent, "sqlmap/1.8") {
		t.Fatalf("attack payloads lost after escaped-quote JSON parsing: %+v", escParsed.Structured)
	}
	if strings.Contains(escParsed.Structured.Referer, "oauth_code_123") ||
		strings.Contains(escParsed.Structured.Referer, "k_999") ||
		strings.Contains(escParsed.Structured.Referer, "tok_url_77") {
		t.Fatalf("query secrets leaked in referer: %q", escParsed.Structured.Referer)
	}

	// 6. Multi-cookie header redaction must redact all subsequent cookies after ';'.
	cookieLine := `2026-11-26T00:00:02Z WARN Cookie: _ga=1; cubus_session=eyJ_secret_jwt; CF_Authorization=cf_secret_jwt`
	cookieParsed := ParseDockerLogLine("admin", "stderr", cookieLine)
	if strings.Contains(cookieParsed.Message, "eyJ_secret_jwt") || strings.Contains(cookieParsed.Message, "cf_secret_jwt") {
		t.Fatalf("multi-cookie secrets leaked: %q", cookieParsed.Message)
	}
}

func TestDockerClientUnixSocketPeerVerifyStatsAndDiscovery(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "docker.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	var statsCalls atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("/_ping", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Api-Version", "1.45")
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("/v1.45/info", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"Name":            "cubus-prod",
			"OperatingSystem": "Ubuntu 24.04",
			"KernelVersion":   "6.8.0",
			"NCPU":            8,
		})
	})
	mux.HandleFunc("/v1.45/containers/ops-self/json", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"Config": map[string]any{
				"Labels": map[string]string{"com.docker.compose.project": "cubus", "com.docker.compose.service": "ops-agent"},
			},
			"NetworkSettings": map[string]any{
				"Networks": map[string]any{
					"cubus_admin": map[string]string{"NetworkID": "net-admin-1", "IPAddress": "172.31.0.129"},
				},
			},
		})
	})
	mux.HandleFunc("/v1.45/containers/json", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode([]map[string]any{
			{
				"Id": "aaaa111122223333", "Names": []string{"/cubus-admin-1"}, "Image": "cubus-admin:latest",
				"State": "running", "Status": "Up 1 hour",
				"Labels": map[string]string{"com.docker.compose.project": "cubus", "com.docker.compose.service": "admin"},
				"NetworkSettings": map[string]any{
					"Networks": map[string]any{"cubus_admin": map[string]string{"NetworkID": "net-admin-1", "IPAddress": "172.31.0.2"}},
				},
			},
			{
				"Id": "bbbb111122223333", "Names": []string{"/cubus-artifact-1"}, "Image": "cubus-artifact:latest",
				"State": "running", "Status": "Up 1 hour",
				"Labels": map[string]string{
					"com.docker.compose.project": "cubus",
					"com.docker.compose.service": "artifact",
					"cubus.admin.port":           "9090",
					"cubus.admin.name":           "artifact",
				},
				"NetworkSettings": map[string]any{
					"Networks": map[string]any{"cubus_admin": map[string]string{"NetworkID": "net-admin-1", "IPAddress": "172.31.0.130"}},
				},
			},
			{
				"Id": "cccc111122223333", "Names": []string{"/cubus-admin-run-1"}, "Image": "cubus-admin:latest",
				"State": "running", "Status": "Up 1 minute",
				"Labels": map[string]string{
					"com.docker.compose.project": "cubus",
					"com.docker.compose.service": "admin",
					"com.docker.compose.oneoff":  "True",
				},
				"NetworkSettings": map[string]any{
					"Networks": map[string]any{"cubus_admin": map[string]string{"NetworkID": "net-admin-1", "IPAddress": "172.31.0.131"}},
				},
			},
		})
	})
	mux.HandleFunc("/v1.45/containers/", func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/json") {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"RestartCount": 1,
				"Config": map[string]any{
					"Tty": false,
					"Env": []string{"SUPER_SECRET=must-never-appear"},
				},
				"State": map[string]any{
					"StartedAt": "2026-11-22T10:00:00Z",
					"Health":    map[string]string{"Status": "healthy"},
				},
			})
			return
		}
		if strings.HasSuffix(r.URL.Path, "/stats") {
			n := statsCalls.Add(1)
			total := uint64(100_000_000 * n)
			sys := uint64(1_000_000_000 * n)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"cpu_stats": map[string]any{
					"cpu_usage":        map[string]any{"total_usage": total},
					"system_cpu_usage": sys,
					"online_cpus":      4,
				},
				"memory_stats": map[string]any{
					"usage": 200 << 20,
					"limit": 1024 << 20,
					"stats": map[string]uint64{"inactive_file": 50 << 20},
				},
			})
			return
		}
		if strings.HasSuffix(r.URL.Path, "/logs") {
			_, _ = w.Write(encodeStdCopyFrame(1, "2026-11-22T12:00:00Z hello from artifact\n"))
			return
		}
		http.NotFound(w, r)
	})

	srv := &http.Server{Handler: mux}
	go func() { _ = srv.Serve(ln) }()
	defer srv.Close()

	pfx := netip.MustParsePrefix("172.31.0.0/24")
	cfg := Config{
		AdminBindCIDR:  &pfx,
		DockerSocket:   sockPath,
		AllowedService: "admin",
	}
	cli := NewDockerClient(cfg)
	cli.selfContainerID = "ops-self"
	ctx := context.Background()
	if err := cli.Init(ctx); err != nil {
		t.Fatalf("Init failed: %v", err)
	}

	// VerifyAdminPeer: admin (172.31.0.2) allowed; artifact (172.31.0.130) & oneoff (172.31.0.131) & unknown rejected.
	if err := cli.VerifyAdminPeer(ctx, netip.MustParseAddr("172.31.0.2")); err != nil {
		t.Fatalf("expected admin peer allowed, got %v", err)
	}
	if err := cli.VerifyAdminPeer(ctx, netip.MustParseAddr("172.31.0.130")); err == nil {
		t.Fatal("expected artifact peer rejected")
	}
	if err := cli.VerifyAdminPeer(ctx, netip.MustParseAddr("172.31.0.131")); err == nil {
		t.Fatal("expected oneoff admin peer rejected")
	}

	// RefreshContainers twice -> second sample produces non-zero CPU diff & discovers artifact admin_ip.
	if err := cli.RefreshContainers(ctx); err != nil {
		t.Fatal(err)
	}
	if err := cli.RefreshContainers(ctx); err != nil {
		t.Fatal(err)
	}
	containers := cli.Containers()
	if len(containers) != 2 {
		t.Fatalf("expected 2 non-oneoff containers, got %d", len(containers))
	}
	serialized, _ := json.Marshal(containers)
	if strings.Contains(string(serialized), "SUPER_SECRET") {
		t.Fatal("container Env leaked into ContainerInfo JSON")
	}
	svcs := cli.AdminServices()
	if len(svcs) != 1 || svcs[0].Service != "artifact" || svcs[0].AdminIP != "172.31.0.130" || svcs[0].Port != 9090 {
		t.Fatalf("unexpected discovered services: %+v", svcs)
	}

	// Test HTTP endpoints & SSE log stream.
	ring := NewMetricRing(10)
	ring.Record(SystemSnapshot{CollectedAt: time.Now().UTC(), CPU: CPUStats{UsagePct: 12.5}}, MetricPoint{CPUPct: 12.5})
	ops := NewOpsServer(cli, ring, "", slog.New(slog.NewTextHandler(io.Discard, nil)))

	// /healthz rejects non-loopback, allows 127.0.0.1.
	hReq := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	hReq.RemoteAddr = "172.31.0.2:40000"
	hRec := httptest.NewRecorder()
	ops.HealthHandler().ServeHTTP(hRec, hReq)
	if hRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for non-loopback /healthz, got %d", hRec.Code)
	}
	hReq.RemoteAddr = "127.0.0.1:40000"
	hRec = httptest.NewRecorder()
	ops.HealthHandler().ServeHTTP(hRec, hReq)
	if hRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for loopback /healthz, got %d", hRec.Code)
	}

	// /ops/v1/logs/search allowed for admin peer, rejected for artifact peer.
	sReq := httptest.NewRequest(http.MethodGet, "/ops/v1/logs/search?service=artifact&q=hello", nil)
	sReq.RemoteAddr = "172.31.0.130:40001"
	sRec := httptest.NewRecorder()
	ops.APIHandler().ServeHTTP(sRec, sReq)
	if sRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for artifact peer on /ops/v1/logs/search, got %d", sRec.Code)
	}

	sReq.RemoteAddr = "172.31.0.2:40002"
	sRec = httptest.NewRecorder()
	ops.APIHandler().ServeHTTP(sRec, sReq)
	if sRec.Code != http.StatusOK || !strings.Contains(sRec.Body.String(), "hello from artifact") {
		t.Fatalf("unexpected log search response: %d %s", sRec.Code, sRec.Body.String())
	}

	// Ensure unused url import check stays clean.
	_ = url.Values{}
}

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", path, err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

func TestConfigHostNetMetricsFile(t *testing.T) {
	getenv := func(m map[string]string) func(string) string {
		return func(k string) string { return m[k] }
	}
	cfg, err := loadConfig(getenv(map[string]string{}))
	if err != nil || cfg.HostNetMetricsFile != "" {
		t.Fatalf("expected empty HostNetMetricsFile by default, got %q err=%v", cfg.HostNetMetricsFile, err)
	}
	cfg, err = loadConfig(getenv(map[string]string{"HOST_NET_METRICS_FILE": "  /run/host-net.json  "}))
	if err != nil || cfg.HostNetMetricsFile != "/run/host-net.json" {
		t.Fatalf("expected trimmed HostNetMetricsFile, got %q err=%v", cfg.HostNetMetricsFile, err)
	}
}

func TestCPUFreqAndGovernor(t *testing.T) {
	sysRoot := t.TempDir()
	writeTestFile(t, filepath.Join(sysRoot, "devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"), "3600000\n")
	writeTestFile(t, filepath.Join(sysRoot, "devices/system/cpu/cpu1/cpufreq/scaling_cur_freq"), "4200500\n")
	writeTestFile(t, filepath.Join(sysRoot, "devices/system/cpu/cpu2/cpufreq/scaling_cur_freq"), "invalid\n")
	writeTestFile(t, filepath.Join(sysRoot, "devices/system/cpu/cpu3/cpufreq/scaling_cur_freq"), "0\n")
	writeTestFile(t, filepath.Join(sysRoot, "devices/system/cpu/cpu0/cpufreq/scaling_governor"), "powersave\x1b[31m\n")

	freq, gov := readCPUFreqAndGovernor(sysRoot)
	if freq == nil || *freq != 3900.3 {
		t.Fatalf("expected avg freq 3900.3 MHz, got %v", freq)
	}
	if gov != "powersave" {
		t.Fatalf("expected sanitized governor powersave, got %q", gov)
	}

	emptyFreq, emptyGov := readCPUFreqAndGovernor(t.TempDir())
	if emptyFreq != nil || emptyGov != "" {
		t.Fatalf("expected nil freq and empty gov when missing, got %v %q", emptyFreq, emptyGov)
	}
}

func TestReadFanSensorsFilteringAndSorting(t *testing.T) {
	hwmonDir := filepath.Join(t.TempDir(), "hwmon")

	// Chip B: nct6793 with connected fan, unconnected zero fan, 0-RPM active-PWM fan, out-of-range PWM.
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/name"), "nct6793\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan2_input"), "1250\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan2_label"), "CPU Fan\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm2"), "128\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm2_enable"), "5\n") // >=2 -> auto

	// Unconnected channel: rpm=0, pwm=0 -> filtered out.
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan3_input"), "0\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm3"), "0\n")

	// Unconnected channel: rpm=0, pwm missing -> filtered out.
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan4_input"), "0\n")

	// 0-RPM fan with active PWM (>0) -> kept!
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan1_input"), "0\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm1"), "255\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm1_enable"), "1\n") // manual

	// Fan with out-of-range PWM (300) and rpm > 0 -> kept with nil PWMPct.
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/fan5_input"), "900\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm5"), "300\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon1/pwm5_enable"), "0\n") // full

	// Chip A: sorted before nct6793.
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon2/name"), "asus-ec\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon2/fan1_input"), "1500\n")

	fans := readFanSensors(hwmonDir)
	if len(fans) != 4 {
		t.Fatalf("expected 4 fans after filtering, got %d: %+v", len(fans), fans)
	}
	if fans[0].Chip != "asus-ec" || fans[0].Name != "fan1" || fans[0].RPM != 1500 || fans[0].PWMPct != nil {
		t.Fatalf("unexpected fans[0]: %+v", fans[0])
	}
	if fans[1].Chip != "nct6793" || fans[1].Name != "fan1" || fans[1].RPM != 0 || fans[1].PWMPct == nil || *fans[1].PWMPct != 100.0 || fans[1].Mode != "manual" {
		t.Fatalf("unexpected fans[1]: %+v", fans[1])
	}
	if fans[2].Chip != "nct6793" || fans[2].Name != "fan2" || fans[2].Label != "CPU Fan" || fans[2].RPM != 1250 || fans[2].PWMPct == nil || *fans[2].PWMPct != 50.2 || fans[2].Mode != "auto" {
		t.Fatalf("unexpected fans[2]: %+v", fans[2])
	}
	if fans[3].Chip != "nct6793" || fans[3].Name != "fan5" || fans[3].RPM != 900 || fans[3].PWMPct != nil || fans[3].Mode != "full" {
		t.Fatalf("unexpected fans[3]: %+v", fans[3])
	}
}

func TestReadThermalSensorsPriorityAndDummyPinFiltering(t *testing.T) {
	sysRoot := t.TempDir()

	// Thermal zones including one bogus >=105C and one <=0C.
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone0/type"), "acpitz\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone0/temp"), "27800\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone1/type"), "bogus_hot\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone1/temp"), "105000\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone2/type"), "bogus_zero\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/thermal/thermal_zone2/temp"), "0\n")

	// hwmon coretemp: Package id 0 should be included even with thermal_zone present; Core 0 should not.
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon0/name"), "coretemp\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon0/temp1_label"), "Package id 0\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon0/temp1_input"), "48500\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon0/temp2_label"), "Core 0\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon0/temp2_input"), "46000\n")

	// hwmon pch_*: included even when thermal_zone is present.
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon1/name"), "pch_cannonlake\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon1/temp1_input"), "53200\n")

	// hwmon nct6793 floating pins (>=105C) and valid pin.
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/name"), "nct6793\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp1_label"), "SYSTIN\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp1_input"), "127000\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp2_label"), "CPUTIN\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp2_input"), "104990\n") // rounds to 105.0 -> rejected
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp3_label"), "AUXTIN0\n")
	writeTestFile(t, filepath.Join(sysRoot, "class/hwmon/hwmon2/temp3_input"), "39500\n")

	got := readThermalSensorsFrom(sysRoot)
	if len(got) != 3 {
		t.Fatalf("expected 3 sensors (coretemp Package id 0, pch_cannonlake, acpitz), got %+v", got)
	}
	if got[0].Name != "coretemp Package id 0" || got[0].TempC != 48.5 ||
		got[1].Name != "pch_cannonlake" || got[1].TempC != 53.2 ||
		got[2].Name != "acpitz" || got[2].TempC != 27.8 {
		t.Fatalf("unexpected thermal sensors: %+v", got)
	}

	// Without thermal_zone*, fallback includes other valid hwmon sensors while still dropping floating >=105C pins.
	sysRootNoZones := t.TempDir()
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/name"), "nct6793\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp1_label"), "SYSTIN\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp1_input"), "127000\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp2_label"), "AUXTIN0\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp2_input"), "39500\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp3_label"), "NEG\n")
	writeTestFile(t, filepath.Join(sysRootNoZones, "class/hwmon/hwmon0/temp3_input"), "-5000\n")

	gotFallback := readThermalSensorsFrom(sysRootNoZones)
	if len(gotFallback) != 1 || gotFallback[0].Name != "nct6793 AUXTIN0" || gotFallback[0].TempC != 39.5 {
		t.Fatalf("unexpected fallback thermal sensors: %+v", gotFallback)
	}
}

func TestParseNVIDIASMI15And11Columns(t *testing.T) {
	csv15 := strings.Join([]string{
		"0, NVIDIA GeForce RTX 4090, GPU-AAA, 65, 30, 8192, 24564, 62, 240.55, 450.00, 570.86, 48, P0, 2520, 10501",
		"1, NVIDIA T4, GPU-BBB, 10, 5, 1024, 15360, 41, 25.0, [Not Supported], 570.86, [N/A], [Not Supported], 585, [N/A]",
	}, "\n")
	devs := parseNVIDIASMICSV(csv15)
	if len(devs) != 2 {
		t.Fatalf("expected 2 GPUs, got %d", len(devs))
	}
	if devs[0].FanSpeedPct == nil || *devs[0].FanSpeedPct != 48.0 ||
		devs[0].PState != "P0" ||
		devs[0].ClockGPUMHz == nil || *devs[0].ClockGPUMHz != 2520.0 ||
		devs[0].ClockMemMHz == nil || *devs[0].ClockMemMHz != 10501.0 ||
		devs[0].PowerDrawW == nil || *devs[0].PowerDrawW != 240.6 {
		t.Fatalf("unexpected GPU[0]: %+v", devs[0])
	}
	if devs[1].FanSpeedPct != nil || devs[1].PState != "" || devs[1].ClockGPUMHz == nil || *devs[1].ClockGPUMHz != 585.0 || devs[1].ClockMemMHz != nil {
		t.Fatalf("unexpected GPU[1]: %+v", devs[1])
	}

	// Legacy 11-column CSV stays backward-compatible.
	legacy := parseNVIDIASMICSV("0, NVIDIA GeForce RTX 3080, GPU-OLD, 20, 10, 2048, 10240, 50, 110.2, 320.0, 550.54\n")
	if len(legacy) != 1 || legacy[0].DriverVersion != "550.54" || legacy[0].FanSpeedPct != nil || legacy[0].PState != "" || legacy[0].ClockGPUMHz != nil {
		t.Fatalf("unexpected legacy 11-col parse: %+v", legacy)
	}
}

func TestPowerStatsAndRAPLDeltaAndWrap(t *testing.T) {
	sysRoot := t.TempDir()
	energyPath := filepath.Join(sysRoot, "class/powercap/intel-rapl:0/energy_uj")
	maxRangePath := filepath.Join(sysRoot, "class/powercap/intel-rapl:0/max_energy_range_uj")
	writeTestFile(t, maxRangePath, "1000000000\n") // 1000 J max counter

	baseTime := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	curTime := baseTime
	c := NewHostCollector("", nil, nil)
	c.sysFSRoot = sysRoot
	c.nowFn = func() time.Time { return curTime }
	c.nvidiaFn = func(context.Context) GPUStats {
		d1, l1 := 120.4, 300.0
		d2, l2 := 80.2, 200.0
		fan := 55.0
		return GPUStats{
			Available: true,
			Devices: []GPUDevice{
				{Index: 0, PowerDrawW: &d1, PowerLimitW: &l1, FanSpeedPct: &fan},
				{Index: 1, PowerDrawW: &d2, PowerLimitW: &l2},
			},
		}
	}

	// Tick 1: primes RAPL baseline -> CPUDrawW is nil, GPU power summed, MetricPoint gets GPU0 power & fan.
	writeTestFile(t, energyPath, "900000000\n") // 900 J
	snap1, pt1 := c.Collect(context.Background())
	if snap1.Power == nil || snap1.Power.CPUDrawW != nil ||
		snap1.Power.GPUDrawW == nil || *snap1.Power.GPUDrawW != 200.6 ||
		snap1.Power.GPULimitW == nil || *snap1.Power.GPULimitW != 500.0 {
		t.Fatalf("unexpected tick 1 power: %+v", snap1.Power)
	}
	if pt1.GPUPowerW == nil || *pt1.GPUPowerW != 120.4 || pt1.GPUFanPct == nil || *pt1.GPUFanPct != 55.0 {
		t.Fatalf("unexpected tick 1 MetricPoint GPU fields: %+v", pt1)
	}

	// Tick 2 (+5s): normal delta +250 J over 5s = 50.0 W.
	curTime = baseTime.Add(5 * time.Second)
	writeTestFile(t, energyPath, "950000000\n") // +50 J over 5s = 10.0 W
	snap2, _ := c.Collect(context.Background())
	if snap2.Power == nil || snap2.Power.CPUDrawW == nil || *snap2.Power.CPUDrawW != 10.0 {
		t.Fatalf("expected 10.0W CPUDrawW, got %+v", snap2.Power)
	}

	// Tick 3 (+5s): counter wrapped past 1,000,000,000 uJ -> (1000-950) + 100 = 150 J over 5s = 30.0 W.
	curTime = baseTime.Add(10 * time.Second)
	writeTestFile(t, energyPath, "100000000\n")
	snap3, _ := c.Collect(context.Background())
	if snap3.Power == nil || snap3.Power.CPUDrawW == nil || *snap3.Power.CPUDrawW != 30.0 {
		t.Fatalf("expected 30.0W CPUDrawW across wrap, got %+v", snap3.Power)
	}

	// All power nil -> Power omitted (nil).
	if ps := buildPowerStats(GPUStats{Available: false}, nil); ps != nil {
		t.Fatalf("expected nil PowerStats when all fields nil, got %+v", ps)
	}
}

func TestHostNetworkMetricsFileParsingStalenessDeltaAndSanitization(t *testing.T) {
	dir := t.TempDir()
	netFile := filepath.Join(dir, "host-net.json")

	baseTime := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	now := baseTime.Add(5 * time.Second)

	c := NewHostCollector("", nil, nil)
	c.sysFSRoot = t.TempDir()
	c.nowFn = func() time.Time { return now }
	c.nvidiaFn = func(context.Context) GPUStats { return GPUStats{Available: false} }

	// Disabled when path is empty.
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil when HOST_NET_METRICS_FILE empty, got %+v", got)
	}

	// Missing file returns nil gracefully.
	c.SetHostNetMetricsFile(netFile)
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil when file missing, got %+v", got)
	}

	// First sample: control chars sanitized, invalid type normalized, rates nil on initial sample.
	sample1 := map[string]any{
		"updated_at": baseTime.Format(time.RFC3339),
		"wifi": map[string]any{
			"interface":       "wlan0\x1b[31m",
			"connected":       true,
			"ssid":            "Home\r\nWiFi\x07-" + strings.Repeat("A", 80),
			"freq_mhz":        5180,
			"signal_dbm":      -54,
			"rx_bitrate_mbps": 866.7,
			"tx_bitrate_mbps": -10, // negative -> stripped
			"ipv4":            "192.168.1.50",
		},
		"interfaces": []map[string]any{
			{
				"name":     "wlan0",
				"type":     "WiFi",
				"state":    "up",
				"ipv4":     "192.168.1.50",
				"rx_bytes": 10000,
				"tx_bytes": 5000,
			},
			{
				"name":             "eth0",
				"type":             "weird_type",
				"state":            "up",
				"rx_bytes":         20000,
				"tx_bytes":         40000,
				"rx_bytes_per_sec": 123.45,
			},
		},
	}
	b1, _ := json.Marshal(sample1)
	writeTestFile(t, netFile, string(b1))

	got1 := c.readHostNetworkStats(now)
	if got1 == nil || got1.Stale {
		t.Fatalf("expected fresh network stats, got %+v", got1)
	}
	if got1.WiFi == nil || got1.WiFi.Interface != "wlan0" || strings.ContainsAny(got1.WiFi.SSID, "\r\n\x07\x1b") || len([]rune(got1.WiFi.SSID)) > 64 {
		t.Fatalf("WiFi sanitization failed: %+v", got1.WiFi)
	}
	if got1.WiFi.TXBitrateMbps != nil || got1.WiFi.SignalDBm == nil || *got1.WiFi.SignalDBm != -54 {
		t.Fatalf("unexpected WiFi numeric sanitization: %+v", got1.WiFi)
	}
	if len(got1.Interfaces) != 2 || got1.Interfaces[0].Type != "wifi" || got1.Interfaces[1].Type != "other" {
		t.Fatalf("unexpected interface normalization: %+v", got1.Interfaces)
	}
	if got1.Interfaces[0].RXBytesPerSec != nil || got1.Interfaces[1].RXBytesPerSec == nil || *got1.Interfaces[1].RXBytesPerSec != 123.5 {
		t.Fatalf("unexpected initial interface rates: %+v", got1.Interfaces)
	}

	// Second sample (+10s): computes RX/TX deltas and propagates to WiFi.
	t2 := baseTime.Add(10 * time.Second)
	now = t2.Add(2 * time.Second)
	sample2 := map[string]any{
		"updated_at": t2.Format(time.RFC3339),
		"wifi": map[string]any{
			"interface": "wlan0",
			"connected": true,
			"ssid":      "HomeWiFi",
		},
		"interfaces": []map[string]any{
			{
				"name":     "wlan0",
				"type":     "wifi",
				"state":    "up",
				"rx_bytes": 60000, // +50000 B / 10s = 5000 B/s
				"tx_bytes": 15000, // +10000 B / 10s = 1000 B/s
			},
		},
	}
	b2, _ := json.Marshal(sample2)
	writeTestFile(t, netFile, string(b2))

	got2 := c.readHostNetworkStats(now)
	if got2 == nil || got2.Stale {
		t.Fatalf("expected fresh tick 2 stats, got %+v", got2)
	}
	if got2.Interfaces[0].RXBytesPerSec == nil || *got2.Interfaces[0].RXBytesPerSec != 5000.0 ||
		got2.Interfaces[0].TXBytesPerSec == nil || *got2.Interfaces[0].TXBytesPerSec != 1000.0 {
		t.Fatalf("unexpected tick 2 rates: %+v", got2.Interfaces[0])
	}
	if got2.WiFi == nil || got2.WiFi.RXBytesPerSec == nil || *got2.WiFi.RXBytesPerSec != 5000.0 ||
		got2.WiFi.TXBytesPerSec == nil || *got2.WiFi.TXBytesPerSec != 1000.0 {
		t.Fatalf("expected WiFi rates propagated from wlan0, got %+v", got2.WiFi)
	}

	// Re-reading same UpdatedAt before staleness preserves rate (does not drop to 0).
	got2Repeat := c.readHostNetworkStats(now.Add(2 * time.Second))
	if got2Repeat == nil || got2Repeat.Interfaces[0].RXBytesPerSec == nil || *got2Repeat.Interfaces[0].RXBytesPerSec != 5000.0 {
		t.Fatalf("expected cached rate on repeated identical timestamp, got %+v", got2Repeat)
	}

	// Stale (>60s old): Stale == true.
	gotStale := c.readHostNetworkStats(t2.Add(61 * time.Second))
	if gotStale == nil || !gotStale.Stale {
		t.Fatalf("expected Stale=true after 61s, got %+v", gotStale)
	}

	// Counter reset (cur < prev) leaves rate nil instead of underflowing.
	t3 := t2.Add(10 * time.Second)
	now = t3.Add(1 * time.Second)
	sample3 := map[string]any{
		"updated_at": t3.Format(time.RFC3339),
		"interfaces": []map[string]any{
			{
				"name":     "wlan0",
				"type":     "wifi",
				"state":    "up",
				"rx_bytes": 100, // reset below 60000
				"tx_bytes": 200,
			},
		},
	}
	b3, _ := json.Marshal(sample3)
	writeTestFile(t, netFile, string(b3))
	got3 := c.readHostNetworkStats(now)
	if got3 == nil || got3.Interfaces[0].RXBytesPerSec != nil || got3.Interfaces[0].TXBytesPerSec != nil {
		t.Fatalf("expected nil rates on counter reset, got %+v", got3)
	}

	// Oversized file (>64 KiB) rejected cleanly.
	oversized := filepath.Join(dir, "huge.json")
	writeTestFile(t, oversized, `{"updated_at":"`+now.Format(time.RFC3339)+`","pad":"`+strings.Repeat("x", maxHostNetFileBytes+100)+`"}`)
	c.SetHostNetMetricsFile(oversized)
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil for oversized host net file, got %+v", got)
	}

	// Symlink rejected cleanly.
	sym := filepath.Join(dir, "link.json")
	if err := os.Symlink(netFile, sym); err != nil {
		t.Fatal(err)
	}
	c.SetHostNetMetricsFile(sym)
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil for symlink host net file, got %+v", got)
	}
}

func TestHardwareTelemetryEdgeCasesAndRegressions(t *testing.T) {
	// 1. Large finite float (1e308) must NOT overflow round1 to +Inf or break json.Marshal.
	huge := 1e308
	if r := round1(huge); math.IsInf(r, 0) || math.IsNaN(r) {
		t.Fatalf("round1(1e308) overflowed: %v", r)
	}
	if p := sanitizeNonNegativeFloatPtr(&huge); p == nil || math.IsInf(*p, 0) {
		t.Fatalf("sanitizeNonNegativeFloatPtr(1e308) failed: %v", p)
	}
	dir := t.TempDir()
	hugeNetFile := filepath.Join(dir, "huge-float.json")
	now := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	writeTestFile(t, hugeNetFile, fmt.Sprintf(`{"updated_at":%q,"wifi":{"interface":"wlan0","connected":true,"freq_mhz":1e308,"rx_bitrate_mbps":1e308},"interfaces":[{"name":"wlan0","type":"wifi","state":"up","rx_bytes":100,"tx_bytes":100,"rx_bytes_per_sec":1e308}]}`, now.Format(time.RFC3339)))

	c := NewHostCollector("", nil, nil)
	c.sysFSRoot = t.TempDir()
	c.nowFn = func() time.Time { return now }
	c.nvidiaFn = func(context.Context) GPUStats { return GPUStats{Available: false} }
	c.SetHostNetMetricsFile(hugeNetFile)
	snap, _ := c.Collect(context.Background())
	encoded, err := json.Marshal(snap)
	if err != nil {
		t.Fatalf("json.Marshal(snap) failed with 1e308 input: %v", err)
	}
	var obj map[string]any
	if err := json.Unmarshal(encoded, &obj); err != nil {
		t.Fatalf("json.Unmarshal round-trip failed: %v", err)
	}
	if _, hasPower := obj["power"]; hasPower {
		t.Fatalf("expected power omitted when nil, got %v", obj["power"])
	}

	// 2. FIFO and directory rejected without blocking (O_NONBLOCK + IsRegular).
	fifoPath := filepath.Join(dir, "net.fifo")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}
	c.SetHostNetMetricsFile(fifoPath)
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil for FIFO, got %+v", got)
	}
	c.SetHostNetMetricsFile(dir)
	if got := c.readHostNetworkStats(now); got != nil {
		t.Fatalf("expected nil for directory, got %+v", got)
	}

	// 3. Far-future UpdatedAt (>60s ahead) marked stale; stale+same-timestamp clears cached rate; 32-interface cap & dedup.
	futureFile := filepath.Join(dir, "future.json")
	writeTestFile(t, futureFile, fmt.Sprintf(`{"updated_at":%q,"interfaces":[{"name":"eth0","type":"ethernet","state":"up","rx_bytes":10,"tx_bytes":10}]}`, now.Add(2*time.Minute).Format(time.RFC3339)))
	c.SetHostNetMetricsFile(futureFile)
	if got := c.readHostNetworkStats(now); got == nil || !got.Stale {
		t.Fatalf("expected far-future UpdatedAt marked stale, got %+v", got)
	}

	capFile := filepath.Join(dir, "cap.json")
	var ifaces []map[string]any
	for i := 0; i < 40; i++ {
		ifaces = append(ifaces, map[string]any{"name": fmt.Sprintf("eth%d", i), "type": "ethernet", "state": "up", "rx_bytes": 100, "tx_bytes": 100})
	}
	ifaces = append(ifaces, map[string]any{"name": "eth0", "type": "ethernet", "state": "up", "rx_bytes": 999, "tx_bytes": 999})
	capBytes, _ := json.Marshal(map[string]any{"updated_at": now.Format(time.RFC3339), "interfaces": ifaces})
	writeTestFile(t, capFile, string(capBytes))
	c.SetHostNetMetricsFile(capFile)
	gotCap := c.readHostNetworkStats(now)
	if gotCap == nil || len(gotCap.Interfaces) != maxNetInterfaces {
		t.Fatalf("expected %d capped interfaces, got %+v", maxNetInterfaces, gotCap)
	}

	// Changing path resets prevNet so rates don't bleed across files.
	fA := filepath.Join(dir, "a.json")
	fB := filepath.Join(dir, "b.json")
	writeTestFile(t, fA, fmt.Sprintf(`{"updated_at":%q,"interfaces":[{"name":"eth0","type":"ethernet","state":"up","rx_bytes":1000,"tx_bytes":1000}]}`, now.Format(time.RFC3339)))
	writeTestFile(t, fB, fmt.Sprintf(`{"updated_at":%q,"interfaces":[{"name":"eth0","type":"ethernet","state":"up","rx_bytes":5000,"tx_bytes":5000}]}`, now.Add(5*time.Second).Format(time.RFC3339)))
	c.SetHostNetMetricsFile(fA)
	_ = c.readHostNetworkStats(now)
	c.SetHostNetMetricsFile(fB)
	gotB := c.readHostNetworkStats(now.Add(5 * time.Second))
	if gotB == nil || gotB.Interfaces[0].RXBytesPerSec != nil {
		t.Fatalf("expected prevNet cleared on path change, got %+v", gotB)
	}

	// Stale + same timestamp does not reuse cached rate.
	writeTestFile(t, fB, fmt.Sprintf(`{"updated_at":%q,"interfaces":[{"name":"eth0","type":"ethernet","state":"up","rx_bytes":10000,"tx_bytes":10000}]}`, now.Add(10*time.Second).Format(time.RFC3339)))
	gotB2 := c.readHostNetworkStats(now.Add(10 * time.Second))
	if gotB2 == nil || gotB2.Interfaces[0].RXBytesPerSec == nil || *gotB2.Interfaces[0].RXBytesPerSec != 1000.0 {
		t.Fatalf("expected 1000.0 B/s on fresh delta, got %+v", gotB2)
	}
	gotBStale := c.readHostNetworkStats(now.Add(80 * time.Second))
	if gotBStale == nil || !gotBStale.Stale || gotBStale.Interfaces[0].RXBytesPerSec != nil {
		t.Fatalf("expected stale same-timestamp reading to clear cached rate, got %+v", gotBStale)
	}

	// 4. Sanitization: leading spaces, BiDi override, line sep, invalid UTF-8.
	san := sanitizeTelemetryString("   \u202e\u2028\xff"+strings.Repeat(" ", 70)+"ValidSSID\x00   ", 16)
	if san != "ValidSSID" {
		t.Fatalf("expected ValidSSID after sanitization, got %q", san)
	}

	// 5. Negative GPU metrics rejected; negative/NaN cpuDrawW rejected in buildPowerStats.
	negGPU := parseNVIDIASMICSV("0, GPU, UUID-1, -5, -1, -100, -200, 45, -10.5, -300, 570.86, -20, P0, -500, -1000\n")
	if len(negGPU) != 1 || negGPU[0].UtilPct != nil || negGPU[0].PowerDrawW != nil || negGPU[0].FanSpeedPct != nil || negGPU[0].ClockGPUMHz != nil || negGPU[0].ClockMemMHz != nil || negGPU[0].TempC == nil || *negGPU[0].TempC != 45.0 {
		t.Fatalf("negative GPU values were not rejected: %+v", negGPU)
	}
	negW := -5.0
	nanW := math.NaN()
	if ps := buildPowerStats(GPUStats{Available: false}, &negW); ps != nil {
		t.Fatalf("expected nil PowerStats for negative cpuDrawW, got %+v", ps)
	}
	if ps := buildPowerStats(GPUStats{Available: false}, &nanW); ps != nil {
		t.Fatalf("expected nil PowerStats for NaN cpuDrawW, got %+v", ps)
	}

	// 6. Fan sorting (fan2 before fan10) and rpm>0 with pwm==0 kept (and rpm:0 / pwm_pct:0 JSON keys).
	hwmonDir := filepath.Join(t.TempDir(), "hwmon")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon0/name"), "nct6793\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon0/fan10_input"), "800\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon0/pwm10"), "0\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon0/fan2_input"), "1200\n")
	writeTestFile(t, filepath.Join(hwmonDir, "hwmon0/pwm2"), "128\n")
	fans := readFanSensors(hwmonDir)
	if len(fans) != 2 || fans[0].Name != "fan2" || fans[1].Name != "fan10" || fans[1].PWMPct == nil || *fans[1].PWMPct != 0.0 {
		t.Fatalf("unexpected fan2/fan10 sort or pwm=0 handling: %+v", fans)
	}
	fanJSON, _ := json.Marshal(fans[1])
	if !strings.Contains(string(fanJSON), `"pwm_pct":0`) {
		t.Fatalf("expected explicit pwm_pct:0 in JSON, got %s", fanJSON)
	}

	// 7. Thermal 8-sensor cap, dedup, and unlabeled multi-channel hwmon disambiguation.
	thermRoot := t.TempDir()
	writeTestFile(t, filepath.Join(thermRoot, "class/hwmon/hwmon0/name"), "nvme\n")
	writeTestFile(t, filepath.Join(thermRoot, "class/hwmon/hwmon0/temp1_input"), "41000\n")
	writeTestFile(t, filepath.Join(thermRoot, "class/hwmon/hwmon0/temp2_input"), "43000\n")
	for i := 3; i <= 12; i++ {
		writeTestFile(t, filepath.Join(thermRoot, fmt.Sprintf("class/hwmon/hwmon0/temp%d_input", i)), fmt.Sprintf("%d000\n", 40+i))
	}
	therms := readThermalSensorsFrom(thermRoot)
	if len(therms) != maxThermalSensors {
		t.Fatalf("expected %d capped thermal sensors, got %d: %+v", maxThermalSensors, len(therms), therms)
	}
	if therms[0].Name != "nvme" || therms[1].Name != "nvme temp2" {
		t.Fatalf("expected unlabeled multi-channel disambiguation, got %+v", therms[:2])
	}

	// 8. RAPL edge cases: PrimeCPUBaseline, dt <= 0 does not rewind prevRAPL, missing max_energy_range_uj on wrap.
	raplRoot := t.TempDir()
	ePath := filepath.Join(raplRoot, "class/powercap/intel-rapl:0/energy_uj")
	writeTestFile(t, ePath, "500000000\n")
	rc := NewHostCollector("", nil, nil)
	rc.sysFSRoot = raplRoot
	curT := now
	rc.nowFn = func() time.Time { return curT }
	rc.PrimeCPUBaseline()

	// dt == 0 must not overwrite baseline.
	if w := rc.readCPUPowerW(); w != nil {
		t.Fatalf("expected nil on dt==0, got %v", *w)
	}
	// dt < 0 must not overwrite baseline.
	curT = now.Add(-1 * time.Second)
	writeTestFile(t, ePath, "100000000\n")
	if w := rc.readCPUPowerW(); w != nil {
		t.Fatalf("expected nil on dt<0, got %v", *w)
	}
	// Now advance +5s with +100 J from primed 500 J -> 20.0 W (proves baseline wasn't rewound!).
	curT = now.Add(5 * time.Second)
	writeTestFile(t, ePath, "600000000\n")
	if w := rc.readCPUPowerW(); w == nil || *w != 20.0 {
		t.Fatalf("expected 20.0W after preserved baseline, got %v", w)
	}
	// Wrap without max_energy_range_uj returns nil cleanly.
	curT = now.Add(10 * time.Second)
	writeTestFile(t, ePath, "100000000\n")
	if w := rc.readCPUPowerW(); w != nil {
		t.Fatalf("expected nil on wrap without max_energy_range_uj, got %v", *w)
	}

	// 9. Concurrent Collect() + MetricRing.Record/Snapshot under -race.
	ring := NewMetricRing(8)
	cc := NewHostCollector("", nil, nil)
	cc.sysFSRoot = thermRoot
	cc.nvidiaFn = func(context.Context) GPUStats {
		d, f := 150.0, 40.0
		return GPUStats{Available: true, Devices: []GPUDevice{{Index: 0, PowerDrawW: &d, FanSpeedPct: &f}}}
	}
	cc.SetHostNetMetricsFile(capFile)
	var wg sync.WaitGroup
	for g := 0; g < 4; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 10; i++ {
				s, pt := cc.Collect(context.Background())
				ring.Record(s, pt)
				if gotSnap, ok := ring.Snapshot(); ok {
					_, _ = json.Marshal(gotSnap)
				}
			}
		}()
	}
	wg.Wait()
}
