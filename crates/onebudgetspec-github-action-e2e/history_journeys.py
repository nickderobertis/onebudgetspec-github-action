"""The compact base history and the shared definition of a change, end to end: action.yml's own steps
over successive base pushes and pull requests, read back by the released onebudgetspec command line
through the released plugin's provider. Only the GitHub service, release host and package index are
doubled; `JOURNEY_PACK` names this crate's fixture writer for the journeys at scale."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/action-harness'))
import yaml

import action_journeys
from action_journeys import ARTIFACTS, COUNT, Journey, section, table_rows
import harness
from harness import budgets_yaml, check_report, check_result, event_pull_request, zipped

HISTORY = 'budget-history'
PACK = 'budget-history.json'
CONCLUDE_STEP = 'Conclude with the ordinary budget verdict'
EXAMPLE = harness.ROOT / 'examples/collect-budget-results.yml'


def value_of(budget):
    """A reported command writing the figure the checkout holds for `budget`, counting its runs."""
    return ['bash', '-c', f'{COUNT} echo "{{\\"value\\": $(cat values/{budget})}}" > "$ONEBUDGETSPEC_RESULT"']


class History(Journey):
    """Successive base pushes and pull requests over one real repository."""

    def setUp(self):
        super().setUp()
        self.host.repository = self.repository
        self.home = Path(tempfile.mkdtemp(prefix='released-'))
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', str(self.home)], check=False))

    def figures(self, **values):
        """Budgets reading their figure from the checkout, with these values and limits."""
        budgets = []
        for budget, spec in values.items():
            figure, options = (spec, {}) if not isinstance(spec, tuple) else spec
            self.repository.write(f'values/{budget}', f'{figure}\n')
            budgets.append((budget, value_of(budget), {'threshold': 100, **options}))
        self.repository.write('budgets.yaml', budgets_yaml(budgets))

    def push(self, message='base', **options):
        """A base push of a new commit, its job run through action.yml."""
        job = self.base(self.repository.commit(message), **options)
        self.assertEqual(job.exit_code, 0, job.stdout)
        return job

    def pack(self, job):
        """The compact history a base push saved in its own artifact, or None."""
        files = self.host.artifact_files(job.run_id, HISTORY)
        return json.loads(files[PACK]) if files else None

    @staticmethod
    def held(pack):
        """The commits a compact file holds a run of, in its order."""
        return [pack['commits'][run['commit']]['sha'] for run in pack['runs']]

    def branch(self):
        """The base branch's commits, oldest first, as the journey pushed them."""
        return self.repository.git('rev-list', '--first-parent', '--reverse', 'main').split()

    def released(self, *arguments, environment=None):
        """The released onebudgetspec, run from a directory outside the checkout, reading the
        uploaded artifacts through the released plugin's provider."""
        other = self.home / 'elsewhere'
        other.mkdir(exist_ok=True)
        answer = harness.bounded_run(
            [str(harness.released_core()), *arguments], cwd=other, capture_output=True, text=True,
            env={'PATH': f'{harness.released_provider()}:{os.environ["PATH"]}', 'HOME': str(self.home),
                 'ONEBUDGETSPEC_CACHE_DIR': str(self.home / 'cache'), 'GH_TOKEN': 'real-token',
                 **harness.real_gh_environment(self.host.url, self.home), **(environment or {})})
        self.assertEqual(answer.returncode, 0, answer.stderr)
        return json.loads(answer.stdout)

    @staticmethod
    def extra_requests(job):
        """What a base push no pull request merged spent filling in history: its archive requests
        beyond the plugin's read and the one `merged_change` that ends its own commit's lookup."""
        detail = job.saved('report-job.json')['metrics'][action_journeys.API_METRIC]['detail']
        archive, plugin = map(int, re.search(r'archive=(\d+) \(history QueryCost (\d+)', detail).groups())
        return archive - plugin - 1

    def rolling_only(self, commits, per_file):
        """A repository a release before the compact history measured: `commits` base commits, each
        held by the rolling file of one base run every `per_file` commits, and no compact file."""
        self.figures(steady=10)
        heads = [self.repository.commit(f'old {index}') for index in range(commits)]
        catalog = yaml.safe_load(budgets_yaml([('steady', value_of('steady'), {'threshold': 100})]))['budgets']
        listed = [{**budget, 'file': 'budgets.yaml', 'description': None, 'labels': [], 'timeout_seconds': None}
                  for budget in catalog]

        def run(index, head):
            return {'schema_version': 1, 'repository': harness.REPOSITORY, 'head_sha': head, 'base_ref': 'main',
                    'run_id': str(200 + index), 'run_url': f'https://github.com/owner/repo/actions/runs/{200 + index}',
                    'attempt': 1, 'completed_at': f'2026-10-01T{index // 60:02d}:{index % 60:02d}:00Z',
                    'catalog': listed, 'results': check_report(check_result('steady', 10 + index % 3,
                                                                            ended_at='2026-10-01T00:00:00Z')),
                    'unavailable': [], 'enforcement_exclude_labels': [], 'result_notes': []}
        runs = [run(index, head) for index, head in enumerate(heads)]
        for run_ in runs:
            run_['results'] = json.loads(run_['results'])
        for at in range(commits - 1, -1, -per_file):
            window = runs[max(0, at - per_file + 1):at + 1]
            rolling = {'schema_version': 1, 'repository': harness.REPOSITORY, 'base_ref': 'main', 'runs': window}
            run_id = 200 + at
            self.host.add_run(run_id, heads[at], minute=at % 600)
            self.host.attach(run_id, 'budget-results', zipped({'rolling-history.json': json.dumps(rolling)}))
        return heads


class Compact(History):
    """Each base push saves budget-history.json in its own artifact, gathering what it misses."""

    def test_pushes_from_a_rolling_only_repository_hold_every_commit_and_the_released_cli_lists_them(self):
        old = self.rolling_only(150, per_file=10)
        pushed = []
        for index in range(3):
            self.figures(steady=10 + index % 2)
            job = self.push(f'push {index}')
            pushed.append(job.sha)
            self.assertLessEqual(self.extra_requests(job), 10, job.stdout)
            pack = self.pack(job)
            self.assertIsNotNone(pack, job.stdout)
            held = self.held(pack)
            # Every pushed commit is held, in the branch's order, after the commits filled in before it.
            self.assertEqual(held[-len(pushed):], pushed)
            self.assertEqual(held, [sha for sha in self.branch() if sha in held])
            if index == 0:
                # The newest rolling file, then the listing and nine older files: 100 old commits.
                self.assertEqual(len(held), 101)
        # The second push took in the rest within its own 10 extra requests; the third sent none.
        self.assertEqual(self.extra_requests(job), 0)
        self.assertEqual(self.held(pack), old + pushed)
        self.assertEqual(len(pack['commits']), len(old) + len(pushed))
        for commit in pack['commits']:
            self.assertTrue(commit['summary'] and commit['author'] and commit['committed_at'], commit)
        self.assertEqual({budget['id']: budget['threshold'] for budget in pack['budgets']}, {'steady': 100.0})
        # The released command line lists that history: one row, every held commit a point of it.
        listed = self.released('history', 'list', '--unit', harness.REPOSITORY, '--json')
        [row] = listed['rows']
        self.assertEqual(row['id'], 'steady')
        self.assertEqual(row['current'], 10.0)

    def test_a_pull_request_saves_no_compact_file_and_reads_its_baseline_from_one(self):
        self.figures(steady=10)
        for _ in range(3):
            base = self.push()
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.figures(steady=11)
        head = self.repository.commit('a change')
        self.host.clear_requests()
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertNotIn('history-upload', job.uploaded)
        self.assertEqual([a['name'] for a in self.host.artifacts[str(job.run_id)]], ['budget-results'])
        # Its baseline is the base's compact file: one listing and one download, and nothing else read.
        self.assertEqual(self.host.count(r'/artifacts\?name=budget-history&'), 1)
        self.assertEqual(self.host.count(r'/artifacts/\d+/zip'), 1)
        self.assertEqual(job.rows()['steady']['baseline_n'], 3)

    def test_overlapping_and_cancelled_pushes_leave_no_commit_out(self):
        self.figures(steady=10)
        first = self.push('first')
        # Two pushes overlap: the second reads the base before the first one's run uploads anything,
        # so its file holds the commit before and its own, and neither holds both.
        overlapped = self.push('overlapped')
        uploaded = self.host.artifacts.pop(str(overlapped.run_id))
        racing = self.push('racing')
        self.host.artifacts[str(overlapped.run_id)] = uploaded
        self.assertEqual(self.held(self.pack(racing)), [first.sha, racing.sha])
        # A merged pull request whose base push the next push cancelled: its run left nothing.
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.figures(steady=12)
        head = self.repository.commit('the pull request')
        pull = self.pull_request(head, racing.sha)
        self.assertEqual(pull.exit_code, 0, pull.stdout)
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'feature')
        cancelled = self.repository.commit('squash')
        self.host.merge_pull_request(cancelled, head)
        self.host.add_run(9000, cancelled, status='completed')
        self.host.runs[-1]['conclusion'] = 'cancelled'
        # A fork's merged pull request: its run's result never fills its gap.
        self.repository.git('checkout', '--quiet', '-b', 'forked')
        forked_head = self.repository.commit('from a fork')
        fork = self.pull_request(forked_head, cancelled, head_repository='someone/repo')
        self.assertEqual(fork.exit_code, 0, fork.stdout)
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'forked')
        forked = self.repository.commit('squash the fork')
        self.host.merge_pull_request(forked, forked_head, number=2)
        later = self.push('later')
        held = self.held(self.pack(later))
        self.assertEqual(held, [first.sha, overlapped.sha, racing.sha, cancelled, later.sha])
        self.assertNotIn(forked, held)
        self.assertLessEqual(self.extra_requests(later), 10)
        details = section(later.markdown(), 'details')
        self.assertIn('1 missing base commit(s) filled in from the base\'s own saved results', details)
        self.assertIn('1 missing base commit(s) filled in from their merged pull requests\' figures', details)
        self.assertIn('1 missing base commit(s) stay gaps: named_artifacts found no unexpired budget-results artifact',
                      details)
        # The cancelled commit holds the merged pull request's exact figure, under its own commit.
        pack = self.pack(later)
        run = pack['runs'][held.index(cancelled)]
        self.assertEqual(run['run_id'], str(pull.run_id))
        self.assertEqual(run['results'][0][1], 12.0)


if __name__ == '__main__':
    unittest.main(verbosity=1)
