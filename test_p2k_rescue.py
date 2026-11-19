"""Tests for p2k_rescue against a simulated P2K phone (no hardware needed).

The fake speaks the control-transfer P2K protocol the way moto-p2k and
p2k-core expect a RAZR to: request on 0x41/0x02, status poll on 0xC1/0x00,
reply fetch on 0xC1/0x01.
"""
import csv
import os
import tempfile
import unittest

import p2k_rescue as pr

FN = 0x104          # file-name field width in a list record
PER_BATCH = 3       # records per 0x08 fetch


class Dropped(Exception):
    """Simulated USB failure (cable wiggle, phone hiccup)."""


class FakePhone:
    def __init__(self, files, volumes=("/a", "/c"), protected=(), drop_on_read=None):
        self.files = dict(files)             # path -> bytes
        self.volumes = list(volumes)
        self.protected = set(protected)
        self.drop_on_read = drop_on_read     # (path, read_index) to fail once
        self.reply = None
        self.listing = []
        self.open_path = None
        self.pos = 0
        self.reads = {}                      # path -> number of 0x01 reads served

    # pyusb-like entry point -------------------------------------------
    def ctrl_transfer(self, req_type, req, value, index, data_or_len, timeout):
        if req_type == 0x41 and req == 0x02:
            self._handle(bytes(data_or_len))
            return len(data_or_len)
        if req_type == 0xC1 and req == 0x00:
            if self.reply is None:
                return bytes(2)
            size = len(self.reply) - 6
            return bytes([0, 1]) + size.to_bytes(2, "big") + bytes(4)
        if req_type == 0xC1 and req == 0x01:
            r, self.reply = self.reply, None
            assert len(r) == data_or_len, (len(r), data_or_len)
            return r
        raise AssertionError("unexpected control transfer %x/%x" % (req_type, req))

    # protocol ------------------------------------------------------------
    def _answer(self, seq, rtype, data=b""):
        size = 8 + len(data)
        self.reply = (bytes([0, 1, 0, 0]) + size.to_bytes(2, "big")
                      + (0x8000 | seq).to_bytes(2, "big") + bytes([rtype, 0])
                      + len(data).to_bytes(2, "big") + bytes(2) + data)

    def _handle(self, pkt):
        seq = int.from_bytes(pkt[0:2], "big") & 0xFFF
        code = int.from_bytes(pkt[2:4], "big")
        assert code == 0x4A, code
        assert int.from_bytes(pkt[4:6], "big") == len(pkt) - 8
        sub = int.from_bytes(pkt[8:12], "big")
        args = pkt[12:]
        handler = getattr(self, "_fs_%02x" % sub)
        handler(seq, args)

    def _fs_0a(self, seq, args):        # volume names
        text = "￾".join(self.volumes) + "\x00"
        self._answer(seq, 0x80, text.encode("utf-16-be"))

    def _fs_07(self, seq, args):        # search a volume
        assert len(args) == 0xFC
        vol = args.split(b"\xff\xfe")[0].decode("utf-16-be").rstrip("/")
        if vol not in self.volumes:
            self._answer(seq, 0x60)
            return
        self.listing = sorted(p for p in self.files if p.startswith(vol + "/"))
        self._answer(seq, 0x80, len(self.listing).to_bytes(2, "big"))

    def _fs_08(self, seq, args):        # next batch of list records
        batch, self.listing = self.listing[:PER_BATCH], self.listing[PER_BATCH:]
        recs = b""
        for p in batch:
            attr = 0x04 if p in self.protected else 0x00
            recs += (p.encode("latin-1").ljust(FN, b"\0") + bytes([0, attr, 0, 7])
                     + len(self.files[p]).to_bytes(4, "big"))
        n = len(batch)
        self._answer(seq, 0x80, bytes([0, n & 0xFF, n >> 8, 0]) + recs)

    def _fs_00(self, seq, args):        # open
        path = args[4:].decode("latin-1")
        if path in self.protected or path not in self.files:
            self._answer(seq, 0x80, bytes([0x05]))
            return
        self.open_path, self.pos = path, 0
        self._answer(seq, 0x60)

    def _fs_01(self, seq, args):        # read
        want = int.from_bytes(args[0:4], "big")
        assert 0 < want <= pr.CHUNK
        p = self.open_path
        i = self.reads.get(p, 0)
        if self.drop_on_read == (p, i):
            self.drop_on_read = None
            raise Dropped("simulated USB failure")
        self.reads[p] = i + 1
        data = self.files[p][self.pos:self.pos + want]
        self.pos += len(data)
        self._answer(seq, 0x80, data)

    def _fs_04(self, seq, args):        # close
        self.open_path = None
        self._answer(seq, 0x60)


def blob(n, seed=1):
    return bytes((i * 31 + seed) & 0xFF for i in range(n))


FILES = {
    "/a/motorola/shared/picture/IMG_0001.jpg": blob(2500, 1),
    "/a/motorola/shared/picture/IMG_0002.jpg": blob(1024, 2),
    "/a/system/anim/poweron.gif": blob(300, 3),
    "/a/system/config.dat": blob(10, 4),
    "/a/empty.txt": b"",
    "/c/mobile/picture/Picture 003.jpg": blob(5000, 5),
    "/c/mobile/video/clip.3gp": blob(2049, 6),
    "/c/mobile/audio/ring.mid": blob(77, 7),
}


class ProtocolTests(unittest.TestCase):
    def test_volumes(self):
        ph = pr.Phone(FakePhone(FILES), 8)
        self.assertEqual(ph.volumes(), ["/a", "/c"])

    def test_list_volume_across_batches(self):
        ph = pr.Phone(FakePhone(FILES), 8)
        got = ph.list_volume("/a")
        self.assertEqual(sorted(n for n, _, _ in got),
                         sorted(p for p in FILES if p.startswith("/a/")))
        sizes = {n: s for n, s, _ in got}
        self.assertEqual(sizes["/a/motorola/shared/picture/IMG_0001.jpg"], 2500)

    def test_missing_volume_is_empty(self):
        ph = pr.Phone(FakePhone(FILES), 8)
        self.assertEqual(ph.list_volume("/b"), [])

    def test_read_multi_chunk(self):
        ph = pr.Phone(FakePhone(FILES), 8)
        p = "/c/mobile/picture/Picture 003.jpg"
        self.assertEqual(ph.read_file(p, 5000, 0), FILES[p])

    def test_read_protected_raises_p2kerror_not_lost(self):
        ph = pr.Phone(FakePhone(FILES, protected={"/a/system/config.dat"}), 8)
        with self.assertRaises(pr.P2KError) as cm:
            ph.read_file("/a/system/config.dat", 10, 4)
        self.assertNotIsInstance(cm.exception, pr.ProtocolLost)

    def test_sequence_wraps_at_12_bits(self):
        ph = pr.Phone(FakePhone(FILES), 8)
        ph.seq = 0xFFE
        for _ in range(4):
            ph.volumes()
        self.assertEqual(ph.seq, 2)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def mirror(self, phone_path):
        return pr.local_path(os.path.join(self.out, "All phone files"), phone_path)

    def test_full_backup(self):
        b = pr.Backup(self.out)
        b.run(pr.Phone(FakePhone(FILES), 8))
        for p, data in FILES.items():
            with open(self.mirror(p), "rb") as f:
                self.assertEqual(f.read(), data, p)
        with open(os.path.join(self.out, "file-list.csv"), encoding="utf-8") as f:
            rows = list(csv.reader(f))[1:]
        self.assertEqual(len(rows), len(FILES))
        # user volume /c is listed before system volume /a
        self.assertTrue(rows[0][0].startswith("/c/"))

        media_dir, n = b.collect_media()
        got = sorted(os.listdir(media_dir))
        self.assertEqual(got, ["IMG_0001.jpg", "IMG_0002.jpg", "Picture 003.jpg", "clip.3gp"])
        self.assertEqual(n, 4)

    def test_no_system(self):
        b = pr.Backup(self.out, include_system=False)
        b.run(pr.Phone(FakePhone(FILES), 8))
        self.assertTrue(all(n.startswith("/c/") for n, _, _ in b.files))

    def test_protected_file_skipped_and_reported(self):
        b = pr.Backup(self.out)
        b.run(pr.Phone(FakePhone(FILES, protected={"/a/system/config.dat"}), 8))
        self.assertIn("/a/system/config.dat", b.failed)
        self.assertEqual(len(b.failed), 1)
        self.assertTrue(os.path.isfile(self.mirror("/c/mobile/video/clip.3gp")))

    def test_resume_after_drop(self):
        target = "/c/mobile/video/clip.3gp"
        fake = FakePhone(FILES, drop_on_read=(target, 1))
        b = pr.Backup(self.out)
        with self.assertRaises(Dropped):
            b.run(pr.Phone(fake, 8))
        self.assertFalse(os.path.exists(self.mirror(target)))
        self.assertFalse(os.path.exists(self.mirror(target) + ".part"))
        finished_before = set(b.done)
        reads_before = dict(fake.reads)

        b.run(pr.Phone(fake, 8))              # "replugged": fresh session
        for p, data in FILES.items():
            with open(self.mirror(p), "rb") as f:
                self.assertEqual(f.read(), data, p)
        for p in finished_before:              # nothing finished is re-read
            self.assertEqual(fake.reads.get(p, 0), reads_before.get(p, 0), p)
        self.assertEqual(b.failed, {})

    def test_file_that_keeps_dropping_is_given_up(self):
        target = "/c/mobile/video/clip.3gp"
        fake = FakePhone(FILES)
        b = pr.Backup(self.out)
        for _ in range(2):
            fake.drop_on_read = (target, fake.reads.get(target, 0))
            with self.assertRaises(Dropped):
                b.run(pr.Phone(fake, 8))
        b.run(pr.Phone(fake, 8))
        self.assertIn(target, b.failed)
        self.assertEqual(len(b.done), len(FILES))

    def test_existing_complete_files_are_skipped(self):
        pr.Backup(self.out).run(pr.Phone(FakePhone(FILES), 8))
        fake = FakePhone(FILES)
        pr.Backup(self.out).run(pr.Phone(fake, 8))
        self.assertEqual(fake.reads, {})


class TeeTests(unittest.TestCase):
    def test_window_output_lands_in_log_but_progress_does_not(self):
        import io
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "log.txt")
            saved = sys.stdout, sys.stderr, pr._log_file
            sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
            screen = sys.stdout
            try:
                pr.open_log(path)
                pr.say("Found the phone.")
                sys.stdout.write("\r  42%  progress")
                pr.clear_progress()
                pr.say("  copied x.jpg")
                pr.log("tech detail")
                print("boom", file=sys.stderr)
            finally:
                pr._log_file.close()
                sys.stdout, sys.stderr, pr._log_file = saved
            with open(path, encoding="utf-8") as f:
                text = f.read()
        self.assertIn("Found the phone.\n", text)
        self.assertIn("  copied x.jpg\n", text)
        self.assertIn("tech detail", text)
        self.assertIn("boom", text)
        self.assertNotIn("42%", text)
        self.assertIn("42%", screen.getvalue())


class OpenPhoneTests(unittest.TestCase):
    """The field bug: interface found by name, but claiming it fails because
    WinUSB isn't on it ("Operation not supported"). Must ask for Zadig, not loop."""

    def setUp(self):
        self.saved = (pr.moto_usb_devices, pr.find_tc_interface, pr.Phone.open, pr.pnp_devices)

    def tearDown(self):
        (pr.moto_usb_devices, pr.find_tc_interface, open_, pr.pnp_devices) = self.saved
        pr.Phone.open = open_

    def fake_env(self, claim_error, pnp=()):
        class Dev:
            idVendor, idProduct = 0x22B8, 0x4901

            def __iter__(self):
                return iter(())

        class Intf:
            bInterfaceNumber, bNumEndpoints = 8, 0

        def fail_open(dev, intf):
            raise claim_error

        pr.moto_usb_devices = lambda: [Dev()]
        pr.find_tc_interface = lambda dev: Intf()
        pr.Phone.open = staticmethod(fail_open)
        pr.pnp_devices = lambda: list(pnp)

    def test_claim_failure_asks_for_driver_with_exact_id(self):
        import usb.core
        # PnP state seen on a real RAZR V3 (firmware R374) after Zadig was used on
        # MI_06 by mistake. Instance-ID suffixes are made up.
        pnp = [
            {"Id": r"USB\VID_22B8&PID_4901&MI_06\9&1111111&0&0006", "Service": "WinUSB",
             "BusDesc": "Motorola MCU Data Logger"},
            {"Id": r"USB\VID_22B8&PID_4901&MI_08\9&1111111&0&0008", "Service": None,
             "BusDesc": "Motorola Test Command"},
            {"Id": r"USB\VID_22B8&PID_4901\8&2222222&0&3", "Service": "usbccgp",
             "BusDesc": "Motorola Phone (V3)"},
            {"Id": r"USB\VID_22B8&PID_4901&MI_05\9&1111111&0&0005", "Service": None,
             "BusDesc": "Motorola Accessory"},
        ]
        self.fake_env(NotImplementedError("Operation not supported or unimplemented on this platform"),
                      pnp=pnp)
        with self.assertRaises(pr.NeedsDriver) as cm:
            pr.try_open_phone()
        self.assertEqual(cm.exception.usb_id, "22B8 4901 08")
        self.assertEqual(cm.exception.name, "Motorola Test Command")
        self.assertEqual(cm.exception.kind, "p2k")
        self.assertEqual(cm.exception.wrong, ["Motorola MCU Data Logger"])

    def test_claim_failure_without_pnp_name_still_gives_id(self):
        import usb.core
        self.fake_env(usb.core.USBError("Operation not supported"))
        with self.assertRaises(pr.NeedsDriver) as cm:
            pr.try_open_phone()
        self.assertEqual(cm.exception.usb_id, "22B8 4901 08")
        self.assertIn("Interface 8", cm.exception.name)
        self.assertEqual(cm.exception.wrong, [])


class HelperTests(unittest.TestCase):
    def test_safe_part(self):
        self.assertEqual(pr.safe_part('a:b?c*.jpg'), "a_b_c_.jpg")
        self.assertEqual(pr.safe_part("CON.txt"), "_CON.txt")
        self.assertEqual(pr.safe_part("trailing. "), "trailing")
        self.assertEqual(pr.safe_part(""), "_")

    def test_usb_id_from_instance(self):
        self.assertEqual(pr.usb_id_from_instance(r"USB\VID_22B8&PID_2A21&MI_00\6&1a2b"),
                         "22B8 2A21 00")
        self.assertEqual(pr.usb_id_from_instance(r"USB\VID_22B8&PID_2A22\5&abc"), "22B8 2A22")

    def test_is_user_media(self):
        self.assertTrue(pr.is_user_media("/a/motorola/shared/picture/x.jpg"))
        self.assertTrue(pr.is_user_media("/c/anything/x.3gp"))
        self.assertFalse(pr.is_user_media("/a/system/anim/poweron.gif"))
        self.assertFalse(pr.is_user_media("/c/mobile/audio/ring.mid"))

    def test_pick_driverless_modem_prefers_whole_device(self):
        pnp = [
            {"Id": r"USB\VID_22B8&PID_2A22&MI_01\x", "Problem": 28, "Service": None},
            {"Id": r"USB\VID_22B8&PID_2A22\x", "Problem": 28, "Service": None},
            {"Id": r"USB\VID_22B8&PID_4902\y", "Problem": 0, "Service": "usbccgp"},
        ]
        self.assertEqual(pr.pick_driverless_modem(pnp)["Id"], r"USB\VID_22B8&PID_2A22\x")
        self.assertIsNone(pr.pick_driverless_modem(pnp[2:]))

    def test_tc_interface_detected_from_pnp_name(self):
        pnp = [{"Id": r"USB\VID_22B8&PID_2A21&MI_00\z", "BusDesc": "Motorola Test Command",
                "Name": None}]
        self.assertEqual(len(pr.p2k_interfaces_without_driver(pnp)), 1)


if __name__ == "__main__":
    unittest.main()
