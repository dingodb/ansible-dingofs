#!/usr/bin/env python3
"""Preflight gate for quiet-remount client deployment and container mount repair.

Inspects a DingoFS FUSE mount on a Linux container host without modifying any
host or container state. Exits:
  0 = eligible   (all safety gates passed; safe to remount and repair listed pods)
  1 = ineligible (one or more safety gates blocked remount; skip host cleanly)
  2 = error      (inspection could not complete safely; fail loudly)
"""
import argparse
from collections import namedtuple
from datetime import datetime, timedelta
import errno
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import time


PROC = Path('/proc')
Mount = namedtuple('Mount', 'id parent device root path options propagation fstype source super_options')
ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, subprocess.SubprocessError)
DINGOFS_TYPES = ('fuse', 'fuse.dingofs')

ACCESS_LINE_RE = re.compile(
    r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.\d+)?\]\s+'
    r'\[fuse_access\]\s+\[\w+\]\s+'
    r'(?:\[\d+:\d+:\d+\]\s+)?'
    r'([A-Za-z0-9_]+)\s+\(([^)]*)\)'
)
ROOT_PROBE_OPS = frozenset((
    'getattr', 'opendir', 'readdir', 'releasedir',
    'flush', 'getxattr', 'listxattr', 'access',
))
LIFECYCLE_OPS = frozenset(('init', 'destroy', 'start', 'stop', 'forget', 'batch_forget'))
STATS_LOOKUPS = frozenset(('1/.stats', '1, .stats', '1/.dingo_stats'))


class CommandError(RuntimeError):
    """Subprocess invocation failed with captured standard error."""
    def __init__(self, message, stderr=''):
        super().__init__(message)
        self.stderr = stderr


def unescape(value):
    return re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), value)


def mountinfo(path):
    rows = []
    for line in path.read_text(errors='surrogateescape').splitlines():
        fields = line.split()
        separator = fields.index('-')
        if separator < 6 or len(fields) != separator + 4:
            raise ValueError('malformed kernel mount table')
        rows.append(Mount(
            int(fields[0]), int(fields[1]), fields[2], unescape(fields[3]),
            unescape(fields[4]), frozenset(fields[5].split(',')), tuple(fields[6:separator]),
            fields[separator + 1], unescape(fields[separator + 2]),
            frozenset(fields[separator + 3].split(',')),
        ))
    if not rows:
        raise ValueError('empty kernel mount table')
    return rows


def at_or_below(path, parent):
    return path == parent or path.startswith(parent.rstrip('/') + '/')


def absolute_path(value):
    return (isinstance(value, str) and value.startswith('/') and not value.startswith('//')
            and posixpath.normpath(value) == value and '\0' not in value)


def readonly(row):
    return 'ro' in row.options or 'ro' in row.super_options


def expected_root(host, source):
    suffix = posixpath.relpath(source, host.path)
    return posixpath.normpath(posixpath.join(host.root, suffix))


def current_mount(path, fsname, proc=PROC):
    rows = mountinfo(proc / 'self/mountinfo')
    exact = [row for row in rows if row.path == path]
    if (len(exact) != 1 or exact[0].fstype not in DINGOFS_TYPES
            or not exact[0].source.startswith('DingoFS:')
            or (fsname and exact[0].source != 'DingoFS:' + fsname)):
        raise ValueError('host path must contain one mount of the expected DingoFS filesystem')
    return exact[0], rows


def run_cmd(argv, timeout=15):
    result = subprocess.run(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout,
    )
    if result.returncode:
        raise CommandError('{} failed (exit {})'.format(' '.join(argv[:2]), result.returncode),
                           result.stderr or '')
    return result.stdout


def run_json(argv, timeout=15):
    return json.loads(run_cmd(argv, timeout))


def is_not_found_error(stderr):
    lines = [line for line in (stderr or '').splitlines() if 'level=warning' not in line.lower()]
    text = '\n'.join(lines).lower()
    return 'not found' in text or 'does not exist' in text


def select_runtime():
    if shutil.which('crictl'):
        return 'crictl'
    if shutil.which('ctr'):
        return 'ctr'
    raise RuntimeError('neither crictl nor ctr is available')


def probe_path(path, read_directory=False):
    probe = '''
import json, os, stat, sys
try:
    path = sys.argv[1]
    info = os.stat(path)
    out = {'device': '{}:{}'.format(os.major(info.st_dev), os.minor(info.st_dev)),
           'directory': stat.S_ISDIR(info.st_mode)}
    if sys.argv[2] == 'read':
        with os.scandir(path) as contents:
            next(contents, None)
except OSError as error:
    out = {'errno': error.errno}
print(json.dumps(out))
'''
    return run_json([sys.executable, '-c', probe, str(path), 'read' if read_directory else 'stat'], 5)


def is_harmless_probe(op, target):
    """Return True if a fuse_access log line is a harmless health/monitoring probe."""
    if op == 'statfs' or op in LIFECYCLE_OPS:
        return True
    cleaned = target.strip()
    if op == 'lookup' and cleaned in STATS_LOOKUPS:
        return True
    if op in ROOT_PROBE_OPS:
        first_token = re.split(r'[\s,]+', cleaned, maxsplit=1)[0]
        if first_token == '1':
            return True
    return False


def _first_timestamp_in_file(path, max_lines=200):
    try:
        with path.open('r', errors='replace') as stream:
            for idx, line in enumerate(stream):
                if idx >= max_lines:
                    break
                match = ACCESS_LINE_RE.match(line)
                if match:
                    return match.group(1)
    except OSError:
        return None
    return None


def _iter_lines_reverse(file_path, chunk_size=65536):
    """Yield decoded lines from a file in reverse order using bounded chunks."""
    with file_path.open('rb') as stream:
        stream.seek(0, os.SEEK_END)
        pos = stream.tell()
        remainder = b''
        while pos > 0:
            read_size = min(chunk_size, pos)
            pos -= read_size
            stream.seek(pos)
            data = stream.read(read_size) + remainder
            parts = data.split(b'\n')
            remainder = parts[0]
            for raw in reversed(parts[1:]):
                yield raw.decode('utf-8', errors='replace')
        if remainder:
            yield remainder.decode('utf-8', errors='replace')


def inspect_access_logs(log_dir, quiet_hours, now=None, allow_short_log=False):
    """Scan DingoFS access*.log files for business FUSE operations in the quiet window."""
    if quiet_hours <= 0:
        return {
            'checked': False,
            'log_dir': str(log_dir) if log_dir else '',
            'quiet_hours': quiet_hours,
            'coverage_ok': True,
            'business_ops_in_window': 0,
            'last_business_op': None,
            'files_scanned': 0,
            'stopped_early': False,
            'reason': None,
        }

    now_dt = now or datetime.now()
    cutoff_dt = now_dt - timedelta(hours=quiet_hours)
    cutoff_str = cutoff_dt.strftime('%Y-%m-%d %H:%M:%S')
    cutoff_epoch = cutoff_dt.timestamp()

    result = {
        'checked': True,
        'log_dir': str(log_dir) if log_dir else '',
        'quiet_hours': quiet_hours,
        'cutoff': cutoff_str,
        'coverage_ok': False,
        'business_ops_in_window': 0,
        'last_business_op': None,
        'files_scanned': 0,
        'stopped_early': False,
        'reason': None,
    }

    if not log_dir:
        result['reason'] = 'access_log_dir_unknown'
        return result

    log_path = Path(log_dir)
    if not log_path.is_dir():
        result['reason'] = 'access_log_dir_missing'
        return result

    log_files = []
    for entry in log_path.glob('access*.log'):
        try:
            st = entry.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            log_files.append((st.st_mtime, entry))

    if not log_files:
        result['reason'] = 'access_log_missing'
        return result

    log_files.sort(key=lambda item: (item[0], item[1].name))

    # Determine whether logs cover at least `quiet_hours`.
    # Any log file with mtime older than cutoff implies history predates the window;
    # otherwise check the first timestamp in the oldest active log file.
    covered = any(mtime < cutoff_epoch for mtime, _ in log_files)
    oldest_ts = None
    if not covered:
        oldest_ts = _first_timestamp_in_file(log_files[0][1])
        if oldest_ts is not None and oldest_ts <= cutoff_str:
            covered = True
    result['coverage_ok'] = covered
    if oldest_ts is not None:
        result['oldest_log_timestamp'] = oldest_ts

    # Scan only log files modified at or after cutoff (with a 60s clock slack),
    # newest-first and line-by-line in reverse so we stop immediately on the
    # most recent business FUSE op or once crossing the cutoff timestamp.
    recent_files = [entry for mtime, entry in log_files if mtime >= cutoff_epoch - 60]
    business_ops = 0
    last_op = None
    stopped_early = False
    for file_path in reversed(recent_files):
        result['files_scanned'] += 1
        for line in _iter_lines_reverse(file_path):
            if '[fuse_access]' not in line:
                continue
            match = ACCESS_LINE_RE.match(line)
            if not match:
                continue
            ts_str, op, target = match.group(1), match.group(2), match.group(3)
            if ts_str < cutoff_str:
                break
            if is_harmless_probe(op, target):
                continue
            business_ops = 1
            last_op = line.strip()[:200]
            stopped_early = True
            break
        if stopped_early:
            break

    result['business_ops_in_window'] = business_ops
    result['last_business_op'] = last_op
    result['stopped_early'] = stopped_early

    if business_ops > 0:
        result['reason'] = 'recent_business_io'
    elif not covered and not allow_short_log:
        result['reason'] = 'insufficient_log_coverage'
    return result


def find_client_process(mount_point, expected_unit='', proc=PROC):
    """Locate the running dingo-client PID and its --log_dir argument."""
    excluded_pids = {os.getpid()}
    unit_state = None
    unit_main_pid = 0
    if expected_unit:
        svc = expected_unit if expected_unit.endswith('.service') else expected_unit + '.service'
        res = subprocess.run(['systemctl', 'is-active', svc], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        unit_state = (res.stdout or res.stderr).strip() or 'unknown'
        mp = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', svc],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            unit_main_pid = int((mp.stdout or '0').strip() or '0')
        except ValueError:
            unit_main_pid = 0
        if unit_main_pid > 0:
            excluded_pids.add(unit_main_pid)

    client_pid = 0
    log_dir = ''
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / 'cmdline').read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        args = [part.decode('utf-8', errors='surrogateescape') for part in raw.split(b'\x00') if part]
        if not args:
            continue
        exe_name = os.path.basename(args[0])
        if exe_name != 'dingo-client':
            continue
        if mount_point not in args:
            continue
        client_pid = int(entry.name)
        excluded_pids.add(client_pid)
        for idx, arg in enumerate(args):
            if arg.startswith('--log_dir='):
                log_dir = arg.split('=', 1)[1]
            elif arg == '--log_dir' and idx + 1 < len(args):
                log_dir = args[idx + 1]
        break

    return {
        'unit_state': unit_state,
        'unit_main_pid': unit_main_pid,
        'client_pid': client_pid,
        'log_dir': log_dir,
        'excluded_pids': excluded_pids,
    }


def read_mount_id(data):
    for line in data.splitlines():
        if line.startswith('mnt_id:'):
            return int(line.split()[1])
    raise ValueError('fdinfo has no mount ID')


def fd_mount_id(fd, proc=PROC):
    return read_mount_id((proc / 'self/fdinfo' / str(fd)).read_text())


NON_FS_FD_PREFIXES = ('socket:[', 'pipe:[', 'anon_inode:[', '/dev/', '/proc/', '/sys/')


def _fd_may_be_fuse(fd_link_path):
    """Fast pre-filter: skip sockets, pipes, anon_inodes, and pseudo-filesystems."""
    try:
        target = os.readlink(fd_link_path)
    except OSError:
        return True
    return not target.startswith(NON_FS_FD_PREFIXES)


def _readlink_or_none(path):
    try:
        return os.readlink(path)
    except OSError:
        return None


def _check_fdinfo_dir(fd_dir, fdinfo_dir, mount_ids, pid, tid):
    fd_dir_str = str(fd_dir)
    with os.scandir(fdinfo_dir) as entries:
        for entry in entries:
            if not _fd_may_be_fuse(os.path.join(fd_dir_str, entry.name)):
                continue
            try:
                with open(entry.path, 'r') as stream:
                    if read_mount_id(stream.read()) in mount_ids:
                        return {'pid': pid, 'tid': tid, 'kind': 'fd'}
            except (FileNotFoundError, ValueError, OSError):
                continue
    return None


def namespace_holders(namespace, device, mount_ids, excluded_pids=frozenset(), scan_tasks=True, proc=PROC):
    """Scan processes (and optionally threads) in `namespace` for cwd/root/fd/mmap references."""
    dev_numbers = tuple(int(value) for value in device.split(':'))
    blockers = []
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        pid = int(process.name)
        if pid in excluded_pids:
            continue
        try:
            if os.readlink(process / 'ns/mnt') != namespace:
                continue
            if not scan_tasks:
                # Skip kernel threads cleanly when scanning the host mount namespace.
                if not (process / 'cmdline').read_bytes():
                    continue
        except OSError:
            continue
        try:
            proc_links = {}
            for name in ('cwd', 'root'):
                proc_links[name] = _readlink_or_none(process / name)
                fd = os.open(process / name, os.O_PATH | os.O_CLOEXEC)
                try:
                    if fd_mount_id(fd, proc=proc) in mount_ids:
                        blockers.append({'pid': pid, 'tid': pid, 'kind': name})
                finally:
                    os.close(fd)
            hit = _check_fdinfo_dir(process / 'fd', process / 'fdinfo', mount_ids, pid, pid)
            if hit:
                blockers.append(hit)
            if scan_tasks:
                # Check threads for unshared cwd/root; skip redundant per-thread fdinfo scans
                # (POSIX threads share the process FD table via CLONE_FILES).
                pid_str = process.name
                with os.scandir(process / 'task') as tasks:
                    for task_entry in tasks:
                        if task_entry.name == pid_str:
                            continue
                        task_path = Path(task_entry.path)
                        try:
                            if os.readlink(task_path / 'ns/mnt') != namespace:
                                continue
                            tid = int(task_entry.name)
                            for name in ('cwd', 'root'):
                                tlink = _readlink_or_none(task_path / name)
                                if tlink is not None and tlink == proc_links[name]:
                                    continue
                                fd = os.open(task_path / name, os.O_PATH | os.O_CLOEXEC)
                                try:
                                    if fd_mount_id(fd, proc=proc) in mount_ids:
                                        blockers.append({'pid': pid, 'tid': tid, 'kind': name})
                                finally:
                                    os.close(fd)
                        except FileNotFoundError:
                            if (task_path / 'ns/mnt').is_symlink():
                                raise
            for line in (process / 'maps').read_text().splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                device_field = parts[3]
                if ':' in device_field and tuple(int(value, 16) for value in device_field.split(':')) == dev_numbers:
                    blockers.append({'pid': pid, 'kind': 'mmap'})
                    break
        except FileNotFoundError:
            if (process / 'ns/mnt').is_symlink():
                raise
    return blockers


def check_layout(host, host_rows, mounts, old, source, allow_rw=False):
    parent = next((row for row in mounts if row.id == old.parent), None)
    if old.propagation or parent is None or parent.propagation:
        return 'target and its parent must have private propagation'
    if any(row.path != old.path and at_or_below(row.path, old.path) for row in mounts):
        return 'target has child mounts'
    if any(row.id != host.id and (at_or_below(row.path, source)
                                  or (at_or_below(source, row.path) and at_or_below(row.path, host.path)))
           for row in host_rows):
        return 'source has an overlapping or nested mount'
    if readonly(host) and not readonly(old):
        return 'host source is read-only and the container expects a writable mount'
    if not allow_rw and not readonly(old):
        return 'container mount is writable (rw); pass --allow-rw to override'
    return ''


def ctr_tasks(namespace='k8s.io'):
    namespaces = run_cmd(['ctr', 'namespaces', 'list', '-q'], 10).split()
    if namespace not in namespaces:
        return {}
    lines = [line.split() for line in run_cmd(['ctr', '-n', namespace, 'tasks', 'list'], 10).splitlines() if line.strip()]
    if not lines or lines[0][:3] != ['TASK', 'PID', 'STATUS']:
        raise ValueError('unrecognized ctr task list for ' + namespace)
    tasks = {}
    for row in lines[1:]:
        if len(row) != 3:
            raise ValueError('invalid ctr task row')
        tasks[row[0]] = (row[1], row[2])
    return tasks


def ctr_container_info(container_id, namespace='k8s.io'):
    try:
        return run_json(['ctr', '-n', namespace, 'containers', 'info', container_id], 10)
    except CommandError as error:
        if is_not_found_error(error.stderr):
            return None
        raise


def container_targets(all_namespaces):
    runtime = select_runtime()
    if runtime == 'crictl':
        for container in run_json(['crictl', 'ps', '-o', 'json'], 30).get('containers') or []:
            labels = container.get('labels') or {}
            namespace = labels.get('io.kubernetes.pod.namespace') or ''
            pod_name = labels.get('io.kubernetes.pod.name') or ''
            if not all_namespaces and not namespace.startswith('cci'):
                continue
            full_pod = '{}/{}'.format(namespace, pod_name) if (namespace and pod_name) else ''
            name = (container.get('metadata') or {}).get('name') or container.get('id', '')[:12]
            yield runtime, container['id'], full_pod, name
    else:
        for cid, (pid, state) in ctr_tasks('k8s.io').items():
            if state != 'RUNNING' or not re.fullmatch(r'[1-9][0-9]*', pid):
                continue
            detail = ctr_container_info(cid, 'k8s.io')
            if detail is None:
                continue
            labels = detail.get('Labels') or detail.get('labels') or {}
            spec = detail.get('Spec') or detail.get('spec')
            if not isinstance(spec, dict):
                raise ValueError('ctr container OCI spec is unavailable for ' + cid)
            annotations = spec.get('annotations') or {}
            kind = labels.get('io.cri-containerd.kind') or annotations.get('io.kubernetes.cri.container-type') or ''
            if kind == 'sandbox':
                continue
            namespace = (labels.get('io.kubernetes.pod.namespace')
                         or annotations.get('io.kubernetes.cri.sandbox-namespace') or '')
            pod_name = (labels.get('io.kubernetes.pod.name')
                        or annotations.get('io.kubernetes.cri.sandbox-name') or '')
            if not all_namespaces and not namespace.startswith('cci'):
                continue
            full_pod = '{}/{}'.format(namespace, pod_name) if (namespace and pod_name) else ''
            name = (labels.get('io.kubernetes.container.name')
                    or annotations.get('io.kubernetes.cri.container-name') or cid[:12])
            yield runtime, cid, full_pod, name


def container_mounts(runtime, container_id):
    if runtime == 'crictl':
        info = run_json(['crictl', 'inspect', '-o', 'json', container_id], 15).get('info') or {}
        pid = int(info.get('pid') or 0)
        mounts = (info.get('runtimeSpec') or {}).get('mounts') or []
        return pid, [(m.get('source'), m.get('destination')) for m in mounts]
    tasks = ctr_tasks('k8s.io')
    if container_id not in tasks or tasks[container_id][1] != 'RUNNING':
        raise ValueError('container is not running')
    pid = int(tasks[container_id][0])
    detail = ctr_container_info(container_id, 'k8s.io')
    if detail is None:
        raise ValueError('container metadata disappeared')
    mounts = (detail.get('Spec') or detail.get('spec') or {}).get('mounts') or []
    return pid, [(m.get('source'), m.get('destination')) for m in mounts]


def find_untracked_private_namespaces(host_device, host_ns, discovered_ns, proc=PROC):
    """Detect any private mount namespace holding host_device not covered by repair_pods."""
    seen = set()
    untracked = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ns = os.readlink(entry / 'ns/mnt')
        except OSError:
            continue
        if ns == host_ns or ns in discovered_ns or ns in seen:
            continue
        seen.add(ns)
        try:
            rows = mountinfo(entry / 'mountinfo')
        except (OSError, ValueError):
            continue
        priv_paths = [row.path for row in rows if row.device == host_device and not row.propagation]
        if priv_paths:
            try:
                comm = (entry / 'comm').read_text(errors='replace').strip()
            except OSError:
                comm = '?'
            untracked.append({'pid': int(entry.name), 'comm': comm, 'namespace': ns, 'paths': priv_paths})
    return untracked


def evaluate(args):
    reasons = []
    host, host_rows = current_mount(args.mount_point, args.fsname)
    probe = probe_path(host.path, read_directory=True)
    if probe.get('device') != host.device or not probe.get('directory'):
        raise ValueError('host mount point is not readable: {}'.format(host.path))

    proc_info = find_client_process(args.mount_point, expected_unit=args.expected_unit or '')
    if args.expected_unit and proc_info['unit_state'] != 'active':
        reasons.append('expected_unit_not_active:{}:{}'.format(args.expected_unit, proc_info['unit_state']))

    log_dir = args.log_dir or proc_info['log_dir']
    log_report = inspect_access_logs(
        log_dir=log_dir,
        quiet_hours=args.quiet_hours,
        allow_short_log=args.allow_short_log,
    )
    if log_report['reason']:
        reasons.append(log_report['reason'])

    host_ns = os.readlink(PROC / '1/ns/mnt')
    host_user_ns = os.readlink(PROC / 'self/ns/user')
    host_holders = namespace_holders(
        host_ns, host.device, {host.id}, excluded_pids=proc_info['excluded_pids'],
        scan_tasks=False,
    )
    if host_holders:
        reasons.append('host_process_retains_mount_reference')

    exclude_re = re.compile(args.exclude_pod_regex) if args.exclude_pod_regex else None
    discovered_ns = set()
    repair_pods = []
    containers = []

    for runtime, cid, pod, name in container_targets(args.all_namespaces):
        try:
            pid, pairs = container_mounts(runtime, cid)
        except ERRORS as error:
            reasons.append('container_inspect_failed:{}:{}'.format(pod or cid[:12], error))
            containers.append({'pod': pod, 'container': name, 'state': 'UNKNOWN', 'reason': str(error)})
            continue

        matched_pairs = [
            (src, dst) for src, dst in pairs
            if absolute_path(src) and at_or_below(src, host.path)
        ]
        if not matched_pairs:
            continue

        if not pod:
            reasons.append('container_missing_pod_identity:{}'.format(cid[:12]))
            containers.append({'pod': '', 'container': name, 'pid': pid, 'state': 'UNKNOWN',
                               'reason': 'missing kubernetes pod identity'})
            continue

        if exclude_re and exclude_re.search(pod):
            reasons.append('excluded_pod_present:{}'.format(pod))

        process = PROC / str(pid)
        try:
            ns = os.readlink(process / 'ns/mnt')
            user_ns = os.readlink(process / 'ns/user')
            mounts = mountinfo(process / 'mountinfo')
        except ERRORS as error:
            reasons.append('container_proc_inspect_failed:{}:{}'.format(pod, error))
            containers.append({'pod': pod, 'container': name, 'pid': pid, 'state': 'UNKNOWN', 'reason': str(error)})
            continue

        discovered_ns.add(ns)

        for source, destination in matched_pairs:
            entry = {
                'pod': pod,
                'container': name,
                'pid': pid,
                'source': source,
                'destination': destination,
            }
            if not absolute_path(destination) or destination == '/':
                entry.update(state='UNKNOWN', reason='invalid destination')
                reasons.append('container_layout_not_repairable:{}:invalid destination'.format(pod))
                containers.append(entry)
                continue

            exact = [row for row in mounts if row.path == destination]
            if len(exact) != 1:
                entry.update(state='UNKNOWN', reason='container mount missing or stacked')
                reasons.append('container_layout_not_repairable:{}:missing or stacked'.format(pod))
                containers.append(entry)
                continue

            old = exact[0]
            entry.update(device=old.device, readonly=readonly(old))
            if (old.fstype not in DINGOFS_TYPES or old.source != host.source
                    or old.root != expected_root(host, source)):
                entry.update(state='UNKNOWN', reason='filesystem identity or mount root differs')
                reasons.append('container_layout_not_repairable:{}:identity differs'.format(pod))
                containers.append(entry)
                continue

            if old.device == host.device:
                state = 'LIVE'
            elif probe_path(process / 'root' / destination.lstrip('/')).get('errno') == errno.ENOTCONN:
                state = 'STALE'
            else:
                entry.update(state='UNKNOWN', reason='disconnect unconfirmed')
                reasons.append('container_mount_state_unknown:{}'.format(pod))
                containers.append(entry)
                continue

            entry['state'] = state
            layout_err = check_layout(host, host_rows, mounts, old, source, allow_rw=args.allow_rw)
            if not layout_err and ns == host_ns:
                layout_err = 'container uses the host mount namespace'
            if not layout_err and user_ns != host_user_ns:
                layout_err = 'container and host use different user namespaces'
            if layout_err:
                entry['reason'] = layout_err
                reasons.append('container_layout_not_repairable:{}:{}'.format(pod, layout_err))
                containers.append(entry)
                continue

            old_ids = {m.id for m in mounts if m.device == old.device}
            holders = namespace_holders(ns, old.device, old_ids)
            entry['holders'] = holders[:10]
            if holders:
                entry['reason'] = 'processes retain references to the mount'
                reasons.append('container_retains_mount_reference:{}'.format(pod))
                containers.append(entry)
                continue

            entry['repairable'] = True
            containers.append(entry)
            if pod not in repair_pods:
                repair_pods.append(pod)

    untracked = find_untracked_private_namespaces(host.device, host_ns, discovered_ns)
    if untracked:
        reasons.append('untracked_private_mount_namespace:{}'.format(len(untracked)))

    repair_pods.sort()
    eligible = len(reasons) == 0
    mode = 'idle' if (eligible and not repair_pods) else ('quiet_remount' if eligible else 'blocked')
    return {
        'eligible': eligible,
        'mode': mode,
        'reasons': reasons,
        'mount_point': host.path,
        'fsname': host.source.split(':', 1)[1],
        'host_device': host.device,
        'expected_unit': args.expected_unit or '',
        'unit_state': proc_info['unit_state'],
        'client_pid': proc_info['client_pid'],
        'access_log': log_report,
        'host_holders': host_holders[:10],
        'untracked_private_ns': untracked[:10],
        'repair_pods': repair_pods,
        'container_count': len(containers),
        'containers': containers,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mount-point', required=True, help='absolute host DingoFS mount point')
    parser.add_argument('--fsname', required=True, help='expected DingoFS filesystem name')
    parser.add_argument('--expected-unit', default='', help='expected active systemd unit name')
    parser.add_argument('--log-dir', default='', help='DingoFS client log directory (auto-detected if empty)')
    parser.add_argument('--quiet-hours', type=float, default=24.0, help='required quiet period in hours (default: 24)')
    parser.add_argument('--allow-rw', action='store_true', help='allow remounting writable (rw) container mounts')
    parser.add_argument('--allow-short-log', action='store_true', help='allow logs shorter than --quiet-hours')
    parser.add_argument('--all-namespaces', action='store_true', help='include namespaces outside cci*')
    parser.add_argument('--exclude-pod-regex', default='', help='regex matching namespace/pod names to refuse')
    parser.add_argument('--json', action='store_true', help='print JSON report')
    args = parser.parse_args(argv)

    try:
        if sys.platform != 'linux' or os.geteuid() != 0:
            raise ValueError('run as root on the Linux container host')
        if not absolute_path(args.mount_point) or args.mount_point == '/':
            raise ValueError('--mount-point must be a normalized absolute path below /')
        report = evaluate(args)
    except ERRORS as error:
        payload = {'eligible': False, 'mode': 'error', 'error': str(error), 'mount_point': args.mount_point}
        if args.json:
            print(json.dumps(payload))
        else:
            print('ERROR: {}'.format(error), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report))
    else:
        status = 'ELIGIBLE' if report['eligible'] else 'INELIGIBLE'
        print('{} mode={} pods={} ops={} reasons={}'.format(
            status, report['mode'], len(report['repair_pods']),
            report['access_log']['business_ops_in_window'],
            ','.join(report['reasons']) or 'none',
        ))
    return 0 if report['eligible'] else 1


if __name__ == '__main__':
    sys.exit(main())
