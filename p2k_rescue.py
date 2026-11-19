#!/usr/bin/env python3
"""P2K Photo Rescue: copy every file off an old Motorola P2K phone (RAZR V3 and
friends) onto a Windows 10/11 PC over a USB cable, without Motorola's drivers.

It only ever READS from the phone. It never writes to it or deletes anything.

How it works:
  1. The phone plugs in as a USB modem (a COM port, built-in Windows driver).
     We send it "AT+MODE=8", which makes it reconnect in P2K mode.
  2. In P2K mode the phone exposes a "Motorola Test Command" USB interface.
     Windows has no driver for that, so a one-time Zadig step attaches the
     generic WinUSB driver to it.
  3. We then talk the P2K file protocol over USB with libusb, list every file
     and download it.

Protocol details come from these GPL projects:
  moto-p2k (https://github.com/gthrm/moto-p2k), libp2kmoto / moto4lin by
  Dmitry Nezhevenko, and p2k-core (https://github.com/pulkomandy/p2kc).
"""
# SPDX-License-Identifier: GPL-2.0-or-later
import argparse
import csv
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import traceback

try:
    from _version import VERSION   # set by release builds; absent when run from source
except ImportError:
    VERSION = "dev"
VID = 0x22B8                # Motorola
TC_NAME = "test command"    # USB interface string of the P2K file interface
CHUNK = 0x400               # phone accepts up to 1 KB per read
PICTURE_EXT = {".jpg", ".jpeg", ".gif", ".png", ".bmp", ".emp", ".wbmp"}
VIDEO_EXT = {".3gp", ".mp4", ".3g2"}
HEX_LOG_LIMIT = 40          # log raw bytes of the first N exchanges

_log_file = None
_hex_logged = 0


# --------------------------------------------------------------------------
# Output and logging
# --------------------------------------------------------------------------
def _stamp():
    return datetime.datetime.now().strftime("%H:%M:%S")


class Tee:
    """Like Unix tee: everything shown in the window also goes to the log file.

    Live progress updates (writes starting with \\r) stay on screen only; the
    log records one line per file instead.
    """

    def __init__(self, console, f):
        self.console = console
        self.f = f

    def write(self, s):
        self.console.write(s)
        if not s.startswith("\r"):
            self.f.write(s)
            self.f.flush()
        return len(s)

    def flush(self):
        self.console.flush()
        self.f.flush()

    def __getattr__(self, name):
        return getattr(self.console, name)


def log(msg):
    """Technical detail: log file only, timestamped."""
    if _log_file:
        _log_file.write("[%s] %s\n" % (_stamp(), msg))
        _log_file.flush()


def say(msg=""):
    """Show in the window (and, through the Tee, in the log)."""
    print(msg)


def open_log(path):
    """Start the log file and tee the window's output into it."""
    global _log_file
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _log_file = open(path, "a", encoding="utf-8")
    sys.stdout = Tee(sys.stdout, _log_file)
    sys.stderr = Tee(sys.stderr, _log_file)
    log("=" * 70)
    log("New run %s. P2K Photo Rescue %s, Python %s, %s %s" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), VERSION, platform.python_version(), platform.platform(), platform.machine()))


def hexdump(label, data):
    global _hex_logged
    if _hex_logged >= HEX_LOG_LIMIT:
        return
    _hex_logged += 1
    data = bytes(data)
    log("%s (%d bytes): %s%s" % (label, len(data), data[:96].hex(" "),
                                 " ..." if len(data) > 96 else ""))


def pause(prompt="Press Enter to continue..."):
    log("(waiting for Enter: %s)" % prompt)
    try:
        input(prompt)
    except EOFError:
        raise KeyboardInterrupt   # no one at the keyboard: stop instead of looping


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class P2KError(Exception):
    """The phone refused one request (e.g. a protected file). Safe to go on."""


class ProtocolLost(P2KError):
    """The phone stopped answering or the conversation went out of step."""


class NeedsDriver(Exception):
    """A phone interface we need has no driver yet; Zadig must attach WinUSB.

    kind is "p2k" for the file interface, "modem" for the modem side (when
    Windows didn't make a COM port for it, as can happen with the V3c).
    """

    def __init__(self, name, usb_id, kind="p2k"):
        super().__init__(name)
        self.name = name
        self.usb_id = usb_id
        self.kind = kind
        self.wrong = []    # names of interfaces Zadig was (mistakenly) used on


class Unsupported(Exception):
    """The phone is in a state this tool can't handle; the log has details."""


# --------------------------------------------------------------------------
# Windows helpers
# --------------------------------------------------------------------------
def desktop_dir():
    """The real Desktop folder, even when OneDrive has moved it."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:
            return buf.value
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def app_dir():
    """Folder holding the .exe (or this script)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


PNP_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$d = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_22B8*' })
$out = foreach ($x in $d) {
  $bus = (Get-PnpDeviceProperty -InstanceId $x.InstanceId -KeyName 'DEVPKEY_Device_BusReportedDeviceDesc').Data
  [pscustomobject]@{ Id = $x.InstanceId; Status = [string]$x.Status; Class = $x.Class;
    Name = $x.FriendlyName; Service = $x.Service; Problem = $x.ConfigManagerErrorCode; BusDesc = $bus }
}
ConvertTo-Json -InputObject @($out) -Compress
"""


def pnp_devices():
    """Motorola USB devices Windows currently sees (works with or without drivers)."""
    if os.name != "nt":
        return []
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", PNP_SCRIPT],
            capture_output=True, text=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = r.stdout.strip()
        devs = json.loads(text) if text else []
        if isinstance(devs, dict):
            devs = [devs]
    except Exception as e:
        log("pnp query failed: %r" % e)
        return []
    for d in devs:
        log("PnP: %s | status=%s class=%s service=%s problem=%s name=%r bus=%r" % (
            d.get("Id"), d.get("Status"), d.get("Class"), d.get("Service"),
            d.get("Problem"), d.get("Name"), d.get("BusDesc")))
    return devs


def usb_id_from_instance(instance_id):
    """'USB\\VID_22B8&PID_4901&MI_08\\...' -> '22B8 4901 08' (as Zadig shows it)."""
    m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})(?:&MI_([0-9A-F]{2}))?",
                  instance_id or "", re.I)
    if not m:
        return "?"
    return " ".join(p.upper() for p in m.groups() if p)


# --------------------------------------------------------------------------
# Switching the phone from modem mode to P2K mode
# --------------------------------------------------------------------------
def modem_ports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    all_ports = list(list_ports.comports())
    log("COM ports on this PC: %s" % (", ".join(
        "%s (%s)" % (p.device, p.hwid) for p in all_ports) or "none"))
    ports = [p for p in all_ports if p.vid == VID]
    for p in ports:
        log("COM port: %s vid=%04x pid=%04x desc=%r hwid=%r" % (
            p.device, p.vid, p.pid or 0, p.description, p.hwid))
    return ports


def _at(ser, cmd, wait=1.5):
    ser.reset_input_buffer()
    ser.write((cmd + "\r").encode("ascii"))
    ser.flush()
    deadline = time.time() + wait
    reply = b""
    while time.time() < deadline:
        reply += ser.read(256)
        if b"OK" in reply or b"ERROR" in reply:
            break
    text = reply.decode("latin-1", errors="replace").strip()
    log("AT %-10s -> %r" % (cmd, text))
    return text


def switch_via_com(port):
    """Ask the phone (as a modem) to reconnect in P2K mode. Returns phone info."""
    import serial
    info = {}
    with serial.Serial(port, 115200, timeout=0.2, write_timeout=3) as ser:
        _at(ser, "ATE0")
        for cmd, key in (("AT+CGMI", "maker"), ("AT+CGMM", "model"), ("AT+CGMR", "firmware")):
            text = _at(ser, cmd)
            line = [l for l in text.replace("\r", "\n").split("\n")
                    if l.strip() and l.strip() not in ("OK", "ERROR")]
            m = re.search(r'MODEL=([^",\r\n]+)', text)   # e.g. ...,"GSM850","MODEL=V3"
            if m:
                info[key] = m.group(1).strip()
            elif line:
                info[key] = line[0].split(":", 1)[-1].strip().strip('"')
        log("Sending AT+MODE=8 on %s" % port)
        ser.write(b"AT+MODE=8\r")
        ser.flush()
        time.sleep(0.5)
    return info


def switch_via_usb(dev):
    """Same as switch_via_com, for a modem interface that has WinUSB instead of a COM port."""
    import usb.util
    cfg = dev.get_active_configuration()
    for intf in cfg:
        if intf.bInterfaceClass != 0x0A:   # CDC data interface
            continue
        out = usb.util.find_descriptor(
            intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
            == usb.util.ENDPOINT_OUT)
        if out is None:
            continue
        usb.util.claim_interface(dev, intf.bInterfaceNumber)
        log("Sending AT+MODE=8 by USB bulk to interface %d ep %02x" % (
            intf.bInterfaceNumber, out.bEndpointAddress))
        out.write(b"AT+MODE=8\r\n", 5000)
        usb.util.release_interface(dev, intf.bInterfaceNumber)
        return True
    return False


# --------------------------------------------------------------------------
# libusb side
# --------------------------------------------------------------------------
_backend = None


def backend():
    global _backend
    if _backend is None:
        import libusb_package
        _backend = libusb_package.get_libusb1_backend()
        if _backend is None:
            raise Unsupported("Could not load the bundled libusb library.")
    return _backend


def moto_usb_devices():
    import usb.core
    devs = list(usb.core.find(find_all=True, backend=backend()))
    log("libusb sees %d USB devices: %s" % (len(devs), " ".join(
        "%04x:%04x" % (d.idVendor, d.idProduct) for d in devs)))
    return [d for d in devs if d.idVendor == VID]


def describe_usb(dev):
    parts = ["%04x:%04x" % (dev.idVendor, dev.idProduct)]
    try:
        for cfg in dev:
            for intf in cfg:
                parts.append("if%d(class %02x/%02x, %d ep)" % (
                    intf.bInterfaceNumber, intf.bInterfaceClass,
                    intf.bInterfaceSubClass, intf.bNumEndpoints))
    except Exception as e:
        parts.append("descriptors unreadable: %r" % e)
    return " ".join(parts)


def find_tc_interface(dev):
    """Return the P2K 'Test Command' interface of dev, or None.

    Reading interface names needs the device to be openable, which on
    Windows means WinUSB is attached to at least one of its interfaces.
    """
    import usb.util
    try:
        cfg = dev.get_active_configuration()
    except Exception as e:
        log("  cannot open %04x:%04x: %r" % (dev.idVendor, dev.idProduct, e))
        return None
    fallback = None
    for intf in cfg:
        if intf.bInterfaceNumber == 8 and intf.bInterfaceClass == 0xFF:
            fallback = intf   # where P2K phones usually put it
        name = ""
        if intf.iInterface:
            try:
                name = usb.util.get_string(dev, intf.iInterface) or ""
            except Exception as e:
                log("  if%d name unreadable: %r" % (intf.bInterfaceNumber, e))
        log("  if%d name=%r" % (intf.bInterfaceNumber, name))
        if TC_NAME in name.lower():
            return intf
    if fallback is not None:
        log("  no interface named Test Command; trying vendor interface 8")
    return fallback


# --------------------------------------------------------------------------
# P2K protocol
# --------------------------------------------------------------------------
class Phone:
    """A phone in P2K mode, talking the FSAC file protocol over USB.

    Old P2K phones use USB control transfers on the Test Command interface;
    newer "P2K05" ones put bulk endpoints on it instead (experimental here).
    """

    def __init__(self, dev, ifnum, bulk_eps=None):
        self.dev = dev
        self.ifnum = ifnum
        self.bulk = bulk_eps          # (ep_in, ep_out) for P2K05, else None
        self.seq = 0

    @classmethod
    def open(cls, dev, intf):
        import usb.util
        bulk = None
        if intf.bNumEndpoints:
            ep_in = ep_out = None
            for ep in intf:
                if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                    ep_in = ep.bEndpointAddress
                else:
                    ep_out = ep.bEndpointAddress
            bulk = (ep_in, ep_out)
        usb.util.claim_interface(dev, intf.bInterfaceNumber)
        return cls(dev, intf.bInterfaceNumber, bulk)

    # --- low level -----------------------------------------------------
    def _next_seq(self):
        self.seq = (self.seq + 1) & 0xFFF
        return self.seq

    def _exchange_ctrl(self, packet):
        self.dev.ctrl_transfer(0x41, 0x02, 0, self.ifnum, packet, 3000)
        t = time.time()
        while True:
            r = bytes(self.dev.ctrl_transfer(0xC1, 0x00, 0, self.ifnum, 8, 3000))
            if len(r) > 2:
                break
            if time.time() - t > 5:
                raise ProtocolLost("Phone did not respond")
            time.sleep(0.001)
        cnt = int.from_bytes(r[0:2], "big")
        size = int.from_bytes(r[2:4], "big")
        buf = bytes(self.dev.ctrl_transfer(0xC1, 0x01, 1, self.ifnum, 2 * cnt + size + 4, 3000))
        hexdump("recv", buf)
        if len(buf) < 9:
            raise ProtocolLost("Short reply from phone (%d bytes)" % len(buf))
        pid = int.from_bytes(buf[6:8], "big") & 0xFFF
        if pid != self.seq:
            raise ProtocolLost("Reply to the wrong packet (%x != %x)" % (pid, self.seq))
        return buf

    def _exchange_bulk(self, packet):
        # P2K05 framing, as in p2k-core: pid, cmd, 6 zero bytes, argsize, payload
        ep_in, ep_out = self.bulk
        p05 = packet[0:4] + b"\0" * 6 + packet[4:6] + packet[8:]
        self.dev.write(ep_out, p05, 3000)
        reply = bytes(self.dev.read(ep_in, 0x1000, 3000))
        hexdump("recv05", reply)
        return b"\0\0" + reply   # shift so offsets match the old format

    def cmd(self, code, payload=b""):
        seq = self._next_seq()
        packet = (seq.to_bytes(2, "big") + code.to_bytes(2, "big")
                  + len(payload).to_bytes(2, "big") + b"\0\0" + payload)
        hexdump("send", packet)
        if self.bulk:
            return self._exchange_bulk(packet)
        return self._exchange_ctrl(packet)

    def fs(self, sub, args=b""):
        return self.cmd(0x4A, sub.to_bytes(4, "big") + args)

    @staticmethod
    def _ok(buf, what):
        # 0x60 = done, no data; 0x80 = data whose first byte is a status (0 = ok)
        if buf[8] == 0x60 or (buf[8] == 0x80 and len(buf) > 14 and buf[14] == 0):
            return
        code = buf[14] if buf[8] == 0x80 and len(buf) > 14 else buf[8]
        raise P2KError("%s: phone error 0x%02x" % (what, code))

    # --- file system ---------------------------------------------------
    def volumes(self):
        """Volume names, e.g. ['/a', '/c'] (UTF-16BE, separated by U+FFFE)."""
        text = self.fs(0x0A)[14:].decode("utf-16-be", errors="ignore").split("\x00", 1)[0]
        return [v.strip() for v in text.split("￾") if v.strip()]

    def list_volume(self, vol):
        """[(path, size, attr)] for every file on a volume like '/c'."""
        pat = (vol.rstrip("/") + "/").encode("utf-16-be") + b"\xff\xfe" + "*".encode("utf-16-be")
        buf = self.fs(0x07, pat + b"\0" * (0xFC - len(pat)))
        if buf[8] != 0x80:
            return []   # no such volume
        total = int.from_bytes(buf[14:16], "big")
        files = []
        while len(files) < total:
            buf = self.fs(0x08)
            if buf[8] == 0x80 and len(buf) > 14 and buf[14] != 0:
                raise P2KError("file list: phone error 0x%02x" % buf[14])
            n = buf[0x0F] | (buf[0x10] << 8)
            if n == 0:
                break
            body = buf[0x12:]
            if len(body) % n:
                raise ProtocolLost("Unexpected file list format: %d bytes / %d" % (len(body), n))
            rec = len(body) // n
            fn = rec - 8
            for i in range(n):
                r = body[i * rec:(i + 1) * rec]
                name = r[:fn].split(b"\x00", 1)[0].decode("latin-1")
                files.append((name, int.from_bytes(r[fn + 4:fn + 8], "big"), r[fn + 1]))
        log("Volume %s: phone says %d files, got %d" % (vol, total, len(files)))
        return files

    def read_file(self, path, size, attr, on_progress=None):
        self._ok(self.fs(0x00, attr.to_bytes(4, "big") + path.encode("latin-1")), "open " + path)
        out = bytearray()
        try:
            while len(out) < size:
                want = min(CHUNK, size - len(out))
                buf = self.fs(0x01, want.to_bytes(4, "big"))
                if buf[8] != 0x80:
                    raise P2KError("read %s: phone error 0x%02x" % (path, buf[8]))
                n = int.from_bytes(buf[10:12], "big")
                if n != want:
                    raise ProtocolLost("read %s: got %d bytes instead of %d" % (path, n, want))
                out += buf[0x0E:0x0E + want]
                if on_progress:
                    on_progress(len(out), size)
        except Exception:
            try:
                self.fs(0x04)
            except Exception:
                pass
            raise
        self._ok(self.fs(0x04), "close " + path)
        return bytes(out)

    def release(self):
        try:
            import usb.util
            usb.util.release_interface(self.dev, self.ifnum)
            usb.util.dispose_resources(self.dev)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Finding the phone
# --------------------------------------------------------------------------
def try_open_phone():
    """Return an open Phone if one is ready in P2K mode with WinUSB, else None.

    Raises NeedsDriver if the file interface is there but can't be claimed.
    On Windows, libusb can open a composite device (and read its interface
    names) through ANY interface with a WinUSB/HID driver; claiming an
    interface without one fails with "Operation not supported". So finding
    the interface proves nothing until the claim succeeds.
    """
    for dev in moto_usb_devices():
        log("USB: " + describe_usb(dev))
        intf = find_tc_interface(dev)
        if intf is None:
            continue
        n = intf.bInterfaceNumber
        try:
            phone = Phone.open(dev, intf)
        except Exception as e:
            log("claiming interface %d failed: %r" % (n, e))
            try:
                import usb.util
                usb.util.dispose_resources(dev)
            except Exception:
                pass
            usb_id = "%04X %04X %02X" % (dev.idVendor, dev.idProduct, n)
            pnp = pnp_devices()
            name = next((d.get("BusDesc") or d.get("Name") for d in pnp
                         if usb_id_from_instance(d.get("Id")) == usb_id), None)
            err = NeedsDriver(name or "Motorola Test Command (Interface %d)" % n, usb_id)
            # Interfaces of this same phone that Zadig was used on instead
            prefix = "%04X %04X " % (dev.idVendor, dev.idProduct)
            err.wrong = [d.get("BusDesc") or d.get("Name") or d.get("Id") for d in pnp
                         if usb_id_from_instance(d.get("Id")).startswith(prefix)
                         and usb_id_from_instance(d.get("Id")) != usb_id
                         and (d.get("Service") or "").lower() in USB_LIB_DRIVERS]
            raise err
        say("Found the phone's file interface (USB %04X:%04X, interface %d)."
            % (dev.idVendor, dev.idProduct, n))
        if intf.bNumEndpoints:
            say("This is a newer 'P2K05' phone. Support for those is experimental.")
        return phone
    return None


USB_LIB_DRIVERS = {"winusb", "libusbk", "libusb0"}   # what Zadig can install


def p2k_interfaces_without_driver(pnp):
    return [d for d in pnp
            if TC_NAME in ((d.get("BusDesc") or "") + " " + (d.get("Name") or "")).lower()]


def connect(state):
    """Get the phone into P2K mode and open it. Raises NeedsDriver/Unsupported.

    state is a dict kept across retries (e.g. phone model, whether we switched).
    """
    phone = try_open_phone()
    if phone:
        return phone

    pnp = pnp_devices()
    tc = p2k_interfaces_without_driver(pnp)
    if tc:
        d = tc[0]
        raise NeedsDriver(d.get("BusDesc") or d.get("Name") or "Motorola Test Command",
                          usb_id_from_instance(d.get("Id")))

    ports = modem_ports()
    if ports:
        port = ports[0].device
        say("Phone found as a modem on %s. Switching it to file-transfer mode..." % port)
        try:
            info = switch_via_com(port)
        except Exception as e:
            log("COM switch failed: %r" % e)
            raise Unsupported("Could not talk to the phone on %s (%s). Close any other "
                              "program that might be using it and try again." % (port, e))
        if info:
            state["info"] = info
            say("Phone reports: " + ", ".join("%s %s" % (k, v) for k, v in info.items()))
        return wait_for_p2k()

    # No COM port. Maybe the modem side has WinUSB on it, maybe something else.
    for dev in moto_usb_devices():
        log("USB (no COM port): " + describe_usb(dev))
        try:
            if switch_via_usb(dev):
                say("Switched the phone to file-transfer mode over USB.")
                return wait_for_p2k()
        except Exception as e:
            log("USB switch attempt failed: %r" % e)

    if not pnp:
        return None   # nothing plugged in

    storage = [d for d in pnp if (d.get("Service") or "").lower() == "usbstor"
               or (d.get("Class") or "") in ("DiskDrive", "WPD")]
    if storage:
        raise Unsupported("The phone has connected as a memory stick, not as a modem. "
                          "This tool can't switch it from that mode yet.")
    modem = pick_driverless_modem(pnp)
    if modem:
        raise NeedsDriver(modem.get("BusDesc") or modem.get("Name") or "Motorola USB Modem",
                          usb_id_from_instance(modem.get("Id")), kind="modem")
    raise Unsupported("Windows can see a Motorola device, but not in a mode this tool "
                      "recognises (no modem COM port, no file interface).")


def pick_driverless_modem(pnp):
    """The phone's modem side, if Windows left it without a driver (no COM port).

    The V3c's modem (USB 22B8:2A22) is a single, non-composite device, so prefer
    a driverless device without an interface number, then interface 00.
    """
    def no_driver(d):
        return str(d.get("Problem")) == "28" or not d.get("Service")
    cands = [d for d in pnp if no_driver(d)]
    for d in cands:
        if "&MI_" not in (d.get("Id") or "").upper():
            return d
    for d in cands:
        if "&MI_00" in (d.get("Id") or "").upper():
            return d
    return cands[0] if cands else None


def wait_for_p2k(seconds=20):
    say("Waiting for the phone to reconnect (this takes a few seconds)...")
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(1.5)
        phone = try_open_phone()
        if phone:
            return phone
        tc = p2k_interfaces_without_driver(pnp_devices())
        if tc:
            d = tc[0]
            raise NeedsDriver(d.get("BusDesc") or d.get("Name") or "Motorola Test Command",
                              usb_id_from_instance(d.get("Id")))
    raise Unsupported("The phone didn't come back in file-transfer mode after the switch.")


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(1, 10)),
             *("LPT%d" % i for i in range(1, 10))}


def safe_part(name):
    name = _BAD_CHARS.sub("_", name).rstrip(" .") or "_"
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name


def local_path(root, phone_path):
    parts = [safe_part(p) for p in phone_path.split("/") if p]
    return os.path.join(root, *parts)


def clear_progress():
    """Wipe the live progress line (screen only; the log never had it)."""
    sys.stdout.write("\r" + " " * 110 + "\r")
    sys.stdout.flush()


def human(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024


MEDIA_FOLDER_HINTS = ("picture", "photo", "camera", "dcim", "video", "shared", "mobile")


def is_user_media(phone_path):
    """Picture/video the owner is likely to care about.

    GSM RAZRs keep user files on /c (system files on /a). CDMA ones like the
    V3c may keep everything on /a (e.g. /a/motorola/shared/picture), so on /a
    only folders that look like user media count.
    """
    p = phone_path.lower()
    if os.path.splitext(p)[1] not in PICTURE_EXT | VIDEO_EXT:
        return False
    if not p.strip("/").startswith("a/"):
        return True
    folder = p.rsplit("/", 1)[0]
    return any(h in folder for h in MEDIA_FOLDER_HINTS)


def volume_order(vols):
    """User volumes first (/c, /b...), the system volume /a last."""
    return sorted(vols, key=lambda v: (v.strip("/").lower() == "a", v))


class Backup:
    def __init__(self, out_dir, include_system=True):
        self.out = out_dir
        self.files_dir = os.path.join(out_dir, "All phone files")
        self.include_system = include_system
        self.files = None            # [(path, size, attr)]
        self.done = set()            # phone paths finished (copied or skipped)
        self.failed = {}             # phone path -> reason
        self.lost_count = {}         # phone path -> times the phone dropped on it

    def list_files(self, phone):
        vols = phone.volumes() or ["/a", "/b", "/c"]
        say("Phone storage areas: %s" % ", ".join(vols))
        if not self.include_system:
            vols = [v for v in vols if v.strip("/").lower() != "a"]
        files = []
        for vol in volume_order(vols):
            say("Reading the list of files in %s ..." % vol)
            files += phone.list_volume(vol)
        self.files = files
        with open(os.path.join(self.out, "file-list.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["phone path", "size (bytes)", "attributes"])
            for name, size, attr in files:
                w.writerow([name, size, "0x%02x" % attr])
        say("Found %d files (%s)." % (len(files), human(sum(s for _, s, _ in files))))

    def run(self, phone):
        """Copy every file not yet done. ProtocolLost/USB errors propagate."""
        if self.files is None:
            self.list_files(phone)
        todo = [f for f in self.files if f[0] not in self.done]
        total = sum(s for _, s, _ in todo)
        copied = 0
        for i, (name, size, attr) in enumerate(todo, 1):
            dest = local_path(self.files_dir, name)
            if os.path.isfile(dest) and os.path.getsize(dest) == size:
                log("skip (already copied) %s" % name)
                self.done.add(name)
                copied += size
                continue
            label = "[%d/%d] %s (%s)" % (i, len(todo), name, human(size))

            def progress(n, sz, _label=label, _base=copied):
                pct = int(100 * (_base + n) / total) if total else 100
                sys.stdout.write("\r  %3d%%  %s  %d%%   " % (pct, _label, 100 * n // max(sz, 1)))
                sys.stdout.flush()

            log("get " + label)
            try:
                data = phone.read_file(name, size, attr, progress) if size else b""
            except Exception as e:
                clear_progress()
                if isinstance(e, P2KError) and not isinstance(e, ProtocolLost):
                    say("  skipped %s: %s" % (name, e))   # e.g. a protected file
                    self.failed[name] = str(e)
                    self.done.add(name)
                    continue
                # The connection dropped (protocol or USB error). Give each file two chances.
                self.lost_count[name] = self.lost_count.get(name, 0) + 1
                if self.lost_count[name] >= 2:
                    self.failed[name] = "phone stopped responding on this file twice"
                    self.done.add(name)
                raise
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest + ".part", "wb") as f:
                f.write(data)
            os.replace(dest + ".part", dest)
            self.done.add(name)
            copied += size
            clear_progress()
            say("  copied " + label)

    def collect_media(self):
        """Copy pictures and videos from user storage into one flat folder."""
        media_dir = os.path.join(self.out, "Photos and videos")
        count = 0
        for name, size, attr in self.files or []:
            if name in self.failed or not is_user_media(name):
                continue
            src = local_path(self.files_dir, name)
            if not os.path.isfile(src):
                continue
            os.makedirs(media_dir, exist_ok=True)
            base = safe_part(os.path.basename(name))
            dest = os.path.join(media_dir, base)
            stem, e = os.path.splitext(base)
            k = 1
            while os.path.exists(dest) and os.path.getsize(dest) != os.path.getsize(src):
                dest = os.path.join(media_dir, "%s_%d%s" % (stem, k, e))
                k += 1
            if not os.path.exists(dest):
                shutil.copy2(src, dest)
            count += 1
        return media_dir, count


# --------------------------------------------------------------------------
# The guided run
# --------------------------------------------------------------------------
def find_zadig():
    for folder in (app_dir(), os.getcwd()):
        try:
            for f in sorted(os.listdir(folder)):
                if f.lower().startswith("zadig") and f.lower().endswith(".exe"):
                    return os.path.join(folder, f)
        except OSError:
            pass
    return None


def driver_step(err):
    say()
    say("=" * 64)
    say(" ONE-TIME DRIVER STEP")
    say("=" * 64)
    if err.kind == "modem":
        say("Windows can see the phone, but didn't give it a driver, so this")
        say("tool can't send it the 'switch to file-transfer mode' command.")
        say("A free tool called Zadig attaches one. You'll probably be asked")
        say("to do this one more time afterwards, for the file-transfer side.")
    else:
        say("Windows can see the phone's file-transfer connection, but has no")
        say("driver for it. A free tool called Zadig attaches one.")
    say("Each Zadig step is only needed once on this computer.")
    say()
    zadig = find_zadig()
    if zadig:
        say(" 1. Press Enter and Zadig will open. Click 'Yes' if Windows asks")
        say("    for permission.")
    else:
        say(" 1. Download Zadig from https://zadig.akeo.ie and open it.")
    say(" 2. In Zadig, click the 'Options' menu and tick 'List All Devices'.")
    if err.wrong:
        say(" NOTE: last time the driver went on '%s', which is the wrong" % err.wrong[0])
        say(" entry. That's harmless, but this time pick the one below.")
        say()
    say(" 3. In the drop-down list, choose:")
    say("        %s" % err.name)
    say("    The 'USB ID' boxes below it must then read exactly:  %s" % err.usb_id)
    if not err.wrong:
        say("    (If you've done this step before, the wrong entry was picked.")
        say("    Look through the list until the USB ID matches.)")
    say(" 4. The box to the right of the green arrow should say 'WinUSB'.")
    say(" 5. Click 'Install Driver' (or 'Replace Driver') and wait until it")
    say("    says it's done. This can take a minute or two.")
    say(" 6. Close Zadig and come back to this window.")
    say()
    say(" Don't unplug the phone during this step.")
    say()
    if zadig:
        pause("Press Enter to open Zadig...")
        try:
            os.startfile(zadig)
        except OSError as e:
            say("Couldn't open Zadig (%s). Open it yourself: %s" % (e, zadig))
    pause("When Zadig has finished installing the driver, press Enter here...")
    log("Device state after the Zadig step:")
    pnp_devices()


def wizard(args):
    out_dir = args.out or os.path.join(
        desktop_dir(), "Motorola phone backup")
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, "p2k-rescue-log.txt")
    open_log(log_path)

    say("P2K Photo Rescue %s" % VERSION)
    say("Copies everything off an old Motorola phone. It only reads from the")
    say("phone and never changes or deletes anything on it.")
    say()
    say("Files will be saved in: %s" % out_dir)
    say()

    if os.name == "nt":
        pnp_devices()   # record the starting state in the log
    state = {}
    backup = Backup(out_dir, include_system=not args.no_system)
    phone = None
    drops = 0
    done_at_last_drop = -1
    while True:
        try:
            if phone is None:
                phone = connect(state)
                if phone is None:
                    say("No Motorola phone found.")
                    say("  - Is the phone switched on, with some battery charge?")
                    say("  - Is it plugged in with a DATA cable? Some cables only charge.")
                    say("  - Try a different USB port, directly on the computer.")
                    pause("Plug it in, wait 10 seconds, then press Enter to look again...")
                    continue
            if args.list_only:
                backup.list_files(phone)
                break
            backup.run(phone)
            break
        except NeedsDriver as e:
            log("NeedsDriver: %s %s" % (e.name, e.usb_id))
            driver_step(e)
        except Unsupported as e:
            say()
            say("Problem: %s" % e)
            say("Unplug the phone, wait 5 seconds and plug it back in, then try again.")
            say("If this keeps happening, include this log file when you ask for help:")
            say("   %s" % log_path)
            pause("Press Enter to try again (or close this window to stop)...")
        except Exception as e:
            log("connection lost: %r\n%s" % (e, traceback.format_exc()))
            if phone:
                phone.release()
            phone = None
            drops += 1
            no_progress = len(backup.done) == done_at_last_drop
            done_at_last_drop = len(backup.done)
            if drops > 8 or (drops > 1 and no_progress):
                say()
                say("The same problem happened again without any files being copied,")
                say("so replugging isn't going to fix it. Please include this log")
                say("file when you ask for help or report the problem:")
                say("   %s" % log_path)
                break
            say()
            say("The phone stopped responding (%s)." % e)
            say("Unplug the phone, wait 5 seconds, plug it back in, then press Enter.")
            say("Files already copied are kept; it will carry on where it left off.")
            pause()

    if phone:
        phone.release()

    if backup.files is not None and not args.list_only:
        media_dir, n_media = backup.collect_media()
        say()
        say("=" * 64)
        ok = len(backup.done) - len(backup.failed)
        say(" Finished: %d of %d files copied." % (ok, len(backup.files)))
        if n_media:
            say(" %d photos/videos are also gathered in one folder:" % n_media)
            say("    %s" % media_dir)
        if backup.failed:
            say(" %d files could not be copied (listed in the log)." % len(backup.failed))
            for name, why in backup.failed.items():
                log("FAILED %s: %s" % (name, why))
        say(" Everything is in: %s" % out_dir)
        say("=" * 64)
        try:
            os.startfile(out_dir)
        except Exception:
            pass
    say("Log saved to %s" % log_path)
    pause("Press Enter to close this window...")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Copy all files off a Motorola P2K phone.")
    ap.add_argument("--out", help="folder to save into (default: Desktop\\Motorola phone backup)")
    ap.add_argument("--no-system", action="store_true",
                    help="skip the phone's system storage (/a)")
    ap.add_argument("--list-only", action="store_true",
                    help="only list the phone's files (saved as file-list.csv)")
    args = ap.parse_args(argv)
    try:
        wizard(args)
    except KeyboardInterrupt:
        say("\nStopped.")
    except Exception:
        print(traceback.format_exc())
        say("Something went wrong. Please include the log file (p2k-rescue-log.txt "
            "in the backup folder) when you ask for help or report the problem.")
        pause("Press Enter to close this window...")


if __name__ == "__main__":
    main()
