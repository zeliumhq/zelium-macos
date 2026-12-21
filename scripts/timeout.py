#!/usr/bin/env python3
"""GNU timeout's part that the build needs, for macOS, which has no timeout(1):

    timeout.py [-k KILL_AFTER] [-s SIGNAL] DURATION COMMAND [ARG...]

runs COMMAND in a process group of its own, and once DURATION seconds have passed sends SIGNAL
(INT, TERM or HUP; default TERM) to the whole group, which lets siso stop and save its state;
KILL_AFTER seconds after that (0, the default: never), KILL. A TERM, INT or HUP that this process
gets goes on to the group as well. Exit status: COMMAND's; 124 when DURATION ran out and COMMAND
then exited; 137 when it had to be killed; 128 + N for a COMMAND that a signal N ended; 125 for a
usage error, 126 or 127 when COMMAND cannot be run, as GNU timeout's.
"""

import os
import signal
import subprocess
import sys
import time

SIGNALS = {'INT': signal.SIGINT, 'TERM': signal.SIGTERM, 'HUP': signal.SIGHUP}


def usage(message):
    print(f'timeout.py: {message}\n\n{__doc__.strip()}', file=sys.stderr)
    return 125


def seconds(text):
    """5, 5s, 5m or 5h as seconds"""
    units = {'s': 1, 'm': 60, 'h': 3600}
    text = str(text).strip()
    scale = units.get(text[-1:], None)
    value = float(text[:-1] if scale else text)
    if value < 0:
        raise ValueError(text)
    return value * (scale or 1)


def signal_group(pgid, signum):
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def main(argv):
    kill_after, signum = 0.0, signal.SIGTERM
    while argv and argv[0].startswith('-') and argv[0] != '--':
        option = argv.pop(0)
        if option in ('-k', '-s') and argv:
            value = argv.pop(0)
        elif option.startswith(('-k', '-s')) and len(option) > 2:
            option, value = option[:2], option[2:]
        else:
            return usage(f'unknown option {option}')
        try:
            if option == '-k':
                kill_after = seconds(value)
            else:
                signum = SIGNALS[value.upper().removeprefix('SIG')]
        except (ValueError, KeyError):
            return usage(f'bad value {value!r} for {option}')
    if argv and argv[0] == '--':
        argv.pop(0)
    if len(argv) < 2:
        return usage('DURATION and COMMAND are needed')
    try:
        duration = seconds(argv[0])
    except ValueError:
        return usage(f'bad duration {argv[0]!r}')
    command = argv[1:]

    try:
        child = subprocess.Popen(command, start_new_session=True)
    except FileNotFoundError:
        print(f'timeout.py: {command[0]}: not found', file=sys.stderr)
        return 127
    except OSError as error:
        print(f'timeout.py: {command[0]}: {error}', file=sys.stderr)
        return 126

    def forward(received, _frame):
        signal_group(child.pid, received)

    for name in ('INT', 'TERM', 'HUP'):
        signal.signal(SIGNALS[name], forward)

    deadline = time.monotonic() + duration
    timed_out = killed = False
    while True:
        try:
            if deadline == float('inf'):
                code = child.wait()
            else:
                code = child.wait(timeout=max(0.0, deadline - time.monotonic()))
            break
        except subprocess.TimeoutExpired:
            if not timed_out:
                timed_out = True
                print(f'timeout.py: {duration:g} s passed; sending {signal.Signals(signum).name} '
                      'to the build', file=sys.stderr, flush=True)
                signal_group(child.pid, signum)
                if not kill_after:
                    deadline = float('inf')
                    continue
                deadline = time.monotonic() + kill_after
            else:
                killed = True
                print(f'timeout.py: still running {kill_after:g} s later; killing it',
                      file=sys.stderr, flush=True)
                signal_group(child.pid, signal.SIGKILL)
                deadline = float('inf')
    # Whatever the group left running.
    signal_group(child.pid, signal.SIGKILL)
    if killed:
        return 137
    if timed_out:
        return 124
    return 128 - code if code < 0 else code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
