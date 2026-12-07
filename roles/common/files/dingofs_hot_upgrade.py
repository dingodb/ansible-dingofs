#!/usr/bin/env python3
"""Zero-downtime FUSE fd-handover hot-upgrade controller for v5.2+ dingo-client.

Exit codes:
  0  - completed (for `upgrade` / `reload`) or eligible (for `preflight`)
  3  - pre-flight gate rejected before touching UDS or signaling old process
  10 - handover aborted before checkpoint (e.g. kNack / drain timeout); old
       process verified still alive and serving on the same FUSE superblock
  20 - post-checkpoint or unrecoverable failure; diagnostic state preserved
  2  - usage / invocation error
"""
import argparse
import errno
import fcntl
import json
import mmap
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_INELIGIBLE = 3
EXIT_ABORTED_OLD_SERVING = 10
EXIT_POST_CHECKPOINT_FAILED = 20

DEFAULT_RUNTIME_DIR = Path("/run/dingofs")
DEFAULT_LIBEXEC_PATH = Path("/usr/local/libexec/dingofs/dingofs_hot_upgrade.py")

VERSION_SERIES_RE = re.compile(r"\bv([0-9]+\.[0-9]+)\b")
SHELL_ASSIGN_RE = re.compile(r'^(?:export\s+)?([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"\s*$')

# ELF markers proving controlled-drain + atomic state-file protocol (v5.2.0+).
REQUIRED_HOTUPGRADE_MARKERS = (
    b"fuse_hotupgrade_drain_timeout_ms",
    b"dingo-client-state.json",
)
# ELF marker proving the candidate binary safely signals legacy sigwait(SIGHUP)
# v5.2 builds (e.g. v5.2.0 / v5.2-955d5b0) via tgkill instead of hitting
# pre-main threads (bvar_sampler) with libfuse's SIGHUP exit_handler.
LEGACY_SIGWAIT_SAFE_MARKER = b"send tgkill SIGHUP to legacy sigwait thread"

# Linux syscall numbers for rt_sigtimedwait by machine architecture.
RT_SIGTIMEDWAIT_NR = {
    "x86_64": 128,
    "aarch64": 137,
}

# Margin for /proc/stat integer-second btime quantization in dingofs_client_runtime.
BTIME_QUANTIZATION_NS = 1_200_000_000


def run_cmd(argv, timeout=10, env=None):
    merged_env = dict(os.environ, LC_ALL="C", SYSTEMD_PAGER="cat")
    if env:
        merged_env.update(env)
    return subprocess.run(
        [str(a) for a in argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=merged_env,
    )


def normalize_unit(unit):
    unit = unit.strip()
    if not unit.endswith(".service"):
        unit += ".service"
    return unit


def unit_stem(unit):
    unit = normalize_unit(unit)
    return unit[: -len(".service")]


def pidfile_path(unit, runtime_dir=DEFAULT_RUNTIME_DIR):
    return Path(runtime_dir) / (unit_stem(unit) + ".pid")


def handover_lock_path(unit, runtime_dir=DEFAULT_RUNTIME_DIR):
    return Path(runtime_dir) / ("handover-" + unit_stem(unit) + ".lock")


def allow_start_handover_path(unit, runtime_dir=DEFAULT_RUNTIME_DIR):
    return Path(runtime_dir) / ("allow-start-handover-" + unit_stem(unit))


def atomic_write_text(path, content, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    selinux_ctx = None
    if hasattr(os, "getxattr") and path.exists():
        try:
            selinux_ctx = os.getxattr(path, "security.selinux", follow_symlinks=False)
        except OSError:
            selinux_ctx = None
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        if selinux_ctx is not None and hasattr(os, "setxattr"):
            try:
                os.setxattr(tmp, "security.selinux", selinux_ctx, follow_symlinks=False)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def process_alive(pid):
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def probe_mount_bounded(mount_point, timeout=3.0):
    """Stat mount_point, statvfs it, and read .stats in a bounded child process."""
    code = r"""
import json, os, sys
mp = sys.argv[1]
st = os.stat(mp)
sv = os.statvfs(mp)
stats_path = os.path.join(mp, ".stats")
stats_text = ""
if os.path.exists(stats_path):
    with open(stats_path, "r", encoding="utf-8", errors="replace") as f:
        stats_text = f.read()
print(json.dumps({
    "st_dev": st.st_dev,
    "st_ino": st.st_ino,
    "f_blocks": sv.f_blocks,
    "stats_text": stats_text,
}))
"""
    try:
        res = run_cmd([sys.executable, "-c", code, str(mount_point)], timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "mount_probe_timeout"
    if res.returncode != 0:
        return None, f"mount_probe_error: {res.stderr.strip() or res.stdout.strip()}"
    try:
        return json.loads(res.stdout), None
    except ValueError as exc:
        return None, f"mount_probe_json_error: {exc}"


def parse_stats_map(stats_text):
    result = {}
    for line in stats_text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key:
            result[key] = value
    return result


def parse_stats_identity(stats_map):
    pid = None
    if "pid" in stats_map:
        try:
            pid = int(stats_map["pid"])
        except ValueError:
            pid = None
    comm_path = stats_map.get("fd_comm_path", "").strip().strip('"')
    version = stats_map.get("dingo_version", "").strip().strip('"')
    proto_ver = None
    if "dingo_hotupgrade_protocol_version" in stats_map:
        try:
            proto_ver = int(stats_map["dingo_hotupgrade_protocol_version"])
        except ValueError:
            proto_ver = None
    return pid, comm_path, version, proto_ver


def kernel_mount_record(mount_point, fsname, runner=run_cmd):
    res = runner(
        [
            "findmnt",
            "--kernel",
            "--nocanonicalize",
            "--json",
            "--output",
            "ID,FSTYPE,SOURCE",
            "--mountpoint",
            str(mount_point),
        ],
        timeout=5,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None, "mount_not_found"
    try:
        payload = json.loads(res.stdout)
    except ValueError:
        return None, "findmnt_invalid_json"
    rows = payload.get("filesystems") or []
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return None, "mount_ambiguous_or_missing"
    row = rows[0]
    fstype = row.get("fstype", "")
    source = row.get("source", "")
    if not (fstype == "fuse" or fstype.startswith("fuse.")):
        return None, f"unexpected_fstype:{fstype}"
    if source != f"DingoFS:{fsname}":
        return None, f"unexpected_source:{source}"
    return row, None


def binary_has_markers(binary_path, markers):
    try:
        with open(binary_path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size == 0:
                return False
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                return all(mm.find(marker) >= 0 for marker in markers)
    except OSError:
        return False


def build_lib_env(binary_path, extra_lib_dirs=()):
    lib_dirs = []
    for candidate in extra_lib_dirs:
        if candidate and Path(candidate).is_dir():
            lib_dirs.append(str(candidate))
    for path_obj in (Path(binary_path),):
        for resolved in (path_obj,):
            try:
                real = resolved.resolve()
            except OSError:
                real = resolved
            for parent_cand in (resolved.parent.parent / "lib", real.parent.parent / "lib"):
                if parent_cand.is_dir() and str(parent_cand) not in lib_dirs:
                    lib_dirs.append(str(parent_cand))
    if not lib_dirs:
        return None
    cur = os.environ.get("LD_LIBRARY_PATH", "")
    combined = ":".join(lib_dirs + ([cur] if cur else []))
    return {"LD_LIBRARY_PATH": combined}


def query_binary_version(binary_path, runner=run_cmd, extra_lib_dirs=()):
    try:
        lib_env = build_lib_env(binary_path, extra_lib_dirs=extra_lib_dirs)
        res = runner([str(binary_path), "--version"], timeout=5, env=lib_env)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    for line in combined.splitlines():
        line = line.strip()
        if not line:
            continue
        match = VERSION_SERIES_RE.search(line)
        if match:
            return line[:160], "v" + match.group(1)
    return None, None


def parse_series_tuple(series):
    if not series or not series.startswith("v"):
        return None
    parts = series[1:].split(".")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0]), int(parts[1])


def old_has_unsafe_legacy_sigwait(old_pid, proto_ver=None, proc=Path("/proc")):
    """Return True if old_pid uses legacy SIGHUP/sigwait handover instead of UDS-driven handover."""
    if proto_ver is not None and proto_ver >= 1:
        return False
    arch = os.uname().machine
    sigwait_nr = RT_SIGTIMEDWAIT_NR.get(arch)
    task_dir = proc / str(old_pid) / "task"
    if not task_dir.is_dir():
        return False
    has_sigwait = False
    sighup_ignored = False
    for status_candidate in (proc / str(old_pid) / "status", task_dir / str(old_pid) / "status"):
        try:
            for line in status_candidate.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("SigIgn:"):
                    if (int(line.split()[1], 16) & 0x1) != 0:
                        sighup_ignored = True
                    break
            if sighup_ignored:
                break
        except (OSError, ValueError, IndexError):
            pass
    for entry in task_dir.iterdir():
        if not entry.name.isdigit():
            continue
        if sigwait_nr is not None:
            try:
                sc = (entry / "syscall").read_text(encoding="utf-8", errors="replace").split()
                if sc and int(sc[0]) == sigwait_nr:
                    has_sigwait = True
                    break
            except (OSError, ValueError):
                pass
    if has_sigwait:
        return True
    if sighup_ignored:
        return False
    return proto_ver is None


def normalize_subdir(subdir):
    if not subdir:
        return "/"
    norm = posixpath.normpath("/" + subdir.lstrip("/"))
    return "/" if norm == "//" else norm


def parse_proc_cmdline_and_env(pid, proc=Path("/proc")):
    base = proc / str(pid)
    raw_cmd = (base / "cmdline").read_bytes().split(b"\0")
    argv = [item.decode("utf-8", "replace") for item in raw_cmd if item]
    raw_env = (base / "environ").read_bytes().split(b"\0")
    env = {}
    for item in raw_env:
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    meta_url = None
    mount_point = None
    flags = {}
    for token in argv[1:]:
        if token.startswith("-"):
            stripped = token.lstrip("-")
            if "=" in stripped:
                fk, fv = stripped.split("=", 1)
                flags[fk] = fv
            else:
                flags[stripped] = "true"
        elif meta_url is None and "://" in token:
            meta_url = token
        elif meta_url is not None and mount_point is None:
            mount_point = token
    return {"argv": argv, "env": env, "meta_url": meta_url, "mount_point": mount_point, "flags": flags}


def parse_meta_url(meta_url):
    if not meta_url or "://" not in meta_url:
        return None, None, None
    scheme, rest = meta_url.split("://", 1)
    if "/" not in rest:
        return scheme, rest, ""
    addrs, fsname = rest.rsplit("/", 1)
    return scheme, addrs, fsname


def parse_mount_script_metadata(launcher_path):
    text = Path(launcher_path).read_text(encoding="utf-8", errors="replace")
    vars_map = {}
    for line in text.splitlines():
        match = SHELL_ASSIGN_RE.match(line.strip())
        if match:
            vars_map[match.group(1)] = match.group(2)

    def extract_int_flag(flag_name, default_val=0):
        m = re.search(rf"--{re.escape(flag_name)}=([0-9]+)", text)
        return int(m.group(1)) if m else default_val

    subdir_match = re.search(r"--fuse_subdir=([^\s\\]+)", text)
    cache_store_match = re.search(r"--cache_store=([^\s\\]+)", text)
    pool_mb = (
        extract_int_flag("vfs_read_buffer_total_mb", 256)
        + extract_int_flag("vfs_write_buffer_total_mb", 256)
        + extract_int_flag("vfs_compact_buffer_total_mb", 128)
        + extract_int_flag("buffer_pool_mb", 0)
    )
    return {
        "vars": vars_map,
        "subdir": normalize_subdir(subdir_match.group(1) if subdir_match else "/"),
        "cache_store": cache_store_match.group(1) if cache_store_match else "none",
        "pool_mb": pool_mb,
        "supports_handover_spawn": "--handover-spawn" in text,
        "supports_handover_exec": "--handover-exec" in text,
        "supports_daemon_pidfile": "--daemon-pidfile" in text,
    }


def read_mem_available_mb(proc=Path("/proc")):
    try:
        for line in (proc / "meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                kb = int(line.split()[1])
                return kb // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def parse_systemd_environment(raw_env):
    env_map = {}
    if not raw_env:
        return env_map
    for token in raw_env.split():
        token = token.strip().strip('"')
        if "=" in token:
            k, v = token.split("=", 1)
            env_map[k] = v
    return env_map


def systemd_unit_props(unit, runner=run_cmd):
    unit = normalize_unit(unit)
    res = runner(
        [
            "systemctl",
            "show",
            "--property=Type,ActiveState,SubState,MainPID,LoadState,FragmentPath,Environment",
            "--",
            unit,
        ],
        timeout=10,
    )
    if res.returncode != 0:
        return None
    props = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k] = v
    return props


def preflight(
    *,
    unit,
    base_dir,
    mount_point,
    fsname,
    mds_addrs="",
    min_free_mb=0,
    candidate_bin_override="",
    allow_reloading=False,
    proc=Path("/proc"),
    runner=run_cmd,
    mount_prober=probe_mount_bounded,
):
    unit = normalize_unit(unit)
    base_dir = Path(base_dir)
    mount_point = os.path.normpath(str(mount_point))
    candidate_bin = Path(candidate_bin_override) if candidate_bin_override else (base_dir / "bin/dingo-client")
    dingo_cli = base_dir / "bin/dingo"
    launcher = base_dir / "dingofs-mount.sh"

    report = {
        "eligible": False,
        "status": "ineligible",
        "reason": "unknown",
        "unit": unit,
        "mount_point": mount_point,
        "fsname": fsname,
    }

    if not candidate_bin.is_file():
        report["reason"] = f"candidate_binary_missing:{candidate_bin}"
        return report
    if not launcher.is_file():
        report["reason"] = f"mount_script_missing:{launcher}"
        return report

    props = systemd_unit_props(unit, runner=runner)
    allowed_states = ("active", "reloading") if allow_reloading else ("active",)
    if not props or props.get("ActiveState") not in allowed_states:
        report["reason"] = f"service_not_active:{(props or {}).get('ActiveState', 'unknown')}"
        return report

    unit_type = props.get("Type", "simple") or "simple"
    report["unit_type"] = unit_type
    report["mode"] = "reload" if unit_type == "forking" else "cutover_from_simple"

    row, err = kernel_mount_record(mount_point, fsname, runner=runner)
    if err:
        report["reason"] = err
        return report
    report["mount_id"] = row.get("id")

    probe, err = mount_prober(mount_point)
    if err or not probe:
        report["reason"] = err or "mount_probe_failed"
        return report
    if probe.get("st_ino") != 1:
        report["reason"] = f"unexpected_root_ino:{probe.get('st_ino')}"
        return report
    report["st_dev"] = probe["st_dev"]

    stats_map = parse_stats_map(probe.get("stats_text", ""))
    old_pid, comm_path, stats_ver, proto_ver = parse_stats_identity(stats_map)
    if not old_pid or old_pid <= 0:
        report["reason"] = "missing_pid_in_stats"
        return report
    if not comm_path:
        report["reason"] = "missing_fd_comm_path_in_stats"
        return report
    report["old_pid"] = old_pid
    report["fd_comm_path"] = comm_path
    report["stats_version"] = stats_ver
    report["protocol_version"] = proto_ver
    main_pid = int(props.get("MainPID") or 0)
    report["main_pid"] = main_pid
    if unit_type == "forking" and main_pid != old_pid:
        report["mode"] = "cutover_from_simple"

    old_proc = proc / str(old_pid)
    if not old_proc.is_dir():
        report["reason"] = f"old_pid_not_running:{old_pid}"
        return report
    try:
        comm_stat = os.stat(comm_path)
        if not stat.S_ISSOCK(comm_stat.st_mode):
            report["reason"] = f"fd_comm_path_not_socket:{comm_path}"
            return report
    except OSError as exc:
        report["reason"] = f"fd_comm_path_unreachable:{comm_path}:{exc.strerror}"
        return report

    old_exe = old_proc / "exe"
    if not binary_has_markers(old_exe, REQUIRED_HOTUPGRADE_MARKERS):
        report["reason"] = "old_binary_missing_v5_2_handover_protocol"
        return report
    if not binary_has_markers(candidate_bin, REQUIRED_HOTUPGRADE_MARKERS):
        report["reason"] = "candidate_binary_missing_v5_2_handover_protocol"
        return report

    old_ver_line, old_series = query_binary_version(
        old_exe, runner=runner, extra_lib_dirs=(base_dir / "lib",)
    )
    if not old_series and stats_ver:
        m = VERSION_SERIES_RE.search(stats_ver)
        if m:
            old_series = "v" + m.group(1)
    new_ver_line, new_series = query_binary_version(
        candidate_bin, runner=runner, extra_lib_dirs=(base_dir / "lib",)
    )
    report["old_version"] = old_ver_line or stats_ver or "unknown"
    report["new_version"] = new_ver_line or "unknown"

    old_tuple = parse_series_tuple(old_series)
    new_tuple = parse_series_tuple(new_series)
    if old_tuple is None or old_tuple < (5, 2):
        report["reason"] = f"old_version_unsupported:{report['old_version']}"
        return report
    if new_tuple is None or new_tuple < (5, 2):
        report["reason"] = f"candidate_version_unsupported:{report['new_version']}"
        return report
    if old_tuple != new_tuple:
        report["reason"] = f"cross_series_forbidden:{old_series}->{new_series}"
        return report

    if old_has_unsafe_legacy_sigwait(old_pid, proto_ver=proto_ver, proc=proc):
        report["old_legacy_sigwait"] = True
        if not binary_has_markers(candidate_bin, (LEGACY_SIGWAIT_SAFE_MARKER,)):
            report["reason"] = "old_binary_uses_legacy_sighup_handover_cold_upgrade_first"
            return report
    else:
        report["old_legacy_sigwait"] = False

    try:
        old_info = parse_proc_cmdline_and_env(old_pid, proc=proc)
        script_meta = parse_mount_script_metadata(launcher)
    except OSError as exc:
        report["reason"] = f"process_inspect_failed:{exc}"
        return report

    scheme, old_mds, old_fsname = parse_meta_url(old_info["meta_url"])
    target_mds = mds_addrs or script_meta["vars"].get("g_mdsaddr", "")
    if old_fsname != fsname:
        report["reason"] = f"fsname_mismatch:{old_fsname}!={fsname}"
        return report
    if target_mds and old_mds != target_mds:
        report["reason"] = f"mds_addrs_mismatch:{old_mds}!={target_mds}"
        return report
    if old_info["mount_point"] and os.path.normpath(old_info["mount_point"]) != mount_point:
        report["reason"] = f"mount_point_mismatch:{old_info['mount_point']}!={mount_point}"
        return report

    old_subdir = normalize_subdir(old_info["flags"].get("fuse_subdir", "/"))
    if old_subdir != script_meta["subdir"]:
        report["reason"] = f"subdir_mismatch:{old_subdir}!={script_meta['subdir']}"
        return report

    old_cache_store = old_info["flags"].get("cache_store", "none")
    if old_cache_store != script_meta["cache_store"]:
        report["reason"] = f"cache_store_mismatch:{old_cache_store}!={script_meta['cache_store']}"
        return report

    unit_env = parse_systemd_environment(props.get("Environment", ""))
    old_dingo_base = old_info["env"].get("DINGOFS_BASE_DIR") or "/var/dingo"
    cur_dingo_base = os.environ.get("DINGOFS_BASE_DIR") or unit_env.get("DINGOFS_BASE_DIR") or "/var/dingo"
    if os.path.normpath(old_dingo_base) != os.path.normpath(cur_dingo_base):
        report["reason"] = f"dingofs_base_dir_mismatch:{old_dingo_base}!={cur_dingo_base}"
        return report
    report["dingofs_base_dir"] = old_dingo_base
    report["state_dir"] = os.path.join(old_dingo_base, "data")

    if scheme == "mds" and target_mds and dingo_cli.is_file():
        mds_env = dict(os.environ)
        mds_env.setdefault("HOME", "/root")
        mds_res = runner(
            [str(dingo_cli), "fs", "mountpoint", f"--mdsaddr={target_mds}"],
            timeout=5,
            env=mds_env,
        )
        if mds_res.returncode != 0:
            report["reason"] = f"mds_unhealthy:{(mds_res.stderr or mds_res.stdout).strip()[:160]}"
            return report

    required_mb = min_free_mb if min_free_mb > 0 else int(script_meta["pool_mb"] * 1.25) + 256
    avail_mb = read_mem_available_mb(proc=proc)
    report["mem_available_mb"] = avail_mb
    report["mem_required_mb"] = required_mb
    if avail_mb is not None and avail_mb < required_mb:
        report["reason"] = f"insufficient_memory_mb:{avail_mb}<{required_mb}"
        return report

    report["eligible"] = True
    report["status"] = "eligible"
    report["reason"] = "ok"
    return report


def extract_launch_shell_snippet(launcher_path):
    """Extract variable assignments and the final client launch command from dingofs-mount.sh."""
    lines = Path(launcher_path).read_text(encoding="utf-8", errors="replace").splitlines()
    assigns = []
    cmd_start = None
    in_run_fn = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if SHELL_ASSIGN_RE.match(stripped):
            assigns.append(line)
        if stripped.startswith("run_dingo_client()") and "{" in stripped:
            in_run_fn = True
            continue
        if cmd_start is None and (
            stripped.startswith("LD_PRELOAD=")
            or stripped.startswith("exec env LD_PRELOAD=")
            or "${g_fuse}" in stripped
            or '"${g_fuse}"' in stripped
        ):
            # Ignore early g_fuse="..." assignment line itself
            if not stripped.startswith("g_fuse="):
                cmd_start = idx
    if cmd_start is None:
        raise ValueError(f"cannot locate client launch command in {launcher_path}")
    lib_dir = Path(launcher_path).resolve().parent / "lib"
    assigns.append(
        f'if [ -d "{lib_dir}" ]; then export LD_LIBRARY_PATH="{lib_dir}${{LD_LIBRARY_PATH:+:${{LD_LIBRARY_PATH}}}}"; fi'
    )
    cmd_lines = []
    for line in lines[cmd_start:]:
        if in_run_fn and line.strip() == "}":
            break
        cmd_lines.append(line)
    return "\n".join(assigns) + "\n", "\n".join(cmd_lines)


def spawn_successor_client(base_dir, log_dir=None):
    base_dir = Path(base_dir)
    launcher = base_dir / "dingofs-mount.sh"
    meta = parse_mount_script_metadata(launcher)
    if meta["supports_handover_spawn"]:
        res = run_cmd(["/bin/bash", str(launcher), "--handover-spawn"], timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"handover-spawn failed: {res.stderr.strip() or res.stdout.strip()}")
        return int(res.stdout.strip().splitlines()[-1])

    assign_block, cmd_block = extract_launch_shell_snippet(launcher)
    resolved_log = log_dir or meta["vars"].get("g_log") or "/tmp"
    Path(resolved_log).mkdir(parents=True, exist_ok=True)
    out_log = Path(resolved_log) / "hot-upgrade-stdout.log"
    wrapper = (
        "set -euo pipefail\n"
        + assign_block
        + f'\n( {cmd_block}\n) >>"{out_log}" 2>&1 </dev/null &\n'
        + "echo $!\n"
    )
    res = run_cmd(["/bin/bash", "-c", wrapper], timeout=15)
    if res.returncode != 0:
        raise RuntimeError(f"extracted handover spawn failed: {res.stderr.strip() or res.stdout.strip()}")
    return int(res.stdout.strip().splitlines()[-1])


def wait_for_btime_margin(paths):
    """Ensure new process start_ticks exceeds file mtime/ctime under 1s btime quantization."""
    latest_ns = 0
    for p in paths:
        try:
            st = Path(p).lstat()
            latest_ns = max(latest_ns, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            pass
    if latest_ns <= 0:
        return
    elapsed_ns = time.time_ns() - latest_ns
    if elapsed_ns < BTIME_QUANTIZATION_NS:
        time.sleep((BTIME_QUANTIZATION_NS - elapsed_ns) / 1e9)


def monitor_handover(
    *,
    mount_point,
    old_pid,
    new_pid,
    expected_st_dev,
    timeout_s=90.0,
    mount_prober=probe_mount_bounded,
):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        new_alive = process_alive(new_pid)
        old_alive = process_alive(old_pid)

        if not new_alive:
            # New exited; check if old is still alive and serving (pre-checkpoint kNack/abort).
            probe, err = mount_prober(mount_point, timeout=3.0)
            if old_alive and probe and probe.get("st_dev") == expected_st_dev:
                stats_pid, _, _, _ = parse_stats_identity(parse_stats_map(probe.get("stats_text", "")))
                if stats_pid == old_pid:
                    return "aborted_resumed_old", {"old_pid": old_pid, "new_pid": new_pid}
            return "post_checkpoint_failed", {
                "old_pid": old_pid,
                "new_pid": new_pid,
                "old_alive": old_alive,
                "probe_error": err,
            }

        probe, _ = mount_prober(mount_point, timeout=2.0)
        if probe:
            stats_pid, comm_path, _, _ = parse_stats_identity(parse_stats_map(probe.get("stats_text", "")))
            if stats_pid == new_pid and comm_path and os.path.exists(comm_path):
                if probe.get("st_dev") != expected_st_dev:
                    return "post_checkpoint_failed", {
                        "reason": f"st_dev_changed:{expected_st_dev}->{probe.get('st_dev')}",
                        "old_pid": old_pid,
                        "new_pid": new_pid,
                    }
                # Wait briefly for old_pid to finish exiting so only 1 client remains in cgroup.
                exit_deadline = time.monotonic() + 5.0
                while process_alive(old_pid) and time.monotonic() < exit_deadline:
                    time.sleep(0.05)
                return "completed", {
                    "old_pid": old_pid,
                    "new_pid": new_pid,
                    "st_dev": probe.get("st_dev"),
                    "fd_comm_path": comm_path,
                }
        time.sleep(0.1)

    return "post_checkpoint_failed", {
        "reason": "handover_timeout",
        "old_pid": old_pid,
        "new_pid": new_pid,
        "old_alive": process_alive(old_pid),
        "new_alive": process_alive(new_pid),
    }


def preserve_failure_diagnostics(base_dir, state_dir, old_pid):
    preserved = []
    if state_dir and old_pid:
        state_file = Path(state_dir) / f"dingo-client-state.json.{old_pid}"
        if state_file.is_file():
            dst = Path(base_dir) / f"hot-upgrade-failed-state.{old_pid}.{int(time.time())}.json"
            try:
                shutil.copy2(state_file, dst)
                preserved.append(str(dst))
            except OSError:
                pass
    return preserved


LEGACY_UMOUNT_GUARD_RE = re.compile(
    r"# DINGOFS_HOT_UPGRADE_GUARD\n"
    r'if \[ -f "[^"]+" \]; then\n.*?\nfi\n'
    r'if \[ -n "\$\{MAINPID:-\}" \] && \[ -r "[^"]+/.stats" \]; then\n.*?\nfi\n',
    re.DOTALL,
)


def ensure_umount_guard(unit, base_dir, mount_point, runtime_dir=DEFAULT_RUNTIME_DIR):
    unit = normalize_unit(unit)
    umounter = Path(base_dir) / "dingofs-umount.sh"
    lockfile = handover_lock_path(unit, runtime_dir=runtime_dir)
    if umounter.is_file():
        utext = umounter.read_text(encoding="utf-8", errors="replace")
        if "DINGOFS_HOT_UPGRADE_GUARD_V2" in utext:
            return
        guard = f"""# DINGOFS_HOT_UPGRADE_GUARD
# DINGOFS_HOT_UPGRADE_GUARD_V2
_dingo_proc_dir="${{DINGOFS_PROC_DIR:-/proc}}"

_dingo_systemd_cgroup() {{
    local _cg_file="${{_dingo_proc_dir}}/${{1}}/cgroup"
    [ -r "${{_cg_file}}" ] || return 1
    awk -F: '
        $1 == "0" && $2 == "" {{ v2 = $3 }}
        $2 ~ /(^|,)name=systemd(,|$)/ {{ v1 = $3 }}
        END {{
            if (v2 != "" && v2 != "/") print v2
            else if (v1 != "") print v1
            else if (v2 != "") print v2
        }}
    ' "${{_cg_file}}" 2>/dev/null
}}

_dingo_pid_in_same_unit() {{
    local _pid="$1"
    local _main_pid="$2"
    local _unit_name="$3"
    local _stats_cg="" _unit_cg="" _cur="" _ppid="" _depth=0

    _stats_cg=$(_dingo_systemd_cgroup "${{_pid}}" || true)
    if [ -n "${{_stats_cg}}" ] && [ "${{_stats_cg}}" != "/" ]; then
        case "${{_stats_cg}}" in
            *"/${{_unit_name}}"|*"/${{_unit_name}}/"*) return 0 ;;
        esac
        _unit_cg=$(_dingo_systemd_cgroup "${{_main_pid}}" || true)
        if [ -z "${{_unit_cg}}" ] || [ "${{_unit_cg}}" = "/" ]; then
            _unit_cg=$(_dingo_systemd_cgroup "$$" || true)
        fi
        if [ -n "${{_unit_cg}}" ] && [ "${{_unit_cg}}" != "/" ] && [ "${{_stats_cg}}" = "${{_unit_cg}}" ]; then
            return 0
        fi
        return 1
    fi

    _cur="${{_pid}}"
    while [ "${{_depth}}" -lt 16 ] && [ -n "${{_cur}}" ] && [ "${{_cur}}" -gt 1 ] 2>/dev/null; do
        _ppid=""
        if [ -r "${{_dingo_proc_dir}}/${{_cur}}/status" ]; then
            _ppid=$(awk '/^PPid:/{{print $2; exit}}' "${{_dingo_proc_dir}}/${{_cur}}/status" 2>/dev/null || true)
        else
            _ppid=$(ps -o ppid= -p "${{_cur}}" 2>/dev/null | tr -d ' ' || true)
        fi
        [ -n "${{_ppid}}" ] || break
        if [ "${{_ppid}}" = "${{_main_pid}}" ]; then
            return 0
        fi
        [ "${{_ppid}}" = "${{_cur}}" ] && break
        _cur="${{_ppid}}"
        _depth=$((_depth + 1))
    done
    return 1
}}

if [ -f "{lockfile}" ]; then
    echo "Hot-upgrade handover active ({lockfile}); skipping ExecStop unmount."
    exit 0
fi
if [ -n "${{MAINPID:-}}" ] && [ -r "{mount_point}/.stats" ]; then
    _stats_pid=$(timeout 2 awk -F: '/^pid *:/{{gsub(/ /,"",$2); print $2; exit}}' "{mount_point}/.stats" 2>/dev/null || true)
    if [ -n "${{_stats_pid}}" ] && [ "${{_stats_pid}}" != "${{MAINPID}}" ] && kill -0 "${{_stats_pid}}" 2>/dev/null; then
        if ! _dingo_pid_in_same_unit "${{_stats_pid}}" "${{MAINPID}}" "{unit}"; then
            echo "Mount {mount_point} already served by successor PID ${{_stats_pid}}; skipping unmount."
            exit 0
        fi
    fi
fi
# END DINGOFS_HOT_UPGRADE_GUARD
"""
        if "DINGOFS_HOT_UPGRADE_GUARD" in utext:
            updated, count = LEGACY_UMOUNT_GUARD_RE.subn(lambda _m: guard, utext, count=1)
            if count:
                atomic_write_text(umounter, updated, mode=0o755)
            return
        lines = utext.splitlines(keepends=True)
        insert_at = 1 if (lines and lines[0].startswith("#!")) else 0
        lines.insert(insert_at, guard)
        atomic_write_text(umounter, "".join(lines), mode=0o755)


def ensure_scripts_and_forking_unit(unit, base_dir, mount_point, fsname, runtime_dir=DEFAULT_RUNTIME_DIR):
    """Upgrade legacy mount/umount/unit files in-place so Type=forking + ExecReload works."""
    unit = normalize_unit(unit)
    base_dir = Path(base_dir)
    launcher = base_dir / "dingofs-mount.sh"
    unit_file = Path("/etc/systemd/system") / unit
    pidfile = pidfile_path(unit, runtime_dir=runtime_dir)
    allow_file = allow_start_handover_path(unit, runtime_dir=runtime_dir)

    # 1. Ensure dingofs-umount.sh has handover guard
    ensure_umount_guard(unit, base_dir, mount_point, runtime_dir=runtime_dir)

    # 2. Ensure dingofs-mount.sh supports --daemon-pidfile and --handover-spawn
    ltext = launcher.read_text(encoding="utf-8", errors="replace")
    if "--daemon-pidfile" not in ltext or "--handover-spawn" not in ltext:
        assign_block, cmd_block = extract_launch_shell_snippet(launcher)
        hook = f"""# DINGOFS_HOT_UPGRADE_MODES
_dingo_mode="${{1:-}}"
_dingo_pidfile="${{2:-{pidfile}}}"
if [ "${{_dingo_mode}}" = "--handover-spawn" ]; then
{assign_block}
    mkdir -p "${{g_log}}"
    ( {cmd_block}
    ) >>"${{g_log}}/hot-upgrade-stdout.log" 2>&1 </dev/null &
    echo $!
    exit 0
fi
if [ "${{_dingo_mode}}" = "--daemon-pidfile" ] && [ -f "{allow_file}" ]; then
    rm -f "{allow_file}"
{assign_block}
    mkdir -p "$(dirname "${{_dingo_pidfile}}")" "${{g_log}}"
    ( {cmd_block}
    ) >>"${{g_log}}/hot-upgrade-stdout.log" 2>&1 </dev/null &
    _child=$!
    for _i in $(seq 1 600); do
        if [ -r "${{g_mnt}}/.stats" ] && grep -qE "^pid *: *${{_child}}$" "${{g_mnt}}/.stats" 2>/dev/null; then
            printf '%s\\n' "${{_child}}" > "${{_dingo_pidfile}}.tmp"
            mv -f "${{_dingo_pidfile}}.tmp" "${{_dingo_pidfile}}"
            exit 0
        fi
        kill -0 "${{_child}}" 2>/dev/null || exit 1
        sleep 0.1
    done
    exit 1
fi
"""
        # Also handle normal cold --daemon-pidfile at bottom instead of foreground block
        lines = ltext.splitlines()
        insert_idx = 1 if (lines and lines[0].startswith("#!")) else 0
        # Locate cmd_start in original lines to wrap cold --daemon-pidfile cleanly
        cmd_start = None
        for idx, line in enumerate(lines):
            s = line.strip()
            if cmd_start is None and not s.startswith("g_fuse=") and (
                s.startswith("LD_PRELOAD=")
                or s.startswith("exec env LD_PRELOAD=")
                or "${g_fuse}" in s
                or '"${g_fuse}"' in s
            ):
                cmd_start = idx
                break
        pre_lines = lines[:insert_idx] + [hook.rstrip("\n")] + lines[insert_idx:cmd_start]
        tail_cmd = "\n".join(lines[cmd_start:])
        wrapped_tail = f"""if [ "${{_dingo_mode}}" = "--daemon-pidfile" ]; then
    mkdir -p "$(dirname "${{_dingo_pidfile}}")" "${{g_log}}"
    ( {tail_cmd}
    ) >>"${{g_log}}/hot-upgrade-stdout.log" 2>&1 </dev/null &
    _child=$!
    for _i in $(seq 1 600); do
        if [ -r "${{g_mnt}}/.stats" ] && grep -qE "^pid *: *${{_child}}$" "${{g_mnt}}/.stats" 2>/dev/null; then
            printf '%s\\n' "${{_child}}" > "${{_dingo_pidfile}}.tmp"
            mv -f "${{_dingo_pidfile}}.tmp" "${{_dingo_pidfile}}"
            exit 0
        fi
        kill -0 "${{_child}}" 2>/dev/null || exit 1
        sleep 0.1
    done
    exit 1
fi
{tail_cmd}
"""
        atomic_write_text(launcher, "\n".join(pre_lines) + "\n" + wrapped_tail, mode=0o755)

    # 3. Ensure unit_file is configured for Type=forking + PIDFile + ExecReload
    if unit_file.is_file():
        stext = unit_file.read_text(encoding="utf-8", errors="replace")
        ctl_path = Path(__file__).resolve()
        desired_exec_start = f"{launcher} --daemon-pidfile {pidfile}"
        desired_exec_reload = (
            f"{sys.executable} {ctl_path} reload "
            f"--unit {unit} --base-dir {base_dir} --mount-point {mount_point} --fsname {fsname}"
        )
        if "Type=forking" not in stext or "ExecReload=" not in stext:
            out_lines = []
            in_service = False
            injected = False
            for line in stext.splitlines():
                stripped = line.strip()
                if stripped == "[Service]":
                    in_service = True
                    out_lines.append(line)
                    out_lines.append("Type=forking")
                    out_lines.append("RuntimeDirectory=dingofs")
                    out_lines.append("RuntimeDirectoryPreserve=yes")
                    out_lines.append(f"PIDFile={pidfile}")
                    out_lines.append("NotifyAccess=all")
                    injected = True
                    continue
                if in_service and stripped.startswith(("Type=", "PIDFile=", "NotifyAccess=", "ExecReload=", "RuntimeDirectory=", "RuntimeDirectoryPreserve=")):
                    continue
                if in_service and stripped.startswith("ExecStart="):
                    out_lines.append(f"ExecStart={desired_exec_start}")
                    out_lines.append(f"ExecReload={desired_exec_reload}")
                    continue
                out_lines.append(line)
            if injected:
                atomic_write_text(unit_file, "\n".join(out_lines) + "\n", mode=0o644)


def run_reload(args):
    unit = normalize_unit(args.unit)
    base_dir = Path(args.base_dir)
    pf = preflight(
        unit=unit,
        base_dir=base_dir,
        mount_point=args.mount_point,
        fsname=args.fsname,
        mds_addrs=args.mds_addrs or "",
        min_free_mb=args.min_free_mb,
        allow_reloading=True,
    )
    if not pf["eligible"]:
        print(json.dumps(pf))
        return EXIT_INELIGIBLE

    old_pid = pf["old_pid"]
    expected_dev = pf["st_dev"]
    pidfile = pidfile_path(unit)
    lockfile = handover_lock_path(unit)
    marker = base_dir / ".restart-required"
    unit_file = Path("/etc/systemd/system") / unit
    launcher = base_dir / "dingofs-mount.sh"

    atomic_write_text(lockfile, json.dumps({"old_pid": old_pid, "ts": time.time()}) + "\n")
    try:
        wait_for_btime_margin([marker, unit_file, launcher, base_dir / "bin/dingo-client"])
        new_pid = spawn_successor_client(base_dir)
        outcome, detail = monitor_handover(
            mount_point=args.mount_point,
            old_pid=old_pid,
            new_pid=new_pid,
            expected_st_dev=expected_dev,
            timeout_s=args.timeout,
        )
        if outcome == "completed":
            atomic_write_text(pidfile, f"{new_pid}\n")
            run_cmd(["systemd-notify", f"--pid={new_pid}", "--ready"], timeout=3)
            print(json.dumps({"status": "completed", "mode": "reload", **detail}))
            return EXIT_OK
        if outcome == "aborted_resumed_old":
            print(json.dumps({"status": "aborted_resumed_old", "mode": "reload", **detail}))
            return EXIT_ABORTED_OLD_SERVING

        preserved = preserve_failure_diagnostics(base_dir, pf.get("state_dir"), old_pid)
        print(
            json.dumps(
                {
                    "status": "post_checkpoint_failed",
                    "mode": "reload",
                    "preserved_files": preserved,
                    **detail,
                }
            )
        )
        return EXIT_POST_CHECKPOINT_FAILED
    finally:
        lockfile.unlink(missing_ok=True)


def cutover_from_simple(args, pf):
    unit = normalize_unit(args.unit)
    base_dir = Path(args.base_dir)
    old_pid = pf["old_pid"]
    expected_dev = pf["st_dev"]
    lockfile = handover_lock_path(unit)
    allow_file = allow_start_handover_path(unit)
    dropin_dir = Path(f"/run/systemd/system/{unit}.d")
    dropin_file = dropin_dir / "99-handover-cutover.conf"
    bridge_unit = f"dingofs-handover-{args.fsname}-{os.getpid()}"
    marker = base_dir / ".restart-required"

    # Only guard dingofs-umount.sh and set runtime drop-in BEFORE bridge takeover;
    # do NOT rewrite the unit to Type=forking until bridge_pid is actively serving.
    ensure_umount_guard(unit, base_dir, args.mount_point)
    atomic_write_text(lockfile, json.dumps({"old_pid": old_pid, "ts": time.time()}) + "\n")
    dropin_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dropin_file, "[Service]\nRestart=no\nExecStop=\n")
    run_cmd(["systemctl", "daemon-reload"], timeout=15)

    bridge_script = DEFAULT_RUNTIME_DIR / f"bridge-{unit_stem(unit)}.sh"
    try:
        meta = parse_mount_script_metadata(base_dir / "dingofs-mount.sh")
        dingo_base_env = pf.get("dingofs_base_dir") or os.environ.get("DINGOFS_BASE_DIR") or ""
        if meta.get("supports_handover_exec"):
            bridge_argv = ["/bin/bash", str(base_dir / "dingofs-mount.sh"), "--handover-exec"]
        else:
            assign_block, cmd_block = extract_launch_shell_snippet(base_dir / "dingofs-mount.sh")
            bridge_cmd = "#!/usr/bin/env bash\nset -euo pipefail\n" + assign_block + "\n" + cmd_block + "\n"
            atomic_write_text(bridge_script, bridge_cmd, mode=0o755)
            bridge_argv = ["/bin/bash", str(bridge_script)]
        res = run_cmd(
            [
                "systemd-run",
                f"--unit={bridge_unit}",
                "--property=Restart=no",
                "--property=KillMode=process",
                "--setenv=HOME=/root",
                *(
                    [f"--setenv=DINGOFS_BASE_DIR={dingo_base_env}"]
                    if dingo_base_env
                    else []
                ),
                *bridge_argv,
            ],
            timeout=15,
        )
        if res.returncode != 0:
            dropin_file.unlink(missing_ok=True)
            run_cmd(["systemctl", "daemon-reload"], timeout=15)
            return EXIT_ABORTED_OLD_SERVING, {
                "status": "aborted_resumed_old",
                "reason": f"bridge_start_failed:{res.stderr.strip()}",
                "old_pid": old_pid,
            }

        # Discover bridge main/client PID and monitor first handover (old_pid -> bridge_pid)
        bridge_props = systemd_unit_props(bridge_unit) or {}
        bridge_main = int(bridge_props.get("MainPID") or 0)
        deadline = time.monotonic() + args.timeout
        bridge_pid = None
        while time.monotonic() < deadline:
            probe, _ = probe_mount_bounded(args.mount_point, timeout=2.0)
            if probe:
                spid, cpath, _, _ = parse_stats_identity(parse_stats_map(probe.get("stats_text", "")))
                if spid and spid != old_pid and cpath and os.path.exists(cpath):
                    bridge_pid = spid
                    break
            bprops = systemd_unit_props(bridge_unit) or {}
            if bprops.get("ActiveState") in ("failed", "inactive"):
                break
            time.sleep(0.1)

        if bridge_pid is None:
            run_cmd(["systemctl", "stop", f"{bridge_unit}.service"], timeout=10)
            run_cmd(["systemctl", "reset-failed", f"{bridge_unit}.service"], timeout=5)
            probe, _ = probe_mount_bounded(args.mount_point, timeout=3.0)
            if process_alive(old_pid) and probe and probe.get("st_dev") == expected_dev:
                dropin_file.unlink(missing_ok=True)
                shutil.rmtree(dropin_dir, ignore_errors=True)
                run_cmd(["systemctl", "daemon-reload"], timeout=15)
                return EXIT_ABORTED_OLD_SERVING, {
                    "status": "aborted_resumed_old",
                    "mode": "cutover_from_simple",
                    "old_pid": old_pid,
                    "bridge_main": bridge_main,
                }
            preserved = preserve_failure_diagnostics(base_dir, pf.get("state_dir"), old_pid)
            return EXIT_POST_CHECKPOINT_FAILED, {
                "status": "post_checkpoint_failed",
                "mode": "cutover_from_simple",
                "stage": "bridge_takeover",
                "old_pid": old_pid,
                "preserved_files": preserved,
            }

        # Wait for legacy unit to finish exiting cleanly
        stop_deadline = time.monotonic() + 15.0
        while time.monotonic() < stop_deadline:
            uprops = systemd_unit_props(unit) or {}
            if uprops.get("ActiveState") in ("inactive", "failed"):
                break
            time.sleep(0.1)
        run_cmd(["systemctl", "reset-failed", unit], timeout=5)

        # Remove temporary drop-in, upgrade unit + mount script to Type=forking, and start canonical unit
        dropin_file.unlink(missing_ok=True)
        shutil.rmtree(dropin_dir, ignore_errors=True)
        ensure_scripts_and_forking_unit(unit, base_dir, args.mount_point, args.fsname)
        if shutil.which("restorecon"):
            run_cmd(["restorecon", "-F", str(Path("/etc/systemd/system") / unit)], timeout=5)
        run_cmd(["systemctl", "daemon-reload"], timeout=15)

        wait_for_btime_margin(
            [marker, Path("/etc/systemd/system") / unit, base_dir / "dingofs-mount.sh", base_dir / "bin/dingo-client"]
        )
        atomic_write_text(allow_file, f"{bridge_pid}\n")
        start_res = run_cmd(["systemctl", "start", unit], timeout=int(args.timeout) + 15)
        allow_file.unlink(missing_ok=True)
        if start_res.returncode != 0:
            preserved = preserve_failure_diagnostics(base_dir, pf.get("state_dir"), bridge_pid)
            return EXIT_POST_CHECKPOINT_FAILED, {
                "status": "post_checkpoint_failed",
                "mode": "cutover_from_simple",
                "stage": "canonical_unit_start",
                "stderr": start_res.stderr.strip(),
                "preserved_files": preserved,
            }

        # Wait for bridge unit to exit and clean up transient unit state
        b_deadline = time.monotonic() + 10.0
        while process_alive(bridge_pid) and time.monotonic() < b_deadline:
            time.sleep(0.05)
        run_cmd(["systemctl", "reset-failed", f"{bridge_unit}.service"], timeout=5)

        final_props = systemd_unit_props(unit) or {}
        final_pid = int(final_props.get("MainPID") or 0)
        probe, err = probe_mount_bounded(args.mount_point, timeout=3.0)
        if (
            final_props.get("ActiveState") != "active"
            or final_pid <= 0
            or final_pid == old_pid
            or not probe
            or probe.get("st_dev") != expected_dev
        ):
            return EXIT_POST_CHECKPOINT_FAILED, {
                "status": "post_checkpoint_failed",
                "mode": "cutover_from_simple",
                "stage": "post_verify",
                "final_pid": final_pid,
                "probe_error": err,
            }

        return EXIT_OK, {
            "status": "completed",
            "mode": "cutover_from_simple",
            "old_pid": old_pid,
            "bridge_pid": bridge_pid,
            "new_pid": final_pid,
            "st_dev": probe.get("st_dev"),
            "mount_id": pf.get("mount_id"),
        }
    finally:
        bridge_script.unlink(missing_ok=True)
        allow_file.unlink(missing_ok=True)
        lockfile.unlink(missing_ok=True)


def run_upgrade(args):
    unit = normalize_unit(args.unit)
    base_dir = Path(args.base_dir)
    pf = preflight(
        unit=unit,
        base_dir=base_dir,
        mount_point=args.mount_point,
        fsname=args.fsname,
        mds_addrs=args.mds_addrs or "",
        min_free_mb=args.min_free_mb,
    )
    if not pf["eligible"]:
        print(json.dumps(pf))
        return EXIT_INELIGIBLE

    old_pid = pf["old_pid"]
    expected_dev = pf["st_dev"]
    expected_mount_id = pf["mount_id"]

    if pf["mode"] == "cutover_from_simple":
        rc, payload = cutover_from_simple(args, pf)
        print(json.dumps(payload))
        return rc

    # Steady-state Type=forking unit -> systemctl reload
    ensure_scripts_and_forking_unit(unit, base_dir, args.mount_point, args.fsname)
    run_cmd(["systemctl", "daemon-reload"], timeout=15)
    reload_res = run_cmd(["systemctl", "reload", unit], timeout=int(args.timeout) + 30)

    props = systemd_unit_props(unit) or {}
    main_pid = int(props.get("MainPID") or 0)
    row, m_err = kernel_mount_record(args.mount_point, args.fsname)
    probe, p_err = probe_mount_bounded(args.mount_point, timeout=3.0)

    if reload_res.returncode == 0:
        stats_pid = None
        if probe:
            stats_pid, _, _, _ = parse_stats_identity(parse_stats_map(probe.get("stats_text", "")))
        if (
            props.get("ActiveState") == "active"
            and main_pid > 0
            and main_pid != old_pid
            and stats_pid == main_pid
            and probe
            and probe.get("st_dev") == expected_dev
            and row
            and row.get("id") == expected_mount_id
        ):
            print(
                json.dumps(
                    {
                        "status": "completed",
                        "mode": "reload",
                        "old_pid": old_pid,
                        "new_pid": main_pid,
                        "st_dev": expected_dev,
                        "mount_id": expected_mount_id,
                    }
                )
            )
            return EXIT_OK
        print(
            json.dumps(
                {
                    "status": "post_checkpoint_failed",
                    "mode": "reload",
                    "reason": "post_reload_verification_failed",
                    "old_pid": old_pid,
                    "main_pid": main_pid,
                    "stats_pid": stats_pid,
                    "mount_error": m_err,
                    "probe_error": p_err,
                }
            )
        )
        return EXIT_POST_CHECKPOINT_FAILED

    # Reload returned non-zero: distinguish clean pre-checkpoint abort vs post-checkpoint fault
    if (
        props.get("ActiveState") == "active"
        and main_pid == old_pid
        and process_alive(old_pid)
        and probe
        and probe.get("st_dev") == expected_dev
    ):
        stats_pid, _, _, _ = parse_stats_identity(parse_stats_map(probe.get("stats_text", "")))
        if stats_pid == old_pid:
            print(
                json.dumps(
                    {
                        "status": "aborted_resumed_old",
                        "mode": "reload",
                        "old_pid": old_pid,
                        "st_dev": expected_dev,
                        "stderr": reload_res.stderr.strip(),
                    }
                )
            )
            return EXIT_ABORTED_OLD_SERVING

    preserved = preserve_failure_diagnostics(base_dir, pf.get("state_dir"), old_pid)
    print(
        json.dumps(
            {
                "status": "post_checkpoint_failed",
                "mode": "reload",
                "old_pid": old_pid,
                "main_pid": main_pid,
                "stderr": reload_res.stderr.strip(),
                "preserved_files": preserved,
            }
        )
    )
    return EXIT_POST_CHECKPOINT_FAILED


def build_parser():
    parser = argparse.ArgumentParser(description="DingoFS v5.2+ zero-downtime FUSE hot-upgrade helper")
    sub = parser.add_subparsers(dest="action", required=True)

    for name in ("preflight", "reload", "upgrade"):
        p = sub.add_parser(name)
        p.add_argument("--unit", required=True)
        p.add_argument("--base-dir", required=True)
        p.add_argument("--mount-point", required=True)
        p.add_argument("--fsname", required=True)
        p.add_argument("--mds-addrs", default="")
        p.add_argument("--min-free-mb", type=int, default=0)
        p.add_argument("--candidate-bin", default="")
        if name in ("reload", "upgrade"):
            p.add_argument("--timeout", type=float, default=90.0)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "preflight":
        pf = preflight(
            unit=args.unit,
            base_dir=args.base_dir,
            mount_point=args.mount_point,
            fsname=args.fsname,
            mds_addrs=args.mds_addrs or "",
            min_free_mb=args.min_free_mb,
            candidate_bin_override=args.candidate_bin or "",
        )
        print(json.dumps(pf))
        return EXIT_OK if pf["eligible"] else EXIT_INELIGIBLE
    if args.action == "reload":
        return run_reload(args)
    if args.action == "upgrade":
        return run_upgrade(args)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
