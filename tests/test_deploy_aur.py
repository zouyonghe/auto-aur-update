import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/astrbot-desktop-bin.yml'
PUBLISH_WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/publish-astrbot-desktop-bin.yml'
BUILD_WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/build-astrbot-desktop-bin.yml'
ROOT = Path(__file__).resolve().parents[1]
PIXELTERM_WORKFLOW = ROOT / '.github/workflows/pixelterm-update.yml'
ASTRBOT_UPDATE_WORKFLOW = ROOT / '.github/workflows/astrbot-update.yml'
TASK_WORKFLOW = ROOT / '.github/workflows/task-sync.yml'

SCRIPT = Path(__file__).resolve().parents[1] / '.github/actions/deploy-aur/build.sh'
SSH_CONFIG = Path(__file__).resolve().parents[1] / '.github/actions/deploy-aur/ssh_config'


def workflow_job(text, name):
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [A-Za-z][\w-]*:\n|\Z)", text)
    if match is None:
        raise AssertionError(f'Missing workflow job: {name}')
    return match.group(1)


def workflow_job_condition(job, name):
    match = re.search(r'(?m)^    if: >-\n((?:^      .*\n)+)', job)
    if match is None:
        raise AssertionError(f'Missing condition for workflow job: {name}')
    return ' '.join(match.group(1).split())


def workflow_schedule_crons(text):
    on_match = re.search(r'(?ms)^on:\n(.*?)(?=^[A-Za-z][\w-]*:|\Z)', text)
    if on_match is None:
        raise AssertionError('Missing workflow triggers')
    schedule_match = re.search(
        r'(?m)^  schedule:\n((?:^    .*\n|^      .*\n)+)', on_match.group(1))
    if schedule_match is None:
        raise AssertionError('Missing scheduled triggers')
    return re.findall(r'(?m)^    - cron: "([^"]+)"$', schedule_match.group(1))


def workflow_concurrency(text):
    match = re.search(r'(?m)^concurrency:\n((?:^  .*\n)+)', text)
    if match is None:
        raise AssertionError('Missing workflow concurrency block')
    return ' '.join(match.group(1).split())


class CloneTests(unittest.TestCase):
    def run_clone(self, *, empty=True, fail=False, force=False, expected=None, api_count='1',
                  published=None, metadata='metadata\n', extra_file=False, assets='',
                  post_process='', updpkgsums='false', verifier_status=None,
                  metadata_status='0', compare_status=None, executable=False,
                  requested_test='false', advance_remote=False, remote_query_status='0'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            remote = root / 'remote.git'
            real_git = shutil.which('git')
            subprocess.run([real_git, 'init', '--bare', '--initial-branch=master', str(remote)],
                           check=True, capture_output=True)
            if not empty:
                seed = root / 'seed'
                subprocess.run([real_git, 'clone', str(remote), str(seed)], check=True, capture_output=True)
                if published is not None:
                    (seed / 'PKGBUILD').write_text(published)
                    (seed / '.SRCINFO').write_text(metadata)
                    if executable:
                        (seed / 'PKGBUILD').chmod(0o755)
                    if extra_file:
                        (seed / 'extra').write_text('unexpected')
                    subprocess.run([real_git, '-C', str(seed), 'add', '.'], check=True, capture_output=True)
                subprocess.run([real_git, '-C', str(seed), '-c', 'user.name=Test',
                                '-c', 'user.email=test@example.org', 'commit', '--allow-empty',
                                '-m', 'existing history'], check=True, capture_output=True)
                subprocess.run([real_git, '-C', str(seed), 'push', 'origin', 'master'],
                               check=True, capture_output=True)
            shim = root / 'git'
            shim.write_text('''#!/bin/bash
set -eu
if [[ " $* " == *" ls-remote "* ]]; then
  [[ "$REMOTE_QUERY_STATUS" == 0 ]] || exit "$REMOTE_QUERY_STATUS"
  if [[ "$ADVANCE_REMOTE" == true ]]; then
    "$REAL_GIT" -C "$TEST_SEED" -c user.name=Test -c user.email=test@example.org commit --allow-empty -m concurrent >/dev/null
    "$REAL_GIT" -C "$TEST_SEED" push origin master >/dev/null 2>&1
  fi
fi
if [[ " $* " == *" clone "* ]]; then
  [[ " $* " == *" ssh://aur@aur.archlinux.org/test-package.git "* ]] || exit 65
  if [[ $SIMULATE_FAILURE == true ]]; then
    echo 'SIMULATED_CLONE_TRANSPORT_FAILURE' >&2
    exit 128
  fi
  args=("$@")
  for i in "${!args[@]}"; do
    if [[ ${args[$i]} == ssh://* ]]; then args[$i]=$TEST_REMOTE; fi
  done
  exec "$REAL_GIT" "${args[@]}"
fi
echo 'POST_CLONE_GIT_COMMAND' >&2
exec "$REAL_GIT" "$@"
''')
            shim.chmod(0o755)
            curl_shim = root / 'curl'
            curl_shim.write_text('#!/bin/sh\n[ "$SIMULATE_API_FAILURE" != true ] || exit 22\nprintf "%s\\n" "$AUR_COUNT_JSON"\n')
            curl_shim.chmod(0o755)
            jq_shim = root / 'jq'
            jq_shim.write_text('''#!/bin/bash
set -eu
if [[ "$*" == *'.type'* ]]; then
  [[ "$AUR_COUNT" != rpc-error ]] || { echo error; exit 0; }
  echo multiinfo
else
  [[ "$AUR_COUNT" != not-json ]] || exit 4
  echo "${AUR_COUNT}"
fi
''')
            jq_shim.chmod(0o755)
            incoming = root / 'incoming'
            incoming.write_text('pkgver=1.8.6\npkgrel=2\n')
            makepkg = root / 'makepkg'
            makepkg.write_text('#!/bin/sh\n[ "$*" = --printsrcinfo ] || exit 99\n[ "$(cat PKGBUILD)" = "$(cat "$INCOMING")" ] || exit 99\nprintf "metadata\\n"\nexit "$METADATA_STATUS"\n')
            makepkg.chmod(0o755)
            if compare_status is not None:
                comparator = root / 'cmp'
                comparator.write_text(f'#!/bin/sh\nexit {compare_status}\n')
                comparator.chmod(0o755)
            verifier = root / 'verify.py'
            verifier.write_text('import sys\nraise SystemExit(' + str(verifier_status or 0) + ')\n')
            block = SCRIPT.read_text().split("echo '::group::Cloning AUR package into /tmp/local-repo'", 1)[1]
            block = block.split("echo '::group::Copying files into /tmp/local-repo'", 1)[0]
            target = root / 'checkout'
            revision_file = root / 'revision'
            revision_file.write_text(expected or '')
            block = block.replace('/tmp/local-repo', str(target))
            env = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
                   'REAL_GIT': real_git, 'TEST_REMOTE': str(remote),
                   'SIMULATE_FAILURE': str(fail).lower(), 'AUR_COUNT': api_count,
                   'INCOMING': str(incoming),
                   'METADATA_STATUS': metadata_status,
                   'ADVANCE_REMOTE': str(advance_remote).lower(), 'TEST_SEED': str(root / 'seed'),
                   'REMOTE_QUERY_STATUS': remote_query_status,
                   'SIMULATE_API_FAILURE': str(api_count == 'api-failure').lower(),
                   'AUR_COUNT_JSON': ('{"type":"error","resultcount":0}' if api_count == 'rpc-error'
                                     else '{"type":"multiinfo","resultcount": ' + api_count + '}')}
            setup = '\n'.join(['set -euo pipefail', 'pkgname=test-package',
                               'pkgbuild=$INCOMING',
                               f'assets={shlex.quote(assets)}',
                               f'post_process={shlex.quote(post_process)}',
                               f'updpkgsums={updpkgsums}',
                               f'test={requested_test}',
                               f'release_verifier={verifier if verifier_status is not None else ""}',
                               f"expected_revision_file='{revision_file if expected else ''}'",
                               f'force_push={str(force).lower()}', block])
            result = subprocess.run(['bash', '-c', setup], env=env, text=True, capture_output=True)
            exists = target.exists()
            branch = subprocess.run([real_git, '-C', str(target), 'symbolic-ref', '--short', 'HEAD'],
                                    text=True, capture_output=True).stdout.strip() if exists else None
            return result, exists, branch

    def test_successful_publish_retry_accepts_only_exact_remote_package(self):
        result, _, _ = self.run_clone(empty=False, expected='old-commit',
                                      published='pkgver=1.8.6\npkgrel=2\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('already published', result.stdout)

    def test_retry_rejects_changed_package_metadata_or_extra_files(self):
        for values in ({'published': 'pkgver=1.8.6\npkgrel=3\n'},
                       {'metadata': 'different\n'}, {'extra_file': True},
                       {'assets': 'LICENSE'}, {'post_process': 'true'},
                       {'updpkgsums': 'true'}, {'verifier_status': 1},
                       {'metadata_status': '1'}, {'compare_status': 2},
                       {'executable': True}):
            with self.subTest(values=values):
                settings = {'published': 'pkgver=1.8.6\npkgrel=2\n', **values}
                result, _, _ = self.run_clone(empty=False, expected='old-commit', **settings)
                self.assertNotEqual(result.returncode, 0)

    def test_retry_does_not_skip_requested_build_test(self):
        result, _, _ = self.run_clone(empty=False, expected='old-commit',
                                      published='pkgver=1.8.6\npkgrel=2\n', requested_test='true')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('already published', result.stdout)

    def test_retry_revalidates_remote_after_content_comparison(self):
        for values in ({'advance_remote': True}, {'remote_query_status': '1'}):
            with self.subTest(values=values):
                result, _, _ = self.run_clone(empty=False, expected='old-commit',
                                              published='pkgver=1.8.6\npkgrel=2\n', **values)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('already published', result.stdout)

    def test_pull_request_workflow_contains_no_publish_secrets(self):
        self.assertNotIn('secrets.AUR_', WORKFLOW.read_text())
        self.assertNotIn('uses: ./.github/actions/deploy-aur', WORKFLOW.read_text())

    def test_publish_workflow_is_main_only(self):
        text = PUBLISH_WORKFLOW.read_text()
        jobs = {}
        current = None
        for line in text.split('jobs:\n', 1)[1].splitlines():
            if line.startswith('  ') and not line.startswith('    ') and line.endswith(':'):
                current = line.strip()[:-1]
                jobs[current] = []
            elif current is not None:
                jobs[current].append(line)
        publishers = {
            name: '\n'.join(lines) for name, lines in jobs.items()
            if 'secrets.AUR_' in '\n'.join(lines) or 'uses: ./.github/actions/deploy-aur' in '\n'.join(lines)
        }
        self.assertTrue(publishers)
        for name, body in publishers.items():
            with self.subTest(job=name):
                self.assertIn("github.ref == 'refs/heads/main'", body)

    def test_pr_validation_covers_publish_and_split_workflows(self):
        paths = re.search(r'(?m)^  pull_request:\n    paths:\n((?:      - .*\n)+)',
                          WORKFLOW.read_text())
        self.assertIsNotNone(paths)
        text = paths.group(1)
        self.assertIn("      - 'pixelterm-c/**'", text)
        self.assertIn("      - 'scripts/pixelterm-c.sh'", text)
        self.assertIn("      - 'build-aur-action/**'", text)
        self.assertIn("      - '.github/workflows/pixelterm-update.yml'", text)
        self.assertIn("      - '.github/workflows/astrbot-update.yml'", text)
        self.assertIn("      - '.github/workflows/task-sync.yml'", text)
        self.assertIn("      - '.github/workflows/publish-astrbot-desktop-bin.yml'", text)
        self.assertIn("      - '.github/workflows/build-astrbot-desktop-bin.yml'", text)
        self.assertNotIn("      - '.github/workflows/main.yml'", text)

    def test_split_workflows_keep_triggers_and_publication_independent(self):
        self.assertFalse((ROOT / '.github/workflows/main.yml').exists())
        pixelterm = PIXELTERM_WORKFLOW.read_text()
        astrbot_update = ASTRBOT_UPDATE_WORKFLOW.read_text()
        task = TASK_WORKFLOW.read_text()
        publish = PUBLISH_WORKFLOW.read_text()
        sync_condition = (
            "github.ref == 'refs/heads/main' && "
            "(github.event_name == 'workflow_dispatch' || "
            "(github.event_name == 'watch' && github.event.repository.owner.id == github.event.sender.id) || "
            "(github.event_name == 'schedule' && github.event.schedule == '30 2 * * *'))"
        )
        astrbot_condition = (
            "github.ref == 'refs/heads/main' && "
            "(github.event_name == 'workflow_dispatch' || "
            "github.event_name == 'schedule')"
        )
        self.assertEqual(workflow_schedule_crons(astrbot_update), ['45 3 * * *'])
        self.assertEqual(workflow_schedule_crons(task), ['30 2 * * *'])
        self.assertEqual(workflow_job_condition(workflow_job(astrbot_update, 'update'), 'update'), astrbot_condition)
        self.assertEqual(workflow_job_condition(workflow_job(task, 'sync'), 'sync'), sync_condition)
        self.assertEqual(workflow_concurrency(pixelterm),
                         'group: auto-aur-update-pixelterm-${{ github.ref }} cancel-in-progress: false')
        self.assertEqual(workflow_concurrency(astrbot_update),
                         'group: auto-aur-update-astrbot-${{ github.ref }} cancel-in-progress: false')
        self.assertEqual(workflow_concurrency(task),
                         'group: auto-aur-update-sync-${{ github.ref }} cancel-in-progress: false')
        self.assertIn('workflow_dispatch:', pixelterm)
        self.assertIn('actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09', pixelterm)
        self.assertNotIn('aur-update-queue', pixelterm)
        self.assertNotIn('PixelTerm-Rebuild-Requests', pixelterm)
        self.assertNotIn('needs:', workflow_job(pixelterm, 'update'))
        self.assertNotIn('rebuild_current', pixelterm)
        self.assertIn('uses: ./.github/workflows/publish-astrbot-desktop-bin.yml', astrbot_update)
        self.assertIn('secrets: inherit', astrbot_update)
        self.assertIn('workflow_dispatch:', astrbot_update)
        self.assertNotIn('needs:', task)
        self.assertIn('git add time.log', task)
        self.assertNotIn('git add .', task)
        self.assertIn('workflow_call:', publish)
        self.assertIn('source_sha: ${{ inputs.source_sha }}', publish)
        self.assertNotIn('workflow_run:', publish)
        self.assertIn('timeout-minutes: 20', publish)

    def test_pixelterm_automatic_updates_wait_for_trusted_sync(self):
        pixelterm = PIXELTERM_WORKFLOW.read_text()
        sync_name = TASK_WORKFLOW.read_text().splitlines()[0].removeprefix('name: ')
        self.assertIn(
            'on:\n  workflow_run:\n'
            f'    workflows: [{sync_name}]\n'
            '    types: [completed]\n'
            '    branches: [main]\n'
            '  workflow_dispatch:\n',
            pixelterm,
        )
        update = workflow_job(pixelterm, 'update')
        self.assertEqual(
            workflow_job_condition(update, 'update'),
            "github.ref == 'refs/heads/main' && "
            "(github.event_name == 'workflow_dispatch' || "
            "(github.event_name == 'workflow_run' && "
            "github.event.workflow_run.head_repository.id == github.event.repository.id && "
            "github.event.workflow_run.conclusion == 'success' && "
            "(github.event.workflow_run.event == 'schedule' || "
            "(github.event.workflow_run.event == 'watch' && "
            "github.event.workflow_run.actor.id == github.event.repository.owner.id))))",
        )
        steps = yaml.safe_load(pixelterm)['jobs']['update']['steps']
        step_ids = [step.get('id') for step in steps]
        prepared_index = step_ids.index('prepared')
        self.assertLess(prepared_index, step_ids.index('snapshot'),
                        'Write source-sha before uploading the snapshot')
        prepared = steps[prepared_index]
        self.assertEqual(prepared['env']['SOURCE_SHA'], '${{ github.sha }}')
        self.assertIn('printf \'%s\\n\' "$SOURCE_SHA" > pixelterm-c/source-sha', prepared['run'])
        self.assertNotIn('workflow_run.head_sha', pixelterm)

    def test_non_main_dispatch_cannot_replace_pending_main_updates(self):
        main_groups = []
        for workflow in (PIXELTERM_WORKFLOW, ASTRBOT_UPDATE_WORKFLOW, TASK_WORKFLOW):
            with self.subTest(workflow=workflow.name):
                concurrency = workflow_concurrency(workflow.read_text())
                group = concurrency.removeprefix('group: ').removesuffix(' cancel-in-progress: false')
                self.assertIn('${{ github.ref }}', group)
                main_group = group.replace('${{ github.ref }}', 'refs/heads/main')
                feature_group = group.replace('${{ github.ref }}', 'refs/heads/feature')
                self.assertNotEqual(main_group, feature_group)
                # The group uses only the ref, so scheduled/manual runs on main
                # share one queue regardless of their event or run ID.
                self.assertNotIn('${{', main_group)
                main_groups.append(main_group)
        self.assertEqual(len(set(main_groups)), 3)

    def test_pr_and_publish_workflows_call_shared_build_pipeline(self):
        self.assertTrue(BUILD_WORKFLOW.is_file())
        self.assertIn('uses: ./.github/workflows/build-astrbot-desktop-bin.yml', WORKFLOW.read_text())
        publish = PUBLISH_WORKFLOW.read_text()
        self.assertIn('uses: ./.github/workflows/build-astrbot-desktop-bin.yml', publish)
        self.assertNotIn('container: archlinux:base-devel', publish)
        self.assertNotIn('run: pacman', publish)

    def test_publish_checks_out_the_prepared_source_revision(self):
        publish = PUBLISH_WORKFLOW.read_text()
        self.assertIn('ref: ${{ needs.prepare.outputs.source_sha }}', publish)
        self.assertIn('artifact_sha=$(cat astrbot-desktop-bin/source-sha)', publish)
        self.assertIn('checkout_sha=$(git rev-parse HEAD)', publish)
        self.assertIn('"$artifact_sha" != "$PREPARED_SHA" || "$checkout_sha" != "$PREPARED_SHA"', publish)
        build = BUILD_WORKFLOW.read_text()
        self.assertIn('value: ${{ jobs.prepare.outputs.source_sha }}', build)
        self.assertIn('source_sha: ${{ inputs.source_sha }}', build)

    def test_aur_network_calls_have_bounded_timeouts(self):
        script = SCRIPT.read_text()
        self.assertIn('timeout --signal=TERM 15s ssh-keyscan -T 10', script)
        self.assertIn('curl --fail --silent --show-error --connect-timeout 10 --max-time 30 --get', script)
        ssh_config = SSH_CONFIG.read_text()
        self.assertIn('ConnectTimeout 10', ssh_config)
        self.assertIn('ServerAliveInterval 15', ssh_config)
        self.assertIn('ServerAliveCountMax 2', ssh_config)

    def test_network_failure_aborts_without_initializing_repository(self):
        result, exists, _ = self.run_clone(fail=True, api_count='1')
        self.assertEqual(result.returncode, 128)
        self.assertIn('SIMULATED_CLONE_TRANSPORT_FAILURE', result.stderr)
        self.assertNotIn('POST_CLONE_GIT_COMMAND', result.stderr)
        self.assertFalse(exists, result.stdout + result.stderr)

    def test_authenticated_empty_repository_supports_first_publication(self):
        result, exists, branch = self.run_clone()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(exists)
        self.assertEqual(branch, 'master')

    def test_first_publication_rejects_force_push(self):
        result, _, _ = self.run_clone(force=True, api_count='0')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('force', result.stderr.lower())

    def test_existing_history_remains_supported(self):
        result, exists, branch = self.run_clone(empty=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(exists)
        self.assertEqual(branch, 'master')

    def test_changed_aur_snapshot_aborts(self):
        result, _, _ = self.run_clone(empty=False, expected='0' * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('AUR changed after preparation', result.stderr)

    def test_confirmed_absence_matches_empty_namespace(self):
        result, _, _ = self.run_clone(expected='absent', api_count='0')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unconfirmed_clone_failure_is_not_treated_as_absence(self):
        result, exists, _ = self.run_clone(fail=True, api_count='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(exists)

    def test_api_failure_is_fail_closed(self):
        result, exists, _ = self.run_clone(api_count='api-failure')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(exists)

    def test_rpc_error_with_zero_count_is_not_absence(self):
        result, exists, _ = self.run_clone(api_count='rpc-error')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(exists)


def section(start, end):
    return SCRIPT.read_text().split(start, 1)[1].split(end, 1)[0]


class DeploymentTests(unittest.TestCase):
    def test_unborn_head_commits_staged_files(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(['git', 'init', '--initial-branch=master', directory], check=True, capture_output=True)
            Path(directory, 'PKGBUILD').write_text('pkgname=test-package\n')
            block = section("echo '::group::Committing files to the repository'",
                            "echo '::group::Publishing the repository'")
            result = subprocess.run(['bash', '-c', '\n'.join([
                'set -euo pipefail', "assets=''", 'allow_empty_commits=false',
                'commit_message=initial', 'git add PKGBUILD',
                # Supply SRCINFO because the actual staging block includes it.
                'touch .SRCINFO', block])], cwd=directory, text=True, capture_output=True,
                env={**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_COMMITTER_NAME': 'Test',
                     'GIT_AUTHOR_EMAIL': 'test@example.org', 'GIT_COMMITTER_EMAIL': 'test@example.org'})
            self.assertEqual(result.returncode, 0, result.stderr)
            committed = subprocess.check_output(['git', '-C', directory, 'show', 'HEAD:PKGBUILD'], text=True)
            self.assertEqual(committed, 'pkgname=test-package\n')

    def copy_package(self, existing, incoming, *, accepted=False, cmp_status=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clone = root / 'clone'
            clone.mkdir()
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            vercmp = bin_dir / 'vercmp'
            vercmp.write_text('''#!/bin/bash
if [[ "$1" == "$2" ]]; then echo 0; exit 0; fi
first=$(printf '%s\\n%s\\n' "$1" "$2" | sort -V | head -n1)
if [[ "$first" == "$1" ]]; then echo -1; else echo 1; fi
''')
            vercmp.chmod(0o755)
            if cmp_status is not None:
                comparator = bin_dir / 'cmp'
                comparator.write_text(f'#!/bin/sh\nexit {cmp_status}\n')
                comparator.chmod(0o755)
            (clone / 'PKGBUILD').write_text(existing)
            source = root / 'incoming'
            source.write_text(incoming)
            block = section("echo '::group::Copying files into /tmp/local-repo'",
                            'if [[ -n "$assets" ]]')
            block = block.replace('/tmp/local-repo', str(clone)).replace('/tmp/generated-PKGBUILD', str(root / 'generated'))
            result = subprocess.run(['bash', '-c', 'set -euo pipefail\npkgbuild=$1\n' + block,
                                     'bash', str(source)], text=True, capture_output=True,
                                    env={**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'})
            self.assertEqual((clone / 'PKGBUILD').read_text(), incoming if accepted else existing,
                             result.stdout + result.stderr)
            return result

    def test_identical_same_revision_package_is_accepted(self):
        package = 'pkgver=1.8.6\npkgrel=1\n'
        result = self.copy_package(package, package, accepted=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_comparison_tool_failure_is_not_reported_as_package_change(self):
        package = 'pkgver=1.8.6\npkgrel=1\n'
        for status in (2, 127):
            with self.subTest(status=status):
                result = self.copy_package(package, package, cmp_status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Failed to compare PKGBUILD', result.stderr)
                self.assertNotIn('strictly higher pkgrel', result.stderr)

    def test_malicious_pkgrel_is_rejected_before_sed_or_vercmp(self):
        incoming = 'pkgver=4.29.1\npkgrel=1\n'
        for payload in ('99/e touch /tmp/not-allowed', '9; touch /tmp/not-allowed', '$(id)', '9\npkgrel=10'):
            with self.subTest(payload=payload):
                result = self.copy_package(f'pkgver=4.29.1\npkgrel={payload}\n', incoming)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Invalid pkgrel', result.stderr)

    def test_same_version_changed_content_requires_higher_revision(self):
        for revision in ('1', '2'):
            with self.subTest(revision=revision):
                result = self.copy_package('pkgver=4.29.1\npkgrel=2\n# new AUR content\n',
                                           f'pkgver=4.29.1\npkgrel={revision}\n# stale incoming content\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('strictly higher pkgrel', result.stderr)

    def test_higher_revision_can_publish_changed_packaging(self):
        result = self.copy_package('pkgver=4.29.1\npkgrel=2\n',
                                   'pkgver=4.29.1\npkgrel=3\n# reviewed change\n', accepted=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_higher_epoch_allows_lower_pkgver_or_pkgrel(self):
        for version in ('4.29.1', '4.28.0'):
            with self.subTest(version=version):
                result = self.copy_package('epoch=1\npkgver=4.29.1\npkgrel=7\n',
                                           f'epoch=2\npkgver={version}\npkgrel=1\n', accepted=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unpinned_ssh_host_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.ssh').mkdir()
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(root / 'rogue')], check=True)
            scan = root / 'ssh-keyscan'
            scan.write_text('#!/bin/sh\nprintf "aur.archlinux.org "\ncat "$HOME/rogue.pub"\n')
            scan.chmod(0o755)
            block = section("echo '::group::Adding aur.archlinux.org to known hosts'",
                            "echo '::group::Importing private key'")
            result = subprocess.run(['bash', '-c', 'set -euo pipefail\nssh_keyscan_types=ed25519\n' + block],
                                    text=True, capture_output=True,
                                    env={**os.environ, 'HOME': str(root), 'PATH': str(root) + os.pathsep + os.environ['PATH']})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Unrecognized AUR SSH host fingerprint', result.stderr)
            self.assertEqual((root / '.ssh/known_hosts').read_text(), '')

    def test_scanned_known_hosts_line_is_fingerprinted_and_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.ssh').mkdir()
            public_key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyMaterialForRegressionTest'
            host_key = f'aur.archlinux.org {public_key}'
            scan = root / 'ssh-keyscan'
            scan.write_text(
                f'#!/bin/sh\nprintf "%s\\n" "# aur.archlinux.org:22 SSH-2.0-OpenSSH_10.6" "{host_key}"\n'
            )
            scan.chmod(0o755)
            keygen_args = root / 'ssh-keygen-args'
            keygen_input = root / 'ssh-keygen-input'
            keygen_called = root / 'ssh-keygen-called'
            keygen = root / 'ssh-keygen'
            keygen.write_text(f'''#!/bin/sh
set -eu
printf '%s\\n' "$*" > "$SSH_KEYGEN_ARGS"
touch "$SSH_KEYGEN_CALLED"
input=$(cat)
printf '%s\\n' "$input" > "$SSH_KEYGEN_INPUT"
[ "$*" = '-lf - -E sha256' ] || {{ echo 'unexpected ssh-keygen arguments' >&2; exit 1; }}
[ "$input" = "{public_key}" ] || {{ echo 'host field was not removed' >&2; exit 1; }}
echo '256 SHA256:RFzBCUItH9LZS0cKB5UE6ceAYhBD5C8GeOBip8Z11+4 aur'
''')
            keygen.chmod(0o755)
            block = section("echo '::group::Adding aur.archlinux.org to known hosts'",
                            "echo '::group::Importing private key'")
            result = subprocess.run(['bash', '-c', 'set -euo pipefail\nssh_keyscan_types=ed25519\n' + block],
                                    text=True, capture_output=True,
                                    env={**os.environ, 'HOME': str(root),
                                         'SSH_KEYGEN_ARGS': str(keygen_args),
                                         'SSH_KEYGEN_INPUT': str(keygen_input),
                                         'SSH_KEYGEN_CALLED': str(keygen_called),
                                         'PATH': str(root) + os.pathsep + os.environ['PATH']})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(keygen_called.is_file())
            self.assertEqual(keygen_args.read_text(), '-lf - -E sha256\n')
            self.assertEqual(keygen_input.read_text(), public_key + '\n')
            self.assertEqual((root / '.ssh/known_hosts').read_text(), host_key + '\n')

    def test_keyscan_with_only_banner_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.ssh').mkdir()
            scan = root / 'ssh-keyscan'
            scan.write_text('#!/bin/sh\nprintf "%s\\n" "# aur.archlinux.org:22 SSH-2.0-OpenSSH_10.6"\n')
            scan.chmod(0o755)
            block = section("echo '::group::Adding aur.archlinux.org to known hosts'",
                            "echo '::group::Importing private key'")
            result = subprocess.run(['bash', '-c', 'set -euo pipefail\nssh_keyscan_types=ed25519\n' + block],
                                    text=True, capture_output=True,
                                    env={**os.environ, 'HOME': str(root),
                                         'PATH': str(root) + os.pathsep + os.environ['PATH']})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('AUR SSH host scan returned no recognized host keys.', result.stderr)
            self.assertEqual((root / '.ssh/known_hosts').read_text(), '')


class FinalPackageTests(unittest.TestCase):
    def test_release_verification_runs_on_committed_bytes_and_blocks_push(self):
        for stale in (False, True):
            with self.subTest(stale=stale), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_COMMITTER_NAME': 'Test',
                       'GIT_AUTHOR_EMAIL': 'test@example.org', 'GIT_COMMITTER_EMAIL': 'test@example.org'}
                subprocess.run(['git', 'init', directory], check=True, capture_output=True)
                (root / 'PKGBUILD').write_text('committed package')
                subprocess.run(['git', '-C', directory, 'add', '.'], check=True)
                subprocess.run(['git', '-C', directory, 'commit', '-qm', 'initial'], env=env, check=True)
                (root / 'PKGBUILD').write_text('uncommitted package')
                verifier = root / 'verifier.py'
                verifier.write_text('import sys\nfrom pathlib import Path\n'
                                    'assert sys.argv[1:3] == ["--verify", "--package"]\n'
                                    'assert Path(sys.argv[3]).read_text() == "committed package"\n'
                                    f'sys.exit({23 if stale else 0})\n')
                real_git = shutil.which('git')
                shim = root / 'git'
                shim.write_text('#!/bin/bash\n'
                                'if [[ $1 == push ]]; then echo PUSH_REACHED; exit 0; fi\n'
                                f'exec {real_git} "$@"\n')
                shim.chmod(0o755)
                block = SCRIPT.read_text().split("echo '::group::Publishing the repository'", 1)[1]
                block = block.replace('/tmp/committed-PKGBUILD', str(root / 'committed'))
                result = subprocess.run(['bash', '-c', 'set -euo pipefail\npkgname=test-package\nforce_push=false\nrelease_verifier=$1\n' + block,
                                         'bash', str(verifier)], cwd=directory, text=True, capture_output=True,
                                        env={**env, 'PATH': str(root) + os.pathsep + env['PATH']})
                self.assertEqual(result.returncode, 23 if stale else 0, result.stderr)
                self.assertEqual('PUSH_REACHED' in result.stdout, not stale)

    def run_final_package(self, *, change='', bump=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_COMMITTER_NAME': 'Test',
                   'GIT_AUTHOR_EMAIL': 'test@example.org', 'GIT_COMMITTER_EMAIL': 'test@example.org'}
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            vercmp = bin_dir / 'vercmp'
            vercmp.write_text('''#!/bin/bash
if [[ "$1" == "$2" ]]; then echo 0; exit 0; fi
first=$(printf '%s\\n%s\\n' "$1" "$2" | sort -V | head -n1)
if [[ "$first" == "$1" ]]; then echo -1; else echo 1; fi
''')
            vercmp.chmod(0o755)
            env['PATH'] = f'{bin_dir}{os.pathsep}{env["PATH"]}'
            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], env=env, text=True)
            git('init', '--initial-branch=master')
            (root / 'PKGBUILD').write_text('pkgver=4.29.1\npkgrel=1\n')
            metadata = 'pkgbase = test-package\n\tpkgver = 4.29.1\n\tpkgrel = 1\n'
            generator = bin_dir / 'makepkg'
            generator.write_text('#!/bin/sh\nprintf "%s" "$GENERATED_METADATA"\n')
            generator.chmod(0o755)
            env['GENERATED_METADATA'] = metadata + '\tpkgdesc = regenerated\n'
            (root / '.SRCINFO').write_text(metadata)
            asset = root / 'package-helper.data'
            asset.write_text('original asset')
            git('add', '.')
            git('add', 'package-helper.data')
            git('commit', '-qm', 'initial')
            original = git('rev-parse', 'HEAD').strip()
            if change == 'asset':
                asset.write_text('changed asset')
            elif change == 'deleted_asset':
                asset.unlink()
            elif change == 'post_process':
                block = section("if [ -n \"$post_process\" ]; then",
                                "echo '::group::Generating .SRCINFO'")
                block = 'if [ -n \"$post_process\" ]; then' + block
                block = block.replace('/tmp/local-repo/', directory + '/')
                subprocess.run(['bash', '-c', block], cwd=directory, check=True,
                                env={**env, 'post_process': 'echo changed >> PKGBUILD'}, capture_output=True)
            elif change == 'metadata':
                (root / '.SRCINFO').write_text(metadata + '\tpkgdesc = regenerated\n')
            elif change == 'invalid_metadata':
                (root / '.SRCINFO').write_text(metadata + '\tpkgdesc = injected\n')
            if bump:
                (root / '.SRCINFO').write_text(metadata.replace('pkgrel = 1', 'pkgrel = 2'))
                (root / 'PKGBUILD').write_text('pkgver=4.29.1\npkgrel=2\n')
            block = section("echo '::group::Committing files to the repository'",
                            "echo '::group::Publishing the repository'")
            result = subprocess.run(['bash', '-c', 'set -euo pipefail\nassets=package-helper.data\nallow_empty_commits=false\ncommit_message=update\n' + block],
                                    cwd=directory, env=env, text=True, capture_output=True)
            self.committed_asset = git('show', 'HEAD:package-helper.data')
            return result, original == git('rev-parse', 'HEAD').strip()

    def test_final_changes_require_version_bump(self):
        for change in ('asset', 'deleted_asset', 'post_process', 'invalid_metadata'):
            with self.subTest(change=change):
                result, unchanged = self.run_final_package(change=change)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(unchanged)
                self.assertIn('strictly higher', result.stderr)

    def test_regenerated_metadata_only_repair_does_not_require_version_bump(self):
        result, unchanged = self.run_final_package(change='metadata')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(unchanged)

    def test_final_asset_change_with_bump_is_committed(self):
        result, unchanged = self.run_final_package(change='asset', bump=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(unchanged)
        self.assertEqual(self.committed_asset, 'changed asset')

    def test_identical_package_does_not_need_bump(self):
        result, unchanged = self.run_final_package()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(unchanged)


if __name__ == '__main__':
    unittest.main()
