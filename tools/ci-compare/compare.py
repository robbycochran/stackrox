#!/usr/bin/env python3
"""Compare two StackRox run IDs, saved snapshots or local JUnit manifests."""
import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import subprocess
import sys
from xml.etree.ElementTree import ParseError

from collect import FORK, collect
from readers import check, cobertura, go_profile, junit
from report import render


def local_report(path):
    """Use one distinct lane per runner, test layer and build/environment variant."""
    manifest = json.loads(path.read_text())
    for field in ('label', 'revision', 'result'):
        check(isinstance(manifest[field], str) and manifest[field].strip(), f'Invalid {field}')
    data = dict(label=manifest['label'], revision=manifest['revision'], source=manifest['revision'],
                jobs={}, suites={}, issues=[], result=manifest['result'], seconds=manifest.get('seconds'))

    def read(name):
        file = (path.parent / name).resolve()
        check(file.is_relative_to(path.parent.resolve()), 'Expected an adjacent report')
        return file.read_bytes()

    for entry in manifest['suites']:
        name = entry['name']
        for field in ('name', 'runner', 'layer'):
            check(isinstance(entry[field], str) and entry[field].strip(), f'Invalid suite {field}')
        check(name not in data['suites'], 'Duplicate suite name')
        cases = []
        for filename in entry['junit']:
            cases.extend(junit(read(filename)))
        check(cases, 'Empty suite')
        suite = dict(cases=cases, layer=entry['layer'], runner=entry['runner'],
                     result=entry['result'], seconds=entry.get('seconds'))
        if 'coverage' in entry:
            spec = entry['coverage']
            raw = read(spec['file'])
            if spec['format'] == 'go':
                suite['coverage'] = go_profile(raw.decode())
            elif spec['format'] == 'cobertura':
                suite['coverage'] = cobertura(raw)
            else:
                raise ValueError('Unknown coverage format')
        data['suites'][name] = suite
    return data


def load(ref):
    if ref.endswith('.json.gz'):
        with gzip.open(ref, 'rt') as f:
            data = json.load(f)
        check(data['version'] == 1, 'Unknown snapshot version')
        return data
    data = local_report(Path(ref)) if ref.endswith('.json') else collect(ref)
    return dict(data, version=1)


def delta(a, b):
    return round(b - a, 4) if a is not None and b is not None else None


def differences(old, new):
    """Compare multisets by ID, preserving status changes and repeated executions."""
    def index(rows):
        by_name = defaultdict(Counter)
        for name, state, _ in rows:
            by_name[name][state] += 1
        return by_name

    a, b = index(old), index(new)
    return [{'id': key, 'before': a.get(key, {}), 'after': b.get(key, {}),
             'change': 'added' if key not in a else 'missing' if key not in b else 'changed'}
            for key in sorted(a.keys() | b.keys()) if a.get(key) != b.get(key)]


def timings(old, new):
    """Only compare successful, non-cached observations with matching multiplicity."""
    def index(rows):
        by_name = defaultdict(list)
        for name, outcome, duration in rows:
            by_name[name].append(duration if outcome in ('PASS', 'ok') else None)
        return by_name

    a, b = index(old), index(new)
    values = []
    for key in sorted(a.keys() & b.keys()):
        if len(a[key]) != len(b[key]) or None in a[key] + b[key]:
            continue
        left, right = round(sum(a[key]), 4), round(sum(b[key]), 4)
        if left != right:
            values.append(dict(id=key, before=left, after=right, delta=delta(left, right)))
    return sorted(values, key=lambda r: r['delta'])


def coverage(old, new, same_source):
    a, b = old.get('coverage'), new.get('coverage')
    result = {'kind': 'unavailable', 'before': None, 'after': None}
    pa, pb = old.get('percentages', {}), new.get('percentages', {})
    result['packages'] = [{'id': k, 'before': pa.get(k), 'after': pb.get(k),
                           'delta': delta(pa.get(k), pb.get(k))}
                          for k in sorted(pa.keys() | pb.keys()) if pa.get(k) != pb.get(k)]
    for side, data in [('before', a), ('after', b)]:
        if data:
            result[side] = dict(kind=data['kind'], total=data.get('total'),
                                hit=sum(data['hits'].values()), scope=len(data['hits']))
    if not a or not b:
        result['reason'] = 'Missing native coverage on one or both sides'
        return result
    if not same_source or (a['kind'], a.get('mode')) != (b['kind'], b.get('mode')):
        result['reason'] = 'Different source or coverage modes. Coordinates withheld.'
        return result
    x, y = a['hits'], b['hits']
    common = x.keys() & y.keys()
    result.update(kind=a['kind'], lost=sorted(k for k in common if x[k] and not y[k]),
                  gained=sorted(k for k in common if y[k] and not x[k]),
                  removed_scope=sorted(x.keys() - y.keys()), added_scope=sorted(y.keys() - x.keys()))
    if a['kind'] == 'go-block':
        # Go assigns a statement weight to each instrumented range.
        for field in ('lost', 'gained'):
            result[field + '_statements'] = sum(int(key.rsplit(' ', 1)[1]) for key in result[field])
    return result


def describe(suite):
    cases = suite['cases']
    return dict(seconds=suite.get('seconds'), feedback=suite.get('feedback'),
                result=suite['result'], runner=suite['runner'], layer=suite['layer'],
                cases=len(cases), outcomes=Counter(r[1] for r in cases),
                cached=sum(state == 'cached' for _, state, _ in suite.get('packages', [])))


def compare(old, new):
    source_match = bool(old['source']) and old['source'] == new['source']
    result = {k: {key: val for key, val in d.items() if key != 'suites'}
              for k, d in [('before', old), ('after', new)]}
    result.update(source_match=source_match, seconds_delta=delta(old['seconds'], new['seconds']),
                  suites={}, issues=list(old['issues']) + list(new['issues']))
    issues = result['issues']
    repos = (old.get('repo'), new.get('repo'))
    if repos == (FORK, FORK):
        result['scope'] = 'Fork vs fork'
    elif None in repos:
        result['scope'] = 'Includes local reports'
    elif repos[0] != repos[1]:
        result['scope'] = 'Cross-repository comparison'
        issues.append('Different repositories. Confirm workflow, environment and suite selection.')
    else:
        result['scope'] = 'Upstream vs upstream'
    if not source_match:
        issues.append('Source inputs differ or are unknown. Timings are observational.')
    if old['result'] != 'success' or new['result'] != 'success':
        issues.append('One or both workflows did not succeed. Inspect failed steps separately.')
    for name in sorted(old['suites'].keys() | new['suites'].keys()):
        a, b = old['suites'].get(name), new['suites'].get(name)
        entry = result['suites'][name] = dict(before=describe(a) if a else None,
                                             after=describe(b) if b else None)
        if not a or not b or (a['runner'], a['layer']) != (b['runner'], b['layer']):
            entry['status'] = 'unpaired'
            issues.append(f'{name}: missing suite or incompatible runner/layer')
            continue
        changes = differences(a['cases'], b['cases'])
        packages = differences(a.get('packages', []), b.get('packages', []))
        cov = coverage(a, b, source_match)
        entry.update(changes=changes, packages=packages, coverage=cov,
                     seconds_delta=delta(a.get('seconds'), b.get('seconds')),
                     feedback_delta=delta(a.get('feedback'), b.get('feedback')),
                     test_times=timings(a['cases'], b['cases']),
                     package_times=timings(a.get('packages', []), b.get('packages', [])))
        if a['runner'] == 'go':
            def roots(s):
                return [r for r in s['cases'] if '/' not in r[0].partition(' ')[2]]
            entry['top_level_changes'] = len(differences(roots(a), roots(b)))
        reasons = set()
        for side in (a, b):
            if side.get('incomplete'):
                reasons.add(side['incomplete'])
            if not side['cases'] or side['result'] != 'success':
                reasons.add('Empty or unsuccessful test step')
            outcomes = {r[1] for r in side['cases']}
            if 'PASS' not in outcomes or outcomes - {'PASS', 'SKIP', 'XFAIL'}:
                reasons.add('No passes, unexpected outcomes or retries')
        if reasons:
            entry['status'] = 'incomplete'
            issues.extend(f'{name}: {reason}' for reason in sorted(reasons))
        else:
            entry['status'] = 'different' if changes or packages else 'matched'
        if changes or packages:
            issues.append(f'{name}: observed cases, outcomes, repeats or package results differ')
        if a['runner'] == 'go' or a.get('coverage') or b.get('coverage'):
            if cov['kind'] == 'unavailable':
                issues.append(f"{name}: {cov['reason']}")
            elif cov['lost'] or cov['removed_scope'] or cov['added_scope']:
                issues.append(f'{name}: lost coverage or changed measured scope')
    if not result['suites']:
        issues.append('No suites to compare')
    result['review_required'] = bool(issues)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline')
    parser.add_argument('candidate')
    parser.add_argument('--out', type=Path, required=True, help='New report directory')
    parser.add_argument('--check', action='store_true', help='Exit 1 when review is required')
    args = parser.parse_args()
    check(not args.out.exists(), 'Choose a new --out directory')
    old, new = load(args.baseline), load(args.candidate)
    report = compare(old, new)
    page = render(report)
    args.out.mkdir(parents=True)
    for key, data in [('baseline', old), ('candidate', new)]:
        with gzip.open(args.out / (key + '.json.gz'), 'wt', encoding='utf-8') as out:
            json.dump(data, out, separators=(',', ':'))
    (args.out / 'comparison.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    (args.out / 'index.html').write_text(page, encoding='utf-8')
    print(report['scope'])
    print(f"{old['label']} -> {new['label']}")
    for name, row in report['suites'].items():
        print(name, row['status'], 'time delta (s)', row.get('seconds_delta'),
              'changed IDs', len(row.get('changes', [])))
        cov = row.get('coverage', {})
        if 'lost' in cov:
            print(' ', cov['kind'], 'lost', len(cov['lost']), 'gained', len(cov['gained']),
                  'scope removed', len(cov['removed_scope']), 'scope added', len(cov['added_scope']))
    for note in report['issues']:
        print('-', note)
    print('Review required' if report['review_required'] else 'Observed checks matched', args.out / 'index.html')
    return int(args.check and report['review_required'])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, ParseError, EOFError, subprocess.CalledProcessError) as exc:
        print(f'Comparison unavailable: {exc}', file=sys.stderr)
        sys.exit(2)
