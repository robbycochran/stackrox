"""Read test evidence without running the code under test.

Cases are (id, outcome, seconds or None). Lists preserve duplicate observations.
"""
from collections import Counter
import math
import re
from xml.etree import ElementTree as ET


def check(condition, message):
    if not condition:
        raise ValueError(message)


def go_tests(lines):
    cases, pending, packages, percentages = [], [], [], {}
    starts, finishes = Counter(), Counter()
    for line in lines:
        pct = re.match(r'^(?:ok|FAIL)?\s+(\S+)\s+.*?coverage: ([\d.]+)% of statements', line)
        if pct:
            percentages[pct[1]] = float(pct[2])
        start = re.match(r'^=== RUN\s+(.+)$', line)
        if start:
            starts[start[1]] += 1
        result = re.match(r'^\s*--- (PASS|SKIP|FAIL): (.+?) \(([\d.]+)s\)$', line)
        if result:
            pending.append((result[2], result[1], float(result[3])))
            finishes[result[2]] += 1
        pkg = re.match(r'^(ok|FAIL|\?)\s+(\S+)\s+(.*)', line)
        if pkg and '/' in pkg[2]:
            cached = '(cached)' in pkg[3]
            duration = re.match(r'([\d.]+)s\b', pkg[3])
            state = 'cached' if cached else pkg[1]
            packages.append((pkg[2], state, float(duration[1]) if duration else None))
            # Cached verbose output replays old durations.
            cases.extend((pkg[2] + ' ' + name, outcome, None if cached else seconds)
                         for name, outcome, seconds in pending)
            pending.clear()
        elif line.startswith('\t') and pct:
            packages.append((pct[1], 'coverage-only', None))
    check(cases and not pending and starts == finishes, 'Unpaired Go test events or missing package footer')
    return dict(cases=cases, packages=packages, percentages=percentages)


def text_tests(lines, runner):
    if runner == 'go':
        return go_tests(lines)
    cases, total, pending = [], None, None
    for line in lines:
        if runner == 'vitest':
            match = re.match(r'^\s*([✓↓×]) (.+?)(?: ([\d.]+)(ms|s))?$', line)
            if match:
                state = {'✓': 'PASS', '↓': 'SKIP', '×': 'FAIL'}[match[1]]
                seconds = float(match[3]) / (1000 if match[4] == 'ms' else 1) if match[3] else None
                cases.append((match[2], state, seconds))
            summary = re.match(r'^\s*Tests\s+.*\((\d+)\)$', line)
        elif runner == 'bats':
            summary = re.fullmatch(r'1\.\.(\d+)', line)
            match = re.match(r'^(not ok|ok) (\d+) (.+?)(?: # in (\d+) ms)?$', line)
            if match:
                check(int(match[2]) == len(cases) + 1, 'Non-contiguous Bats plan')
                name = re.split(r'\s+#\s*skip\b', match[3], flags=re.I)[0]
                state = 'FAIL' if match[1] == 'not ok' else 'SKIP' if name != match[3] else 'PASS'
                cases.append((name, state, int(match[4]) / 1000 if match[4] else None))
        elif runner == 'unittest':
            # A Python docstring can put the outcome on the following line.
            match = re.match(r'^\w+ \(([\w.]+)\)', line)
            if match:
                pending = match[1]
            result = re.search(r' \.\.\. (ok|FAIL|ERROR|skipped\b.*|expected failure|unexpected success)$', line)
            if result and pending:
                state = {'ok': 'PASS', 'expected failure': 'XFAIL', 'unexpected success': 'XPASS'}
                cases.append((pending, 'SKIP' if result[1].startswith('skipped')
                              else state.get(result[1], result[1]), None))
                pending = None
            summary = re.match(r'^Ran (\d+) tests? in ', line)
        else:
            raise ValueError(f'Unknown runner {runner}')
        if summary:
            total = int(summary[1])
    check(cases and len(cases) == total, f'{runner} parsed {len(cases)} cases, expected {total}')
    return dict(cases=cases)


def spock(lines):
    """Gradle console output lacks a reliable, independent per-task count."""
    task, cases = None, []
    for line in lines:
        header = re.fullmatch(r'> Task :(test\w*)', line)
        if header and header[1] != 'testClasses':
            task = header[1]
        case = re.fullmatch(r'([\w.$]+ > .+?) (PASSED|SKIPPED|FAILED)', line)
        if case and task:
            result = {'PASSED': 'PASS', 'SKIPPED': 'SKIP', 'FAILED': 'FAIL'}[case[2]]
            cases.append((task + ' ' + case[1], result, None))
    check(cases, 'No Spock outcomes in this phase')
    return dict(cases=cases, incomplete='Console only. Verify Gradle XML, retries and fixture state.')


def junit(xml):
    """Read trusted local Gradle/pytest/JUnit XML, keeping parameter names intact."""
    root = ET.fromstring(xml)
    check(root.tag in ('testsuites', 'testsuite'), 'Expected JUnit XML')
    cases = []
    for suite in root.iter('testsuite'):
        for case in suite.findall('testcase'):
            key = ' / '.join([suite.get('name', ''), case.get('classname', ''), case.attrib['name']])
            status = next((value for tag, value in [
                ('error', 'ERROR'), ('failure', 'FAIL'), ('skipped', 'SKIP'),
                ('flakyFailure', 'FLAKY'), ('flakyError', 'FLAKY'),
                ('rerunFailure', 'FLAKY'), ('rerunError', 'FLAKY')
            ] if case.find(tag) is not None), 'PASS')
            if status == 'PASS' and case.get('status', '').lower() in ('notrun', 'disabled', 'skipped'):
                status = 'SKIP'
            duration = float(case.get('time')) if case.get('time') else None
            check(duration is None or (math.isfinite(duration) and duration >= 0), 'Invalid JUnit time')
            cases.append((key, status, duration))
        if 'tests' in suite.attrib:
            check(int(suite.get('tests')) == len(list(suite.iter('testcase'))), 'Incomplete JUnit suite')
    check(cases and int(root.get('tests', len(cases))) == len(cases), 'Incomplete JUnit report')
    return cases


def go_profile(text):
    lines = iter(text.splitlines())
    mode = next(lines, '')
    check(mode in ('mode: atomic', 'mode: count', 'mode: set'), 'Missing Go coverage mode')
    hits = {}
    for line in lines:
        match = re.fullmatch(r'(.+:\d+\.\d+,\d+\.\d+ \d+) (\d+)', line)
        check(match, 'Malformed Go coverage record')
        key = match[1]  # source range AND statement count
        hits[key] = hits.get(key, False) or int(match[2]) > 0
    check(hits, 'Empty Go coverage profile')
    return dict(kind='go-block', mode=mode[6:], hits=hits)


def cobertura(xml):
    """Line hits from coverage.py or other Cobertura exporters."""
    hits = {}
    for cls in ET.fromstring(xml).iter('class'):
        for line in cls.findall('lines/line'):
            key = cls.attrib['filename'] + ':' + str(int(line.attrib['number']))
            hits[key] = hits.get(key, False) or int(line.attrib['hits']) > 0
    check(hits, 'Empty Cobertura report')
    return dict(kind='line', hits=hits)
