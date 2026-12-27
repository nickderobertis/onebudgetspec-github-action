# onebudgetspec-github-action

A GitHub Action, and the same report operation as a direct tool. One job settles every budget, from what
this run's test jobs saved or by running its existing command, judges each against the base branch's history
by onebudgetspec's shared definition of a change, and keeps one standing report on the pull request. Only an
ordinary budget failure fails it. Version control and GitHub are reached only through
[onevcs](https://crates.io/crates/onevcs).

## What a repository has to provide

- A budgets file, `budgets.yaml`, wherever its budgets belong.
- One job that saves the standard artifact on pull requests and on pushes to the base branch: this action,
  after the jobs it collects from. Either it runs the budgets' commands itself,
  [examples/budget-report.yml](examples/budget-report.yml), or, where other jobs already run and enforce
  them, it collects what they saved, [examples/collect-budget-results.yml](examples/collect-budget-results.yml).

A collect-only job runs no budget command and fails on no budget, so it should not be a required check. Each
measuring job saves its reports with `onebudgetspec check --save-results` and uploads them, with `if: always()`,
as `budget-check-results-<job>`. Where the pull request workflow does not run on the base branch, or lets one
base push cancel or replace another's run, the collect-only job goes alone into a second workflow that runs only
on pushes to the base: it needs no other job there, because a base push takes the merged pull request's figures,
whichever workflow saved them.

A budget several systems measure takes its history from one system, always the same one: Linux x86_64 wherever
Linux measures it, otherwise the one system that does. Only that system's report is uploaded under that name;
another system's figure never stands in for a missing one, and each system still checks its own limit. A result's
host conditions stay in `budget-run.json` as they were saved, so one that names its system still does.

## The action

Add one job to an existing workflow, after its other jobs; [examples/budget-report.yml](examples/budget-report.yml)
is the whole shape.

```yaml
budgets:
  needs: [build, test]
  if: always()
  runs-on: ubuntu-latest
  permissions: { contents: read, actions: read, pull-requests: write }
  concurrency:
    group: budget-report-${{ github.event.pull_request.number || github.sha }}
    cancel-in-progress: false
  steps:
    - uses: actions/checkout@v5
      with: { fetch-depth: 0 }
    - uses: nickderobertis/onebudgetspec-github-action@v1
      with:
        token: ${{ github.token }}
```

Reference `nickderobertis/onebudgetspec-github-action@v1`. That tag moves to each 1.x release once the release can be
installed, so a repository takes up fixes and features with no edit, and never a release of another major. A
tag such as `v1.0.0` names one release and stays on it.

Run it on `pull_request` with no path filter, including drafts, and on `push` to the base branch. It builds
and tests nothing. The `concurrency` group serializes comment writers, because the host has no atomic
comment create, and gives each base commit a group of its own, so one base push never cancels or replaces
another's run. The full history lets onevcs prove each saved commit's ancestry from the checkout.

| Input | Default | Meaning |
| --- | --- | --- |
| `token` | required | Reads run artifacts and posts the comment. |
| `budget-files` | `**/budgets.yaml` | Globs, separated by commas or newlines. Directories named `fixture`, `fixtures`, `__fixtures__`, `testdata` or `conformance` are never production budgets. A glob never matches a file inside another repository's checkout, such as a git submodule; to read one, name it by its exact path. |
| `labels` | `ci-report` | Declare a budget measurable in this job. A runnable budget without one still runs; a labelled one that cannot run gets a diagnostic. The job's telemetry carries these labels. |
| `artifact-name` | `budget-results` | The artifact holding each run's results. A base push's also holds `history-update.json`, the runs it filled in for missing base commits. |
| `history-artifact-name` | `budget-history` | The artifact releases before 1.0 saved their [checkpoints](#base-history) in. It is read and never written: a base push saves its history in `budget-history-rolling`, a name neither artifact input may take. |
| `collect-only` | `false` | `true` runs no budget command and fails on no budget: each row is what this run's other jobs saved and uploaded under `saved-results-artifacts`, or on a base push the merged pull request's figures. A budget nobody measured is named, with its reason, and no result is saved for it. |
| `enforcement-exclude-labels` | empty | Budgets carrying one of these are report-only: they run once and keep their verdict and flags, and never fail the job. One whose measurement fails has no verdict: its row is unavailable, with the failure's message as the reason. |
| `saved-results-artifacts` | empty | An artifact name pattern in this run, such as `budget-check-results-*`. On a pull request every match is downloaded and its `*.json` files, each a `CheckReport` from `onebudgetspec check --save-results`, settle the rows they hold. Empty leaves today's behaviour. |
| `omit-labels` | empty | Budgets carrying one of these are neither run nor shown, and one line counts them. Separated like `enforcement-exclude-labels`. `budget-run.json`'s catalog keeps them. |

### What runs

On a pull request each budget settles in this order, and no value is ever carried forward:

1. A budget carrying an `omit-labels` label runs no command and has no row. The report carries one line, for example
   `14 budgets are left out because a pull request cannot measure them (label not-measured-on-pr).` A saved result for
   it is ignored.
2. A command reading this tool's own telemetry (`onebudgetspec-github-action telemetry ... --input PATH`) runs last, as
   below, whatever a test job saved under its id.
3. A budget with a saved result, matched by id, takes that ordinary result with its verdict unchanged, and its command
   does not run. If several files report one id, the latest `ended_at` wins. A saved id the catalog does not hold is one
   diagnostic and is otherwise ignored, and so is a result that contradicts its catalog entry.
4. A budget whose command can run here runs exactly once through ordinary `onebudgetspec check --id`, with its original
   command, labels and threshold. Only its own argv can show it cannot: its program is missing, or a relative path it
   reads is absent, as when a failed predecessor never saved that telemetry. A missing label is never a reason.
5. Anything else is unavailable and keeps its base mean and SD. With `saved-results-artifacts` set the reason is exactly
   `no saved result was found on this run`, whether or not any artifact arrived: the job cannot tell a budget this change
   did not reach from a result that was lost, and a job that died is already a red check. With the input empty, the
   catalog's reason stands. The absence alone never fails the job.

A saved result whose `ended_at` is older than the committer date of the pull request's head commit, read from the checkout through onevcs,
was replayed by a build cache. It keeps its number and its row notes `replayed from cache, measured <date>`. `ended_at`
is the signal because a restored file's modification time is the restore time, and the head commit is the measure
because the checked-out merge commit is always newer.

An argv cannot show everything a command needs: `bash scripts/figures.sh` may need a tool only a release job has. Such a
command runs and fails. If its budget is report-only, its row is unavailable with the failure's message as the reason;
if it is enforced, the row is the ordinary `error` and fails the job.

A base push settles the same way, except that it reads no saved results. Each row it would leave unavailable, and each
row whose command would run, takes the merged pull request's figure, so a pull request's value and its baseline are one
measurement, whichever workflow saved it. onevcs answers, in this order: `merged_change`, the pull request whose merge
made this commit; `commit_runs` at that pull request's last head, its `pull_request` runs alone; and `named_artifacts` for
`<artifact-name>`, at most 3 pages. The newest unexpired artifact one of those runs uploaded is read, `budget-run.json`
alone. With one page of artifacts that is 4 GitHub API requests: 3 when no such artifact is found, 1 when the commit merged
no pull request, and the diagnostic names the step that found nothing. A run that was not a `pull_request` run, one of
another pull request, and one at an earlier head of the merged one are never read. Each figure keeps its number, verdict,
samples, measured time and link, and is saved without its `detail`, which the merged run's own artifact keeps. The own
telemetry budget stays this job's.

With `collect-only`, no budget command runs, own telemetry readers included, and no budget fails the job. A pull request's
rows are what this run's other jobs saved and uploaded, whatever each check's verdict and whatever its job's, whether
its check ran or a build cache restored its report; a base push's are the merged pull request's figures. A budget nobody
measured is listed as not measured, with its reason, and has no result. When none was measured, the comment and the job
log say so and name the budgets, and a base push saves no result.

The measured interval (`report-command-seconds`) runs from cold install through the checks, the merged-run and history
reads and the main result upload, so it ends before the comment post. Only then is the telemetry written to `PATH`, the
command run, the one comment posted with its figure and verdict, and the completed results saved. If that command cannot
judge, the comment still posts, with the row unavailable and its true reason. A budget reading
`report-github-api-requests-per-run` this way sees the count before the post; the saved `report-job.json` then adds the
post's requests. The main results go to the immutable artifact `<artifact-name>-main`, and the completed ones to
`<artifact-name>`, the name the base history reads. Nothing is overwritten, so a failed final upload leaves the main
results whole and only loses that commit from the history: a run whose results did not upload saves no rolling entry. A repository with no such command uploads once, to
`<artifact-name>`, and still posts once.

### What fails the job

An enforced budget over its threshold, an enforced budget's measurement error, or an invalid budgets file: the ordinary
exits 1, 3 and 2.
A missing baseline, a failed comment, an install failure, a refused credential and a failed upload each give a reason
in the report and change nothing. A budget command refused by a GitHub rate limit or credential is an unavailable row,
not an error.

A brief package index outage is ridden out: the install of the core tool repeats a request that met HTTP 408, 429 or
5xx, a timeout, a dropped or refused connection, a failed name lookup or an answer cut short, at most twice more and
waiting at most 30 seconds in all. Any other HTTP error, a `Retry-After` longer than that wait, a version the index
does not list, and a wheel with no digest, with the wrong one or that cannot be unpacked still end the install at once.

### Forks and privileged events

A fork's `pull_request` run is read-only: no comment, and no GitHub credential reaches a budget command. The report goes
to the job summary and artifact. `pull_request_target` and `workflow_run` hold a privileged token, so no budget command
runs at all, whatever the workflow says.

### The comment

The comment is the core's report layout, posted as the core renders it. A summary line comes first, then
**Needs attention**, open, with `Budget | Now · vs base | Reason` for every enforced overrun or error, report-only
overrun and flagged row; its Reason reads, for example, `Outside expected range` or `Over limit (report-only)`. It
says `Nothing failed or was flagged.` when nothing does. **Within budget** follows collapsed, as
`Budget | Now · vs base`, then a collapsed **Details** section: the repository, head and run, each row not measured
on this run, why a figure is missing, and every diagnostic, the omitted-budgets line and the history lines among
them. A history read that loses entries or refuses runs gives one line per distinct reason, such as
`10 history entries lost: <reason>` or `2 history runs refused: <reason>`, with no run id or commit. The flags of the
pull request's earlier heads follow, folded, then the hidden history that carries them to the next head.

A row is flagged by onebudgetspec's shared definition of a change, the one `onebudgetspec history change` and every
history screen use: an adverse result outside its budget's expected range, judged against the whole base history.
Each flagged row states that range and how many commits it came from, such as
`expected 6.59 to 7.41 requests, from 6 commits`. A limit the pull request loosened enough to accept its own result
leaves that row unflagged and shows the old and the new limit; a result still over the new limit stays flagged. The
mean and deviation of at most the last 20 commits stay, labelled with the commits they cover, such as
`vs last 6 commits`, and are never a flag's reason. A row with a value shows when it was measured and its link where
it has one.

What counts as a change is resolved by onebudgetspec's own configuration layers, from the checkout's project file and
the step's environment; the action adds no setting of its own. `budget-run.json` and `budget-history.json` carry the
values the project file states, so every other surface judges the repository the same way. The job log names the values in force and the layer of each, and the comment gains one line doing so
only when one is not the default.

### The job log

The last step, `Conclude with the ordinary budget verdict`, opens its log with the core's plain-text report: whether the
check failed or passed, each enforced budget failing it with its value against its limit, how many are within their limits,
then, under a heading saying none of them fails the check, report-only failures, flags with the expected range each
was judged against, budgets not measured and baseline notes, and last the run and its diagnostics. The settings it was
judged by follow. A base push's diagnostics say whether it saved a checkpoint and, if not, how many more base commits until
one is due or why its history read gave none; what a checkpoint left out for size comes last. For example:

```text
Budget check failed: 1 of 3 enforced budgets fails it.
  over-limit: 70 count, max 40 count, 30 count over

2 enforced and 2 report-only budgets within their limits.

Report-only and informational; none of these fails the check:
  Outside the expected range (4):
    drift-a: 20 count; expected 9.42 to 10.6 count, from 6 commits · +10 count (+100%), 100.0σ; vs last 6 commits: mean 10 count, SD 0 count, +100%
    ...
Judged as a change by: analysis.min_noise_ratio = 3 (default); ...
```

Each enforced budget failing the check also gets one error annotation, such as
`over-limit: 70 count, max 40 count, 30 count over`, shown on the pull request's checks page. A report-only, flagged or
within-budget one gets none. When no verdict exists, the step says why instead: the tools did not install, the report
stopped, as when a budgets file is invalid, or the enforced budgets' check could not run at all, which also gets one
error annotation naming that cause and its exit, and keeps the job's nonzero exit. What the core's `check` prints while measuring, its progress lines and the
output tails of failing budgets, is folded into collapsed groups titled with what they measure, such as
`Measuring enforced budgets (2): over-limit, steady-enforced`, in `Check and compare` and, for this job's own telemetry,
in the step that posts the report. The text is kept in the runner's temporary directory beside the action's own state,
outside the uploaded results, so no artifact changes.

### What each run saves

The artifact holds `budget-run.json`, `comparison-input.json`, `comparison-report.json`, `report.md` and `report-job.json`,
whose request and timing breakdown covers the job. A base push adds `history-update.json`: the runs it filled in for
base commits that saved none, usually an empty list. It also saves a second artifact, `budget-history-rolling`: its
`budget-run.json`, a `history-update.json` holding every base commit since the newest checkpoint, and, when a checkpoint
is due, `budget-history.json`. A pull request never saves that artifact. A result's samples, measured time and link pass through to `budget-run.json` and `budget-history.json` unchanged. No run
saves `rolling-history.json` any more; one an earlier release saved is still read. Artifacts expire under the repository's
retention setting, and an expired baseline reads as unavailable with that reason.

### Base history

The base history is up to 200 base commits, each with its subject, author, time and page, and every budget's limits. Each
base push rolls it forward in one entry of the `budget-history-rolling` artifact. That entry holds every base commit since
the newest checkpoint, with what its push saved, or nothing where its job saved nothing. A checkpoint is the whole history in onebudgetspec's
compact form, `budget-history.json`, inside the entry of the push that saved it. `onebudgetspec-plugin-onevcs history`
reads the newest entry and its checkpoint, so a baseline is the same however long ago the checkpoint was saved. A reader
needs that plugin at 0.5.0 or later.

A base push downloads the previous push's entry and appends its own run. It also lists the rolling and results artifacts
back to the newest entries the previous push recorded, and takes in whatever that push did not have: the results of a push that
ended later, or whose rolling upload failed. Where the previous entry is missing or unreadable, the push builds its
own from the newest checkpoint and the saved results instead.

For that it lists the saved results, those of earlier releases included, to the first one or up to 5,000 artifacts, which
is 50 pages. The next push continues from the entry it saved, so a long listing is read once. Where the listing fails, or
stops before the newest checkpoint, the push saves its results alone and the next one reads it again.

A base push saves a checkpoint when `checkpoints.every` base commits follow the newest one, or the branch's start; when it
re-runs the push that saved the newest one, which its figures then replace; and when no rolling entry is left to continue
from but there is earlier history, as on the first push after upgrading from a release before 1.0. Its own commit counts, and so does one whose
run was cancelled or saved nothing. A push that measured nothing, or whose ordinary check could not run, saves none, and the
next push does. After a force push, the next checkpoint holds only commits still on the branch.

An ordinary base push downloads no checkpoint, so its own report compares its figures with the base commits since the
newest one, and says so in one line: `compared with the 6 base commit(s) since the newest checkpoint; a pull request compares
with the whole history`. A push that saves a checkpoint downloads the one before it, and compares with the whole history.
A pull request always does.

| Setting | Default | Meaning |
| --- | --- | --- |
| `checkpoints.every` | `20` | Base commits from one checkpoint to the next. `1` saves one on every base push. |
| `checkpoints.fold_limit` | `40` | The most base pushes after the newest checkpoint a pull request reads. Never below `every`. |

Set either in the checkout's `onebudgetspec.yaml`, or in the environment of the workflow, job or step, which wins:

```yaml
# onebudgetspec.yaml
checkpoints:
  every: 5
  fold_limit: 15
```

```yaml
# the workflow
env:
  ONEBUDGETSPEC_CHECKPOINTS__EVERY: "5"
  ONEBUDGETSPEC_CHECKPOINTS__FOLD_LIMIT: "15"
```

A baseline is whole or absent. With the saved results of more than `fold_limit` base pushes after the newest checkpoint, a pull
request has no baseline, and its comment and job log say how many base commits follow it and that the next base push writes one. A base push reads
past the limit. When a listing is incomplete or a download fails, a pull request says its baseline is unavailable. A base
push that cannot make up for what it could not read saves its results alone and says why, and the next push takes them in. Where a checkpoint would pass the
64 MB a reader reads, onebudgetspec leaves the oldest detail out, and the job log prints the sentence for each kind it left
out and how many.

Two base pushes that overlap, or a run the next push cancelled, leave a commit out, and a repository's first checkpoint
starts from at most the 20 commits an earlier release's `rolling-history.json` held. So while base commits are missing or
fewer than 200 are held, a base push spends at most 10 extra GitHub API requests filling in: first the newest missing
commits, each from the base's own saved result or else its merged pull request's figures, found and proved as above; then,
where it read the whole history, older saved rolling files, as far back as they reach. With nothing missing it sends no
extra request. A commit whose result never existed or has expired stays a gap and fails nothing, and a fork's result
never fills one. Below five samples a row has no baseline mean, and its comment row reads `baseline <n>/5`.

### Requests

`report-github-api-requests-per-run` counts GitHub API requests, REST and GraphQL with retries and pages. Every `gh` command
of a job, any verb and budget commands included, passes through a proxy that reads `gh`'s own one-line record of each HTTP
exchange, and the plugin's own `QueryCost` is shown beside it. onevcs's own reads, the merged-run and history reads, go
through it too, and count in the breakdown's `archive` term. That is all a live job can see, so its saved figure covers
requests made through `gh`, and its telemetry says other clients are not seen. If `gh api` gives no such record, whether it
succeeded or failed, the figure is unavailable with that reason, never estimated. A successful verb other than `api` that
gives none, such as `gh repo view`, cannot be told apart from a local command such as `gh auth token`, so it counts as zero,
and the telemetry says that too. The budget's verdict comes from `report-job:test`, measured at the external
boundary, which includes every client.
It is not every HTTP operation. Artifact-service, blob, object-storage, release and index transfers are a different
allowance. A job cannot see them, since `upload-artifact` is another process, so its saved telemetry leaves them out and
its `persistence` field says which uploads were still pending. `report-job:test` runs the real `upload-artifact` code
against the doubled services and records them beside the figure, reconciled against that boundary's complete traffic.
A rate-limited call is retried once, only when `Retry-After` is at most 60 seconds, and at
most twice in a job. Budget commands run one at a time.

Supported runners: Linux x86_64 and aarch64, and macOS on Apple Silicon. Any other runner gets a diagnostic and no failure.

## The direct tool

```sh
cargo install onebudgetspec-github-action --locked
onebudgetspec-github-action --help
```

The same report needs no Actions variable. Everything arrives as a flag; the input names are the action's:

```sh
onebudgetspec-github-action report --repo OWNER/NAME --base-ref main --mode base \
  --saved-history budget-history.json --out report --history-out history
```

It needs `onebudgetspec` (`pip install onebudgetspec-cli`) on `PATH`, and to read history or post also
`onebudgetspec-plugin-onevcs` and `gh`, authenticated by `GH_TOKEN`, which onevcs drives. Run it in a checkout.
`--history-out DIR`, outside `--out`, receives a base push's history: its rolling entry's files, or with
`--saved-history`, which reads no host, a `budget-history.json` alone. Without it neither is written.

`--job-log DIR`, on `report` and `finish`, is what the action passes for its job log: a directory outside `--out`
that receives the verdict the conclude step prints, as described under [The job log](#the-job-log), and folds the
core's measuring output into collapsed groups.

Reproduce any job offline from its saved input, with nothing executed:

```sh
onebudgetspec-github-action reproduce --input comparison-input.json
```

`telemetry --metric NAME --input PATH` reports one metric of a saved telemetry file as a budget's measurement, and
refuses a file without the `ci-report` label (`--label` names another).

Exit codes: 0 success; 1 an enforced budget is over, or output failed; 2 invalid arguments or budgets file; 3 an enforced
measurement errored.

## Development

Develop with Rust (rustup), Node, bun, uv and just: `just bootstrap`, then `just check`.
Use `just --list` for scoped targets; CI runs the strict gate and installation on
Linux/macOS, with the install journey also on Windows. Dependencies upgrade through
`just upgrade`. Coverage has a 95% line floor.

Action journeys run `action.yml`'s own steps with the real driver, plugin, core, onevcs and `gh`; only the GitHub service, the
release host and the package index are doubled (`just test-e2e`). The first run builds the published plugin into
`target/action-tools` and fetches the core wheel. `report-job:test` records the job's request figure, which
`action-report-github-api-requests-per-run` in [.github/reporting/budgets.yaml](.github/reporting/budgets.yaml) reads back.

## Credentials and releases

The checked-in gh-secrets.json contains mappings only. The user can run
`gh-secrets sync` from this clone after reviewing them. Bitwarden access requires an unlocked
vault/session. GitHub synchronization needs repository administration/secrets-write
permission (classic PAT repo scope, or fine-grained repository secrets write).
RELEASE_PLZ_TOKEN needs contents and pull-requests write (classic repo and workflow
scopes where workflow changes require it); CARGO_REGISTRY_TOKEN needs crates.io
publish rights for this crate. The required llmlint check awaits CLAUDE_CODE_OAUTH_TOKEN
provider authentication; OPENAI_API_KEY is mapped for the user's OpenAI provider path.
Actions' GITHUB_TOKEN is built in, not synchronized. No npm/PyPI credentials are needed.

Release-plz derives semantic versions and changelogs from Conventional Commits and arms auto-merge on its
release pull request, which lands once its checks pass. It tags and cuts the GitHub Release and touches no registry.
That release fires `.github/workflows/release.yml`, which, for that immutable version, in order: builds each runner's
archive, uploads `action.yml`, the archives and `SHA256SUMS` to the release, verifies them through the real release
probe, moves the `v1` tag to it when its major is 1, and only then publishes the crate. A missing or mismatched payload
leaves `v1` where it was and stops the crate. A pre-release, or a release older than the one `v1` is on, never moves it.
A publish that failed partway runs again by starting that workflow by hand with the release's tag, for example
`gh workflow run release.yml --ref main -f tag=v1.2.3`: everything published comes from the tag; the runner labels and
the script that moves `v1` come from `main`.
`release-targets.toml` declares both targets; consumers wait on the crate, which therefore means the whole payload
of that version is usable, and `v1` is on it if it moves.
