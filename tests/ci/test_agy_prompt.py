"""Offline tests for the @agy review workflow helpers. Run by `unittest discover -s tests/ci`."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / '.github/scripts/agy_prompt.py'
SPEC = importlib.util.spec_from_file_location('agy_prompt', SCRIPT)
agy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agy)
SHA = 'a' * 40


class CommandAndAuthorizationTests(unittest.TestCase):
    def test_command_must_start_a_line(self):
        self.assertTrue(agy.parse_command('@agy review', True)[0])
        self.assertFalse(agy.parse_command('please ask @agy review', True)[0])
        self.assertFalse(agy.parse_command('> quoted @agy review', True)[0])
        self.assertEqual(agy.parse_command('text\n  @AGY review focus on rbac', True), (True, None, 'focus on rbac'))

    def test_issue_comment_needs_pr_number(self):
        self.assertFalse(agy.parse_command('@agy review', False)[0])
        self.assertEqual(agy.parse_command('@agy review #12 check tests', False), (True, 12, 'check tests'))

    def test_focus_is_single_line_and_capped(self):
        ok, _, focus = agy.parse_command('@agy review ' + 'a;$(rm -rf /)`\t' * 200, True)
        self.assertTrue(ok)
        self.assertLessEqual(len(focus), 500)
        self.assertNotIn('\n', focus)
        self.assertNotIn('\t', focus)

    def test_authorization(self):
        self.assertTrue(agy.is_authorized('OWNER', 'User', 'a', ''))
        self.assertFalse(agy.is_authorized('NONE', 'User', 'a', ''))
        self.assertFalse(agy.is_authorized('NONE', 'Bot', 'x[bot]', ''))
        self.assertTrue(agy.is_authorized('NONE', 'Bot', 'X[bot]', 'x[bot],y[bot]'))
        self.assertFalse(agy.is_authorized('NONE', 'Bot', 'x[bot]', 'x*'))
        self.assertFalse(agy.is_authorized('OWNER', 'Organization', 'o', ''))

    def test_linked_issues(self):
        self.assertEqual(agy.linked_issues('Closes #4, fixes #9 and resolved: #4', 7), [4, 7, 9])


class HostileInputTests(unittest.TestCase):
    def test_long_whitespace_runs_parse_quickly(self):
        import time
        start = time.monotonic()
        agy.parse_command('@agy review' + '\t' * 200000 + 'x', True)
        agy.parse_command('@agy' + ' ' * 200000, True)
        agy.validate_review(SHA + '\n' + '- ' * 100000 + '\nVerdict: Accepted\n', SHA)
        self.assertLess(time.monotonic() - start, 2)

    def test_cli_paths_must_stay_inside_the_runner_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get('RUNNER_TEMP')
            os.environ['RUNNER_TEMP'] = tmp
            try:
                with self.assertRaises(SystemExit):
                    agy._read('/etc/passwd')
                with self.assertRaises(SystemExit):
                    agy._read(os.path.join(tmp, '..', '..', 'etc', 'passwd'))
                with self.assertRaises(SystemExit):
                    agy._write('/etc/agy-test', 'x')
                out = os.path.join(tmp, 'out.txt')
                os.environ['GITHUB_OUTPUT'] = out
                agy._write_outputs(a='1')
                self.assertEqual(Path(out).read_text(), 'a=1\n')
                os.environ['GITHUB_OUTPUT'] = '/etc/agy-output'
                with self.assertRaises(SystemExit):
                    agy._write_outputs(a='1')
            finally:
                os.environ.pop('GITHUB_OUTPUT', None)
                if old is None:
                    del os.environ['RUNNER_TEMP']
                else:
                    os.environ['RUNNER_TEMP'] = old


class PromptTests(unittest.TestCase):
    def test_template_placeholders_all_filled(self):
        tpl = (SCRIPT.parents[1] / 'agy/review-template.md').read_text()
        pr = {'number': 5, 'title': 't', 'body': 'b', 'head': {'sha': 'h' * 40}, 'base': {'sha': 'b' * 40}}
        with tempfile.TemporaryDirectory() as tmp:
            out = agy.build_prompt(tpl, 'o/r', pr, [{'number': 4, 'title': 'i', 'body': 'x'}], [], [], '', tmp + '/d')
        self.assertNotIn('{{', out)
        self.assertIn('h' * 40, out)
        self.assertIn('Verdict: Accepted', out)


class ReviewContractTests(unittest.TestCase):
    def good(self, verdict='Verdict: Changes required', body='1. P2 missing test'):
        return f'{SHA}\n\n{body}\n\n{verdict}\n'

    def test_valid_review_passes(self):
        self.assertEqual(agy.validate_review(self.good(), SHA), [])
        self.assertEqual(agy.validate_review(self.good('Verdict: Accepted', 'No findings. P1 findings: none'), SHA), [])

    def test_oversized_review_is_rejected_not_truncated(self):
        text = SHA + '\n' + 'x' * 61000 + '\nVerdict: Accepted\n'
        self.assertTrue(any('limit' in p for p in agy.validate_review(text, SHA)))

    def test_missing_or_duplicate_verdict_and_wrong_sha(self):
        self.assertTrue(agy.validate_review(f'{SHA}\nlooks fine\n', SHA))
        self.assertTrue(agy.validate_review(f'{SHA}\nVerdict: Accepted\nmore text\n', SHA))
        self.assertTrue(agy.validate_review(f'{SHA}\nVerdict: Accepted\nVerdict: Not accepted\n', SHA))
        self.assertTrue(agy.validate_review(self.good(), 'b' * 40))

    def test_accepted_with_open_p1_or_p2_is_rejected(self):
        for badge in ('**P1** injection', '- P2: missing test', '[P1] bug'):
            with self.subTest(badge=badge):
                self.assertTrue(agy.validate_review(self.good('Verdict: Accepted', badge), SHA))
        self.assertEqual(agy.validate_review(self.good('Verdict: Accepted', '- P3 style nit'), SHA), [])


class RunnerTests(unittest.TestCase):
    def test_prompt_is_one_argv_without_shell_evaluation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fake = tmp / 'agy'
            fake.write_text('#!/usr/bin/env bash\nprintf "%s" "$2" > "$OUT"\n[ "$1" = "-p" ] && [ "$#" = 2 ]\n')
            fake.chmod(0o755)
            evil = 'x; touch PWNED; $(touch PWNED2) `touch PWNED3` "quote" \'single\''
            prompt = tmp / 'prompt.txt'
            prompt.write_text(evil)
            env = dict(os.environ, PATH=f'{tmp}:{os.environ["PATH"]}', AGY_PROMPT_FILE=str(prompt), OUT=str(tmp / 'out'))
            subprocess.run([str(SCRIPT.parent / 'agy_run.sh')], cwd=tmp, env=env, check=True)
            self.assertEqual((tmp / 'out').read_text(), evil)
            self.assertEqual(list(tmp.glob('PWNED*')), [])


if __name__ == '__main__':
    unittest.main()
