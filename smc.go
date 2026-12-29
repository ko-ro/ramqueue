package main

// Heat, fans and the load of each core. Reads only, needs no admin rights.

/*
#cgo LDFLAGS: -framework IOKit
#include <mach/mach.h>
#include <notify.h>
#include <IOKit/IOKitLib.h>

static unsigned int smc_open(void) {
	io_service_t s = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleSMC"));
	io_connect_t port = 0;
	if (!s) return 0;
	if (IOServiceOpen(s, mach_task_self(), 0, &port)) port = 0;
	IOObjectRelease(s);
	return port;
}

static int smc_call(unsigned int port, void *ask, void *got) {
	size_t n = 80;
	return IOConnectCallStructMethod(port, 2, ask, 80, got, &n);
}

// busy and idle ticks of up to max cores
static int core_ticks(unsigned int *out, int max) {
	static mach_port_t h;
	if (!h) h = mach_host_self();
	natural_t n = 0;
	processor_info_array_t info;
	mach_msg_type_number_t size;
	if (host_processor_info(h, PROCESSOR_CPU_LOAD_INFO, &n, &info, &size)) return 0;
	if ((int)n > max) n = max;
	for (natural_t i = 0; i < n; i++) {
		unsigned int *t = (unsigned int *)info + i * CPU_STATE_MAX;
		out[i * 2] = t[CPU_STATE_USER] + t[CPU_STATE_SYSTEM] + t[CPU_STATE_NICE];
		out[i * 2 + 1] = t[CPU_STATE_IDLE];
	}
	vm_deallocate(mach_task_self(), (vm_address_t)info, size * sizeof(integer_t));
	return n;
}

static unsigned long long thermal(void) {
	static int token = -1;
	uint64_t v = 0;
	if (token < 0 && notify_register_check("com.apple.system.thermalpressurelevel", &token)) { token = -1; return 0; }
	return notify_get_state(token, &v) ? 0 : v;
}
*/
import "C"

import (
	"encoding/binary"
	"fmt"
	"math"
	"strings"
	"unsafe"
)

func coreTicks() [][2]uint32 {
	var t [256][2]uint32
	n := C.core_ticks((*C.uint)(unsafe.Pointer(&t[0])), 256)
	return t[:n]
}

// thermalLevel: 0 is normal, more is the pressure to slow down.
func thermalLevel() int { return int(C.thermal()) }

type smc struct {
	port C.uint
	info map[string][2]uint32 // size and type of a value
	hot  []string             // the sensors on the cores
}

func openSMC() *smc {
	s := &smc{port: C.smc_open(), info: map[string][2]uint32{}}
	if s.port == 0 {
		return s
	}
	n, _ := s.read("#KEY")
	for i := range int(n) {
		if got := s.call(0, 8, 0, uint32(i)); got != nil {
			name := string(binary.BigEndian.AppendUint32(nil, binary.LittleEndian.Uint32(got)))
			if strings.HasPrefix(name, "Tp") || strings.HasPrefix(name, "Te") {
				s.hot = append(s.hot, name)
			}
		}
	}
	return s
}

// call sends one 80-byte SMCParamStruct there and back: key at 0, size and type at 28, result at 40, command at 42, index at 44, data at 48.
func (s *smc) call(key uint32, command byte, size, index uint32) []byte {
	var ask, got [80]byte
	binary.LittleEndian.PutUint32(ask[:], key)
	binary.LittleEndian.PutUint32(ask[28:], size)
	ask[42] = command
	binary.LittleEndian.PutUint32(ask[44:], index)
	if C.smc_call(s.port, unsafe.Pointer(&ask), unsafe.Pointer(&got)) != 0 || got[40] != 0 {
		return nil
	}
	return got[:]
}

func (s *smc) read(name string) (float64, bool) {
	if s.port == 0 {
		return 0, false
	}
	key := binary.BigEndian.Uint32([]byte(name))
	info, known := s.info[name]
	if !known {
		if got := s.call(key, 9, 0, 0); got != nil {
			info = [2]uint32{binary.LittleEndian.Uint32(got[28:]), binary.LittleEndian.Uint32(got[32:])}
		}
		s.info[name] = info
	}
	if info[0] == 0 || info[0] > 32 {
		return 0, false
	}
	got := s.call(key, 5, info[0], 0)
	if got == nil {
		return 0, false
	}
	data, kind := got[48:48+info[0]], string(binary.BigEndian.AppendUint32(nil, info[1]))
	switch {
	case kind == "flt " && len(data) == 4:
		return float64(math.Float32frombits(binary.LittleEndian.Uint32(data))), true
	case strings.HasPrefix(kind, "ui") && len(data) <= 8:
		v := 0.0
		for _, b := range data {
			v = v*256 + float64(b)
		}
		return v, true
	}
	return 0, false
}

// feel: degrees of the processor (mean, hottest spot), the fastest fan now and at most; nil where the Mac has no such sensor.
func (s *smc) feel() (temp, spot, fan, full *float64) {
	sum, n, top := 0.0, 0.0, 0.0
	for _, name := range s.hot {
		if v, ok := s.read(name); ok && v > 10 && v < 130 {
			sum, n, top = sum+v, n+1, max(top, v)
		}
	}
	if n > 0 {
		mean := math.Round(sum / n)
		top = math.Round(top)
		temp, spot = &mean, &top
	}
	higher := func(old *float64, name string) *float64 {
		if v, ok := s.read(name); ok && (old == nil || v > *old) {
			v = math.Round(v)
			return &v
		}
		return old
	}
	fans, _ := s.read("FNum")
	for i := range int(fans) {
		fan, full = higher(fan, fmt.Sprintf("F%dAc", i)), higher(full, fmt.Sprintf("F%dMx", i))
	}
	return
}
