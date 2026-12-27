"""The action's real entry point, end to end: action.yml's steps, the installed driver, plugin,
core and onevcs. Only the GitHub service, release host and package index are doubled."""
import contextlib
import email.utils
import http.server
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/action-harness'))
import jsonschema
import yaml

import fixture_repository
import harness
from harness import Host, Job, Repository, budgets_yaml, check_report, check_result, event_pull_request, zipped

COUNT = 'echo "$ONEBUDGETSPEC_BUDGET_ID" >> "$JOURNEY_COUNTS";'


def reported(value, before=''):
    """A reported command that counts its own execution and writes `value`."""
    return ['bash', '-c', f'{COUNT}{before} echo "{{\\"value\\": {value}}}" > "$ONEBUDGETSPEC_RESULT"']


def from_data(before=''):
    """The same, reading its figure from the checkout, so a change moves the value, not the scope."""
    return reported('$(cat "values-$ONEBUDGETSPEC_BUDGET_ID")', before)


READS_REST = 'gh api repos/owner/repo/commits/main > /dev/null || exit 1;'
API_METRIC = 'report-github-api-requests-per-run'
OWN = ['onebudgetspec-github-action', 'telemetry', '--metric', 'report-command-seconds', '--input', '.telemetry/report-job.json']

# Where each part of the core's comment layout opens; each closes at its next `</details>`.
SECTIONS = {'attention': '<details open><summary><b>Needs attention', 'within': '<details><summary><b>Within budget',
            'details': '<details><summary>Details</summary>', 'earlier': '<details><summary>Flags on earlier heads'}


def section(body, name):
    """One collapsible part of a posted comment, or None when the comment has none."""
    start = body.find(SECTIONS[name])
    return None if start < 0 else body[start:body.index('</details>', start)]


def table_rows(text):
    """A section's table rows: each budget's name, then its cells."""
    rows = {}
    for line in (text or '').splitlines():
        if line.startswith('| **'):
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            rows[cells[0].strip('*')] = cells[1:]
    return rows


def listed(text, heading):
    """The `- names: text` bullets under one bold heading of the Details section, by name."""
    if not text or f'**{heading}' not in text:
        return {}
    block = text.split(f'**{heading}', 1)[1].split('\n\n', 2)[1]
    items = {}
    for line in block.splitlines():
        if line.startswith('- '):
            names, said = line[2:].split(': ', 1)
            items.update({name: said for name in names.split(', ')})
    return items


def placements(body, budget):
    """Every place the report part of a comment shows `budget` as a row, as (section, text)."""
    found = [(name, cells) for name in ('attention', 'within') for row, cells in table_rows(section(body, name)).items()
             if row == budget]
    unmeasured = listed(section(body, 'details'), 'Not measured on this run')
    return found + ([('not-measured', unmeasured[budget])] if budget in unmeasured else [])


def figure(value):
    """A figure as the core's layout writes it: grouped whole from 100, one decimal from 10, else two."""
    return f'{value:,.0f}' if abs(value) >= 100 else f'{value:.1f}' if abs(value) >= 10 else f'{value:.2f}'


def with_the_actions_additions(core, saved_diagnostics):
    """The core CLI's own report with only what the action adds to its data: its own diagnostics,
    after the core's (all of the saved ones past the core's count), and a row's no-saved-result
    reason cut to the words that claim no cause."""
    rows = [{**row, 'unavailable': NO_SAVED} if (row.get('unavailable') or '').startswith(NO_SAVED) else row
            for row in core['rows']]
    return {**core, 'rows': rows, 'diagnostics': core['diagnostics'] + saved_diagnostics[len(core['diagnostics']):]}


def history_block(body):
    """The hidden history a standing comment carries."""
    start = '<!-- onebudgetspec-history\n'
    return json.loads(body[body.index(start) + len(start):body.rindex('\n-->')])


# Why a base push that measured nothing saves no checkpoint.
UNMEASURED = 'one is due, but this run completed no measurement; the next base push saves it'


class Journey(unittest.TestCase):
    maxDiff = None
    def setUp(self):
        self.host = Host()
        self.addCleanup(self.host.close)
        self.repository = Repository()
        self.addCleanup(self.repository.close)
        self.counts_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.counts_directory.cleanup)
        self.counts = Path(self.counts_directory.name) / 'counts'
        self.next_run = 1000
        # Trees discovery must skip: both would make `list` refuse the whole catalog.
        self.repository.write('tests/fixtures/budgets.yaml', 'not: a budgets file\n')
        self.repository.write('conformance/case/budgets.yaml', 'not: a budgets file\n')

    def catalog(self, requests=7, bundle=500, enforced=10, shadow=50):
        """Budgets with different units and commands, one with no runner tool, one report-only."""
        figures = {'requests-read': requests, 'bundle-bytes': bundle, 'coverage-percent': 90,
                   'enforced-limit': enforced, 'shadow-limit': shadow}
        for budget, figure in figures.items():
            self.repository.write(f'values-{budget}', f'{figure}\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('requests-read', from_data(READS_REST), {'unit': 'requests', 'threshold': 100}),
            ('bundle-bytes', from_data(), {'unit': 'bytes', 'threshold': 1000}),
            ('coverage-percent', from_data(), {'unit': 'percent', 'direction': 'min', 'threshold': 80}),
            ('walltime', ['bash', '-c', COUNT], {'measure': 'elapsed', 'unit': 'seconds', 'threshold': 60}),
            ('enforced-limit', from_data(), {'threshold': 40}),
            ('shadow-limit', from_data(), {'threshold': 40, 'labels': ['provisional']}),
            ('needs-a-tool', ['no-such-tool-on-this-runner', '--measure'], {'labels': ['ci-report']}),
            ('needs-predecessor', ['cat', '.telemetry/predecessor.json'], {}),
        ]))
        self.repository.write('.github/reporting/budgets.yaml', budgets_yaml([
            ('job-seconds', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['ci-report']}),
        ]))

    def job(self, event_name, sha, **options):
        self.next_run += 1
        options.setdefault('run_id', self.next_run)
        options.setdefault('inputs', {'token': 'real-token', 'enforcement-exclude-labels': 'provisional'})
        options.setdefault('environment', {'JOURNEY_COUNTS': str(self.counts)})
        job = Job(self.host, self.repository, event_name, sha, **options)
        self.addCleanup(job.close)
        self.reset_counts()
        return job.run()

    def base(self, sha=None, **options):
        return self.job('push', sha or self.repository.commit('base'), **options)

    def pull_request(self, head, base, **options):
        self.host.head = head
        event = event_pull_request(1, head, base, **{k: options.pop(k) for k in ('head_repository', 'draft') if k in options})
        return self.job('pull_request', head, event=event, base_ref='main', **options)

    def checkpointing(self):
        """The environment under which every base push has a checkpoint due."""
        return {'JOURNEY_COUNTS': str(self.counts), 'ONEBUDGETSPEC_CHECKPOINTS__EVERY': '1'}

    def reset_counts(self):
        self.counts.unlink(missing_ok=True)

    def executed(self):
        return sorted(self.counts.read_text().split()) if self.counts.exists() else []

    def assert_saved_results(self, job):
        files = self.host.artifact_files(job.run_id)
        self.assertIsNotNone(files, job.stdout)
        for name in ('budget-run.json', 'comparison-input.json', 'comparison-report.json', 'report.md', 'report-job.json'):
            self.assertIn(name, files)
        self.assertFalse([name for name in files if name.startswith('.')], 'state is not uploaded')
        return files

    def run_of(self, job):
        """The `budget-run.json` a job uploaded."""
        return json.loads(self.host.artifact_files(job.run_id)['budget-run.json'])

    def history_after(self, job):
        """The compact history every read after a base push's job gives."""
        return json.loads(harness.base_history(self.host, self.repository, job.sha)[0])

    def assert_no_checkpoint(self, job, why):
        """A base push that uploaded no history artifact, its report saying why."""
        self.assertIsNone(self.host.artifact_files(job.run_id, 'budget-history'))
        self.assertIn(f'no checkpoint saved: {why}', job.markdown())


class Lifecycle(Journey):
    def test_pull_request_report_from_a_real_base_history(self):
        self.catalog(enforced=10)
        self.repository.commit('catalog')
        for _ in range(6):
            base = self.base()
        # Base pushes save the same result format and post nothing.
        self.assertEqual(base.exit_code, 0, base.stdout)
        self.assertEqual(self.host.comments, [])
        files = self.assert_saved_results(base)
        held = harness.held(self.history_after(base))
        self.assertEqual((len(held), held[-1]), (6, base.sha))
        self.assertEqual(json.loads(files['history-update.json'])['filled'], [])

        base_sha = base.sha
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.catalog(requests=20, enforced=99, shadow=70)
        head = self.repository.commit('a change that regresses')
        job = self.pull_request(head, base_sha, draft=True)

        # Both events save the identical format.
        self.assertEqual(set(job.saved('budget-run.json')), set(json.loads(files['budget-run.json'])))
        # A draft on the same path: every runnable budget ran exactly once, unlabelled ones too.
        self.assertEqual(self.executed(), sorted(
            ['requests-read', 'bundle-bytes', 'coverage-percent', 'walltime', 'enforced-limit', 'shadow-limit']))
        # The enforced overrun is the ordinary failing exit; the report-only one adds nothing.
        self.assertEqual(job.exit_code, 1, job.stdout)
        rows = job.rows()
        self.assertEqual(set(rows), {'requests-read', 'bundle-bytes', 'coverage-percent', 'walltime', 'enforced-limit',
                                     'shadow-limit', 'needs-a-tool', 'needs-predecessor', 'job-seconds'})
        self.assertEqual(rows['requests-read']['current'], 20.0)
        self.assertEqual(rows['requests-read']['baseline_n'], 6)
        self.assertEqual(rows['bundle-bytes']['unit'], 'bytes')
        self.assertEqual(rows['coverage-percent']['direction'], 'min')
        self.assertEqual(rows['enforced-limit']['verdict'], 'over')
        self.assertEqual(rows['shadow-limit']['verdict'], 'over')
        self.assertTrue(rows['shadow-limit']['flag'], rows['shadow-limit'])
        self.assertTrue(rows['requests-read']['flag'])
        self.assertIn('no-such-tool-on-this-runner', rows['needs-a-tool']['unavailable'])
        self.assertIn('.telemetry/predecessor.json', rows['needs-predecessor']['unavailable'])
        verdicts = [row.get('verdict') for row in job.saved('comparison-report.json')['rows']]
        self.assertEqual(verdicts[:2], ['over', 'over'], 'failed rows lead')

        # The one comment leads with what needs attention; a report-only row says so with its flag kept.
        self.assertEqual(len(self.host.comments), 1)
        body = self.host.comments[0]['body']
        attention = table_rows(section(body, 'attention'))
        self.assertEqual(attention['enforced-limit'][1], 'Over limit · outside expected range')
        self.assertEqual(attention['shadow-limit'][1], 'Over limit · outside expected range (report-only)')
        self.assertEqual(attention['requests-read'][1], 'Outside expected range')
        # The own row holds its figure on the comment, the same as the saved artifact; its seconds can
        # move a standard deviation against the base runs', which flags it and never fails it.
        [(place, cells)] = placements(body, 'job-seconds')
        self.assertIn(place, ('within', 'attention'), body)
        self.assertTrue(place == 'within' or cells[1].startswith('Flagged'), cells)
        self.assertNotIn('job-seconds', listed(section(body, 'details'), 'Why some figures are missing'))
        saved = json.loads(self.host.artifact_files(job.run_id)['budget-run.json'])
        own = next(result for result in saved['results']['results'] if result['id'] == 'job-seconds')
        self.assertEqual(own['verdict'], 'within')
        self.assertLess(own['actual'], 120)
        self.assertTrue(cells[0].startswith(f'{figure(own["actual"])} seconds<br>'), cells)
        self.assertFalse([row for row in saved['unavailable'] if row['id'] == 'job-seconds'])
        self.assertEqual(saved['enforcement_exclude_labels'], ['provisional'])
        # A pull request never writes the base history.
        self.assertIsNone(self.host.artifact_files(job.run_id, 'budget-history'))
        self.assertNotIn('history-update.json', self.host.artifact_files(job.run_id))
        self.assertEqual(job.outcomes['final-upload'], 'success')
        main = json.loads(self.host.artifact_files(job.run_id, 'budget-results-main')['budget-run.json'])
        self.assertFalse([r for r in main['results']['results'] if r['id'] == 'job-seconds'],
                         'the main upload precedes the own verdict, and stays immutable')

        # Another head updates that comment and retains the first head's flags.
        self.catalog(requests=7, enforced=10, shadow=70)
        second = self.repository.commit('a fix')
        self.host.clear_requests()
        update = self.pull_request(second, base_sha)
        self.assertEqual(update.exit_code, 0, update.stdout)
        self.assertEqual(len(self.host.comments), 1)
        body = self.host.comments[0]['body']
        self.assertIn(f'head: {second}', section(body, 'details'))
        earlier = section(body, 'earlier')
        self.assertIn(head, earlier)
        self.assertIn('- budgets.yaml/requests-read: constant-baseline-change', earlier,
                      f'the first head keeps its flag, folded, after the second fixed it: {body}')

        # An identical rerun neither duplicates the comment nor its head's entry.
        rerun = self.pull_request(second, base_sha, run_id=update.run_id, attempt=2)
        self.assertEqual(rerun.exit_code, 0)
        self.assertEqual(len(self.host.comments), 1)
        heads = [entry['head_sha'] for entry in history_block(self.host.comments[0]['body'])['entries']]
        self.assertEqual(heads, [head, second], 'one entry per head, however many attempts')

        # The saved input reproduces this report offline through the direct tool.
        with tempfile.TemporaryDirectory() as directory:
            saved_input = Path(directory) / 'comparison-input.json'
            saved_input.write_bytes(self.host.artifact_files(update.run_id)['comparison-input.json'])
            reproduced = harness.bounded_run(
                [str(update.temp / 'onebudgetspec-action/tools/onebudgetspec-github-action'), 'reproduce',
                 '--input', str(saved_input), '--json'],
                capture_output=True, text=True, check=False, cwd=directory, env=clean_environment())
            self.assertEqual(reproduced.returncode, 0, reproduced.stderr)
            rows = {row['id']: row for row in json.loads(reproduced.stdout)['rows']}
            self.assertEqual(rows, {row['id']: row for row in json.loads(
                self.host.artifact_files(update.run_id)['comparison-report.json'])['rows']})
            self.assertEqual(rows['shadow-limit']['verdict'], 'over')

    def test_an_actions_token_keeps_one_comment_across_heads(self):
        self.host.actions_bot()
        self.repository.write('budgets.yaml', budgets_yaml([('figure', from_data(), {})]))
        self.repository.write('values-figure', '11\n')
        base = self.repository.commit('catalog')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.repository.write('values-figure', '22\n')
        first = self.repository.commit('first head')
        self.pull_request(first, base)
        self.assertEqual(len(self.host.comments), 1)
        self.assertIn(f'head: {first}', self.host.comments[0]['body'])

        self.repository.write('values-figure', '33\n')
        second = self.repository.commit('second head')
        job = self.pull_request(second, base)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertNotIn('report not delivered', job.markdown())
        [comment] = self.host.comments
        self.assertIn(f'head: {second}', comment['body'])
        self.assertNotIn(f'head: {first}', comment['body'])
        self.assertEqual(placements(comment['body'], 'figure'), [('within', ['33.0 count<br>baseline 0/5<br>No expected range'])])
        self.assertEqual(self.host.count(r'/issues/1/comments$'), 1, 'only the first run creates')

    def test_enforced_error_keeps_its_exit_and_its_completed_results(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('fine', reported(1), {}),
            ('broken', ['bash', '-c', f'{COUNT} exit 9'], {}),
        ]))
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 3, job.stdout)
        results = {r['id']: r for r in self.run_of(job)['results']['results']}
        self.assertEqual(results['fine']['actual'], 1.0)
        self.assertEqual(results['broken']['verdict'], 'error')

    def test_report_only_partition_runs_each_command_once(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('enforced-a', reported(1), {}),
            ('enforced-b', reported(500), {}),
            ('shadow', reported(500), {'labels': ['provisional']}),
        ]))
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(self.executed(), ['enforced-a', 'enforced-b', 'shadow'])
        self.assertEqual(job.exit_code, 1, 'enforced-b is over; shadow alone would not fail')
        saved = job.saved('budget-run.json')
        self.assertEqual({r['id']: r['verdict'] for r in saved['results']['results']},
                         {'enforced-a': 'within', 'enforced-b': 'over', 'shadow': 'over'})

        self.repository.write('budgets.yaml', budgets_yaml([('shadow', reported(500), {'labels': ['provisional']})]))
        alone = self.base(self.repository.commit('only report-only'))
        self.assertEqual(alone.exit_code, 0, alone.stdout)
        self.assertIn('report-only', alone.markdown())
        self.assertEqual(alone.rows()['shadow']['verdict'], 'over')

        # The default enforces everything.
        enforced = self.base(self.repository.commit('default'), inputs={'token': 'real-token'})
        self.assertEqual(enforced.exit_code, 1)

    def release_tail_catalog(self, *others):
        """A command the argv check passes, that needs a tool only a release job has."""
        self.repository.write('scripts/figures.sh', f'{COUNT} echo "onevcs is not on PATH" >&2\nexit 1\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5), {}),
            ('release-figure', ['bash', 'scripts/figures.sh'], {'labels': ['provisional']}),
            *others,
        ]))

    def test_a_failing_report_only_command_is_unavailable_with_its_own_message(self):
        self.release_tail_catalog(
            ('own-failure', ['onebudgetspec-github-action', 'telemetry', '--metric', 'no-such-metric',
                             '--input', '.telemetry/own.json'], {'labels': ['provisional']}),
        )
        base = self.repository.commit('catalog')
        job = self.pull_request(base, base)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), ['release-figure', 'steady'], 'it still ran, once')

        saved = job.saved('budget-run.json')
        self.assertEqual({r['id']: r['verdict'] for r in saved['results']['results']}, {'steady': 'within'})
        reasons = {row['id']: row['reason'] for row in saved['unavailable']}
        self.assertEqual(set(reasons), {'release-figure', 'own-failure'})
        self.assertIn('onevcs is not on PATH', reasons['release-figure'])
        # A command reading this job's own telemetry fails later, and reads the same way.
        self.assertIn('no-such-metric', reasons['own-failure'])

        rows = job.rows()
        self.assertNotIn('verdict', rows['release-figure'])
        self.assertIn('onevcs is not on PATH', rows['release-figure']['unavailable'])
        body = self.host.comments[0]['body']
        # Not measured, never an error: it needs no attention, and its reason is under Details.
        self.assertEqual(placements(body, 'release-figure'),
                         [('not-measured', 'no result this run (report-only) · baseline 0/5')])
        self.assertIn('onevcs is not on PATH', listed(section(body, 'details'), 'Why some figures are missing')['release-figure'])

    def test_a_base_run_whose_report_only_commands_all_failed_saves_no_measurement(self):
        self.release_tail_catalog()
        first = self.base(self.repository.commit('catalog'))
        self.assertEqual(first.exit_code, 0, first.stdout)
        self.assertEqual(harness.held(self.history_after(first)), [first.sha], 'steady measured, so it is history')

        self.repository.write('budgets.yaml', budgets_yaml([
            ('release-figure', ['bash', 'scripts/figures.sh'], {'labels': ['provisional']}),
        ]))
        alone = self.base(self.repository.commit('nothing else'), environment=self.checkpointing())
        self.assertEqual(alone.exit_code, 0, alone.stdout)
        self.assert_no_checkpoint(alone, UNMEASURED)

    def test_a_failing_enforced_command_stays_an_error_and_fails_the_job(self):
        enforced = ['bash', '-c', f'{COUNT} echo "onevcs is not on PATH" >&2; exit 1']
        self.release_tail_catalog(
            ('enforced-figure', enforced, {}),
            ('other-label-figure', enforced, {'labels': ['not-excluded']}),
        )
        base = self.repository.commit('catalog')
        job = self.pull_request(base, base)
        self.assertEqual(job.exit_code, 3, job.stdout)

        saved = job.saved('budget-run.json')
        results = {r['id']: r for r in saved['results']['results']}
        self.assertEqual([row['id'] for row in saved['unavailable']], ['release-figure'])
        for budget in ('enforced-figure', 'other-label-figure'):
            self.assertEqual(results[budget]['verdict'], 'error')
            self.assertIn('onevcs is not on PATH', results[budget]['error'])
            self.assertEqual(job.rows()[budget]['verdict'], 'error')
        verdicts = [row.get('verdict') for row in job.saved('comparison-report.json')['rows']]
        self.assertEqual(verdicts[:2], ['error', 'error'], 'failed rows lead')

        # With no exclusion, the very command that was report-only is an enforced error.
        everything = self.pull_request(base, base, inputs={'token': 'real-token'})
        self.assertEqual(everything.exit_code, 3, everything.stdout)
        self.assertEqual(everything.rows()['release-figure']['verdict'], 'error')

    def test_a_report_only_budget_that_measures_keeps_its_verdict_and_flags(self):
        self.repository.write('values-shadow', '10\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('shadow', from_data(), {'threshold': 40, 'labels': ['provisional']}),
        ]))
        self.repository.commit('catalog')
        for _ in range(6):
            base = self.base()
        self.repository.write('values-shadow', '70\n')
        head = self.repository.commit('a regression')
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)

        rows = job.rows()
        self.assertEqual(rows['shadow']['verdict'], 'over')
        self.assertEqual(rows['shadow']['current'], 70.0)
        self.assertTrue(rows['shadow']['flag'], rows['shadow'])
        self.assertEqual(job.saved('budget-run.json')['unavailable'], [])
        self.assertEqual(table_rows(section(self.host.comments[0]['body'], 'attention'))['shadow'][1],
                         'Over limit · outside expected range (report-only)')

    def test_invalid_budgets_and_inputs_are_ordinary_refusals(self):
        self.repository.write('budgets.yaml', 'schema_version: 1\nbudgets: [{unknown: key}]\n')
        job = self.base(self.repository.commit('broken file'))
        self.assertEqual(job.exit_code, 2, job.stdout)
        self.assertIn('refused', job.stdout)
        self.repository.write('budgets.yaml', budgets_yaml([('fine', reported(1), {})]))
        sha = self.repository.commit('valid file')
        job = self.base(sha, inputs={'token': 'real-token', 'enforcement-exclude-labels': 'Not A Label'})
        self.assertEqual(job.exit_code, 2)
        self.assertIn('must match', job.stdout)

    def test_an_empty_catalog_reports_success(self):
        job = self.base(self.repository.commit('no budgets'), environment=self.checkpointing())
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.saved('comparison-report.json')['rows'], [])
        self.assert_no_checkpoint(job, UNMEASURED)


class Submodules(Journey):
    """Whose budgets files the report reads when other repositories are checked out inside this one."""

    def setUp(self):
        super().setUp()
        self.shared = self.other_repository('shared-size', 'shared-time')

    def other_repository(self, *budgets):
        """Another repository, declaring `budgets` in the budgets file at its root."""
        other = Repository()
        self.addCleanup(other.close)
        other.write('budgets.yaml', budgets_yaml([(budget, reported(1), {}) for budget in budgets]))
        other.commit('its own budgets')
        return other

    def add_submodule(self, into, other, path):
        into.git('-c', 'protocol.file.allow=always', 'submodule', '--quiet', 'add', str(other.path), path)

    def checked_out(self):
        """This repository committed, and each submodule checked out at every depth."""
        sha = self.repository.commit('submodules')
        self.repository.git('-c', 'protocol.file.allow=always', 'submodule', '--quiet', 'update', '--init', '--recursive')
        return sha

    def report(self, sha, **inputs):
        return self.base(sha, inputs={'token': 'real-token', **inputs})

    def assert_reports_only(self, job, *budgets):
        """The job ran, saved and showed `budgets` and no other."""
        self.assertEqual(self.executed(), sorted(budgets), job.stdout)
        self.assertEqual(sorted(job.rows()), sorted(budgets))
        saved = self.run_of(job)
        self.assertEqual(sorted(result['id'] for result in saved['results']['results']), sorted(budgets))
        self.assertEqual(sorted(entry['id'] for entry in saved['catalog']), sorted(budgets))
        self.assertEqual(saved['unavailable'], [])
        for budget in budgets:
            self.assertIn(budget, job.markdown())
        for foreign in {'shared-size', 'shared-time', 'library-size'} - set(budgets):
            self.assertNotIn(foreign, job.markdown())
            self.assertNotIn(foreign, json.dumps(saved))

    def test_one_submodule_at_two_places_leaves_the_repositorys_own_verdict(self):
        library = self.other_repository('library-size')
        self.add_submodule(library, self.shared, 'deps/shared')
        library.commit('nest the shared repository')
        self.repository.write('budgets.yaml', budgets_yaml([('own-within', reported(1), {}), ('own-over', reported(101), {})]))
        self.add_submodule(self.repository, self.shared, 'deps/shared')
        self.add_submodule(self.repository, library, 'deps/library')
        sha = self.checked_out()
        for copy in ('deps/shared', 'deps/library/deps/shared'):
            self.assertTrue((self.repository.path / copy / '.git').is_file(), copy)
            self.assertTrue((self.repository.path / copy / 'budgets.yaml').is_file(), copy)
        job = self.report(sha)
        self.assertEqual(job.exit_code, 1, job.stdout)
        self.assert_reports_only(job, 'own-within', 'own-over')

    def test_a_submodules_budgets_are_read_only_when_its_file_is_named_outright(self):
        self.repository.write('budgets.yaml', budgets_yaml([('own-within', reported(1), {})]))
        self.add_submodule(self.repository, self.shared, 'deps/shared')
        sha = self.checked_out()
        for inputs in ({}, {'budget-files': 'budgets.yaml,deps/shared/*.yaml'}):
            with self.subTest(inputs=inputs):
                job = self.report(sha, **inputs)
                self.assertEqual(job.exit_code, 0, job.stdout)
                self.assert_reports_only(job, 'own-within')
        named = self.report(sha, **{'budget-files': '**/budgets.yaml,deps/shared/budgets.yaml'})
        self.assertEqual(named.exit_code, 0, named.stdout)
        self.assert_reports_only(named, 'own-within', 'shared-size', 'shared-time')

    def test_without_submodules_nested_and_uncommitted_files_are_read_and_ignored_ones_are_not(self):
        self.repository.write('.gitignore', 'generated/\n')
        self.repository.write('packages/deep/budgets.yaml', budgets_yaml([('nested', reported(1), {})]))
        sha = self.repository.commit('a nested budgets file')
        self.repository.write('packages/new/budgets.yaml', budgets_yaml([('uncommitted', reported(1), {})]))
        self.repository.write('generated/budgets.yaml', budgets_yaml([('ignored', reported(1), {})]))
        job = self.report(sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assert_reports_only(job, 'nested', 'uncommitted')


class Layout(Journey):
    """The comment as the core lays it out: what needs attention open, the rest and every reason folded."""

    def layout_catalog(self, requests=7, shadow=50):
        """Measured rows with fixed figures, a report-only one, and two that measure nothing here."""
        for budget, figure in {'requests-read': requests, 'bundle-bytes': 500, 'enforced-limit': 10,
                               'shadow-limit': shadow}.items():
            self.repository.write(f'values-{budget}', f'{figure}\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('requests-read', from_data(READS_REST), {'unit': 'requests', 'threshold': 100}),
            ('bundle-bytes', from_data(), {'unit': 'bytes', 'threshold': 1000}),
            ('enforced-limit', from_data(), {'threshold': 40}),
            ('shadow-limit', from_data(), {'threshold': 40, 'labels': ['provisional']}),
            ('needs-a-tool', ['no-such-tool-on-this-runner', '--measure'], {}),
            ('needs-predecessor', ['cat', '.telemetry/predecessor.json'], {}),
        ]))

    def based_feature(self, **figures):
        self.layout_catalog(**figures)
        self.repository.commit('catalog')
        commits = [self.base().sha for _ in range(6)]
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        return commits

    def test_a_flagged_row_and_a_report_only_overrun_alone_need_attention(self):
        # The report-only budget is over on every base run alike: over, and not flagged.
        commits = self.based_feature(shadow=50)
        self.layout_catalog(requests=20, shadow=50)
        head = self.repository.commit('a change that regresses')
        job = self.pull_request(head, commits[-1])
        self.assertEqual(job.exit_code, 0, job.stdout)
        body = self.host.comments[0]['body']

        attention = section(body, 'attention')
        self.assertIn('| Budget | Now · vs base | Reason |\n', attention)
        # A flag states the expected range it was judged against and the commits behind it; the
        # 20-commit figures say how many commits they cover.
        self.assertEqual(table_rows(attention), {
            'requests-read': ['20.0 requests<br>base 7.00 requests vs last 6 commits<br>expected 6.59 to 7.41 '
                              'requests, from 6 commits · +13 requests (+186%), 185.7σ', 'Outside expected range'],
            'shadow-limit': ['50.0 count<br>+0.0% (+0.0 SD) vs last 6 commits', 'Over limit (report-only)'],
        })
        self.assertIn('| Budget | Now · vs base |\n', section(body, 'within'))
        for budget in ('requests-read', 'shadow-limit'):
            [(place, _)] = placements(body, budget)
            self.assertEqual(place, 'attention', f'{budget} is in that section and no other')
            row = next(line for line in attention.splitlines() if line.startswith(f'| **{budget}** |'))
            self.assertNotIn('unavailable', row)
            for sha in commits + [head]:
                self.assertNotIn(sha[:7], row, 'no commit hash in a row')
        tables = [line for line in body.splitlines() if line.startswith('|')]
        self.assertTrue(tables)
        for mark in ('✅', '❌', '⚠️'):
            self.assertFalse([line for line in tables if mark in line], f'no table cell holds {mark}')

        # A second head carries the first head's flag inside the collapsed earlier-heads section.
        self.layout_catalog(requests=7, shadow=50)
        second = self.repository.commit('a fix')
        self.assertEqual(self.pull_request(second, commits[-1]).exit_code, 0)
        [comment] = self.host.comments
        earlier = section(comment['body'], 'earlier')
        self.assertTrue(earlier.startswith('<details><summary>Flags on earlier heads (1)</summary>'), comment['body'])
        self.assertIn(f'\n{head} (attempt 1): 1 adverse flag(s)\n- budgets.yaml/requests-read: constant-baseline-change\n',
                      earlier)
        self.assertEqual([place for place, _ in placements(comment['body'], 'requests-read')], ['within'])

    def test_nothing_failed_or_flagged_folds_every_row_once(self):
        commits = self.based_feature(shadow=30)
        head = self.repository.commit('an unchanged figure')
        job = self.pull_request(head, commits[-1])
        self.assertEqual(job.exit_code, 0, job.stdout)
        body = self.host.comments[0]['body']
        self.assertEqual(section(body, 'attention').split('</summary>\n\n', 1)[1], 'Nothing failed or was flagged.\n\n')
        rows = job.rows()
        measured = sorted(budget for budget, row in rows.items() if 'verdict' in row)
        unmeasured = sorted(set(rows) - set(measured))
        self.assertEqual(unmeasured, ['needs-a-tool', 'needs-predecessor'])
        self.assertIn(f'<details><summary><b>Within budget ({len(measured)})</b></summary>', body)
        self.assertIn(f'\n**Not measured on this run ({len(unmeasured)})**\n', section(body, 'details'))
        for budget in measured:
            self.assertEqual([place for place, _ in placements(body, budget)], ['within'], budget)
            self.assertEqual(body.count(f'| **{budget}** |'), 1, budget)
        for budget in unmeasured:
            self.assertEqual(placements(body, budget), [('not-measured', 'no result this run · baseline 0/5')])

    def test_history_diagnostics_read_one_line_per_reason(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        first = self.base(self.repository.commit('catalog'))
        real = first.saved('budget-run.json')
        self.host.runs.clear()
        self.host.artifacts.clear()

        def entry(head, run_id):
            return {**real, 'head_sha': head, 'run_id': str(run_id), 'run_url': f'https://github.com/owner/repo/actions/runs/{run_id}',
                    'attempt': 1, 'completed_at': '2026-11-01T00:00:00Z'}

        # Five commits whose history entries are their first attempts, though each ran a second.
        reattempted = [self.repository.commit(f'reattempted {index}') for index in range(5)]
        # Eight whose runs the history never took in.
        missing = [self.repository.commit(f'missing {index}') for index in range(8)]
        selected = self.repository.commit('the run whose file is read')
        # The two newest ran without saving anything: refused, and also lost.
        unsaved = [self.repository.commit(f'unsaved {index}') for index in range(2)]
        self.repository.git('checkout', '--quiet', '-b', 'side', first.sha)
        unrelated = self.repository.commit('a push on no ancestor of the base')
        self.repository.git('checkout', '--quiet', 'main')
        runs = ([(2001 + index, head, 2) for index, head in enumerate(reattempted)]
                + [(2101 + index, head, 1) for index, head in enumerate(missing)]
                + [(2200, selected, 1)] + [(2301 + index, head, 1) for index, head in enumerate(unsaved)]
                + [(2400, unrelated, 1)])
        for run_id, head, attempt in runs:
            self.host.add_run(run_id, head, attempt=attempt, minute=run_id - 2000)
        history = {'schema_version': 1, 'repository': harness.REPOSITORY, 'base_ref': 'main',
                   'runs': [entry(head, 2001 + index) for index, head in enumerate(reattempted)] + [entry(selected, 2200)]}
        self.host.attach(2200, 'budget-results', zipped({'rolling-history.json': json.dumps(history)}))

        base = unsaved[-1]
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        job = self.pull_request(self.repository.commit('a change'), base)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.rows()['steady']['baseline_n'], 6, 'the selected file is the baseline')
        details = section(self.host.comments[0]['body'], 'details')
        lines = [line for line in details.splitlines() if 'history entr' in line or 'history run' in line]
        self.assertEqual(lines, [
            "- 10 history entries lost: this base commit's entry is not in the selected history",
            '- 5 history entries lost: the history holds attempt 1 of this commit; attempt 2 did not reach it',
            '- 1 history runs refused: not reachable from the requested base head',
            '- 2 history runs refused: no artifact named budget-results: its upload failed or never ran',
        ], details)
        for line in lines:
            for run_id, head, _ in runs:
                self.assertNotIn(str(run_id), line)
                self.assertNotIn(head[:7], line)


class Diagnostics(Journey):
    def test_first_run_shows_every_row_with_its_reason(self):
        self.catalog()
        base_sha = self.repository.commit('catalog')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('change')
        job = self.pull_request(head, base_sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        rows = job.rows()
        self.assertEqual(rows['requests-read']['baseline_n'], 0)
        self.assertNotIn('unavailable', rows['requests-read'], 'a short baseline is a count, not a missing figure')
        self.assertIn('<br>baseline 0/5', placements(self.host.comments[0]['body'], 'requests-read')[0][1][0])
        self.assertEqual(len(rows), 9)
        self.assertEqual(len(self.host.comments), 1)
        self.assertIn('Budget report', job.summary)

    def test_partial_baseline_is_counted_below_five_and_compared_from_five(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        self.repository.commit('catalog')
        for _ in range(4):
            base = self.base()
        self.repository.git('checkout', '--quiet', '-b', 'few')
        job = self.pull_request(self.repository.commit('change'), base.sha)
        self.assertEqual(job.rows()['steady']['baseline_n'], 4)
        self.assertEqual(placements(job.markdown(), 'steady'), [('within', ['5.00 count<br>baseline 4/5<br>No expected range'])])
        self.repository.git('checkout', '--quiet', 'main')
        base = self.base()
        self.repository.git('checkout', '--quiet', '-b', 'enough')
        job = self.pull_request(self.repository.commit('change'), base.sha)
        self.assertEqual(job.rows()['steady']['baseline_n'], 5)
        self.assertEqual(placements(job.markdown(), 'steady'), [('within', ['5.00 count<br>+0.0% (+0.0 SD) vs last 5 commits'])])

    def test_transport_failures_are_diagnostics_that_preserve_a_real_failure(self):
        self.catalog(enforced=10)
        base = self.base(self.repository.commit('catalog'))
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('change')
        # Posting refused: the job passes with the reason saved.
        self.host.write_status = 403
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('not delivered', job.summary)
        self.assertEqual(self.host.comments, [])
        self.host.write_status = None
        # Rate limited with nothing to wait on: the baseline is unavailable, not a failure.
        self.host.refuse.append({'path': r'actions/runs\?', 'status': 429, 'times': 1})
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('baseline unavailable', job.markdown())
        # A credential the host refuses, and a genuine overrun under it: only the overrun fails.
        self.catalog(enforced=99)
        head = self.repository.commit('now over')
        self.host.refuse.append({'path': '.', 'status': 401, 'times': 30})
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 1, job.stdout)
        self.assertIn('not delivered', job.markdown())
        self.assertEqual(job.rows()['enforced-limit']['verdict'], 'over')
        self.assertIn('credential', job.rows()['requests-read']['unavailable'])

    def test_rate_limit_retry_honours_retry_after_and_is_counted(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('reads', reported(3, 'gh api --include repos/owner/repo/commits/main > /dev/null;'), {}),
            ('over-budget', reported(500), {}),
        ]))
        base = self.base(self.repository.commit('catalog'))
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('change')
        self.host.clear_requests()
        self.host.refuse.append({'path': r'artifacts\?', 'status': 429, 'times': 1, 'retry_after': 1})
        job = self.pull_request(head, base.sha)
        self.assertEqual(job.exit_code, 1)
        metric = job.saved('report-job.json')['metrics']['report-github-api-requests-per-run']
        self.assertIn('retries=1', metric['detail'])
        self.assertEqual(metric['value'], self.host.count(''), 'the counter agrees with the host')
        self.assertEqual(self.host.count(r'artifacts\?'), 2, 'the retry is one more request')
        self.assertEqual(job.rows()['reads']['baseline_n'], 1)

    def test_a_rate_limited_budget_read_is_unavailable_while_a_real_overrun_fails(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('reads', ['bash', '-c', f'{COUNT} gh api repos/owner/repo/commits/main'], {}),
            ('over-budget', reported(500), {}),
        ]))
        self.host.refuse.append({'path': 'commits/main', 'status': 429, 'times': 1})
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 1, 'the overrun, not the rate limit')
        rows = job.rows()
        self.assertIn('rate limit', rows['reads']['unavailable'])
        self.assertNotEqual(rows['reads'].get('verdict'), 'error')
        self.assertEqual(rows['over-budget']['verdict'], 'over')
        self.assertEqual(self.executed().count('reads'), 1)
        self.host.refuse.append({'path': 'commits/main', 'status': 429, 'times': 1})
        self.repository.write('budgets.yaml', budgets_yaml([
            ('reads', ['bash', '-c', 'gh api repos/owner/repo/commits/main'], {}),
        ]))
        job = self.base(self.repository.commit('only reads'))
        self.assertEqual(job.exit_code, 0, 'nothing else failed')

    def test_a_failed_predecessor_leaves_its_telemetry_unavailable(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('reads-saved', ['cat', '.telemetry/saved.json'], {'labels': ['ci-report'], 'measure': 'elapsed', 'unit': 'seconds'}),
            ('other', reported(1), {}),
        ]))
        sha = self.repository.commit('catalog')
        job = self.base(sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('.telemetry/saved.json', job.rows()['reads-saved']['unavailable'])
        self.assertIn('labelled as measurable', job.markdown())
        # A predecessor that saved it: the existing command reads it, nothing is rerun.
        self.repository.write('.telemetry/saved.json', '{}')
        job = self.base(sha, attempt=2)
        self.assertEqual(job.rows()['reads-saved']['verdict'], 'within')

    def test_install_failures_are_diagnostic(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {})]))
        sha = self.repository.commit('catalog')
        archive = next(name for name in self.host.assets if name.endswith('.gz'))
        # A wrong digest and a line that is no digest at all: neither may pass as verified.
        for attempt, digest in enumerate(('0' * 64, '0000'), start=1):
            self.host.assets['SHA256SUMS'] = f'{digest}  {archive}\n'.encode()
            job = self.base(sha, attempt=attempt)
            self.assertEqual(job.exit_code, 0, job.stdout)
            self.assertIn('checksum', job.summary)
            self.assertEqual(self.executed(), [])
        self.host.assets = {}
        job = self.base(sha, attempt=3)
        self.assertEqual(job.exit_code, 0)
        self.assertIn('cannot download', job.summary)

    def test_a_brief_package_index_outage_changes_no_verdict(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {}), ('within', reported(1), {})]))
        sha = self.repository.commit('catalog')

        def verdicts(job):
            return job.exit_code, {name: (row['verdict'], row['current']) for name, row in job.rows().items()}

        healthy = verdicts(self.base(sha))
        self.assertEqual(healthy[0], 1, 'the overrun is judged')
        for attempt, failure in enumerate(({'status': 503}, {'connection': 'drop'}), start=2):
            with self.subTest(failure):
                self.host.package_failures = [{'path': path, 'times': 1, **failure} for path in PACKAGE_PATHS]
                self.host.clear_requests()
                job = self.base(sha, attempt=attempt)
                self.assertEqual(verdicts(job), healthy, job.stdout)
                self.assertEqual([self.host.package_requests(path) for path in PACKAGE_PATHS], [2, 2])
                self.assertEqual(job.logs[INSTALL_STEP].count('asking again in'), 2, job.logs[INSTALL_STEP])
                self.assertNotIn('::warning', job.logs[INSTALL_STEP])

    def test_a_lasting_package_index_outage_is_reported_with_its_address_and_last_error(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {})]))
        self.host.package_failures = [{'path': '^/simple/', 'times': 2, 'status': 503}, {'path': '^/simple/', 'times': 9, 'status': 502}]
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.host.package_requests('/simple/'), 3)
        reason = (f'cannot install core {CORE}: install_core: {self.host.url}/simple/onebudgetspec-cli/: '
                  'HTTP Error 502: Bad Gateway')
        *repeated, warning = job.logs[INSTALL_STEP].splitlines()
        self.assertEqual(len(repeated), 2, job.logs[INSTALL_STEP])
        self.assertEqual(warning, f'::warning::budget report tools not installed: {reason}')
        self.assertIn(reason, job.summary)
        self.assertEqual(self.executed(), [])


INSTALL_STEP = 'Install the report tools'
CORE = harness.dependencies()['CORE_CLI_VERSION']
# The two requests of an install: the index page, then the wheel.
PACKAGE_PATHS = ('/simple/', '/files/')
UNRESOLVED = 'index.invalid'
# Each failure an answered connection can meet that passes by itself, and what its report says.
SERVED_FAILURES = [({'status': status}, f'HTTP Error {status}: ') for status in (408, 429, 500, 502, 503, 504)] + [
    ({'connection': 'drop'}, 'Remote end closed connection without response'),
    ({'connection': 'cut'}, 'IncompleteRead'),
    ({'connection': 'hang'}, 'no complete answer in 30 seconds')]


class Installer(unittest.TestCase):
    """`action/install_core.py` itself, run as its own command line in this process against the doubled
    index, so the clock it waits by is this test's: a wait takes no time and an answer that hangs uses
    up its whole limit at once. Requests, sockets and files are real; only the clock and the name
    lookup, which no test can make fail on demand, are stood in for."""

    def setUp(self):
        self.host = Host()
        self.addCleanup(self.host.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        # The wheel's real name and layout around a few bytes, so that fifty installs stay quick.
        self.host.wheel = self.scratch / self.host.wheel.name
        self.host.wheel.write_bytes(zipped({f'onebudgetspec_cli-{CORE}.data/scripts/onebudgetspec': 'the core tool'}))
        self.installed = self.scratch / 'tools/onebudgetspec'

    def install(self, index=None, unresolved=0, on_wait=lambda: None):
        """Run the installer once, noting its waits, each attempt's limit, each address it looks up and
        each line it says of a repeated request.
        The first `unresolved` lookups of UNRESOLVED fail; later ones find this machine."""
        self.waits, self.limits, self.lookups = [], [], []
        self.now = 1_800_000_000.0
        self.host.clear_requests()
        self.installed.unlink(missing_ok=True)
        real_join, real_lookup = threading.Thread.join, socket.getaddrinfo

        def sleep(seconds):
            self.waits.append(seconds)
            self.now += seconds
            on_wait()

        def join(thread, timeout=None):
            self.limits.append(timeout)
            while thread.is_alive() and not self.host.hanging.is_set():
                real_join(thread, 0.01)
            if self.host.hanging.is_set():
                self.host.hanging.clear()
                self.now += timeout

        def lookup(name, port, *rest, **options):
            self.lookups.append((name, port))
            if name == UNRESOLVED:
                if len([True for looked_up, _ in self.lookups if looked_up == name]) <= unresolved:
                    raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
                name = '127.0.0.1'
            return real_lookup(name, port, *rest, **options)

        script = harness.ROOT / 'action/install_core.py'
        environment = {'PATH': os.environ['PATH'], 'PIP_INDEX_URL': (index or self.host.url) + '/simple'}
        output, errors, code = io.StringIO(), io.StringIO(), 0
        with (mock.patch.object(time, 'sleep', sleep), mock.patch.object(time, 'time', lambda: self.now),
              mock.patch.object(threading.Thread, 'join', join), mock.patch.object(socket, 'getaddrinfo', lookup),
              mock.patch.object(sys, 'argv', [str(script), CORE, str(self.installed.parent)]),
              mock.patch.dict(os.environ, environment, clear=True),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), warnings.catch_warnings()):
            # As an ordinary run of python3 has it; unittest turns these on, and they would reach `errors`.
            warnings.simplefilter('ignore', ResourceWarning)
            try:
                runpy.run_path(str(script), run_name='__main__')
            except SystemExit as stopped:
                code = stopped.code
        self.assertEqual(set(self.limits), {30}, 'every attempt is given up after 30 seconds')
        self.assertLessEqual(sum(self.waits), 30, 'the waits of the one request that failed')
        self.repeated = output.getvalue().splitlines()
        self.assertEqual(len(self.repeated), len(self.waits), 'one line for each repeated request')
        return code, errors.getvalue()

    def assert_installed(self, answer):
        self.assertEqual(answer, (0, ''))
        self.assertEqual(self.installed.read_text(), 'the core tool')

    def assert_failed(self, answer, *said):
        code, errors = answer
        self.assertEqual(code, 1)
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertTrue(errors.startswith('install_core: '), errors)
        for text in said:
            self.assertIn(text, errors)
        self.assertFalse(self.installed.exists())

    def address(self, path):
        """The whole address of the index page or of the wheel."""
        return self.host.url + (f'{path}onebudgetspec-cli/' if path == '/simple/' else path + self.host.wheel.name)

    def test_a_failure_that_passes_is_repeated_until_answered_or_three_times(self):
        for path in PACKAGE_PATHS:
            for failure, said in SERVED_FAILURES:
                for times in (1, 2, 9):
                    with self.subTest(path=path, failure=failure, times=times):
                        self.host.package_failures = [{'path': path, 'times': times, **failure}]
                        answer = self.install()
                        self.assertEqual(self.host.package_requests(path), min(times + 1, 3))
                        self.assertEqual(self.waits, sorted(set(self.waits)), 'each wait is longer than the last')
                        if times < 3:
                            self.assert_installed(answer)
                        else:
                            self.assert_failed(answer, f'{self.address(path)}: ', said)

    def test_an_address_that_cannot_be_reached_is_tried_three_times(self):
        for path in PACKAGE_PATHS:
            for kind, said in (('refused', 'Connection refused'), ('unresolved', 'Name or service not known')):
                for recovers in (True, False):
                    with self.subTest(path=path, kind=kind, recovers=recovers):
                        # Nothing is bound here until `listen`: a Mac refuses a connection to a free port,
                        # and leaves one to a port that is bound but not listening unanswered.
                        with socket.socket() as free:
                            free.bind(('127.0.0.1', 0))
                            port = free.getsockname()[1]

                        def listen(port=port):
                            late = http.server.ThreadingHTTPServer(('127.0.0.1', port), self.host.server.RequestHandlerClass)
                            self.addCleanup(late.server_close)
                            self.addCleanup(late.shutdown)
                            threading.Thread(target=late.serve_forever, daemon=True).start()

                        name = '127.0.0.1' if kind == 'refused' else UNRESOLVED
                        origin = f'http://{name}:{port}'
                        if kind == 'unresolved':
                            listen()
                        self.host.wheel_origin = origin if path == '/files/' else self.host.url
                        answer = self.install(index=origin if path == '/simple/' else None,
                                              unresolved=1 if recovers else 9,
                                              on_wait=listen if kind == 'refused' and recovers else lambda: None)
                        self.assertEqual(self.lookups.count((name, port)), 2 if recovers else 3)
                        self.assertEqual(len(self.repeated), 1 if recovers else 2)
                        for line in self.repeated:
                            self.assertIn(f'{origin}{path}', line)
                            self.assertIn(said, line, 'what the attempt before this one met')
                        if recovers:
                            self.assert_installed(answer)
                        else:
                            self.assert_failed(answer, f'{origin}{path}', said)

    def test_a_dropped_tls_connection_is_repeated_and_a_refused_handshake_is_not(self):
        class HangsUp(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(65536)

        dropping = socketserver.ThreadingTCPServer(('127.0.0.1', 0), HangsUp)
        self.addCleanup(dropping.server_close)
        self.addCleanup(dropping.shutdown)
        threading.Thread(target=dropping.serve_forever, daemon=True).start()
        for server, attempts in ((dropping, 3), (self.host.server, 1)):
            with self.subTest(attempts=attempts):
                self.assert_failed(self.install(index=f'https://127.0.0.1:{server.server_address[1]}'))
                self.assertEqual(self.lookups, [('127.0.0.1', server.server_address[1])] * attempts)

    def test_every_other_failure_is_met_once_with_its_own_cause(self):
        for path in PACKAGE_PATHS:
            for status, reason in ((400, 'Bad Request'), (401, 'Unauthorized'), (403, 'Forbidden'), (404, 'Not Found'), (410, 'Gone')):
                with self.subTest(path=path, status=status):
                    self.host.package_failures = [{'path': path, 'times': 9, 'status': status, 'retry_after': 1}]
                    self.assert_failed(self.install(), f'install_core: HTTP Error {status}: {reason}\n')
                    self.assertEqual((self.host.package_requests(path), self.waits), (1, []))
        self.host.package_failures = []
        good, name = self.host.wheel.read_bytes(), self.host.wheel.name
        for page, wheel, wheels, said in (
                ('<a href="/files/another.whl">another.whl</a>', good, 0, f'has no {name}; wait for that release or fix the pin'),
                (f'<a href="/files/{name}">{name}</a>', good, 0, f'the index lists {name} without a sha256'),
                (self.host.listing('0' * 64), good, 1, f'{self.address("/files/")} does not match its index sha256'),
                (None, b'not a zip', 1, 'File is not a zip file'),
                (None, zipped({'something-else': ''}), 1, 'There is no item named')):
            with self.subTest(said):
                self.host.index_page = page
                self.host.wheel.write_bytes(wheel)
                self.assert_failed(self.install(), said)
                self.assertEqual([self.host.package_requests(asked) for asked in PACKAGE_PATHS], [1, wheels])
                self.assertEqual(self.waits, [])

    def test_retry_after_is_honoured_within_the_waiting_time(self):
        date = email.utils.formatdate(1_800_000_000 + 20, usegmt=True)
        late = email.utils.formatdate(1_800_000_000 + 3600, usegmt=True)
        # What each refusal asks for, the waits that follow, and whether the install then completes.
        for asked, waits, completes in (
                ([20], [20], True), ([30], [30], True), ([date], [20], True), ([20, 10], [20, 10], True),
                ([0], [2], True), (['soon'], [2], True), ([29, 0], [29, 1], True),
                ([31], [], False), ([late], [], False), ([20, 11], [20], False), ([30, 0, 0], [30, 0], False)):
            for path in PACKAGE_PATHS:
                with self.subTest(path=path, asked=asked):
                    self.host.package_failures = [{'path': path, 'times': 1, 'status': 429, 'retry_after': value} for value in asked]
                    answer = self.install()
                    self.assertEqual(self.waits, waits)
                    self.assertEqual(self.host.package_requests(path), len(waits) + 1)
                    if completes:
                        self.assert_installed(answer)
                    else:
                        self.assert_failed(answer, f'{self.address(path)}: HTTP Error 429: ')


CHECK_STEP = 'Check and compare'
FINISH_STEP = "Stop the timer, judge this job's own telemetry and post the report"
CONCLUDE_STEP = 'Conclude with the ordinary budget verdict'
# A line each budget command writes to stderr while it is measured.
MEASURING = 'echo "measuring output of $ONEBUDGETSPEC_BUDGET_ID" >&2;'


def folds(test, log):
    """A step log's lines outside every group, and each group as (title, lines). Groups close in the
    step that opens them and never nest, as the runner folds them."""
    outside, groups, current = [], [], None
    for line in log.splitlines():
        if line.startswith('::group::'):
            test.assertIsNone(current, f'a group opens inside another:\n{log}')
            current = (line.removeprefix('::group::'), [])
        elif line == '::endgroup::':
            test.assertIsNotNone(current, f'a group closes that never opened:\n{log}')
            groups.append(current)
            current = None
        else:
            (current[1] if current else outside).append(line)
    test.assertIsNone(current, f'a group stays open past its step:\n{log}')
    return outside, groups


class JobLog(Journey):
    """The job log: the core's measuring output folded away, and the verdict leading the conclude step."""

    def job_log_catalog(self, over, drift, steady):
        """One enforced budget at `over` against 40, an enforced one and two report-only ones that only
        move, a report-only one whose measurement fails, and this job's own enforced figure."""
        for budget, value in {'over-limit': over, 'steady-enforced': steady, 'drift-a': drift, 'drift-b': drift}.items():
            self.repository.write(f'values-{budget}', f'{value}\n')
        self.repository.write('scripts/figures.sh', f'{COUNT} {MEASURING} echo "onevcs is not on PATH" >&2\nexit 1\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('over-limit', from_data(MEASURING), {'threshold': 40}),
            ('steady-enforced', from_data(MEASURING), {}),
            ('drift-a', from_data(MEASURING), {'labels': ['provisional']}),
            ('drift-b', from_data(MEASURING), {'labels': ['provisional']}),
            ('release-figure', ['bash', 'scripts/figures.sh'], {'labels': ['provisional']}),
        ]))
        self.repository.write('.github/reporting/budgets.yaml', budgets_yaml([
            ('job-seconds', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['ci-report']}),
        ]))

    def based_change(self, over, drift, steady):
        """A pull request moving the figures from a base history that held them constant."""
        self.job_log_catalog(over=10, drift=10, steady=5)
        self.repository.commit('catalog')
        commits = [self.base().sha for _ in range(6)]
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        self.job_log_catalog(over=over, drift=drift, steady=steady)
        return self.pull_request(self.repository.commit('a change'), commits[-1])

    def assert_measuring_output_folded(self, job, failing):
        """Everything core's check writes while measuring sits in a group titled with what it measures:
        a progress line per budget, and the output tail of each `failing` one."""
        outside, groups = folds(self, job.logs[CHECK_STEP])
        self.assertEqual([title for title, _ in groups], [
            'Measuring enforced budgets (2): over-limit, steady-enforced',
            'Measuring report-only budgets (3): drift-a, drift-b, release-figure'])
        folded = [line for _, lines in groups for line in lines]
        progress = [line.split(' (')[0] for line in folded if line.startswith('onebudgetspec: measuring ')]
        self.assertEqual(progress, [f'onebudgetspec: measuring {budget}' for budget in
                                    ('over-limit', 'steady-enforced', 'drift-a', 'drift-b', 'release-figure')])
        tails = sorted(line.strip().removeprefix('measuring output of ') for line in folded if 'measuring output of' in line)
        self.assertEqual(tails, sorted(failing))
        self.assertIn('    onevcs is not on PATH', folded)
        for line in outside:
            self.assertFalse(line.startswith('onebudgetspec: ') or 'measuring output' in line or 'onevcs is not' in line,
                             f'{line!r} is measuring output outside every group:\n{job.logs[CHECK_STEP]}')

        outside, groups = folds(self, job.logs[FINISH_STEP])
        self.assertEqual([title for title, _ in groups],
                         ["Measuring enforced budgets reading this job's own telemetry (1): job-seconds"])
        self.assertIn('onebudgetspec: measuring job-seconds (1/1)', groups[0][1])
        self.assertFalse([line for line in outside if line.startswith('onebudgetspec: ')], job.logs[FINISH_STEP])

    def assert_verdict_leads_the_conclude_log(self, job):
        """The conclude step opens with the verdict it reads from the runner state directory, outside
        every group and outside the uploaded output directory, which the base run's files fill alone."""
        log = job.logs[CONCLUDE_STEP]
        printed = ''.join(line for line in log.splitlines(keepends=True) if not line.startswith('::error'))
        # llmlint: ignore[tests_mirror_real_usage] where the verdict is kept is the property under test: the action's contract keeps it in the runner state directory, which no upload step is given, and only reading that directory proves the printed verdict came from there rather than from the uploaded output directory.
        verdict = job.temp / 'onebudgetspec-action' / 'verdict.txt'
        self.assertFalse(verdict.is_relative_to(job.out))
        # The lines after the verdict name the settings it was judged by.
        notes = (job.temp / 'onebudgetspec-action' / 'notes.txt').read_text()
        self.assertTrue(notes.startswith('Judged as a change by: analysis.min_noise_ratio = 3 (default);'), notes)
        self.assertEqual(verdict.read_text() + notes, printed)
        # The verdict opens the log, each annotation follows it, and the notes close it.
        self.assertTrue(log.startswith(verdict.read_text()), log)
        self.assertTrue(log.endswith(notes), log)
        outside, groups = folds(self, log)
        self.assertEqual(groups, [])
        # Exactly what the same journey's two upload steps were given on the base, before this verdict existed.
        # llmlint: ignore[tests_mirror_real_usage] the contract is that each upload step is given no new file; a downloaded artifact drops hidden files, so only the directory as the real upload-artifact step received it shows a verdict file was never placed under .state either.
        uploaded = ['.state/bin/gh', '.state/continuation.json', '.state/prior-history.json', '.state/rest.jsonl',
                    'budget-run.json', 'comparison-input.json', 'comparison-report.json', 'report-job.json', 'report.md']
        self.assertEqual(job.uploaded, {'main-upload': uploaded, 'final-upload': uploaded})
        rendered = os.environ.get('JOURNEY_RENDERED')
        if rendered:
            # The Rust half holds the verdict to the released core's text render of the saved report.
            pair = Path(rendered) / self.id().rsplit('.', 1)[-1]
            pair.mkdir()
            for name in ('comparison-report.json', 'report.md'):
                shutil.copy2(job.out / name, pair / name)
            # The verdict as the log printed it, before the notes on the settings that follow it.
            (pair / 'verdict.txt').write_text(printed.removesuffix(notes))
        return log

    def test_a_failing_budget_leads_the_conclude_log_and_is_its_one_annotation(self):
        job = self.based_change(over=70, drift=20, steady=8)
        self.assertEqual(job.exit_code, 1, job.stdout)
        # This job's own seconds may move too; the four figures that moved from a constant base always do.
        flagged = {budget for budget, row in job.rows().items() if row.get('flag')}
        self.assertLessEqual({'over-limit', 'steady-enforced', 'drift-a', 'drift-b'}, flagged)
        self.assertIn('report-only measurement failed', job.rows()['release-figure']['unavailable'])
        self.assert_measuring_output_folded(job, failing=['over-limit', 'release-figure'])
        log = self.assert_verdict_leads_the_conclude_log(job)
        self.assertEqual(log.splitlines()[:2], [
            'Budget check failed: 1 of 3 enforced budgets fails it.',
            '  over-limit: 70 count, max 40 count, 30 count over'])
        annotation = ('::error file=budgets.yaml,title=Budget over its limit%3A over-limit::'
                      'over-limit: 70 count, max 40 count, 30 count over')
        self.assertIn(f'\n{annotation}\n', log)
        self.assertEqual([line for line in job.stdout.splitlines() if line.startswith('::error')], [annotation])

    def test_a_passing_check_says_so_and_counts_its_flags_without_an_annotation(self):
        job = self.based_change(over=10, drift=20, steady=8)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assert_measuring_output_folded(job, failing=['release-figure'])
        log = self.assert_verdict_leads_the_conclude_log(job)
        self.assertEqual(log.splitlines()[0], 'Budget check passed: none of the 3 enforced budgets fails it.')
        flagged = [row['id'] for row in job.saved('comparison-report.json')['rows'] if row.get('flag')]
        self.assertLessEqual({'steady-enforced', 'drift-a', 'drift-b'}, set(flagged))
        self.assertIn(f'\n  Outside the expected range ({len(flagged)}):\n', log)
        self.assertFalse([line for line in job.stdout.splitlines() if line.startswith('::error')], job.stdout)

    def test_an_invalid_budgets_file_says_why_no_verdict_exists(self):
        self.repository.write('budgets.yaml', 'schema_version: 1\nbudgets: [{unknown: key}]\n')
        job = self.base(self.repository.commit('broken file'))
        self.assertEqual(job.exit_code, 2, job.stdout)
        [line] = job.logs[CONCLUDE_STEP].splitlines()
        self.assertTrue(line.startswith('No budget verdict: the report stopped: '), line)
        self.assertIn('budgets.yaml', line)
        self.assertIn('refused', line)

    def test_an_enforced_check_that_cannot_run_says_why_no_verdict_exists_in_one_annotation(self):
        # The first budget's own command breaks the catalog, so the real core refuses the later check of the job's figures.
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5, "echo 'not: [a catalog' > budgets.yaml;"), {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]))
        job = self.base(self.repository.commit('a catalog its first budget breaks'), environment=self.checkpointing())
        self.assertEqual(job.exit_code, 2, job.stdout)
        self.assertIn('ordinary check could not run', job.rows()['own-seconds']['unavailable'])
        log = job.logs[CONCLUDE_STEP]
        self.assertNotIn('passed', log)
        [line, annotation, checkpoint] = log.splitlines()
        self.assertEqual(checkpoint, "no checkpoint saved: one is due, but this run's enforced check could not run; the next base push saves it")
        self.assertTrue(line.startswith("No budget verdict: the enforced budgets' check could not run: exit 2: exit Some(2), no report: "), line)
        self.assertTrue(line.endswith('. Fix what it names and re-run the job.'), line)
        self.assertTrue(annotation.startswith("::error title=Budget check could not run::no budget verdict: the enforced budgets' check could not run, exit 2: "), annotation)
        self.assertEqual([line for line in job.stdout.splitlines() if line.startswith('::error')], [annotation])

    def test_tools_that_did_not_install_say_why_no_verdict_exists(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {})]))
        self.host.assets = {}
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 0, job.stdout)
        [line] = job.logs[CONCLUDE_STEP].splitlines()
        self.assertTrue(line.startswith('No budget verdict: the report tools were not installed: cannot download '), line)
        self.assertEqual(self.executed(), [])


NO_SAVED = 'no saved result was found on this run'
ARTIFACTS = 'budget-check-results-*'
SAVED_INPUTS = {'token': 'real-token', 'enforcement-exclude-labels': 'provisional', 'saved-results-artifacts': ARTIFACTS}
LACKS_TOOL = ['tool-only-a-test-job-has', '--measure']


class Measured(Journey):
    """Rows settled from what this run's test jobs saved, and from the merged pull request's run."""

    def measured_catalog(self):
        """A budget a test job measures, others only it can, one this job can, and the job's own."""
        for budget, figure in {'also-runnable': 7, 'runs-here': 9}.items():
            self.repository.write(f'values-{budget}', f'{figure}\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('also-runnable', from_data(), {}),
            ('test-only', LACKS_TOOL, {}),
            ('other-producer', LACKS_TOOL, {}),
            ('runs-here', from_data(), {}),
        ]))
        self.repository.write('.github/reporting/budgets.yaml', budgets_yaml([
            ('job-seconds', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['ci-report']}),
        ]))

    def seed_history(self, commits):
        """A rolling file of one real base run's shape, one entry per real commit, every row measured."""
        first = self.base(self.repository.commit('catalog'))
        self.assertEqual(first.exit_code, 0, first.stdout)
        real = first.saved('budget-run.json')
        heads = [first.sha] + [self.repository.commit(f'base {index}') for index in range(commits - 1)]
        runs = []
        for index, head in enumerate(heads):
            results = []
            for budget in real['catalog']:
                results.append(check_result(budget['id'], 10 + index, file=budget['file'], labels=budget.get('labels', []),
                                            unit=budget['unit'], threshold=budget['threshold'],
                                            ended_at='2026-11-01T00:00:00Z'))
            runs.append({**real, 'head_sha': head, 'run_id': str(499 - len(heads) + 1 + index), 'results': {'schema_version': 1, 'results': results},
                         'unavailable': [], 'completed_at': f'2026-11-01T00:{index:02d}:00Z'})
        history = {'schema_version': 1, 'repository': harness.REPOSITORY, 'base_ref': 'main', 'runs': runs}
        self.host.artifacts.clear()
        self.host.runs.clear()
        self.host.add_run(499, heads[-1], minute=499)
        self.host.attach(499, 'budget-results', zipped({'rolling-history.json': json.dumps(history)}))
        return heads[-1]

    def saved_run(self, head, base, artifacts, inputs=None, **options):
        """A pull request whose earlier jobs saved `artifacts`, a name to its files, in this run."""
        self.next_run += 1
        for name, files in artifacts.items():
            self.host.attach(self.next_run, name, zipped(files))
        return self.pull_request(head, base, run_id=self.next_run, inputs=inputs or SAVED_INPUTS, **options)

    def row_text(self, budget):
        """Where the latest comment shows `budget`, which must be exactly one place."""
        body = self.host.comments[-1]['body']
        found = placements(body, budget)
        self.assertEqual(len(found), 1, body)
        return found[0]

    def details(self, heading):
        return listed(section(self.host.comments[-1]['body'], 'details'), heading)

    def assert_no_saved_result(self, job, budget, baseline_n=6):
        row = job.rows()[budget]
        self.assertEqual(row['unavailable'], NO_SAVED, 'exactly that, with no cause')
        self.assertIsNone(row.get('current'), 'no value is carried forward')
        self.assertEqual(row['baseline_n'], baseline_n)
        self.assertEqual([item['reason'] for item in job.saved('budget-run.json')['unavailable'] if item['id'] == budget], [NO_SAVED])
        if baseline_n >= 5:
            self.assertEqual(row['mean'], 12.5)
            self.assertGreater(row['sd'], 0)
            self.assertEqual(self.row_text(budget), ('not-measured', f'no result this run · baseline {baseline_n}/5'))
            self.assertEqual(self.details('Why some figures are missing')[budget], NO_SAVED)

    def test_a_saved_result_replaces_the_command_and_keeps_its_verdict(self):
        self.repository.write('values-enforced', '5\n')
        self.repository.write('values-shadow', '5\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('enforced', from_data(), {'threshold': 40}),
            ('shadow', from_data(), {'threshold': 40, 'labels': ['provisional']}),
        ]))
        base = self.repository.commit('catalog')
        shadow_over = check_report(check_result('shadow', 70, labels=['provisional'], threshold=40))

        # A report-only overrun shows its verdict and fails nothing; the older duplicate loses.
        passing = self.saved_run(base, base, {
            'budget-check-results-a': {'one.json': check_report(check_result('enforced', 31, threshold=40, ended_at='2099-01-02T00:00:00Z'))},
            'budget-check-results-b': {'nested/two.json': check_report(check_result('enforced', 39, threshold=40, ended_at='2099-01-01T00:00:00Z')),
                                       'three.json': shadow_over},
            'unrelated-artifact': {'four.json': check_report(check_result('enforced', 99, threshold=40))},
        })
        self.assertEqual(passing.exit_code, 0, passing.stdout)
        self.assertEqual(self.executed(), [], 'no command ran')
        rows = passing.rows()
        self.assertEqual((rows['enforced']['current'], rows['enforced']['verdict']), (31.0, 'within'))
        self.assertEqual((rows['shadow']['current'], rows['shadow']['verdict']), (70.0, 'over'))
        self.assertEqual(self.row_text('shadow'), ('attention', ['70.0 count<br>baseline 0/5<br>No expected range', 'Over limit (report-only)']))

        # An enforced overrun fails the job through the ordinary exit.
        failing = self.saved_run(base, base, {'budget-check-results-a': {'one.json': check_report(
            check_result('enforced', 41, threshold=40), check_result('shadow', 1, labels=['provisional'], threshold=40))}})
        self.assertEqual(failing.exit_code, 1, failing.stdout)
        self.assertEqual(self.executed(), [])
        self.assertEqual(failing.rows()['enforced']['verdict'], 'over')
        self.assertEqual(len(self.host.comments), 1)

    def test_the_latest_result_for_an_id_wins_wherever_its_file_says_it_ran(self):
        self.repository.write('values-steady', '5\n')
        self.repository.write('budgets.yaml', budgets_yaml([('steady', from_data(), {'threshold': 40})]))
        base = self.repository.commit('catalog')
        job = self.saved_run(base, base, {
            'budget-check-results-a': {'matching-file.json': check_report(
                check_result('steady', 31, threshold=40, ended_at='2099-01-01T00:00:00Z'))},
            'budget-check-results-b': {'elsewhere.json': check_report(
                check_result('steady', 45, threshold=40, ended_at='2099-01-02T00:00:00Z', file='apps/elsewhere/budgets.yaml'))},
        })
        self.assertEqual(self.executed(), [], 'its command does not run')
        row = job.rows()['steady']
        self.assertEqual((row['current'], row['verdict']), (45.0, 'over'), 'the newer number and verdict')
        self.assertEqual(job.exit_code, 1, job.stdout)
        [saved] = job.saved('budget-run.json')['results']['results']
        self.assertEqual((saved['file'], saved['ended_at']), ('budgets.yaml', '2099-01-02T00:00:00Z'))

    def test_what_a_saved_file_says_that_cannot_stand_is_a_diagnostic(self):
        self.repository.write('values-steady', '5\n')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', from_data(), {}), ('contradicted', reported(4), {}), ('shadow-error', reported(4), {'labels': ['provisional']}),
            ('enforced-error', LACKS_TOOL, {}),
        ]))
        base = self.repository.commit('catalog')
        errored = {**check_result('shadow-error', 1, labels=['provisional']), 'verdict': 'error', 'actual': None, 'headroom': None,
                   'headroom_percent': None, 'error': 'no such figure'}
        job = self.saved_run(base, base, {'budget-check-results-a': {
            'results.json': check_report(
                check_result('steady', 3), check_result('removed-budget', 3), check_result('removed-budget', 4),
                check_result('contradicted', 3, threshold=7), errored,
                {**errored, 'id': 'enforced-error', 'labels': []}),
            'not-a-report.json': '{"nothing": "here"}',
            'notes.txt': 'not json at all',
        }})
        diagnostics = job.saved('comparison-report.json')['diagnostics']
        unknown = [line for line in diagnostics if 'removed-budget' in line]
        self.assertEqual(len(unknown), 1, 'one diagnostic per saved id the catalog does not hold')
        self.assertTrue([line for line in diagnostics if 'not-a-report.json' in line], diagnostics)
        self.assertFalse([line for line in diagnostics if 'notes.txt' in line], 'only *.json files are results')
        rows = job.rows()
        self.assertEqual(rows['steady']['current'], 3.0)
        # A result contradicting the catalog would make core refuse the run: this row runs instead.
        self.assertTrue([line for line in diagnostics if 'contradicted' in line], diagnostics)
        self.assertEqual(rows['contradicted']['current'], 4.0)
        self.assertEqual(self.executed(), ['contradicted'])
        # A saved error reads as a command's would: report-only unavailable, enforced the ordinary exit.
        self.assertIn('no such figure', rows['shadow-error']['unavailable'])
        self.assertEqual(rows['enforced-error']['verdict'], 'error')
        self.assertEqual(job.exit_code, 3, job.stdout)
        self.assertEqual(len(self.host.comments), 1)

    def test_a_result_older_than_the_head_commit_reads_as_replayed(self):
        for budget in ('replayed', 'fresh', 'between'):
            self.repository.write(f'values-{budget}', '1\n')
        self.repository.write('budgets.yaml', budgets_yaml(
            [(budget, from_data(), {}) for budget in ('replayed', 'fresh', 'between')]))
        base = self.repository.commit('catalog', committed_at='2026-01-01T00:00:00Z')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('the pull request head', committed_at='2026-03-10T12:00:00Z')
        # What a pull request job checks out: a merge commit newer than every result here.
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--no-ff', '-m', 'merge', 'feature',
                            environment={'GIT_COMMITTER_DATE': '2026-03-10T18:00:00Z'})
        job = self.saved_run(head, base, {'budget-check-results-a': {'results.json': check_report(
            check_result('replayed', 3, ended_at='2026-03-09T23:00:00Z'),
            check_result('between', 4, ended_at='2026-03-10T15:00:00Z'),
            check_result('fresh', 5, ended_at='2026-03-10T12:30:00Z'))}})
        self.assertEqual(job.exit_code, 0, job.stdout)
        rows = job.rows()
        self.assertEqual({budget: rows[budget]['current'] for budget in rows}, {'replayed': 3.0, 'between': 4.0, 'fresh': 5.0})
        self.assertEqual(self.details('Notes on this run'), {'replayed': 'replayed from cache, measured 2026-03-09'},
                         'newer than the head though older than the merge commit, and restored just now: both fresh')
        self.assertEqual([note['id'] for note in job.saved('budget-run.json')['result_notes']], ['replayed'])

        # A checkout without the head commit cannot judge a replay: every number stands, and it says so.
        job = self.saved_run('0' * 40, base, {'budget-check-results-a': {'results.json': check_report(
            check_result('replayed', 3, ended_at='2026-03-09T23:00:00Z'))}})
        self.assertEqual(job.rows()['replayed']['current'], 3.0)
        self.assertNotIn('replayed from cache', job.markdown())
        self.assertIn('cannot tell replayed results from fresh ones', job.markdown())

    def assert_settled_rows(self, job, shown, absent):
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed().count('runs-here'), 1, 'a command that can run here runs once')
        rows = job.rows()
        self.assertEqual(rows['runs-here']['current'], 9.0)
        for budget, figure in shown.items():
            self.assertEqual(rows[budget]['current'], figure, budget)
        for budget in absent:
            self.assert_no_saved_result(job, budget)
        own = rows['job-seconds']
        self.assertEqual(own['verdict'], 'within', 'the action\'s own telemetry budget is this job\'s figure')
        self.assertAlmostEqual(own['current'], job.saved('report-job.json')['metrics']['report-command-seconds']['value'], places=6)
        self.assertEqual(job.outcomes['saved-results'], 'success')

    def test_absent_saved_results_read_only_as_absent(self):
        self.measured_catalog()
        base = self.seed_history(6)
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('change')
        # The journey's own figure, in an artifact, must not stand in for this job's.
        journey_figure = check_result('job-seconds', 1, file='.github/reporting/budgets.yaml', labels=['ci-report'],
                                      unit='seconds', threshold=120)

        # (a) One producer failed before saving; the other's artifact arrives.
        arrived = {'budget-check-results-linux': {'test.json': check_report(
            check_result('also-runnable', 21), check_result('test-only', 22), journey_figure)}}
        job = self.saved_run(head, base, arrived)
        self.assertEqual(self.executed(), ['runs-here'], 'the arriving artifact replaced also-runnable\'s command')
        self.assert_settled_rows(job, {'also-runnable': 21.0, 'test-only': 22.0}, ['other-producer'])

        # (b) A selected target's result is absent from an artifact that did arrive.
        job = self.saved_run(head, base, {'budget-check-results-linux': {'test.json': check_report(check_result('other-producer', 23))}})
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])
        self.assert_settled_rows(job, {'other-producer': 23.0}, ['test-only'])

        # (c) No artifact arrives at all: the command that can run does, once, and the rest say so.
        job = self.saved_run(head, base, {})
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])
        self.assert_settled_rows(job, {'also-runnable': 7.0}, ['test-only', 'other-producer'])
        self.assertEqual(len(self.host.comments), 1)

    def test_no_saved_result_stays_exact_beside_a_baseline_that_is_short(self):
        self.measured_catalog()
        base = self.repository.commit('catalog')
        job = self.saved_run(base, base, {})
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assert_no_saved_result(job, 'test-only', baseline_n=0)

        # The same run with the input empty keeps the catalog's reason, as it always has.
        empty = self.pull_request(base, base)
        self.assertEqual(empty.exit_code, 0, empty.stdout)
        self.assertIn('tool-only-a-test-job-has', empty.rows()['test-only']['unavailable'])
        self.assertNotIn(NO_SAVED, empty.markdown())

    def test_a_download_that_fails_is_a_diagnostic(self):
        self.measured_catalog()
        base = self.repository.commit('catalog')
        self.host.refuse_list_artifacts = True
        job = self.saved_run(base, base, {'budget-check-results-linux': {'test.json': check_report(check_result('test-only', 2))}})
        self.assertEqual(job.outcomes['saved-results'], 'failure')
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assert_no_saved_result(job, 'test-only', baseline_n=0)
        self.assertIn(f'downloading the {ARTIFACTS} artifacts failed', job.markdown())

    def test_omitted_budgets_run_nothing_show_nothing_and_are_counted(self):
        self.measured_catalog()
        extra = yaml.safe_load((self.repository.path / 'budgets.yaml').read_text())
        for entry in extra['budgets']:
            if entry['id'] in ('also-runnable', 'test-only'):
                entry['labels'] = ['not-measured-on-pr']
        self.repository.write('budgets.yaml', yaml.safe_dump(extra))
        base = self.repository.commit('catalog')
        inputs = {**SAVED_INPUTS, 'omit-labels': 'not-measured-on-pr, other-label'}
        job = self.saved_run(base, base, {'budget-check-results-linux': {'test.json': check_report(
            check_result('test-only', 2, labels=['not-measured-on-pr']))}}, inputs=inputs)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), ['runs-here'])
        self.assertEqual(set(job.rows()), {'other-producer', 'runs-here', 'job-seconds'})
        line = '2 budgets are left out because a pull request cannot measure them (label not-measured-on-pr).'
        body = self.host.comments[-1]['body']
        # The same line v0.2.0 gave, once, among the diagnostics inside the collapsed Details.
        self.assertEqual(len([text for text in body.splitlines() if 'left out because' in text]), 1, body)
        self.assertIn(f'\n- {line}\n', section(body, 'details'))
        self.assertFalse([text for text in body.splitlines() if 'test-only' in text], 'its saved result is ignored, with no line')
        saved = job.saved('budget-run.json')
        self.assertEqual({budget['id'] for budget in saved['catalog']},
                         {'also-runnable', 'test-only', 'other-producer', 'runs-here', 'job-seconds'})
        self.assertFalse({'also-runnable', 'test-only'} & {result['id'] for result in saved['results']['results']})
        self.assertFalse({'also-runnable', 'test-only'} & {row['id'] for row in saved['unavailable']})

        # Saved input still reproduces the rows that were shown.
        reproduced = harness.bounded_run(
            [str(job.temp / 'onebudgetspec-action/tools/onebudgetspec-github-action'), 'reproduce',
             '--input', str(job.out / 'comparison-input.json'), '--json'],
            capture_output=True, text=True, check=False, env=clean_environment())
        self.assertEqual({row['id'] for row in json.loads(reproduced.stdout)['rows']}, set(job.rows()))
        self.assertEqual(json.loads(reproduced.stdout)['rows'], job.saved('comparison-report.json')['rows'])

        # The line follows what matched: its count's grammar and the labels that carried a budget.
        single = self.pull_request(base, base, inputs={'token': 'real-token', 'omit-labels': 'absent-label'})
        self.assertNotIn('left out because', self.host.comments[-1]['body'], 'nothing carries it, so no line')
        self.assertEqual(len(single.rows()), 5)
        extra['budgets'][0]['labels'] = ['first-label', 'second-label']
        extra['budgets'][1]['labels'] = ['first-label']
        for entry in extra['budgets'][2:]:
            entry.pop('labels', None)
        self.repository.write('budgets.yaml', yaml.safe_dump(extra))
        changed = self.repository.commit('relabelled')
        one = self.pull_request(changed, base, inputs={'token': 'real-token', 'omit-labels': 'second-label'})
        self.assertIn('1 budget is left out because a pull request cannot measure it (label second-label).', one.markdown())
        both = self.pull_request(changed, base, inputs={'token': 'real-token', 'omit-labels': 'first-label\nsecond-label'})
        self.assertIn('2 budgets are left out because a pull request cannot measure them (labels first-label, second-label).',
                      both.markdown())

        # A base push omits them too, and the run it saves keeps them in its catalog.
        self.repository.git('checkout', '--quiet', 'main')
        pushed = self.base(changed, inputs={'token': 'real-token', 'omit-labels': 'first-label'})
        self.assertEqual(pushed.exit_code, 0, pushed.stdout)
        self.assertNotIn('also-runnable', self.executed())
        self.assertNotIn('also-runnable', pushed.rows())
        self.assertIn('also-runnable', {budget['id'] for budget in self.run_of(pushed)['catalog']})

    def merged_pull_request(self, *saved_runs, squash_adds=()):
        """A real pull request's real run or re-runs, one per `saved_runs`, then its squash onto main,
        which also adds the budgets `squash_adds` names, whose figures that run cannot hold.

        Answers its run, its head and the merge commit, with main checked out."""
        self.measured_catalog()
        base = self.repository.commit('catalog')
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('the pull request')
        self.next_run += 1
        run_id = self.next_run
        for attempt, artifacts in enumerate(saved_runs, start=1):
            for name, files in artifacts.items():
                self.host.attach(run_id, name, zipped(files), attempt=attempt)
            self.pull_request(head, base, run_id=run_id, attempt=attempt, inputs=SAVED_INPUTS)
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('merge', '--quiet', '--squash', 'feature')
        catalog = yaml.safe_load((self.repository.path / 'budgets.yaml').read_text())
        for budget in squash_adds:
            self.repository.write(f'values-{budget}', '9\n')
            catalog['budgets'].extend(yaml.safe_load(budgets_yaml([(budget, from_data(), {})]))['budgets'])
        self.repository.write('budgets.yaml', yaml.safe_dump(catalog))
        merge = self.repository.commit('squash')
        self.host.merge_pull_request(merge, head)
        return run_id, head, merge

    def test_a_base_push_records_the_merged_pull_requests_figures(self):
        over_100_kb = 'x' * 120_000
        first = check_report(check_result('also-runnable', 100), check_result('test-only', 101, detail=over_100_kb))
        newer = check_report(check_result('also-runnable', 40, detail=over_100_kb), check_result('test-only', 200),
                             check_result('other-producer', 120, threshold=100, detail=over_100_kb),
                             check_result('job-seconds', 1, file='.github/reporting/budgets.yaml', labels=['ci-report'],
                                          unit='seconds', threshold=120))
        name = 'budget-check-results-linux'
        run_id, head, merge = self.merged_pull_request({name: {'r.json': first}}, {name: {'r.json': newer}},
                                                       squash_adds=['added-by-the-merge'])

        # A re-run left two artifacts of one name, and the listing puts the newer first.
        self.assertEqual(len([a for a in self.host.artifacts[str(run_id)] if a['name'] == 'budget-results']), 2)
        merged_run = json.loads(self.host.artifact_files(run_id)['budget-run.json'])
        artifact = {result['id']: result for result in merged_run['results']['results']}
        self.assertEqual(artifact['test-only']['actual'], 200.0)
        self.assertIsNotNone(artifact['also-runnable']['detail'], 'the merged run\'s own artifact keeps it')

        self.host.clear_requests()
        job = self.base(merge)
        self.assertEqual(job.exit_code, 1, 'other-producer is over, as the merged run recorded')
        self.assertEqual(self.executed(), ['added-by-the-merge'], 'a figure the merged run holds runs no command')
        self.assertEqual(self.host.count(f'/commits/{merge}/pulls'), 1)
        self.assertEqual(self.host.count(rf'/actions/runs\?per_page=100&head_sha={head}$'), 1)
        self.assertEqual(self.host.count(r'/actions/artifacts\?name=budget-results&'), 1,
                         'for the merged run, and for the pushes no rolling entry carries')
        self.assertEqual(self.host.count(rf'/actions/runs\?per_page=100&head_sha={merge}$'), 0,
                         'rolling forward names no workflow')
        entry = self.run_of(job)
        self.assertEqual(entry['head_sha'], merge)
        results = {result['id']: result for result in entry['results']['results']}
        for budget in ('also-runnable', 'test-only', 'other-producer', 'runs-here'):
            self.assertEqual(results[budget]['actual'], artifact[budget]['actual'], budget)
            self.assertEqual(results[budget]['verdict'], artifact[budget]['verdict'], budget)
            self.assertEqual(results[budget]['ended_at'], artifact[budget]['ended_at'], budget)
            self.assertIsNone(results[budget]['detail'], budget)
        self.assertEqual(results['test-only']['actual'], 200.0, 'the newer attempt')
        self.assertEqual(results['other-producer']['verdict'], 'over')
        self.assertEqual(results['added-by-the-merge']['actual'], 9.0, 'the merged run held none, so it ran here')
        own = results['job-seconds']
        self.assertAlmostEqual(own['actual'], job.saved('report-job.json')['metrics']['report-command-seconds']['value'], places=6)
        self.assertNotEqual(own['actual'], artifact['job-seconds']['actual'], 'this job\'s own figure')
        self.assertLess(len(json.dumps(entry)), 20_000, 'the saved run stays small')
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertEqual(metric['value'], self.host.count(''), 'the job counted its merged-run reads')
        self.assertIn(f'4 rows are the figures of merged pull request #1\'s run {run_id}', job.markdown())

        # A later pull request reads them as its baseline.
        self.repository.git('checkout', '--quiet', '-b', 'later')
        later_head = self.repository.commit('a later change')
        later = self.saved_run(later_head, merge, {})
        rows = later.rows()
        self.assertEqual(rows['test-only']['baseline_n'], 1)
        self.assertEqual(rows['other-producer']['baseline_n'], 1)
        baseline = later.saved('comparison-input.json')['baseline']
        self.assertEqual([run['head_sha'] for run in baseline], [merge])
        self.assertEqual({r['id']: r['actual'] for r in baseline[0]['results']['results']}['test-only'], 200.0)

    def test_a_base_push_without_a_merged_run_ends_as_it_would_have(self):
        run_id, head, merge = self.merged_pull_request({})
        name = 'budget-results'
        nothing = f'found no unexpired {name} artifact of pull request #1\'s pull_request runs at {head}'

        # An expired artifact: the listing answers and the archive is never read.
        for artifact in self.host.artifacts[str(run_id)]:
            artifact['expired'] = True
        self.host.clear_requests()
        expired = self.base(merge)
        self.assertEqual(expired.exit_code, 0, expired.stdout)
        self.assertIn(f'named_artifacts {nothing}', expired.markdown())
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])
        self.assertIn('tool-only-a-test-job-has', expired.rows()['test-only']['unavailable'])
        self.assertEqual(self.host.count('/actions/artifacts/[0-9]+/zip'), 0, 'no archive of the merged run')
        self.assertEqual(self.host.count(f'/commits/{merge}/pulls'), 1)
        self.assertEqual(self.host.count(rf'/actions/artifacts\?name={name}&'), 1,
                         'for the merged run, and for the pushes no rolling entry carries')

        # No run of it left such an artifact: stops at the listing, in 3 requests.
        self.host.artifacts[str(run_id)] = []
        missing = self.base(merge)
        self.assertEqual(missing.exit_code, 0, missing.stdout)
        self.assertIn(f'named_artifacts {nothing}', missing.markdown())
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])

        # A commit whose pull request is open, or that has none: 1 request, as today.
        self.host.pulls[merge] = [{'number': 2, 'title': 'open', 'state': 'open', 'base': {'ref': 'main'},
                                   'created_at': '2026-11-01T00:00:00Z', 'merged_at': None, 'merge_commit_sha': None,
                                   'head': {'sha': head}}]
        self.host.clear_requests()
        none = self.base(merge)
        self.assertEqual(none.exit_code, 0, none.stdout)
        self.assertIn(f'merged_change found no pull request whose merge made commit {merge}', none.markdown())
        self.assertEqual(self.host.count(f'head_sha={head}'), 0)
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])
        results = {r['id']: r for r in self.run_of(none)['results']['results']}
        self.assertEqual((results['also-runnable']['actual'], results['runs-here']['actual']), (7.0, 9.0))
        self.assertEqual(none.rows()['job-seconds']['verdict'], 'within')

        # GitHub refusing the lookup is the same: a diagnostic and a green job.
        self.host.refuse.append({'path': '/pulls$', 'status': 500, 'times': 5})
        refused = self.base(merge)
        self.assertEqual(refused.exit_code, 0, refused.stdout)
        self.assertIn('merged pull request\'s figures not read', refused.markdown())
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])

    def test_a_merged_artifact_that_cannot_stand_leaves_the_rows_as_they_were(self):
        run_id, _, merge = self.merged_pull_request({})
        run = json.loads(self.host.artifact_files(run_id)['budget-run.json'])
        for archive, reason in [
            (b'not an archive', 'not a readable archive'),
            (zipped({'report.md': 'no results here'}), 'no budget-run.json'),
            (zipped({'budget-run.json': 'not json'}), 'budget-run.json is not a readable saved run'),
            (zipped({'budget-run.json': json.dumps({'results': []})}), 'budget-run.json is not a readable saved run'),
            (zipped({'budget-run.json': json.dumps({**run, 'head_sha': merge})}), f'measured {merge}, not pull request #1\'s last head'),
        ]:
            self.host.attach(run_id, 'budget-results', archive)
            job = self.base(merge)
            self.assertEqual(job.exit_code, 0, job.stdout)
            self.assertIn(reason, job.markdown())
            self.assertEqual(self.executed(), ['also-runnable', 'runs-here'], reason)

        # A figure contradicting this commit's catalog, or one that errored, leaves only its own row.
        results = {result['id']: result for result in run['results']['results']}
        results['also-runnable']['threshold'] = 7.0
        results['runs-here'] = {**results['runs-here'], 'verdict': 'error', 'actual': None, 'headroom': None,
                                'headroom_percent': None, 'error': 'it failed there'}
        run['results']['results'] = list(results.values())
        self.host.attach(run_id, 'budget-results', zipped({'budget-run.json': json.dumps(run)}))
        job = self.base(merge)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), ['also-runnable', 'runs-here'])
        self.assertIn(f"also-runnable's figure from merged pull request #1's run {run_id} ignored", job.markdown())

        # A pull request whose head has no pull_request run stops at that read.
        self.host.runs = [item for item in self.host.runs if item['event'] != 'pull_request']
        self.host.clear_requests()
        job = self.base(merge)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('commit_runs found no pull_request run at pull request #1\'s last head', job.markdown())
        for artifact in self.host.artifacts[str(run_id)]:
            self.assertEqual(self.host.count(f'/actions/artifacts/{artifact["id"]}/zip'), 0, 'no archive of that run')

    def test_the_one_comment_holds_the_jobs_own_figure(self):
        self.measured_catalog()
        base = self.repository.commit('catalog')
        job = self.saved_run(base, base, {})
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.host.count(r'/issues/1/comments$'), 1)
        self.assertEqual(len(self.host.comment_write_times), 1, 'one write, once the figure is known')
        place, cells = self.row_text('job-seconds')
        telemetry = job.saved('report-job.json')
        seconds = telemetry['metrics']['report-command-seconds']
        self.assertEqual(place, 'within')
        self.assertEqual(cells, [f'{figure(seconds["value"])} seconds<br>baseline 0/5<br>No expected range'])
        self.assertNotIn('measured once', self.host.comments[0]['body'])
        # The interval the saved file records ended before the post left.
        started = float((job.temp / 'onebudgetspec-action/started-at').read_text())
        self.assertLess(started + seconds['value'], self.host.comment_write_times[0])
        self.assertIn('before the comment post', seconds['detail'])
        requests = telemetry['metrics'][API_METRIC]
        self.assertEqual(requests['value'], self.host.count(''), 'the saved file holds the post\'s requests too')
        self.assertRegex(requests['detail'], r'delivery=[1-9]')
        # What the own command read was written before the post, and says so.
        read = json.loads((self.repository.path / '.github/reporting/.telemetry/report-job.json').read_text())
        self.assertIn('delivery=pending', read['metrics'][API_METRIC]['detail'])
        self.assertLess(read['metrics'][API_METRIC]['value'], requests['value'])
        # The main upload, saved before that, holds a true reason and no verdict for it.
        main = json.loads(self.host.artifact_files(job.run_id, 'budget-results-main')['budget-run.json'])
        self.assertEqual([row['reason'] for row in main['unavailable'] if row['id'] == 'job-seconds'][0].split(':')[0],
                         'not judged when this file was saved')
        # The completed comment and the completed artifact agree.
        self.assertEqual(json.loads(self.host.artifact_files(job.run_id)['comparison-report.json'])['rows'],
                         job.saved('comparison-report.json')['rows'])

    def test_the_comment_still_posts_when_the_own_budget_cannot_judge(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        no_metric = ['onebudgetspec-github-action', 'telemetry', '--metric', 'no-such-metric', '--input', '.telemetry/job.json']
        self.repository.write('.github/reporting/budgets.yaml', budgets_yaml([
            ('own-shadow', no_metric, {'labels': ['provisional']}),
            ('own-enforced', no_metric, {}),
        ]))
        base = self.repository.commit('catalog')
        job = self.pull_request(base, base)
        self.assertEqual(self.host.count(r'/issues/1/comments$'), 1)
        self.assertEqual(len(self.host.comment_write_times), 1)
        self.assertEqual(job.exit_code, 3, job.stdout)
        self.assertEqual(self.row_text('own-shadow'), ('not-measured', 'no result this run (report-only) · baseline 0/5'))
        self.assertEqual(self.row_text('own-enforced'), ('attention', ['—<br>baseline 0/5', 'Error']))
        reasons = self.details('Why some figures are missing')
        self.assertIn('no-such-metric', reasons['own-shadow'])
        self.assertIn('no-such-metric', reasons['own-enforced'])
        self.assertIn('no-such-metric', job.rows()['own-enforced']['unavailable'])
        self.assertNotIn('not judged', self.host.comments[0]['body'])

    def test_a_repository_with_no_own_command_posts_once_and_uploads_once(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        base = self.repository.commit('catalog')
        job = self.pull_request(base, base)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(len(self.host.comment_write_times), 1)
        self.assertEqual(self.host.count(r'/issues/1/comments$'), 1)
        self.assertEqual(job.outcomes['main-upload'], 'success')
        self.assertNotIn('final-upload', job.outcomes)
        self.assertIsNotNone(self.host.artifact_files(job.run_id))
        self.assertEqual(self.row_text('steady'), ('within', ['5.00 count<br>baseline 0/5<br>No expected range']))


class Forks(Journey):
    def test_fork_gets_a_read_only_summary_and_no_credential(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('token-free', ['bash', '-c', f'{COUNT} [ -z "$GH_TOKEN$GITHUB_TOKEN" ]; echo "{{\\"value\\": $?}}" > "$ONEBUDGETSPEC_RESULT"'], {}),
            ('needs-host', ['bash', '-c', 'gh api repos/owner/repo/commits/main'], {}),
        ]))
        base = self.base(self.repository.commit('catalog'))
        self.repository.git('checkout', '--quiet', '-b', 'fork-change')
        head = self.repository.commit('fork change')
        self.host.clear_requests()
        job = self.pull_request(head, base.sha, head_repository='someone/fork')
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.host.comments, [])
        self.assertEqual(self.host.count('comments|graphql'), 0, 'no comment is even read')
        self.assertEqual(self.host.count('commits/main'), 0, 'no budget command reached the host')
        rows = job.rows()
        self.assertEqual(rows['token-free']['current'], 0.0, 'the fork command saw no token')
        self.assertEqual(rows['token-free']['baseline_n'], 1, 'the baseline is still readable')
        self.assertEqual(json.loads(self.host.artifact_files(base.run_id)['budget-run.json'])['results']['results'][0]['actual'],
                         1.0, 'a base run does hold the token')
        self.assertIn('no GitHub credential', rows['needs-host']['unavailable'])
        self.assertIn('someone/fork', job.summary)
        self.assertIsNotNone(self.host.artifact_files(job.run_id))
        self.assertIsNone(self.host.artifact_files(job.run_id, 'budget-history'))
        self.assertNotIn('history-update.json', self.host.artifact_files(job.run_id))

    def test_privileged_events_run_no_command(self):
        self.repository.write('budgets.yaml', budgets_yaml([('would-run', reported(500), {})]))
        head = self.repository.commit('fork code')
        job = self.job('pull_request_target', head, event=event_pull_request(1, head, head, 'someone/fork'), base_ref='main')
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), [])
        self.assertIn('privileged', job.rows()['would-run']['unavailable'])
        self.assertEqual(self.host.count(''), 0, 'no GitHub API request at all')
        self.assertEqual(self.host.transferred('artifact-service'), 2, 'the one saved result upload')


class History(Journey):
    def catalog_one(self, value=5):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(value), {})]))

    def test_the_base_history_holds_every_push_and_a_rerun_replaces_its_entry(self):
        self.catalog_one()
        self.repository.commit('catalog')
        heads = []
        for _ in range(3):
            job = self.base()
            heads.append(job.sha)
        history = self.history_after(job)
        self.assertEqual(harness.held(history), heads)
        self.assertEqual(history['repository'], 'owner/repo')
        rerun = self.base(job.sha, run_id=job.run_id, attempt=2)
        self.assertEqual(rerun.exit_code, 0)
        history = self.history_after(rerun)
        self.assertEqual(harness.held(history), heads)
        self.assertEqual(history['runs'][-1]['attempt'], 2)

    def test_failed_upload_leaves_the_prior_artifact_and_discloses_the_loss(self):
        self.catalog_one()
        first = self.base(self.repository.commit('catalog'))
        self.host.upload_failures = 1
        failed = self.base()
        self.assertEqual(failed.exit_code, 0, failed.stdout)
        self.assertEqual(failed.outcomes['main-upload'], 'failure')
        self.assertNotIn('history-upload', failed.outcomes, 'no entry carries results that are lost')
        self.assertIsNone(self.host.artifact_files(failed.run_id))
        self.assertIn('the previous artifact stays intact', failed.markdown())
        self.assertIsNotNone(self.host.artifact_files(first.run_id))
        following = self.base()
        self.assertEqual(harness.held(self.history_after(following)), [first.sha, following.sha])
        self.assert_loss_disclosed(following, failed)

    def assert_loss_disclosed(self, following, failed):
        """The failed push's commit reads as a gap nothing could fill, by reason alone."""
        details = section(following.markdown(), 'details')
        self.assertIn('\n- 1 missing base commit(s) stay gaps: merged_change found no pull request whose merge made '
                      'commit its commit\n', details)
        self.assertNotIn(failed.sha[:7], details)
        self.assertNotIn(f'run {failed.run_id}', details)

    def own_catalog(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5), {}),
            ('job-seconds', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['ci-report']}),
        ]))

    def test_failed_final_persistence_leaves_accurate_results_and_counts(self):
        self.own_catalog()
        first = self.base(self.repository.commit('catalog'))
        self.host.clear_requests()
        self.host.uploads_before_failing = 1
        self.host.upload_failures = 1
        failed = self.base()
        self.assertEqual(failed.exit_code, 0, failed.stdout)
        self.assertEqual(failed.outcomes['main-upload'], 'success')
        self.assertEqual(failed.outcomes['final-upload'], 'failure')
        self.assertIn('artifact budget-results-main holds the results', failed.summary)
        # The main results survive, saying truthfully what they do not hold.
        files = self.host.artifact_files(failed.run_id, 'budget-results-main')
        saved = json.loads(files['budget-run.json'])
        self.assertEqual([r['id'] for r in saved['results']['results']], ['steady'])
        self.assertIn('not judged when this file was saved', next(r['reason'] for r in saved['unavailable'] if r['id'] == 'job-seconds'))
        self.assertIsNone(self.host.artifact_files(failed.run_id), 'no half-written final artifact')
        # The count saved before any upload equals everything the API received: uploads, failed
        # or not, are transfers, and were tried and recorded without entering the figure.
        interim = json.loads(files['report-job.json'])
        metric = interim['metrics']['report-github-api-requests-per-run']
        self.assertEqual(metric['value'], self.host.count(''), self.host.requests)
        self.assertIn('still pending', interim['persistence'])
        self.assertEqual(self.host.transferred('artifact-service'), 3, 'create and finalize, then the refused create')
        self.assertEqual(self.host.transferred('blob-storage'), 2)
        # The commit is lost from the history, as the summary says, and the next push goes on without it.
        self.assertIn('this commit is lost from the base history', failed.summary)
        following = self.base()
        self.assertEqual(harness.held(self.history_after(following)), [first.sha, following.sha])
        self.assertEqual(following.outcomes['final-upload'], 'success')

    def only_own_measures_catalog(self, own=OWN, labels=('ci-report',)):
        """A repository whose catalog budgets cannot run in the job, leaving only its own."""
        self.repository.write('budgets.yaml', budgets_yaml([
            ('needs-a-tool', ['no-such-tool-on-this-runner', '--measure'], {}),
            ('needs-predecessor', ['cat', '.telemetry/predecessor.json'], {}),
            ('job-seconds', own, {'unit': 'seconds', 'threshold': 120, 'labels': list(labels)}),
        ]))

    def test_a_base_run_measuring_only_its_own_budget_gives_pull_requests_a_baseline(self):
        self.only_own_measures_catalog()
        first = self.base(self.repository.commit('catalog'))
        self.assertEqual(first.exit_code, 0, first.stdout)
        self.assertEqual(first.outcomes['final-upload'], 'success')
        main = json.loads(self.host.artifact_files(first.run_id, 'budget-results-main')['budget-run.json'])
        self.assertEqual(main['results']['results'], [], 'nothing is measured before the own command')
        self.assertEqual(harness.held(self.history_after(first)), [first.sha])
        [own] = self.run_of(first)['results']['results']
        self.assertEqual(own['id'], 'job-seconds')
        self.assertEqual(own['verdict'], 'within')
        self.assertGreater(own['actual'], 0)
        self.assertEqual(sorted(row['id'] for row in self.run_of(first)['unavailable']),
                         ['needs-a-tool', 'needs-predecessor'])
        self.assert_no_checkpoint(first, 'one is due in 19 more base commit(s), as checkpoints.every is 20')

        # The next push carries it forward, and a rerun replaces its own entry.
        second = self.base()
        self.assertEqual(harness.held(self.history_after(second)), [first.sha, second.sha])
        self.assert_no_checkpoint(second, 'one is due in 18 more base commit(s)')
        rerun = self.base(second.sha, run_id=second.run_id, attempt=2)
        history = self.history_after(rerun)
        self.assertEqual(harness.held(history), [first.sha, second.sha])
        self.assertEqual(history['runs'][-1]['attempt'], 2)

        # A pull request reads that file: its comment and its saved report both show the samples.
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        job = self.pull_request(self.repository.commit('a change'), second.sha)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.rows()['job-seconds']['baseline_n'], 2, job.markdown())
        self.assertEqual(job.rows()['needs-a-tool']['baseline_n'], 0)
        [(place, cells)] = placements(self.host.comments[0]['body'], 'job-seconds')
        self.assertEqual(place, 'within')
        self.assertTrue(cells[0].endswith(' seconds<br>baseline 2/5<br>No expected range'), cells)

    def test_a_base_run_whose_only_budget_cannot_measure_saves_no_checkpoint(self):
        # With no own command at all, nothing is left for `finish` to decide.
        self.repository.write('budgets.yaml', budgets_yaml([
            ('needs-a-tool', ['no-such-tool-on-this-runner', '--measure'], {}),
        ]))
        nothing = self.base(self.repository.commit('catalog'), environment=self.checkpointing())
        self.assertEqual(nothing.exit_code, 0, nothing.stdout)
        self.assertIsNotNone(self.host.artifact_files(nothing.run_id))
        self.assert_no_checkpoint(nothing, UNMEASURED)

        # An own command that fails measures nothing either, enforced or report-only.
        unreadable = [*OWN[:2], '--metric', 'no-such-metric', *OWN[4:]]
        self.only_own_measures_catalog(own=unreadable)
        enforced = self.base(self.repository.commit('an enforced own command that errors'), environment=self.checkpointing())
        self.assertEqual(enforced.exit_code, 3, enforced.stdout)
        self.assertEqual(enforced.outcomes['final-upload'], 'success')
        self.assertEqual(enforced.rows()['job-seconds']['verdict'], 'error')
        self.assert_no_checkpoint(enforced, UNMEASURED)

        self.only_own_measures_catalog(own=unreadable, labels=['provisional'])
        shadow = self.base(self.repository.commit('a report-only own command that fails'), environment=self.checkpointing())
        self.assertEqual(shadow.exit_code, 0, shadow.stdout)
        self.assertIn('report-only measurement failed', shadow.rows()['job-seconds']['unavailable'])
        self.assert_no_checkpoint(shadow, UNMEASURED)

        # An errored row with no figure beside it is not a measurement in the report phase either.
        self.repository.write('budgets.yaml', budgets_yaml([('broken', ['bash', '-c', f'{COUNT} exit 9'], {})]))
        broken = self.base(self.repository.commit('a command that errors'), environment=self.checkpointing())
        self.assertEqual(broken.exit_code, 3, broken.stdout)
        self.assert_no_checkpoint(broken, UNMEASURED)

        # The checkpoint stayed due, so the push that measures again saves it, and holds its figure alone.
        self.only_own_measures_catalog()
        again = self.base(self.repository.commit('measures again'), environment=self.checkpointing())
        saved = json.loads(self.host.artifact_files(again.run_id, 'budget-history-rolling')['budget-history.json'])
        measured = [sha for sha, run in zip(harness.held(saved), saved['runs'])
                    if any(figure is not None for _, figure, *_ in run['results'])]
        self.assertEqual(measured, [again.sha])

    def test_a_base_run_with_measured_budgets_keeps_its_rows_and_holds_its_own_once(self):
        self.own_catalog()
        first = self.base(self.repository.commit('catalog'))
        second = self.base()
        history = self.history_after(second)
        self.assertEqual(harness.held(history), [first.sha, second.sha])
        self.assertEqual([len(run['results']) for run in history['runs']], [2, 2])
        for run in (self.run_of(first), self.run_of(second)):
            results = {result['id']: result for result in run['results']['results']}
            self.assertEqual(sorted(result['id'] for result in run['results']['results']), ['job-seconds', 'steady'])
            self.assertEqual(results['steady']['actual'], 5.0)
            self.assertEqual(results['job-seconds']['verdict'], 'within')
            self.assertEqual(run['unavailable'], [])
        # The report-phase upload already held the rest; the final one adds only the own verdict.
        main = json.loads(self.host.artifact_files(second.run_id, 'budget-results-main')['budget-run.json'])
        self.assertEqual([r['id'] for r in main['results']['results']], ['steady'])

    def test_a_retried_artifact_service_call_is_a_transfer_and_the_count_holds(self):
        self.own_catalog()
        self.repository.commit('catalog')
        self.host.clear_requests()
        self.host.transient_finalize_failures = 1
        job = self.base()
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.host.transferred('artifact-service'), 7,
                         'three uploads, the rolling entry among them, and the real client retry')
        metric = job.saved('report-job.json')['metrics']['report-github-api-requests-per-run']
        self.assertEqual(metric['value'], self.host.count(''))

    def test_real_gh_exchanges_are_counted_not_its_invocations(self):
        graphql = 'query($endCursor: String) { pagedItems(after: $endCursor) { nodes pageInfo { hasNextPage endCursor } } }'
        self.repository.write('budgets.yaml', budgets_yaml([
            ('one-paged-rest-call', reported(1, 'gh api --paginate repos/owner/repo/items > /dev/null || exit 1;'), {}),
            ('one-paged-graphql-call', reported(1, f"gh api graphql --paginate -f query='{graphql}' > /dev/null || exit 1;"), {}),
            ('not-the-api-verb', reported(1, 'gh repo view owner/repo --json name > /dev/null || exit 1;'), {}),
            ('no-request-at-all', reported(1, 'gh --version > /dev/null || exit 1;'), {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]))
        self.repository.commit('catalog')
        self.host.clear_requests()
        job = self.base()
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.host.count('/items'), 3, 'one invocation, three pages')
        self.assertEqual(self.host.count('^/graphql$'), 3, 'one invocation with two pages, and gh repo view')
        metric = job.saved('report-job.json')['metrics']['report-github-api-requests-per-run']
        self.assertEqual(metric['value'], self.host.count(''), self.host.requests)
        self.assertIn('commands=6', metric['detail'])
        saved = job.saved('budget-run.json')['results']['results']
        self.assertEqual({r['verdict'] for r in saved}, {'within'}, 'each command really got its answers')
        # The request lines are this tool's reading, never a command's output.
        self.assertNotIn('* Request', job.stdout)

    def test_debug_output_a_command_asked_for_stays(self):
        stderr = Path(self.counts_directory.name) / 'stderr'
        self.repository.write('budgets.yaml', budgets_yaml([
            ('asks-for-debug', reported(1, f'GH_DEBUG=api gh api repos/owner/repo/commits/a > /dev/null 2> {stderr} || exit 1;'), {}),
        ]))
        job = self.base(self.repository.commit('catalog'))
        self.assertIn('* Request to', stderr.read_text())
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertEqual(metric['value'], self.host.count(''))

    def test_missing_request_instrumentation_is_unavailable_never_an_estimate(self):
        # A gh that answers without saying what it sent: the count cannot be established.
        silent = Path(self.counts_directory.name) / 'silent-gh'
        silent.write_text('#!/usr/bin/env bash\necho "{}"\n')
        silent.chmod(0o755)
        own = ['onebudgetspec-github-action', 'telemetry', '--metric', API_METRIC, '--input', '.telemetry/report-job.json']
        catalog = [
            ('reads', reported(1, 'gh api anything > /dev/null || exit 1;'), {}),
            ('own-requests', own, {'unit': 'requests', 'threshold': 20}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]
        self.repository.write('budgets.yaml', budgets_yaml(catalog))
        environment = {'ONEVCS_GH': str(silent), 'JOURNEY_COUNTS': str(self.counts)}
        job = self.base(self.repository.commit('catalog'), environment=environment)
        self.assertEqual(job.exit_code, 0, job.stdout)
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertIsNone(metric['value'], 'no passing number stands in for an unknown count')
        self.assertIn('no record of its requests', metric['unavailable'])
        rows = job.rows()
        self.assertIn('no record of its requests', rows['own-requests']['unavailable'])
        self.assertNotIn('verdict', rows['own-requests'])
        self.assertEqual(rows['own-seconds']['verdict'], 'within', 'a metric that is known still reports')
        self.assertEqual(rows['reads']['verdict'], 'within')
        # A known overrun under the same gap is still the ordinary failure.
        self.repository.write('budgets.yaml', budgets_yaml([*catalog, ('over-budget', reported(500), {})]))
        job = self.base(self.repository.commit('over'), environment=environment)
        self.assertEqual(job.exit_code, 1, job.stdout)
        self.assertEqual(job.rows()['over-budget']['verdict'], 'over')
        self.assertIsNone(job.saved('report-job.json')['metrics'][API_METRIC]['value'])

    def test_a_failed_gh_api_call_with_no_request_line_is_unavailable_too(self):
        # The real gh refuses this before sending anything, and everything else it does is on record.
        refused = 'gh api --no-such-flag repos/owner/repo/commits/refused > /dev/null'
        own = ['onebudgetspec-github-action', 'telemetry', '--metric', API_METRIC, '--input', '.telemetry/report-job.json']
        catalog = [
            ('counted', reported(1, READS_REST), {}),
            ('own-requests', own, {'unit': 'requests', 'threshold': 20}),
        ]
        self.repository.write('budgets.yaml', budgets_yaml(catalog))
        self.repository.commit('control')
        self.host.clear_requests()
        job = self.base()
        self.assertEqual(job.saved('report-job.json')['metrics'][API_METRIC]['value'], self.host.count(''),
                         'with every gh api call on record the same job has its number')
        for budget, read, expectation in (
            ('tolerates-failure', f'{refused} 2>&1 || true;', 'within'),
            ('fails', f'{refused} || exit 1;', 'report-only measurement failed'),
        ):
            with self.subTest(budget):
                self.repository.write('budgets.yaml', budgets_yaml([*catalog, (budget, reported(1, read), {'labels': ['provisional']})]))
                job = self.base(self.repository.commit(budget))
                self.assertEqual(job.exit_code, 0, job.stdout)
                metric = job.saved('report-job.json')['metrics'][API_METRIC]
                self.assertIsNone(metric['value'], 'no number stands in for an unknown count')
                self.assertIn('no record of its requests', metric['unavailable'])
                rows = job.rows()
                if expectation == 'within':
                    self.assertEqual(rows[budget]['verdict'], expectation)
                else:
                    self.assertNotIn('verdict', rows[budget])
                    self.assertIn(expectation, rows[budget]['unavailable'])
                self.assertIn('no record of its requests', rows['own-requests']['unavailable'])
                self.assertNotIn('verdict', rows['own-requests'])
                self.assertEqual(rows['counted']['verdict'], 'within')

    def test_a_gh_that_cannot_start_gives_no_record_either(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('tolerates-failure', reported(1, 'gh api repos/owner/repo/commits/a > /dev/null 2>&1 || true;'), {}),
        ]))
        job = self.base(self.repository.commit('catalog'), environment={'ONEVCS_GH': '/nonexistent/gh', 'JOURNEY_COUNTS': str(self.counts)})
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertIsNone(metric['value'], job.stdout)
        self.assertIn('no record of its requests', metric['unavailable'])

    def test_other_verbs_with_no_request_line_count_as_zero_and_the_telemetry_says_so(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('local-verb', reported(1, 'gh auth token > /dev/null || exit 1;'), {}),
            ('reads', reported(1, READS_REST), {}),
        ]))
        self.repository.commit('catalog')
        self.host.clear_requests()
        job = self.base()
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.rows()['local-verb']['verdict'], 'within')
        saved = job.saved('report-job.json')
        self.assertEqual(saved['metrics'][API_METRIC]['value'], self.host.count(''), 'the local verb adds nothing')
        self.assertIn('other than api that shows no request line counts as zero', saved['scope'])
        self.assertIn('requests from any other client are not seen', saved['scope'])

    def test_a_gh_api_call_that_shows_only_a_storage_transfer_is_on_record(self):
        transfer = 'gh api http://storage.github.localhost/simple/onebudgetspec-cli/ > /dev/null || exit 1;'
        self.repository.write('budgets.yaml', budgets_yaml([('transfer', reported(1, transfer), {})]))
        self.repository.commit('catalog')
        self.host.clear_requests()
        job = self.base()
        self.assertTrue(any('storage.github.localhost' in path for _, _, path in self.host.transfers), job.stdout)
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertEqual(metric['value'], self.host.count(''), 'a transfer is neither a request nor an unknown')

    def test_a_command_reading_github_through_curl_reconciles_at_the_boundary(self):
        read = 'curl -fsS -H "Authorization: Bearer $GH_TOKEN" http://api.github.localhost/repos/owner/repo/commits/curl > /dev/null || exit 1;'
        self.repository.write('budgets.yaml', budgets_yaml([
            ('reads-with-curl', reported(1, read), {}),
            ('reads-with-gh', reported(1, READS_REST), {}),
        ]))
        self.repository.commit('catalog')
        self.host.clear_requests()
        job = self.base()
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(self.executed(), ['reads-with-curl', 'reads-with-gh'])
        self.assertEqual(job.rows()['reads-with-curl']['verdict'], 'within')
        self.assertEqual(self.host.count('commits/curl'), 1)
        self.assertEqual(self.host.requests_not_through_gh, 1, 'the boundary knows the client')
        saved = job.saved('report-job.json')
        self.assertEqual(saved['metrics'][API_METRIC]['value'] + self.host.requests_not_through_gh, self.host.count(''))
        self.assertIn('only requests made through gh', saved['scope'])

    def test_a_runaway_command_stops_at_the_process_limit(self):
        # A chain of the kind the limit exists for: each link starts the next and waits for it.
        script = Path(self.counts_directory.name) / 'runaway'
        script.write_text('#!/usr/bin/env bash\nsleep 30 &\n"$0"\n')
        script.chmod(0o755)
        with self.assertRaisesRegex(AssertionError, 'ran away'):
            harness.bounded_run([str(script)])

    def test_a_gh_that_resolves_back_to_the_counter_cannot_loop(self):
        looping = Path(self.counts_directory.name) / 'looping-gh'
        looping.write_text('#!/usr/bin/env bash\nexec gh "$@"\n')
        looping.chmod(0o755)
        self.repository.write('budgets.yaml', budgets_yaml([('reads', ['bash', '-c', 'gh api repos/owner/repo/commits/a'], {})]))
        job = self.base(self.repository.commit('catalog'), environment={'ONEVCS_GH': str(looping)})
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('needs the GitHub CLI', job.rows()['reads']['unavailable'])

    def test_plugin_follows_real_pages_and_every_page_is_counted(self):
        self.own_catalog()
        self.repository.commit('catalog')
        first = self.base()
        # The results' entries lie on their listing's second page, behind an unrelated run's.
        unrelated = {'id': 999, 'name': 'budget-results', 'size_in_bytes': 1, 'expired': False,
                     'created_at': '2026-11-01T00:00:00Z', 'expires_at': None,
                     'workflow_run': {'id': 999, 'repository_id': 1, 'head_repository_id': 1, 'head_branch': 'other',
                                      'head_sha': '0' * 40}}
        self.host.artifact_pages = lambda listed: ([[unrelated], listed] if listed[0]['name'] == 'budget-results' else [listed])
        self.host.clear_requests()
        routed = {'ONEVCS_GH': str(harness.ROUTE_API_ORIGIN), 'JOURNEY_COUNTS': str(self.counts)}
        job = self.base(environment=routed)
        self.assertEqual(job.exit_code, 0, job.stdout)
        # The push before listed no results, so this one lists them over both pages, to their end.
        self.assertEqual(self.host.count(r'/artifacts\?name=budget-history-rolling&'), 1, self.host.requests)
        self.assertEqual(self.host.count(r'/artifacts\?name=budget-history&'), 0, self.host.requests)
        self.assertEqual(self.host.count(r'/artifacts\?name=budget-results&'), 2, self.host.requests)
        metric = job.saved('report-job.json')['metrics'][API_METRIC]
        self.assertEqual(metric['value'], self.host.count(''))
        # Beyond the rolling read's cost: the merged-run lookup finding no pull request.
        self.assertIn('archive=5 (history QueryCost 4, the rest merged-run reads and retries)', metric['detail'])
        # Provenance held across the pages: the unrelated artifact on the first was never read.
        self.assertEqual(self.host.count('/artifacts/999/'), 0)
        self.host.artifact_pages, paged = None, self.host.artifact_pages
        self.assertEqual(harness.held(self.history_after(job)), [first.sha, job.sha])
        self.host.artifact_pages = paged
        # A later page that fails, the newest entry listed before lying on it: the baseline is
        # unavailable, its request still counted.
        newer = {**unrelated, 'id': 9999}
        self.host.artifact_pages = lambda listed: ([[newer], [unrelated, *listed]] if listed[0]['name'] == 'budget-results'
                                                   else [listed])
        self.host.refuse.append({'path': '&page=2$', 'status': 500, 'times': 5})
        self.host.clear_requests()
        failed = self.base(environment=routed)
        self.assertEqual(failed.exit_code, 0, failed.stdout)
        self.assertEqual(failed.saved('report-job.json')['metrics'][API_METRIC]['value'], self.host.count(''))
        self.assertIn('baseline unavailable: could not list the budget-results artifacts', failed.markdown())
        self.assert_no_checkpoint(failed, 'the base history was not read')

    def test_concurrent_pushes_never_merge_divergent_histories(self):
        self.catalog_one()
        first = self.base(self.repository.commit('catalog'))
        shared = first.sha
        self.repository.git('checkout', '--quiet', '-b', 'divergent')
        unrelated = self.base(self.repository.commit('a push that was force-replaced'), ref_name='main')
        self.repository.git('checkout', '--quiet', 'main')
        self.repository.git('branch', '-D', 'divergent')
        self.repository.git('reset', '--hard', '--quiet', shared)
        after = self.base(self.repository.commit('the real main'))
        heads = harness.held(self.history_after(after))
        self.assertEqual(heads, [shared, after.sha])
        self.assertNotIn(unrelated.sha, heads)

    def rolling_file(self, job):
        """The results archive an earlier release's first base push saved: its 20-commit file."""
        run = self.run_of(job)
        return {'schema_version': 1, 'repository': run['repository'], 'base_ref': run['base_ref'], 'runs': [run]}

    def refused_to(self, sha, reason):
        """A pull request on base commit `sha` is compared with nothing, and says why."""
        self.repository.git('checkout', '--quiet', '-B', 'feature', sha)
        job = self.pull_request(self.repository.commit('a change'), sha)
        self.repository.git('checkout', '--quiet', 'main')
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.saved('comparison-input.json')['baseline'], [])
        self.assertIn(reason, job.markdown())
        self.assertNotIn('77001', job.markdown())

    def restarted(self):
        """The next base push, whose history holds none of what came before it."""
        job = self.base()
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('no baseline yet', job.markdown())
        self.assertNotIn('77001', job.markdown())
        self.assertEqual(harness.held(self.history_after(job)), [job.sha])
        return job

    def test_provenance_and_retention_failures_leave_no_history_with_a_reason(self):
        self.catalog_one()
        first = self.base(self.repository.commit('catalog'))
        # An artifact whose file names another repository is refused whole.
        document = self.rolling_file(first)
        document['repository'] = 'other/repo'
        for run in document['runs']:
            run['repository'] = 'other/repo'
        self.host.artifacts[str(first.run_id)] = []
        self.host.attach(first.run_id, 'budget-results', zipped({'rolling-history.json': json.dumps(document)}))
        self.refused_to(first.sha, 'names other/repo')
        # The next base push is compared with nothing either, says so, and starts the history again.
        broken = self.restarted()
        self.assertIn(f'1 history runs refused: entry {self.host.artifacts[str(first.run_id)][0]["id"]} of owner/repo '
                      'holds no budget-run.json', broken.markdown())
        self.assertEqual(broken.saved('comparison-input.json')['baseline'], [])
        self.assert_no_checkpoint(broken, 'one is due in')
        self.assertNotIn('other/repo', json.dumps(broken.saved('comparison-input.json')))
        job = self.base()
        self.assertEqual(harness.held(self.history_after(job)), [broken.sha, job.sha])
        self.host.artifacts[str(broken.run_id)] = []
        # A file that does not end at its own run's head is refused whole too.
        document = self.rolling_file(job)
        document['runs'][-1]['attempt'] = 9
        self.host.artifacts[str(first.run_id)] = []
        self.host.artifacts[str(job.run_id)] = []
        self.host.attach(job.run_id, 'budget-results', zipped({'rolling-history.json': json.dumps(document)}))
        self.refused_to(job.sha, 'not this run')
        # Wrong branch and wrong workflow runs are ignored: the host lists them, onevcs refuses them.
        self.host.add_run(77001, job.sha, branch='other')
        self.host.add_run(77002, job.sha, workflow=7)
        self.host.add_run(77003, job.sha, event='pull_request')
        self.host.attach(77001, 'budget-results', zipped({'rolling-history.json': json.dumps(document)}))
        # Expired artifacts are disclosed, and the next push's history starts again without them.
        self.host.expire(job.run_id)
        self.refused_to(job.sha, 'has expired')
        after = self.restarted()
        following = self.base()
        self.assertEqual(harness.held(self.history_after(following)), [after.sha, following.sha])

    def test_a_pull_request_with_a_partial_checkout_reports_why(self):
        self.catalog_one()
        base = self.base(self.repository.commit('catalog'))
        self.repository.git('checkout', '--quiet', '-b', 'feature')
        head = self.repository.commit('change')
        unknown = '0' * 40
        job = self.pull_request(head, unknown)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('baseline unavailable', job.markdown())
        self.assertIsNotNone(base)

    def test_a_named_workflow_needs_no_lookup_and_a_base_without_a_token_saves_no_checkpoint(self):
        self.catalog_one()
        first = self.base(self.repository.commit('catalog'))
        tools = first.temp / 'onebudgetspec-action/tools'
        with tempfile.TemporaryDirectory() as directory:
            self.host.clear_requests()
            head = self.repository.commit('next')
            answer = harness.bounded_run(
                [str(tools / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', '--base-ref', 'main',
                 '--mode', 'base', '--workflow', str(harness.WORKFLOW), '--out', directory],
                cwd=self.repository.path, capture_output=True, text=True, check=False,
                env={**clean_environment(), 'GH_TOKEN': 'real-token', 'JOURNEY_COUNTS': str(self.counts),
                     **harness.real_gh_environment(self.host.url, directory)})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertEqual(self.host.count(r'actions/runs/\d+$'), 0, 'no lookup: the workflow was given')
            compared = json.loads((Path(directory) / 'comparison-input.json').read_text())
            self.assertEqual((compared['current']['head_sha'], [run['head_sha'] for run in compared['baseline']]),
                             (head, [first.sha]))
            # Without a token, the plugin is never asked; the report still stands.
            answer = harness.bounded_run(
                [str(tools / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', '--base-ref', 'main',
                 '--mode', 'base', '--run-id', '123', '--out', directory],
                cwd=self.repository.path, capture_output=True, text=True, check=False,
                env={**clean_environment(), 'JOURNEY_COUNTS': str(self.counts)})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertIn('no GitHub credential', answer.stdout)
            self.assertIn('no checkpoint saved: the base history was not read', answer.stdout)


class DirectTool(Journey):
    def driver(self):
        job = self.base(self.repository.commit('install the tools once'))
        return job, job.temp / 'onebudgetspec-action/tools/onebudgetspec-github-action'

    def test_direct_report_outside_actions_with_explicit_saved_input(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5), {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['ci-report']}),
        ]))
        job, driver = self.driver()
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / 'rolling.json'
            # An earlier release's 20-commit file, which the direct tool still takes.
            run = self.run_of(job)
            saved.write_text(json.dumps({'schema_version': 1, 'repository': run['repository'], 'base_ref': run['base_ref'],
                                         'runs': [run]}))
            out, history = Path(directory) / 'out', Path(directory) / 'history'
            head = self.repository.commit('next')
            answer = harness.bounded_run(
                [str(driver), 'report', '--repo', 'owner/repo', '--base-ref', 'main', '--mode', 'base',
                 '--saved-history', str(saved), '--out', str(out), '--history-out', str(history)],
                cwd=self.repository.path, capture_output=True, text=True, check=False,
                env={**clean_environment(), 'JOURNEY_COUNTS': str(self.counts)})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertIn('## Budget report', answer.stdout)
            self.assertEqual(self.host.count('zzzz'), 0)
            run = json.loads((out / 'budget-run.json').read_text())
            self.assertEqual(run['head_sha'], head)
            self.assertEqual({r['id'] for r in run['results']['results']}, {'steady', 'own-seconds'})
            self.assertEqual(harness.held(json.loads((history / 'budget-history.json').read_text())), [job.sha, head])
            self.assertEqual(json.loads((out / 'history-update.json').read_text())['filled'], [])
            self.assertFalse((out / 'rolling-history.json').exists())
            telemetry = json.loads((out / 'report-job.json').read_text())
            self.assertEqual(telemetry['labels'], ['ci-report'])

            # Saved history of another repository, or a commit this checkout lacks, is refused.
            document = json.loads(saved.read_text())
            original = json.dumps(document)
            document['repository'] = 'other/repo'
            for run_entry in document['runs']:
                run_entry['repository'] = 'other/repo'
            saved.write_text(json.dumps(document))
            refused = self.direct(driver, out, saved)
            self.assertEqual(refused.returncode, 0, refused.stderr)
            self.assertIn('it names other/repo', refused.stdout)
            document = json.loads(original)
            for run_entry in document['runs']:
                run_entry['head_sha'] = 'f' * 40
            document['runs'] = document['runs'][:1]
            saved.write_text(json.dumps(document))
            refused = self.direct(driver, out, saved)
            self.assertIn('is not an ancestor', refused.stdout)

            # A real overrun is the same ordinary exit outside Actions.
            self.repository.write('budgets.yaml', budgets_yaml([
                ('steady', reported(500), {}), ('shadow', reported(500), {'labels': ['provisional']})]))
            self.assertEqual(self.direct(driver, out, saved).returncode, 1)
            # The same report-only setting as the action's input, saved with the run.
            self.repository.write('budgets.yaml', budgets_yaml([('shadow', reported(500), {'labels': ['provisional']})]))
            report_only = self.direct(driver, out, saved, '--enforcement-exclude-labels', 'provisional')
            self.assertEqual(report_only.returncode, 0, report_only.stderr)
            self.assertIn('report-only', report_only.stdout)
            self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(500), {})]))
            self.assertEqual(self.direct(driver, out, saved).returncode, 1)

            # Reproduction needs nothing but the saved file.
            reproduced = harness.bounded_run([str(driver), 'reproduce', '--input', str(out / 'comparison-input.json')],
                                        cwd=directory, capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertIn('steady', reproduced.stdout)

    def direct(self, driver, out, saved, *extra):
        return harness.bounded_run(
            [str(driver), 'report', '--repo', 'owner/repo', '--base-ref', 'main', '--mode', 'base',
             '--saved-history', str(saved), '--out', str(out), *extra],
            cwd=self.repository.path, capture_output=True, text=True, check=False,
            env={**clean_environment(), 'JOURNEY_COUNTS': str(self.counts)})

    def test_a_job_log_outside_actions_saves_the_verdict_or_why_none_exists(self):
        # What a workflow command must escape: the `:` in the title property, a `%` in the message. The
        # core refuses a budgets path holding `,` or `:`, so no file property carries one.
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5), {}),
            ('broken', ['bash', '-c', f'{COUNT} echo "100% no figure today" >&2; exit 9'], {}),
            ('shadow', reported(500), {'labels': ['provisional']}),
        ]))
        _, driver = self.driver()
        with tempfile.TemporaryDirectory() as directory:
            out, log = Path(directory) / 'out', Path(directory) / 'log'
            report = [str(driver), 'report', '--repo', 'owner/repo', '--out', str(out),
                      '--enforcement-exclude-labels', 'provisional', '--job-log']
            run = lambda *job_log: harness.bounded_run(
                [*report, *job_log], cwd=self.repository.path, capture_output=True, text=True, check=False,
                env={**clean_environment(), 'JOURNEY_COUNTS': str(self.counts)})

            inside = run(str(out / 'log'))
            self.assertEqual(inside.returncode, 2, inside.stderr)
            self.assertIn('lies inside --out', inside.stderr)
            self.assertFalse(out.exists(), 'a refused job log does no work')

            # An earlier run's reason does not outlive this run's verdict.
            log.mkdir()
            (log / 'no-verdict.txt').write_text('an earlier run stopped\n')
            answer = run(str(log))
            self.assertEqual(answer.returncode, 3, answer.stderr)
            self.assertEqual(sorted(path.name for path in log.iterdir()), ['annotations.txt', 'notes.txt', 'verdict.txt'])
            self.assertTrue((log / 'verdict.txt').read_text().startswith(
                'Budget check failed: 1 of 2 enforced budgets fails it.\n  broken: measurement failed: '))
            [annotation] = (log / 'annotations.txt').read_text().splitlines()
            self.assertTrue(annotation.startswith(
                '::error file=budgets.yaml,title=Budget measurement failed%3A broken::broken: measurement failed: '),
                annotation)
            self.assertIn('100%25 no figure today', annotation)
            self.assertNotIn('100% ', annotation)
            self.assertEqual([line for line in answer.stderr.splitlines() if line.startswith('::')], [
                '::group::Measuring enforced budgets (2): steady, broken', '::endgroup::',
                '::group::Measuring report-only budgets (1): shadow', '::endgroup::'])
            self.assertFalse([name for name in os.listdir(out) if 'verdict' in name or 'annotation' in name])

            # A link from outside into --out is inside it.
            (Path(directory) / 'linked').symlink_to(out)
            linked = run(str(Path(directory) / 'linked' / 'log'))
            self.assertEqual(linked.returncode, 2, linked.stderr)
            self.assertIn('lies inside --out', linked.stderr)

            self.repository.write('budgets.yaml', 'schema_version: 1\nbudgets: [{unknown: key}]\n')
            refused = run(str(log))
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertEqual(sorted(path.name for path in log.iterdir()), ['no-verdict.txt'])
            self.assertIn('refused', (log / 'no-verdict.txt').read_text())

    def test_custom_job_labels_keep_the_telemetry_readable(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]))
        job = self.base(self.repository.commit('catalog'), inputs={'token': 'real-token', 'labels': 'our-job'})
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertEqual(job.rows()['own-seconds']['verdict'], 'within')
        self.assertEqual(sorted(job.saved('report-job.json')['labels']), ['ci-report', 'our-job'])

    def test_refusals_name_the_problem(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        _, driver = self.driver()
        with tempfile.TemporaryDirectory() as directory:
            out = str(Path(directory) / 'out')
            for arguments, reason in [
                (['--repo', 'nonsense'], 'OWNER/NAME'),
                (['--repo', 'owner/repo', '--attempt', '0'], 'positive'),
                (['--repo', 'owner/repo', '--artifact-name', ' '], 'artifact-name'),
                (['--repo', 'owner/repo', '--mode', 'pull-request'], 'change-url'),
                (['--repo', 'owner/repo', '--mode', 'base'], 'base-ref'),
                (['--repo', 'owner/repo', '--budget-files', '{'], 'valid glob'),
                (['--repo', 'owner/repo', '--omit-labels', 'Not A Label'], 'must match'),
                (['--repo', 'owner/repo', '--saved-results-artifacts', 'results-*'], '--saved-results-dir'),
                (['--repo', 'owner/repo', '--mode', 'base', '--base-ref', 'main', '--saved-results-artifacts', 'results-*',
                  '--saved-results-dir', '.'], 'pull-request or read-only'),
            ]:
                answer = harness.bounded_run([str(driver), 'report', '--out', out, *arguments], cwd=self.repository.path,
                                        capture_output=True, text=True, check=False, env=clean_environment())
                self.assertEqual(answer.returncode, 2, answer.stderr)
                self.assertIn(reason, answer.stderr)
            outside = harness.bounded_run([str(driver), 'report', '--out', out, '--repo', 'owner/repo'], cwd=directory,
                                     capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(outside.returncode, 2)
            self.assertIn('checkout', outside.stderr)
            missing = harness.bounded_run([str(driver), 'reproduce', '--input', 'absent.json'], cwd=directory,
                                     capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(missing.returncode, 2)
            self.assertIn('refused', missing.stderr)
            unfinished = harness.bounded_run([str(driver), 'finish', '--out', str(Path(directory) / 'nothing')], cwd=directory,
                                        capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(unfinished.returncode, 1)
            self.assertIn('run the step that writes it first', unfinished.stderr)

    def test_telemetry_reader_reports_the_saved_metric_or_fails_with_a_reason(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        _, driver = self.driver()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report-job.json'
            result = Path(directory) / 'result.json'
            path.write_text(json.dumps({'schema_version': 1, 'labels': ['ci-report'],
                                        'metrics': {'report-github-api-requests-per-run': {'value': 12, 'detail': 'requests: commands=3'}}}))
            read = [str(driver), 'telemetry', '--metric', 'report-github-api-requests-per-run', '--input', str(path)]
            answer = harness.bounded_run(read, capture_output=True, text=True, check=False,
                                    env={**clean_environment(), 'ONEBUDGETSPEC_RESULT': str(result)})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertEqual(json.loads(result.read_text()), {'value': 12.0, 'detail': 'requests: commands=3'})
            plain = harness.bounded_run(read, capture_output=True, text=True, check=False, env=clean_environment())
            self.assertIn('12 (requests: commands=3)', plain.stdout)
            for document, reason in [
                ('not json', 'not JSON'),
                (json.dumps({'schema_version': 2}), 'schema_version'),
                (json.dumps({'schema_version': 1, 'labels': ['other'], 'metrics': {}}), 'not labelled ci-report'),
                (json.dumps({'schema_version': 1, 'labels': ['ci-report'], 'metrics': {}}), 'no finite metric'),
                (json.dumps({'schema_version': 1, 'labels': ['ci-report'], 'metrics': {
                    'report-github-api-requests-per-run': {'unavailable': 'gh gave no record'}}}), 'is unavailable: gh gave no record'),
            ]:
                path.write_text(document)
                answer = harness.bounded_run(read, capture_output=True, text=True, check=False, env=clean_environment())
                self.assertEqual(answer.returncode, 1)
                self.assertIn(reason, answer.stderr)
            path.unlink()
            answer = harness.bounded_run(read, capture_output=True, text=True, check=False, env=clean_environment())
            self.assertIn('cannot read', answer.stderr)


class Degraded(Journey):
    """Runners and files that misbehave: each is a reason, and a real verdict still stands."""

    def tools(self):
        """An install whose core and plugin a test can replace, with the driver copied beside them."""
        job = self.base(self.repository.commit('install the tools once'))
        directory = Path(tempfile.mkdtemp(dir=job.temp))
        shutil.copy2(job.temp / 'onebudgetspec-action/tools/onebudgetspec-github-action', directory)
        return job.temp / 'onebudgetspec-action/tools', directory

    @staticmethod
    def script(path, body):
        path.write_text('#!/usr/bin/env bash\n' + body)
        path.chmod(0o755)

    def direct(self, directory, *arguments, environment=None, cwd=None):
        return harness.bounded_run(
            [str(directory / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', *arguments],
            cwd=cwd or self.repository.path, capture_output=True, text=True, check=False,
            env={**clean_environment(), 'JOURNEY_COUNTS': str(self.counts), **(environment or {})})

    def test_a_core_that_cannot_check_keeps_its_exit_and_every_row(self):
        # The first budget's own command breaks the catalog, so the real core refuses the later check of the job's figures.
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        real, directory = self.tools()
        os.symlink(real / 'onebudgetspec', directory / 'onebudgetspec')
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5, "echo 'not: [a catalog' > budgets.yaml;"), {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]))
        with tempfile.TemporaryDirectory() as out:
            answer = self.direct(directory, '--base-ref', 'main', '--mode', 'base', '--workflow', '1', '--out', out)
            self.assertEqual(answer.returncode, 2, answer.stdout + answer.stderr)
            report = json.loads((Path(out) / 'comparison-report.json').read_text())
            rows = {row['id']: row for row in report['rows']}
            self.assertIn('ordinary check could not run', rows['own-seconds']['unavailable'])
            self.assertEqual(rows['steady']['verdict'], 'within', 'the first phase saw real results')
            self.assertIn('no GitHub credential', json.dumps(report['diagnostics']), 'a base push asks the host itself')

    def test_a_core_exiting_zero_with_no_report_is_never_a_success(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        real, directory = self.tools()
        # llmlint: ignore[e2e_not_mocked] the real core always writes a readable report when it exits zero, so only a scripted core can reach this refusal; everything past its `check` answer stays real.
        self.script(directory / 'onebudgetspec', f'[ "$1" = check ] && {{ echo broken; exit 0; }}\nexec "{real}/onebudgetspec" "$@"\n')
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as log:
            answer = self.direct(directory, '--base-ref', 'main', '--mode', 'base', '--workflow', '1', '--out', out,
                                 '--job-log', log)
            self.assertEqual(answer.returncode, 3, answer.stderr)
            report = json.loads((Path(out) / 'comparison-report.json').read_text())
            self.assertIn('ordinary check could not run', report['rows'][0]['unavailable'])
            self.assertRegex((Path(log) / 'notes.txt').read_text(), '^no checkpoint saved: the base history was not read.*\n$')
            # No verdict exists: the job log keeps the exit and reason the first phase recorded, never the core's text.
            self.assertEqual(sorted(path.name for path in Path(log).iterdir()), ['annotations.txt', 'notes.txt', 'unchecked.txt'])
            self.assertTrue((Path(log) / 'unchecked.txt').read_text().startswith('exit 3: exit Some(0), no report: '))
            [annotation] = (Path(log) / 'annotations.txt').read_text().splitlines()
            self.assertTrue(annotation.startswith('::error title=Budget check could not run::'), annotation)

    def test_an_own_telemetry_check_with_no_report_is_never_a_success(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('steady', reported(5), {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
        ]))
        real, directory = self.tools()
        # llmlint: ignore[e2e_not_mocked] the real core always writes a readable report when it exits zero, so only a scripted core can reach this refusal; every other core call, and the driver's whole first phase, stays real.
        self.script(directory / 'onebudgetspec', f'[ "$1" = check ] && [[ "$*" == *own-seconds* ]] && {{ echo broken; exit 0; }}\nexec "{real}/onebudgetspec" "$@"\n')
        with tempfile.TemporaryDirectory() as out:
            answer = self.direct(directory, '--base-ref', 'main', '--mode', 'base', '--workflow', '1', '--out', out)
            self.assertEqual(answer.returncode, 3, answer.stderr)
            rows = {row['id']: row for row in json.loads((Path(out) / 'comparison-report.json').read_text())['rows']}
            self.assertIn('ordinary check could not run', rows['own-seconds']['unavailable'])
            self.assertEqual(rows['steady']['verdict'], 'within', 'the first phase saw real results')

    def test_an_own_check_that_cannot_run_leaves_the_due_checkpoint_unsaved(self):
        # A report-only own budget measures while the enforced one's check cannot run at all.
        self.repository.write('budgets.yaml', budgets_yaml([
            ('needs-a-tool', ['no-such-tool-on-this-runner', '--measure'], {}),
            ('own-seconds', OWN, {'unit': 'seconds', 'threshold': 120}),
            ('own-shadow', OWN, {'unit': 'seconds', 'threshold': 120, 'labels': ['provisional']}),
        ]))
        real, directory = self.tools()
        # llmlint: ignore[e2e_not_mocked] the real core always writes a readable report when it exits zero, so only a scripted core can reach this refusal; every other core call, and the driver's whole first phase, stays real.
        self.script(directory / 'onebudgetspec', f'[ "$1" = check ] && [[ "$*" == *own-seconds* ]] && {{ echo broken; exit 0; }}\nexec "{real}/onebudgetspec" "$@"\n')
        with tempfile.TemporaryDirectory() as out:
            history = Path(out) / 'history'
            answer = self.direct(directory, '--base-ref', 'main', '--mode', 'base', '--saved-history', str(Path(out) / 'none'),
                                 '--enforcement-exclude-labels', 'provisional', '--out', str(Path(out) / 'out'),
                                 '--history-out', str(history))
            self.assertEqual(answer.returncode, 3, answer.stderr)
            rows = {row['id']: row for row in json.loads((Path(out) / 'out/comparison-report.json').read_text())['rows']}
            self.assertEqual(rows['own-shadow']['verdict'], 'within', 'the report-only partition still measured')
            self.assertEqual(list(history.iterdir()), [])
            self.assertIn('no checkpoint saved: one is due, but this run\'s enforced check could not run', answer.stdout)

    def test_tools_missing_or_answering_nonsense_are_reasons(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {})]))
        real, directory = self.tools()
        with tempfile.TemporaryDirectory() as out:
            missing = self.direct(directory, '--out', out, environment={'PATH': '/usr/bin:/bin'})
            self.assertEqual(missing.returncode, 1)
            self.assertIn('onebudgetspec is not installed', missing.stderr)
            os.symlink(real / 'onebudgetspec', directory / 'onebudgetspec')
            head = self.repository.git('rev-parse', 'HEAD')
            url = ['--change-url', 'https://github.com/owner/repo/pull/1']
            # Reporter and history both absent: the report stands, with both reasons.
            absent = self.direct(directory, '--base-ref', 'main', '--base-sha', head, '--mode', 'pull-request', *url,
                                 '--workflow', '1', '--out', out, environment={'PATH': '/usr/bin:/bin'})
            self.assertEqual(absent.returncode, 1, 'the real overrun')
            self.assertIn('not delivered', absent.stdout)
            self.assertIn('not installed', absent.stdout)
            # The real plugin refuses an artifact name it reads as a flag, and answers no JSON.
            os.symlink(real / 'onebudgetspec-plugin-onevcs', directory / 'onebudgetspec-plugin-onevcs')
            garbled = self.direct(directory, '--base-ref', 'main', '--base-sha', head, '--mode', 'pull-request', *url,
                                  '--artifact-name=-unreadable', '--workflow', '1', '--out', out,
                                  environment={'PATH': '/usr/bin:/bin'})
            self.assertEqual(garbled.returncode, 1)
            self.assertIn('answered unreadably', garbled.stdout)
            # No way to name the workflow, and no base branch at all.
            unnamed = self.direct(directory, '--base-ref', 'main', '--run-id', 'local', '--out', out)
            self.assertIn('names the workflow', unnamed.stdout)
            unrecorded = self.direct(directory, '--base-ref', 'main', '--run-id', '99', '--out', out, environment={
                'GH_TOKEN': 'real-token', **harness.real_gh_environment(self.host.url, out)})
            self.assertIn(f'the host records no run 99 at {head}', unrecorded.stdout)
            read_only = self.direct(directory, '--read-only-reason', 'because', '--out', out)
            self.assertIn('this run names no base branch', read_only.stdout)
            self.assertIn('read-only run, no comment posted: because', read_only.stdout)

    def test_unusable_output_directories_are_named(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        tools, _ = self.tools()
        with tempfile.TemporaryDirectory() as directory:
            blocked = Path(directory) / 'file'
            blocked.write_text('')
            answer = self.direct(tools, '--out', str(blocked / 'out'))
            self.assertEqual(answer.returncode, 1)
            self.assertIn('choose a writable --out', answer.stderr)
            nested = Path(directory) / 'nested'
            (nested / '.state').mkdir(parents=True)
            (nested / '.state/bin').write_text('')
            answer = self.direct(tools, '--out', str(nested))
            self.assertEqual(answer.returncode, 1)
            self.assertIn('request counter', answer.stderr)
            rolling = Path(directory) / 'rolling'
            (rolling / 'rolling-history.json').mkdir(parents=True)
            answer = self.direct(tools, '--out', str(rolling))
            self.assertEqual(answer.returncode, 1)
            self.assertIn('cannot reset', answer.stderr)
            # State an earlier run left that cannot be cleared would pass its answers and requests off as this run's.
            for name, blocks in (('rolling', Path.touch), ('rest.jsonl', Path.mkdir)):
                stale = Path(directory) / f'stale-{name}'
                (stale / '.state').mkdir(parents=True)
                blocks(stale / '.state' / name)
                answer = self.direct(tools, '--out', str(stale))
                self.assertEqual(answer.returncode, 1)
                self.assertRegex(answer.stderr, f'cannot reset .*{name}.*choose a writable --out')
            job_log = Path(directory) / 'job-log'
            (job_log / 'verdict.txt').mkdir(parents=True)
            for log, reason in ((blocked / 'log', 'cannot create .*choose a writable --job-log'),
                                (job_log, 'cannot reset .*verdict.txt.*choose a writable --job-log')):
                answer = self.direct(tools, '--out', str(Path(directory) / 'logged'), '--job-log', str(log))
                self.assertEqual(answer.returncode, 1, answer.stderr)
                self.assertRegex(answer.stderr, reason)
            telemetry = Path(directory) / 'telemetry'
            (telemetry / 'report-job.json').mkdir(parents=True)
            answer = self.direct(tools, '--out', str(telemetry))
            self.assertIn('choose a writable file', answer.stderr)
            markdown = Path(directory) / 'markdown'
            (markdown / 'report.md').mkdir(parents=True)
            answer = self.direct(tools, '--out', str(markdown))
            self.assertEqual(answer.returncode, 1)
            self.assertIn('choose a writable directory', answer.stderr)
            # A run identity core refuses: nothing is compared, and the reason is core's.
            refused = self.direct(tools, '--run-id', ' ', '--base-ref', 'main', '--mode', 'base', '--workflow', '1',
                                  '--out', str(Path(directory) / 'blank'))
            self.assertEqual(refused.returncode, 2)
            self.assertIn('refused', refused.stderr)
            outside = self.direct(tools, '--head-sha', 'a' * 40, '--out', str(Path(directory) / 'o'), cwd=directory)
            self.assertEqual(outside.returncode, 2)
            self.assertIn('run inside a checkout', outside.stderr)
            self.assertEqual(self.direct(tools, '--repo', 'a/b/c', '--out', directory).returncode, 2)

    def test_a_finish_that_cannot_save_still_answers_the_known_verdict(self):
        self.repository.write('budgets.yaml', budgets_yaml([('over-budget', reported(500), {})]))
        tools, _ = self.tools()
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            phased = self.direct(tools, '--out', directory, '--phased')
            self.assertEqual(phased.returncode, 0, phased.stderr)
            (out / 'report.md').unlink()
            (out / 'report.md').mkdir()
            log = Path(tempfile.mkdtemp(dir=self.counts.parent))
            finish = harness.bounded_run(
                [str(tools / 'onebudgetspec-github-action'), 'finish', '--out', directory, '--job-log', str(log)],
                cwd=self.repository.path, capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(finish.returncode, 1, 'the overrun the saved run already holds')
            # The job log says why no verdict was printed, and the known exit still stands.
            self.assertEqual(sorted(path.name for path in log.iterdir()), ['no-verdict.txt'])
            self.assertIn('report.md', (log / 'no-verdict.txt').read_text())
            (out / 'budget-run.json').unlink()
            finish = harness.bounded_run([str(tools / 'onebudgetspec-github-action'), 'finish', '--out', directory],
                                    cwd=self.repository.path, capture_output=True, text=True, check=False, env=clean_environment())
            self.assertEqual(finish.returncode, 1)
            self.assertIn('cannot read', finish.stderr)

    def test_a_finish_with_an_unreadable_history_decision_refuses_it(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))
        tools, _ = self.tools()
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            phased = self.direct(tools, '--base-ref', 'main', '--mode', 'base', '--saved-history', str(out / 'none'),
                                 '--out', directory, '--phased')
            self.assertEqual(phased.returncode, 0, phased.stderr)
            # With no readable saved run to fall back on, the refusal itself is the answer.
            # llmlint: ignore[tests_mirror_real_usage] only a damaged state directory reaches this refusal, and no command writes one, so the journey damages the saved run the fallback would otherwise answer from; the report phase before it and the finish after it stay real.
            (out / 'budget-run.json').write_text('{}')
            continuation_path = out / '.state/continuation.json'
            continuation = json.loads(continuation_path.read_text())
            self.assertEqual(continuation['history_save'], {'save': 'checkpoint'})
            for bad in ({'save': 'nonsense'}, None):
                # llmlint: ignore[tests_mirror_real_usage] no command writes a bad decision, since report only saves those it can parse, so rewriting the file is the only way to prove finish refuses one instead of saving no history.
                continuation_path.write_text(json.dumps({**continuation, 'history_save': bad}))
                finish = harness.bounded_run([str(tools / 'onebudgetspec-github-action'), 'finish', '--out', directory],
                                             cwd=self.repository.path, capture_output=True, text=True, check=False, env=clean_environment())
                self.assertEqual(finish.returncode, 1, finish.stderr)
                self.assertIn('history decision', finish.stderr)

    def test_a_finish_that_lost_what_the_report_read_saves_the_results_and_no_history(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(5), {})]))

        def runs_out_of_disk(answers):
            answers.write_bytes(answers.read_bytes()[:-1])

        def loses_the_directory(answers):
            shutil.rmtree(answers.parent)
            answers.parent.write_text('')
        for damage, reason in ((runs_out_of_disk, 'is not JSON'), (loses_the_directory, 'choose a writable --out')):
            with self.subTest(reason), tempfile.TemporaryDirectory() as directory:
                tools, _ = self.tools()
                host = {'GH_TOKEN': 'real-token', **harness.real_gh_environment(self.host.url, directory)}
                out, history = Path(directory) / 'out', Path(directory) / 'history'
                phased = self.direct(tools, '--base-ref', 'main', '--mode', 'base', '--out', str(out), '--history-out',
                                     str(history), '--phased', environment=host)
                self.assertEqual(phased.returncode, 0, phased.stderr)
                # llmlint: ignore[tests_mirror_real_usage] no command damages what the report step kept, so only the journey can stand in for the disk that did; the report before it and the finish after it stay real.
                damage(out / '.state/rolling/answers.json')
                finish = harness.bounded_run(
                    [str(tools / 'onebudgetspec-github-action'), 'finish', '--out', str(out), '--main-upload', 'success'],
                    cwd=self.repository.path, capture_output=True, text=True, check=False, env={**clean_environment(), **host})
                self.assertEqual(finish.returncode, 0, finish.stderr)
                self.assertIn('history-upload=false', finish.stdout)
                self.assertRegex((out / 'report.md').read_text(), f'no checkpoint saved: .*{reason}')
                self.assertEqual(list(history.iterdir()), [])

    def test_an_action_step_that_cannot_write_is_diagnostic_not_a_failed_job(self):
        self.repository.write('budgets.yaml', budgets_yaml([('steady', reported(500), {})]))

        def block_report(job):
            (job.out / 'report.md').mkdir(parents=True)
        job = self.base(self.repository.commit('catalog'), before_run=block_report)
        self.assertEqual(job.exit_code, 0, job.stdout)
        self.assertIn('stopped with exit 1', job.stdout)

    def test_own_commands_that_cannot_be_written_or_escape_are_rows(self):
        self.repository.write('.telemetry', 'a file where the telemetry directory would go\n')
        self.repository.write('scripts/measure.sh', '#!/usr/bin/env bash\necho "{\\"value\\": 2}" > "$ONEBUDGETSPEC_RESULT"\n')
        (self.repository.path / 'scripts/measure.sh').chmod(0o755)
        self.repository.write('budgets.yaml', budgets_yaml([
            ('blocked-own', OWN, {'unit': 'seconds', 'threshold': 120}),
            ('escaping-own', ['onebudgetspec-github-action', 'telemetry', '--metric', 'report-command-seconds', '--input', '../../x.json'], {}),
            ('no-input', ['onebudgetspec-github-action', 'telemetry', '--metric', 'report-command-seconds'], {'labels': ['provisional']}),
            ('by-relative-path', ['scripts/measure.sh'], {}),
            ('missing-relative-path', ['scripts/absent.sh'], {}),
        ]))
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 0, job.stdout)
        saved = job.saved('comparison-report.json')['rows']
        rows = {row['id']: row for row in saved}
        self.assertIn('not saved', rows['blocked-own']['unavailable'])
        self.assertIn('leaves the checkout', rows['escaping-own']['unavailable'])
        self.assertNotIn('verdict', rows['no-input'], 'an ordinary command, report-only here')
        self.assertIn('report-only measurement failed', rows['no-input']['unavailable'])
        self.assertEqual(rows['by-relative-path']['current'], 2.0)
        self.assertIn('scripts/absent.sh', rows['missing-relative-path']['unavailable'])

    def test_the_request_counter_passes_everything_through(self):
        self.repository.write('budgets.yaml', budgets_yaml([
            ('non-api', reported(1, 'gh --version > /dev/null 2>&1 || true;'), {}),
            ('usage-error', reported(1, 'gh api --include > /dev/null 2>&1 || true;'), {}),
            ('unlogged', reported(1, 'env -u BUDGET_PROXY_LOG gh api repos/owner/repo/commits/a > /dev/null;'), {}),
            ('unwritable-log', reported(1, 'BUDGET_PROXY_LOG=/nonexistent/log gh api repos/owner/repo/commits/b > /dev/null;'), {}),
            ('host-refuses', ['bash', '-c', 'gh api elsewhere'], {'labels': ['provisional']}),
            ('jq-field', reported(1, 'gh api -X GET -f q=1 --jq .ok repos/owner/repo/commits/c > /dev/null;'), {}),
        ]))
        job = self.base(self.repository.commit('catalog'))
        self.assertEqual(job.exit_code, 0, job.stdout)
        refused_row = job.rows()['host-refuses']
        self.assertNotIn('verdict', refused_row)
        self.assertIn('report-only measurement failed', refused_row['unavailable'], 'a plain 404 is the measurement failing')
        self.assertEqual(self.host.count('commits/[ab]$'), 2, 'a merged-run lookup names a sha, which can start with either')

        # No gh on the runner, and a gh that cannot start: both are that budget's own result.
        self.repository.write('budgets.yaml', budgets_yaml([('reads', ['bash', '-c', 'gh api repos/owner/repo/commits/d'], {})]))
        sha = self.repository.commit('reads')
        tools = job.temp / 'onebudgetspec-action/tools'
        with tempfile.TemporaryDirectory() as directory:
            # Only what the journey needs on PATH: this host's real gh must stay out of reach.
            essentials = Path(directory) / 'essentials'
            essentials.mkdir()
            for tool in ('bash', 'git', 'env', 'cat'):
                os.symlink(shutil.which(tool), essentials / tool)
            path = {'PATH': f'{tools}:{essentials}'}
            answer = harness.bounded_run([str(tools / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', '--head-sha', sha, '--out', str(Path(directory) / 'first')],
                                    cwd=self.repository.path, capture_output=True, text=True, check=False, env={**clean_environment(), **path})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertIn('no GitHub credential', answer.stdout)
            mode = ['--mode', 'base', '--base-ref', 'main', '--workflow', '1', '--saved-history', str(Path(directory) / 'none')]
            answer = harness.bounded_run([str(tools / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', '--head-sha', sha, '--out', str(Path(directory) / 'second'), *mode],
                                    cwd=self.repository.path, capture_output=True, text=True, check=False, env={**clean_environment(), **path})
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertIn('needs the GitHub CLI', answer.stdout)
            answer = harness.bounded_run([str(tools / 'onebudgetspec-github-action'), 'report', '--repo', 'owner/repo', '--head-sha', sha, '--out', str(Path(directory) / 'second'), *mode],
                                    cwd=self.repository.path, capture_output=True, text=True, check=False,
                                    env={**clean_environment(), **path, 'ONEVCS_GH': '/nonexistent/gh'})
            self.assertEqual(answer.returncode, 3, 'nothing says the host refused it, so this stays an error')


RELEASED = Path(__file__).resolve().parent / 'fixtures/v0.2.0'


class Compatibility(unittest.TestCase):
    """What v0.2.0 wrote is read, and what this release writes keeps v0.2.0's shapes, verdicts and inputs."""

    @classmethod
    def setUpClass(cls):
        cls.released = json.loads((RELEASED / 'journey.json').read_text())
        cls.schemas = json.loads((RELEASED / 'schema-bundle.json').read_text())['roots']

    def conforms(self, document, root, released):
        """Valid against v0.2.0's schema for its type, with exactly the fields v0.2.0 wrote, beside the
        one member core's measured comparison adds: the judgement it was made with, `analysis`, which
        a v0.2.0 reader is not handed and the Rust half reads back as core's own type."""
        document = {key: value for key, value in document.items() if key != 'analysis'}
        jsonschema.Draft202012Validator(self.schemas[root]).validate(document)
        paths, then = fixture_repository.key_paths(document), fixture_repository.key_paths(released)
        if root == 'comparison-input':
            # The base runs are core's own read-back of the compact history, which keeps no run's
            # enforcement selection, so they hold v0.2.0's fields or fewer.
            baseline = {path for path in then if path.startswith('.baseline')}
            self.assertLessEqual({path for path in paths if path.startswith('.baseline')}, baseline, root)
            paths, then = paths - baseline, then - baseline
        self.assertEqual(paths, then, root)

    def test_the_fixture_repository_keeps_v0_2_0s_verdicts_and_shapes(self):
        journey = fixture_repository.run(harness)
        self.assertEqual([job['name'] for job in journey['jobs']], [job['name'] for job in self.released['jobs']])
        rendered = os.environ.get('JOURNEY_RENDERED')
        for job, then in zip(journey['jobs'], self.released['jobs']):
            with self.subTest(job=job['name']):
                self.assertEqual((job['exit_code'], job['rows']), (then['exit_code'], then['rows']))
                # A base push saves the runs it filled in, and no 20-commit file any more.
                files = {'history-update.json' if name == 'rolling-history.json' else name for name in then['artifact_files']}
                self.assertEqual(set(job['artifact_files']), files)
                self.assertEqual(sorted(job['telemetry']), sorted(then['telemetry']))
                for path, telemetry in job['telemetry'].items():
                    self.assertEqual(fixture_repository.key_paths(telemetry), fixture_repository.key_paths(then['telemetry'][path]))
                # The saved report is the released core CLI's JSON report for the saved input, with
                # only the action's additions; the Rust half then holds report.md to its render.
                self.assertIsNotNone(job['core_report'], 'every job saves its comparison input')
                self.assertEqual(json.loads(job['saved_report']), with_the_actions_additions(
                    job['core_report'], json.loads(job['saved_report'])['diagnostics']))
                if 'documents' not in then:
                    continue
                documents, released = job['documents'], then['documents']
                for name, root in fixture_repository.SCHEMA_OF.items():
                    self.conforms(documents[name], root, released[name])
                self.assertEqual(fixture_repository.key_paths(documents['report-job.json']),
                                 fixture_repository.key_paths(released['report-job.json']))
                if then['comment']:
                    self.conforms(history_block(job['comment']), 'report-history', history_block(then['comment']))
                    self.assertTrue(job['comment'].startswith(job['markdown']), 'the comment leads with report.md, unchanged')
                if rendered:
                    # The Rust half renders the saved report with the released core and compares.
                    pair = Path(rendered) / job['name']
                    pair.mkdir()
                    (pair / 'comparison-report.json').write_text(job['saved_report'])
                    (pair / 'report.md').write_text(job['markdown'])

    def test_the_action_takes_the_inputs_and_gives_the_outputs_v0_2_0_did(self):
        def interface(path):
            document = yaml.safe_load(path.read_text())
            inputs = {name: (spec.get('required', False), spec.get('default')) for name, spec in document['inputs'].items()}
            return inputs, sorted(document.get('outputs', {}))
        (now, outputs), (then, outputs_then) = interface(harness.ROOT / 'action.yml'), interface(RELEASED / 'action.yml')
        self.assertEqual(outputs, outputs_then)
        # Every input v0.2.0 took is taken alike; the new ones are optional, so its workflows run unedited.
        self.assertEqual({name: now[name] for name in then}, then)
        self.assertEqual({name: spec for name, spec in now.items() if name not in then},
                         {'history-artifact-name': (False, 'budget-history'), 'collect-only': (False, 'false')})

    def test_what_v0_2_0_saved_and_posted_is_read(self):
        host, repository = Host(), Repository()
        self.addCleanup(host.close)
        self.addCleanup(repository.close)
        then = {job['name']: job for job in self.released['jobs']}
        # The same commits as the captured journey, so its saved files name commits this checkout has.
        fixture_repository.catalog(harness, repository, fixture_repository.BASE)
        commits = [repository.commit('catalog')]
        for index in range(fixture_repository.BASE_PUSHES):
            commits.append(repository.commit(f'base {index + 1}'))
            host.add_run(fixture_repository.FIRST_RUN + index, commits[-1], minute=fixture_repository.FIRST_RUN + index)
        repository.git('checkout', '--quiet', '-b', 'feature')
        for name, figures in (('first-head', fixture_repository.FIRST_HEAD), ('second-head', fixture_repository.SECOND_HEAD)):
            fixture_repository.catalog(harness, repository, figures)
            commits.append(repository.commit(name))
        renamed = dict(zip(self.released['commits'], commits))

        def written(text):
            for released, here in renamed.items():
                text = text.replace(released, here)
            return text

        # v0.2.0's rolling history on the last base run, and its standing comment on the pull request.
        history = written(json.dumps(self.released['rolling_history']))
        host.attach(fixture_repository.FIRST_RUN + 5, 'budget-results', zipped({'rolling-history.json': history}))
        standing = written(then['second-head']['comment'])
        host.comments.append({'id': 100, 'node_id': 'owned-100', 'body': standing,
                              'html_url': 'https://github.com/owner/repo/pull/1#issuecomment-100'})
        first, second, base = commits[-2], commits[-1], commits[fixture_repository.BASE_PUSHES]
        host.head = second
        job = harness.Job(host, repository, 'pull_request', second, run_id=1009, inputs=fixture_repository.INPUTS,
                          event=harness.event_pull_request(1, second, base), base_ref='main').run()
        self.assertEqual(job.exit_code, 0, job.stdout)

        # The earlier head's flags are carried, folded, as v0.2.0 listed them; the comment is the same one.
        [comment] = host.comments
        self.assertEqual(comment['id'], 100)
        flags = standing.split(f'\n{first} (attempt 1):', 1)[1].split('\n\n', 1)[0].splitlines()[1:]
        self.assertEqual(len(flags), 3, standing)
        earlier = section(comment['body'], 'earlier')
        self.assertIn(f'\n{first} (attempt 1): 3 adverse flag(s)\n' + '\n'.join(flags) + '\n', earlier)
        self.assertEqual([(entry['head_sha'], entry['run_id']) for entry in history_block(comment['body'])['entries']],
                         [(first, '1007'), (second, '1009')])
        # The baseline statistics are computed from the saved history: v0.2.0's own, row for row.
        released_rows = {row['id']: row for row in then['second-head']['documents']['comparison-report.json']['rows']}
        for budget, row in job.rows().items():
            with self.subTest(budget=budget):
                expected = released_rows[budget]
                if budget != 'job-requests':
                    self.assertEqual([row.get(key) for key in ('baseline_n', 'mean', 'sd')],
                                     [expected.get(key) for key in ('baseline_n', 'mean', 'sd')])
                self.assertEqual((row.get('verdict'), row['flag']), (expected.get('verdict'), expected['flag']))
        self.assertEqual(job.rows()['job-requests']['baseline_n'], 6)

        # The merged pull request's run saved its figures with v0.2.0; the base push shows them, not its own.
        saved = then['second-head']['documents']
        files = {name: written(json.dumps(document)) for name, document in saved.items()}
        host.add_run(1010, second, minute=1010, event='pull_request')
        host.attach(1010, 'budget-results', zipped({**files, 'report.md': written(then['second-head']['markdown'])}))
        repository.git('checkout', '--quiet', 'main')
        repository.git('merge', '--quiet', '--squash', 'feature')
        fixture_repository.catalog(harness, repository, {budget: figure + 1000 for budget, figure in fixture_repository.BASE.items()})
        merge = repository.commit('squash')
        host.merge_pull_request(merge, second)
        pushed = harness.Job(host, repository, 'push', merge, run_id=1011, inputs=fixture_repository.INPUTS).run()
        figures = {result['id']: result['actual'] for result in saved['budget-run.json']['results']['results']
                   if result['id'] != 'job-requests'}
        self.assertEqual(sorted(figures), sorted(fixture_repository.BASE))
        self.assertEqual({budget: pushed.rows()[budget]['current'] for budget in figures}, figures, pushed.markdown())
        self.assertIn(f"{len(figures)} rows are the figures of merged pull request #1's run 1010", pushed.markdown())
        # That push carries v0.2.0's history forward, in the first checkpoint.
        saved = json.loads(host.artifact_files(1011, 'budget-history-rolling')['budget-history.json'])
        self.assertEqual(harness.held(saved), commits[1:fixture_repository.BASE_PUSHES + 1] + [merge])


class SessionBus(unittest.TestCase):
    """No environment handed to the real `gh` lets it autolaunch a session bus, which nothing ends.

    The stand-in only records and fails, and it is first on the PATH `gh` searches, so a failing
    guard starts nothing. Its positive control shows this `gh` still asks once the variable goes.
    """

    def setUp(self):
        if not sys.platform.startswith('linux') or shutil.which('gh') is None:
            self.skipTest('no session bus can start here: this needs the real gh on Linux')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.calls = self.scratch / 'dbus-launch-calls'
        stand_in = self.scratch / 'bin' / 'dbus-launch'
        stand_in.parent.mkdir()
        stand_in.write_text(f'#!/bin/sh\necho called >> "{self.calls}"\nexit 1\n')
        stand_in.chmod(0o755)
        self.path = f'{stand_in.parent}{os.pathsep}{os.environ["PATH"]}'

    def asks(self, environment):
        """Run the real `gh`: what it answered, and how many buses it tried to start doing so."""
        self.calls.unlink(missing_ok=True)
        # `auth token` asks the keyring just as a tokenless request does, and sends nothing anywhere.
        answer = harness.bounded_run([shutil.which('gh'), 'auth', 'token'], capture_output=True, text=True, cwd=self.scratch,
                                     env={**environment, 'HOME': str(self.scratch), 'PATH': self.path})
        count = len(self.calls.read_text().splitlines()) if self.calls.exists() else 0
        return count, (answer.returncode, answer.stdout, answer.stderr)

    def assert_starts_no_bus(self, environment):
        unguarded = {key: value for key, value in environment.items() if key != 'DBUS_SESSION_BUS_ADDRESS'}
        asked, without = self.asks(unguarded)
        if not asked:
            self.skipTest('this gh no longer asks for a session bus without the variable, so none can leak')
        self.assertEqual(asked, 1, 'the control: one call autolaunches one bus')
        count, guarded = self.asks(environment)
        self.assertEqual(count, 0, 'this environment lets gh start a session bus; give it DBUS_SESSION_BUS_ADDRESS=disabled:')
        self.assertEqual(guarded, without, 'the variable changes nothing else about the call')

    def test_the_harness_environment_starts_no_bus(self):
        self.assert_starts_no_bus(harness.real_gh_environment('http://127.0.0.1:9', self.scratch))

    def test_the_direct_environment_starts_no_bus(self):
        # `asks` gives this call a HOME with no login; a tokenless direct run reaches the real `gh` with the ambient one's.
        self.assert_starts_no_bus(clean_environment())


class Contract(unittest.TestCase):
    """action.yml is the authority; the driver, the reference workflow and the README follow it."""

    def setUp(self):
        self.action = yaml.safe_load((harness.ROOT / 'action.yml').read_text())

    def test_inputs_reconcile_with_the_driver_and_documents(self):
        inputs = self.action['inputs']
        self.assertEqual(set(inputs), {'token', 'budget-files', 'labels', 'artifact-name', 'enforcement-exclude-labels',
                                       'saved-results-artifacts', 'omit-labels', 'history-artifact-name', 'collect-only'})
        self.assertTrue(inputs['token']['required'])
        for spec in inputs.values():
            self.assertIn('description', spec)
        help_text = harness.bounded_run([str(harness.driver_binary()), 'report', '--help'], text=True).stdout
        run_script = (harness.ROOT / 'action/run.sh').read_text()
        readme = (harness.ROOT / 'README.md').read_text()
        for name, spec in inputs.items():
            self.assertIn(f'`{name}`', readme)
            if name == 'token':
                continue
            self.assertIn(f'--{name} ', help_text)
            self.assertIn(f'--{name} "$', run_script)
            default = spec['default']
            if default:
                self.assertIn(f'[default: {default}]', help_text)

    def test_reference_workflow_runs_after_predecessors_unfiltered_and_serialized(self):
        workflow = yaml.safe_load((harness.ROOT / 'examples/budget-report.yml').read_text())
        triggers = workflow[True]
        self.assertNotIn('pull_request_target', triggers)
        self.assertEqual(triggers['push'], {'branches': ['main']})
        request = triggers['pull_request']
        self.assertNotIn('paths', request)
        self.assertNotIn('paths-ignore', request)
        self.assertNotIn('branches', request)
        job = workflow['jobs']['budgets']
        self.assertEqual(job['if'], 'always()')
        self.assertTrue(job['needs'])
        self.assertIn('github.event.pull_request.number', job['concurrency']['group'])
        self.assertIs(job['concurrency']['cancel-in-progress'], False)
        self.assertEqual(job['permissions'], {'contents': 'read', 'actions': 'read', 'pull-requests': 'write'})
        checkout, action = job['steps'][0], job['steps'][-1]
        self.assertEqual(checkout['with']['fetch-depth'], 0)
        self.assertTrue(action['uses'].startswith('nickderobertis/onebudgetspec-github-action@v'))
        self.assertEqual(set(action['with']) - set(self.action['inputs']), set())
        self.assertIn('token', action['with'])
        self.assertEqual(len(workflow['jobs']), 3, 'the example adds exactly one job to its predecessors')


def clean_environment():
    """Outside Actions: no GITHUB_* variable, no token, no doubled service."""
    keep = ('PATH', 'HOME', 'LLVM_PROFILE_FILE')
    # A tokenless call that reaches the real `gh` under this HOME asks the keyring: no session bus.
    return {**{key: os.environ[key] for key in keep if key in os.environ}, 'DBUS_SESSION_BUS_ADDRESS': 'disabled:'}


if __name__ == '__main__':
    unittest.main(verbosity=1)
