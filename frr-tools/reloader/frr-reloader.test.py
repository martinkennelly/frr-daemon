#!/usr/bin/env python3
"""Fault-injection tests for the frr-daemon runtime reloader.

The production script hardcodes /usr/lib/frr/frr-reload.py. The harness
substitutes only that path with a fake reload helper and verifies the
transformed script is otherwise byte-identical to the committed file.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
import unittest

SCRIPT = Path(__file__).with_name("frr-reloader.sh")
RELOAD_PATH = "/usr/lib/frr/frr-reload.py"
STATUS_PATTERN = re.compile(r"^\d+ (success|failure)(?: [0-9a-f]{64})?$")

FAKE_RELOAD = r'''#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys
import time

log = Path(os.environ["RELOAD_LOG"])
control = Path(os.environ["CONTROL_DIR"])
mode = "test" if "--test" in sys.argv else "reload" if "--reload" in sys.argv else "other"
input_path = Path(sys.argv[-1])
input_data = input_path.read_bytes()
input_revision = input_data.split(b"\n", 1)[0].decode(errors="replace")
input_revision = input_revision.removeprefix("! frr-k8s-input-revision: ")


def process_ppid(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().split()[3])
    except (FileNotFoundError, ProcessLookupError, ValueError, IndexError):
        return None

def record(event):
    with log.open("a") as stream:
        stream.write(json.dumps({
            "event": event,
            "mode": mode,
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "time": time.monotonic(),
            "input_path": str(input_path),
            "input_sha256": hashlib.sha256(input_data).hexdigest(),
            "input_revision": input_revision,
            "grandppid": process_ppid(os.getppid()),
        }) + "\n")

record("start")
if mode == "test" and (control / "test_gate").exists():
    (control / "test_started").write_text(json.dumps({
        "input_sha256": hashlib.sha256(input_data).hexdigest(),
        "input_revision": input_revision,
    }))
    deadline = time.monotonic() + 10
    while not (control / "test_release").exists():
        if time.monotonic() > deadline:
            sys.exit(97)
        time.sleep(0.01)
sleep_file = control / ("test_sleep" if mode == "test" else "reload_sleep")
time.sleep(float(sleep_file.read_text()) if sleep_file.exists() else 0.2)
rc_file = control / ("test_rc" if mode == "test" else "reload_rc")
rc = int(rc_file.read_text()) if rc_file.exists() else 0
if mode == "reload" and rc == 0:
    (control / "applied_revision").write_text(input_revision)
    (control / "applied_input_sha256").write_text(hashlib.sha256(input_data).hexdigest())
record("end")
sys.exit(rc)
'''

FAKE_VTYSH = r'''#!/usr/bin/env python3
import os
from pathlib import Path
import sys

control = Path(os.environ["CONTROL_DIR"])
rc_file = control / "vtysh_rc"
if rc_file.exists():
    rc = int(rc_file.read_text())
    if rc:
        sys.exit(rc)
revision_file = control / "applied_revision"
revision = revision_file.read_text() if revision_file.exists() else ""
template_file = control / "running_template"
if template_file.exists():
    sys.stdout.write(template_file.read_text().replace("@REVISION@", revision))
else:
    sys.stdout.write(f"! fake running-conf\n! revision: {revision}\n")
'''


def status_result(status):
    fields = status.split()
    return fields[1] if len(fields) >= 2 else ""


def status_revision(status):
    fields = status.split()
    return fields[2] if len(fields) == 3 else ""


def events(log_path):
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text().splitlines() if line]


def reload_starts(log_path):
    return [e for e in events(log_path) if e["event"] == "start" and e["mode"] == "reload"]


def max_concurrent_reloads(log_path):
    intervals = []
    starts = {}
    for event in events(log_path):
        if event["mode"] != "reload":
            continue
        if event["event"] == "start":
            starts[event["pid"]] = event["time"]
        elif event["event"] == "end" and event["pid"] in starts:
            intervals.append((starts.pop(event["pid"]), event["time"]))
    peak = 0
    for start, end in intervals:
        overlap = sum(1 for other_start, other_end in intervals if other_start <= start < other_end)
        peak = max(peak, overlap)
    return peak


class ReloaderHarness:
    def __init__(self, test_case, script_text, workdir):
        self.test_case = test_case
        self.workdir = Path(workdir)
        self.shared = self.workdir / "shared"
        self.shared.mkdir()
        (self.shared / "frr.conf").write_text(
            f"! frr-k8s-input-revision: {'00' * 32}\n! default test config\n"
        )
        self.control = self.workdir / "control"
        self.control.mkdir()
        self.log = self.workdir / "reload.jsonl"
        self.stdout = self.workdir / "reloader.log"
        fake_bin = self.workdir / "bin"
        fake_bin.mkdir()
        fake_reload = self.workdir / "frr-reload.py"
        fake_reload.write_text(FAKE_RELOAD)
        fake_reload.chmod(0o755)
        vtysh = fake_bin / "vtysh"
        vtysh.write_text(FAKE_VTYSH)
        vtysh.chmod(0o755)
        self.script = self.workdir / "frr-reloader.sh"
        self.script.write_text(script_text)
        self.env = dict(os.environ)
        self.env.update(
            {
                "SHARED_VOLUME": str(self.shared),
                "PATH": f"{fake_bin}:{self.env['PATH']}",
                "RELOAD_LOG": str(self.log),
                "CONTROL_DIR": str(self.control),
            }
        )
        self.process = None

    def start(self):
        if hasattr(self, "stdout_handle") and not self.stdout_handle.closed:
            self.stdout_handle.close()
        pidfile = self.shared / "reloader.pid"
        if pidfile.exists():
            pidfile.unlink()
        self.stdout_handle = self.stdout.open("w")
        self.process = subprocess.Popen(
            ["bash", str(self.script)],
            env=self.env,
            stdout=self.stdout_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pidfile.exists() and pidfile.read_text().strip() == str(self.process.pid):
                return
            self.test_case.assertIsNone(self.process.poll(), "reloader exited during startup")
            time.sleep(0.01)
        self.test_case.fail("reloader did not write its pid file")

    def wait_for_bash_count(self, count, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.bash_process_count() == count:
                return
            time.sleep(0.01)
        self.test_case.fail(
            f"timed out waiting for {count} bash processes: {self.stdout.read_text()}"
        )

    def wait_for_glob_empty(self, pattern, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not list(self.shared.glob(pattern)):
                return
            time.sleep(0.01)
        self.test_case.fail(
            f"timed out waiting for {pattern} cleanup: {list(self.shared.glob(pattern))}"
        )

    def hup(self, count=1, interval=0):
        for _ in range(count):
            os.kill(self.process.pid, signal.SIGHUP)
            if interval:
                time.sleep(interval)

    def write_config(self, revision, body="! test config\n"):
        (self.shared / "frr.conf").write_text(
            f"! frr-k8s-input-revision: {revision}\n{body}"
        )

    def wait_for_path(self, path, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.01)
        self.test_case.fail(f"timed out waiting for {path}: {self.stdout.read_text()}")

    def kill_process_group(self):
        os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=5)

    def wait_for_reloads(self, count, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(reload_starts(self.log)) >= count:
                return
            time.sleep(0.01)
        self.test_case.fail(f"timed out waiting for {count} reloads: {self.stdout.read_text()}")

    def wait_for_status(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        status_file = self.shared / ".status"
        while time.monotonic() < deadline:
            if status_file.exists():
                status = status_file.read_text()
                if predicate(status):
                    return status
            time.sleep(0.01)
        self.test_case.fail(f"timed out waiting for status: {self.stdout.read_text()}")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait(timeout=5)
            self.test_case.fail("reloader did not exit on SIGTERM")
        if hasattr(self, "stdout_handle"):
            self.stdout_handle.close()

    def bash_process_count(self):
        count = 0
        expected = [b"bash", str(self.script).encode()]
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            if cmdline.split(b"\0")[:2] == expected:
                count += 1
        return count


class ReloaderSupervisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = SCRIPT.read_text()
        if cls.original.count(RELOAD_PATH) != 2:
            raise unittest.SkipTest("unexpected frr-reload.py path count")

    def make_harness(self, workdir):
        fake_reload = Path(workdir) / "frr-reload.py"
        transformed = self.original.replace(RELOAD_PATH, str(fake_reload))
        self.assertEqual(
            transformed.replace(str(fake_reload), RELOAD_PATH),
            self.original,
            "only the hardcoded reload path may differ from production",
        )
        harness = ReloaderHarness(self, transformed, workdir)
        self.addCleanup(harness.stop)
        return harness

    def test_reload_runs_in_foreground_subshell(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            harness.start()
            harness.hup()
            harness.wait_for_reloads(1)
            apply = reload_starts(harness.log)[0]
            self.assertNotEqual(apply["ppid"], harness.process.pid)
            self.assertEqual(apply["grandppid"], harness.process.pid)
            status = harness.wait_for_status(lambda value: status_result(value) == "success")
            self.assertRegex(status, STATUS_PATTERN)
            self.assertEqual((harness.shared / ".status").stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(harness.shared.glob(".reload-status.*")), [])
            harness.wait_for_bash_count(1)

    def test_killed_apply_child_writes_failure_and_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("30")
            (harness.shared / ".status").write_text("100 success")
            (harness.shared / "running-config").write_text("stale-running-config\n")
            (harness.shared / "last-error").write_text("")
            harness.start()
            harness.hup()
            harness.wait_for_reloads(1)
            apply = reload_starts(harness.log)[0]
            self.assertNotEqual(apply["ppid"], harness.process.pid)
            self.assertEqual(apply["grandppid"], harness.process.pid)
            os.kill(apply["pid"], signal.SIGKILL)

            status = harness.wait_for_status(lambda value: status_result(value) == "failure")
            self.assertRegex(status, STATUS_PATTERN)
            self.assertEqual(status_revision(status), "00" * 32)
            self.assertNotEqual(status.split()[0], "100")
            self.assertIsNone(harness.process.poll(), "main reloader must survive its child")
            self.assertIn("fake running-conf", (harness.shared / "running-config").read_text())

            harness.wait_for_bash_count(1)
            (harness.control / "reload_sleep").write_text("0")
            harness.hup()
            harness.wait_for_status(lambda value: status_result(value) == "success")
            self.assertGreaterEqual(len(reload_starts(harness.log)), 2)
            self.assertEqual(max_concurrent_reloads(harness.log), 1)

    def test_hup_burst_has_no_background_workers(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0.8")
            (harness.shared / ".status").write_text("100 success")
            harness.start()
            harness.hup()
            harness.wait_for_reloads(1)
            for _ in range(20):
                harness.hup()
                time.sleep(0.05)
                status = (harness.shared / ".status").read_text()
                self.assertRegex(status, STATUS_PATTERN)
                self.assertLessEqual(harness.bash_process_count(), 2)
            time.sleep(2.5)
            harness.wait_for_bash_count(1)
            harness.stop()
            starts = len(reload_starts(harness.log))
            self.assertGreaterEqual(starts, 1)
            self.assertLessEqual(starts, 3, harness.stdout.read_text())
            self.assertTrue(
                all(event["grandppid"] == harness.process.pid for event in reload_starts(harness.log)),
                "every reload must run in a foreground subshell of the main shell",
            )
            self.assertEqual(max_concurrent_reloads(harness.log), 1)

    def test_failed_test_recovers_without_queue_growth(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            (harness.control / "test_rc").write_text("1")
            harness.start()
            harness.hup(10)
            status = harness.wait_for_status(lambda value: status_result(value) == "failure")
            self.assertRegex(status, STATUS_PATTERN)
            self.assertEqual(reload_starts(harness.log), [])
            harness.wait_for_bash_count(1)

            (harness.control / "test_rc").write_text("0")
            harness.hup()
            harness.wait_for_reloads(1)
            harness.wait_for_status(lambda value: status_result(value) == "success")
            self.assertEqual((harness.shared / "last-error").read_text().strip(), "")


class ReloaderCompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = SCRIPT.read_text()
        if cls.original.count(RELOAD_PATH) != 2:
            raise unittest.SkipTest("unexpected frr-reload.py path count")

    def make_harness(self, workdir):
        fake_reload = Path(workdir) / "frr-reload.py"
        transformed = self.original.replace(RELOAD_PATH, str(fake_reload))
        self.assertEqual(
            transformed.replace(str(fake_reload), RELOAD_PATH),
            self.original,
            "only the hardcoded reload path may differ from production",
        )
        harness = ReloaderHarness(self, transformed, workdir)
        self.addCleanup(harness.stop)
        return harness

    def wait_for_revision(self, harness, revision, result="success", timeout=5):
        return harness.wait_for_status(
            lambda value: status_result(value) == result
            and status_revision(value) == revision,
            timeout=timeout,
        )

    def test_completion_waits_for_apply_and_publishes_snapshot_revision(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            revision = "11" * 32
            harness.write_config(revision)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0.5")
            (harness.shared / ".status").write_text("100 success")
            (harness.shared / "running-config").write_text("stale-running-config\n")
            harness.start()
            harness.hup()
            harness.wait_for_reloads(1)

            self.assertEqual((harness.shared / ".status").read_text(), "100 success")
            self.assertEqual(
                (harness.shared / "running-config").read_text(),
                "stale-running-config\n",
            )

            status = self.wait_for_revision(harness, revision)
            self.assertRegex(status, STATUS_PATTERN)
            self.assertGreater(int(status.split()[0]), 100)
            self.assertIn(
                f"! revision: {revision}",
                (harness.shared / "running-config").read_text(),
            )
            harness.wait_for_glob_empty(".frr-reload.*")
            harness.wait_for_glob_empty(".running-config.*")
            harness.wait_for_glob_empty(".reload-status.*")

    def test_main_shell_death_leaves_no_writer_and_restart_replaces_completion(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            first_revision = "22" * 32
            harness.write_config(first_revision)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("30")
            (harness.shared / ".status").write_text("100 success")
            (harness.shared / "running-config").write_text("stale-running-config\n")
            harness.start()
            harness.hup()
            harness.wait_for_reloads(1)
            apply = reload_starts(harness.log)[0]

            harness.kill_process_group()
            self.assertEqual((harness.shared / ".status").read_text(), "100 success")
            self.assertEqual(
                (harness.shared / "running-config").read_text(),
                "stale-running-config\n",
            )
            deadline = time.monotonic() + 5
            while Path(f"/proc/{apply['pid']}").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(Path(f"/proc/{apply['pid']}").exists(), "apply child survived")

            second_revision = "33" * 32
            harness.write_config(second_revision)
            (harness.control / "reload_sleep").write_text("0")
            harness.start()
            harness.hup()
            status = self.wait_for_revision(harness, second_revision)
            self.assertRegex(status, STATUS_PATTERN)
            self.assertIn(
                f"! revision: {second_revision}",
                (harness.shared / "running-config").read_text(),
            )

    def test_atomic_publication_under_readers(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0")
            (harness.control / "running_template").write_text(
                "! BEGIN @REVISION@\n" + "x" * 200000 + "\n! END @REVISION@\n"
            )
            (harness.shared / ".status").write_text("100 success")
            (harness.shared / "running-config").write_text("! initial\n")
            harness.start()

            errors = []
            stop = threading.Event()

            def read_snapshot_revision():
                lines = (harness.shared / "running-config").read_text().splitlines()
                if len(lines) < 3 or not lines[0].startswith("! BEGIN "):
                    raise AssertionError(f"torn snapshot header: {lines[:2]}")
                revision = lines[0].split()[2]
                if lines[-1] != f"! END {revision}":
                    raise AssertionError("torn snapshot trailer")
                return revision

            def reader():
                while not stop.is_set():
                    try:
                        status = (harness.shared / ".status").read_text()
                        fields = status.split()
                        if len(fields) not in (2, 3) or not fields[0].isdigit():
                            raise AssertionError(f"torn status: {status!r}")
                        if len(fields) == 3:
                            snapshot_revision = read_snapshot_revision()
                            if int(snapshot_revision, 16) < int(fields[2], 16):
                                raise AssertionError("snapshot older than committed status")
                    except Exception as error:  # noqa: BLE001 - collected for the test thread
                        errors.append(error)
                        return

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            try:
                for generation in range(1, 11):
                    revision = f"{generation:064x}"
                    harness.write_config(revision)
                    harness.hup()
                    self.wait_for_revision(harness, revision)
                    time.sleep(0.02)
            finally:
                stop.set()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "reader thread did not stop")
            self.assertEqual(errors, [])

    def test_same_second_completions_have_strictly_increasing_timestamps(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0")
            harness.start()
            timestamps = []
            for generation in range(1, 16):
                revision = f"{generation:064x}"
                harness.write_config(revision)
                harness.hup()
                status = self.wait_for_revision(harness, revision)
                timestamps.append(int(status.split()[0]))
                harness.wait_for_bash_count(1)
                time.sleep(0.05)
                harness.wait_for_bash_count(1)
            self.assertTrue(
                all(newer > older for older, newer in zip(timestamps, timestamps[1:])),
                timestamps,
            )

    def test_test_and_apply_use_the_same_immutable_snapshot(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            revision = "44" * 32
            original = f"! frr-k8s-input-revision: {revision}\n! original\n"
            (harness.shared / "frr.conf").write_text(original)
            (harness.control / "test_gate").write_text("1")
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0")
            harness.start()
            harness.hup()
            harness.wait_for_path(harness.control / "test_started")

            modified_revision = "55" * 32
            harness.write_config(modified_revision, "! modified\n")
            (harness.control / "test_release").write_text("1")

            status = self.wait_for_revision(harness, revision)
            self.assertRegex(status, STATUS_PATTERN)
            expected_hash = hashlib.sha256(original.encode()).hexdigest()
            attempts = [
                event
                for event in events(harness.log)
                if event["event"] == "start" and event["mode"] in ("test", "reload")
            ]
            self.assertEqual([event["mode"] for event in attempts], ["test", "reload"])
            self.assertEqual(
                {event["input_sha256"] for event in attempts},
                {expected_hash},
            )
            self.assertEqual(
                {event["input_revision"] for event in attempts},
                {revision},
            )
            self.assertEqual(len({event["input_path"] for event in attempts}), 1)
            self.assertTrue(
                Path(attempts[0]["input_path"]).name.startswith(".frr-reload.")
            )
            self.assertEqual(
                (harness.control / "applied_input_sha256").read_text(),
                expected_hash,
            )
            self.assertIn(
                f"! revision: {revision}",
                (harness.shared / "running-config").read_text(),
            )

    def test_snapshot_publish_failure_records_failure_not_success(self):
        with tempfile.TemporaryDirectory() as workdir:
            harness = self.make_harness(workdir)
            revision = "66" * 32
            harness.write_config(revision)
            (harness.control / "test_sleep").write_text("0")
            (harness.control / "reload_sleep").write_text("0")
            (harness.control / "vtysh_rc").write_text("1")
            (harness.shared / ".status").write_text("100 success")
            (harness.shared / "running-config").write_text("previous-complete-snapshot\n")
            harness.start()
            harness.hup()

            status = self.wait_for_revision(harness, revision, result="failure")
            self.assertRegex(status, STATUS_PATTERN)
            self.assertEqual(
                (harness.shared / "running-config").read_text(),
                "previous-complete-snapshot\n",
            )

            (harness.control / "vtysh_rc").write_text("0")
            harness.wait_for_bash_count(1)
            harness.hup()
            status = self.wait_for_revision(harness, revision, result="success")
            self.assertRegex(status, STATUS_PATTERN)
            self.assertIn(
                f"! revision: {revision}",
                (harness.shared / "running-config").read_text(),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
