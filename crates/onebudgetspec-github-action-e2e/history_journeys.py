"""The compact base history and the shared definition of a change, end to end: action.yml's own steps
over successive base pushes and pull requests, read back by the released onebudgetspec command line
through the released plugin's provider. Only the GitHub service, release host and package index are
doubled; `JOURNEY_PACK` names this crate's fixture writer for the journeys at scale."""
from concurrent.futures import ThreadPoolExecutor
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
import checkpoint_fixture as fixture
from action_journeys import ARTIFACTS, COUNT, Journey, section, table_rows
import harness
from harness import budgets_yaml, check_report, check_result, event_pull_request, zipped

HISTORY = 'budget-history'
ROLLING = 'budget-history-rolling'
PACK = 'budget-history.json'
CONCLUDE_STEP = 'Conclude with the ordinary budget verdict'
V050 = Path(__file__).resolve().parent / 'fixtures/v0.5.0'
V060 = Path(__file__).resolve().parent / 'fixtures/v0.6.0'
# onevcs follows a `Link` on the real API origin alone, which this `gh` routes to the double.
PAGED = {'ONEVCS_GH': str(harness.ROUTE_API_ORIGIN)}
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
        """The compact history every read after a base push's job gives."""
        return json.loads(harness.base_history(self.host, self.repository, job.sha)[0])

    def checkpoint(self, job):
        """The compact history a base push saved in its rolling entry, or None."""
        files = self.host.artifact_files(job.run_id, ROLLING) or {}
        return json.loads(files[PACK]) if PACK in files else None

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

    def rolling_only(self, commits, per_file, results=False):
        """A repository a release before the compact history measured: `commits` base commits, each
        held by the rolling file of one base run every `per_file` commits, and no compact file. With
        `results` that run's own `budget-run.json` is beside its file, as release 0.3.0 left them."""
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
        # Oldest first, as pushes upload them: the host numbers artifacts in that order.
        for at in range((commits - 1) % per_file, commits, per_file):
            window = runs[max(0, at - (20 if results else per_file) + 1):at + 1]
            rolling = {'schema_version': 1, 'repository': harness.REPOSITORY, 'base_ref': 'main', 'runs': window}
            run_id = 200 + at
            self.host.add_run(run_id, heads[at], minute=at % 600)
            own = {'budget-run.json': json.dumps(runs[at])} if results else {}
            self.host.attach(run_id, 'budget-results', zipped({**own, 'rolling-history.json': json.dumps(rolling)}))
        return heads


def every(commits, fold_limit=None):
    """The environment setting how often a checkpoint is saved, and how many pushes a read folds."""
    settings = {'ONEBUDGETSPEC_CHECKPOINTS__EVERY': str(commits)}
    return settings if fold_limit is None else {**settings, 'ONEBUDGETSPEC_CHECKPOINTS__FOLD_LIMIT': str(fold_limit)}


def one_result_a_page(listed):
    """Each of the results on a page of its own, so that a few stand for the hundreds that fill as many."""
    if not listed or listed[0]['name'] != fixture.RESULTS:
        return [listed]
    return [[item] for item in listed]


def merge(host, sha, head):
    """Base commit `sha` as the merge of a pull request at `head` whose run left no results, which its
    push looks for before it reads the history."""
    host.merge_pull_request(sha, head, number=99)
    host.add_run(9000, head, event='pull_request', branch='feature')


def results_pages(host):
    """The page number of each listing of the results a job asked for, in order."""
    return [int((re.search(r'[?&]page=(\d+)', path) or [0, 1])[1]) for _, path in host.requests
            if f'/artifacts?name={fixture.RESULTS}&' in path]


class Played:
    """The whole fixture run under one environment: what each job left, and the host after it."""

    def __init__(self, branch, environment, steps=fixture.STEPS):
        host, clone = harness.Host(), branch.clone()
        self.left, self.states = {}, {}
        try:
            for step in steps:
                self.left[step] = fixture.run_step(harness, host, clone, step, environment)
                self.states[step] = host.state()
        finally:
            host.close()
            clone.repository.close()


class Checkpoints(unittest.TestCase):
    """A base push saves its own results and, in its rolling entry, every push since the newest
    checkpoint, with a checkpoint only when one is due; every pull request reads what a compact history
    rebuilt on every push gave it. The fixture runs once under the defaults, whose first checkpoint is
    past its end, once with one due at commit 11 and once saving one on every push; each journey goes
    on from a moment of the second."""
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.reference = json.loads((V050 / 'checkpoint-reference.json').read_text())
        cls.branch = fixture.Branch(harness)
        cls.addClassCleanup(cls.branch.repository.close)
        harness.Host().close()  # Builds and fetches the tools once, before the two runs share them.
        with ThreadPoolExecutor(3) as runs:
            defaults, spaced, each = (runs.submit(Played, cls.branch, environment)
                                      for environment in (None, fixture.EVERY, every(1)))
        cls.defaults, cls.spaced, cls.each = defaults.result(), spaced.result(), each.result()

    def at(self, step, rolling=True):
        """The fixture's repository and host as `step` left them with a checkpoint due at commit 11, or
        as if no push there had ever saved a rolling entry."""
        host, branch = harness.Host(), self.branch.clone()
        self.addCleanup(host.close)
        self.addCleanup(branch.repository.close)
        host.restore(self.spaced.states[step])
        if not rolling:
            self.drop_rolling(host)
        return lambda next_step, environment=None, **options: fixture.run_step(
            harness, host, branch, next_step, {**fixture.EVERY, **(environment or {})}, **options), host, branch

    @staticmethod
    def drop_rolling(host):
        """The host as if no push had ever saved a rolling entry."""
        for run_id, artifacts in host.artifacts.items():
            host.artifacts[run_id] = [item for item in artifacts if item['name'] != fixture.ROLLING]

    def sha(self, commit):
        return self.branch.commits[commit - 1]

    def assert_exact(self, step, commit):
        """The checkpoint `step` saved is the compact file saved at `commit` by saving one every push."""
        self.assertIsNotNone(step.pack, step.stdout)
        self.assertEqual(fixture.timeless(step.pack), fixture.timeless(self.each.left[commit].pack))

    def assert_reads(self, host, branch, commit):
        """The released plugin reads at `commit` the compact file saving one every push gave there."""
        read, _ = harness.base_history(host, branch.repository, self.sha(commit))
        self.assertEqual(fixture.timeless(json.loads(read)), fixture.timeless(self.each.left[commit].pack))

    def assert_rolled(self, step, commit):
        """A base push that saved its results and a rolling entry with no checkpoint in it."""
        self.assertEqual(step.exit_code, 0, step.stdout)
        self.assertEqual(set(step.artifacts), {fixture.RESULTS, fixture.ROLLING})
        self.assertEqual(set(step.artifacts[fixture.ROLLING]), {fixture.RUN, fixture.UPDATE})
        self.assertEqual((step.rolling['schema_version'], step.rolling['head_sha']), (2, self.sha(commit)))

    def assert_saved_alone(self, step, commit):
        """A base push that saved its own results and no rolling entry."""
        self.assertEqual(step.exit_code, 0, step.stdout)
        self.assertEqual(set(step.artifacts), {fixture.RESULTS})
        self.assertNotIn('history-upload', step.uploaded)
        self.assertEqual(json.loads(step.artifacts[fixture.RESULTS][fixture.RUN])['head_sha'], self.sha(commit))
        self.assertEqual(step.update['head_sha'], self.sha(commit))

    def assert_no_baseline(self, step, host, *said):
        """A pull request compared with nothing, not even in part, its comment and job log saying why."""
        self.assertEqual(step.input['baseline'], [])
        self.assertEqual({row['baseline_n'] for row in step.report['rows']}, {0})
        for shown in (host.comments[-1]['body'], step.log()):
            for words in ('baseline unavailable', *said):
                self.assertIn(words, shown)

    def artifact(self, host, commit):
        """The id of the results base commit `commit`'s push uploaded."""
        [item] = [item for item in host.artifacts[str(fixture.RUN_IDS[commit])] if item['name'] == fixture.RESULTS]
        return item['id']

    def test_every_pull_request_reads_what_v0_5_0_gave_it(self):
        self.assertEqual((self.branch.commits, self.branch.heads), (self.reference['commits'], self.reference['heads']))
        for name, released in self.reference['pulls'].items():
            for spacing, played in (('default', self.defaults), (11, self.spaced), (1, self.each)):
                with self.subTest(pull=name, every=spacing):
                    self.assertEqual(fixture.judged(played.left[name]), released)
                    self.assertEqual(set(played.left[name].artifacts), {fixture.RESULTS}, 'it saves no history')
        # The cancelled commit is in the baseline, with the merged pull request's run and figures.
        [filled] = [run for run in self.reference['pulls']['on-the-last']['baseline']
                    if run['head_sha'] == self.sha(fixture.CANCELLED)]
        self.assertEqual(filled['run_id'], str(fixture.RUN_IDS['merged']))
        _, host, branch = self.at(fixture.COMMITS)
        folded, _ = harness.base_history(host, branch.repository, self.sha(fixture.COMMITS))
        self.assertEqual(fixture.timeless(json.loads(folded)), fixture.timeless(self.each.left[fixture.COMMITS].pack))

    def test_a_checkpoint_is_saved_in_the_rolling_entry_it_is_due_in_alone(self):
        pushes = [commit for commit in range(1, fixture.COMMITS + 1) if commit != fixture.CANCELLED]
        self.assertEqual([commit for commit in pushes if self.defaults.left[commit].pack], [])
        self.assertEqual([commit for commit in pushes if self.spaced.left[commit].pack], [11])
        self.assertEqual([commit for commit in pushes if self.each.left[commit].pack], pushes)
        for commit in pushes:
            left = self.spaced.left[commit]
            with self.subTest(commit=commit):
                self.assertEqual(left.exit_code, 0, left.stdout)
                self.assertEqual(set(left.artifacts), {fixture.RESULTS, fixture.ROLLING})
                files = left.artifacts[fixture.RESULTS]
                self.assertLessEqual({fixture.RUN, fixture.UPDATE}, set(files))
                self.assertFalse({'rolling-history.json', fixture.PACK} & set(files))
                # The push after the cancelled one filled it in; no other push filled anything.
                filled = ([(self.sha(fixture.CANCELLED), str(fixture.RUN_IDS['merged']))]
                          if commit == fixture.CANCELLED + 1 else [])
                for version, update in ((1, left.update), (2, left.rolling)):
                    self.assertEqual({key: update[key] for key in ('schema_version', 'repository', 'base_ref', 'head_sha')},
                                     {'schema_version': version, 'repository': harness.REPOSITORY, 'base_ref': 'main',
                                      'head_sha': self.sha(commit)})
                    self.assertEqual([(run['head_sha'], run['run_id']) for run in update['filled']], filled)
                saved = [content.decode() for artifact in left.artifacts.values() for content in artifact.values()]
                self.assertEqual(set(re.findall(r'"repository":\s*"([^"]*)"', ''.join(saved))), {harness.REPOSITORY})
                rolled = {item['sha']: item['push'] and item['push']['saved'] for item in left.rolling['rolled']['commits']}
                if commit == 11:
                    self.assertEqual(rolled, {})
                    self.assert_exact(left, commit)
                else:
                    self.assert_rolled(left, commit)
                    # Every base commit since the checkpoint, the cancelled one with no run.
                    since = range(1 if commit < 11 else 12, commit + 1)
                    self.assertEqual(rolled, {self.sha(n): None if n == fixture.CANCELLED else 'run' for n in since})
                    # The cancelled commit counts toward the eleventh, as every base commit does.
                    remaining = 11 - commit if commit < 11 else 22 - commit
                    self.assertIn(f'no checkpoint saved: one is due in {remaining} more base commit(s)', left.log())
        self.assertIn('checkpoint saved in budget-history.json: the base branch had none', self.spaced.left[11].log())
        self.assertIn('checkpoint saved in budget-history.json: 1 base commit(s) after the one before',
                      self.each.left[11].log())

    def test_the_environment_sets_how_often_one_is_saved_and_how_many_pushes_a_read_folds(self):
        run, host, _ = self.at(8)
        # Eight base commits and no checkpoint yet; the cancelled one of them saved nothing.
        within = run('regresses', every(2, fold_limit=7))
        self.assertEqual(fixture.judged(within), self.reference['pulls']['regresses'])
        host.clear_requests()
        past = run('regresses', every(2, fold_limit=6))
        self.assert_no_baseline(past, host, '7 base commits have saved results and there is no checkpoint',
                                'the next base push writes a checkpoint')
        self.assertEqual(host.count(r'/artifacts/\d+/zip'), 1, 'the newest rolling entry alone was downloaded')
        self.assertEqual(past.exit_code, 1, 'its own overruns still fail it')
        self.assert_exact(run(9, every(2, fold_limit=5)), 9)

    def test_the_project_file_sets_the_same(self):
        stated = 'checkpoints:\n  every: {}\n  fold_limit: {}\n'
        branch = fixture.Branch(harness, files={'onebudgetspec.yaml': stated.format(4, 4)},
                                pull_files={'on-the-third': {'onebudgetspec.yaml': stated.format(1, 1)}})
        self.addCleanup(branch.repository.close)
        with ThreadPoolExecutor(2) as runs:
            stated, each = (runs.submit(Played, branch, environment, (1, 2, 3, 'on-the-third', 4))
                            for environment in (None, every(1)))
        stated, each = stated.result().left, each.result().left
        self.assertEqual([commit for commit in (1, 2, 3, 4) if stated[commit].pack], [4])
        self.assertIn('one is due in 1 more base commit(s), as checkpoints.every is 4', stated[3].log())
        past = stated['on-the-third']
        self.assertEqual(past.input['baseline'], [])
        for shown in (past.markdown, past.log()):
            self.assertIn('baseline unavailable: 3 base commits have saved results and there is no checkpoint', shown)
            self.assertIn('the next base push writes a checkpoint', shown)
        self.assertEqual(fixture.timeless(stated[4].pack), fixture.timeless(each[4].pack))

    def test_an_incomplete_listing_leaves_the_checkpoint_to_the_next_push(self):
        # With no rolling entry to continue from, the results are listed whole.
        run, host, _ = self.at(10, rolling=False)

        def endless(listed):
            """More pages of results than a read follows, the tenth push's entry on the last."""
            if not listed or listed[0]['name'] != fixture.RESULTS:
                return [listed]
            newest = [item for item in listed if item['id'] == self.artifact(host, 10)]
            return [[item for item in listed if item not in newest], *[[]] * 50, newest]
        host.artifact_pages = endless
        unread = run(11, PAGED)
        self.assert_saved_alone(unread, 11)
        self.assertRegex(unread.log(), 'no checkpoint saved: the base history was not read.*its listing of base pushes is '
                                       'incomplete')
        host.artifact_pages = None
        self.assert_exact(run(12), 12)

    def test_a_fresh_repository_rolls_from_its_first_push(self):
        first = self.defaults.left[1]
        self.assert_rolled(first, 1)
        self.assertIsNone(first.rolling['rolled']['checkpoint'])
        self.assertEqual([item['sha'] for item in first.rolling['rolled']['commits']], [self.sha(1)])
        self.assertIn('no baseline yet: no base push before this one saved a result its history can hold', first.log())
        self.assertIn('one is due in 19 more base commit(s), as checkpoints.every is 20', first.log())
        self.assertNotIn('unavailable: no', first.log())
        following = self.defaults.left['on-the-first']
        self.assertEqual([run['head_sha'] for run in following.input['baseline']], [self.sha(1)])
        # A pull request before any base push has nothing to compare with, and nothing went unread.
        run, host, _ = self.at(1)
        host.restore(([], {}, {}, 1000, {}))
        before = run('on-the-first')
        self.assertEqual(before.input['baseline'], [])
        self.assertIn('no baseline yet: no history exists yet', before.log())
        self.assertNotIn('baseline unavailable', before.log())

    def test_saved_pushes_with_no_rolling_entry_are_folded_and_the_next_push_rolls_them_forward(self):
        run, host, branch = self.at(8, rolling=False)
        past = run('regresses', every(2, fold_limit=6))
        self.assert_no_baseline(past, host, '7 base commits have saved results and there is no checkpoint',
                                'the next base push writes a checkpoint')
        self.assertEqual(fixture.judged(run('regresses')), self.reference['pulls']['regresses'])
        self.assert_rolled(run(9), 9)
        self.assert_reads(host, branch, 9)

    def after_v0_5_0(self):
        """The fixture's repository, and a host holding only what v0.5.0 saved at `CONTINUED`."""
        run, host, branch = self.at(1)
        host.restore(([], {}, {}, 1000, {}))
        saved = {name: (V050 / name).read_bytes() for name in (fixture.PACK, fixture.RUN, 'rolling-history.json')}
        run_id = fixture.RUN_IDS[fixture.CONTINUED]
        host.add_run(run_id, self.sha(fixture.CONTINUED), minute=run_id)
        host.attach(run_id, fixture.HISTORY, zipped({fixture.PACK: saved.pop(fixture.PACK)}))
        host.attach(run_id, fixture.RESULTS, zipped(saved))
        return run, host, branch

    def test_a_compact_file_v0_5_0_saved_is_the_checkpoint_this_release_continues_from(self):
        run, host, branch = self.after_v0_5_0()
        first = run(13)
        # No rolling entry follows that checkpoint, so the push reads the history whole once and saves its own.
        self.assertIn('checkpoint saved in budget-history.json: no rolling entry to continue from, so the history was '
                      'read whole', first.log())
        self.assertEqual({item['id']: item['baseline_n'] for item in first.report['rows']}['steady'], 12)
        self.assert_exact(first, 13)
        self.assertEqual(fixture.judged(run('on-the-last')), self.reference['pulls']['on-the-last'])
        folded, answer = harness.base_history(host, branch.repository, self.sha(13))
        self.assertEqual(answer['checkpoint']['head_sha'], self.sha(13))
        self.assertEqual(fixture.timeless(json.loads(folded)), fixture.timeless(self.each.left[13].pack))

    def test_results_past_the_merged_pull_requests_look_up_are_in_the_first_checkpoint(self):
        run, host, branch = self.at(11, rolling=False)
        host.artifact_pages = one_result_a_page
        merge(host, self.sha(12), branch.heads['on-the-eleventh'])
        host.clear_requests()
        first = run(12, PAGED)
        # The look-up's pages, then the history's own listing, to its end and once.
        listed = len(host.named_artifacts(f'?name={fixture.RESULTS}')) - 1  # Without this push's own.
        self.assertGreater(listed, 3)
        self.assertEqual(results_pages(host), [1, 2, 3, *range(1, listed + 1)])
        self.assert_exact(first, 12)
        self.assertEqual({row['id']: row['baseline_n'] for row in first.report['rows']}['steady'], 11)
        second = run(13, PAGED)
        self.assert_rolled(second, 13)
        self.assertEqual(second.rolling['rolled']['checkpoint']['sha'], self.sha(12))
        pull = run('on-the-last', PAGED)
        self.assertEqual(fixture.judged(pull), self.reference['pulls']['on-the-last'])
        self.assertLessEqual(set(harness.held(first.pack)), {held['head_sha'] for held in pull.input['baseline']})

    def test_results_past_the_look_up_follow_an_earlier_releases_checkpoint(self):
        run, host, branch = self.after_v0_5_0()
        branch.extend(4)
        saved = range(13, 17)
        for commit in saved:
            run(commit)
        self.drop_rolling(host)
        host.artifact_pages = one_result_a_page
        self.assertGreater(len(saved), 3)
        merge(host, branch.commits[16], branch.heads['on-the-last'])
        pushed = run(17, PAGED)
        self.assertIsNotNone(pushed.pack, pushed.log())
        self.assertEqual(harness.held(pushed.pack), branch.commits)
        self.assertEqual({row['id']: row['baseline_n'] for row in pushed.report['rows']}['steady'], 16)

    def test_a_page_past_the_look_up_that_fails_leaves_the_checkpoint_to_the_next_push(self):
        run, host, branch = self.at(11, rolling=False)
        host.artifact_pages = one_result_a_page
        refused = {'path': rf'/artifacts\?name={fixture.RESULTS}&.*\bpage=5\b', 'status': 502, 'times': 99}
        host.refuse.append(refused)
        merge(host, self.sha(12), branch.heads['on-the-eleventh'])
        unread = run(12, PAGED)
        self.assertLess(refused['times'], 99)
        self.assert_saved_alone(unread, 12)
        self.assertRegex(unread.log(), 'no checkpoint saved: the base history was not read.*could not list the '
                                       'budget-results artifacts')
        host.refuse.clear()
        merge(host, self.sha(13), branch.heads['on-the-eleventh'])
        self.assert_exact(run(13, PAGED), 13)

    def test_an_ordinary_push_asks_no_more_of_the_host_however_many_results_there_are(self):
        def asked(pages):
            run, host, branch = self.at(11)
            host.artifact_pages = pages
            merge(host, self.sha(12), branch.heads['on-the-eleventh'])
            host.clear_requests()
            self.assert_rolled(run(12, PAGED), 12)
            return results_pages(host), [request for request in host.requests
                                         if f'/artifacts?name={fixture.RESULTS}&' not in request[1]]
        # Every page of results listed is the look-up's: the previous push's entry reaches back within them.
        with ThreadPoolExecutor(2) as runs:
            (single, others), (several, others_of_several) = runs.map(asked, (None, one_result_a_page))
        self.assertEqual((single, several), ([1], [1, 2, 3]))
        self.assertEqual(others_of_several, others)

    def test_a_listing_that_ends_at_the_readers_own_limit_is_asked_for_once(self):
        run, host, branch = self.at(11)
        recorded = self.artifact(host, 11)

        def far_back(listed):
            """The results the previous push recorded, past the pages any read follows."""
            if not listed or listed[0]['name'] != fixture.RESULTS:
                return [listed]
            return [[item for item in listed if item['id'] > recorded], *[[]] * 50,
                    [item for item in listed if item['id'] <= recorded]]
        host.artifact_pages = far_back
        merge(host, self.sha(12), branch.heads['on-the-eleventh'])
        host.clear_requests()
        self.assert_rolled(run(12, PAGED), 12)
        self.assertEqual(results_pages(host), [1, 2, 3, *range(1, 51)])

    def test_an_older_entry_listed_before_a_later_page_hides_no_push(self):
        def oldest_first(listed):
            """The results on two pages, by id and not by time: the oldest pushes' come first."""
            if not listed or listed[0]['name'] != fixture.RESULTS:
                return [listed]
            oldest = sorted(listed, key=lambda item: item['id'])
            return [oldest[:len(oldest) // 2], oldest[len(oldest) // 2:]]

        def paged(step, *more):
            run, host, _ = self.at(step, rolling=False)
            host.artifact_pages = oldest_first
            return {name: run(name, PAGED) for name in more}
        with ThreadPoolExecutor(2) as runs:
            left = {}
            for played in runs.map(lambda steps: paged(*steps),
                                   [(6, 'on-the-filled'), (8, 'regresses'), (10, 'before-the-tenth', 11, 'on-the-eleventh')]):
                left.update(played)
        for name in ('on-the-filled', 'regresses', 'before-the-tenth', 'on-the-eleventh'):
            self.assertEqual(fixture.judged(left[name]), fixture.judged(self.each.left[name]), name)
        self.assert_exact(left[11], 11)

    def test_a_failed_download_gives_no_partial_history(self):
        def fails(step, failing, unread, pull, following):
            run, host, branch = self.at(step, rolling=False)
            refused = {'path': rf'/artifacts/{self.artifact(host, failing)}/zip', 'status': 502, 'times': 99}
            host.refuse.append(refused)
            pushed = run(unread)
            self.assert_saved_alone(pushed, unread)
            self.assertIn('no checkpoint saved: the base history was not read', pushed.log())
            self.assertIn('could not download its artifact', pushed.log())
            self.assertIn(self.sha(failing), pushed.log())
            self.assertGreater(refused['times'], 0)
            downloads = [path for _, path in host.requests if path.endswith('/zip')]
            self.assertGreater(len(set(downloads)), 1, 'another push\'s results were read first')
            self.assert_no_baseline(run(pull), host, 'could not download its artifact')
            host.refuse.clear()
            self.assertIn(fixture.ROLLING, run(following).artifacts)
            self.assert_reads(host, branch, following)
        with ThreadPoolExecutor(2) as runs:
            for done in [runs.submit(fails, 10, 9, 11, 'before-the-tenth', 12),
                         runs.submit(fails, 8, 7, 9, 'regresses', 10)]:
                done.result()

    def test_a_re_run_of_the_checkpoints_own_push_replaces_it(self):
        run, host, branch = self.at(fixture.RERUN)
        again = run(fixture.RERUN, fixture.RERUN_FIGURE, attempt=2)
        self.assertIn('checkpoint saved in budget-history.json: in place of the one this commit\'s earlier run saved', again.log())
        # What v0.5.0's re-run of that job wrote, but for the moments each ran at.
        self.assertEqual(json.dumps(fixture.timeless(again.pack)), self.reference['rerun_pack'])
        read, answer = harness.base_history(host, branch.repository, self.sha(fixture.RERUN))
        self.assertEqual(json.loads(read), again.pack)
        self.assertEqual((answer['commits_after_checkpoint'], answer['selected']['attempt']), (0, 2))
        newest = run('on-the-eleventh').input['baseline'][0]
        self.assertEqual((newest['head_sha'], newest['attempt']), (self.sha(fixture.RERUN), 2))
        self.assertEqual({result['id']: result['actual'] for result in newest['results']['results']}['steady'], 11.0)
        # Any other push's re-run is folded as every push is, and saves no checkpoint.
        run, host, branch = self.at(10)
        self.assert_rolled(run(10, fixture.RERUN_FIGURE, attempt=2), 10)
        folded = json.loads(harness.base_history(host, branch.repository, self.sha(10))[0])
        self.assertEqual((folded['runs'][-1]['attempt'], folded['runs'][-1]['results'][0][1]), (2, 11.0))

    def test_a_checkpoint_that_did_not_upload_is_said_and_saved_by_the_next_push(self):
        run, host, _ = self.at(10)
        host.upload_failures, host.uploads_before_failing = 1, 1
        failed = run(11)
        self.assertEqual((failed.exit_code, set(failed.artifacts)), (0, {fixture.RESULTS}))
        self.assertIn('::warning::the rolling history upload failed: artifact budget-history-rolling holds no entry of this '
                      'commit', failed.log())
        self.assert_exact(run(12), 12)


class Line:
    """A line of base pushes run in order under one environment: what each left, what each asked the host
    for, and the host after it."""

    def __init__(self, line, environment, last):
        host, clone = harness.Host(), line.clone()
        self.left, self.states, self.asked = {}, {}, {}
        try:
            for number in range(1, last + 1):
                host.clear_requests()
                self.left[number] = clone.push(host, number, environment)
                self.asked[number], self.states[number] = Asked(host), host.state()
        finally:
            host.close()
            clone.repository.close()


class Asked:
    """What a base push asked the host for: each artifact downloaded, by id, and each page listed."""

    def __init__(self, host):
        paths = [path for _, path in host.requests]
        self.downloads = [int(found[1]) for path in paths if (found := re.search(r'/artifacts/(\d+)/zip$', path))]
        self.pages = {name: [path for path in paths if f'/artifacts?name={name}&' in path]
                      for name in (fixture.RESULTS, fixture.HISTORY, fixture.ROLLING)}


class Rolling(unittest.TestCase):
    """Each base push rolls the previous push's update forward. A line of 22 base commits, the seventh's
    job saving nothing, runs once with no checkpoint setting and, to its eleventh, once with one every 5;
    `fixtures/v0.6.0` holds what v0.6.0's pushes over the same runs gave a reader."""
    maxDiff = None
    FIVE = every(5)

    @classmethod
    def setUpClass(cls):
        cls.reference = json.loads((V060 / 'line-reference.json').read_text())
        cls.line = fixture.Line(harness)
        cls.addClassCleanup(cls.line.repository.close)
        harness.Host().close()  # Builds and fetches the tools once, before the two runs share them.
        with ThreadPoolExecutor(2) as runs:
            defaults = runs.submit(Line, cls.line, None, fixture.LINE)
            fives = runs.submit(Line, cls.line, cls.FIVE, 11)
        cls.defaults, cls.fives = defaults.result(), fives.result()

    def at(self, played, number):
        """The host and repository as base commit `number`'s push left them in `played`."""
        host, line = harness.Host(), self.line.clone()
        self.addCleanup(host.close)
        self.addCleanup(line.repository.close)
        host.restore(played.states[number])
        return host, line

    def push(self, host, line, number, environment=None, **options):
        """A base push, with what it asked the host for."""
        host.clear_requests()
        step = line.push(host, number, environment, **options)
        self.assertEqual(step.exit_code, 0, step.stdout)
        return step, Asked(host)

    def sha(self, number):
        return self.line.commits[number - 1]

    @staticmethod
    def entry(host, number, name=fixture.ROLLING):
        """The artifact of that name base commit `number`'s push uploaded."""
        [item] = [item for item in host.artifacts[str(fixture.FIRST_RUN + number)] if item['name'] == name]
        return item

    def key(self, played, number):
        """The id of base commit `number`'s rolling entry in `played`."""
        [key] = [item['id'] for item in played.states[number][1][str(fixture.FIRST_RUN + number)]
                 if item['name'] == fixture.ROLLING]
        return key

    def read(self, host, line, number):
        """What the released plugin's history read gives at base commit `number`."""
        return fixture.timeless(json.loads(harness.base_history(host, line.repository, line.commits[number - 1])[0]))

    def assert_reads_as_v0_6_0(self, played, *numbers):
        for number in numbers:
            with self.subTest(read_at=number):
                self.assertEqual(self.read(*self.at(played, number), number), self.reference['reads'][str(number)])

    def rolled(self, step):
        """Each commit a push's update lists, with what it says that commit's push saved."""
        return {item['sha']: item['push'] and item['push']['saved'] for item in step.rolling['rolled']['commits']}

    def expected(self, numbers):
        return {self.sha(number): None if number == fixture.SILENT else 'run' for number in numbers}

    def baseline(self, step):
        """The base commits a push was compared with, oldest first."""
        held = {run['head_sha'] for run in step.input['baseline']}
        return [number for number in range(1, fixture.LINE + 1) if self.sha(number) in held]

    def assert_rolling_entries(self, played, checkpoints):
        """Every push saved its results and a schema-2 update, and a checkpoint beside that only at
        `checkpoints`, never among the results or in an artifact of its own."""
        for number, step in played.left.items():
            if number == fixture.SILENT:
                continue
            with self.subTest(push=number):
                self.assertEqual(step.exit_code, 0, step.stdout)
                self.assertEqual(set(step.artifacts), {fixture.RESULTS, fixture.ROLLING})
                self.assertNotIn(fixture.PACK, step.artifacts[fixture.RESULTS])
                due = number in checkpoints
                self.assertEqual(set(step.artifacts[fixture.ROLLING]),
                                 {fixture.RUN, fixture.UPDATE} | ({fixture.PACK} if due else set()))
                self.assertEqual((step.rolling['schema_version'], step.rolling['head_sha']), (2, self.sha(number)))
                # Every base commit since the checkpoint, the one whose job saved nothing with no run.
                since = max((at for at in checkpoints if at <= number), default=0) + 1
                self.assertEqual(self.rolled(step), self.expected(range(since, number + 1)))
                self.assertEqual('checkpoint saved in budget-history.json' in step.log(), due)

    def test_with_no_setting_each_push_fetches_the_one_before_and_the_twentieth_saves_a_checkpoint(self):
        self.assertEqual(self.line.commits, self.reference['commits'])
        self.assert_rolling_entries(self.defaults, {20})
        saved = [number for number in self.defaults.left if number != fixture.SILENT]
        for before, number in zip([None, *saved], saved):
            asked = self.defaults.asked[number]
            with self.subTest(push=number):
                self.assertEqual(asked.downloads, [self.key(self.defaults, before)] if before else [])
                self.assertEqual({name: len(pages) for name, pages in asked.pages.items() if name != fixture.RESULTS},
                                 {fixture.HISTORY: 0 if before else 1, fixture.ROLLING: 1})
        self.assert_reads_as_v0_6_0(self.defaults, 11, 19, 20, 22)

    def test_a_configured_interval_saves_one_there_and_only_those_pushes_compare_with_the_whole_history(self):
        self.assert_rolling_entries(self.fives, {5, 10})
        self.assertIn('checkpoint saved in budget-history.json: 5 base commit(s) after the one before',
                      self.fives.left[10].log())
        self.assertIn('one is due in 1 more base commit(s), as checkpoints.every is 5', self.fives.left[9].log())
        # An ordinary push downloads the previous entry alone, so it is compared with what that holds: the
        # base commits since the newest checkpoint.
        line = 'compared with the {} base commit(s) since the newest checkpoint; a pull request compares with the whole history'
        for number, before, compared in ((8, 6, [6]), (9, 8, [6, 8])):
            step = self.fives.left[number]
            with self.subTest(push=number):
                self.assertEqual(self.fives.asked[number].downloads, [self.key(self.fives, before)])
                self.assertEqual(self.baseline(step), compared)
                self.assertIn(line.format(number - 6), step.markdown)
        # The push that saves a checkpoint reads the one before it too, and one whose previous entry is a
        # checkpoint holds it: both are compared with the whole history.
        for number, entries, compared in ((6, (5,), [1, 2, 3, 4, 5]), (10, (9, 5), [1, 2, 3, 4, 5, 6, 8, 9])):
            step = self.fives.left[number]
            with self.subTest(push=number):
                self.assertEqual(self.fives.asked[number].downloads, [self.key(self.fives, entry) for entry in entries])
                self.assertEqual(self.baseline(step), compared)
                self.assertNotIn('since the newest checkpoint', step.markdown)
        self.assert_reads_as_v0_6_0(self.fives, 11)

    def test_results_uploaded_after_the_previous_push_listed_are_folded_in_across_pages(self):
        host, line = self.at(self.fives, 5)
        six = every(6)
        # The ninth push ends before the sixth's and the eighth's do, so its entry carries neither run.
        ninth, _ = self.push(host, line, 9, six)
        self.assertEqual(self.rolled(ninth), {self.sha(6): None, self.sha(7): None, self.sha(8): None, self.sha(9): 'run'})
        recorded = str(self.entry(host, 9)['id'])
        self.push(host, line, 6, six)
        # The eighth's rolling entry does not upload, so its results are in no rolling entry at all.
        host.upload_failures, host.uploads_before_failing = 1, 1
        self.push(host, line, 8, six)
        self.assertEqual([item['name'] for item in host.artifacts[str(fixture.FIRST_RUN + 8)]], [fixture.RESULTS])
        host.artifact_pages = lambda listed: [[item] for item in listed] or [[]]  # One entry a page.
        tenth, asked = self.push(host, line, 10, {**six, **PAGED})
        host.artifact_pages = None
        self.assertEqual(self.rolled(tenth), self.expected(range(6, 11)))
        # Each unaccounted entry once: both pushes' rolling entries and the results in neither.
        self.assertEqual(sorted(asked.downloads), sorted([self.entry(host, 9)['id'], self.entry(host, 6)['id'],
                                                          self.entry(host, 8, fixture.RESULTS)['id']]))
        # The listings go back page by page, and record the newest entry each of them held.
        self.assertGreater(len(asked.pages[fixture.ROLLING]), 1)
        self.assertGreater(len(asked.pages[fixture.RESULTS]), 1)
        self.assertEqual(tenth.rolling['rolled']['listed'], {'rolling': str(self.entry(host, 6)['id']),
                                                             'results': str(self.entry(host, 8, fixture.RESULTS)['id'])})
        self.assertIn(recorded, tenth.rolling['rolled']['accounted'])
        self.assertEqual(self.read(host, line, 10), self.read(*self.at(self.fives, 10), 10))

    def assert_carried_on(self, host, line, number, played, environment=None):
        """Base commit `number`'s push, though its previous rolling entry is unusable, saves an update that
        with the checkpoint beside it, where it has one, holds every base commit and run since the last
        checkpoint; the plugin reads what it reads where no entry was lost."""
        step, _ = self.push(host, line, number, environment)
        self.assertEqual((step.rolling['schema_version'], step.rolling['head_sha']), (2, self.sha(number)))
        listed = self.rolled(step)
        if step.pack:
            self.assertEqual(listed, {})
            runs = harness.held(step.pack)
            listed = {commit['sha']: 'run' if commit['sha'] in runs else None for commit in step.pack['commits']}
        else:
            self.assertEqual(step.rolling['rolled']['checkpoint'], None if played is self.defaults else {
                'in': 'entry', 'entry': str(self.key(self.fives, 5)), 'sha': self.sha(5),
                'committed_at': step.rolling['rolled']['checkpoint']['committed_at']})
        since = range(1 if played is self.defaults else 6, number + 1)
        self.assertEqual({sha: saved for sha, saved in listed.items() if sha in self.expected(since)}, self.expected(since))
        self.assertEqual(self.read(host, line, number), self.read(*self.at(played, number), number))
        return step

    def test_a_missing_previous_entry_is_made_up_for_from_the_checkpoint_and_the_results(self):
        for name, played, environment in (('no checkpoint yet', self.defaults, None),
                                          ('after a checkpoint', self.fives, self.FIVE)):
            with self.subTest(name):
                host, line = self.at(played, 8)
                host.artifacts[str(fixture.FIRST_RUN + 8)] = [self.entry(host, 8, fixture.RESULTS)]
                step = self.assert_carried_on(host, line, 9, played, environment)
                self.assertIsNone(step.pack)

    def test_a_corrupt_previous_entry_is_made_up_for_from_the_checkpoint_and_the_results(self):
        whole = self.fives.left[8].artifacts[fixture.ROLLING]
        cut = zipped({fixture.RUN: whole[fixture.RUN], fixture.UPDATE: whole[fixture.UPDATE][:-40]})
        for name, played, environment, damaged in (('no checkpoint yet', self.defaults, None, b'not an archive'),
                                                   ('its update cut short', self.fives, self.FIVE, cut),
                                                   ('no archive', self.fives, self.FIVE, b'not an archive')):
            with self.subTest(name):
                host, line = self.at(played, 8)
                host.archives[str(self.entry(host, 8)['id'])] = damaged
                self.assert_carried_on(host, line, 9, played, environment)

    def test_a_previous_entry_that_does_not_download_is_made_up_for_alike(self):
        host, line = self.at(self.fives, 8)
        host.refuse.append({'path': rf'/artifacts/{self.entry(host, 8)["id"]}/zip', 'status': 502, 'times': 99})
        self.assert_carried_on(host, line, 9, self.fives, self.FIVE)

    def test_a_due_push_whose_checkpoint_does_not_read_makes_up_for_it_from_the_results(self):
        host, line = self.at(self.fives, 9)
        whole = self.fives.left[5].artifacts[fixture.ROLLING]
        host.archives[str(self.entry(host, 5)['id'])] = zipped({**whole, fixture.PACK: whole[fixture.PACK][:-40]})
        tenth = self.assert_carried_on(host, line, 10, self.fives, self.FIVE)
        self.assertIsNotNone(tenth.pack, tenth.log())
        self.assertIn(f'the newest checkpoint was not read: commit {self.sha(5)}\'s budget-history-rolling: '
                      'budget-history.json does not read', tenth.markdown)

    def test_a_shallow_checkout_rolls_forward_only_from_a_checkpoint_it_holds(self):
        # Base commit 9's checkout goes back to the checkpoint at 5, or stops at 8.
        for depth, held in ((5, True), (2, False)):
            with self.subTest(depth=depth):
                host, line = self.at(self.fives, 8)
                line.make_shallow(9, depth)
                ninth, _ = self.push(host, line, 9, self.FIVE)
                if held:
                    self.assertEqual(self.rolled(ninth), self.expected(range(6, 10)))
                    self.assertEqual(self.read(*self.at(self.fives, 9), 9), self.read(host, self.line, 9))
                else:
                    self.assertEqual(set(ninth.artifacts), {fixture.RESULTS})
                    self.assertIn('no checkpoint saved: the base history was not read', ninth.log())

    def test_after_a_force_push_the_next_checkpoint_holds_only_the_branchs_commits(self):
        host, line = self.at(self.fives, 10)
        abandoned = set(line.commits[8:])
        line.replace_after(8, 2)
        # The newest entry is the abandoned checkpoint's: the push goes on from the one the branch holds.
        ninth, _ = self.push(host, line, 9, self.FIVE, run_id=2009)
        self.assertNotIn(fixture.HISTORY, ninth.artifacts)
        tenth, _ = self.push(host, line, 10, self.FIVE, run_id=2010)
        newest = tenth.pack or ninth.pack
        self.assertIsNotNone(newest, 'the rollover saves a checkpoint')
        self.assertEqual([commit['sha'] for commit in newest['commits']], line.commits[:len(newest['commits'])])
        read = self.read(host, line, 10)
        self.assertEqual(harness.held(read), [sha for number, sha in enumerate(line.commits, 1) if number != fixture.SILENT])
        self.assertFalse(abandoned & {commit['sha'] for commit in read['commits']})


class Compact(History):
    """The base history holds every commit, each push filling in what it misses."""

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
            held = harness.held(pack)
            # Every pushed commit is held, in the branch's order, after the commits filled in before it.
            self.assertEqual(held[-len(pushed):], pushed)
            self.assertEqual(held, [sha for sha in self.branch() if sha in held])
            if index == 0:
                # The newest rolling file, then the listing and nine older files: 100 old commits.
                self.assertEqual(len(held), 101)
        # The second push took in the rest within its own 10 extra requests; the third sent none.
        self.assertEqual(self.extra_requests(job), 0)
        self.assertEqual(harness.held(pack), old + pushed)
        self.assertEqual(len(pack['commits']), len(old) + len(pushed))
        for commit in pack['commits']:
            self.assertTrue(commit['summary'] and commit['author'] and commit['committed_at'], commit)
        self.assertEqual({budget['id']: budget['threshold'] for budget in pack['budgets']}, {'steady': 100.0})
        # The released command line lists that history: one row, every held commit a point of it.
        listed = self.released('history', 'list', '--unit', harness.REPOSITORY, '--json')
        [row] = listed['rows']
        self.assertEqual(row['id'], 'steady')
        self.assertEqual(row['current'], 10.0)

    def test_more_pushes_than_a_checkpoint_holds_are_carried_by_the_first_one_saved(self):
        old = self.rolling_only(204, per_file=1, results=True)
        self.host.artifact_pages = lambda listed: [listed[at:at + 50] for at in range(0, len(listed), 50)] or [[]]
        sha = self.repository.commit('the first on this release')
        merge(self.host, sha, old[-1])
        job = self.base(sha, environment={'JOURNEY_COUNTS': str(self.counts), **PAGED})
        self.assertEqual(job.exit_code, 0, job.stdout)
        pack = self.checkpoint(job)
        self.assertIsNotNone(pack, job.stdout)
        self.assertEqual(harness.held(pack), [*old, sha][-200:])
        # The five before them are one step of the budget, which counts how many measurements it holds.
        [carried] = pack['carried']
        self.assertEqual([step[6] for step in carried['steps']], [5])
        self.assertEqual(self.pack(job), pack, 'the released plugin reads it back')
        self.assertEqual(job.rows()['steady']['baseline_n'], 20)
        self.assertIn('vs last 20 commits', job.summary)

    def test_an_older_file_that_does_not_read_is_said_and_the_ones_behind_it_are_still_taken_in(self):
        old = self.rolling_only(40, per_file=10)
        [damaged] = self.host.artifacts['229']
        self.host.archives[str(damaged['id'])] = zipped({'rolling-history.json': '{"schema_version": 1, "runs": ['})
        job = self.push()
        self.assertEqual(harness.held(self.pack(job)), [*old[:20], *old[30:], job.sha])
        self.assertIn('an older rolling-history.json not taken in: its budget-results artifact: '
                      'rolling-history.json is not readable', job.markdown())

    def test_more_silent_commits_than_one_push_may_ask_about_wait_for_a_later_push(self):
        self.figures(steady=10)
        first = self.push('first')
        for index in range(12):
            self.repository.commit(f'its job saved nothing {index}')
        later = self.push('later')
        self.assertLessEqual(self.extra_requests(later), 10)
        details = section(later.markdown(), 'details')
        asked, left = (int(re.search(rf'(\d+) {words}', details)[1])
                       for words in ('missing base commit\\(s\\) stay gaps: merged_change found no pull request',
                                     'more missing base commit\\(s\\) wait for a later push'))
        self.assertEqual(asked + left, 12)
        self.assertGreater(left, 0)
        self.assertEqual(harness.held(self.pack(later)), [first.sha, later.sha])

    def test_saved_results_that_measured_another_commit_never_fill_a_gap(self):
        self.figures(steady=10)
        first, mislabelled = self.push('first'), self.push('mislabelled')
        run = json.loads(self.host.artifact_files(mislabelled.run_id)['budget-run.json'])
        self.host.artifacts[str(mislabelled.run_id)] = []
        self.host.attach(mislabelled.run_id, 'budget-results',
                         zipped({'budget-run.json': json.dumps({**run, 'head_sha': first.sha})}))
        later = self.push('later')
        self.assertIn(f'1 missing base commit(s) stay gaps: run {mislabelled.run_id}\'s budget-results artifact measured '
                      f'{first.sha} on main, not its commit on main', later.markdown())
        self.assertEqual(harness.held(self.pack(later)), [first.sha, later.sha])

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
        # Its baseline is the base's newest rolling entry, all three pushes in it: one listing, one download.
        self.assertEqual(self.host.count(r'/artifacts\?name=budget-history-rolling&'), 1)
        self.assertEqual(self.host.count(r'/artifacts\?name='), 1)
        self.assertEqual(self.host.count(r'/artifacts/\d+/zip'), 1)
        self.assertEqual(job.rows()['steady']['baseline_n'], 3)

    def test_overlapping_and_cancelled_pushes_leave_no_commit_out(self):
        self.figures(steady=10)
        first = self.push('first')
        # Two pushes overlap: the second reads the base before the first one's run uploads anything,
        # so the checkpoint it saves holds the commit before and its own, and not the first one's.
        overlapped = self.push('overlapped')
        uploaded = self.host.artifacts.pop(str(overlapped.run_id))
        racing = self.push('racing', environment={'JOURNEY_COUNTS': str(self.counts), **every(1)})
        self.host.artifacts[str(overlapped.run_id)] = uploaded
        self.assertEqual(harness.held(self.checkpoint(racing)), [first.sha, racing.sha])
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
        held = harness.held(self.pack(later))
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

    STEADY = [10.6, 9.4] + [10.0, 10.1, 10.0, 9.9] * 5

    def based(self, **extra):
        """22 base pushes: a budget whose first 2 commits vary widely and whose last 20 barely move,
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
            # The whole history's range, from all 22 commits, not the last 20's figures.
            self.assertEqual(released[budget]['baseline']['measurements'], 22)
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
        self.assertEqual(harness.held(pack), [first.sha, base.sha])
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


def example_inputs():
    """The collect-only job's action inputs exactly as the example workflow writes them, the token
    the expression names given its value."""
    workflow = yaml.safe_load(EXAMPLE.read_text())
    step = workflow['jobs']['budgets']['steps'][-1]
    inputs = {name: json.dumps(value) if isinstance(value, bool) else str(value) for name, value in step['with'].items()}
    inputs['token'] = 'real-token'
    return inputs


def example_uploads():
    """The artifact each measuring job of the example uploads its reports as."""
    workflow = yaml.safe_load(EXAMPLE.read_text())
    return [step['with']['name'] for job in workflow['jobs'].values() for step in job['steps']
            if step.get('uses', '').startswith('actions/upload-artifact@')]


class Collect(History):
    """A collect-only job runs no budget command and fails on no budget."""

    def catalog(self):
        """One budget whose saved result is over its limit, one only another job's tool can measure,
        one whose command would leave a marker file, and one nobody measures."""
        self.repository.write('budgets.yaml', budgets_yaml([
            ('would-fail', ['bash', '-c', f'{COUNT} echo \'{{"value": 500}}\' > "$ONEBUDGETSPEC_RESULT"'], {}),
            ('needs-a-tool', ['tool-only-a-test-job-has', '--measure'], {}),
            ('leaves-a-marker', ['bash', '-c', f'{COUNT} touch marker; echo \'{{"value": 3}}\' > "$ONEBUDGETSPEC_RESULT"'], {}),
            ('nobody-measures', ['tool-nobody-has'], {}),
        ]))

    def collect(self, head, base, artifacts, **options):
        """The example's collect-only job on pull request 1, its run's other jobs having uploaded
        `artifacts`, a name to its files."""
        self.next_run += 1
        for name, files in artifacts.items():
            self.host.attach(self.next_run, name, zipped(files))
        self.host.head = head
        return self.job('pull_request', head, event=event_pull_request(1, head, base), base_ref='main',
                        run_id=self.next_run, inputs=example_inputs(), **options)

    def test_the_example_job_collects_what_other_jobs_saved_and_fails_on_no_budget(self):
        self.assertEqual(example_inputs()['collect-only'], 'true')
        self.assertEqual(example_uploads(), ['budget-check-results-test', 'budget-check-results-build'])
        self.catalog()
        base = self.repository.commit('catalog')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('a change')
        test, build = example_uploads()
        saved = {test: {'test.json': check_report(check_result('would-fail', 500), check_result('leaves-a-marker', 3))},
                 build: {'build.json': check_report()}}
        job = self.collect(head, base, saved)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), [], 'no budget command started')
        self.assertFalse((self.repository.path / 'marker').exists())
        rows = job.rows()
        self.assertEqual((rows['would-fail']['verdict'], rows['would-fail']['current']), ('over', 500.0))
        self.assertEqual(rows['leaves-a-marker']['current'], 3.0)
        for budget in ('needs-a-tool', 'nobody-measures'):
            self.assertEqual(rows[budget]['unavailable'], 'no saved result was found on this run')
        log = job.logs[CONCLUDE_STEP]
        self.assertTrue(log.startswith('Budget check failed'), log)
        self.assertIn('collect-only: this job ran no budget command and no budget fails it', log)
        self.assertIn('needs-a-tool', log)
        # Nothing measured: said plainly, every budget named, and a base push saves no result.
        empty = self.collect(head, base, {})
        self.assertEqual(empty.exit_code, 0, empty.stdout)
        line = ('No budget was measured on this run, so no result is saved: no job of it handed over a figure for '
                'would-fail, needs-a-tool, leaves-a-marker, nobody-measures.')
        self.assertIn(line, empty.markdown())
        self.assertIn(line, empty.logs[CONCLUDE_STEP])
        self.repository.git('checkout', '--quiet', 'main')
        pushed = self.job('push', self.repository.commit('a base push no pull request made'), inputs=example_inputs(),
                          environment=every(1))
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        self.assertIn('No budget was measured on this run', pushed.markdown())
        self.assertIsNone(self.checkpoint(pushed))
        self.assertIn('no checkpoint saved: one is due, but this run completed no measurement', pushed.logs[CONCLUDE_STEP])
        self.assertEqual(self.executed(), [])
        self.assertFalse((self.repository.path / 'marker').exists())

    def two_workflows(self, push_workflow):
        """A pull request measured by a workflow of its own, merged, then the base push's collect-only
        job in `push_workflow`; decoy results of the same artifact name sit beside the real one."""
        self.figures(**{'pr-measured': 7, 'slow-check': (40, {'threshold': 50})})
        base = self.repository.commit('catalog')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.figures(**{'pr-measured': 8, 'slow-check': (42, {'threshold': 50})})
        earlier = self.repository.commit('an earlier head')
        self.pull_request(earlier, base, workflow=41)
        self.figures(**{'pr-measured': 9, 'slow-check': (44, {'threshold': 50})})
        head = self.repository.commit('the last head')
        pull = self.pull_request(head, base, workflow=41)
        self.assertEqual(pull.exit_code, 0, pull.stdout)
        figures = json.loads(self.host.artifact_files(pull.run_id)['budget-run.json'])
        # Decoys at the last head: a push run of the branch, and another pull request's run.
        decoy = zipped({'budget-run.json': json.dumps({**figures, 'run_id': '1'})})
        self.host.add_run(7001, head, branch='feature', event='push', minute=1001)
        self.host.attach(7001, 'budget-results', decoy)
        other = self.repository.commit('another pull request')
        self.host.add_run(7002, other, branch='other', event='pull_request', minute=1002)
        self.host.attach(7002, 'budget-results', decoy)
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'feature')
        merge = self.repository.commit('squash')
        self.host.merge_pull_request(merge, head)
        self.host.clear_requests()
        pushed = self.job('push', merge, inputs=example_inputs(), workflow=push_workflow)
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        self.assertEqual(self.executed(), [], 'the push started no budget command')
        return figures, pull, pushed

    def assert_exact_figures(self, figures, pushed):
        saved = pushed.saved('budget-run.json')['results']['results']
        wanted = {result['id']: result for result in figures['results']['results']}
        for result in saved:
            self.assertEqual({key: result[key] for key in ('actual', 'verdict', 'started_at', 'ended_at')},
                             {key: wanted[result['id']][key] for key in ('actual', 'verdict', 'started_at', 'ended_at')})
        self.assertEqual(sorted(result['id'] for result in saved), ['pr-measured', 'slow-check'])
        pack = self.pack(pushed)
        [run] = [run for run in pack['runs'] if pack['commits'][run['commit']]['sha'] == pushed.sha]
        values = {pack['budgets'][index]['id']: value for index, value, *_ in run['results']}
        self.assertEqual(values, {'pr-measured': 9.0, 'slow-check': 44.0})

    def test_a_push_only_workflow_saves_the_merged_pull_requests_exact_figures(self):
        figures, pull, pushed = self.two_workflows(push_workflow=42)
        self.assertEqual(pull.workflow, 41)
        self.assert_exact_figures(figures, pushed)
        self.assertIn(f"2 rows are the figures of merged pull request #1's run {pull.run_id}", pushed.markdown())
        # The next pull request reads its baseline from that history.
        self.repository.git('checkout', '--quiet', '-b', 'next')
        self.figures(**{'pr-measured': 9, 'slow-check': (44, {'threshold': 50})})
        later = self.pull_request(self.repository.commit('the next change'), pushed.sha, workflow=41)
        self.assertEqual(later.rows()['pr-measured']['baseline_n'], 1)
        self.assertEqual(later.saved('comparison-input.json')['baseline'][0]['head_sha'], pushed.sha)

    def test_one_workflow_for_both_events_saves_the_same_files(self):
        figures, _, pushed = self.two_workflows(push_workflow=41)
        self.assert_exact_figures(figures, pushed)


class Handed(History):
    """Every report a job of the run saved reaches the results, whatever its job did."""

    def released_check(self, report, *budgets):
        """The released `onebudgetspec check --save-results` of `budgets` in the checkout."""
        arguments = [str(harness.released_core()), 'check', 'budgets.yaml', '--save-results', str(report)]
        for budget in budgets:
            arguments += ['--id', budget]
        answer = harness.bounded_run(arguments, cwd=self.repository.path, capture_output=True, text=True,
                                     env={**os.environ, 'JOURNEY_COUNTS': str(self.counts)})
        return answer.returncode, json.loads(report.read_text())

    def test_reports_from_several_jobs_reach_the_results_with_their_values(self):
        sampled = ('{\\"value\\": 6, \\"samples\\": [5, 6, 7], \\"measured_at\\": \\"2026-11-02T03:04:05Z\\", '
                   '\\"link\\": {\\"url\\": \\"https://ci.example/run/9\\", \\"label\\": \\"run\\"}}')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('passes', ['bash', '-c', f'{COUNT} echo "{sampled}" > "$ONEBUDGETSPEC_RESULT"'], {}),
            ('over', value_of('over'), {'threshold': 10}),
            ('cached', value_of('cached'), {}),
            ('pair-a', value_of('pair-a'), {}),
            ('pair-b', value_of('pair-b'), {}),
            ('pr-only', value_of('pr-only'), {}),
            ('nobody', ['tool-nobody-has'], {}),
        ]))
        for budget, figure in {'over': 30, 'cached': 4, 'pair-a': 1, 'pair-b': 2, 'pr-only': 5}.items():
            self.repository.write(f'values/{budget}', f'{figure}\n')
        base = self.repository.commit('catalog')
        reports = Path(self.home) / 'reports'
        reports.mkdir()
        # A build cache restores the report an earlier run saved: measured before this head existed.
        _, cached = self.released_check(reports / 'cached.json', 'cached')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        subprocess.run(['sleep', '1.1'], check=True)
        head = self.repository.commit('a change')
        self.reset_counts()
        passed, passing = self.released_check(reports / 'passes.json', 'passes')
        failed, overrun = self.released_check(reports / 'over.json', 'over')
        _, pair_a = self.released_check(reports / 'pair-a.json', 'pair-a')
        _, pair_b = self.released_check(reports / 'pair-b.json', 'pair-b')
        _, pr_only = self.released_check(reports / 'pr-only.json', 'pr-only')
        self.assertEqual((passed, failed), (0, 1), 'one check passed, one failed its job')
        self.assertEqual(sorted(self.executed()), ['over', 'pair-a', 'pair-b', 'passes', 'pr-only'])
        handed = {
            'budget-check-results-test': {'passes.json': json.dumps(passing), 'pr-only.json': json.dumps(pr_only)},
            'budget-check-results-lint': {'over.json': json.dumps(overrun)},
            'budget-check-results-build': {'cached.json': json.dumps(cached)},
            'budget-check-results-both': {'a.json': json.dumps(pair_a), 'b.json': json.dumps(pair_b)},
        }
        self.next_run += 1
        for name, files in handed.items():
            self.host.attach(self.next_run, name, zipped(files))
        self.host.head = head
        job = self.job('pull_request', head, event=event_pull_request(1, head, base), base_ref='main',
                       run_id=self.next_run, inputs=example_inputs())
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), [], 'the cached report\'s command ran no more, nor any other')
        saved = {result['id']: result for result in json.loads(self.host.artifact_files(job.run_id)['budget-run.json'])['results']['results']}
        originals = {result['id']: result for report in (passing, overrun, cached, pair_a, pair_b, pr_only)
                     for result in report['results']}
        self.assertEqual(sorted(saved), sorted(originals))
        for budget, original in originals.items():
            for key in ('actual', 'verdict', 'started_at', 'ended_at', 'samples', 'measured_at', 'link'):
                self.assertEqual(saved[budget].get(key), original.get(key), (budget, key))
        self.assertEqual(saved['passes']['samples'], [5.0, 6.0, 7.0])
        self.assertEqual(saved['over']['verdict'], 'over')
        notes = {note['id']: note['note'] for note in job.saved('budget-run.json')['result_notes']}
        self.assertEqual(list(notes), ['cached'])
        self.assertTrue(notes['cached'].startswith('replayed from cache'))
        self.assertNotIn('nobody', saved)
        reason = 'no saved result was found on this run'
        self.assertEqual(job.rows()['nobody']['unavailable'], reason)
        self.assertIn(f'nobody: {reason}', job.logs[CONCLUDE_STEP])
        details = section(self.host.comments[-1]['body'], 'details')
        self.assertIn('nobody', action_journeys.listed(details, 'Not measured on this run'))
        self.assertEqual(action_journeys.listed(details, 'Why some figures are missing')['nobody'], reason)
        # The base push after the merge saves those same figures, and names the budget still unmeasured.
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'feature')
        merge = self.repository.commit('squash')
        self.host.merge_pull_request(merge, head)
        pushed = self.job('push', merge, inputs=example_inputs())
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        self.assertEqual(self.executed(), [])
        kept = {result['id']: result for result in pushed.saved('budget-run.json')['results']['results']}
        for budget, original in originals.items():
            self.assertEqual((kept[budget]['actual'], kept[budget]['verdict'], kept[budget]['ended_at']),
                             (original['actual'], original['verdict'], original['ended_at']), budget)
        self.assertEqual(kept['pr-only']['actual'], 5.0)
        self.assertEqual(pushed.rows()['nobody']['unavailable'], 'not measured: this collect-only job runs no budget '
                         'command, and the merged pull request\'s run holds no figure for it')
        self.assertIn('nobody', [run['id'] for run in pushed.saved('budget-run.json')['unavailable']])



# What onebudgetspec reads one saved file up to, and what it writes the compact file toward.
READER_LIMIT = 64_000_000
# One step of a job over thousands of budgets: onebudgetspec reads, judges and packs a history of
# millions of results, which takes minutes in the instrumented build the merge path measures.
SCALE_SECONDS = 1800
# What each budget of the scale journeys declares, as a real catalog's do: a description saying what
# it measures and the command a test job runs, which the runner here does not have.
DECLARED = {
    'description': 'Gzipped bytes of one route\'s JavaScript bundle, as the production build emits it for the '
                   'route this budget names; a test job measures it after the build and saves its report.',
    'command': ['tool-a-test-job-has', 'measure-route-bundle', '--gzip', '--from', 'dist/routes'],
}
# The phrase for each kind of thing a compact file counts in `dropped`, as `pack_append` says it.
LEFT_OUT = {
    'links': r'the links of (\d+) results? in the oldest runs',
    'runs': r'the (\d+ )?oldest runs?, whose results joined the earlier history',
    'steps': r'(\d+) older steps? of budgets that are not worse',
    'budgets': r'the earlier history of (\d+) budgets? that (?:is|are) (?:not|still) worse',
}


class Scale(History):
    """A base history at thousands of budgets stays readable, and says what it left out."""

    def scaled(self, budgets, link_bytes=0):
        """`budgets` budgets only a test job's tool can measure, 199 base commits, and the compact
        file a base branch of that size saved at the last of them, its runs measuring every budget."""
        catalog = yaml.safe_load(budgets_yaml([
            # Each its own list: one shared would be written as an alias, which onebudgetspec refuses.
            (f'budget-{index:05}', list(DECLARED['command']), {'threshold': 1000}) for index in range(budgets)]))
        for budget in catalog['budgets']:
            budget['description'] = DECLARED['description']
        self.repository.write('budgets.yaml', yaml.safe_dump(catalog))
        for index in range(199):
            self.repository.commit(f'base {index}')
        log = self.repository.git('log', '--first-parent', '--reverse', '--format=%H%x1f%s%x1f%an%x1f%cI', 'main')
        commits = [dict(zip(('sha', 'summary', 'author', 'committed_at'), line.split('\x1f'))) for line in log.splitlines()]
        previous = self.home / 'previous.json'
        request = {'repository': harness.REPOSITORY, 'base_ref': 'main', 'budgets': budgets, 'link_bytes': link_bytes,
                   'last_run': 1399, 'output': str(previous), 'commits': commits, **DECLARED}
        writer = os.environ["JOURNEY_PACK"]
        written = subprocess.run([writer], input=json.dumps(request), capture_output=True, text=True, timeout=900, check=False)
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertLess(int(written.stdout), READER_LIMIT, 'a reader takes the file before')
        self.host.add_run(1399, commits[-1]['sha'], minute=1399)
        self.host.attach(1399, HISTORY, zipped({PACK: previous.read_bytes()}))
        return commits[-1]['sha']

    def handed(self, budgets, value, link_bytes=0):
        """Every budget's figure as a test job of the run saved it."""
        results = []
        for index in range(budgets):
            result = check_result(f'budget-{index:05}', value, threshold=1000)
            if link_bytes:
                result['link'] = {'url': f'https://ci.example/handed/{index}/' + 'y' * link_bytes, 'label': 'run'}
            results.append(result)
        return {'budget-check-results-test': {'test.json': check_report(*results)}}

    def merged(self, base, budgets, value, link_bytes=0):
        """A pull request collecting its test job's figures, squashed onto main: its job and the merge."""
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('a change')
        pull = Collect.collect(self, head, base, self.handed(budgets, value, link_bytes), seconds=SCALE_SECONDS)
        self.assertEqual(pull.exit_code, 0, pull.stdout)
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'feature')
        merge = self.repository.commit('squash')
        self.host.merge_pull_request(merge, head)
        return pull, merge

    def test_five_thousand_budgets_keep_a_readable_history_and_a_baseline(self):
        base = self.scaled(5000)
        pull, merge = self.merged(base, 5000, 10.1)
        # The pull request read its baseline from the 199-commit file.
        judged = pull.saved('comparison-report.json')['analysis']['budgets']
        self.assertEqual(len(judged), 5000)
        self.assertEqual({budget['baseline']['measurements'] for budget in judged}, {199})
        self.assertEqual(pull.rows()['budget-00000']['baseline_n'], 20)
        pushed = self.job('push', merge, inputs=example_inputs(), seconds=SCALE_SECONDS, environment=every(1))
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        files = self.host.artifact_files(pushed.run_id, ROLLING)
        self.assertLess(len(files[PACK]), READER_LIMIT)
        pack = json.loads(files[PACK])
        self.assertEqual(len(pack['runs']), 200)
        self.assertEqual(harness.held(pack)[-1], merge)
        self.assertNotIn('dropped', pack)
        # The released command line reads it, and the next pull request takes its baseline from it.
        listed = self.released('history', 'list', '--unit', harness.REPOSITORY, '--json', '--limit', '3')
        self.assertEqual(len(listed['rows']), 3)
        self.repository.git('checkout', '--quiet', '-b', 'next')
        later = Collect.collect(self, self.repository.commit('the next change'), merge, self.handed(5000, 10.0),
                                seconds=SCALE_SECONDS)
        self.assertEqual({budget['baseline']['measurements'] for budget in
                          later.saved('comparison-report.json')['analysis']['budgets']}, {200})

    def test_a_compact_file_that_must_leave_something_out_says_what_and_still_reads(self):
        base = self.scaled(1000, link_bytes=232)
        _, merge = self.merged(base, 1000, 10.1, link_bytes=2000)
        pushed = self.job('push', merge, inputs=example_inputs(), seconds=SCALE_SECONDS, environment=every(1))
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        pack = json.loads(self.host.artifact_files(pushed.run_id, ROLLING)[PACK])
        dropped = {kind: count for kind, count in pack['dropped'].items() if count}
        self.assertTrue(dropped, 'the file had to leave something out')
        # The job log names each kind it left out with its number, as the saved file counts them.
        lines = [line for line in pushed.logs[CONCLUDE_STEP].splitlines() if line.startswith('Left out for size: ')]
        self.assertEqual(len(lines), len(dropped), lines)
        for kind, count in dropped.items():
            [line] = [line for line in lines if re.search(LEFT_OUT[kind], line)]
            said = re.search(LEFT_OUT[kind], line)[1]
            self.assertEqual(int(said) if said and said.strip() else 1, count, line)
        self.assertIn(lines[0], pushed.markdown())
        listed = self.released('history', 'list', '--unit', harness.REPOSITORY, '--json', '--limit', '1')
        self.assertEqual(len(listed['rows']), 1)


class Direct(History):
    """The direct tool takes the same new flags, and refuses what cannot work."""

    def report(self, tools, *arguments, mode='base', saved='none'):
        """The installed driver's `report` for a base push, or another `mode`, reading the saved
        history `saved`, by default one that is not there."""
        return harness.bounded_run(
            [str(tools / 'onebudgetspec-github-action'), 'report', '--repo', harness.REPOSITORY, '--base-ref', 'main',
             '--mode', mode, '--saved-history', str(self.home / saved), *arguments],
            cwd=self.repository.path, capture_output=True, text=True,
            env={**action_journeys.clean_environment(), 'JOURNEY_COUNTS': str(self.counts),
                 'PATH': f'{tools}:{os.environ["PATH"]}'})

    def test_history_out_receives_the_compact_file_and_bad_flags_are_refused(self):
        self.figures(steady=10)
        tools = self.push().temp / 'onebudgetspec-action/tools'
        self.repository.commit('a local commit')
        history = self.home / 'history'
        saved = self.report(tools, '--out', str(self.home / 'out'), '--history-out', str(history))
        self.assertEqual(saved.returncode, 0, saved.stderr)
        pack = json.loads((history / PACK).read_text())
        self.assertEqual(harness.held(pack), [self.repository.git('rev-parse', 'HEAD')])
        self.assertNotIn(PACK, os.listdir(self.home / 'out'))
        # The file one run saved is the history the next continues from.
        earlier, local = self.repository.git('rev-parse', 'HEAD'), self.home / 'local.json'
        local.write_bytes((history / PACK).read_bytes())
        self.repository.commit('another local commit')
        continued = self.report(tools, '--out', str(self.home / 'out'), '--history-out', str(history), saved=local.name)
        self.assertEqual(continued.returncode, 0, continued.stderr)
        self.assertEqual(harness.held(json.loads((history / PACK).read_text())),
                         [earlier, self.repository.git('rev-parse', 'HEAD')])
        # Without --history-out a base run saves no compact file, and an earlier one is never left.
        bare = self.report(tools, '--out', str(self.home / 'bare'))
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertFalse(list((self.home / 'bare').rglob(PACK)))
        (history / PACK).write_text('stale')
        read_only = self.report(tools, '--out', str(self.home / 'again'), '--history-out', str(history), mode='read-only')
        self.assertEqual(read_only.returncode, 0, read_only.stderr)
        self.assertFalse((history / PACK).exists(), 'a run that saves none leaves no earlier one to upload')
        blocked = self.home / 'blocked'
        blocked.write_text('a file, not a directory')
        answer = self.report(tools, '--out', str(self.home / 'o1'), '--history-out', str(blocked))
        self.assertEqual(answer.returncode, 1)
        self.assertIn('choose a writable --history-out', answer.stderr)
        for arguments, said in ((['--history-artifact-name', 'budget-results'], 'must differ from --artifact-name'),
                                (['--history-artifact-name', ROLLING], f'must not be {ROLLING}'),
                                (['--artifact-name', ROLLING], f'must not be {ROLLING}'),
                                (['--history-out', str(self.home / 'o2' / 'inside')], '--history-out lies inside --out'),
                                (['--history-artifact-name', ' '], '--history-artifact-name must not be blank'),
                                (['--collect-only', 'perhaps'], 'unsupported arguments')):
            answer = self.report(tools, '--out', str(self.home / 'o2'), *arguments)
            self.assertEqual(answer.returncode, 2, arguments)
            self.assertIn(said, answer.stderr)
        self.assertEqual(self.executed(), ['steady'] * 5, 'only the runs that were not refused measured')

    def test_settings_onebudgetspec_refuses_are_the_ordinary_refusal(self):
        # As onebudgetspec's own commands refuse them: nothing is measured or judged, and exit 2.
        self.repository.write('onebudgetspec.yaml', 'analysis:\n  confidence: 2\n')
        self.figures(steady=10)
        job = self.base(self.repository.commit('an invalid project file'))
        self.assertEqual(job.exit_code, 2, job.stdout)
        [line] = job.logs[CONCLUDE_STEP].splitlines()
        self.assertTrue(line.startswith('No budget verdict: the report stopped: '), line)
        self.assertIn('analysis.confidence', line)
        self.assertEqual(self.executed(), [])
        self.assertIsNone(self.checkpoint(job))

V041 = Path(__file__).resolve().parent / 'fixtures/v0.4.1'


class Release041(unittest.TestCase):
    """A workflow written for release 0.4.1, `fixtures/v0.4.1/budget-report.yml` as that release's
    example wrote it, runs unedited on this release as it ran there, recorded in `journey.json`."""

    def test_its_workflow_runs_unedited_with_the_same_verdicts_comment_and_artifact(self):
        import fixture_repository
        released = json.loads((V041 / 'journey.json').read_text())
        workflow = yaml.safe_load((V041 / 'budget-report.yml').read_text())
        action = yaml.safe_load((harness.ROOT / 'action.yml').read_text())
        self.assertLessEqual(set(workflow['jobs']['budgets']['steps'][-1]['with']), set(action['inputs']))
        journey = fixture_repository.run(harness, fixture_repository.workflow_inputs(V041 / 'budget-report.yml'))
        self.assertEqual([job['name'] for job in journey['jobs']], [job['name'] for job in released['jobs']])
        for job, then in zip(journey['jobs'], released['jobs']):
            with self.subTest(job=job['name']):
                self.assertEqual(job['exit_code'], then['exit_code'])
                self.assertEqual({budget: row['verdict'] for budget, row in job['rows'].items()},
                                 {budget: row['verdict'] for budget, row in then['rows'].items()})
                # Uploaded under the name the workflow reads it by, holding what 0.4.1's held but its
                # rolling file, which no base push saves any more.
                self.assertLessEqual(set(then['artifact_files']) - {'rolling-history.json'}, set(job['artifact_files']))
                # A capture keeps the last base push's comment field alone, and a base push posts none.
                if 'comment' in then:
                    self.assertEqual(job['comment'] is not None, then['comment'] is not None)


if __name__ == '__main__':
    unittest.main(verbosity=1)
