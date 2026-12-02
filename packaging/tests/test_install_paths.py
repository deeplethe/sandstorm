"""Custom node paths survive both the shell and the systemd unit parser."""
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).parents[1] / "install.sh"


class InstallPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stub = self.root / "stub"
        self.stub.mkdir()
        self.served = self.root / "served"
        self.served.mkdir()
        self.args = self.root / "preflight.args"
        self.unit = self.root / "sandstorm-test.service"
        self.state = self.root / "state"
        self.binary = self.root / "bin" / "sandstormd"
        self.runsc = self.root / "runsc"
        self.fc = self.root / "firecracker"
        self.kernel = self.root / "vmlinux"
        self.kernel.write_text("kernel fixture")
        for path in (self.runsc, self.fc):
            self.script(path, "#!/bin/sh\nexit 0\n")
        self.script(self.stub / "id", "#!/bin/sh\necho 0\n")
        self.script(self.stub / "systemctl", "#!/bin/sh\nexit 0\n")
        self.script(self.stub / "cp", "#!/bin/sh\n[ \"$1\" != --reflink=always ] || shift\nexec /bin/cp \"$@\"\n")
        self.script(self.stub / "curl", """#!/bin/sh
while [ "$#" -gt 0 ]; do
  case "$1" in -o) out="$2"; shift ;; esac
  shift
done
exec /bin/cp "$TEST_SERVED/sandstormd" "$out"
""")
        self.script(self.served / "sandstormd", """#!/bin/sh
case "$1" in
  --version) echo 'sandstormd test' ;;
  preflight) shift; printf '%s\\0' "$@" > "$TEST_ARGS" ;;
esac
""")

    def script(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755)

    def install(self, backend="gvisor"):
        env = dict(os.environ, PATH=f"{self.stub}:/usr/bin:/bin",
                   TEST_ARGS=str(self.args), TEST_SERVED=str(self.served),
                   SANDSTORM_MASTER_URL="https://master.test",
                   SANDSTORM_CA=str(self.root / "test-ca.pem"),
                   SANDSTORM_NODE_TOKEN="test-node-token",
                   SANDSTORM_NODE_ID="test-node", SANDSTORM_LISTEN="",
                   SANDSTORM_BACKEND=backend, SANDSTORM_KVM_DEVICE="/dev/null",
                   SANDSTORM_BIN=str(self.binary), SANDSTORM_STATE_DIR=str(self.state),
                   SANDSTORM_UNIT=str(self.unit), SANDSTORM_RUNSC=str(self.runsc),
                   SANDSTORM_FIRECRACKER=str(self.fc), SANDSTORM_FC_KERNEL=str(self.kernel))
        result = subprocess.run(["sh", str(INSTALLER)], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.args.read_bytes().decode().rstrip("\0").split("\0")

    def test_preflight_keeps_each_backend_path_as_one_argument(self):
        for backend in ("gvisor", "firecracker"):
            with self.subTest(backend=backend):
                directory = self.root / "backend binaries"
                self.runsc, self.fc = directory / "runsc", directory / "firecracker"
                for path in (self.runsc, self.fc):
                    self.script(path, "#!/bin/sh\nexit 0\n")
                self.kernel = self.root / "guest kernel"
                self.kernel.write_text("kernel fixture")
                self.state = self.root / "node state"
                args = self.install(backend)
                expected = ["--backend", "runsc", "--runsc", str(self.runsc)] if backend == "gvisor" else [
                    "--backend", "firecracker", "--firecracker", str(self.fc), "--fc-kernel", str(self.kernel)]
                self.assertEqual(args, expected + ["--work-dir", str(self.state)])

    def install_literal_paths(self):
        self.binary = self.root / 'node %i "$cost" \\bin' / "sandstormd"
        self.state = self.root / "node %i state"
        self.install()

    def test_generated_unit_keeps_literal_paths_in_single_items(self):
        self.install_literal_paths()
        # These quoted strings use the shared shell/systemd subset: spaces,
        # double quotes and escaped backslashes. Percent specifiers must be
        # doubled, and the ':' executable prefix disables $ expansion.
        lines = self.unit.read_text().replace("\\\n", " ").splitlines()
        command = next(line.removeprefix("ExecStart=") for line in lines if line.startswith("ExecStart="))
        args = [arg.replace("%%", "%") for arg in shlex.split(command)]
        self.assertEqual(args[0], ":" + str(self.binary))
        self.assertEqual(args[args.index("--work-dir") + 1], str(self.state))
        self.assertEqual(args[args.index("--state-db") + 1], str(self.state / "node.db"))
        writable = next(line.removeprefix("ReadWritePaths=") for line in lines if line.startswith("ReadWritePaths="))
        self.assertEqual([arg.replace("%%", "%") for arg in shlex.split(writable)],
                         [str(self.state), "/sys/fs/cgroup", "/run"])

    @unittest.skipUnless(shutil.which("systemd-analyze") and Path("/tmp").is_dir() and Path("/run").is_dir(),
                         "systemd-analyze requires its host /tmp and /run directories")
    def test_generated_unit_passes_the_native_systemd_parser(self):
        self.install_literal_paths()
        result = subprocess.run(["systemd-analyze", "verify", "--man=no", "--generators=no", str(self.unit)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
