"""Retry a lost hosted runner, never a build error or a ThinLTO mismatch."""
import json
import os
import re
import subprocess


def api(path, method='GET'):
    repo = os.environ['GITHUB_REPOSITORY']
    result = subprocess.check_output(['gh', 'api', '--method', method, f'repos/{repo}/{path}'])
    return json.loads(result) if result else None


def disconnected(jobs, arch, read=api):
    prefix = f'Build {arch} (chained jobs) / '
    relink = 'Link without the ThinLTO cache'
    lost = None
    gate = False
    for job in jobs:
        if job['conclusion'] in ('success', 'skipped'):
            continue
        if job['conclusion'] != 'failure' or not job['name'].startswith(prefix):
            return False
        name = job['name'][len(prefix):]
        annotations = read(f"check-runs/{int(job['id'])}/annotations?per_page=100")
        errors = [a['message'] for a in annotations if a['annotation_level'] == 'failure']
        if name == 'Check the ThinLTO link':
            # A disconnected relink leaves no verdict, which also fails the release gate.
            errors = [msg for msg in errors if msg != 'Process completed with exit code 1.']
            if gate or len(errors) != 1 or not re.fullmatch(
                    r'linked with the restored cache [a-f0-9]{12} without a check in this '
                    r'run that found it identical \(no verdict\)', errors[0]):
                return False
            gate = True
            continue
        if lost or not (name == relink or re.fullmatch(r'Build, part [1-9][0-9]*', name)):
            return False
        if (job['labels'] not in (['macos-26-intel'], ['macos-26']) or
                not any(s['status'] == 'in_progress' for s in job['steps']) or
                len(errors) != 1 or not errors[0].startswith(
                    'The hosted runner lost communication with the server.')):
            return False
        lost = name
    return lost is not None and (not gate or lost == relink)


def recover(run_id, attempt, request=api):
    if not 1 <= attempt < 4:
        return False
    base = f'actions/runs/{run_id}'
    run = request(base)
    if (run['path'] != '.github/workflows/build.yml' or run['event'] != 'workflow_dispatch'
            or run['head_branch'] != 'main' or run['run_attempt'] != attempt
            or run['status'] != 'completed' or run['conclusion'] != 'failure'
            or run['display_title'] not in ('Check macOS arm64', 'Check macOS x64')):
        return False
    page = request(f'{base}/attempts/{attempt}/jobs?per_page=100')
    if len(page['jobs']) != page['total_count']:
        return False
    if not disconnected(page['jobs'], run['display_title'].split()[-1], request):
        return False
    fresh = request(base)
    if (fresh['run_attempt'] != attempt or fresh['status'] != 'completed'
            or fresh['conclusion'] != 'failure'):
        return False
    request(f'{base}/rerun-failed-jobs', 'POST')
    return True


if __name__ == '__main__':
    retried = recover(int(os.environ['RUN_ID']), int(os.environ['ATTEMPT']))
    print('Requested a retry of failed jobs.' if retried else 'No retry requested.')
