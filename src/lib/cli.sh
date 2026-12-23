# SPDX-License-Identifier: GPL-3.0-or-later

show_status() {
  local snapshot_max_age=${1:-10}
  local state expiry now row pr branch_name head_sha title count task_progress review_mode
  local completed_pr completed_head completed_title result
  local finished=''
  local -a active=()
  local -a approved=()
  local -a clean=()
  local -A active_prs=()
  local -A unresolved_prs=()
  local -A finished_prs=()
  local -A queued_prs=()
  local -A approved_prs=()
  local -A unresolved_counts=()
  local -A check_summaries=()

  status_quota_available || return $?
  state=$(snapshot "$snapshot_max_age")
  review_mode=$(merge_after_delegation_mode)
  _claude_agents_json=''
  load_stale_rows "$state" 1
  for row in "${queue_rows[@]}"; do
    IFS=$'\t' read -r pr _ <<<"$row"
    queued_prs[$pr]=1
  done
  while IFS=$'\t' read -r pr row; do
    check_summaries[$pr]=$row
  done < <(check_summary_rows <<<"$state")
  printf 'Repository: %s\n' "$repo"
  printf 'PRs opened: %s\n' "$(jq -r '
    [.data.repository.pullRequests.nodes[]? | select(.createdAt)
      | "\(.number)=\(.createdAt | fromdateiso8601)"] | join(" ")
  ' <<<"$state")"

  while IFS=$'\t' read -r pr title; do
    [[ -n ${pr:-} ]] || continue
    active+=("$pr"$'\t'"$title")
    active_prs[$pr]=1
  done < <(active_review_rows "$state")
  if (( ${#active[@]} > 0 )); then
    printf 'Active reviews:\n'
    for row in "${active[@]}"; do
      IFS=$'\t' read -r pr title <<<"$row"
      printf '  #%s %s\n' "$pr" "$title"
    done
  fi

  while IFS=$'\t' read -r pr title; do
    [[ -n ${pr:-} ]] || continue
    approved+=("$pr"$'\t'"$title")
    approved_prs[$pr]=1
  done < <(approved_review_rows "$state")

  while IFS=$'\t' read -r pr branch_name head_sha title; do
    [[ -n ${pr:-} ]] || continue
    count=$(
      unresolved_coderabbit_rows "$pr" |
        awk 'NF { count++ } END { print count + 0 }'
    )
    unresolved_counts[$pr]=$count
    if (( count > 0 )); then
      unresolved_prs[$pr]=1
      finished_prs[$pr]=1
      task_progress=$(agent_task_progress "$branch_name" "$head_sha")
      add_finished "$pr" "$title" "$count unresolved" "$task_progress"
    else
      clean+=("$pr"$'\t'"$title")
    fi
  done < <(reviewed_rows <<<"$state")

  if [[ -f $delegated_prs_file ]]; then
    while IFS= read -r pr; do
      [[ $pr =~ ^[0-9]+$ && -z ${finished_prs[$pr]:-} ]] || continue
      row=$(jq -r --argjson pr "$pr" '
        .data.repository.pullRequests.nodes[]
        | select(.number == $pr)
        | [.headRefName, .headRefOid, .title]
        | @tsv
      ' <<<"$state")
      [[ -n $row ]] || continue
      [[ -z ${active_prs[$pr]:-} ]] || continue
      IFS=$'\t' read -r branch_name head_sha title <<<"$row"
      count=${unresolved_counts[$pr]:-}
      [[ -n $count ]] || count=$(unresolved_coderabbit_rows "$pr" |
        awk 'NF { count++ } END { print count + 0 }')
      # In agent-decision mode, an idle task with a still-unreviewed head
      # means the monitor can request another review. Show the same queue
      # decision in the UI instead of pinning its old delegation below.
      if (( count == 0 )) && auto_merge_enabled && \
        [[ $review_mode == agent || $review_mode == 0 ]] && \
        [[ -n ${queued_prs[$pr]:-} ]]; then
        continue
      fi
      task_progress=$(agent_task_progress "$branch_name" "$head_sha")
      # A delegated review remains completed for this PR even after the agent
      # pushes a new head and becomes idle. Otherwise the new head looks like
      # an unreviewed PR and is incorrectly put back into the review queue.
      unresolved_prs[$pr]=1
      finished_prs[$pr]=1
      if (( count > 0 )); then
        result="$count unresolved"
      elif [[ -n ${approved_prs[$pr]:-} ]]; then
        result=Approved
      elif [[ $task_progress == *Running* ]]; then
        result='Feedback resolved; agent running'
      elif [[ $task_progress == *Idle* ]]; then
        result='Agent completed review'
      else
        result='Feedback resolved; agent status unknown'
      fi
      add_finished "$pr" "$title" "$result" "$task_progress"
    done <"$delegated_prs_file"
  fi

  # PRs approved without delegation still have agent tasks. Each lookup scans
  # agent sessions or asks the agent host, so run them in parallel.
  local progress_dir
  local -a approved_left=() lookups=()
  progress_dir=$(mktemp -d "$state_root/task-progress.XXXXXX")
  for row in "${approved[@]}"; do
    IFS=$'\t' read -r pr title <<<"$row"
    [[ -z ${unresolved_prs[$pr]:-} ]] || continue
    # An approval can land on a head pushed after the reviewed one; that head
    # is queued or under review again, so show it only in the queue.
    [[ -z ${active_prs[$pr]:-} && -z ${queued_prs[$pr]:-} ]] || continue
    unresolved_prs[$pr]=1
    finished_prs[$pr]=1
    approved_left+=("$row")
    IFS=$'\t' read -r branch_name head_sha <<<"$(jq -r --argjson pr "$pr" '
      .data.repository.pullRequests.nodes[] | select(.number == $pr)
      | [.headRefName, .headRefOid] | @tsv' <<<"$state")"
    [[ -n ${branch_name:-} ]] || continue
    agent_task_progress "$branch_name" "$head_sha" >"$progress_dir/$pr" &
    lookups+=("$!")
  done
  (( ${#lookups[@]} == 0 )) || wait "${lookups[@]}" || true
  for row in "${approved_left[@]}"; do
    IFS=$'\t' read -r pr title <<<"$row"
    task_progress=$(cat "$progress_dir/$pr" 2>/dev/null || true)
    add_finished "$pr" "$title" Approved "${task_progress:-—}"
  done
  rm -rf "$progress_dir"

  # CodeRabbit does not approve every clean review. Those PRs skip the slow
  # agent task lookup, as nothing is left for the agent to do.
  for row in "${clean[@]}"; do
    IFS=$'\t' read -r pr title <<<"$row"
    [[ -z ${finished_prs[$pr]:-} ]] || continue
    finished_prs[$pr]=1
    add_finished "$pr" "$title" 'Reviewed; no open feedback' —
  done

  # The review finished, but the snapshot does not show it yet.
  if [[ -s $review_completion_file ]]; then
    IFS=$'\t' read -r completed_pr completed_head completed_title \
      <"$review_completion_file"
    if [[ $completed_pr =~ ^[0-9]+$ ]] && \
      [[ -z ${finished_prs[$completed_pr]:-} ]] && \
      jq -e --argjson pr "$completed_pr" --arg head "$completed_head" '
        any(.data.repository.pullRequests.nodes[];
          .number == $pr and .headRefOid == $head)
      ' <<<"$state" >/dev/null; then
      unresolved_prs[$completed_pr]=1
      add_finished "$completed_pr" "$completed_title" \
        'Review completed; syncing details' —
    fi
  fi

  # Rebuild queue without unresolved PRs for display. load_stale_rows already
  # excludes them for the monitor; keep the same rule visible in --status.
  if (( ${#stale[@]} + ${#held[@]} == 0 )); then
    if (( ${#active[@]} == 0 )) && [[ -z $finished ]]; then
      printf 'No eligible open PR has an outstanding CodeRabbit review request.\n'
    fi
  else
    local waiting=0
    printf 'Queued PRs:\n'
    for row in "${queue_rows[@]}"; do
      IFS=$'\t' read -r pr _updated_at _branch_name _head_sha title _limit_at <<<"$row"
      [[ -z ${unresolved_prs[$pr]:-} ]] || continue
      # Still listed for ordering, but mark in-flight reviews clearly.
      if [[ -n ${held_reasons[$pr]+set} ]]; then
        printf '  #%s %s (waiting for other bots: %s)\n' "$pr" "$title" "${held_reasons[$pr]}"
      elif [[ -n ${active_prs[$pr]:-} ]]; then
        printf '  #%s %s (in progress)\n' "$pr" "$title"
      else
        printf '  #%s %s\n' "$pr" "$title"
        ((waiting+=1))
      fi
    done

    expiry=$(latest_expiry "$state")
    quota_expiry=$(shared_expiry)
    (( quota_expiry > expiry )) && expiry=$quota_expiry
    now=$(date -u +%s)
    if (( expiry > now )); then
      printf 'Next outstanding rate limit expires at %s UTC.\n' \
        "$(date -u -d "@$expiry" +%Y-%m-%dT%H:%M:%SZ)"
    fi
    # Only a running monitor starts reviews. Each time is for a queue position,
    # so the GUI can apply them to its own order.
    if (( waiting > 0 )) && local_monitor_pid >/dev/null; then
      # The monitor can also wait for other reasons, such as a recent request
      # for the same head; the first review starts no earlier than that.
      local wake
      wake=$(awk -F '\t' '$1 == "waiting" { print $4 + 0 }' "$monitor_state_file" 2>/dev/null) || wake=0
      (( ${wake:-0} > expiry )) && expiry=$wake
      printf 'Estimated review starts: %s\n' "$(review_slot_estimates "$waiting" "$expiry")"
    fi
  fi

  if [[ -n $finished ]]; then
    printf '\nFinished CodeRabbit reviews:%s\n' "$finished"
  fi
}

# Appends one finished review to show_status's $finished, using its
# $check_summaries for the CI line.
add_finished() {
  finished+=$'\n'"  #$1 $2"$'\n'"    Result: $3"
  [[ -z ${check_summaries[$1]:-} ]] ||
    finished+=$'\n'"    Checks: ${check_summaries[$1]}"
  finished+=$'\n'"    Agent task: $4"
}

# Summarizes each PR head's CI checks, e.g. "4/12 passed, 1 failed, 7 pending".
check_summary_rows() {
  jq -r -L "$script_dir/lib" '
    include "latest-checks";
    def outcome:
      if .status then
        if (.status | ascii_upcase) != "COMPLETED" then "pending"
        elif (.conclusion // "" | ascii_upcase) | IN("SUCCESS", "NEUTRAL", "SKIPPED") then "passed"
        else "failed" end
      elif (.state // "" | ascii_upcase) == "SUCCESS" then "passed"
      elif (.state // "" | ascii_upcase) | IN("PENDING", "EXPECTED") then "pending"
      else "failed" end;
    .data.repository.pullRequests.nodes[]
    | ([.commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?]
      | latest_checks | map(outcome)) as $outcomes
    | select($outcomes | length > 0)
    | ($outcomes | map(select(. == "failed")) | length) as $failed
    | ($outcomes | map(select(. == "pending")) | length) as $pending
    | [.number,
        "\($outcomes | map(select(. == "passed")) | length)/\($outcomes | length) passed"
        + (if $failed > 0 then ", \($failed) failed" else "" end)
        + (if $pending > 0 then ", \($pending) pending" else "" end)]
    | @tsv
  '
}

list_repositories() {
  local org selection candidate login
  local -A seen=()
  local -a orgs=()

  # Personal repos are not covered by orgs/*/installations. Discover them the
  # same way as org installs with repository_selection=selected: via PRs that
  # CodeRabbit has already commented on. Archived repositories take no PRs.
  login=$(gh api user --jq .login)
  while IFS= read -r candidate; do
    [[ -n $candidate && -z ${seen[$candidate]:-} ]] || continue
    seen[$candidate]=1
    printf '%s\n' "$candidate"
  done < <(
    gh api --paginate -X GET search/issues \
      -f "q=user:$login is:pr commenter:coderabbitai[bot] archived:false" \
      -f per_page=100 \
      --jq '.items[].repository_url | split("/")[-2:] | join("/")'
  )

  mapfile -t orgs < <(
    gh api --paginate user/orgs --jq '.[].login'
  )

  for org in "${orgs[@]}"; do
    selection=$(
      gh api "orgs/$org/installations" --jq '
        [
          .installations[]
          | select((.app_slug | ascii_downcase) == "coderabbitai")
          | .repository_selection
        ][0] // empty
      ' 2>/dev/null
    ) || continue
    [[ -n $selection ]] || continue

    if [[ $selection == all ]]; then
      while IFS= read -r candidate; do
        [[ -n $candidate && -z ${seen[$candidate]:-} ]] || continue
        seen[$candidate]=1
        printf '%s\n' "$candidate"
      done < <(
        gh api --paginate -X GET "orgs/$org/repos" \
          -f type=all \
          -f sort=updated \
          -f per_page=100 \
          --jq '.[] | select(.archived | not) | .full_name'
      )
    else
      while IFS= read -r candidate; do
        [[ -n $candidate && -z ${seen[$candidate]:-} ]] || continue
        seen[$candidate]=1
        printf '%s\n' "$candidate"
      done < <(
        gh api --paginate -X GET search/issues \
          -f "q=org:$org is:pr commenter:coderabbitai[bot] archived:false" \
          -f per_page=100 \
          --jq '.items[].repository_url | split("/")[-2:] | join("/")'
      )
    fi
  done
}

show_gui() {
  python3 "$gui_script"
}

delegate_pr_now() {
  local requested_pr found failed=0
  local state pr branch_name head_sha title

  state=$(snapshot 0)
  for requested_pr in "$@"; do
    found=0
    while IFS=$'\t' read -r pr branch_name head_sha title; do
      [[ $pr == "$requested_pr" ]] || continue
      found=1
      force_delegation=1
      if ! route_unresolved_review "$pr" "$branch_name" "$head_sha" "$title"; then
        failed=1
      fi
      break
    done < <(reviewed_rows own <<<"$state")

    if (( ! found )); then
      printf 'PR #%s is not an eligible open pull request.\n' "$requested_pr" >&2
      failed=1
    fi
  done
  return "$failed"
}

delegate_all_now() {
  local state pr branch_name head_sha title failed=0
  state=$(snapshot 0)
  force_delegation=1
  while IFS=$'\t' read -r pr branch_name head_sha title; do
    [[ -n ${pr:-} ]] || continue
    route_unresolved_review "$pr" "$branch_name" "$head_sha" "$title" || failed=1
  done < <(reviewed_rows own <<<"$state")
  return "$failed"
}

validate_repo() {
  local canonical
  if ! canonical=$(gh repo view "$repo" --json nameWithOwner --jq .nameWithOwner 2>/dev/null); then
    printf 'Repository %s could not be found or accessed.\n' "$repo" >&2
    return 1
  fi
  if [[ $canonical != "$repo" ]]; then
    printf 'Repository name is %s, not %s.\n' "$canonical" "$repo" >&2
    return 1
  fi
  printf '%s\n' "$canonical"
}

ensure_fdflags() {
  if type -t fdflags >/dev/null 2>&1; then
    return 0
  fi
  local candidate
  for candidate in /usr/lib/bash/fdflags /usr/lib64/bash/fdflags; do
    if enable -f "$candidate" fdflags 2>/dev/null; then
      return 0
    fi
  done
  return 1
}

# Keep flock fds out of exec'd children (e.g. sleep). Otherwise a SIGTERM to the
# monitor shell can leave an orphan child holding the lock with no pid file.
set_cloexec() {
  local fd=$1
  ensure_fdflags && fdflags -s +cloexec "$fd"
}

# Background workers must not keep the monitor's or another scan's lock alive.
close_inherited_locks() {
  local name
  for name in monitor_lock_fd routing_scan_fd approval_scan_fd archive_scan_fd; do
    [[ -n ${!name:-} ]] || continue
    eval "exec ${!name}>&-"
    printf -v "$name" ''
  done
}

monitor_pid_alive() {
  local pid
  [[ -f $monitor_pid_file ]] || return 1
  pid=$(head -n 1 "$monitor_pid_file" 2>/dev/null || true)
  [[ $pid =~ ^[0-9]+$ ]] || return 1
  [[ -e /proc/$pid ]]
}

clear_stale_monitor_lock() {
  monitor_pid_alive && return 1
  if command -v fuser >/dev/null 2>&1; then
    fuser -k "$monitor_lock_file" >/dev/null 2>&1 || true
  fi
  rm -f "$monitor_pid_file"
  return 0
}

claim_monitor() {
  exec {monitor_lock_fd}>"$monitor_lock_file"
  if flock -n "$monitor_lock_fd"; then
    set_cloexec "$monitor_lock_fd" || true
    printf '%s\n' "$$" >"$monitor_pid_file"
    return 0
  fi
  exec {monitor_lock_fd}>&-

  if monitor_pid_alive; then
    return 1
  fi

  printf 'Clearing a stale monitor lock for %s.\n' "$repo" >&2
  clear_stale_monitor_lock || return 1

  exec {monitor_lock_fd}>"$monitor_lock_file"
  flock -n "$monitor_lock_fd" || return 1
  set_cloexec "$monitor_lock_fd" || true
  printf '%s\n' "$$" >"$monitor_pid_file"
}

cleanup_monitor() {
  rm -f "$monitor_pid_file"
  rm -f "$monitor_state_file"
  # Pre-cloexec leftovers: stop children that may still hold inherited lock fds.
  pkill -P $$ >/dev/null 2>&1 || true
}

monitor_snapshot() {
  local data
  local warned=0

  while true; do
    wait_for_github_quota
    if data=$(snapshot 5); then
      break
    fi
    printf 'GitHub status refresh failed; retrying in 30 seconds.\n' >&2
    if (( warned == 0 )); then
      desktop_notify \
        'CodeRabbit monitor waiting' \
        "$repo status could not be refreshed. Retrying automatically."
      warned=1
    fi
    sleep 30
  done
  printf '%s\n' "$data"
}
