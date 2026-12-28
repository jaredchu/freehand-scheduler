"""Fictional ACP project only. No real profile, CLI or network required."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import runpy
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from freehand_scheduler.__main__ import SUPPORTED_VERSIONS, check_files, execute, main, read_config


CLI = r'''
import json, os, subprocess, sys, uuid
from pathlib import Path
profile = Path(os.environ['FREEHAND_HOME'])
if sys.argv[1:] == ['--version']:
    (profile/'version_checked').touch()
    print('freehand 0.1.5')
    sys.exit()
(profile/'metadata.json').write_text(json.dumps({k:v for k,v in os.environ.items() if k.startswith('SCHEDULED_')}))
assert sys.argv[1:] == ['--model','fixture','--effort','high','acp']
assert 'EXTRA_TEST_ENV' not in os.environ
sid = uuid.uuid4().hex
case = (profile/'case').read_text()

def send(**fields):
    print(json.dumps({'jsonrpc':'2.0', **fields}), flush=True)

def update(event, **fields):
    send(method='session/update', params={'sessionId':sid, 'update':{'sessionUpdate':event, **fields}})

def text(s):
    update('agent_message_chunk', content={'type':'text', 'text':s})

for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get('id')
    if msg['method'] == 'initialize':
        send(id=rid, result={'protocolVersion':1})
    elif msg['method'] == 'session/new':
        assert msg['params'] == {'cwd':str(Path.cwd()), 'mcpServers':[]}
        session = profile/'sessions'/sid
        session.mkdir(parents=True)
        cfg = dict(project_instructions=True, workdir=str(Path.cwd()), model='fixture', reasoning_effort='high')
        if case in cfg or case in ('hooks', 'mcp_servers'):
            cfg[case] = 'not approved'
        (session/'config.json').write_text(json.dumps(cfg))
        send(id=rid, result={'sessionId':sid})
    elif msg['method'] == 'session/cancel':
        (profile/'cancelled').touch()
        send(id=rid, result={})
        break
    elif msg['method'] == 'session/prompt':
        assert msg['params']['sessionId'] == sid
        (profile/'prompt').write_text(msg['params']['prompt'][0]['text'])
        if case == 'permission':
            send(method='session/request_permission', id=rid, params={})
            assert json.loads(sys.stdin.readline())['result']['outcome']['outcome']=='cancelled'
            (profile/'denied').touch()
            continue
        if case == 'stall':
            continue
        if case != 'quiet':
            text('Partial answer')
            update('tool_call', toolCallId='first', kind='execute', status='in_progress')
            if case.startswith('progress-'):
                text('Still running; no final report')
                update('tool_call_update', toolCallId='first', status=case.split('-')[1])
                send(id=rid, result={'stopReason':'end_turn'})
                continue
            if case == 'recover':
                update('tool_call_update', toolCallId='first', status='failed')
                update('tool_call', toolCallId='retry', kind='execute', status='in_progress')
            if case != 'unfinished':
                subprocess.run(['bash','-c','printf x >> fictional.txt'], check=True)
                update('tool_call_update', toolCallId='retry' if case=='recover' else 'first', status='completed')
        text('Final answer')
        send(id=rid, result={'stopReason':'end_turn'})
'''


class NativeTests(unittest.TestCase):
    slot = datetime(2026, 1, 2, 10, tzinfo=UTC)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'fictional project'
        self.profile = self.root / 'profile'
        self.project.mkdir()
        self.profile.mkdir()
        self.settings = self.profile / 'config.json'
        self.trust = {'projects': {str(self.project): 'trusted'}}
        self.settings.write_text(json.dumps(self.trust))
        self.case = self.profile / 'case'
        self.case.write_text('normal')
        self.env = patch.dict(os.environ, FREEHAND_HOME=str(self.profile), HOME=str(self.root), EXTRA_TEST_ENV='unused')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.command = self.root / 'cli'
        self.command.write_text(f'#!{sys.executable}\n' + CLI)
        self.command.chmod(0o700)
        self.prompt = self.root / 'prompt.md'
        self.prompt.write_bytes(b'Fictional task\r\nLine 2\r\n')
        self.pin = hashlib.sha256(self.prompt.read_bytes()).hexdigest()
        self.path = self.root / 'jobs.toml'
        self.job = dict(id='fiction', mode='native', enabled=True, at='10:00', model='fixture', effort='high',
                        working_directory=str(self.project), prompt_file='prompt.md', prompt_sha256=self.pin,
                        allow_user_commands=True, timeout_seconds=5)

    def config(self, **changes):
        fields = {**self.job, **changes}
        self.path.write_text('timezone="UTC"\nfreehand="cli"\n[[jobs]]\n' + ''.join(
            f'{k}={json.dumps(v)}\n' for k, v in fields.items() if v is not None))
        return read_config(self.path)

    def rows(self, cfg):
        with contextlib.closing(sqlite3.connect(cfg.state_directory/'runs.sqlite3')) as db:
            return db.execute('SELECT status, tool_calls, report, session_id FROM runs ORDER BY rowid').fetchall()

    def test_explicit_authority(self):
        for key in ('working_directory', 'model', 'effort', 'allow_user_commands', 'prompt_sha256'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.config(**{key: None})
        for value in (1, 'true', False):
            with self.assertRaises(ValueError):
                self.config(allow_user_commands=value)
        for changes in (dict(working_directory='.'), dict(prompt_sha256='A'*64), dict(prompt_sha256='0'*63),
                        dict(memory=False), dict(read_files=[]), dict(skills=[]), dict(actions=[]),
                        dict(write_files=[]), dict(evidence=False), dict(maintenance=False)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.config(**changes)
        for mode in ('report', 'agent', 'workspace'):
            with self.assertRaisesRegex(ValueError, 'native mode'):
                self.config(mode=mode, model=None, effort=None)

    def test_nonexecuting_checks_and_scheduled_only(self):
        for enabled in (False, True):
            cfg = self.config(enabled=enabled)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch('signal.signal'), patch('os.umask'):
                self.assertEqual(main(['--config', str(self.path), 'check']), 0)
            self.assertIn('NOT sandboxed', out.getvalue())
            with self.assertRaisesRegex(ValueError, 'manual run refused'):
                execute(cfg, 'fiction')
            self.assertEqual(execute(cfg, now=self.slot + timedelta(minutes=31 if enabled else 0)), 0)
            self.assertFalse(cfg.state_directory.exists())
            self.assertFalse((self.profile/'version_checked').exists())

    def test_two_fresh_sessions_and_duplicate(self):
        cfg = self.config()
        for delta in (0, 0, 1):
            self.assertEqual(execute(cfg, now=self.slot + timedelta(days=delta)), 0)
        rows = self.rows(cfg)
        self.assertEqual([r[:3] for r in rows], [('succeeded', 1, 'Final answer')]*2)
        self.assertNotEqual(rows[0][3], rows[1][3])
        self.assertEqual((self.project/'fictional.txt').read_text(), 'xx')
        self.assertEqual((self.profile/'prompt').read_text(), 'Fictional task\nLine 2')

    def test_no_tool_and_recovery(self):
        cfg = self.config()
        for n, case in enumerate(('quiet', 'recover')):
            self.case.write_text(case)
            self.assertEqual(execute(cfg, now=self.slot + timedelta(days=n)), 0)
        self.assertEqual([r[:3] for r in self.rows(cfg)], [('succeeded', 0, 'Final answer'),
                                                          ('succeeded', 2, 'Final answer')])

    def test_pin_verified_again_on_tick(self):
        cfg = self.config()
        check_files(cfg)
        self.prompt.write_bytes(self.prompt.read_bytes().replace(b'\r\n', b'\n'))
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            check_files(cfg)
        self.assertEqual(execute(cfg, now=self.slot), 1)
        self.assertFalse((self.profile/'version_checked').exists())
        self.prompt.write_text('restored')
        self.assertEqual(execute(self.config(prompt_sha256=hashlib.sha256(b'restored').hexdigest()), now=self.slot), 0)
        self.assertEqual(self.rows(cfg)[0][:3], ('failed', 0, None))

    def test_profile_and_trust_checks_never_change_settings(self):
        cfg = self.config()
        for n, d in enumerate(({}, {'hooks': {'pre_bash': ['test']}}, {'mcp_servers': {'test': {}}})):
            original = json.dumps({**self.trust, **d} if d else {})
            self.settings.write_text(original)
            with self.assertRaises(ValueError):
                check_files(cfg)
            self.assertEqual(execute(cfg, now=self.slot + timedelta(days=n)), 1)
            self.assertEqual(self.settings.read_text(), original)
        self.assertFalse((self.profile/'version_checked').exists())

    def test_project_and_state_separation(self):
        alias = self.root/'alias'
        alias.symlink_to(self.project, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'canonical'):
            check_files(self.config(working_directory=str(alias)))
        self.config()
        self.path.write_text('state_directory="alias/state"\n'+self.path.read_text())
        with self.assertRaisesRegex(ValueError, 'outside'):
            execute(read_config(self.path), now=self.slot)
        self.assertFalse((self.project/'state').exists())

    def test_wrong_session_rejected_before_prompt(self):
        cfg = self.config()
        for n, field in enumerate(('workdir', 'model', 'reasoning_effort', 'project_instructions', 'hooks', 'mcp_servers')):
            with self.subTest(field=field):
                self.case.write_text(field)
                self.assertEqual(execute(cfg, now=self.slot + timedelta(days=n)), 1)
                self.assertFalse((self.profile/'prompt').exists())

    def test_timeout_permission_and_unfinished_tool(self):
        cfg = self.config(timeout_seconds=1)
        for n, case in enumerate(('permission', 'unfinished', 'stall')):
            self.case.write_text(case)
            self.assertEqual(execute(cfg, now=self.slot + timedelta(days=n)), 1)
            (self.profile/'cancelled').unlink()
        self.assertTrue((self.profile/'denied').is_file())
        self.assertEqual([row[0] for row in self.rows(cfg)], ['failed']*3)

    def test_no_progress_only_report(self):
        cfg = self.config()
        for n, status in enumerate(('completed', 'failed')):
            with self.subTest(status=status):
                self.case.write_text('progress-' + status)
                self.assertEqual(execute(cfg, now=self.slot + timedelta(days=n)), 1)
                self.assertEqual(self.rows(cfg)[-1][:3], ('failed', 1, None))

    def test_state_not_on_native_path(self):
        self.config()
        self.path.write_text(f'state_directory="state{os.pathsep}fiction"\n'+self.path.read_text())
        cfg = read_config(self.path)
        self.assertEqual(execute(cfg, now=self.slot), 0)
        self.assertEqual(self.rows(cfg)[0][:3], ('succeeded', 1, 'Final answer'))

    @unittest.skipUnless(os.environ.get('FREEHAND_TEST_FAKES'), 'opt in with the trusted Freehand tests/fakes.py')
    def test_real_freehand_offline(self):
        # An explicitly selected local copy of upstream's test fixture, never installed by the scheduler.
        fixture = runpy.run_path(os.environ['FREEHAND_TEST_FAKES'])
        call, say = fixture['call'], fixture['say']
        cli = shutil.which('freehand')
        self.assertIsNotNone(cli)
        env = {'HOME': str(self.root), 'FREEHAND_HOME': str(self.profile), 'PATH': os.environ['PATH']}
        self.assertIn(subprocess.check_output([cli, '--version'], env=env, text=True).strip(),
                      SUPPORTED_VERSIONS)
        self.command.write_text('#!/bin/sh\nexport UNIT_LOCAL_KEY=offline-fixture\nexec ' + shlex.quote(cli) + ' "$@"\n')
        (self.project/'AGENTS.md').write_text('UNIT_PROJECT_RULE')
        (self.profile/'AGENTS.md').write_text('UNIT_USER_RULE')
        skill = self.profile/'skills/fictional'
        skill.mkdir(parents=True)
        (skill/'SKILL.md').write_text('---\nname: fictional\ndescription: example ability\n---\nCOMMAND_PLAN_ALPHA')
        (self.project/'fruit').write_text('fig\nmango\n')

        def command(i, text):
            return call('bash', i, command=text, description='Inspect the fictional fruit list', timeout_s=5)

        def follow_up(request):
            if 'COMMAND_PLAN_ALPHA' not in json.dumps(request):
                return [say('missing skill')]
            return [command(2, 'printf "%s\\n" "$SCHEDULED_JOB" "$SCHEDULED_SLOT" "$SCHEDULED_PROJECT" '
                               '"$SCHEDULED_DEADLINE_MONOTONIC" > run.txt; wc -l < fruit > count.txt; cat count.txt')]

        provider = fixture['FakeResponses']([[command(1, 'cat "$FREEHAND_HOME/skills/fictional/SKILL.md"')],
                                             follow_up, [say('COUNTED')], [say('NO_CHANGE')]])
        self.addCleanup(provider.close)
        self.assertTrue(provider.url.startswith('http://127.0.0.1:'))
        self.settings.write_text(json.dumps(dict(self.trust, provider='openai-responses', api_base=provider.url,
                                                  api_key_env='UNIT_LOCAL_KEY', session_titles='off',
                                                  proactive_suggestions=False, update_check=False, model_catalog_url=None)))
        cfg = self.config(timeout_seconds=20)
        check_files(cfg)
        self.assertFalse(provider.requests)
        started = time.monotonic()
        for day in (0, 0, 1):
            self.assertEqual(execute(cfg, now=self.slot + timedelta(days=day)), 0)
        self.assertEqual(len(provider.requests), 4)
        for request in (provider.requests[0], provider.requests[3]):
            self.assertEqual(request['model'], 'fixture')
            self.assertEqual(request['reasoning']['effort'], 'high')
            for token in ('Fictional task', 'UNIT_PROJECT_RULE', 'UNIT_USER_RULE', 'example ability'):
                self.assertIn(token, json.dumps(request))
        self.assertNotIn('COMMAND_PLAN_ALPHA', json.dumps(provider.requests[3]))
        context = (self.project/'run.txt').read_text().splitlines()
        self.assertEqual(context[:3], ['fiction', self.slot.isoformat(timespec='microseconds'), str(self.project)])
        self.assertLessEqual(started + 20, float(context[3]))
        self.assertLessEqual(float(context[3]), time.monotonic() + 20)
        self.assertEqual((self.project/'count.txt').read_text().strip(), '2')
        rows = self.rows(cfg)
        self.assertEqual([r[:3] for r in rows], [('succeeded', 2, 'COUNTED'), ('succeeded', 0, 'NO_CHANGE')])
        self.assertNotEqual(rows[0][3], rows[1][3])

    def test_unapproved_draft(self):
        from dataclasses import replace
        from freehand_scheduler.__main__ import run_job

        cfg = self.config(enabled=False, allow_user_commands=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch('signal.signal'), patch('os.umask'):
            self.assertEqual(main(['--config', str(self.path), 'check']), 0)
        self.assertIn('commands NOT authorized', out.getvalue())
        self.assertEqual(execute(cfg, now=self.slot), 0)
        with self.assertRaisesRegex(ValueError, 'manual run refused'):
            execute(cfg, 'fiction')
        with self.assertRaisesRegex(ValueError, 'allow_user_commands'):
            self.config(enabled=True, allow_user_commands=False)
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            with self.assertRaisesRegex(ValueError, 'not authorized'):
                run_job(cfg, db, replace(cfg.jobs[0], enabled=True), self.slot.isoformat(), 'scheduled')
        self.assertFalse(cfg.state_directory.exists())
        self.assertFalse((self.profile/'version_checked').exists())

    def test_draft_still_requires_explicit_boolean_trust_and_pin(self):
        for value in (None, 0, 1, 'false', 'true'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.config(enabled=False, allow_user_commands=value)
        cfg = self.config(enabled=False, allow_user_commands=False)
        self.settings.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'trusted'):
            check_files(cfg)
        self.settings.write_text(json.dumps(self.trust))
        self.prompt.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            check_files(cfg)

    def test_native_context_uses_claimed_slot_and_acp_clock(self):
        from freehand_scheduler.acp import ACP
        cfg = self.config()
        observed = []

        def client(process, deadline, **kwargs):
            observed.append(deadline)
            return ACP(process, deadline, **kwargs)

        with patch.dict(os.environ, SCHEDULED_SLOT='wrong', SCHEDULED_JOB='wrong', SCHEDULED_EXTRA='ignored'), \
                patch('freehand_scheduler.__main__.ACP', side_effect=client):
            self.assertEqual(execute(cfg, now=self.slot + timedelta(minutes=7)), 0)
        self.assertEqual(len(observed), 1)
        self.assertEqual(json.loads((self.profile/'metadata.json').read_text()), {
            'SCHEDULED_JOB': 'fiction', 'SCHEDULED_PROJECT': str(self.project),
            'SCHEDULED_SLOT': self.slot.isoformat(timespec='microseconds'),
            'SCHEDULED_DEADLINE_MONOTONIC': str(observed[0]),
        })
        with contextlib.closing(sqlite3.connect(cfg.state_directory/'runs.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT slot FROM runs').fetchone()[0],
                             self.slot.isoformat(timespec='microseconds'))
