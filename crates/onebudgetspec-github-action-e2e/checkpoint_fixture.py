"""One fixture repository's base history, run the same way against any release of the action.

`Branch` makes the repository: 13 base commits with pull requests between them, every commit
hashing alike wherever it is made, so runs in different repositories are of the same commits. The
base job of `CANCELLED`, the merge of the pull request `merged`, is cancelled and leaves nothing;
the next base push fills it from that pull request's figures.

`play` runs its jobs in order. `fixtures/v0.5.0` holds what the released v0.5.0 action gave for it,
frozen: it is what this release is held to, so never capture it from this checkout. It was made once,
from a checkout of the tag whose `target/action-tools/plugin-0.3.0/bin` holds the release archive's
plugin, with

    SCAFFOLD_BINARY=<the release archive's driver> \\
      uv run --no-project --with pyyaml python checkpoint_fixture.py <checkout> fixtures/v0.5.0

`Line` is a longer base branch of pushes alone, and `fixtures/v0.6.0` what the released v0.6.0 action's
pushes over it left a reader, frozen alike: made once, the same way, from a checkout of that tag with
`line` as a third argument.
"""
import copy
import datetime
import json
from pathlib import Path
import re
import shutil
import sys

COMMITS = 13
CANCELLED = 5
FIRST_RUN = 1001
RESULTS, HISTORY, ROLLING = 'budget-results', 'budget-history', 'budget-history-rolling'
PACK, UPDATE, RUN = 'budget-history.json', 'history-update.json', 'budget-run.json'
INPUTS = {'token': 'real-token', 'enforcement-exclude-labels': 'provisional'}
# Each budget's figure at base commits 1 to 13. `bundle` steps up at the 7th and stays there.
FIGURES = {
    'steady': [10, 10.1, 9.9, 10, 10.2, 9.8, 10, 10.1, 9.9, 10, 10.1, 10, 9.9],
    'bundle': [500, 501, 499, 500, 502, 500, 640, 641, 639, 640, 642, 640, 641],
    'coverage': [90, 90.5, 90, 89.5, 91, 90, 90.5, 90, 90, 89.5, 90, 90.5, 90],
    'limited': [20, 21, 20, 21, 22, 20, 21, 20, 21, 20, 21, 20, 21],
    'shadow': [50, 50, 51, 50, 50, 51, 50, 50, 50, 51, 50, 50, 50],
}
# Each pull request: the base commit it is on, and its figures where they are not that commit's.
PULLS = {
    'on-the-first': (1, {}),
    'on-the-third': (3, {'steady': 10.1}),
    # Merged as `CANCELLED`, whose figures are therefore its own.
    'merged': (CANCELLED - 1, {budget: figures[CANCELLED - 1] for budget, figures in FIGURES.items()}),
    'on-the-gap': (CANCELLED, {'coverage': 90}),
    'on-the-filled': (CANCELLED + 1, {'bundle': 505}),
    'regresses': (8, {'steady': 13, 'limited': 50, 'coverage': 70}),
    'before-the-tenth': (10, {'bundle': 700}),
    'on-the-eleventh': (11, {'steady': 12}),
    'on-the-last': (COMMITS, {'steady': 9, 'bundle': 500}),
}
STEPS = [step for commit in range(1, COMMITS + 1)
         for step in (commit, *(name for name, (base, _) in PULLS.items() if base == commit))]
RUN_IDS = {step: FIRST_RUN + index for index, step in enumerate(STEPS)}
# The re-run of base commit 11's job, the one v0.5.0's re-run was captured at. `EVERY` spaces checkpoints so
# that one is saved there.
RERUN = 11
EVERY = {'ONEBUDGETSPEC_CHECKPOINTS__EVERY': str(RERUN)}
RERUN_FIGURE = {'FIGURE_steady': '11'}
# The last base commit of the history v0.5.0 saved that this release continues from.
CONTINUED = 12
# `Line`'s base commits, the one whose job saved nothing, and those its history is read at.
LINE = 22
SILENT = 7
READ_AT = (11, 19, 20, LINE)


def catalog(harness):
    """Every budget reading the checkout's figure, or the one its environment names for a re-run."""
    def reported(budget):
        return ['bash', '-c', f'echo "{{\\"value\\": ${{FIGURE_{budget}:-$(cat values/{budget})}}}}" > "$ONEBUDGETSPEC_RESULT"']
    options = {'bundle': {'unit': 'bytes', 'threshold': 1000}, 'coverage': {'unit': 'percent', 'direction': 'min', 'threshold': 80},
               'limited': {'threshold': 40}, 'shadow': {'threshold': 40, 'labels': ['provisional']}}
    return harness.budgets_yaml([
        *((budget, reported(budget), options.get(budget, {})) for budget in FIGURES),
        ('needs-a-tool', ['no-such-tool-on-this-runner'], {}),
    ])


class Branch:
    """The fixture repository: `commits`, the base's oldest first, and `heads`, each pull request's.
    `files` are written into its first commit, and `pull_files` into a named pull request's."""

    def __init__(self, harness, files=None, pull_files=None):
        self.harness, self.repository = harness, harness.Repository()
        self.commits, self.heads, self.made = [], {}, 0
        self.repository.write('budgets.yaml', catalog(harness))
        for name, content in (files or {}).items():
            self.repository.write(name, content)
        for number in range(1, COMMITS + 1):
            figures = {budget: values[number - 1] for budget, values in FIGURES.items()}
            self.commits.append(self.commit(f'base {number}', figures))
            for name, (base, changed) in PULLS.items():
                if base == number:
                    self.repository.git('checkout', '--quiet', '-B', 'feature')
                    for path, content in (pull_files or {}).get(name, {}).items():
                        self.repository.write(path, content)
                    self.heads[name] = self.commit(name, {**figures, **changed})
                    self.repository.git('checkout', '--quiet', 'main')

    def commit(self, message, figures):
        """One commit whose hash its content alone decides."""
        for budget, figure in figures.items():
            self.repository.write(f'values/{budget}', f'{figure}\n')
        self.repository.write('message', message)
        self.made += 1
        at = (datetime.datetime(2026, 10, 1) + datetime.timedelta(minutes=self.made)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.repository.git('add', '-A')
        self.repository.git('commit', '--quiet', '-m', message, environment={'GIT_AUTHOR_DATE': at, 'GIT_COMMITTER_DATE': at})
        return self.repository.git('rev-parse', 'HEAD')

    def extend(self, pushed):
        """`pushed` more base commits after the last, as pushes past the fixture's own make them."""
        self.commits = [*self.commits, *(self.commit(f'base {number}', Line.figures(number))
                                         for number in range(len(self.commits) + 1, len(self.commits) + 1 + pushed))]

    def clone(self):
        """This repository again, for jobs that run beside another's."""
        other = self.harness.Repository()
        shutil.rmtree(other.path / '.git')
        shutil.copytree(self.repository.path, other.path, dirs_exist_ok=True)
        clone = copy.copy(self)
        clone.repository = other
        return clone


class Line(Branch):
    """`LINE` base commits with no pull request among them, each hashing alike wherever it is made."""

    def __init__(self, harness):
        self.harness, self.repository = harness, harness.Repository()
        self.commits, self.heads, self.made = [], {}, 0
        self.repository.write('budgets.yaml', catalog(harness))
        for number in range(1, LINE + 1):
            self.commits.append(self.commit(f'base {number}', self.figures(number)))

    @staticmethod
    def figures(number):
        return {budget: values[(number - 1) % len(values)] for budget, values in FIGURES.items()}

    def replace_after(self, number, pushed):
        """A force push: `pushed` other commits in place of every one after base commit `number`."""
        self.repository.git('checkout', '--quiet', '-B', 'main', self.commits[number - 1])
        self.commits = self.commits[:number] + [self.commit(f'replaced {number + index}', self.figures(number + index))
                                                for index in range(1, pushed + 1)]

    def make_shallow(self, number, depth):
        """The repository as a checkout of base commit `number` fetches it with `fetch-depth: depth`."""
        path = self.repository.path
        self.repository.git('checkout', '--quiet', '-B', 'main', self.commits[number - 1])
        self.repository.git('clone', '--quiet', '--bare', '--depth', str(depth), '--branch', 'main', f'file://{path}',
                            str(path / 'shallow.git'))
        shutil.rmtree(path / '.git')
        (path / 'shallow.git').rename(path / '.git')
        self.repository.git('config', 'core.bare', 'false')
        self.repository.git('reset', '--quiet', '--hard')

    def push(self, host, number, environment=None, run_id=None):
        """The job of base commit `number`, or for `SILENT` only the run that left nothing."""
        sha, run_id = self.commits[number - 1], run_id or FIRST_RUN + number
        host.repository = self.repository
        if number == SILENT:
            host.add_run(run_id, sha, minute=number)
            return None
        self.repository.git('checkout', '--quiet', '-B', 'main', sha)
        job = self.harness.Job(host, self.repository, 'push', sha, run_id=run_id, inputs=INPUTS, environment=environment)
        try:
            return Step(job.run())
        finally:
            job.close()


class Step:
    """What one job left: its exit, logs, files, and the artifacts its run uploaded."""

    def __init__(self, job):
        self.exit_code, self.stdout, self.logs, self.uploaded = job.exit_code, job.stdout, job.logs, job.uploaded
        self.markdown = job.markdown()
        self.artifacts = {item['name']: job.host.artifact_files(job.run_id, item['name'])
                          for item in job.host.artifacts.get(str(job.run_id), [])}
        self.report = job.saved('comparison-report.json')
        self.input = job.saved('comparison-input.json')

    @property
    def pack(self):
        """The compact history it saved, or None; earlier releases saved it in an artifact of its own."""
        files = self.artifacts.get(ROLLING) or self.artifacts.get(HISTORY) or {}
        return json.loads(files[PACK]) if PACK in files else None

    @property
    def rolling(self):
        """The update its rolling entry holds."""
        return json.loads(self.artifacts[ROLLING][UPDATE])

    @property
    def update(self):
        """The runs it says it filled in."""
        return json.loads(self.artifacts[RESULTS][UPDATE])

    def log(self):
        """What the job's last step printed, where a reader looks."""
        return self.logs['Conclude with the ordinary budget verdict']


def run_step(harness, host, branch, step, environment=None, attempt=1):
    """One job of the fixture: base commit `step`'s push, or the pull request `step` names."""
    repository = branch.repository
    host.repository = repository
    # A commit `extend` made has a run id after every one of the fixture's.
    run_id = RUN_IDS.get(step) or FIRST_RUN + len(STEPS) + step
    options = {'run_id': run_id, 'attempt': attempt, 'inputs': INPUTS, 'environment': environment}
    if step == CANCELLED:
        sha = branch.commits[step - 1]
        host.add_run(RUN_IDS[step], sha, minute=RUN_IDS[step])
        host.runs[-1]['conclusion'] = 'cancelled'
        host.merge_pull_request(sha, branch.heads['merged'], number=pull_number('merged'))
        return None
    base = step if isinstance(step, int) else PULLS[step][0]
    repository.git('checkout', '--quiet', '-B', 'main', branch.commits[base - 1])
    if isinstance(step, int):
        job = harness.Job(host, repository, 'push', branch.commits[step - 1], **options)
    else:
        head = branch.heads[step]
        repository.git('checkout', '--quiet', '-B', 'feature', head)
        host.head = head
        host.comments.clear()
        event = harness.event_pull_request(pull_number(step), head, branch.commits[base - 1])
        job = harness.Job(host, repository, 'pull_request', head, event=event, base_ref='main', **options)
    try:
        return Step(job.run())
    finally:
        job.close()


def pull_number(name):
    return 1 + list(PULLS).index(name)


def play(harness, host, branch, environment=None, after=lambda step, left: None):
    """Every job of the fixture in order, each as `Step`, `after` called as each ends."""
    left = {}
    for step in STEPS:
        left[step] = run_step(harness, host, branch, step, environment)
        after(step, left[step])
    return left


def timeless(value):
    """`value` with every moment a job ran at, and the load of the host it ran on, left out: all that
    two runs of one fixture differ by. The commits' own times are the fixture's, and stay."""
    if isinstance(value, dict) and isinstance(value.get('results'), list):
        # A compact run's results are lists: the budget, its figure, and when it started and ended
        # as distances from the run's end, then any extras.
        results = [[*result[:2], *result[4:]] if isinstance(result, list) else result for result in value['results']]
        value = {**value, 'results': results}
    if isinstance(value, dict):
        return {key: item if key == 'committed_at' else timeless(item) for key, item in value.items() if key != 'host'}
    if isinstance(value, list):
        return [timeless(item) for item in value]
    if isinstance(value, str):
        return re.sub(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z', 'WHEN', value)
    return value


def judged(step):
    """What a pull request's report says of its budgets: its exit, every row, the verdict and figure of
    each result, the base runs it was compared with, and what each was judged against."""
    return timeless({
        'exit_code': step.exit_code,
        'rows': step.report['rows'],
        'verdicts': {result['id']: [result['verdict'], result['actual']]
                     for result in step.report['current']['results']['results']},
        'baseline': [{'head_sha': run['head_sha'], 'run_id': run['run_id'],
                      'figures': {result['id']: result['actual'] for result in run['results']['results']}}
                     for run in step.input['baseline']],
        'judged': step.report['analysis']['budgets'],
    })


def capture(checkout, destination):
    """Record a release's run of the fixture under `destination`."""
    sys.path.insert(0, str(Path(checkout) / 'tests/action-harness'))
    import harness
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    host, branch = harness.Host(), Branch(harness)
    reruns = {}

    def after(step, left):
        if step == RERUN:
            # Beside the fixture's own jobs: what the re-run saved is recorded, then taken back.
            before = copy.deepcopy((host.runs, host.artifacts))
            reruns['pack'] = run_step(harness, host, branch, step, RERUN_FIGURE, attempt=2).pack
            host.runs, host.artifacts = before
    try:
        left = play(harness, host, branch, after=after)
    finally:
        host.close()
    reference = {
        'commits': branch.commits, 'heads': branch.heads,
        'pulls': {name: judged(left[name]) for name in PULLS},
        # As text: the re-run is held to these bytes, not to an equal document.
        'rerun_pack': json.dumps(timeless(reruns['pack'])),
    }
    (destination / 'checkpoint-reference.json').write_text(json.dumps(reference, indent=1, sort_keys=True) + '\n')
    saved = {**left[CONTINUED].artifacts[HISTORY], **left[CONTINUED].artifacts[RESULTS]}
    for name in (PACK, RUN, 'rolling-history.json'):
        (destination / name).write_bytes(saved[name])


def capture_line(checkout, destination):
    """Record what a release's pushes over `Line` left a reader under `destination`."""
    sys.path.insert(0, str(Path(checkout) / 'tests/action-harness'))
    import harness
    host, line, reads = harness.Host(), Line(harness), {}
    try:
        for number in range(1, LINE + 1):
            line.push(host, number)
            if number in READ_AT:
                reads[number] = timeless(json.loads(harness.base_history(host, line.repository, line.commits[number - 1])[0]))
    finally:
        host.close()
        line.repository.close()
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / 'line-reference.json').write_text(
        json.dumps({'commits': line.commits, 'reads': reads}, indent=1, sort_keys=True) + '\n')


if __name__ == '__main__':
    (capture_line if sys.argv[3:] == ['line'] else capture)(*sys.argv[1:3])
