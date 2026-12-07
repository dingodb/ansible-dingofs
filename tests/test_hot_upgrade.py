"""Unit and Ansible task integration tests for opt-in FUSE hot upgrade (#96)."""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
import yaml

REPO = Path(__file__).resolve().parents[1]
HELPER_PATH = REPO / "roles/common/files/dingofs_hot_upgrade.py"

spec = importlib.util.spec_from_file_location("dingofs_hot_upgrade", HELPER_PATH)
hotupg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hotupg)


class HotUpgradePreflightAndMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "client"
        (self.base / "bin").mkdir(parents=True)
        self.mount = self.root / "mnt"
        self.mount.mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        (self.proc / "meminfo").write_text("MemTotal:       65536000 kB\nMemAvailable:   32768000 kB\n")

        # Create real UDS socket for stat.S_ISSOCK check (short /tmp path for macOS 104B sun_path limit)
        sock_fd, sock_name = tempfile.mkstemp(prefix="dfhu-", suffix=".sock", dir="/tmp")
        os.close(sock_fd)
        os.unlink(sock_name)
        self.sock_path = Path(sock_name)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.sock_path))
        self.addCleanup(self._cleanup_sock)

        self.old_pid = 4242
        self.old_bin = self.root / "old-dingo-client"
        self.new_bin = self.base / "bin/dingo-client"
        self.cli_bin = self.base / "bin/dingo"
        self.cli_bin.write_text("#!/bin/sh\nexit 0\n")
        self.cli_bin.chmod(0o755)

        v52_uds_payload = (
            b"ELF-FAKE\0fuse_hotupgrade_drain_timeout_ms\0dingo-client-state.json\0"
            b"hotupgrade_protocol_version\0"
        )
        self.old_bin.write_bytes(v52_uds_payload)
        self.new_bin.write_bytes(v52_uds_payload)

        self.launcher = self.base / "dingofs-mount.sh"
        self.launcher.write_text(
            '#!/usr/bin/env bash\n'
            f'g_dingo="{self.cli_bin}"\n'
            f'g_fuse="{self.new_bin}"\n'
            f'g_mnt="{self.mount}"\n'
            'g_fsname="alayanew"\n'
            'g_mdsaddr="10.0.0.1:7400"\n'
            'g_port="12000"\n'
            f'g_log="{self.root}/logs"\n'
            'LD_PRELOAD=/usr/local/lib/libjemalloc.so.2 \\\n'
            '    numactl --cpunodebind=0 --preferred=0 ${g_fuse} "mds://${g_mdsaddr}/${g_fsname}" "${g_mnt}" \\\n'
            '    --cache_store=none \\\n'
            '    --vfs_read_buffer_total_mb=256 \\\n'
            '    --vfs_write_buffer_total_mb=256 \\\n'
            '    --vfs_compact_buffer_total_mb=128 \\\n'
            '    --buffer_pool_mb=64\n'
        )
        self.launcher.chmod(0o755)

        self._make_proc_entry(
            self.old_pid,
            self.old_bin,
            [str(self.new_bin), "mds://10.0.0.1:7400/alayanew", str(self.mount), "--cache_store=none"],
            {"HOME": "/root"},
        )
        self.old_version = "v5.2, ci/cd build-v5.2:adce6fb + release"
        self.new_version = "v5.2, ci/cd build-v5.2:hotupg + release"
        self.proto_ver = 1
        self.mds_ok = True
        self.unit_type = "simple"
        self.active_state = "active"
        self.main_pid = None

    def _cleanup_sock(self):
        self.sock.close()
        self.sock_path.unlink(missing_ok=True)

    def _make_proc_entry(self, pid, exe_target, argv, env, legacy_sigwait=False):
        pdir = self.proc / str(pid)
        if pdir.exists():
            shutil.rmtree(pdir)
        (pdir / "task" / str(pid)).mkdir(parents=True)
        (pdir / "exe").symlink_to(exe_target)
        (pdir / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
        (pdir / "environ").write_bytes(("\0".join(f"{k}={v}" for k, v in env.items()) + "\0").encode())
        if legacy_sigwait:
            (pdir / "status").write_text("SigIgn:\t0000000000000000\n")
            (pdir / "task" / str(pid) / "status").write_text("SigBlk:\t0000000000000001\nSigIgn:\t0000000000000000\nSigCgt:\t0000000000000001\n")
            (pdir / "task" / str(pid) / "syscall").write_text("202 0x0\n")
            nr = hotupg.RT_SIGTIMEDWAIT_NR.get(os.uname().machine, 128)
            hotupg.RT_SIGTIMEDWAIT_NR[os.uname().machine] = nr
            t1 = pdir / "task" / str(pid + 1)
            t2 = pdir / "task" / str(pid + 2)
            t1.mkdir()
            t2.mkdir()
            # Pre-main bvar_sampler: ONLY 1 thread has SIGHUP unmasked (SigBlk=0)
            (t1 / "status").write_text("SigBlk:\t0000000000000000\nSigCgt:\t0000000000000001\n")
            (t1 / "syscall").write_text("35 0x0\n")
            # Legacy graceful_signal_thread in sigwait (SigBlk=1 inherited from main!)
            (t2 / "status").write_text("SigBlk:\t0000000000000001\nSigCgt:\t0000000000000001\n")
            (t2 / "syscall").write_text(f"{nr} 0x0\n")
        else:
            # UDS-driven handover client (PR #1150/#1151): SIGHUP is SIG_IGN, no sigwait thread
            (pdir / "status").write_text("SigIgn:\t0000000000000001\n")
            (pdir / "task" / str(pid) / "status").write_text("SigBlk:\t0000000000000000\nSigIgn:\t0000000000000001\nSigCgt:\t0000000000000000\n")
            (pdir / "task" / str(pid) / "syscall").write_text("202 0x0\n")

    def fake_runner(self, argv, timeout=10, env=None):
        cmd = [str(x) for x in argv]
        if cmd[0] == "systemctl" and cmd[1] == "show":
            main_pid = self.main_pid if self.main_pid is not None else self.old_pid
            out = (
                f"Type={self.unit_type}\nActiveState={self.active_state}\nSubState=running\n"
                f"MainPID={main_pid}\nLoadState=loaded\nFragmentPath=/etc/systemd/system/dingofs-mount-alayanew.service\n"
            )
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[0] == "findmnt":
            out = json.dumps({"filesystems": [{"id": 77, "fstype": "fuse.dingofs", "source": "DingoFS:alayanew"}]})
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if len(cmd) == 2 and cmd[1] == "--version":
            ver = self.old_version if "proc" in cmd[0] else self.new_version
            return subprocess.CompletedProcess(cmd, 1, ver + "\n", "")
        if cmd[1:3] == ["fs", "mountpoint"]:
            return subprocess.CompletedProcess(cmd, 0 if self.mds_ok else 1, "ok\n", "mds down\n")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_mount_prober(self, mp, timeout=3.0):
        stats = (
            f'pid : {self.old_pid}\n'
            f'fd_comm_path : "{self.sock_path}"\n'
            f'dingo_version : "v5.2-adce6fb"\n'
        )
        if self.proto_ver is not None:
            stats += f'dingo_hotupgrade_protocol_version : {self.proto_ver}\n'
        return {"st_dev": 120, "st_ino": 1, "f_blocks": 1000, "stats_text": stats}, None

    def run_pf(self, **overrides):
        kwargs = dict(
            unit="dingofs-mount-alayanew",
            base_dir=self.base,
            mount_point=self.mount,
            fsname="alayanew",
            mds_addrs="10.0.0.1:7400",
            proc=self.proc,
            runner=self.fake_runner,
            mount_prober=self.fake_mount_prober,
        )
        kwargs.update(overrides)
        return hotupg.preflight(**kwargs)

    def test_preflight_accepts_compatible_v5_2_mount(self):
        res = self.run_pf()
        self.assertTrue(res["eligible"], res)
        self.assertEqual(res["mode"], "cutover_from_simple")
        self.unit_type = "forking"
        res2 = self.run_pf()
        self.assertTrue(res2["eligible"], res2)
        self.assertEqual(res2["mode"], "reload")
        # Inside ExecReload, systemd reports ActiveState=reloading
        self.active_state = "reloading"
        self.assertFalse(self.run_pf(allow_reloading=False)["eligible"])
        self.assertTrue(self.run_pf(allow_reloading=True)["eligible"])

    def test_preflight_routes_forking_unit_with_mismatched_main_pid_to_cutover(self):
        self.unit_type = "forking"
        self.main_pid = self.old_pid - 1
        res = self.run_pf()
        self.assertTrue(res["eligible"], res)
        self.assertEqual(res["main_pid"], self.main_pid)
        self.assertEqual(res["mode"], "cutover_from_simple")

    def test_preflight_rejects_v5_1_even_when_fd_comm_path_exists(self):
        # v5.1 also exposed fd_comm_path in .stats, so both ELF marker and version series must gate it.
        self.old_version = "v5.1, ci/cd build-v5.1:abcdef0 + release"
        res = self.run_pf()
        self.assertFalse(res["eligible"])
        self.assertIn("old_version_unsupported", res["reason"])

        self.old_version = "v5.2, ci/cd build-v5.2:955d5b0 + release"
        self.old_bin.write_bytes(b"ELF-V51-EARLY-NO-DRAIN-MARKER")
        res2 = self.run_pf()
        self.assertFalse(res2["eligible"])
        self.assertEqual(res2["reason"], "old_binary_missing_v5_2_handover_protocol")

    def test_preflight_blocks_uds_only_candidate_against_legacy_sigwait_old_process(self):
        self.proto_ver = None
        self._make_proc_entry(
            self.old_pid,
            self.old_bin,
            [str(self.new_bin), "mds://10.0.0.1:7400/alayanew", str(self.mount), "--cache_store=none"],
            {"HOME": "/root"},
            legacy_sigwait=True,
        )
        # UDS-only candidate (PR #1150/#1151, no SIGHUP/tgkill) against legacy sigwait v5.2
        # must be rejected in preflight before touching UDS so Ansible cold-upgrades or stages cleanly!
        res = self.run_pf()
        self.assertFalse(res["eligible"])
        self.assertEqual(res["reason"], "old_binary_uses_legacy_sighup_handover_cold_upgrade_first")
        # Even in --daemonize mode (zero unmasked SIGHUP threads, only sigwait), still rejected cleanly!
        shutil.rmtree(self.proc / str(self.old_pid) / "task" / str(self.old_pid + 1))
        res_daemon = self.run_pf()
        self.assertFalse(res_daemon["eligible"])
        self.assertEqual(res_daemon["reason"], "old_binary_uses_legacy_sighup_handover_cold_upgrade_first")
        # Candidate explicitly carrying tgkill bridge marker remains allowed if ever used
        self.new_bin.write_bytes(
            b"ELF\0fuse_hotupgrade_drain_timeout_ms\0dingo-client-state.json\0"
            b"send tgkill SIGHUP to legacy sigwait thread\0"
        )
        self.assertTrue(self.run_pf()["eligible"])

    def test_preflight_rejects_topology_mds_and_memory_hazards(self):
        res_mds_mismatch = self.run_pf(mds_addrs="10.0.0.9:7400")
        self.assertFalse(res_mds_mismatch["eligible"])
        self.assertIn("mds_addrs_mismatch", res_mds_mismatch["reason"])

        self.mds_ok = False
        res_mds_down = self.run_pf()
        self.assertFalse(res_mds_down["eligible"])
        self.assertIn("mds_unhealthy", res_mds_down["reason"])
        self.mds_ok = True

        res_mem = self.run_pf(min_free_mb=999999)
        self.assertFalse(res_mem["eligible"])
        self.assertIn("insufficient_memory_mb", res_mem["reason"])

    def test_monitor_handover_distinguishes_knack_from_success_and_post_checkpoint_fault(self):
        # Case 1: Pre-checkpoint kNack (new dead, old alive & serving same st_dev)
        with unittest.mock.patch.object(hotupg, "process_alive", side_effect=lambda pid: pid == 100):
            outcome, _ = hotupg.monitor_handover(
                mount_point=str(self.mount),
                old_pid=100,
                new_pid=200,
                expected_st_dev=120,
                timeout_s=1.0,
                mount_prober=lambda mp, timeout=2.0: (
                    {"st_dev": 120, "stats_text": f'pid : 100\nfd_comm_path : "{self.sock_path}"\n'},
                    None,
                ),
            )
            self.assertEqual(outcome, "aborted_resumed_old")

        # Case 2: Post-checkpoint double fault (both dead)
        with unittest.mock.patch.object(hotupg, "process_alive", return_value=False):
            outcome, _ = hotupg.monitor_handover(
                mount_point=str(self.mount),
                old_pid=100,
                new_pid=200,
                expected_st_dev=120,
                timeout_s=1.0,
                mount_prober=lambda mp, timeout=2.0: (None, "ENOTCONN"),
            )
            self.assertEqual(outcome, "post_checkpoint_failed")

        # Case 3: Success (new alive & serving .stats on identical st_dev)
        with unittest.mock.patch.object(hotupg, "process_alive", side_effect=lambda pid: pid == 200):
            outcome, detail = hotupg.monitor_handover(
                mount_point=str(self.mount),
                old_pid=100,
                new_pid=200,
                expected_st_dev=120,
                timeout_s=1.0,
                mount_prober=lambda mp, timeout=2.0: (
                    {"st_dev": 120, "stats_text": f'pid : 200\nfd_comm_path : "{self.sock_path}"\n'},
                    None,
                ),
            )
            self.assertEqual(outcome, "completed")
            self.assertEqual(detail["new_pid"], 200)


@unittest.skipUnless(shutil.which("ansible-playbook"), "requires Ansible")
class HotUpgradeAnsibleIntegrationTests(unittest.TestCase):
    def test_upgrade_playbook_tasks_handle_hot_upgrade_outcomes_on_busy_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / "library"
            library.mkdir()
            systemd_events = root / "systemd_events"
            (library / "systemd.py").write_text(
                "from ansible.module_utils.basic import AnsibleModule\n"
                "import os\n"
                "m = AnsibleModule(argument_spec=dict(name=dict(), state=dict()))\n"
                "with open(os.environ['SYSTEMD_EVENTS'], 'a') as f:\n"
                "    f.write(m.params['name'] + '\\n')\n"
                "m.exit_json(changed=True)\n"
            )
            fakebin = root / "fakebin"
            fakebin.mkdir()
            checker = root / "check_busy.sh"
            checker.write_text("#!/bin/sh\necho 'BUSY pod=gpu-train-0'\nexit 1\n")
            checker.chmod(0o755)
            findmnt = fakebin / "findmnt"
            findmnt.write_text(
                "#!" + sys.executable + "\n"
                "import json\n"
                "print(json.dumps({'filesystems': [{'fstype': 'fuse.dingofs', 'source': 'DingoFS:alayanew'}]}))\n"
            )
            findmnt.chmod(0o755)

            fake_helper = root / "fake_hot_upgrade.py"
            mode_file = root / "helper_mode"
            helper_calls = root / "helper_calls"
            fake_helper.write_text(
                "#!" + sys.executable + "\n"
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(helper_calls)!r}).open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                f"mode = pathlib.Path({str(mode_file)!r}).read_text().strip()\n"
                "if mode == 'ok':\n"
                "    print(json.dumps({'status': 'completed', 'old_pid': 11, 'new_pid': 22, 'st_dev': 120}))\n"
                "    sys.exit(0)\n"
                "if mode == 'ineligible':\n"
                "    print(json.dumps({'eligible': False, 'status': 'ineligible', 'reason': 'old_version_unsupported:v5.1'}))\n"
                "    sys.exit(3)\n"
                "if mode == 'knack':\n"
                "    print(json.dumps({'status': 'aborted_resumed_old', 'old_pid': 11}))\n"
                "    sys.exit(10)\n"
                "print(json.dumps({'status': 'post_checkpoint_failed', 'old_pid': 11}))\n"
                "sys.exit(20)\n"
            )
            fake_helper.chmod(0o755)

            base = root / "alayanew"
            (base / "bin").mkdir(parents=True)
            (base / "bin/dingo-client").write_text("old-bin")
            candidate = root / "candidate-bin"
            candidate.write_text("new-bin-1")

            client = dict(fsname="alayanew", base_dir=str(base), mount_point=str(base / "mnt"))
            variables = dict(
                ansible_connection="local",
                ansible_become=False,
                ansible_python_interpreter=sys.executable,
                dingo_client_upgrade_bin_src=str(candidate),
                dingo_client_mount_check_script=str(checker),
                dingo_client_upgrade_dry_run=False,
                dingo_client_hot_upgrade=True,
                dingo_client_hot_upgrade_helper=str(fake_helper),
            )
            play = [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": variables,
                    "environment": {
                        "PATH": str(fakebin) + ":" + os.environ["PATH"],
                        "SYSTEMD_EVENTS": str(systemd_events),
                    },
                    "tasks": [
                        {
                            "include_tasks": str(REPO / "roles/dingo_client_upgrade/tasks/upgrade_instance.yml"),
                            "vars": {"client_instance": client},
                        }
                    ],
                }
            ]
            play_path = root / "play.yml"
            play_path.write_text(yaml.safe_dump(play))
            env = dict(
                os.environ,
                ANSIBLE_CONFIG=str(REPO / "ansible.cfg"),
                ANSIBLE_LIBRARY=os.pathsep.join((str(library), str(REPO / "library"))),
            )

            # 1. Eligible busy mount -> hot upgrade succeeds, clears .restart-required, NO cold systemctl restart!
            mode_file.write_text("ok\n")
            res_ok = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertEqual((base / "bin/dingo-client").read_text(), "new-bin-1")
            self.assertEqual((base / "bin/dingo-client.bak").read_text(), "old-bin")
            self.assertFalse((base / ".restart-required").exists())
            self.assertFalse(systemd_events.exists())

            # 2. Ineligible (v5.1) -> rejected before handover, preserves .restart-required on busy mount
            candidate.write_text("new-bin-2")
            mode_file.write_text("ineligible\n")
            res_inelig = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_inelig.returncode, 0, res_inelig.stdout + res_inelig.stderr)
            self.assertTrue((base / ".restart-required").exists())
            self.assertFalse(systemd_events.exists())

            # With require_eligible=true, ineligible fails explicitly
            res_strict = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path), "-e", "dingo_client_hot_upgrade_require_eligible=true"],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(res_strict.returncode, 0)

            # 3. Pre-checkpoint kNack -> safe abort, keeps .restart-required
            mode_file.write_text("knack\n")
            res_knack = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_knack.returncode, 0, res_knack.stdout + res_knack.stderr)
            self.assertTrue((base / ".restart-required").exists())

            # 4. Post-checkpoint failure -> MUST fail loudly to halt serial batch rollout!
            mode_file.write_text("post_fail\n")
            res_post_fail = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(res_post_fail.returncode, 0)
            self.assertIn("CRITICAL: Hot upgrade failed after checkpoint", res_post_fail.stdout + res_post_fail.stderr)

    def test_rendered_mount_script_preserves_pid_and_extracts_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "client"
            mnt = root / "mnt"
            logs = root / "logs"
            fakebin = root / "fakebin"
            (base / "bin").mkdir(parents=True)
            mnt.mkdir()
            logs.mkdir()
            fakebin.mkdir()

            # Fake numactl that execs the target binary directly (just like real numactl)
            numactl = fakebin / "numactl"
            numactl.write_text(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  case \"$1\" in --cpunodebind=*|--preferred=*|--membind=*) shift ;; *) break ;; esac\n"
                "done\n"
                "exec \"$@\"\n"
            )
            numactl.chmod(0o755)

            # Fake mountpoint/umount/dingo: when FAKE_MOUNTED=1, any unmount attempt fails loudly
            (fakebin / "mountpoint").write_text(
                "#!/bin/sh\n[ \"${FAKE_MOUNTED:-1}\" = 1 ] && exit 0 || exit 1\n"
            )
            (fakebin / "mountpoint").chmod(0o755)
            (fakebin / "umount").write_text("#!/bin/sh\necho UMOUNT_CALLED >&2\nexit 99\n")
            (fakebin / "umount").chmod(0o755)
            dingo_cli = base / "bin/dingo"
            dingo_cli.write_text(
                "#!/bin/sh\n[ \"${FAKE_MOUNTED:-1}\" = 1 ] && { echo DINGO_CALLED >&2; exit 99; }\nexit 0\n"
            )
            dingo_cli.chmod(0o755)

            pid_record = root / "recorded_pids"
            fake_client = base / "bin/dingo-client"
            fake_client.write_text(
                "#!" + sys.executable + "\n"
                "import os, pathlib, sys, time\n"
                "pid = os.getpid()\n"
                f"pathlib.Path({str(pid_record)!r}).open('a').write(f'{{pid}}\\n')\n"
                f"pathlib.Path({str(mnt / '.stats')!r}).write_text(f'pid : {{pid}}\\n')\n"
                "if os.environ.get('FAKE_SLEEP', '0') != '0':\n"
                "    time.sleep(float(os.environ['FAKE_SLEEP']))\n"
            )
            fake_client.chmod(0o755)

            variables = yaml.safe_load((REPO / "roles/dingo_client/defaults/main.yml").read_text())
            variables.update(
                ansible_connection="local",
                ansible_become=False,
                ansible_python_interpreter=sys.executable,
                dingo_client_base_dir=str(base),
                dingo_client_mount_point=str(mnt),
                dingo_client_log_dir=str(logs),
                dingo_client_ld_preload="",
                dingo_client_pin_cpu=False,
                dingo_client_use_rdma=False,
                dingo_client_mount_check_enabled=False,
                dingo_client_numactl_enabled=True,
                dingo_client_numactl_node_effective="0",
            )
            launcher = base / "dingofs-mount.sh"
            play = [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": variables,
                    "tasks": [
                        {
                            "template": {
                                "src": str(REPO / "roles/dingo_client/templates/dingofs-mount.sh.j2"),
                                "dest": str(launcher),
                                "mode": "0755",
                            }
                        }
                    ],
                }
            ]
            play_path = root / "render.yml"
            play_path.write_text(yaml.safe_dump(play))
            res_render = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=REPO,
                env=dict(os.environ, ANSIBLE_CONFIG=str(REPO / "ansible.cfg")),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_render.returncode, 0, res_render.stdout + res_render.stderr)
            subprocess.run(["/bin/bash", "-n", str(launcher)], check=True)

            # Verify extract_launch_shell_snippet handles run_dingo_client() cleanly
            meta = hotupg.parse_mount_script_metadata(launcher)
            self.assertTrue(meta["supports_handover_spawn"])
            self.assertTrue(meta["supports_handover_exec"])
            self.assertTrue(meta["supports_daemon_pidfile"])
            assign_block, cmd_block = hotupg.extract_launch_shell_snippet(launcher)
            self.assertNotIn("}", [line.strip() for line in cmd_block.splitlines()])
            self.assertNotIn("--handover-spawn", cmd_block)
            extracted = root / "extracted.sh"
            extracted.write_text("#!/usr/bin/env bash\n" + assign_block + "\n" + cmd_block + "\n")
            subprocess.run(["/bin/bash", "-n", str(extracted)], check=True)

            env = dict(os.environ, PATH=str(fakebin) + ":" + os.environ["PATH"])

            # 1. --handover-spawn: printed $! must match the actual dingo-client PID
            pid_record.unlink(missing_ok=True)
            res_spawn = subprocess.run(
                ["/bin/bash", str(launcher), "--handover-spawn"],
                env=dict(env, FAKE_SLEEP="0.3"),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_spawn.returncode, 0, res_spawn.stderr)
            spawned_pid = int(res_spawn.stdout.strip().splitlines()[-1])
            for _ in range(30):
                if pid_record.exists() and pid_record.read_text().strip():
                    break
                import time
                time.sleep(0.05)
            actual_pids = [int(x) for x in pid_record.read_text().splitlines() if x.strip()]
            self.assertEqual(actual_pids, [spawned_pid])

            # 2. --daemon-pidfile: pidfile must match actual dingo-client PID
            pid_record.unlink(missing_ok=True)
            (mnt / ".stats").unlink(missing_ok=True)
            pidfile = root / "mount.pid"
            res_daemon = subprocess.run(
                ["/bin/bash", str(launcher), "--daemon-pidfile", str(pidfile)],
                env=dict(env, FAKE_SLEEP="1.5", FAKE_MOUNTED="0"),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_daemon.returncode, 0, res_daemon.stdout + res_daemon.stderr)
            daemon_pid = int(pidfile.read_text().strip())
            actual_daemon_pids = [int(x) for x in pid_record.read_text().splitlines() if x.strip()]
            self.assertEqual(actual_daemon_pids, [daemon_pid])

            # 3. --handover-exec: execs directly into dingo-client with identical PID and skips umount
            pid_record.unlink(missing_ok=True)
            proc = subprocess.Popen(
                ["/bin/bash", str(launcher), "--handover-exec"],
                env=dict(env, FAKE_SLEEP="0"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, out + err)
            exec_pids = [int(x) for x in pid_record.read_text().splitlines() if x.strip()]
            self.assertEqual(exec_pids, [proc.pid])


class UmountGuardSameUnitTests(unittest.TestCase):
    """Ensure dingofs-umount.sh does not misidentify same-unit child PIDs as successors (#121)."""

    def _render_umount_script(self, root, svc_name="dingofs-mount-alayanew"):
        mnt = root / "mnt"
        mnt.mkdir(exist_ok=True)
        (root / "bin").mkdir(exist_ok=True)
        calls = root / "dingo-calls.log"
        dingo = root / "bin/dingo"
        dingo.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "fs" ] && [ "$2" = "umount" ] && [ "$3" = "--help" ]; then\n'
            '  echo "Usage: dingo fs umount MOUNTPOINT --mdsaddr=ADDR"\n'
            "  exit 0\n"
            "fi\n"
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            "exit 0\n"
        )
        dingo.chmod(0o755)

        fakebin = root / "fakebin"
        fakebin.mkdir(exist_ok=True)
        (fakebin / "mountpoint").write_text("#!/bin/sh\nexit 0\n")
        (fakebin / "mountpoint").chmod(0o755)
        (fakebin / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (fakebin / "timeout").chmod(0o755)

        umount_sh = root / "dingofs-umount.sh"
        variables = yaml.safe_load((REPO / "roles/dingo_client/defaults/main.yml").read_text())
        variables.update(
            ansible_connection="local",
            ansible_become=False,
            ansible_python_interpreter=sys.executable,
            dingo_client_fsname="alayanew",
            dingo_client_service_name=svc_name,
            dingo_client_base_dir=str(root),
            dingo_client_mount_point=str(mnt),
            dingo_client_mds_addrs="10.0.0.1:6900",
        )
        play = [{
            "hosts": "localhost",
            "gather_facts": False,
            "vars": variables,
            "tasks": [{
                "template": {
                    "src": str(REPO / "roles/dingo_client/templates/dingofs-umount.sh.j2"),
                    "dest": str(umount_sh),
                    "mode": "0755",
                }
            }],
        }]
        play_path = root / "render-umount.yml"
        play_path.write_text(yaml.safe_dump(play))
        res = subprocess.run(
            ["ansible-playbook", "-i", "localhost,", str(play_path)],
            cwd=REPO,
            capture_output=True,
            text=True,
            env=dict(os.environ, ANSIBLE_CONFIG=str(REPO / "ansible.cfg")),
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        subprocess.run(["/bin/bash", "-n", str(umount_sh)], check=True)
        return umount_sh, mnt, fakebin, calls

    def _write_proc_pid(self, proc_dir, pid, cgroup_text=None, ppid=None):
        pdir = proc_dir / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        if cgroup_text is not None:
            (pdir / "cgroup").write_text(cgroup_text)
        if ppid is not None:
            (pdir / "status").write_text(f"Name:\tdingo-client\nPPid:\t{ppid}\n")

    def test_rendered_umount_guard_cgroup_and_ppid_cases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            umount_sh, mnt, fakebin, calls = self._render_umount_script(root)
            runtime_dir = root / "run"
            runtime_dir.mkdir()

            # Spawn a live child process so `kill -0 "$_stats_pid"` succeeds reliably on macOS & Linux.
            sleeper = subprocess.Popen(["/bin/sleep", "30"])
            self.addCleanup(lambda: (sleeper.terminate(), sleeper.wait(timeout=5)))
            child_pid = sleeper.pid
            wrapper_pid = os.getpid()
            (mnt / ".stats").write_text(f"pid: {child_pid}\n")

            base_env = dict(
                os.environ,
                PATH=str(fakebin) + ":" + os.environ["PATH"],
                MAINPID=str(wrapper_pid),
                DINGOFS_RUNTIME_DIR=str(runtime_dir),
            )

            # Case 1: cgroup v2 — child dingo-client in same service cgroup MUST unmount
            proc1 = root / "proc1"
            self._write_proc_pid(proc1, wrapper_pid, "0::/system.slice/dingofs-mount-alayanew.service\n")
            self._write_proc_pid(proc1, child_pid, "0::/system.slice/dingofs-mount-alayanew.service\n")
            calls.unlink(missing_ok=True)
            r1 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc1)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertNotIn("successor PID", r1.stdout)
            self.assertIn(f"fs umount {mnt} --mdsaddr=10.0.0.1:6900", calls.read_text())

            # Case 2: hybrid cgroup (0::/ + name=systemd:/system.slice/...) — same unit MUST unmount
            proc2 = root / "proc2"
            hybrid_cg = "1:name=systemd:/system.slice/dingofs-mount-alayanew.service\n0::/\n"
            self._write_proc_pid(proc2, wrapper_pid, hybrid_cg)
            self._write_proc_pid(proc2, child_pid, hybrid_cg)
            calls.unlink(missing_ok=True)
            r2 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc2)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertIn(f"fs umount {mnt} --mdsaddr=10.0.0.1:6900", calls.read_text())

            # Case 3: external handover bridge cgroup — MUST skip unmount
            proc3 = root / "proc3"
            self._write_proc_pid(proc3, wrapper_pid, "0::/system.slice/dingofs-mount-alayanew.service\n")
            self._write_proc_pid(proc3, child_pid, "0::/system.slice/dingofs-handover-alayanew-9999.service\n")
            calls.unlink(missing_ok=True)
            r3 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc3)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            self.assertIn(f"already served by successor PID {child_pid}", r3.stdout)
            self.assertFalse(calls.exists())

            # Case 4: no cgroup files, grandchild of MAINPID via /proc/<pid>/status PPid — MUST unmount
            proc4 = root / "proc4"
            mid_pid = 999991
            self._write_proc_pid(proc4, child_pid, ppid=mid_pid)
            self._write_proc_pid(proc4, mid_pid, ppid=wrapper_pid)
            calls.unlink(missing_ok=True)
            r4 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc4)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
            self.assertIn(f"fs umount {mnt} --mdsaddr=10.0.0.1:6900", calls.read_text())

            # Case 5: no cgroup files, unrelated PID (PPid=1) — MUST skip unmount
            proc5 = root / "proc5"
            self._write_proc_pid(proc5, child_pid, ppid=1)
            calls.unlink(missing_ok=True)
            r5 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc5)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r5.returncode, 0, r5.stdout + r5.stderr)
            self.assertIn(f"already served by successor PID {child_pid}", r5.stdout)
            self.assertFalse(calls.exists())

            # Case 6: active handover lockfile — MUST skip unmount even in same cgroup
            lockfile = runtime_dir / "handover-dingofs-mount-alayanew.lock"
            lockfile.write_text("{}\n")
            calls.unlink(missing_ok=True)
            r6 = subprocess.run(
                ["/bin/bash", str(umount_sh)],
                env=dict(base_env, DINGOFS_PROC_DIR=str(proc1)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r6.returncode, 0, r6.stdout + r6.stderr)
            self.assertIn("Hot-upgrade handover active", r6.stdout)
            self.assertFalse(calls.exists())

    def test_ensure_umount_guard_injects_and_upgrades_v1_to_v2(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mnt = root / "mnt"
            mnt.mkdir()
            run_dir = root / "run"
            run_dir.mkdir()
            calls = root / "umount-called"
            umounter = root / "dingofs-umount.sh"

            # 1. Inject into legacy script with no guard
            umounter.write_text(f'#!/usr/bin/env bash\necho unmounted > "{calls}"\n')
            umounter.chmod(0o755)
            hotupg.ensure_umount_guard("dingofs-mount-alayanew.service", root, str(mnt), runtime_dir=run_dir)
            text1 = umounter.read_text()
            self.assertIn("DINGOFS_HOT_UPGRADE_GUARD_V2", text1)
            self.assertIn("_dingo_pid_in_same_unit", text1)
            subprocess.run(["/bin/bash", "-n", str(umounter)], check=True)

            # 2. Upgrade an older V1 guard in-place to V2 and verify idempotency
            lockfile = hotupg.handover_lock_path("dingofs-mount-alayanew.service", runtime_dir=run_dir)
            umounter.write_text(
                "#!/usr/bin/env bash\n"
                "# DINGOFS_HOT_UPGRADE_GUARD\n"
                f'if [ -f "{lockfile}" ]; then\n'
                f'    echo "Hot-upgrade handover active ({lockfile}); skipping ExecStop unmount."\n'
                "    exit 0\n"
                "fi\n"
                f'if [ -n "${{MAINPID:-}}" ] && [ -r "{mnt}/.stats" ]; then\n'
                f'    _stats_pid=$(timeout 2 awk -F: \'/^pid *:/{{gsub(/ /,"",$2); print $2; exit}}\' "{mnt}/.stats" 2>/dev/null || true)\n'
                '    if [ -n "${_stats_pid}" ] && [ "${_stats_pid}" != "${MAINPID}" ] && kill -0 "${_stats_pid}" 2>/dev/null; then\n'
                f'        echo "Mount {mnt} already served by successor PID ${{_stats_pid}}; skipping unmount."\n'
                "        exit 0\n"
                "    fi\n"
                "fi\n"
                f'echo unmounted > "{calls}"\n'
            )
            hotupg.ensure_umount_guard("dingofs-mount-alayanew.service", root, str(mnt), runtime_dir=run_dir)
            text2 = umounter.read_text()
            self.assertIn("DINGOFS_HOT_UPGRADE_GUARD_V2", text2)
            self.assertEqual(text2.count("# DINGOFS_HOT_UPGRADE_GUARD\n"), 1)
            subprocess.run(["/bin/bash", "-n", str(umounter)], check=True)

            # Idempotent second call
            hotupg.ensure_umount_guard("dingofs-mount-alayanew.service", root, str(mnt), runtime_dir=run_dir)
            self.assertEqual(umounter.read_text(), text2)

            # Behavioral check on upgraded script: same-unit child unmounts, external bridge skips
            fakebin = root / "fakebin"
            fakebin.mkdir()
            (fakebin / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (fakebin / "timeout").chmod(0o755)
            sleeper = subprocess.Popen(["/bin/sleep", "30"])
            self.addCleanup(lambda: (sleeper.terminate(), sleeper.wait(timeout=5)))
            (mnt / ".stats").write_text(f"pid: {sleeper.pid}\n")

            proc_same = root / "proc_same"
            self._write_proc_pid(proc_same, os.getpid(), "0::/system.slice/dingofs-mount-alayanew.service\n")
            self._write_proc_pid(proc_same, sleeper.pid, "0::/system.slice/dingofs-mount-alayanew.service\n")
            env = dict(os.environ, PATH=str(fakebin) + ":" + os.environ["PATH"], MAINPID=str(os.getpid()))
            calls.unlink(missing_ok=True)
            res_same = subprocess.run(
                ["/bin/bash", str(umounter)],
                env=dict(env, DINGOFS_PROC_DIR=str(proc_same)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res_same.returncode, 0, res_same.stdout + res_same.stderr)
            self.assertTrue(calls.exists())

            proc_ext = root / "proc_ext"
            self._write_proc_pid(proc_ext, os.getpid(), "0::/system.slice/dingofs-mount-alayanew.service\n")
            self._write_proc_pid(proc_ext, sleeper.pid, "0::/system.slice/dingofs-handover-alayanew-1234.service\n")
            calls.unlink(missing_ok=True)
            res_ext = subprocess.run(
                ["/bin/bash", str(umounter)],
                env=dict(env, DINGOFS_PROC_DIR=str(proc_ext)),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res_ext.returncode, 0, res_ext.stdout + res_ext.stderr)
            self.assertFalse(calls.exists())
            self.assertIn(f"already served by successor PID {sleeper.pid}", res_ext.stdout)


if __name__ == "__main__":
    unittest.main()
