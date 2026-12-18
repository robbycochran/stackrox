"""Offline regression checks for the evidence boundaries."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import collect
from compare import compare, coverage, differences, local_report, timings
from readers import cobertura, go_profile, go_tests, junit, spock, text_tests
from report import render


def run(cases=(('one', 'PASS', 1),), **extra):
    suite = dict(runner='bats', layer='unit', result='success', cases=cases)
    suite.update(extra)
    return dict(label='test', revision='abc', source='abc', jobs={}, result='success',
                issues=[], seconds=4, suites={'example': suite})


def profile(first=0, second=1):
    return {'coverage': go_profile(f'mode: set\na.go:1.2,2.4 2 {first}\na.go:5.1,5.9 2 {second}')}


class ComparisonTests(unittest.TestCase):
    def test_ids_cannot_be_replaced_at_constant_count(self):
        old = run()
        new = run([('two', 'PASS', 1)])
        result = compare(old, new)
        self.assertTrue(result['review_required'])
        self.assertEqual([c['change'] for c in result['suites']['example']['changes']], ['missing', 'added'])

    def test_outcome_and_repeat_counts(self):
        case = ('one', 'PASS', 1)
        self.assertEqual(differences([case], [('one', 'PASS', 9)]), [])
        for replacement in [[case, case], [('one', 'SKIP', 0)]]:
            self.assertEqual(differences([case], replacement)[0]['change'], 'changed')
            self.assertEqual(timings([case], replacement), [])
        self.assertEqual(timings([case, case], [('one', 'PASS', .25)] * 2)[0]['delta'], -1.5)

    def test_incomplete_results_cannot_pass(self):
        for row in [run([]), run([('t', 'FAIL', 0)]), run([('t', 'SKIP', 0)]),
                    run(incomplete='no total'), run(runner='go'), run(result='failure')]:
            self.assertTrue(compare(row, row)['review_required'])
        self.assertFalse(compare(run(), run())['review_required'])

    def test_unpaired_suites(self):
        for other in [run(layer='cluster'), run(runner='spock'), dict(run(), suites={})]:
            self.assertEqual(compare(run(), other)['suites']['example']['status'], 'unpaired')

    def test_equal_totals_can_hide_lost_hits(self):
        old, new = profile(), profile(1, 0)
        diff = coverage(old, new, True)
        self.assertEqual(diff['lost'], ['a.go:5.1,5.9 2'])
        self.assertEqual(diff['gained_statements'], 2)
        self.assertTrue(compare(run(**old), run(**new))['review_required'])
        self.assertEqual(coverage(old, new, False)['kind'], 'unavailable')
        new['coverage']['mode'] = 'atomic'
        self.assertEqual(coverage(old, new, True)['kind'], 'unavailable')
        self.assertEqual(coverage({}, old, True)['kind'], 'unavailable')

    def test_changed_scope_and_repeated_ranges(self):
        after = go_profile('mode: set\nx.go:1.1,1.3 1 1\nx.go:1.1,1.3 1 0')
        diff = coverage(profile(), {'coverage': after}, True)
        self.assertEqual((len(diff['removed_scope']), diff['after']['hit'], diff['lost']), (2, 1, []))
        with self.assertRaises(ValueError):
            go_profile('mode: set\ntruncated')

    def test_sources_and_repos(self):
        old = dict(run(), repo=collect.FORK)
        self.assertEqual(compare(old, old)['scope'], 'Fork vs fork')
        for new in [dict(old, source='def'), dict(old, repo=collect.UPSTREAM)]:
            self.assertTrue(compare(old, new)['review_required'])
        with patch('collect.api', return_value={'repository': {'full_name': collect.UPSTREAM}, 'id': 42}) as api:
            with self.assertRaisesRegex(ValueError, 'another repository'):
                collect.collect('42')
            api.assert_called_once_with(collect.FORK, 'actions/runs/42')

    def test_offline_manifest(self):
        spec = dict(label='job', revision='123', result='success', suites=[
            dict(name='gradle', runner='spock', layer='cluster', result='success', junit=['cases.xml'])])
        xml = b'<testsuite><testcase name="one"/></testsuite>'
        with patch.object(Path, 'read_text', return_value=json.dumps(spec)), patch.object(Path, 'read_bytes', return_value=xml):
            data = local_report(Path('job.json'))
            self.assertFalse(compare(data, data)['review_required'])

    def test_escape_html(self):
        report = compare(run(), dict(run(), label='</script><img src=x>'))
        self.assertNotIn('</script><img', render(report))


class ReaderTests(unittest.TestCase):
    def test_go_and_cache(self):
        lines = ['=== RUN   TestA', '=== RUN   TestA/sub', '  --- PASS: TestA/sub (0.10s)',
                 '--- PASS: TestA (0.25s)', 'ok  x/a  (cached)  coverage: 45.0% of statements']
        result = go_tests(lines)
        self.assertEqual(result['cases'][0], ('x/a TestA/sub', 'PASS', None))
        self.assertEqual(result['percentages'], {'x/a': 45.0})
        for incomplete in [lines[:-1], lines[1:]]:
            with self.assertRaises(ValueError):
                go_tests(incomplete)

    def test_select_only_unit_step(self):
        log = ['T ##[group]Run make ui-test', 'T ✓ x > tested 30ms', 'T Tests 1 passed (1)',
               'T ##[group]Run make integration', 'T ✓ extra 1s']
        result = text_tests(collect.section(log, 'make ui-test'), 'vitest')
        self.assertEqual(result['cases'], [('x > tested', 'PASS', .03)])
        with self.assertRaises(ValueError):
            text_tests(['✓ x 10ms', 'Tests 2 passed (2)'], 'vitest')

    def test_tap_and_unittest(self):
        bats = text_tests(['1..2', 'ok 1 first # in 8 ms', 'ok 2 skip me # skip missing tool'], 'bats')
        self.assertEqual(bats['cases'], [('first', 'PASS', .008), ('skip me', 'SKIP', None)])
        with self.assertRaises(ValueError):
            text_tests(['1..1', 'ok 2 missing'], 'bats')
        result = text_tests(['test_a (X.test_a)', 'doc ... ok', 'Ran 1 test in 0.1s'], 'unittest')
        self.assertEqual(result['cases'], [('X.test_a', 'PASS', None)])

    def test_spock_and_junit(self):
        self.assertIn('incomplete', spock(['> Task :testQA', 'X > sample [1] PASSED']))
        xml = ('<testsuite name="t" tests="3"><testcase name="x[1]" time="2"/>'
               '<testcase name="x[2]"><flakyFailure/></testcase>'
               '<testcase name="x[3]" status="notrun"/></testsuite>')
        self.assertEqual([r[1] for r in junit(xml)], ['PASS', 'FLAKY', 'SKIP'])
        with self.assertRaises(ValueError):
            junit(xml.replace('tests="3"', 'tests="4"'))

    def test_cobertura(self):
        xml = '<coverage><class filename="x.py"><lines><line number="5" hits="1"/></lines></class></coverage>'
        self.assertEqual(cobertura(xml)['hits'], {'x.py:5': True})
