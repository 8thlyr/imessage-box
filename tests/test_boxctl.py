#!/usr/bin/env python3
"""Unit and live-QMP tests for lib/boxctl.py (Python stdlib only)."""
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import boxctl  # noqa: E402


class TestBoxctlUnit(unittest.TestCase):
    def test_kcpassword_padding_and_xor(self):
        with tempfile.TemporaryDirectory() as d:
            pwf = os.path.join(d, "pw")
            out = os.path.join(d, "kcpassword")
            with open(pwf, "w") as f:
                f.write("secret\n")
            boxctl.kcpassword(pwf, out)
            with open(out, "rb") as f:
                data = f.read()
            self.assertEqual(len(data), 12)
            key = [0x7D, 0x89, 0x52, 0x23, 0xD2, 0xBC, 0xDD, 0xEA, 0xA3, 0xB9, 0x1F]
            dec = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
            self.assertTrue(dec.startswith(b"secret\x00"))

    def test_char_codes(self):
        self.assertEqual(boxctl.char_codes("a"), ["a"])
        self.assertEqual(boxctl.char_codes("A"), ["shift", "a"])
        self.assertEqual(boxctl.char_codes("@"), ["shift", "2"])
        self.assertEqual(boxctl.char_codes(" "), ["spc"])
        with self.assertRaises(ValueError):
            boxctl.char_codes("\u2603")

    def test_screenshot_pixels(self):
        with tempfile.TemporaryDirectory() as d:
            class Screen:
                def getpeername(self):
                    return os.path.join(d, "qmp.sock")

                def run(self, command, filename):
                    with open(filename, "wb") as f:
                        f.write(self.frame)

            q = Screen()
            q.s = q
            q.frame = b"P6\n9 2\n255\n"
            with self.assertRaises(RuntimeError):
                boxctl.screendump(q)
            # Whitespace in the first pixel must survive PPM parsing. Width 9
            # means two pixels in the first row contribute to the screen stats.
            rgb = bytes(range(10, 64))
            q.frame += rgb
            self.assertEqual(boxctl.screen_stats(q)[:2], (23, 2))
            out = os.path.join(d, "test.png")
            boxctl.write_png(out, *boxctl.screendump(q))
            with open(out, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
                compressed = bytearray()
                while True:
                    size = int.from_bytes(f.read(4), "big")
                    tag = f.read(4)
                    self.assertTrue(tag)
                    data = f.read(size)
                    self.assertEqual(int.from_bytes(f.read(4), "big"), zlib.crc32(tag + data))
                    if tag == b"IDAT":
                        compressed.extend(data)
                    if tag == b"IEND":
                        break
            self.assertEqual(zlib.decompress(compressed), b"\0" + rgb[:27] + b"\0" + rgb[27:])

    def test_opencore_patching(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src.plist")
            dst = os.path.join(d, "dst.plist")
            sec = os.path.join(d, "sec")
            os.mkdir(sec)
            for k, v in {
                "smbios-model": "iMacPro1,1",
                "smbios-serial": "C02TEST00001",
                "smbios-mlb": "C0200000000000001",
                "smbios-uuid": "11111111-2222-3333-4444-555555555555",
                "smbios-rom-mac": "52:54:00:11:22:33",
            }.items():
                with open(os.path.join(sec, k), "w") as f:
                    f.write(v + "\n")
            base = {
                "PlatformInfo": {"Generic": {}},
                "Kernel": {"Add": [{"BundlePath": "AppleMCEReporterDisabler.kext", "Enabled": False}]},
                "NVRAM": {"Add": {boxctl.NV_APPLE: {}}, "Delete": {}},
                "Misc": {"Boot": {}, "Security": {}},
            }
            with open(src, "wb") as f:
                plistlib.dump(base, f)

            boxctl.opencore(src, dst, "run", sec, "off")
            with open(dst, "rb") as f:
                out = plistlib.load(f)
            self.assertEqual(out["PlatformInfo"]["Generic"]["ROM"], bytes.fromhex("525400112233"))
            self.assertEqual(out["Kernel"]["Add"][0]["BundlePath"], "MCEReporterDisabler.kext")
            self.assertTrue(out["Kernel"]["Add"][0]["Enabled"])
            self.assertEqual(out["NVRAM"]["Add"][boxctl.NV_APPLE]["csr-active-config"], bytes.fromhex("EF0F0000"))
            self.assertEqual(out["Misc"]["Security"]["ScanPolicy"], boxctl.SCAN["run"])

            boxctl.opencore(src, dst, "recovery", sec, "on")
            with open(dst, "rb") as f:
                out2 = plistlib.load(f)
            self.assertEqual(out2["NVRAM"]["Add"][boxctl.NV_APPLE]["csr-active-config"], bytes.fromhex("00000000"))
            self.assertEqual(out2["Misc"]["Security"]["ScanPolicy"], boxctl.SCAN["recovery"])


@unittest.skipUnless(shutil.which("qemu-system-x86_64"), "qemu-system-x86_64 not installed")
class TestBoxctlQMP(unittest.TestCase):
    def test_ondemand_vnc_and_screendump(self):
        with tempfile.TemporaryDirectory() as d:
            sock = os.path.join(d, "qmp.sock")
            pwf = os.path.join(d, "vnc-pw")
            png = os.path.join(d, "shot.png")
            with open(pwf, "w") as f:
                f.write("AbCd1234\n")
            with subprocess.Popen(
                [
                    "qemu-system-x86_64", "-S", "-machine", "q35,vmport=off", "-m", "64",
                    "-nodefaults", "-no-user-config",
                    "-device", "vmware-svga,vgamem_mb=16",
                    "-display", "none", "-vnc", "none,password=on",
                    "-qmp", f"unix:{sock},server=on,wait=off",
                    "-monitor", "none", "-serial", "none",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as p:
                try:
                    for _ in range(50):
                        if os.path.exists(sock):
                            break
                        time.sleep(0.05)
                    cli = [sys.executable, os.path.join(REPO, "lib", "boxctl.py")]
                    st0 = subprocess.check_output(cli + ["vnc-status", sock], text=True).strip()
                    self.assertEqual(st0, "off")

                    # Screenshot works while VNC is off
                    subprocess.check_call(cli + ["shot", sock, png], stdout=subprocess.DEVNULL)
                    with open(png, "rb") as f:
                        self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

                    # Enable VNC dynamically on an ephemeral free port
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.bind(("127.0.0.1", 0))
                        vnc_port = s.getsockname()[1]
                    subprocess.check_call(cli + ["vnc-on", sock, "127.0.0.1", str(vnc_port), pwf])
                    st1 = subprocess.check_output(cli + ["vnc-status", sock], text=True).strip()
                    self.assertEqual(st1, f"on 127.0.0.1:{vnc_port}")

                    # Disable VNC dynamically
                    subprocess.check_call(cli + ["vnc-off", sock])
                    st2 = subprocess.check_output(cli + ["vnc-status", sock], text=True).strip()
                    self.assertEqual(st2, "off")

                    subprocess.check_call(cli + ["quit", sock])
                finally:
                    p.terminate()
                    try:
                        p.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.kill()


if __name__ == "__main__":
    unittest.main()
