"""Read public Actions metadata, logs and known artifacts through the signed-in gh CLI."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import io
import json
import re
import subprocess
import zipfile

from readers import check, go_profile, spock, text_tests

FORK = 'robbycochran/stackrox'
UPSTREAM = 'stackrox/stackrox'
UNITS = {
    'go': ('go', 'Go unit tests', 'go-unit-tests'),
    'go-release': ('go', 'Go unit tests', 'go-unit-tests'),
    'ui': ('vitest', 'UI unit tests', 'ui-test'),
    'shell': ('bats', 'Shell unit tests', 'shell-unit-tests'),
    'python': ('unittest', 'OpenShift CI Wrapper Unit Tests', '-C .openshift-ci test'),
}
ALIASES = {'go (GOTAGS="")': 'go', 'go (GOTAGS=release)': 'go-release',
           'shell-unit-tests': 'shell', 'openshift-ci-unit-tests': 'python'}


def seconds(start, end):
    def timestamp(t):
        return datetime.fromisoformat(t.replace('Z', '+00:00'))
    return (timestamp(end) - timestamp(start)).total_seconds()


def api(repo, endpoint, binary=False):
    response = subprocess.check_output(['gh', 'api', f'repos/{repo}/{endpoint}'])
    return response if binary else json.loads(response)


def source_digest(repo, sha):
    # Compare the tracked inputs, including tests and dependency locks. Allow only
    # the experiment workflow and the comparator itself to differ.
    tree = api(repo, f'git/trees/{sha}?recursive=1')
    check(not tree['truncated'], 'Git tree truncated')
    files = sorted((e['path'], e['mode'], e['sha']) for e in tree['tree']
                   if e['type'] != 'tree' and not e['path'].startswith('tools/ci-compare/')
                   and e['path'] not in ('.github/workflows/fork-unit-tests.yml',
                                          '.github/workflows/fork-compare.yml'))
    check(files, 'Empty Git tree')
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def section(stream, command):
    started = False
    for raw in stream:
        line = re.sub(r'\x1b\[[0-9;]*m', '', raw.rstrip().partition(' ')[2])
        if line.startswith('##[group]Run '):
            if started:
                return
            started = line.endswith(command)
        elif started:
            if line.startswith('Post job cleanup.'):
                return
            yield line


@contextmanager
def step_log(repo, job, command):
    cmd = ['gh', 'api', f'repos/{repo}/actions/jobs/{job["id"]}/logs']
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors='replace') as proc:
        yield section(proc.stdout, command)
        for _ in proc.stdout:  # Ignore subsequent integration tests and reporting.
            pass
        check(proc.wait() == 0, f'Log unavailable for {job["id"]}')


def profile(repo, artifact, sha):
    check(not artifact['expired'], 'Coverage artifact expired')
    check(artifact['workflow_run']['head_sha'] == sha, 'Wrong artifact revision')
    archive = api(repo, f'actions/artifacts/{artifact["id"]}/zip', binary=True)
    digest = 'sha256:' + hashlib.sha256(archive).hexdigest()
    check(digest == artifact['digest'], 'Artifact checksum mismatch')
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        check(z.getinfo('coverage.out').file_size < 128 * 1024**2, 'Oversized profile')
        result = go_profile(z.read('coverage.out').decode())
        total = z.read('coverage-functions.txt').decode().splitlines()[-1].split()
        check(total[:2] == ['total:', '(statements)'], 'Missing go tool cover summary')
    return dict(result, total=total[-1], digest=digest, artifact=artifact['id'])


def suite(repo, job, runner, step_name, command):
    step = next((s for s in job['steps'] if s['name'].lower() == step_name.lower()), None)
    check(step and step['conclusion'] in ('success', 'failure'), f'{step_name} did not complete')
    with step_log(repo, job, command) as lines:
        data = spock(lines) if runner == 'spock' else text_tests(lines, runner)
    return dict(data, runner=runner, layer='cluster' if runner == 'spock' else 'unit',
                job=job['name'], result=step['conclusion'],
                seconds=seconds(step['started_at'], step['completed_at']),
                feedback=seconds(job['started_at'], step['completed_at']))


def collect(ref):
    repo, sep, number = ref.rpartition('@')
    if not sep:
        repo = FORK
    check(repo in (FORK, UPSTREAM) and number.isdecimal(), 'Expected [owner/repo@]RUN_ID')
    path = f'actions/runs/{number}'
    run = api(repo, path)
    check(run['repository']['full_name'] == repo and run['id'] == int(number),
          'Run belongs to another repository or ID')
    check(run['status'] == 'completed', f'{ref} is still running')
    sha = run['head_sha']
    jobs = api(repo, path + '/jobs?per_page=100&filter=latest')
    check(len(jobs['jobs']) == jobs['total_count'], 'Too many jobs for one page')
    data = dict(label=f'{repo}@{number}', repo=repo, run=int(number), attempt=run['run_attempt'],
                url=run['html_url'], workflow=run['path'], revision=sha, branch=run['head_branch'],
                result=run['conclusion'], source=source_digest(repo, sha), jobs={}, suites={}, issues=[])
    issues, suites = data['issues'], data['suites']
    if run['run_attempt'] != 1:
        issues.append('Rerun can mix attempts. Raw profiles withheld.')
    data['seconds'] = seconds(run['run_started_at'], run['updated_at'])
    qa = run['path'].endswith('/e2e-dispatch.yaml')
    for job in jobs['jobs']:
        name = job['name']
        if name in data['jobs']:
            issues.append(f'Duplicate job {name}')
            continue
        steps = {s['name']: seconds(s['started_at'], s['completed_at']) for s in job['steps']
                 if s.get('started_at') and s.get('completed_at') and s['conclusion'] != 'skipped'}
        data['jobs'][name] = dict(result=job['conclusion'], url=job['html_url'], steps=steps,
                                  failed=[s['name'] for s in job['steps'] if s['conclusion'] == 'failure'],
                                  seconds=seconds(job['started_at'], job['completed_at'])
                                  if job['started_at'] and job['completed_at'] else None)
        key = ALIASES.get(name, name)
        targets = {}
        if qa and name.startswith('e2e-qa-tests-') and job['conclusion'] != 'skipped':
            for part in [1, 2]:
                targets[f'{name.split(" /")[0]}:part{part}'] = (
                    'spock', f'Run Part {part} tests', f'qa-tests-backend/scripts/run-part-{part}.sh')
        elif key in UNITS:
            runner, step, target = UNITS[key]
            targets[key] = (runner, step, 'make ' + target)
        for key, args in targets.items():
            try:
                check(key not in suites, 'Duplicate suite')
                suites[key] = suite(repo, job, *args)
            except (ValueError, subprocess.CalledProcessError) as exc:
                issues.append(f'{key}: {exc}')
    if run['path'].endswith(('/fork-unit-tests.yml', '/unit-tests.yaml')):
        expected = set(UNITS)
        if run['path'].endswith('/fork-unit-tests.yml'):
            expected.remove('python')
        if expected - suites.keys():
            issues.append('Missing suites: ' + ', '.join(sorted(expected - suites.keys())))
    if not suites:
        issues.append('No recognized completed suites')
    if run['run_attempt'] == 1 and any(s['runner'] == 'go' for s in suites.values()):
        artifacts = api(repo, path + '/artifacts?per_page=100')
        check(len(artifacts['artifacts']) == artifacts['total_count'], 'Too many artifacts for one page')
        for key in ('go', 'go-release'):
            found = [a for a in artifacts['artifacts'] if a['name'] == 'coverage-' + key]
            if key in suites and found:
                try:
                    check(len(found) == 1, 'Ambiguous Go artifacts')
                    suites[key]['coverage'] = profile(repo, found[0], sha)
                except (ValueError, KeyError, IndexError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
                    issues.append(f'{key}: {exc}')
    return data
