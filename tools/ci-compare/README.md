# Compare two StackRox test runs

Use this to investigate a timing change, identify missing tests and see which code stopped being exercised. Each comparison has one baseline and one candidate, in that order. **Both bare run IDs refer to robbycochran/stackrox.** The tool reads completed runs. It never pushes code, runs the product, starts CI or edits workflows.

Use Python 3.9+ and a signed-in GitHub CLI with read access to Actions logs and artifacts. Run from the repository root. This example uses the first two fork pushes. The first lacks raw Go profiles, so expect a review flag.

```sh
gh run list -R robbycochran/stackrox --branch unit/full-baseline --limit 12
python3 -B tools/ci-compare/compare.py 50184042417 50188302228 --out ../pair
```

Open `../pair/index.html` locally. Use the metric menu to rank slower and faster tests, look up package results, inspect missing IDs, search coverage coordinates or see setup costs and failures. The page works offline. Automation can read `comparison.json`. Keep the compressed input snapshots to replay a comparison after GitHub logs expire.

```sh
python3 -B tools/ci-compare/compare.py ../pair/baseline.json.gz ../pair/candidate.json.gz --out ../replay --check
python3 -B -m unittest discover -s tools/ci-compare -v
```

Use a fresh directory for every output. By default a generated report exits 0. With `--check`, status 1 means review the evidence. Invalid inputs or a failed collection that prevents a report exit 2. The separate fork comparison workflow runs the offline regression checks only. Choose the product runs yourself. The harness never selects a baseline automatically.

For an intentional cross-repository comparison, explicitly supply an ID such as `stackrox/stackrox@50093676224`. The report flags this for review. Each GitHub input records repository, workflow, run ID, attempt, branch, SHA and links. The source fingerprint compares tracked paths, modes and object IDs excluding only `tools/ci-compare/`, `.github/workflows/fork-unit-tests.yml` and `.github/workflows/fork-compare.yml`. Inspect those files separately when changing how tests execute. Tool versions, hosted runner load, environment, caches and fixture state can still differ.

## What counts as the same test?

The runner parses observations. The layer identifies the system exercised. A suite name distinguishes variants such as release tags, platform or cluster phase. Only matching suite, runner and layer are paired. Within a pair, IDs, outcomes and execution counts must agree. A changed skip or repetition matters. Generated names can vary, so investigate raw differences before concluding that behavior disappeared.

| Evidence | Identity and checks | Coverage |
| --- | --- | --- |
| Go unit, default and release separately | Package plus full test or subtest name. Check start and finish counts, package statuses and top-level changes. | Root-module Go profiles per variant when uploaded. Package percentages are secondary. |
| UI unit, Vitest | File and test path, checked against the reported count | Unavailable from these logs |
| Shell unit, Bats | TAP case name and outcome, checked against plan and sequence | Unavailable from these logs |
| Python unit, OpenShift CI wrapper | Verbose unittest ID and reported count, when that job is present | Optional local Cobertura |
| Groovy cluster QA, Spock | Gradle task and displayed case in each platform and phase. Console data always requires review. | Optional separate reports from instrumented product processes |

The fork unit workflow runs the first three rows. Additional readers can inspect the upstream unit workflow and the two QA phases per environment in e2e-dispatch. Other jobs contribute timing and failure context only. Logs can omit entire packages or tests. Verify selection against the expected plan before retiring any suite.

For a new implementation in another language, retain the old suite as a control. Record the same scenario identifier, inputs, setup, expected observations, timeouts, cleanup and deliberately injected regressions. Run both against the same fixture state and verify both detect those regressions. Matching names and hit counts alone cannot establish that a Go replacement checks the same behavior as a Spock feature.

## Reading the numbers

- Negative time deltas mean the candidate finished faster. Workflow elapsed time, job wall time, test command and time to test feedback answer different questions. Setup, compilation and dependency downloads can dominate. Parallel job times and nested test durations overlap. Per-ID ranks sum only successful, timed observations with equal multiplicity. Cached Go timings are withheld. Repeat controls before attributing a speedup.
- A Go hit means a positive counter for a file range and its statement weight. Compare lost and gained hits on shared coordinates. Review additions and removals from the measured scope separately. The total percentage comes from the uploaded `go tool cover -func` summary. A block can contain multiple statements. The snapshots keep hits and artifact hashes, not execution counters or raw archives.
- Coordinates require matching source fingerprints and coverage modes. A missing profile, expired artifact, rerun or mismatched digest cannot establish Go coverage parity. Other runners without instrumentation show unavailable coverage. No combined percentage is computed. A clean check is limited to the evidence present. Gains alone do not fail the check.
- Preserve reports with the same care as CI logs. They include test IDs and file paths. Treat local input files as trusted. Each GitHub run must fit a single page of 100 jobs and, for Go, 100 artifacts.

## Local JUnit input

Either argument can be a JSON manifest. Put the referenced reports beside it or below it. Supply the actual tested revision, use stable names per suite and include every shard once. The revision is a user assertion and must match across local reports for coverage comparisons. Omit optional timing and coverage fields when unavailable.

```json
{
  "label": "Python control",
  "revision": "abc123",
  "result": "success",
  "seconds": 11,
  "suites": [
    {
      "name": "wrapper",
      "runner": "pytest",
      "layer": "unit",
      "result": "success",
      "seconds": 8,
      "junit": ["cases.xml"],
      "coverage": {"format": "cobertura", "file": "coverage.xml"}
    }
  ]
}
```

JUnit uses suite, class and case names, including parameters. Keep separate manifests or suite names for different environments and phases. For Gradle use runner `spock` and layer `cluster` with the relevant test XML files. For a Go profile use `{"format":"go","file":"coverage.out"}` and runner `go`. Cobertura compares file and line hits. Local JUnit and console IDs can have different shapes, so use the same exporter on each side.
