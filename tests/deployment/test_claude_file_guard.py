"""Adversarial tests for .github/scripts/claude_file_guard.py (the model file-tool boundary)."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    'claude_file_guard', Path(__file__).resolve().parents[2] / '.github/scripts/claude_file_guard.py')
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class FileGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / 'pr'
        (self.root / 'src').mkdir(parents=True)
        (self.root / '.git').mkdir()
        (self.root / '.github/workflows').mkdir(parents=True)
        (self.root / 'src/a.py').write_text('x')
        (base / 'secret').write_text('token')
        self._symlinks = False
        try:
            os.symlink(base / 'secret', self.root / 'src/link')
            os.symlink(base, self.root / 'src/dirlink')
            self._symlinks = True
        except (OSError, NotImplementedError):
            self._symlinks = False

    def ok(self, tool, cwd=None, **args):
        event = {'tool_name': tool, 'tool_input': args, 'cwd': str(cwd or self.root)}
        return guard.allowed(event, self.root)

    def test_relative_paths_resolve_against_event_cwd(self):
        # The action starts Claude at the workspace root, which contains ./pr.
        ws = self.root.parent
        self.assertFalse(self.ok('Grep', cwd=ws, pattern='.', path='.'))
        self.assertFalse(self.ok('Read', cwd=ws, file_path='secret'))
        self.assertFalse(self.ok('Read', cwd=ws, file_path='src/a.py'))
        self.assertFalse(self.ok('Glob', cwd=ws, pattern='*', path='.'))
        self.assertTrue(self.ok('Read', cwd=ws, file_path='pr/src/a.py'))
        self.assertTrue(self.ok('Grep', cwd=ws, pattern='x', path='pr/src'))

    def test_relative_paths_need_a_valid_cwd(self):
        for event_cwd in (None, '', 'relative/dir', 5):
            event = {'tool_name': 'Read', 'tool_input': {'file_path': 'src/a.py'}, 'cwd': event_cwd}
            self.assertFalse(guard.allowed(event, self.root), event_cwd)
        event = {'tool_name': 'Read', 'tool_input': {'file_path': 'src/a.py'}}
        self.assertFalse(guard.allowed(event, self.root))
        absolute = {'tool_name': 'Read', 'tool_input': {'file_path': str(self.root / 'src/a.py')}}
        self.assertTrue(guard.allowed(absolute, self.root))

    def test_happy_paths(self):
        self.assertTrue(self.ok('Read', file_path=str(self.root / 'src/a.py')))
        self.assertTrue(self.ok('Read', file_path='src/a.py'))
        self.assertTrue(self.ok('Write', file_path=str(self.root / 'src/new.py'), content='y'))
        self.assertTrue(self.ok('Edit', file_path='src/a.py', old_string='x', new_string='z'))
        self.assertTrue(self.ok('Glob', pattern='**/*.py', path=str(self.root)))
        self.assertTrue(self.ok('Grep', pattern='x', path=str(self.root / 'src')))

    def test_outside_root_and_traversal(self):
        for p in ('/etc/passwd', '/proc/self/environ', '../secret', 'src/../../secret',
                  str(self.root.parent / 'secret'), '/home/runner/.config/gh/hosts.yml'):
            for tool in ('Read', 'Write'):
                self.assertFalse(self.ok(tool, file_path=p), (tool, p))

    def test_symlink_escape(self):
        if not self._symlinks:
            self.skipTest('symlinks unavailable on this platform')
        self.assertFalse(self.ok('Read', file_path='src/link'))
        self.assertFalse(self.ok('Write', file_path='src/link', content='y'))
        self.assertFalse(self.ok('Read', file_path='src/dirlink/secret'))
        self.assertFalse(self.ok('Write', file_path='src/dirlink/new', content='y'))
        self.assertFalse(self.ok('Grep', pattern='t', path='src/dirlink'))

    def test_protected_paths(self):
        for p in ('.git/config', '.claude/settings.json', '.mcp.json', 'a/.git/HEAD'):
            self.assertFalse(self.ok('Read', file_path=p), p)
        for p in ('.github/workflows/x.yml', 'CLAUDE.md', 'sub/claude.md'):
            self.assertFalse(self.ok('Write', file_path=p, content='y'), p)
        self.assertTrue(self.ok('Read', file_path='.github/workflows'.rstrip('/') + '/../src/a.py') is True)

    def test_agents_md_is_write_protected_consistent_with_publisher(self):
        # AGENTS.md (root and nested, all case variants) must be denied for Write, exactly like
        # PROTECTED_NAMES in claude_publish.py. Reading remains allowed.
        for p in ('AGENTS.md', 'agents.md', 'Agents.MD', 'sub/AGENTS.md', 'nested/Agents.md',
                  'CLAUDE.md', 'sub/Claude.MD', 'CLAUDE.local.md', 'nested/claude.LOCAL.md'):
            with self.subTest(path=p):
                self.assertFalse(self.ok('Write', file_path=p, content='injected policy\n'), p)
                self.assertTrue(self.ok('Read', file_path=p), p)

    def test_symlink_at_agents_md_is_write_protected(self):
        if not self._symlinks:
            self.skipTest('symlinks unavailable on this platform')
        # A symlink placed at a protected AGENTS.md path is a traversal vector: denied for Write.
        os.symlink(str(self.root / 'src/a.py'), self.root / 'AGENTS.md')
        self.assertFalse(self.ok('Write', file_path='AGENTS.md', content='y\n'))
        # Every protected name is denied both as the requested link name and as the link's target.
        for i, name in enumerate(('AGENTS.md', 'Claude.md', 'CLAUDE.local.md')):
            with self.subTest(name=name):
                folder = self.root / f'links{i}'
                folder.mkdir()
                os.symlink(self.root / 'src/a.py', folder / name)
                (folder / 'real').mkdir()
                (folder / 'real' / name).write_text('x')
                os.symlink(folder / 'real' / name, folder / 'alias.md')
                for link in (f'links{i}/{name}', f'links{i}/alias.md'):
                    self.assertFalse(self.ok('Write', file_path=link, content='y\n'), link)
                    self.assertFalse(self.ok('Edit', file_path=link, old_string='x', new_string='y'), link)
                    self.assertTrue(self.ok('Read', file_path=link), link)
        # Canonicalizing the symlink target also denies reads/writes that escape the root.
        self.assertFalse(self.ok('Read', file_path='src/link'))
        self.assertFalse(self.ok('Write', file_path='src/link', content='y\n'))

    def test_glob_grep_need_explicit_safe_path(self):
        self.assertFalse(self.ok('Glob', pattern='**/*'))
        self.assertFalse(self.ok('Grep', pattern='x'))
        self.assertFalse(self.ok('Glob', pattern='/etc/*', path=str(self.root)))
        self.assertFalse(self.ok('Glob', pattern='../*', path=str(self.root)))
        self.assertFalse(self.ok('Grep', pattern='x', path='/', glob='*'))
        self.assertFalse(self.ok('Grep', pattern='x', path=str(self.root), glob='../*'))

    def test_unknown_tools_args_and_malformed_events(self):
        self.assertFalse(self.ok('Bash', command='env'))
        self.assertFalse(self.ok('WebFetch', url='http://x'))
        self.assertFalse(self.ok('Read', file_path='src/a.py', extra=1))
        self.assertFalse(self.ok('Read', file_path='src/a\x00.py'))
        self.assertFalse(self.ok('Read', file_path=''))
        self.assertFalse(self.ok('Read', file_path=['src/a.py']))
        for bad in (None, [], 'x', {}, {'tool_name': 'Read'}, {'tool_name': 'Read', 'tool_input': 'x'},
                    {'tool_name': 'Read', 'tool_input': {'file_path': 'src/a.py'},
                     'hook_event_name': 'PostToolUse'}):
            self.assertFalse(guard.allowed(bad, self.root))


if __name__ == '__main__':
    unittest.main()
