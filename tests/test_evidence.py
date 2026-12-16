"""Strict parsing for approved helper settings and untrusted evidence envelopes."""
import json
import unittest
from datetime import UTC, datetime, timedelta

from freehand_scheduler.config import parse_evidence
from freehand_scheduler.evidence import MAX_PACKET, decode_packet, parts


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 15, tzinfo=UTC)
        self.settings = dict(helper='status.py', sha256='a' * 64, max_age_seconds=180, timeout_seconds=10)
        self.spec = parse_evidence(self.settings, 'sample')
        self.packet = dict(healthy=True, observed_at=self.now.isoformat(), text='no new events')

    def test_strict_helper_contract(self):
        for override in [dict(helper='../status.py'), dict(helper='/usr/bin/python'), dict(sha256='a' * 63),
                         dict(timeout_seconds=False), dict(max_age_seconds=0), dict(args=['arbitrary'])]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                parse_evidence({**self.settings, **override}, 'sample')

    def test_freshness_including_boundary(self):
        raw = json.dumps(self.packet).encode()
        self.assertIn('no new events', decode_packet(raw, self.spec, self.now + timedelta(seconds=180)))
        for seconds in [-1, 181]:
            with self.assertRaisesRegex(ValueError, 'coverage unknown'):
                decode_packet(raw, self.spec, self.now + timedelta(seconds=seconds))

    def test_untrusted_packet(self):
        for override in [dict(healthy=1), dict(healthy=False), dict(text='  '), dict(text='\x00'),
                         dict(observed_at='2026-12-15'), dict(observed_at=None), dict(extra=1)]:
            raw = json.dumps({**self.packet, **override}).encode()
            with self.subTest(override=override), self.assertRaises(ValueError):
                decode_packet(raw, self.spec, self.now)
        raw = b'{"healthy":false,' + json.dumps(self.packet).encode()[1:]
        for data in (raw, b'\xff', b'', b' ' * (MAX_PACKET + 1)):
            with self.assertRaises(ValueError):
                decode_packet(data, self.spec, self.now)

    def test_multibyte_packet_round_trip(self):
        text = 'A' + '📚' * 32000
        items = parts(text)
        self.assertEqual(''.join(items.values()), text)
        self.assertEqual(list(items), [f'@evidence/{n}' for n in range(1, 7)])
        self.assertTrue(all(len(value.encode()) <= 24 * 1024 for value in items.values()))

    def test_timestamp_grammar_and_invalid_offset_components(self):
        for stamp in ('2026-12-15T01:00:00+00:60', '2026-12-14T23:00:00-00:60',
                      '2026-12-15T00:00:00+00:00:60', '2026-12-15T00:00:00+24:00'):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                decode_packet(json.dumps(dict(self.packet, observed_at=stamp)).encode(), self.spec, self.now)
        for stamp in ('2026-12-15T00:00:00Z', '2026-12-15T07:00:00.000000+07:00'):
            self.assertIn('no new events', decode_packet(json.dumps(dict(self.packet, observed_at=stamp)).encode(),
                                                        self.spec, self.now))
