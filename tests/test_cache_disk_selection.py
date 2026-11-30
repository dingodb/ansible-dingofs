"""Cache disk selection must count each filesystem once and weight by capacity."""
import builtins
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "roles/dingo_cache/tasks/main.yml"
DEFAULTS = REPO / "roles/dingo_cache/defaults/main.yml"
TEMPLATE = REPO / "roles/dingo_cache/templates/dingo-cache.conf.j2"
GROUP_VARS = REPO / "inventory/group_vars/all.yml"
TASK_NAME = "Measure mounts and select uniform cache disk set"
WEIGHT_TASK_NAMES = (
    "Validate dingo-cache weight configuration",
    "Use selected uniform cache dirs (single cache_size_mb applies to all)",
    "Validate effective dingo-cache group weight",
    "Log cache disk selection summary",
)
SUBDIR = "dingofs/dingo-cache-v5.2"
DISK_BYTES = 7_000_000_000_000  # ~6.4 TiB, above the 1000 GB floor


def _selection_source(mounts, exclude_prefixes, data_prefix, log_prefix, ratio=0.5):
    tasks = yaml.safe_load(TASKS.read_text())
    task = next(t for t in tasks if t.get("name") == TASK_NAME)
    rendered = jinja2.Template(task["shell"]).render(
        discovered_mounts={"stdout_lines": mounts},
        dingo_cache_min_disk_gb=1000,
        dingo_cache_disk_usage_ratio=ratio,
        dingo_cache_data_subdir=SUBDIR,
        dingo_cache_log_subdir="dingofs/logs/dingo-cache-v5.2",
        _dingo_cache_log_prefix=log_prefix,
        _dingo_cache_data_prefix=data_prefix,
        hostvars={"host": {}},
        inventory_hostname="host",
        dingo_cache_exclude_mount_prefixes=exclude_prefixes,
    )
    return rendered.split("<<'PYEOF'\n", 1)[1].rsplit("\nPYEOF", 1)[0]


def select(mounts, devices, exclude_prefixes=("/var/lib/kubelet/",),
           data_prefix="/mnt/disk", log_prefix="/mnt/aux", mountinfo="",
           disk_bytes=DISK_BYTES, ratio=0.5):
    """Run the role's embedded selector against a synthetic filesystem table."""
    if isinstance(disk_bytes, dict):
        fixture = {path: (devices[path], disk_bytes[path]) for path in mounts}
    else:
        fixture = {path: (devices[path], disk_bytes) for path in mounts}

    def fake_stat(path):
        return types.SimpleNamespace(st_dev=fixture[str(path)][0])

    def fake_statvfs(path):
        return types.SimpleNamespace(f_blocks=fixture[str(path)][1], f_frsize=1)

    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/self/mountinfo":
            return io.StringIO(mountinfo)
        return real_open(path, *args, **kwargs)

    stream = io.StringIO()
    namespace = {"__name__": "fixture"}
    source = _selection_source(
        mounts, exclude_prefixes, data_prefix, log_prefix, ratio=ratio)
    with patch("os.stat", side_effect=fake_stat), \
            patch("os.statvfs", side_effect=fake_statvfs), \
            patch("builtins.open", side_effect=fake_open), \
            contextlib.redirect_stdout(stream):
        exec(compile(source, str(TASKS), "exec"), namespace)
    line = [row for row in stream.getvalue().splitlines() if row.startswith("JSON=")][-1]
    return json.loads(line[len("JSON="):])


class CacheDiskSelectionTests(unittest.TestCase):
    def test_kubelet_volume_subpaths_are_not_counted_as_disks(self):
        # One LVM volume is mounted at /mnt/disk2 AND at kubelet volume-subpath
        # mounts; only the canonical /mnt/disk2 mount may become a cache disk.
        disks = {"/mnt/disk%d" % i: i for i in range(1, 8)}
        kubelet = {
            "/var/lib/kubelet/pods/pod-1/volume-subpaths/rootcache-volume/main/%d" % i: 2
            for i in range(5, 10)
        }
        result = select(list(disks) + list(kubelet), {**disks, **kubelet})
        self.assertEqual(result["count"], 7)
        self.assertEqual(result["dirs"], ["/mnt/disk%d/%s" % (i, SUBDIR) for i in range(1, 8)])
        self.assertFalse(any("/var/lib/kubelet" in d for d in result["dirs"]))
        self.assertEqual(len(result["ignored"]), 5)

    def test_runtime_mount_is_excluded_even_when_it_is_the_only_mount(self):
        only = "/var/lib/kubelet/pods/pod-1/volume-subpaths/rootcache-volume/main/0"
        result = select(["/mnt/disk1", only], {"/mnt/disk1": 1, only: 2})
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["dirs"], ["/mnt/disk1/" + SUBDIR])
        self.assertFalse(any("/var/lib/kubelet" in d for d in result["dirs"]))

    def test_same_filesystem_is_selected_once_preferring_data_prefix(self):
        mounts = ["/data/bind-of-disk2", "/mnt/disk2"]
        result = select(mounts, {"/data/bind-of-disk2": 2, "/mnt/disk2": 2})
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["dirs"], ["/mnt/disk2/" + SUBDIR])
        self.assertTrue(any("/data/bind-of-disk2" in entry for entry in result["ignored"]))

    def test_null_exclude_prefixes_is_treated_as_empty(self):
        disks = {"/mnt/disk1": 1}
        result = select(["/mnt/disk1"], disks, exclude_prefixes=None)
        self.assertEqual(result["dirs"], ["/mnt/disk1/" + SUBDIR])

    def test_scalar_exclude_prefixes_fails_loudly(self):
        with self.assertRaises(SystemExit) as raised:
            select(["/mnt/disk1"], {"/mnt/disk1": 1},
                   exclude_prefixes="/var/lib/kubelet/")
        self.assertIn("must be a LIST", str(raised.exception))

    def test_empty_data_prefix_prefers_primary_mount_over_bind(self):
        # /mnt/disk2 is the filesystem's primary mount; /data/app binds a
        # subdirectory of it. With no data prefix the primary mount must win.
        mounts = ["/data/app", "/mnt/disk2"]
        mountinfo = (
            "36 25 259:2 / /mnt/disk2 rw,relatime - xfs /dev/mapper/dingo_cache_2-lv rw\n"
            "37 25 259:2 /app /data/app rw,relatime - xfs /dev/mapper/dingo_cache_2-lv rw\n"
        )
        result = select(mounts, {"/data/app": 2, "/mnt/disk2": 2},
                        data_prefix="", log_prefix="", mountinfo=mountinfo)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["dirs"], ["/mnt/disk2/" + SUBDIR])

    def test_total_size_mb_tracks_count_and_ratio(self):
        disk_3t5 = 1830519 * 1024 * 1024 * 2  # ~3.5 TiB where 50% == 1830519 MiB
        for count, ratio in [(2, 0.5), (3, 0.5), (3, 0.8)]:
            with self.subTest(count=count, ratio=ratio):
                disks = {"/mnt/disk%d" % i: i for i in range(1, count + 1)}
                result = select(list(disks), disks, disk_bytes=disk_3t5, ratio=ratio)
                self.assertEqual(result["count"], count)
                self.assertEqual(result["total_size_mb"], result["count"] * result["size_mb"])


@unittest.skipUnless(shutil.which("ansible-playbook"), "requires Ansible")
class CacheGroupWeightTests(unittest.TestCase):
    """Execute actual dingo_cache weight validation, computation, and conf rendering."""

    @classmethod
    def setUpClass(cls):
        cls.role_tasks = yaml.safe_load(TASKS.read_text())
        cls.extracted_tasks = [
            next(t for t in cls.role_tasks if t.get("name") == name)
            for name in WEIGHT_TASK_NAMES
        ]
        cls.defaults = yaml.safe_load(DEFAULTS.read_text())

    def _base_vars(self):
        data = dict(self.defaults)
        data.update(
            dingo_cache_config_id="test-cache-01",
            dingo_cache_listen_ip="192.168.0.10",
            dingo_cache_mds_addrs="192.168.0.16:16900",
            dingo_cache_rdma_device="mlx5_0",
            dingo_cache_cpuset_effective="0-7",
            disk_selection={"rc": 0, "failed": False},
        )
        return data

    def _sel(self, count, size_mb, total_size_mb=None):
        if total_size_mb is None:
            total_size_mb = count * size_mb
        return {
            "dirs": ["/mnt/disk%d/%s" % (i, SUBDIR) for i in range(1, max(1, count) + 1)],
            "count": count,
            "size_mb": size_mb,
            "total_size_mb": total_size_mb,
            "skipped": [],
            "ignored": [],
            "log_dir": "/mnt/aux/dingofs/logs/dingo-cache-v5.2",
            "log_warn": "",
        }

    def _run_weight_play(self, host_entries, extra_vars=None):
        with tempfile.TemporaryDirectory(prefix="cache-weight-") as directory:
            tmp = Path(directory)
            hosts = {}
            for name, host_vars in host_entries.items():
                entry = dict(
                    host_vars,
                    ansible_connection="local",
                    ansible_become=False,
                    ansible_python_interpreter=sys.executable,
                    rendered_conf=str(tmp / ("%s.conf" % name)),
                )
                hosts[name] = entry

            inventory = {"all": {"vars": self._base_vars(), "hosts": hosts}}
            inv_path = tmp / "hosts.yml"
            inv_path.write_text(yaml.safe_dump(inventory))

            render_task = {
                "name": "Render dingo-cache.conf",
                "template": {
                    "src": str(TEMPLATE),
                    "dest": "{{ rendered_conf }}",
                },
                "when": "_render_conf | default(true) | bool",
            }
            play_path = tmp / "play.yml"
            play_path.write_text(yaml.safe_dump([{
                "hosts": "all",
                "gather_facts": False,
                "tasks": self.extracted_tasks + [render_task],
            }]))

            cmd = ["ansible-playbook", "-i", str(inv_path), str(play_path)]
            if extra_vars:
                for k, v in extra_vars.items():
                    cmd.extend(["-e", "%s=%s" % (k, v)])

            proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=60)
            confs = {
                name: (tmp / ("%s.conf" % name)).read_text()
                for name in host_entries
                if (tmp / ("%s.conf" % name)).exists()
            }
            return proc, confs

    def test_defaults_and_group_vars_enable_capacity_mode_100gb_unit(self):
        group_vars = yaml.safe_load(GROUP_VARS.read_text())
        for data in (self.defaults, group_vars):
            self.assertEqual(data["dingo_cache_weight_mode"], "capacity")
            self.assertEqual(data["dingo_cache_weight_unit_gb"], 100)
            self.assertEqual(data["dingo_cache_group_weight"], 100)
        self.assertEqual(self.defaults["dingo_cache_weight_per_disk"], 20)

    def test_weight_modes_rounding_jitter_and_template_rendering(self):
        cases = {
            # Default capacity mode (unit_gb=100) across real disk specs & ratios
            "cap_2x3t5_50": ({"_cache_sel": self._sel(2, 1830519)}, 36),
            "cap_3x3t5_50": ({"_cache_sel": self._sel(3, 1830519)}, 54),
            "cap_3x3t5_80": ({"_cache_sel": self._sel(3, 2928830)}, 86),
            "cap_2x1t9_50": ({"_cache_sel": self._sel(2, 972800)}, 19),
            "cap_4x7t0_80": ({"_cache_sel": self._sel(4, 5734400)}, 224),
            # Half-up rounding & small-capacity floor=1
            "cap_round_half_up_150g": ({"_cache_sel": self._sel(1, 153600)}, 2),
            "cap_round_half_up_250g": ({"_cache_sel": self._sel(1, 256000)}, 3),
            "cap_floor_10g": ({"_cache_sel": self._sel(1, 10240)}, 1),
            "cap_floor_0mb": ({"_cache_sel": self._sel(1, 0, total_size_mb=0)}, 1),
            # statvfs minor variance immunity at 100 GiB/unit (3574 / 3575 / 3576 GiB -> 36)
            "cap_jitter_low": ({"_cache_sel": self._sel(2, 1829888)}, 36),
            "cap_jitter_high": ({"_cache_sel": self._sel(2, 1830912)}, 36),
            # Fallback when total_size_mb key is absent in legacy _cache_sel payloads
            "cap_no_total_key": (
                {"_cache_sel": {k: v for k, v in self._sel(3, 1830519).items() if k != "total_size_mb"}},
                54,
            ),
            # Tunable unit_gb
            "cap_unit10_2x3t5": (
                {"dingo_cache_weight_unit_gb": 10, "_cache_sel": self._sel(2, 1830519)},
                358,
            ),
            "cap_unit1_3x3t5": (
                {"dingo_cache_weight_unit_gb": 1, "_cache_sel": self._sel(3, 1830519)},
                5363,
            ),
            # Legacy disk_count mode
            "legacy_2disk": (
                {"dingo_cache_weight_mode": "disk_count", "_cache_sel": self._sel(2, 1830519)},
                40,
            ),
            "legacy_3disk_custom": (
                {
                    "dingo_cache_weight_mode": "disk_count",
                    "dingo_cache_weight_per_disk": 15,
                    "_cache_sel": self._sel(3, 1830519),
                },
                45,
            ),
            # Static pinned mode
            "static_pin": (
                {
                    "dingo_cache_weight_mode": "static",
                    "dingo_cache_group_weight": 128,
                    "_cache_sel": self._sel(3, 2928830),
                },
                128,
            ),
        }
        host_entries = {name: payload for name, (payload, _) in cases.items()}
        proc, confs = self._run_weight_play(host_entries)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name, (_, expected_weight) in cases.items():
            with self.subTest(case=name, expected=expected_weight):
                lines = confs[name].splitlines()
                self.assertIn("--group_weight=%d" % expected_weight, lines)

    def test_cli_extra_vars_string_overrides(self):
        for unit_str, size_mb, expected in [("10", 1830519, 358), ("1", 1830519, 3575)]:
            with self.subTest(unit_str=unit_str):
                proc, confs = self._run_weight_play(
                    {"cli_host": {"_cache_sel": self._sel(2, size_mb)}},
                    extra_vars={"dingo_cache_weight_unit_gb": unit_str},
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("--group_weight=%d" % expected, confs["cli_host"].splitlines())

    def test_invalid_weight_configuration_fails_fast(self):
        invalid_cases = [
            ("bad_mode", {"dingo_cache_weight_mode": "invalid"}),
            ("cap_unit_zero", {"dingo_cache_weight_mode": "capacity", "dingo_cache_weight_unit_gb": 0}),
            ("cap_unit_neg", {"dingo_cache_weight_mode": "capacity", "dingo_cache_weight_unit_gb": -10}),
            ("cap_unit_float", {"dingo_cache_weight_mode": "capacity", "dingo_cache_weight_unit_gb": "1.5"}),
            ("cap_unit_alpha", {"dingo_cache_weight_mode": "capacity", "dingo_cache_weight_unit_gb": "abc"}),
            ("disk_per_zero", {"dingo_cache_weight_mode": "disk_count", "dingo_cache_weight_per_disk": 0}),
            ("static_zero", {"dingo_cache_weight_mode": "static", "dingo_cache_group_weight": 0}),
            ("static_uint32_overflow", {"dingo_cache_weight_mode": "static", "dingo_cache_group_weight": 4294967296}),
        ]
        for label, bad_vars in invalid_cases:
            with self.subTest(label=label):
                payload = dict(bad_vars)
                payload.update({
                    "_cache_sel": self._sel(2, 1830519),
                    "_render_conf": False,
                })
                proc, _ = self._run_weight_play({"bad_host": payload})
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
