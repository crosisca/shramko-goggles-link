#!/usr/bin/env python3
"""Linux launcher for Shramko Goggles Link (DJI Goggles 3).

Does on a Mac what shramko_goggles_link.py does on Windows, minus all the Windows driver work
(winpnp.py). Linux needs no USB driver (just a udev rule, see linux/70-dji-goggles.rules): libusb-1.0 talks to the goggles directly, and
goggles_usb.Goggles.open() already has a libusb-1.0 path for macOS/Linux.

Steps:
  1. wait for the goggles on USB (VID 2CA3 PID 0020)
  2. if they are not in service (ADB) mode yet: DUML handshake + enable  (temporary root, gone on reboot)
  3. wait for adb to see them
  4. deploy the receiver onto the goggles (deploy_goggles3.deploy, same as Windows)
  5. stream the screen (eyepiece_pc: x11grab capture + NVENC/VAAPI/QSV or x264)

    python3 linux/goggles_link_linux.py                # full run
    python3 linux/goggles_link_linux.py --detect       # read-only: is it the goggles, which firmware
    python3 linux/goggles_link_linux.py --source test  # stream a test pattern instead of the screen

Part of Shramko Goggles Link (AGPL-3.0-or-later). Linux port derived from the macOS port.
"""
import argparse
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT / 'orchestrator', ROOT / 'eyepiece-pc'):
    sys.path.insert(0, str(p))

import goggles_usb  # noqa: E402
import deploy_goggles3 as deploy  # noqa: E402
import tinkerglass_guard  # noqa: E402


def say(msg):
    print(msg, flush=True)


def wait_for_goggles(timeout_s=120):
    """Open the goggles over libusb-1.0, waiting until they appear."""
    t0, told = time.monotonic(), False
    while time.monotonic() - t0 < timeout_s:
        try:
            return goggles_usb.Goggles.open()
        except goggles_usb.NotConnected:
            if not told:
                say('Waiting for the goggles on USB... (switch them on AFTER plugging the cable in)')
                told = True
            time.sleep(1)
        except goggles_usb.UsbBusy:
            say('Another app holds the goggles (DJI Assistant 2?). Quit it and try again.')
            time.sleep(2)
    raise SystemExit('Goggles not found on USB. Check the cable (data, not charge-only) and power them on.')


def reach_service_mode(adb):
    g = wait_for_goggles()
    if tinkerglass_guard.present(g, log=say):   # read-only; before any adb query or DUML packet (tinkerglass_guard.py)
        raise SystemExit(tinkerglass_guard.GUARD_TEXT)
    say('Goggles found (%s).' % (g.driver or 'libusb-1.0'))
    if g.adb_mode or adb.online():
        say('Already in service mode.')
        return
    info = g.detect()
    say('Model: %s, firmware: %s' % (info.get('model'), info.get('firmware')))
    say('Enabling temporary service mode (undone by rebooting the goggles)...')
    if not g.enable(log=say):
        raise SystemExit('The goggles did not switch to service mode.')
    say('Waiting for adb...')
    for _ in range(60):
        time.sleep(1)
        if adb.online():
            say('adb sees the goggles.')
            return
    raise SystemExit('adb never saw the goggles. Try: adb devices')


def main():
    p = argparse.ArgumentParser(description='Mirror the Linux (X11) screen into DJI Goggles 3.')
    p.add_argument('--detect', action='store_true', help='only identify the goggles, change nothing')
    p.add_argument('--stop-receiver', action='store_true',
                   help='stop the receiver and restore the goggles, then exit')
    p.add_argument('--adb')
    p.add_argument('--redeploy', action='store_true', help='redo the full setup even if the receiver looks ready')
    p.add_argument('--no-stream', action='store_true')
    p.add_argument('--no-restore', action='store_true',
                   help='leave the receiver installed and the watchdog running when the stream ends')
    p.add_argument('--source', choices=('desktop', 'test'), default='desktop')
    args, rest = p.parse_known_args()

    if args.detect:
        g = wait_for_goggles()
        say('Interfaces: %s' % '; '.join(g.iface_summary))
        say('Detect: %s' % g.detect())
        return

    adb = deploy.Adb(deploy.find_adb(args.adb))
    if args.stop_receiver:
        result = deploy.stop_receiver(adb, log=say, warn=say)
        if result != 'finished':
            raise SystemExit('receiver cleanup is incomplete (%s)' % result)
        return

    # The goggles' watchdog acts when the keep-alive stops (defect D, gate 5); a receiver left by an earlier
    # run (already_deployed) has its watchdog too, so this run keeps it alive and stops it on SIGHUP as well.
    import deadman
    adopted = False
    try:
        adopted = not args.redeploy and already_deployed(adb)
        deadman.install(adb, active=lambda: adopted or deadman.session_active(deploy.SESSION), log=say)
        if adopted:
            say('Goggles already set up \u2014 starting video...')
            adb.forward(deploy.EP_PORT)      # ensure the port forward is in place (idempotent)
        else:
            reach_service_mode(adb)
            deploy.deploy(adb, log=deadman.marking(say))
        if args.no_stream:
            say('Deployed. Stream with: python3 eyepiece-pc/eyepiece_pc.py --headtrack')
            return
        say('Streaming to the goggles (Ctrl+C to stop)...')
        import eyepiece_pc

        # SIGTERM (the app's Stop) should unwind cleanly like Ctrl+C does
        def _on_sigterm(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            deadman.run_stream(eyepiece_pc, ['--source', args.source, '--headtrack', *rest])
        except KeyboardInterrupt:
            pass
    finally:
        # Stop only when something of ours runs, as stop_once does in shramko_goggles_link.py: a run that
        # never reached the goggles has nothing to give back and must not print the power-cycle line.
        ours = adopted or any(deploy.SESSION.get(k) for k in ('receiver_started', 'selinux_wrote', 'unrestorable'))
        if ours and not args.no_restore and not args.no_stream:
            deploy.stop_receiver(adb, log=say, warn=say)


def already_deployed(adb):
    """True if the receiver bridge is already running on the goggles, so the slow 6-step
    deploy can be skipped and we can jump straight to streaming."""
    try:
        if not adb.online():
            return False
        return deploy.bridge_listening(adb.shell('cat /proc/net/tcp 2>/dev/null'))
    except Exception:  # noqa: BLE001
        return False


if __name__ == '__main__':
    main()
