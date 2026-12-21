#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The Python half of scripts/spike.sh: what bash can't do well on macOS.

    spike.py patches --tree SRC --patches DIR --log FILE
        applies every patch of DIR/series with GNU patch at --fuzz=0, a dry run first, and logs
        PASS or FAIL for each one instead of stopping at the first that fails
    spike.py branding --zelium DIR --tree SRC --report FILE [--platform-resources FILE]...
        what zelium's scripts/apply_branding.py would write into SRC, writing nothing
    spike.py graph --out-dir OUT [--graph JSONL] --report FILE --links FILE
        the build graph: steps by rule, compiles, roots, and the link edges of the app
    spike.py touched --zelium DIR --out-dir OUT --graph JSONL [--root TARGET]... --objs FILE
                     --report FILE
        the objects of the sources zelium's patches touch and its chromium/ directory adds that
        TARGET (chrome) needs; the others, of tests and tools, are listed as left out
    spike.py run --deadline EPOCH --log FILE [--args-file FILE] -- COMMAND...
        runs COMMAND with its output in FILE too, and stops its process group at EPOCH
    spike.py errors --log FILE --report FILE
        the failed steps and unique compiler errors of a build log
    spike.py built --out-dir OUT --objs FILE
        how many of the objects in FILE exist
    spike.py summary --out DIR
        summary.md of status.tsv and facts.tsv, also into the job summary

Results go into $SPIKE_OUT/status.tsv (step, result, seconds, note) and $SPIKE_OUT/facts.tsv.
"""

import argparse
import collections
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

SOURCE_SUFFIXES = ('.cc', '.c', '.cpp', '.mm', '.m')
# Compile rules of Chromium's Apple toolchain (build/toolchain/apple/toolchain.gni), with or
# without a toolchain prefix.
COMPILE_RULE = re.compile(r'(?:.*_)?(?:cc|cxx|cxx_module|objc|objcxx)')
LINK_RULE = re.compile(r'(?:.*_)?(?:link|solink|solink_module)')
# The link outputs worth reading in full: the app, its framework, helpers and chromedriver.
INTERESTING_LINK = re.compile(
    r'(?i)framework|helium|zelium|chromium|chromedriver|app_shim|app_mode|crashpad|helper|'
    r'(?:^|/)chrome(?:$|[^/]*$)')
BORING_LINK = re.compile(r'(?i)test|fuzz|benchmark|perftest|_unittests|_browsertests')
# `build OUTPUTS: RULE ...`: outputs escape a space or a colon with $.
EDGE = re.compile(r'build ((?:[^:$\n]|\$.)*): (\S+)')
ROOT_CANDIDATES = (('chrome', 'chromedriver'), ('chrome',), ('chrome/installer/mac',),
                   ('chrome/installer/mac:mac',))
MAX_VALUE = 6000


class SpikeError(RuntimeError):
    """A failure with a message for the log"""


def out_dir():
    path = Path(os.environ.get('SPIKE_OUT', 'spike-out'))
    path.mkdir(parents=True, exist_ok=True)
    return path


def record(step, result, seconds=0, note=''):
    """A row of status.tsv"""
    note = ' '.join(str(note).split())
    with open(out_dir() / 'status.tsv', 'a', encoding='utf-8') as file:
        file.write(f'{step}\t{result}\t{int(seconds)}\t{note}\n')


def fact(key, value):
    """A row of facts.tsv"""
    value = ' '.join(str(value).split())
    with open(out_dir() / 'facts.tsv', 'a', encoding='utf-8') as file:
        file.write(f'{key}\t{value}\n')


def read_series(patches_dir):
    """The patch names of a quilt series"""
    names = []
    for line in (Path(patches_dir) / 'series').read_text(encoding='utf-8').splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            names.append(line)
    return names


def touched_files(patch_path):
    """The tree paths a unified diff writes"""
    files = []
    for line in Path(patch_path).read_text(encoding='utf-8', errors='replace').splitlines():
        if line.startswith('+++ b/'):
            files.append(line[len('+++ b/'):].split('\t', 1)[0])
    return files


def indent(text, prefix='    '):
    return ''.join(prefix + line + '\n' for line in text.rstrip('\n').splitlines())


# patches


def gnu_patch():
    """The patch on PATH and its version line; SpikeError when it is not GNU patch"""
    found = shutil.which('patch')
    if not found:
        raise SpikeError('no patch on PATH')
    version = subprocess.run([found, '--version'], capture_output=True, text=True,
                             check=False).stdout.splitlines()
    first = version[0] if version else ''
    if 'GNU patch' not in first:
        raise SpikeError(f'{found} is not GNU patch ({first or "no version"})')
    return found, first


def cmd_patches(args):
    # Absolute: patch opens -i after it changes into -d.
    tree, patches_dir = Path(args.tree).resolve(), Path(args.patches).resolve()
    names = read_series(patches_dir)
    patch, version = gnu_patch()
    failed, offsets = [], []
    started = time.monotonic()
    with open(args.log, 'w', encoding='utf-8') as log:
        log.write(f'# {version} ({patch}): -p1 --forward --fuzz=0, a dry run before each patch.\n')
        log.write(f'# {len(names)} patches in {patches_dir.name}/series. A patch whose dry run '
                  'fails is left out, so the tree holds only whole patches.\n\n')
        for number, name in enumerate(names, 1):
            command = [patch, '-p1', '--forward', '--fuzz=0', '--no-backup-if-mismatch', '-d',
                       str(tree), '-i', str(patches_dir / name)]
            start = time.monotonic()
            result = subprocess.run(command + ['--dry-run'], capture_output=True, text=True,
                                    check=False)
            if result.returncode == 0:
                result = subprocess.run(command, capture_output=True, text=True, check=False)
            output = result.stdout + result.stderr
            ok = result.returncode == 0
            line = (f'{"PASS" if ok else "FAIL"} {number:3}/{len(names)} {name} '
                    f'({time.monotonic() - start:.1f} s)')
            print(line, flush=True)
            log.write(line + '\n')
            if not ok:
                failed.append(name)
                log.write(indent(output))
            else:
                moved = [text for text in output.splitlines() if 'offset' in text]
                if moved:
                    offsets.append(name)
                    log.write(indent('\n'.join(moved)))
        log.write(f'\n# {len(names) - len(failed)} of {len(names)} applied; '
                  f'{len(offsets)} with hunks at an offset.\n')
        for name in failed:
            log.write(f'# failed: {name}\n')
    (out_dir() / 'zelium-patches-failed.txt').write_text(''.join(f'{n}\n' for n in failed),
                                                         encoding='utf-8')
    fact('zelium-patches', f'{len(names) - len(failed)} of {len(names)} apply at --fuzz=0')
    if failed:
        fact('zelium-patches-failed', ', '.join(failed))
    record('zelium/patches', 'FAIL' if failed else 'PASS', time.monotonic() - started,
           f'{len(failed)} of {len(names)} failed' if failed else f'{len(names)} applied')
    return 1 if failed else 0


# branding


def resource_entries(path):
    """(source, target) pairs of a resources list: `source target` lines, # comments"""
    pairs = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            source, target = line.split()
            pairs.append((source, target))
    return pairs


def cmd_branding(args):
    zelium, tree = Path(args.zelium), Path(args.tree)
    branding = zelium / 'branding'
    entries = resource_entries(branding / 'resources.txt')
    counts = collections.Counter()
    lines = []
    for source, target in entries:
        data_path = branding / source
        path = tree / target
        if not data_path.is_file():
            state = 'no source in zelium'
        elif not path.parent.is_dir():
            state = 'NO DIRECTORY (apply_branding.py stops here)'
        elif not path.exists():
            state = 'new'
        elif path.read_bytes() == data_path.read_bytes():
            state = 'same'
        else:
            state = 'would replace'
        counts[state] += 1
        lines.append(f'{state:44} {target}')
    ours = {target for _, target in entries}
    with open(args.report, 'w', encoding='utf-8') as report:
        report.write(f'# zelium branding/resources.txt over {tree.name}: {len(entries)} files, '
                     'nothing written\n')
        for state, count in sorted(counts.items()):
            report.write(f'#   {count:3} {state}\n')
        report.write('\n' + '\n'.join(lines) + '\n')
        for listing in args.platform_resources:
            theirs = [target for _, target in resource_entries(listing)]
            left = [target for target in theirs if target not in ours]
            report.write(f'\n# {listing}: {len(theirs)} files, {len(left)} that zelium does not '
                         'replace (they keep Helium\'s logo)\n')
            report.write(''.join(f'{target}\n' for target in left))
    print(Path(args.report).read_text(encoding='utf-8'), end='')
    missing = counts['NO DIRECTORY (apply_branding.py stops here)'] + counts['no source in zelium']
    fact('branding', ', '.join(f'{count} {state}' for state, count in sorted(counts.items())))
    return 1 if missing else 0


# ninja files


def logical_lines(path):
    """The lines of a .ninja file, with $-continued lines joined"""
    with open(path, encoding='utf-8', errors='replace') as file:
        pending = ''
        for line in file:
            line = line.rstrip('\n')
            stripped = line.rstrip('$')
            if (len(line) - len(stripped)) % 2:
                pending += line[:-1]
                continue
            yield pending + line
            pending = ''
        if pending:
            yield pending


def split_paths(text):
    """The paths of a ninja path list, $-escapes undone, and the | and || separators kept"""
    paths, current, index = [], [], 0
    while index < len(text):
        char = text[index]
        if char == '$' and index + 1 < len(text):
            current.append(text[index + 1] if text[index + 1] in ' :$' else text[index:index + 2])
            index += 2
            continue
        if char == ' ':
            if current:
                paths.append(''.join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if current:
        paths.append(''.join(current))
    return paths


def ninja_files(out):
    """(toolchain, path) of each .ninja file under out: '' is the default toolchain"""
    out = Path(out)
    for directory, subdirs, files in os.walk(out):
        subdirs.sort()
        rel = Path(directory).relative_to(out)
        first = rel.parts[0] if rel.parts else ''
        toolchain = '' if first in ('', 'obj', 'gen') else first
        for name in sorted(files):
            if name.endswith('.ninja'):
                yield toolchain, Path(directory) / name


def edges(out):
    """(toolchain, file, outputs, rule, inputs text, the edge's indented lines)"""
    for toolchain, path in ninja_files(out):
        current = None
        for line in logical_lines(path):
            if current and line.startswith('  '):
                current[5].append(line)
                continue
            if current:
                yield tuple(current)
                current = None
            if not line.startswith('build '):
                continue
            match = EDGE.match(line)
            if not match:
                continue
            outputs = [p for p in split_paths(match.group(1)) if p != '|']
            current = [toolchain, path, outputs, match.group(2), line[match.end():], [line]]
        if current:
            yield tuple(current)


def toolchain_rules(path):
    """{rule: its indented lines} of a toolchain.ninja"""
    rules, current = {}, None
    if not Path(path).is_file():
        return rules
    for line in logical_lines(path):
        if line.startswith('rule '):
            current = line[len('rule '):].strip()
            rules[current] = []
        elif current and line.startswith('  '):
            rules[current].append(line.strip())
        else:
            current = None
    return rules


def clip(text, limit=MAX_VALUE):
    return text if len(text) <= limit else f'{text[:limit]} ... [{len(text) - limit} more chars]'


def report_ninja(out, report, links):
    """The ninja files' part of the graph report"""
    by_rule = collections.Counter()
    by_toolchain = collections.Counter()
    link_edges, detail = [], []
    for toolchain, path, outputs, rule, inputs, lines in edges(out):
        by_rule[(toolchain or 'default', rule)] += 1
        by_toolchain[toolchain or 'default'] += 1
        if not LINK_RULE.fullmatch(rule):
            continue
        rel = path.relative_to(out)
        link_edges.append(f'{toolchain or "default"}\t{rule}\t{rel}\t{" | ".join(outputs)}')
        if (not toolchain and any(INTERESTING_LINK.search(o) for o in outputs)
                and not any(BORING_LINK.search(o) for o in outputs)):
            detail.append((rel, rule, outputs, inputs, lines))
    with open(links, 'w', encoding='utf-8') as file:
        file.write('# toolchain, rule, .ninja file, outputs of every link edge\n')
        file.write(''.join(line + '\n' for line in sorted(link_edges)))

    report.write('## Edges in the .ninja files\n\n')
    for toolchain, count in sorted(by_toolchain.items()):
        report.write(f'{count:8} edges, toolchain {toolchain}\n')
    report.write('\nBy rule (toolchain, rule):\n')
    for (toolchain, rule), count in sorted(by_rule.items(), key=lambda item: -item[1]):
        report.write(f'{count:8} {toolchain} {rule}\n')
    report.write(f'\n{len(link_edges)} link edges in all (link-edges.txt).\n')

    rules = toolchain_rules(Path(out) / 'toolchain.ninja')
    report.write('\n## Rules of the default toolchain (toolchain.ninja)\n\n')
    report.write('All: ' + ' '.join(sorted(rules)) + '\n')
    for name in sorted(rules):
        if COMPILE_RULE.fullmatch(name) or LINK_RULE.fullmatch(name) or name in ('alink', 'stamp'):
            report.write(f'\nrule {name}\n')
            report.write(''.join(f'  {clip(line)}\n' for line in rules[name]))

    report.write(f'\n## Link edges of the app ({len(detail)}, default toolchain, tests left out)\n')
    report.write('\nThe first line as it is in the file (bytes that a link_edge pattern sees), '
                 'then the edge\'s variables.\n')
    for rel, rule, outputs, inputs, lines in detail[:80]:
        paths = split_paths(inputs)
        explicit = paths[:paths.index('|')] if '|' in paths else (
            paths[:paths.index('||')] if '||' in paths else paths)
        report.write(f'\n### {rule}: {" | ".join(outputs)}\n')
        report.write(f'file: {rel}\n')
        report.write(f'head: {lines[0][:600]}\n')
        report.write(f'explicit inputs: {len(explicit)}, all inputs: '
                     f'{len([p for p in paths if p not in ("|", "||")])}\n')
        report.write(''.join(f'  first input: {p}\n' for p in explicit[:5]))
        for line in lines[1:]:
            report.write(f'{clip(line)}\n')

    report.write('\n## Phony targets of the app in build.ninja\n\n')
    names = re.compile(r'build (chrome|chromedriver|chrome/installer/mac(?:\$:mac)?|'
                       r'(?:Helium|Zelium|Chromium)\.app): phony')
    build_ninja = Path(out) / 'build.ninja'
    if build_ninja.is_file():
        for line in logical_lines(build_ninja):
            if names.match(line):
                report.write(clip(line, 600) + '\n')


def graph_steps(path):
    """The steps of a siso query graph, one JSON object a line: None for a line that is not one"""
    with open(path, encoding='utf-8', errors='replace') as file:
        for line in file:
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except ValueError:
                yield None


def add_step(step, index, deps):
    """Adds a graph step's inputs to deps and its outputs to index (output -> the step)"""
    deps.append(tuple(
        sys.intern(name) for key in ('inputs', 'implicit_inputs', 'order_only_inputs')
        for name in (step.get(key) or ())))
    for output in [step.get('output', '')] + list(step.get('extra_outputs') or ()):
        if output:
            index[sys.intern(output)] = len(deps) - 1


def needed_steps(index, deps, roots):
    """The steps that building roots runs: every step an output of which they need"""
    seen, needed, stack = set(), set(), list(roots)
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        step = index.get(node)
        if step is not None and step not in needed:
            needed.add(step)
            stack.extend(dep for dep in deps[step] if dep not in seen)
    return needed


def read_graph(path, report):
    """The siso graph's part of the graph report"""
    rules = collections.Counter()
    heads = collections.Counter()
    samples = collections.defaultdict(list)
    # output -> index of its step; per step its inputs, and whether it is a compile
    index, deps, is_compiles = {}, [], []
    bad = compiles = 0
    for step in graph_steps(path):
        if step is None:
            bad += 1
            continue
        rule = step.get('rule', '')
        command = step.get('command') or ''
        head = command.split(' ', 1)[0]
        rules[rule] += 1
        heads[(rule, head)] += 1
        is_compile = bool(COMPILE_RULE.fullmatch(rule)) and 'clang' in head
        compiles += is_compile
        if (is_compile or LINK_RULE.fullmatch(rule)) and len(samples[rule]) < 2:
            samples[rule].append(command[:700])
        is_compiles.append(is_compile)
        add_step(step, index, deps)

    total = len(deps)
    report.write('\n## siso query graph\n\n')
    report.write(f'{total} steps ({bad} unreadable lines), {compiles} compiles '
                 '(a compile rule run by clang)\n\nBy rule:\n')
    for rule, count in rules.most_common():
        report.write(f'{count:8} {rule}\n')
    report.write('\nThe first word of the command, by rule (the 60 most common):\n')
    for (rule, head), count in heads.most_common(60):
        report.write(f'{count:8} {rule:20} {head}\n')
    report.write('\nSample commands:\n')
    for rule in sorted(samples):
        for command in samples[rule]:
            report.write(f'\n[{rule}] {command}\n')

    report.write('\nWhat the release targets need (warm-up shards split these compiles):\n')
    for roots in ROOT_CANDIDATES:
        missing = [root for root in roots if root not in index]
        if missing:
            report.write(f'  {" + ".join(roots)}: no step named {", ".join(missing)}\n')
            continue
        needed = needed_steps(index, deps, roots)
        report.write(f'  {" + ".join(roots)}: {len(needed)} steps, '
                     f'{sum(1 for step in needed if is_compiles[step])} compiles\n')
    fact('graph', f'{total} steps, {compiles} compiles')


def cmd_graph(args):
    out = Path(args.out_dir)
    with open(args.report, 'w', encoding='utf-8') as report:
        report.write(f'# Build graph of {out.name}\n\n')
        started = time.monotonic()
        report_ninja(out, report, args.links)
        report.write(f'\n(.ninja files read in {time.monotonic() - started:.0f} s)\n')
        if args.graph:
            started = time.monotonic()
            read_graph(args.graph, report)
            report.write(f'\n(siso graph read in {time.monotonic() - started:.0f} s)\n')
    print(Path(args.report).read_text(encoding='utf-8')[:20000])
    return 0


# touched objects


def touched_sources(zelium):
    """The source files zelium's patches write and its chromium/ directory adds"""
    zelium = Path(zelium)
    files = set()
    for name in read_series(zelium / 'patches'):
        files.update(touched_files(zelium / 'patches' / name))
    overlay = zelium / 'chromium'
    if overlay.is_dir():
        for path in overlay.rglob('*'):
            if path.is_file():
                files.add(path.relative_to(overlay).as_posix())
    return sorted(f for f in files if f.endswith(SOURCE_SUFFIXES))


def cmd_touched(args):
    out = Path(args.out_dir)
    sources = touched_sources(args.zelium)
    objects = collections.defaultdict(list)
    for toolchain, _, outputs, rule, inputs, _ in edges(out):
        if toolchain or not COMPILE_RULE.fullmatch(rule):
            continue
        paths = split_paths(inputs)
        if not paths:
            continue
        first = paths[0]
        if first.startswith('../../'):
            objects[first[len('../../'):]].extend(o for o in outputs if o.endswith('.o'))

    # Only the objects the roots need: the rest belong to tests, test support and tools, whose
    # inputs (chrome/test/data and others) Helium's pruning leaves out of the tree.
    index, deps = {}, []
    for step in graph_steps(args.graph):
        if step is not None:
            add_step(step, index, deps)
    wanted = args.root or ['chrome']
    missing = [root for root in wanted if root not in index]
    if missing:
        raise SpikeError(f'no step named {", ".join(missing)} in {args.graph}')
    needed = needed_steps(index, deps, wanted)
    del deps
    roots = ' + '.join(wanted)

    targets, left_out, unmatched = [], [], []
    with open(args.report, 'w', encoding='utf-8') as report:
        report.write(f'# {len(sources)} source files that zelium patches or adds, and their '
                     f'objects in the default toolchain. Compiled: the objects {roots} needs. '
                     f'Marked "left out": those it does not (siso query graph).\n\n')
        for source in sources:
            found = sorted(set(objects.get(source, ())))
            if not found:
                unmatched.append(source)
                continue
            report.write(f'{source}\n')
            for obj in found:
                step = index.get(obj)
                if step is not None and step in needed:
                    targets.append(obj)
                    report.write(f'    {obj}\n')
                else:
                    why = 'not in the graph' if step is None else f'not needed by {roots}'
                    left_out.append((obj, source, why))
                    report.write(f'    {obj}    (left out: {why})\n')
        report.write(f'\n# {len(left_out)} objects left out, not compiled\n')
        report.write(''.join(f'{obj}    {source}    ({why})\n' for obj, source, why in left_out))
        report.write(f'\n# {len(unmatched)} with no object in this build (another platform\'s, '
                     'or not built for this target)\n')
        report.write(''.join(f'{source}\n' for source in unmatched))
    targets = sorted(set(targets))
    Path(args.objs).write_text(''.join(f'{t}\n' for t in targets), encoding='utf-8')
    fact('touched', f'{len(sources)} sources, {len(sources) - len(unmatched)} with objects, '
         f'{len(targets)} objects {roots} needs, {len(left_out)} left out')
    print(f'{len(sources)} sources, {len(targets)} objects {roots} needs, {len(left_out)} left '
          f'out, {len(unmatched)} sources without one')
    return 0 if targets else 1


# run with a deadline


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop(pgid, log_line):
    """SIGINT to the process group, then SIGTERM, then SIGKILL, until none of it is left: a
    process that ignores SIGINT (as a non-interactive shell's background jobs do) still goes"""
    for sig, wait in ((signal.SIGINT, 90), (signal.SIGTERM, 30), (signal.SIGKILL, 10)):
        if not group_alive(pgid):
            return
        log_line(f'spike.py: deadline reached, sending {sig.name} to the build')
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        end = time.monotonic() + wait
        while time.monotonic() < end and group_alive(pgid):
            time.sleep(1)


def cmd_run(args):
    command = list(args.command)
    if command and command[0] == '--':
        command = command[1:]
    if not command:
        raise SpikeError('run: no command')
    if args.args_file:
        command += [line.strip() for line in
                    Path(args.args_file).read_text(encoding='utf-8').splitlines() if line.strip()]
    remaining = args.deadline - time.time()
    with open(args.log, 'ab') as log:
        lock = threading.Lock()

        def log_line(text):
            data = (text + '\n').encode()
            with lock:
                sys.stdout.buffer.write(data)
                sys.stdout.flush()
                log.write(data)
                log.flush()

        shown = ' '.join(command[:12]) + (f' ... ({len(command) - 12} more)' if len(command) > 12
                                          else '')
        log_line(f'spike.py: {shown}')
        log_line(f'spike.py: {remaining / 60:.0f} min until the deadline')
        if remaining < args.min_seconds:
            log_line('spike.py: not enough time left, not started')
            return 125
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)

        def pump():
            for data in iter(process.stdout.readline, b''):
                with lock:
                    sys.stdout.buffer.write(data)
                    sys.stdout.flush()
                    log.write(data)

        # The output is read on a thread of its own: a process of the build that outlives it and
        # keeps the pipe open can't hold up the deadline.
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = threading.Event()

        def on_deadline():
            timed_out.set()
            stop(process.pid, log_line)

        timer = threading.Timer(remaining, on_deadline)
        timer.daemon = True
        timer.start()
        code = process.wait()
        timer.cancel()
        if timed_out.is_set():
            timer.join()
        reader.join(timeout=60)
        if timed_out.is_set():
            log_line(f'spike.py: stopped at the deadline (exit {code})')
            return 124
        log_line(f'spike.py: exit {code}')
        return code


# build log


COMPILER_ERROR = re.compile(r'((?:\.\./\.\./)?[^\s:]+:\d+(?::\d+)?: (?:fatal )?error: .*)$')


def cmd_errors(args):
    text = Path(args.log).read_text(encoding='utf-8', errors='replace')
    failed, errors, other = [], collections.Counter(), collections.Counter()
    for line in text.splitlines():
        line = line.rstrip('\r')
        if line.startswith('FAILED:'):
            failed.append(line)
            continue
        match = COMPILER_ERROR.search(line)
        if match:
            errors[re.sub(r'^(?:\.\./\.\./)+', '', match.group(1))] += 1
        elif re.search(r'(?i)\berror\b', line) and not line.startswith('spike.py:'):
            other[line.strip()[:400]] += 1
    with open(args.report, 'w', encoding='utf-8') as report:
        report.write(f'# {len(failed)} failed steps, {len(errors)} distinct compiler errors\n')
        report.write('\n## Failed steps\n\n' + ''.join(f'{line}\n' for line in failed))
        report.write('\n## Compiler errors (count, error)\n\n')
        report.write(''.join(f'{count:4} {error}\n' for error, count in errors.most_common()))
        report.write('\n## Other lines that say error (first 200)\n\n')
        report.write(''.join(f'{count:4} {line}\n' for line, count in other.most_common(200)))
    fact('compile-errors', f'{len(failed)} failed steps, {len(errors)} distinct compiler errors')
    print(f'{len(failed)} failed steps, {len(errors)} distinct compiler errors')
    return 0


def cmd_built(args):
    out = Path(args.out_dir)
    objs = [line.strip() for line in Path(args.objs).read_text(encoding='utf-8').splitlines()
            if line.strip()]
    built = [obj for obj in objs if (out / obj).is_file()]
    missing = sorted(set(objs) - set(built))
    fact('compiled', f'{len(built)} of {len(objs)} objects')
    (out_dir() / 'compile-missing.txt').write_text(''.join(f'{o}\n' for o in missing),
                                                   encoding='utf-8')
    print(f'{len(built)} of {len(objs)} objects built')
    return 0


# summary


def read_tsv(path, columns):
    rows = []
    if Path(path).is_file():
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            parts = line.split('\t')
            rows.append(parts + [''] * (columns - len(parts)))
    return rows


def cmd_summary(args):
    out = Path(args.out)
    status = read_tsv(out / 'status.tsv', 4)
    facts = read_tsv(out / 'facts.tsv', 2)
    lines = ['# Spike A: a macOS build on a GitHub-hosted runner', '',
             '| Step | Result | Time | Note |', '|---|---|---:|---|']
    for step, result, seconds, note in status:
        minutes = f'{int(seconds) // 60}:{int(seconds) % 60:02d}' if seconds.isdigit() else ''
        lines.append(f'| {step} | {result} | {minutes} | {note.replace("|", "/")} |')
    lines += ['', '| Fact | Value |', '|---|---|']
    lines += [f'| {key} | {value.replace("|", "/")} |' for key, value in facts]
    errors = out / 'compile-errors.txt'
    if errors.is_file():
        head = errors.read_text(encoding='utf-8', errors='replace').splitlines()[:40]
        lines += ['', '## Compile errors (start of compile-errors.txt)', '', '```', *head, '```']
    text = '\n'.join(lines) + '\n'
    (out / 'summary.md').write_text(text, encoding='utf-8')
    print(text)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as file:
            file.write(text)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    commands = parser.add_subparsers(dest='command', required=True)

    p = commands.add_parser('patches')
    p.add_argument('--tree', required=True)
    p.add_argument('--patches', required=True)
    p.add_argument('--log', required=True)
    p.set_defaults(func=cmd_patches)

    p = commands.add_parser('branding')
    p.add_argument('--zelium', required=True)
    p.add_argument('--tree', required=True)
    p.add_argument('--report', required=True)
    p.add_argument('--platform-resources', action='append', default=[])
    p.set_defaults(func=cmd_branding)

    p = commands.add_parser('graph')
    p.add_argument('--out-dir', required=True)
    p.add_argument('--graph')
    p.add_argument('--report', required=True)
    p.add_argument('--links', required=True)
    p.set_defaults(func=cmd_graph)

    p = commands.add_parser('touched')
    p.add_argument('--zelium', required=True)
    p.add_argument('--out-dir', required=True)
    p.add_argument('--graph', required=True, help='siso query graph of OUT, as JSON lines')
    p.add_argument('--root', action='append', help='a target whose objects to compile '
                   '(again for more); chrome when none is given')
    p.add_argument('--objs', required=True)
    p.add_argument('--report', required=True)
    p.set_defaults(func=cmd_touched)

    p = commands.add_parser('run')
    p.add_argument('--deadline', type=float, required=True, help='seconds since the epoch')
    p.add_argument('--min-seconds', type=float, default=300)
    p.add_argument('--log', required=True)
    p.add_argument('--args-file')
    p.add_argument('command', nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_run)

    p = commands.add_parser('errors')
    p.add_argument('--log', required=True)
    p.add_argument('--report', required=True)
    p.set_defaults(func=cmd_errors)

    p = commands.add_parser('built')
    p.add_argument('--out-dir', required=True)
    p.add_argument('--objs', required=True)
    p.set_defaults(func=cmd_built)

    p = commands.add_parser('summary')
    p.add_argument('--out', required=True)
    p.set_defaults(func=cmd_summary)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SpikeError as error:
        print(f'spike.py {args.command}: error: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
