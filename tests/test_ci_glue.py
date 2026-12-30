"""The glue between this repository and zelium's CI package (ci/zelium_ci of the pinned zelium):
the composite actions that build-parts.yml (chain.py's output) and build.yml call, the scripts
they run on the macOS runners' bash 3.2, the clean siso configuration, the app's icon, the disk
image's name and the release gate, and the submodules' pins.

ZELIUM_BASH32 names a bash 3.2 (macOS' /bin/bash) that parses every script and run: block too;
lint.yml sets it on its macOS job. Tests that need zelium's CI package (ZELIUM_CI, or the zelium
submodule's ci/) skip without it.
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / '.github/actions'
WORKFLOWS = ROOT / '.github/workflows'
SCRIPTS = sorted([*(ROOT / 'scripts').glob('*.sh'), *(ROOT / '.github/scripts').glob('*.sh')])

# The local actions that chain.py's macOS chain calls, with what it passes (and reads), as its
# docstring lists them.
CHAIN_INPUTS = {
    'zelium-ci': set(),
    'build': {'part', 'final', 'zelium-ref', 'pgo', 'tree-sha256', 'thinlto-check',
              'in-part-check', 'manifest-artifact', 'cache', 'cache-slot', 'cache-min-epoch',
              'cache-warm-key', 'thinlto-base-in', 'cache-endpoint', 'cache-ca-cert',
              'cache-client-cert', 'cache-client-key'},
    'thinlto-check': {'tree-sha256'},
    'package': {'tree-sha256'},
    'smoke': {'arch', 'dir'},
}
CHAIN_OUTPUTS = {
    'build': {'status', 'tree-sha256', 'manifest-sha256', 'thinlto-sha256', 'thinlto-base',
              'thinlto-base-out', 'thinlto-verdict'},
    'thinlto-check': {'verdict'},
    'package': {'version', 'checksums'},
}

# Bash 4 and later only: the scripts and the composite actions run in macOS' bash 3.2 too.
BASH4 = [
    (r'\bdeclare\s+-[a-zA-Z]*A', 'associative arrays'),
    (r'\blocal\s+-[a-zA-Z]*A', 'associative arrays'),
    (r'\b(mapfile|readarray)\b', 'mapfile'),
    (r'\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?(,,?|\^\^?)', 'case modification'),
    (r'&>>', '&>>'),
    (r'\|&', '|&'),
    (r'\bcoproc\b', 'coproc'),
    (r'\bdeclare\s+-[a-zA-Z]*n\b|\blocal\s+-[a-zA-Z]*n\b', 'namerefs'),
    (r'\$\{[A-Za-z_][A-Za-z0-9_]*@[QEPAa]\}', '${var@op}'),
    (r'\bshopt\s+-s\s+(globstar|lastpipe|autocd)\b', 'a bash 4 shopt'),
    (r'\bwait\s+-n\b', 'wait -n'),
    (r'\bEPOCHSECONDS\b|\bEPOCHREALTIME\b|\bBASH_ARGV0\b', 'a bash 5 variable'),
]


def ci_package():
    """zelium's ci/ directory (ZELIUM_CI, else the submodule's), or None"""
    for candidate in (os.environ.get('ZELIUM_CI'), ROOT / 'zelium/ci'):
        if candidate and (Path(candidate) / 'zelium_ci/__main__.py').is_file():
            return str(candidate)
    return None


def bash32():
    """A bash 3.2 to parse with (ZELIUM_BASH32), or None"""
    path = os.environ.get('ZELIUM_BASH32')
    if not path:
        return None
    version = subprocess.run([path, '-c', 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'],
                             capture_output=True, text=True, check=True).stdout.strip()
    if version != '3.2':
        raise AssertionError(f'ZELIUM_BASH32={path} is bash {version}, not 3.2')
    return path


def section_keys(text, section):
    """The keys of a top-level mapping of an action.yml (inputs or outputs), without YAML"""
    match = re.search(rf'^{section}:\n((?:(?:  .*)?\n)*)', text, re.M)
    return set(re.findall(r'^  ([a-z0-9-]+):', match[1], re.M)) if match else set()


def required_inputs(text):
    match = re.search(r'^inputs:\n((?:(?:  .*)?\n)*)', text, re.M)
    if not match:
        return set()
    found = set()
    for name, body in re.findall(r'^  ([a-z0-9-]+):\n((?:    .*\n)*)', match[1], re.M):
        if re.search(r'^    required: true$', body, re.M):
            found.add(name)
    return found


def action_steps(text):
    """[(name, body)] of a composite action's steps, in order, without YAML: body is the step's
    lines after its name (a step that starts with uses: is named by its action)"""
    steps = text.split('\nruns:\n', 1)[1]
    found = []
    for match in re.finditer(r'^    - (name|uses): (.+)\n((?:(?!    - ).*\n)*)', steps, re.M):
        found.append((match[2] if match[1] == 'name' else f'uses {match[2]}', match[3]))
    return found


def step_if(body):
    """A step's if: condition, folded onto one line ('' without one)"""
    match = re.search(r'^      if: (?:>-\n((?:        .*\n)+)|(.*)\n)', body, re.M)
    if not match:
        return ''
    text = match[1] if match[1] is not None else match[2]
    text = ' '.join(text.split())
    return text[4:-3].strip() if text.startswith('${{') and text.endswith('}}') else text


def jobs(text):
    """{name: body} of a workflow's jobs, without YAML"""
    part = text.split('\njobs:\n', 1)[1]
    found = {}
    for match in re.finditer(r'^  ([a-z0-9_-]+):\n((?:(?!  [a-z0-9_-]+:\n).*\n)*)', part, re.M):
        found[match[1]] = match[2]
    return found


def chain_calls(text):
    """{action: (with keys, outputs read)} of the local actions that build-parts.yml calls, read
    per job: a job reads steps.<id>.outputs.<name> of its own steps only"""
    calls = {}
    for body in jobs(text).values():
        lines = body.splitlines()
        for i, line in enumerate(lines):
            match = re.match(r'^( *)- uses: \./\.github/actions/([a-z0-9-]+)$', line)
            if not match:
                continue
            indent, name = len(match[1]) + 2, match[2]
            step = []
            for later in lines[i + 1:]:
                if later.strip() and len(later) - len(later.lstrip()) < indent:
                    break
                step.append(later)
            block = '\n'.join(step)
            keys = set()
            if f'\n{" " * indent}with:' in '\n' + block:
                keys = set(re.findall(rf'^ {{{indent + 2}}}([a-z0-9-]+):',
                                      block.split(f'{" " * indent}with:\n', 1)[1], re.M))
            step_id = re.search(rf'^ {{{indent}}}id: ([a-z0-9-]+)$', block, re.M)
            reads = set(re.findall(rf'steps\.{step_id[1]}\.outputs\.([a-z0-9-]+)', body)) \
                if step_id else set()
            inputs, outputs = calls.setdefault(name, (set(), set()))
            inputs |= keys
            outputs |= reads
    return calls


def run_blocks(text):
    """[(line, script)] of the run: blocks of a workflow or action.yml, without YAML: literal
    (|) blocks dedented, folded (>-) ones joined, one-liners as they are, with every ${{ }}
    expression replaced by a word"""
    lines = text.splitlines()
    found = []
    for i, line in enumerate(lines):
        match = re.match(r'^( *)(?:- )?run: ?(.*)$', line)
        if not match:
            continue
        indent, rest = len(match[1]) + (2 if line.lstrip().startswith('- ') else 0), match[2]
        if rest in ('|', '>-', '>'):
            body = []
            for later in lines[i + 1:]:
                if later.strip() and len(later) - len(later.lstrip()) <= indent:
                    break
                body.append(later)
            while body and not body[-1].strip():
                body.pop()
            width = min(len(b) - len(b.lstrip()) for b in body if b.strip())
            body = [b[width:] for b in body]
            script = '\n'.join(body) if rest == '|' else ' '.join(b.strip() for b in body)
        else:
            script = rest
        script = re.sub(r'\$\{\{.*?\}\}', 'GHA_EXPRESSION', script, flags=re.S)
        found.append((i + 1, script + '\n'))
    return found


def yaml_files():
    return sorted([*WORKFLOWS.glob('*.yml'), *ACTIONS.glob('*/action.yml')])


def png_size(path):
    data = Path(path).read_bytes()[:24]
    if data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        raise AssertionError(f'{path} is not a PNG')
    return struct.unpack('>II', data[16:24])


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CompositeContractTest(unittest.TestCase):
    def test_actions_take_and_give_what_the_chain_uses(self):
        calls = chain_calls((WORKFLOWS / 'build-parts.yml').read_text())
        self.assertEqual(set(calls), set(CHAIN_INPUTS))
        for name, (inputs, outputs) in calls.items():
            with self.subTest(action=name):
                text = (ACTIONS / name / 'action.yml').read_text()
                self.assertEqual(inputs, CHAIN_INPUTS[name])
                self.assertLessEqual(outputs, CHAIN_OUTPUTS.get(name, set()))
                self.assertLessEqual(inputs, section_keys(text, 'inputs'))
                self.assertLessEqual(required_inputs(text), inputs)
                self.assertLessEqual(CHAIN_OUTPUTS.get(name, set()), section_keys(text, 'outputs'))

    def test_outputs_name_steps_that_exist(self):
        for path in ACTIONS.glob('*/action.yml'):
            text = path.read_text()
            ids = set(re.findall(r'^      id: ([a-z0-9-]+)$', text, re.M))
            for step_id in re.findall(r'steps\.([a-z0-9-]+)\.', text):
                with self.subTest(action=path.parent.name, step=step_id):
                    self.assertIn(step_id, ids)

    def test_publish_takes_what_build_yml_passes(self):
        text = (ACTIONS / 'publish/action.yml').read_text()
        inputs = section_keys(text, 'inputs')
        for job, body in jobs((WORKFLOWS / 'build.yml').read_text()).items():
            if 'uses: ./.github/actions/publish' not in body:
                continue
            passed = set(re.findall(r'^          ([a-z0-9-]+):', body.split(
                'uses: ./.github/actions/publish', 1)[1], re.M))
            with self.subTest(job=job):
                self.assertLessEqual(passed, inputs)
                self.assertLessEqual(required_inputs(text), passed)

    def test_cache_run_verifies_with_a_token_epoch_and_revocations(self):
        # cache run verifies the cache's attestations with gh, which needs GH_TOKEN (it keeps the
        # token from the build), and turns down files of an older epoch and revoked ones.
        for path in (ACTIONS / 'build/action.yml', WORKFLOWS / 'warm-helium-shard.yml',
                     WORKFLOWS / 'cache-check.yml'):
            with self.subTest(path=path.name):
                steps = re.split(r'\n *- (?=name:|uses:|id:)', path.read_text())
                step = [s for s in steps if re.search(r'zelium_ci"? cache run ', s)
                        and '--mode off' not in s]
                self.assertEqual(len(step), 1)
                self.assertRegex(step[0], r'\n *GH_TOKEN: \$\{\{ github\.token \}\}\n')
                self.assertIn('--min-epoch "$', step[0])
                self.assertIn('--platform macos', step[0])
                self.assertRegex(step[0], r'--revoked-file "?[$A-Za-z_{}/]*revoked\.txt')

    def test_build_code_runs_under_cache_run(self):
        # build.sh runs only as `cache run`'s child, which passes on no GITHUB_* file, token or
        # cache credential; never with the cache's credentials or a token in its own env.
        for path in (ACTIONS / 'build/action.yml', ACTIONS / 'thinlto-check/action.yml',
                     WORKFLOWS / 'warm-helium-shard.yml', WORKFLOWS / 'warm-helium-cache.yml'):
            with self.subTest(path=path.name):
                text = path.read_text()
                for line in text.splitlines():
                    if '.github/scripts/build.sh' in line and not line.lstrip().startswith('#'):
                        self.assertIn('-- bash ./.github/scripts/build.sh', line)
                self.assertIn('cache run --platform macos', text)
        script = (ROOT / '.github/scripts/build.sh').read_text()
        code = [line for line in script.splitlines() if not line.lstrip().startswith('#')]
        for name in ('GITHUB_OUTPUT', 'GITHUB_ENV', 'GITHUB_PATH', 'GH_TOKEN', 'ZELIUM_CACHE_'):
            self.assertFalse([line for line in code if name in line], name)
        self.assertIn('ZELIUM_CHILD_OUTPUT', script)

    def test_first_part_fetches_and_prepares_the_tree(self):
        steps = action_steps((ACTIONS / 'build/action.yml').read_text())
        names = [name for name, _ in steps]
        conditions = {name: step_if(body) for name, body in steps}
        bodies = dict(steps)
        for name in ('Download the build tree', 'Check the build tree', 'Import the build tree'):
            with self.subTest(step=name):
                self.assertEqual(conditions[name], "inputs.part != '1'")
        for name in ('Fetch the sources', 'Prepare the build tree'):
            with self.subTest(step=name):
                self.assertEqual(conditions[name], "inputs.part == '1'")
        self.assertIn('fetch-sources.sh "$ZELIUM_REF"', bodies['Fetch the sources'])
        prepare = bodies['Prepare the build tree']
        self.assertIn('cache run --platform macos --mode off', prepare)
        self.assertIn('--cwd "$GITHUB_WORKSPACE" -- bash ./.github/scripts/build.sh', prepare)
        for line in ('_ci_step: prepare', '_with_pgo: ${{ inputs.pgo }}',
                     '_runner_environment: ${{ runner.environment }}',
                     "_use_remoteexec: ${{ inputs.cache != 'off' || contains(inputs.cache-slot, '-repro') }}"):
            self.assertIn(f'\n        {line}\n', prepare)
        self.assertNotIn('GH_TOKEN', prepare)
        self.assertNotIn('ZELIUM_CACHE_', prepare)
        for earlier, later in (('Select Helium\'s Xcode', 'Prepare the build tree'),
                               ('Install the build tools', 'Prepare the build tree'),
                               ('Fetch the sources', 'Prepare the build tree'),
                               ('Prepare the build tree', 'Plan the ThinLTO cache'),
                               ('Check the build tree', 'Import the build tree'),
                               ('Prepare the build tree', 'Build')):
            with self.subTest(earlier=earlier, later=later):
                self.assertLess(names.index(earlier), names.index(later))
        # GNU patch and Helium's Python modules where a tree is prepared.
        tools = bodies['Install the build tools']
        self.assertIn("PREPARE: ${{ inputs.part == '1' }}", tools)
        self.assertIn('mac-env.sh tools --patch', tools)
        self.assertIn('\n        _ci_step: build\n', bodies['Build'])

    def test_later_parts_check_the_tree_they_were_handed(self):
        text = (ACTIONS / 'build/action.yml').read_text()
        self.assertNotRegex(text, r"inputs\.tree-sha256 *[!=]=")
        for name in ('build', 'thinlto-check', 'package'):
            with self.subTest(action=name):
                text = (ACTIONS / name / 'action.yml').read_text()
                check = text.index('artifact verify-set --dir "${RUNNER_TEMP}/zelium-tree-in"')
                self.assertLess(check, text.index('import-tree.sh'))
                self.assertRegex(text, r'if \[ -z "\$TREE_SHA256" \]; then\n.*::error::.*\n *exit 1\n')
                self.assertIn('--expected-sha256 "$TREE_SHA256"', text)

    def test_relink_targets_are_lines_never_words(self):
        # The binaries hold spaces (Zelium Framework): the relink reads them a line at a time from
        # `thinlto targets --platform macos`, and every thinlto command that touches paths under
        # obj/ gets --platform macos.
        for name in ('build', 'thinlto-check'):
            with self.subTest(action=name):
                text = (ACTIONS / name / 'action.yml').read_text()
                self.assertNotIn('outputs.binaries', text)
                self.assertIn('thinlto targets --platform macos', text)
                self.assertIn('_relink_targets_file=', text)
                for command in ('aside', 'verdict', 'targets', 'pack'):
                    found = re.findall(rf'zelium_ci" thinlto {command}\b[^\n]*', text)
                    self.assertTrue(found or command == 'pack', command)
                    for call in found:
                        self.assertIn('--platform macos', call)
        script = (ROOT / '.github/scripts/build.sh').read_text()
        self.assertIn('done < "$file"', script)
        self.assertIn('targets+=("$target")', script)

    def test_parts_hand_the_tree_on_and_report_it(self):
        bodies = dict(action_steps((ACTIONS / 'build/action.yml').read_text()))
        export = bodies['Export the build tree']
        self.assertIn('export-tree.sh', export)
        self.assertIn('BUILD_STATUS: ${{ steps.build.outputs.status }}', export)
        relink = ("inputs.thinlto-check == 'true' && steps.build.outputs.thinlto-base != '' && "
                  "steps.build.outputs.thinlto-base != 'cold' && "
                  "steps.in-part.outputs.keep-tree != 'true'")
        found = re.search(r'RELINK: >-\n((?:          .*\n)+)', export)
        self.assertEqual(' '.join(found[1].split())[4:-3].strip(), relink)
        self.assertIn('artifact hash "${RUNNER_TEMP}/zelium-tree-out"', bodies['Hash the build tree'])
        self.assertIn('name: build-cache-${{ env.ARCH }}', bodies['Upload the build tree'])
        script = (ROOT / '.github/scripts/export-tree.sh').read_text()
        # Only a completed tree with no external comparison can be trimmed.
        self.assertIn('if [ "${BUILD_STATUS:-}" = completed ] && [ "${RELINK:-}" = false ]; then', script)
        self.assertIn('--no-mac-metadata', script)
        self.assertIn('COPYFILE_DISABLE=1', script)

    def test_packaging_signs_ad_hoc_and_uploads_the_image_alone(self):
        text = (ACTIONS / 'package/action.yml').read_text()
        self.assertFalse({name for name in section_keys(text, 'inputs')
                          if 'gpg' in name or 'token' in name or 'sign' in name})
        self.assertNotIn('.asc', text)
        self.assertNotIn('secrets.', text)
        bodies = dict(action_steps(text))
        upload = bodies['Upload the disk image']
        self.assertIn('name: zelium-macos-${{ env.ARCH }}', upload)
        self.assertIn('path: ${{ runner.temp }}/zelium-dmg/zelium_${{ steps.package.outputs.version }}'
                      '_${{ env.ARCH }}-macos.dmg', upload)
        package = bodies['Package']
        self.assertIn('shasum -a 256 "$dmg"', package)
        self.assertIn('echo "checksums=${line}"', package)
        self.assertIn('echo "version=${tag}"', package)
        script = (ROOT / '.github/scripts/package.sh').read_text()
        for needle in ('codesign --force --deep --sign - "$app"',
                       'codesign --verify --deep --strict', 'bash scripts/build-dmgr.sh',
                       'python3 scripts/make_dmg.py "$work/writer/dmgr" "$app" "$dmg"',
                       'scripts/mac_app.py check', 'scripts/mac_icons.py check-app',
                       'dmg_name="zelium_${tag}_${ARCH}-macos.dmg"',
                       'release tag --platform macos'):
            self.assertIn(needle, script)
        self.assertNotRegex(script, r'codesign[^\n]*--sign (?!-)')
        self.assertNotIn('notarytool', script)

    def test_smoke_runs_the_image_without_a_token(self):
        text = (ACTIONS / 'smoke/action.yml').read_text()
        self.assertIn('zelium_ci" smoke --dmg', text)
        self.assertIn('--product Zelium', text)
        self.assertNotIn('TOKEN', text)
        self.assertNotIn('secrets.', text)

    def test_publish_hands_the_zelium_token_to_one_step(self):
        text = (ACTIONS / 'publish/action.yml').read_text()
        steps = action_steps(text)
        token_steps = [body for _, body in steps
                       if 'GH_TOKEN: ${{ inputs.zelium-repo-token }}' in body]
        self.assertEqual(len(token_steps), 1)
        body = token_steps[0]
        self.assertEqual(step_if(body), "inputs.publish == 'true' && inputs.release-to == 'zelium-dev'")
        self.assertIn('publish.sh dev', body)
        # Elsewhere only whether it is set.
        for _, other in steps:
            if other != body and 'inputs.zelium-repo-token' in other:
                self.assertEqual(re.findall(r'inputs\.zelium-repo-token[^}]*', other),
                                 ["inputs.zelium-repo-token != '' "])
        release = dict(action_steps(text))['Release']
        self.assertEqual(step_if(release),
                         "inputs.publish == 'true' && inputs.release-to == 'zelium-macos'")
        self.assertIn('GH_TOKEN: ${{ inputs.token }}', release)
        gate = dict(action_steps(text))['Check the disk images']
        self.assertEqual(step_if(gate), '')
        self.assertIn('publish.sh gate', gate)

    def test_actions_are_pinned_to_commits_with_their_tags(self):
        for path in yaml_files():
            for ref, comment in re.findall(r'uses: *([^\s#]+)( *#[^\n]*)?', path.read_text()):
                with self.subTest(path=str(path.relative_to(ROOT)), ref=ref):
                    if ref.startswith('./'):
                        self.assertTrue((ROOT / ref / 'action.yml').is_file()
                                        or (ROOT / ref).is_file())
                        continue
                    self.assertRegex(ref, r'^[\w.-]+/[\w./-]+@[0-9a-f]{40}$')
                    self.assertRegex(comment, r'^ # v\d+(\.\d+)*$')

    def test_dependabot_updates_the_workflows_and_the_actions(self):
        text = (ROOT / '.github/dependabot.yml').read_text()
        self.assertIn('package-ecosystem: github-actions', text)
        self.assertRegex(text, r'\n *- /\n')
        self.assertRegex(text, r'\n *- /\.github/actions/\*\n')


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.build = jobs((WORKFLOWS / 'build.yml').read_text())

    def test_each_architecture_is_one_chain_with_its_smoke_test(self):
        for arch in ('arm64', 'x64'):
            body = self.build[f'parts_{arch}']
            with self.subTest(arch=arch):
                self.assertIn('uses: ./.github/workflows/build-parts.yml', body)
                self.assertIn(f'\n      arch: {arch}\n', body)
                self.assertIn('\n      smoke: true\n', body)
                # The GPG key only for a build that may be signed and released, the cache's
                # credentials only for one of the pinned zelium.
                for line in re.findall(r'^      (GPG_[A-Z_]+): (.*)$', body, re.M):
                    self.assertIn('inputs.release-build && !inputs.release-check', line[1])
                for line in re.findall(r'^      (ZELIUM_CACHE_[A-Z_]+): (.*)$', body, re.M):
                    self.assertIn("inputs.cache && inputs.zelium-ref == ''", line[1])
                self.assertNotIn('ZELIUM_REPO_TOKEN', body)
        self.assertNotIn('matrix.arch', (WORKFLOWS / 'build.yml').read_text())

    def test_offline_reference_and_release_links(self):
        for arch in ('arm64', 'x64'):
            body = self.build[f'parts_{arch}']
            self.assertIn('use-cache: ${{ inputs.cache && !inputs.repro }}', body)
            self.assertIn('release-build: ${{ inputs.release-build && !inputs.repro }}', body)
            for line in body.splitlines():
                if 'secrets.' in line:
                    self.assertIn('!inputs.repro && secrets.', line)
            self.assertIn("inputs.repro || ((inputs.release-build || inputs.release-check) &&", body)
            self.assertIn("inputs.thinlto-check == 'never' || !inputs.cache", body)
        action = (ACTIONS / 'build/action.yml').read_text()
        for step in ('Prepare the build tree', 'Build'):
            self.assertIn("inputs.cache != 'off' || contains(inputs.cache-slot, '-repro')",
                          dict(action_steps(action))[step])
        chain = (WORKFLOWS / 'build-parts.yml').read_text()
        self.assertIn("inputs.repro && '-repro'", chain)
        gate = jobs(chain)['gate']
        self.assertIn('thinlto gate --release "$RELEASE"', gate)
        self.assertNotIn('--allow-earlier-checks', gate)

    def test_publish_is_in_the_release_environment_after_both_chains(self):
        publish = self.build['publish']
        self.assertIn('\n    environment: release\n', publish)
        self.assertIn('needs: [parts_arm64, parts_x64]', publish)
        self.assertIn("github.ref == 'refs/heads/main' && inputs.release-build", publish)
        self.assertIn('!inputs.repro', publish)
        self.assertIn('signed: "true"', publish)
        for arch in ('arm64', 'x64'):
            self.assertIn(f'packages-sha256-{arch}: ${{{{ needs.parts_{arch}.outputs.'
                          'packages-sha256 }}', publish)
            self.assertIn(f'signatures-sha256-{arch}: ${{{{ needs.parts_{arch}.outputs.'
                          'signatures-sha256 }}', publish)
        self.assertIn("zelium-repo-token: ${{ inputs.release-to == 'zelium-dev' && "
                      "secrets.ZELIUM_REPO_TOKEN || '' }}", publish)
        check = self.build['release_check']
        self.assertNotIn('environment:', check)
        self.assertIn('signed: "false"', check)
        self.assertIn('publish: "false"', check)
        self.assertNotIn('secrets.', check)
        # The anchor only for a release of this repository.
        self.assertIn("inputs.release-to == 'zelium-macos'", self.build['anchor'])

    def test_dispatch_inputs_fit_githubs_limit(self):
        text = (WORKFLOWS / 'build.yml').read_text()
        block = text.split('  workflow_dispatch:\n    inputs:\n', 1)[1].split('\n\n', 1)[0]
        names = re.findall(r'^      ([a-z0-9-]+):$', block, re.M)
        self.assertLessEqual(len(names), 10)
        self.assertEqual(set(names), {'arch', 'runner', 'zelium-ref', 'pgo', 'cache',
                                      'thinlto-check', 'repro', 'release-check',
                                      'release-build', 'release-to'})

    def test_warm_up_signs_only_on_main_and_never_in_the_compile_job(self):
        shard = jobs((WORKFLOWS / 'warm-helium-shard.yml').read_text())
        self.assertIn('\n    environment: cache-write\n', shard['publish'])
        self.assertIn("github.ref == 'refs/heads/main'", shard['publish'])
        self.assertIn('id-token: write', shard['publish'])
        self.assertNotIn('id-token', shard['compile'])
        self.assertIn('--signer-workflow warm-helium-shard.yml', shard['compile'])
        self.assertIn("mac-{0}-official{1}.helium-{2}.shard-{3}",
                      (WORKFLOWS / 'warm-helium-shard.yml').read_text())
        warm = jobs((WORKFLOWS / 'warm-helium-cache.yml').read_text())
        self.assertIn('imputnet/helium-macos/releases/tags/', warm['check'])
        self.assertIn('xcode: ${{ needs.prep.outputs.xcode }}', warm['shard'])

    def test_resume_only_timed_out_shards(self):
        warm = jobs((WORKFLOWS / 'warm-helium-cache.yml').read_text())
        self.assertIn('fromJSON(needs.summary.outputs.resume)', warm['resume'])
        self.assertIn('resume: true', warm['resume'])
        self.assertIn('needs: [prep, shard, summary, resume]', warm['cleanup'])
        report = warm['summary'].split("<<'EOF'", 1)[1].split('\n', 1)[1].split('\n          EOF')[0]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            out = path / 'out'
            env = dict(os.environ, GITHUB_OUTPUT=str(out), KEY='test', SHARDS='4')
            for n, status in [(1, 'completed'), (2, 'timeout'), (3, 'failed'), (4, 'timeout'),
                              (5, 'timeout'), (True, 'timeout')]:
                (path / f'shard-{n}.json').write_text(json.dumps(
                    {'shard': n, 'compile': {'status': status}}))
            subprocess.run([sys.executable, '-', temp, str(path / 'jobs.tsv')],
                           input=textwrap.dedent(report), text=True, env=env,
                           stdout=subprocess.PIPE, check=True)
            self.assertEqual(out.read_text().strip(), 'resume=[2, 4]')

    def test_spike_is_kept(self):
        text = (WORKFLOWS / 'spike.yml').read_text()
        self.assertIn('scripts/spike.sh', text)
        for name in ('scripts/spike.sh', 'scripts/spike.py', 'flags.zelium.gn'):
            self.assertTrue((ROOT / name).is_file(), name)

    def test_chain_is_up_to_date(self):
        ci = ci_package()
        if ci is None:
            self.skipTest("zelium's CI package is not checked out (ZELIUM_CI)")
        outcome = subprocess.run(
            [sys.executable, f'{ci}/zelium_ci', 'chain', '--platform', 'macos', '--jobs', '14',
             '--output', '.github/workflows/build-parts.yml',
             '--pins', '.github/workflows/*.yml', '--pins', '.github/actions/*/action.yml',
             '--check'], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)


class ShellTest(unittest.TestCase):
    """Every script and run: block parses in this bash and in bash 3.2 (ZELIUM_BASH32), and
    uses nothing of bash 4 where macOS runs it."""

    def parse(self, bash, path):
        outcome = subprocess.run([bash, '-n', str(path)], capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)

    def bashes(self):
        return [b for b in ('bash', bash32()) if b]

    def test_scripts_parse(self):
        for bash in self.bashes():
            for path in SCRIPTS:
                with self.subTest(bash=bash, script=path.name):
                    self.parse(bash, path)

    def test_run_blocks_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in yaml_files():
                for line, script in run_blocks(path.read_text()):
                    file = Path(tmp) / f'{path.parent.name}-{path.stem}-{line}.sh'
                    file.write_text(script)
                    for bash in self.bashes():
                        with self.subTest(bash=bash, path=str(path.relative_to(ROOT)), line=line):
                            self.parse(bash, file)

    def test_run_blocks_pass_shellcheck(self):
        if not shutil.which('shellcheck'):
            self.skipTest('no shellcheck')
        with tempfile.TemporaryDirectory() as tmp:
            for path in yaml_files():
                if path.name == 'build-parts.yml':
                    continue  # zelium's chain.py writes it, and zelium's tests check it
                for line, script in run_blocks(path.read_text()):
                    file = Path(tmp) / f'{path.parent.name}-{path.stem}-{line}.sh'
                    file.write_text('# shellcheck shell=bash\n' + script)
                    with self.subTest(path=str(path.relative_to(ROOT)), line=line):
                        outcome = subprocess.run(['shellcheck', '-x', str(file)], cwd=ROOT,
                                                 capture_output=True, text=True)
                        self.assertEqual(outcome.returncode, 0, outcome.stdout)

    def test_nothing_of_bash_4_where_macos_runs_it(self):
        sources = [(str(path.relative_to(ROOT)), path.read_text()) for path in SCRIPTS]
        for path in ACTIONS.glob('*/action.yml'):
            for line, script in run_blocks(path.read_text()):
                sources.append((f'{path.relative_to(ROOT)}:{line}', script))
        for name, text in sources:
            code = '\n'.join(line for line in text.splitlines()
                             if not line.lstrip().startswith('#'))
            for pattern, what in BASH4:
                with self.subTest(source=name, construct=what):
                    self.assertIsNone(re.search(pattern, code), f'{what} in {name}')

    def test_no_gnu_only_tools_in_the_mac_scripts(self):
        # macOS has no sha256sum, timeout or GNU find's -printf; the CI's own scripts use shasum,
        # scripts/timeout.py and Python.
        for path in SCRIPTS:
            if path.name == 'spike.sh':
                continue
            code = '\n'.join(line for line in path.read_text().splitlines()
                             if not line.lstrip().startswith('#'))
            with self.subTest(script=path.name):
                self.assertNotRegex(code, r'\bsha256sum\b')
                self.assertNotRegex(code, r'(^|[;&|(]\s*)timeout\s')
                self.assertNotIn('-printf', code)
                self.assertNotRegex(code, r'(?<!/usr/bin/)\breadlink -f')

    def test_empty_arrays_expand_safely(self):
        # bash 3.2 fails "${a[@]}" of an empty array under set -u.
        script = 'set -u; a=(); for x in ${a[@]+"${a[@]}"}; do echo "$x"; done; echo ok'
        for bash in self.bashes():
            with self.subTest(bash=bash):
                outcome = subprocess.run([bash, '-c', script], capture_output=True, text=True)
                self.assertEqual(outcome.stdout, 'ok\n', outcome.stderr)


RELEASE_ENV = {
    'ZELIUM_PINNED': 'true', 'HELIUM_VERSION': '0.23.4.1', 'CHROMIUM_VERSION': '159.0.8154.58',
    'ZELIUM_COMMIT': '1ba741911e4accbccb6c88873825a14ad455e6af',
    'HELIUM_MACOS_COMMIT': 'b' * 40, 'HELIUM_CHROMIUM_COMMIT': 'c' * 40,
    'ZELIUM_MACOS_COMMIT': 'd' * 40, 'TARGET_CPU': 'arm64',
}


class ReleaseEnvTest(unittest.TestCase):
    def read(self, text, bash='bash'):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.env'
            path.write_text(text)
            script = (f'. "{ROOT}/scripts/release-env.sh"; read_release_env "{path}" || exit 3; '
                      'write_release_env')
            return subprocess.run([bash, '-c', script], capture_output=True, text=True)

    def bashes(self):
        return [b for b in ('bash', bash32()) if b]

    def test_reads_back_what_it_wrote(self):
        text = ''.join(f'{k}={v}\n' for k, v in RELEASE_ENV.items())
        for bash in self.bashes():
            with self.subTest(bash=bash):
                outcome = self.read(text, bash)
                self.assertEqual(outcome.returncode, 0, outcome.stderr)
                self.assertEqual(outcome.stdout, text)

    def test_refuses_anything_else(self):
        good = ''.join(f'{k}={v}\n' for k, v in RELEASE_ENV.items())
        for bad in (good + 'EXTRA=1\n', good.replace('TARGET_CPU=arm64', 'TARGET_CPU=ppc'),
                    good.replace('ZELIUM_PINNED=true', 'ZELIUM_PINNED=yes'),
                    good.replace('HELIUM_VERSION=0.23.4.1', 'HELIUM_VERSION=$(touch x)'),
                    good.replace('ZELIUM_MACOS_COMMIT', 'HELIUM_MACOS_COMMIT'),
                    good.split('TARGET_CPU')[0]):
            for bash in self.bashes():
                with self.subTest(bash=bash, text=bad[-40:]):
                    self.assertEqual(self.read(bad, bash).returncode, 3)


class DomainSubstitutionTest(unittest.TestCase):
    def test_disjoint_lists_and_stamp_only_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / 'source tree'
            tree.mkdir()
            (tree / 'first').write_text('data')
            os.link(tree / 'first', tree / 'alias')
            (tree / 'second').write_text('other')
            listing = Path(tmp) / 'domain_substitution.list'
            listing.write_text('first\nsecond\nalias\nfirst\nmissing\n')
            tool = Path(tmp) / 'utils/domain_substitution.py'
            tool.parent.mkdir()
            tool.write_text(textwrap.dedent("""
                import sys
                from pathlib import Path
                command, regex, rules, files, batch, src = sys.argv[1:]
                assert (command, regex, files) == ('apply', '-r', '-f')
                assert Path(rules) == Path(src).parent / 'domain_regex.list'
                names = Path(batch).read_text().splitlines()
                if 'second' in names and not (Path(src) / 'ready').exists():
                    sys.exit(1)
                (Path(src) / ('batch-' + Path(batch).name)).write_text(','.join(names))
            """))
            cmd = [bash32() or 'bash', '-ec', '. scripts/shared.sh; apply_domsub']
            env = dict(os.environ, _main_repo=tmp, _src_dir=str(tree))
            failed = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            stamp = tree / '.domsub.stamp'
            self.assertFalse(stamp.exists())
            (tree / 'ready').touch()
            subprocess.run(cmd, cwd=ROOT, env=env, check=True)
            self.assertTrue(stamp.exists())
            self.assertCountEqual([p.read_text() for p in tree.glob('batch-*')],
                                  ['first,alias,first', 'second', 'missing'])


class SisoConfigTest(unittest.TestCase):
    def test_limit_only_cached_builds_unless_overridden(self):
        script = """
            set -eu
            . scripts/shared.sh
            setup_paths
            zelium_ci() { echo -project=; }
            siso_cache_flags >/dev/null
            bash -c 'echo "${SISO_LIMITS:-}"'
        """
        for step, mode, override, expected in (
                ('build', 'read', '', 'step=48'),
                ('build', 'write', '', 'step=48'),
                ('build', 'read', 'step=64', 'step=64'),
                ('build', 'off', '', ''),
                ('build-warm', 'write', '', ''),
                ('relink', 'read', '', '')):
            with self.subTest(step=step, mode=mode, override=override):
                env = dict(os.environ, _ci_step=step, _reapi=mode)
                env.pop('SISO_LIMITS', None)
                if override:
                    env['SISO_LIMITS'] = override
                result = subprocess.run([bash32() or 'bash', '-c', script], cwd=ROOT, env=env,
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.strip(), expected)

    def test_rewrapper_cfg_names_no_remote_wrapper_or_linux_clang(self):
        # write_siso_config in a stand-in tree whose configure_siso.py records its arguments.
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            siso = src / 'build/config/siso'
            siso.mkdir(parents=True)
            (siso / 'configure_siso.py').write_text(
                'import pathlib, sys\n'
                "pathlib.Path('build/config/siso/args.txt').write_text(' '.join(sys.argv[1:]))\n"
                "pathlib.Path('build/config/siso/.sisoenv').write_text('SISO_REAPI_INSTANCE=main\\n')\n")
            cfg = src / 'buildtools/reclient_cfgs/chromium-browser-clang/rewrapper_mac.cfg'
            cfg.parent.mkdir(parents=True)
            cfg.write_text('platform=cpu_count=1\ninputs=x/clang_remote_wrapper\n'
                           'toolchain_inputs=third_party/llvm-build/Release+Asserts_linux/bin/clang\n'
                           'remote_wrapper=../../buildtools/reclient_cfgs/chromium-browser-clang/'
                           'clang_remote_wrapper\n')
            script = (f'. "{ROOT}/scripts/shared.sh"; setup_paths; _src_dir="{src}"; '
                      f'_rewrapper_cfg="{cfg}"; write_siso_config')
            for bash in [b for b in ('bash', bash32()) if b]:
                with self.subTest(bash=bash):
                    outcome = subprocess.run([bash, '-c', script], capture_output=True, text=True)
                    self.assertEqual(outcome.returncode, 0, outcome.stderr)
                    lines = [line for line in cfg.read_text().splitlines()
                             if line and not line.startswith('#')]
                    self.assertEqual(lines, ['platform=cpu_count=1', 'remote_wrapper='])
                    args = (siso / 'args.txt').read_text().split()
                    self.assertEqual(args, ['--rbe_instance=', '--reapi_address=',
                                            '--reapi_instance=main',
                                            '--reapi_backend_config_path=nativelink.star'])

    def test_a_project_in_sisoenv_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            siso = src / 'build/config/siso'
            siso.mkdir(parents=True)
            (siso / 'configure_siso.py').write_text(
                "open('build/config/siso/.sisoenv', 'w').write('SISO_PROJECT=rbe-chrome\\n')\n")
            cfg = Path(tmp) / 'rewrapper_mac.cfg'
            script = (f'. "{ROOT}/scripts/shared.sh"; setup_paths; _src_dir="{src}"; '
                      f'_rewrapper_cfg="{cfg}"; write_siso_config')
            outcome = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            self.assertNotEqual(outcome.returncode, 0)

    def test_jxl_codegen(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            crate = src / 'third_party/rust/jxl/v0_8/BUILD.gn'
            crate.parent.mkdir(parents=True)
            original = 'cargo_crate("lib") {\n' + ''.join(
                f'  {kind}_configs -= _configs_to_remove\n  {kind}_configs += _configs_to_add\n'
                for kind in ('library', 'executable', 'proc_macro')) + '}\n'
            crate.write_text(original)
            script = """
                . "$1/scripts/shared.sh"
                _build_arch="$2"
                _src_dir="$PWD"
                _gn=mock_gn
                mock_gn() {
                    if [ "$1" = gen ]; then return 0; fi
                    [ "$*" = "desc out/Default //third_party/rust/jxl/v0_8:lib rustflags" ] || return 1
                    cat flags
                }
                gn_gen
            """

            def generate(arch):
                return subprocess.run(['bash', '-c', script, 'test', ROOT, arch],
                                      cwd=src, text=True, capture_output=True)

            self.assertEqual(generate('x64').returncode, 0)
            self.assertEqual(crate.read_text(), original)
            flags = src / 'flags'
            flags.write_text('-Clinker-plugin-lto=yes\n-Clinker-plugin-lto=no\n-Clto=off\n')
            for _ in range(2):
                result = generate('arm64')
                self.assertEqual(result.returncode, 0, result.stderr)
            patched = crate.read_text()
            self.assertEqual(patched.count('library_configs += [ ":zelium_jxl_codegen" ]'), 1)
            self.assertIn('current_toolchain == default_toolchain', patched)
            self.assertIn('!is_cfi && !use_cfi_icall', patched)
            for flag in ('-Clinker-plugin-lto=no', '-Zsplit-lto-unit=no', '-Cembed-bitcode=no', '-Clto=off'):
                self.assertIn(f'"{flag}"', patched)
            flags.write_text(flags.read_text() + '-Clinker-plugin-lto=yes\n')
            self.assertIn('expected native', generate('arm64').stderr)
            crate.write_text(original.replace('library_configs', 'other_configs'))
            flags.write_text('-Clinker-plugin-lto=no\n-Clto=off\n')
            self.assertNotEqual(generate('arm64').returncode, 0)

    def test_gn_args_are_checked_after_gn_gen(self):
        text = (ROOT / 'scripts/shared.sh').read_text()
        for want in ('use_clang_modules = false', 'enable_dsyms = false', 'symbol_level = 0',
                     'blink_symbol_level = 0', 'v8_symbol_level = 0',
                     'is_official_build = true', 'is_debug = false', 'enable_sparkle = false'):
            self.assertIn(f"'{want}'", text)
        flags = (ROOT / 'flags.zelium.gn').read_text()
        for line in ('symbol_level=0', 'blink_symbol_level=0', 'v8_symbol_level=0',
                     'enable_dsyms=false', 'use_clang_modules=false', 'enable_sparkle=false'):
            self.assertRegex(flags, rf'(?m)^{line}$')
        prepare = text.split('\nprepare_tree() {', 1)[1].split('\n}\n', 1)[0]
        order = ['helium_patches', 'zelium_patches', 'apply_domsub', 'apply_translations',
                 'helium_version', 'helium_resources', 'zelium_branding', 'write_gn_args',
                 'write_siso_config', 'gn_gen', 'check_gn_args']
        positions = [prepare.index(step) for step in order]
        self.assertEqual(positions, sorted(positions))


class IconTest(unittest.TestCase):
    SOURCES = ROOT / 'branding/mac'

    def test_sources_hold_every_size(self):
        catalog = self.SOURCES / 'Assets.xcassets'
        images = json.loads((catalog / 'AppIcon.appiconset/Contents.json').read_text())['images']
        for image in images:
            with self.subTest(image=image['filename']):
                width = float(image['size'].split('x')[0])
                scale = int(image['scale'].rstrip('x'))
                self.assertEqual(png_size(catalog / 'AppIcon.appiconset' / image['filename']),
                                 (int(width * scale),) * 2)
        names = {Path(p).name for p in (catalog / 'AppIcon.appiconset').glob('icon_*.png')}
        self.assertEqual(names, {image['filename'] for image in images})
        self.assertEqual(len(names), 10)
        # An iconset names its sizes in its files' names: icon_<pt>x<pt>[@2x].png.
        badge = sorted((catalog / 'Icon.iconset').iterdir())
        self.assertEqual([p.name for p in badge], ['icon_256x256.png', 'icon_256x256@2x.png'])
        for path in badge:
            match = re.fullmatch(r'icon_(\d+)x\1(@2x)?\.png', path.name)
            self.assertEqual(png_size(path), (int(match[1]) * (2 if match[2] else 1),) * 2)
        document = json.loads((self.SOURCES / 'AppIcon.icon/icon.json').read_text())
        self.assertTrue(document)
        self.assertTrue((self.SOURCES / 'AppIcon.icon/Assets').is_dir())

    def test_sources_are_what_gen_py_writes(self):
        if not shutil.which('resvg'):
            self.skipTest('no resvg')
        if not (ROOT / 'zelium/branding/gen.py').is_file():
            self.skipTest('the zelium submodule is not checked out')
        outcome = subprocess.run([sys.executable, str(self.SOURCES / 'gen.py'), '--check'],
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)

    def test_icns_parser(self):
        icons = load_module(ROOT / 'scripts/mac_icons.py', 'mac_icons')
        with tempfile.TemporaryDirectory() as tmp:
            entries = b''.join(kind + struct.pack('>I', 8 + len(data)) + data
                               for kind, data in ((b'ic07', b'a' * 5), (b'ic10', b'b')))
            path = Path(tmp) / 'app.icns'
            path.write_bytes(b'icns' + struct.pack('>I', 8 + len(entries)) + entries)
            self.assertEqual(icons.icns_types(path), {'ic07', 'ic10'})
            path.write_bytes(b'icns' + struct.pack('>I', 9 + len(entries)) + entries + b'x')
            with self.assertRaises(icons.IconError):
                icons.icns_types(path)

    def app(self, tmp, car=b'zelium car', icns=b'zelium icns'):
        app = Path(tmp) / 'Zelium.app'
        resources = app / 'Contents/Resources'
        resources.mkdir(parents=True)
        with open(app / 'Contents/Info.plist', 'wb') as file:
            plistlib.dump({'CFBundleIconName': 'AppIcon', 'CFBundleIconFile': 'app.icns'}, file)
        (resources / 'Assets.car').write_bytes(car)
        (resources / 'app.icns').write_bytes(icns)
        record = Path(tmp) / 'mac-icons.txt'
        record.write_text(f'{hashlib.sha256(b"zelium car").hexdigest()}  Assets.car\n'
                          f'{hashlib.sha256(b"zelium icns").hexdigest()}  app.icns\n')
        helium = Path(tmp) / 'helium'
        helium.mkdir()
        (helium / 'Assets.car').write_bytes(b'helium car')
        (helium / 'app.icns').write_bytes(b'helium icns')
        return ['check-app', '--app', str(app), '--record', str(record),
                '--helium-assets', str(helium)]

    def test_check_app_takes_the_recorded_icon_only(self):
        icons = load_module(ROOT / 'scripts/mac_icons.py', 'mac_icons')
        icons.car_names = lambda car: {'AppIcon', 'Icon'}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(icons.main(self.app(tmp)), 0)
        for car, icns in ((b'helium car', b'zelium icns'), (b'zelium car', b'helium icns'),
                          (b'other car', b'zelium icns')):
            with self.subTest(car=car, icns=icns), tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(icons.main(self.app(tmp, car, icns)), 1)
        icons.car_names = lambda car: {'AppIcon'}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(icons.main(self.app(tmp)), 1)

    def test_build_refuses_helium_files_and_a_missing_size(self):
        icons = load_module(ROOT / 'scripts/mac_icons.py', 'mac_icons')
        icons.car_names = lambda car: {'AppIcon', 'Icon'}
        icons.icns_types = lambda icns: {'ic07', 'ic08', 'ic09', 'ic10', 'ic11'}
        icons.icns_round_trip = lambda icns, work: {'icon_16x16.png'}
        with tempfile.TemporaryDirectory() as tmp:
            car, icns = Path(tmp) / 'Assets.car', Path(tmp) / 'app.icns'
            car.write_bytes(b'car')
            icns.write_bytes(b'icns')
            helium = {'Assets.car': hashlib.sha256(b'x').hexdigest(),
                      'app.icns': hashlib.sha256(b'y').hexdigest()}
            icons.check_files(car, icns, helium, ['icon_16x16.png'], tmp)
            with self.assertRaises(icons.IconError):
                icons.check_files(car, icns, helium, ['icon_16x16.png', 'icon_32x32.png'], tmp)
            with self.assertRaises(icons.IconError):
                icons.check_files(car, icns, dict(helium, **{
                    'Assets.car': hashlib.sha256(b'car').hexdigest()}), ['icon_16x16.png'], tmp)


class MacAppTest(unittest.TestCase):
    """scripts/mac_app.py on a stand-in bundle (lipo, where there is one, sees no Mach-O in it,
    so the architecture is left to the runner's check)."""

    def app(self, tmp, info=None):
        app = Path(tmp) / 'Zelium.app'
        (app / 'Contents/MacOS').mkdir(parents=True)
        framework = app / 'Contents/Frameworks/Zelium Framework.framework'
        (framework / 'Versions/A').mkdir(parents=True)
        (framework / 'Versions/Current').symlink_to('A')
        executable = app / 'Contents/MacOS/Zelium'
        executable.write_bytes(b'#!/bin/sh\n')
        executable.chmod(0o755)
        plist = {'CFBundleName': 'Zelium', 'CFBundleExecutable': 'Zelium',
                 'CFBundleIdentifier': 'org.zelium.zelium',
                 'CFBundleShortVersionString': INFO['CHROMIUM_VERSION']}
        plist.update(info or {})
        with open(app / 'Contents/Info.plist', 'wb') as file:
            plistlib.dump(plist, file)
        return app

    def check(self, app):
        mac_app = load_module(ROOT / 'scripts/mac_app.py', 'mac_app')
        mac_app.check_arch = lambda executable, arch: None
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return mac_app.main(['check', '--app', str(app), '--arch', 'arm64',
                                 '--helium-version', INFO['HELIUM_VERSION'],
                                 '--chromium-version', INFO['CHROMIUM_VERSION']])

    def test_zeliums_app_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.check(self.app(tmp)), 0)

    def test_refuses_helium_sparkle_and_links_out(self):
        cases = {
            'helium id': lambda app: None,
            'sparkle framework': lambda app: (app / 'Contents/Frameworks/Sparkle.framework')
            .mkdir(),
            'sparkle key': lambda app: (
                app / 'Contents/Frameworks/Zelium Framework.framework/Versions/A/Info.plist')
            .write_bytes(plistlib.dumps({'SUFeedURL': 'https://example.invalid'})),
            'absolute link': lambda app: (app / 'Contents/out').symlink_to('/Applications'),
            'link out': lambda app: (app / 'Contents/out').symlink_to('../..'),
            'other version': lambda app: None,
        }
        infos = {'helium id': {'CFBundleIdentifier': 'net.imput.helium'},
                 'other version': {'CFBundleShortVersionString': '1.2.3.4'}}
        for name, change in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                app = self.app(tmp, infos.get(name))
                change(app)
                self.assertEqual(self.check(app), 1)


class TimeoutTest(unittest.TestCase):
    def run_timeout(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/timeout.py'), *args],
                              capture_output=True, text=True, timeout=60)

    def test_exit_statuses(self):
        self.assertEqual(self.run_timeout('5', sys.executable, '-c', 'raise SystemExit(3)')
                         .returncode, 3)
        self.assertEqual(self.run_timeout('1', sys.executable, '-c',
                                          'import time; time.sleep(30)').returncode, 124)
        self.assertEqual(self.run_timeout('-k', '1', '-s', 'INT', '1', sys.executable, '-c',
                                          'import signal, time\n'
                                          'signal.signal(signal.SIGINT, signal.SIG_IGN)\n'
                                          'time.sleep(30)').returncode, 137)
        self.assertEqual(self.run_timeout('5', '/nonexistent/command').returncode, 127)
        self.assertEqual(self.run_timeout('soon', 'true').returncode, 125)


INFO = dict(RELEASE_ENV)
TAG = '0.23.4.1-1ba74191'

STUB = '''\
import json, os, sys
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
argv = sys.argv[1:]
if argv[:2] == ['release', 'tag']:
    print(argv[argv.index('--version') + 1] + '-' + argv[argv.index('--zelium-sha') + 1][:8])
real = os.environ.get('STUB_REAL')
if real and argv[:2] != ['release', 'tag']:
    if argv[:2] == ['release', 'verify-packages']:
        argv.append('--no-attestations')
    sys.path.insert(0, real)
    from zelium_ci.cli import main
    sys.exit(main(argv))
'''

PINNED = f'''#!/bin/bash
echo HELIUM_VERSION={INFO["HELIUM_VERSION"]}
echo CHROMIUM_VERSION={INFO["CHROMIUM_VERSION"]}
echo HELIUM_MACOS_COMMIT={INFO["HELIUM_MACOS_COMMIT"]}
echo HELIUM_CHROMIUM_COMMIT={INFO["HELIUM_CHROMIUM_COMMIT"]}
'''


class ReleaseGateTest(unittest.TestCase):
    """.github/scripts/publish.sh in a stand-in checkout (a commit that pins zelium, and the
    pinned versions without the network) with a stub of zelium's CI package that logs its calls,
    or passes them on to the real one (with --no-attestations: no gh here)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'checkout'
        (self.root / '.github/scripts').mkdir(parents=True)
        (self.root / 'scripts').mkdir()
        shutil.copy(ROOT / '.github/scripts/publish.sh', self.root / '.github/scripts')
        shutil.copy(ROOT / 'scripts/zelium-ci.sh', self.root / 'scripts')
        (self.root / '.github/scripts/pinned-versions.sh').write_text(PINNED)
        git = ['git', '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
               '-c', 'commit.gpgsign=false', '-C', str(self.root)]
        subprocess.run([*git, 'init', '-q'], check=True)
        subprocess.run([*git, 'update-index', '--add', '--cacheinfo',
                        f'160000,{INFO["ZELIUM_COMMIT"]},zelium'], check=True)
        subprocess.run([*git, 'commit', '-q', '-m', 'pin'], check=True)
        self.files = self.tmp / 'files'
        self.files.mkdir()
        self.sums = {}
        for arch in ('arm64', 'x64'):
            name = f'zelium_{TAG}_{arch}-macos.dmg'
            (self.files / name).write_bytes(f'disk image {arch}'.encode())
            self.sums[arch] = f'{hashlib.sha256(f"disk image {arch}".encode()).hexdigest()}  {name}'
        self.producer = self.tmp / 'producer.txt'
        self.producer.write_text('\n'.join(self.sums.values()) + '\n')
        package = self.tmp / 'stub'
        (package / 'zelium_ci').mkdir(parents=True)
        (package / 'zelium_ci/__main__.py').write_text(STUB)
        self.log = self.tmp / 'calls.jsonl'
        self.env = dict(os.environ, ARCHES='arm64 x64', PRODUCER_SUMS=str(self.producer),
                        GITHUB_RUN_ID='42', GITHUB_REPOSITORY='zeliumhq/zelium-macos',
                        GITHUB_REF='refs/heads/main', GITHUB_SHA='e' * 40,
                        RUNNER_TEMP=str(self.tmp), ZELIUM_CI=str(package),
                        STUB_LOG=str(self.log))
        for name in ('GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY', 'STUB_REAL'):
            self.env.pop(name, None)

    def publish(self, mode='gate', **env):
        return subprocess.run(['bash', str(self.root / '.github/scripts/publish.sh'), mode,
                               str(self.files)], env=dict(self.env, **env),
                              capture_output=True, text=True)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def sign(self, arches=('arm64', 'x64')):
        signatures = self.tmp / 'signatures'
        entries = []
        for arch in arches:
            name = f'zelium_{TAG}_{arch}-macos.dmg.asc'
            directory = signatures / f'zelium-signatures-{arch}'
            directory.mkdir(parents=True)
            (directory / name).write_bytes(f'signature of {arch}'.encode())
            manifest = f'{hashlib.sha256(f"signature of {arch}".encode()).hexdigest()}  {name}\n'
            entries.append(f'{arch}={hashlib.sha256(manifest.encode()).hexdigest()}')
        return {'SIGNATURES_DIR': str(signatures), 'SIGNATURES_SHA256': ' '.join(entries),
                'SIGNED': 'true'}

    def real(self):
        ci = ci_package()
        if ci is None:
            self.skipTest("zelium's CI package is not checked out (ZELIUM_CI)")
        self.env['STUB_REAL'] = str(Path(ci).resolve())

    def test_gate_calls(self):
        outcome = self.publish()
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        self.assertEqual(outcome.stdout.splitlines()[-1], f'tag={TAG}')
        calls = self.calls()
        self.assertEqual([call[:2] for call in calls],
                         [['artifact', 'verify-set'], ['release', 'tag'],
                          ['release', 'verify-packages']])
        gate = calls[2]
        for flag, value in (('--platform', 'macos'), ('--tag', TAG),
                            ('--signer-workflow', 'build-parts.yml'), ('--run-id', '42'),
                            ('--dir', str(self.files))):
            self.assertEqual(gate[gate.index(flag) + 1], value)
        self.assertEqual([gate[i + 1] for i, arg in enumerate(gate) if arg == '--arch'],
                         ['arm64', 'x64'])
        self.assertNotIn('--signed', gate)
        for arch in ('arm64', 'x64'):
            self.assertEqual((self.files / f'SHA256SUMS-{arch}.txt').read_text(),
                             self.sums[arch] + '\n')

    def test_gate_passes_the_real_verify_packages(self):
        # The file set the gate makes is the one zelium's `release verify-packages --platform
        # macos` wants: the images, their SHA256SUMS-<arch>.txt and, signed, their .asc.
        self.real()
        outcome = self.publish(**self.sign())
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        names = sorted(path.name for path in self.files.iterdir())
        self.assertEqual(names, sorted([f'SHA256SUMS-{a}.txt' for a in ('arm64', 'x64')]
                                       + [f'zelium_{TAG}_{a}-macos.dmg{s}'
                                          for a in ('arm64', 'x64') for s in ('', '.asc')]))
        # One architecture alone, unsigned, as well.
        for path in self.files.glob('SHA256SUMS-*'):
            path.unlink()
        for path in self.files.glob('*.asc'):
            path.unlink()
        (self.files / f'zelium_{TAG}_x64-macos.dmg').unlink()
        self.producer.write_text(self.sums['arm64'] + '\n')
        outcome = self.publish(ARCHES='arm64')
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)

    def test_gate_refuses_a_swapped_image(self):
        self.real()
        (self.files / f'zelium_{TAG}_x64-macos.dmg').write_bytes(b'something else')
        outcome = self.publish()
        self.assertEqual(outcome.returncode, 1)
        self.assertIn('not the ones the package jobs reported', outcome.stdout)

    def test_gate_refuses_another_helium_or_zelium(self):
        for old, new in (('0.23.4.1', '0.23.3.1'), ('1ba74191', '00000000')):
            with self.subTest(old=old):
                for path in list(self.files.iterdir()):
                    path.rename(path.with_name(path.name.replace(old, new)))
                self.producer.write_text('\n'.join(s.replace(old, new)
                                                   for s in self.sums.values()) + '\n')
                outcome = self.publish()
                self.assertEqual(outcome.returncode, 1, outcome.stdout)
                self.assertIn('not of the pinned Helium and zelium', outcome.stdout)
                for path in list(self.files.iterdir()):
                    path.rename(path.with_name(path.name.replace(new, old)))

    def test_gate_wants_one_image_per_architecture(self):
        self.producer.write_text(self.sums['arm64'] + '\n')
        outcome = self.publish()
        self.assertEqual(outcome.returncode, 1)
        self.assertIn('not one disk image per architecture', outcome.stdout)

    def test_gate_takes_only_the_reported_signatures(self):
        self.real()
        signatures = self.sign()
        extra = Path(signatures['SIGNATURES_DIR']) / 'zelium-signatures-arm64/extra.asc'
        extra.write_bytes(b'not signed by gpg_sign')
        outcome = self.publish(**signatures)
        self.assertEqual(outcome.returncode, 1, outcome.stdout)
        self.assertIn('zelium-signatures-arm64 is not the set its signing job reported',
                      outcome.stdout)
        for path in self.files.glob('SHA256SUMS-*'):
            path.unlink()
        outcome = self.publish(SIGNED='true')
        self.assertEqual(outcome.returncode, 1)
        self.assertIn('no signatures-sha256 for arm64', outcome.stdout)

    def test_release_publishes_after_the_gate(self):
        signatures = self.sign()
        self.assertEqual(self.publish(**signatures).returncode, 0)
        outcome = self.publish('release', PRERELEASE='true', **signatures)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        calls = self.calls()
        self.assertEqual([call[:2] for call in calls[-2:]],
                         [['release', 'notes'], ['release', 'publish']])
        publish = calls[-1]
        self.assertEqual(publish[publish.index('--tag') + 1], TAG)
        self.assertEqual(publish[publish.index('--anchor-run-id') + 1], '42')
        self.assertEqual(publish[publish.index('--prerelease') + 1], 'true')
        self.assertNotIn('--repo', publish)
        files = sorted(Path(p).name for p in publish[2:publish.index('--tag')])
        self.assertEqual(files, sorted(p.name for p in self.files.iterdir()))
        notes = (self.tmp / 'zelium-publish/release-notes.md').read_text()
        self.assertIn('not notarized', notes)
        self.assertIn('#build-cache-and-verifying-releases', notes)

    def test_release_needs_the_gate(self):
        for mode in ('release', 'dev'):
            with self.subTest(mode=mode):
                outcome = self.publish(mode)
                self.assertNotEqual(outcome.returncode, 0)
                self.assertIn('run the gate first', outcome.stdout + outcome.stderr)
                self.assertFalse([call for call in (self.calls() if self.log.exists() else [])
                                  if call[:2] == ['release', 'publish']])

    def test_dev_release_replaces_the_macos_files_of_zelium_dev(self):
        self.real()
        self.assertEqual(self.publish().returncode, 0)
        outcome = self.publish('dev', STUB_REAL='')
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        calls = self.calls()
        self.assertEqual([call[:2] for call in calls[-2:]],
                         [['release', 'dev-assets'], ['release', 'publish']])
        publish = calls[-1]
        for flag, value in (('--repo', 'zeliumhq/zelium'), ('--tag', 'dev'),
                            ('--existing', 'reuse'), ('--prune-prefix', 'zelium-dev-macos-')):
            self.assertEqual(publish[publish.index(flag) + 1], value)
        self.assertIn('--no-tag', publish)

    def test_dev_assets_of_the_real_package(self):
        ci = ci_package()
        if ci is None:
            self.skipTest("zelium's CI package is not checked out (ZELIUM_CI)")
        out = self.tmp / 'dev'
        outcome = subprocess.run([sys.executable, f'{ci}/zelium_ci', 'release', 'dev-assets',
                                  '--platform', 'macos', '--dir', str(self.files), '--out',
                                  str(out)], capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ['zelium-dev-macos-SHA256SUMS.txt', 'zelium-dev-macos-arm64.dmg',
                          'zelium-dev-macos-x64.dmg'])

    def test_tag_and_image_name_of_the_real_package(self):
        ci = ci_package()
        if ci is None:
            self.skipTest("zelium's CI package is not checked out (ZELIUM_CI)")
        outcome = subprocess.run([sys.executable, f'{ci}/zelium_ci', 'release', 'tag',
                                  '--platform', 'macos', '--version', INFO['HELIUM_VERSION'],
                                  '--zelium-sha', INFO['ZELIUM_COMMIT']],
                                 capture_output=True, text=True,
                                 env={k: v for k, v in os.environ.items() if k != 'GITHUB_OUTPUT'})
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(outcome.stdout.strip(), TAG)
        # The names the chain's gpg_sign and attest jobs accept.
        for arch in ('arm64', 'x64'):
            self.assertRegex(self.sums[arch],
                             r'^[0-9a-f]{64}  zelium_[A-Za-z0-9._+-]+-macos\.dmg$')


class SubmoduleTest(unittest.TestCase):
    def gitlink(self, path):
        outcome = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '--stage', '--', path],
                                 capture_output=True, text=True)
        match = re.match(r'^160000 ([0-9a-f]{40}) 0\t', outcome.stdout)
        if not match:
            self.skipTest(f'no git checkout with a gitlink {path}')
        return match[1]

    def test_submodules(self):
        text = (ROOT / '.gitmodules').read_text()
        for path, url in (('zelium', 'https://github.com/zeliumhq/zelium.git'),
                          ('helium-macos', 'https://github.com/imputnet/helium-macos.git')):
            with self.subTest(path=path):
                self.assertRegex(text, rf'\[submodule "{path}"\]\n\tpath = {path}\n\turl = '
                                       rf'{re.escape(url)}\n')
                self.gitlink(path)

    def test_checked_out_submodules_are_at_their_pins(self):
        for path in ('zelium', 'helium-macos'):
            pin = self.gitlink(path)
            outcome = subprocess.run(['git', '-C', str(ROOT / path), 'rev-parse', 'HEAD'],
                                     capture_output=True, text=True)
            if outcome.returncode != 0 or not (ROOT / path / '.git').exists():
                continue
            with self.subTest(path=path):
                self.assertEqual(outcome.stdout.strip(), pin)

    def test_zelium_and_helium_macos_are_on_the_same_helium_chromium(self):
        # fetch-sources.sh refuses a pair that differs; this finds it before a build does, when
        # the submodules' objects are here.
        zelium, macos = self.gitlink('zelium'), self.gitlink('helium-macos')

        def rev(repo, spec):
            outcome = subprocess.run(['git', '-C', str(ROOT / repo), 'rev-parse', '--verify',
                                      '--quiet', spec], capture_output=True, text=True)
            return outcome.stdout.strip() if outcome.returncode == 0 else None

        linux = rev('zelium', f'{zelium}:helium-linux')
        want = rev('zelium/helium-linux', f'{linux}:helium-chromium') if linux else None
        have = rev('helium-macos', f'{macos}:helium-chromium')
        if not (want and have):
            self.skipTest('the submodules (zelium, its helium-linux, helium-macos) are not here')
        self.assertEqual(want, have)


class LoaderTest(unittest.TestCase):
    def test_loader_takes_the_pinned_commit(self):
        text = (ACTIONS / 'zelium-ci/action.yml').read_text()
        self.assertIn('rev-parse HEAD:zelium', text)
        self.assertIn('sparse-checkout set --no-cone /ci/ /tools/reapi-trust-proxy/', text)
        self.assertIn('${RUNNER_TEMP}/zelium-ci', text)
        self.assertNotIn('uses:', text)

    def test_wrapper_needs_the_package(self):
        with tempfile.TemporaryDirectory() as empty:
            outcome = subprocess.run(['bash', str(ROOT / 'scripts/zelium-ci.sh'), '--help'],
                                     env=dict(os.environ, ZELIUM_CI=empty),
                                     capture_output=True, text=True)
            self.assertEqual(outcome.returncode, 2, outcome.stderr)

    def test_wrapper_runs_the_package(self):
        ci = ci_package()
        if ci is None:
            self.skipTest("zelium's CI package is not checked out (ZELIUM_CI)")
        outcome = subprocess.run(['bash', str(ROOT / 'scripts/zelium-ci.sh'), 'retry', '--',
                                  'true'], env=dict(os.environ, ZELIUM_CI=ci),
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)


if __name__ == '__main__':
    unittest.main()
