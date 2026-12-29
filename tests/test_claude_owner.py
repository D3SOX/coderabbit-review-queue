import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'src/claude-owner.py'
SPEC = importlib.util.spec_from_file_location('claude_owner', SCRIPT)
claude_owner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(claude_owner)


class ClaudeOwnerTests(unittest.TestCase):
    def test_owner_needs_a_live_session_on_the_repository_and_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / 'worktree'
            subprocess.run(['git', 'init', '-q', '-b', 'pr-branch', str(worktree)], check=True)
            subprocess.run(['git', '-C', str(worktree), 'remote', 'add', 'origin',
                            'git@github.com:Example/Repo.git'], check=True)
            sessions = root / 'sessions'
            sessions.mkdir()
            start = Path('/proc/self/stat').read_text().rpartition(')')[2].split()[19]
            metadata = sessions / f'{os.getpid()}.json'
            entry = {'pid': os.getpid(), 'procStart': start, 'cwd': str(worktree)}
            metadata.write_text(json.dumps(entry))
            with patch.object(claude_owner, 'claude_home', return_value=root):
                self.assertEqual(claude_owner.session_owner('EXAMPLE/REPO', 'pr-branch'), 'claude')
                self.assertEqual(claude_owner.session_owner('other/repo', 'pr-branch'), '')
                self.assertEqual(claude_owner.session_owner('example/repo', 'other-branch'), '')
                # The PID now belongs to another process.
                metadata.write_text(json.dumps({**entry, 'procStart': '1'}))
                self.assertEqual(claude_owner.session_owner('example/repo', 'pr-branch'), '')


if __name__ == '__main__':
    unittest.main()
