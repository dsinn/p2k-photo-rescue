# P2K Photo Rescue

> **Note:** This project was vibe-coded by Claude Opus 5.5, Anthropic's AI
> model. It has worked on a real phone, but review the code before relying on
> it.

Copy photos and every other file off an old Motorola P2K phone (RAZR V3 and
relatives) onto Windows 10/11 over USB, with no Motorola drivers. It only
reads from the phone; it never writes or deletes anything.

Tested on a GSM RAZR V3 (firmware R374) with Windows 10. Other P2K phones use
the same protocol and are likely to work, but haven't been tried.

## Using it

Needs Windows 10/11, Python 3.10 or newer, and a mini-USB DATA cable (some
cables only charge).

```powershell
python -m pip install pyusb libusb-package pyserial
python p2k_rescue.py [--out DIR] [--no-system] [--list-only]
```

Charge and switch on the phone, and plug it in first. The program switches it
into file-transfer mode. The first time, it walks you through attaching
Windows' WinUSB driver with [Zadig](https://zadig.akeo.ie); put `zadig*.exe`
next to `p2k_rescue.py` and it opens Zadig for you.

Everything goes to "Motorola phone backup" on your Desktop, or to `--out`:

- `Photos and videos`: the pictures and videos, gathered in one place
- `All phone files`: a full copy of the phone's file system
- `file-list.csv`: every file on the phone
- `p2k-rescue-log.txt`: a copy of everything shown on screen, plus
  technical detail. Attach it to bug reports.

Running it again is safe; it skips files it has already copied.

## How it works

Motorola's P2K drivers are 32-bit only and can't load on 64-bit Windows. This
tool speaks the P2K file protocol itself through libusb instead.

1. Plugged in normally, the phone appears as a USB modem (`22B8:4902` on the
   V3), and Windows' built-in `usbser` driver gives it a COM port. The tool
   sends `AT+MODE=8` to that port.
2. The phone reconnects as a composite device (`22B8:4901`). One interface is
   named **Motorola Test Command** (interface 8 on the V3), and that's where
   P2K file access happens. The tool finds it by name. If it can't claim the
   interface, it asks the user to attach WinUSB to it with Zadig and gives the
   exact USB ID to pick.
3. Files are listed and read with the P2K FSAC commands, sent as USB control
   transfers (request `0x41/0x02`, status poll `0xC1/0x00`, reply
   `0xC1/0x01`), 1 KB at a time.

On Windows, libusb can open a composite device, and even read its interface
names, through any interface that has a WinUSB or HID driver. Claiming an
interface without one fails with "Operation not supported". So the tool
treats the interface as ready only once the claim succeeds.

Newer "P2K05" phones use bulk endpoints instead. That path is implemented
from p2k-core's description, but is untested.

## Credits

The P2K protocol details come from these projects:

- [moto-p2k](https://github.com/gthrm/moto-p2k): Python P2K file transfer for macOS
- [moto4lin / p2kmoto](https://sourceforge.net/projects/moto4lin/) by Dmitry Nezhevenko
- [p2kc / p2k-core](https://github.com/pulkomandy/p2kc)

[Zadig](https://zadig.akeo.ie) by Akeo Consulting attaches the WinUSB driver.

## License

GPL-2.0-or-later, the same license as the projects the protocol comes from.
See [LICENSE](LICENSE).
