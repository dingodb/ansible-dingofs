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


if __name__ == "__main__":
    unittest.main()
