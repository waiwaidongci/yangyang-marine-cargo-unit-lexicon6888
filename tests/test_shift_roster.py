import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import shift_roster, workflow
from service.errors import ServiceError

FIXTURE = Path('fixtures/evening-shift-roster.json')


def packet():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


def ids(entries):
    return [item['case_id'] for item in entries]


class RosterRuleTests(unittest.TestCase):
    def test_tonight_fixture_adopts_three_in_rule_order(self):
        report = shift_roster.build_report(packet())
        self.assertEqual(report['shift_id'], '2026-12-08-evening')
        self.assertEqual(report['rule_version'], shift_roster.RULE_DEACTIVATION_V2)
        self.assertEqual(report['seats_per_shift'], 3)
        self.assertEqual(report['candidate_count'], 9)
        self.assertEqual(report['selected_count'], 3)
        self.assertEqual(report['not_selected_count'], 6)
        self.assertEqual(
            ids(report['roster']), ['rvq-03', 'rvq-06', 'rvq-01'])
        self.assertEqual([item['order'] for item in report['roster']], [1, 2, 3])
        self.assertEqual([item['slot'] for item in report['roster']], [
            shift_roster.ROLE_GUARANTEE_A,
            shift_roster.ROLE_GUARANTEE_B,
            shift_roster.ROLE_DISCRETIONARY,
        ])
        # Both mandatory categories are represented, and both overflow.
        self.assertTrue(report['both_categories_overflow'])
        self.assertEqual(report['category_counts'], {
            'two_shift_unreviewed': 6,
            'expired_unsignable': 5,
            'overlap_both': 3,
        })
        self.assertTrue(all(
            cover['guarantee_met'] for cover in report['coverage'].values()))
        # Non-selected items are listed in deterministic priority-rank order.
        self.assertEqual(ids(report['not_selected']),
                         ['rvq-02', 'rvq-09', 'rvq-04', 'rvq-05', 'rvq-08', 'rvq-07'])
        for item in report['not_selected']:
            self.assertTrue(item['reason_codes'])
            self.assertTrue(item['reasons'])

    def _tie_packet(self, competitors):
        # Two high-wait anchors lock the A and B guarantee seats; the
        # competitors only contest the discretionary third seat.
        return {
            'shift_id': 'tie-break-shift',
            'candidates': [
                {'case_id': 'a-anchor', 'missed_shifts': 3, 'explanation_status': 'valid',
                 'waiting_minutes': 900, 'invalidation_scope': 0},
                {'case_id': 'b-anchor', 'missed_shifts': 0, 'explanation_status': 'expired',
                 'waiting_minutes': 800, 'invalidation_scope': 1},
                *competitors,
            ],
        }

    def test_discretionary_seat_follows_wait_then_scope_then_id(self):
        # Wait duration is the primary key: longer wait beats wider scope.
        report = shift_roster.build_report(self._tie_packet([
            {'case_id': 'scope-king', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 100, 'invalidation_scope': 99},
            {'case_id': 'wait-king', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 101, 'invalidation_scope': 1},
        ]))
        self.assertEqual(ids(report['roster']), ['a-anchor', 'b-anchor', 'wait-king'])

        # Equal wait -> broader invalidation scope wins.
        report = shift_roster.build_report(self._tie_packet([
            {'case_id': 'wide', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 100, 'invalidation_scope': 9},
            {'case_id': 'narrow', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 100, 'invalidation_scope': 2},
        ]))
        self.assertEqual(ids(report['roster']), ['a-anchor', 'b-anchor', 'wide'])

        # Equal wait and scope -> lexicographic case_id ascending is final.
        report = shift_roster.build_report(self._tie_packet([
            {'case_id': 'zzz', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 100, 'invalidation_scope': 3},
            {'case_id': 'aaa', 'missed_shifts': 2, 'explanation_status': 'expired',
             'waiting_minutes': 100, 'invalidation_scope': 3},
        ]))
        self.assertEqual(ids(report['roster']), ['a-anchor', 'b-anchor', 'aaa'])

    def test_guarantees_work_with_single_category_and_overlap(self):
        # Only A candidates exist: slot 1 is the A guarantee, remaining slots
        # fill by priority; no B guarantee is invented.
        data = {'shift_id': 'only-a', 'candidates': [
            {'case_id': 'a1', 'missed_shifts': 2, 'explanation_status': 'valid',
             'waiting_minutes': 10, 'invalidation_scope': 0},
            {'case_id': 'a2', 'missed_shifts': 5, 'explanation_status': 'valid',
             'waiting_minutes': 99, 'invalidation_scope': 0},
        ]}
        report = shift_roster.build_report(data)
        self.assertEqual(ids(report['roster']), ['a2', 'a1'])
        self.assertEqual(report['coverage'][shift_roster.CATEGORY_EXPIRED]['candidate_count'], 0)
        self.assertFalse(report['coverage'][shift_roster.CATEGORY_EXPIRED]['guarantee_met'])

        # One overlapping query satisfies both guarantees; no duplicate slot.
        overlap = {'shift_id': 'overlap', 'candidates': [
            {'case_id': 'both', 'missed_shifts': 4, 'explanation_status': 'expired',
             'waiting_minutes': 500, 'invalidation_scope': 7, 'legacy_sign_mark': True},
            {'case_id': 'plain', 'missed_shifts': 0, 'explanation_status': 'valid',
             'waiting_minutes': 1, 'invalidation_scope': 0},
        ]}
        report = shift_roster.build_report(overlap)
        self.assertEqual(ids(report['roster']), ['both', 'plain'])
        self.assertEqual(len({i['case_id'] for i in report['roster']}), 2)
        self.assertTrue(report['coverage'][shift_roster.CATEGORY_UNREVIEWED]['guarantee_met'])
        self.assertTrue(report['coverage'][shift_roster.CATEGORY_EXPIRED]['guarantee_met'])
        both_entry = report['roster'][0]
        self.assertFalse(both_entry['signable_now'])
        self.assertTrue(both_entry['legacy_mark_overridden'])

    def test_selection_is_deterministic_across_repeated_runs(self):
        first = shift_roster.build_report(packet())
        second = shift_roster.build_report(packet())
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(second, sort_keys=True, ensure_ascii=False))

    def test_deactivation_v2_forces_expired_explanations_unsignable(self):
        data = {'shift_id': 'rule-check', 'rule_version': shift_roster.RULE_DEACTIVATION_V2,
                'candidates': [
                    {'case_id': 'stale-mark', 'missed_shifts': 0,
                     'explanation_status': 'expired', 'waiting_minutes': 10,
                     'invalidation_scope': 1, 'legacy_sign_mark': True},
                ]}
        report = shift_roster.build_report(data)
        entry = report['roster'][0]
        self.assertFalse(entry['signable_now'])
        self.assertTrue(entry['legacy_mark_overridden'])
        self.assertIn(shift_roster.CATEGORY_EXPIRED, entry['qualifies'])
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertNotIn('"signable_now": true', serialized.replace(' ', ''))

    def test_legacy_v1_policy_honors_old_sign_mark(self):
        data = {'shift_id': 'rule-old', 'rule_version': shift_roster.RULE_LEGACY_V1,
                'candidates': [
                    {'case_id': 'stale-mark', 'missed_shifts': 0,
                     'explanation_status': 'expired', 'waiting_minutes': 10,
                     'invalidation_scope': 1, 'legacy_sign_mark': True},
                ]}
        report = shift_roster.build_report(data)
        entry = report['roster'][0]
        self.assertTrue(entry['signable_now'])
        self.assertFalse(entry['legacy_mark_overridden'])
        self.assertNotIn(shift_roster.CATEGORY_EXPIRED, entry['qualifies'])

    def test_input_validation(self):
        base = packet()
        bad_shift = json.loads(json.dumps(base))
        bad_shift['shift_id'] = 'Bad Shift!'
        with self.assertRaises(ValueError):
            shift_roster.build_report(bad_shift)

        bad_rule = json.loads(json.dumps(base))
        bad_rule['rule_version'] = 'never-existed'
        with self.assertRaises(ValueError):
            shift_roster.build_report(bad_rule)

        duplicate = json.loads(json.dumps(base))
        duplicate['candidates'][1]['case_id'] = duplicate['candidates'][0]['case_id']
        with self.assertRaises(ValueError):
            shift_roster.build_report(duplicate)

        bad_wait = json.loads(json.dumps(base))
        bad_wait['candidates'][0]['waiting_minutes'] = -5
        with self.assertRaises(ValueError):
            shift_roster.build_report(bad_wait)

        bool_int = json.loads(json.dumps(base))
        bool_int['candidates'][0]['missed_shifts'] = True
        with self.assertRaises(ValueError):
            shift_roster.build_report(bool_int)

        bad_status = json.loads(json.dumps(base))
        bad_status['candidates'][0]['explanation_status'] = 'unknown'
        with self.assertRaises(ValueError):
            shift_roster.build_report(bad_status)

        empty = {'shift_id': 'empty', 'candidates': []}
        with self.assertRaises(ValueError):
            shift_roster.build_report(empty)


class RosterActionPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'roster.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                              workflow.REPLAY_ACTIONS)
        self.data = packet()

    def dispatch_roster(self, data=None, request_id=None):
        return self.app.dispatch('plan-shift-review', data if data is not None else self.data,
                                request_id)

    def test_first_adoption_then_unkeyed_retry_returns_same_order(self):
        first, first_replayed = self.dispatch_roster()
        self.assertFalse(first_replayed)
        self.assertFalse(first['shift_retry'])
        self.assertEqual(ids(first['roster']), ['rvq-03', 'rvq-06', 'rvq-01'])

        second, second_replayed = self.dispatch_roster()
        self.assertFalse(second_replayed)  # no Idempotency-Key on this call
        self.assertTrue(second['shift_retry'])
        self.assertEqual(ids(second['roster']), ids(first['roster']))
        self.assertEqual([i['slot'] for i in second['roster']],
                         [i['slot'] for i in first['roster']])
        self.assertEqual(second['not_selected'], first['not_selected'])
        self.assertEqual(second['selected_count'], first['selected_count'])
        self.assertEqual(second['not_selected_count'], first['not_selected_count'])

        with self.app.storage.connection() as db:
            rows = db.execute('SELECT COUNT(*) AS n FROM shift_roster').fetchone()
            self.assertEqual(rows['n'], 1)

    def test_retry_after_application_restart_keeps_list_and_order(self):
        first, _ = self.dispatch_roster()
        restarted = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        second, _ = restarted.dispatch('plan-shift-review', self.data)
        self.assertTrue(second['shift_retry'])
        self.assertEqual(ids(second['roster']), ids(first['roster']))
        self.assertEqual(json.dumps(second['roster'], sort_keys=True, ensure_ascii=False),
                         json.dumps(first['roster'], sort_keys=True, ensure_ascii=False))

    def test_same_shift_with_different_candidates_conflicts(self):
        self.dispatch_roster()
        changed = json.loads(json.dumps(self.data))
        changed['candidates'].pop()  # different candidate packet for same shift
        with self.assertRaises(ServiceError) as caught:
            self.dispatch_roster(changed)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'shift_roster_already_adopted')
        # The adopted roster is untouched.
        retry, _ = self.dispatch_roster()
        self.assertEqual(ids(retry['roster']), ['rvq-03', 'rvq-06', 'rvq-01'])

    def test_request_id_receipt_replays_adoption(self):
        first, replayed = self.dispatch_roster(request_id='shift-2026-12-08-evening')
        self.assertFalse(replayed)
        second, replayed_again = self.dispatch_roster(request_id='shift-2026-12-08-evening')
        self.assertTrue(replayed_again)
        self.assertEqual(ids(second['roster']), ids(first['roster']))

    def test_alias_action_is_registered(self):
        result, _ = self.app.dispatch('shift-review-roster', {
            'shift_id': 'alias-shift',
            'candidates': [
                {'case_id': 'q1', 'missed_shifts': 2, 'explanation_status': 'valid',
                 'waiting_minutes': 5, 'invalidation_scope': 0},
            ],
        })
        self.assertEqual(ids(result['roster']), ['q1'])

    def test_invalid_packet_is_audited_as_failure_without_roster(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch_roster({'shift_id': 'bad', 'candidates': []})
        self.assertEqual(caught.exception.status, 422)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM shift_roster').fetchone()['n'], 0)


if __name__ == '__main__':
    unittest.main()
