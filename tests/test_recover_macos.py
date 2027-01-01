"""Only retry a documented disconnect in a non-publishing build."""
import unittest

from scripts.recover_macos import recover


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.run = dict(path='.github/workflows/build.yml', event='workflow_dispatch',
                        head_branch='main', run_attempt=1, status='completed',
                        conclusion='failure', display_title='Check macOS arm64')
        self.jobs = []
        self.annotations = {}
        self.posts = []
        self.lost = 'The hosted runner lost communication with the server.'
        self.gate = 'Check the ThinLTO link'
        self.missing = ('linked with the restored cache 0123456789ab without a check '
                        'in this run that found it identical (no verdict)')

    def failed(self, name, message):
        job_id = len(self.jobs) + 1
        self.jobs.append(dict(name='Build arm64 (chained jobs) / ' + name, id=job_id,
                              conclusion='failure', labels=['macos-26-intel'],
                              steps=[dict(status='in_progress')]))
        self.annotations[job_id] = [dict(annotation_level='failure', message=message)]

    def api(self, path, method='GET'):
        if method == 'POST':
            self.posts.append(path)
        elif path == 'actions/runs/42':
            return self.run
        elif path == 'actions/runs/42/attempts/1/jobs?per_page=100':
            return dict(jobs=self.jobs, total_count=len(self.jobs))
        elif path.startswith('check-runs/'):
            return self.annotations[int(path.split('/')[1])]
        else:
            self.fail(path)

    def test_disconnect(self):
        self.failed('Build, part 7', self.lost)
        self.assertTrue(recover(42, 1, self.api))
        self.assertEqual(self.posts, ['actions/runs/42/rerun-failed-jobs'])

    def test_gate_requires_lost_relink_and_no_verdict(self):
        self.failed(self.gate, self.missing)
        self.assertFalse(recover(42, 1, self.api))
        self.failed('Link without the ThinLTO cache', self.lost)
        self.annotations[1].append(dict(annotation_level='failure',
                                        message='Process completed with exit code 1.'))
        self.assertTrue(recover(42, 1, self.api))
        self.annotations[1][0]['message'] = self.missing.replace('no verdict', 'differ')
        self.assertFalse(recover(42, 1, self.api))
        self.assertEqual(len(self.posts), 1)

    def test_other_errors_and_finished_steps(self):
        self.failed('Build, part 2', self.lost)
        self.jobs[0]['steps'][0]['status'] = 'completed'
        self.assertFalse(recover(42, 1, self.api))
        self.jobs[0]['steps'][0]['status'] = 'in_progress'
        self.failed('Package', 'error')
        self.assertFalse(recover(42, 1, self.api))
        self.jobs[1]['conclusion'] = 'cancelled'
        self.assertFalse(recover(42, 1, self.api))
        self.assertFalse(self.posts)

    def test_wrong_run_or_attempt(self):
        self.failed('Build, part 1', self.lost)
        original = self.run
        for change in (dict(event='pull_request'), dict(head_branch='other'),
                       dict(display_title='Build macOS release'), dict(run_attempt=2),
                       dict(status='in_progress'), dict(conclusion='cancelled')):
            self.run = dict(original, **change)
            self.assertFalse(recover(42, 1, self.api))
        self.assertFalse(recover(42, 4, self.api))
        self.assertFalse(self.posts)
