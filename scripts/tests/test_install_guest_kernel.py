"""Kernel installation failure paths, using a local download stand-in."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "install-guest-kernel.sh"
KERNEL = b"new kernel\n"


class KernelInstall(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.output = self.root / "vmlinux"
        self.output.write_bytes(b"working kernel\n")
        self.stub("id", "echo 0\n")
        self.stub("curl", '''while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out=$1; fi
  shift
done
printf 'new kernel\\n' > "$out"
''')
        self.stub("strings", "echo 'Linux version fixture'\n")
        self.stub("file", "echo fixture\n")
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "TMPDIR": str(self.root),
            "OUT_PATH": str(self.output),
            "EXPECTED_SHA256": hashlib.sha256(KERNEL).hexdigest(),
            "KERNEL_URL": "https://fixture.invalid/kernel",
        }

    def tearDown(self):
        self.temp.cleanup()

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run_install(self):
        return subprocess.run(["bash", str(SCRIPT)], env=self.env, capture_output=True, text=True, timeout=10)

    def test_copy_failure_preserves_installed_kernel_and_removes_staging(self):
        self.stub("cp", 'printf partial > "$2"\nexit 1\n')
        result = self.run_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.read_bytes(), b"working kernel\n")
        self.assertEqual(list(self.root.glob(".sandstorm-vmlinux.*")), [])

    def test_bad_checksum_never_replaces_installed_kernel(self):
        self.env["EXPECTED_SHA256"] = "0" * 64
        result = self.run_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.read_bytes(), b"working kernel\n")

    def test_verified_kernel_is_installed_with_expected_permissions(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), KERNEL)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o644)
        self.assertEqual(list(self.root.glob(".sandstorm-vmlinux.*")), [])


if __name__ == "__main__":
    unittest.main()
