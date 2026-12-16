"""Fictional workspaces, fixed skills and offline ACP only."""
import contextlib
import hashlib
import json
import os
import signal
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from freehand_scheduler.__main__ import check_files, execute, main
from freehand_scheduler.config import read_config

# The fake provider only chooses reader commands. No real sign-in or services.
PEER = r'''
import json, os, sys, subprocess
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('freehand 0.1.5'); sys.exit()
report = sys.argv[1:] == ['acp']
assert report or sys.argv[1:] == ['--model','test','--effort','high','acp']
root = Path(os.environ['FREEHAND_HOME'])
def send(**kw): print(json.dumps(dict(jsonrpc='2.0', **kw)), flush=True)
def update(event, **kw):
    send(method='session/update',params=dict(sessionId='test',update=dict(sessionUpdate=event,**kw)))
for line in sys.stdin:
    request=json.loads(line); m=request['method']; rid=request.get('id')
    if m=='initialize':send(id=rid,result=dict(protocolVersion=1))
    elif m=='session/new':
        d=root/'sessions/test';d.mkdir(parents=True,exist_ok=True)
        (d/'config.json').write_text(json.dumps(dict(project_instructions=True,workdir=str(Path.cwd()),
             model='test',reasoning_effort='low' if (root/'low').exists() else 'high')))
        send(id=rid,result=dict(sessionId='test'))
    elif m=='session/prompt':
        if report:
            update('agent_message_chunk',content=dict(type='text',text='standalone report'))
            send(id=rid,result=dict(stopReason='end_turn'))
            continue
        task=json.loads(request['params']['prompt'][0]['text'].split('\n',1)[1])['task']
        (root/'prompted').touch()
        commands=['cat @skill/agents-collab','cat @skill/browser-act','cat @evidence']
        if task=='skip':commands.pop()
        if task=='skip skill':commands.pop(0)
        if task=='shell':commands.append('touch unauthorized')
        for n, cmd in enumerate(commands):
            update('tool_call',toolCallId=str(n),kind='execute',status='in_progress')
            p=subprocess.run(['bash','-lc',cmd],capture_output=True,text=True)
            if cmd=='cat @evidence':
                data=json.loads(p.stdout);assert [a['step'] for a in data]==[1,2]
                assert 'fictional-writer' in data[0]['result'] and 'browser fixture' in data[1]['result']
            update('tool_call_update',toolCallId=str(n),status='completed')
        update('agent_message_chunk',content=dict(type='text',text='fictional report'))
        send(id=rid,result=dict(stopReason='end_turn'))
    else:break
'''

PRE = '''import json, os
from pathlib import Path
from datetime import datetime, timezone
assert 'UNRELATED_SECRET' not in os.environ
assert os.environ['SCHEDULED_JOB']=='example'
assert Path(os.environ['SCHEDULED_PROJECT']).name=='test project'
assert os.environ['SCHEDULED_SLOT']
with Path('steps').open('a') as f:f.write(os.environ['SCHEDULED_STEP'])
'''
POST = '''
print(json.dumps(dict(healthy=True, observed_at=datetime.now(timezone.utc).isoformat(), text=result)))
'''
FIRST = PRE + '''assert os.environ['SCHEDULED_SKILL']=='agents-collab'
assert os.environ['SCHEDULED_WRITER_EFFORT']=='high'
recipe=os.environ['SCHEDULED_WRITER_RECIPE']
# Stand-in for the operator adapter's validated recipe resolver and dispatch.
result=json.loads(Path('recipes.json').read_text())[recipe][0]
''' + POST
SECOND = PRE + '''assert os.environ['SCHEDULED_SKILL']=='browser-act'
assert 'SCHEDULED_WRITER_RECIPE' not in os.environ
result='browser fixture'
''' + POST


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve();self.project=self.root/'test project';self.project.mkdir()
        self.profile=self.root/'profile';self.cfg=self.root/'jobs.toml';self.steps=self.root/'steps'
        for name in ('agents-collab','browser-act'):
            path=self.profile/'skills'/name;path.mkdir(parents=True);(path/'SKILL.md').write_text('synthetic skill')
        self.settings=self.profile/'config.json'
        self.settings.write_text(json.dumps(dict(projects={str(self.project):'trusted'})))
        cli=self.root/'offline';cli.write_text(f'#!{sys.executable}\n'+PEER);cli.chmod(0o700)
        (self.root/'recipes.json').write_text(json.dumps({'E-Team':['fictional-writer','fallback']}))
        self.prompt=self.root/'prompt.md';self.prompt.write_text('summarize')
        env=patch.dict(os.environ,{'FREEHAND_HOME':str(self.profile),'UNRELATED_SECRET':'never pass'})
        env.start();self.addCleanup(env.stop)
        self.now=datetime(2026,12,2,10,1,tzinfo=UTC)
        self.make()

    def make(self,first=FIRST,second=SECOND):
        for name,code in [('one',first),('two',second)]:
            p=self.root/(name+'.py');p.write_text(code);p.chmod(0o600)
        self.text='''timezone="UTC"
freehand="offline"
[[jobs]]
id="example"
enabled=true
at="10:00"
mode="workspace"
working_directory="test project"
prompt_file="prompt.md"
model="test"
effort="high"
skills=["agents-collab","browser-act"]
timeout_seconds=10
[[jobs.actions]]
skill="agents-collab"
writer_recipe="E-Team"
helper="one.py"
sha256="FIRST"
max_age_seconds=60
timeout_seconds=2
[[jobs.actions]]
skill="browser-act"
helper="two.py"
sha256="SECOND"
max_age_seconds=60
timeout_seconds=2
'''.replace('FIRST',hashlib.sha256(first.encode()).hexdigest()).replace('SECOND',hashlib.sha256(second.encode()).hexdigest())
        self.cfg.write_text(self.text)

    def tick(self):return execute(read_config(self.cfg),now=self.now)

    def test_scheduled_once(self):
        cfg=read_config(self.cfg);check_files(cfg);self.assertFalse(self.steps.exists())
        self.assertEqual(self.tick(),0);self.assertEqual(self.tick(),0);self.assertEqual(self.steps.read_text(),'12')
        with contextlib.closing(sqlite3.connect(cfg.state_directory/'runs.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT status,report,tool_calls FROM runs').fetchall(),[('succeeded','fictional report',3)])

    def test_manual_never_runs(self):
        for x in ('true','false'):
            self.cfg.write_text(self.text.replace('enabled=true','enabled='+x));cfg=read_config(self.cfg)
            with self.assertRaises(ValueError):execute(cfg,'example')
        self.assertEqual(self.tick(),0);self.assertFalse(self.steps.exists());self.assertFalse(cfg.state_directory.exists())

    def test_reject_bad_config(self):
        for before,after in [('mode="workspace"','mode="agent"'),('mode="workspace"','mode="report"'),
            ('enabled=true','memory=true'),('enabled=true','write_files=["x.md"]'),('effort="high"','effort="low"'),
            ('one.py','../one.py'),('two.py','one.py'),('E-Team','x;echo'),('skill="agents-collab"','skill="browser-act"'),
            ('skill="browser-act"','skill="other"'),('timeout_seconds=10','timeout_seconds=4'),('timeout_seconds=2','timeout_seconds=true')]:
            with self.subTest(replacement=after):
                self.cfg.write_text(self.text.replace(before,after))
                with self.assertRaises(ValueError):read_config(self.cfg)
        self.cfg.write_text(self.text.split('[[jobs.actions]]')[0])
        with self.assertRaises(ValueError):read_config(self.cfg)

    def assert_invalid_placement(self):
        cfg = read_config(self.cfg)
        with self.assertRaisesRegex(ValueError, 'outside the project'):
            check_files(cfg)
        with self.assertRaisesRegex(ValueError, 'outside the project'):
            self.tick()
        previous = signal.getsignal(signal.SIGTERM)
        mask = os.umask(0o077)
        try:
            self.assertEqual(main(['--config', str(self.cfg), 'launchd-tick']), 1)
        finally:
            os.umask(mask)
            signal.signal(signal.SIGTERM, previous)
        self.assertFalse((self.cfg.parent/'launchd.log').exists())
        self.assertFalse(self.steps.exists())

    def mixed_config(self, enabled=False):
        self.project.rmdir()
        text = self.text if enabled else self.text.replace('enabled=true', 'enabled=false')
        self.cfg.write_text(text + """
[[jobs]]
id="other"
enabled=true
at="10:00"
mode="report"
working_directory="."
prompt_file="prompt.md"
""")
        cfg = read_config(self.cfg)
        with self.assertRaisesRegex(ValueError, 'working directory is unavailable'):
            check_files(cfg)
        return cfg

    def assert_reports(self, cfg, rows):
        self.assertFalse(self.project.exists())
        self.assertFalse(self.steps.exists())
        with contextlib.closing(sqlite3.connect(cfg.state_directory/'runs.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT job_id,status,trigger FROM runs ORDER BY rowid').fetchall(), rows)

    def test_unknown_home_in_disabled_workspace_blocks_shared_storage(self):
        cfg = self.mixed_config()
        unknown = f"~freehand-scheduler-missing-{self.root.name}/project"
        self.cfg.write_text(self.cfg.read_text().replace('"test project"', f'"{unknown}"'))
        with self.assertRaisesRegex(ValueError, 'cannot resolve home directory for working directory'):
            self.tick()
        self.assertFalse(cfg.state_directory.exists())
        self.assertFalse(self.steps.exists())

    def test_missing_disabled_workspace_allows_due_report(self):
        cfg = self.mixed_config()
        cfg.state_directory.mkdir()
        self.assertEqual(self.tick(), 0)
        self.assert_reports(cfg, [('other', 'succeeded', 'scheduled')])

    def test_missing_disabled_workspace_allows_manual_report(self):
        cfg = self.mixed_config()
        self.assertEqual(execute(cfg, 'other', now=self.now), 0)
        self.assert_reports(cfg, [('other', 'succeeded', 'manual')])

    def test_missing_due_workspace_fails_only_its_slot(self):
        cfg = self.mixed_config(enabled=True)
        self.assertEqual(self.tick(), 1)
        self.assert_reports(cfg, [('example', 'failed', 'scheduled'), ('other', 'succeeded', 'scheduled')])

    def file_prefix_config(self, enabled=False):
        self.text = self.text.replace('working_directory="test project"',
                                      'working_directory="projects/editorial"')
        (self.root/'projects').write_text('keep this file')
        return self.mixed_config(enabled)

    def test_file_prefix_disabled_allows_scheduled_and_manual_reports(self):
        cfg = self.file_prefix_config()
        cfg.state_directory.mkdir()
        self.assertEqual(self.tick(), 0)
        self.assertEqual(execute(cfg, 'other', now=self.now), 0)
        self.assert_reports(cfg, [('other', 'succeeded', 'scheduled'), ('other', 'succeeded', 'manual')])
        self.assertEqual((self.root/'projects').read_text(), 'keep this file')

    def test_file_prefix_enabled_fails_only_its_slot(self):
        cfg = self.file_prefix_config(enabled=True)
        self.assertEqual(self.tick(), 1)
        self.assert_reports(cfg, [('example', 'failed', 'scheduled'), ('other', 'succeeded', 'scheduled')])
        self.assertEqual((self.root/'projects').read_text(), 'keep this file')

    def test_missing_project_cannot_be_created_by_state(self):
        self.project.rmdir()
        (self.root/'alias').symlink_to(self.root, target_is_directory=True)
        for name in ('test project', 'alias/TEST PROJECT/nested'):
            self.cfg.write_text(f'state_directory="{name}"\n' + self.text)
            self.assert_invalid_placement()
        self.assertFalse(self.project.exists())

    def test_reject_state_before_creation(self):
        self.cfg.write_text('state_directory="test project/nested/state"\n' + self.text)
        self.assert_invalid_placement()
        self.assertEqual(list(self.project.iterdir()), [])

    def test_reject_existing_state_alias_without_writes(self):
        (self.root/'alias').symlink_to(self.project, target_is_directory=True)
        self.cfg.write_text('state_directory="alias"\n' + self.text)
        self.assert_invalid_placement()
        self.assertEqual(list(self.project.iterdir()), [])

    def test_reject_case_aliases(self):
        alias = self.root/'TEST PROJECT'
        if not alias.exists():
            self.skipTest('case-sensitive volume')
        self.assertTrue(alias.samefile(self.project))
        self.cfg.write_text('state_directory="TEST PROJECT/nested/state"\n' + self.text)
        self.assert_invalid_placement()
        self.assertEqual(list(self.project.iterdir()), [])
        self.cfg = alias/'jobs.toml'
        self.cfg.write_text('state_directory="../state"\n' + self.text.replace(
            'working_directory="test project"', 'working_directory="../test project"'))
        self.assert_invalid_placement()
        self.assertFalse((self.root/'state').exists())

    def test_aggregate_limit_stops_chain(self):
        self.make(PRE + "result='a'*(128*1024)" + POST)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.steps.read_text(), '1')
        self.assertFalse((self.profile/'prompted').exists())

    def test_bad_second_prevents_first(self):
        (self.root/'two.py').write_text('raise SystemExit(1)')
        with self.assertRaises(ValueError):check_files(read_config(self.cfg))
        self.assertEqual(self.tick(),1);self.assertFalse(self.steps.exists())

    def test_frozen_source(self):
        self.make(FIRST+"Path('two.py').write_text('raise SystemExit(1)')\n")
        self.assertEqual(self.tick(),0);self.assertEqual(self.steps.read_text(),'12')

    def test_untrusted(self):
        self.settings.write_text('{}');self.assertEqual(self.tick(),1);self.assertFalse(self.steps.exists())

    def test_wrong_effort(self):
        (self.profile/'low').touch();self.assertEqual(self.tick(),1);self.assertFalse(self.steps.exists())

    def test_no_skill_read(self):
        self.prompt.write_text('skip skill');self.assertEqual(self.tick(),1)

    def test_no_receipt_read(self):
        self.prompt.write_text('skip');self.assertEqual(self.tick(),1)

    def test_no_shell(self):
        self.prompt.write_text('shell');self.assertEqual(self.tick(),1)
        self.assertFalse((self.project/'unauthorized').exists())

    def test_failure_no_retry(self):
        self.make(PRE+'raise SystemExit(2)');self.assertEqual(self.tick(),1);self.tick()
        self.assertEqual(self.steps.read_text(),'1');self.assertFalse((self.profile/'prompted').exists())

    def test_bad_packet(self):
        self.make(PRE+"print('private-canary')");self.assertEqual(self.tick(),1)
        self.assertEqual(self.steps.read_text(),'1');self.assertFalse((self.profile/'prompted').exists())

    def test_timeout(self):
        self.make(PRE+'import time; time.sleep(20)');self.assertEqual(self.tick(),1)
        self.assertEqual(self.steps.read_text(),'1');self.assertFalse((self.profile/'prompted').exists())
