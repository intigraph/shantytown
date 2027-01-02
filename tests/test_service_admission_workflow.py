"""Execute the actual workflow shell with a synthetic gate, never a service."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(Path('/usr/bin/python3').is_file(), 'Linux controller workflow')
class WorkflowGateTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT/'.github/workflows/service-admission.yml').read_text()
        self.shell = textwrap.dedent(self.workflow.split('        run: |\n', 1)[1])
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.gate = self.root/'gate.py'
        self.gate.write_text('import json,os,sys\nprint(json.dumps(sys.argv[1:]))\n'
                             'raise SystemExit(int(os.environ.get("FIXTURE_EXIT", "0")))\n')

    def run_gate(self, **overrides):
        env = dict(os.environ, ADMISSION_GATE=str(self.gate), ADMISSION_REPO='example/project',
                   ADMISSION_GROUP='a'*40, ADMISSION_BASE='b'*40,
                   ADMISSION_REF='refs/heads/gh-readonly-queue/main/pr-1-'+'c'*40)
        env.update(overrides)
        return subprocess.run(['bash', '-c', self.shell], cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=10)

    def test_new_variable_wins_and_the_former_one_is_the_fallback(self):
        steps = yaml.safe_load(self.workflow)['jobs']['service-admission']['steps']
        notice, verify = steps
        new, old = 'vars.SERVICE_ADMISSION_GATE', 'vars.AEGIS_SERVICE_ADMISSION_GATE'
        self.assertEqual(verify['env']['ADMISSION_GATE'], '${{ ' + new + ' || ' + old + ' }}')
        self.assertNotIn('if', verify)
        self.assertEqual(notice['if'], f"{new} == '' && {old} != ''")
        said = subprocess.run(['bash', '-c', notice['run']], capture_output=True, text=True)
        self.assertEqual((said.returncode, said.stdout), (0,
            '::notice::AEGIS_SERVICE_ADMISSION_GATE is deprecated; set SERVICE_ADMISSION_GATE\n'))

    def test_path_checks_are_pinned(self):
        # These lines are the custody boundary. Renaming the variable must not
        # touch them; a deliberate change updates this text with its review.
        self.assertTrue(self.shell.startswith("""\
set -euo pipefail
case "$ADMISSION_GATE" in /*) ;; *) echo 'Trusted gate path missing' >&2; exit 1 ;; esac
test -f "$ADMISSION_GATE"
test ! -L "$ADMISSION_GATE"
/usr/bin/python3 -I "$ADMISSION_GATE" \\
"""), self.shell)

    def test_missing_relative_and_symlink_gate_refuse(self):
        link = self.root/'linked.py'; link.symlink_to(self.gate)
        for path in ('', 'gate.py', str(self.root/'missing.py'), str(link)):
            with self.subTest(path=path): self.assertNotEqual(self.run_gate(ADMISSION_GATE=path).returncode, 0)

    def test_gate_refusal_propagates_to_job_failure(self):
        result = self.run_gate(FIXTURE_EXIT='1')
        self.assertEqual(result.returncode, 1)

    def test_event_values_are_literal_arguments_never_shell_code(self):
        value = 'example/repo"; touch injected; #'
        result = self.run_gate(ADMISSION_REPO=value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[1], value)
        self.assertFalse((self.root/'injected').exists())

    def test_isolated_python_does_not_load_checkout_or_pythonpath_modules(self):
        (self.root/'json.py').write_text('raise RuntimeError("candidate module executed")\n')
        result = self.run_gate(PYTHONPATH=str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0], '--repo')
