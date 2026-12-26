# SPDX-License-Identifier: GPL-3.0-or-later

status_quota_available() {
  local row name remaining reset

  row=$(github_low_quota) || return 0
  [[ -n $row ]] || return 0
  IFS=$'\t' read -r name remaining reset <<<"$row"
  printf 'GITHUB_QUOTA_LOW\t%s\t%s\t%s\n' \
    "$reset" "$name" "$remaining" >&2
  return 75
}

read -r -d '' query <<'GRAPHQL' || true
query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, after: $endCursor, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        isDraft
        isCrossRepository
        author {
          login
        }
        createdAt
        updatedAt
        headRefOid
        headRefName
        commits(last: 1) {
          nodes {
            commit {
              committedDate
              statusCheckRollup {
                contexts(first: 100) {
                  nodes {
                    ... on StatusContext {
                      context
                      state
                      description
                      createdAt
                      updatedAt
                      creator {
                        login
                      }
                    }
                    ... on CheckRun {
                      databaseId
                      name
                      status
                      conclusion
                      startedAt
                      completedAt
                      title
                      summary
                      checkSuite { app { slug } workflowRun { workflow { name } } }
                    }
                  }
                }
              }
            }
          }
        }
        # Bots keep reviewing a commit after a newer push.
        recentCommits: commits(last: 5) {
          nodes {
            commit {
              oid
              statusCheckRollup {
                contexts(first: 100) {
                  nodes {
                    ... on CheckRun {
                      status
                      startedAt
                      checkSuite { app { slug } }
                    }
                  }
                }
              }
            }
          }
        }
        comments(last: 50) {
          nodes {
            author {
              login
            }
            body
            createdAt
            updatedAt
          }
        }
        reviews(last: 50) {
          nodes {
            author {
              login
            }
            body
            state
            commit {
              oid
            }
            submittedAt
          }
        }
        reactions(content: THUMBS_UP, last: 10) {
          nodes {
            createdAt
            user {
              login
            }
          }
        }
      }
    }
  }
}
GRAPHQL

snapshot_remote() {
  local pages
  pages=$(gh api graphql --paginate --slurp \
    -f query="$query" \
    -F owner="$owner" \
    -F name="$name") || return 1
  jq -c '{data: {repository: {pullRequests: {nodes: [.[].data.repository.pullRequests.nodes[]]}}}}' \
    <<<"$pages"
}

snapshot() {
  local max_age=${1:-10}
  local now modified temporary snapshot_lock_fd

  exec {snapshot_lock_fd}>"$snapshot_cache_lock_file"
  flock "$snapshot_lock_fd"
  if [[ -f $snapshot_cache_file ]]; then
    now=$(date +%s)
    modified=$(stat -c %Y "$snapshot_cache_file" 2>/dev/null || printf '0')
    # A snapshot from before the last finished review misses its result.
    if (( max_age > 0 && now - modified <= max_age )) &&
      [[ ! $review_completion_file -nt $snapshot_cache_file ]]; then
      cat "$snapshot_cache_file"
      exec {snapshot_lock_fd}>&-
      return 0
    fi
  fi
  temporary=$(mktemp "$snapshot_cache_file.XXXXXX")
  if snapshot_remote >"$temporary"; then
    mv "$temporary" "$snapshot_cache_file"
    cat "$snapshot_cache_file"
    exec {snapshot_lock_fd}>&-
    return 0
  fi
  rm -f "$temporary"
  exec {snapshot_lock_fd}>&-
  return 1
}

# Every per-repository file name after "$repo_key-"; see configure_repo.
repo_state_suffixes='agent-host|approval-actions\.lock|archive-after-merge|archived-heads\.tsv|auto-delegate|auto-merge|check-quota-now|codex-off\.txt|delegated-prs\.txt|delegation-prompt-mode|delegation-prompt-template|delete-branch|excluded-authors|excluded-branches|excluded-titles|ignore-drafts|merge-admin|merge-after-approval|merge-after-delegation|merge-method|monitor-host|monitor\.log|monitor-state\.tsv|monitor-wanted|new-items-at-top|notifications|notify-sound|notify-sound-path|notify-sound-volume|order\.txt|other-review-threads\.tsv|pending-archives\.tsv|quota-check-cancelled|quota-expiry\.txt|requeued-heads\.tsv|requeued-items-at-top|resolve-merge-conflicts|review-completion\.tsv|review-history\.tsv|review-requests\.tsv|routed-threads\.txt|routing-failure-[0-9]+|skipped-heads\.tsv|snapshot\.json|snapshot\.lock|status\.txt|steer-running-agents|stop-when-empty|wait-for-other-bots'

configure_repo() {
  local selected=$1

  if [[ ! $selected =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    printf 'Repository must be in OWNER/NAME format: %s\n' "$selected" >&2
    return 2
  fi

  repo=$selected
  repo_key=${repo//\//__}
  mkdir -p "$state_root"
  # GitHub names are case-insensitive. Reuse the casing that already owns this
  # repository's settings so that differently cased input cannot start a second
  # monitor with its own locks and defaults. Accept only known file names: the
  # glob also matches a longer sibling repository such as NAME-pro.
  local existing
  existing=$(
    shopt -s nullglob nocaseglob
    for file in "$state_root/$repo_key"-*; do
      file=${file##*/}
      [[ ${file:${#repo_key}+1} =~ ^($repo_state_suffixes)$ ]] || continue
      printf '%s\n' "${file:0:${#repo_key}}"
    done | sort -u
  )
  if [[ -n $existing ]] && ! grep -qxF -- "$repo_key" <<<"$existing" &&
    (( $(wc -l <<<"$existing") == 1 )); then
    repo_key=$existing
    repo="${repo_key%%__*}/${repo_key#*__}"
  fi
  owner=${repo%%/*}
  name=${repo#*/}
  monitor_pid_file="$runtime_root/coderabbit-review-queue-$repo_key.pid"
  monitor_lock_file="$runtime_root/coderabbit-review-queue-$repo_key.lock"
  routed_threads_file="$state_root/$repo_key-routed-threads.txt"
  queue_order_file="$state_root/$repo_key-order.txt"
  quota_expiry_file="$state_root/$repo_key-quota-expiry.txt"
  review_requests_file="$state_root/$repo_key-review-requests.tsv"
  review_history_file="$state_root/$repo_key-review-history.tsv"
  check_quota_now_file="$state_root/$repo_key-check-quota-now"
  quota_check_cancelled_file="$state_root/$repo_key-quota-check-cancelled"
  auto_delegate_file="$state_root/$repo_key-auto-delegate"
  stop_when_empty_file="$state_root/$repo_key-stop-when-empty"
  ignore_drafts_file="$state_root/$repo_key-ignore-drafts"
  wait_for_other_bots_file="$state_root/$repo_key-wait-for-other-bots"
  other_review_threads_file="$state_root/$repo_key-other-review-threads.tsv"
  codex_off_file="$state_root/$repo_key-codex-off.txt"
  skipped_heads_file="$state_root/$repo_key-skipped-heads.tsv"
  excluded_branches_file="$state_root/$repo_key-excluded-branches"
  excluded_authors_file="$state_root/$repo_key-excluded-authors"
  excluded_titles_file="$state_root/$repo_key-excluded-titles"
  notifications_file="$state_root/$repo_key-notifications"
  notify_sound_file="$state_root/$repo_key-notify-sound"
  notify_sound_path_file="$state_root/$repo_key-notify-sound-path"
  notify_sound_volume_file="$state_root/$repo_key-notify-sound-volume"
  new_items_at_top_file="$state_root/$repo_key-new-items-at-top"
  requeued_items_at_top_file="$state_root/$repo_key-requeued-items-at-top"
  agent_host_file="$state_root/$repo_key-agent-host"
  monitor_host_file="$state_root/$repo_key-monitor-host"
  delegated_prs_file="$state_root/$repo_key-delegated-prs.txt"
  requeued_heads_file="$state_root/$repo_key-requeued-heads.tsv"
  delegation_prompt_mode_file="$state_root/$repo_key-delegation-prompt-mode"
  delegation_prompt_template_file="$state_root/$repo_key-delegation-prompt-template"
  steer_running_agents_file="$state_root/$repo_key-steer-running-agents"
  auto_merge_file="$state_root/$repo_key-auto-merge"
  merge_method_file="$state_root/$repo_key-merge-method"
  delete_branch_file="$state_root/$repo_key-delete-branch"
  merge_after_delegation_file="$state_root/$repo_key-merge-after-delegation"
  merge_after_approval_file="$state_root/$repo_key-merge-after-approval"
  merge_admin_file="$state_root/$repo_key-merge-admin"
  resolve_merge_conflicts_file="$state_root/$repo_key-resolve-merge-conflicts"
  archive_after_merge_file="$state_root/$repo_key-archive-after-merge"
  archived_heads_file="$state_root/$repo_key-archived-heads.tsv"
  pending_archives_file="$state_root/$repo_key-pending-archives.tsv"
  monitor_state_file="$state_root/$repo_key-monitor-state.tsv"
  monitor_wanted_file="$state_root/$repo_key-monitor-wanted"
  review_completion_file="$state_root/$repo_key-review-completion.tsv"
  snapshot_cache_file="$state_root/$repo_key-snapshot.json"
  snapshot_cache_lock_file="$state_root/$repo_key-snapshot.lock"
}

agent_host() {
  local host=''
  if (( force_local_agents )); then
    printf '\n'
    return 0
  fi
  if [[ -f $agent_host_file ]]; then
    host=$(head -n 1 "$agent_host_file")
  fi
  [[ -z $host || $host =~ ^[A-Za-z0-9_.@-]+$ ]] || return 1
  printf '%s\n' "$host"
}

remote_agent_command() {
  local host
  host=$(agent_host) || {
    printf 'Invalid SSH agent host configured for %s.\n' "$repo" >&2
    return 2
  }
  [[ -n $host ]] || return 2
  ssh_queue_command "$host" "$@"
}

mark_pr_delegated() {
  local pr=$1
  if [[ ! -f $delegated_prs_file ]] || \
    ! rg -q --fixed-strings --line-regexp "$pr" "$delegated_prs_file"; then
    printf '%s\n' "$pr" >>"$delegated_prs_file"
  fi
}

write_monitor_state() {
  local phase=$1 pr=${2:-} title=${3:-} expiry=${4:-0} temporary
  title=${title//$'\t'/ }
  title=${title//$'\n'/ }
  temporary=$(mktemp "$monitor_state_file.XXXXXX")
  printf '%s\t%s\t%s\t%s\n' "$phase" "$pr" "$title" "$expiry" >"$temporary"
  mv "$temporary" "$monitor_state_file"
}

write_review_completion() {
  local pr=$1 head_sha=$2 title=$3 temporary
  title=${title//$'\t'/ }
  title=${title//$'\n'/ }
  temporary=$(mktemp "$review_completion_file.XXXXXX")
  printf '%s\t%s\t%s\n' "$pr" "$head_sha" "$title" >"$temporary"
  mv "$temporary" "$review_completion_file"
}

ignore_drafts_enabled() {
  # Default on: missing file or anything other than 0.
  if [[ -f $ignore_drafts_file ]]; then
    [[ $(head -n 1 "$ignore_drafts_file") != 0 ]]
  else
    return 0
  fi
}

# Default off: hold a PR until other review bots finished and their threads
# are resolved.
wait_for_other_bots_enabled() {
  [[ -f $wait_for_other_bots_file && $(head -n 1 "$wait_for_other_bots_file") == 1 ]]
}

codex_review_state_jq='
  def codex_review_state:
    [.comments.nodes[]?
      | select((.author.login // "") == "chatgpt-codex-connector")
      | .updatedAt as $updated
      | .body
      | capture("codex-review-state:v1 (?<state>\\{.*?\\}) -->")?.state
      | fromjson? | .code_review // empty
      | .updated = $updated] | last;
'

# Prints when Codex last acted if it stopped reviewing this repository, or
# nothing. GitHub does not show whether Codex reviews are turned on, so Codex
# counts as off once a PR it reviewed gets a head that it ignores for 15
# minutes while it does nothing else here. codex-off.txt keeps that after the
# PR closes, until Codex comments or reacts again.
codex_off_since() {
  local state=$1 off_since='' result
  [[ ! -f $codex_off_file ]] || off_since=$(<"$codex_off_file")
  result=$(jq -r --argjson now "$(date -u +%s)" --arg off_since "$off_since" \
    "$codex_review_state_jq"'
    [.data.repository.pullRequests.nodes[]] as $prs
    | ([$prs[]
        | (.comments.nodes[]? | select((.author.login // "") == "chatgpt-codex-connector") | .updatedAt),
          (.reactions.nodes[]? | select((.user.login // "") | startswith("chatgpt-codex-connector"))
            | .createdAt)]
       | max // "") as $activity
    | if $off_since != "" and $activity <= $off_since then $off_since
      elif any($prs[]; codex_review_state as $codex
          | (.commits.nodes[0].commit.committedDate // .updatedAt) as $pushed
          | $codex != null and ($codex.commit_sha // "") != .headRefOid
            and $pushed > $activity and $now - ($pushed | fromdateiso8601) >= 900)
        then $activity
      else "" end
  ' <<<"$state") || return 1
  if [[ -z $result ]]; then
    rm -f "$codex_off_file"
  elif [[ $result != "$off_since" ]]; then
    printf '%s\n' "$result" >"$codex_off_file"
  fi
  printf '%s' "$result"
}

# Prints "PR, reason another bot is still reviewing the head or -, cache key"
# per PR. A bot may not start on a new head (quota, no automatic review), so
# Codex gets 15 minutes to start and running bots one hour to finish. A bot
# that started on an earlier commit before a push still counts. A Codex that
# stopped reviewing the repository is not waited for.
other_bot_activity() {
  local state codex_off=false
  state=$(cat)
  [[ -z $(codex_off_since "$state") ]] || codex_off=true
  jq -r --argjson now "$(date -u +%s)" --argjson codex_off "$codex_off" \
    "$codex_review_state_jq"'
    .data.repository.pullRequests.nodes[]
    | . as $pr
    | ($now - ((.commits.nodes[0].commit.committedDate // .updatedAt) | fromdateiso8601)) as $age
    | [.commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?
        | select((.status // "") != "COMPLETED")] as $incomplete
    # Code scanning only processes uploads from CodeQL workflows, and its check
    # can stay queued after they finish, waiting for a category only the base
    # branch has.
    | any($incomplete[]; .checkSuite.app.slug == "github-actions"
        and (.checkSuite.workflowRun.workflow.name // "" | test("codeql"; "i"))) as $codeql_running
    | ([$incomplete[]
        | select((.checkSuite.app.slug // "") | IN("", "github-actions", "coderabbitai") | not)
        | select(.checkSuite.app.slug != "github-advanced-security" or $codeql_running)
        | .checkSuite.app.slug]
       + [.recentCommits.nodes[]?.commit | select(.oid != $pr.headRefOid)
        | .statusCheckRollup.contexts.nodes[]?
        | select((.status // "COMPLETED") != "COMPLETED" and .startedAt != null)
        | select($now - (.startedAt | fromdateiso8601) < 3600)
        | .checkSuite.app.slug // ""
        | select(IN("", "github-actions", "coderabbitai", "github-advanced-security") | not)]
       | unique) as $running
    | codex_review_state as $codex
    # Codex reacts 👍 once its reviews finish without findings, but can leave
    # its summary on "running".
    | ([.reactions.nodes[]?
        | select((.user.login // "") | startswith("chatgpt-codex-connector"))
        | .createdAt] | max // "") as $codex_thumbs_up
    | (if $age < 3600 and ($running | length) > 0 then
         ($running | join(", ")) + " still reviewing"
       elif $codex == null or $codex_off then "-"
       elif ($codex.commit_sha // "") != $pr.headRefOid then
         if $age < 900 then "Codex has not reviewed this head yet" else "-" end
       # A failed review is as final as a completed one.
       elif ($codex.status // "" | IN("completed", "failed", "cancelled", "canceled", "skipped", "error") | not)
         and $codex_thumbs_up <= ($codex.updated // "")
         and $age < 3600 then "Codex still reviewing"
       else "-" end) as $reason
    # New review threads always arrive with a review, which changes the key.
    | [.number, $reason,
       $pr.headRefOid + ":" + ([.reviews.nodes[]?
         | select((.author.login // "") != "coderabbitai") | .submittedAt // ""] | max // "")]
    | @tsv
  ' <<<"$state"
}

# Prints why unresolved threads from reviewers other than CodeRabbit hold the
# PR, or nothing. other-review-threads.tsv caches "PR, key, epoch, count,
# authors, answered": a clear result until the key changes or for ten minutes,
# an unresolved one for a minute so resolving threads releases the PR soon.
# Answered threads end with a person's reply and only wait to be resolved.
other_review_threads() {
  local pr=$1 key=$2 now cached count authors answered page temporary threads
  now=$(date -u +%s)
  if [[ -f $other_review_threads_file ]] && cached=$(awk -F '\t' \
    -v pr="$pr" -v key="$key" -v now="$now" '
      $1 == pr && $2 == key && now - $3 < ($4 > 0 ? 60 : 600) { print $4 "\t" $5 "\t" $6; found = 1 }
      END { exit !found }
    ' "$other_review_threads_file"); then
    IFS=$'\t' read -r count authors answered <<<"$cached"
  else
    page=$(gh api graphql -F owner="$owner" -F name="$name" -F number="$pr" -f query='
      query($owner: String!, $name: String!, $number: Int!) {
        repository(owner: $owner, name: $name) {
          pullRequest(number: $number) {
            reviewThreads(last: 100) {
              nodes {
                isResolved
                comments(first: 1) { nodes { author { login } } }
                latest: comments(last: 1) { nodes { author { __typename } } }
              }
            }
          }
        }
      }') || return 1
    IFS=$'\t' read -r count authors answered < <(jq -r '
      [.data.repository.pullRequest.reviewThreads.nodes[]
        | select(.isResolved == false)
        | {author: (.comments.nodes[0].author.login // "unknown"),
           answered: (.latest.nodes[0].author.__typename == "User")}
        | select(.author != "coderabbitai")]
      | [length, (map(.author) | unique | join(", ")), (map(select(.answered)) | length)]
      | @tsv
    ' <<<"$page") || return 1
    temporary=$(mktemp "$other_review_threads_file.XXXXXX")
    {
      [[ ! -f $other_review_threads_file ]] ||
        awk -F '\t' -v pr="$pr" '$1 != pr' "$other_review_threads_file"
      printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$pr" "$key" "$now" "$count" "$authors" "$answered"
    } >"$temporary"
    mv "$temporary" "$other_review_threads_file"
  fi
  (( count > 0 )) || return 0
  threads='threads'
  (( count > 1 )) || threads='thread'
  answered=${answered:-0}
  if (( answered == count )); then
    printf '%s unresolved %s from %s, answered but not resolved\n' "$count" "$threads" "$authors"
  elif (( answered > 0 )); then
    printf '%s unresolved %s from %s (%s answered but not resolved)\n' \
      "$count" "$threads" "$authors" "$answered"
  else
    printf '%s unresolved %s from %s\n' "$count" "$threads" "$authors"
  fi
}

new_items_at_top_enabled() {
  # Default on: missing file or anything other than 0.
  if [[ -f $new_items_at_top_file ]]; then
    [[ $(head -n 1 "$new_items_at_top_file") != 0 ]]
  else
    return 0
  fi
}

requeued_items_at_top_enabled() {
  if [[ -f $requeued_items_at_top_file ]]; then
    [[ $(head -n 1 "$requeued_items_at_top_file") != 0 ]]
  else
    # Retain the existing queue placement until the new setting is saved.
    new_items_at_top_enabled
  fi
}

ignore_drafts_json() {
  if ignore_drafts_enabled; then
    printf 'true\n'
  else
    printf 'false\n'
  fi
}

# One branch name per line; blank lines and # comments are ignored.
excluded_branches_json() {
  if [[ -f $excluded_branches_file ]]; then
    jq -R -s '
      split("\n")
      | map(gsub("^\\s+|\\s+$"; ""))
      | map(select(length > 0 and (startswith("#") | not)))
    ' <"$excluded_branches_file"
  else
    printf '[]\n'
  fi
}

# One title pattern per line: case-insensitive, matching the whole title, with
# * for any text and ? for one character.
excluded_titles_json() {
  if [[ -f $excluded_titles_file ]]; then
    jq -R -s '
      split("\n")
      | map(gsub("^\\s+|\\s+$"; ""))
      | map(select(length > 0 and (startswith("#") | not)))
    ' <"$excluded_titles_file"
  else
    printf '[]\n'
  fi
}

# Accept GraphQL logins, REST bot logins, and gh's app/name notation.
normalize_authors() {
  jq -R -s '
    split("\n") | map(gsub("^\\s+|\\s+$"; ""))
    | map(select(length > 0 and (startswith("#") | not)))
    | map(ascii_downcase | sub("^@"; "") | sub("^app/"; "") | sub("\\[bot\\]$"; ""))
    | unique
  '
}

excluded_authors_json() {
  if [[ -f $excluded_authors_file ]]; then
    normalize_authors <"$excluded_authors_file"
  else
    printf '["pull", "dependabot"]\n'
  fi
}

eligible_state() {
  jq -L "$script_dir/lib" --argjson ignoreDrafts "$(ignore_drafts_json)" \
    --argjson excludedBranches "$(excluded_branches_json)" \
    --argjson excludedAuthors "$(excluded_authors_json)" \
    --argjson excludedTitles "$(excluded_titles_json)" '
    include "coderabbit-checks";
    def glob_regex:
      "^" + (gsub("(?<c>[.+^${}()|\\[\\]\\\\])"; "\\\(.c)") | gsub("\\*"; ".*") | gsub("\\?"; ".")) + "$";
    ($excludedTitles | map(glob_regex)) as $titlePatterns
    | .data.repository.pullRequests.nodes |= map(
      select($ignoreDrafts == false or (.isDraft | not))
      | select(.headRefName as $b | ($excludedBranches | index($b) | not))
      | select((.author.login // "" | ascii_downcase) as $a
          | ($excludedAuthors | index($a) | not))
      | select((.title // "") as $t | any($titlePatterns[]; . as $p | $t | test($p; "i")) | not)
      | (.commits.nodes[]?.commit.statusCheckRollup.contexts.nodes[]? |= coderabbit_check_context)
    )
  '
}

# The status, or a reply remembered in skipped-heads.tsv, belongs to the
# current head. A new head can be queued again.
without_final_skips() {
  local skipped=''
  [[ ! -f $skipped_heads_file ]] || skipped=$(<"$skipped_heads_file")
  jq -L "$script_dir/lib" --arg skipped "$skipped" '
    include "coderabbit-checks";
    ($skipped | split("\n") | map(split("\t") | select(length >= 2) | .[0] + " " + .[1])) as $heads
    | .data.repository.pullRequests.nodes |= map(
      "\(.number) \(.headRefOid)" as $head
      | select(
        (any(.commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
          (.context // "") == "CodeRabbit"
          and (.creator.login // "") == "coderabbitai"
          and ((.description // "") | final_skip)
        ) or any($heads[]; . == $head)) | not
      ))
  '
}

stale_rows() {
  eligible_state | without_final_skips | jq -r -L "$script_dir/lib" '
    include "coderabbit-limits";
    include "coderabbit-checks";
    def latest_rate_limit:
      [
        .comments.nodes[]?
        | select(
            (.author.login // "") == "coderabbitai"
            and (
              (.body | rate_limit_reply)
            )
          )
      ]
      | sort_by(.updatedAt)
      | last // null;

    .data.repository.pullRequests.nodes
    | map(
        select(head_reviewed | not)
        | select(
            any(
              .comments.nodes[]?;
              (.author.login // "") == "coderabbitai"
              and (
                .body
                | contains(
                    "Currently processing new changes in this PR. This may take a few minutes, please wait"
                  )
              )
            )
            | not
          )
        | select(
            any(
              .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
              (.context // "") == "CodeRabbit"
              and (.creator.login // "") == "coderabbitai"
              and (
                (.state // "") == "PENDING"
                or (
                  (.description // "")
                  | test("review (in progress|processing)"; "i")
                )
              )
            )
            | not
          )
        | (latest_rate_limit) as $rate_limit
        | . + {
            queueLimitAt: ($rate_limit.updatedAt // ""),
            queueSortAt: (.commits.nodes[0].commit.committedDate // .updatedAt)
          }
      )
    | sort_by(.queueSortAt)
    | reverse
    | .[]
    | [
        .number,
        .queueSortAt,
        .headRefName,
        .headRefOid,
        .title,
        (if .queueLimitAt == "" then "-" else .queueLimitAt end)
      ]
    | @tsv
  '
}

# requeued-heads.tsv holds "PR, head the queue last requested a review for,
# 1 once the PR has been placed after returning with a newer head". Place each
# return once, so later manual moves and further pushes keep their position.
position_requeued_pr() {
  local pr=$1 head_sha=$2 order_lock_fd reviewed_head positioned
  [[ -f $requeued_heads_file ]] || return 0
  IFS=$'\t' read -r _ reviewed_head positioned < <(
    awk -F '\t' -v pr="$pr" '$1 == pr' "$requeued_heads_file"
  ) || return 0
  [[ -n $reviewed_head && $reviewed_head != "$head_sha" ]] || return 0

  exec {order_lock_fd}>"$queue_order_file.lock"
  flock -x "$order_lock_fd"
  # If a stale GUI save omitted the placed PR, restore it.
  if [[ $positioned == 1 && -f $queue_order_file ]] &&
    rg -q -F -x "$pr" "$queue_order_file"; then
    exec {order_lock_fd}>&-
    return 0
  fi
  {
    if requeued_items_at_top_enabled; then printf '%s\n' "$pr"; fi
    if [[ -f $queue_order_file ]]; then
      awk -v pr="$pr" '$0 != pr' "$queue_order_file"
    fi
    if ! requeued_items_at_top_enabled; then printf '%s\n' "$pr"; fi
  } >"$queue_order_file.tmp.$$"
  mv "$queue_order_file.tmp.$$" "$queue_order_file"
  write_requeued_head "$pr" "$reviewed_head" 1
  exec {order_lock_fd}>&-
}

# Callers hold the queue order lock.
write_requeued_head() {
  local pr=$1 head_sha=$2 positioned=$3
  {
    if [[ -f $requeued_heads_file ]]; then
      awk -F '\t' -v pr="$pr" '$1 != pr' "$requeued_heads_file"
    fi
    printf '%s\t%s\t%s\n' "$pr" "$head_sha" "$positioned"
  } >"$requeued_heads_file.tmp.$$"
  mv "$requeued_heads_file.tmp.$$" "$requeued_heads_file"
}

# Sets stale (rows to review, in queue order), held (rows waiting for other
# bots, with held_reasons), and queue_rows (both, in queue order).
load_stale_rows() {
  local state=$1
  local defer_agent_decisions=${2:-0}
  local row pr branch_name head_sha completed_key
  local -a rows=() candidates=()

  deferred_review_count=0
  stale=()
  held=()
  queue_rows=()
  held_reasons=()
  reap_review_watchers
  local reason
  local -A bot_activity=() bot_keys=()
  if wait_for_other_bots_enabled; then
    while IFS=$'\t' read -r pr reason row; do
      bot_activity[$pr]=$reason
      bot_keys[$pr]=$row
    done < <(eligible_state <<<"$state" | other_bot_activity)
  fi

  while IFS= read -r row; do
    [[ -n $row ]] || continue
    IFS=$'\t' read -r pr _updated_at _branch_name head_sha _title _limit_at <<<"$row"
    completed_key="$pr:$head_sha"
    if [[ -n ${completed_review_heads[$completed_key]+present} ||
      -n ${review_watchers[$completed_key]+present} ]]; then
      continue
    fi
    rows+=("$row")
  done < <(stale_rows <<<"$state")

  if (( defer_agent_decisions )); then
    cache_agent_progress < <(
      for row in "${rows[@]}"; do
        IFS=$'\t' read -r pr _updated_at branch_name head_sha _title _limit_at <<<"$row"
        ! agent_decides_review "$pr" || printf '%s\t%s\t%s\n' "$pr" "$branch_name" "$head_sha"
      done
    )
  fi

  for row in "${rows[@]}"; do
    IFS=$'\t' read -r pr _updated_at _branch_name head_sha _title _limit_at <<<"$row"
    if (( defer_agent_decisions )) && agent_review_decision_pending "$pr" "$head_sha"; then
      ((deferred_review_count+=1))
      continue
    fi
    position_requeued_pr "$pr" "$head_sha"
    if [[ -n ${bot_activity[$pr]+set} ]]; then
      reason=${bot_activity[$pr]}
      if [[ $reason == - ]]; then
        reason=$(other_review_threads "$pr" "${bot_keys[$pr]}") ||
          reason='Could not check other review threads'
      fi
      if [[ -n $reason ]]; then
        held_reasons[$pr]=$reason
        ((deferred_review_count+=1))
      fi
    fi
    candidates+=("$row")
  done

  (( ${#candidates[@]} )) || return 0
  local -A rows_by_pr=()
  for row in "${candidates[@]}"; do
    rows_by_pr[${row%%$'\t'*}]=$row
  done
  while IFS= read -r pr; do
    row=${rows_by_pr[$pr]}
    queue_rows+=("$row")
    if [[ -n ${held_reasons[$pr]+set} ]]; then
      held+=("$row")
    else
      stale+=("$row")
    fi
  done < <(for row in "${candidates[@]}"; do printf '%s\n' "${row%%$'\t'*}"; done |
    place_queue_rows "$state")
}

# Reads the queue's PR numbers, newest head first, and prints them in queue
# order. A PR missing from the saved order is new: it is saved at the top or
# bottom once, held or not, so later moves and refreshes keep its slot. PRs that
# are no longer open leave the saved order; others keep their slots while
# they are out of the queue, for example in review.
place_queue_rows() {
  local state=$1 order_lock_fd at_top=false saved='' result
  local queued
  queued=$(jq -R . | jq -sc .)
  ! new_items_at_top_enabled || at_top=true
  exec {order_lock_fd}>"$queue_order_file.lock"
  flock -x "$order_lock_fd"
  [[ ! -f $queue_order_file ]] || saved=$(<"$queue_order_file")
  result=$(jq -c --arg saved "$saved" --argjson top "$at_top" --argjson queued "$queued" '
    # Without a PR list, as in a partial snapshot, keep every saved slot.
    (.data.repository.pullRequests.nodes // null
      | if . then map(.number | tostring) + $queued else null end) as $open
    | ($saved | split("\n")) as $lines
    | (reduce ($lines[] | select(test("^[0-9]+$") and ($open == null or IN($open[])))) as $n
        ([]; if any(.[]; . == $n) then . else . + [$n] end)) as $kept
    | ($queued - $kept) as $new
    | (if $top then $new + $kept else $kept + ($new | reverse) end) as $order
    | {save: ($order != ($lines | map(select(length > 0)))), order: $order,
       queue: [$order[] | select(IN($queued[]))]}
  ' <<<"$state")
  if [[ $(jq -r .save <<<"$result") == true ]]; then
    jq -r '.order[]' <<<"$result" >"$queue_order_file.tmp.$$"
    mv "$queue_order_file.tmp.$$" "$queue_order_file"
  fi
  exec {order_lock_fd}>&-
  jq -r '.queue[]' <<<"$result"
}

# The agent of a delegated PR decides whether it needs another review.
agent_decides_review() {
  local pr=$1 mode
  auto_merge_enabled || return 1
  mode=$(merge_after_delegation_mode)
  [[ $mode == agent || $mode == 0 ]] || return 1
  [[ -f $delegated_prs_file ]] &&
    rg -q --fixed-strings --line-regexp "$pr" "$delegated_prs_file"
}

# Needs the PR's progress from cache_agent_progress.
agent_review_decision_pending() {
  local pr=$1 head_sha=$2 progress
  agent_decides_review "$pr" || return 1
  progress=${agent_progress_cache["$pr:$head_sha"]:-}
  [[ $progress == *Running* || $progress == 'Remote agent host unavailable'* ||
    $progress == 'Remote agent status '* ]]
}

# A watched review stays out of the queue until its watcher exits, even if
# GitHub's snapshot has not caught up with CodeRabbit's status yet.
reap_review_watchers() {
  local key status
  for key in "${!review_watchers[@]}"; do
    ! kill -0 "${review_watchers[$key]}" 2>/dev/null || continue
    status=0
    wait "${review_watchers[$key]}" || status=$?
    unset 'review_watchers[$key]'
    (( status != 0 )) || mark_head_verified "${key%%:*}" "${key#*:}"
  done
}

mark_head_verified() {
  local pr=$1
  local head_sha=$2
  local verified_key="$pr:$head_sha"

  completed_review_heads["$verified_key"]=1
}

eligible_rows() {
  eligible_state | jq -r '
    .data.repository.pullRequests.nodes[]
    | [.number, .headRefName, .headRefOid, .title]
    | @tsv
  '
}

# Pass "own" to skip fork PRs, whose branch names can collide with local tasks.
reviewed_rows() {
  eligible_state | jq -r -L "$script_dir/lib" --arg scope "${1:-all}" '
    include "coderabbit-checks";
    .data.repository.pullRequests.nodes[]
    | select($scope != "own" or (.isCrossRepository | not))
    | select(head_reviewed)
    | [.number, .headRefName, .headRefOid, .title]
    | @tsv
  '
}

approved_review_rows() {
  eligible_state <<<"$1" | jq -r '
    .data.repository.pullRequests.nodes[]
    | . as $pr
    | select(
        any(
          .reviews.nodes[]?;
          (.author.login // "") == "coderabbitai"
          and (.commit.oid // "") == $pr.headRefOid
          and (.state // "") == "APPROVED"
        )
      )
    | [.number, .title]
    | @tsv
  '
}

approved_merge_rows() {
  eligible_state <<<"$1" | jq -r '
    .data.repository.pullRequests.nodes[]
    | select(.isCrossRepository | not)
    | . as $pr
    | select(any(.reviews.nodes[]?;
        (.author.login // "") == "coderabbitai"
        and (.commit.oid // "") == $pr.headRefOid
        and (.state // "") == "APPROVED"))
    | [.number, .headRefOid, .headRefName, .title]
    | @tsv
  '
}

approved_archive_rows() {
  eligible_state <<<"$1" | jq -r '
    .data.repository.pullRequests.nodes[]
    | select(.isCrossRepository | not)
    | . as $pr
    | select(any(.reviews.nodes[]?;
        (.author.login // "") == "coderabbitai"
        and (.commit.oid // "") == $pr.headRefOid
        and (.state // "") == "APPROVED"))
    | [.number, .headRefName, .headRefOid, .title]
    | @tsv
  '
}

# PRs CodeRabbit is currently reviewing. Rate-limited PRs are never active,
# even if we still have a local outstanding @coderabbitai review request.
active_review_rows() {
  local state
  state=$(eligible_state <<<"$1" | without_final_skips)
  local pr head_sha title now completed_pr='' completed_head=''
  local -A seen=()

  if [[ -s $review_completion_file ]]; then
    IFS=$'\t' read -r completed_pr completed_head _ <"$review_completion_file"
  fi

  while IFS=$'\t' read -r pr title head_sha; do
    [[ -n ${pr:-} ]] || continue
    [[ $pr != "$completed_pr" || $head_sha != "$completed_head" ]] || continue
    seen[$pr]=1
    printf '%s\t%s\n' "$pr" "$title"
  done < <(
    jq -r -L "$script_dir/lib" '
      include "coderabbit-limits";
      include "coderabbit-checks";
      def is_rate_limited:
        any(
          .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
          (.context // "") == "CodeRabbit"
          and (.creator.login // "") == "coderabbitai"
          and (.description // "") == "Review rate limited"
        )
        or current_rate_limit_reply != null;

      def is_reviewing:
        any(
          .comments.nodes[]?;
          (.author.login // "") == "coderabbitai"
          and (
            .body
            | contains(
                "Currently processing new changes in this PR. This may take a few minutes, please wait"
              )
          )
        )
        or any(
          .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
          (.context // "") == "CodeRabbit"
          and (.creator.login // "") == "coderabbitai"
          and (
            (.state // "") == "PENDING"
            or (
              (.description // "")
              | test("review (in progress|processing)"; "i")
            )
          )
        );

      .data.repository.pullRequests.nodes[]
      | select(is_reviewing and (is_rate_limited | not) and (head_reviewed | not))
      | [.number, .title, .headRefOid]
      | @tsv
    ' <<<"$state"
  )

  [[ -f $review_requests_file ]] || return 0
  now=$(date -u +%s)
  while IFS=$'\t' read -r pr head_sha; do
    [[ -n ${pr:-} && -n ${head_sha:-} ]] || continue
    [[ -z ${seen[$pr]:-} ]] || continue
    title=$(
      jq -r -L "$script_dir/lib" --argjson pr "$pr" --arg head "$head_sha" '
        include "coderabbit-limits";
        include "coderabbit-checks";
        def is_rate_limited:
          any(
            .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
            (.context // "") == "CodeRabbit"
            and (.creator.login // "") == "coderabbitai"
            and (.description // "") == "Review rate limited"
          )
          or current_rate_limit_reply != null;

        .data.repository.pullRequests.nodes[]
        | select(.number == ($pr | tonumber) and .headRefOid == $head)
        | select(is_rate_limited | not)
        | select(head_reviewed | not)
        | .title
      ' <<<"$state"
    )
    [[ -n $title && $title != null ]] || continue
    seen[$pr]=1
    printf '%s\t%s\n' "$pr" "$title"
  done < <(
    awk -F '\t' -v now="$now" -v max_age=900 '
      NF >= 3 {
        head[$1] = $2
        ts[$1] = $3
      }
      END {
        for (pr in ts)
          if (ts[pr] + 0 > 0 && (now - ts[pr]) <= max_age)
            printf "%s\t%s\n", pr, head[pr]
      }
    ' "$review_requests_file"
  )
}

timer_rows() {
  jq -r -L "$script_dir/lib" '
    include "coderabbit-limits";
    # A later "Reviews are available now" reply voids older limits, for
    # example after a plan upgrade.
    ([
      .data.repository.pullRequests.nodes[].comments.nodes[]?
      | select((.author.login // "") == "coderabbitai"
          and (.body | test("Reviews are available now"; "i")))
      | .updatedAt
    ] | max // "") as $available_at
    | .data.repository.pullRequests.nodes[]
    | current_rate_limit_reply as $rate_limit
    | (
        if $rate_limit == null then null
        else
          $rate_limit.body | rate_limit_timer
        end
      ) as $timer
    | select(
        $rate_limit != null
        and $timer != null
        and $rate_limit.updatedAt > $available_at
      )
    | [
        .number,
        .headRefOid,
        $rate_limit.updatedAt,
        $timer.amount,
        $timer.unit
      ]
    | @tsv
  '
}

review_window_safety_for() {
  case $1 in
    minute|minutes|hour|hours) printf '%s\n' "$review_window_safety_minutes" ;;
    *) printf '%s\n' "$review_window_safety_seconds" ;;
  esac
}

latest_expiry() {
  local state=$1
  local latest_update=0
  local selected_expiry=0
  local _pr _head_sha updated_at amount unit updated_epoch expiry safety

  while IFS=$'\t' read -r _pr _head_sha updated_at amount unit; do
    [[ -n ${updated_at:-} && ${amount:-} =~ ^[0-9]+$ ]] || continue
    case $unit in
      second|seconds|minute|minutes|hour|hours) ;;
      *) continue ;;
    esac
    updated_epoch=$(date -u -d "$updated_at" +%s)
    expiry=$(date -u -d "$updated_at + $amount $unit" +%s)
    if (( updated_epoch > latest_update )); then
      latest_update=$updated_epoch
      safety=$(review_window_safety_for "$unit")
      selected_expiry=$((expiry + safety))
    fi
  done < <(timer_rows <<<"$state")

  printf '%s\n' "$selected_expiry"
}

shared_expiry() {
  local expiry=0

  if [[ -f $quota_expiry_file ]]; then
    read -r expiry <"$quota_expiry_file" || true
  fi
  [[ $expiry =~ ^[0-9]+$ ]] || expiry=0
  printf '%s\n' "$expiry"
}

remember_shared_expiry() {
  local expiry=$1
  local current

  [[ $expiry =~ ^[0-9]+$ ]] || return 0
  current=$(shared_expiry)
  (( expiry > current )) || return 0
  # Replace atomically: concurrent readers must never see an empty file.
  local temporary
  temporary=$(mktemp "$quota_expiry_file.XXXXXX")
  printf '%s\n' "$expiry" >"$temporary"
  mv -- "$temporary" "$quota_expiry_file"
}

record_review_request() {
  local pr=$1
  local head_sha=$2
  local requested_at=$3
  local order_lock_file="$queue_order_file.lock" order_lock_fd

  printf '%s\t%s\t%s\n' "$pr" "$head_sha" "$requested_at" \
    >>"$review_requests_file"

  # Remember the reviewed head; the PR is placed by the requeue preference
  # when it returns with a newer one. Until then it keeps its queue position.
  if (( requested_at > 0 )); then
    exec {order_lock_fd}>"$order_lock_file"
    flock -x "$order_lock_fd"
    write_requeued_head "$pr" "$head_sha" 0
    exec {order_lock_fd}>&-
  fi
}

# Request and delegation logs only grow. At monitor start, drop PRs whose
# requests are all past every window, and other PR records of closed PRs.
prune_state_files() {
  local state=$1 temporary now
  now=$(date -u +%s)
  # Interrupted writers, such as an archive scan stopped by a monitor restart,
  # leave their mktemp files behind. No writer keeps one for a day.
  find "$state_root" -maxdepth 1 -mtime +0 \( \
    \( -type f \( -name "$repo_key-*.??????" -o -name "$repo_key-*.tmp.*" \) \) -o \
    \( -type d -name 'task-progress.??????' \) \) -exec rm -rf -- {} + 2>/dev/null || true
  # Routing-failure markers and their locks are only needed while the PR is open.
  local failure open_prs
  if open_prs=$(jq -er '.data.repository.pullRequests.nodes | map(.number) | join(" ")' \
    <<<"$state" 2>/dev/null); then
    for failure in "$state_root/$repo_key"-routing-failure-*; do
      [[ $failure =~ -routing-failure-([0-9]+)(\.lock)?$ ]] || continue
      [[ " $open_prs " == *" ${BASH_REMATCH[1]} "* ]] || rm -f -- "$failure"
    done
  fi
  if [[ -f $review_requests_file ]]; then
    temporary=$(mktemp "$review_requests_file.XXXXXX")
    awk -F '\t' -v now="$now" -v max_age="$((review_request_window > 900 ? review_request_window : 900))" '
      FNR == NR { if ($3 + 0 > 0 && now - $3 <= max_age) recent[$1] = 1; next }
      $1 in recent
    ' "$review_requests_file" "$review_requests_file" >"$temporary"
    mv "$temporary" "$review_requests_file"
  fi
  if [[ -f $review_history_file ]]; then
    temporary=$(mktemp "$review_history_file.XXXXXX")
    awk -F '\t' -v cutoff="$((now - 86400))" '$1 >= cutoff' "$review_history_file" >"$temporary"
    mv "$temporary" "$review_history_file"
  fi
  [[ -n ${open_prs:-} ]] || return 0
  local file order_lock_fd
  exec {order_lock_fd}>"$queue_order_file.lock"
  flock -x "$order_lock_fd"
  for file in "$delegated_prs_file" "$queue_order_file" "$requeued_heads_file" \
    "$other_review_threads_file" "$skipped_heads_file"; do
    [[ -f $file ]] || continue
    temporary=$(mktemp "$file.XXXXXX")
    tr ' ' '\n' <<<"$open_prs" |
      awk -F '\t' 'FNR == NR { open[$1] = 1; next } $1 in open' - "$file" >"$temporary"
    mv "$temporary" "$file"
  done
  exec {order_lock_fd}>&-
}

# review-history.tsv: "epoch<TAB>accepted" when CodeRabbit accepts a queued
# review, "epoch<TAB>limited" when it reports no review available, and
# "epoch<TAB>skipped" when it then skipped the latest accepted review.
record_review_history() {
  printf '%s\t%s\n' "$(date -u +%s)" "$1" >>"$review_history_file"
}

# Prints the estimated start time (epoch) of the next COUNT queued reviews.
# CodeRabbit allows a number of reviews per rolling hour; each "limited" event
# shows that limit as the reviews accepted in the hour before it. Without one,
# reviews only wait for each other's quota check and trigger. A slot that opens
# is used after the wait's safety margin and a quota check; the first review
# after each limit shows how long that takes.
review_slot_estimates() {
  local count=$1 expiry=$2 history=/dev/null
  (( count > 0 )) || return 0
  [[ ! -f $review_history_file ]] || history=$review_history_file
  awk -F '\t' -v now="$(date -u +%s)" -v count="$count" -v expiry="$expiry" \
    -v default_lag="$review_window_safety_minutes" '
    function in_window(t,    i, c) {
      c = 0; oldest = 0
      for (i = 1; i <= n; i++) if (accepted[i] > t - 3600) {
        c++
        if (!oldest || accepted[i] < oldest) oldest = accepted[i]
      }
      return c
    }
    $2 == "accepted" {
      # Back-to-back triggers show how long a quota check and trigger take.
      if (n && $1 - accepted[n] < 600) { gaps += $1 - accepted[n]; gap_count++ }
      # Ignore waits that ended long after the slot opened, such as an
      # empty queue.
      if (opens && $1 >= opens && $1 - opens < 300) { lags += $1 - opens; lag_count++ }
      opens = 0
      accepted[++n] = $1
      # More reviews in an hour than the limit allows: the plan changed. Until
      # the next limit reply, assume the new limit is what has been seen.
      if (capacity && (c = in_window($1)) > capacity) capacity = c
    }
    $2 == "limited" { c = in_window($1); if (c) { capacity = c; opens = oldest + 3600 } }
    $2 == "skipped" && n { n-- }
    END {
      gap = gap_count ? int(gaps / gap_count) : 60
      lag = lag_count ? int(lags / lag_count) : default_lag
      t = expiry > now ? expiry : now
      for (k = 1; k <= count; k++) {
        while (capacity && in_window(t) >= capacity) t = oldest + 3600 + lag
        printf "%s%d", (k > 1 ? " " : ""), t
        accepted[++n] = t
        t += gap
      }
      print ""
    }
  ' "$history"
}

clear_review_request() {
  local pr=$1
  local head_sha=$2

  record_review_request "$pr" "$head_sha" 0
}

recent_review_request_expiry() {
  local pr=$1
  local head_sha=$2
  local now cutoff cutoff_iso comments github_at github_epoch local_epoch=0
  local expiry=0 resolved=false

  now=$(date -u +%s)
  cutoff=$((now - review_request_window))
  cutoff_iso=$(date -u -d "@$cutoff" +%Y-%m-%dT%H:%M:%SZ)

  if [[ -f $review_requests_file ]]; then
    local_epoch=$(
      awk -F '\t' -v pr="$pr" -v head="$head_sha" '
        $1 == pr && $2 == head { requested_at = $3 }
        END { print requested_at + 0 }
      ' "$review_requests_file"
    )
    # The queue's own last request on the PR guards only the head it asked for
    # (above), and nothing once CodeRabbit finished it. A new head pushed after
    # a review, or after a push cancelled one, can be requested at once.
    resolved=$(awk -F '\t' -v pr="$pr" -v head="$head_sha" '
      $1 == pr { last_head = $2; last_at = $3; seen = 1 }
      END { print (seen && (last_at == 0 || last_head != head)) ? "true" : "false" }
    ' "$review_requests_file")
  fi
  if (( local_epoch > cutoff )); then
    expiry=$((local_epoch + review_request_window))
  fi

  comments=$(issue_comments "$pr") || return 1
  github_at=$(
    jq -r -L "$script_dir/lib" --arg cutoff "$cutoff_iso" --argjson resolved "$resolved" '
      include "review-feedback";
      include "coderabbit-limits";
      include "coderabbit-checks";
      . as $comments
      | [
          .[]
          | select(
              .user.login != "coderabbitai[bot]"
              and .created_at >= $cutoff
              and ((.body | without_queue_footer) == "@coderabbitai review")
              and ($resolved and (.body | contains("Posted automatically by [coderabbit-review-queue]")) | not)
            )
      ]
      | sort_by(.created_at)
      | last // null
      | . as $request
      | if . == null then
          empty
        elif any(
          $comments[];
          .user.login == "coderabbitai[bot]"
          and .updated_at >= $request.created_at
          and (.body | rate_limit_reply or final_skip_reply != null)
        ) then
          empty
        else
          .created_at
        end
    ' <<<"$comments"
  )
  if [[ -n $github_at ]]; then
    github_epoch=$(date -u -d "$github_at" +%s)
    if (( github_epoch + review_request_window > expiry )); then
      expiry=$((github_epoch + review_request_window))
    fi
  fi

  printf '%s\n' "$expiry"
}
