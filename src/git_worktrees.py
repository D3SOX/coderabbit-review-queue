# SPDX-License-Identifier: GPL-3.0-or-later

"""The live branch and head of a repository's local checkouts.

Agent histories name thousands of worktrees. Most of them are gone, and the
rest belong to a few repositories, so ask git once per repository.
"""

import os
import re
import subprocess


def git(cwd, *args):
    # One answer counts for a whole repository, so give a busy machine time.
    try:
        result = subprocess.run(['git', '-C', cwd, *args], capture_output=True,
                                text=True, errors='replace', timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ''
    return result.stdout.strip() if result.returncode == 0 else ''


class Worktrees:
    def __init__(self, repo):
        self.repo = repo.lower()
        self.checkouts = {}

    def current(self, cwd):
        """The live (branch, head) of a checkout of the repository, else None."""
        root = checkout_root(cwd)
        if root is None:
            return None
        if root not in self.checkouts:
            self.load(root)
        return self.checkouts[root]

    def load(self, root):
        # Worktrees share their repository's remotes.
        origin = git(root, 'remote', 'get-url', 'origin')
        match = re.search(r'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$', origin, re.I)
        ours = match is not None and match.group(1).lower() == self.repo
        for entry in git(root, 'worktree', 'list', '--porcelain').split('\n\n'):
            fields = dict(line.partition(' ')[::2] for line in entry.splitlines())
            if 'worktree' in fields:
                self.checkouts.setdefault(os.path.realpath(fields['worktree']), (
                    fields.get('branch', '').removeprefix('refs/heads/'), fields.get('HEAD', ''),
                ) if ours else None)
        # Git lists a moved worktree or a submodule under another path.
        if root not in self.checkouts:
            self.checkouts[root] = (
                git(root, 'branch', '--show-current'), git(root, 'rev-parse', 'HEAD'),
            ) if ours else None


def checkout_root(cwd):
    """The checkout that contains the directory, or None if either is gone."""
    if not os.path.isdir(cwd):
        return None
    path = os.path.realpath(cwd)
    while not os.path.exists(os.path.join(path, '.git')):
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    return path
