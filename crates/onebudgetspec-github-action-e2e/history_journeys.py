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



def expected_range(text, budget):
    """The expected range and commit count a comment row or job log line states for `budget`."""
    found = re.search(rf'{re.escape(budget)}\b.*?expected ([0-9.,]+) to ([0-9.,]+) [a-z]+, from (\d+) commits', text)
    return None if found is None else (float(found[1].replace(',', '')), float(found[2].replace(',', '')), int(found[3]))


class Judged(History):
    """Flags follow onebudgetspec's shared definition, as `history change` gives it."""

    STEADY = [10.0, 10.6, 9.4, 10.5, 9.5] + [10.0, 10.1, 10.0, 9.9] * 5

    def based(self, **extra):
        """25 base pushes: a budget whose first 5 commits vary widely and whose last 20 barely move,
        so the last 20's mean and deviation are not the whole history's; one that alternates; and two
        with a limit of 25."""
        for index, steady in enumerate(self.STEADY):
            self.figures(steady=steady, tight=5.0 + index % 2 / 10, **{
                'limited-a': (20 + index % 2 / 10, {'threshold': 25}),
                'limited-b': (20 + index % 2 / 10, {'threshold': 25})}, **extra)
            base = self.push()
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        return base

    def change(self, number, head, base):
        """Pull request `number` at `head`, its job run through action.yml."""
        self.host.head = head
        event = event_pull_request(number, head, base)
        return self.job('pull_request', head, event=event, base_ref='main')

    def released_change(self, number, head):
        """The released `history change` of pull request `number`'s result at `head`, by budget."""
        answer = self.released('history', 'change', '--unit', harness.REPOSITORY, str(number), '--head', head,
                               '--json')
        return answer, {row['id']: row for row in answer['rows']}

    def assert_states_its_range(self, job, budget, released):
        """The comment and the job log state the expected range `history change` judged `budget`
        against, and the commits behind it, exactly as the saved judgement holds it."""
        baseline = released[budget]['baseline']
        saved = next(judged for judged in job.saved('comparison-report.json')['analysis']['budgets']
                     if judged['id'] == budget)['baseline']
        self.assertEqual((saved['low'], saved['high'], saved['measurements']),
                         (baseline['low'], baseline['high'], baseline['measurements']))
        for shown in (self.host.comments[-1]['body'], job.logs[CONCLUDE_STEP]):
            low, high, commits = expected_range(shown, budget)
            self.assertEqual(commits, baseline['measurements'])
            self.assertAlmostEqual(low, baseline['low'], delta=abs(baseline['low']) * 5e-3)
            self.assertAlmostEqual(high, baseline['high'], delta=abs(baseline['high']) * 5e-3)

    def test_flags_are_adverse_results_outside_the_expected_range_of_the_whole_history(self):
        base = self.based()
        # Moves inside the expected range only: nothing is flagged, and the job passes as usual.
        self.figures(steady=10.1, tight=5.05, **{'limited-a': (20.05, {'threshold': 25}),
                                                 'limited-b': (20.1, {'threshold': 25})})
        quiet = self.change(1, self.repository.commit('moves within range'), base.sha)
        self.assertEqual(quiet.exit_code, 0, quiet.stdout)
        self.assertFalse([row['id'] for row in quiet.rows().values() if row.get('flag')])
        self.assertEqual(table_rows(section(self.host.comments[-1]['body'], 'attention')), {})
        self.assertNotIn('Outside the expected range', quiet.logs[CONCLUDE_STEP])
        # One adverse result outside it, and one also over its limit: both flagged, and the over
        # one alone fails the job, as the ordinary verdict says.
        self.figures(steady=13, tight=5.05, **{'limited-a': (20.05, {'threshold': 25}),
                                               'limited-b': (30, {'threshold': 25})})
        head = self.repository.commit('one regression, one overrun')
        flagged = self.change(1, head, base.sha)
        self.assertEqual(flagged.exit_code, 1, flagged.stdout)
        rows = flagged.rows()
        self.assertEqual(sorted(row['id'] for row in rows.values() if row.get('flag')), ['limited-b', 'steady'])
        _, released = self.released_change(1, head)
        self.assertEqual({budget: row['state'] for budget, row in released.items()},
                         {'steady': 'worse', 'limited-b': 'worse', 'tight': 'normal', 'limited-a': 'normal'})
        for budget in ('steady', 'limited-b'):
            self.assert_states_its_range(flagged, budget, released)
            # The whole history's range, from all 25 commits, not the last 20's figures.
            self.assertEqual(released[budget]['baseline']['measurements'], 25)
        attention = table_rows(section(self.host.comments[-1]['body'], 'attention'))
        self.assertEqual(attention['limited-b'][1], 'Over limit · outside expected range')
        self.assertEqual(attention['steady'][1], 'Outside expected range')
        # Every figure over at most 20 commits says how many it covers.
        body = self.host.comments[-1]['body']
        for row in table_rows(section(body, 'attention')).values():
            if 'SD' in row[0]:
                self.assertIn('vs last 20 commits', row[0])
        for line in flagged.logs[CONCLUDE_STEP].splitlines():
            if ' SD ' in line or 'mean ' in line:
                self.assertIn('vs last 20 commits', line)

    def test_a_limit_the_pull_request_loosened_enough_accepts_its_result(self):
        base = self.based()
        # Both results are adverse and outside their ranges; the pull request loosens both limits
        # in its own budgets file, to 40: one result is now within it, the other still over.
        self.figures(steady=10.0, tight=5.0, **{'limited-a': (30, {'threshold': 40}),
                                                'limited-b': (50, {'threshold': 40})})
        head = self.repository.commit('loosen both limits')
        job = self.change(2, head, base.sha)
        self.assertEqual(job.exit_code, 1, job.stdout)
        self.assertEqual(sorted(row['id'] for row in job.rows().values() if row.get('flag')), ['limited-b'])
        body = self.host.comments[-1]['body']
        attention = table_rows(section(body, 'attention'))
        self.assertNotIn('limited-a', attention)
        self.assertIn('accepted: limit loosened from 25 count to 40 count', body)
        self.assertIn('accepted: limit loosened from 25 count to 40 count', job.logs[CONCLUDE_STEP])
        self.assertEqual(attention['limited-b'][1], 'Over limit · outside expected range')
        answer, released = self.released_change(2, head)
        self.assertEqual(released['limited-a']['state'], 'accepted')
        self.assertEqual(released['limited-b']['state'], 'worse')
        self.assertEqual(released['limited-a']['regression']['limit'], {'from': 25.0, 'to': 40.0})
        self.assert_states_its_range(job, 'limited-b', released)
        judged = {item['id']: item for item in job.saved('comparison-report.json')['analysis']['budgets']}
        self.assertEqual(judged['limited-a']['accepted'], [25.0, 40.0])


class Settings(History):
    """What counts as a change is onebudgetspec's own configuration, from the checkout and the step."""

    def test_a_project_file_moves_the_flags_and_every_surface_reads_it(self):
        # The default noise floor is 1% of the mean; this project's is 20%, so a 30% rise of a steady
        # budget is no longer outside its expected range.
        self.repository.write('onebudgetspec.yaml', 'analysis:\n  noise_floor_percent: 20\n')
        for index in range(8):
            self.figures(steady=10 + index % 2 / 10)
            base = self.push()
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.figures(steady=11.5)
        head = self.repository.commit('a rise inside the project\'s range')
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertFalse(job.rows()['steady'].get('flag'))
        self.assertEqual(job.saved('budget-run.json')['analysis'], {'noise_floor_percent': 20.0})
        self.assertEqual(self.pack(base)['analysis'], {'noise_floor_percent': 20.0})
        notes = job.logs[CONCLUDE_STEP]
        self.assertIn('analysis.noise_floor_percent = 20 (project', notes)
        body = self.host.comments[-1]['body']
        self.assertIn('analysis.noise_floor_percent = 20 (project', body)
        # The released command line, from another directory, judges every budget alike under the
        # project layer the saved results carry.
        answer = self.released('history', 'change', '--unit', harness.REPOSITORY, '1', '--head', head, '--json')
        self.assertEqual(answer['analysis']['noise_floor_percent']['layer'], 'project')
        self.assertEqual({row['id']: row['state'] for row in answer['rows']}, {'steady': 'normal'})
        self.assertEqual(answer['rows'][0]['baseline']['low'],
                         job.saved('comparison-report.json')['analysis']['budgets'][0]['baseline']['low'])
        # Without the project file, the same rise is flagged: the file is what moved it.
        self.repository.git('rm', '--quiet', 'onebudgetspec.yaml')
        unset = self.pull_request(self.repository.commit('the default settings'), base.sha)
        self.assertTrue(unset.rows()['steady'].get('flag'))

    def test_a_value_set_in_the_step_environment_is_named_and_never_saved(self):
        self.repository.write('onebudgetspec.yaml', 'analysis:\n  noise_floor_percent: 20\n')
        for index in range(6):
            self.figures(steady=10 + index % 2 / 10)
            base = self.push()
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.figures(steady=10.1)
        environment = {'JOURNEY_COUNTS': str(self.counts), 'ONEBUDGETSPEC_ANALYSIS__CONFIDENCE': '0.9'}
        job = self.pull_request(self.repository.commit('a change'), base.sha, environment=environment)
        self.assertEqual(job.exit_code, 0, job.stdout)
        line = next(line for line in self.host.comments[-1]['body'].splitlines() if 'Judged as a change by' in line)
        self.assertIn('analysis.confidence = 0.9 (environment: ONEBUDGETSPEC_ANALYSIS__CONFIDENCE)', line)
        self.assertIn('analysis.noise_floor_percent = 20 (project', line)
        self.assertEqual(job.saved('budget-run.json')['analysis'], {'noise_floor_percent': 20.0})
        self.assertEqual(job.saved('comparison-input.json')['current']['analysis'], {'noise_floor_percent': 20.0})
        # A base push under the same environment saves the project file's values alone.
        pushed = self.push(environment=environment)
        self.assertEqual(self.pack(pushed)['analysis'], {'noise_floor_percent': 20.0})
        self.assertNotIn('analysis', json.loads(self.host.artifact_files(pushed.run_id)['rolling-history.json'])['runs'][-1])

    def test_with_every_default_the_comment_names_no_setting(self):
        self.figures(steady=10)
        job = self.push()
        self.assertNotIn('Judged as a change by', job.markdown())
        self.assertIn('Judged as a change by: analysis.min_noise_ratio = 3 (default)', job.logs[CONCLUDE_STEP])
        self.assertNotIn('analysis', job.saved('budget-run.json'))


class Measurements(History):
    """What a result carries beside its figure passes through unchanged."""

    def test_samples_a_measured_time_and_a_link_reach_every_saved_file_and_the_comment(self):
        written = ('{\\"value\\": 12, \\"samples\\": [11.5, 12, 12.5], \\"measured_at\\": \\"2026-11-02T03:04:05Z\\", '
                   '\\"link\\": {\\"url\\": \\"https://ci.example/trace/7\\", \\"label\\": \\"trace\\"}}')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('sampled', ['bash', '-c', f'echo "{written}" > "$ONEBUDGETSPEC_RESULT"'], {}),
        ]))
        first = self.push()
        base = self.push()
        [result] = base.saved('budget-run.json')['results']['results']
        self.assertEqual((result['samples'], result['measured_at'], result['link']),
                         ([11.5, 12.0, 12.5], '2026-11-02T03:04:05Z', {'url': 'https://ci.example/trace/7', 'label': 'trace'}))
        pack = self.pack(base)
        self.assertEqual(self.held(pack), [first.sha, base.sha])
        for run in pack['runs']:
            [[_, value, _, _, extras]] = run['results']
            self.assertEqual(value, 12.0)
            self.assertEqual(extras['samples'], [11.5, 12.0, 12.5])
            self.assertEqual(extras['measured_at'], '2026-11-02T03:04:05Z')
            self.assertEqual(pack['links'][extras['link']], {'url': 'https://ci.example/trace/7', 'label': 'trace'})
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        job = self.pull_request(self.repository.commit('a change'), base.sha)
        # The row names the budget with its result's link, and its figure with when it was measured.
        row = next(line for line in self.host.comments[-1]['body'].splitlines() if line.startswith('| **sampled**'))
        self.assertTrue(row.startswith('| **sampled** · [trace](https://ci.example/trace/7) |'), row)
        self.assertIn('<br>measured 2026-11-02 03:04 UTC', row)
        self.assertEqual(job.saved('budget-run.json')['results']['results'][0]['samples'], [11.5, 12.0, 12.5])

if __name__ == '__main__':
    unittest.main(verbosity=1)
