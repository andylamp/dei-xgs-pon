"""Exercise firmware hook configuration handoff to the real watcher under BusyBox."""

import fcntl
import json
import shutil
import subprocess
import time
import unittest
from typing import TYPE_CHECKING

import test_installer as support
from paths import BUSYBOX, SOURCE

if TYPE_CHECKING:
    from pathlib import Path


@unittest.skipUnless(BUSYBOX, "BusyBox is required to exercise the target shell")
class HookConfigTests(unittest.TestCase):
    """Run the shipped hook and watcher in an isolated module filesystem."""

    def setUp(self) -> None:
        """Stage the project runtime and restrict shell commands to synthetic module state."""
        self.helper = support.InstallerTests("test_check_does_not_install_or_modify_configuration")
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)
        self.module = self.helper.fixture
        for gem in self.module.state["gems"]:
            (self.module.net / f"gem{gem}").touch()
        for name in support.RUNTIME:
            shutil.copyfile(SOURCE / name, self.module.conf / name)
        self.done = self.module.root / "watcher-exit"
        self.module.run_dir.mkdir()
        self.saved = self.module.conf / "dei-pon.toml"
        self.log = self.module.conf / "dei-pon.log"
        self.env = {
            **self.helper.env,
            "DEI_PON_CONF_DIR": str(self.module.conf),
            "DEI_PON_RUN_DIR": str(self.module.run_dir),
            "DEI_PON_MAX_PASSES": "1",
            "DEI_TEST_HOOK_EXIT": str(self.done),
        }
        self.env.pop("DEI_PON_CONFIG_PATH", None)
        # Wrap the detached command so exec-style firmware hooks also inherit
        # the isolated device proxies and expose completion to this test.
        keyring = self.module.conf / "keyring.sh"
        keyring.rename(self.module.conf / "worker-under-test.sh")
        keyring.write_text(
            """#!/bin/sh
"$DEI_TEST_MOCK_BIN/sh" "$DEI_PON_CONF_DIR/worker-under-test.sh" "$@"
result=$?
if [ -n "${DEI_TEST_GATE:-}" ]; then
    printf '%s\\n' "$result" >> "$DEI_TEST_GATE.ready"
    exec 6<"$DEI_TEST_GATE"
    flock -s 6
    exec 6<&-
fi
printf '%s\\n' "$result" >> "$DEI_TEST_HOOK_EXIT"
exit "$result"
"""
        )

    def invoke_firmware(self) -> subprocess.CompletedProcess[str]:
        """Invoke the actual firmware hook against the synthetic module.

        Returns:
            The foreground hook result, independent of any detached worker.

        """
        return subprocess.run(
            [
                self.helper.busybox,
                "ash",
                "-c",
                self.helper.proxies + '\n. "$1"',
                "offline-hook",
                str(self.module.conf / "vlan_fixes_hook.sh"),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def wait_for_workers(self, path: Path, count: int) -> None:
        """Wait for a known number of bounded workers to report successful completion."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if path.is_file() and len(path.read_text(encoding="ascii").splitlines()) >= count:
                break
            time.sleep(0.02)
        self.assertTrue(path.is_file(), "firmware worker did not reach the synchronization point")
        self.assertEqual(["0"] * count, path.read_text(encoding="ascii").splitlines())

    def run_hook(self, *, expect_rejection: bool = False) -> str:
        """Allow the firmware entry point to launch one complete, read-only watcher pass.

        Returns:
            The watcher's runtime log or the reason the hook refused to launch it.

        """
        self.done.unlink(missing_ok=True)
        self.log.unlink(missing_ok=True)
        self.module.state_path.write_text(json.dumps(self.module.state))
        (self.module.run_dir / "stop").touch()
        result = self.invoke_firmware()
        if expect_rejection:
            self.assertNotEqual(0, result.returncode)
            self.assertTrue((self.module.run_dir / "stop").is_file())
            self.assertFalse(self.done.exists())
            self.assertFalse(self.log.exists())
            return result.stderr
        self.helper.success(result)
        self.wait_for_workers(self.done, 1)
        observed = json.loads(self.module.state_path.read_text())
        self.assertFalse(observed.get("mock_errors"))
        self.assertEqual([], observed["mutations"])
        return self.log.read_text()

    def test_events_while_worker_is_exiting_coalesce_into_one_fresh_run(self) -> None:
        """An event after verification must repair new drift even while the first worker holds its lock."""
        self.module.configure()
        self.module.state_path.write_text(json.dumps(self.module.state))
        self.env["DEI_PON_MAX_PASSES"] = "2"
        gate = self.module.root / "hold-worker-exit"
        self.env["DEI_TEST_GATE"] = str(gate)
        with gate.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.helper.success(self.invoke_firmware())
            self.wait_for_workers(gate.with_suffix(".ready"), 1)
            state = json.loads(self.module.state_path.read_text())
            self.assertEqual([], state["mutations"])
            state["gems"]["1085"]["enc"] = 0
            self.module.state_path.write_text(json.dumps(state))
            self.helper.success(self.invoke_firmware())
            self.helper.success(self.invoke_firmware())
            admission_probe = subprocess.run(
                ["flock", "-n", self.module.run_dir / "event.lock", "true"], check=False, timeout=5
            )
            self.assertEqual(1, admission_probe.returncode, "a queued event should still hold admission")
            self.assertFalse(self.done.exists())
        self.wait_for_workers(self.done, 2)
        state = json.loads(self.module.state_path.read_text())
        self.assertEqual([], state.get("mock_errors", []))
        self.assertEqual(
            [("omci_set", "1085")], [(mutation["kind"], mutation["gem"]) for mutation in state["mutations"]]
        )
        self.assertEqual(3, state["gems"]["1085"]["enc"])
        self.assertFalse((self.module.run_dir / "worker.pid").exists())

    def test_queued_event_wakes_healthy_worker_before_its_next_audit(self) -> None:
        """A real hook must trigger fresh discovery within one interruptible sleep chunk."""
        self.module.configure()
        self.module.state_path.write_text(json.dumps(self.module.state))
        self.env["DEI_PON_MAX_PASSES"] = "3"
        gate = self.module.root / "healthy-sleep"
        self.env["DEI_TEST_SLEEP_GATE"] = str(gate)
        # Pause the first simulated sleep after convergence. This lets the test
        # submit a new hook after the checks but before the long wait is over.
        sleep_proxy = r"""
sleep() {
    "$DEI_TEST_MOCK_BIN/sleep" "$@" || return 1
    if [ ! -f "$DEI_TEST_SLEEP_GATE.ready" ] && grep -q '^Healthy VLAN 835:' "$DEI_PON_CONF_DIR/dei-pon.log"; then
        ( exec 5<"$DEI_TEST_SLEEP_GATE"; printf '0\n' > "$DEI_TEST_SLEEP_GATE.ready"; flock -s 5 )
    fi
}
"""
        (self.module.bin / "launch-ash").write_text(
            self.helper.proxies + sleep_proxy + '\nscript=$1; shift; . "$script"\n'
        )
        with gate.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.helper.success(self.invoke_firmware())
            self.wait_for_workers(gate.with_suffix(".ready"), 1)
            state = json.loads(self.module.state_path.read_text())
            self.assertEqual([], state["mutations"])
            completed = len(state["calls"])
            state["gems"]["1085"]["enc"] = 0
            self.module.state_path.write_text(json.dumps(state))
            self.env["DEI_PON_MAX_PASSES"] = "2"
            self.helper.success(self.invoke_firmware())
            # The foreground hook returns just before the detached launcher
            # publishes its PID. Keep mock time frozen until that wakeup exists.
            admission = self.module.run_dir / "event.lock"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not admission.read_text().strip().isdecimal():
                time.sleep(0.01)
            self.assertTrue(admission.read_text().strip().isdecimal(), "launcher did not publish a pending event")
        self.wait_for_workers(self.done, 2)
        state = json.loads(self.module.state_path.read_text())
        upcoming = state["calls"][completed:]
        first_probe = upcoming.index(["pon", "psg"])
        self.assertLessEqual(sum(int(call[1]) for call in upcoming[:first_probe] if call[0] == "sleep"), 10)
        self.assertEqual(
            [("omci_set", "1085")], [(mutation["kind"], mutation["gem"]) for mutation in state["mutations"]]
        )

    def test_one_firmware_event_waits_out_a_long_absence_of_data_interfaces(self) -> None:
        """Check sysfs cheaply until interfaces appear well beyond the original event window."""
        self.module.configure()
        for gem in self.module.state["gems"]:
            (self.module.net / f"gem{gem}").unlink()
        (self.module.net / "gem-omci").touch()
        members = self.module.state["mappers"]["pmapper1"]["gems"]
        self.module.state["events"] = {"10": {"interfaces": [f"gem{gem}" for gem in members]}, "14": {"stop": True}}
        self.env["DEI_PON_MAX_PASSES"] = "14"
        self.assertIn("Healthy VLAN 835", self.run_hook())
        calls = json.loads(self.module.state_path.read_text())["calls"]
        first_probe = next(index for index, call in enumerate(calls) if call[0] in {"pon", "tc", "ip", "omci_pipe.sh"})
        waits_before_probe = [int(call[1]) for call in calls[:first_probe] if call[0] == "sleep"]
        self.assertEqual(120, sum(waits_before_probe))
        self.assertEqual(["pon", "psg"], calls[first_probe])
        self.assertFalse((self.module.run_dir / "worker.pid").exists())

    def test_missing_gems_during_failsafe_do_not_extend_the_event_window(self) -> None:
        """Firmware maintenance takes precedence over the disconnected-service retry."""
        self.module.configure()
        for gem in self.module.state["gems"]:
            (self.module.net / f"gem{gem}").unlink()
        marker = self.helper.module / "ptconf/.failsafe"
        marker.symlink_to(self.module.root / "absent")
        self.env["DEI_PON_MAX_PASSES"] = "8"
        self.run_hook()
        calls = json.loads(self.module.state_path.read_text())["calls"]
        self.assertEqual([["sleep", "10"]] * 6, [call for call in calls if call[0] == "sleep"])
        self.assertFalse(any(call[0] in {"pon", "tc", "ip", "omci_pipe.sh"} for call in calls))
        self.assertTrue(marker.is_symlink())
        self.assertFalse((self.module.run_dir / "worker.pid").exists())

    def test_event_queued_before_installer_stop_leaves_runtime_idle(self) -> None:
        """The queued handoff must honor a stop requested after the firmware hook returned."""
        self.module.configure()
        self.module.state_path.write_text(json.dumps(self.module.state))
        worker_lock = self.module.run_dir / "worker.lock"
        event_lock = self.module.run_dir / "event.lock"
        stop = self.module.run_dir / "stop"
        with worker_lock.open("ab") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.helper.success(self.invoke_firmware())
            stop.touch()
        # Admission is released after the queued launcher acquires worker.lock.
        # Waiting for both in this order observes its completed stop check.
        for lock in (event_lock, worker_lock):
            subprocess.run(["flock", "-w", "5", lock, "true"], check=True, timeout=6)
        self.assertTrue(stop.is_file())
        self.assertFalse((self.module.run_dir / "worker.pid").exists())
        self.assertEqual([], json.loads(self.module.state_path.read_text())["calls"])

    def test_saved_toml_selects_each_services_mapper_from_the_same_hook(self) -> None:
        """Select the saved VLAN on a fresh firmware invocation for either supported service."""
        for vlan, mapper in ((835, "pmapper1"), (836, "pmapper2")):
            with self.subTest(vlan=vlan):
                self.module.configure(vlan=vlan)
                self.assertIn(f"Waiting for stable VLAN {vlan}: {mapper}", self.run_hook())

    def test_explicit_config_wins_over_saved_config_and_older_environment(self) -> None:
        """Hand the operator's explicit path, including spaces, unchanged to the watcher."""
        candidate = self.module.root / "another service.toml"
        candidate.write_text(self.module.configure(vlan=836))
        self.module.configure(vlan=835)
        self.env["DEI835_CONFIG_PATH"] = str(self.saved)
        self.env["DEI_PON_CONFIG_PATH"] = str(candidate)
        self.assertIn("Waiting for stable VLAN 836: pmapper2", self.run_hook())

    def test_missing_hook_selection_never_triggers_legacy_default_vlan(self) -> None:
        """Hold the watcher when its saved TOML or its explicit selection cannot be used."""
        self.saved.unlink(missing_ok=True)
        self.assertIn("selected TOML is missing or unreadable", self.run_hook(expect_rejection=True))
        self.module.configure(vlan=835)
        self.env["DEI835_CONFIG_PATH"] = str(self.saved)
        for path in ("", str(self.module.root / "missing.toml")):
            with self.subTest(path=path):
                self.env["DEI_PON_CONFIG_PATH"] = path
                report = self.run_hook(expect_rejection=True)
                self.assertIn("selected TOML is missing or unreadable", report)
