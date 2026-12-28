"""Offline ACP and real reader subprocess tests; no sign-in, provider or private projects."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import runpy
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from freehand_scheduler.__main__ import check_files, execute
from freehand_scheduler.config import read_config
from freehand_scheduler import reader
from freehand_scheduler.reader import read_command


FAKE = r'''
import json, os, subprocess, sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('freehand 0.1.6')
    sys.exit()
assert sys.argv[1:] == ['--model', 'fixture', '--effort', 'high', 'acp']
profile = Path(os.environ['FREEHAND_HOME'])
sid = 'agent-session'
def send(**value):
    print(json.dumps({'jsonrpc': '2.0', **value}), flush=True)

def update(event, **fields):
    send(method='session/update', params={'sessionId': sid, 'update': {'sessionUpdate': event, **fields}})

def text(message):
    update('agent_message_chunk', content={'type': 'text', 'text': message})

for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get('id')
    if msg['method'] == 'initialize':
        send(id=rid, result={'protocolVersion': 1})
    elif msg['method'] == 'session/new':
        path = profile/'sessions'/sid
        path.mkdir(parents=True, exist_ok=True)
        (path/'config.json').write_text(json.dumps({'project_instructions': not (profile/'reject').exists(),
            'workdir': str(Path.cwd()), 'model': 'fixture', 'reasoning_effort': 'high'}))
        send(id=rid, result={'sessionId': sid})
    elif msg['method'] == 'session/cancel':
        break
    elif msg['method'] == 'session/prompt':
        prompt = msg['params']['prompt'][0]['text']
        write = prompt.startswith('This scheduled maintenance job')
        if write:
            prompt = json.loads(prompt.split('\n\n',1)[1])['task']
        data = json.loads(prompt.split('\n',1)[1])
        (profile/'seen.json').write_text(json.dumps(data))
        mode = data['task']
        if mode == 'no reads':
            text('should not succeed')
            send(id=rid, result={'stopReason':'end_turn'})
            continue
        if mode == 'permission':
            send(method='session/request_permission', id=rid, params={})
            assert json.loads(sys.stdin.readline())['result']['outcome']['outcome'] == 'cancelled'
            (profile/'denied').touch()
            continue
        text('Progress, not part of the final answer')
        update('tool_call', toolCallId='1', kind='execute', status='in_progress')
        if mode == 'incomplete':
            text('should not apply')
            send(id=rid, result={'stopReason':'end_turn'})
            continue
        command = 'lines notes.md 1 1' if mode == 'missing receipt' else mode
        if mode == 'all parts':
            names = list(data['sources'])
            command = 'cat ' + names[0]
        read = subprocess.run(['bash','-lc',command], text=True, capture_output=True)
        update('tool_call_update', toolCallId='1', status='in_progress')
        update('tool_call_update', toolCallId='1', status='completed')
        if mode == 'missing receipt':
            # ACP claims a second completion but no corresponding reader finished.
            update('tool_call', toolCallId='2', kind='execute', status='in_progress')
            update('tool_call_update', toolCallId='2', status='completed')
        report = read.stdout.strip() or 'unexpected result'
        if mode == 'all parts':
            packet = read.stdout
            for i, name in enumerate(names[1:], 2):
                update('tool_call', toolCallId=str(i), kind='execute', status='in_progress')
                packet += subprocess.run(['bash', '-lc', 'cat ' + name], text=True,
                                         capture_output=True, check=True).stdout
                update('tool_call_update', toolCallId=str(i), status='completed')
            assert packet.split('\n', 1)[1] == 'test' * 18000
            report = 'Read all parts'
        text(json.dumps({'summary':report, 'files':{'out.md':report}}) if write else report)
        send(id=rid, result={'stopReason':'end_turn'})
'''


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root / 'test project'
        self.cwd.mkdir()
        self.profile = self.root / 'profile'
        skill = self.profile / 'skills/sample'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('sample skill content')
        self.settings = self.profile / 'config.json'
        self.settings.write_text(json.dumps({'projects': {str(self.cwd): 'trusted'}}))
        env = patch.dict(os.environ, {'FREEHAND_HOME': str(self.profile)})
        env.start()
        self.addCleanup(env.stop)
        self.notes = self.cwd / 'notes.md'
        self.notes.write_text('first\nsecond\n' + 'more\n' * 90000)
        cli = self.root / 'fixture'
        cli.write_text(f'#!{sys.executable}\n' + FAKE)
        cli.chmod(0o700)
        self.prompt = self.root / 'prompt.md'
        self.prompt.write_text('lines notes.md 1 1')
        self.path = self.root / 'jobs.toml'
        self.source = '''timezone = "UTC"
freehand = "fixture"
[[jobs]]
id = "example"
mode = "agent"
at = "10:00"
enabled = true
working_directory = "test project"
prompt_file = "prompt.md"
read_files = ["notes.md"]
skills = []
model = "fixture"
effort = "high"
memory = true
timeout_seconds = 6
'''
        self.path.write_text(self.source)
        self.cfg = read_config(self.path)
        self.now = datetime(2026, 11, 1, 10, 1, tzinfo=UTC)

    def results(self):
        with contextlib.closing(sqlite3.connect(self.cfg.state_directory / 'runs.sqlite3')) as db:
            return db.execute('SELECT status, tool_calls, report FROM runs ORDER BY rowid').fetchall()

    def seen(self):
        return json.loads((self.profile / 'seen.json').read_text())

    @unittest.skipUnless(os.environ.get('FREEHAND_TEST_FAKES'), 'opt in with the trusted Freehand tests/fakes.py')
    def test_real_freehand_reader_offline(self):
        fixture = runpy.run_path(os.environ['FREEHAND_TEST_FAKES'])
        call, say = fixture['call'], fixture['say']
        cli = shutil.which('freehand')
        self.assertIsNotNone(cli)
        wrapper = self.root / 'fixture'
        wrapper.write_text('#!/bin/sh\nexport UNIT_LOCAL_KEY=offline-fixture\nexec ' + shlex.quote(cli) + ' "$@"\n')
        self.path.write_text(self.source.replace('timeout_seconds = 6', 'timeout_seconds = 20'))
        cfg = read_config(self.path)
        snapshot = 'x' * (reader.MAX_OUTPUT - 8) + 'END_MARK'
        self.notes.write_text(snapshot)

        def command(i, text):
            return [call('bash', i, command=text, description='Read synthetic input', timeout_s=5)]

        def after_snapshot(request):
            self.notes.write_text('NEW_CONTENT')
            return command(1, 'cat notes.md')

        provider = fixture['FakeResponses']([
            after_snapshot, [say('SAVED_SUMMARY')],
            command(2, 'cat notes.md'), [say('NEXT_SUMMARY')],
            command(3, 'cat notes.md'), command(4, 'echo denied > unexpected'), [say('NOT_ACCEPTABLE')],
        ])
        self.addCleanup(provider.close)
        self.assertTrue(provider.url.startswith('http://127.0.0.1:'))
        self.settings.write_text(json.dumps(dict(
            projects={str(self.cwd): 'trusted'}, provider='openai-responses', api_base=provider.url,
            api_key_env='UNIT_LOCAL_KEY', session_titles='off', proactive_suggestions=False,
            update_check=False, model_catalog_url=None)))
        check_files(cfg)
        self.assertFalse(provider.requests)
        for day in (0, 0, 1):
            self.assertEqual(execute(cfg, now=self.now + timedelta(days=day)), 0)
        self.assertEqual(len(provider.requests), 4)
        self.assertNotIn('END_MARK', json.dumps(provider.requests[0]))
        self.assertIn(snapshot, json.dumps(provider.requests[1]))
        self.assertNotIn('NEW_CONTENT', json.dumps(provider.requests[1]))
        self.assertIn('NEW_CONTENT', json.dumps(provider.requests[3]))
        self.assertIn('SAVED_SUMMARY', json.dumps(provider.requests[2]))
        self.assertEqual(self.results(), [('succeeded', 1, 'SAVED_SUMMARY'), ('succeeded', 1, 'NEXT_SUMMARY')])
        self.assertEqual(execute(cfg, now=self.now + timedelta(days=2)), 1)
        self.assertGreaterEqual(len(provider.requests), 6)
        self.assertEqual(self.results()[-1][0], 'failed')
        self.assertFalse((self.cwd / 'unexpected').exists())

    def test_strict_opt_in(self):
        for key, bad in [('mode', '"report"'), ('mode', '"shell"'), ('memory', '1'),
                         ('effort', '"bad"'), ('model', '"--bad"'), ('read_files', '["../notes.md"]'),
                         ('skills', '["../sample"]')]:
            with self.subTest(key=key):
                self.path.write_text('\n'.join(f'{key} = {bad}' if line.startswith(key + ' =') else line
                                               for line in self.source.splitlines()))
                with self.assertRaises(ValueError):
                    read_config(self.path)

    def test_trust_hooks_and_mcp(self):
        for extra in [{'projects': {}}, {'hooks': {'pre_bash': ['test']}}, {'mcp_servers': {'server': {}}}]:
            self.settings.write_text(json.dumps({'projects': {str(self.cwd): 'trusted'}, **extra}))
            with self.assertRaises(ValueError):
                check_files(self.cfg)
        self.assertFalse((self.profile / 'sessions').exists())

    def test_recheck_session_before_prompt(self):
        (self.profile / 'reject').touch()
        self.assertEqual(execute(self.cfg, now=self.now), 1)
        self.assertFalse((self.profile / 'seen.json').exists())

    def test_large_read_and_scoped_memory(self):
        check_files(self.cfg)
        self.assertEqual(execute(self.cfg, now=self.now), 0)
        self.assertEqual(execute(self.cfg, now=self.now), 0)
        self.assertEqual(self.results(), [('succeeded', 1, 'first')])
        self.assertIsNone(self.seen()['previous_success'])
        self.assertEqual(self.seen()['sources']['notes.md'], 90002)
        self.prompt.write_text('lines notes.md 2 2')
        self.assertEqual(execute(self.cfg, 'example'), 0)
        self.assertEqual(self.seen()['previous_success'], 'first')
        self.assertEqual(self.results()[-1], ('succeeded', 1, 'second'))
        self.path.write_text(self.source.replace('id = "example"', 'id = "other"'))
        self.assertEqual(execute(read_config(self.path), 'other'), 0)
        self.assertIsNone(self.seen()['previous_success'])

    def test_explicit_skill_read(self):
        self.path.write_text(self.source.replace('skills = []', 'skills = ["sample"]').replace(
            'read_files = ["notes.md"]', 'read_files = []'))
        self.prompt.write_text('cat @skill/sample')
        self.assertEqual(execute(read_config(self.path), 'example'), 0)
        self.assertEqual(self.results(), [('succeeded', 1, 'sample skill content')])

    def test_missing_input_is_not_success(self):
        for task in ('no reads', 'cat notes.md', 'search notes.md absent'):
            self.prompt.write_text(task)
            self.assertEqual(execute(self.cfg, 'example'), 1)
        self.path.write_text(self.source.replace('skills = []', 'skills = ["sample"]'))
        self.prompt.write_text('lines notes.md 1 1')
        self.assertEqual(execute(read_config(self.path), 'example'), 1)

    def test_no_memory_without_opt_in(self):
        self.path.write_text(self.source.replace('memory = true', ''))
        for _ in range(2):
            self.assertEqual(execute(read_config(self.path), 'example'), 0)
            self.assertIsNone(self.seen()['previous_success'])

    def test_refused_or_incomplete_tool_preserves_files_and_memory(self):
        self.path.write_text(self.source + 'write_files = ["out.md"]\n')
        cfg = read_config(self.path)
        self.assertEqual(execute(cfg, now=self.now), 0)
        for index, command in enumerate(['cat missing.md', 'cat notes.md; touch side-effect', 'incomplete', 'permission', 'missing receipt']):
            with self.subTest(command=command):
                self.prompt.write_text(command)
                self.assertEqual(execute(cfg, now=self.now + timedelta(days=index + 1)), 1)
                self.assertIn('first', self.seen()['previous_success'])
                self.assertEqual((self.cwd / 'out.md').read_text(), 'first')
                self.assertFalse((self.cwd / 'side-effect').exists())
        self.assertTrue((self.profile / 'denied').exists())

    def test_reject_linked_and_oversized_inputs(self):
        self.notes.rename(self.root / 'outside')
        self.notes.symlink_to(self.root / 'outside')
        with self.assertRaises(OSError):
            check_files(self.cfg)
        self.notes.unlink()
        self.notes.hardlink_to(self.root / 'outside')
        with self.assertRaises(ValueError):
            check_files(self.cfg)
        self.notes.unlink()
        self.notes.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            check_files(self.cfg)

    def test_literal_search_and_output_bound(self):
        docs = {'with spaces.md': 'abc\n.*\nmore', 'big': 'x' * 25000}
        self.assertEqual(read_command("search 'with spaces.md' '.*'", docs), ('with spaces.md', '2: .*'))
        with self.assertRaises(OverflowError):
            read_command('cat big', docs)
        with self.assertRaises(ValueError):
            read_command('lines big 0 2', docs)

    def test_reader_stdout_byte_limit_and_coverage(self):
        script = self.root / 'reader.py'
        script.write_bytes(Path(reader.__file__).read_bytes())
        for unit in ('a', '界'):
            exact = unit * (24 * 1024 // len(unit.encode()))
            for extra in ('', 'x'):
                with self.subTest(unit=unit, extra=extra):
                    marker = self.root / 'read-0'
                    marker.unlink(missing_ok=True)
                    (self.root / 'documents.json').write_text(json.dumps({'notes.md': exact + extra}))
                    output = subprocess.check_output([sys.executable, '-I', '-S', '-B', str(script),
                                                      '-lc', 'cat notes.md'])
                    if extra:
                        self.assertIn(b'exceeds 24 KiB', output)
                    else:
                        self.assertEqual(len(output), 24576)
                        self.assertEqual(output, exact.encode())
                    self.assertEqual(marker.exists(), not extra)
        self.assertEqual((self.root / 'receipts').read_bytes(), b'....')

    def evidence_job(self, program, *, include_notes=False):
        helper = self.root / 'sample.py'
        helper.write_text(program)
        helper.chmod(0o600)
        digest = hashlib.sha256(helper.read_bytes()).hexdigest()
        source = self.source if include_notes else self.source.replace('read_files = ["notes.md"]', '')
        self.path.write_text(source + f'''write_files = ["out.md"]
[jobs.evidence]
helper = "sample.py"
sha256 = "{digest}"
max_age_seconds = 180
timeout_seconds = 1
''')
        self.path.chmod(0o600)
        self.prompt.write_text('cat @evidence')
        return read_config(self.path)

    FRESH = '''import json, os, sys
from datetime import datetime, timezone
assert len(sys.argv) == 1 and sys.flags.isolated and sys.flags.no_site
assert 'FREEHAND_HOME' not in os.environ and 'SCHEDULED_SLOT' in os.environ
with open('calls', 'a') as target:
    target.write('1')
print(json.dumps({'healthy':True, 'observed_at':datetime.now(timezone.utc).isoformat(), 'text':'fresh synthetic data'}))
'''

    def test_only_real_run_collects_once_before_update(self):
        cfg = self.evidence_job(self.FRESH)
        check_files(cfg)
        self.assertFalse((self.root / 'calls').exists())
        self.assertEqual(execute(cfg, now=self.now), 0)
        self.assertEqual(execute(cfg, now=self.now), 0)
        self.assertEqual((self.root / 'calls').read_text(), '1')
        self.assertIn('fresh synthetic data', (self.cwd / 'out.md').read_text())
        self.assertEqual(self.results()[0][:2], ('succeeded', 1))

    def test_helper_identity_and_inactive_trust(self):
        cfg = self.evidence_job(self.FRESH)
        helper = self.root / 'sample.py'
        helper.write_text(self.FRESH + '# edited')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            check_files(cfg)
        self.assertEqual(execute(cfg, 'example'), 1)
        helper.write_text(self.FRESH)
        (self.profile / 'reject').touch()
        self.assertEqual(execute(cfg, 'example'), 1)
        self.assertFalse((self.root / 'calls').exists())
        helper.chmod(0o666)
        with self.assertRaises(ValueError):
            check_files(cfg)
        helper.rename(self.root / 'original')
        helper.symlink_to('original')
        with self.assertRaises(OSError):
            check_files(cfg)

    def test_unhealthy_helper_stops_before_prompt(self):
        for program in ["import sys; print('private-text', file=sys.stderr); sys.exit(1)",
                        "print('private-text' * 18000)", "import time; time.sleep(10)",
                        "print('private-text')", self.FRESH.replace('True', 'False')]:
            with self.subTest(case=program[:20]):
                cfg = self.evidence_job(program)
                self.assertEqual(execute(cfg, 'example'), 1)
                self.assertFalse((self.profile / 'seen.json').exists())
                self.assertFalse((self.cwd / 'out.md').exists())
        with contextlib.closing(sqlite3.connect(cfg.state_directory / 'runs.sqlite3')) as db:
            errors = str(db.execute('SELECT error FROM runs').fetchall())
            self.assertNotIn('private-text', errors)
            self.assertIn('timed out', errors)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM agent_memory').fetchone()[0], 0)

    def test_evidence_must_be_read_in_full(self):
        cfg = self.evidence_job(self.FRESH, include_notes=True)
        self.prompt.write_text('lines notes.md 1 1')
        self.assertEqual(execute(cfg, 'example'), 1)
        self.assertFalse((self.cwd / 'out.md').exists())
        with self.assertRaises(ValueError):
            read_command('lines @evidence 1 1', {'@evidence': 'two\nlines'})

    def test_complete_large_evidence_updates_output(self):
        cfg = self.evidence_job(self.FRESH.replace("'fresh synthetic data'", "'test' * 18000"))
        self.prompt.write_text('all parts')
        self.assertEqual(execute(cfg, 'example'), 0)
        self.assertEqual(list(self.seen()['sources']), ['@evidence/1', '@evidence/2', '@evidence/3'])
        self.assertEqual(self.results()[0][:2], ('succeeded', 3))
        self.assertEqual((self.cwd / 'out.md').read_text().strip(), 'Read all parts')

    def test_partial_large_evidence_not_accepted(self):
        cfg = self.evidence_job(self.FRESH.replace("'fresh synthetic data'", "'test' * 18000"))
        self.prompt.write_text('cat @evidence/1')
        self.assertEqual(execute(cfg, 'example'), 1)
        self.assertFalse((self.cwd / 'out.md').exists())
        self.assertIn('@evidence/3', self.seen()['sources'])

    def test_whitespace_search_does_not_prove_project_or_skill_coverage(self):
        for name in ('notes.md', '@skill/sample'):
            with self.subTest(name=name):
                source = self.source + 'write_files = ["out.md"]\n'
                if name == 'notes.md':
                    self.notes.write_text('   \n')
                else:
                    source = source.replace('skills = []', 'skills = ["sample"]').replace(
                        'read_files = ["notes.md"]', 'read_files = []')
                    (self.profile / 'skills/sample/SKILL.md').write_text('   \n')
                self.path.write_text(source)
                self.prompt.write_text(f"search {name} ' '")
                self.assertEqual(execute(read_config(self.path), 'example'), 1)
                self.assertFalse((self.cwd / 'out.md').exists())
                with contextlib.closing(sqlite3.connect(self.cfg.state_directory / 'runs.sqlite3')) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM agent_memory').fetchone()[0], 0)

    def test_evidence_prefix_does_not_reserve_project_names(self):
        (self.cwd / '@evidence-notes.md').write_text('example\n' * 5000)
        self.path.write_text(self.source.replace('notes.md', '@evidence-notes.md'))
        self.prompt.write_text('lines @evidence-notes.md 1 1')
        self.assertEqual(execute(read_config(self.path), 'example'), 0)
        self.assertEqual(self.results(), [('succeeded', 1, 'example')])
