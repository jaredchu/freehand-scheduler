"""Fictional workspaces, fixed skills and offline ACP only."""
import contextlib
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from freehand_scheduler import workspace as actions
from freehand_scheduler.__main__ import TABLE, check_files, execute, main, run_job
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
assert 'FREEHAND_SESSION' not in os.environ and 'SCHEDULED_DEADLINE_MONOTONIC' not in os.environ
def send(**kw): print(json.dumps(dict(jsonrpc='2.0', **kw)), flush=True)
def update(event, **kw):
    send(method='session/update',params=dict(sessionId='test',update=dict(sessionUpdate=event,**kw)))
for line in sys.stdin:
    request=json.loads(line); m=request['method']; rid=request.get('id')
    if m=='initialize':send(id=rid,result=dict(protocolVersion=1))
    elif m=='session/new':
        d=root/'sessions/test';d.mkdir(parents=True,exist_ok=True)
        (d/'config.json').write_text(json.dumps(dict(project_instructions=True,workdir=str(Path.cwd()),
             model='test',reasoning_effort='low' if (root/'low').exists() else 'high',
             **(dict(hooks=dict(start=['fictional'])) if (root/'hooks').exists() else {}))))
        if (root/'initial-fifo').exists():
            (d/'config.json').unlink();os.mkfifo(d/'config.json')
        if (root/'remove-trust').exists():
            (root/'config.json').write_text('{}')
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
                seen=' '.join(a['result'] for a in data)
                assert 'fictional-writer' in seen and 'browser fixture' in seen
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
with Path('skills').open('a') as f:f.write(os.environ['SCHEDULED_SKILL']+'\\n')
'''
POST = '''
print(json.dumps(dict(healthy=True, observed_at=datetime.now(timezone.utc).isoformat(), text=result)))
'''
ISOLATED = "assert 'FREEHAND_SESSION' not in os.environ and 'SCHEDULED_DEADLINE_MONOTONIC' not in os.environ\n"
# Opted-in coordinator: verified session directory and bounded deadline, never ambient values.
HANDOFF = '''import time
session=Path(os.environ['FREEHAND_SESSION'])
assert session.is_absolute() and session==session.resolve(strict=True) and (session/'config.json').is_file()
left=float(os.environ['SCHEDULED_DEADLINE_MONOTONIC'])-time.monotonic()
assert 0<left<=2, left
Path('handoff').write_text(str(session))
'''
COLLAB = '''assert os.environ['SCHEDULED_SKILL']=='agents-collab'
assert os.environ['SCHEDULED_WRITER_EFFORT']=='high'
recipe=os.environ['SCHEDULED_WRITER_RECIPE']
# Stand-in for the operator adapter's validated recipe resolver and dispatch.
result=json.loads(Path('recipes.json').read_text())[recipe][0]
''' + POST
FIRST = PRE + ISOLATED + COLLAB
WORKER = PRE + HANDOFF + COLLAB
SECOND = PRE + ISOLATED + '''assert os.environ['SCHEDULED_SKILL']=='browser-act'
assert 'SCHEDULED_WRITER_RECIPE' not in os.environ
result='browser fixture'
''' + POST
WORKER_LINE = 'writer_recipe="E-Team"\nscheduled_worker=true\n'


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
        env=patch.dict(os.environ,{'FREEHAND_HOME':str(self.profile),'UNRELATED_SECRET':'never pass',
                                   'FREEHAND_SESSION':str(self.root/'ambient'),'SCHEDULED_DEADLINE_MONOTONIC':'1e18'})
        env.start();self.addCleanup(env.stop)
        self.now=datetime(2026,12,2,10,1,tzinfo=UTC)
        self.make()

    def make(self,first=FIRST,second=SECOND,worker=False):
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
        if worker:self.text=self.text.replace('writer_recipe="E-Team"\n',WORKER_LINE)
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

    # Scheduled worker handoff (opt-in, one pinned agents-collab action).
    def rows(self):
        with contextlib.closing(sqlite3.connect(read_config(self.cfg).state_directory/'runs.sqlite3')) as db:
            return db.execute('SELECT status,error FROM runs ORDER BY rowid').fetchall()

    def test_worker_handoff_opt_in_only(self):
        self.make(WORKER,worker=True);cfg=read_config(self.cfg)
        self.assertEqual([a.scheduled_worker for a in cfg.jobs[0].actions],[True,False])
        check_files(cfg);self.assertFalse(self.steps.exists())
        self.assertEqual(self.tick(),0);self.assertEqual(self.tick(),0)  # duplicate tick holds
        self.assertEqual(self.steps.read_text(),'12')
        self.assertEqual((self.root/'handoff').read_text(),str(self.profile/'sessions'/'test'))
        self.assertEqual(self.rows(),[('succeeded',None)])

    def test_worker_default_false(self):
        self.cfg.write_text(self.text.replace('writer_recipe="E-Team"\n','writer_recipe="E-Team"\nscheduled_worker=false\n'))
        self.assertEqual([a.scheduled_worker for a in read_config(self.cfg).jobs[0].actions],[False,False])
        (self.profile/'hooks').touch()  # unchanged default: session hooks are not newly checked
        self.assertEqual(self.tick(),0);self.assertEqual(self.steps.read_text(),'12')
        self.assertFalse((self.root/'handoff').exists())

    def test_worker_invalid_config(self):
        self.make(WORKER,worker=True);good=self.text
        for text in [good.replace('writer_recipe="E-Team"\n',''),
                     good.replace('scheduled_worker=true','scheduled_worker="true"'),
                     good.replace('scheduled_worker=true','scheduled_worker=1'),
                     good.replace('skill="browser-act"\n','skill="browser-act"\nscheduled_worker=true\n'),
                     good.replace('skill="browser-act"\n','skill="agents-collab"\n'+WORKER_LINE)]:
            with self.subTest(text=text):
                self.cfg.write_text(text)
                with self.assertRaises(ValueError):read_config(self.cfg)
        self.assertFalse(self.steps.exists())

    def test_worker_manual_and_disabled_refused(self):
        self.make(WORKER,worker=True)
        for enabled,trigger in [('true','manual'),('false','scheduled'),('false','manual')]:
            with self.subTest(enabled=enabled,trigger=trigger):
                self.cfg.write_text(self.text.replace('enabled=true','enabled='+enabled));cfg=read_config(self.cfg)
                with contextlib.closing(sqlite3.connect(':memory:')) as db:
                    db.execute(TABLE)
                    with self.assertRaisesRegex(ValueError,'scheduled-only'):
                        run_job(cfg,db,cfg.jobs[0],'2026-12-02T10:00:00.000000+00:00',trigger)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM runs').fetchone(),(0,))
                with self.assertRaises(ValueError):execute(cfg,'example')
        self.assertFalse(self.steps.exists());self.assertFalse((self.root/'handoff').exists())

    def test_worker_reused_session_fails(self):
        self.make(WORKER,worker=True);self.assertEqual(self.tick(),0)
        (self.root/'handoff').unlink()
        self.now=self.now.replace(day=3);self.assertEqual(self.tick(),1)
        self.assertEqual(self.steps.read_text(),'12');self.assertFalse((self.root/'handoff').exists())
        self.assertEqual(self.rows()[1][0],'failed');self.assertIn('reused',self.rows()[1][1])

    def test_worker_session_link_fails(self):
        self.make(WORKER,worker=True);elsewhere=self.root/'elsewhere';elsewhere.mkdir()
        (self.profile/'sessions').mkdir();(self.profile/'sessions'/'test').symlink_to(elsewhere,target_is_directory=True)
        self.assertEqual(self.tick(),1);self.assertFalse(self.steps.exists())
        self.assertFalse((self.profile/'prompted').exists());self.assertIn('link',self.rows()[0][1])

    def test_worker_initial_session_fifo_refused(self):
        self.make(WORKER,worker=True);(self.profile/'initial-fifo').touch()
        def stalled(*_):
            self.fail('initial worker session validation blocked on a FIFO')
        previous=signal.signal(signal.SIGALRM,stalled)
        try:
            signal.alarm(5)
            self.assertEqual(self.tick(),1)
        finally:
            signal.alarm(0);signal.signal(signal.SIGALRM,previous)
        self.assertIn('regular file',self.rows()[0][1])
        self.assertFalse(self.steps.exists());self.assertFalse((self.profile/'prompted').exists())

    def test_worker_session_hooks_fail(self):
        self.make(WORKER,worker=True);(self.profile/'hooks').touch()
        self.assertEqual(self.tick(),1);self.assertFalse(self.steps.exists())
        self.assertFalse((self.profile/'prompted').exists())

    def test_worker_untrusted_after_session_fails(self):
        # Trust is rechecked from the profile after session/new, before the coordinator runs.
        self.make(WORKER,worker=True)
        (self.profile/'remove-trust').touch()
        self.assertEqual(self.tick(),1)
        self.assertFalse(self.steps.exists());self.assertIn('trusted',self.rows()[0][1])

    # Coordinator after another action: trust and session are rechecked just before the handoff.
    def swap_actions(self):
        head,first,second=self.text.split('[[jobs.actions]]\n')
        self.text=head+'[[jobs.actions]]\n'+second+'[[jobs.actions]]\n'+first
        self.cfg.write_text(self.text)

    def worker_second(self,change=''):
        # The browser action runs first and then applies `change` (a legitimate host operation).
        self.make(WORKER,SECOND+change,worker=True);self.swap_actions()
        self.assertEqual([a.skill for a in read_config(self.cfg).jobs[0].actions],['browser-act','agents-collab'])

    def test_worker_second_receives_revalidated_handoff(self):
        self.worker_second();self.assertEqual(self.tick(),0)
        self.assertEqual((self.root/'skills').read_text().split(),['browser-act','agents-collab'])
        self.assertEqual(self.steps.read_text(),'12')
        self.assertEqual((self.root/'handoff').read_text(),str(self.profile/'sessions'/'test'))
        self.assertEqual(self.rows(),[('succeeded',None)])

    def assert_revalidation_blocks(self,change,message):
        self.worker_second(change);self.assertEqual(self.tick(),1)
        self.assertEqual(self.steps.read_text(),'1')  # only the preceding action ran
        self.assertEqual((self.root/'skills').read_text().split(),['browser-act'])
        self.assertFalse((self.root/'handoff').exists());self.assertFalse((self.profile/'prompted').exists())
        (status,error),=self.rows()
        self.assertEqual(status,'failed');self.assertIn('action 2 handoff not revalidated',error)
        self.assertIn(message,error)

    def session_change(self,**values):
        return ("c=Path('profile/sessions/test/config.json');d=json.loads(c.read_text())\n"
                f"d.update({values!r});c.write_text(json.dumps(d))\n")

    def test_worker_second_trust_removed_between_actions(self):
        self.assert_revalidation_blocks("Path('profile/config.json').write_text('{}')\n",'trusted')

    def test_worker_second_profile_mcp_added_between_actions(self):
        self.assert_revalidation_blocks(
            "c=Path('profile/config.json');d=json.loads(c.read_text());d['mcp_servers']={'x':{}};"
            "c.write_text(json.dumps(d))\n",'MCP')

    def test_worker_second_session_retired_between_actions(self):
        self.assert_revalidation_blocks("import shutil;shutil.rmtree('profile/sessions/test')\n",'No such file')

    def test_worker_second_session_linked_between_actions(self):
        self.assert_revalidation_blocks(
            "import shutil;s=Path('profile/sessions');shutil.move(str(s/'test'),'moved')\n"
            "(s/'test').symlink_to(Path('moved').resolve(),target_is_directory=True)\n",'without links')

    def test_worker_second_session_config_fifo_refused(self):
        # A FIFO must be refused by the single non-blocking read, not hang the job.
        self.assert_revalidation_blocks(
            "c=Path('profile/sessions/test/config.json');c.unlink();os.mkfifo(c)\n",'regular file')

    def test_worker_second_session_config_changed_between_actions(self):
        for values,message in [(dict(model='other'),'model'),(dict(reasoning_effort='low'),'effort'),
                               (dict(hooks=dict(start=['fictional'])),'hooks'),(dict(mcp_servers=dict(x={})),'MCP'),
                               (dict(workdir='/elsewhere'),'trusted project'),(dict(tool_output_max_chars=10),'output')]:
            with self.subTest(values=values):
                for name in ('steps','skills'):(self.root/name).unlink(missing_ok=True)
                shutil.rmtree(read_config(self.cfg).state_directory,ignore_errors=True)  # fresh ledger
                self.assert_revalidation_blocks(self.session_change(**values),message)

    # Deterministic deadline coverage with a controlled clock; helpers are recorded, not run.
    def invoke_worker(self,deadline,*,second=False,spend=(0.0,0.0),recheck=0.0):
        self.make(WORKER,worker=True)
        if second:self.swap_actions()
        cfg=read_config(self.cfg);clock=SimpleNamespace(now=1000.0);clock.monotonic=lambda:clock.now
        session=self.profile/'sessions'/'test';calls=[]

        def helper(config,spec,source,slot,limit,*,context=None):
            calls.append((context,limit));clock.now+=spend[len(calls)-1]
            return json.dumps(dict(healthy=True,observed_at=datetime.now(UTC).isoformat(),text='fixture')).encode()

        def verify():
            clock.now+=recheck;return session
        with patch.object(actions,'time',clock),patch.object(actions.evidence,'run_helper',helper):
            try:
                actions.invoke(cfg,cfg.jobs[0],self.project,(b'',b''),'slot',deadline,session=session,verify=verify)
            except ValueError as exc:
                return calls,exc
        return calls,None

    def test_worker_deadline_limited_by_action_timeout(self):
        calls,exc=self.invoke_worker(1100.0);self.assertIsNone(exc)
        self.assertEqual(calls[0][1],1002.0);self.assertEqual(calls[0][0]['SCHEDULED_DEADLINE_MONOTONIC'],repr(1002.0))
        self.assertNotIn('FREEHAND_SESSION',calls[1][0]);self.assertEqual(calls[1][1],1100.0)

    def test_worker_deadline_limited_by_job_deadline(self):
        calls,exc=self.invoke_worker(1001.25);self.assertIsNone(exc)
        self.assertEqual(calls[0][1],1001.25);self.assertEqual(calls[0][0]['SCHEDULED_DEADLINE_MONOTONIC'],repr(1001.25))

    def test_worker_second_deadline_after_preceding_action(self):
        # Ten-second job; the first action uses 8.5 s, less than the coordinator's 2 s timeout remains.
        calls,exc=self.invoke_worker(1010.0,second=True,spend=(8.5,0.0));self.assertIsNone(exc)
        self.assertNotIn('SCHEDULED_DEADLINE_MONOTONIC',calls[0][0])
        context,limit=calls[1]
        self.assertEqual((context['SCHEDULED_SKILL'],context['SCHEDULED_STEP']),('agents-collab','2'))
        self.assertEqual(limit,1010.0);self.assertLessEqual(float(context['SCHEDULED_DEADLINE_MONOTONIC']),1010.0)

    def test_worker_expired_budget_never_runs(self):
        calls,exc=self.invoke_worker(1000.0)
        self.assertIsInstance(exc,ValueError);self.assertEqual(calls,[])
        # The deadline is computed after revalidation: a recheck that uses the remainder blocks the handoff.
        calls,exc=self.invoke_worker(1010.0,second=True,recheck=10.0)
        self.assertIsInstance(exc,ValueError);self.assertEqual(len(calls),1)
        self.assertNotIn('FREEHAND_SESSION',calls[0][0])

    def test_worker_handoff_requires_recheck(self):
        self.make(WORKER,worker=True);cfg=read_config(self.cfg);session=self.profile/'sessions'/'test'
        with patch.object(actions.evidence,'run_helper') as helper:
            with self.assertRaisesRegex(ValueError,'worker handoff'):
                actions.invoke(cfg,cfg.jobs[0],self.project,(b'',b''),'slot',1e9,session=session)
            with self.assertRaisesRegex(ValueError,'not revalidated'):
                actions.invoke(cfg,cfg.jobs[0],self.project,(b'',b''),'slot',1e9,session=session,
                               verify=lambda:self.profile/'sessions'/'other')
        helper.assert_not_called()
