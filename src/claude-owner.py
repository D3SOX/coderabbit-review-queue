#!/usr/bin/env python3
"""Print "claude" if a live Claude Code session works on a repository's branch."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys


def claude_home():
    return Path(os.environ.get('CLAUDE_CONFIG_DIR', os.environ.get('CLAUDE_HOME', Path.home() / '.claude')))


def live_cwds():
    """Working directories of the Claude Code processes that still run."""
    for metadata in (claude_home() / 'sessions').glob('[0-9]*.json'):
        try:
            entry = json.loads(metadata.read_text())
            # The start time tells a reused PID from the session's own process.
            stat = Path(f"/proc/{entry['pid']}/stat").read_text()
            if stat.rpartition(')')[2].split()[19] == entry['procStart'] and isinstance(entry['cwd'], str):
                yield entry['cwd']
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue


def session_owner(repo, branch):
    for cwd in live_cwds():
        try:
            origin = subprocess.run(['git', '-C', cwd, 'remote', 'get-url', 'origin'],
                                    capture_output=True, text=True, timeout=3)
            repository = re.search(r'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$', origin.stdout.strip(), re.I)
            if origin.returncode or not repository or repository.group(1).lower() != repo.lower():
                continue
            current = subprocess.run(['git', '-C', cwd, 'branch', '--show-current'],
                                     capture_output=True, text=True, timeout=3)
            if current.returncode == 0 and current.stdout.strip() == branch:
                return 'claude'
        except (OSError, subprocess.SubprocessError):
            continue
    return ''


if __name__ == '__main__':
    print(session_owner(sys.argv[1], sys.argv[2]))
