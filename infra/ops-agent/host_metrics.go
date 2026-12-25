package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/csv"
	"encoding/json"
	"errors"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode"
)

const (
	nvidiaSMIPath       = "/usr/bin/nvidia-smi"
	nvidiaSMITimeout    = 3 * time.Second
	maxSysfsReadBytes   = 16 << 10
	maxHostNetFileBytes = 64 << 10
	hostNetStaleAfter   = 60 * time.Second
	maxThermalSensors   = 8
	maxNetInterfaces    = 32
)

type CPUStats struct {
	UsagePct float64  `json:"usage_pct"`
	Cores    int      `json:"cores"`
	Load1    float64  `json:"load_1"`
	Load5    float64  `json:"load_5"`
	Load15   float64  `json:"load_15"`
	FreqMHz  *float64 `json:"freq_mhz,omitempty"`
	Governor string   `json:"governor,omitempty"`
}

type MemoryStats struct {
	TotalBytes     uint64  `json:"total_bytes"`
	UsedBytes      uint64  `json:"used_bytes"`
	AvailableBytes uint64  `json:"available_bytes"`
	UsagePct       float64 `json:"usage_pct"`
	SwapTotalBytes uint64  `json:"swap_total_bytes"`
	SwapUsedBytes  uint64  `json:"swap_used_bytes"`
}

type DiskStats struct {
	MountHint      string  `json:"mount_hint"`
	TotalBytes     uint64  `json:"total_bytes"`
	UsedBytes      uint64  `json:"used_bytes"`
	AvailableBytes uint64  `json:"available_bytes"`
	UsagePct       float64 `json:"usage_pct"`
}

type ThermalSensor struct {
	Name  string  `json:"name"`
	TempC float64 `json:"temp_c"`
}

type FanSensor struct {
	Chip   string   `json:"chip"`
	Name   string   `json:"name"`
	Label  string   `json:"label,omitempty"`
	RPM    int      `json:"rpm"`
	PWMPct *float64 `json:"pwm_pct,omitempty"`
	Mode   string   `json:"mode,omitempty"` // "auto" (enable>=2), "manual" (enable==1), "full" (enable==0)
}

type GPUDevice struct {
	Index         int      `json:"index"`
	Name          string   `json:"name"`
	UUID          string   `json:"uuid"`
	UtilPct       *float64 `json:"util_pct,omitempty"`
	MemUtilPct    *float64 `json:"mem_util_pct,omitempty"`
	MemUsedMiB    *float64 `json:"mem_used_mib,omitempty"`
	MemTotalMiB   *float64 `json:"mem_total_mib,omitempty"`
	TempC         *float64 `json:"temp_c,omitempty"`
	PowerDrawW    *float64 `json:"power_draw_w,omitempty"`
	PowerLimitW   *float64 `json:"power_limit_w,omitempty"`
	DriverVersion string   `json:"driver_version,omitempty"`
	FanSpeedPct   *float64 `json:"fan_speed_pct,omitempty"`
	PState        string   `json:"pstate,omitempty"`
	ClockGPUMHz   *float64 `json:"clock_gpu_mhz,omitempty"`
	ClockMemMHz   *float64 `json:"clock_mem_mhz,omitempty"`
}

type GPUStats struct {
	Available bool        `json:"available"`
	Devices   []GPUDevice `json:"devices,omitempty"`
	Note      string      `json:"note,omitempty"`
}

type PowerStats struct {
	GPUDrawW  *float64 `json:"gpu_draw_w,omitempty"`
	GPULimitW *float64 `json:"gpu_limit_w,omitempty"`
	CPUDrawW  *float64 `json:"cpu_draw_w,omitempty"`
}

type WiFiStats struct {
	Interface     string   `json:"interface"`
	Connected     bool     `json:"connected"`
	SSID          string   `json:"ssid,omitempty"`
	FreqMHz       *float64 `json:"freq_mhz,omitempty"`
	SignalDBm     *int     `json:"signal_dbm,omitempty"`
	RXBitrateMbps *float64 `json:"rx_bitrate_mbps,omitempty"`
	TXBitrateMbps *float64 `json:"tx_bitrate_mbps,omitempty"`
	IPv4          string   `json:"ipv4,omitempty"`
	RXBytesPerSec *float64 `json:"rx_bytes_per_sec,omitempty"`
	TXBytesPerSec *float64 `json:"tx_bytes_per_sec,omitempty"`
}

type NetInterface struct {
	Name          string   `json:"name"`
	Type          string   `json:"type"` // "wifi", "ethernet", "vpn", "other"
	State         string   `json:"state"`
	IPv4          string   `json:"ipv4,omitempty"`
	RXBytes       uint64   `json:"rx_bytes"`
	TXBytes       uint64   `json:"tx_bytes"`
	RXBytesPerSec *float64 `json:"rx_bytes_per_sec,omitempty"`
	TXBytesPerSec *float64 `json:"tx_bytes_per_sec,omitempty"`
}

type HostNetworkStats struct {
	UpdatedAt  time.Time      `json:"updated_at"`
	Stale      bool           `json:"stale"`
	WiFi       *WiFiStats     `json:"wifi,omitempty"`
	Interfaces []NetInterface `json:"interfaces,omitempty"`
}

type DockerDiskUsage struct {
	ImagesBytes     int64     `json:"images_bytes"`
	ContainersBytes int64     `json:"containers_bytes"`
	VolumesBytes    int64     `json:"volumes_bytes"`
	BuildCacheBytes int64     `json:"build_cache_bytes"`
	TotalBytes      int64     `json:"total_bytes"`
	CollectedAt     time.Time `json:"collected_at"`
}

type HostInfo struct {
	Hostname      string `json:"hostname"`
	OS            string `json:"os"`
	Kernel        string `json:"kernel"`
	UptimeSeconds int64  `json:"uptime_seconds"`
}

type MetricPoint struct {
	Timestamp  time.Time `json:"ts"`
	CPUPct     float64   `json:"cpu_pct"`
	MemPct     float64   `json:"mem_pct"`
	GPUUtilPct *float64  `json:"gpu_util_pct,omitempty"`
	GPUMemPct  *float64  `json:"gpu_mem_pct,omitempty"`
	GPUTempC   *float64  `json:"gpu_temp_c,omitempty"`
	GPUPowerW  *float64  `json:"gpu_power_w,omitempty"`
	GPUFanPct  *float64  `json:"gpu_fan_pct,omitempty"`
}

type SystemSnapshot struct {
	CollectedAt time.Time         `json:"collected_at"`
	Host        HostInfo          `json:"host"`
	CPU         CPUStats          `json:"cpu"`
	Memory      MemoryStats       `json:"memory"`
	Disk        DiskStats         `json:"disk"`
	DockerDF    *DockerDiskUsage  `json:"docker_df,omitempty"`
	Thermals    []ThermalSensor   `json:"thermals,omitempty"`
	Fans        []FanSensor       `json:"fans,omitempty"`
	GPU         GPUStats          `json:"gpu"`
	Power       *PowerStats       `json:"power,omitempty"`
	Network     *HostNetworkStats `json:"network,omitempty"`
	History     []MetricPoint     `json:"history"`
}

type cpuSample struct {
	total uint64
	idle  uint64
	valid bool
}

type raplSample struct {
	energyUJ uint64
	ts       time.Time
	valid    bool
}

type prevNetSample struct {
	updatedAt time.Time
	rxBytes   uint64
	txBytes   uint64
	rxRate    float64
	hasRXRate bool
	txRate    float64
	hasTXRate bool
}

type MetricRing struct {
	mu      sync.RWMutex
	points  []MetricPoint
	cap     int
	head    int
	count   int
	latest  SystemSnapshot
	hasSnap bool
}

func NewMetricRing(capacity int) *MetricRing {
	if capacity < 1 {
		capacity = defaultRingCapacity
	}
	return &MetricRing{
		points: make([]MetricPoint, capacity),
		cap:    capacity,
	}
}

func (r *MetricRing) Record(snap SystemSnapshot, pt MetricPoint) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.points[r.head] = pt
	r.head = (r.head + 1) % r.cap
	if r.count < r.cap {
		r.count++
	}
	snap.History = nil
	r.latest = snap
	r.hasSnap = true
}

func (r *MetricRing) Snapshot() (SystemSnapshot, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	if !r.hasSnap {
		return SystemSnapshot{}, false
	}
	out := r.latest
	hist := make([]MetricPoint, r.count)
	start := (r.head - r.count + r.cap) % r.cap
	for i := range r.count {
		hist[i] = r.points[(start+i)%r.cap]
	}
	out.History = hist
	return out, true
}

type HostCollector struct {
	osReleasePath string
	sysFSRoot     string
	hostInfoFn    func(context.Context) (DockerHostInfo, error)
	dockerDFFn    func() *DockerDiskUsage
	nvidiaFn      func(context.Context) GPUStats
	nowFn         func() time.Time

	mu                 sync.Mutex
	hostNetMetricsFile string
	prevCPU            cpuSample
	prevRAPL           raplSample
	prevNet            map[string]prevNetSample
}

func NewHostCollector(osReleasePath string, hostInfoFn func(context.Context) (DockerHostInfo, error), dockerDFFn func() *DockerDiskUsage) *HostCollector {
	return &HostCollector{
		osReleasePath: osReleasePath,
		sysFSRoot:     "/sys",
		hostInfoFn:    hostInfoFn,
		dockerDFFn:    dockerDFFn,
		nvidiaFn:      collectNVIDIAGPU,
		nowFn:         time.Now,
	}
}

func (c *HostCollector) SetHostNetMetricsFile(path string) {
	trimmed := strings.TrimSpace(path)
	c.mu.Lock()
	if c.hostNetMetricsFile != trimmed {
		c.hostNetMetricsFile = trimmed
		c.prevNet = nil
	}
	c.mu.Unlock()
}

func (c *HostCollector) now() time.Time {
	if c.nowFn != nil {
		return c.nowFn()
	}
	return time.Now()
}

func (c *HostCollector) sysRoot() string {
	if c.sysFSRoot != "" {
		return c.sysFSRoot
	}
	return "/sys"
}

// PrimeCPUBaseline takes an initial /proc/stat (and optional RAPL energy) reading
// so the first visible snapshot reports accurate CPU utilization and power instead of 0.
func (c *HostCollector) PrimeCPUBaseline() {
	if s, err := readProcStat("/proc/stat"); err == nil {
		c.mu.Lock()
		c.prevCPU = s
		c.mu.Unlock()
	}
	if uj, ok := readUint64File(filepath.Join(c.sysRoot(), "class/powercap/intel-rapl:0/energy_uj")); ok {
		ts := c.now()
		c.mu.Lock()
		c.prevRAPL = raplSample{energyUJ: uj, ts: ts, valid: true}
		c.mu.Unlock()
	}
}

func (c *HostCollector) Collect(ctx context.Context) (SystemSnapshot, MetricPoint) {
	nowLocal := c.now()
	now := nowLocal.UTC()

	cpuPct := 0.0
	if cur, err := readProcStat("/proc/stat"); err == nil {
		c.mu.Lock()
		if c.prevCPU.valid {
			cpuPct = computeCPUDeltaPct(c.prevCPU, cur)
		}
		c.prevCPU = cur
		c.mu.Unlock()
	}

	sysRoot := c.sysRoot()
	l1, l5, l15 := readLoadAvg("/proc/loadavg")
	cpuFreqMHz, cpuGovernor := readCPUFreqAndGovernor(sysRoot)
	mem := readMemInfo("/proc/meminfo")
	uptimeSec := readUptime("/proc/uptime")
	osPretty := readOSPrettyName(c.osReleasePath)
	disk := readDiskStatfs(c.osReleasePath)
	thermals := readThermalSensorsFrom(sysRoot)
	fans := readFanSensors(filepath.Join(sysRoot, "class/hwmon"))

	host := HostInfo{
		OS:            osPretty,
		Kernel:        readTrimmedFile("/proc/sys/kernel/osrelease"),
		UptimeSeconds: uptimeSec,
	}
	cores := runtime.NumCPU()
	if c.hostInfoFn != nil {
		if di, err := c.hostInfoFn(ctx); err == nil {
			if di.Name != "" {
				host.Hostname = di.Name
			}
			if host.OS == "" && di.OperatingSystem != "" {
				host.OS = di.OperatingSystem
			}
			if host.Kernel == "" && di.KernelVersion != "" {
				host.Kernel = di.KernelVersion
			}
			if di.NCPU > 0 {
				cores = di.NCPU
			}
		}
	}
	if host.Hostname == "" {
		host.Hostname = readTrimmedFile("/proc/sys/kernel/hostname")
	}

	var df *DockerDiskUsage
	if c.dockerDFFn != nil {
		df = c.dockerDFFn()
	}

	gpu := GPUStats{Available: false}
	if c.nvidiaFn != nil {
		gpu = c.nvidiaFn(ctx)
	}

	cpuDrawW := c.readCPUPowerW()
	power := buildPowerStats(gpu, cpuDrawW)
	network := c.readHostNetworkStats(now)

	snap := SystemSnapshot{
		CollectedAt: now,
		Host:        host,
		CPU: CPUStats{
			UsagePct: round1(cpuPct),
			Cores:    cores,
			Load1:    l1,
			Load5:    l5,
			Load15:   l15,
			FreqMHz:  cpuFreqMHz,
			Governor: cpuGovernor,
		},
		Memory:   mem,
		Disk:     disk,
		DockerDF: df,
		Thermals: thermals,
		Fans:     fans,
		GPU:      gpu,
		Power:    power,
		Network:  network,
	}

	pt := MetricPoint{
		Timestamp: now,
		CPUPct:    snap.CPU.UsagePct,
		MemPct:    snap.Memory.UsagePct,
	}
	if gpu.Available && len(gpu.Devices) > 0 {
		dev := gpu.Devices[0]
		pt.GPUUtilPct = copyFloatPtr(dev.UtilPct)
		pt.GPUTempC = copyFloatPtr(dev.TempC)
		pt.GPUPowerW = copyFloatPtr(dev.PowerDrawW)
		pt.GPUFanPct = copyFloatPtr(dev.FanSpeedPct)
		if dev.MemUsedMiB != nil && dev.MemTotalMiB != nil && *dev.MemTotalMiB > 0 {
			pct := round1((*dev.MemUsedMiB / *dev.MemTotalMiB) * 100.0)
			pt.GPUMemPct = &pct
		}
	}
	return snap, pt
}

func readProcStat(path string) (cpuSample, error) {
	f, err := os.Open(path)
	if err != nil {
		return cpuSample{}, err
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	if !sc.Scan() {
		return cpuSample{}, errors.New("empty /proc/stat")
	}
	return parseProcStatLine(sc.Text())
}

func parseProcStatLine(line string) (cpuSample, error) {
	fields := strings.Fields(line)
	if len(fields) < 5 || fields[0] != "cpu" {
		return cpuSample{}, errors.New("unexpected /proc/stat cpu line")
	}
	var vals []uint64
	for _, f := range fields[1:] {
		v, err := strconv.ParseUint(f, 10, 64)
		if err != nil {
			return cpuSample{}, err
		}
		vals = append(vals, v)
	}
	var total uint64
	for _, v := range vals {
		total += v
	}
	idle := vals[3]
	if len(vals) > 4 {
		idle += vals[4] // iowait
	}
	return cpuSample{total: total, idle: idle, valid: true}, nil
}

func computeCPUDeltaPct(prev, curr cpuSample) float64 {
	if curr.total <= prev.total {
		return 0
	}
	totalDelta := curr.total - prev.total
	var idleDelta uint64
	if curr.idle >= prev.idle {
		idleDelta = curr.idle - prev.idle
	}
	if idleDelta >= totalDelta {
		return 0
	}
	return float64(totalDelta-idleDelta) / float64(totalDelta) * 100.0
}

func readLoadAvg(path string) (float64, float64, float64) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, 0, 0
	}
	fields := strings.Fields(string(b))
	if len(fields) < 3 {
		return 0, 0, 0
	}
	l1, _ := strconv.ParseFloat(fields[0], 64)
	l5, _ := strconv.ParseFloat(fields[1], 64)
	l15, _ := strconv.ParseFloat(fields[2], 64)
	return l1, l5, l15
}

func readMemInfo(path string) MemoryStats {
	b, err := os.ReadFile(path)
	if err != nil {
		return MemoryStats{}
	}
	return parseMemInfo(string(b))
}

func parseMemInfo(content string) MemoryStats {
	kv := make(map[string]uint64, 16)
	for _, line := range strings.Split(content, "\n") {
		k, rest, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		fields := strings.Fields(rest)
		if len(fields) == 0 {
			continue
		}
		v, err := strconv.ParseUint(fields[0], 10, 64)
		if err != nil {
			continue
		}
		kv[strings.TrimSpace(k)] = v * 1024 // KiB -> bytes
	}
	total := kv["MemTotal"]
	avail := kv["MemAvailable"]
	if avail == 0 {
		avail = kv["MemFree"] + kv["Buffers"] + kv["Cached"]
	}
	var used uint64
	if total >= avail {
		used = total - avail
	}
	pct := 0.0
	if total > 0 {
		pct = round1(float64(used) / float64(total) * 100.0)
	}
	swapTotal := kv["SwapTotal"]
	swapFree := kv["SwapFree"]
	var swapUsed uint64
	if swapTotal >= swapFree {
		swapUsed = swapTotal - swapFree
	}
	return MemoryStats{
		TotalBytes:     total,
		UsedBytes:      used,
		AvailableBytes: avail,
		UsagePct:       pct,
		SwapTotalBytes: swapTotal,
		SwapUsedBytes:  swapUsed,
	}
}

func readUptime(path string) int64 {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0
	}
	fields := strings.Fields(string(b))
	if len(fields) == 0 {
		return 0
	}
	f, err := strconv.ParseFloat(fields[0], 64)
	if err != nil || f < 0 {
		return 0
	}
	return int64(f)
}

func readOSPrettyName(primaryPath string) string {
	paths := []string{primaryPath, "/etc/os-release"}
	for _, p := range paths {
		if p == "" {
			continue
		}
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		for _, line := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(line, "PRETTY_NAME=") {
				return strings.Trim(strings.TrimPrefix(line, "PRETTY_NAME="), `"' `)
			}
		}
	}
	return ""
}

func readDiskStatfs(primaryPath string) DiskStats {
	target := primaryPath
	hint := "host root filesystem"
	if target == "" {
		target = "/"
		hint = "container root filesystem (/)"
	} else if _, err := os.Stat(target); err != nil {
		target = "/"
		hint = "container root filesystem (/)"
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(target, &st); err != nil {
		return DiskStats{MountHint: hint}
	}
	bsize := uint64(st.Frsize)
	if bsize == 0 {
		bsize = uint64(st.Bsize)
	}
	total := st.Blocks * bsize
	free := st.Bfree * bsize
	avail := st.Bavail * bsize
	var used uint64
	if total >= free {
		used = total - free
	}
	pct := 0.0
	if total > 0 {
		pct = round1(float64(used) / float64(total) * 100.0)
	}
	return DiskStats{
		MountHint:      hint,
		TotalBytes:     total,
		UsedBytes:      used,
		AvailableBytes: avail,
		UsagePct:       pct,
	}
}

// readThermalSensors reads non-namespaced container /sys thermal and hwmon sensors.
func readThermalSensors() []ThermalSensor {
	return readThermalSensorsFrom("/sys")
}

func readThermalSensorsFrom(sysRoot string) []ThermalSensor {
	type thermalCandidate struct {
		name    string
		altName string
		tempC   float64
	}

	var thermalZones []thermalCandidate
	zones, _ := filepath.Glob(filepath.Join(sysRoot, "class/thermal/thermal_zone*"))
	sort.Strings(zones)
	for _, z := range zones {
		tempC, ok := parseValidThermalTempC(readTrimmedFile(filepath.Join(z, "temp")))
		if !ok {
			continue
		}
		name := sanitizeTelemetryString(readTrimmedFile(filepath.Join(z, "type")), 64)
		if name == "" {
			name = sanitizeTelemetryString(filepath.Base(z), 64)
		}
		thermalZones = append(thermalZones, thermalCandidate{
			name:  name,
			tempC: tempC,
		})
	}

	var priorityHwmon []thermalCandidate
	var otherHwmon []thermalCandidate
	inputs, _ := filepath.Glob(filepath.Join(sysRoot, "class/hwmon/hwmon*/temp*_input"))
	sort.Slice(inputs, func(i, j int) bool {
		di, dj := filepath.Dir(inputs[i]), filepath.Dir(inputs[j])
		if di != dj {
			return di < dj
		}
		ni, oki := parseIndexedBasename(filepath.Base(inputs[i]), "temp", "_input")
		nj, okj := parseIndexedBasename(filepath.Base(inputs[j]), "temp", "_input")
		if oki && okj && ni != nj {
			return ni < nj
		}
		return inputs[i] < inputs[j]
	})
	for _, inp := range inputs {
		tempC, ok := parseValidThermalTempC(readTrimmedFile(inp))
		if !ok {
			continue
		}
		dir := filepath.Dir(inp)
		chip := sanitizeTelemetryString(readTrimmedFile(filepath.Join(dir, "name")), 64)
		labelFile := strings.TrimSuffix(inp, "_input") + "_label"
		label := sanitizeTelemetryString(readTrimmedFile(labelFile), 64)
		name := sanitizeTelemetryString(strings.TrimSpace(chip+" "+label), 64)
		if name == "" {
			name = sanitizeTelemetryString(filepath.Base(inp), 64)
		}
		altName := ""
		if label == "" && chip != "" {
			chanName := strings.TrimSuffix(filepath.Base(inp), "_input")
			altName = sanitizeTelemetryString(chip+" "+chanName, 64)
		}
		cand := thermalCandidate{
			name:    name,
			altName: altName,
			tempC:   tempC,
		}
		isPriority := (chip == "coretemp" && strings.HasPrefix(label, "Package id")) || strings.HasPrefix(chip, "pch_")
		if isPriority {
			priorityHwmon = append(priorityHwmon, cand)
		} else {
			otherHwmon = append(otherHwmon, cand)
		}
	}

	var sensors []ThermalSensor
	seen := make(map[string]struct{}, maxThermalSensors)
	addList := func(list []thermalCandidate) {
		for _, c := range list {
			if len(sensors) >= maxThermalSensors {
				return
			}
			name := c.name
			if _, dup := seen[name]; dup {
				if c.altName != "" {
					if _, altDup := seen[c.altName]; !altDup {
						name = c.altName
					} else {
						continue
					}
				} else {
					continue
				}
			}
			seen[name] = struct{}{}
			sensors = append(sensors, ThermalSensor{
				Name:  name,
				TempC: c.tempC,
			})
		}
	}

	addList(priorityHwmon)
	addList(thermalZones)
	if len(thermalZones) == 0 {
		addList(otherHwmon)
	}
	return sensors
}

func parseValidThermalTempC(raw string) (float64, bool) {
	if raw == "" {
		return 0, false
	}
	milli, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsNaN(milli) || math.IsInf(milli, 0) || milli <= 0 || milli >= 105000 {
		return 0, false
	}
	tempC := round1(milli / 1000.0)
	if math.IsNaN(tempC) || math.IsInf(tempC, 0) || tempC <= 0 || tempC >= 105.0 {
		return 0, false
	}
	return tempC, true
}

func readCPUFreqAndGovernor(sysRoot string) (*float64, string) {
	paths, _ := filepath.Glob(filepath.Join(sysRoot, "devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))
	sort.Strings(paths)
	var sumKHz float64
	var count int
	for _, p := range paths {
		cpuDir := filepath.Base(filepath.Dir(filepath.Dir(p)))
		if !strings.HasPrefix(cpuDir, "cpu") || !isAllDigits(strings.TrimPrefix(cpuDir, "cpu")) {
			continue
		}
		raw := readTrimmedFile(p)
		if raw == "" {
			continue
		}
		khz, err := strconv.ParseFloat(raw, 64)
		if err != nil || math.IsNaN(khz) || math.IsInf(khz, 0) || khz <= 0 {
			continue
		}
		sumKHz += khz
		count++
	}
	var freqMHz *float64
	if count > 0 {
		v := round1((sumKHz / float64(count)) / 1000.0)
		if !math.IsNaN(v) && !math.IsInf(v, 0) && v > 0 {
			freqMHz = &v
		}
	}
	gov := sanitizeTelemetryString(readTrimmedFile(filepath.Join(sysRoot, "devices/system/cpu/cpu0/cpufreq/scaling_governor")), 64)
	return freqMHz, gov
}

func readFanSensors(hwmonDir string) []FanSensor {
	type fanEntry struct {
		sensor FanSensor
		idxNum int
	}

	inputs, _ := filepath.Glob(filepath.Join(hwmonDir, "hwmon*", "fan*_input"))
	sort.Strings(inputs)
	var entries []fanEntry
	for _, inp := range inputs {
		base := filepath.Base(inp)
		if !strings.HasPrefix(base, "fan") || !strings.HasSuffix(base, "_input") {
			continue
		}
		idx := strings.TrimSuffix(strings.TrimPrefix(base, "fan"), "_input")
		if !isAllDigits(idx) {
			continue
		}
		idxNum, err := strconv.Atoi(idx)
		if err != nil {
			continue
		}
		rpm, err := strconv.Atoi(readTrimmedFile(inp))
		if err != nil || rpm < 0 {
			continue
		}
		dir := filepath.Dir(inp)
		var pwmPct *float64
		rawPWM := 0
		hasPWM := false
		if rawPWMStr := readTrimmedFile(filepath.Join(dir, "pwm"+idx)); rawPWMStr != "" {
			if v, err := strconv.Atoi(rawPWMStr); err == nil && v >= 0 && v <= 255 {
				rawPWM = v
				hasPWM = true
				pct := round1(float64(v) / 255.0 * 100.0)
				pwmPct = &pct
			}
		}
		if rpm == 0 && (!hasPWM || rawPWM == 0) {
			continue
		}
		mode := ""
		if rawEnableStr := readTrimmedFile(filepath.Join(dir, "pwm"+idx+"_enable")); rawEnableStr != "" {
			if enable, err := strconv.Atoi(rawEnableStr); err == nil && enable >= 0 {
				switch {
				case enable == 0:
					mode = "full"
				case enable == 1:
					mode = "manual"
				default:
					mode = "auto"
				}
			}
		}
		chip := sanitizeTelemetryString(readTrimmedFile(filepath.Join(dir, "name")), 64)
		if chip == "" {
			chip = sanitizeTelemetryString(filepath.Base(dir), 64)
		}
		label := sanitizeTelemetryString(readTrimmedFile(filepath.Join(dir, "fan"+idx+"_label")), 64)
		entries = append(entries, fanEntry{
			sensor: FanSensor{
				Chip:   chip,
				Name:   "fan" + idx,
				Label:  label,
				RPM:    rpm,
				PWMPct: pwmPct,
				Mode:   mode,
			},
			idxNum: idxNum,
		})
	}
	sort.SliceStable(entries, func(i, j int) bool {
		if entries[i].sensor.Chip != entries[j].sensor.Chip {
			return entries[i].sensor.Chip < entries[j].sensor.Chip
		}
		if entries[i].idxNum != entries[j].idxNum {
			return entries[i].idxNum < entries[j].idxNum
		}
		return entries[i].sensor.Name < entries[j].sensor.Name
	})
	if len(entries) == 0 {
		return nil
	}
	fans := make([]FanSensor, len(entries))
	for i, e := range entries {
		fans[i] = e.sensor
	}
	return fans
}

func (c *HostCollector) readCPUPowerW() *float64 {
	raplDir := filepath.Join(c.sysRoot(), "class/powercap/intel-rapl:0")
	curUJ, ok := readUint64File(filepath.Join(raplDir, "energy_uj"))
	if !ok {
		return nil
	}
	ts := c.now()

	c.mu.Lock()
	if c.prevRAPL.valid && !ts.After(c.prevRAPL.ts) {
		c.mu.Unlock()
		return nil
	}
	prev := c.prevRAPL
	c.prevRAPL = raplSample{energyUJ: curUJ, ts: ts, valid: true}
	c.mu.Unlock()

	if !prev.valid {
		return nil
	}
	dt := ts.Sub(prev.ts).Seconds()
	if dt <= 0 {
		return nil
	}

	var deltaUJ uint64
	if curUJ >= prev.energyUJ {
		deltaUJ = curUJ - prev.energyUJ
	} else {
		maxRangeUJ, ok := readUint64File(filepath.Join(raplDir, "max_energy_range_uj"))
		if !ok || maxRangeUJ == 0 || prev.energyUJ > maxRangeUJ || curUJ > maxRangeUJ {
			return nil
		}
		deltaUJ = (maxRangeUJ - prev.energyUJ) + curUJ
	}
	watts := float64(deltaUJ) / 1e6 / dt
	if math.IsNaN(watts) || math.IsInf(watts, 0) || watts < 0 {
		return nil
	}
	w := round1(watts)
	if math.IsNaN(w) || math.IsInf(w, 0) || w < 0 {
		return nil
	}
	return &w
}

func buildPowerStats(gpu GPUStats, cpuDrawW *float64) *PowerStats {
	var gpuDrawSum, gpuLimitSum float64
	var hasDraw, hasLimit bool
	if gpu.Available {
		for _, dev := range gpu.Devices {
			if dev.PowerDrawW != nil && !math.IsNaN(*dev.PowerDrawW) && !math.IsInf(*dev.PowerDrawW, 0) && *dev.PowerDrawW >= 0 {
				gpuDrawSum += *dev.PowerDrawW
				hasDraw = true
			}
			if dev.PowerLimitW != nil && !math.IsNaN(*dev.PowerLimitW) && !math.IsInf(*dev.PowerLimitW, 0) && *dev.PowerLimitW >= 0 {
				gpuLimitSum += *dev.PowerLimitW
				hasLimit = true
			}
		}
	}
	var gpuDrawPtr, gpuLimitPtr *float64
	if hasDraw {
		if v := round1(gpuDrawSum); !math.IsNaN(v) && !math.IsInf(v, 0) && v >= 0 {
			gpuDrawPtr = &v
		}
	}
	if hasLimit {
		if v := round1(gpuLimitSum); !math.IsNaN(v) && !math.IsInf(v, 0) && v >= 0 {
			gpuLimitPtr = &v
		}
	}
	cpuVal := sanitizeNonNegativeFloatPtr(cpuDrawW)
	if gpuDrawPtr == nil && gpuLimitPtr == nil && cpuVal == nil {
		return nil
	}
	return &PowerStats{
		GPUDrawW:  gpuDrawPtr,
		GPULimitW: gpuLimitPtr,
		CPUDrawW:  cpuVal,
	}
}

func (c *HostCollector) readHostNetworkStats(now time.Time) *HostNetworkStats {
	c.mu.Lock()
	path := c.hostNetMetricsFile
	c.mu.Unlock()
	if path == "" {
		return nil
	}

	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil
	}
	defer f.Close()

	fi, err := f.Stat()
	if err != nil || !fi.Mode().IsRegular() {
		return nil
	}

	data, err := io.ReadAll(io.LimitReader(f, maxHostNetFileBytes+1))
	if err != nil || len(data) == 0 || len(data) > maxHostNetFileBytes {
		return nil
	}

	var raw HostNetworkStats
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil
	}

	stale := raw.Stale || raw.UpdatedAt.IsZero() || now.Sub(raw.UpdatedAt) > hostNetStaleAfter || raw.UpdatedAt.Sub(now) > hostNetStaleAfter
	out := HostNetworkStats{
		Stale: stale,
	}
	if !raw.UpdatedAt.IsZero() {
		out.UpdatedAt = raw.UpdatedAt.UTC()
	}

	if raw.WiFi != nil {
		w := &WiFiStats{
			Interface:     sanitizeTelemetryString(raw.WiFi.Interface, 64),
			Connected:     raw.WiFi.Connected,
			SSID:          sanitizeTelemetryString(raw.WiFi.SSID, 64),
			FreqMHz:       sanitizeNonNegativeFloatPtr(raw.WiFi.FreqMHz),
			RXBitrateMbps: sanitizeNonNegativeFloatPtr(raw.WiFi.RXBitrateMbps),
			TXBitrateMbps: sanitizeNonNegativeFloatPtr(raw.WiFi.TXBitrateMbps),
			IPv4:          sanitizeTelemetryString(raw.WiFi.IPv4, 45),
			RXBytesPerSec: sanitizeNonNegativeFloatPtr(raw.WiFi.RXBytesPerSec),
			TXBytesPerSec: sanitizeNonNegativeFloatPtr(raw.WiFi.TXBytesPerSec),
		}
		if raw.WiFi.SignalDBm != nil && *raw.WiFi.SignalDBm >= -150 && *raw.WiFi.SignalDBm <= 50 {
			sig := *raw.WiFi.SignalDBm
			w.SignalDBm = &sig
		}
		out.WiFi = w
	}

	seenIface := make(map[string]struct{}, min(len(raw.Interfaces), maxNetInterfaces))
	for _, ri := range raw.Interfaces {
		if len(out.Interfaces) >= maxNetInterfaces {
			break
		}
		name := sanitizeTelemetryString(ri.Name, 64)
		if name == "" {
			continue
		}
		if _, dup := seenIface[name]; dup {
			continue
		}
		seenIface[name] = struct{}{}
		out.Interfaces = append(out.Interfaces, NetInterface{
			Name:          name,
			Type:          normalizeNetInterfaceType(ri.Type),
			State:         sanitizeTelemetryString(ri.State, 32),
			IPv4:          sanitizeTelemetryString(ri.IPv4, 45),
			RXBytes:       ri.RXBytes,
			TXBytes:       ri.TXBytes,
			RXBytesPerSec: sanitizeNonNegativeFloatPtr(ri.RXBytesPerSec),
			TXBytesPerSec: sanitizeNonNegativeFloatPtr(ri.TXBytesPerSec),
		})
	}

	c.mu.Lock()
	nextPrev := make(map[string]prevNetSample, len(out.Interfaces))
	for i := range out.Interfaces {
		iface := &out.Interfaces[i]
		if out.UpdatedAt.IsZero() {
			continue
		}
		prev, hasPrev := c.prevNet[iface.Name]
		entry := prevNetSample{
			updatedAt: out.UpdatedAt,
			rxBytes:   iface.RXBytes,
			txBytes:   iface.TXBytes,
		}
		if hasPrev && out.UpdatedAt.After(prev.updatedAt) {
			dt := out.UpdatedAt.Sub(prev.updatedAt).Seconds()
			if dt > 0 {
				if iface.RXBytesPerSec == nil && iface.RXBytes >= prev.rxBytes {
					r := round1(float64(iface.RXBytes-prev.rxBytes) / dt)
					iface.RXBytesPerSec = &r
				}
				if iface.TXBytesPerSec == nil && iface.TXBytes >= prev.txBytes {
					r := round1(float64(iface.TXBytes-prev.txBytes) / dt)
					iface.TXBytesPerSec = &r
				}
			}
		} else if hasPrev && out.UpdatedAt.Equal(prev.updatedAt) {
			if !out.Stale {
				if iface.RXBytesPerSec == nil && prev.hasRXRate {
					r := prev.rxRate
					iface.RXBytesPerSec = &r
				}
				if iface.TXBytesPerSec == nil && prev.hasTXRate {
					r := prev.txRate
					iface.TXBytesPerSec = &r
				}
			}
		}
		if iface.RXBytesPerSec != nil {
			entry.rxRate = *iface.RXBytesPerSec
			entry.hasRXRate = true
		}
		if iface.TXBytesPerSec != nil {
			entry.txRate = *iface.TXBytesPerSec
			entry.hasTXRate = true
		}
		nextPrev[iface.Name] = entry
	}
	c.prevNet = nextPrev
	c.mu.Unlock()

	if out.WiFi != nil && out.WiFi.Interface != "" {
		for _, iface := range out.Interfaces {
			if iface.Name == out.WiFi.Interface {
				if out.WiFi.RXBytesPerSec == nil {
					out.WiFi.RXBytesPerSec = copyFloatPtr(iface.RXBytesPerSec)
				}
				if out.WiFi.TXBytesPerSec == nil {
					out.WiFi.TXBytesPerSec = copyFloatPtr(iface.TXBytesPerSec)
				}
				break
			}
		}
	}

	return &out
}

func normalizeNetInterfaceType(raw string) string {
	switch strings.ToLower(sanitizeTelemetryString(raw, 32)) {
	case "wifi":
		return "wifi"
	case "ethernet":
		return "ethernet"
	case "vpn":
		return "vpn"
	default:
		return "other"
	}
}

func collectNVIDIAGPU(ctx context.Context) GPUStats {
	fi, err := os.Stat(nvidiaSMIPath)
	if err != nil || !fi.Mode().IsRegular() || fi.Mode().Perm()&0o111 == 0 {
		return GPUStats{Available: false, Note: "nvidia-smi not present"}
	}
	runCtx, cancel := context.WithTimeout(ctx, nvidiaSMITimeout)
	defer cancel()

	cmd := exec.CommandContext(
		runCtx,
		nvidiaSMIPath,
		"--query-gpu=index,name,uuid,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw,power.limit,driver_version,fan.speed,pstate,clocks.gr,clocks.mem",
		"--format=csv,noheader,nounits",
	)
	out, err := cmd.Output()
	if err != nil {
		return GPUStats{Available: false, Note: "nvidia-smi unavailable"}
	}
	devices := parseNVIDIASMICSV(string(out))
	if len(devices) == 0 {
		return GPUStats{Available: false, Note: "no NVIDIA GPUs reported"}
	}
	return GPUStats{Available: true, Devices: devices}
}

// parseNVIDIASMICSV tolerates [N/A] / [Not Supported] fields per device so partial sensor support never breaks GPU telemetry.
// Supports both 15-column extended queries and legacy 11-column CSV fixtures.
func parseNVIDIASMICSV(raw string) []GPUDevice {
	r := csv.NewReader(strings.NewReader(raw))
	r.FieldsPerRecord = -1
	r.TrimLeadingSpace = true
	records, err := r.ReadAll()
	if err != nil {
		return nil
	}
	var devices []GPUDevice
	for _, parts := range records {
		if len(parts) < 11 {
			continue
		}
		for i := range parts {
			parts[i] = strings.TrimSpace(parts[i])
		}
		idx, err := strconv.Atoi(parts[0])
		if err != nil {
			continue
		}
		dev := GPUDevice{
			Index:         idx,
			Name:          sanitizeTelemetryString(parts[1], 128),
			UUID:          sanitizeTelemetryString(parts[2], 128),
			UtilPct:       parseOptionalNonNegativeFloat(parts[3]),
			MemUtilPct:    parseOptionalNonNegativeFloat(parts[4]),
			MemUsedMiB:    parseOptionalNonNegativeFloat(parts[5]),
			MemTotalMiB:   parseOptionalNonNegativeFloat(parts[6]),
			TempC:         parseOptionalFloat(parts[7]),
			PowerDrawW:    parseOptionalNonNegativeFloat(parts[8]),
			PowerLimitW:   parseOptionalNonNegativeFloat(parts[9]),
			DriverVersion: parseOptionalString(parts[10], 64),
		}
		if len(parts) >= 12 {
			dev.FanSpeedPct = parseOptionalNonNegativeFloat(parts[11])
		}
		if len(parts) >= 13 {
			dev.PState = parseOptionalString(parts[12], 16)
		}
		if len(parts) >= 14 {
			dev.ClockGPUMHz = parseOptionalNonNegativeFloat(parts[13])
		}
		if len(parts) >= 15 {
			dev.ClockMemMHz = parseOptionalNonNegativeFloat(parts[14])
		}
		devices = append(devices, dev)
	}
	return devices
}

func parseOptionalFloat(s string) *float64 {
	s = strings.TrimSpace(s)
	if s == "" || strings.HasPrefix(s, "[") || strings.EqualFold(s, "N/A") {
		return nil
	}
	v, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return nil
	}
	r := round1(v)
	if math.IsNaN(r) || math.IsInf(r, 0) {
		return nil
	}
	return &r
}

func parseOptionalNonNegativeFloat(s string) *float64 {
	v := parseOptionalFloat(s)
	if v == nil || *v < 0 {
		return nil
	}
	return v
}

func parseOptionalString(s string, maxLen int) string {
	s = strings.TrimSpace(s)
	if s == "" || strings.HasPrefix(s, "[") || strings.EqualFold(s, "N/A") {
		return ""
	}
	return sanitizeTelemetryString(s, maxLen)
}

func sanitizeNonNegativeFloatPtr(v *float64) *float64 {
	if v == nil || math.IsNaN(*v) || math.IsInf(*v, 0) || *v < 0 {
		return nil
	}
	r := round1(*v)
	if math.IsNaN(r) || math.IsInf(r, 0) || r < 0 {
		return nil
	}
	return &r
}

func copyFloatPtr(v *float64) *float64 {
	if v == nil {
		return nil
	}
	c := *v
	return &c
}

func sanitizeTelemetryString(raw string, maxLen int) string {
	if maxLen <= 0 {
		return ""
	}
	cleaned := ansiCSIPattern.ReplaceAllString(raw, "")
	var b strings.Builder
	b.Grow(min(len(cleaned), maxLen))
	n := 0
	started := false
	for _, r := range cleaned {
		if unicode.IsControl(r) || r == '\uFFFD' || unicode.Is(unicode.Cf, r) || r == '\u2028' || r == '\u2029' {
			continue
		}
		if !started && unicode.IsSpace(r) {
			continue
		}
		started = true
		if n >= maxLen {
			break
		}
		b.WriteRune(r)
		n++
	}
	return strings.TrimSpace(b.String())
}

func parseIndexedBasename(base, prefix, suffix string) (int, bool) {
	if !strings.HasPrefix(base, prefix) || !strings.HasSuffix(base, suffix) {
		return 0, false
	}
	idx := strings.TrimSuffix(strings.TrimPrefix(base, prefix), suffix)
	if !isAllDigits(idx) {
		return 0, false
	}
	n, err := strconv.Atoi(idx)
	if err != nil {
		return 0, false
	}
	return n, true
}

func isAllDigits(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func readUint64File(path string) (uint64, bool) {
	raw := readTrimmedFile(path)
	if raw == "" {
		return 0, false
	}
	v, err := strconv.ParseUint(raw, 10, 64)
	if err != nil {
		return 0, false
	}
	return v, true
}

func readTrimmedFile(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, maxSysfsReadBytes))
	if err != nil {
		return ""
	}
	return string(bytes.TrimSpace(b))
}

func round1(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return v
	}
	if math.Abs(v) >= 1e15 {
		return math.Round(v)
	}
	return math.Round(v*10) / 10
}
