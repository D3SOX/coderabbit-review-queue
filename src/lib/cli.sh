# SPDX-License-Identifier: GPL-3.0-or-later

show_status() {
  local snapshot_max_age=${1:-10}
  local state expiry now row pr branch_name head_sha title count task_progress key
  local completed_pr completed_head completed_title result rows
  local finished=''
  local -a active=()
  local -a approved=()
  local -a clean=()
  # "PR:head<TAB>result<TAB>title" of finished PRs.
  local -a with_task=()
  local -a lookups=()
  local -a reviewed=()
  local count_fd
  local -A count_fds=()
  local -A active_prs=()
  local -A unresolved_prs=()
  local -A finished_prs=()
  local -A queued_prs=()
  local command
  local -A check_summaries=()

  status_quota_available || return $?
  state=$(snapshot "$snapshot_max_age")
  _claude_agents_json=''
  load_stale_rows "$state"
  for row in "${queue_rows[@]}"; do
    IFS=$'\t' read -r pr _ _ _ _ _ command <<<"$row"
    queued_prs[$pr]=${command:-review}
  done
  while IFS=$'\t' read -r pr row; do
    check_summaries[$pr]=$row
  done < <(check_summary_rows <<<"$state")
  printf 'Repository: %s\n' "$repo"
  printf 'PRs opened: %s\n' "$(jq -r '
    [.data.repository.pullRequests.nodes[]? | select(.createdAt)
      | "\(.number)=\(.createdAt | fromdateiso8601)"] | join(" ")
  ' <<<"$state")"
  if [[ -s $queue_pins_file ]]; then
    printf 'Pinned PRs: %s\n' "$(awk -F '\t' '{ printf "%s%s=%s", sep, $1, $2; sep = " " }' "$queue_pins_file")"
  fi

  rows=$(user_skipped_rows <<<"$state")
  if [[ -n $rows ]]; then
    printf 'Skipped PRs:\n'
    while IFS=$'\t' read -r pr title; do
      printf '  #%s %s\n' "$pr" "$title"
    done <<<"$rows"
  fi

  while IFS=$'\t' read -r pr title; do
    [[ -n ${pr:-} ]] || continue
    active_prs[$pr]=1
    IFS=$'\t' read -r branch_name head_sha < <(pr_branch_and_head "$pr" <<<"$state") || true
    [[ -z ${branch_name:-} ]] || lookups+=("$pr"$'\t'"$branch_name"$'\t'"$head_sha")
    active+=("$pr:$head_sha"$'\t'"$title")
  done < <(active_review_rows "$state")

  while IFS=$'\t' read -r pr title; do
    [[ -n ${pr:-} ]] || continue
    approved+=("$pr"$'\t'"$title")
  done < <(approved_review_rows "$state")

  # Ask GitHub about all finished PRs at once.
  mapfile -t reviewed < <(reviewed_rows <<<"$state")
  for row in "${reviewed[@]}"; do
    pr=${row%%$'\t'*}
    exec {count_fd}< <(
      rows=$(unresolved_coderabbit_rows "$pr") || exit 1
      awk 'NF { count++ } END { print count + 0 }' <<<"$rows"
    )
    count_fds[$pr]=$count_fd
  done
  for row in "${reviewed[@]}"; do
    IFS=$'\t' read -r pr branch_name head_sha title <<<"$row"
    count_fd=${count_fds[$pr]}
    # Without a count, the PR must not look clean.
    read -r count <&"$count_fd" || return 1
    exec {count_fd}<&-
    if (( count > 0 )); then
      unresolved_prs[$pr]=1
      finished_prs[$pr]=1
      lookups+=("$pr"$'\t'"$branch_name"$'\t'"$head_sha")
      with_task+=("$pr:$head_sha"$'\t'"$count unresolved"$'\t'"$title")
    else
      clean+=("$pr"$'\t'"$branch_name"$'\t'"$head_sha"$'\t'"$title")
    fi
  done

  for row in "${approved[@]}"; do
    IFS=$'\t' read -r pr title <<<"$row"
    [[ -z ${unresolved_prs[$pr]:-} ]] || continue
    # An approval can land on a head pushed after the reviewed one; that head
    # is queued or under review again, so show it only in the queue.
    [[ -z ${active_prs[$pr]:-} && -z ${queued_prs[$pr]:-} ]] || continue
    unresolved_prs[$pr]=1
    finished_prs[$pr]=1
    IFS=$'\t' read -r branch_name head_sha < <(pr_branch_and_head "$pr" <<<"$state") || true
    [[ -z ${branch_name:-} ]] || lookups+=("$pr"$'\t'"$branch_name"$'\t'"$head_sha")
    with_task+=("$pr:$head_sha"$'\t'Approved$'\t'"$title")
  done

  # CodeRabbit does not approve every clean review.
  for row in "${clean[@]}"; do
    IFS=$'\t' read -r pr branch_name head_sha title <<<"$row"
    [[ -z ${finished_prs[$pr]:-} ]] || continue
    finished_prs[$pr]=1
    lookups+=("$pr"$'\t'"$branch_name"$'\t'"$head_sha")
    with_task+=("$pr:$head_sha"$'\t''Reviewed; no open feedback'$'\t'"$title")
  done

  # The review finished, but the snapshot does not show it yet. A head queued
  # for a full review shows it: CodeRabbit asked for that in its result.
  if [[ -s $review_completion_file ]]; then
    IFS=$'\t' read -r completed_pr completed_head completed_title \
      <"$review_completion_file"
    if [[ $completed_pr =~ ^[0-9]+$ ]] && \
      [[ -z ${finished_prs[$completed_pr]:-} && ${queued_prs[$completed_pr]:-} != 'full review' ]] && \
      branch_name=$(jq -er --argjson pr "$completed_pr" --arg head "$completed_head" '
        .data.repository.pullRequests.nodes[]
        | select(.number == $pr and .headRefOid == $head) | .headRefName
      ' <<<"$state"); then
      unresolved_prs[$completed_pr]=1
      lookups+=("$completed_pr"$'\t'"$branch_name"$'\t'"$completed_head")
      with_task+=("$completed_pr:$completed_head"$'\t''Review completed; syncing details'$'\t'"$completed_title")
    fi
  fi

  (( ${#lookups[@]} == 0 )) || cache_agent_progress < <(printf '%s\n' "${lookups[@]}")
  # The GUI shows an active review's agent task as soon as the review ends,
  # before the next status is there.
  if (( ${#active[@]} > 0 )); then
    printf 'Active reviews:\n'
    for row in "${active[@]}"; do
      IFS=$'\t' read -r key title <<<"$row"
      printf '  #%s %s\n    Agent task: %s\n' \
        "${key%%:*}" "$title" "${agent_progress_cache[$key]:-—}"
    done
  fi
  for row in "${with_task[@]}"; do
    IFS=$'\t' read -r key result title <<<"$row"
    task_progress=${agent_progress_cache[$key]:-—}
    add_finished "${key%%:*}" "$title" "$result" "$task_progress"
  done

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

# Reads a snapshot and prints a PR's "branch<TAB>head".
pr_branch_and_head() {
  jq -r --argjson pr "$1" '
    .data.repository.pullRequests.nodes[]? | select(.number == $pr)
    | [.headRefName, .headRefOid] | @tsv'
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

# Background workers must not keep the monitor's lock alive.
close_inherited_locks() {
  [[ -n $monitor_lock_fd ]] || return 0
  exec {monitor_lock_fd}>&-
  monitor_lock_fd=''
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
