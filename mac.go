package main

// What macOS says about itself, asked directly: no ps, vm_stat, sysctl, ioreg or pmset is started.

/*
#cgo LDFLAGS: -framework IOKit -framework CoreFoundation
#include <libproc.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <stdlib.h>
#include <string.h>
#include <sys/param.h>
#include <sys/sysctl.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/ps/IOPowerSources.h>
#include <IOKit/ps/IOPSKeys.h>

typedef struct { int pid, ppid; long long start; char comm[17]; } proc_t;

// One port for the life of the program: mach_host_self() adds a reference at each call.
static mach_port_t host(void) { static mach_port_t h; if (!h) h = mach_host_self(); return h; }

static int vm_free_pages(unsigned long long *pages) {
	vm_statistics64_data_t v;
	mach_msg_type_number_t n = HOST_VM_INFO64_COUNT;
	if (host_statistics64(host(), HOST_VM_INFO64, (host_info64_t)&v, &n)) return -1;
	*pages = (unsigned long long)v.free_count - v.speculative_count + v.external_page_count + v.purgeable_count;
	return 0;
}

static int cpu_ticks(unsigned int t[4]) {
	mach_msg_type_number_t n = HOST_CPU_LOAD_INFO_COUNT;
	return host_statistics(host(), HOST_CPU_LOAD_INFO, (host_info_t)t, &n);
}

// All processes of all users in one call.
static int all_procs(proc_t **out) {
	int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0};
	size_t size = 0;
	if (sysctl(mib, 3, NULL, &size, NULL, 0)) return -1;
	size += size / 8; // some may start meanwhile
	struct kinfo_proc *k = malloc(size);
	if (!k) return -1;
	if (sysctl(mib, 3, k, &size, NULL, 0)) { free(k); return -1; }
	int n = (int)(size / sizeof *k);
	proc_t *p = calloc(n ? n : 1, sizeof *p);
	if (!p) { free(k); return -1; }
	for (int i = 0; i < n; i++) {
		p[i].pid = k[i].kp_proc.p_pid;
		p[i].ppid = k[i].kp_eproc.e_ppid;
		p[i].start = (long long)k[i].kp_proc.p_starttime.tv_sec * 1000000 + k[i].kp_proc.p_starttime.tv_usec;
		memcpy(p[i].comm, k[i].kp_proc.p_comm, 16);
	}
	free(k);
	*out = p;
	return n;
}

static int proc_args(int pid, char *buf, size_t *size) {
	int mib[3] = {CTL_KERN, KERN_PROCARGS2, pid};
	return sysctl(mib, 3, buf, size, NULL, 0);
}

static int proc_usage(int pid, unsigned long long *start, unsigned long long *footprint, unsigned long long *cpu, unsigned long long *own) {
	struct rusage_info_v2 u;
	if (proc_pid_rusage(pid, RUSAGE_INFO_V2, (rusage_info_t *)&u) || u.ri_proc_exit_abstime) return -1;
	*start = u.ri_proc_start_abstime;
	*footprint = u.ri_phys_footprint;
	*own = u.ri_user_time + u.ri_system_time;
	*cpu = *own + u.ri_child_user_time + u.ri_child_system_time;
	return 0;
}

// The folder of a process as the kernel knows it: no folder is touched, so none can hang.
static int proc_cwd(int pid, char *path, int size) {
	struct proc_vnodepathinfo v;
	if (proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &v, sizeof v) < (int)sizeof v) return -1;
	strlcpy(path, v.pvi_cdir.vip_path, size);
	return 0;
}

// Seconds since the last key or movement of the mouse, 0 when it is not known.
static double idle_seconds(void) {
	double s = 0;
	io_service_t e = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOHIDSystem"));
	if (!e) return 0;
	CFTypeRef v = IORegistryEntryCreateCFProperty(e, CFSTR("HIDIdleTime"), kCFAllocatorDefault, 0);
	long long ns = 0;
	if (v && CFGetTypeID(v) == CFNumberGetTypeID() && CFNumberGetValue(v, kCFNumberSInt64Type, &ns)) s = ns / 1e9;
	if (v) CFRelease(v);
	IOObjectRelease(e);
	return s;
}

// The charge in % on battery, -1 at a charger and on a Mac without a battery.
static int battery(void) {
	int charge = -1;
	CFTypeRef info = IOPSCopyPowerSourcesInfo();
	if (!info) return -1;
	CFStringRef from = IOPSGetProvidingPowerSourceType(info);
	CFArrayRef list = IOPSCopyPowerSourcesList(info);
	if (list && from && CFEqual(from, CFSTR(kIOPMBatteryPowerKey)) && CFArrayGetCount(list) > 0) {
		CFDictionaryRef d = IOPSGetPowerSourceDescription(info, CFArrayGetValueAtIndex(list, 0));
		CFNumberRef now = d ? CFDictionaryGetValue(d, CFSTR(kIOPSCurrentCapacityKey)) : NULL;
		CFNumberRef max = d ? CFDictionaryGetValue(d, CFSTR(kIOPSMaxCapacityKey)) : NULL;
		int a = 0, b = 0;
		if (now && max && CFNumberGetValue(now, kCFNumberIntType, &a) && CFNumberGetValue(max, kCFNumberIntType, &b) && b > 0) charge = a * 100 / b;
	}
	if (list) CFRelease(list);
	CFRelease(info);
	return charge;
}
*/
import "C"

import (
	"bytes"
	"encoding/binary"
	"errors"
	"os"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	gb         = 1e9
	levelFloor = 0.42 // macOS may compress idle memory of others down to this share; what is above it counts as available
	freshS     = 10   // a process this young may still become another program (exec), so its command line is read again
)

// Measure is what is free at one moment.
type Measure struct {
	Avail, Free, Idle, Swap float64
	Level, Pressure         int
	IdleS                   float64 // seconds since the last key or movement of the mouse
	Battery                 int     // % on battery, -1 at a charger
}

// Proc is one process. Args is known only for the programs that can be a run.
type Proc struct {
	Pid, Ppid int
	Start     int64 // microseconds since 1970
	Comm      string
	Args      string
}

type argsKey struct {
	pid   int
	start int64
	comm  string
}

// Mac remembers what need not be asked at every look.
type Mac struct {
	ticks   [][4]uint32
	args    map[argsKey]string
	slowAt  time.Time
	idleS   float64
	battery int
	size    uint64
	argbuf  []byte
}

func sysctlInt(name string) (int, error) {
	v, err := syscall.SysctlUint32(name)
	return int(v), err
}

func newMac() (*Mac, error) {
	raw, err := syscall.Sysctl("hw.memsize") // 8 bytes; Sysctl cuts one trailing zero
	if err != nil {
		return nil, err
	}
	b := make([]byte, 8)
	copy(b, raw)
	return &Mac{args: map[argsKey]string{}, size: binary.LittleEndian.Uint64(b), argbuf: make([]byte, 1<<20)}, nil
}

func swapUsed() (float64, error) {
	var u C.struct_xsw_usage
	size := C.size_t(unsafe.Sizeof(u))
	name := C.CString("vm.swapusage")
	defer C.free(unsafe.Pointer(name))
	if C.sysctlbyname(name, unsafe.Pointer(&u), &size, nil, 0) != 0 {
		return 0, errors.New("vm.swapusage")
	}
	return float64(u.xsu_used), nil
}

// Read is one look at the machine. The first one takes half a second: idle cores are a difference.
func (m *Mac) Read() (Measure, error) {
	var r Measure
	var t [4]C.uint
	if len(m.ticks) == 0 {
		if C.cpu_ticks(&t[0]) != 0 {
			return r, errors.New("host_statistics")
		}
		m.ticks = append(m.ticks, *(*[4]uint32)(unsafe.Pointer(&t)))
		time.Sleep(500 * time.Millisecond)
	}
	if C.cpu_ticks(&t[0]) != 0 {
		return r, errors.New("host_statistics")
	}
	m.ticks = append(m.ticks, *(*[4]uint32)(unsafe.Pointer(&t)))
	if len(m.ticks) > 10 {
		m.ticks = m.ticks[1:]
	}
	var sum, idle float64
	first, last := m.ticks[0], m.ticks[len(m.ticks)-1]
	for i := range first {
		d := float64(last[i] - first[i]) // uint32: right also when the counter has run over
		sum += d
		if i == 2 {
			idle = d
		}
	}
	r.Idle = float64(cores) * idle / max(sum, 1)

	var pages C.ulonglong
	if C.vm_free_pages(&pages) != 0 {
		return r, errors.New("host_statistics64")
	}
	var err error
	if r.Level, err = sysctlInt("kern.memorystatus_level"); err != nil {
		return r, err
	}
	if r.Pressure, err = sysctlInt("kern.memorystatus_vm_pressure_level"); err != nil {
		return r, err
	}
	if r.Swap, err = swapUsed(); err != nil {
		return r, err
	}
	r.Swap /= 1 << 20 * 1000 // as sysctl prints it: MB of 2^20, a thousand to the GB
	r.Free = float64(pages) * float64(os.Getpagesize()) / gb
	r.Avail = r.Free + max(0, float64(r.Level)/100-levelFloor)*float64(m.size)/gb
	if time.Since(m.slowAt) > 20*time.Second {
		m.slowAt, m.idleS, m.battery = time.Now(), float64(C.idle_seconds()), int(C.battery())
	}
	r.IdleS, r.Battery = m.idleS, m.battery
	return r, nil
}

// Processes lists all processes, with the command line of those whose name says that they can be a run or start one.
func (m *Mac) Processes(wanted func(comm string) bool) (map[int]*Proc, error) {
	var list *C.proc_t
	n := int(C.all_procs(&list))
	if n < 0 {
		return nil, errors.New("KERN_PROC_ALL")
	}
	defer C.free(unsafe.Pointer(list))
	procs, args, now := make(map[int]*Proc, n), make(map[argsKey]string, len(m.args)), time.Now().UnixMicro()
	for _, c := range unsafe.Slice(list, n) {
		p := &Proc{Pid: int(c.pid), Ppid: int(c.ppid), Start: int64(c.start), Comm: C.GoString(&c.comm[0])}
		procs[p.Pid] = p
		if !wanted(p.Comm) {
			continue
		}
		key := argsKey{p.Pid, p.Start, p.Comm}
		known, ok := m.args[key]
		if !ok || now-p.Start < freshS*1e6 {
			known = m.commandLine(p.Pid)
		}
		p.Args, args[key] = known, known
	}
	m.args = args // the dead go out
	return procs, nil
}

// commandLine is the command line as ps shows it, "" for a process of another user or one that is gone.
func (m *Mac) commandLine(pid int) string {
	size := C.size_t(len(m.argbuf))
	if C.proc_args(C.int(pid), (*C.char)(unsafe.Pointer(&m.argbuf[0])), &size) != 0 || size < 4 {
		return ""
	}
	args := strings.TrimSpace(parseArgs(m.argbuf[:size])) // npm writes a title over its line and leaves blanks behind it
	if first, rest, _ := strings.Cut(args, " "); strings.HasSuffix(first, "/node") {
		return strings.TrimSpace("node " + rest) // the same for a node by its full path
	}
	return args
}

// parseArgs reads KERN_PROCARGS2: the count, the path, zeros, then the arguments, each ended by a zero; the environment behind them
// is never looked at.
func parseArgs(b []byte) string {
	if len(b) < 4 {
		return ""
	}
	argc := int(int32(binary.LittleEndian.Uint32(b)))
	b = b[4:]
	i := bytes.IndexByte(b, 0)
	if i < 0 {
		return ""
	}
	for i < len(b) && b[i] == 0 {
		i++
	}
	b = b[i:]
	var words []string
	for ; argc > 0 && len(b) > 0; argc-- {
		end := bytes.IndexByte(b, 0)
		if end < 0 {
			break
		}
		words = append(words, string(b[:end]))
		b = b[end+1:]
	}
	return strings.ToValidUTF8(strings.Join(words, " "), "?")
}

// cwdOf is the folder of a process, "/" when it is not known.
func cwdOf(pid int) string {
	var path [C.MAXPATHLEN]C.char
	if C.proc_cwd(C.int(pid), &path[0], C.MAXPATHLEN) != 0 || path[0] == 0 {
		return "/"
	}
	return C.GoString(&path[0])
}

// Usage of one process: its start mark, memory footprint in GB (compressed memory too) and processor seconds with its ended children.
func usage(pid int) (start uint64, mem, cpu float64, ok bool) {
	start, mem, cpu, _, ok = usageOf(pid)
	return
}

// usageAlone is the same without its ended children.
func usageAlone(pid int) (start uint64, mem, cpu float64, ok bool) {
	start, mem, _, cpu, ok = usageOf(pid)
	return
}

func usageOf(pid int) (start uint64, mem, cpu, own float64, ok bool) {
	var s, f, c, o C.ulonglong
	if C.proc_usage(C.int(pid), &s, &f, &c, &o) != 0 {
		return
	}
	return uint64(s), float64(f) / gb, float64(c) * tick, float64(o) * tick, true
}

var tick, cores = func() (float64, int) {
	var t C.mach_timebase_info_data_t
	C.mach_timebase_info(&t)
	n, _ := sysctlInt("hw.logicalcpu")
	return float64(t.numer) / float64(t.denom) / 1e9, n
}()
