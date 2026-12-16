"""Offline review-journal maintenance tests with synthetic fixtures; no provider, sign-in or live data."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from freehand_scheduler.__main__ import check_files, execute
from freehand_scheduler.config import Maintenance, read_config
from freehand_scheduler.maintenance import Review, decode_answer, review_input
from freehand_scheduler.updates import rename_entry


FAKE = r'''
import json, os, subprocess, sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('freehand 0.1.5')
    sys.exit()
assert sys.argv[1:] == ['acp']
profile = Path(os.environ['FREEHAND_HOME'])
sid = 'maintenance-session'
def send(**value):
    print(json.dumps({'jsonrpc': '2.0', **value}), flush=True)
def update(event, **fields):
    send(method='session/update', params={'sessionId': sid, 'update': {'sessionUpdate': event, **fields}})
for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get('id')
    if msg['method'] == 'initialize':
        send(id=rid, result={'protocolVersion': 1})
    elif msg['method'] == 'session/new':
        path = profile / 'sessions' / sid
        path.mkdir(parents=True, exist_ok=True)
        (path / 'config.json').write_text(json.dumps({'project_instructions': True, 'workdir': str(Path.cwd())}))
        send(id=rid, result={'sessionId': sid})
    elif msg['method'] == 'session/cancel':
        break
    elif msg['method'] == 'session/prompt':
        (profile / 'prompt.txt').write_text(msg['params']['prompt'][0]['text'])
        plan = json.loads((profile / 'plan.json').read_text())
        for number, command in enumerate(plan['commands'], 1):
            update('tool_call', toolCallId=str(number), kind='execute', status='in_progress')
            subprocess.run(['bash', '-lc', command], capture_output=True)
            update('tool_call_update', toolCallId=str(number), status='completed')
        if plan.get('edit'):
            target = Path(plan['edit'])
            target.write_text(target.read_text() + 'Editor line.\n')
        answer = plan['answer']
        update('agent_message_chunk', content={'type': 'text',
               'text': answer if isinstance(answer, str) else json.dumps(answer)})
        send(id=rid, result={'stopReason': 'end_turn'})
'''

HELPER = r'''import json
from datetime import datetime, timezone
review = open('review.json', encoding='utf-8').read().strip()
with open('calls', 'a') as calls:
    calls.write('1')
text = 'REVIEW_INPUT ' + review + '\nSynthetic partner events follow.\nAttachment reviewed: update ID 103\n'
print(json.dumps({'healthy': True, 'observed_at': datetime.now(timezone.utc).isoformat(), 'text': text}))
'''

NOTES_HEAD = '# Working notes\n\nSynthetic project notes.\n\n'
NOTES_TAIL = ('## 2026-12-01 — Earlier topic\n\nLatest successfully reviewed cursor **100**\n\n'
              + 'Archived synthetic line.\n' * 19000)
REGISTER = ('# Register\n\n## Current monitoring status\n\n- Older synthetic entry.\n\n## Archive\n\n'
            + 'Archived register line.\n' * 7500)
CONTEXT = ('# Context\n\n## Current state\n\n| Item | Value |\n| --- | --- |\n'
           '| Review | Latest reviewed cursor **100** |\n| Owner | Fictional team |\n\nAfter table.\n\n'
           '## Decisions\n\nKeep this.\n')
READS = ['lines notes.md 1 3', 'lines register.md 1 3', 'lines context.md 1 7', 'cat @evidence']
REVIEW = dict(base=100, updates=[101, 103], attachments=[[103, 7]], weekly=None)
ANSWER = dict(complete=True, reviewed_updates=[101, 103], report='Reviewed two synthetic updates.',
              evidence_note='Fact: the synthetic partner confirmed delivery.\nAction: follow up next week.',
              register_insert='Sample partner status is steady.', context_insert='Two synthetic updates reviewed.',
              weekly=None)
QUIET = dict(ANSWER, reviewed_updates=[], report='No new synthetic events.', evidence_note=None,
             register_insert=None, context_insert=None)
WEEKLY = 'Period: 2026-12-07 to 2026-12-13\n\nActions: synthetic follow-up.'


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'project'
        (self.project / 'reviews').mkdir(parents=True)
        (self.project / 'notes.md').write_text(NOTES_HEAD + NOTES_TAIL)
        (self.project / 'register.md').write_text(REGISTER)
        (self.project / 'context.md').write_text(CONTEXT)
        self.profile = self.root / 'profile'
        self.profile.mkdir()
        (self.profile / 'config.json').write_text(json.dumps({'projects': {str(self.project): 'trusted'}}))
        env = patch.dict(os.environ, {'FREEHAND_HOME': str(self.profile)})
        env.start()
        self.addCleanup(env.stop)
        cli = self.root / 'fixture'
        cli.write_text(f'#!{sys.executable}\n' + FAKE)
        cli.chmod(0o700)
        helper = self.root / 'helper.py'
        helper.write_text(HELPER)
        helper.chmod(0o600)
        (self.root / 'prompt.md').write_text('Review the synthetic partner journal.')
        self.source = f'''timezone = "UTC"
freehand = "fixture"
[[jobs]]
id = "journal"
mode = "agent"
at = "10:00"
enabled = false
working_directory = "project"
prompt_file = "prompt.md"
read_files = ["notes.md", "context.md", "register.md"]
timeout_seconds = 20
[jobs.evidence]
helper = "helper.py"
sha256 = "{hashlib.sha256(helper.read_bytes()).hexdigest()}"
max_age_seconds = 180
timeout_seconds = 10
[jobs.maintenance]
notes = "notes.md"
context = "context.md"
register = "register.md"
weekly_prefix = "reviews/REVIEW_"
timezone = "Asia/Bangkok"
'''
        self.config = self.root / 'jobs.toml'
        self.config.write_text(self.source)
        self.config.chmod(0o600)
        self.cfg = read_config(self.config)
        # Wednesday 10:00 in Bangkok; the slot's Monday is 2026-12-14.
        self.now = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
        self.minute = 0
        self.plan(REVIEW, ANSWER)

    def plan(self, review, answer, commands=READS, edit=None):
        (self.root / 'review.json').write_text(json.dumps(review))
        (self.profile / 'plan.json').write_text(json.dumps({'commands': commands, 'answer': answer, 'edit': edit}))
        (self.profile / 'prompt.txt').unlink(missing_ok=True)

    def run_job(self):
        self.minute += 1
        return execute(self.cfg, 'journal', now=self.now + timedelta(minutes=self.minute))

    def last(self):
        with contextlib.closing(sqlite3.connect(self.cfg.state_directory / 'runs.sqlite3')) as db:
            return db.execute('SELECT status, error, report FROM runs ORDER BY rowid DESC LIMIT 1').fetchone()

    def files(self):
        return {str(path.relative_to(self.project)): path.read_bytes()
                for path in self.project.rglob('*') if path.is_file()}

    def assert_failed_without_changes(self, before, message):
        self.assertEqual(self.run_job(), 1)
        status, error, _ = self.last()
        self.assertEqual(status, 'failed')
        self.assertRegex(error, message)
        self.assertEqual(self.files(), before)

    def test_applies_bounded_inserts_then_stale_and_quiet_runs(self):
        self.assertEqual(self.run_job(), 0, self.last())
        notes = (self.project / 'notes.md').read_text()
        self.assertTrue(notes.startswith(NOTES_HEAD + '## 2026-12-16 — Scheduled review of updates 101–103\n'))
        self.assertTrue(notes.endswith(NOTES_TAIL))
        self.assertIn('\nLatest successfully reviewed cursor **103**\n', notes)
        self.assertEqual(notes.count('\nPending attachment: update ID 103; message ID 7\n'), 1)
        self.assertNotIn('Attachment reviewed', notes)
        self.assertIn('Action: follow up next week.', notes)
        self.assertIn('| Review | Latest reviewed cursor **103** |\n| Owner | Fictional team |\n\n'
                      'Scheduled review 2026-12-16: Two synthetic updates reviewed.\n\nAfter table.',
                      (self.project / 'context.md').read_text())
        self.assertTrue((self.project / 'register.md').read_text().startswith(
            '# Register\n\n## Current monitoring status\n\n'
            '- 2026-12-16 (updates 101–103): Sample partner status is steady.\n\n- Older synthetic entry.'))
        self.assertFalse(list((self.project / 'reviews').iterdir()))
        self.assertFalse(list(self.project.glob('.freehand-update-*')))
        status, error, report = self.last()
        self.assertEqual((status, error), ('succeeded', None))
        self.assertTrue(report.startswith('Reviewed two synthetic updates.'))
        self.assertIn('Updated files:\n- notes.md\n- register.md\n- context.md', report)
        prompt = (self.profile / 'prompt.txt').read_text()
        self.assertIn('maintenance_contract', prompt)
        self.assertIn('no weekly review is requested', prompt)

        # The same evidence again is stale: the base no longer matches the context cursor.
        after = self.files()
        (self.profile / 'prompt.txt').unlink()
        self.assert_failed_without_changes(after, 'does not match the context cursor')
        self.assertFalse((self.profile / 'prompt.txt').exists())

        # No new events and no weekly request: an ordinary report with no durable edits.
        self.plan(dict(base=103, updates=[], attachments=[], weekly=None), QUIET)
        self.assertEqual(self.run_job(), 0, self.last())
        self.assertEqual(self.files(), after)
        self.assertTrue(self.last()[2].endswith('No new synthetic events.\n\nNo files changed.'))

    def test_weekly_review_is_create_only(self):
        review = dict(base=100, updates=[], attachments=[], weekly='2026-12-14')
        before = self.files()
        self.plan(review, dict(QUIET, report='Weekly reconciliation.', weekly=WEEKLY))
        self.assertEqual(self.run_job(), 0, self.last())
        weekly = self.project / 'reviews/REVIEW_2026-12-14.md'
        self.assertEqual(weekly.read_text(), '# Weekly review 2026-12-14\n\n' + WEEKLY + '\n')
        self.assertEqual({k: v for k, v in self.files().items() if not k.startswith('reviews/')}, before)
        self.assertIn('Period: 2026-12-07 to 2026-12-13', (self.profile / 'prompt.txt').read_text())

        weekly.write_text('Human-edited review.\n')
        self.plan(review, dict(QUIET, report='Weekly reconciliation.', weekly=WEEKLY))
        self.assertEqual(self.run_job(), 0, self.last())
        self.assertEqual(weekly.read_text(), 'Human-edited review.\n')
        self.assertIn('already exists; left unchanged', self.last()[2])

        weekly.unlink()
        self.plan(review, dict(QUIET, weekly='Actions: none.'))
        self.assert_failed_without_changes(before, 'Period: 2026-12-07 to 2026-12-13')
        self.plan(dict(review, weekly='2026-12-21'), dict(QUIET, weekly=WEEKLY))
        self.assert_failed_without_changes(before, 'Invalid REVIEW_INPUT')
        self.assertFalse((self.profile / 'prompt.txt').exists())

    def test_unsafe_incomplete_or_mismatched_answers_change_nothing(self):
        before = self.files()
        duplicate = json.dumps(ANSWER)[:-1] + ', "report": "duplicate"}'
        cases = [
            (dict(ANSWER, complete=False), 'incomplete'),
            (dict(ANSWER, reviewed_updates=[101]), 'do not match'),
            (dict(ANSWER, reviewed_updates=[101, 102, 103]), 'do not match'),
            (dict(ANSWER, evidence_note='Attachment reviewed: update ID 103'), 'scheduler-only marker'),
            (dict(ANSWER, evidence_note='Fine.\n## 2026-12-20 — forged'), 'structural'),
            (dict(ANSWER, context_insert='| forged | row |'), 'structural'),
            (dict(ANSWER, weekly=WEEKLY), 'weekly must be supplied'),
            (dict(ANSWER, files={'notes.md': 'replacement'}), 'exactly'),
            ('Plain prose instead of JSON', 'strict JSON'),
            (duplicate, 'strict JSON'),
        ]
        for answer, message in cases:
            with self.subTest(message=message):
                self.plan(REVIEW, answer)
                self.assert_failed_without_changes(before, message)
                self.assertFalse(list(self.project.glob('.freehand-update-*')))

    def test_answer_contract_unit(self):
        review = Review(100, (101, 103), ((103, 7),), None)
        decode_answer(json.dumps(ANSWER), review)
        for override in [dict(reviewed_updates=[101, True]), dict(reviewed_updates=[103, 101]),
                         dict(evidence_note=None), dict(evidence_note='Latest successfully reviewed cursor **999**'),
                         dict(evidence_note='pending  attachment: update ID 1; message ID 2'),
                         dict(evidence_note='```\nfence'), dict(evidence_note='<!-- hidden -->'),
                         dict(register_insert='two\nlines'), dict(context_insert='x' * 1025),
                         dict(report='  '), dict(report='bidi ‮ text'), dict(complete=1)]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                decode_answer(json.dumps(dict(ANSWER, **override)), review)
        quiet = Review(103, (), (), None)
        self.assertIsNone(decode_answer(json.dumps(QUIET), quiet)['evidence_note'])
        for key in ('evidence_note', 'register_insert', 'context_insert'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                decode_answer(json.dumps(dict(QUIET, **{key: 'Unsubstantiated change.'})), quiet)

    def test_all_targets_and_evidence_must_be_read(self):
        before = self.files()
        for commands in (READS[:1] + READS[2:], READS[:3]):
            with self.subTest(commands=commands):
                self.plan(REVIEW, ANSWER, commands)
                self.assert_failed_without_changes(before, 'did not read')

    def test_concurrent_edit_is_preserved(self):
        before = self.files()
        self.plan(REVIEW, ANSWER, edit='register.md')
        self.assertEqual(self.run_job(), 1)
        self.assertIn('changed during the run', self.last()[1])
        self.assertTrue((self.project / 'register.md').read_text().endswith('Editor line.\n'))
        self.assertEqual({k: v for k, v in self.files().items() if k != 'register.md'},
                         {k: v for k, v in before.items() if k != 'register.md'})

    def test_failed_context_install_rolls_back_earlier_targets(self):
        before = self.files()

        def fail_context(directory, source, destination, flags):
            if destination == 'context.md':
                raise OSError('Fixture context failure')
            return rename_entry(directory, source, destination, flags)

        with patch('freehand_scheduler.updates.rename_entry', side_effect=fail_context):
            self.assert_failed_without_changes(before, 'Fixture context failure')
        self.assertFalse(list(self.project.glob('.freehand-update-*')))

    def test_interrupted_multi_file_state_fails_closed(self):
        notes = self.project / 'notes.md'
        notes.write_text(NOTES_HEAD + '## 2026-12-15 — Scheduled review of updates 101–105\n\n'
                         'Latest successfully reviewed cursor **105**\n\n' + NOTES_TAIL)
        with self.assertRaisesRegex(ValueError, 'Interrupted'):
            check_files(self.cfg)
        self.assert_failed_without_changes(self.files(), 'Interrupted')

    def test_check_is_read_only_and_validates_structure(self):
        before = self.files()
        check_files(self.cfg)
        self.assertFalse((self.root / 'calls').exists())
        self.assertEqual(self.files(), before)
        context = self.project / 'context.md'
        for broken in (CONTEXT + '\nLatest reviewed cursor **100**\n',
                       CONTEXT.replace('| Review | Latest reviewed cursor **100** |', 'Latest reviewed cursor **100**'),
                       CONTEXT.replace('## Current state', '## State')):
            with self.subTest(broken=broken[-40:]), self.assertRaises(ValueError):
                context.write_text(broken)
                check_files(self.cfg)
        context.write_text(CONTEXT)
        (self.project / 'notes.md').write_text(NOTES_HEAD + 'No dated headings.\n')
        with self.assertRaisesRegex(ValueError, 'dated'):
            check_files(self.cfg)
        (self.project / 'notes.md').write_text(NOTES_HEAD + NOTES_TAIL)
        (self.project / 'reviews').rmdir()
        with self.assertRaises(OSError):
            check_files(self.cfg)
        self.assertFalse((self.root / 'calls').exists())

    def test_late_owner_save_blocks_cursor_and_next_run(self):
        original = (self.project / 'notes.md').read_bytes()
        def save_during_install(directory, source, destination, flags):
            rename_entry(directory, source, destination, flags)
            if destination == 'register.md':
                (self.project / 'notes.md').write_bytes(original + b'Owner edit after notes exchange.\n')
        with patch('freehand_scheduler.updates.rename_entry', side_effect=save_during_install):
            self.assertEqual(self.run_job(), 1)
        self.assertIn('**100**', (self.project / 'context.md').read_text())
        self.assertTrue((self.project / 'notes.md').read_text().endswith('Owner edit after notes exchange.\n'))
        self.assert_failed_without_changes(self.files(), 'manual reconciliation')

    def test_post_cursor_io_failure_retains_pending_and_holds(self):
        from freehand_scheduler import updates
        original = updates.snapshot
        exchanged = False
        def mark(directory, source, destination, flags):
            nonlocal exchanged
            rename_entry(directory, source, destination, flags)
            if destination == 'context.md':
                exchanged = True
        def io_error(directory, name, **options):
            if exchanged and name == 'context.md':
                raise OSError('Synthetic verification failure')
            return original(directory, name, **options)
        with patch.object(updates, 'rename_entry', side_effect=mark), patch.object(updates, 'snapshot', side_effect=io_error):
            self.assertEqual(self.run_job(), 1)
        self.assertIn('**103**', (self.project / 'context.md').read_text())
        self.assertIn('Pending attachment: update ID 103; message ID 7', (self.project / 'notes.md').read_text())
        self.assertTrue(list(self.project.glob('.freehand-update-*')))
        self.assertTrue((self.cfg.state_directory / 'maintenance-reconcile.json').is_file())
        with self.assertRaisesRegex(ValueError, 'manual reconciliation'):
            check_files(self.cfg)
        self.assert_failed_without_changes(self.files(), 'manual reconciliation')

    def test_fenced_examples_and_non_table_cursor(self):
        fake = '```md\n## 2026-12-07 — example\nLatest successfully reviewed cursor **500**\n```\n\n'
        (self.project / 'notes.md').write_text(fake + NOTES_HEAD + NOTES_TAIL)
        (self.project / 'register.md').write_text('~~~\n## Current monitoring status\n~~~\n' + REGISTER)
        context = self.project / 'context.md'
        context.write_text(CONTEXT.replace('| --- | --- |', '| example | data |'))
        with self.assertRaisesRegex(ValueError, 'table'):
            check_files(self.cfg)
        context.write_text('```markdown\n' + CONTEXT + '```\n' + CONTEXT)
        check_files(self.cfg)
        self.assertEqual(self.run_job(), 0, self.last())
        self.assertTrue((self.project / 'notes.md').read_text().startswith(fake + NOTES_HEAD + '## 2026-12-16'))
        self.assertTrue(context.read_text().startswith('```markdown\n' + CONTEXT + '```\n'))

    def test_fenced_records_cannot_hide_a_real_pending_attachment(self):
        marker = 'Pending attachment: update ID 103; message ID 7'
        example = ('```literal```\n````markdown\n## 2026-10-01 — Example\n```\n'
                   + marker + '\n````\n    ' + marker + '\n')
        notes = self.project / 'notes.md'
        notes.write_text(example + NOTES_HEAD + NOTES_TAIL)
        self.assertEqual(self.run_job(), 0, self.last())
        text = notes.read_text()
        self.assertTrue(text.startswith(example + NOTES_HEAD + '## 2026-12-16 — Scheduled review'))
        self.assertEqual(text.removeprefix(example).splitlines().count(marker), 1)
        self.assertTrue(text.endswith(NOTES_TAIL))

    def test_standalone_record_grammar_and_fences(self):
        from freehand_scheduler.maintenance import _visible
        for opener, closer in [('```text', '```'), ('  ~~~`info`', '~~~~'), ('````', '   `````')]:
            lines = ['```inline```', opener, '## fake', '``` short/info', 'hidden', closer, 'visible']
            with self.subTest(opener=opener):
                self.assertEqual(list(_visible([line + '\r' for line in lines])),
                                 [(0, lines[0]), (6, 'visible')])

    def test_unrequested_weekly_file_is_not_an_input(self):
        weekly = self.project / 'reviews/REVIEW_2026-12-14.md'
        weekly.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
        check_files(self.cfg)
        self.assertEqual(self.run_job(), 0, self.last())
        self.assertEqual(weekly.stat().st_size, 2 * 1024 * 1024 + 1)

    def test_reject_structural_fragments(self):
        review = Review(100, (101, 103), ((103, 7),), None)
        for text in ('intro\n====', 'title\n---', 'a|b\n---|---', 'Note <!-- hidden -->', '    # title',
                     '> Status\n> ===', '- ## Status', '1. > - ### title', '> > 3) ---'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'structural'):
                decode_answer(json.dumps(dict(ANSWER, evidence_note=text)), review)

    def test_strict_configuration(self):
        replacements = [
            ('timeout_seconds = 20\n', 'timeout_seconds = 20\nwrite_files = ["out.md"]\n'),
            ('read_files = ["notes.md", "context.md", "register.md"]', 'read_files = ["notes.md", "context.md"]'),
            ('context = "context.md"', 'context = "notes.md"'),
            ('timezone = "Asia/Bangkok"', 'timezone = "Mars/Base"'),
            ('timezone = "Asia/Bangkok"', 'timezone = "../etc/zone"'),
            ('weekly_prefix = "reviews/REVIEW_"', 'weekly_prefix = "../REVIEW_"'),
            ('weekly_prefix = "reviews/REVIEW_"', 'weekly_prefix = "/tmp/REVIEW_"'),
            ('weekly_prefix = "reviews/REVIEW_"', 'weekly_prefix = ".hidden/REVIEW_"'),
            ('timezone = "Asia/Bangkok"', 'timezone = "Asia/Bangkok"\nextra = true'),
            ('mode = "agent"', 'mode = "report"'),
        ]
        for old, new in replacements:
            with self.subTest(new=new):
                self.config.write_text(self.source.replace(old, new, 1))
                with self.assertRaises(ValueError):
                    read_config(self.config)
        self.config.write_text(re.sub(r'\[jobs\.evidence\].*?(?=\[jobs\.maintenance\])', '', self.source, flags=re.S))
        with self.assertRaisesRegex(ValueError, 'pinned evidence'):
            read_config(self.config)


class ReviewInputTests(unittest.TestCase):
    spec = Maintenance('notes.md', 'context.md', 'register.md', 'reviews/R_', 'Asia/Bangkok')
    slot = '2026-12-16T03:00:00.000000+00:00'

    def parse(self, line, slot=None):
        return review_input('Observed at 2026-12-16T03:00:00+00:00\n' + line + '\nUntrusted text',
                            self.spec, slot or self.slot)

    def test_valid_input_and_local_monday(self):
        good = 'REVIEW_INPUT {"base":5,"updates":[6,9],"attachments":[[9,2]],"weekly":"2026-12-14"}'
        self.assertEqual(self.parse(good), Review(5, (6, 9), ((9, 2),), date(2026, 12, 14)))
        # 00:30 Monday in Bangkok is still Sunday in UTC.
        self.assertEqual(self.parse(good, '2026-12-13T17:30:00+00:00').weekly, date(2026, 12, 14))
        self.assertEqual(self.parse('REVIEW_INPUT {"base":0,"updates":[],"attachments":[],"weekly":null}'),
                         Review(0, (), (), None))

    def test_strict_fail_closed(self):
        base = dict(base=5, updates=[6, 9], attachments=[[9, 2]], weekly=None)
        lines = ['{"base":5,"updates":[],"attachments":[],"weekly":null}',
                 'REVIEW_INPUT {"base":5,"base":5,"updates":[],"attachments":[],"weekly":null}',
                 'REVIEW_INPUT {"base":NaN,"updates":[],"attachments":[],"weekly":null}']
        for override in [dict(base=-1), dict(base=True), dict(base=1.0), dict(updates=[5]), dict(updates=[9, 6]),
                         dict(updates=[6, 6]), dict(attachments=[[8, 1]]), dict(attachments=[[9, 0]]),
                         dict(attachments=[[9, 2], [9, 2]]), dict(attachments=[[9, 2, 3]]),
                         dict(weekly='2026-12-15'), dict(weekly='2026-12-21'), dict(weekly='14-12-2026'),
                         dict(extra=1)]:
            lines.append('REVIEW_INPUT ' + json.dumps({**base, **override}))
        for line in lines:
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, 'coverage unknown'):
                self.parse(line)
        with self.assertRaises(ValueError):
            review_input('Observed at x\nREVIEW_INPUT ' + json.dumps(base), self.spec, self.slot)


if __name__ == '__main__':
    unittest.main()
