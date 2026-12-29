#!/usr/bin/env python3
"""Read which T3 Code task belongs to a branch or agent session, and its state."""

import json
import os
import re
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys


def t3_home():
    return Path(os.environ.get('T3CODE_HOME', Path.home() / '.t3')) / 'userdata'


def t3_database():
    home = t3_home()
    return home / ('statev2.sqlite' if (home / 'statev2.sqlite').is_file() else 'state.sqlite')


def subagent_thread_ids(connection):
    """Tasks T3 delegated look like ordinary sessions in the native agent DB."""
    parents = {}
    excluded = set()
    for thread_id, raw in connection.execute(
            'SELECT thread_id, payload_json FROM orchestration_v2_projection_threads'):
        lineage = json.loads(raw).get('lineage') or {}
        parents[thread_id] = lineage.get('parentThreadId')
        if (lineage.get('relationshipToParent') == 'subagent'
                or thread_id.startswith('thread:delegated-task:')
                or (parents[thread_id] and lineage.get('relationshipToParent') != 'fork')):
            excluded.add(thread_id)
    # Include nested tasks and forks of subagents, not independent user forks.
    for thread_id in parents:
        seen = set()
        current = thread_id
        while current:
            if current in excluded or current in seen:
                excluded.update(seen)
                break
            seen.add(current)
            current = parents.get(current)
    return excluded


def subagent_session_ids(*, provider='codex'):
    database = t3_database()
    if database.name != 'statev2.sqlite':
        return []
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=1)) as connection:
        excluded = subagent_thread_ids(connection)
        sessions = set()
        for thread_id, raw in connection.execute('''
            SELECT thread_id, payload_json FROM orchestration_v2_projection_provider_threads
            WHERE provider = ? OR json_extract(payload_json, '$.driver') = ?
        ''', (provider, provider)):
            if thread_id in excluded:
                native = (json.loads(raw).get('nativeThreadRef') or {}).get('nativeId')
                if isinstance(native, str) and native:
                    sessions.add(native)
        return sorted(sessions)


def thread_title(session_id, *, provider='codex'):
    database = t3_database()
    if not database.is_file():
        return ''
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=1)) as connection:
        if database.name == 'statev2.sqlite':
            rows = connection.execute('''
                SELECT t.title FROM orchestration_v2_projection_provider_threads p
                JOIN orchestration_v2_projection_threads t ON t.thread_id = p.thread_id
                WHERE (p.provider = ? OR json_extract(p.payload_json, '$.driver') = ?)
                  AND json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?
                  AND t.active_provider_thread_id = p.provider_thread_id
                  AND t.deleted_at IS NULL
            ''', (provider, provider, session_id)).fetchall()
            if len(rows) == 1:
                return ' '.join((rows[0][0] or '').split())
            try:
                thread_id = matching_thread(connection, session_id, provider=provider)
            except RuntimeError:
                return ''
            title = connection.execute('SELECT title FROM orchestration_v2_projection_threads '
                                       'WHERE thread_id = ?', (thread_id,)).fetchone()[0]
            return ' '.join((title or '').split())
        rows = connection.execute('''
            SELECT t.title
            FROM provider_session_runtime r
            JOIN projection_threads t ON t.thread_id = r.thread_id
            WHERE r.provider_name = ?
              AND json_extract(r.resume_cursor_json, '$.threadId') = ?
              AND t.deleted_at IS NULL
        ''', (provider, session_id)).fetchall()
    if len(rows) != 1:
        return ''
    return ' '.join((rows[0][0] or '').split())


def matching_worktree_thread(connection, session_id):
    """Recover migrated T3 threads without trusting stale Codex branch metadata."""
    codex_home = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex'))
    database = codex_home / 'state_5.sqlite'
    if not database.is_file():
        return []
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=1)) as codex:
        row = codex.execute('SELECT cwd FROM threads WHERE id = ? '
                            'AND originator IN (\'T3 Code\', \'t3code_desktop\')',
                            (session_id,)).fetchone()
    if not row:
        return []
    cwd = row[0]
    def git(*args):
        result = subprocess.run(['git', '-C', cwd, *args], capture_output=True,
                                text=True, timeout=3)
        return result.stdout.strip() if result.returncode == 0 else ''
    origin = git('remote', 'get-url', 'origin')
    branch = git('branch', '--show-current')
    repository = re.search(r'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$', origin)
    if not repository or not branch:
        return []
    excluded = subagent_thread_ids(connection)
    rows = connection.execute('''
        SELECT t.thread_id
        FROM orchestration_v2_projection_threads t
        LEFT JOIN orchestration_v2_projection_provider_threads p
          ON p.provider_thread_id = t.active_provider_thread_id
        WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
          AND (json_extract(p.payload_json, '$.driver') = 'codex'
               OR (t.active_provider_thread_id IS NULL AND t.default_provider = 'codex'))
          AND json_extract(t.payload_json, '$.worktreePath') = ?
          AND json_extract(t.payload_json, '$.branch') = ?
          AND lower(json_extract(t.payload_json, '$.branchPullRequest.repository')) = ?
          AND json_extract(t.payload_json, '$.branchPullRequest.number') > 0
    ''', (cwd, branch, repository.group(1).lower())).fetchall()
    return [thread_id for thread_id, in rows if thread_id not in excluded]


def matching_thread(connection, session_id, *, provider='codex'):
    """The unarchived T3 v2 thread that runs the native session."""
    excluded = subagent_thread_ids(connection)
    threads = [thread_id for thread_id, in connection.execute('''
        SELECT t.thread_id
        FROM orchestration_v2_projection_provider_threads p
        JOIN orchestration_v2_projection_threads t ON t.thread_id = p.thread_id
        WHERE (p.provider = ? OR json_extract(p.payload_json, '$.driver') = ?)
          AND json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?
          AND t.active_provider_thread_id = p.provider_thread_id
          AND t.deleted_at IS NULL AND t.archived_at IS NULL
    ''', (provider, provider, session_id))]
    if any(thread_id in excluded for thread_id in threads):
        raise RuntimeError('The session belongs to a T3 subagent')
    if not threads and provider == 'codex':
        threads = matching_worktree_thread(connection, session_id)
    if len(threads) != 1:
        raise RuntimeError(f'Expected one active T3 v2 thread; found {len(threads)}')
    return threads[0]


def has_active_run(connection, thread_id):
    # T3's `waiting` is a completed provider turn awaiting checkpoint capture,
    # not agent execution, and so is PR-watch background work.
    # Held queued messages also wait for user action rather than executing.
    # A turn that ended while its subagents (and theirs) still work is busy too.
    return connection.execute('''
        WITH RECURSIVE tree(thread_id) AS (
          SELECT ?
          UNION
          SELECT s.child_thread_id FROM orchestration_v2_projection_subagents s
          JOIN tree ON s.thread_id = tree.thread_id
          WHERE s.child_thread_id IS NOT NULL
        )
        SELECT 1 FROM tree WHERE EXISTS (
          SELECT 1 FROM orchestration_v2_projection_runs r
          WHERE r.thread_id = tree.thread_id AND (
            r.status IN ('preparing', 'starting', 'running')
            OR (r.status = 'queued' AND json_extract(r.payload_json, '$.queueHeld') IS NOT 1)
          )
        ) OR EXISTS (
          SELECT 1 FROM orchestration_v2_projection_subagents s
          WHERE s.thread_id = tree.thread_id AND s.status = 'running'
        ) LIMIT 1
    ''', (thread_id,)).fetchone() is not None


def thread_state(session_id, *, provider='codex'):
    database = t3_database()
    if database.name != 'statev2.sqlite':
        raise RuntimeError('T3 v2 task state unavailable')
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=1)) as connection:
        active = has_active_run(connection, matching_thread(connection, session_id, provider=provider))
    return 'running' if active else 'idle'


def thread_owner(repo, branch):
    """Use the current T3 provider, not an old native session on the branch."""
    database = t3_database()
    if database.name != 'statev2.sqlite':
        return ''
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=1)) as connection:
        excluded = subagent_thread_ids(connection)
        rows = connection.execute('''
            SELECT t.thread_id, json_extract(p.payload_json, '$.driver'),
                   json_extract(t.payload_json, '$.worktreePath')
            FROM orchestration_v2_projection_threads t
            JOIN orchestration_v2_projection_provider_threads p
              ON t.active_provider_thread_id = p.provider_thread_id
            WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
              AND json_extract(t.payload_json, '$.branch') = ?
              AND json_extract(p.payload_json, '$.driver') IN ('codex', 'claudeAgent')
        ''', (branch,)).fetchall()
    matches = set()
    for thread_id, driver, cwd in rows:
        if thread_id in excluded or not cwd:
            continue
        origin = subprocess.run(['git', '-C', cwd, 'remote', 'get-url', 'origin'],
                                capture_output=True, text=True, timeout=3)
        repository = re.search(r'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$', origin.stdout.strip(), re.I)
        if origin.returncode or not repository or repository.group(1).lower() != repo.lower():
            continue
        live = subprocess.run(['git', '-C', cwd, 'branch', '--show-current'],
                              capture_output=True, text=True, timeout=3)
        if live.returncode == 0 and live.stdout.strip() == branch:
            matches.add(driver)
    return matches.pop() if len(matches) == 1 else ''


if __name__ == '__main__':
    try:
        provider = 'codex'
        if '--provider' in sys.argv:
            index = sys.argv.index('--provider')
            provider = sys.argv[index + 1]
            if provider not in ('codex', 'claudeAgent'):
                raise ValueError('Unsupported T3 provider')
            del sys.argv[index:index + 2]
        if sys.argv[1] == '--owner':
            print(thread_owner(sys.argv[2], sys.argv[3]))
        elif sys.argv[1] == '--subagent-sessions':
            print(json.dumps(subagent_session_ids(provider=provider)))
        elif sys.argv[1] == '--title':
            print(thread_title(sys.argv[2], provider=provider))
        elif sys.argv[1] == '--state':
            print(thread_state(sys.argv[2], provider=provider))
        else:
            raise ValueError(f'Unknown option {sys.argv[1]}')
    except (IndexError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'T3 task lookup failed: {error}', file=sys.stderr)
        sys.exit(1)
