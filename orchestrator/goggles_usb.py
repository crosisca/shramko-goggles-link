"""USB transport for the DJI Goggles 3 DUML link.

The one thing this module has to do on a stock (not yet enabled) pair of goggles is to send a
short DUML command over the bulk interface MI_04 (endpoints 0x04 OUT / 0x85 IN). On Windows
that interface can sit on several different drivers depending on what the PC has seen before,
and every one of them is supported here:

  libusb0_device   DJI Assistant 2 from August 2023 on (driver pack 5.x, libusb0_device.dll)
  libusb0_dji      older DJI Assistant 2 (driver pack 4.x, libusb0_dji.dll)
  libusb0          stock libusb-win32 (for example installed with Zadig)
  WINUSB           Microsoft's in-box WinUSB (Zadig, or bound by this program on a PC that has
                   no DJI software at all - see winpnp.bind_winusb)
  (none)           no driver yet -> NoDriver, the launcher binds WinUSB and comes back

detect()  - read-only handshake, returns model + firmware (does NOT change state)
enable()  - run the adb-enable plan (temporary root; the goggles re-enumerate)

DUML handshake/enable flow ported from grom-labs/toolya cli/src/usb.rs (AGPL-3.0). The device
structure of DJI's libusb0 fork follows Ammaar-Alam/goggles-bridge usb_transport.py (GPL-3.0).
"""
import ctypes as C
import os
import sys
import time

import device_profiles
import duml

DRAIN_MS = 200
HS_MS = 300
SCAN_MS = 150
ENABLE_WAIT_MS = 5000
EP_OUT = 0x04
EP_IN = 0x85
DUML_MI = 4


class NotConnected(RuntimeError):
    """The goggles are not on USB at all."""


class NoDriver(RuntimeError):
    """The goggles are connected but the DUML interface has no usable driver.

    verdict: device_profiles.classify_usb verdict of the device it was raised for ('zv902' or
    'unknown'; open never raises it for 'not_zv902'). A driver may be set up only for those."""

    def __init__(self, instance_id, why, verdict='unknown'):
        RuntimeError.__init__(self, why)
        self.instance_id = instance_id
        self.verdict = verdict


class NotGoggles3(RuntimeError):
    """The only DJI device on USB is known from PnP data as another model: it is not opened, no
    packet and no driver change goes to it (device-safety rule 2)."""

    def __init__(self, bus_name, code):
        RuntimeError.__init__(self, 'DJI device %s is not a Goggles 3' % (bus_name or '2CA3:0020'))
        self.bus_name, self.code = bus_name, code


class UsbBusy(RuntimeError):
    """Another program (DJI Assistant 2, usually) holds the DUML interface."""


class UsbGone(RuntimeError):
    """The device went away mid-transfer - what a successful enable looks like."""


class UsbTimeout(RuntimeError):
    """A libusb-1.0 write timed out: the packet did not go out. NOT a disconnect (#12, JF-Belanger).
    Raised only by Libusb1Link (macOS / Linux); no Windows link raises it."""


def _is_timeout(e):
    """Is this PyUSB error a timeout? libusb-1.0 reports one as USBTimeoutError, backend code -7
    (LIBUSB_ERROR_TIMEOUT), errno 60 on macOS / 110 on Linux, or the text "Operation timed out"."""
    import usb.core
    tt = getattr(usb.core, 'USBTimeoutError', None)
    if tt is not None and isinstance(e, tt):
        return True
    if getattr(e, 'errno', None) in (110, 60):
        return True
    if getattr(e, 'backend_error_code', None) in (-116, -7):
        return True
    msg = str(e).lower()
    return 'timeout' in msg or 'timed out' in msg


# ---------------------------------------------------------------------------------------------
# Link 1: libusb-win32 family (DJI's two forks and the stock one) through PyUSB's libusb0 backend
# ---------------------------------------------------------------------------------------------

def _system32(name):
    for root in (os.environ.get('SystemRoot'), r'C:\Windows'):
        if root:
            p = os.path.join(root, 'System32', name)
            if os.path.isfile(p):
                return p
    return None


def libusb0_dlls():
    """The libusb0-family DLLs present on this PC, newest driver family first."""
    out = []
    for name in ('libusb0_device.dll', 'libusb0_dji.dll', 'libusb0.dll'):
        p = _system32(name)
        if p:
            out.append(p)
    return out


def _libusb0_backend(dll):
    """PyUSB libusb0 backend on `dll`, tolerant of DJI's changed device structure.

    Stock libusb-win32 lays the device out as next, prev, filename[512], bus, descriptor...
    DJI's 64-bit fork inserts a 512-byte `location` after `filename`. Which one a given DLL
    uses is detected per device: the `bus` back-pointer must equal the bus we came from.
    """
    import usb.backend.libusb0 as L
    L._lib = None                       # one DLL per call: let get_backend load `dll`
    if L.get_backend(find_library=lambda _n: dll) is None:
        raise RuntimeError('cannot load %s' % dll)
    lib = L._lib

    class DjiDevice(C.Structure):
        _pack_ = 1
    DjiDevice._fields_ = [
        ('next', C.POINTER(DjiDevice)), ('prev', C.POINTER(DjiDevice)),
        ('filename', C.c_char * 512), ('location', C.c_char * 512),
        ('bus', C.POINTER(L._usb_bus)), ('descriptor', L._usb_device_descriptor),
        ('config', C.POINTER(L._usb_config_descriptor)), ('dev', C.c_void_p),
        ('devnum', C.c_uint8), ('num_children', C.c_uint8),
        ('children', C.POINTER(C.POINTER(DjiDevice))),
    ]
    lib.usb_open.argtypes = [C.c_void_p]
    layout = {'name': None}

    class Backend(L._LibUSB):
        def enumerate_devices(self):
            L._check(lib.usb_find_busses())
            L._check(lib.usb_find_devices())
            bus = lib.usb_get_busses()
            while bool(bus):
                bus_addr = C.addressof(bus[0])
                dev = bus[0].devices
                while bool(dev):
                    raw = C.addressof(dev[0])
                    if C.c_void_p.from_address(raw + 16 + 512).value == bus_addr:
                        layout['name'] = 'stock'
                        yield dev[0]
                    elif C.c_void_p.from_address(raw + 16 + 1024).value == bus_addr:
                        layout['name'] = 'dji'
                        yield C.cast(dev, C.POINTER(DjiDevice))[0]
                    else:
                        raise RuntimeError('unknown device layout in %s' % dll)
                    dev = dev[0].next
                bus = bus[0].next

        def open_device(self, dev):
            return L._check(lib.usb_open(C.cast(C.pointer(dev), C.c_void_p)))

    be = Backend()
    be.shramko_layout = layout
    return be


class Libusb0Link:
    kind = 'libusb0'
    # Is the link tied to the chosen device? True by default: a libusb-1.0 link (Libusb1Link of
    # _open_libusb1) sits on the device chosen from its own descriptors. Only _libusb0_links (Windows,
    # one node per interface) sets it per node: False unless the node reported the chosen bus name, and
    # then the link never inherits the PnP 'zv902' mark (review F1, R2-1).
    bus_proven = True

    def __init__(self, dev, iface, ep_out, ep_in, dll):
        self.dev, self.iface, self.ep_out, self.ep_in, self.dll = dev, iface, ep_out, ep_in, dll
        self.label = '%s iface %d' % (os.path.basename(dll), iface)

    def open(self):
        import usb.core
        import usb.util
        try:
            usb.util.claim_interface(self.dev, self.iface)
        except usb.core.USBError as e:
            s = str(e).lower()
            if 'in use' in s or 'busy' in s or 'denied' in s:
                raise UsbBusy(str(e).strip())
            raise

    def close(self):
        import usb.core
        import usb.util
        try:
            usb.util.release_interface(self.dev, self.iface)
        except (usb.core.USBError, OSError):
            pass

    def write(self, data, timeout_ms=500):
        import usb.core
        try:
            self.dev.write(self.ep_out, data, timeout=timeout_ms)
        except usb.core.USBError as e:
            raise UsbGone(str(e).strip())

    def read(self, length=65536, timeout_ms=HS_MS):
        import usb.core
        try:
            return bytes(self.dev.read(self.ep_in, length, timeout=timeout_ms))
        except usb.core.USBError as e:
            # A read timeout just means "nothing yet". errno is 110 on Linux but 60 on macOS
            # ("Operation timed out"), so check the exception type and both wordings.
            msg = str(e).lower()
            if (isinstance(e, getattr(usb.core, 'USBTimeoutError', ())) or e.errno in (60, 110)
                    or 'timeout' in msg or 'timed out' in msg
                    or getattr(e, 'backend_error_code', None) in (-116, -7)):
                return b''
            raise UsbGone(str(e).strip())


class Libusb1Link(Libusb0Link):
    """macOS / Linux: one interface on PyUSB's libusb-1.0 backend, made only by Goggles._open_libusb1
    (never on Windows). A write that timed out raises UsbTimeout, not UsbGone: on a Mac (errno 60, seen
    live in #12) such a write was taken for the goggles leaving USB, i.e. for a successful enable."""
    kind = 'libusb1'

    def write(self, data, timeout_ms=500):
        import usb.core
        try:
            self.dev.write(self.ep_out, data, timeout=timeout_ms)
        except usb.core.USBError as e:
            if _is_timeout(e):
                raise UsbTimeout(str(e).strip()) from None
            raise UsbGone(str(e).strip())


STRING_SCAN = 16     # string descriptor indices searched for the bus name on a libusb0 node
STRING_MS = 200      # control timeout of one string request during the scan (a DJI device answers in ~1 ms)
NODE_SCAN_S = 1.0    # total time the scan may spend on one libusb0 node
SCAN_S = 3.0         # total time the scan may spend on all nodes in one _libusb0_links call ...
FIRST_REQUESTS = 2   # ... except each node's first requests (iProduct, index 2), never cut by a time limit
_clock = time.monotonic


class _Timeout(Exception):
    """A string request of the scan timed out: the device does not answer strings (now)."""


def _string_of(dev, index):
    """String descriptor `index` of a PyUSB device (a standard GET_DESCRIPTOR, no DUML), or None.
    Raises _Timeout when the request timed out."""
    import usb.core
    import usb.util
    try:
        return usb.util.get_string(dev, index)
    except usb.core.USBError as e:
        msg = str(e).lower()
        if (isinstance(e, getattr(usb.core, 'USBTimeoutError', ())) or e.errno in (60, 110)
                or 'timeout' in msg or 'timed out' in msg):
            raise _Timeout(str(e)) from None
        return None
    except Exception:  # noqa: BLE001 - missing or unreadable string: the caller decides
        return None


def _node_bus_name(dev, bus_name, deadline=None):
    """Does the physical device behind libusb0 node `dev` report `bus_name` as a string? True / False /
    None (unknown: no string readable, or the scan was cut short by a timeout or the time limit).

    DJI's libusb0_device driver gives each bulk interface its own node and rewrites the device
    descriptor's iProduct of that node to the interface's iInterface ('BULK Interface', indices
    11..15 on Goggles 3, usb-diag 03.12.2026). String requests still reach the device, whose
    string table carries its real product string = the PnP bus name ('Goggles3-<serial>' at index
    2). So the node is matched when the device itself reports the chosen bus name in full, never by
    serial (Goggles 3 and Integra share it) and never as "the only node".

    Bounded (review F2): each request has a STRING_MS timeout, the first timeout ends the node's
    scan, and the node may take at most NODE_SCAN_S (and never past `deadline`). The order asks the
    iProduct index first, then index 2 (where the Goggles 3 keep their product string), then the rest.
    The time limits never take a node's first FIRST_REQUESTS requests (review r2 minor): slow nodes of
    another DJI device cannot use up the shared `deadline` before the chosen device's nodes are asked."""
    want = (bus_name or '').strip().lower()
    end = _clock() + NODE_SCAN_S
    if deadline is not None:
        end = min(end, deadline)
    readable = False
    order = [dev.iProduct] if dev.iProduct else []
    order += [i for i in [2] + list(range(1, STRING_SCAN)) if i != dev.iProduct]
    order = list(dict.fromkeys(order))
    old_timeout = getattr(dev, 'default_timeout', None)
    try:
        if old_timeout is not None:
            dev.default_timeout = STRING_MS
        for n, index in enumerate(order):
            if n >= FIRST_REQUESTS and _clock() >= end:
                return None
            try:
                got = _string_of(dev, index)
            except _Timeout:
                return None
            if got is None:
                continue
            readable = True
            if want and got.strip().lower() == want:
                return True
    finally:
        if old_timeout is not None:
            dev.default_timeout = old_timeout
    return False if readable else None


def libusb1_backend():
    """PyUSB's libusb-1.0 backend on macOS / Linux: the system library first (Homebrew, apt), else the one in
    the libusb-package wheel (`python3 -m pip install libusb-package`), so a Mac without Homebrew works with no
    DYLD_LIBRARY_PATH. None when neither loads: usb.core.find then raises its own NoBackendError, as before."""
    import usb.backend.libusb1 as libusb1
    backend = libusb1.get_backend()
    if backend is not None:
        return backend
    try:
        import libusb_package
    except ImportError:
        return None
    return libusb1.get_backend(find_library=libusb_package.find_library)


def _desc_tag(intf):
    """Interface tag (as winpnp.iface_tag) from a USB interface descriptor."""
    triple = (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol)
    if intf.bInterfaceClass == 0xE0 or triple in ((0x02, 0x02, 0xFF), (0xEF, 0x04, 0x01)):
        return 'rndis'
    if intf.bInterfaceClass == 0x08:
        return 'storage'
    if triple == (0xFF, 0x42, 0x01):
        return 'adb'
    if intf.bInterfaceClass in (0x02, 0x0A):
        return 'serial'
    return 'bulk'


def _libusb0_links(dll, wanted, bus_name='', strict=False):
    """Links for every (ep_out, ep_in) pair in `wanted` found through `dll`. Also the summary.

    libusb0 names its nodes \\\\.\\libusb0-NNNN, not by PnP instance id, so a node is mapped to the
    chosen device by a string the device reports that equals the PnP bus name of the device
    pick_device chose (_node_bus_name: the product string, which DJI's driver hides behind the
    interface name). Never by USB serial: the Goggles 3 and the Integra report the same serial
    string, and Windows gives the serial-based instance id to whichever enumerates first
    (train-1-fix D9). With `strict` (more than one DJI device on USB) a node that does not report
    the bus name is left alone; with one DJI device a node whose answer is unknown (no readable
    string, scan cut short) is accepted, but its link has bus_proven False: Goggles._mark does not
    give it the PnP 'zv902' mark, so it gets the identity request first (review F1). The whole scan
    is bounded by SCAN_S."""
    import usb.core
    be = _libusb0_backend(dll)
    devices = list(usb.core.find(find_all=True, idVendor=duml.VID, idProduct=duml.PID, backend=be) or [])
    links, summary, adb = [], [], False
    deadline = _clock() + SCAN_S
    # On Windows each bulk interface is its own libusb device node with a single interface.
    for dev in devices:
        hit = None
        if bus_name or strict:
            hit = _node_bus_name(dev, bus_name, deadline) if bus_name else False
            if not hit and (strict or hit is False):
                continue
        try:
            cfg = dev.get_active_configuration()
        except usb.core.USBError:
            continue
        for intf in cfg:
            addrs = {ep.bEndpointAddress for ep in intf}
            sig = '%d %02x/%02x/%02x eps=%s' % (
                intf.bInterfaceNumber, intf.bInterfaceClass, intf.bInterfaceSubClass,
                intf.bInterfaceProtocol, sorted('%#04x' % e for e in addrs))
            if sig not in summary:
                summary.append(sig)
            if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) == (0xFF, 0x42, 0x01):
                adb = True
            for ep_out, ep_in in wanted:
                if ep_out in addrs and ep_in in addrs:
                    link = Libusb0Link(dev, intf.bInterfaceNumber, ep_out, ep_in, dll)
                    link.bus_proven = hit is True   # explicit per node: the class default is True
                    links.append(link)
    return links, summary, adb, len(devices), be.shramko_layout['name']


# ---------------------------------------------------------------------------------------------
# Link 2: Microsoft WinUSB through winusb.dll
# ---------------------------------------------------------------------------------------------

class WinUsbLink:
    kind = 'winusb'
    _GONE = (22, 31, 433, 995, 1167, 6, 55)   # bad command, gen failure, no device, aborted, not connected...

    def __init__(self, path, ep_out=EP_OUT, ep_in=EP_IN):
        self.path, self.ep_out, self.ep_in = path, ep_out, ep_in
        self.iface = DUML_MI
        self.label = 'WinUSB iface %d' % DUML_MI
        self.h = None
        self.wh = C.c_void_p()
        self._timeouts = {}
        k32 = C.WinDLL('kernel32', use_last_error=True)
        k32.CreateFileW.restype = C.c_void_p
        k32.CreateFileW.argtypes = [C.c_wchar_p, C.c_uint32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_uint32,
                                    C.c_void_p]
        k32.CloseHandle.argtypes = [C.c_void_p]
        self.k32 = k32
        w = C.WinDLL('winusb', use_last_error=True)
        w.WinUsb_Initialize.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
        w.WinUsb_Free.argtypes = [C.c_void_p]
        w.WinUsb_SetPipePolicy.argtypes = [C.c_void_p, C.c_ubyte, C.c_uint32, C.c_uint32, C.c_void_p]
        w.WinUsb_WritePipe.argtypes = [C.c_void_p, C.c_ubyte, C.c_char_p, C.c_uint32, C.POINTER(C.c_uint32),
                                       C.c_void_p]
        w.WinUsb_ReadPipe.argtypes = [C.c_void_p, C.c_ubyte, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32),
                                      C.c_void_p]
        self.w = w

    def open(self):
        h = self.k32.CreateFileW(self.path, 0xC0000000, 0x3, None, 3, 0x40000080, None)
        if not h or h == C.c_void_p(-1).value:
            err = C.get_last_error()
            if err in (5, 32):
                raise UsbBusy('the goggles USB link is open in another program (Windows error %d)' % err)
            raise OSError('cannot open the goggles USB link: Windows error %d' % err)
        self.h = h
        if not self.w.WinUsb_Initialize(h, C.byref(self.wh)):
            err = C.get_last_error()
            self.close()
            if err in (5, 32):
                raise UsbBusy('the goggles USB link is open in another program (Windows error %d)' % err)
            raise OSError('WinUsb_Initialize failed: Windows error %d' % err)

    def close(self):
        if self.wh:
            self.w.WinUsb_Free(self.wh)
            self.wh = C.c_void_p()
        if self.h:
            self.k32.CloseHandle(self.h)
            self.h = None
        self._timeouts = {}

    def _timeout(self, ep, ms):
        if self._timeouts.get(ep) != ms:
            v = C.c_uint32(int(ms))
            self.w.WinUsb_SetPipePolicy(self.wh, ep, 0x03, 4, C.byref(v))   # PIPE_TRANSFER_TIMEOUT
            self._timeouts[ep] = ms

    def write(self, data, timeout_ms=500):
        self._timeout(self.ep_out, timeout_ms)
        n = C.c_uint32(0)
        if not self.w.WinUsb_WritePipe(self.wh, self.ep_out, bytes(data), len(data), C.byref(n), None):
            raise UsbGone('write failed: Windows error %d' % C.get_last_error())

    def read(self, length=65536, timeout_ms=HS_MS):
        self._timeout(self.ep_in, timeout_ms)
        buf = C.create_string_buffer(length)
        n = C.c_uint32(0)
        if self.w.WinUsb_ReadPipe(self.wh, self.ep_in, buf, length, C.byref(n), None):
            return buf.raw[:n.value]
        err = C.get_last_error()
        if err == 121:            # ERROR_SEM_TIMEOUT
            return buf.raw[:n.value]
        raise UsbGone('read failed: Windows error %d' % err)


# ---------------------------------------------------------------------------------------------

class Goggles:
    def __init__(self, links, iface_summary=(), adb_mode=False, driver='', n_devices=0):
        self.links = links
        self.pipes = links                  # old name, kept for callers
        self.iface_summary = list(iface_summary)
        self.adb_mode = adb_mode
        self.driver = driver                # human-readable: which driver/DLL carries the link
        self.devices = [None] * n_devices

    @staticmethod
    def _mark(links, code, verdict, bus_name):
        """Put the PnP / descriptor classification on every link (read by _classify).

        'zv902' goes only to a link tied to the chosen device: a WinUSB link (no bus_proven attribute,
        found by the instance id), a libusb-1.0 Libusb1Link (class default bus_proven True, found by the
        device's descriptors) or a libusb0 link whose node reported the bus name (bus_proven set by
        _libusb0_links). Any other link gets None = unknown: identity request first (review F1)."""
        if verdict == 'zv902':
            mark = 'zv902'
        elif verdict == 'not_zv902':
            mark = code or 'pnp:%s' % (bus_name or 'unknown DJI device')
        else:
            mark = None
        for link in links:
            proven = getattr(link, 'bus_proven', True)
            link.model_code = mark if (mark != 'zv902' or proven) else None
        return links

    @classmethod
    def open(cls, bus_name=None, port=None):
        """Open the DUML link of one DJI device whatever driver it is on. Raises NotConnected / NoDriver.

        The device is chosen from PnP data before anything is opened (winpnp.pick_device; on
        macOS/Linux from USB descriptors): `bus_name` / `port` (--goggles) or the one known as
        Goggles 3. Raises device_profiles.TwoGoggles when two Goggles 3 are on USB and none is named.
        Every link carries model_code from that classification ('zv902', another model, or None
        = unknown: it gets only the identity request)."""
        plan_ports = duml.enable_plan()['ports']
        wanted = {(p.ep_out, p.ep_in | 0x80) for p in plan_ports}
        if sys.platform != 'win32':
            return cls._open_libusb1(wanted, bus_name, port)
        import winpnp
        all_nodes = winpnp.usb_nodes()
        dev = winpnp.pick_device(all_nodes, bus_name, port)
        if dev is None:
            raise NotConnected('goggles not found (VID 0x2CA3 PID 0x0020) - plugged in?')
        nodes = dev['nodes']
        n_dji = sum(1 for d in winpnp.dji_devices(all_nodes))
        if dev['verdict'] == 'not_zv902':
            raise NotGoggles3(dev['bus_name'], dev['code'])
        if winpnp.mode(nodes) == 'adb':
            return cls([], adb_mode=True, driver='adb', n_devices=1)
        try:
            g = cls._open_windows(nodes, wanted, dev['bus_name'], n_dji > 1)
        except NoDriver as e:
            e.verdict = dev['verdict']
            raise
        cls._mark(g.links, dev['code'], dev['verdict'], dev['bus_name'])
        return g

    @classmethod
    def _open_windows(cls, nodes, wanted, bus_name, strict):
        """WinUSB: the interface path is looked up by the instance id of the chosen MI_04 node (a child
        of the chosen device, whatever id Windows gave the parent). libusb0: a node is matched when
        one of the device's strings 1..15 equals the PnP bus name (_node_bus_name, bounded scan),
        never by serial; with one DJI device a node with unknown strings is accepted unproven
        (no 'zv902' mark, identity first), with two it is skipped (see _libusb0_links)."""
        import winpnp
        node = next((n for n in nodes if n['mi'] == DUML_MI), None)
        if node is None:
            raise NoDriver(None, 'the goggles are on USB but their control interface (MI_04) is missing')
        service = (node['service'] or '').lower()
        if service == 'winusb':
            guids = winpnp.interface_guids(node['id'])
            for g in guids:
                path = winpnp.interface_path(g, node['id'])
                if path:
                    return cls([WinUsbLink(path)], ['4 via WinUSB %s' % g], driver='WinUSB', n_devices=1)
            raise NoDriver(node['id'], 'WinUSB is on the control interface but publishes no usable interface GUID')
        if service.startswith('libusb0'):
            # The DLL carries the same name as the driver service (libusb0_device / libusb0_dji / libusb0).
            dlls = [d for d in [_system32(service + '.dll')] if d] + \
                   [d for d in libusb0_dlls() if os.path.basename(d).lower() != service + '.dll']
            errors = []
            for dll in dlls:
                try:
                    links, summary, adb, n, layout = _libusb0_links(dll, wanted, bus_name, strict)
                except Exception as e:  # noqa: BLE001 - try the next DLL
                    errors.append('%s: %s' % (os.path.basename(dll), e))
                    continue
                if links or adb:
                    return cls(links, summary, adb_mode=adb,
                               driver='%s (%s layout)' % (os.path.basename(dll), layout), n_devices=n)
                errors.append('%s: no goggles interface found (%d device node(s))' % (os.path.basename(dll), n))
            raise NoDriver(node['id'], 'driver %s is installed but its library does not reach the goggles: %s'
                           % (service, '; '.join(errors) or 'no %s.dll in System32' % service))
        if not service or node['problem']:
            raise NoDriver(node['id'], 'no USB driver on the control interface yet (problem %d)' % node['problem'])
        raise NoDriver(node['id'], 'unsupported driver "%s" on the control interface' % node['service'])

    @classmethod
    def _open_libusb1(cls, wanted, bus_name=None, port=None):
        """Linux / macOS: PyUSB's default libusb-1.0 backend, one device with all interfaces.

        The device is chosen and classified from its USB descriptors (product string, interface
        classes) before any DUML packet, like pick_device does from PnP data on Windows."""
        import usb.core
        import usb.util
        devices = list(usb.core.find(find_all=True, idVendor=duml.VID, idProduct=duml.PID,
                                     backend=libusb1_backend()) or [])
        if not devices:
            raise NotConnected('goggles not found (VID 0x2CA3 PID 0x0020) - plugged in?')

        bus_name = bus_name or os.environ.get('SHRAMKO_GOGGLES')
        found = []
        for dev in devices:
            try:
                product = usb.util.get_string(dev, dev.iProduct) if dev.iProduct else ''
            except Exception:  # noqa: BLE001
                product = ''
            tags = {}
            for intf in dev.get_active_configuration():
                tags[intf.bInterfaceNumber] = _desc_tag(intf)
            where = f'{dev.bus}-{".".join(str(p) for p in (dev.port_numbers or ()))}'
            code, verdict = device_profiles.classify_usb(product, tags)
            if (bus_name and bus_name.lower() not in (product or '').lower()) or (port and port != where):
                continue
            found.append((dev, code, verdict, product))
        g3 = [f for f in found if f[2] == 'zv902']
        if len(g3) > 1 and not (bus_name or port):
            raise device_profiles.TwoGoggles(f'{f[3]} at {f[0].bus}-{f[0].address}' for f in g3)
        order = g3 or [f for f in found if f[2] == 'unknown'] or found
        if not order:
            raise NotConnected(f'the chosen goggles ({bus_name or port}) are not on USB')
        chosen, code, verdict, product = order[0]

        links, summary, adb = [], [], False
        for dev in [chosen]:
            for intf in dev.get_active_configuration():
                addrs = {ep.bEndpointAddress for ep in intf}
                summary.append('%d %02x/%02x/%02x' % (intf.bInterfaceNumber, intf.bInterfaceClass,
                                                       intf.bInterfaceSubClass, intf.bInterfaceProtocol))
                if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) == (0xFF, 0x42, 0x01):
                    adb = True
                for ep_out, ep_in in wanted:
                    if ep_out in addrs and ep_in in addrs:
                        links.append(Libusb1Link(dev, intf.bInterfaceNumber, ep_out, ep_in, 'libusb-1.0'))
        # Try the links in the plan's order (MI_04 first, MI_01 as a fallback), as Windows does, not in
        # interface order: on Goggles 3 interface 1 never answers a handshake and its timeouts cost ~17 s
        # in detect() and again in enable() before interface 4 answers in about 2 s.
        rank = {(p.ep_out, p.ep_in | 0x80): i for i, p in enumerate(duml.enable_plan()['ports'])}
        links.sort(key=lambda link: (rank.get((link.ep_out, link.ep_in), len(rank)), link.iface))
        cls._mark(links, code, verdict, product)
        return cls(links, summary, adb_mode=adb, driver='libusb-1.0', n_devices=1)

    # ---- low level -------------------------------------------------------
    def _drain(self, link):
        for _ in range(15):
            if not link.read(65536, DRAIN_MS):
                break

    def _handshake(self, link, plan):
        blob = bytearray()
        for i, pkt in enumerate(plan['handshake']):
            try:
                link.write(pkt)
            except (UsbGone, UsbTimeout):
                break
            time.sleep(0.05 if i < plan['init_count'] else 0.06)
            data = link.read(65536, HS_MS)
            if data:
                blob.extend(data)
                if plan['expect'] in blob:
                    return bytes(blob)
        for _ in range(20):
            data = link.read(65536, HS_MS)
            if data:
                blob.extend(data)
                if plan['expect'] in blob:
                    return bytes(blob)
        return bytes(blob)

    def _each_open_link(self):
        """Yield every link that could be opened. Raises UsbBusy when all of them are held elsewhere."""
        busy, opened = None, 0
        for link in self.links:
            try:
                link.open()
            except UsbBusy as e:
                busy = e
                continue
            except Exception:  # noqa: BLE001
                continue
            opened += 1
            try:
                yield link
            finally:
                link.close()
        if not opened and busy is not None:
            raise busy

    def _classify(self, link):
        """Model code of the node behind `link`; sends nothing if it is already known.

        A node not known as zv902 gets exactly one identity request (00/ff) and nothing else
        (device-safety rule 2); the reply names the model ('E3T ZV90x'). No reply -> None.
        A 'zv902' mark on a link not tied to the chosen device (bus_proven False) is not trusted."""
        code = getattr(link, 'model_code', None)
        if getattr(link, 'identity_asked', False):
            return code
        if code and (code != 'zv902' or getattr(link, 'bus_proven', True)):
            return code
        link.identity_asked = True
        link.write(duml.identity_pkt())
        blob = bytearray()
        for _ in range(4):
            data = link.read(65536, HS_MS)
            if not data:
                break
            blob.extend(data)
            code = duml.parse_identity(blob)
            if code:
                break
        link.model_code = code
        return code

    @staticmethod
    def _refused(link, code):
        prof = device_profiles.lookup(code)
        return {'model': prof.name, 'device_id': code, 'firmware': None, 'adb': False, 'refused': True,
                'why': prof.why, 'handshake_ok': False, 'iface': getattr(link, 'iface', None)}

    # ---- public ----------------------------------------------------------
    def detect(self):
        """Handshake each zv902 link, return dict(model, device_id, firmware).

        Links not known as zv902 get only the identity request; if they are not zv902 the result
        carries refused=True and nothing else is sent to them."""
        plan = duml.enable_plan()
        if self.adb_mode:
            return dict(model=None, device_id=None, firmware=None, adb=True,
                        note='ADB already enabled (Android interface present)')
        last = dict(model=None, device_id=None, firmware=None, adb=False, note=None)
        refused = None
        for link in self._each_open_link():
            try:
                self._drain(link)
                code = self._classify(link)
                if code != 'zv902':
                    if code:
                        refused = self._refused(link, code)
                    continue
                blob = self._handshake(link, plan)
            except (UsbGone, UsbTimeout):
                continue
            dev_id, fw = duml.parse_version(blob)
            if dev_id or fw:
                last = dict(model=duml.model_name(dev_id), device_id=dev_id, firmware=fw,
                            adb=False, iface=link.iface, ep=hex(link.ep_out),
                            handshake_ok=plan['expect'] in blob, raw_len=len(blob))
                if plan['expect'] in blob:
                    return last
        if refused and not last.get('handshake_ok'):
            return refused
        return last

    def enable(self, log=print):
        """Run the adb-enable plan on the live DUML link of a zv902 node. Returns True on success."""
        plan = duml.enable_plan()
        for link in self._each_open_link():
            try:
                self._drain(link)
                code = self._classify(link)
                if code != 'zv902':
                    log(f'{link.label}: not DJI Goggles 3 ({code or "no identity"})'
                        ' - nothing sent but the identity request')
                    continue
                blob = self._handshake(link, plan)
            except (UsbGone, UsbTimeout):
                continue
            if plan['expect'] not in blob:
                log('%s: no answer to the handshake' % link.label)
                continue
            dev_id, fw = duml.parse_version(blob)
            log('handshake ok (%s) device %s fw %s' % (link.label, dev_id, fw))
            if not device_profiles.lookup(dev_id).service_mode_allowed:
                log(f'{link.label}: handshake names {dev_id} - service mode refused')
                continue
            return self._run_enable(link, plan, log)
        raise RuntimeError('the goggles did not answer on USB (%s)' % ('; '.join(self.iface_summary) or self.driver))

    def _run_enable(self, link, plan, log):
        time.sleep(0.2)
        try:
            self._drain(link)
        except UsbGone:
            return True
        log('enabling service mode (cmd_id 0x64)...')
        if self._send_and_wait(link, plan['enable'], ENABLE_WAIT_MS, log):
            return True
        if os.environ.get(duml.DEV_SCAN_ENV) != '1' or getattr(link, 'model_code', None) != 'zv902':
            log('cmd_id 0x64 did not switch')
            return False
        log(f'cmd_id 0x64 did not switch - developer scan 0x65-0x6F ({duml.DEV_SCAN_ENV}=1)...')
        for pkt in duml.dev_scan_candidates():
            cid = pkt[10]
            try:
                link.write(pkt)
            except UsbTimeout:
                continue
            except UsbGone:
                log('service mode enabled by cmd_id 0x%02x' % cid)
                return True
            for _ in range(8):
                try:
                    r = link.read(1024, SCAN_MS)
                except UsbGone:
                    log('service mode enabled by cmd_id 0x%02x' % cid)
                    return True
                if r and len(r) >= 11 and r[8] == 0xC0 and r[10] == cid:
                    break
                if not r:
                    break
            time.sleep(0.2)
        return False

    def _send_and_wait(self, link, pkt, wait_ms, log):
        try:
            link.write(pkt)
        except UsbTimeout:
            log('cmd_id 0x%02x was not sent (USB write timed out)' % pkt[10])
            return False
        except UsbGone:
            log('service mode enabled by cmd_id 0x%02x' % pkt[10])
            return True
        deadline = time.monotonic() + wait_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                link.read(1024, SCAN_MS)
            except UsbGone:
                log('service mode enabled by cmd_id 0x%02x' % pkt[10])
                return True
        return False


def _find_dji_dll():
    """Kept for the self-check: the first libusb0-family DLL on this PC."""
    dlls = libusb0_dlls()
    if not dlls:
        raise RuntimeError('no DJI USB library in System32 (libusb0_device.dll / libusb0_dji.dll)')
    return dlls[0]


if __name__ == '__main__':
    if sys.platform == 'win32':
        import winpnp
        nodes = winpnp.list_goggles()
        print('PnP mode:', winpnp.mode(nodes))
        print(winpnp.describe(nodes))
    g = Goggles.open()
    print('driver:', g.driver)
    print('interfaces seen:')
    for s in g.iface_summary:
        print('  iface', s)
    print('duml links:', [lk.label for lk in g.links])
    print('detect:', g.detect())
