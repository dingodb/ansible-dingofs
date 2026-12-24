"""WeCom limits for dingo-error-report.sh: merged messages, 4096 bytes, 20 per minute."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).parents[1] / 'roles/error_monitor/files/dingo-error-report.sh'
DATE = '20261224'
SERVICE = 'dingo-cache-v5.2'

STUBS = {
    'flock': 'exit 0',
    'ansible': 'echo "  hosts:"; for h in $STUB_HOSTS; do echo "    $h"; done',
    'ansible-playbook': '''for a in "$@"; do case $a in em_status_dir=*) dir=${a#*=};; esac; done
for h in $STUB_HOSTS; do
  case " $STUB_DOWN " in
    *" $h "*) echo "fatal: [$h]: UNREACHABLE! => connect to host 10.0.0.${h#node-} port 22: timed out";;
    *) touch "$dir/$h.ok";;
  esac
done''',
    # replies come from $STUB_REPLIES, one errcode per call; the last one repeats
    'curl': '''while (($#)); do [[ $1 == -d ]] && { printf '%s\\n' "$2" | jq -c . >> "$STUB_DIR/sent"; }; shift; done
n=$(wc -l < "$STUB_DIR/sent")
read -r -a r <<<"${STUB_REPLIES:-0}"
i=$((n - 1)); ((i >= ${#r[@]})) && i=$((${#r[@]} - 1))
echo "{\\"errcode\\":${r[i]}}"''',
    'sleep': 'echo "$1" >> "$STUB_DIR/sleeps"',
}


@unittest.skipUnless(shutil.which('jq') and shutil.which('md5sum'), 'needs jq and md5sum')
class ErrorReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.root / 'monitor'
        (self.root / 'bin').mkdir()
        for name, body in STUBS.items():
            path = self.root / 'bin' / name
            path.write_text('#!/usr/bin/env bash\n%s\n' % body)
            path.chmod(0o755)

    def add_errors(self, host, lines, service=SERVICE):
        day = self.local / host / DATE
        day.mkdir(parents=True, exist_ok=True)
        (day / (service + '.ERROR')).write_text(''.join(line + '\n' for line in lines))
        (day / 'md5sum.txt').write_text(''.join(
            '%s  %s\n' % (hashlib.md5(f.read_bytes()).hexdigest(), f.name)
            for f in day.glob('*.ERROR')))

    def run_report(self, hosts, replies='0', down=()):
        for name in ('sent', 'sleeps'):
            (self.root / name).write_text('')
        env = dict(os.environ, PATH='%s:%s' % (self.root / 'bin', os.environ['PATH']),
                   ENV_FILE=os.devnull, WECHAT_KEY='test', ANSIBLE_DIR=str(self.root),
                   LOCAL_ROOT=str(self.local), STUB_DIR=str(self.root),
                   STUB_HOSTS=' '.join(hosts), STUB_DOWN=' '.join(down), STUB_REPLIES=replies)
        result = subprocess.run(['bash', str(SCRIPT), '--date', DATE], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.sleeps = [int(x) for x in (self.root / 'sleeps').read_text().split()]
        return [json.loads(x)['markdown_v2']['content']
                for x in (self.root / 'sent').read_text().splitlines()]

    def committed(self):
        return sorted(p.parent.name for p in (self.local / '.state' / DATE).glob('*/*') if p.is_file())

    def distinct_hosts(self, count):
        hosts = ['node-%d' % i for i in range(count)]
        for i, host in enumerate(hosts):
            self.add_errors(host, ['E%s 10:00:0%d.000001 77 io.cc:%d] 写入失败%s 第%d类' %
                                   (DATE, n, n, '错' * 40, i) for n in range(5)])
        return hosts

    def test_same_error_on_many_hosts_is_merged_into_one_block(self):
        hosts = ['node-%d' % i for i in range(30)]
        for i, host in enumerate(hosts):
            self.add_errors(host, ['E%s 10:00:%02d.%06d %d mds.cc:42] connect timeout ino=%d' %
                                   (DATE, i, i, 1000 + i, 900000 + i)])
        sent = self.run_report(hosts)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count('connect timeout'), 1)
        self.assertIn('30 节点', sent[0])
        self.assertEqual(len(self.committed()), 30)

    def test_different_errors_stay_separate(self):
        self.add_errors('node-1', ['E%s 10:00:00.1 7 a.cc:1] disk full errno=28' % DATE])
        self.add_errors('node-2', ['E%s 10:00:00.1 7 a.cc:1] disk full errno=5' % DATE])
        text = '\n'.join(self.run_report(['node-1', 'node-2']))
        self.assertIn('errno=28', text)
        self.assertIn('errno=5\n', text)

    def test_messages_respect_byte_limit_and_pace(self):
        hosts = self.distinct_hosts(40)
        sent = self.run_report(hosts)
        self.assertGreater(len(sent), 1)
        self.assertLess(len(sent), 20)
        for message in sent:
            self.assertLessEqual(len(message.encode()), 4096)
        for i in range(40):
            self.assertIn('第%d类' % i, '\n'.join(sent))
        self.assertEqual(len(self.sleeps), len(sent) - 1)
        self.assertTrue(all(s >= 4 for s in self.sleeps), self.sleeps)
        self.assertEqual(len(self.committed()), 40)

    def test_oversized_block_is_truncated_to_the_limit(self):
        self.add_errors('node-1', ['E%s 10:00:00.1 7 b.cc:%d] %s' % (DATE, n, '错' * 130) for n in range(20)])
        os.environ['NOTIFY_LINES'] = '20'
        self.addCleanup(os.environ.pop, 'NOTIFY_LINES')
        sent = self.run_report(['node-1'])
        self.assertEqual(len(sent), 1)
        self.assertLessEqual(len(sent[0].encode()), 4096)
        self.assertEqual(sent[0].count('```'), 2)
        self.assertIn('b.cc:19]', sent[0])          # the newest line survives
        self.assertNotIn('b.cc:0]', sent[0])        # the oldest is dropped

    def test_every_host_is_named_even_when_the_list_is_long(self):
        hosts = ['hd02-gpu1-%04d' % i for i in range(300)]
        for host in hosts:
            self.add_errors(host, ['E%s 10:00:00.1 7 a.cc:1] boom' % DATE])
        sent = self.run_report(hosts)
        for message in sent:
            self.assertLessEqual(len(message.encode()), 4096)
        for host in hosts:
            self.assertIn(host, '\n'.join(sent))
        self.assertEqual(len(self.committed()), 300)

    def test_rate_limit_waits_and_retries(self):
        self.add_errors('node-1', ['E%s 10:00:00.1 7 a.cc:1] boom' % DATE])
        sent = self.run_report(['node-1'], replies='45009 0')
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertTrue(any(s >= 60 for s in self.sleeps), self.sleeps)
        self.assertEqual(self.committed(), ['node-1'])

    def test_persistent_rate_limit_stops_and_commits_nothing(self):
        hosts = self.distinct_hosts(40)
        sent = self.run_report(hosts, replies='45009')
        self.assertEqual(len(set(sent)), 1)
        self.assertEqual(len(sent), 4)
        self.assertEqual(self.committed(), [])

    def test_other_send_error_only_holds_back_that_message(self):
        hosts = self.distinct_hosts(40)
        sent = self.run_report(hosts, replies='93000 0')
        self.assertGreater(len(sent), 1)
        self.assertTrue(0 < len(self.committed()) < 40)
        retried = self.run_report(hosts)
        self.assertEqual(len(retried), 1)
        self.assertEqual(len(self.committed()), 40)

    def test_unchanged_errors_are_not_resent(self):
        self.add_errors('node-1', ['E%s 10:00:00.1 7 a.cc:1] boom' % DATE])
        self.assertEqual(len(self.run_report(['node-1'])), 1)
        self.assertEqual(self.run_report(['node-1']), [])

    def test_unreachable_hosts_are_merged_and_reported_once(self):
        hosts = ['node-%d' % i for i in range(20)]
        sent = self.run_report(hosts, down=hosts)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count('UNREACHABLE'), 1)
        self.assertIn('20 节点', sent[0])
        self.assertEqual(self.run_report(hosts, down=hosts), [])


if __name__ == '__main__':
    unittest.main()
