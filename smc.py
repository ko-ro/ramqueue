"""Fans and temperatures from the sensors of the Mac (AppleSMC through IOKit). Reads only, needs no admin rights."""
import ctypes, struct

_io = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
_c = ctypes.CDLL(None)
_io.IOServiceMatching.restype = ctypes.c_void_p
_io.IOServiceGetMatchingService.argtypes = [ctypes.c_uint, ctypes.c_void_p]
_io.IOConnectCallStructMethod.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t)]


class SMC:
    def __init__(self):
        service, self.port, self.info = _io.IOServiceGetMatchingService(0, _io.IOServiceMatching(b"AppleSMC")), ctypes.c_uint(), {}
        if not service or _io.IOServiceOpen(service, ctypes.c_uint.in_dll(_c, "mach_task_self_"), 0, ctypes.byref(self.port)):
            raise OSError("no AppleSMC")

    def _call(self, key, command, size=0, index=0):
        """One 80-byte SMCParamStruct there and back: key at 0, size and type at 28, result at 40, command at 42, index at 44, data at 48."""
        ask = bytearray(80)
        struct.pack_into("<I", ask, 0, key)
        struct.pack_into("<I", ask, 28, size)
        ask[42] = command
        struct.pack_into("<I", ask, 44, index)
        got, n = ctypes.create_string_buffer(80), ctypes.c_size_t(80)
        if _io.IOConnectCallStructMethod(self.port, 2, bytes(ask), 80, got, ctypes.byref(n)) or got.raw[40]:
            return None
        return got.raw

    def read(self, name):
        key = int.from_bytes(name.encode(), "big")
        if name not in self.info:
            got = self._call(key, 9)
            self.info[name] = got and (struct.unpack_from("<I", got, 28)[0], struct.unpack_from("<I", got, 32)[0].to_bytes(4, "big"))
        if not self.info[name]:
            return None
        size, kind = self.info[name]
        got = self._call(key, 5, size)
        if not got:
            return None
        data = got[48:48 + size]
        return struct.unpack("<f", data)[0] if kind == b"flt " else int.from_bytes(data, "big") if kind[:2] == b"ui" else None

    def names(self):
        for i in range(int(self.read("#KEY") or 0)):
            got = self._call(0, 8, index=i)
            if got:
                yield struct.unpack_from("<I", got, 0)[0].to_bytes(4, "big").decode("latin1")
