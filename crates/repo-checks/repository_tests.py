"""Offline release journeys; only the registries are replaced, at their curl boundary."""
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
DECLARATION = tomllib.loads((ROOT / 'release-targets.toml').read_text())


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)


def onevcs_environment(home):
    """What the real onevcs runs under. It reaches the real `gh`, with no token: no session bus."""
    return {**os.environ, 'HOME': str(home), 'ONEVCS_HOME': str(home / 'onevcs'), 'DBUS_SESSION_BUS_ADDRESS': 'disabled:'}


def mapping(block):
    """One level of the workflows' block YAML: each key's inline value, or its nested block dedented."""
    found = {}
    for key, inline, nested in re.findall(r'(?m)^([\w-]+):(?: (.*))?\n((?:(?: .*)?\n)*)', block):
        found[key] = textwrap.dedent(nested) if inline in ('', '|') else inline
    return found


def action_interface(text):
    """Each input and output an action.yml declares, with everything about it but its description."""
    declared = mapping(text)
    return {kind: {name: {key: value for key, value in mapping(stated).items() if key != 'description'}
                   for name, stated in mapping(declared.get(kind, '')).items()}
            for kind in ('inputs', 'outputs')}


def expand(text, contexts):
    """Evaluate ${{ }} as GitHub does for context paths joined by ||; any other expression raises."""
    def evaluate(expression):
        for alternative in expression[1].split('||'):
            context, *path = alternative.strip().split('.')
            value = contexts[context]
            for key in path:
                value = value.get(key) if value else None
            if value:
                return value
        return ''
    return re.sub(r'\$\{\{(.+?)\}\}', evaluate, text)


def release_probe_archives():
    source = (ROOT / 'scripts/release_probe.py').read_text()
    return re.search(r'ARCHIVES = \((.+?)\)', source)[1].replace('"', '').split(', ')


class Repository(unittest.TestCase):
    # Live release orchestration requires PAT/crates credentials and would publish,
    # tag or release. This scaffold task forbids those operations; inspect the actual
    # workflow/configuration here. Release-plz update and Cargo dry runs are separate
    # local verification commands, not operations this suite performs.
    def test_workflow_and_secrets(self):
        by_name = {target['name']: target for target in DECLARATION['target']}
        self.assertEqual(set(by_name), {'crate', 'github-release'})
        self.assertEqual(DECLARATION['schema_version'], 2)
        target = by_name['crate']
        manifest = tomllib.loads((ROOT / target['manifest']).read_text())
        self.assertEqual(target['id'], 'crate:' + manifest['package']['name'])
        self.assertEqual(by_name['github-release']['id'], 'github-release:nickderobertis/onebudgetspec-github-action')
        self.assertEqual(by_name['github-release']['manifest'], 'action.yml')
        config = tomllib.loads((ROOT / 'release-plz.toml').read_text())
        self.assertIs(config['workspace']['publish'], False, 'release-plz only versions and tags')
        self.assertEqual([p['name'] for p in config['package'] if p.get('publish')], [])
        versioned = [p['name'] for p in config['package'] if p.get('release', True)]
        self.assertEqual(versioned, [manifest['package']['name']])
        plz = (ROOT / '.github/workflows/release-plz.yml').read_text()
        self.assertRegex(plz, r'push:\s+branches: \[main\]')
        self.assertIn('--config release-plz.toml', plz)
        self.assertIn('GITHUB_TOKEN: ${{ secrets.RELEASE_PLZ_TOKEN }}', plz)
        self.assertNotIn('CARGO_REGISTRY_TOKEN', plz)
        self.assertNotIn('secrets.GITHUB_TOKEN', plz)
        self.assertIn('gh pr merge "$pr" --repo "$GITHUB_REPOSITORY" --auto --squash', plz)
        agents = (ROOT / 'AGENTS.md').read_text().lower()
        self.assertNotIn('human checkpoint', agents)
        self.assertNotIn('never arm', agents)
        self.assertIn('auto-merge', agents)
        release = (ROOT / '.github/workflows/release.yml').read_text()
        self.assertRegex(release, r'release:\s+types: \[published\]')
        self.assertLess(release.index('  payload:'), release.index('  crate:'))
        self.assertRegex(release, r'crate:\s+needs: \[payload, major-tag\]')
        self.assertRegex(release, r'payload:\s+needs: \[archives\]')
        self.assertIn('scripts/publish-crate.sh "$TAG"', release)
        self.assertIn('scripts/publish-payload.sh "$TAG" dist', release)
        for runner_target in release_probe_archives():
            self.assertIn(f'target: {runner_target}', release)
        self.assertNotIn('cargo publish', release)
        secrets = json.loads((ROOT / 'gh-secrets.json').read_text())
        self.assertEqual(secrets['source'], {'type': 'bitwarden', 'default_field': 'notes'})
        self.assertEqual(secrets['destinations'], [{'type': 'github', 'repository': 'nickderobertis/onebudgetspec-github-action'}])
        expected = {name: ('GH_TOKEN' if name == 'RELEASE_PLZ_TOKEN' else name) for name in ['RELEASE_PLZ_TOKEN', 'CARGO_REGISTRY_TOKEN', 'OPENAI_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN']}
        self.assertEqual(secrets['secrets'], [{'name': name, 'item': item} for name, item in expected.items()])
        used = set()
        for file in (ROOT / '.github/workflows').glob('*.yml'):
            used.update(re.findall(r'secrets\.([A-Z_]+)', file.read_text()))
        self.assertEqual(used - {'GITHUB_TOKEN'}, set(expected))
        self.assertEqual((ROOT / 'README.md').read_text(), (ROOT / target['manifest']).parent.joinpath('README.md').read_text())

    def test_the_readme_says_which_install_failures_are_ridden_out(self):
        for readme in ('README.md', 'crates/onebudgetspec-github-action/README.md'):
            section = (ROOT / readme).read_text().split('\n### What fails the job\n')[1].split('\n### ')[0]
            ridden_out, at_once = ' '.join(section.split()).split('A brief package index outage is ridden out: ')[1].split('. ', 1)
            for passing in ('HTTP 408, 429 or 5xx', 'timeout', 'dropped or refused connection', 'failed name lookup', 'cut short'):
                self.assertIn(passing, ridden_out)
            for lasting in ('other HTTP error', '`Retry-After` longer', 'version the index does not list', 'no digest', 'wrong one',
                            'cannot be unpacked', 'end the install at once'):
                self.assertIn(lasting, at_once)

    def test_dependency_pins_agree(self):
        pins = dict(line.split('=', 1) for line in (ROOT / 'action/dependencies.env').read_text().splitlines() if line and not line.startswith('#'))
        self.assertEqual(json.loads((ROOT / 'package.json').read_text())['devDependencies']['@onebudgetspec/cli'], pins['CORE_CLI_VERSION'])
        workspace = tomllib.loads((ROOT / 'Cargo.toml').read_text())
        self.assertEqual(workspace['workspace']['dependencies']['onebudgetspec-core'], '=' + pins['CORE_CLI_VERSION'])

    def test_action_inputs_and_outputs_are_those_of_v0_5_0_and_v0_6_0(self):
        text = (ROOT / 'action.yml').read_text()
        for release in ('v0.5.0', 'v0.6.0'):
            released = action_interface((ROOT / f'crates/repo-checks/fixtures/{release}/action.yml').read_text())
            self.assertEqual(action_interface(text), released,
                             f'a workflow written for {release} must keep working: change only descriptions')
        for old, new in (('  artifact-name:', '  results-name:'), ('default: budget-history', 'default: history'),
                         ('required: true', 'required: false'), ('\nruns:', '\noutputs:\n  exit:\n    value: none\nruns:')):
            self.assertEqual(text.count(old), 1, old)
            self.assertNotEqual(action_interface(text.replace(old, new)), released, f'planted {new!r}')

    def test_configuration_restatements(self):
        workspace = tomllib.loads((ROOT / 'Cargo.toml').read_text())
        self.assertEqual(tomllib.loads((ROOT / 'clippy.toml').read_text())['msrv'], workspace['workspace']['package']['rust-version'])
        measured = set()
        for file in (ROOT / 'crates').glob('*/project.json'):
            project = json.loads(file.read_text())
            if 'rust-coverage.sh ' in project['targets'].get('test', {}).get('options', {}).get('command', ''):
                measured.add(project['name'])
                self.assertIn('{workspaceRoot}/target', project['targets']['test']['outputs'])
        aggregate = json.loads((ROOT / 'project.json').read_text())['targets']['coverage']['dependsOn']
        self.assertEqual(measured, {name for dependency in aggregate for name in dependency['projects']})

    def test_probe_and_real_onevcs(self):
        binary = shutil.which('onevcs')
        self.assertIsNotNone(binary, 'bootstrap must install onevcs')
        binary = str(Path(binary).resolve())
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            checkout = temp / 'checkout'
            shutil.copytree(ROOT / 'scripts', checkout / 'scripts')
            shutil.copy2(ROOT / 'release-targets.toml', checkout)
            home = temp / 'home'
            home.mkdir()
            env = onevcs_environment(home)
            for args in [['git', 'init', '-b', 'main', str(checkout)], ['git', '-C', str(checkout), 'add', '.'], ['git', '-C', str(checkout), '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'feat: scaffold']]:
                result = run(args, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
            result = run([binary, 'release', 'declaration', str(checkout), '--json'], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            for target in DECLARATION['target']:
                self.assertIn(target['id'], result.stdout)
            result = run([binary, 'register', str(checkout), '--origin', 'https://github.com/example/scaffold-test'], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            stub = temp / 'bin'
            stub.mkdir()
            curl = stub / 'curl'
            response_file = temp / 'response'
            exit_file = temp / 'exit'
            curl.write_text(f'#!/usr/bin/env python3\nfrom pathlib import Path\nimport sys\nsys.stdout.write(Path({str(response_file)!r}).read_text())\nsys.exit(int(Path({str(exit_file)!r}).read_text()))\n')
            curl.chmod(0o755)
            env['PATH'] = str(stub) + os.pathsep + os.environ['PATH']
            identifier = DECLARATION['target'][0]['id']
            name = identifier.split(':')[1]
            for response, code, answer, reason in [
                (json.dumps({'crate': {'id': name, 'max_stable_version': '1.2.3'}}) + '\n200', '0', '1.2.3', None),
                ('{}\n404', '0', '', None),
                (json.dumps({'crate': {'id': name, 'max_stable_version': None}}) + '\n200', '0', '', None),
                ('{invalid}\n200', '0', '', 'release-probe:'),
                ('', '28', '', 'request failed'),
                ('{}\n503', '0', '', 'HTTP 503'),
                (json.dumps({'crate': {'id': 'another', 'max_stable_version': '1.2.3'}}) + '\n200', '0', '', 'different crate'),
                ('{}\n200', '0', '', 'release-probe:'),
                ('[]\n200', '0', '', 'release-probe:'),
                (json.dumps({'crate': {'id': name}}) + '\n200', '0', '', 'release-probe:'),
                (json.dumps({'crate': {'id': name, 'max_stable_version': 123}}) + '\n200', '0', '', 'invalid stable version'),
                (json.dumps({'crate': {'id': name, 'max_stable_version': 'bad'}}) + '\n200', '0', '', 'invalid stable version'),
            ]:
                response_file.write_text(response)
                exit_file.write_text(code)
                probe = run([str(checkout / DECLARATION['probe']), identifier], env=env, cwd=temp)
                if reason:
                    self.assertNotEqual(probe.returncode, 0)
                    self.assertIn(reason, probe.stderr)
                else:
                    self.assertEqual(probe.returncode, 0, probe.stderr)
                    self.assertEqual(probe.stdout.strip(), answer)
                latest = run([binary, 'release', 'latest', str(checkout), '--target', 'crate', '--json'], env=env)
                if reason:
                    self.assertIn('not-answered', latest.stdout + latest.stderr)
                    self.assertIn(reason, latest.stdout + latest.stderr)
                else:
                    self.assertEqual(latest.returncode, 0, latest.stderr)
                    self.assertIn(answer if answer else 'no-release', latest.stdout)
            for arguments in [[], [identifier, '1.0.0', 'extra']]:
                output = run([str(checkout / DECLARATION['probe']), *arguments], env=env)
                self.assertNotEqual(output.returncode, 0)
                self.assertIn('expected one', output.stderr)
            output = run([str(checkout / DECLARATION['probe']), identifier, '1.0.0'], env=env)
            self.assertIn('only asked of a github-release', output.stderr)
            output = run([str(checkout / DECLARATION['probe']), DECLARATION['target'][1]['id'], 'bad'], env=env)
            self.assertIn('not a stable version', output.stderr)
            declaration_path = checkout / 'release-targets.toml'
            original = declaration_path.read_text()
            declaration_path.write_text(original.replace(identifier, 'npm:unsupported'))
            output = run([str(checkout / DECLARATION['probe']), 'npm:unsupported'], env=env)
            self.assertNotEqual(output.returncode, 0)
            self.assertIn('unsupported registry', output.stderr)
            declaration_path.write_text(original)
            unknown = run([str(checkout / DECLARATION['probe']), 'crate:unknown'], env=env)
            self.assertNotEqual(unknown.returncode, 0)
            self.assertIn('unknown identifier', unknown.stderr)
            unknown = run([binary, 'release', 'latest', str(checkout), '--target', 'unknown', '--json'], env=env)
            self.assertNotEqual(unknown.returncode, 0)
            self.assertIn('unknown', unknown.stderr)


# Where the action's own code lives: the driver's sources and the scripts action.yml runs.
ACTION_SOURCES = ('crates/onebudgetspec-github-action/src', 'action')
# The one source allowed to start `gh`: the request counter, which forwards what onevcs and budget
# commands send and starts no request of its own.
FORWARDER = 'proxy.rs'
# A process started as git or gh, in any language the action is written in, or GitHub's API named.
HOST_CALLS = [
    re.compile(r'Command::new\(\s*"(?:git|gh)"'),
    re.compile(r"""\[\s*['"](?:git|gh)['"]"""),
    re.compile(r'(?:^|[;&|(`]|\$\()\s*(?:git|gh)\s', re.M),
    re.compile(r'api\.github\.com'),
]


def host_calls(root):
    """Every line of the action's own sources under `root` that starts git or gh or names GitHub's
    API address, as `path:line: text`, the request counter excepted by name."""
    found = []
    for base in ACTION_SOURCES:
        for path in sorted((root / base).rglob('*')):
            if not path.is_file() or path.name == FORWARDER or path.suffix not in ('.rs', '.sh', '.py'):
                continue
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                # A comment names these freely; an address's own `//` is not one.
                code = re.sub(r'(?:^|\s)//.*' if path.suffix == '.rs' else r'(?:^|\s)#.*', '', line)
                if any(pattern.search(code) for pattern in HOST_CALLS):
                    found.append(f'{path.relative_to(root)}:{number}: {line.strip()}')
    return found


class HostBoundary(unittest.TestCase):
    """The action reaches version control and GitHub only through onevcs."""

    def test_no_action_source_starts_git_or_gh_or_names_the_api(self):
        self.assertEqual(host_calls(ROOT), [], 'reach the checkout and GitHub through onevcs instead')

    def test_a_planted_call_fails_the_scan(self):
        planted = {
            'crates/onebudgetspec-github-action/src/planted.rs': 'fn f() { std::process::Command::new("git"); }\n',
            'action/planted.sh': 'head="$(git rev-parse HEAD)"\n',
            'action/planted.py': "subprocess.run(['gh', 'api', 'user'])\n",
            'crates/onebudgetspec-github-action/src/named.rs': 'const URL: &str = "https://api.github.com/user";\n',
        }
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp)
            for base in ACTION_SOURCES:
                shutil.copytree(ROOT / base, copy / base)
            self.assertEqual(host_calls(copy), [], 'the control: the copy scans clean')
            for relative, text in planted.items():
                (copy / relative).write_text(text)
            found = {line.split(':', 1)[0] for line in host_calls(copy)}
            self.assertEqual(found, set(planted))
            # The counter's forwarding is excepted by name, and only that file is.
            (copy / 'crates/onebudgetspec-github-action/src' / FORWARDER).write_text('Command::new("gh");\n')
            self.assertEqual({line.split(':', 1)[0] for line in host_calls(copy)}, set(planted))


# Every workflow this repository hands others, and the README's own example.
WORKFLOW_DOCUMENTS = ('examples/budget-report.yml', 'examples/collect-budget-results.yml', 'README.md')


def concurrency_groups(relative):
    """Every `group:` a workflow document states, at the workflow or a job, read from its YAML; in the
    README, from its YAML blocks alone."""
    text = (ROOT / relative).read_text()
    if relative.endswith('.md'):
        text = '\n'.join(re.findall(r'```yaml\n(.*?)```', text, re.S))
    return re.findall(r'^\s*group:\s*(.+?)\s*$', text, re.M)


def push(sha):
    """The context of a push to the base branch at `sha`."""
    return {'github': {'event_name': 'push', 'event': {}, 'sha': sha, 'ref': 'refs/heads/main', 'ref_name': 'main'}}


def pull_request_push(sha):
    """The context of a push to pull request 7, its merge commit `sha`."""
    return {'github': {'event_name': 'pull_request', 'event': {'pull_request': {'number': '7'}}, 'sha': sha,
                       'ref': 'refs/pull/7/merge', 'ref_name': '7/merge'}}


class Concurrency(unittest.TestCase):
    """Two base pushes never share a run's group, so neither cancels or replaces the other's run and
    loses a commit's history; two pushes to one pull request always do, so one comment writer runs."""

    def test_base_pushes_take_two_groups_and_one_pull_request_one(self):
        for relative in WORKFLOW_DOCUMENTS:
            groups = concurrency_groups(relative)
            self.assertTrue(groups, f'{relative} states a concurrency group')
            for group in groups:
                with self.subTest(document=relative, group=group):
                    self.assertNotEqual(expand(group, push('a' * 40)), expand(group, push('b' * 40)))
                    self.assertEqual(expand(group, pull_request_push('a' * 40)),
                                     expand(group, pull_request_push('b' * 40)))

    def test_a_group_by_branch_is_refused(self):
        # The control: today's group by ref puts every base push in one group.
        group = 'budget-report-${{ github.event.pull_request.number || github.ref }}'
        self.assertEqual(expand(group, push('a' * 40)), expand(group, push('b' * 40)))
        self.assertEqual(len(concurrency_groups('examples/collect-budget-results.yml')), 2,
                         'the collect-only example states one at the workflow and one at its job')


class SessionBus(unittest.TestCase):
    """`onevcs register` reaches the real `gh` with no token, which must not autolaunch a session bus."""

    def test_the_onevcs_environment_starts_no_bus(self):
        if not sys.platform.startswith('linux') or shutil.which('gh') is None:
            self.skipTest('no session bus can start here: this needs the real gh on Linux')
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            calls = temp / 'dbus-launch-calls'
            # Only records and fails, first on the PATH `gh` searches, so a failing guard starts nothing.
            stand_in = temp / 'bin' / 'dbus-launch'
            stand_in.parent.mkdir()
            stand_in.write_text(f'#!/bin/sh\necho called >> "{calls}"\nexit 1\n')
            stand_in.chmod(0o755)
            tokens = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN')
            environment = {key: value for key, value in onevcs_environment(temp).items() if key not in tokens}
            # This host's own login stays out of it. `auth token` asks the keyring and sends nothing anywhere.
            environment.update({'GH_CONFIG_DIR': str(temp / 'gh-config'), 'PATH': f'{stand_in.parent}{os.pathsep}{os.environ["PATH"]}'})

            def asks(given):
                calls.unlink(missing_ok=True)
                run([shutil.which('gh'), 'auth', 'token'], env=given, cwd=temp)
                return len(calls.read_text().splitlines()) if calls.exists() else 0

            asked = asks({key: value for key, value in environment.items() if key != 'DBUS_SESSION_BUS_ADDRESS'})
            if not asked:
                self.skipTest('this gh no longer asks for a session bus without the variable, so none can leak')
            self.assertEqual(asked, 1, 'the control: one call autolaunches one bus')
            self.assertEqual(asks(environment), 0, 'this environment lets gh start a session bus; give it DBUS_SESSION_BUS_ADDRESS=disabled:')


class ReleaseRunners(unittest.TestCase):
    """The archive matrix keeps its runners, and each archive is built on the machine it is named for."""

    # What each gate host owns and how the other targets differ from it, independent of the script.
    TARGETS = {
        ('Linux', 'x86_64'): {
            'own': 'x86_64-unknown-linux-gnu', 'os only': 'x86_64-apple-darwin',
            'architecture only': 'aarch64-unknown-linux-gnu', 'both': 'aarch64-apple-darwin'},
        ('Linux', 'aarch64'): {
            'own': 'aarch64-unknown-linux-gnu', 'os only': 'aarch64-apple-darwin',
            'architecture only': 'x86_64-unknown-linux-gnu', 'both': 'x86_64-apple-darwin'},
        ('Darwin', 'arm64'): {
            'own': 'aarch64-apple-darwin', 'os only': 'aarch64-unknown-linux-gnu',
            'architecture only': 'x86_64-apple-darwin', 'both': 'x86_64-unknown-linux-gnu'},
    }[(platform.system(), platform.machine())]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.dist = self.temp / 'dist'
        driver = self.temp / 'onebudgetspec-github-action'
        plugin = self.temp / 'plugin/bin/onebudgetspec-plugin-onevcs'
        plugin.parent.mkdir(parents=True)
        for binary in (driver, plugin):
            binary.write_text('#!/bin/sh\n')
            binary.chmod(0o755)
        self.environment = {
            **os.environ, 'DRIVER_BINARY': str(driver), 'PLUGIN_ROOT': str(self.temp / 'plugin'), 'DIST_DIRECTORY': str(self.dist)}

    def build(self, target):
        return run([shutil.which('bash'), str(ROOT / 'scripts/build-action-archive.sh'), '7.8.9', target], env=self.environment, cwd=self.temp)

    @staticmethod
    def job(workflow, name):
        text = (ROOT / '.github/workflows' / workflow).read_text()
        return re.search(rf'^  {name}:\n(.*?)(?=^  \S|\Z)', text, re.M | re.S)[1]

    def test_apple_archive_runs_on_a_label_the_gate_runs_on(self):
        matrix = re.findall(r'- \{ runner: ([^,]+), target: ([^ ]+) \}', self.job('release.yml', 'archives'))
        runners = {target: runner for runner, target in matrix}
        self.assertEqual(runners, {
            'x86_64-unknown-linux-gnu': 'ubuntu-24.04',
            'aarch64-unknown-linux-gnu': 'ubuntu-24.04-arm',
            'aarch64-apple-darwin': 'macos-latest',
        })
        self.assertEqual(set(runners), set(release_probe_archives()))
        gate = re.search(r'os: \[(.+?)\]', self.job('ci.yml', 'gate'))[1].split(', ')
        self.assertIn(runners['aarch64-apple-darwin'], gate)

    def test_a_target_that_is_not_this_machine_is_refused(self):
        for difference in ('os only', 'architecture only', 'both'):
            target = self.TARGETS[difference]
            with self.subTest(difference):
                answer = self.build(target)
                self.assertNotEqual(answer.returncode, 0)
                self.assertIn(target, answer.stderr)
                self.assertIn(f'{platform.system()} {platform.machine()}', answer.stderr)
                self.assertEqual(list(self.dist.glob('**/*')), [], 'no archive is written')

    def assert_own_archive_written(self, answer):
        self.assertEqual((answer.returncode, answer.stderr), (0, ''))
        archive = self.dist / f'onebudgetspec-github-action-7.8.9-{self.TARGETS["own"]}.tar.gz'
        self.assertEqual(list(self.dist.iterdir()), [archive])
        with tarfile.open(archive) as contents:
            names = {Path(name).name for name in contents.getnames()}
        self.assertLessEqual({'onebudgetspec-github-action', 'onebudgetspec-plugin-onevcs'}, names)

    def test_this_machines_target_writes_its_archive(self):
        self.assert_own_archive_written(self.build(self.TARGETS['own']))

    def test_overrides_package_without_a_rust_toolchain(self):
        # PATH holds only the real tools packaging uses: no rustc or cargo for the guard or a build to reach.
        tools = self.temp / 'tools'
        tools.mkdir()
        for tool in ('cp', 'dirname', 'gzip', 'mkdir', 'mktemp', 'rm', 'tar', 'tr', 'uname'):
            (tools / tool).symlink_to(shutil.which(tool))
        self.environment['PATH'] = str(tools)
        self.assert_own_archive_written(self.build(self.TARGETS['own']))


class ReleaseRun(unittest.TestCase):
    """Runs release.yml's own lines as its jobs' needs allow; GitHub's runner alone is doubled."""

    WORKFLOW = mapping((ROOT / '.github/workflows/release.yml').read_text())
    JOBS = mapping(WORKFLOW['jobs'])
    TARGETS = ['x86_64-unknown-linux-gnu', 'aarch64-unknown-linux-gnu', 'aarch64-apple-darwin']

    @staticmethod
    def released(tag):
        return {'github': {'event': {'release': {'tag_name': tag}}, 'ref_name': tag}, 'inputs': {}}

    @staticmethod
    def by_hand(tag):
        # Dispatched from main, so a line reading the ref instead of the input publishes the wrong thing.
        return {'github': {'event': {'inputs': {'tag': tag}}, 'ref_name': 'main'}, 'inputs': {'tag': tag}}

    @staticmethod
    def steps(job):
        return [mapping(textwrap.dedent('  ' + step)) for step in re.findall(r'(?m)^- (.*\n(?:  .*\n|\n)*)', job['steps'])]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.path = os.environ['PATH']
        self.received = self.workspace / 'received'
        self.received.touch()

    def uses(self, action, ref):
        """What an action a job uses does to its workspace, where a journey needs it to; `ref` is a checkout's."""

    def run_line(self, line, env):
        # bash -e is what GitHub runs a step with when the step names no shell. Nothing else is
        # inherited, so a line can only learn the tag from what the workflow gave it.
        environment = {'PATH': self.path, 'RECEIVED': str(self.received), **env}
        return run([shutil.which('bash'), '-e', '-c', line], env=environment, cwd=self.workspace)

    def run_job(self, name, job, entry, contexts):
        """Run one matrix entry's steps in order, stopping at a failure; answers its checkouts and whether it passed."""
        scope = {**contexts, 'matrix': entry}
        scope['env'] = {**contexts['env'], **{key: expand(value, scope) for key, value in mapping(job.get('env', '')).items()}}
        checkouts = []
        for step in self.steps(job):
            if 'uses' in step:
                action = step['uses'].split('@')[0]
                ref = expand(mapping(step.get('with', '')).get('ref', contexts['github']['ref_name']), scope)
                if action == 'actions/checkout':
                    checkouts.append((name, ref))
                self.uses(action, ref)
            if 'run' in step:
                env = {**scope['env'], 'GITHUB_REF_NAME': contexts['github']['ref_name']}
                env.update({key: expand(value, scope) for key, value in mapping(step.get('env', '')).items()})
                if self.run_line(expand(step['run'], scope), env).returncode:
                    return checkouts, False
        return checkouts, True

    def publish(self, route):
        """Run the jobs as their needs allow; answers each doubled script's arguments and every checkout's ref."""
        contexts = {**route, 'secrets': {'CARGO_REGISTRY_TOKEN': 'registry-token'}}
        contexts['github'] = {**route['github'], 'token': 'github-token'}
        contexts['env'] = {key: expand(value, contexts) for key, value in mapping(self.WORKFLOW['env']).items()}
        checkouts, passed = [], set()
        for name, body in self.JOBS.items():
            job = mapping(body)
            if not set(filter(None, job.get('needs', '').strip('[]').split(', '))) <= passed:
                continue
            targets = re.findall(r'target: ([^ ]+) \}', job.get('strategy', ''))
            for entry in [{'target': target} for target in targets] or [{}]:
                ran, succeeded = self.run_job(name, job, entry, contexts)
                checkouts += ran
                if not succeeded:
                    break
            else:
                passed.add(name)
        return self.received.read_text().splitlines(), checkouts


class ReleaseWorkflow(ReleaseRun):
    """What release.yml's lines hand to the scripts they call, on both routes; those scripts are doubled."""

    def setUp(self):
        super().setUp()
        (self.workspace / 'scripts').mkdir()
        for script in ('build-action-archive.sh', 'publish-payload.sh', 'move-major-tag.sh', 'publish-crate.sh'):
            (self.workspace / 'scripts' / script).write_text('echo "$(basename "$0") $*" >> "$RECEIVED"\n')

    def test_it_starts_on_a_published_release_or_by_hand_with_a_required_tag(self):
        triggers = mapping(self.WORKFLOW['on'])
        self.assertEqual(set(triggers), {'release', 'workflow_dispatch'})
        self.assertEqual(mapping(triggers['release']), {'types': '[published]'})
        inputs = mapping(mapping(triggers['workflow_dispatch'])['inputs'])
        self.assertEqual(set(inputs), {'tag'})
        tag = mapping(inputs['tag'])
        self.assertEqual((tag['required'], tag['type']), ('true', 'string'))

    def test_both_routes_hand_the_one_tag_to_every_script_and_checkout(self):
        for label, route, tag in (('release event', self.released, 'v0.1.0'), ('by hand', self.by_hand, 'v2.3.4-rc.1')):
            with self.subTest(route=label):
                self.received.write_text('')
                received, checkouts = self.publish(route(tag))
                # The archive script's interface is the bare version, so this line strips the v.
                builds = [f'build-action-archive.sh {tag.removeprefix("v")} {target}' for target in self.TARGETS]
                self.assertEqual(received, [*builds, f'publish-payload.sh {tag} dist', f'move-major-tag.sh {tag}',
                                            f'publish-crate.sh {tag}'])
                ref = f'refs/tags/{tag}'
                self.assertEqual(checkouts, [('archives', ref)] * 3 + [('payload', ref),
                                                                   ('major-tag', route(tag)['github']['ref_name']), ('crate', ref)])

    def test_a_refused_tag_stops_the_whole_run_before_any_checkout(self):
        for tag in ('', 'main'):
            with self.subTest(tag=tag):
                self.assertEqual(self.publish(self.by_hand(tag)), ([], []))

    def test_the_refusal_is_the_first_step_and_takes_only_a_release_tag(self):
        refusal = self.steps(mapping(self.JOBS['archives']))[0]
        self.assertEqual(refusal['name'], 'Require a release tag')
        for tag in ('v0.1.0', 'v12.3.45', 'v1.2.3-rc.1'):
            with self.subTest(tag=tag):
                answer = self.run_line(refusal['run'], {'TAG': tag})
                self.assertEqual((answer.returncode, answer.stderr), (0, ''))
        for tag in ('', 'main', '0.1.0', 'v1', 'v1.2.3 ', 'v1.2.3\nmain', 'v1.2.3/../../evil', 'v1.2.3-$(id)'):
            with self.subTest(tag=tag):
                answer = self.run_line(refusal['run'], {'TAG': tag})
                self.assertNotEqual(answer.returncode, 0)
                self.assertIn('is not a release tag like v1.2.3', answer.stderr)

    def test_three_archives_then_the_payload_then_v1_then_the_crate(self):
        archives, payload, major, crate = (mapping(self.JOBS[name]) for name in ('archives', 'payload', 'major-tag', 'crate'))
        self.assertEqual(re.findall(r'target: ([^ ]+) \}', archives['strategy']), self.TARGETS)
        self.assertEqual((payload['needs'], major['needs'], crate['needs']), ('[archives]', '[payload]', '[payload, major-tag]'))
        self.assertEqual(mapping(major['permissions']), {'contents': 'write'})


class MajorTag(ReleaseRun):
    """Where `v1` is after release.yml ran for a release, the scripts it calls and git being the real ones: only the
    archive builds and the crate's publication are doubled, and the release host at its `gh` and `curl` boundary."""

    def setUp(self):
        super().setUp()
        self.origin = self.workspace / 'origin.git'
        self.source = self.workspace / 'source'
        self.job, self.artifacts, self.assets = (self.workspace / name for name in ('job', 'artifacts', 'assets'))
        for directory in (self.artifacts, self.assets, self.workspace / 'bin'):
            directory.mkdir()
        self.git('init', '--quiet', '--bare', str(self.origin), cwd=self.workspace)
        # The host's own account of each tag it was made to move, among the uploads in order.
        hook = self.origin / 'hooks/post-receive'
        hook.write_text(f'#!/bin/sh\nwhile read -r _ _ ref; do case "$ref" in refs/tags/v[0-9]) echo "moved $ref" >> {self.received};; esac; done\n')
        hook.chmod(0o755)
        shutil.copytree(ROOT / 'scripts', self.source / 'scripts')
        for file in ('action.yml', 'release-targets.toml'):
            shutil.copy2(ROOT / file, self.source)
        (self.source / 'scripts/build-action-archive.sh').write_text(
            'mkdir -p dist && echo "$2" > "dist/onebudgetspec-github-action-$1-$2.tar.gz"\n')
        (self.source / 'scripts/publish-crate.sh').write_text('echo "crate $1" >> "$RECEIVED"\n')
        self.git('init', '--quiet', '--initial-branch', 'main')
        self.git('remote', 'add', 'origin', str(self.origin))
        for tool, body in (('gh', f'''
import pathlib, shutil, sys
tag, files = sys.argv[3], [argument for argument in sys.argv[4:] if pathlib.Path(argument).is_file()]
if pathlib.Path({str(self.workspace / 'host-down')!r}).exists():
    sys.exit('HTTP 502: the upload was refused')
release = pathlib.Path({str(self.assets)!r}) / tag
release.mkdir(exist_ok=True)
for file in files:
    shutil.copy(file, release)
open({str(self.received)!r}, 'a').write(f'payload {{tag}}\\n')
'''), ('curl', f'''
import json, pathlib, sys
assets, url = pathlib.Path({str(self.assets)!r}), sys.argv[-1]
if '/releases/tags/' in url:
    tag = url.rsplit('/', 1)[1]
    held = sorted((assets / tag).iterdir()) if (assets / tag).is_dir() else []
    listed = [{{'name': file.name, 'browser_download_url': f'https://assets.example/{{tag}}/{{file.name}}'}} for file in held]
    answer, status = json.dumps({{'tag_name': tag, 'draft': False, 'prerelease': False, 'assets': listed}}), 200 if held else 404
else:
    answer, status = (assets / url.split('assets.example/')[1]).read_text(), 200
sys.stdout.write(f'{{answer}}\\n{{status}}')
''')):
            script = self.workspace / 'bin' / tool
            script.write_text(f'#!{sys.executable}{body}')
            script.chmod(0o755)
        self.path = f'{self.workspace / "bin"}{os.pathsep}{self.path}'

    def git(self, *arguments, cwd=None):
        answer = run(['git', '-c', 'user.name=release', '-c', 'user.email=release@example.invalid', *arguments], cwd=cwd or self.source)
        self.assertEqual(answer.returncode, 0, answer.stderr)
        return answer.stdout.strip()

    def uses(self, action, ref):
        # Each job has a workspace of its own, and hands files on only as artifacts.
        if action == 'actions/checkout':
            shutil.rmtree(self.job, ignore_errors=True)
            self.git('clone', '--quiet', '--depth', '1', '--branch', ref.removeprefix('refs/tags/'), self.origin.as_uri(),
                     str(self.job), cwd=self.workspace)
        elif action == 'actions/upload-artifact':
            shutil.copytree(self.job / 'dist', self.artifacts, dirs_exist_ok=True)
        elif action == 'actions/download-artifact':
            shutil.copytree(self.artifacts, self.job / 'dist', dirs_exist_ok=True)

    def run_line(self, line, env):
        environment = {'PATH': self.path, 'RECEIVED': str(self.received), 'GITHUB_REPOSITORY': 'owner/repo', **env}
        return run([shutil.which('bash'), '-e', '-c', line], env=environment, cwd=self.job if self.job.exists() else self.workspace)

    def release(self, tag, by_hand=False):
        """Cut a release, an annotated tag as release-plz makes it, and run the workflow it starts."""
        if not self.git('tag', '--list', tag):
            self.git('add', '-A')
            self.git('commit', '--quiet', '--allow-empty', '-m', f'chore: release {tag}')
            self.git('tag', '-a', tag, '-m', tag)
            self.git('push', '--quiet', 'origin', 'main', tag)
        self.received.write_text('')
        shutil.rmtree(self.artifacts)
        self.artifacts.mkdir()
        done, _ = self.publish((self.by_hand if by_hand else self.released)(tag))
        return done

    def assert_v1_on(self, tag):
        self.assertEqual(self.git('rev-parse', 'refs/tags/v1', cwd=self.origin), self.git('rev-parse', f'{tag}^{{commit}}'))

    def test_v1_moves_to_each_1_x_release_once_its_payload_is_published(self):
        for tag in ('v1.0.0', 'v1.9.0', 'v1.10.0'):
            with self.subTest(tag=tag):
                self.assertEqual(self.release(tag), [f'payload {tag}', 'moved refs/tags/v1', f'crate {tag}'])
                self.assert_v1_on(tag)
        # Republished by hand, an older release takes no repository back to it.
        self.assertEqual(self.release('v1.9.0', by_hand=True), ['payload v1.9.0', 'crate v1.9.0'])
        self.assert_v1_on('v1.10.0')

    def test_v1_stays_where_it_was_when_the_payload_is_not_published(self):
        self.release('v1.0.0')
        (self.workspace / 'host-down').touch()
        self.assertEqual(self.release('v1.1.0'), [])
        self.assert_v1_on('v1.0.0')
        # Published by hand once the host answers, that release takes v1.
        (self.workspace / 'host-down').unlink()
        self.assertEqual(self.release('v1.1.0', by_hand=True), ['payload v1.1.0', 'moved refs/tags/v1', 'crate v1.1.0'])
        self.assert_v1_on('v1.1.0')

    def test_v1_stays_where_it_was_for_another_major_and_a_pre_release(self):
        self.release('v1.0.0')
        for tag in ('v1.1.0-rc.1', 'v2.0.0'):
            with self.subTest(tag=tag):
                self.assertEqual(self.release(tag), [f'payload {tag}', f'crate {tag}'])
                self.assert_v1_on('v1.0.0')
        self.assertEqual(self.git('tag', '--list', 'v2', cwd=self.origin), '')

    def test_the_script_moves_nothing_for_a_release_with_no_readable_payload(self):
        self.release('v1.0.0')
        self.git('commit', '--quiet', '--allow-empty', '-m', 'chore: release v1.1.0')
        self.git('tag', '-a', 'v1.1.0', '-m', 'v1.1.0')
        self.git('push', '--quiet', 'origin', 'main', 'v1.1.0')
        for tag, status, reason in (('v1.1.0', 1, 'has no usable action payload'), ('nonsense', 2, 'expected a release tag')):
            with self.subTest(tag=tag):
                answer = self.run_line('bash scripts/move-major-tag.sh "$TAG"', {'TAG': tag})
                self.assertEqual(answer.returncode, status, answer.stderr)
                self.assertIn(reason, answer.stderr)
                self.assert_v1_on('v1.0.0')


class Publishing(unittest.TestCase):
    """The real scripts and probe; only curl's registries and cargo's upload are stubbed."""

    VERSION = '7.8.9'
    REPOSITORY = 'nickderobertis/onebudgetspec-github-action'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.checkout = self.temp / 'checkout'
        shutil.copytree(ROOT / 'scripts', self.checkout / 'scripts')
        shutil.copy2(ROOT / 'release-targets.toml', self.checkout)
        shutil.copy2(ROOT / 'action.yml', self.checkout)
        self.bin = self.temp / 'bin'
        self.bin.mkdir()
        self.published = self.temp / 'published'
        self.responses = self.temp / 'responses.json'
        (self.bin / 'curl').write_text(f'''#!/usr/bin/env python3
import json, sys
answers = json.load(open({str(self.responses)!r}))
url = sys.argv[-1]
for key, (body, status) in answers.items():
    if url.endswith(key):
        sys.stdout.write(body + "\\n" + str(status))
        sys.exit(0)
sys.stdout.write("missing\\n404")
''')
        (self.bin / 'cargo').write_text(f'''#!/usr/bin/env bash
case "$1" in
  pkgid) echo "path+file:///checkout#{self.VERSION}" ;;
  publish) echo "$*" >> {self.published} ;;
  *) exit 64 ;;
esac
''')
        (self.bin / 'gh').write_text(f'''#!/usr/bin/env bash
printf '%s\\n' "$*" >> {self.temp / 'gh-calls'}
''')
        for tool in ('curl', 'cargo', 'gh'):
            (self.bin / tool).chmod(0o755)
        self.environment = {**os.environ, 'PATH': f'{self.bin}{os.pathsep}{os.environ["PATH"]}', 'GITHUB_REPOSITORY': self.REPOSITORY}

    def payload(self, **overrides):
        assets = {'action.yml': 'name: action'}
        for target in release_probe_archives():
            assets[f'onebudgetspec-github-action-{self.VERSION}-{target}.tar.gz'] = 'archive ' + target
        sums = ''.join(f'{hashlib.sha256(body.encode()).hexdigest()}  {name}\n' for name, body in assets.items())
        assets['SHA256SUMS'] = sums
        assets.update(overrides)
        return {name: body for name, body in assets.items() if body is not None}

    def serve(self, assets, tag=None, crate=None, draft=False):
        tag = tag or f'v{self.VERSION}'
        listing = {
            'tag_name': tag, 'draft': draft, 'prerelease': False,
            'assets': [{'name': name, 'browser_download_url': f'https://assets.example/{name}'} for name in assets]}
        answers = {f'/releases/tags/v{self.VERSION}': (json.dumps(listing), 200)}
        answers.update({f'/{name}': (body, 200) for name, body in assets.items()})
        name = 'onebudgetspec-github-action'
        answers[f'/crates/{name}'] = (json.dumps({'crate': {'id': name, 'max_stable_version': crate}}), 200)
        self.responses.write_text(json.dumps(answers))

    def publish(self):
        return run(['bash', str(self.checkout / 'scripts/publish-crate.sh'), f'v{self.VERSION}'], env=self.environment, cwd=self.temp)

    def test_crate_is_published_only_after_the_exact_payload_is_verified(self):
        self.serve(self.payload())
        answer = self.publish()
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertEqual(self.published.read_text().strip(), 'publish --locked -p onebudgetspec-github-action')

    def test_absent_or_mismatched_payload_stops_the_crate(self):
        archive = f'onebudgetspec-github-action-{self.VERSION}-aarch64-apple-darwin.tar.gz'
        for name, assets, kwargs, reason in [
            ('no release', None, {}, 'no usable action payload'),
            ('missing archive', self.payload(**{archive: None}), {}, 'no usable action payload'),
            ('missing action', self.payload(**{'action.yml': None}), {}, 'no usable action payload'),
            ('missing checksums', self.payload(SHA256SUMS=None), {}, 'no usable action payload'),
            ('tampered archive', self.payload(**{archive: 'changed'}), {}, 'no usable action payload'),
            ('draft', self.payload(), {'draft': True}, 'no usable action payload'),
            ('another version', self.payload(), {'tag': 'v7.8.8'}, 'could not verify'),
        ]:
            with self.subTest(name):
                if assets is None:
                    self.responses.write_text('{}')
                else:
                    self.serve(assets, **kwargs)
                answer = self.publish()
                self.assertNotEqual(answer.returncode, 0)
                self.assertIn(reason, answer.stderr)
                self.assertFalse(self.published.exists(), 'nothing reaches the registry')

    def test_a_rerun_skips_a_version_already_served(self):
        self.serve(self.payload(), crate=self.VERSION)
        answer = self.publish()
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertFalse(self.published.exists())

    def test_probe_answers_the_newest_usable_release(self):
        assets = self.payload()
        listing = {'tag_name': f'v{self.VERSION}', 'draft': False, 'prerelease': False,
                   'assets': [{'name': name, 'browser_download_url': f'https://assets.example/{name}'} for name in assets]}
        answers = {'/releases/latest': (json.dumps(listing), 200), **{f'/{n}': (b, 200) for n, b in assets.items()}}
        self.responses.write_text(json.dumps(answers))
        identifier = f'github-release:{self.REPOSITORY}'
        probe = run([str(self.checkout / 'scripts/release-probe.sh'), identifier], env=self.environment)
        self.assertEqual((probe.returncode, probe.stdout.strip()), (0, self.VERSION), probe.stderr)
        answers['/releases/latest'] = ('{}', 500)
        self.responses.write_text(json.dumps(answers))
        probe = run([str(self.checkout / 'scripts/release-probe.sh'), identifier], env=self.environment)
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn('HTTP 500', probe.stderr)

    def test_payload_upload_names_every_asset_with_checksums(self):
        dist = self.temp / 'dist'
        dist.mkdir()
        (dist / f'onebudgetspec-github-action-{self.VERSION}-x.tar.gz').write_text('archive')
        answer = run(['bash', str(self.checkout / 'scripts/publish-payload.sh'), f'v{self.VERSION}', str(dist)], env=self.environment, cwd=self.temp)
        self.assertEqual(answer.returncode, 0, answer.stderr)
        calls = (self.temp / 'gh-calls').read_text()
        self.assertIn(f'release upload v{self.VERSION}', calls)
        for name in ('action.yml', 'SHA256SUMS', '.tar.gz'):
            self.assertIn(name, calls)
        sums = (dist / 'SHA256SUMS').read_text()
        self.assertIn('  action.yml', sums)
        self.assertIn(f'  onebudgetspec-github-action-{self.VERSION}-x.tar.gz', sums)
        refused = run(['bash', str(self.checkout / 'scripts/publish-payload.sh'), 'nonsense', str(dist)], env=self.environment, cwd=self.temp)
        self.assertEqual(refused.returncode, 2)


# Every budgets file here and each budget it holds: the Nx target CI measures it with, the report
# that target saves, and the ci.yml jobs that run the target and upload that report, each with the
# step that runs it; or, as `unmeasured`, why CI does not measure it.
BUDGET_RESULTS = {
    '.github/reporting/budgets.yaml': {
        'action-report-github-api-requests-per-run': {
            'target': 'report-job:budgets',
            'report': 'budget-reports/report-job.json',
            'jobs': {'gate': 'just check', 'check-all': 'just check all'},
        },
    },
}
# The job that collects those uploads: in ci.yml on pull requests, and alone in its own workflow
# on pushes to main. It runs no budget command, so no required check may wait for it.
COLLECTOR = 'budget-results'
COLLECTOR_PUSH_WORKFLOW = '.github/workflows/budget-results.yml'
COLLECTOR_PERMISSIONS = {'contents': 'read', 'actions': 'read', 'pull-requests': 'write'}
RELEASED_ACTION = re.compile(r'nickderobertis/onebudgetspec-github-action@v(?:1|\d+\.\d+\.\d+)$')
# A step running one of these measures budgets.
MEASURES = re.compile(r'\bjust (?:check|budgets)\b|\bonebudgetspec check\b')
# The action's own fixture directories hold no production budgets; the rest are build and tool trees.
NOT_SEARCHED = {'fixture', 'fixtures', '__fixtures__', 'testdata', 'conformance',
                'node_modules', 'target', '.nx', '.git', 'dist', 'budget-reports'}


def searched_files(root, names):
    """Every file under `root` with one of `names`, relative, outside the trees no budget lives in."""
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in NOT_SEARCHED]
        found += [str((Path(directory) / name).relative_to(root)) for name in files if name in names]
    return sorted(found)


def workflow_jobs(root):
    """Each workflow's top-level mapping and its jobs, each job's steps parsed."""
    workflows = {}
    for path in sorted((root / '.github/workflows').glob('*.yml')):
        workflow = mapping(path.read_text())
        jobs = {name: mapping(body) for name, body in mapping(workflow.get('jobs', '')).items()}
        for job in jobs.values():
            job['steps'] = ReleaseWorkflow.steps(job) if 'steps' in job else []
        workflows[str(path.relative_to(root))] = (workflow, jobs)
    return workflows


def collector_problems(where, job, uploads):
    """What is wrong with one collecting job: its permissions, its action and what it reads."""
    problems = []
    if mapping(job.get('permissions', '')) != COLLECTOR_PERMISSIONS:
        problems.append(f'{where} must hold exactly the permissions {COLLECTOR_PERMISSIONS}')
    actions = [step for step in job['steps'] if step.get('uses', '').startswith('nickderobertis/onebudgetspec-github-action@')]
    if len(actions) != 1 or not RELEASED_ACTION.match(actions[0]['uses']):
        problems.append(f'{where} must use the released action once, at a release tag')
        return problems
    given = mapping(actions[0].get('with', ''))
    if given.get('collect-only') != 'true':
        problems.append(f'{where} must be collect-only: give the action collect-only: true')
    pattern = given.get('saved-results-artifacts', '')
    for name in uploads:
        if not pattern or not fnmatch.fnmatchcase(name, pattern):
            problems.append(f'{where} does not read upload {name}: widen saved-results-artifacts')
    if any(MEASURES.search(step.get('run', '')) for step in job['steps']):
        problems.append(f'{where} runs a budget command; it only collects')
    return problems


def budget_wiring(root, listed):
    """Every way this CI's budget results and their collection disagree with `listed`, as sentences
    naming the remedy; empty when every budget is saved, uploaded and collected as listed."""
    problems = []
    files = searched_files(root, {'budgets.yaml', 'budgets.yml'})
    for file in sorted(set(files) - set(listed)):
        problems.append(f'budgets file {file} is not in BUDGET_RESULTS: list each budget it holds')
    for file in sorted(set(listed) - set(files)):
        problems.append(f'BUDGET_RESULTS lists {file}, which is not a budgets file here')
    projects = {}
    for file in searched_files(root, {'project.json'}):
        project = json.loads((root / file).read_text())
        projects[project['name']] = project.get('targets', {})
    defaults = json.loads((root / 'nx.json').read_text()).get('targetDefaults', {})
    justfile = (root / 'justfile').read_text()
    measured_by_recipe = re.search(r'(?m)^budgets [^\n]*:\n(?:    .*\n)*?    .* -t ([\w -]+?)\n', justfile)
    recipe_targets = measured_by_recipe[1].split() if measured_by_recipe else []
    if not re.search(r'(?m)^check [^\n]*: \(budgets tier\)', justfile):
        problems.append('the justfile check recipe no longer runs (budgets tier): every listed command depends on it')
    workflows = workflow_jobs(root)
    _, ci_jobs = workflows['.github/workflows/ci.yml']
    targets, uploads = set(), {}
    for file in sorted(set(listed) & set(files)):
        held = re.findall(r'(?m)^\s*(?:-\s+)?id:\s*[\'"]?([^\'"\s#]+)', (root / file).read_text())
        for budget in sorted(set(held) - set(listed[file])):
            problems.append(f'budget {budget} in {file} is not in BUDGET_RESULTS: say how CI measures it, or why it does not')
        for budget in sorted(set(listed[file]) - set(held)):
            problems.append(f'BUDGET_RESULTS lists budget {budget}, which {file} does not hold')
        for budget, entry in sorted(listed[file].items()):
            if 'unmeasured' in entry:
                if not entry['unmeasured'].strip():
                    problems.append(f'{budget} is unmeasured without a reason')
                continue
            report, target = entry['report'], entry['target']
            targets.add(target)
            project, name = target.split(':')
            options = projects.get(project, {}).get(name)
            if options is None:
                problems.append(f'{budget} names target {target}, which no project declares')
                continue
            command = options.get('options', {}).get('command', '')
            if 'onebudgetspec check' not in command or file not in command:
                problems.append(f'{target} no longer checks {file}')
            if not re.search(rf'--save-results[ =]{re.escape(report)}(?:\s|$)', command):
                problems.append(f'{target} no longer saves its report: give it --save-results {report}')
            if options.get('cache', defaults.get(name, {}).get('cache', False)):
                if not any(report == output.removeprefix('{workspaceRoot}/').rstrip('/') or report.startswith(output.removeprefix('{workspaceRoot}/').rstrip('/') + '/')
                           for output in options.get('outputs', [])):
                    problems.append(f'{target} is cached but its outputs do not name {report}, so a cached run restores no report')
            if name not in recipe_targets:
                problems.append(f'the justfile budgets recipe does not run target {name}')
            for job_name, step_command in entry['jobs'].items():
                job = ci_jobs.get(job_name)
                runs = [step.get('run', '') for step in job['steps']] if job else []
                if step_command not in runs:
                    problems.append(f'ci.yml job {job_name} no longer runs `{step_command}`, which measures {budget}')
                    continue
                artifact = f'budget-check-results-{job_name}'
                uploads[artifact] = job_name
                after = job['steps'][runs.index(step_command) + 1:]
                found = [step for step in after if step.get('uses', '').startswith('actions/upload-artifact@')
                         and mapping(step.get('with', '')).get('name') == artifact]
                if not found:
                    problems.append(f'ci.yml job {job_name} does not upload {artifact} after `{step_command}`: add the upload')
                    continue
                path = mapping(found[0]['with']).get('path', '').rstrip('/')
                if report != path and not report.startswith(path + '/'):
                    problems.append(f'ci.yml job {job_name} uploads {path}, which does not hold {report}')
                if not re.search(r'(?<!!)\balways\(\)', found[0].get('if', '')):
                    problems.append(f'ci.yml job {job_name} skips its {artifact} upload after a failure: give it if: always()')
    listed_jobs = {job for entries in listed.values() for entry in entries.values() for job in entry.get('jobs', {})}
    for workflow_file, (_, jobs) in workflows.items():
        for job_name, job in jobs.items():
            measures = any(MEASURES.search(step.get('run', '')) for step in job['steps'])
            if measures and (workflow_file != '.github/workflows/ci.yml' or job_name not in listed_jobs):
                problems.append(f'{workflow_file} job {job_name} measures budgets but BUDGET_RESULTS names no upload from it')
            needs = re.findall(r'[\w-]+', job.get('needs', ''))
            if COLLECTOR in needs:
                problems.append(f'{workflow_file} job {job_name} waits for {COLLECTOR}, which no check may wait for')
    for project, project_targets in projects.items():
        for name, options in project_targets.items():
            if 'onebudgetspec check' in options.get('options', {}).get('command', '') and f'{project}:{name}' not in targets:
                problems.append(f'Nx target {project}:{name} checks budgets but BUDGET_RESULTS does not list it')
    required = re.search(r'"\$script" ([\w -]+?) "\$@"', justfile)
    if not required or COLLECTOR in required[1].split():
        problems.append(f'{COLLECTOR} must stay out of the required checks the justfile governance recipe names')
    collector = ci_jobs.get(COLLECTOR)
    if collector is None:
        problems.append(f'ci.yml has no {COLLECTOR} job')
    else:
        where = f'ci.yml job {COLLECTOR}'
        missing = sorted(listed_jobs - set(re.findall(r'[\w-]+', collector.get('needs', ''))))
        if missing:
            problems.append(f'{where} does not run after {", ".join(missing)}: add them to its needs')
        condition = collector.get('if', '')
        if not re.search(r'(?<!!)\balways\(\)', condition) or "github.event_name == 'pull_request'" not in condition:
            problems.append(f"{where} must run on every pull request whatever its needs did: if: always() && github.event_name == 'pull_request'")
        group = mapping(collector.get('concurrency', '')).get('group', '')
        if not group or expand(group, pull_request_push('a' * 40)) != expand(group, pull_request_push('b' * 40)):
            problems.append(f'{where} must keep one comment writer per pull request: group by its number')
        problems += collector_problems(where, collector, uploads)
    workflow, jobs = workflows.get(COLLECTOR_PUSH_WORKFLOW, ({}, {}))
    where = f'{COLLECTOR_PUSH_WORKFLOW} job {COLLECTOR}'
    triggers = mapping(workflow.get('on', ''))
    if set(triggers) != {'push'} or mapping(triggers['push']).get('branches') != '[main]':
        problems.append(f'{COLLECTOR_PUSH_WORKFLOW} must run on every push to main, and on nothing else')
    if set(jobs) != {COLLECTOR}:
        problems.append(f'{COLLECTOR_PUSH_WORKFLOW} must hold the {COLLECTOR} job alone')
    else:
        job = jobs[COLLECTOR]
        if job.get('needs'):
            problems.append(f'{where} needs no other job: a base push takes the merged pull request\'s figures')
        for level, block in (('workflow', workflow.get('concurrency', '')), ('job', job.get('concurrency', ''))):
            concurrency = mapping(block)
            group = concurrency.get('group', '')
            if not group or expand(group, push('a' * 40)) == expand(group, push('b' * 40)) or concurrency.get('cancel-in-progress') != 'false':
                problems.append(f'{COLLECTOR_PUSH_WORKFLOW} {level} concurrency must be the push\'s commit, never cancelled: group by github.sha')
        problems += collector_problems(where, job, uploads)
    return problems


class BudgetResults(unittest.TestCase):
    """Every budget this CI measures saves its report and is uploaded whatever its check said, and one
    collect-only job reads those uploads on pull requests and on every push to main."""

    def test_the_list_matches_the_repository(self):
        self.assertEqual(budget_wiring(ROOT, BUDGET_RESULTS), [])

    def copy(self):
        """The files the wiring is read from, copied into a fresh tree."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        copy = Path(temporary.name)
        shutil.copytree(ROOT / '.github', copy / '.github')
        for file in ['justfile', 'nx.json', *searched_files(ROOT, {'project.json'})]:
            (copy / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / file, copy / file)
        return copy

    def plant(self, copy, file, old, new):
        path = copy / file
        text = path.read_text()
        self.assertIn(old, text, f'the plant must change {file}')
        path.write_text(text.replace(old, new, 1))

    def test_each_planted_break_is_named(self):
        upload_gate = "        if: always() && matrix.os == 'ubuntu-latest'\n        with:\n          name: budget-check-results-gate"
        upload_all = ('      - uses: actions/upload-artifact@v4\n        if: always()\n        with:\n'
                      '          name: budget-check-results-check-all\n          path: budget-reports/\n          if-no-files-found: ignore\n')
        target = '.github/reporting/project.json'
        cases = {
            'budgets file tools/budgets.yaml is not in BUDGET_RESULTS':
                [('tools/budgets.yaml', None, 'schema_version: 1\nbudgets:\n  - id: planted\n')],
            'budget planted in .github/reporting/budgets.yaml is not in BUDGET_RESULTS':
                [('.github/reporting/budgets.yaml', 'budgets:\n', 'budgets:\n  - id: planted\n    measure: reported\n')],
            'report-job:budgets no longer saves its report':
                [(target, ' --save-results budget-reports/report-job.json', '')],
            'report-job:budgets is cached but its outputs do not name budget-reports/report-job.json':
                [(target, '"cache": false', '"cache": true')],
            'ci.yml job check-all does not upload budget-check-results-check-all':
                [('.github/workflows/ci.yml', upload_all, '')],
            'ci.yml job gate skips its budget-check-results-gate upload after a failure':
                [('.github/workflows/ci.yml', upload_gate, upload_gate.replace('always() && ', ''))],
            '.github/workflows/ci.yml job install measures budgets but BUDGET_RESULTS names no upload from it':
                [('.github/workflows/ci.yml', '      - run: just install-smoke\n', '      - run: just install-smoke\n      - run: just budgets\n')],
            'Nx target workspace:lint checks budgets but BUDGET_RESULTS does not list it':
                [('project.json', '"command": "actionlint && ', '"command": "onebudgetspec check && actionlint && ')],
            'ci.yml job budget-results does not run after check-all':
                [('.github/workflows/ci.yml', 'needs: [gate, check-all]', 'needs: [gate]')],
            'ci.yml job budget-results must run on every pull request whatever its needs did':
                [('.github/workflows/ci.yml', "if: always() && github.event_name == 'pull_request'", "if: github.event_name == 'pull_request'")],
            'ci.yml job budget-results must hold exactly the permissions':
                [('.github/workflows/ci.yml', '      pull-requests: write\n    # One comment', '      pull-requests: write\n      issues: write\n    # One comment')],
            'job check waits for budget-results':
                [('.github/workflows/ci.yml', 'needs: [gate, check-all, install, supply-chain, msrv]', 'needs: [gate, check-all, install, supply-chain, msrv, budget-results]')],
            'ci.yml job budget-results must be collect-only':
                [('.github/workflows/ci.yml', '          collect-only: true\n', '')],
            'ci.yml job budget-results does not read upload budget-check-results-gate':
                [('.github/workflows/ci.yml', 'saved-results-artifacts: budget-check-results-*', 'saved-results-artifacts: budget-check-results-check-all')],
            f'{COLLECTOR_PUSH_WORKFLOW} workflow concurrency must be the push\'s commit':
                [(COLLECTOR_PUSH_WORKFLOW, 'group: budget-results-${{ github.sha }}', 'group: budget-results-${{ github.ref }}')],
            f'{COLLECTOR_PUSH_WORKFLOW} job concurrency must be the push\'s commit':
                [(COLLECTOR_PUSH_WORKFLOW, '      cancel-in-progress: false\n    steps:', '      cancel-in-progress: true\n    steps:')],
            f'{COLLECTOR_PUSH_WORKFLOW} must run on every push to main':
                [(COLLECTOR_PUSH_WORKFLOW, 'on:\n  push:\n    branches: [main]\n', 'on:\n  workflow_dispatch:\n')],
            f'{COLLECTOR_PUSH_WORKFLOW} job budget-results must use the released action once, at a release tag':
                [(COLLECTOR_PUSH_WORKFLOW, 'onebudgetspec-github-action@v1', 'onebudgetspec-github-action@main')],
        }
        self.assertEqual(budget_wiring(self.copy(), BUDGET_RESULTS), [], 'the control: the copy is wired')
        for expected, plants in cases.items():
            with self.subTest(expected):
                copy = self.copy()
                for file, old, new in plants:
                    if old is None:
                        (copy / file).parent.mkdir(parents=True, exist_ok=True)
                        (copy / file).write_text(new)
                    else:
                        self.plant(copy, file, old, new)
                problems = budget_wiring(copy, BUDGET_RESULTS)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(expected, problems[0])

    def test_a_list_missing_a_file_or_a_budget_is_refused(self):
        file, = BUDGET_RESULTS
        self.assertIn(f'budgets file {file} is not in BUDGET_RESULTS: list each budget it holds', budget_wiring(ROOT, {}))
        budget = 'action-report-github-api-requests-per-run'
        without = {file: {key: value for key, value in BUDGET_RESULTS[file].items() if key != budget}}
        problems = budget_wiring(ROOT, without)
        self.assertIn(f'budget {budget} in {file} is not in BUDGET_RESULTS: say how CI measures it, or why it does not', problems)
        unmeasured = {file: {budget: {'unmeasured': 'planted: CI does not measure it'}}}
        self.assertIn('Nx target report-job:budgets checks budgets but BUDGET_RESULTS does not list it', budget_wiring(ROOT, unmeasured))


if __name__ == '__main__':
    unittest.main()
