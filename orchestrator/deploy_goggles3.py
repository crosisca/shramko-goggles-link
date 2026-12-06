"""Deploy the Eyepiece receiver to a rooted DJI Goggles 3 and stream the PC screen.

Assumes ADB root is already enabled (see goggles_usb.enable()). Ports toolya's
natartos install flow (grom-labs/toolya cli/src/natartos.rs, selinux.rs, AGPL-3.0):
SELinux permissive via devmem, remount /vendor rw, push loader + mods + bridge,
enable mods, inject the loader into dji_glasses, start the bridge, adb forward.

Then runs ../eyepiece-pc/eyepiece_pc.py so the monitor appears in the goggles.

Verified live 2026-11-28 on DJI Goggles 3 fw 01.00.1400: ~100 fps, head tracking.
"""
import argparse
import hashlib
import ntpath
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
# In the dev tree, put the orchestrator and sender dirs on sys.path so the
# imports below (and in-process eyepiece_pc) resolve. Frozen builds find these
# as bundled top-level modules regardless of sys.path.
for _p in (str(HERE), str(REPO / 'eyepiece-pc')):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from _paths import resource_path, bundled_exe  # noqa: E402
import notices

DIST = Path(resource_path('goggles-mods/dist'))
SENDER = REPO / 'eyepiece-pc' / 'eyepiece_pc.py'  # dev reference; frozen calls run() in-process

# Physical address of the kernel's selinux_state per firmware build; the enforcing byte is at +1.
# 01.00.1400: verified live 2026-11-28/29 (table address and the structural search agree).
KNOWN_BUILDS = {'01.00.1400': 0x17b6648}
# Second address of the toolya table (core/src/contract.rs, toolya 0.0.1): neither its git log nor
# ours names the build it belongs to. Table, unverified: it is reported, never written.
UNVERIFIED_ADDRS = [0x17e6888]
# 4 bytes at selinux_state read as a 32-bit word: disabled=0, enforcing=1/0, checkreqprot=0, initialized=1.
SELINUX_ENFORCING = 0x01000100
SELINUX_PERMISSIVE = 0x01000000
# What this process did to SELinux; the watchdog's restore file and the stop's check use it (only the
# watchdog writes enforcing, round 5). 'blocked' is set after a read-back mismatch: from then on this
# process never writes /dev/mem again.
# selinux_wrote: this session owes the restore to enforcing (it wrote permissive, or found the goggles
# already permissive at a checked address). unrestorable: permissive at start, address not checkable.
SESSION = {'selinux_addr': None, 'selinux_wrote': False, 'blocked': False, 'receiver_started': False,
           'unrestorable': False, 'buttons': False,   # buttons: this session's bridge runs with -b
           'wd_cgroup': None,   # 'outside'/'inside'/'unknown': the watchdog's cpuacct group, last read (D7)
           'wd_cgroup_warned': False}   # an 'inside' was seen and warned in this process: no wait, no warning again
EP_PORT = 42420
BRIDGE_LOCAL = '0100007F:%04X' % EP_PORT     # 127.0.0.1:42420 as /proc/net/tcp writes it
TCP_LISTEN = '0A'                            # st column of a listening socket in /proc/net/tcp
MODS = ['hook_overlay.so', 'hook_menu.so', 'mod_zuim_eyepiece.so']
BRIDGE_REMOTE = '/vendor/natartos/apps/eyepiece/eyepiece_bridge'


NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
# No mDNS discovery: without it adb opens no network socket, so Windows Firewall has nothing to ask about.
ADB_ENV = dict(os.environ, ADB_MDNS='0')


def bridge_listening(tcp):
    """True when the /proc/net/tcp text `tcp` has the bridge's listening socket: local 127.0.0.1:42420
    in state LISTEN. The address alone is not enough: a connection to the bridge that just closed keeps
    the same local address (TIME_WAIT, CLOSE...) for up to a minute after the bridge is gone."""
    for line in (tcp if isinstance(tcp, str) else '').splitlines():
        f = line.split()
        if len(f) >= 4 and f[1] == BRIDGE_LOCAL and f[3] == TCP_LISTEN:
            return True
    return False


def wanted_bus_name():
    """Bus name chosen with --goggles <name as --selfcheck prints it> (env SHRAMKO_GOGGLES), or None.

    It is a bus name, not an adb serial: the serial inside it ('Goggles3-753XN9N702FSPF') is not
    what adb reports (987654321ABCDEF, shared with the Integra; G8 run 3, train-1-t1e)."""
    return os.environ.get('SHRAMKO_GOGGLES', '').strip() or None


PNP_LIST = os.name == 'nt'      # winpnp lists the USB bus only on Windows
NAME_NOT_CHECKED = ('Note: --goggles {want} cannot be checked against the USB devices on this system; the one '
                    'DJI Goggles 3 found over adb is used (two would be refused).')
_NAME_UNCHECKED_SAID = set()


def _could_be_goggles3(dev):
    """A bus device that may be a Goggles 3: named one, or a 'goggles' name PnP cannot classify."""
    return dev['verdict'] == 'zv902' or (dev['verdict'] == 'unknown' and dev['kind'] == 'goggles')


# macOS only (PR #13, kot-ezhva): an app started from Finder gets a bare PATH without Homebrew.
HOMEBREW_ADB = ('/opt/homebrew/bin/adb',      # Apple silicon
                '/usr/local/bin/adb')         # Intel


def find_adb(explicit=None):
    mac = HOMEBREW_ADB if sys.platform == 'darwin' else ()
    for c in [explicit, os.environ.get('SHRAMKO_ADB'), bundled_exe('adb.exe'),
              r'C:\dev\_tools\platform-tools\adb.exe', *mac, 'adb']:
        if not c:
            continue
        try:
            subprocess.run([c, 'version'], capture_output=True, check=True, env=ADB_ENV, creationflags=NO_WINDOW)
            return c
        except (OSError, subprocess.CalledProcessError):
            continue
    raise SystemExit('adb not found; set SHRAMKO_ADB or install platform-tools')


def _local_name(local):
    return ntpath.basename(str(local).replace('/', '\\')) or str(local)


def _no_local_folder(text, local):
    """`text` with every spelling of the local file's folder removed (adb's own stderr may quote the path)."""
    full = str(local)
    folder = ntpath.dirname(full.replace('/', '\\'))
    for f in {folder, folder.replace('\\', '/'), folder.replace('\\', '\\\\')}:
        if f and f not in ('.', '\\', '/'):
            text = text.replace(f + '\\', '').replace(f + '/', '').replace(f, '<folder>')
    return text


class Adb:
    """adb pinned to the goggles, so a phone with USB debugging on the same PC does not confuse it."""

    def __init__(self, adb, serial=None):
        self.adb = adb
        self.serial = serial
        self.transport = None       # adb transport id: the Goggles 3 and the Integra share one serial (D9)

    def _target(self):
        if self.transport:
            return ['-t', self.transport]
        return ['-s', self.serial] if self.serial else []

    def _run(self, args, timeout=60, targeted=True):
        cmd = [self.adb] + (self._target() if targeted else []) + list(args)
        try:
            return subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                  timeout=timeout, env=ADB_ENV, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, '', 'adb timed out after %d s' % timeout)

    def shell(self, cmd, check=False, timeout=60):
        r = self._run(['shell', cmd], timeout=timeout)
        if check and r.returncode:
            raise RuntimeError('adb shell failed: %s\n%s' % (cmd, r.stderr))
        return (r.stdout or '') + (r.stderr or '')

    def push(self, local, remote):
        # local must be a native Windows path; remote stays literal
        r = self._run(['push', str(local), remote], timeout=120)
        if r.returncode:
            # H8 S1-e (privacy): the error names the local file only; its folder held the Windows user name,
            # which reached logs people pasted into issues.
            raise RuntimeError('push %s -> %s failed: %s' % (_local_name(local), remote,
                                                            _no_local_folder(r.stderr or '', local)))

    def forward(self, port):
        r = self._run(['forward', 'tcp:%d' % port, 'tcp:%d' % port])
        if r.returncode:
            raise RuntimeError('adb forward failed: %s' % (r.stderr or r.stdout))

    def devices(self):
        """[(serial, state, description)] as adb sees them now."""
        out = self._run(['devices', '-l'], timeout=30, targeted=False).stdout or ''
        rows = []
        for ln in out.splitlines()[1:]:
            parts = ln.split()
            if len(parts) >= 2:
                rows.append((parts[0], parts[1], ' '.join(parts[2:])))
        return rows

    def product_of(self, serial, transport=None):
        """ro.product.device of one adb device (read-only getprop), '' if it does not answer. Asked by
        transport id when adb lists one: a serial two devices share reaches neither (adb: more than
        one device) or the wrong one."""
        target = ['-t', transport] if transport else ['-s', serial]
        r = self._run([*target, 'shell', 'getprop ro.product.device'], timeout=10, targeted=False)
        return (r.stdout or '').strip() if r.returncode == 0 else ''

    @staticmethod
    def _transport_of(desc):
        m = re.search(r'\btransport_id:(\d+)', desc or '')
        return m.group(1) if m else None

    def find_goggles(self):
        """Serial of the Goggles 3 in service mode, or None. Remembers it for the next commands.

        Device-safety rule 2: a serial is taken only if `getprop ro.product.device` is exactly
        e3t_zv902; names in `adb devices -l` and running processes are never a reason (an Integra
        or Goggles 2 in ADB mode answers to 'dji' too). Two Goggles 3 raise
        device_profiles.TwoGoggles. With --goggles <bus name> (SHRAMKO_GOGGLES) see
        _tie_to_bus_name. The USB serial is NOT a way to tell devices apart: the Goggles 3 and the
        Integra report the same serial (G8, train-1-fix D9), so the device is pinned by its adb
        transport id from then on. What was seen stays in self.seen for the waiting message."""
        g3 = []
        self.seen = {'adb': [], 'bus': None, 'want': wanted_bus_name()}
        for s, st, d in self.devices():
            t = self._transport_of(d)
            product = self.product_of(s, t) if st == 'device' else ''
            self.seen['adb'].append((s, st, product))
            if product == GOGGLES3_PRODUCT:
                g3.append((s, t))
        if self.seen['want'] and g3:
            g3 = self._tie_to_bus_name(self.seen['want'], g3)
        if len(g3) > 1:
            import device_profiles
            raise device_profiles.TwoGoggles(f'Goggles3-{s}' for s, _t in g3)
        self.serial, self.transport = g3[0] if g3 else (None, None)
        return self.serial

    def _tie_to_bus_name(self, want, g3):
        """The adb Goggles 3 that is the USB device named `want`, as a list: [] or [(serial, transport)].

        No property readable over adb is proven to carry the serial of the bus name, and the adb
        serial is shared (987654321ABCDEF on a Goggles 3 and an Integra alike), so the tie is by
        exclusion: taken only when exactly one adb device says e3t_zv902, exactly one bus device
        carries the wanted name (matched as winpnp.pick_device does), that one is in ADB mode, and
        no other bus device that could be a Goggles 3 is in ADB mode. Anything ambiguous raises
        device_profiles.TwoGoggles (never a guess); a named device not in ADB mode gives []."""
        import device_profiles
        import winpnp
        if not PNP_LIST:
            # no PnP list here: only the single-zv902 rule holds; two are refused below as before.
            # The name cannot be checked: say so once (adversary review), do not ignore it silently.
            if want not in _NAME_UNCHECKED_SAID:
                _NAME_UNCHECKED_SAID.add(want)
                print(NAME_NOT_CHECKED.format(want=want), flush=True)
            return g3
        devs = [d for d in winpnp.dji_devices() if d['kind'] != 'other']
        in_adb = [d for d in devs if winpnp.mode(d['nodes']) == 'adb']
        self.seen['bus'] = [(d['bus_name'] or d['instance_id'], winpnp.mode(d['nodes'])) for d in devs]
        named = [d for d in devs if winpnp._chosen(d, want, None)]
        rivals = [d for d in in_adb if _could_be_goggles3(d)]
        if len(g3) > 1 or len(named) > 1 or len(rivals) > 1:
            names = [d['bus_name'] or d['instance_id'] for d in (rivals if len(rivals) > 1 else named)]
            raise device_profiles.TwoGoggles(names or [f'Goggles3-{s}' for s, _t in g3])
        return g3 if len(named) == 1 and rivals == named else []

    def online(self):
        return bool(self.find_goggles())

    def exec_out(self, cmd, timeout=120):
        """Raw bytes of a shell command's output (adb exec-out does no line-ending translation)."""
        full = [self.adb] + self._target() + ['exec-out', cmd]
        try:
            return subprocess.run(full, capture_output=True, timeout=timeout, env=ADB_ENV,
                                  creationflags=NO_WINDOW).stdout or b''
        except subprocess.TimeoutExpired:
            return b''

    def kill_server(self):
        self._run(['kill-server'], timeout=20, targeted=False)


def _selinux_is_permissive(adb):
    out = adb.shell('getenforce 2>/dev/null; cat /sys/fs/selinux/enforce 2>/dev/null')
    return 'permissive' in out.lower() or out.strip().endswith('0')


_SEL_WORDS = {'enforcing': 'enforcing', '1': 'enforcing', 'permissive': 'permissive', '0': 'permissive'}


def selinux_read(adb):
    """'permissive', 'enforcing' or None (doubt), from the same read-only command as _selinux_is_permissive.
    Whole lines only (A6): `Enforcing`/`Permissive` from getenforce, `1`/`0` from the enforce file; never a
    suffix test on output that may carry adb's own error text. No recognised line, or lines that disagree,
    give None: an unreadable state is never taken for enforcing."""
    try:
        out = adb.shell('getenforce 2>/dev/null; cat /sys/fs/selinux/enforce 2>/dev/null')
    except Exception:  # noqa: BLE001 - no answer is doubt
        return None
    seen = {_SEL_WORDS[w] for w in (ln.strip().lower() for ln in (out or '').splitlines()) if w in _SEL_WORDS}
    return seen.pop() if len(seen) == 1 else None


def find_selinux_state(adb):
    """Physical address of the kernel's selinux_state, found by its shape. None unless exactly one fits."""
    found = selinux_candidates(adb)
    return found[0] if len(found) == 1 else None


def selinux_candidates(adb, enforcing=1, timeout=None):
    """Every physical address that has the shape of the kernel's selinux_state (list, maybe empty).
    `timeout` (H8 D13 only): the cap of each of its two reads; None = the Adb defaults (60 s, 120 s).

    For firmware not in KNOWN_BUILDS. Read-only: the kernel data area named in
    /proc/iomem is copied out and searched for the one place that looks like
        bool disabled=0, enforcing, checkreqprot, initialized=1, policycap[...], (padding), *avc, *ss
    with two distinct kernel pointers; `enforcing` is the byte expected there (0 when the goggles
    are already permissive: the adopt path of D3). On fw 01.00.1400 this finds 0x17b6648 and nothing else
    (checked 2026-11-29), the same address the table has.
    """
    import re
    import struct
    cap = {} if timeout is None else {'timeout': timeout}
    m = re.search(r'([0-9a-fA-F]+)-([0-9a-fA-F]+)\s*:\s*Kernel data', adb.shell('cat /proc/iomem', **cap))
    if m:
        start = int(m.group(1), 16) & ~0xFFF
        end = (int(m.group(2), 16) + 0x1000) & ~0xFFF
    else:
        # While SELinux is still enforcing /proc/iomem is not readable (seen live 2026-11-29), so
        # take the low memory where this chip's kernel image sits. The read may stop early at a
        # reserved area; what was read before that is still searched.
        start, end = 0x00080000, 0x02000000
    if not 0 < end - start <= (64 << 20) or start == 0:
        return []
    data = adb.exec_out('busybox dd if=/dev/mem bs=4096 skip=%d count=%d 2>/dev/null'
                        % (start // 4096, (end - start) // 4096), **cap)
    if len(data) < (4 << 20):
        return []

    def kernel_pointer(v):
        return (v >> 48) == 0xFFFF and (v & 7) == 0 and v < 0xFFFFFFFFFFFFF000

    found = []
    for off in range(0, len(data) - 64, 4):
        b = data[off:off + 4]
        if b[0] != 0 or b[1] != enforcing or b[2] not in (0, 1) or b[3] != 1:      # initialized=1
            continue
        for ncap in range(4, 13):
            if any(c not in (0, 1) for c in data[off + 4:off + 4 + ncap]):
                break
            p = (off + 4 + ncap + 7) & ~7
            if any(data[off + 4 + ncap:p]):
                continue
            avc, ss = struct.unpack_from('<QQ', data, p)
            if kernel_pointer(avc) and kernel_pointer(ss) and avc != ss:
                found.append(start + off)
                break
    return found


class SelinuxWriteMismatch(Exception):
    """The one /dev/mem write did not read back. Not a RuntimeError: callers must not retry."""


def firmware_of(adb, timeout=20):
    """Firmware version like '01.00.1400' from getprop, or None. Read-only.

    Which property carries it on the Goggles 3 is not verified live (no live runs in lanes): any
    property whose name has 'version' and whose value looks like NN.NN.NNNN is taken.
    """
    import re
    for ln in adb.shell('getprop 2>/dev/null', timeout=timeout).splitlines():
        m = re.match(r'\s*\[([^\]]*)\]:\s*\[([^\]]*)\]', ln)
        if m and 'version' in m.group(1) and re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', m.group(2).strip()):
            return m.group(2).strip()
    return None


def _devmem_read(adb, addr, width):
    """Value read by busybox devmem at a physical address (width 8 or 32), or None. Read-only."""
    out = adb.shell(f'busybox devmem 0x{addr:X} {width} 2>/dev/null').strip()
    try:
        return int(out.split()[-1], 16)
    except (IndexError, ValueError):
        return None


def _report_line(rep):
    return ', '.join(f'{k}={v}' for k, v in rep.items() if v is not None)


def _hex(v, width=0):
    return 'unreadable' if v is None else f'0x{v:0{width}X}'


def _refuse(rep, log, why):
    log(f'      SELinux not touched: {why}')
    log('SELinux report (nothing written): ' + _report_line(rep))


# -- H8 (lane t3-c, stage 1): read-only facts when the goggles refuse the first upload ----------------
# Issues #71, #79, #85, #87: the first push into /data/local/tmp fails with "Permission denied" and the log named
# no cause. At that refusal the PC reads this fixed set (h8-plan D1-D11, adversary "13 of 13 read only") and
# logs it. Every entry only reads; each is sent as its own `adb shell` call with ` 2>&1` appended and an
# explicit timeout of H8_TIMEOUT_S; the whole set stops after H8_BUDGET_S (the rest is skipped with a log
# line); filtering happens on the PC. Nothing here writes to the goggles.
H8_READS = (
    'id',                                               # D1
    'cat /proc/self/attr/current',                      # D2 the shell's SELinux context
    'cat /proc/self/status',                            # D3 (PC keeps Cap*, NoNewPrivs, Seccomp)
    'ls -ldZ / /data /data/local /data/local/tmp',      # D4 labels and modes
    'ls -lZ /data/local',                               # D5
    'getenforce',                                       # D6
    'cat /sys/fs/selinux/enforce',                      # D7
    'getprop ro.build.fingerprint',                     # D9 build
    'getprop ro.vendor.build.fingerprint',
    'getprop ro.build.type',
    'getprop ro.debuggable',
    'getprop ro.secure',
    'getprop ro.adb.secure',
    'getprop ro.boot.selinux',
    'getprop service.adb.root',
    'getprop init.svc.adbd',
    'mount',                                            # D8 decisive (C6): PC keeps lines with ' /data'
    'cat /proc/uptime',                                 # D10
    # D12 (fix-tmp-order E): the label the policy gives /data/local/tmp; the PC keeps only lines naming it
    'cat /system/etc/selinux/plat_file_contexts /vendor/etc/selinux/vendor_file_contexts '
    '/vendor/etc/selinux/nonplat_file_contexts /plat_file_contexts /nonplat_file_contexts /file_contexts',
    'pidof adbd',                                       # D11, step 1: one pid or D11 is skipped
)
H8_FILE_CONTEXTS = H8_READS[-2]
H8_CANDIDATES = 'selinux_candidates'                    # D13: how many places look like the SELinux state
H8_ADBD_DOMAIN = 'cat /proc/{pid}/attr/current'         # D11, step 2 (decisive): adbd does the push's stat
H8_PID = re.compile(r'[0-9]+')
H8_TIMEOUT_S = 10
H8_BUDGET_S = 60
H8_MAX_LINES = 40
H8_MAX_COLS = 300                                       # m3: one answer line is cut here
# M1: a refusal counts only on the goggles' side: adb names the target under /data/local/tmp, or says "remote".
# A PC-side "cannot stat '<local file>': Permission denied" (antivirus lock) stays a normal error.
H8_REMOTE_REFUSAL = re.compile(r"/data/local/tmp/[^\s'\"]*'?: Permission denied"
                               r"|\bremote [\w' ]+: Permission denied")
H8_HEADER = 'goggles read-only facts (H8)'
H8_STATUS_KEEP = ('Cap', 'NoNewPrivs', 'Seccomp')


class TmpRefused(RuntimeError):
    """The goggles refused the first upload into /data/local/tmp (Permission denied). Raised by take_guard
    after the H8 read set was logged; `summary` is its short form. Nothing was installed by this run."""

    def __init__(self, summary):
        self.summary = summary
        super().__init__('the goggles refused the first file this program copies (into /data/local/tmp); '
                         'this run installed nothing. Read-only facts: ' + summary)


# H8 S1-d: what a person reads when the first upload is refused (adversary A4, A5, A7, A8). The launcher (lane
# t3-d, request R-c1) shows them with `.format(summary=err.summary)`. No retry advice, no cause named as a fact,
# "nothing" always bound to "this run".
TMP_REFUSED_TEXT = (
    'Setting up the receiver stopped: the goggles refused the first file this program copies, '
    'into /data/local/tmp.\n'
    '  This run installed nothing on the goggles. It did not change SELinux or /vendor.\n'
    '  Files of an earlier version, if one ran on these goggles before, were not touched.\n'
    '  Service mode stays on until you switch the goggles off.\n'
    '  What the program read on the goggles: {summary}\n'
    '  Please send us the report file named below: it has the facts we would otherwise ask you to type.')
UNINSTALL_TMP_REFUSED_TEXT = (
    'Uninstall stopped: the goggles refused the first file this program copies, into /data/local/tmp.\n'
    '  This run removed nothing from the goggles. Files of an earlier version, if any, are still in '
    '/vendor/natartos.\n'
    '  Service mode stays on until you switch the goggles off.\n'
    '  What the program read on the goggles: {summary}\n'
    '  Please send us the report file named below: it has the facts we would otherwise ask you to type.')


def h8_adbd_read(pidof_out):
    """The D11 command from a `pidof adbd` answer, or None: only an answer that is exactly one pid
    (`^[0-9]+$`) builds it (A2); several pids, text or nothing = skipped."""
    ans = (pidof_out or '').strip()
    return H8_ADBD_DOMAIN.format(pid=ans) if H8_PID.fullmatch(ans) else None


def _h8_keep(cmd, lines):
    if cmd == H8_FILE_CONTEXTS:     # D12: filtered before the line cap (the files have hundreds of lines)
        return [ln for ln in lines if '/data/local/tmp' in ln or ln.startswith('cat:')]
    if cmd == 'cat /proc/self/status':
        return [ln for ln in lines if ln.startswith(H8_STATUS_KEEP)]
    if cmd == 'mount':
        return [ln for ln in lines if ' /data' in ln]
    return lines


def tmp_refusal_report(adb, log=print, firmware=None, candidates=None):
    """Send the H8 read set (read-only), log every answer under H8_HEADER and return a short summary:
    shell context, /data/local/tmp statable yes/no, enforce readable yes/no, fingerprint, firmware.
    The firmware is firmware_of's return value only (A1: its raw getprop dump never reaches the log);
    a caller that read it already passes it as `firmware` and nothing more is sent for it. D13 (the
    selinux_candidates count, a read of /dev/mem) likewise: a caller that counted passes `candidates`.
    Never raises."""
    log(H8_HEADER + ':')
    start = time.monotonic()
    ans = {}
    queue = list(H8_READS) + ['firmware', H8_CANDIDATES]
    if candidates is not None:
        queue.remove(H8_CANDIDATES)
        log(f'      {H8_CANDIDATES}: {candidates}')
    if firmware:
        queue.remove('firmware')
        ans['firmware'] = firmware
        log(f'      firmware: {firmware}')
    while queue:
        cmd = queue.pop(0)
        left = H8_BUDGET_S - (time.monotonic() - start)
        if left <= 0:
            log(f'      read set stopped after {H8_BUDGET_S} s; skipped: ' + ', '.join([cmd] + queue))
            break
        try:
            if cmd == 'firmware':
                fw = firmware_of(adb, timeout=min(H8_TIMEOUT_S, left))   # m1: the cap holds at 60 s
                ans[cmd] = fw or 'unknown'
                log(f'      firmware: {ans[cmd]}')
                continue
            if cmd == H8_CANDIDATES:                    # D13: read-only (cat /proc/iomem, dd of /dev/mem)
                ans[cmd] = len(selinux_candidates(adb, timeout=min(H8_TIMEOUT_S, left)))
                log(f'      {cmd}: {ans[cmd]}')
                continue
            out = adb.shell(f'{cmd} 2>&1', timeout=min(H8_TIMEOUT_S, left))
        except Exception as e:  # noqa: BLE001 - a fact we could not read is a fact, never a new failure
            out = f'(read failed: {str(e)[:80]})'
        out = out if isinstance(out, str) else ''
        ans[cmd] = out
        raw = out.replace('\x00', '').splitlines()
        if cmd == H8_FILE_CONTEXTS:                     # D12 only: filtered before the line cap
            raw = _h8_keep(cmd, raw)
        lines = [ln.rstrip()[:H8_MAX_COLS] for ln in raw[:H8_MAX_LINES]]
        kept = _h8_keep(cmd, lines)
        log(f'      {cmd}: ' + ('(no answer)' if not kept else kept[0] if len(kept) == 1 else ''))
        if len(kept) > 1:
            for ln in kept:
                log('        ' + ln)
        if cmd == 'pidof adbd':
            d11 = h8_adbd_read(out)
            if d11 is None:
                log('      adbd domain: skipped (pidof adbd did not give exactly one pid)')
            else:
                queue.insert(0, d11)
    ctx = ans.get('cat /proc/self/attr/current', '').replace('\x00', '').strip().splitlines()
    ls = ans.get('ls -ldZ / /data /data/local /data/local/tmp', '').splitlines()
    statable = any(ln.rstrip().endswith(' /data/local/tmp') and not ln.startswith('ls:') for ln in ls)
    enforce = ans.get('cat /sys/fs/selinux/enforce', '').strip() in ('0', '1')
    fp = ans.get('getprop ro.build.fingerprint', '').replace('\x00', '').strip().splitlines()
    summary = (f'shell context {ctx[0][:80] if ctx else "unknown"}; '
               f'/data/local/tmp statable {"yes" if statable else "no"}; '
               f'enforce readable {"yes" if enforce else "no"}; '
               f'fingerprint {fp[0][:120] if fp else "unknown"}; '
               f'firmware {str(ans.get("firmware", "unknown")).replace(chr(0), "")[:80]}')
    log('      summary: ' + summary)
    return summary


def scan_report(adb, log=print):
    """Read-only SELinux report for volunteers (--scan-report): never writes. Returns the dict."""
    fw = firmware_of(adb)
    found = selinux_candidates(adb)
    rep = {'firmware': fw or 'unknown', 'table': _hex(KNOWN_BUILDS[fw]) if fw in KNOWN_BUILDS else 'none',
           'matches': len(found), 'candidates': ' '.join(_hex(a) for a in found) or 'none'}
    for a in sorted(set(found) | set(KNOWN_BUILDS.values()) | set(UNVERIFIED_ADDRS)):
        rep['read_' + _hex(a)] = _hex(_devmem_read(adb, a, 32), 8)
    log('SELinux scan report (read-only): ' + _report_line(rep))
    # H8 S1-f: the same read set as at a refused upload (same caps), so it can be read on any unit
    rep['h8'] = tmp_refusal_report(adb, log=log, firmware=rep['firmware'], candidates=len(found))
    return rep


def _selinux_address(adb, log, firmware=None, enforcing=1):
    """(address, report) of selinux_state by rule 4: KNOWN_BUILDS for this firmware, else exactly one
    structural match. (None, report) after a logged refusal. Read-only."""
    fw = firmware if firmware is not None else firmware_of(adb)
    rep = {'firmware': fw or 'unknown', 'source': None, 'matches': None, 'address': None, 'read': None}
    addr = None if os.environ.get('SHRAMKO_SELINUX_SCAN') else KNOWN_BUILDS.get(fw)
    if addr is not None:
        rep['source'] = 'table'
    else:
        found = selinux_candidates(adb, enforcing)
        rep['source'], rep['matches'] = 'search', len(found)
        rep['candidates'] = ' '.join(_hex(a) for a in found)
        if len(found) != 1:
            _refuse(rep, log, f'the search found {len(found)} places that look like the SELinux state, '
                    'need exactly one')
            return None, rep
        addr = found[0]
    rep['address'] = _hex(addr)
    return addr, rep


def _adopt_permissive(adb, log, firmware=None):
    """The goggles were already permissive when this session began. Record the address for
    restore_enforcing if it passes rule 4 and reads SELINUX_PERMISSIVE; else mark the session
    'unrestorable' so every way out prints RECOVERY. Read-only."""
    try:
        addr, rep = _selinux_address(adb, log, firmware, enforcing=0)
        word = None if addr is None else _devmem_read(adb, addr, 32)
    except Exception as e:  # noqa: BLE001 - the run goes on; the end says what to do
        addr, word, rep = None, None, {'error': str(e)}
    if addr is not None and word == SELINUX_PERMISSIVE:
        SESSION['selinux_addr'], SESSION['selinux_wrote'] = addr, True
        log(f'      SELinux was already permissive (an earlier run did not finish); state at {_hex(addr)} '
            'is set back to enforcing when this run ends')
        return True
    SESSION['unrestorable'] = True
    rep['read'] = _hex(word, 8)
    log('SELinux report (already permissive, nothing written): ' + _report_line(rep))
    return False


_ON_OWED = []       # deploy puts write_restore here while it runs (the watchdog gets the restore at once)


def _owed():
    for hook in list(_ON_OWED):
        hook()


# Lane fix-stop-at-selinux (G8 A3 FA3-1, review 26): a stop inside deploy before the SELinux write ended the session
# with no line. The line says only what is provably true: "nothing was changed" only in the closed-folder order
# before anything below was begun; else what was already begun. Bookkeeping only: no device command added or moved.
STOPPED_BEFORE_SELINUX = 'stopped before SELinux was switched'
NOTHING_CHANGED_TAIL = 'nothing was changed on the goggles'
DONE_WD_COPIED = 'the watchdog file was copied to /data/local/tmp'
DONE_WD_STARTED = "this session's watchdog was started"
DONE_VENDOR_RW = '/vendor was remounted read-write'
DONE_TMP_MODE = 'the mode of /data/local/tmp was changed'
_STEP_DONE = []     # what this deploy round began on the goggles (each entry added BEFORE its adb call)


def _done(what):
    if what not in _STEP_DONE:
        _STEP_DONE.append(what)


def stopped_before_selinux_line(first):
    """The unwind's line for a Ctrl+C / window stop before this session's SELinux write (selinux_wrote False)."""
    if first and not _STEP_DONE and not SESSION.get('unrestorable'):
        return f'{STOPPED_BEFORE_SELINUX}: {NOTHING_CHANGED_TAIL}'
    parts = [STOPPED_BEFORE_SELINUX]
    if SESSION.get('unrestorable'):
        parts.append('SELinux was permissive already when this run began (an earlier run did not finish)')
    if _STEP_DONE:
        parts.append('already done: ' + ', '.join(_STEP_DONE) + '; the stop (the watchdog\'s or this PC\'s) undoes '
                     'it, or it resets when the goggles are powered off')
    return '; '.join(parts)


def selinux_permissive(adb, wait_s=30.0, log=print, firmware=None):
    """Clear selinux_state.enforcing through /dev/mem, then wait until the kernel sees it.

    The write goes through an uncached /dev/mem mapping while the kernel reads its own cached copy,
    so getenforce can still say Enforcing right after a successful write. Seen live 2026-11-29 on a
    freshly booted Goggles 3: the old one-shot check failed although the byte was already 0, and the
    goggles reported Permissive minutes later. So: check first, write once, then poll, touching a
    few MB of memory between polls so the stale cache line gets evicted.

    Device-safety rule 4: the address comes from KNOWN_BUILDS for this firmware, else the structural
    search must give exactly one match (SHRAMKO_SELINUX_SCAN=1 forces the search). In both cases the
    4 bytes at the address are read right before the write and must be SELINUX_ENFORCING (or
    SELINUX_PERMISSIVE: then nothing is written); else refuse with zero writes. Then exactly one
    single-byte write and a read-back. A read-back mismatch raises SelinuxWriteMismatch and blocks
    every later write in this process. Every refusal logs a read-only report (_refuse).
    _owed() runs as soon as this session owes the restore (deploy hands it to the watchdog at once).
    """
    if _selinux_is_permissive(adb):
        # Left so by an earlier run that never reached its stop (killed, cable pulled). The stock
        # state is enforcing, so this session takes over the restore (D3), but only at an address
        # that passes the same checks as a write; otherwise the end of the run prints RECOVERY.
        if not SESSION['selinux_wrote'] and not SESSION['blocked']:
            if _adopt_permissive(adb, log, firmware):
                _owed()
        return True
    if SESSION['blocked']:
        raise SelinuxWriteMismatch('an earlier SELinux write in this session did not read back; '
                                   'no further writes. Power the goggles off and on.')
    addr, rep = _selinux_address(adb, log, firmware)
    if addr is None:
        return False
    word = _devmem_read(adb, addr, 32)
    rep['read'] = _hex(word, 8)
    if word == SELINUX_PERMISSIVE:
        # getenforce said Enforcing above, so these bytes are not the live state: never record the
        # address for a restore write (review of the fix round)
        _refuse(rep, log, 'the bytes at the SELinux address say permissive but the kernel says enforcing')
        return False
    elif word != SELINUX_ENFORCING:
        _refuse(rep, log, 'the bytes at the SELinux address are not the expected ones')
        return False
    else:
        log(f'      SELinux state at {_hex(addr)} ({rep["source"]}, firmware {rep["firmware"]}): one byte write')
        # Owed from just before the write (round-2 review 3): a close or a pulled cable during the write or
        # its read-back still finds the session active and the restore file in place. Early is harmless:
        # every restore (PC and watchdog) reads the 4 bytes first and writes only on the permissive value.
        SESSION['selinux_addr'], SESSION['selinux_wrote'] = addr, True
        _owed()
        adb.shell(f'busybox devmem {_hex(addr + 1)} 8 0x00')
        back = _devmem_read(adb, addr + 1, 8)
        if back != 0:
            SESSION['blocked'] = True
            _owed()                     # blocked: the restore file goes away (no write after a mismatch)
            try:                        # remembered on the goggles until they restart (round 5, rule B)
                adb.shell(f'echo blocked > {WD_STATE}')
            except Exception:  # noqa: BLE001 - the in-memory flag still blocks this session
                pass
            rep['read_back'] = _hex(back, 2)
            log('SELinux report (read-back mismatch): ' + _report_line(rep))
            log(notices.RECOVERY or 'Power the goggles off and on.')
            raise SelinuxWriteMismatch(f'the SELinux byte did not read back as 0 after the write '
                                       f'({rep["read_back"]}); no second write is made')
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if _selinux_is_permissive(adb):
            log('      permissive after %.1f s' % (time.time() - t0))
            return True
        adb.shell('busybox dd if=/dev/zero of=/dev/null bs=4M count=8 2>/dev/null')
        time.sleep(0.5)
    return False


VENDOR = '/vendor'
GOGGLES3_PRODUCT = 'e3t_zv902'
VENDOR_SPARE_KB = 1024      # free space kept on /vendor above the payload
PAYLOAD = ['natartos_loader.so', *MODS, 'eyepiece_bridge', 'inject.sh', 'natartos_watchdog.sh']
VENDOR_PAYLOAD = [n for n in PAYLOAD if n != 'natartos_watchdog.sh']     # the watchdog goes to /data/local/tmp


class VendorRefused(SystemExit):
    """/vendor must not be made writable (verity, wrong model, no space). Nothing was written."""


def _vendor_mount(mount_out):
    """(device, options) of the /vendor line of `mount` output, or None.

    Accepts the toolbox/busybox form `DEV on /vendor type FS (OPTS)` and the /proc/mounts form
    `DEV /vendor FS OPTS 0 0`."""
    for line in mount_out.splitlines():
        t = line.split()
        if len(t) >= 6 and t[1] == 'on' and t[2] == VENDOR:
            return t[0], t[5].strip('()')
        if len(t) >= 4 and t[1] == VENDOR:
            return t[0], t[3]
    return None


def _is_dm(dev):
    return dev.startswith(('/dev/block/dm-', '/dev/block/mapper/', '/dev/dm-'))


def _vendor_free_kb(df_out):
    """Available KB of /vendor from `df -k /vendor` output, or None if it cannot be parsed."""
    t = df_out.split()
    if VENDOR not in t:
        return None
    i = len(t) - 1 - t[::-1].index(VENDOR)     # last token: the 'Mounted on' column of the data row
    if i < 2:
        return None
    try:
        return int(t[i - 2])                    # ... Available Use% /vendor
    except ValueError:
        return None


def payload_kb():
    """Size of everything deploy pushes to /vendor, in KB (rounded up)."""
    return sum(-(-(DIST / n).stat().st_size // 1024) for n in PAYLOAD)


_PRODUCT_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}')
NO_ANSWER = ('the goggles did not answer over ADB (check the USB cable and that they are switched on; '
             'they may still be starting); nothing was changed')
NO_ANSWER_CHANGED = ('the goggles did not answer over ADB (check the USB cable and that they are switched on); '
                     'this run had already changed their settings for the receiver, so switch the goggles off '
                     'and on before flying')


def _goggles3_product(adb):
    """Read-only `getprop ro.product.device`, checked for both gates. A product name is one token; anything
    else (empty, several lines, adb's own error text when the goggles are gone) is no answer, never a model
    name. Only e3t_zv902 passes; every other outcome raises VendorRefused. "Nothing was changed" is said
    only when this session has not changed the goggles (no SELinux write, no receiver started): on the stop
    path after a change the no-answer text asks for an off-and-on instead (review r1, finding 2)."""
    product = adb.shell('getprop ro.product.device').strip()
    if not _PRODUCT_NAME.fullmatch(product):
        changed = SESSION.get('receiver_started') or SESSION.get('selinux_wrote')
        raise VendorRefused(NO_ANSWER_CHANGED if changed else NO_ANSWER)
    if product != GOGGLES3_PRODUCT:
        raise VendorRefused(f'these goggles report ro.product.device={product}, '
                            f'only {GOGGLES3_PRODUCT} (Goggles 3) is supported; nothing was changed')
    return product


def model_gate(adb):
    """Device-safety rule 2 on the adb path: the first device command of deploy, uninstall and the stop
    hook. Read-only `getprop ro.product.device`; anything but e3t_zv902 raises VendorRefused."""
    return _goggles3_product(adb)


def vendor_gate(adb, need_kb, log=print):
    """Device-safety rule 5: refuse before `remount,rw /vendor` unless all of these hold:
    /vendor is not a device-mapper (dm-verity) device, the goggles report ro.product.device
    e3t_zv902 (Goggles 3), and with need_kb > 0 at least need_kb + 1 MB is free on /vendor.
    need_kb=0 (uninstall) skips the space check. Raises VendorRefused; returns the free KB."""
    m = _vendor_mount(adb.shell('mount'))
    if m is None:
        raise VendorRefused('/vendor not found in the mount table; nothing was changed')
    dev, opts = m
    if _is_dm(dev):
        raise VendorRefused(f'/vendor is a verified (dm) device {dev}; nothing was changed')
    product = _goggles3_product(adb)
    free = _vendor_free_kb(adb.shell(f'df -k {VENDOR}'))
    if need_kb > 0:
        if free is None:
            raise VendorRefused('free space on /vendor not readable; nothing was changed')
        if free < need_kb + VENDOR_SPARE_KB:
            raise VendorRefused(f'/vendor has {free} KB free, {need_kb + VENDOR_SPARE_KB} KB needed; '
                                'nothing was changed')
    log(f'      /vendor gate ok: {dev} ({opts}), {product}, free {free} KB')
    return free


VENDOR_RW_WARNING = ('WARNING: /vendor on the goggles could not be made read-only again; it stays writable '
                     'until the goggles are powered off. Power them off and on before flying.')


def vendor_readonly(adb, log=print, warn=None):
    """After the writes: remount /vendor ro and confirm it with `mount`. Returns True if ro.
    Not confirmed (also when adb fails, e.g. cable pulled): the warning goes to `warn` (the console,
    rule 5) as well as to `log`; never raises (it runs in a finally)."""
    try:
        adb.shell(f'mount -o remount,ro {VENDOR}')
        m = _vendor_mount(adb.shell('mount'))
    except Exception:  # noqa: BLE001 - reported below, must not hide the original error
        m = None
    if m and 'ro' in m[1].split(','):
        log('      /vendor is read-only again')
        return True
    log('      ' + VENDOR_RW_WARNING)
    if warn is not None and warn is not log:
        warn(VENDOR_RW_WARNING)
    return False


OUR_DIRS = ['/vendor/natartos', '/vendor/natartos/mods', '/vendor/natartos/enabled',
            '/vendor/natartos/apps', '/vendor/natartos/apps/eyepiece']
REMOTE = {'natartos_loader.so': '/vendor/natartos/natartos_loader.so',
          **{m: '/vendor/natartos/mods/' + m for m in MODS},
          'eyepiece_bridge': BRIDGE_REMOTE,
          'inject.sh': '/vendor/natartos/inject.sh',
          # the watchdog runs from /data/local/tmp: started before the /vendor pushes, a copy in /vendor would
          # be replaced under it and its open deleted file keeps remount,ro from working (live 01.12 23:02)
          'natartos_watchdog.sh': '/data/local/tmp/natartos_watchdog.sh'}


class DistTampered(SystemExit):
    """A local receiver file does not match SHA256SUMS.txt. Nothing was pushed."""


class PushMismatch(SystemExit):
    """A pushed file has the wrong hash on the goggles. It was not moved into place."""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 16), b''):
            h.update(block)
    return h.hexdigest()


def verify_dist(names=PAYLOAD, dist=None):
    """Check every file to push against goggles-mods/dist/SHA256SUMS.txt (idea from the IIIEBA fork).
    Returns {name: sha256}; raises DistTampered on a missing entry, missing file or wrong hash."""
    dist = Path(dist or DIST)
    try:
        text = (dist / 'SHA256SUMS.txt').read_text(encoding='utf-8')
    except OSError as e:
        raise DistTampered(f'receiver files: SHA256SUMS.txt not readable ({e}); nothing was pushed') from e
    sums = {}
    for line in text.splitlines():
        t = line.split()
        if len(t) == 2:
            sums[t[1].lstrip('*')] = t[0].lower()
    for n in names:
        if n not in sums:
            raise DistTampered(f'receiver file {n} is not listed in SHA256SUMS.txt; nothing was pushed')
        if not (dist / n).is_file():
            raise DistTampered(f'receiver file {n} is missing; nothing was pushed')
        if _sha256(dist / n) != sums[n]:
            raise DistTampered(f'receiver file {n} does not match SHA256SUMS.txt (damaged or changed); '
                               'nothing was pushed')
    return {n: sums[n] for n in names}


def _remote_sha(adb, path):
    t = adb.shell(f'sha256sum {path} 2>/dev/null').split()
    return t[0].lower() if t else ''


def push_verified(adb, name, remote, want, log=print):
    """Device-safety rule 6: skip if the goggles already have this hash; else push to <remote>.tmp,
    check `sha256sum` on the goggles, then `mv` into place. Mismatch: remove the .tmp, no mv."""
    if _remote_sha(adb, remote) == want:
        log(f'      {name}: already on the goggles, unchanged')
        return False
    tmp = remote + '.tmp'
    adb.push(DIST / name, tmp)
    got = _remote_sha(adb, tmp)
    if got != want:
        adb.shell(f'rm -f {tmp}')
        raise PushMismatch(f'{name} arrived damaged on the goggles (sha256 {got or "not readable"}); '
                           'the old file was left in place')
    adb.shell(f'mv -f {tmp} {remote}')
    return True


STALE_WAIT_S = 3.0
STALE_STEP_S = 0.5
STALE_LEFT = ('An earlier receiver in the goggles did not end, so this run stopped before /vendor was opened '
              'for writing and copied nothing. The lines above show how the goggles were set back. Switch '
              'the goggles off and on, wait until they show their own screen, then start this program again.')


def _stale_receiver_gone(adb, total_s=STALE_WAIT_S, step_s=STALE_STEP_S):
    """Stage 2b (t2-s): after the pkill -9 of an earlier receiver, read again (read-only: pidof of the bridge
    and ui_state) for at most total_s until no eyepiece_bridge, no inject loop and no dji_glasses with our
    files mapped is seen. Gone only from a complete read: the pidof answer has its own 'pid=' line with no
    pid AND the UI_STATE answer has its own 'svc=' line and no loop/ours. An answer without its marker line
    (adb error text, empty, exception) is doubt and never ends the wait early (review r1). Sends nothing that
    changes the goggles. Sleep and clock come from the module's `time`."""
    end = time.monotonic() + total_s
    while True:
        try:
            pids = _bridge_pids(adb.shell(BRIDGE_PID_CMD, timeout=10))
            ui = adb.shell(UI_STATE)
            lines = ui.splitlines() if isinstance(ui, str) else []
            kv = [ln.strip().partition('=') for ln in lines]
            complete = any(k == 'svc' and s for k, s, _ in kv)
            running = any(k in ('loop', 'ours') and v.strip() for k, _, v in kv)
            if pids == '' and complete and not running:
                return True
        except Exception:  # noqa: BLE001 - no answer is doubt, never a pass
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(step_s)


def deploy(adb, log=print, warn=None, buttons=False):
    """Install and start the receiver. buttons=True (launcher --goggles-buttons, experimental in 1.3.1) starts
    the bridge with -b: it grabs the goggles buttons and ends on Back; the default starts it as 1.3.0 did,
    without -b, buttons left to the goggles. Order of device commands: read-only model and /vendor checks
    (rules 2 and 5), end the old watchdog and start this session's one (adversary review: the goggles
    are guarded before anything changes), then the one SELinux write (the restore file for the watchdog
    is written at once), then the read-only check that the watchdog left adbd's group (p132-a D7), then
    remount,rw. Any failure or Ctrl+C after the SELinux write undoes it
    through stop_receiver (the watchdog does the stop, the PC checks it; stage 7)."""
    park = getattr(sys.modules.get('deadman'), 'park_if_stopping', None)
    if park is not None:
        park()                       # fix D6: no deploy step after a dead-man event
    sums = verify_dist()
    model_gate(adb)
    need = payload_kb()
    vendor_gate(adb, need, log=log)
    _STEP_DONE[:] = []
    first = take_guard(adb, sums['natartos_watchdog.sh'], log=log, warn=warn) == 'selinux_first'
    if not first:
        _done(DONE_WD_STARTED)       # 'guarded': take_guard started this session's watchdog
    try:
        log('[1/6] SELinux permissive...')
        if first:       # fix-tmp-order A: closed-folder goggles, the SELinux write before the watchdog
            ok = permissive_first(adb, sums['natartos_watchdog.sh'], log=log, warn=warn)
        else:
            ok = permissive_guarded(adb, log=log)     # False can follow a write whose effect never showed
        if not ok:
            raise SystemExit(NOT_SUPPORTED)
        # D7: nothing changes the goggles between the SELinux write and this read-only check that the
        # watchdog left adbd's group (up to 10 s); every round, it started a new watchdog
        watchdog_cgroup(adb, log=log, warn=warn)
        st = ui_state(adb)
        if st['loop'] or st['ours']:     # an earlier run's receiver: its mapped files would keep /vendor rw
            log('      an earlier receiver still runs; stopping it first')
            adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null')
            restore_stock_ui(adb, log=log, warn=warn)
            if not _stale_receiver_gone(adb):    # never remount,rw beside it: the unwind below sets back
                raise SystemExit(STALE_LEFT)
            log('      the earlier receiver has ended')
        log('[2/6] remount /vendor rw + dirs...')
        _done(DONE_VENDOR_RW)
        adb.shell('mount -o remount,rw /vendor')
        try:
            mode = SESSION.get('tmp_mode')
            if mode is None:        # fix-tmp-order: a mode that could not be read is never changed
                log('      the mode of /data/local/tmp could not be read, so it is left as it is')
                adb.shell(f'mkdir -p {" ".join(OUR_DIRS)} /data/local/tmp; chmod 755 {" ".join(OUR_DIRS)}')
            else:
                if mode != '777':   # set back at the stop: the watchdog (WD_TMPMODE) and the PC (tmp_mode_back)
                    SESSION['tmp_mode_owed'] = mode
                    _done(DONE_TMP_MODE)
                adb.shell(f'mkdir -p {" ".join(OUR_DIRS)} /data/local/tmp; chmod 755 {" ".join(OUR_DIRS)}; '
                          'chmod 777 /data/local/tmp')
            log('[3/6] push loader + mods + bridge + inject (verified)...')
            for name in VENDOR_PAYLOAD:
                push_verified(adb, name, REMOTE[name], sums[name], log=log)
            adb.shell('chmod 644 /vendor/natartos/natartos_loader.so /vendor/natartos/mods/*.so; '
                      f'chmod 755 {BRIDGE_REMOTE} /vendor/natartos/inject.sh')
            log('[4/6] enable mods...')
            adb.shell('for m in %s; do touch /vendor/natartos/enabled/$m; done; sync' % ' '.join(MODS))
        finally:
            vendor_readonly(adb, log=log, warn=warn)
    except BaseException as e:
        if isinstance(e, KeyboardInterrupt) and not SESSION['selinux_wrote']:
            log('      ' + stopped_before_selinux_line(first))      # FA3-1: this stop used to leave no line
        if not (first and not SESSION['selinux_wrote']):    # closed folder, nothing written (A3): nothing to undo
            stop_receiver(adb, log=log, warn=warn)   # nothing injected yet: the watchdog sets enforcing back
        raise
    try:
        log('[5/6] inject loader into dji_glasses...')
        SESSION['receiver_started'] = True
        adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null; '
                  'rm -f /data/local/tmp/natartos_inject.log /data/local/tmp/fb_stop /data/local/tmp/fb_override; '
                  'setsid sh /vendor/natartos/inject.sh </dev/null >/dev/null 2>&1 &')
        for _ in range(12):
            time.sleep(1)
            # cat inside a case, never tr on /proc (WD_STOP says why); the environment arrives glued
            env = adb.shell('for P in $(pidof dji_glasses); do case "$(cat /proc/$P/environ 2>/dev/null)" in '
                            '*LD_PRELOAD=*natartos_loader.so*) echo loader=$P;; esac; done')
            if 'loader=' in env:
                log('      dji_glasses up with loader')
                break
        else:
            raise SystemExit('dji_glasses did not come up with the loader')
        log('[6/6] start bridge + forward...')
        SESSION['buttons'] = bool(buttons)
        # SHRAMKO_RX_METRICS=1 (exactly) adds -M: the receiver logs "dispout[M]:" push-to-latch and refresh
        # interval every 3 s (measurement switch for live checks, t2-s stage 2c); any other value: no change
        metrics = ' -M' if os.environ.get('SHRAMKO_RX_METRICS') == '1' else ''
        adb.shell('rm -f /data/local/tmp/eyepiece.lock /data/local/tmp/eyepiece.log; '
                  'setsid sh -c "exec %s%s%s -l /data/local/tmp/eyepiece.log" </dev/null >/dev/null 2>&1 &'
                  % (BRIDGE_REMOTE, ' -b' if buttons else '', metrics))
        # -b only with --goggles-buttons: the bridge holds the goggles buttons and ends on Back (lane p131-b2)
        time.sleep(3)
        listening = bridge_listening(adb.shell('cat /proc/net/tcp'))
        if not listening:
            raise SystemExit('bridge not listening on %d; see adb shell cat /data/local/tmp/eyepiece.log' % EP_PORT)
        adb.forward(EP_PORT)
    except BaseException:
        stop_receiver(adb, log=log, warn=warn)   # bridge, stock dji_glasses, enforcing; never raises
        raise
    log('      bridge listening on %d, port forwarded' % EP_PORT)


# Stage 7: stop and uninstall. inject.sh does `stop dji_glasses` (init service from
# /system/etc/init/dji_glasses.rc: `/system/bin/dji_glasses -g -f`, disabled, user root, started on
# dji.glasses_service=1) and runs the same binary with the same arguments in its own respawn loop with
# LD_PRELOAD of our loader. restore_stock_ui undoes exactly that: end the loop, end the dji_glasses that
# has our files mapped, `start dji_glasses` (the init service again, no LD_PRELOAD). Seen on the
# goggles 2026-12-01 (train-1-fix D4): while the injected dji_glasses runs it keeps the deleted loader
# mapped and `remount,ro /vendor` fails; the loop keeps natartos_inject.pid and the loader rewrites
# natartos.log (D5).
# Root ADB and service mode: duml.py knows only the enable packet (0x64, payload 01); no disable is
# documented, so both stay on until power-off (STAYS_ON is printed).
STAYS_ON = ('Root ADB and service mode stay on until the goggles are powered off; the PC driver is undone '
            'with --restore-usb. Files on the goggles are removed with --uninstall; the rest resets on '
            'power-off.')
TMP = '/data/local/tmp'
# Every file our receiver writes in /data/local/tmp (inject.sh, deploy, strings of the .so and the bridge).
# natartos_inject.pid is removed by restore_stock_ui once its inject loop is ended (it guards a second loop).
# eyepiece_fb.log: written by scripts/roundtrip_frame.py (receiver started with -O fb).
OUR_TMP_FILES = ['eyepiece.lock', 'eyepiece.log', 'eyepiece_fb.log', 'fb_shared', 'fb_stop', 'fb_override', 'fb_write.bin',
                 'natartos.log', 'natartos_inject.log', 'natartos_restart', 'screencap.bin', 'screencap.log',
                 'natartos_watchdog.pid', 'natartos_watchdog.log', 'natartos_watchdog.state',
                 'natartos_watchdog.restore', 'natartos_watchdog.stop', 'natartos_watchdog.alive',
                 'natartos_watchdog.sh']
# Dead-man watchdog (lane t1-d): goggles-mods/dist/natartos_watchdog.sh, started detached by deploy.
WD_REMOTE = TMP + '/natartos_watchdog.sh'
WD_STATE = TMP + '/natartos_watchdog.state'
WD_RESTORE = TMP + '/natartos_watchdog.restore'
WD_STOPF = TMP + '/natartos_watchdog.stop'
WD_STOP_REQUEST = f'touch {WD_STOPF}'
WD_ALIVEF = TMP + '/natartos_watchdog.alive'
# The PC's keep-alive (deadman.KeepAlive, every few seconds while a receiver of this session runs): resets
# the watchdog's idle and stall counters, so encoder probes and pauses without a client never trip it.
# Only while a watchdog runs (its pid file), so no file is left behind after the stop.
WD_ALIVE = f'[ -f {TMP}/natartos_watchdog.pid ] && touch {WD_ALIVEF}'
WD_FINISH_S = 30        # how long the clean stop waits for the watchdog to report 'done'
WD_REACT_S = 5          # a stop request still unanswered ('watching') after this: no living watchdog
# The [g] and [h] keep this command's own shell (and any other copy of this text) from matching itself.
# Never tr on /proc/<pid>/: toybox tr 0.7.6 on the goggles spins forever at ~94 % of a core when the
# process exits between the shell's open and tr's read (live gate 4, 2026-12-02). The command substitution
# of cat drops the NUL bytes, so `sh /data/local/tmp/natartos_watchdog.sh` arrives as one glued word; the
# pattern needs no separator: an argument ending in `sh` glued to our exact path, at the very end. A
# foreign `sh -c 'cat .../natartos_watchdog.sh'` has a space before the path and does not match.
# Glued is not yet checked on the goggles' sh, so `sh?/path` also accepts one separator character (the
# word before it must still end in `sh`, so `sh -c 'cat /path'` stays out).
# W also holds the watchdog's short-lived command-substitution forks (same cmdline); the wait goes on while
# ANY pid in W lives, so one exited fork does not cut an acting watchdog short.
WD_STOP = ('W=; for p in $(pidof sh); do [ "$p" != "$$" ] && case "$(cat /proc/$p/cmdline 2>/dev/null)" '
           f'in *sh{TMP}/natartos_watchdo[g].s[h]|*sh?{TMP}/natartos_watchdo[g].s[h]) W="$W $p";; esac; done; '
           'if [ -n "$W" ]; then i=0; while [ $i -lt 30 ] && [ "$(cat ' + WD_STATE + ' 2>/dev/null)" = acting ]; '
           'do a=; for w in $W; do kill -0 $w 2>/dev/null && a=1; done; [ -n "$a" ] || break; '
           'sleep 1; i=$((i+1)); done; kill -9 $W 2>/dev/null; fi; '
           f'rm -f {TMP}/natartos_watchdog.pid {WD_STOPF} {WD_RESTORE} {WD_ALIVEF}; echo watchdog_stopped')
# WD_STOP leaves the state file (round 5, rule B): a 'blocked' must outlive the session; take_guard reads it
# first and start_watchdog clears it.
# Read-only (round 3, F-acting): the watchdog processes by WD_STOP's own match, then an end marker, so an answer
# without the marker (adb error, cut output) is doubt, never "none runs".
WD_PROC = ('for p in $(pidof sh); do [ "$p" != "$$" ] && case "$(cat /proc/$p/cmdline 2>/dev/null)" '
           f'in *sh{TMP}/natartos_watchdo[g].s[h]|*sh?{TMP}/natartos_watchdo[g].s[h]) echo wd=$p;; esac; done; '
           'echo wd_check=done')


def _watchdog_runs(adb):
    """True when a watchdog process runs, False only when WD_PROC answered in full and shows none, None on
    doubt. Read-only, never raises."""
    try:
        out = adb.shell(WD_PROC, timeout=10)
    except Exception:  # noqa: BLE001 - doubt
        return None
    lines = [ln.strip() for ln in out.splitlines()] if isinstance(out, str) else []
    if 'wd_check=done' not in lines:
        return None
    return any(ln.startswith('wd=') for ln in lines)
INJECT_PID = TMP + '/natartos_inject.pid'
# Read-only: the init service state, our inject loops (the [t] keeps this command from matching its own
# shell) and every dji_glasses as 'ours' (our files mapped) or 'stock'.
# toybox grep finds nothing in /proc/<pid>/cmdline (seen live 2026-12-01), so a shell `case` reads it.
UI_STATE = ('echo svc=$(getprop init.svc.dji_glasses); for p in $(pidof sh); do [ "$p" != "$$" ] && '
            'case "$(cat /proc/$p/cmdline 2>/dev/null)" in *natartos/injec[t].sh*) echo loop=$p;; esac; done; '
            'for p in $(pidof dji_glasses); do grep -q natartos /proc/$p/maps 2>/dev/null && echo ours=$p '
            '|| echo stock=$p; done')


def _recovery(log, warn, text):
    line = text + ' ' + (notices.RECOVERY or 'Power the goggles off and on.')
    log(line)
    if warn is not None and warn is not log:
        warn(line)


def ui_state(adb):
    """{'svc': init.svc.dji_glasses, 'loop': [pid], 'ours': [pid], 'stock': [pid]}. Read-only."""
    st = {'svc': '', 'loop': [], 'ours': [], 'stock': []}
    for ln in adb.shell(UI_STATE).split():
        k, _, v = ln.partition('=')
        if k == 'svc':
            st['svc'] = v
        elif k in st and v.isdigit():
            st[k].append(v)
    return st


def _stock_ok(st):
    return st['svc'] == 'running' and st['stock'] and not st['ours'] and not st['loop']


# Rule E (defect E, live 02.12): under enforcing the PC's root shell (u:r:su:s0) cannot see processes of
# other domains, so pidof finds no dji_glasses at all once the goggles' protection is back; it saw them
# before only while the kernel's access cache still held decisions made while permissive. Then the PC
# takes the verdict of the watchdog, which made the same check while it could still see. These are the
# watchdog's own log lines (goggles-mods/dist/natartos_watchdog.sh); tests/test_blind_stop.py pins them.
WD_LOG = TMP + '/natartos_watchdog.log'
WD_MARK_START = 'watching (pid '
WD_MARK_ACT = 'acting: '
WD_MARK_STOCK_OK = 'the goggles run their own dji_glasses again'
WD_MARK_STOCK_BAD = "WARNING: the goggles' own dji_glasses did not come back"
WD_MARK_SEL_NONE = 'SELinux: no restore file'
WD_MARK_SEL_REPORT = 'SELinux report (nothing written)'
WD_LOG_TAIL = 200
BLIND_OK = ("      the goggles' watchdog confirmed that their own screen program runs again (this PC cannot "
            "see the goggles' processes once their protection is back on)")
BLIND_BAD = "The goggles' watchdog reports that their own screen program did not come back."
BLIND_UNKNOWN = ('The goggles report their screen service running; this PC could not check further. If the '
                 'goggles do not show their own screen, switch them off and on.')


def _nothing_visible(st):
    """Service running and no dji_glasses (ours or theirs) and no inject loop visible to the PC's shell."""
    return st['svc'] == 'running' and not st['stock'] and not st['ours'] and not st['loop']


def _shell_blind(adb):
    """True when the PC's shell cannot be trusted to see other processes: the goggles are enforcing
    (getenforce answers Enforcing) or getenforce itself is denied."""
    out = adb.shell('getenforce 2>&1', timeout=10).lower()
    return 'enforcing' in out or 'denied' in out


def watchdog_stock_verdict(adb):
    """The watchdog's own result of its LAST act: 'ok' (its own dji_glasses again), 'bad' (its WARNING)
    or None (no act of the latest watchdog in the log, or no result line after it). Read-only."""
    lines = adb.shell(f'tail -n {WD_LOG_TAIL} {WD_LOG} 2>/dev/null', timeout=10).splitlines()
    act = max((i for i, ln in enumerate(lines) if WD_MARK_ACT in ln), default=None)
    start = max((i for i, ln in enumerate(lines) if WD_MARK_START in ln), default=None)
    if act is None or (start is not None and start > act):
        return None
    tail = lines[act + 1:]
    # A WARNING counts only from an act made while the goggles were permissive. An act that found no
    # restore file, or a restore it would not write, ran under enforcing (this session never switched
    # SELinux: firmware not supported, write never took effect): its check was as blind as the PC's.
    blind_act = any(WD_MARK_SEL_NONE in ln or WD_MARK_SEL_REPORT in ln for ln in tail)
    for ln in tail:
        if WD_MARK_STOCK_BAD in ln:
            return None if blind_act else 'bad'
        if WD_MARK_STOCK_OK in ln:
            return 'ok'
    return None


def _blind_verdict(adb, log, warn):
    """Rule E: the stop when the PC's shell sees nothing and cannot see (enforcing). No wait."""
    adb.shell(f'rm -f {INJECT_PID}')
    v = watchdog_stock_verdict(adb)
    if v == 'ok':
        log(BLIND_OK)
        return True
    if v == 'bad':
        _recovery(log, warn, BLIND_BAD)
        return False
    log('      ' + BLIND_UNKNOWN)
    if warn is not None and warn is not log:
        warn(BLIND_UNKNOWN)
    return False


def restore_stock_ui(adb, log=print, warn=None):
    """Bring the goggles' own dji_glasses back without a reboot (see the Stage 7 note): kill -9 our
    inject loop (so it cannot respawn) and drop its pid file, end the dji_glasses that has our files
    mapped (TERM, then KILL after 5 s), `start dji_glasses`, then wait up to 10 s for the init service
    with a dji_glasses that maps nothing of ours. True when that is seen; else RECOVERY. Never raises.
    Rule E: when the first read shows the service running and no dji_glasses and no loop at all while
    the goggles are enforcing (or getenforce is denied), the PC's shell is blind: the watchdog's verdict
    decides at once (_blind_verdict), no wait."""
    try:
        st = ui_state(adb)
        if _stock_ok(st):
            adb.shell(f'rm -f {INJECT_PID}')
            return True
        if _nothing_visible(st) and _shell_blind(adb):
            return _blind_verdict(adb, log, warn)
        adb.shell((f'kill -9 {" ".join(st["loop"])} 2>/dev/null; ' if st['loop'] else '') + f'rm -f {INJECT_PID}')
        if st['ours']:
            adb.shell('kill ' + ' '.join(st['ours']))
            for _ in range(5):
                time.sleep(1)
                st = ui_state(adb)
                if not st['ours']:
                    break
            else:
                adb.shell('kill -9 ' + ' '.join(st['ours']))
                time.sleep(1)
        st = ui_state(adb)
        if st['svc'] != 'running':
            adb.shell('start dji_glasses')
        for _ in range(10):
            time.sleep(1)
            st = ui_state(adb)
            if _stock_ok(st):
                log("      the goggles run their own dji_glasses again (nothing of ours loaded)")
                return True
            if SESSION.get('closed_tmp') and _nothing_visible(st) and _shell_blind(adb):
                # m6 (round 2), closed-folder goggles only: the watchdog acted on its own meanwhile (the receiver
                # ended) and enforcing is back, so this PC went blind in the middle of the wait: rule E decides
                return _blind_verdict(adb, log, warn)
        _recovery(log, warn, f'The goggles did not bring their own screen program back (service '
                  f'{st["svc"] or "unknown"}, ours {len(st["ours"])}, theirs {len(st["stock"])}).')
    except Exception as e:  # noqa: BLE001 - runs in a finally
        _recovery(log, warn, f'Bringing the goggles\' own screen program back failed ({e}).')
    return False


class UninstallFailed(SystemExit):
    """--uninstall finished its commands but `ls` still shows some of our files."""


def restore_enforcing(adb, log=print, warn=None):
    """Check that SELinux is back to enforcing when this session owed it (it wrote permissive, or found
    the goggles already permissive at a checked address, D3). Read only (round-5 review, rule A: one
    restorer): every session that owes the restore started a watchdog first (take_guard), and only the
    watchdog writes enforcing. If the word at the recorded address still reads permissive (the watchdog
    is gone, ended before acting, did not finish in time, or its write did not read back) the session is
    blocked and the RECOVERY text goes to `log` and `warn` (the console); nothing is written. One exception
    (round 3, item 2): when no watchdog of this session ever watched (wd_pending) the PC writes it back itself
    by rule 4 (_pc_restore). Returns False."""
    addr = SESSION['selinux_addr']
    if not SESSION['selinux_wrote'] or addr is None:
        if SESSION.get('unrestorable'):
            _recovery(log, warn, 'SELinux stays permissive: it was permissive when this run began and its '
                      'state could not be checked well enough to set it back.')
            return False
        log('      SELinux: this session did not change it; nothing written')
        return False
    if SESSION['blocked']:
        _recovery(log, warn, 'SELinux: an earlier write did not read back; nothing written.')
        return False
    word = _devmem_read(adb, addr, 32)
    if word == SELINUX_ENFORCING:
        # Set back already (the watchdog's stop). getenforce can lag behind the uncached write for a while
        # (see selinux_permissive): live 01.12 23:41 it still said Permissive and the console got a false RECOVERY.
        log(f'      SELinux state at {_hex(addr)} reads enforcing; nothing written')
        SESSION['selinux_wrote'] = False
        return False
    if word != SELINUX_PERMISSIVE:
        log(f'SELinux report (nothing written): address={_hex(addr)}, read={_hex(word, 8)}, '
            'expected the permissive value')
        state = selinux_read(adb)
        if state == 'enforcing':
            SESSION['selinux_wrote'] = False      # enforcing already: nothing owed
            return False
        if state is None:
            # A6: an unreadable state is doubt, not enforcing: selinux_wrote stays True (the stop hook runs the
            # stop once more, deadman keeps the session, --uninstall keeps the watchdog files); nothing written
            _recovery(log, warn, 'SELinux: its state could not be read, so this PC cannot tell whether it is back '
                      'to enforcing; nothing was written.')
            return False
        _recovery(log, warn, 'SELinux stays permissive: its state did not read as expected, so it was not touched.')
        return False
    if SESSION.get('wd_pending'):
        # round 3 (item 2; replaces m5's RECOVERY): no watchdog of this session ever watched
        return _pc_restore(adb, addr, log=log, warn=warn)
    SESSION['blocked'] = True
    log(f'SELinux report (nothing written): address={_hex(addr)} still reads permissive after the stop')
    _recovery(log, warn, 'SELinux: the watchdog on the goggles did not set it back; the PC writes nothing.')
    return False


def _pc_restore(adb, addr, log=print, warn=None):
    """Round 3 (item 2, live C12): the session switched SELinux and no watchdog of it ever reported 'watching'
    (SESSION['wd_pending']: the closed order's pre-guard window ended by a failed push or start, an error or
    Ctrl+C). The stop sent WD_STOP before this (_closed_stop), so no watchdog runs and nobody else can set it
    back: the PC makes the one write itself, by device rule 4 exactly as its permissive write: the address of
    this session (table or one match), the 4 bytes read permissive right before (restore_enforcing's read),
    one single-byte write, a read-back; a mismatch never writes again (blocked, RECOVERY). Rule A (one
    restorer) holds: the PC writes only where no watchdog of this session exists. Returns False."""
    log(f'      SELinux state at {_hex(addr)}: no watchdog ran in this session, so this PC sets it back '
        '(one byte write)')
    adb.shell(f'busybox devmem {_hex(addr + 1)} 8 0x01')
    back = _devmem_read(adb, addr + 1, 8)
    if back == 1:
        SESSION['selinux_wrote'] = SESSION['wd_pending'] = False
        log(f'      SELinux state at {_hex(addr)} reads enforcing again (written by this PC, read back)')
        return False
    SESSION['blocked'] = True
    try:    # remembered on the goggles until they restart (rule B), as the permissive write's mismatch is
        adb.shell(f'echo blocked > {WD_STATE}')
    except Exception:  # noqa: BLE001 - the in-memory flag still blocks this session
        pass
    log(f'SELinux report (read-back mismatch): address={_hex(addr)}, read_back={_hex(back, 2)}; no second write')
    _recovery(log, warn, 'SELinux: the write that sets it back did not read back; nothing more is written.')
    return False


def stop_watchdog(adb):
    """End the watchdog of an earlier or this session (deploy, quit, uninstall). If it is in the middle of
    its own stop ('acting'), wait up to 30 s for it to finish instead of cutting it off half way. Then drop
    its pid, stop request, restore and state files. Returns the shell output ('watchdog_stopped')."""
    return adb.shell(WD_STOP, timeout=60)


def write_restore(adb):
    """The restore file for the watchdog: the SELinux address this session checked and the 4 bytes the
    watchdog must read before its one write; removed when this session owes no restore (the watchdog
    then writes nothing). Called by deploy the moment the restore becomes owed."""
    addr = SESSION['selinux_addr']
    if SESSION['selinux_wrote'] and addr is not None and not SESSION['blocked']:
        adb.shell(f"echo '{_hex(addr)} {_hex(addr + 1)} {_hex(SELINUX_PERMISSIVE, 8)}' > {WD_RESTORE}")
    else:
        adb.shell(f'rm -f {WD_RESTORE}')


def start_watchdog(adb, log=print, warn=None, env='', quiet=False):
    """Start the dead-man watchdog of this session (deploy, before its SELinux step; on closed-folder goggles
    right after it) with the restore file as write_restore leaves it; `env` = _wd_env's words (empty on
    goggles like ours). True when the watchdog reports 'watching'; else a console warning, or with quiet=True
    (take_guard and permissive_first, round 3: their caller acts on False and never streams unguarded) none."""
    write_restore(adb)
    adb.shell(f'rm -f {WD_STOPF} {WD_STATE} {WD_ALIVEF}; {env}setsid sh {WD_REMOTE} </dev/null >/dev/null 2>&1 &')
    for _ in range(5):
        time.sleep(1)
        if adb.shell(f'cat {WD_STATE} 2>/dev/null').strip() == 'watching':
            log('      watchdog on the goggles is watching (they return to their own state by themselves '
                'if this PC goes away)')
            return True
    if quiet:
        return False
    line = ('WARNING: the safety watchdog on the goggles did not start. If this window is closed or the '
            'cable is pulled, the goggles keep the receiver until they are powered off.')
    log('      ' + line)
    if warn is not None and warn is not log:
        warn(line)
    return False


# Read-only (p132-a D4): the watchdog's own cgroup lines, by the pid from its pid file. No write, no `>`.
WD_CGROUP_CMD = (f'p=$(cat {TMP}/natartos_watchdog.pid 2>/dev/null); case "$p" in ""|*[!0-9]*) echo cg_nopid;; '
                 '*) cat /proc/$p/cgroup 2>/dev/null || echo cg_noread;; esac')
WD_CGROUP_WAIT_S = 10       # the whole wait, first read at once included (D7; 5 s until D8)
# D8 (live 2026-12-02, fw 01.00.1400): the watchdog's CPU kept the stale enforcing value for about 5 s while
# the PC waited idle, so it left the group only on its attempt 7, at the very end of the old 5 s wait. The
# same read-only memory touch selinux_permissive uses between its polls gets that stale cache line evicted.
WD_CGROUP_NUDGE = 'busybox dd if=/dev/zero of=/dev/null bs=4M count=8 2>/dev/null'
WD_CGROUP_STEP_S = 0.5      # between reads
WD_CGROUP_WARN = ('the watchdog on the goggles may not outlive the USB service; if the goggles leave service '
                  'mode by themselves, power them off and on to get their own view back')


def _cpuacct_path(out):
    """The path of the cpuacct line of /proc/<pid>/cgroup text (`N:ctrl,ctrl:path`), or None."""
    for ln in (out or '').splitlines():
        parts = ln.strip().split(':', 2)
        if len(parts) == 3 and 'cpuacct' in parts[1].split(','):
            return parts[2]
    return None


def watchdog_cgroup(adb, log=print, warn=None, wait_s=WD_CGROUP_WAIT_S, step_s=WD_CGROUP_STEP_S):
    """Deploy, every round, right after the SELinux write and before anything else changes the goggles
    (p132-a D7): did this round's watchdog leave adbd's cpuacct group (/uid_*), so it outlives the goggles
    leaving service mode? First read at once, then every step_s, at most wait_s in all; 'outside' or
    'unknown' end it at once. After an 'inside' earlier in this launcher process (whatever later rounds
    read): one read, no wait, no second warning. Also called by --uninstall at the same place. Read-only;
    never refuses and never raises (Ctrl+C passes through to the caller's unwind).
    Sets and returns SESSION['wd_cgroup']: 'outside', 'inside' or 'unknown'."""
    warned = bool(SESSION.get('wd_cgroup_warned'))
    rounds = 0 if warned else int(round(wait_s / step_s))
    result, why = 'unknown', 'no answer'
    deadline = time.monotonic() + wait_s      # round 3: the bound is wall time, the step count only caps it
    try:
        for i in range(rounds + 1):
            out = adb.shell(WD_CGROUP_CMD, timeout=10)
            path = _cpuacct_path(out)
            if path is None:
                result = 'unknown'
                why = 'no pid file' if 'cg_nopid' in out else (out.strip().splitlines() or ['no answer'])[-1][:80]
                break
            if not path.startswith('/uid_'):
                result = 'outside'
                break
            result = 'inside'
            if i >= rounds or time.monotonic() >= deadline:
                break
            if 'adb timed out' in (adb.shell(WD_CGROUP_NUDGE, timeout=10) or ''):   # D8: read-only nudge
                result, why = 'unknown', 'the goggles did not answer in time'    # round 3: no long wait
                break
            time.sleep(step_s)
    except Exception as e:     # never a refusal: the stream goes on
        result, why = 'unknown', str(e)[:80]
    SESSION['wd_cgroup'] = result
    if result == 'outside':
        log('      the watchdog on the goggles runs outside the USB service (it outlives a dropped connection)')
    elif result == 'inside' and not warned:
        SESSION['wd_cgroup_warned'] = True
        log('      ' + WD_CGROUP_WARN)
        if warn is not None and warn is not log:
            warn(WD_CGROUP_WARN)
    elif result == 'unknown':
        log("      could not read the watchdog's group on the goggles (%s); the stream goes on" % why)
    return result


def take_guard(adb, want_sha, log=print, warn=None):
    """Deploy and --uninstall, before their SELinux step: an earlier run's watchdog that still watches
    finishes its own stop first (it owes that run's restore; round-2 review: killing it first left nobody
    owing it), then it is ended and this session's watchdog is pushed (hash-checked) and started.
    Rule B (round 5; round 6: read only after the old watchdog is ended, so its own stop can no longer
    change the state, and before start_watchdog clears it; WD_STOP keeps the state file): 'blocked' (an
    SELinux write of an earlier session did not read back) with SELinux still permissive = the goggles were
    not restarted since: this session writes nothing and stops with the power-cycle text. 'blocked' with
    enforcing = restarted since; start_watchdog clears the stale value."""
    stop_by_watchdog(adb, log=log)
    stop_watchdog(adb)
    # fix-tmp-order: the probe comes after the earlier watchdog is ended (its own stop can set enforcing back
    # and change the answer) and before the first write of this session
    refused, mode = tmp_probe(adb)
    SESSION['closed_tmp'], SESSION['tmp_mode'], SESSION['wd_pending'] = refused, mode, False
    # adversary r3 A1/A2: rule B for both orders (a permissive start takes the closed order now, and
    # permissive_first would adopt a 'blocked' permissive state without a write and log "restarted since")
    if adb.shell(f'cat {WD_STATE} 2>/dev/null', timeout=10).strip() == 'blocked':
        if _selinux_is_permissive(adb):
            SESSION['blocked'] = True
            raise SelinuxWriteMismatch('an earlier SELinux write on these goggles did not read back and they '
                                       'have not been restarted since; nothing was written')
        log('      an earlier SELinux write did not read back, but the goggles were restarted since')
    if refused:
        log('      /data/local/tmp is closed to this PC while SELinux is enforcing (or SELinux is permissive '
            'already, so a write there proves nothing): SELinux is switched first, then the watchdog is started')
        return 'selinux_first'
    _done(DONE_WD_COPIED)
    try:
        push_verified(adb, 'natartos_watchdog.sh', WD_REMOTE, want_sha, log=log)
    except RuntimeError as e:
        # H8: the first write of the run refused with Permission denied. Before it only reads and WD_STOP ran,
        # so there is nothing to undo (S1-c); the read set is logged and the refusal named. Other errors: as before.
        if not H8_REMOTE_REFUSAL.search(str(e)):
            raise
        raise TmpRefused(tmp_refusal_report(adb, log=log)) from e
    if start_watchdog(adb, log=log, warn=warn, env=_wd_env(), quiet=True):  # first-client grace covers deploy
        return 'guarded'
    # Round 3 (item 2, live C12): no SELinux write in this order without a watchdog that watches. The folder may
    # refuse what the probe did not try (a passing probe is not proof), so a late watchdog is ended and the
    # closed order follows: SELinux first, the watchdog pushed and started while permissive; if it does not
    # start there either, permissive_first stops and the PC sets SELinux back (restore_enforcing).
    stop_watchdog(adb)
    SESSION['closed_tmp'] = True
    log('      the watchdog on the goggles could not be started while SELinux is enforcing: SELinux is switched '
        'first, then the watchdog is started again')
    return 'selinux_first'


# -- fix-tmp-order (#131 #136 #85 #76 #128 #71 #79 #87 #122) -------------------------------------------------
# On some goggles the PC's root shell (u:r:su:s0) may not even stat /data/local/tmp while SELinux is enforcing,
# so the watchdog push of take_guard is refused. 1.2.0 switched SELinux first and works there. One read-only
# probe decides: ls itself answers "Permission denied" for the folder = the SELinux write first (rule 4 as
# always), then this session's watchdog (rule 6 push, started at once), then the rest as always. Any other
# answer, no answer or doubt = the order of 1.5.0, unchanged. The same answer gives the folder's mode, so the
# `chmod 777` of deploy is set back at the stop (the watchdog gets the mode in WD_TMPMODE; no file).
TMP_LS = f'ls -ld {TMP} 2>&1'
# Round 3 (live C11/C12, 04.12, fw 01.00.1400): after a permissive period of the same power cycle `ls -ld` passes
# under enforcing while writes into the folder stay refused, so a stat-only probe sent the next session down the
# 1.5.0 order and its watchdog could not be placed. The decision now rests on what the session needs, a write:
# our own probe file is created, renamed (the push goes to .tmp, then mv) and removed; nothing else is written.
TMP_PROBE = (f'{TMP_LS}; f={TMP}/.ggl_probe_$$; if touch $f 2>/dev/null && mv -f $f $f.m 2>/dev/null && '
             'rm -f $f.m 2>/dev/null; then echo tmp_write=ok; else rm -f $f $f.m 2>/dev/null; '
             'echo tmp_write=refused; fi; getenforce 2>/dev/null; cat /sys/fs/selinux/enforce 2>/dev/null')
# closed order, once permissive: the folder's mode, and a probe file a refused rm left behind goes (ours only)
TMP_MODE_READ = f'rm -f {TMP}/.ggl_probe_* 2>/dev/null; {TMP_LS}'
TMP_PROBE_DENIED = re.compile(r"/data/local/tmp'?: Permission denied")
_TMP_MODE_LINE = re.compile(r'd([r-][w-][xsS-][r-][w-][xsS-][r-][w-][xtT-])\S*\s.*\s/data/local/tmp/?')
NOT_SUPPORTED = ('this goggles firmware is not supported yet (its protection could not be switched to '
                 'permissive)')
TMP_REFUSED_PERMISSIVE = ('the goggles refused the watchdog file in /data/local/tmp even with SELinux '
                          'permissive; nothing else was copied')
WD_NOT_STARTED = ('the safety watchdog on the goggles did not start, so this run stopped before anything was '
                  'installed; the lines above say whether SELinux reads enforcing again')


def _octal_mode(perm):
    """'rwxrwx--x' -> '771', 'rwxrwxrwt' -> '1777' (ls -l letters, setuid/setgid/sticky included)."""
    bits, special = 0, 0
    for i, ch in enumerate(perm):
        if ch not in '-ST':
            bits |= (4, 2, 1)[i % 3] << (3 * (2 - i // 3))
        if ch in 'sS':
            special |= 4 if i == 2 else 2
        if ch in 'tT':
            special |= 1
    return f'{special}{bits:03o}' if special else f'{bits:03o}'


def _mode_of(out):
    """The octal mode from the first `ls -ld /data/local/tmp` listing line in out (lines stripped), else None."""
    if not isinstance(out, str):
        return None
    return next((_octal_mode(m.group(1)) for m in (_TMP_MODE_LINE.fullmatch(ln.strip()) for ln in out.splitlines())
                 if m), None)


def tmp_probe(adb):
    """(refused, mode) from one TMP_PROBE: `ls -ld` and the write of our own probe file. refused when the write
    is refused (round 3: a stat can pass where writes do not) or ls answers Permission denied with no listing;
    mode = the octal mode from a listing, else None. An exception or no answer is doubt: (False, None), the
    1.5.0 order, whose watchdog start then decides (take_guard). Never raises."""
    try:
        out = adb.shell(TMP_PROBE, timeout=10)
    except Exception:  # noqa: BLE001 - doubt keeps the 1.5.0 order
        return False, None
    out = out if isinstance(out, str) else ''
    mode = _mode_of(out)
    # adversary r3 A2: permissive already (an earlier run died before its watchdog watched): the write passes
    # for that reason alone and the stop ends under enforcing, so the closed order
    permissive = any(ln.strip() in ('Permissive', '0') for ln in out.splitlines())
    return (permissive or 'tmp_write=refused' in out
            or (mode is None and bool(TMP_PROBE_DENIED.search(out)))), mode


def _tmp_mode(adb):
    """Closed order, permissive: the folder's mode (TMP_MODE_READ), else None. Never raises."""
    try:
        return _mode_of(adb.shell(TMP_MODE_READ, timeout=10))
    except Exception:  # noqa: BLE001 - an unknown mode is never changed
        return None


def _wd_env(kind='deploy'):
    """Environment words for the watchdog start: WD_CLOSED on closed-folder goggles (A2: it writes its files
    before its SELinux step; 'uninstall' also removes its own files there), WD_TMPMODE when the folder's
    mode is known and not 777 (it sets it back at its stop). Empty on goggles like ours: the start command of
    1.5.0, byte for byte."""
    words = []
    if SESSION.get('closed_tmp'):
        words.append(f'WD_CLOSED={kind}')
    mode = SESSION.get('tmp_mode')
    if mode is not None and mode != '777':
        words.append(f'WD_TMPMODE={mode}')
    return ''.join(w + ' ' for w in words)


def permissive_first(adb, want_sha, log=print, warn=None, kind='deploy'):
    """fix-tmp-order A, after take_guard answered 'selinux_first': the SELinux step of rule 4 (unknown firmware:
    exactly one structural match, else a refusal with zero writes, A3), and only once permissive: rule B's
    read, the folder's mode, the watchdog pushed (rule 6) and started with the restore file. Returns False
    when the SELinux step refused or did not show. The pre-guard window (SESSION['wd_pending']) runs from
    the write to the start: a failure in it reaches the caller's unwind, which only reads SELinux (rule A:
    only a watchdog writes enforcing), so it ends in RECOVERY (power cycle), as in 1.2.0."""
    SESSION['wd_pending'] = True
    if not selinux_permissive(adb, log=log):
        return False
    if adb.shell(f'cat {WD_STATE} 2>/dev/null', timeout=10).strip() == 'blocked':
        # rule B: this session found the goggles enforcing (the probe, the 4-byte read before the write)
        log('      an earlier SELinux write did not read back, but the goggles were restarted since')
    SESSION['tmp_mode'] = _tmp_mode(adb)        # readable now: the mode deploy's chmod sets back at the stop
    _done(DONE_WD_COPIED)
    try:
        push_verified(adb, 'natartos_watchdog.sh', WD_REMOTE, want_sha, log=log)
    except RuntimeError as e:
        if not H8_REMOTE_REFUSAL.search(str(e)):
            raise
        tmp_refusal_report(adb, log=log)
        raise SystemExit(TMP_REFUSED_PERMISSIVE) from e
    _done(DONE_WD_STARTED)
    if not start_watchdog(adb, log=log, warn=warn, env=_wd_env(kind), quiet=True):
        # round 3 (item 2, live C12): permissive and no watchdog watches, so nobody would set SELinux back: stop
        # here, before /vendor; the unwind (stop_receiver) ends any late watchdog by WD_STOP and then the PC
        # sets SELinux back itself (restore_enforcing, wd_pending still True)
        raise SystemExit(WD_NOT_STARTED)
    SESSION['wd_pending'] = False
    return True


def tmp_mode_back(adb, log=print):
    """When deploy's chmod 777 changed the folder's mode (SESSION['tmp_mode_owed']): set it back and read it
    (the watchdog did the same at its stop; chmod twice is harmless). Never raises."""
    mode = SESSION.get('tmp_mode_owed')
    if not mode:
        return
    try:
        out = adb.shell(f'chmod {mode} {TMP} 2>/dev/null; {TMP_LS}', timeout=10)
    except Exception as e:  # noqa: BLE001 - a report only
        out = str(e)
    # m7 (round 2): lines stripped as in tmp_probe (a trailing blank or \r gave a false "could not be confirmed")
    now = _mode_of(out)
    if now == mode:
        SESSION['tmp_mode_owed'] = None
        log(f'      {TMP} has its own mode {mode} again')
    else:
        log(f'      {TMP}: its mode {mode} could not be confirmed (read: {now or "nothing"}); the watchdog sets '
            'it back at its stop')


def _closed_watchdog_stop(adb, log=print, wait_s=WD_FINISH_S):
    """A2: the clean stop on closed-folder goggles. The watchdog writes its files before its SELinux step and
    the folder closes with it, so its state reads '' afterwards; the decisive check is the PC's read-only
    devmem read at the session's address. 'enforcing' when it reads enforcing, 'blocked' when the watchdog
    reports its write did not read back, 'stale' when a 'watching' left no answer after WD_REACT_S (no living
    watchdog), else 'busy': wait_s passed and SELinux does not read enforcing.
    Round 2 (F1): no state ends the wait early while SELinux does not read enforcing. 'done', '' (the
    uninstall kind removes its state file before its SELinux step) and anything else can come before the one
    write that only the watchdog makes (rule A), and a WD_STOP then would cut it off half way."""
    addr = SESSION['selinux_addr']

    def wd_state():
        return adb.shell(f'cat {WD_STATE} 2>/dev/null', timeout=10).strip()
    if wd_state() in ('watching', 'acting'):
        request_stop(adb, timeout=10)
    for i in range(int(wait_s)):
        if addr is not None and _devmem_read(adb, addr, 32) == SELINUX_ENFORCING:
            log('      the watchdog on the goggles stopped the receiver and set their own state back '
                '(SELinux reads enforcing)')
            return 'enforcing'
        st = wd_state()
        if st == 'blocked':
            log('      the watchdog on the goggles stopped the receiver; its SELinux write did not read back')
            return 'blocked'
        if st == 'watching' and i >= WD_REACT_S:
            log('      the watchdog on the goggles did not answer the stop request; the PC goes on')
            return 'stale'
        time.sleep(1)
    log(f'      the watchdog on the goggles did not set SELinux back within {int(wait_s)} s; it is left running '
        '(only it sets SELinux back, the PC never writes it)')
    return 'busy'


def _closed_stop(adb, log=print, warn=None):
    """stop_receiver on closed-folder goggles (A2). While permissive the PC sees everything, so it stops the
    bridge, brings the stock dji_glasses back and sets the folder's mode back first (the watchdog still
    guards meanwhile); then the watchdog's stop (vendor ro, SELinux) with the devmem read as the check.
    When enforcing is back already (the watchdog acted on its own) the PC only reads, blind as in rule E.
    Returns False when the watchdog was left running (round 2, F1: SELinux did not read enforcing within
    WD_FINISH_S and a living watchdog may still be about to write it; ending it would leave nobody), else True."""
    addr = SESSION['selinux_addr']
    seen = bool(SESSION['selinux_wrote'] and addr is not None
                and _devmem_read(adb, addr, 32) == SELINUX_PERMISSIVE)
    if seen:
        adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null')
        if not report_bridge_left(adb, log=log, warn=warn):
            log('      bridge stopped')
        restore_stock_ui(adb, log=log, warn=warn)
        tmp_mode_back(adb, log=log)
    if not SESSION.get('wd_pending') and _closed_watchdog_stop(adb, log=log) == 'busy':
        return False
    stop_watchdog(adb)
    if not seen:
        adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null')
        if not report_bridge_left(adb, log=log, warn=warn):
            log('      bridge stopped')
        restore_stock_ui(adb, log=log, warn=warn)
    return True


def permissive_guarded(adb, log=print):
    """Deploy and --uninstall, after take_guard: the SELinux step, its restore handed to the watchdog the
    moment it is owed, and again after the step (the restore file matches the session)."""
    _ON_OWED[:] = [lambda: write_restore(adb)]
    try:
        ok = selinux_permissive(adb, log=log)
    finally:
        _ON_OWED.clear()
    if SESSION['selinux_wrote']:
        write_restore(adb)
    return ok


def request_stop(adb, timeout=2.5):
    """The one short command the PC sends when its window is closed (orchestrator/deadman.py): the
    watchdog on the goggles does the stop at once. Raises on adb errors and timeouts."""
    return adb.shell(WD_STOP_REQUEST, timeout=timeout)


def keep_alive(adb, timeout=3.0):
    """The PC's keep-alive for the watchdog (deadman.KeepAlive). Raises on adb errors and timeouts."""
    return adb.shell(WD_ALIVE, timeout=timeout)


BRIDGE_LOG = '/data/local/tmp/eyepiece.log'
# every exit line of the shipped binary that names Back (-b; pinned against its strings by a test)
BACK_LINES = ('Back clicked', 'Back held', 'fb_stop seen (long-hold Back)')
ENDED_CMD = f'echo pid=$(pidof eyepiece_bridge); tail -n 20 {BRIDGE_LOG} 2>/dev/null'
BRIDGE_PID_CMD = 'echo pid=$(pidof eyepiece_bridge)'
BUTTONS_HELD = ('The receiver on the goggles did not end, so the goggles buttons may stay held: '
                'switch the goggles off and on to free them.')
# the same case when this session started no -b (the default); an earlier --goggles-buttons run (or another
# process) may have left a -b bridge, which this process cannot know: the power cycle ends either
BRIDGE_LEFT = ('The receiver on the goggles did not end: switch the goggles off and on to end it. If this program '
               'ran with --goggles-buttons before, the goggles buttons may stay held until then.')


def _bridge_pids(out):
    """The pids from an answer of 'echo pid=$(pidof eyepiece_bridge)...', or None when the answer has no line
    of its own that starts with 'pid=' (adb error text, a warning glued to it): doubt. Never raises."""
    if not isinstance(out, str):
        return None
    for ln in out.splitlines():
        if ln.startswith('pid='):
            return ln[4:].strip()
    return None


def ended_on_goggles(adb, timeout=5, retry_s=1.0, exit_reads=3):
    """Contract 2 (p131): True only when no eyepiece_bridge runs AND the tail of its log holds its own Back
    line, i.e. the user ended the picture with Back on the goggles. Read-only (pidof, tail), never raises;
    any error or doubt is False (the caller then keeps its old behaviour). deploy removes the log before the
    bridge starts, so a Back line is this session's. One retry after retry_s when the bridge is gone but
    its last lines are not in the log yet (exit vs tail race). A Back line while the bridge still runs means
    it is still exiting (its own cleanup after closing the PC's connection): up to exit_reads more reads,
    retry_s apart, until it is gone; only a bridge that outlives them is False."""
    flush_retry = True
    exiting = exit_reads
    while True:
        try:
            out = adb.shell(ENDED_CMD, timeout=timeout)
        except Exception:  # noqa: BLE001 - contract 2: any error is False
            return False
        pid = _bridge_pids(out)
        if pid is None:
            return False        # no answer of its own from the goggles (adb timed out, offline, garbled)
        back = any(b in out for b in BACK_LINES)
        if not pid and back:
            return True
        if pid and not back:
            return False        # a bridge runs and logged no Back: not a Back exit
        if pid:                 # Back logged, the bridge is still exiting
            if exiting <= 0:
                return False
            exiting -= 1
        else:                   # gone, no Back line yet: one retry for the flush race
            if not flush_retry:
                return False
            flush_retry = False
        time.sleep(retry_s)


def report_bridge_left(adb, log=print, warn=None, reads=2, wait_s=1.0):
    """After the PC's pkill -9: read (pidof only) whether a receiver still runs; one that outlives `reads`
    reads wait_s apart (stuck in the kernel, kill -9 cannot end it) lives until power-off (with -b it also
    holds the goggles buttons: BUTTONS_HELD, otherwise BRIDGE_LEFT), so the user gets that line once. Never kills again, never raises; doubt (no answer) says nothing."""
    try:
        for i in range(reads):
            if not _bridge_pids(adb.shell(BRIDGE_PID_CMD, timeout=10)):
                return False
            if i < reads - 1:
                time.sleep(wait_s)
    except Exception:  # noqa: BLE001 - a report only
        return False
    text = BUTTONS_HELD if SESSION.get('buttons') else BRIDGE_LEFT     # buttons are held only with -b
    log('      ' + text)
    if warn is not None and warn is not log:
        warn(text)
    return True


def stop_by_watchdog(adb, log=print, wait_s=WD_FINISH_S):
    """The clean stop through the watchdog: the stop request, then up to wait_s for it to report 'done'
    (receiver stopped, stock dji_glasses, /vendor ro, enforcing). The watchdog stays alive all the while,
    so a window closed or a cable pulled during the stop still ends in the stock state. False when no
    watchdog runs or it did not finish."""
    def wd_state():
        return adb.shell(f'cat {WD_STATE} 2>/dev/null', timeout=10).strip()
    first = wd_state()
    if first == 'acting' and _watchdog_runs(adb) is False:
        # round 3 (F-acting, live C11): a closed-folder watchdog keeps 'acting' in its state file through its
        # SELinux write (F1) and then exits, and some units let the root shell read that file under enforcing;
        # with no watchdog process left there is nothing to wait for (a living one is still waited for)
        log("      the watchdog state on the goggles reads 'acting' but no watchdog runs any more; nothing to wait for")
        return False
    if first == 'done':
        # start_watchdog clears the state file each session, so 'done' is this session's watchdog: it saw the
        # receiver end (Back on the goggles, a crash) and already did the whole stop by itself
        log('      the watchdog on the goggles had already set their own state back')
        return True
    if first not in ('watching', 'acting'):
        return False
    request_stop(adb, timeout=10)
    for i in range(int(wait_s)):
        time.sleep(1)
        st = wd_state()
        if st in ('done', 'blocked'):
            log('      the watchdog on the goggles stopped the receiver and set their own state back' if st == 'done'
                else '      the watchdog on the goggles stopped the receiver; its SELinux write did not read back')
            return True
        if st not in ('watching', 'acting') or (st == 'watching' and i >= WD_REACT_S):
            break       # a living watchdog is 'acting' within 1-2 s; 'watching' left by a power-off is stale
    log('      the watchdog on the goggles did not finish the stop; the PC goes on')
    return False


def stop_receiver(adb, log=print, restore_selinux=True, warn=None, stays_on=True):
    """Stop hook (contract 3): on a verified Goggles 3 only (model_gate first). The watchdog does the stop
    (stop_by_watchdog) while it still guards the goggles, whether or not it acted already on its own timer;
    then it is ended and the PC checks each part and does what is left: stop the bridge, the goggles' own
    dji_glasses (restore_stock_ui), and it reads SELinux (restore_enforcing: never a write; permissive
    still = blocked, RECOVERY).
    receiver_started goes False only after the stop, so a close during the stop still sends the request.
    Never raises (it runs in a finally). Safe to call more than once. Returns 'finished' when every step
    ran and no SELinux restore is still owed (--uninstall removes the watchdog's files only then), else
    'ended' when this stop already ended the watchdog (nobody restores: power cycle), else 'left' (it
    stopped before ending the watchdog, which keeps its files and acts on its own timers)."""
    finished = 'left'
    try:
        model_gate(adb)
        if restore_selinux and SESSION.get('closed_tmp'):
            # fix-tmp-order A2: the folder closes to the PC with enforcing; the PC's checks come first.
            # 'left' (round 2, F1): the watchdog was not ended because it may still owe the SELinux write
            finished = 'ended' if _closed_stop(adb, log=log, warn=warn) else 'left'
        else:
            if restore_selinux:
                stop_by_watchdog(adb, log=log)
            stop_watchdog(adb)      # finished or not: from here no watchdog acts beside the PC's checks
            finished = 'ended'      # the watchdog did its stop and exited, or it was ended: nobody acts any more
            adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null')
            if not report_bridge_left(adb, log=log, warn=warn):
                log('      bridge stopped')
            restore_stock_ui(adb, log=log, warn=warn)
            tmp_mode_back(adb, log=log)     # only when deploy's chmod 777 changed it (never on goggles like ours)
        if restore_selinux:     # one restorer, the watchdog (round 5, rule A): the PC only reads
            restore_enforcing(adb, log=log, warn=warn)
        SESSION['receiver_started'] = False
        if not (restore_selinux and SESSION['selinux_wrote']):
            finished = 'finished'
    except VendorRefused as e:
        SESSION['receiver_started'] = False      # not a Goggles 3: nothing of ours to stop there
        log(f'      receiver not stopped: {e}')
    except Exception as e:  # noqa: BLE001
        _recovery(log, warn, f'Stopping the receiver failed ({e}).')
    if restore_selinux and stays_on:     # the quit path; uninstall prints it once at its end
        log(STAYS_ON)
    return finished


def _ours_left(adb, tmp_names):
    """Read-only: which of /vendor/natartos, the given names in /data/local/tmp and the inject pid file exist."""
    out = adb.shell('ls -d /vendor/natartos ' + ' '.join(f'{TMP}/{n}' for n in [*tmp_names, INJECT_PID[len(TMP) + 1:]])
                    + ' 2>/dev/null')
    return [w for w in out.split() if w.startswith(('/vendor/natartos', TMP))]


def uninstall(adb, log=print):
    """--uninstall: model and /vendor checks (read-only), then the deploy guard (take_guard: an earlier
    watchdog finishes, this session's starts; permissive_guarded hands it the restore). Stop the bridge and
    bring the stock dji_glasses back (nothing of ours stays mapped, the loop and its pid file are gone),
    remove /vendor/natartos and our /data/local/tmp files except the watchdog's own, remount ro + check.
    Every way out (Ctrl+C included) ends through stop_receiver: the watchdog finishes (ro, enforcing when
    owed), the PC checks, the watchdog is ended. Only then its files go, and ls reads back.
    Order (round-2 review 2): the watchdog acts only on a stop request (sent by stop_receiver after the
    removal, or by the close handler as the process ends) or after 90 s with no keep-alive; the removal
    leaves its pid file in place, so it never exits or acts because of the rm."""
    sums = verify_dist(['natartos_watchdog.sh'])
    model_gate(adb)
    vendor_gate(adb, 0, log=log)
    if OUR_DIRS[0] != '/vendor/natartos':       # the rm below is literal; refuse if the constant drifted
        raise VendorRefused('internal check failed: unexpected receiver folder; nothing was removed')
    wd_files = [n for n in OUR_TMP_FILES if n.startswith('natartos_watchdog.')]
    first = take_guard(adb, sums['natartos_watchdog.sh'], log=log) == 'selinux_first'
    tmp_left = []
    try:
        # fix-tmp-order: on closed-folder goggles the same order as deploy; the watchdog removes its own files
        ok = (permissive_first(adb, sums['natartos_watchdog.sh'], log=log, kind='uninstall') if first
              else permissive_guarded(adb, log=log))
        if not ok:
            raise VendorRefused('the goggles protection could not be switched to permissive; nothing was removed')
        watchdog_cgroup(adb, log=log)      # D7: nothing more changes until the watchdog is seen outside (or 10 s)
        adb.shell('busybox pkill -9 eyepiece_bridge 2>/dev/null')
        report_bridge_left(adb, log=log)
        restore_stock_ui(adb, log=log)
        adb.shell('mount -o remount,rw /vendor')
        try:
            adb.shell('rm -rf /vendor/natartos')
            adb.shell(f'cd {TMP} && rm -f {" ".join(n for n in OUR_TMP_FILES if n not in wd_files)}')
            adb.shell('sync')
        finally:
            vendor_readonly(adb, log=log)
        if first:
            # F3 (round 2): this PC can list /data/local/tmp on closed-folder goggles only while SELinux is
            # permissive, i.e. now, before the stop; afterwards ls there is refused and 2>/dev/null hides it
            tmp_left = _ours_left(adb, [n for n in OUR_TMP_FILES if n not in wd_files])
    except BaseException:
        if not (first and not SESSION['selinux_wrote']):     # closed folder, nothing written (A3): nothing to stop
            stop_receiver(adb, log=log, stays_on=False)
        raise
    stopped = stop_receiver(adb, log=log, stays_on=False)           # uninstall's log is the console already
    if stopped == 'left':
        # Round-3 review: the watchdog may still owe the SELinux restore; removing its pid file would make it
        # exit without acting. Its files stay, it acts on its own timers once this process is gone.
        _recovery(log, None, 'The receiver stop did not finish; the watchdog on the goggles was left to finish it.')
        raise UninstallFailed('the receiver stop did not finish; the watchdog files were left on the goggles')
    if stopped == 'ended':
        # Round-4 review: the watchdog was ended already, nobody restores SELinux: only the power cycle helps.
        _recovery(log, None, 'The receiver stop did not finish and no watchdog runs on the goggles any more.')
        raise UninstallFailed('the receiver stop did not finish; the goggles need a power cycle')
    if first:
        # A2: the watchdog (WD_CLOSED=uninstall) removed its own files before its SELinux step; enforcing is
        # back, so this PC cannot list that folder any more: the list read while permissive decides (F3)
        if tmp_left:
            raise UninstallFailed('some receiver files are still on the goggles: ' + ' '.join(tmp_left))
        log('      checked while SELinux was still permissive, right after the removal: /vendor/natartos and our '
            'receiver files in /data/local/tmp are gone. Not checked: the watchdog\'s own files there (its log, '
            'state and script); it removes them itself just before it sets SELinux back, and this PC cannot list '
            'that folder once SELinux is enforcing')
    else:
        adb.shell(f'cd {TMP} && rm -f {" ".join(wd_files)}')
        left = _ours_left(adb, OUR_TMP_FILES)
        if left:
            raise UninstallFailed('some receiver files are still on the goggles: ' + ' '.join(left))
    log(notices.UNINSTALL_DONE or 'Receiver files removed from the goggles.')
    log(STAYS_ON)


# -- health read (contract 2) -------------------------------------------------------------------
# Thresholds. No live baseline was taken (lanes must not touch the goggles), so HEALTH_BASELINE_C is
# a conservative assumption, not a measurement: warn = baseline + 10 C, stop = baseline + 20 C or the
# lowest thermal trip point the goggles report, whichever is lower. G8 replaces it with a measured one.
HEALTH_BASELINE_C = 50.0
HEALTH_WARN_DELTA_C = 10.0
HEALTH_STOP_DELTA_C = 20.0
BATTERY_WARN_PCT = 15
BATTERY_STOP_PCT = 7
HEALTH_TIMEOUT_S = 2.0
TEMP_RANGE_C = (-20.0, 150.0)     # a reading outside this is a broken sensor, not a temperature
TRIP_MIN_C = 40.0                 # trip points below this are not heat limits (e.g. fan steps, 0)
# One read-only command: zone type and temp, its trip points, power supplies, free space on /vendor.
HEALTH_CMD = ('for z in /sys/class/thermal/thermal_zone*; do '
              'echo "TZ $z $(cat $z/temp 2>/dev/null) $(cat $z/type 2>/dev/null)"; '
              'for t in $z/trip_point_*_temp; do echo "TRIP $(cat $t 2>/dev/null)"; done; done; '
              'for p in /sys/class/power_supply/*; do '
              'echo "PS $p $(cat $p/type 2>/dev/null) $(cat $p/capacity 2>/dev/null)"; done; '
              'df -k /vendor')


def _celsius(raw):
    """Celsius from a sysfs temp (millidegrees, or degrees on some drivers), or None."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if abs(v) >= 1000:
        v /= 1000.0
    return v if TEMP_RANGE_C[0] <= v <= TEMP_RANGE_C[1] else None


def health_limits(trips=()):
    """(warn_c, stop_c) from the baseline, the lowest valid trip point and SHRAMKO_HEALTH_STOP_C."""
    stop = HEALTH_BASELINE_C + HEALTH_STOP_DELTA_C
    valid = [t for t in trips if t is not None and t >= TRIP_MIN_C]
    if valid:
        stop = min(stop, min(valid))
    env = os.environ.get('SHRAMKO_HEALTH_STOP_C', '').strip()
    if env:
        try:
            stop = min(stop, float(env))      # only lowers, never raises the limit
        except ValueError:
            pass
    warn = min(HEALTH_BASELINE_C + HEALTH_WARN_DELTA_C, stop)
    return warn, stop


def parse_health(out):
    """dict of contract 2 from the HEALTH_CMD output. Temperature missing -> state 'unknown'."""
    temps, trips, batt = [], [], None
    for line in out.splitlines():
        t = line.split()
        if not t:
            continue
        if t[0] == 'TZ' and len(t) >= 3:
            c = _celsius(t[2])
            if c is not None:
                temps.append(c)
        elif t[0] == 'TRIP' and len(t) >= 2:
            trips.append(_celsius(t[1]))
        elif t[0] == 'PS' and len(t) >= 4 and t[2].lower() == 'battery' and batt is None:
            try:
                v = int(t[3])
            except ValueError:
                continue
            if 0 <= v <= 100:
                batt = v
    free = _vendor_free_kb(out)
    temp = max(temps) if temps else None
    res = {'temp_c': temp, 'battery_pct': batt, 'free_vendor_kb': free, 'state': 'unknown', 'why': ''}
    if temp is None:
        res['why'] = 'no readable temperature in /sys/class/thermal/thermal_zone*/temp'
        return res
    warn, stop = health_limits(trips)
    notes = [f'{temp:.1f} C (warn {warn:.0f}, stop {stop:.0f})']
    state = 'ok'
    if temp >= stop:
        state = 'stop'
    elif temp >= warn:
        state = 'warn'
    if batt is None:
        notes.append('battery not readable')
    elif batt <= BATTERY_STOP_PCT:
        state = 'stop'
        notes.append(f'battery {batt} %')
    elif batt <= BATTERY_WARN_PCT:
        state = 'warn' if state == 'ok' else state
        notes.append(f'battery {batt} %')
    res['state'] = state
    res['why'] = ', '.join(notes)
    return res


def read_health(adb):
    """Contract 2: temperature, battery and free /vendor space from read-only commands, within 2 s.

    Fails closed: a timeout, an exception or no readable temperature gives state 'unknown' with
    the values None and `why` naming what was not readable; never 'ok'. A missing battery alone does
    not make it unknown (Goggles 3 run from an external battery); `why` then says so."""
    box = {}

    def work():
        try:
            box['out'] = adb.shell(HEALTH_CMD, timeout=HEALTH_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - contract 2: any probe failure -> 'unknown'
            box['err'] = f'{type(e).__name__}: {e}'

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(HEALTH_TIMEOUT_S)
    fail = {'temp_c': None, 'battery_pct': None, 'free_vendor_kb': None, 'state': 'unknown'}
    if th.is_alive():
        return dict(fail, why=f'health read timed out after {HEALTH_TIMEOUT_S:.0f} s')
    if 'err' in box:
        return dict(fail, why='health read failed: ' + box['err'][:120])
    try:
        return parse_health(box.get('out') or '')
    except Exception as e:  # noqa: BLE001 - fails closed, never raises into the stream loop
        return dict(fail, why=f'health output not parsable: {type(e).__name__}')


def main():
    p = argparse.ArgumentParser(description='Deploy Eyepiece to Goggles 3 and stream the PC screen.')
    p.add_argument('--adb')
    p.add_argument('--no-stream', action='store_true', help='deploy only, do not start the sender')
    p.add_argument('--source', choices=('desktop', 'test'), default='desktop')
    p.add_argument('--keyframe-seconds', type=int, default=1)
    args, rest = p.parse_known_args()

    adb = Adb(find_adb(args.adb))
    if not adb.online():
        raise SystemExit('no adb device. Enable ADB first: python goggles_usb.py then enable().')
    import deadman                       # the watchdog acts without the keep-alive (defect D, gate 5)
    deadman.install(adb, active=lambda: deadman.session_active(SESSION))
    deploy(adb, log=deadman.marking(print))
    if args.no_stream:
        print('Deployed. Start the stream with: python eyepiece-pc/eyepiece_pc.py', flush=True)
        return
    print('Streaming the desktop to the goggles (Ctrl+C to stop)...', flush=True)
    # In-process so this works both from the dev tree and a frozen build (no
    # python/sys.executable script to relaunch when frozen).
    import eyepiece_pc
    deadman.run_stream(eyepiece_pc, ['--source', args.source, '--keyframe-seconds', str(args.keyframe_seconds),
                                     '--headtrack', *rest])


if __name__ == '__main__':
    main()
