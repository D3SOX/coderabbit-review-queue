from datetime import datetime, timedelta, timezone
import json
import shlex
import shutil
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'src/coderabbit-review-queue'


class QueueTests(unittest.TestCase):
    def test_completed_coderabbit_check_run_releases_review_wait(self):
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[{"name":"CodeRabbit","app":{"slug":"coderabbitai"},"status":"completed","conclusion":"success","started_at":"2026-10-27T11:04:37Z","completed_at":"2026-10-27T11:11:18Z","output":{"title":"Finished","summary":"Result: Success - Review completed"}}]}' ;;
    *'/reviews?'*) echo '[[{"user":{"login":"coderabbitai[bot]"},"commit_id":"head","submitted_at":"2026-10-27T11:11:10Z","state":"CHANGES_REQUESTED","body":"Actionable comments posted: 4"}]]' ;;
    *'/comments?'*) echo '[[{"user":{"login":"coderabbitai[bot]"},"created_at":"2026-10-27T11:04:11Z","updated_at":"2026-10-27T11:11:19Z","body":"Action performed: Review finished."}]]' ;;
    *) return 99 ;;
  esac
}
set -T
trap 'case "$BASH_COMMAND" in sleep\ *) echo "Still waiting after the review check completed" >&2; exit 97 ;; esac' DEBUG
wait_for_review_completion 2434 2026-10-27T11:04:04Z head Title
[[ -s $review_completion_file ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('CodeRabbit finished PR #2434.', result.stdout)

    def test_queue_review_request_with_footer_is_guarded_against_duplicates(self):
        result = self.run_shell(r'''
gh() {
  jq -nc --arg body "@coderabbitai review"$'\n\n'"$queue_comment_footer" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '[[{user: {login: "D3SOX"}, created_at: $at, updated_at: $at, body: $body}]]'
}
(( $(recent_review_request_expiry 1 head) > $(date -u +%s) ))
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_finished_queue_request_does_not_guard_a_new_head(self):
        # OpenTubeX#3979 got a new head right after its review was cancelled,
        # but the queue's request for the old head still held the whole queue.
        for footer, last_head, cleared, guarded in [
            (True, 'old', False, False), (True, 'new', True, False),
            (True, 'new', False, True), (False, 'old', True, True),
        ]:
            with self.subTest(footer=footer, last_head=last_head, cleared=cleared):
                result = self.run_shell(rf'''
gh() {{
  body="@coderabbitai review"
  {'body+=$' + "'\\n\\n'" + '"$queue_comment_footer"' if footer else ':'}
  jq -nc --arg body "$body" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '[[{{user: {{login: "D3SOX"}}, created_at: $at, updated_at: $at, body: $body}}]]'
}}
mkdir -p "$state_root"
printf '1\t{last_head}\t%s\n' "$(date -u +%s)" >"$review_requests_file"
{f'clear_review_request 1 {last_head}' if cleared else ':'}
(( $(recent_review_request_expiry 1 new) > $(date -u +%s) )) && echo guarded || echo free
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.split()[-1], 'guarded' if guarded else 'free')

    def test_github_get_revalidates_with_etag(self):
        result = self.run_shell(r'''
gh() {
  printf '%s\n' "$*" >>"$state_root/calls"
  if [[ $* == *'If-None-Match: "v1"'* ]]; then
    printf 'HTTP/2.0 304 Not Modified\r\nEtag: "v1"\r\n\r\n'
    return 1
  fi
  printf 'HTTP/2.0 200 OK\r\nEtag: "v1"\r\n\r\n[{"id":1}]\n'
}
github_get --slurp repos/example/repo/issues/1/comments
github_get --slurp repos/example/repo/issues/1/comments
rg -c 'If-None-Match' "$state_root/calls"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['[[{"id":1}]]', '[[{"id":1}]]', '1'])

    def test_fresh_check_run_skips_legacy_status_request(self):
        result = self.run_shell(r'''
gh() {
  case "$*" in
    *'/status') return 99 ;;
    *'/check-runs'*) echo '{"check_runs":[{"name":"CodeRabbit","app":{"slug":"coderabbitai"},"status":"in_progress","started_at":"2026-10-27T11:04:37Z"}]}' ;;
  esac
}
coderabbit_commit_statuses head 2026-10-27T11:04:04Z
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['statuses'][0]['description'], 'Review in progress')

    def test_check_run_completion_requires_fresh_owned_success_and_published_review(self):
        for status, conclusion, app, started, published, expected in [
            ('completed', 'success', 'coderabbitai', '2026-10-27T11:04:37Z', True, 0),
            ('in_progress', None, 'coderabbitai', '2026-10-27T11:04:37Z', True, 97),
            ('completed', 'success', 'another-app', '2026-10-27T11:04:37Z', True, 97),
            ('completed', 'success', 'coderabbitai', '2026-10-27T10:04:37Z', True, 97),
            ('completed', 'success', 'coderabbitai', '2026-10-27T11:04:37Z', False, 97),
            ('completed', 'skipped', 'coderabbitai', '2026-10-27T11:04:37Z', True, 97),
            ('completed', 'failure', 'coderabbitai', '2026-10-27T11:04:37Z', True, 4),
        ]:
            with self.subTest(status=status, conclusion=conclusion, app=app, started=started, published=published):
                fixture = {
                    'checks': {'check_runs': [{'name': 'CodeRabbit', 'app': {'slug': app},
                        'status': status, 'conclusion': conclusion, 'started_at': started}]},
                    'reviews': [[{'user': {'login': 'coderabbitai[bot]'}, 'commit_id': 'head',
                        'submitted_at': '2026-10-27T11:11:10Z', 'state': 'COMMENTED',
                        'body': 'Review findings'}]] if published else [[]],
                }
                result = self.run_shell(r'''
fixture=$(cat)
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) jq -c '.checks' <<<"$fixture" ;;
    *'/reviews?'*) jq -c '.reviews' <<<"$fixture" ;;
    *'/comments?'*) echo '[[]]' ;;
    *) return 99 ;;
  esac
}
set -T
trap 'case "$BASH_COMMAND" in sleep\ *) exit 97 ;; esac' DEBUG
wait_for_review_completion 2434 2026-10-27T11:04:04Z head Title
''', fixture)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_check_runs_drive_snapshot_queue_and_active_states(self):
        for status, conclusion, app, queued, active in [
            ('IN_PROGRESS', None, 'coderabbitai', False, True),
            ('QUEUED', None, 'coderabbitai', False, True),
            ('COMPLETED', 'SUCCESS', 'coderabbitai', False, False),
            ('COMPLETED', 'SKIPPED', 'coderabbitai', True, False),
            ('IN_PROGRESS', None, 'another-app', True, False),
        ]:
            with self.subTest(status=status, conclusion=conclusion, app=app):
                pr = self.pr(2434)
                pr['title'] = 'Buffer settings'
                pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'] = [{
                    'name': 'CodeRabbit', 'status': status, 'conclusion': conclusion,
                    'checkSuite': {'app': {'slug': app}},
                    'startedAt': '2026-10-27T11:04:37Z',
                }]
                self.assertEqual(bool(self.rows('stale_rows', [pr])), queued)
                self.assertEqual(bool(self.rows('active_review_rows "$(cat)"', [pr])), active)

    def test_check_run_acceptance_and_rate_limit_are_detected(self):
        for status, conclusion, summary, expected in [
            ('in_progress', None, '', 0),
            ('completed', 'success', 'Result: Success - Review completed', 0),
            ('completed', 'neutral', 'More reviews will be available in 20 minutes', 2),
        ]:
            with self.subTest(status=status, conclusion=conclusion):
                result = self.run_shell(r'''
fixture=$(cat)
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/comments'*) echo '[]' ;;
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) printf '%s\n' "$fixture" ;;
    *) return 99 ;;
  esac
}
set -T
trap 'case "$BASH_COMMAND" in sleep\ *) exit 97 ;; esac' DEBUG
wait_for_acceptance 2434 2026-10-27T11:04:04Z head Title
''', {'check_runs': [{'name': 'CodeRabbit', 'app': {'slug': 'coderabbitai'},
                    'status': status, 'conclusion': conclusion, 'started_at': '2026-10-27T11:04:37Z',
                    'output': {'summary': summary}}]})
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_claude_task_matching_checks_each_worktree_once_not_each_transcript(self):
        result = self.run_shell(r'''
claude_projects_root="$state_root/claude"
worktree="$state_root/worktree"
mkdir -p "$worktree" "$state_root/bin" "$claude_projects_root/project"
git -C "$worktree" init -q -b target-branch
git -C "$worktree" remote add origin git@github.com:example/repo.git
export REAL_GIT=$(command -v git)
export GIT_CALLS="$state_root/git-calls"
python3 - "$state_root/bin/git" "$claude_projects_root/project" "$worktree" <<'PY'
import json, pathlib, sys
binary, project, cwd = sys.argv[1:]
stub = pathlib.Path(binary)
stub.write_text('#!/usr/bin/env bash\nprintf "call\\n" >>"$GIT_CALLS"\nexec "$REAL_GIT" "$@"\n')
stub.chmod(0o755)
for i in range(30):
    (pathlib.Path(project) / f'session-{i}.jsonl').write_text(json.dumps({
        # Every other worktree is gone.
        'sessionId': f'session-{i}', 'cwd': cwd if i % 2 else f'{cwd}-gone-{i}', 'gitBranch': 'target-branch',
        'timestamp': f'2026-10-21T12:{i:02d}:00Z',
    }, separators=(',', ':')) + '\n')
PY
export PATH="$state_root/bin:$PATH"
matching_claude_session target-branch unrelated-head
wc -l <"$GIT_CALLS"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        match, calls = result.stdout.splitlines()
        self.assertTrue(match.startswith('session-29\t'), match)
        self.assertLessEqual(int(calls), 3, 'Repeated history scans exhaust the remote status budget')

    def test_claude_matching_prefers_live_branch_and_rejects_ambiguous_worktrees(self):
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous):
                result = self.run_shell(r'''
claude_projects_root="$state_root/claude"
for number in 1 2; do
  mkdir -p "$state_root/worktree-$number"
  git -C "$state_root/worktree-$number" init -q -b target-branch
  git -C "$state_root/worktree-$number" remote add origin git@github.com:Example/Repo.git
done
''' + ('' if ambiguous else 'git -C "$state_root/worktree-2" symbolic-ref HEAD refs/heads/other-branch\n') + r'''
python3 - "$claude_projects_root" "$state_root" <<'PY'
import json, pathlib, sys
projects, state = map(pathlib.Path, sys.argv[1:])
for number in (1, 2):
    project = projects / str(number)
    project.mkdir(parents=True)
    entry = {'cwd': str(state / f'worktree-{number}'), 'gitBranch': 'target-branch',
             'sessionId': f'session-{number}', 'timestamp': f'2026-10-21T12:0{number}:00Z'}
    (project / f'session-{number}.jsonl').write_text(json.dumps(entry) + '\n')
    entry.update(sessionId='subagent', isSidechain=True, timestamp='2099-01-01T00:00:00Z')
    (project / 'sidechain.jsonl').write_text(json.dumps(entry) + '\n')
    (project / 'broken.jsonl').write_text('{invalid json}\n')
PY
matching_claude_session target-branch unrelated-head
''')
                if ambiguous:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, '')
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout.startswith('session-1\t'), result.stdout)

    def test_task_matching_falls_back_to_the_worktree_that_last_had_the_branch(self):
        # One agent works on stacked PRs in one worktree and switches branches.
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                result = self.run_shell(r'''
claude_projects_root="$state_root/claude"
codex_sessions_root="$state_root/sessions"
mkdir -p "$claude_projects_root/project" "$codex_sessions_root"
for number in 1 2; do
  worktree="$state_root/worktree-$number"
  git -C "$state_root" init -q -b main "worktree-$number"
  git -C "$worktree" remote add origin git@github.com:example/repo.git
  git -C "$worktree" -c user.name=Test -c user.email=test@example.com -c commit.gpgSign=false \
    commit -q --allow-empty -m initial
  git -C "$worktree" checkout -q -b target-branch
  git -C "$worktree" checkout -q -b other-branch
  session="session-$number"
  printf '%s\n' "{\"cwd\":\"$worktree\",\"gitBranch\":\"main\",\"sessionId\":\"$session\",\"timestamp\":\"2026-10-21T12:0$number:00Z\"}" \
    >"$claude_projects_root/project/$session.jsonl"
  printf '%s\n' "{\"timestamp\":\"2026-10-21T12:0$number:00Z\",\"type\":\"session_meta\",\"payload\":{\"originator\":\"T3 Code\",\"id\":\"$session\",\"cwd\":\"$worktree\",\"git\":{\"repository_url\":\"git@github.com:example/repo.git\",\"branch\":\"main\"}}}" \
    >"$codex_sessions_root/rollout-$session.jsonl"
done
# Worktree 1 left the branch last, so it is the agent working on that PR.
git -C "$state_root/worktree-2" reflog expire --expire=all --all
git -C "$state_root/worktree-2" checkout -q target-branch
GIT_COMMITTER_DATE='2000-01-01T00:00:00Z' git -C "$state_root/worktree-2" checkout -q other-branch
matching_''' + provider + r'''_session target-branch unrelated-head
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(result.stdout.startswith('session-1\t'), result.stdout)

    def test_large_commit_status_does_not_block_review_acceptance(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '{"padding":"'
    head -c 150000 /dev/zero | tr '\0' x
    printf '","statuses":[{"context":"CodeRabbit","created_at":"2026-10-16T13:06:53Z","state":"pending","description":"Review in progress"}]}\n'
  else
    echo '[]'
  fi
}
sleep() { exit 99; }
wait_for_acceptance 2134 2026-10-16T12:48:29Z head Title
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('CodeRabbit accepted PR #2134.', result.stdout)

    def test_large_comment_history_does_not_trap_completed_review_in_progress(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-10-16T13:06:53Z","state":"success","description":"Review completed"}]}'
  elif [[ $* == *'/reviews?'* ]]; then
    printf '%s\n' '[[{"user":{"login":"coderabbitai[bot]"},"state":"COMMENTED","commit_id":"head","submitted_at":"2026-10-16T13:06:44Z","body":"Review findings"}]]'
  else
    printf '[ [{"user":{"login":"someone"},"body":"'
    head -c 150000 /dev/zero | tr '\0' x
    printf '","created_at":"2026-10-16T13:06:44Z","updated_at":"2026-10-16T13:06:44Z"}] ]\n'
  fi
}
desktop_notify() { :; }
sleep() { echo 'Still waiting on an already completed review' >&2; exit 99; }
wait_for_review_completion 2134 2026-10-16T12:48:29Z head Title
[[ -s $review_completion_file ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('CodeRabbit finished PR #2134.', result.stdout)

    def test_auto_status_uses_the_current_t3_claude_owner(self):
        result = self.run_shell(r'''
python3() { [[ $2 == --owner ]] && echo claudeAgent; }
codex_task_progress() { echo 'unexpected Codex lookup' >&2; return 99; }
claude_task_progress() { printf 'Idle\tClaude thread\tDone\n'; }
local_agent_task_progress branch head
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'Claude Idle\tClaude thread\tDone\n')

    def test_native_claude_status_uses_busy_or_idle_instead_of_process_existence(self):
        for status, expected in [('idle', 'idle'), ('busy', 'running')]:
            with self.subTest(status=status):
                result = self.run_shell(r'''
python3() { return 1; }
''' + f'''_claude_agents_json='[{{"sessionId":"session","status":"{status}"}}]'\n''' + r'''
claude_session_state session
''')
                self.assertEqual(result.stdout.strip(), expected)

    def test_claude_task_matching_finds_t3_worktree_sessions(self):
        result = self.run_shell(r'''
claude_projects_root="$state_root/claude-projects"
worktree="$state_root/.t3/worktrees/repo/t3-example"
mkdir -p "$worktree" "$claude_projects_root/-home-test--t3-worktrees-repo-t3-example"
git -C "$worktree" init -q --initial-branch=target-branch
git -C "$worktree" remote add origin git@github.com:Example/Repo.git
session=12345678-1234-1234-1234-123456789abc
session_file="$claude_projects_root/-home-test--t3-worktrees-repo-t3-example/$session.jsonl"
printf '%s\n' "{\"type\":\"user\",\"timestamp\":\"2026-10-15T08:00:00Z\",\"sessionId\":\"$session\",\"cwd\":\"$worktree\",\"gitBranch\":\"target-branch\"}" >"$session_file"
matching_claude_session target-branch unrelated-head
claude_session_file "$session"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('12345678-1234-1234-1234-123456789abc\t', result.stdout)
        self.assertIn('t3-example/12345678-1234-1234-1234-123456789abc.jsonl', result.stdout)

    def test_task_matching_ignores_github_repository_casing(self):
        for indexed in (False, True):
            with self.subTest(indexed=indexed):
                result = self.run_shell(r'''
configure_repo D3SOX/Vegsnap
codex_state_db="$state_root/tasks.sqlite"
codex_sessions_root="$state_root/sessions"
worktree="$state_root/worktree"
mkdir -p "$worktree" "$codex_sessions_root"
git -C "$worktree" init -q --initial-branch=native-ios-app
git -C "$worktree" remote add origin git@github.com:D3SOX/vegsnap.git
git -C "$worktree" -c user.name=Test -c user.email=test@example.com -c commit.gpgSign=false commit -q --allow-empty -m initial
head=$(git -C "$worktree" rev-parse HEAD)
session=12345678-1234-1234-1234-123456789abc
printf '%s\n' "{\"timestamp\":\"2026-10-09T12:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"originator\":\"T3 Code\",\"id\":\"$session\",\"cwd\":\"$worktree\",\"git\":{\"repository_url\":\"git@github.com:D3SOX/vegsnap.git\",\"branch\":\"port-native-ios-app\"}}}" >"$codex_sessions_root/task.jsonl"
''' + (r'''
python3 - "$codex_state_db" "$worktree" "$session" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('CREATE TABLE threads (id TEXT,cwd TEXT,git_branch TEXT,git_sha TEXT,originator TEXT,thread_source TEXT,git_origin_url TEXT,updated_at INTEGER,rollout_path TEXT)')
    db.execute('INSERT INTO threads VALUES (?,?,?,NULL,?,NULL,?,1,NULL)',
               (sys.argv[3],sys.argv[2],'port-native-ios-app','T3 Code','git@github.com:D3SOX/vegsnap.git'))
PY
rg() { return 1; }
''' if indexed else '') + r'''
matching_codex_session native-ios-app "$head"
match_status=$?
(( match_status == 0 )) || exit "$match_status"
# Only the repository identity is case-insensitive, not the branch name.
if matching_codex_session Native-ios-app unrelated-head; then
  exit 1
fi
configure_repo D3SOX/Vegsnap-other
if matching_codex_session native-ios-app "$head"; then
  exit 1
fi
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('12345678-1234-1234-1234-123456789abc', result.stdout)

    def test_review_body_feedback_counts_until_someone_answers(self):
        review = {'id': 'review-1', 'state': 'COMMENTED', 'submittedAt': '2026-11-01T10:32:14Z',
                  'body': '> **⚠️ Outside diff range comments (1)**',
                  'author': {'login': 'coderabbitai'}, 'commit': {'oid': 'head'}}
        approval = {**review, 'id': 'review-2', 'state': 'APPROVED', 'body': '',
                    'submittedAt': '2026-11-01T10:32:22Z'}
        user = {'__typename': 'User', 'login': 'D3SOX'}
        bot = {'__typename': 'Bot', 'login': 'greptile-apps'}
        cases = [
            ('unanswered', [], False),
            ('answered before the review', [('2026-11-01T10:00:00Z', user, 'Declining this.')], False),
            ('bot comment', [('2026-11-01T10:40:00Z', bot, 'Summary updated.')], False),
            ('review command', [('2026-11-01T10:40:00Z', user, '@coderabbitai review')], False),
            ('queue review command', [('2026-11-01T10:40:00Z', user, '@coderabbitai review\n\n<sub>🤖 Posted automatically by [coderabbit-review-queue](https://github.com/D3SOX/coderabbit-review-queue)</sub>')], False),
            ('answered', [('2026-11-01T10:33:52Z', user, 'Declining the outside-diff finding.')], True),
            ('answered to CodeRabbit', [('2026-11-01T10:33:52Z', user, '@coderabbitai this cannot happen because the tab bar mounts later.')], True),
        ]
        for name, comments, answered in cases:
            with self.subTest(name):
                page = {'data': {'repository': {'pullRequest': {
                    'headRefOid': 'head',
                    'reviews': {'nodes': [review, approval]},
                    'comments': {'nodes': [{'createdAt': t, 'author': a, 'body': body} for t, a, body in comments]},
                    'reviewThreads': {'nodes': [], 'pageInfo': {'hasNextPage': False, 'endCursor': None}},
                }}}}
                rows = self.run_shell(r'''
fixture_page=$(cat)
gh() { printf '%s\n' "$fixture_page"; }
unresolved_coderabbit_rows 1913
''', page)
                self.assertEqual(rows.returncode, 0, rows.stderr)
                self.assertEqual('outside-diff:review-1' in rows.stdout, not answered)

    def test_outside_diff_feedback_ignores_zero_old_dismissed_and_other_authors(self):
        for count, head, state, author in [
            (0, 'head', 'COMMENTED', 'coderabbitai'),
            (1, 'old-head', 'COMMENTED', 'coderabbitai'),
            (1, 'head', 'DISMISSED', 'coderabbitai'),
            (1, 'head', 'COMMENTED', 'someone-else'),
        ]:
            with self.subTest(count=count, head=head, state=state, author=author):
                data = {'data': {'repository': {'pullRequest': {
                    'headRefOid': 'head', 'reviews': {'nodes': [{
                        'id': 'review', 'state': state,
                        'body': f'Outside diff range comments ({count})',
                        'author': {'login': author}, 'commit': {'oid': head},
                    }]}, 'reviewThreads': {'nodes': [], 'pageInfo': {'hasNextPage': False}},
                }}}}
                result = self.run_shell(r'''
fixture_page=$(cat)
gh() { printf '%s\n' "$fixture_page"; }
unresolved_coderabbit_rows 1913
''', data)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, '')

    def test_actual_requeue_uses_its_own_preference_and_preserves_later_manual_moves(self):
        for new_top, requeue_top, expected in [('0', '1', '2 4 9'), ('1', '0', '4 9 2')]:
            with self.subTest(new_top=new_top, requeue_top=requeue_top):
                result = self.run_shell(r'''
printf '%s\n' ''' + new_top + r''' >"$new_items_at_top_file"
printf '%s\n' ''' + requeue_top + r''' >"$requeued_items_at_top_file"
printf '2\treviewed-head\t0\n' >"$requeued_heads_file"
printf '4\n9\n' >"$queue_order_file"
stale_rows() { printf '4\tnow\tbranch\thead-4\tTitle\t-\n9\tnow\tbranch\thead-9\tTitle\t-\n2\tnow\tbranch\tnew-head\tTitle\t-\n'; }
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
printf '9\n2\n4\n' >"$queue_order_file"
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), [expected, '9 2 4'])

    def test_new_prs_are_placed_once_even_while_held_for_other_bots(self):
        # OpenTubeX#3446: a new PR held for other bots was listed after every
        # queued PR despite "Add new queue items at the top".
        for new_top, expected in [('1', ['5 3 4 9', '3 5 4 9', '5 3 4 9']),
                                  ('0', ['4 9 3 5', '3 4 9 5', '4 9 3 5'])]:
            with self.subTest(new_top=new_top):
                result = self.run_shell(r'''
printf '%s\n' ''' + new_top + r''' >"$new_items_at_top_file"
printf '4\n9\n12\n' >"$queue_order_file"
state='{"data":{"repository":{"pullRequests":{"nodes":[
  {"number":3},{"number":4},{"number":5},{"number":9}]}}}}'
# Newest head first; 3 and 5 are new and 5 waits for other bots.
stale_rows() { printf '5\tnow\tb\th5\tT\t-\n3\tnow\tb\th3\tT\t-\n4\tnow\tb\th4\tT\t-\n9\tnow\tb\th9\tT\t-\n'; }
wait_for_other_bots_enabled() { :; }
other_bot_activity() { printf '5\tCodex still reviewing\tkey\n'; }
show() {
  load_stale_rows "$state"
  printf '%s\n' "${queue_rows[@]}" | cut -f1 | paste -sd ' '
}
show
# A manual move keeps both placements; 12 was closed and left the order.
paste -sd ' ' "$queue_order_file" >"$state_root/saved"
printf '3\n%s\n' "$(grep -vx 3 "$queue_order_file")" >"$queue_order_file"
show
# The hold ends; the PR keeps its slot.
other_bot_activity() { :; }
printf '%s\n' $(<"$state_root/saved") >"$queue_order_file"
show
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected + [expected[2]])

    def test_requeue_recovers_a_missing_saved_position(self):
        result = self.run_shell(r'''
printf '0\n' >"$new_items_at_top_file"
printf '1\n' >"$requeued_items_at_top_file"
printf '4\n9\n' >"$queue_order_file"
# PR 2 was reviewed by the queue at reviewed-head.
record_review_request 2 reviewed-head 123
stale_rows() { printf '4\tnow\tbranch\thead-4\tTitle\t-\n9\tnow\tbranch\thead-9\tTitle\t-\n2\tnow\tbranch\tnew-head\tTitle\t-\n'; }
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
# A GUI save based on the old finished table may drop the newly returned PR.
printf '9\n4\n' >"$queue_order_file"
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
# Another push before the next review keeps a manual move.
printf '9\n4\n2\n' >"$queue_order_file"
stale_rows() { printf '4\tnow\tbranch\thead-4\tTitle\t-\n9\tnow\tbranch\thead-9\tTitle\t-\n2\tnow\tbranch\tnext-head\tTitle\t-\n'; }
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
# After the next review, its following return is placed again.
record_review_request 2 next-head 456
stale_rows() { printf '4\tnow\tbranch\thead-4\tTitle\t-\n9\tnow\tbranch\thead-9\tTitle\t-\n2\tnow\tbranch\tlast-head\tTitle\t-\n'; }
load_stale_rows '{}'
printf '%s\n' "${stale[@]}" | cut -f1 | paste -sd ' '
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['2 4 9', '2 9 4', '9 4 2', '2 9 4'])

    def test_notifications_identify_each_repository(self):
        result = self.run_shell(r'''
notify-send() { printf '%s\n' "${@: -2}" >>"$state_root/notifications"; }
desktop_notify 'CodeRabbit review finished' 'PR #42 is ready to inspect.'
configure_repo another/project
desktop_notify 'CodeRabbit queue waiting' 'Next review window opens later.'
cat "$state_root/notifications"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'CodeRabbit review finished', 'example/repo', 'PR #42 is ready to inspect.',
            'CodeRabbit queue waiting', 'another/project', 'Next review window opens later.',
        ])

    def test_remote_status_asks_the_agent_host(self):
        result = self.run_shell(r'''
printf 'desktop\n' >"$agent_host_file"
ssh_queue_command() { printf '%s\n' "$*"; }
agent_task_progress branch head
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'desktop --task-progress branch head\n')

    def test_running_codex_status_does_not_wait_for_claude_scan(self):
        result = self.run_shell(r'''
codex_task_progress() { printf 'Running\tTask\tworking\n'; }
claude_task_progress() { echo 'unexpected Claude scan' >&2; return 99; }
local_agent_task_progress branch head
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'Codex Running\tTask\tworking')

    def test_migrated_t3_task_state_overrides_stale_native_rollout(self):
        result = self.run_shell(r'''
python3() { [[ $1 == */t3-tasks.py && $2 == --state ]] && echo running; }
codex_session_file() { echo 'unexpected stale native lookup'; return 1; }
codex_session_state old-session
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'running')

    def run_shell(self, body, data=None):
        # Fixtures have fixed dates, so reviews never hang unless a test sets
        # the real limit again.
        setup = ('source "$1"\nreal_hang_seconds=$review_hang_seconds review_hang_seconds=9999999999\n'
                 'configure_repo example/repo\n')
        with tempfile.TemporaryDirectory() as state:
            return subprocess.run(
                ['bash', '-c', setup + body,
                 'test', str(SCRIPT)],
                input=json.dumps(data) if data is not None else '',
                text=True, capture_output=True, timeout=5,
                env={**os.environ, 'XDG_STATE_HOME': state, 'XDG_RUNTIME_DIR': state,
                     'CODEX_HOME': f'{state}/codex'},
            )

    def test_monitor_and_quota_are_isolated_between_repositories_of_same_owner(self):
        result = self.run_shell(r'''
configure_repo example/first
first_monitor=$monitor_lock_file
first_quota=$quota_expiry_file
exec {first_fd}>"$first_monitor"
flock -n "$first_fd"
printf '9999999999\n' >"$first_quota"
configure_repo example/second
[[ $monitor_lock_file != "$first_monitor" ]] || exit 41
[[ $quota_expiry_file != "$first_quota" ]] || exit 42
[[ $(shared_expiry) == 0 ]] || exit 43
exec {second_fd}>"$monitor_lock_file"
flock -n "$second_fd" || exit 44
printf 'Second repository has an independent review slot.\n'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('independent review slot', result.stdout)

    def test_file_limit_ends_completion_wait(self):
        result = self.run_shell('''
wait_for_github_quota() { :; }
desktop_notify() { :; }
gh() {
  printf '%s\\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-06T21:05:19Z","state":"success","description":"Review skipped: 112 files exceed the limit of 100"}]}'
}
sleep() { echo 'Still waiting after file-limit rejection' >&2; exit 99; }
if wait_for_review_completion 1162 2026-09-06T21:05:08Z head title; then
  exit 0
else
  exit $?
fi
''')
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn('112 files exceed the limit of 100', result.stdout)

    def test_bot_skip_ends_completion_wait_and_is_not_counted_as_a_review(self):
        result = self.run_shell('''
wait_for_github_quota() { :; }
desktop_notify() { :; }
snapshot() { return 1; }
gh() {
  printf '%s\\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-11-16T14:05:43Z","state":"success","description":"Review skipped: bot user not eligible for review"}]}'
}
sleep() { echo 'Still waiting after the skip' >&2; exit 99; }
status=0
( watch_review_completion 94 2026-11-16T14:05:30Z head title ) || status=$?
cut -f2 "$review_history_file"
exit "$status"
''')
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn('bot user not eligible for review', result.stdout)
        self.assertEqual(result.stdout.split()[-1], 'skipped')

    def test_cancelled_review_rechecks_a_remembered_wait(self):
        # OpenTubeX#3979: a push cancelled the review, which freed its slot,
        # but the queue kept waiting out the 29 minutes CodeRabbit had named.
        for remembered, expected in [(3600, True), (-60, False)]:
            with self.subTest(remembered=remembered):
                result = self.run_shell(rf'''
poll_github_quota() {{ :; }}
desktop_notify() {{ :; }}
snapshot() {{ return 1; }}
gh() {{
  case "$*" in
    *'/check-runs'*) echo '{{"check_runs":[{{"name":"CodeRabbit","app":{{"slug":"coderabbitai"}},"status":"completed","conclusion":"cancelled","started_at":"2026-12-06T13:11:05Z","completed_at":"2026-12-06T13:13:24Z","output":{{"title":"Review cancelled"}}}}]}}' ;;
    *'/comments?'*) echo '[[]]' ;;
    *) return 99 ;;
  esac
}}
sleep() {{ echo 'Still waiting after the cancel' >&2; exit 99; }}
mkdir -p "$state_root"
printf '%s\n' "$(( $(date -u +%s) + {remembered} ))" >"$quota_expiry_file"
status=0
( watch_review_completion 3979 2026-12-06T13:10:38Z head title ) || status=$?
(( status == 4 )) || exit 41
[[ -e $check_quota_now_file ]] && echo requested || echo none
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.split()[-1], 'requested' if expected else 'none')
                if expected:
                    self.assertIn('asking CodeRabbit for its quota again', result.stdout)

    def test_new_head_waits_for_the_old_review_to_be_cancelled_before_rechecking(self):
        # CodeRabbit cancelled OpenTubeX#3979's review 49 seconds after the
        # push. A recheck before that still reports the slot as taken.
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
snapshot() { jq -n '{data: {repository: {pullRequests: {nodes: [{number: 3979, headRefOid: "new"}]}}}}'; }
gh() {
  case "$*" in
    *'/check-runs'*)
      polls=$(( $(cat "$state_root/polls" 2>/dev/null || echo 0) + 1 ))
      echo "$polls" >"$state_root/polls"
      conclusion=null status='"in_progress"'
      (( polls < 3 )) || { conclusion='"cancelled"' status='"completed"'; }
      echo "{\"check_runs\":[{\"name\":\"CodeRabbit\",\"app\":{\"slug\":\"coderabbitai\"},\"status\":$status,\"conclusion\":$conclusion,\"started_at\":\"2026-12-06T13:11:05Z\"}]}"
      ;;
    *) return 99 ;;
  esac
}
sleep() { :; }
mkdir -p "$state_root"
printf '%s\n' "$(( $(date -u +%s) + 3600 ))" >"$quota_expiry_file"
status=0
( watch_review_completion 3979 2026-12-06T13:10:38Z old title ) || status=$?
(( status == 5 )) || exit 41
[[ -e $check_quota_now_file ]] || exit 42
cat "$state_root/polls"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split()[-1], '3')

    def test_failed_review_action_ends_completion_wait(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
desktop_notify() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-23T07:43:56Z","description":"Review in progress"}]}'
  else
    printf '%s\n' '[[{"user":{"login":"coderabbitai[bot]"},"created_at":"2026-09-23T07:43:54Z","body":"<summary>⚠️ Action not completed</summary>\n\nPull request base or head changed."}]]'
  fi
}
sleep() { echo 'Still waiting after failed action' >&2; exit 99; }
wait_for_review_completion 1506 2026-09-23T07:43:46Z old-head title
''')
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn('base or head changed', result.stdout)

    def test_legacy_review_failed_status_ends_completion_wait(self):
        # OpenTubeX#4186: CodeRabbit ended the review with a successful legacy
        # status "Review failed" and no reason, and the watcher waited two hours.
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/status') echo '{"statuses":[{"context":"CodeRabbit","state":"success","created_at":"2026-12-10T17:16:23Z","description":"Review failed"}]}' ;;
    *'/comments?'*) echo '[[]]' ;;
    *) return 99 ;;
  esac
}
sleep() { echo 'Still waiting after the failed review' >&2; exit 99; }
wait_for_review_completion 4186 2026-12-10T17:02:23Z 8c93e7d1 title
''')
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn('did not complete PR #4186: Review failed. Rechecking the queue.', result.stdout)

    def test_file_limit_reply_skips_the_head_without_counting_a_review(self):
        # OpenTubeX#3325: CodeRabbit refused the file limit only in a reply, so
        # the head was requested again every ten minutes and counted as a review.
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
snapshot() { return 1; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/comments?'*) jq -cn '[[{user: {login: "coderabbitai[bot]"}, created_at: "2026-11-18T06:06:36Z", body: "<details>\n<summary>Action not completed</summary>\n<dl>\n<dd>\n<br>\n\nReview skipped: 101 files exceed the limit of 100.\n\n> Note: CodeRabbit is an incremental review system.\n\n</dd>\n</dl>\n</details>"}]]' ;;
    *) return 99 ;;
  esac
}
sleep() { echo 'Still waiting after the reply' >&2; exit 99; }
printf '1\taccepted\n' >"$review_history_file"
status=0
( watch_review_completion 3325 2026-11-18T06:06:29Z c09cff75 title ) || status=$?
cut -f2 "$review_history_file" | tail -1
eligible_state() { cat; }
jq -n '{data: {repository: {pullRequests: {nodes: [
  {number: 3325, headRefOid: "c09cff75"}, {number: 3325, headRefOid: "newer"}]}}}}' |
  without_final_skips | jq -r '.data.repository.pullRequests.nodes[].headRefOid'
exit "$status"
''')
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn('Skipping PR #3325: Review skipped: 101 files exceed the limit of 100.', result.stdout)
        self.assertEqual(result.stdout.split()[-2:], ['skipped', 'newer'])

    # OpenTubeX#4831: CodeRabbit marks its summary as rate limited when it
    # refuses the number of files, and replies with only the reason.
    FILE_LIMIT_SUMMARY = (
        '<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n'
        '<!-- This is an auto-generated comment: rate limited by coderabbit.ai -->\n\n'
        '> [!IMPORTANT]\n> ## Review skipped\n> \n> Too many files!\n> \n'
        '> This PR contains 348 files, which is 198 over the limit of 150.\n> \n'
        '> Reviewing files that changed from the base of the PR and between fc35f8 and c9b50c.\n\n'
        '<!-- end of auto-generated comment: rate limited by coderabbit.ai -->')
    PLAIN_SKIP_REPLY = ('<!-- coderabbit-ai-generated:v1 -->\n\n'
                        '<!-- This is an auto-generated reply by CodeRabbit -->\nReview skipped: ')

    def test_file_limit_marked_as_rate_limit_is_requested_only_once(self):
        pr = self.pr(4831, head='c9b50c')
        pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'}, 'body': self.FILE_LIMIT_SUMMARY,
                                    'updatedAt': '2026-12-26T16:42:13Z'}]
        comments = [{'user': {'login': 'coderabbitai[bot]'}, 'created_at': created,
                     'updated_at': updated, 'body': body} for created, updated, body in [
            ('2026-12-26T03:49:13Z', '2026-12-26T16:42:13Z', self.FILE_LIMIT_SUMMARY),
            ('2026-12-26T16:42:15Z', '2026-12-26T16:42:15Z',
             self.PLAIN_SKIP_REPLY + '348 files exceed the limit of 150.')]]
        result = self.run_shell(r"""
input=$(cat)
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { jq -c .state <<<"$input"; }
poll_github_quota() { :; }
desktop_notify() { :; }
wait_until() { :; }
query_quota() { quota_remaining=1; }
recent_review_request_expiry() { echo 0; }
wait_on_empty_queue() {
  echo "history: $(cat "$review_history_file" 2>/dev/null)"
  tail -n 1 "$review_requests_file"
  exit 0
}
gh() {
  case "$*" in
    *'-X POST'*)
      [[ ! -e $state_root/requested ]] || { echo 'Requested the refused head again' >&2; exit 98; }
      touch "$state_root/requested"
      echo 2026-12-26T16:42:02Z
      ;;
    # The summary changes two seconds before the reply appears.
    *'/comments?'*)
      if [[ -e $state_root/replied ]]; then jq -c '[.comments]' <<<"$input"
      else jq -c '[.comments[:1]]' <<<"$input"; fi
      ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/status') echo '{"statuses":[]}' ;;
    *) return 99 ;;
  esac
}
sleep() { [[ ! -e $state_root/replied ]] || exit 97; touch "$state_root/replied"; }
main --repo example/repo
""", {'comments': comments, 'state': {'data': {'repository': {'pullRequests': {'nodes': [pr]}}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Skipping PR #4831: Review skipped: 348 files exceed the limit of 150.', result.stdout)
        self.assertIn('history: \n4831\tc9b50c\t0', result.stdout)
        # The summary names the head's range, but the head was not reviewed.
        self.assertEqual(self.rows('reviewed_rows', [pr]), [])
        skipped = 'printf "4831\\tc9b50c\\tReview skipped\\n" >"$skipped_heads_file"'
        self.assertEqual(self.rows('stale_rows', [pr], skipped), [])
        self.assertEqual(self.rows('stale_rows', [{**pr, 'headRefOid': '825787'}], skipped), [4831])

    def test_plain_final_skip_reply_ends_completion_wait(self):
        for reason in ('348 files exceed the limit of 150', 'bot user not eligible for review'):
            with self.subTest(reason=reason):
                result = self.run_shell(r"""
fixture=$(cat)
poll_github_quota() { :; }
desktop_notify() { :; }
snapshot() { return 1; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/comments?'*) printf '%s\n' "$fixture" ;;
    *) return 99 ;;
  esac
}
sleep() { exit 99; }
wait_for_review_completion 4831 2026-12-26T16:42:02Z head title
""", [[{'user': {'login': 'coderabbitai[bot]'}, 'created_at': '2026-12-26T16:42:15Z',
        'body': self.PLAIN_SKIP_REPLY + reason + '.'}]])
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn(f'Skipping PR #4831: Review skipped: {reason}.', result.stdout)

    def test_no_files_to_review_reply_completes_review(self):
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/comments?'*) jq -cn '[[{user: {login: "coderabbitai[bot]"}, created_at: "2026-10-30T13:50:40Z", body: "<details>\n<summary>⚠️ Action not completed</summary>\n<dl>\n<dd>\n\nNo files to review.\n\n> Note: CodeRabbit is an incremental review system.\n\n</dd>\n</dl>\n</details>"}]]' ;;
    *) return 99 ;;
  esac
}
wait_for_review_completion 2524 2026-10-30T13:50:31Z head Title
[[ -s $review_completion_file ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('CodeRabbit has no new files to review on PR #2524.', result.stdout)

    def test_prune_removes_only_stale_temp_files(self):
        result = self.run_shell(r'''
cd "$state_root"
old=(example__repo-review-requests.tsv.Ab12Cd example__repo-snapshot.json.xY9zQ1
  example__repo-order.txt.tmp.123 task-progress.Qw3rTy)
keep=(example__repo-review-requests.tsv example__repo-order.txt example__repo-monitor.log
  example__repo-review-requests.tsv.Fresh1 other__repo-snapshot.json.Zz9Yy8)
touch "${old[@]:0:3}" "${keep[@]}"
mkdir task-progress.Qw3rTy && touch task-progress.Qw3rTy/1
touch -d '2 days ago' "${old[@]}" example__repo-review-requests.tsv example__repo-order.txt \
  other__repo-snapshot.json.Zz9Yy8
prune_state_files '{"data":{"repository":{"pullRequests":{"nodes":[]}}}}'
ls -A | sort
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), sorted([
            'example__repo-monitor.log', 'example__repo-order.txt',
            'example__repo-review-requests.tsv', 'example__repo-review-requests.tsv.Fresh1',
            'other__repo-snapshot.json.Zz9Yy8']))

    def test_no_actionable_summary_counts_only_for_the_reviewed_head(self):
        # CodeRabbit keeps the last review's result in the summary and links the
        # new head in a "Review skipped" notice above it (PR #2573).
        new, old = '053645fb', '68eec368'
        for reviewed, stale in ((old, True), (new, False)):
            body = ('## Review skipped\n- **File**: [.coderabbit.yaml](<https://github.com/o/r/blob/'
                    f'{new}/.coderabbit.yaml>)\n'
                    '<!-- recent_review_start -->\nNo actionable comments were generated in the recent review.\n'
                    f'Reviewing files that changed from the base of the PR and between abc123 and {reviewed}.\n')
            with self.subTest(reviewed=reviewed):
                pr = self.pr(2573, head=new)
                pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'},
                                            'updatedAt': '2026-11-01T09:34:19Z', 'body': body}]
                self.assertEqual(self.rows('stale_rows', [pr]), [2573] if stale else [])
                comments = json.dumps([[{'user': {'login': 'coderabbitai[bot]'},
                                         'created_at': '2026-11-01T09:12:35Z',
                                         'updated_at': '2026-11-01T09:34:19Z', 'body': body}]])
                result = self.run_shell(f'COMMENTS={shlex.quote(comments)}' + '''
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/comments?'*) printf '%s\\n' "$COMMENTS" ;;
    *'/reviews?'*) echo '[[]]' ;;
    *) return 99 ;;
  esac
}
sleep() { exit 97; }
wait_for_acceptance 2573 2026-11-01T09:30:00Z ''' + new + ' Title\n')
                self.assertEqual('CodeRabbit accepted PR #2573' in result.stdout, not stale,
                                 result.stdout + result.stderr)

    def test_failed_review_action_reason_skips_html_markup(self):
        result = self.run_shell(r'''
poll_github_quota() { :; }
desktop_notify() { :; }
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[]}' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *'/comments?'*) jq -cn '[[{user: {login: "coderabbitai[bot]"}, created_at: "2026-10-30T13:50:40Z", body: "<details>\n<summary>⚠️ Action not completed</summary>\n<dl>\n<dd>\n\n  Pull request base or head changed.\n\n</dd>\n</dl>\n</details>"}]]' ;;
    *) return 99 ;;
  esac
}
wait_for_review_completion 2524 2026-10-30T13:50:31Z head Title
''')
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn('did not complete PR #2524: Pull request base or head changed. Rechecking',
                      result.stdout)

    def test_no_files_to_review_check_run_is_not_queued_or_active(self):
        pr = self.pr(2524)
        pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'] = [{
            'name': 'CodeRabbit', 'status': 'COMPLETED', 'conclusion': 'SKIPPED',
            'checkSuite': {'app': {'slug': 'coderabbitai'}},
            'startedAt': '2026-10-30T13:50:55Z', 'title': 'No files to review',
            'summary': 'Result: Skipped - No files to review',
        }]
        self.assertEqual(self.rows('stale_rows', [pr]), [])
        self.assertEqual(self.rows('active_review_rows "$(cat)"', [pr]), [])

    def test_deferred_recent_request_reports_waiting_state(self):
        result = self.run_shell(r'''
recent_review_request_expiry() { echo 4102444800; }
desktop_notify() { :; }
wait_until() { cat "$monitor_state_file"; echo "wait $*"; }
write_monitor_state checking 2524 Title
defer_recent_review_request 2524 head Title
# "Check CodeRabbit now" overrides the guard.
: >"$check_quota_now_file"
defer_recent_review_request 2524 head Title || echo 'not deferred'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines()[-3:], [
            'waiting\t\t\t4102444800', 'wait 4102444800 quiet', 'not deferred'])

    @staticmethod
    def pr(number, author='human', description='', head='head'):
        return {
            'number': number, 'author': {'login': author}, 'title': '[pull] example',
            'isDraft': False, 'headRefName': f'branch-{number}', 'headRefOid': head,
            'updatedAt': '2026-09-06T21:05:19Z',
            'comments': {'nodes': []}, 'reviews': {'nodes': []},
            'commits': {'nodes': [{'commit': {'statusCheckRollup': {'contexts': {
                'nodes': [{'context': 'CodeRabbit', 'creator': {'login': 'coderabbitai'},
                           'state': 'SUCCESS', 'description': description}]
            }}}}]},
        }

    def rows(self, function, prs, setup=''):
        result = self.run_shell(setup + '\n' + function,
                                {'data': {'repository': {'pullRequests': {'nodes': prs}}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        return [int(line.split('\t')[0]) for line in result.stdout.splitlines()]

    def test_default_authors_are_excluded(self):
        prs = [self.pr(1, 'pull'), self.pr(2, 'dependabot'), self.pr(3)]
        for function in ('stale_rows', 'eligible_rows'):
            with self.subTest(function=function):
                self.assertEqual(self.rows(function, prs), [3])

    def test_head_approved_or_summarized_by_coderabbit_is_not_queued(self):
        # OpenTubeX#3139: `@coderabbitai approve` leaves an APPROVED review with
        # an empty body on the head; the queue then requested another review.
        def review(state, commit, body=''):
            return {'author': {'login': 'coderabbitai'}, 'state': state,
                    'commit': {'oid': commit}, 'body': body}
        summary = ('<!-- walkthrough_start -->\nReviewing files that changed from the base of the PR '
                   'and between 42e736211f and {}.\n')
        cases = [
            ('approved head', [review('APPROVED', 'head')], [], '', []),
            ('approval of an older head', [review('APPROVED', 'old')], [], '', [1]),
            ('dismissed approval', [review('DISMISSED', 'head')], [], '', [1]),
            ('empty comment review', [review('COMMENTED', 'head')], [], '', [1]),
            ('summary reviewed the head', [], [summary.format('head')], '', []),
            ('summary reviewed an older head', [], [summary.format('old')], '', [1]),
            ('completed status', [], [], 'Review completed', []),
        ]
        for name, reviews, comments, description, expected in cases:
            with self.subTest(name):
                pr = self.pr(1, description=description)
                pr['reviews']['nodes'] = reviews
                pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'}, 'body': body,
                                            'updatedAt': '2026-11-13T16:00:00Z'} for body in comments]
                self.assertEqual(self.rows('stale_rows', [pr]), expected)
                # A head that leaves the queue is finished, so its unresolved
                # feedback is listed (OpenTubeX#3799: a review without new
                # findings left only the summary on the head).
                self.assertEqual(self.rows('reviewed_rows', [pr]), [] if expected else [1])
                # A recent request shows a head as in review only until it is reviewed.
                request = 'printf "1\\thead\\t%s\\n" "$(date +%s)" >"$review_requests_file"'
                self.assertEqual(self.rows('state=$(cat); active_review_rows "$state"', [pr], request),
                                 expected)

    # CodeRabbit's summary and replies on OpenTubeX#5051.
    full_review_notice = (
        '<!-- approval_notice_start -->\n**Automatic approval withheld**\n\nA review of this pull request did '
        'not finish its final checks, so CodeRabbit does not approve the pull request until a full review '
        'completes.\n\nPost `@coderabbitai full review` as a new top-level comment to review the whole pull '
        'request again. A complete full review clears this.\n<!-- approval_notice_end -->\n'
        'No actionable comments were generated in the recent review.')
    approval_refusal = ('<dd>\n<br>\n\nApproval withheld: an earlier review did not finish its checks; '
                        'run a full review\n\n</dd>')

    def full_review_pr(self, comments=(), reviews=(), check_at='2026-12-30T23:18:55Z', notice=None,
                       description='Review completed'):
        pr = self.pr(5051, description=description)
        pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'][0]['createdAt'] = check_at
        pr['firstComments'] = {'nodes': [
            {'author': {'login': 'coderabbitai'}, 'body': self.full_review_notice if notice is None else notice}]}
        pr['comments']['nodes'] = [
            {'author': {'login': login}, 'body': body, 'createdAt': at, 'updatedAt': at}
            for at, login, body in comments]
        pr['reviews']['nodes'] = [
            {'author': {'login': 'coderabbitai'}, 'body': body, 'state': state, 'commit': {'oid': head},
             'submittedAt': at} for at, state, head, body in reviews]
        return pr

    def queued_commands(self, pr):
        result = self.run_shell('stale_rows', {'data': {'repository': {'pullRequests': {'nodes': [pr]}}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        return [row.split('\t')[-1] for row in result.stdout.splitlines()]

    def test_reviewed_head_returns_for_the_full_review_coderabbit_asks_for(self):
        request = '> [!NOTE]  \n> 🤖 Claude responding\n\n@coderabbitai full review\n'
        findings = ('2026-12-30T23:20:00Z', 'CHANGES_REQUESTED', 'head', 'Review comments')
        refusal = ('2026-12-30T23:31:40Z', 'coderabbitai', self.approval_refusal)
        for name, due, options in [
            ('notice', True, {}),
            ('notice about something else', False,
             {'notice': '<!-- approval_notice_start -->Withheld: config changed<!-- approval_notice_end -->'
                        ' Use `@coderabbitai full review` for a full review.'}),
            ('approved', False, {'reviews': [('2026-12-30T23:20:00Z', 'APPROVED', 'head', '')]}),
            ('open findings', False, {'reviews': [findings]}),
            ('findings on an older head', True, {'reviews': [findings[:2] + ('old', 'Review comments')]}),
            ('refused after the findings', True, {'reviews': [findings], 'comments': [refusal]}),
            ('full review done', False, {'comments': [('2026-12-30T23:18:28Z', 'human', request)]}),
            ('full review not started', True, {'comments': [('2026-12-31T07:15:28Z', 'human', request)]}),
        ]:
            with self.subTest(name):
                pr = self.full_review_pr(**options)
                self.assertEqual(self.queued_commands(pr), ['full review'] if due else [])
                self.assertEqual(len(self.rows('reviewed_rows', [pr])), 0 if due else 1)

    def test_running_full_review_is_active_and_new_heads_get_one_too(self):
        findings = [('2026-12-30T23:20:00Z', 'CHANGES_REQUESTED', 'head', 'Review comments')]
        comments = [('2026-12-30T23:31:40Z', 'coderabbitai', self.approval_refusal),
                    ('2026-12-31T07:15:28Z', 'human', '@coderabbitai full review')]
        pr = self.full_review_pr(comments, findings, '2026-12-31T07:15:55Z', description='Review in progress')
        pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'][0]['state'] = 'PENDING'
        self.assertEqual(self.rows('stale_rows', [pr]), [])
        self.assertEqual(self.rows('active_review_rows "$(cat)"', [pr]), [5051])
        for notice, command in [(None, 'full review'), ('', 'review')]:
            pr = self.full_review_pr(notice=notice, description='')
            self.assertEqual(self.queued_commands(pr), [command])

    def test_monitor_requests_a_full_review_once_after_the_normal_one(self):
        result = self.run_shell(r"""
status_quota_available() { :; }
claim_monitor() { :; }
cleanup_monitor() { :; }
prune_state_files() { :; }
fixture=$(cat)
snapshot() { printf '%s\n' "$fixture"; }
monitor_snapshot() { snapshot; }
wait_until() { :; }
sleep() { command sleep 0.05; }
query_quota() { quota_remaining=1; }
recent_review_request_expiry() { echo 0; }
desktop_notify() { :; }
agent_task_progress() { :; }
gh() { printf '%s\n' "$*" >>"$state_root/posted"; echo 2026-12-31T07:15:28Z; }
wait_for_acceptance() { :; }
wait_for_review_completion() { write_review_completion "$1" "$3" "$4"; }
wait_on_empty_queue() { cat "$state_root/posted"; exit 0; }
completed_review_heads[5051:head]=review
write_review_completion 5051 head Title
show_status 0
main --repo example/repo
""", {'data': {'repository': {'pullRequests': {'nodes': [self.full_review_pr()]}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Queued PRs:\n  #5051 [pull] example\n', result.stdout)
        self.assertNotIn('syncing details', result.stdout)
        self.assertEqual(result.stdout.count('body=@coderabbitai full review\n'), 1, result.stdout)
        self.assertNotIn('body=@coderabbitai review\n', result.stdout)

    def test_full_review_request_is_guarded_against_duplicates(self):
        result = self.run_shell(r"""
gh() {
  jq -nc --arg body "@coderabbitai full review"$'\n\n'"$queue_comment_footer" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '[[{user: {login: "D3SOX"}, created_at: $at, updated_at: $at, body: $body}]]'
}
(( $(recent_review_request_expiry 1 head) > $(date -u +%s) ))
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_summary_of_a_running_review_shows_the_head_in_review(self):
        # OpenTubeX#3827: while a review runs, the summary already names the
        # range it reviews. The PR was then neither queued, active nor finished.
        pr = self.pr(1)
        pr['comments']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'updatedAt': '2026-12-01T15:02:03Z',
            'body': ('> Currently processing new changes in this PR. This may take a few minutes, '
                     'please wait...\nReviewing files that changed from the base of the PR '
                     'and between 405d49ae5f and head.\n')}]
        self.assertEqual(self.rows('stale_rows', [pr]), [])
        self.assertEqual(self.rows('reviewed_rows', [pr]), [])
        self.assertEqual(self.rows('state=$(cat); active_review_rows "$state"', [pr]), [1])

    def running_review(self, minutes, comments=()):
        def at(age):
            return (datetime.now(timezone.utc) - timedelta(minutes=age)).strftime('%Y-%m-%dT%H:%M:%SZ')
        pr = self.pr(4865)
        pr['title'] = 'Headphone buttons'
        if minutes is not None:
            pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'] = [{
                'name': 'CodeRabbit', 'status': 'IN_PROGRESS', 'conclusion': None,
                'checkSuite': {'app': {'slug': 'coderabbitai'}}, 'startedAt': at(minutes)}]
        pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'}, 'body': body, 'updatedAt': at(age)}
                                   for age, body in comments]
        return pr

    def test_hung_review_returns_to_the_queue(self):
        # OpenTubeX#4865: a refused review left the check in progress forever,
        # so the PR was neither queued nor, after the refusal, shown as active.
        processing = ('Currently processing new changes in this PR. This may take a few minutes, '
                      'please wait...')
        refusal = ('`@D3SOX` have exceeded the limit for the number of chat messages per hour. Please '
                   'wait **5 minutes and 4 seconds** before sending another message.')
        real_limit = 'review_hang_seconds=$real_hang_seconds'
        for name, pr, hung in [
            ('slow review', self.running_review(40), False),
            ('hung review', self.running_review(50), True),
            ('summary of a slow review', self.running_review(None, [(40, processing)]), False),
            ('summary of a hung review', self.running_review(None, [(50, processing)]), True),
            ('running review with a refused message', self.running_review(10, [(5, refusal)]), False),
            ('hung review with a refused message', self.running_review(50, [(45, refusal)]), True),
        ]:
            with self.subTest(name):
                self.assertEqual(self.rows('stale_rows', [pr], real_limit), [4865] if hung else [])
                self.assertEqual(self.rows('active_review_rows "$(cat)"', [pr], real_limit),
                                 [] if hung else [4865])

    def test_watcher_gives_up_on_a_hung_review(self):
        now = datetime.now(timezone.utc)
        def at(age):
            return (now - timedelta(minutes=age)).strftime('%Y-%m-%dT%H:%M:%SZ')
        for name, started, published, fails, expected in [
            ('slow review', [40], False, False, 97),
            ('hung review', [50], False, False, 4),
            ('restarted by CodeRabbit', [50, 35], False, False, 97),
            ('published, but its check never ended', [50], True, False, 0),
            ('no check since the request', [], False, False, 4),
            ('failed request', [50], False, True, 97),
        ]:
            with self.subTest(name):
                fixture = {
                    'checks': {'check_runs': [{'name': 'CodeRabbit', 'app': {'slug': 'coderabbitai'},
                        'status': 'in_progress', 'started_at': at(age)} for age in started]},
                    'reviews': [[{'user': {'login': 'coderabbitai[bot]'}, 'commit_id': 'head',
                        'submitted_at': at(42), 'state': 'COMMENTED', 'body': 'Findings'}]
                        if published else []],
                }
                result = self.run_shell(rf'''
review_hang_seconds=$real_hang_seconds
fixture=$(cat)
poll_github_quota() {{ :; }}
desktop_notify() {{ :; }}
snapshot() {{ return 1; }}
gh() {{
  case "$*" in
    *'/status') {'return 1' if fails else """echo '{"statuses":[]}'"""} ;;
    *'/check-runs'*) {'return 1' if fails else "jq -c .checks <<<\"$fixture\""} ;;
    *'/reviews?'*) jq -c .reviews <<<"$fixture" ;;
    *'/comments?'*) echo '[[]]' ;;
    *) return 99 ;;
  esac
}}
sleep() {{ exit 97; }}
# Like the monitor's watcher, which runs without errexit.
status=0
wait_for_review_completion 4865 {at(51)} head Title || status=$?
exit "$status"
''', fixture)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_monitor_does_not_stop_on_an_empty_queue_while_a_review_runs(self):
        # The review can hang and return its PR to the queue.
        for minutes, stops in [(10, False), (None, True)]:
            with self.subTest(minutes=minutes):
                pr = self.running_review(minutes)
                result = self.run_shell(r'''
review_hang_seconds=$real_hang_seconds
stop_when_empty_enabled() { :; }
desktop_notify() { :; }
sleep() { :; }
wait_on_empty_queue "$(cat)" && echo continues || echo stops
''', {'data': {'repository': {'pullRequests': {'nodes': [pr]}}}})
                self.assertEqual(result.stdout.split()[-1], 'stops' if stops else 'continues',
                                 result.stderr)

    def test_waiting_for_other_bots_holds_prs_until_they_are_done(self):
        now = datetime.now(timezone.utc)

        def pr(number, minutes_ago, checks=(), codex=None, thumbs_up_after=None, earlier=()):
            node = self.pr(number, head=f'head-{number}')
            committed = (now - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
            commit = node['commits']['nodes'][0]['commit']
            commit['committedDate'] = committed
            commit['statusCheckRollup']['contexts']['nodes'] = [
                {'name': name, 'status': status, 'checkSuite': {
                    'app': {'slug': slug}, 'workflowRun': {'workflow': {'name': workflow}}}}
                for slug, name, status, *rest in checks
                for workflow in [rest[0] if rest else None]
            ]
            # (commit, app, status, minutes since the check started)
            node['recentCommits'] = {'nodes': [
                {'commit': {'oid': oid, 'statusCheckRollup': {'contexts': {'nodes': [
                    {}, {'status': status, 'checkSuite': {'app': {'slug': slug}},
                         'startedAt': (now - timedelta(minutes=started)).strftime(
                             '%Y-%m-%dT%H:%M:%SZ')}]}}}}
                for oid, slug, status, started in earlier
            ]}
            if codex:
                commit_sha, status = codex
                state = json.dumps({'code_review': {
                    'commit_sha': commit_sha, 'status': status}}, separators=(',', ':'))
                node['comments']['nodes'] = [{
                    'author': {'login': 'chatgpt-codex-connector'},
                    'body': '<!-- codex-pull-request-review-summary -->\n'
                            f'<!-- codex-review-state:v1 {state} -->',
                    'updatedAt': committed,
                }]
            if thumbs_up_after is not None:
                reacted = now - timedelta(minutes=minutes_ago - thumbs_up_after)
                node['reactions'] = {'nodes': [{
                    'createdAt': reacted.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'user': {'login': 'chatgpt-codex-connector[bot]'}}]}
            return node

        prs = [
            pr(1, 5, checks=[('sourcery-ai', 'Sourcery review', 'IN_PROGRESS'),
                             ('github-actions', 'lint', 'IN_PROGRESS')]),
            pr(2, 5, codex=('head-old', 'completed')),
            pr(3, 20, codex=('head-old', 'completed')),
            pr(4, 5, codex=('head-4', 'completed')),
            pr(5, 5, codex=('head-5', 'completed')),
            pr(6, 90, checks=[('sourcery-ai', 'Sourcery review', 'QUEUED')]),
            pr(7, 5, checks=[('github-actions', 'lint', 'IN_PROGRESS')]),
            pr(8, 5, codex=('head-8', 'in_progress')),
            pr(9, 5, codex=('head-9', 'completed')),
            pr(10, 5, codex=('head-10', 'completed')),
            # OpenTubeX#3369: a failed Codex review held the PR for an hour.
            pr(11, 5, codex=('head-11', 'failed')),
            # OpenTubeX#3379: Codex reacted 👍 after reviewing the head but left
            # its summary on "running".
            pr(12, 5, codex=('head-12', 'running'), thumbs_up_after=2),
            pr(13, 5, codex=('head-13', 'running'), thumbs_up_after=-1),
            # OpenTubeX#3867: code scanning's check stayed queued after the
            # CodeQL workflow had uploaded its results.
            pr(14, 5, checks=[('github-advanced-security', 'CodeQL', 'QUEUED'),
                              ('github-actions', 'Analyze', 'COMPLETED', 'CodeQL'),
                              ('github-actions', 'e2e', 'IN_PROGRESS', 'E2E Tests')]),
            pr(15, 5, checks=[('github-advanced-security', 'CodeQL', 'QUEUED'),
                              ('github-actions', 'Analyze', 'IN_PROGRESS', 'CodeQL')]),
            # OpenTubeX#4248: cubic started on the previous commit seconds
            # before a push and kept reviewing it.
            pr(16, 1, earlier=[('old', 'cubic-dev-ai', 'IN_PROGRESS', 2),
                               ('old', 'greptile-apps', 'COMPLETED', 2),
                               ('older', 'github-actions', 'IN_PROGRESS', 3)]),
            pr(17, 5, earlier=[('old', 'cubic-dev-ai', 'IN_PROGRESS', 70),
                               ('old', 'github-advanced-security', 'QUEUED', 6),
                               ('head-17', 'sourcery-ai', 'IN_PROGRESS', 5)]),
        ]
        # (opener, resolved, author type of the latest comment)
        threads = {
            '4': [('cubic-dev-ai', False, 'Bot'), ('chatgpt-codex-connector', True, 'User'),
                  ('coderabbitai', False, 'Bot')],
            '5': [('coderabbitai', False, 'User')],
            '9': [('revix-ai-review', False, 'User'), ('revix-ai-review', False, 'User')],
            '10': [('revix-ai-review', False, 'User'), ('cubic-dev-ai', False, 'Bot')],
        }
        fixtures = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, fixtures)
        for number in threads:
            (Path(fixtures) / f'threads-{number}.json').write_text(json.dumps(
                {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [
                    {'isResolved': resolved, 'comments': {'nodes': [{'author': {'login': login}}]},
                     'latest': {'nodes': [{'author': {'__typename': latest}}]}}
                    for login, resolved, latest in threads[number]
                ]}}}}}))
        result = self.run_shell(f'fixtures={shlex.quote(fixtures)}\n' + r'''
gh() {
  local arg number
  for arg; do [[ $arg != number=* ]] || number=${arg#number=}; done
  printf 'gh %s\n' "$number" >>"$state_root/gh-calls"
  cat "$fixtures/threads-$number.json" 2>/dev/null ||
    printf '%s\n' '{"data":{"repository":{"pullRequest":{"reviewThreads":{"nodes":[]}}}}}'
}
state=$(cat)
show() {
  load_stale_rows "$state" 1
  for row in "${stale[@]}"; do printf 'queued %s\n' "${row%%$'\t'*}"; done
  for row in "${held[@]}"; do
    pr=${row%%$'\t'*}
    printf 'held %s: %s\n' "$pr" "${held_reasons[$pr]}"
  done
  printf 'deferred %s\n' "$deferred_review_count"
}
show
[[ ! -e $state_root/gh-calls ]] || exit 41
echo ---
printf '1\n' >"$wait_for_other_bots_file"
show
echo ---
sort "$state_root/gh-calls"
: >"$state_root/gh-calls"
show >/dev/null
echo ---
cat "$state_root/gh-calls"
# A new review from another bot can add threads, so its cache entry expires.
state=$(jq '.data.repository.pullRequests.nodes |= map(if .number == 5 then
  .reviews.nodes += [{author: {login: "cubic-dev-ai"}, state: "COMMENTED",
    submittedAt: "2026-11-13T21:00:00Z", commit: {oid: "head-5"}, body: "x"}] else . end)' <<<"$state")
show >/dev/null
echo ---
cat "$state_root/gh-calls"
''', {'data': {'repository': {'pullRequests': {'nodes': prs}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        disabled, enabled, first_calls, cached_calls, new_review_calls = (
            part.splitlines() for part in result.stdout.split('---\n'))
        # Off by default: every PR is queued.
        self.assertEqual(sorted(disabled), sorted(
            [f'queued {n}' for n in range(1, 18)] + ['deferred 0']))
        self.assertEqual(sorted(line for line in enabled if line.startswith('queued')),
                         ['queued 11', 'queued 12', 'queued 14', 'queued 17', 'queued 3', 'queued 5',
                          'queued 6', 'queued 7'])
        self.assertEqual(sorted(line for line in enabled if line.startswith('held')), sorted([
            'held 1: sourcery-ai still reviewing',
            'held 2: Codex has not reviewed this head yet',
            'held 4: 1 unresolved thread from cubic-dev-ai',
            'held 8: Codex still reviewing',
            'held 13: Codex still reviewing',
            'held 15: github-advanced-security still reviewing',
            'held 16: cubic-dev-ai still reviewing',
            'held 9: 2 unresolved threads from revix-ai-review, answered but not resolved',
            'held 10: 2 unresolved threads from cubic-dev-ai, revix-ai-review '
            '(1 answered but not resolved)',
        ]))
        self.assertIn('deferred 9', enabled)
        # Threads are only fetched for PRs no bot is still reviewing.
        self.assertEqual(first_calls, ['gh 10', 'gh 11', 'gh 12', 'gh 14', 'gh 17', 'gh 3', 'gh 4',
                                       'gh 5', 'gh 6', 'gh 7', 'gh 9'])
        self.assertEqual(cached_calls, [])
        self.assertEqual(new_review_calls, ['gh 5'])

    def test_codex_that_stopped_reviewing_the_repository_is_not_waited_for(self):
        now = datetime.now(timezone.utc)

        def at(minutes_ago):
            return (now - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')

        def pr(number, pushed, codex_updated):
            node = self.pr(number, head=f'head-{number}')
            node['commits']['nodes'][0]['commit']['committedDate'] = at(pushed)
            state = json.dumps({'code_review': {'commit_sha': 'head-old', 'status': 'completed'}})
            node['comments']['nodes'] = [{
                'author': {'login': 'chatgpt-codex-connector'},
                'body': f'<!-- codex-review-state:v1 {state} -->',
                'updatedAt': at(codex_updated)}]
            return node

        # OpenTubeX: Codex reviews were turned off, but the app stayed
        # installed. Codex ignored #1's head for 20 minutes.
        ignored, fresh = pr(1, 20, 40), pr(2, 2, 40)
        result = self.run_shell(r'''
state=$(cat)
show() { other_bot_activity | cut -f1,2; cat "$codex_off_file" 2>/dev/null || echo on; echo ---; }
show <<<"$state"
# The evidence is remembered after #1 closes.
jq '.data.repository.pullRequests.nodes |= map(select(.number == 2))' <<<"$state" | show
# Codex acting again turns the wait back on.
jq --arg now "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '.data.repository.pullRequests.nodes |= map(
  select(.number == 2) | .reactions.nodes = [{createdAt: $now,
    user: {login: "chatgpt-codex-connector[bot]"}}])' <<<"$state" | show
''', {'data': {'repository': {'pullRequests': {'nodes': [ignored, fresh]}}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        off, remembered, back_on, _ = result.stdout.split('---\n')
        self.assertEqual(off.splitlines(), ['1\t-', '2\t-', at(40)])
        self.assertEqual(remembered.splitlines(), ['2\t-', at(40)])
        self.assertEqual(back_on.splitlines(), ['2\tCodex has not reviewed this head yet', 'on'])

    def test_repository_list_leaves_out_archived_repositories(self):
        result = self.run_shell(r'''
gh() {
  case "$*" in
    'api user --jq .login') echo me ;;
    *'q=user:me '*) [[ $* == *archived:false* ]] && echo me/active ;;
    *user/orgs*) printf '%s\n' all-org selected-org ;;
    *orgs/all-org/installations*) echo all ;;
    *orgs/selected-org/installations*) echo selected ;;
    *orgs/all-org/repos*)
      jq -r "${@: -1}" <<<'[{"full_name": "all-org/live", "archived": false},
                            {"full_name": "all-org/old", "archived": true}]' ;;
    *'q=org:selected-org '*) [[ $* == *archived:false* ]] && echo selected-org/live ;;
  esac
}
list_repositories
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ['me/active', 'all-org/live', 'selected-org/live'])

    def test_status_lists_prs_held_for_other_bots_without_estimates(self):
        result = self.run_shell(r'''
snapshot() { printf '{}'; }
status_quota_available() { :; }
load_stale_rows() {
  stale=($'1\tnow\tb\th1\tFirst\t-')
  held=($'2\tnow\tb\th2\tSecond\t-')
  held_reasons=([2]='Codex still reviewing')
  queue_rows=("${held[@]}" "${stale[@]}")
}
active_review_rows() { :; }
approved_review_rows() { :; }
reviewed_rows() { :; }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
review_slot_estimates() { echo "slots for $1"; }
local_monitor_pid() { echo 123; }
show_status 60 | grep -E '^  #|Estimated'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Held rows keep their place in the queue order.
        self.assertEqual(result.stdout.splitlines(), [
            '  #2 Second (waiting for other bots: Codex still reviewing)',
            '  #1 First',
            'Estimated review starts: slots for 1',
        ])

    def test_pr_approved_during_quota_check_is_not_triggered(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { [[ -e $state_root/approved ]] && echo approved || echo open; }
prune_state_files() { :; }
load_stale_rows() {
  stale=()
  [[ $1 == approved ]] || stale=($'1\tnow\tbranch-1\thead-1\tfirst\t-')
}
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
remember_shared_expiry() { :; }
wait_until() { :; }
recent_review_request_expiry() { echo 0; }
desktop_notify() { :; }
# CodeRabbit approves the PR while the quota check waits for its reply.
query_quota() { : >"$state_root/approved"; quota_remaining=-1; }
gh() { echo "POSTED $*"; }
wait_on_empty_queue() { echo 'queue empty'; exit 0; }
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('POSTED', result.stdout)
        self.assertIn('queue empty', result.stdout)

    def test_clearing_authors_includes_bots_even_with_pull_title(self):
        self.assertEqual(self.rows('stale_rows', [self.pr(1, 'pull')],
                                   ': >"$excluded_authors_file"'), [1])

    def test_custom_authors_and_bot_aliases(self):
        setup = "printf '%s\\n' ' @APP/Dependabot[bot] ' '# comment' 'HUMAN' >\"$excluded_authors_file\""
        self.assertEqual(self.rows('eligible_rows', [self.pr(1, 'pull'),
                         self.pr(2, 'dependabot'), self.pr(3, 'Human')], setup), [1])

    def test_branch_and_draft_filters_still_apply(self):
        draft = self.pr(2)
        draft['isDraft'] = True
        self.assertEqual(self.rows('eligible_rows', [self.pr(1), draft, self.pr(3)],
                         'printf "branch-1\\n" >"$excluded_branches_file"'), [3])

    def test_excluded_title_patterns_leave_matching_prs_out(self):
        prs = [self.pr(1), self.pr(2), self.pr(3), self.pr(4)]
        prs[0]['title'] = 'chore(deps): bump gradle'
        prs[1]['title'] = 'Fix crash [Skip Review] on start'
        prs[2]['title'] = 'Release v1.2'
        prs[3]['title'] = 'Release v1.23'
        setup = ("printf '%s\\n' 'chore(deps)*' '*[skip review]*' 'release v1.?'"
                 ' >"$excluded_titles_file"')
        for function in ('stale_rows', 'eligible_rows'):
            with self.subTest(function=function):
                self.assertEqual(self.rows(function, prs, setup), [4])
                self.assertEqual(sorted(self.rows(function, prs)), [1, 2, 3, 4])

    def test_bot_author_without_a_seat_is_not_requested_again(self):
        # Vegsnap#94: a github-actions PR was skipped and re-requested every ten minutes.
        pr = self.pr(94, 'github-actions')
        pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'] = [{
            'name': 'CodeRabbit', 'status': 'COMPLETED', 'conclusion': 'SKIPPED',
            'checkSuite': {'app': {'slug': 'coderabbitai'}}, 'startedAt': '2026-11-16T14:05:43Z',
            'title': 'Review skipped: bot user not eligible for review',
            'summary': 'Result: Skipped - Review skipped: bot user not eligible for review',
        }]
        self.assertEqual(self.rows('stale_rows', [pr, self.pr(2)]), [2])
        self.assertEqual(self.rows('stale_rows', [self.pr(94, 'github-actions', head='new-head')]), [94])

    def test_file_limit_status_excludes_only_rejected_head(self):
        rejected = self.pr(1, description='Review skipped: 112 files exceed the limit of 100')
        self.assertEqual(self.rows('stale_rows', [rejected, self.pr(2)]), [2])
        self.assertEqual(self.rows('stale_rows', [self.pr(1, head='new-head')]), [1])
        # A manual review may still be possible when automatic reviews are disabled.
        self.assertEqual(self.rows('stale_rows', [self.pr(1, description='Review skipped: Auto reviews disabled')]), [1])

    def test_excluded_authors_and_skipped_heads_not_active_from_request_history(self):
        prs = [self.pr(1, 'dependabot'), self.pr(2),
               self.pr(3, description='Review skipped: 112 files exceed the limit of 100')]
        setup = 'for pr in 1 2 3; do printf "%s\\thead\\t%s\\n" "$pr" "$(date +%s)"; done >"$review_requests_file"'
        self.assertEqual(self.rows('state=$(cat); active_review_rows "$state"', prs, setup), [2])

    def test_excluded_authors_not_active_from_pending_status(self):
        prs = [self.pr(1, 'dependabot'), self.pr(2)]
        for pr in prs:
            pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'][0]['state'] = 'PENDING'
        self.assertEqual(self.rows('state=$(cat); active_review_rows "$state"', prs), [2])

    def test_cli_setting_persists_and_empty_overrides_defaults(self):
        result = self.run_shell('''
main --repo example/repo --set-excluded-authors 'Pull, @Dependabot[bot],app/pull'
excluded_authors_json
main --repo example/repo --set-excluded-authors ''
excluded_authors_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"dependabot"', result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith('[]'), result.stdout)

    def test_old_file_limit_status_does_not_end_new_request(self):
        result = self.run_shell('''
wait_for_github_quota() { :; }
gh() { printf '%s\\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-05T21:05:19Z","description":"Review skipped: 112 files exceed the limit of 100"}]}'; }
sleep() { exit 99; }
wait_for_review_completion 1162 2026-09-06T21:05:08Z head title
''')
        self.assertEqual(result.returncode, 99, result.stdout + result.stderr)

    def test_accepts_review_started_just_before_manual_request(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-23T13:48:04Z","state":"pending","description":"Review in progress"}]}'
  else
    printf '%s\n' '[]'
  fi
}
sleep() { exit 99; }
wait_for_acceptance 138 2026-09-23T13:48:07Z head title
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('accepted PR #138', result.stdout)

    def test_old_pending_status_does_not_accept_new_request(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-23T13:00:00Z","state":"pending","description":"Review in progress"}]}'
  else
    printf '%s\n' '[]'
  fi
}
sleep() { exit 99; }
wait_for_acceptance 138 2026-09-23T13:48:07Z head title
''')
        self.assertEqual(result.returncode, 99, result.stdout + result.stderr)

    def test_review_slot_estimates_learn_the_hourly_limit(self):
        result = self.run_shell(r'''
date() { echo 6100; }
review_slot_estimates 3 0
# Two reviews 35 s apart, then CodeRabbit reported its limit.
printf '6000\taccepted\n6035\taccepted\n6060\tlimited\n' >"$review_history_file"
review_slot_estimates 4 9600
review_slot_estimates 0 9600
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # A slot that opens is used after the monitor's safety margin.
        self.assertEqual(result.stdout.splitlines(), ['6100 6160 6220', '9600 9635 13260 13295'])

    def test_review_slot_estimates_ignore_skipped_reviews(self):
        result = self.run_shell(r'''
date() { echo 2000; }
# The second request was skipped, so the limit is one review an hour.
printf '%s\n' $'1000\taccepted' $'1035\taccepted' $'1040\tskipped' $'1060\tlimited' >"$review_history_file"
review_slot_estimates 3 4660
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split(), ['4660', '8320', '11980'])

    def test_review_slot_estimates_learn_how_late_an_open_slot_is_used(self):
        result = self.run_shell(r'''
date() { echo 4800; }
# The 1000 slot opened at 4600; the monitor used it 57 s later.
printf '%s\n' $'1000\taccepted' $'1035\taccepted' $'1060\tlimited' \
  $'4657\taccepted' $'4680\taccepted' $'4700\tlimited' >"$review_history_file"
review_slot_estimates 3 8320
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split(), ['8320', '8349', '11977'])

    def test_review_slot_estimates_raise_the_limit_after_a_plan_upgrade(self):
        result = self.run_shell(r'''
date() { echo 6400; }
# The old limit was two an hour; then three reviews ran within minutes. A
# fourth waits for the first of them to leave the hour.
printf '%s\n' $'1000\taccepted' $'1035\taccepted' $'1060\tlimited' \
  $'6000\taccepted' $'6035\taccepted' $'6070\taccepted' >"$review_history_file"
review_slot_estimates 2 0
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split(), ['9660', '9695'])

    def test_recording_review_request_keeps_queue_position(self):
        # A request CodeRabbit rejects for quota leaves the PR at the queue's head.
        for requeue_top in ('0', '1'):
            with self.subTest(requeue_top=requeue_top):
                result = self.run_shell(r'''
printf '%s\n' ''' + requeue_top + r''' >"$requeued_items_at_top_file"
printf '%s\n' 4 2 9 >"$queue_order_file"
printf '2\told\t1\n7\tother\t0\n' >"$requeued_heads_file"
record_review_request 2 head-2 123
clear_review_request 2 head-2
paste -sd ' ' "$queue_order_file"
sort "$requeued_heads_file"
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), ['4 2 9', '2\thead-2\t0', '7\tother\t0'])

    def test_monitor_order_update_does_not_overwrite_concurrent_gui_order(self):
        with tempfile.TemporaryDirectory() as state:
            state_root = Path(state) / 'coderabbit-review-queue'
            state_root.mkdir()
            order = state_root / 'example__repo-order.txt'
            lock_path = order.with_suffix(order.suffix + '.lock')
            order.write_text('1\n2\n3\n')
            with lock_path.open('w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                process = subprocess.Popen(
                    ['bash', '-c', (
                        'source "$1"\nconfigure_repo example/repo\n'
                        'printf "2\\told-head\\t0\\n" >"$requeued_heads_file"\n'
                        'position_requeued_pr 2 head-2'
                    ), 'test', str(SCRIPT)],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={**os.environ, 'XDG_STATE_HOME': state, 'XDG_RUNTIME_DIR': state},
                )
                order.write_text('3\n2\n1\n')
                fcntl.flock(lock, fcntl.LOCK_UN)
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stdout + stderr)
            self.assertEqual(order.read_text().splitlines(), ['2', '3', '1'])

    def test_monitor_rereads_queue_order_after_quota_check(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf 'snapshot\n'; }
load_stale_rows() {
  stale=()
  while IFS= read -r pr; do
    case $pr in
      1) stale+=($'1\tnow\tbranch-1\thead-1\tfirst\t-') ;;
      2) stale+=($'2\tnow\tbranch-2\thead-2\tsecond\t-') ;;
    esac
  done <"$queue_order_file"
}
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
remember_shared_expiry() { :; }
wait_until() { :; }
printf '1\n2\n' >"$queue_order_file"
query_quota() {
  quota_remaining=1
  printf '2\n1\n' >"$queue_order_file"
}
recent_review_request_expiry() { echo 0; }
desktop_notify() { :; }
gh() { echo 2026-10-27T11:04:04Z; }
wait_for_acceptance() {
  echo "Dispatched PR #$1"
  exit 0
}
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Dispatched PR #2', result.stdout)

    def test_check_quota_now_skips_the_remembered_wait_once(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf 'snapshot\n'; }
prune_state_files() { :; }
load_stale_rows() { stale=($'1\tnow\tbranch-1\thead-1\tfirst\t-'); }
latest_expiry() { echo 9999999999; }
printf '9999999999\n' >"$quota_expiry_file"
wait_until() { [[ -e $check_quota_now_file ]] || { echo "waited for $1"; exit 0; }; }
recent_review_request_expiry() { echo 0; }
query_quota() { echo "checked with marker: $([[ -e $check_quota_now_file ]] && echo yes || echo no)"; quota_remaining=-1; }
desktop_notify() { :; }
record_review_request() { :; }
gh() { echo 2026-10-27T11:04:04Z; }
wait_for_acceptance() {
  echo "Dispatched PR #$1, quota expiry file: $([[ -e $quota_expiry_file ]] && echo kept || echo cleared)"
  exit 0
}
main --repo example/repo --check-quota-now
[[ -e $check_quota_now_file ]] || exit 41
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('waited', result.stdout)
        self.assertIn('checked with marker: no', result.stdout)
        self.assertIn('Dispatched PR #1, quota expiry file: cleared', result.stdout)

    def test_wait_until_ends_when_a_quota_check_is_requested(self):
        result = self.run_shell(r'''
clock=100
date() { if [[ $* == '-u +%s' ]]; then echo "$clock"; else command date "$@"; fi; }
sleep() { clock=$((clock + $1)); (( clock < 130 )) || : >"$check_quota_now_file"; }
desktop_notify() { :; }
wait_until 3700 quiet
echo "woke at $clock"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('woke at 130', result.stdout)

    def test_fair_usage_and_free_plan_rate_limit_replies_are_understood(self):
        fair_usage = ("<!-- This is an auto-generated reply by CodeRabbit -->\n"
                      "You're currently rate limited under our [Fair Usage Limits Policy]"
                      "(https://docs.coderabbit.ai/management/rate-limits#fair-usage-limits-policy). "
                      "Your current included review allowance is based on your included PR review "
                      "attempts over the past 7 days. Your next review will be available in 47 minutes.")
        free_plan = ("> [!WARNING]\n> ## Review limit reached\n>\n"
                     "> You've used all free OSS reviews for now. Wait for the free limit to reset "
                     "to keep reviewing this public repository.\n>\n"
                     "> **Next included review available in 47 minutes.**")
        for body in (fair_usage, free_plan):
            with self.subTest(body=body[:40]):
                comments = [{'user': {'login': 'coderabbitai[bot]'}, 'created_at': '2026-11-13T15:04:27Z',
                             'updated_at': '2026-11-13T15:04:27Z', 'body': body}]
                result = self.run_shell("quota_row_from_comments 2026-11-13T15:04:21Z", comments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.split('\t'),
                                 ['0', '2026-11-13T15:04:27Z', '47', 'minutes\n'])
                pr = self.pr(3143)
                pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'},
                                            'updatedAt': '2026-11-13T15:04:27Z', 'body': body}]
                self.assertEqual(self.rows('timer_rows', [pr]), [3143])

    def test_chat_rate_limit_reply_is_understood(self):
        # OpenTubeX#3909: the quota check itself hit CodeRabbit's chat limit.
        body = ("<!-- This is an auto-generated reply by CodeRabbit -->\n### Rate Limit Exceeded\n\n"
                "`@D3SOX` have exceeded the limit for the number of chat messages per hour. "
                "Please wait **13 minutes and 24 seconds** before sending another message.\n\n"
                "CodeRabbit didn't process this message and won't process it later. "
                "Send it again after **2026-12-03 14:17:29 UTC**.")
        comments = [{'user': {'login': 'coderabbitai[bot]'}, 'created_at': '2026-12-03T14:04:04Z',
                     'updated_at': '2026-12-03T14:04:04Z', 'body': body}]
        result = self.run_shell("quota_row_from_comments 2026-12-03T14:03:58Z", comments)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '0\t2026-12-03T14:04:04Z\t804\tseconds\n')
        pr = self.pr(3909)
        pr['comments']['nodes'] = [{'author': {'login': 'coderabbitai'},
                                    'updatedAt': '2026-12-03T14:04:04Z', 'body': body}]
        self.assertEqual(self.rows('timer_rows', [pr]), [3909])

    def test_quota_check_reads_a_limit_coderabbit_edits_into_its_summary(self):
        # OpenTubeX#3870: CodeRabbit left the quota check unanswered and edited
        # its PR summary to "Review limit reached" instead.
        summary = {'user': {'login': 'coderabbitai[bot]'}, 'created_at': '2026-12-02T16:41:00Z',
                   'updated_at': '2026-12-02T18:33:12Z',
                   'body': ('<!-- This is an auto-generated comment: rate limited by coderabbit.ai -->\n'
                            '> ## Review limit reached\n>\n'
                            '> **Next included review available in 16 minutes.**')}
        result = self.run_shell("quota_row_from_comments 2026-12-02T18:24:33Z", [summary])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '0\t2026-12-02T18:33:12Z\t16\tminutes\n')
        result = self.run_shell("quota_row_from_comments 2026-12-02T18:34:00Z", [summary])
        self.assertEqual(result.stdout, '')

    def test_available_reply_voids_older_rate_limits(self):
        limited = {'author': {'login': 'coderabbitai'}, 'updatedAt': '2026-11-13T14:00:00Z',
                   'body': 'More reviews will be available in 59 minutes.'}
        available = {'author': {'login': 'coderabbitai'}, 'updatedAt': '2026-11-13T14:05:00Z',
                     'body': 'Your plan includes PR reviews. Reviews are available now.'}
        first, second = self.pr(1), self.pr(2)
        first['comments']['nodes'] = [limited]
        self.assertEqual(self.rows('timer_rows', [first, second]), [1])
        second['comments']['nodes'] = [available]
        self.assertEqual(self.rows('timer_rows', [first, second]), [])

    def test_monitor_triggers_next_review_while_previous_is_in_progress(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf '{}'; }
# GitHub's snapshot can lag, so the first PR still looks unreviewed.
stale_rows() { printf '1\tnow\tbranch-1\thead-1\tfirst\t-\n2\tnow\tbranch-2\thead-2\tsecond\t-\n'; }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
remember_shared_expiry() { :; }
wait_until() { :; }
query_quota() { quota_remaining=1; }
recent_review_request_expiry() { echo 0; }
desktop_notify() { :; }
gh() { echo 2026-10-27T11:04:04Z; }
wait_for_review_completion() {
  until [[ -f $state_root/release ]]; do sleep 0.05; done
}
wait_for_acceptance() {
  echo "Accepted PR #$1"
  if [[ $1 == 2 ]]; then
    [[ ! -f $state_root/release ]] || exit 98
    touch "$state_root/release"
    wait
    exit 0
  fi
}
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            result.stdout.count('Accepted PR #1'), 1, result.stdout,
        )
        self.assertIn('Accepted PR #2', result.stdout)

    def test_review_watcher_clears_request_and_marks_completed_head(self):
        for status, verified in [(0, True), (3, False), (4, False)]:
            with self.subTest(status=status):
                result = self.run_shell(rf'''
# Hold the watcher until the first check so it cannot finish too early.
wait_for_review_completion() {{
  until [[ -f $state_root/release ]]; do sleep 0.01; done
  return {status}
}}
monitor_snapshot() {{ printf '{{}}'; }}
stale_rows() {{ printf '42\tnow\tbranch\thead\ttitle\t-\n'; }}
record_review_request 42 head 123
watch_review_completion 42 now head title &
watcher=$!
review_watchers[42:head]=$watcher
load_stale_rows '{{}}'
echo "while running: ${{#stale[@]}}"
touch "$state_root/release"
while kill -0 "$watcher" 2>/dev/null; do sleep 0.01; done
load_stale_rows '{{}}'
echo "after exit: ${{#stale[@]}} watchers=${{#review_watchers[@]}}"
tail -n 1 "$review_requests_file"
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('while running: 0', result.stdout)
                self.assertIn(
                    f"after exit: {0 if verified else 1} watchers=0", result.stdout,
                )
                if status in (0, 3):
                    self.assertIn('42\thead\t0', result.stdout)
                else:
                    self.assertIn('42\thead\t123', result.stdout)

    def test_snapshot_cache_is_shared(self):
        result = self.run_shell(r'''
calls="$state_root/calls"
snapshot_remote() { echo called >>"$calls"; printf '{"value":1}\n'; }
snapshot 30
snapshot 30
wc -l <"$calls"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], '1')

    def test_snapshot_older_than_the_last_finished_review_is_fetched_again(self):
        result = self.run_shell(r'''
calls="$state_root/calls"
snapshot_remote() { echo called >>"$calls"; printf '{"value":1}\n'; }
snapshot 30
touch -d '5 seconds ago' "$snapshot_cache_file"
write_review_completion 42 head 'Finished PR'
snapshot 30
snapshot 30
wc -l <"$calls"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], '2')

    def test_monitor_state_records_reviewing_pr(self):
        result = self.run_shell(r'''
write_monitor_state reviewing 42 'fix the queue' 0
cat "$monitor_state_file"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'reviewing\t42\tfix the queue\t0\n')

    def test_remote_agent_progress_uses_ssh(self):
        result = self.run_shell(r'''
printf '%s\n' desktop >"$agent_host_file"
timeout() { shift; "$@"; }
ssh() { printf '%s\n' "$*"; cat; printf 'Codex Idle (12345678)\n'; }
agent_task_progress feature abc123
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('-o BatchMode=yes', result.stdout)
        self.assertIn('--task-progress', result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith('Codex Idle (12345678)'))

    def test_codex_state_ignores_malformed_session_lines(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
mkdir -p "$codex_sessions_root"
session=12345678-1234-1234-1234-123456789abc
file="$codex_sessions_root/rollout-test-$session.jsonl"
printf '%s\n' \
  '{"type":"event_msg","payload":{"type":"task_started","turn_id":"turn-1"}}' \
  'truncated json' >"$file"
codex_session_state "$session"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'running\n')

    def test_remote_progress_distinguishes_timeout_from_connection_failure(self):
        result = self.run_shell(r'''
printf 'desktop\n' >"$agent_host_file"
ssh_queue_command() { return "$remote_status"; }
for remote_status in 124 255 1; do
  agent_task_progress feature head
done
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'Remote agent status timed out (desktop)',
            'Remote agent host unavailable (desktop)',
            'Remote agent status query failed (desktop)',
        ])

    def test_codex_state_uses_current_continuation_rollout(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
codex_state_db="$state_root/state.sqlite"
mkdir -p "$codex_sessions_root"
session=12345678-1234-1234-1234-123456789abc
old="$codex_sessions_root/rollout-test-$session.jsonl"
current="$codex_sessions_root/rollout-test-${session}_turn.jsonl"
printf '%s\n' \
  '{"type":"event_msg","payload":{"type":"task_started","turn_id":"old"}}' \
  '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"old"}}' \
  >"$old"
printf '%s\n' \
  '{"type":"event_msg","payload":{"type":"task_started","turn_id":"current"}}' \
  >"$current"
python3 - "$codex_state_db" "$session" "$current" <<'PY'
import sqlite3
import sys
db, session, path = sys.argv[1:]
with sqlite3.connect(db) as connection:
    connection.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
    connection.execute('INSERT INTO threads VALUES (?, ?)', (session, path))
PY
codex_session_state "$session"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'running\n')

    def test_codex_match_uses_worktree_recorded_after_session_start(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
old="$state_root/old"
current="$state_root/current"
nested="$current/android"
mkdir -p "$codex_sessions_root" "$old" "$nested"
git -C "$current" init -q
git -C "$old" init -q
git -C "$old" remote add origin git@github.com:example/repo.git
git -C "$current" config user.email test@example.com
git -C "$current" config user.name Test
git -C "$current" config commit.gpgSign false
git -C "$current" remote add origin git@github.com:example/repo.git
touch "$current/file"
git -C "$current" add file
git -C "$current" commit -qm initial
git -C "$current" branch -M target-branch
head=$(git -C "$current" rev-parse HEAD)
session=12345678-1234-1234-1234-123456789abc
file="$codex_sessions_root/rollout-test-$session.jsonl"
printf '%s\n' \
  "{\"timestamp\":\"2026-09-10T12:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"originator\":\"Codex Desktop\",\"thread_source\":\"user\",\"id\":\"$session\",\"cwd\":\"$old\",\"git\":{\"repository_url\":\"git@github.com:example/repo.git\"}}}" \
  "{\"type\":\"event_msg\",\"payload\":{\"item\":{\"cwd\":\"file://$current\"}}}" \
  "{\"type\":\"event_msg\",\"payload\":{\"item\":{\"cwd\":\"file://$nested\"}}}" \
  >"$file"
matching_codex_session target-branch "$head"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('12345678-1234-1234-1234-123456789abc', result.stdout)

    def test_codex_match_finds_t3code_worktree_session(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
worktree="$state_root/.t3/worktrees/OpenTubeX/t3code-12345678"
mkdir -p "$codex_sessions_root" "$worktree"
git -C "$worktree" init -q
git -C "$worktree" remote add origin git@github.com:example/repo.git
git -C "$worktree" config user.email test@example.com
git -C "$worktree" config user.name Test
git -C "$worktree" config commit.gpgSign false
touch "$worktree/file"
git -C "$worktree" add file
git -C "$worktree" commit -qm initial
git -C "$worktree" branch -M target-branch
head=$(git -C "$worktree" rev-parse HEAD)
session=12345678-1234-1234-1234-123456789abc
printf '%s\n' "{\"timestamp\":\"2026-09-24T12:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"originator\":\"t3code_desktop\",\"id\":\"$session\",\"cwd\":\"$worktree\",\"git\":{\"repository_url\":\"git@github.com:example/repo.git\",\"branch\":\"t3code/12345678\"}}}" >"$codex_sessions_root/rollout-test-$session.jsonl"
matching_codex_session target-branch "$head"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('12345678-1234-1234-1234-123456789abc', result.stdout)

    def test_codex_match_uses_recent_task_database_before_rollout_scan(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
codex_state_db="$state_root/state.sqlite"
worktree="$state_root/worktree"
mkdir -p "$codex_sessions_root" "$worktree"
git -C "$worktree" init -q
git -C "$worktree" remote add origin git@github.com:example/repo.git
git -C "$worktree" config user.email test@example.com
git -C "$worktree" config user.name Test
git -C "$worktree" config commit.gpgSign false
touch "$worktree/file"
git -C "$worktree" add file
git -C "$worktree" commit -qm initial
git -C "$worktree" branch -M target-branch
head=$(git -C "$worktree" rev-parse HEAD)
session=12345678-1234-1234-1234-123456789abc
python3 - "$codex_state_db" "$worktree" "$session" <<'PY'
import sqlite3
import sys
db, cwd, session = sys.argv[1:]
with sqlite3.connect(db) as connection:
    connection.execute('CREATE TABLE threads (id TEXT, cwd TEXT, git_origin_url TEXT, git_branch TEXT, git_sha TEXT, originator TEXT, updated_at INTEGER, thread_source TEXT, rollout_path TEXT)')
    connection.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)',
        (session, cwd, 'git@github.com:example/repo.git', 't3code/original', 'old-head', 'T3 Code', 1, 'user'))
    connection.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)',
        ('subagent', cwd, 'git@github.com:example/repo.git', 'target-branch', 'old-head', 'T3 Code', 2, 'subagent'))
PY
rg() { return 1; }
matching_codex_session target-branch "$head"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('12345678-1234-1234-1234-123456789abc', result.stdout)

    def test_indexed_task_matches_temporary_review_worktree_without_global_scan(self):
        result = self.run_shell(r'''
codex_state_db="$state_root/state.sqlite"
old="$state_root/old"
current="$state_root/review"
mkdir -p "$old" "$current/android"
git -C "$old" init -q
git -C "$old" remote add origin git@github.com:example/repo.git
git -C "$current" init -q
git -C "$current" remote add origin git@github.com:example/repo.git
git -C "$current" config user.name Test
git -C "$current" config user.email test@example.com
git -C "$current" config commit.gpgSign false
git -C "$current" commit --allow-empty -qm initial
git -C "$current" branch -M target-branch
head=$(git -C "$current" rev-parse HEAD)
file="$state_root/task.jsonl"
printf '%s\n' "{\"type\":\"event_msg\",\"payload\":{\"item\":{\"cwd\":\"file://$current/android\"}}}" >"$file"
python3 - "$codex_state_db" "$old" "$file" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('CREATE TABLE threads (id TEXT,cwd TEXT,git_branch TEXT,git_sha TEXT,originator TEXT,thread_source TEXT,git_origin_url TEXT,updated_at INTEGER,rollout_path TEXT)')
    db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)', ('session',sys.argv[2],'old','old','T3 Code','user','git@github.com:example/repo.git',1,sys.argv[3]))
PY
rg() { echo 'unexpected global rollout scan' >&2; return 1; }
matching_codex_session target-branch "$head"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('unexpected global rollout scan', result.stderr)
        self.assertIn('session\t', result.stdout)

    def test_codex_match_finds_cli_sessions(self):
        for originator in ('codex-tui', 'codex_exec'):
            with self.subTest(originator=originator):
                result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
worktree="$state_root/worktree"
mkdir -p "$codex_sessions_root" "$worktree"
git -C "$worktree" init -q
git -C "$worktree" remote add origin git@github.com:example/repo.git
git -C "$worktree" config user.email test@example.com
git -C "$worktree" config user.name Test
git -C "$worktree" config commit.gpgSign false
touch "$worktree/file"
git -C "$worktree" add file
git -C "$worktree" commit -qm initial
git -C "$worktree" branch -M target-branch
head=$(git -C "$worktree" rev-parse HEAD)
session=12345678-1234-1234-1234-123456789abc
printf '%s\n' "{\"timestamp\":\"2026-09-24T12:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"originator\":\"''' + originator + r'''\",\"thread_source\":\"user\",\"id\":\"$session\",\"cwd\":\"$worktree\",\"git\":{\"repository_url\":\"git@github.com:example/repo.git\",\"branch\":\"target-branch\"}}}" >"$codex_sessions_root/rollout-test-$session.jsonl"
matching_codex_session target-branch "$head"
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('12345678-1234-1234-1234-123456789abc', result.stdout)

    def test_codex_progress_reads_current_agent_message_events(self):
        result = self.run_shell(r'''
codex_sessions_root="$state_root/sessions"
mkdir -p "$codex_sessions_root"
session=12345678-1234-1234-1234-123456789abc
file="$codex_sessions_root/rollout-test-$session.jsonl"
printf '%s\n' \
  '{"type":"event_msg","payload":{"type":"agent_message","message":"older progress"}}' \
  'truncated json' \
  '{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"AgentMessage","content":[{"type":"Text","text":"latest progress"}]}}}' \
  >"$file"
matching_codex_session() { printf '%s\t%s\n' "$session" "$state_root/worktree"; }
codex_session_state() { printf 'running\n'; }
codex_task_title() { echo 'Review task'; }
jq() { echo 'unexpected full transcript parse' >&2; return 99; }
codex_task_progress branch head
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('unexpected full transcript parse', result.stderr)
        self.assertEqual(
            result.stdout,
            'Running\tReview task\tlatest progress\n',
        )

    def test_codex_progress_uses_t3_display_title(self):
        result = self.run_shell(r'''
export T3CODE_HOME="$state_root/t3"
mkdir -p "$T3CODE_HOME/userdata"
python3 - "$T3CODE_HOME/userdata/state.sqlite" <<'PY'
import sqlite3
import sys
with sqlite3.connect(sys.argv[1]) as c:
    c.execute('CREATE TABLE projection_threads (thread_id TEXT, title TEXT, deleted_at TEXT)')
    c.execute('CREATE TABLE provider_session_runtime (thread_id TEXT, provider_name TEXT, resume_cursor_json TEXT)')
    c.execute("INSERT INTO projection_threads VALUES ('t3-thread', 'Smooth Android PiP Resize and Restore', NULL)")
    c.execute('INSERT INTO provider_session_runtime VALUES (?, ?, ?)', ('t3-thread', 'codex', '{"threadId":"session"}'))
PY
file="$state_root/rollout.jsonl"
printf '%s\n' '{"type":"event_msg","payload":{"type":"agent_message","message":"working"}}' >"$file"
matching_codex_session() { printf 'session\t/worktree\n'; }
codex_session_file() { echo "$file"; }
codex_session_state() { echo running; }
codex_task_title() { echo '[File: recording.mp4]'; }
codex_task_progress branch head
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, 'Running\tSmooth Android PiP Resize and Restore\tworking\n')

    def test_quota_check_reply_does_not_hide_a_later_triggered_review(self):
        # OpenTubeX#3164: a Fair Usage reply to an earlier quota check hid the
        # running review from both the active list and the queue.
        def reply(at, body):
            return {'author': {'login': 'coderabbitai'}, 'body': body,
                    'createdAt': at, 'updatedAt': at}
        limited = reply('2026-11-13T22:17:50Z', "You're currently rate limited under our Fair Usage "
                        'Limits Policy. Your next review will be available in 25 minutes.')
        available = reply('2026-11-13T22:44:01Z', 'Your plan includes PR reviews subject to rate '
                          'limits. Reviews are available now.')
        triggered = reply('2026-11-13T22:44:12Z', '<summary>Action performed</summary> Review triggered.')
        limited_again = reply('2026-11-13T22:45:00Z', "You're currently rate limited. Your next "
                              'review will be available in 10 minutes.')
        for name, comments, active in [
            ('limit superseded by availability and trigger', [limited, available, triggered], True),
            ('limit superseded by trigger alone', [limited, triggered], True),
            ('limited after the trigger', [triggered, limited_again], False),
        ]:
            with self.subTest(name):
                pr = self.pr(3164)
                pr['comments']['nodes'] = comments
                pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'] = [{
                    'name': 'CodeRabbit', 'status': 'IN_PROGRESS', 'conclusion': None,
                    'checkSuite': {'app': {'slug': 'coderabbitai'}},
                    'startedAt': '2026-11-13T22:44:29Z',
                }]
                self.assertEqual(bool(self.rows('active_review_rows "$(cat)"', [pr])), active)

    def test_completed_status_is_not_still_active(self):
        pr = self.pr(1535, description='Review completed')
        pr['comments']['nodes'] = [{
            'author': {'login': 'coderabbitai'},
            'body': 'Currently processing new changes in this PR. This may take a few minutes, please wait',
        }]
        pr['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'body': 'Review finished',
            'state': 'COMMENTED', 'commit': {'oid': 'head'},
        }]
        self.assertEqual(self.rows('active_review_rows "$(cat)"', [pr]), [])

    def test_completion_marker_moves_stale_snapshot_to_finished(self):
        pr = self.pr(1535, description='Review in progress')
        pr['comments']['nodes'] = [{
            'author': {'login': 'coderabbitai'},
            'body': 'Currently processing new changes in this PR. This may take a few minutes, please wait',
        }]
        result = self.run_shell(r'''
status_quota_available() { :; }
snapshot() { cat; }
agent_task_progress() { printf 'Claude Running\tTask for %s\tFixing\n' "$*"; }
write_review_completion 1535 head 'Finished PR'
show_status 0
''', {'data': {'repository': {'pullRequests': {'nodes': [pr]}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('Active reviews:', result.stdout)
        self.assertIn('Finished CodeRabbit reviews:\n  #1535 Finished PR', result.stdout)
        self.assertRegex(result.stdout, r'    Result: Review completed; syncing details\n'
                                        r'(    Checks: .*\n)?    Agent task: Claude Running\tTask for branch-1535 head\tFixing')

    def test_reviews_without_approval_or_open_feedback_are_finished(self):
        prs = [self.pr(number, description='Review completed') for number in (257, 238)]
        result = self.run_shell(r'''
status_quota_available() { :; }
snapshot() { cat; }
unresolved_coderabbit_rows() { :; }
agent_task_progress() { printf 'Claude Running\tTask for %s\tFixing\n' "$*"; }
write_review_completion 257 head 'Finished PR'
show_status 0
''', {'data': {'repository': {'pullRequests': {'nodes': prs}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('syncing details', result.stdout)
        for number in (257, 238):
            self.assertRegex(result.stdout, rf'  #{number} .*\n    Result: Reviewed; no open feedback\n'
                                            rf'(    Checks: .*\n)?    Agent task: Claude Running\tTask for branch-{number} head\tFixing')

    def test_validate_repo_rejects_missing_repository(self):
        result = self.run_shell(r'''
gh() { return 1; }
main --repo example/missing --validate-repo
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('could not be found', result.stderr)

    def test_validate_repo_accepts_exact_repository(self):
        result = self.run_shell(r'''
gh() { printf 'example/repo\n'; }
main --repo example/repo --validate-repo
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitor_restart_refreshes_prs_before_saved_quota_wait(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { echo 'current snapshot'; }
prune_state_files() {
  [[ $1 == 'current snapshot' ]] || exit 99
  touch "$state_root/refreshed"
}
wait_until() {
  [[ -f $state_root/refreshed ]] || exit 98
  echo "Waited for saved expiry $1"
  exit 0
}
printf '%s\n' "$(( $(date +%s) + 600 ))" >"$quota_expiry_file"
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Waited for saved expiry', result.stdout)

    def test_monitor_restart_restores_saved_wait_without_notification(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf '{}\n'; }
wait_until() { printf 'mode=%s\n' "${2:-notify}"; exit 0; }
printf '%s\n' "$(( $(date +%s) + 600 ))" >"$quota_expiry_file"
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('mode=quiet', result.stdout)

    def test_approved_review_rows_include_current_head(self):
        approved = self.pr(1)
        approved['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'},
            'body': 'No issues found',
            'state': 'APPROVED',
            'commit': {'oid': 'head'},
            'submittedAt': '2026-09-10T10:00:00Z',
        }]
        old_head = self.pr(2)
        old_head['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'},
            'body': 'No issues found',
            'state': 'APPROVED',
            'commit': {'oid': 'old'},
            'submittedAt': '2026-09-10T10:00:00Z',
        }]
        self.assertEqual(self.rows('state=$(cat); approved_review_rows "$state"',
                                   [approved, old_head]), [1])

    def test_reviewed_rows_ignore_empty_nonapproval_and_old_head_reviews(self):
        current = self.pr(1)
        current['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'body': 'Review findings',
            'state': 'COMMENTED', 'commit': {'oid': 'head'},
        }]
        old = self.pr(2)
        old['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'body': 'Old findings',
            'state': 'COMMENTED', 'commit': {'oid': 'old'},
        }]
        empty = self.pr(3)
        empty['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'body': '  ',
            'state': 'COMMENTED', 'commit': {'oid': 'head'},
        }]
        self.assertEqual(self.rows('reviewed_rows', [current, old, empty]), [1])

    def test_empty_body_approval_is_scanned_for_unresolved_feedback(self):
        approved = self.pr(4)
        approved['reviews']['nodes'] = [{
            'author': {'login': 'coderabbitai'}, 'body': '',
            'state': 'APPROVED', 'commit': {'oid': 'head'},
        }]
        self.assertEqual(self.rows('reviewed_rows', [approved]), [4])

    def test_approved_review_completion_reports_approval_with_feedback(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-23T07:43:56Z","description":"Review completed"}]}'
  elif [[ $* == *'/reviews?'* ]]; then
    printf '%s\n' '[[{"user":{"login":"coderabbitai[bot]"},"state":"APPROVED","commit_id":"head","submitted_at":"2026-09-23T07:43:57Z","body":""}]]'
  else
    printf '%s\n' '[[]]'
  fi
}
unresolved_coderabbit_rows() { printf 'thread-1\tfile\t1\tfalse\n'; }
desktop_notify() { printf 'NOTIFY: %s | %s\n' "$1" "$2"; }
sleep() { exit 99; }
wait_for_review_completion 42 2026-09-23T07:43:46Z head title
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('approved', result.stdout.lower())
        self.assertIn('feedback', result.stdout.lower())

    def test_review_body_nitpick_counts_as_feedback(self):
        result = self.run_shell(r'''
gh() {
  printf '%s\n' '{"data":{"repository":{"pullRequest":{"headRefOid":"head","reviews":{"nodes":[{"id":"review-1","state":"COMMENTED","body":"<details><summary>🧹 Nitpick comments (1)</summary>\nFix the fixture.</details>","author":{"login":"coderabbitai"},"commit":{"oid":"head"}},{"id":"review-2","state":"APPROVED","body":"","author":{"login":"coderabbitai"},"commit":{"oid":"head"}}]},"reviewThreads":{"nodes":[],"pageInfo":{"hasNextPage":false,"endCursor":null}}}}}}'
}
unresolved_coderabbit_rows 1527
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('nitpick:review-1', result.stdout)

    def test_approved_review_completion_reports_clean_approval(self):
        result = self.run_shell(r'''
wait_for_github_quota() { :; }
gh() {
  if [[ $* == *'/status'* ]]; then
    printf '%s\n' '{"statuses":[{"context":"CodeRabbit","created_at":"2026-09-23T07:43:56Z","description":"Review completed"}]}'
  elif [[ $* == *'/reviews?'* ]]; then
    printf '%s\n' '[[{"user":{"login":"coderabbitai[bot]"},"state":"APPROVED","commit_id":"head","submitted_at":"2026-09-23T07:43:57Z","body":""}]]'
  else
    printf '%s\n' '[[]]'
  fi
}
unresolved_coderabbit_rows() { :; }
desktop_notify() {
  [[ -s $review_completion_file ]] || exit 97
  printf 'NOTIFY: %s | %s\n' "$1" "$2"
}
sleep() { exit 99; }
wait_for_review_completion 42 2026-09-23T07:43:46Z head title
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('CodeRabbit approved PR', result.stdout)
        self.assertIn('no unresolved feedback', result.stdout)

    def test_cached_status_reuses_one_minute_snapshot(self):
        result = self.run_shell(r'''
snapshot() { printf '%s\n' "$1" >"$state_root/snapshot-age"; printf '{}'; }
status_quota_available() { :; }
load_stale_rows() { stale=(); }
active_review_rows() { :; }
approved_review_rows() { :; }
reviewed_rows() { :; }
show_status 60
cat "$state_root/snapshot-age"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], '60')

    def test_status_estimates_review_starts_only_while_monitor_runs(self):
        result = self.run_shell(r'''
snapshot() { printf '{}'; }
status_quota_available() { :; }
load_stale_rows() { stale=($'7\tnow\tb\th7\tReviewing\t-' $'1\tnow\tb\th1\tFirst\t-' $'2\tnow\tb\th2\tSecond\t-'); queue_rows=("${stale[@]}"); }
active_review_rows() { printf '7\tReviewing\n'; }
approved_review_rows() { :; }
reviewed_rows() { :; }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
review_slot_estimates() { echo "slots for $1"; }
local_monitor_pid() { return 1; }
show_status 60 | grep -c 'Estimated review starts' || true
local_monitor_pid() { echo 123; }
show_status 60 | grep 'Estimated review starts'
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['0', 'Estimated review starts: slots for 2'])

    def test_status_lists_when_each_pr_was_opened(self):
        result = self.run_shell(r'''
snapshot() { printf '%s' '{"data":{"repository":{"pullRequests":{"nodes":[
  {"number":7,"createdAt":"2026-11-18T09:40:03Z"},{"number":8}]}}}}'; }
status_quota_available() { :; }
load_stale_rows() { stale=(); held=(); }
active_review_rows() { :; }
approved_review_rows() { :; }
reviewed_rows() { :; }
check_summary_rows() { :; }
show_status 60 | grep 'PRs opened'
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'PRs opened: 7=1794994803')

    def test_status_estimates_start_after_the_monitors_own_wait(self):
        result = self.run_shell(r'''
snapshot() { printf '{}'; }
status_quota_available() { :; }
load_stale_rows() { stale=($'1\tnow\tb\th1\tFirst\t-'); queue_rows=("${stale[@]}"); }
active_review_rows() { :; }
approved_review_rows() { :; }
reviewed_rows() { :; }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
review_slot_estimates() { echo "from $2"; }
local_monitor_pid() { echo 123; }
wake=$(( $(date -u +%s) + 180 ))
printf 'waiting\t\t\t%s\n' "$wake" >"$monitor_state_file"
[[ $(show_status 60 | grep 'Estimated review starts') == "Estimated review starts: from $wake" ]]
printf 'checking\t1\tFirst\t0\n' >"$monitor_state_file"
show_status 60 | grep 'Estimated review starts'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['Estimated review starts: from 0'])

    def test_finished_reviews_summarize_ci_checks(self):
        result = self.run_shell(r'''
snapshot() { cat <<'JSON'
{"data":{"repository":{"pullRequests":{"nodes":[{"number":42,"title":"fix review","commits":{"nodes":[{"commit":{"statusCheckRollup":{"contexts":{"nodes":[
  {"name":"build","status":"COMPLETED","conclusion":"SUCCESS"},
  {"name":"notes","status":"COMPLETED","conclusion":"CANCELLED","startedAt":"2026-10-31T09:20:54Z","checkSuite":{"workflowRun":{"workflow":{"name":"Release Note"}}}},
  {"name":"notes","status":"COMPLETED","conclusion":"SUCCESS","startedAt":"2026-10-31T09:21:24Z","checkSuite":{"workflowRun":{"workflow":{"name":"Release Note"}}}},
  {"name":"notes","status":"COMPLETED","conclusion":"FAILURE","startedAt":"2026-10-31T09:20:00Z","checkSuite":{"workflowRun":{"workflow":{"name":"Other"}}}},
  {"name":"rerun","status":"COMPLETED","conclusion":"SUCCESS","startedAt":"2026-10-31T09:20:00Z"},
  {"databaseId":7,"name":"retry","status":"COMPLETED","conclusion":"CANCELLED","startedAt":"2026-10-31T09:51:42Z"},
  {"databaseId":9,"name":"retry","status":"COMPLETED","conclusion":"SUCCESS","startedAt":"2026-10-31T09:37:27Z"},
  {"name":"rerun","status":"QUEUED","conclusion":null},
  {"name":"docs","status":"COMPLETED","conclusion":"SKIPPED"},
  {"name":"lint","status":"COMPLETED","conclusion":"FAILURE"},
  {"name":"test","status":"IN_PROGRESS","conclusion":null},
  {"context":"CodeRabbit","state":"SUCCESS"},
  {"context":"deploy","state":"PENDING"},
  {"context":"legacy","state":"ERROR"},
  {}
]}}}}]}},{"number":43,"title":"no checks"}]}}}}
JSON
}
status_quota_available() { :; }
load_stale_rows() { stale=(); }
active_review_rows() { :; }
approved_review_rows() { printf '42\tfix review\n43\tno checks\n'; }
reviewed_rows() { :; }
show_status 60
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            '  #42 fix review\n    Result: Approved\n'
            '    Checks: 5/11 passed, 3 failed, 3 pending\n    Agent task: —\n'
            '  #43 no checks\n    Result: Approved\n    Agent task: —',
            result.stdout,
        )

    def test_approved_reviews_show_their_agent_task(self):
        result = self.run_shell(r'''
snapshot() { printf '%s\n' '{"data":{"repository":{"pullRequests":{"nodes":[
  {"number":2580,"title":"sliders","headRefName":"caption-style-sliders","headRefOid":"aaa"},
  {"number":2576,"title":"tooltips","headRefName":"fix-tooltip-positioning","headRefOid":"bbb"},
  {"number":2577,"title":"no task","headRefName":"other","headRefOid":"ccc"}]}}}}'; }
status_quota_available() { :; }
load_stale_rows() { stale=(); }
active_review_rows() { :; }
approved_review_rows() { printf '2580\tsliders\n2576\ttooltips\n2577\tno task\n'; }
reviewed_rows() { :; }
agent_task_progress() {
  case $1 in
    caption-style-sliders) printf 'Claude Idle\tCaption sliders\tWaiting on CI\n' ;;
    fix-tooltip-positioning) printf 'Claude Running\tTooltip fix\tFixing lint\n' ;;
    *) printf 'No matching task\n' ;;
  esac
}
show_status 60
ls "$state_root" | grep -c task-progress || true
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            '  #2580 sliders\n    Result: Approved\n    Agent task: Claude Idle\tCaption sliders\tWaiting on CI\n'
            '  #2576 tooltips\n    Result: Approved\n    Agent task: Claude Running\tTooltip fix\tFixing lint\n'
            '  #2577 no task\n    Result: Approved\n    Agent task: No matching task',
            result.stdout,
        )
        self.assertEqual(result.stdout.splitlines()[-1], '0')

    def test_review_threads_of_all_prs_are_checked_at_once(self):
        # One request takes over half a second on a small monitor host.
        prs = [self.pr(number, head=f'head-{number}') for number in (1, 2, 3)]
        result = self.run_shell(r'''
echo 1 >"$wait_for_other_bots_file"
other_bot_activity() { printf '%s\t-\tkey\n' 1 2 3; }
stale_rows() { printf '%s\tupdated\tbranch\thead\ttitle\t-\n' 1 2 3; }
gh() {
  local pr attempt
  [[ $* =~ number=([0-9]+) ]] && pr=${BASH_REMATCH[1]}
  : >"$state_root/started-$pr"
  for attempt in {1..50}; do
    [[ -e $state_root/started-1 && -e $state_root/started-2 && -e $state_root/started-3 ]] && break
    sleep 0.1
  done
  # Checked alone, or a failed request.
  (( attempt < 50 && pr != 3 )) || return 1
  jq -n --argjson pr "$pr" '{data: {repository: {pullRequest: {reviewThreads: {nodes: [
    {isResolved: ($pr == 1), comments: {nodes: [{author: {login: "bot"}}]},
     latest: {nodes: [{author: {__typename: "Bot"}}]}}]}}}}}'
}
load_stale_rows "$(cat)"
for pr in 1 2 3; do printf '%s=%s\n' "$pr" "${held_reasons[$pr]:-}"; done
cut -f1,4 "$other_review_threads_file" | sort
''', {'data': {'repository': {'pullRequests': {'nodes': prs}}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second, third, *cached = result.stdout.splitlines()
        self.assertEqual(first, '1=')
        self.assertRegex(second, r'^2=.*bot')
        self.assertEqual(third, '3=Could not check other review threads')
        # Checks that run at once must not drop each other's cached result.
        self.assertEqual(cached, ['1\t0', '2\t1'])

    def test_agent_tasks_of_all_finished_reviews_are_looked_up_at_once(self):
        # One lookup can take 45 seconds; in sequence they exceeded the web page's limit.
        result = self.run_shell(r'''
snapshot() { printf '%s\n' '{"data":{"repository":{"pullRequests":{"nodes":[
  {"number":42,"title":"unresolved","headRefName":"a","headRefOid":"aaa"},
  {"number":43,"title":"running","headRefName":"b","headRefOid":"bbb"},
  {"number":44,"title":"idle","headRefName":"c","headRefOid":"ccc"},
  {"number":45,"title":"approved","headRefName":"d","headRefOid":"ddd"}]}}}}'; }
status_quota_available() { :; }
load_stale_rows() { stale=(); }
active_review_rows() { :; }
approved_review_rows() { printf '45\tapproved\n'; }
reviewed_rows() { printf '42\ta\taaa\tunresolved\n43\tb\tbbb\trunning\n44\tc\tccc\tidle\n'; }
unresolved_coderabbit_rows() { [[ $1 == 45 ]] || printf 'thread-1\tfile\t1\tfalse\n'; }
agent_task_progress() {
  local attempt
  : >"$state_root/started-$1"
  for attempt in {1..30}; do
    [[ -e $state_root/started-a && -e $state_root/started-b &&
      -e $state_root/started-c && -e $state_root/started-d ]] && break
    sleep 0.1
  done
  (( attempt < 30 )) || { echo 'Looked up alone'; return; }
  if [[ $1 == b ]]; then echo 'Codex Running'; else echo 'Codex Idle'; fi
}
show_status 60
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            '  #42 unresolved\n    Result: 1 unresolved\n    Agent task: Codex Idle\n'
            '  #43 running\n    Result: 1 unresolved\n    Agent task: Codex Running\n'
            '  #44 idle\n    Result: 1 unresolved\n    Agent task: Codex Idle\n'
            '  #45 approved\n    Result: Approved\n    Agent task: Codex Idle',
            result.stdout,
        )

    def test_approved_pr_under_review_again_shows_only_in_the_queue(self):
        result = self.run_shell(r'''
snapshot() { printf '%s\n' '{"data":{"repository":{"pullRequests":{"nodes":[
  {"number":2573,"title":"queued","headRefName":"a","headRefOid":"aaa"},
  {"number":2574,"title":"active","headRefName":"b","headRefOid":"bbb"},
  {"number":2575,"title":"done","headRefName":"c","headRefOid":"ccc"}]}}}}'; }
status_quota_available() { :; }
load_stale_rows() { stale=($'2573\tupdated\ta\taaa\tqueued\t-'); queue_rows=("${stale[@]}"); }
active_review_rows() { printf '2574\tactive\n'; }
approved_review_rows() { printf '2573\tqueued\n2574\tactive\n2575\tdone\n'; }
reviewed_rows() { :; }
agent_task_progress() { printf 'Claude Idle\tTask\tDone\n'; }
show_status 60
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('  #2575 done\n    Result: Approved', result.stdout)
        for pr in ('2573 queued', '2574 active'):
            self.assertNotIn(f'#{pr}\n    Result:', result.stdout)

    def test_active_follow_up_review_is_not_also_finished(self):
        pr = self.pr(42, head='new-head')
        context = pr['commits']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'][0]
        context['state'] = 'PENDING'
        context['description'] = 'Review in progress'
        result = self.run_shell(r'''
snapshot() { cat; }
status_quota_available() { :; }
unresolved_coderabbit_rows() { :; }
agent_task_progress() { printf 'Codex Idle\tReview task\tdone\n'; }
latest_expiry() { printf '0\n'; }
shared_expiry() { printf '0\n'; }
show_status 60
''', {'data': {'repository': {'pullRequests': {'nodes': [pr]}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'Active reviews:\n  #42 .*\n    Agent task: Codex Idle\tReview task\tdone\n')
        self.assertNotIn('Finished CodeRabbit reviews:\n  #42 ', result.stdout)

    def test_repository_casing_ignores_longer_sibling_repository(self):
        result = self.run_shell(r'''
touch "$state_root/Acme__Widget-Pro-snapshot.lock" "$state_root/Acme__Widget-Pro-ignore-drafts"
configure_repo acme/widget
printf '%s %s\n' "$repo" "$repo_key"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'acme/widget acme__widget')

    def test_disabled_notifications_skip_notify_send(self):
        for setting, expected in (('', 'sent'), ('1', 'sent'), ('0', '')):
            with self.subTest(setting=setting):
                result = self.run_shell(f'''
[[ -z "{setting}" ]] || printf '%s\\n' "{setting}" >"$notifications_file"
notify-send() {{ echo sent >&3; }}
desktop_notify Title Message 3>&1
''')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_repository_state_suffixes_cover_every_state_file(self):
        result = self.run_shell('printf "%s\\n" "$repo_state_suffixes"')
        self.assertEqual(result.returncode, 0, result.stderr)
        import re
        pattern = re.compile(f'^({result.stdout.strip()})$')
        sources = '\n'.join(path.read_text() for path in (SCRIPT.parent / 'lib').glob('*.sh'))
        sources += '\n'.join(path.read_text() for path in SCRIPT.parent.glob('*.py'))
        suffixes = set(re.findall(r'\$state_root/\$repo_key-([a-z][a-z0-9.-]*[a-z])', sources))
        suffixes |= set(re.findall(r"replace\('/', '__'\)\}-([a-z][a-z0-9.-]*[a-z])", sources))
        self.assertGreater(len(suffixes), 20)
        self.assertEqual(sorted(name for name in suffixes if not pattern.match(name)), [])

    def test_locks_and_pid_files_use_the_runtime_directory(self):
        result = self.run_shell(r'''
printf '%s\n' "$monitor_pid_file" "$monitor_lock_file"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in result.stdout.split():
            self.assertFalse(path.startswith('/tmp/'), path)
        source = '\n'.join(path.read_text() for path in (SCRIPT.parent / 'lib').glob('*.sh'))
        self.assertNotRegex(source, r'"/tmp/[^"]*\.(lock|pid|status)"')

    def test_remote_command_runs_under_bash_whatever_the_login_shell(self):
        result = self.run_shell(r'''
ssh() { printf 'args: %s\n' "$*"; cat; }
ssh_queue_command desktop --task-progress $'multi\nline'
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('-o ServerAliveInterval=15', result.stdout)
        self.assertTrue(result.stdout.splitlines()[0].endswith('-- desktop bash -s'), result.stdout)
        command = result.stdout.split('\n', 1)[1]
        check = subprocess.run(
            ['bash', '-c', 'coderabbit-review-queue() { printf "<%s>" "$@"; }\n'
             + command.replace('[[ -x $queue ]] || exit 127', ':')
                      .replace('exec "$queue"', 'coderabbit-review-queue')],
            text=True, capture_output=True,
        )
        self.assertEqual(check.stdout, '<--repo><example/repo><--task-progress><multi\nline>')

    def test_claude_session_running_a_long_tool_is_not_idle(self):
        result = self.run_shell(r'''
python3() { return 1; }
claude_agents_json() { echo '[]'; }
file="$state_root/session.jsonl"
cat >"$file" <<'JSON'
{"type":"user","message":{"content":"run the tests"}}
{"type":"assistant","message":{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"a"}]}}
{"type":"assistant","message":{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"b"}]}}
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"a"}]}}
JSON
touch -d '-10 minutes' "$file"
echo "long tool: $(claude_session_state session "$file")"
touch -d '-1 hour' "$file"
echo "dead tool: $(claude_session_state session "$file")"
echo '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"b","is_error":true}]}}' >>"$file"
echo 'partial' >>"$file"
touch -d '-10 minutes' "$file"
echo "interrupted: $(claude_session_state session "$file")"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'long tool: running', 'dead tool: idle', 'interrupted: idle'])

    def test_notification_sound_uses_configured_file_and_volume(self):
        result = self.run_shell(r'''
sound="$state_root/custom.ogg"
touch "$sound"
printf '%s\n' "$sound" >"$notify_sound_path_file"
printf '25\n' >"$notify_sound_volume_file"
pw-play() { printf '<%s>' "$@" >"$state_root/player-args"; }
play_notification_sound
cat "$state_root/player-args"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<--volume><0.25>', result.stdout)
        self.assertIn('custom.ogg>', result.stdout)

    def test_notification_sound_defaults_to_30_percent(self):
        result = self.run_shell(r'''
sound="$state_root/custom.ogg"
touch "$sound"
printf '%s\n' "$sound" >"$notify_sound_path_file"
pw-play() { printf '<%s>' "$@" >"$state_root/player-args"; }
play_notification_sound
cat "$state_root/player-args"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<--volume><0.30>', result.stdout)

    def test_quota_wait_replaces_checking_monitor_state(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf '{}'; }
load_stale_rows() { stale=($'42\tnow\tbranch\thead\ttitle\t-'); }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
remember_shared_expiry() { :; }
query_quota() {
  quota_remaining=0
  quota_expiry=$(( $(date +%s) + 600 ))
}
wait_until() {
  cat "$monitor_state_file"
  exit 0
}
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'waiting\t\t\t\d+')
        self.assertNotIn('checking\t42', result.stdout)

    def test_quota_check_keeps_waiting_for_a_late_answer(self):
        # OpenTubeX#3867: CodeRabbit answered after six and a half minutes,
        # after the monitor had given up and gone back to waiting.
        result = self.run_shell(r'''
quota_delay_notice=0
desktop_notify() { echo "notified: $1"; }
poll_github_quota() { :; }
quota_poll_sleep() { :; }
gh() { printf '{"created_at":"%s"}\n' "$(date -u +%FT%TZ)"; }
issue_comments() {
  echo poll >>"$state_root/polls"
  if (( $(wc -l <"$state_root/polls") < 4 )); then echo '[]'; return; fi
  jq -n --arg at "$(date -u +%FT%TZ)" '[{user: {login: "coderabbitai[bot]"},
    body: "Reviews are available now.", created_at: $at}]'
}
query_quota 42 title 2>&1
echo "status $? after $(wc -l <"$state_root/polls")"
quota_answer_window=0
issue_comments() { echo '[]'; }
query_quota 42 title 2>&1 || echo "status $?"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'Checking CodeRabbit quota on PR #42: title',
            'CodeRabbit has not answered the quota check after five minutes; still waiting.',
            'notified: CodeRabbit quota check delayed',
            'CodeRabbit reports reviews are available now.',
            'status 0 after 4',
            'Checking CodeRabbit quota on PR #42: title',
            'CodeRabbit did not answer the quota check within 30 minutes; asking again in two minutes.',
            'status 1',
        ])

    def test_late_answer_to_an_abandoned_quota_check_is_used(self):
        # OpenTubeX#3867: CodeRabbit answered after 32 minutes, and the
        # monitor asked again seven seconds later.
        result = self.run_shell(r'''
poll_github_quota() { :; }
quota_poll_sleep() { :; }
gh() { echo posted >&2; printf '{"created_at":"%s"}\n' "$(date -u +%FT%TZ)"; }
asked=$(date -u -d '32 minutes ago' +%FT%TZ)
issue_comments() {
  jq -n --arg body "@coderabbitai rate limit"$'\n\n'"$queue_comment_footer" \
    --arg asked "$asked" --arg now "$(date -u +%FT%TZ)" '
    [{user: {login: "D3SOX"}, body: $body, created_at: $asked},
     {user: {login: "coderabbitai[bot]"}, body: "Reviews are available now.", created_at: $now}]'
}
quota_unanswered_checks=($'42\t'"$asked")
query_quota 42 title 2>&1
# The answer is used once; the next check asks again.
query_quota 42 title 2>&1 | grep posted
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'Checking CodeRabbit quota on PR #42: title',
            'CodeRabbit answered the earlier quota check on PR #42 late.',
            'CodeRabbit reports reviews are available now.',
            'posted',
        ])

    def test_late_answer_on_another_pr_ends_the_quota_check(self):
        # OpenTubeX#4086: CodeRabbit answered a cancelled check 20 minutes
        # late while the monitor waited for its check on OpenTubeX#4090.
        result = self.run_shell(r'''
poll_github_quota() { :; }
quota_poll_sleep() { echo slept >>"$state_root/polls"; }
gh() { printf '{"created_at":"%s"}\n' "$(date -u +%FT%TZ)"; }
desktop_notify() { :; }
issue_comments() {
  echo "$1" >>"$state_root/fetched"
  if [[ $1 == 41 && -s $state_root/polls ]]; then
    jq -n --arg now "$(date -u +%FT%TZ)" '[{user: {login: "coderabbitai[bot]"},
      body: "More reviews will be available in 3 minutes.", created_at: $now}]'
  else
    echo '[]'
  fi
}
quota_unanswered_checks=($'41\t'"$(date -u -d '20 minutes ago' +%FT%TZ)"
  $'41\t'"$(date -u -d '2 hours ago' +%FT%TZ)")
query_quota 42 title 2>&1
echo "expires in $(( quota_expiry - $(date -u +%s) )) s, ${#quota_unanswered_checks[@]} left"
sort "$state_root/fetched" | uniq -c | awk '{print $2 ": " $1}'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[:3], [
            'Checking CodeRabbit quota on PR #42: title',
            'CodeRabbit answered the earlier quota check on PR #41 late.',
            'CodeRabbit reports no reviews currently available.',
        ])
        self.assertRegex(lines[3], r'^expires in (23[0-9]|240) s, 0 left$')
        # Before posting and at each of two polls, once per PR; the two-hour-old
        # check is dropped.
        self.assertEqual(lines[4:], ['41: 3', '42: 3'])

    def test_failed_or_cancelled_quota_check_waits_where_check_now_can_end_it(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
cleanup_monitor() { :; }
monitor_snapshot() { printf '{}'; }
load_stale_rows() { stale=($'42\tnow\tbranch\thead\ttitle\t-'); }
latest_expiry() { echo 0; }
shared_expiry() { echo 0; }
remember_shared_expiry() { :; }
defer_recent_review_request() { return 1; }
query_quota() { return 1; }
sleep() { echo 'slept instead' >&2; exit 99; }
wait_until() {
  [[ $1 == 0 ]] && return
  printf '%s %s\n' "$(( $1 - $(date -u +%s) ))" "$2"
  cut -f1 "$monitor_state_file"
  exit 0
}
main --repo example/repo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'^1(19|20) quiet\nwaiting\n$')

    def test_normal_quota_checks_do_not_send_desktop_notifications(self):
        for row in ('-1\tnow\t0\tminutes', '0\tnow\t10\tminutes'):
            with self.subTest(row=row):
                result = self.run_shell(rf'''
desktop_notify() {{ echo "unexpected notification: $1" >&2; return 99; }}
gh() {{
  if [[ $* == *"-X POST"* ]]; then
    printf '%s\n' '{{"created_at":"now"}}'
  else
    printf '[]\n'
  fi
}}
quota_row_from_comments() {{ printf '%b\n' '{row}'; }}
query_quota 42 title
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn('unexpected notification', result.stderr)

    def test_quota_check_waits_on_a_recent_unanswered_check_instead_of_asking_again(self):
        # OpenTubeX#3867: CodeRabbit answered up to 17 minutes late, and every
        # retry or monitor restart posted another "rate limit" comment.
        result = self.run_shell(r'''
desktop_notify() { :; }
poll_github_quota() { :; }
# Ends the wait after the first poll.
quota_poll_sleep() { exit 0; }
gh() { [[ $* == *"-X POST"* ]] && echo posted >&2; printf '{"created_at":"%s"}\n' "$(date -u +%FT%TZ)"; }
check() {
  asked=$1 reply=$2
  issue_comments() {
    jq -n --arg body "@coderabbitai rate limit"$'\n\n'"$queue_comment_footer" \
      --arg at "$(date -u -d "$asked" +%FT%TZ)" --arg reply "$reply" '
      [{user: {login: "D3SOX"}, body: $body, created_at: $at}]
      + if $reply == "" then [] else [{user: {login: "coderabbitai[bot]"},
          body: "Reviews are available now.", created_at: $reply}] end'
  }
  query_quota 42 title 2>&1 | grep -E 'posted|Still waiting|Cancelled' | sed 's/ at .*//' || :
  echo ---
}
check '25 minutes ago' ''
check '40 minutes ago' ''
check '10 minutes ago' "$(date -u +%FT%TZ)"
# A cancelled check is not waited on again.
date -u +%FT%TZ >"$quota_check_cancelled_file"
check '10 minutes ago' ''
# Cancelling from the GUI while the monitor waits for the answer.
gh() { printf '{"created_at":"2026-12-02T17:15:35Z"}\n'; : >"$quota_check_cancelled_file"; echo posted >&2; }
check '40 minutes ago' ''
cat "$quota_check_cancelled_file"
# A cancel with no check running cancels the earlier ones.
gh() { printf '{"created_at":"%s"}\n' "$(date -u +%FT%TZ)"; echo posted >&2; }
: >"$quota_check_cancelled_file"
check '10 minutes ago' ''
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split('---\n'), [
            'Still waiting for CodeRabbit to answer the quota check posted\n',
            'posted\n', 'posted\n', 'posted\n',
            'posted\nCancelled the quota check on PR #42; the next check asks CodeRabbit again.\n',
            '2026-12-02T17:15:35Z\nposted\n', ''])

    def test_monitor_state_export_and_import_round_trip(self):
        result = self.run_shell(r'''
printf 'desktop\n' >"$agent_host_file"
printf '7\n9\n' >"$queue_order_file"
printf 'old\n' >"$state_root/example__repo-excluded-authors"
state=$(export_monitor_state all)
jq -e '.["agent-host"] == "desktop\n" and .["order.txt"] == "7\n9\n" and .["ignore-drafts"] == null' <<<"$state" >/dev/null || exit 41
settings=$(export_monitor_state settings)
jq -e 'has("order.txt") | not' <<<"$settings" >/dev/null || exit 42
rm -f "$agent_host_file" "$queue_order_file"
printf '1\n' >"$ignore_drafts_file"
jq -c '. + {"../evil": "x", "excluded-authors": null}' <<<"$state" | import_monitor_state
[[ $(<"$agent_host_file") == desktop && $(<"$queue_order_file") == $'7\n9' ]] || exit 43
[[ ! -e $ignore_drafts_file && ! -e $state_root/example__repo-excluded-authors ]] || exit 44
[[ ! -e $state_root/evil && ! -e $state_root/example__repo-../evil ]] || exit 45
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Skipping unknown state file ../evil.', result.stderr)

    def test_portable_settings_keep_the_remote_agent_host_when_local(self):
        result = self.run_shell(r'''
printf '\n' >"$agent_host_file"
portable_settings | jq -e 'has("agent-host") | not' >/dev/null || exit 41
printf 'desktop\n' >"$agent_host_file"
portable_settings | jq -e '.["agent-host"] == "desktop\n"' >/dev/null || exit 42
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ssh_queue_command_passes_stdin_data_to_the_remote_queue(self):
        result = self.run_shell(r'''
ssh() { cat; }
remote_stdin=$'{"a": "x\'y"}\nline' ssh_queue_command pi --import-state --local-monitor
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        check = subprocess.run(
            ['bash', '-c', 'queue_stub() { printf "<%s>" "$@"; printf "[%s]" "$(cat)"; }\n'
             + result.stdout.replace('[[ -x $queue ]] || exit 127', ':')
                            .replace('"$queue"', 'queue_stub')],
            text=True, capture_output=True,
        )
        self.assertEqual(check.stdout,
                         '<--repo><example/repo><--import-state><--local-monitor>'
                         '[{"a": "x\'y"}\nline]', check.stderr)

    def test_set_order_keeps_slots_of_prs_the_gui_does_not_show(self):
        result = self.run_shell(r'''
# 7 is in review and 2 waits for an agent, so the GUI sends only 3, 1 and new 5.
printf '7\n1\n2\n3\n' >"$queue_order_file"
main --repo example/repo --set-order 3 1 5
paste -sd ' ' "$queue_order_file"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split('\n')[0], '7 3 2 1 5')

    def test_pinned_prs_stay_at_their_end_of_the_queue(self):
        result = self.run_shell(r'''
state='{"data":{"repository":{"pullRequests":{"nodes":[{"number":1},{"number":2},{"number":3},{"number":4},{"number":5}]}}}}'
queue() { printf '%s\n' "$@" | place_queue_rows "$state" | paste -sd ' '; }
printf '1\n2\n3\n4\n' >"$queue_order_file"
main --repo example/repo --pin top 3
main --repo example/repo --pin bottom 1 2
# 5 is new and goes to the top of the unpinned PRs.
queue 5 4 3 2 1
paste -sd ' ' "$queue_order_file"
main --repo example/repo --pin top 2
main --repo example/repo --pin none 1
queue 5 4 3 2 1
sort "$queue_pins_file"
main --repo example/repo --pin left 1 || echo "refused $?"
printf 'pi\n' >"$monitor_host_file"
ssh_queue_command() { echo "ssh $*"; }
main --repo example/repo --pin none 3 1
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            '3 5 4 1 2', '3 5 4 1 2', '3 2 5 4 1', '2\ttop', '3\ttop', 'refused 2',
            'ssh pi --pin none 3 1 --local-monitor'])

    def test_skipped_pr_leaves_the_queue_until_a_push_or_unskip(self):
        result = self.run_shell(r'''
fixture=$(cat)
snapshot() { printf '%s\n' "$fixture"; }
status_quota_available() { :; }
list() { show_status 60 | grep -E '^(Skipped|Queued)|^  #' | paste -sd ' ' || true; }
# CodeRabbit refused 3; putting back skipped PRs leaves that alone.
printf '3\thead\tReview skipped\n' >"$skipped_heads_file"
main --repo example/repo --skip 1 2
list
main --repo example/repo --unskip 2 3
list
fixture=$(jq -c '(.data.repository.pullRequests.nodes[] | select(.number == 1)).headRefOid = "new"' <<<"$fixture")
list
main --repo example/repo --skip 9 || echo "failed $?"
export_monitor_state all | jq -r '.["skipped-heads.tsv"]' | cut -f1 | paste -sd ' '
printf 'pi\n' >"$monitor_host_file"
ssh_queue_command() { echo "ssh $*"; }
main --repo example/repo --skip 4 5
''', {'data': {'repository': {'pullRequests': {'nodes': [
            {**self.pr(n), 'title': f'PR {n}'} for n in (1, 2, 3, 4)]}}}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], 'Skipped PRs:   #1 PR 1   #2 PR 2 Queued PRs:   #4 PR 4')
        self.assertTrue(lines[1].startswith('Skipped PRs:   #1 PR 1 Queued PRs:'), lines[1])
        self.assertIn('#2 PR 2', lines[1])
        self.assertNotIn('#3', lines[1])
        self.assertNotIn('Skipped', lines[2])
        self.assertIn('#1 PR 1', lines[2])
        self.assertEqual(lines[3], 'failed 1')
        self.assertIn('PR #9 is not open.', result.stderr)
        self.assertEqual(lines[4].split(), ['3', '1'])
        self.assertEqual(lines[-1], 'ssh pi --skip 4 5 --local-monitor')

    def test_monitor_commands_run_on_the_monitor_host(self):
        result = self.run_shell(r'''
printf 'pi\n' >"$monitor_host_file"
ssh_queue_command() { echo "ssh $*"; }
main --repo example/repo --cached-status
main --repo example/repo --set-order 3 1
main --repo example/repo --stop-monitor
main --repo example/repo && echo started-here || echo "refused $?"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('ssh pi --cached-status --local-monitor', result.stdout)
        self.assertIn('ssh pi --set-order 3 1 --local-monitor', result.stdout)
        self.assertIn('ssh pi --stop-monitor --local-monitor', result.stdout)
        self.assertNotIn('started-here', result.stdout)
        self.assertIn('refused 1', result.stdout)
        self.assertIn('The monitor for example/repo belongs to pi.', result.stderr)

    def test_monitors_elsewhere_skips_this_device_and_unreachable_hosts(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
queue_hosts() { printf '%s\n' self pi pi-alias laptop down idle; }
ssh_queue_command() {
  case $1 in
    self) echo '{"machineId":"here","pid":10}' ;;
    pi|pi-alias) echo '{"machineId":"pi-id","pid":20}' ;;
    laptop) echo '{"machineId":"laptop-id","pid":30}' ;;
    idle) echo '{"machineId":"idle-id","pid":null}' ;;
    *) return 255 ;;
  esac
}
monitors_elsewhere | cut -f2,3
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['laptop-id\t30', 'pi-id\t20'])

    def test_start_refuses_when_another_device_runs_the_monitor(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
monitors_elsewhere() { printf 'pi\tpi-id\t20\n'; }
start_local_monitor() { echo UNEXPECTED START; }
main --repo example/repo --start-monitor
''')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn('UNEXPECTED', result.stdout)
        self.assertIn('A monitor for example/repo already runs on pi (PID 20).', result.stderr)

    def test_rename_moves_the_state_and_restarts_the_monitor_under_the_new_name(self):
        result = self.run_shell(r'''
gh() { [[ $* == 'repo view me/old --json nameWithOwner --jq .nameWithOwner' ]] && echo me/New; }
configure_repo me/old
printf '3\n1\n' >"$queue_order_file"
printf 'pi-agent\n' >"$state_root/me__old-agent-host"
printf 'keep\n' >"$state_root/me__old-pro-order.txt"
printf 'default\n' >"$state_root/me__New-agent-host"
: >"$state_root/me__old-order.txt.lock"
: >"$state_root/me__old-skipped-heads.tsv.lock"
: >"$state_root/me__old-pro-order.txt.lock"
local_monitor_pid() { [[ -f $state_root/running-$repo_key ]] && echo 42; }
stop_local_monitor() { rm "$state_root/running-$repo_key"; echo "stopped $repo"; }
start_local_monitor() { touch "$state_root/running-$repo_key"; echo "started $repo"; }
touch "$state_root/running-me__old"
rename_repo me/new
ls "$state_root" | grep -v '^running' | sort | paste -sd ' '
cat "$state_root/me__New-order.txt" "$state_root/me__New-agent-host" | paste -sd ' '
ls "$state_root" | grep '^running' | paste -sd ' '
# Again, as from another device whose monitor already moved.
configure_repo me/old
rename_repo me/New
configure_repo me/old
rename_repo me/other || echo refused
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Renamed me/old to me/New on ', result.stdout)
        self.assertIn('me__New-agent-host me__New-order.txt me__old-pro-order.txt me__old-pro-order.txt.lock',
                      result.stdout)
        self.assertIn('3 1 pi-agent', result.stdout)
        # The monitor stopped under the old name and runs under the new one.
        self.assertIn('\nrunning-me__New\n', result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], 'refused')
        self.assertIn('GitHub names me/old as me/New, not me/other.', result.stderr)

    def test_rename_runs_on_the_monitors_device_first(self):
        result = self.run_shell(r'''
gh() { echo example/renamed; }
printf 'pi\n' >"$monitor_host_file"
printf '5\n' >"$queue_order_file"
ssh_queue_command() { echo "ssh $*"; }
rename_repo example/renamed
ls "$state_root" | sort | paste -sd ' '
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], 'ssh pi --rename-repo example/renamed --local-monitor')
        self.assertIn('example__renamed-monitor-host example__renamed-order.txt', result.stdout)

    def test_a_running_monitor_is_remembered_until_it_is_stopped_on_purpose(self):
        result = self.run_shell(r'''
claim_monitor() { :; }
# The real one also stops the test shell's children.
cleanup_monitor() { rm -f "$monitor_pid_file"; }
monitor_snapshot() { echo open; }
prune_state_files() { :; }
load_stale_rows() { stale=(); }
desktop_notify() { :; }
# A reboot stops the monitor without a deliberate stop.
wait_on_empty_queue() { exit 0; }
( main --repo example/repo )
[[ -f $monitor_wanted_file ]] && echo 'remembered after the monitor exited'
stop_local_monitor >/dev/null
[[ -f $monitor_wanted_file ]] || echo 'forgotten after a deliberate stop'
: >"$monitor_wanted_file"
printf '1\n' >"$stop_when_empty_file"
unset -f wait_on_empty_queue
source "$script_dir/lib/queue-state.sh"
empty='{"data":{"repository":{"pullRequests":{"nodes":[]}}}}'
wait_on_empty_queue "$empty" >/dev/null || [[ -f $monitor_wanted_file ]] || echo 'forgotten when it stops on an empty queue'
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'remembered after the monitor exited',
            'forgotten after a deliberate stop',
            'forgotten when it stops on an empty queue',
        ])

    def test_resume_starts_the_remembered_monitors_of_this_device(self):
        result = self.run_shell(r'''
script_path=$state_root/fake-queue
printf '#!/bin/bash\necho "$*"\n' >"$script_path"
chmod +x "$script_path"
: >"$state_root/me__first-monitor-wanted"
: >"$state_root/other-org__second.repo-monitor-wanted"
# A monitor that moved to another device belongs there.
: >"$state_root/me__moved-monitor-wanted"
printf 'pi\n' >"$state_root/me__moved-monitor-host"
resume_monitors
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(result.stdout.splitlines()), [
            '--repo me/first --start-monitor --local-monitor',
            '--repo other-org/second.repo --start-monitor --local-monitor',
        ])

    def test_move_monitor_to_another_device_carries_its_state(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
printf 'desktop\n' >"$agent_host_file"
printf '5\n' >"$queue_order_file"
local_monitor_pid() { [[ ! -f $state_root/stopped ]] && echo 77; }
stop_local_monitor() { touch "$state_root/stopped"; echo stopped-local; }
monitors_elsewhere() { :; }
ssh_queue_command() {
  if [[ $2 == --import-state ]]; then
    echo "import on $1: $(jq -r '.["order.txt"]' <<<"$remote_stdin" | tr -d '\n')"
  elif [[ $2 == --monitor-info ]]; then
    echo '{"machineId":"pi-id","pid":null}'
  else
    echo "ssh $*"
  fi
}
move_monitor pi
echo "host file: $(<"$monitor_host_file")"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            'stopped-local',
            'import on pi: 5',
            'The monitor for example/repo now belongs to pi.',
            'ssh pi --start-monitor --local-monitor',
            'host file: pi',
        ])

    def test_move_monitor_adopts_a_monitor_already_running_there(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
local_monitor_pid() { return 1; }
monitors_elsewhere() { :; }
ssh_queue_command() {
  case $2 in
    --monitor-info) echo '{"machineId":"pi-id","pid":20}' ;;
    *) echo "UNEXPECTED ssh $*" ;;
  esac
}
move_monitor pi
echo "host file: $(<"$monitor_host_file") hosts: $(queue_hosts)"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('UNEXPECTED', result.stdout)
        self.assertEqual(result.stdout.splitlines(), [
            'The monitor for example/repo already runs on pi (PID 20); it now belongs there.',
            'host file: pi hosts: pi',
        ])

    def test_move_monitor_refuses_when_both_devices_run_it(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
local_monitor_pid() { echo 77; }
monitors_elsewhere() { :; }
stop_local_monitor() { echo UNEXPECTED STOP; }
ssh_queue_command() {
  case $2 in
    --monitor-info) echo '{"machineId":"pi-id","pid":20}' ;;
    *) echo "UNEXPECTED ssh $*" ;;
  esac
}
move_monitor pi
''')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn('UNEXPECTED', result.stdout)
        self.assertIn('Monitors for example/repo run on both this device and pi. Stop one first.',
                      result.stderr)

    def test_move_monitor_needs_a_reachable_agent_host(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
ssh_queue_command() { echo '{"machineId":"pi-id","pid":null}'; }
move_monitor pi
''')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('Set the agent host to this device', result.stderr)
        self.assertNotIn('now belongs', result.stdout)

    def test_move_monitor_back_keeps_the_local_agent_host(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
printf 'pi\n' >"$monitor_host_file"
printf 'desktop\n' >"$agent_host_file"
monitors_elsewhere() { :; }
start_local_monitor() { echo started-local; }
ssh_queue_command() {
  case $2 in
    --monitor-info) echo '{"machineId":"pi-id","pid":20}' ;;
    --export-state) echo '{"order.txt":"8\n","agent-host":"elsewhere\n","stop-when-empty":"1\n"}' ;;
    *) echo "ssh $*" ;;
  esac
}
move_monitor local
[[ ! -e $monitor_host_file ]] || exit 41
echo "agent host: $(<"$agent_host_file") order: $(<"$queue_order_file") stop: $(<"$stop_when_empty_file")"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('ssh pi --stop-monitor --local-monitor', result.stdout)
        self.assertIn('started-local', result.stdout)
        self.assertIn('agent host: desktop order: 8 stop: 1', result.stdout)

    def test_sync_settings_sends_receives_and_never_wipes(self):
        result = self.run_shell(r'''
printf 'docs*\n' >"$excluded_titles_file"
printf '4\n' >"$queue_order_file"
ssh_queue_command() {
  case $2 in
    --import-state) echo "import on $1: $(jq -c 'with_entries(select(.value != null))' <<<"$remote_stdin")" ;;
    --export-settings) printf '%s\n' "${remote_settings:?}" ;;
  esac
}
sync_settings laptop send
remote_settings='{"stop-when-empty":"1\n","agent-host":"\n","excluded-titles":null}' sync_settings laptop receive
echo "local: stop=$(<"$stop_when_empty_file") titles=$([[ -e $excluded_titles_file ]] && echo kept || echo removed) order=$(<"$queue_order_file")"
remote_settings='{"stop-when-empty":null,"excluded-titles":null}' sync_settings laptop receive
[[ -e $stop_when_empty_file ]] || exit 41
rm -f "$stop_when_empty_file"
sync_settings laptop send
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('import on laptop: {"excluded-titles":"docs*\\n"}', result.stdout)
        self.assertIn('Received the settings for example/repo from laptop.', result.stdout)
        self.assertIn('local: stop=1 titles=removed order=4', result.stdout)
        self.assertIn('No settings for example/repo on laptop; nothing to sync.', result.stdout)
        self.assertIn('No settings for example/repo on this device; nothing to sync.', result.stdout)
        self.assertEqual(result.stdout.count('import on laptop'), 1, result.stdout)

    def test_queue_hosts_are_configured_and_grow_with_moves(self):
        result = self.run_shell(r'''
printf 'pi\nbad host\npi\n\nlaptop\n' >"$state_root/queue-hosts"
queue_hosts | tr '\n' ' '; echo
add_queue_host pi
add_queue_host deck
queue_hosts | tr '\n' ' '; echo
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['pi laptop ', 'pi laptop deck '])

    def test_move_if_running_leaves_stopped_monitors_in_place(self):
        result = self.run_shell(r'''
machine_id() { echo here; }
local_monitor_pid() { return 1; }
ssh_queue_command() { echo "UNEXPECTED ssh $*"; }
main --repo example/repo --move-monitor pi --if-running
[[ ! -e $monitor_host_file ]] || exit 41
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('The monitor for example/repo is not running; it stays on this device.', result.stdout)
        self.assertNotIn('UNEXPECTED', result.stdout)

    def test_issue_comments_merge_every_page_into_one_array(self):
        result = self.run_shell(r'''
gh() { echo '[[{"id":1}],[{"id":2}]]'; }
issue_comments 42 | jq -c 'map(.id)'
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '[1,2]')

    def test_persistent_reasonless_skip_ends_completion_wait(self):
        result = self.run_shell(r'''
poll_github_quota() { :; }
snapshot() { return 1; }
review_skipped_polls=3
gh() {
  case "$*" in
    *'/status') echo '{"statuses":[{"context":"CodeRabbit","created_at":"2026-10-27T11:05:00Z","state":"error","description":"Review skipped"}]}' ;;
    *'/comments'*) echo '[[]]' ;;
    *'/check-runs'*) echo '{"check_runs":[]}' ;;
    *) return 99 ;;
  esac
}
sleep() { :; }
wait_for_review_completion 42 2026-10-27T11:04:04Z head Title
''')
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)

    def test_completion_wait_stops_for_closed_pr_or_new_head(self):
        for nodes in ([], [{'number': 42, 'headRefOid': 'newer'}]):
            with self.subTest(nodes=nodes):
                result = self.run_shell(r'''
poll_github_quota() { :; }
snapshot() { cat; }
gh() { return 99; }
sleep() { exit 97; }
replaced_review_settle_seconds=0
wait_for_review_completion 42 2026-10-27T11:04:04Z head Title
''', {'data': {'repository': {'pullRequests': {'nodes': nodes}}}})
                self.assertEqual(result.returncode, 5, result.stdout + result.stderr)

    def test_repository_casing_reuses_existing_state(self):
        result = self.run_shell(r'''
touch "$state_root/Example__Repo-ignore-drafts"
configure_repo example/repo
printf '%s %s %s\n' "$repo" "$owner" "$repo_key"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'Example/Repo Example Example__Repo')

if __name__ == '__main__':
    unittest.main()
