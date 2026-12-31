# SPDX-License-Identifier: GPL-3.0-or-later

# Checks GitHub's own API quota on every twelfth poll.
poll_github_quota() {
  (( $1 % 12 != 1 )) || wait_for_github_quota
}

wait_until() {
  local expiry=$1
  local notification_mode=${2:-notify}
  local now delay wake interval announced=0

  now=$(date -u +%s)
  (( expiry > now )) || return 0
  delay=$((expiry - now))
  wake=$(human_expiry "$expiry")
  printf 'Waiting until CodeRabbit expiry %s (%s seconds).\n' "$wake" "$delay"
  # A wait this short is only the floored-countdown safety margin, not a new
  # review window worth announcing immediately before the quota recheck.
  if [[ $notification_mode != quiet ]] &&
    (( delay > review_window_safety_minutes )); then
    announced=1
    desktop_notify \
      'CodeRabbit queue waiting' \
      "Next review window opens $wake."
  fi
  while (( delay > 0 )); do
    interval=$delay
    (( interval <= 5 )) || interval=5
    sleep "$interval"
    # The GUI's "Check now" ends the wait early.
    [[ ! -e $check_quota_now_file ]] || return 0
    now=$(date -u +%s)
    delay=$((expiry - now))
  done
  # Ding when a real rate-limit wait ends (slot opens), not when a review finishes.
  if (( announced == 1 )) && notify_sound_enabled; then
    play_notification_sound || true
  fi
}

human_time() {
  local expiry=$1

  # Prefer the locale's 12/24-hour style (%p is empty under 24-hour locales).
  if [[ -n $(date +%p) ]]; then
    date -d "@$expiry" +'%-I:%M %p'
  else
    date -d "@$expiry" +'%H:%M'
  fi
}

human_expiry() {
  local expiry=$1
  local today tomorrow target time

  today=$(date +%F)
  tomorrow=$(date -d tomorrow +%F)
  target=$(date -d "@$expiry" +%F)
  time=$(human_time "$expiry")

  if [[ $target == "$today" ]]; then
    printf 'today at %s' "$time"
  elif [[ $target == "$tomorrow" ]]; then
    printf 'tomorrow at %s' "$time"
  else
    printf '%s at %s' "$(date -d "@$expiry" '+%a, %d %b')" "$time"
  fi
}

# A REST GET that revalidates with the last ETag. GitHub does not count a 304
# against the REST quota, so polling an unchanged resource is free. --slurp
# matches `gh api --paginate --slurp`; a resource with more pages skips the cache.
github_get() {
  local slurp=0 url cache_dir cache etag='' response status=0 status_line headers body temporary
  if [[ $1 == --slurp ]]; then
    slurp=1
    shift
  fi
  url=$1
  cache_dir="$runtime_root/coderabbit-review-queue-etags"
  cache="$cache_dir/$(sha1sum <<<"$repo $url" | cut -c1-40)"
  [[ -f $cache ]] && etag=$(head -n 1 "$cache")
  # gh exits 1 on a 304, so the status line decides.
  response=$(gh api -i ${etag:+-H "If-None-Match: $etag"} "$url" 2>/dev/null) || status=$?
  status_line=${response%%$'\n'*}
  if [[ $status_line != HTTP/* ]]; then
    # Not a response with headers (a test double, for example).
    printf '%s\n' "$response"
    return "$status"
  fi
  case ${status_line#HTTP/* } in
    304*)
      touch "$cache"
      body=$(tail -n +2 "$cache")
      ;;
    2*)
      headers=$(awk '/^\r?$/ { exit } { print }' <<<"$response")
      body=$(awk 'found { print; next } /^\r?$/ { found=1 }' <<<"$response")
      if rg -qi '^link:.*rel="next"' <<<"$headers"; then
        if (( slurp )); then
          gh api --paginate --slurp "$url"
        else
          gh api --paginate "$url"
        fi
        return
      fi
      etag=$(awk -F ': ' 'tolower($1) == "etag" { sub(/\r$/, "", $2); print $2 }' <<<"$headers")
      if [[ -n $etag ]] && mkdir -p -m 700 "$cache_dir"; then
        temporary=$(mktemp "$cache.XXXXXX")
        printf '%s\n%s\n' "$etag" "$body" >"$temporary"
        mv "$temporary" "$cache"
        # Entries are per head or PR; drop the ones no poll has used lately.
        find "$cache_dir" -type f -mmin +60 -delete 2>/dev/null || true
      fi
      ;;
    *)
      printf 'GitHub request failed: %s\n' "${status_line%$'\r'}" >&2
      return 1
      ;;
  esac
  if (( slurp )); then
    printf '[%s]\n' "$body"
  else
    printf '%s\n' "$body"
  fi
}

# All issue comments as one array. Without --slurp, gh emits one array per
# page and jq would answer once per page.
issue_comments() {
  github_get --slurp "repos/$repo/issues/$1/comments?per_page=100" |
    jq -c 'add // []'
}

quota_row_from_comments() {
  local since=$1

  jq -r -L "$script_dir/lib" --arg since "$since" '
    include "coderabbit-limits";
    [
      .[]
      # CodeRabbit can report a limit by editing its PR summary instead of
      # answering the check.
      | select(
          .user.login == "coderabbitai[bot]"
          and (.updated_at // .created_at) >= $since
        )
      | (.at = (.updated_at // .created_at))
      | . as $comment
      | .body as $body
      | (
          [
            $body
            | capture(
                "(?<remaining>[0-9]+)(?:\\s*/\\s*[0-9]+)?\\s+reviews? remaining";
                "i"
              )
          ]
          | first // null
        ) as $remaining_match
      | (
          if $remaining_match == null then null
          else ($remaining_match.remaining | tonumber)
          end
        ) as $remaining
      | ($body | rate_limit_timer) as $timer
      | if ($body | test("reviews are available now"; "i")) then
          {
            remaining: -1,
            at: $comment.at,
            timer: null
          }
        elif $remaining != null then
          {
            remaining: $remaining,
            at: $comment.at,
            timer: $timer
          }
        elif (
          $timer != null
          and (
            ($body | rate_limit_reply)
            or ($body | test("review limit|no reviews? remaining|couldn.t start this review"; "i"))
          )
        ) then
          {
            remaining: 0,
            at: $comment.at,
            timer: $timer
          }
        else
          empty
        end
    ]
    | sort_by(.at)
    | last // empty
    | [
        .remaining,
        .at,
        (.timer.amount // 0),
        (.timer.unit // "seconds")
      ]
    | @tsv
  '
}

quota_check_cancel_requested() {
  [[ -f $quota_check_cancelled_file && ! -s $quota_check_cancelled_file ]]
}

# Sleeps between polls for CodeRabbit's answer, but not past a cancel.
quota_poll_sleep() {
  local second
  for ((second = 0; second < github_poll_interval; second++)); do
    ! quota_check_cancel_requested || return 0
    sleep 1
  done
}

# Sets late_quota_row and late_quota_pr to the newest answer to a quota check
# the monitor stopped waiting for. CodeRabbit's quota covers the repository,
# so a late answer on any PR is current. Forgets checks once they are too old.
# Takes the PR being checked and its comments, which need no second request.
find_late_quota_answer() {
  local pr=$1 check check_pr asked row oldest
  local -a kept=()
  local -A comments=([$pr]=$2)
  late_quota_row='' late_quota_pr=''
  oldest=$(date -u -d "@$(( $(date -u +%s) - quota_late_answer_window ))" +%Y-%m-%dT%H:%M:%SZ)
  for check in "${quota_unanswered_checks[@]}"; do
    IFS=$'\t' read -r check_pr asked <<<"$check"
    [[ $asked > "$oldest" ]] || continue
    kept+=("$check")
    [[ -v comments[$check_pr] ]] || comments[$check_pr]=$(issue_comments "$check_pr") ||
      comments[$check_pr]='[]'
    row=$(quota_row_from_comments "$asked" <<<"${comments[$check_pr]}")
    # The second field is the answer's time.
    if [[ -n $row && ( -z $late_quota_row || $(cut -f2 <<<"$row") > $(cut -f2 <<<"$late_quota_row") ) ]]; then
      late_quota_row=$row
      late_quota_pr=$check_pr
    fi
  done
  quota_unanswered_checks=("${kept[@]}")
  [[ -n $late_quota_row ]]
}

query_quota() {
  local pr=$1
  local title=$2
  local command command_at comments row='' amount unit attempt=0 cancelled='' started now deadline notified=0
  local body="@coderabbitai rate limit"$'\n\n'"$queue_comment_footer"

  printf 'Checking CodeRabbit quota on PR #%s: %s\n' "$pr" "$title"
  # quota-check-cancelled holds the time of the last cancelled check. Empty,
  # it is a request to cancel; with no check running, it cancels earlier ones.
  if quota_check_cancel_requested; then
    date -u +%Y-%m-%dT%H:%M:%SZ >"$quota_check_cancelled_file"
  fi
  [[ ! -f $quota_check_cancelled_file ]] || cancelled=$(<"$quota_check_cancelled_file")
  # CodeRabbit can take over 30 minutes to answer. After a restart, keep
  # waiting on an unanswered check instead of asking again, and use a late
  # answer to a check this monitor stopped waiting for.
  started=$(date -u +%s)
  comments=$(issue_comments "$pr") || comments='[]'
  command_at=$(jq -r --arg body "$body" --arg cancelled "$cancelled" \
    --arg cutoff "$(date -u -d "@$((started - quota_answer_window))" +%Y-%m-%dT%H:%M:%SZ)" '
    [.[] | select(.body == $body and .created_at > $cancelled and .created_at >= $cutoff)
      | .created_at] | max // empty
  ' <<<"$comments")
  if [[ -n $command_at && -z $(quota_row_from_comments "$command_at" <<<"$comments") ]]; then
    printf 'Still waiting for CodeRabbit to answer the quota check posted at %s.\n' "$command_at"
  elif find_late_quota_answer "$pr" "$comments"; then
    printf 'CodeRabbit answered the earlier quota check on PR #%s late.\n' "$late_quota_pr"
    row=$late_quota_row
  else
    command=$(gh api -X POST "repos/$repo/issues/$pr/comments" -f body="$body") || return 1
    command_at=$(jq -r '.created_at // empty' <<<"$command")
    # An empty cutoff would accept every old quota reply on the PR.
    [[ -n $command_at ]] || return 1
  fi

  [[ -n $row ]] || deadline=$(( $(date -u -d "$command_at" +%s) + quota_answer_window ))
  while [[ -z $row ]]; do
    ((attempt += 1))
    if quota_check_cancel_requested; then
      printf '%s\n' "$command_at" >"$quota_check_cancelled_file"
      quota_unanswered_checks+=("$pr"$'\t'"$command_at")
      printf 'Cancelled the quota check on PR #%s; the next check asks CodeRabbit again.\n' "$pr"
      return 1
    fi
    poll_github_quota "$attempt"
    comments=$(issue_comments "$pr")
    row=$(quota_row_from_comments "$command_at" <<<"$comments")
    [[ -z $row ]] || break
    if (( ${#quota_unanswered_checks[@]} )) && find_late_quota_answer "$pr" "$comments"; then
      printf 'CodeRabbit answered the earlier quota check on PR #%s late.\n' "$late_quota_pr"
      row=$late_quota_row
      break
    fi
    now=$(date -u +%s)
    if (( now >= deadline )); then
      printf 'CodeRabbit did not answer the quota check within 30 minutes; asking again in two minutes.\n' >&2
      quota_unanswered_checks+=("$pr"$'\t'"$command_at")
      return 1
    fi
    if (( !notified && now - started >= quota_delay_notice )); then
      notified=1
      printf 'CodeRabbit has not answered the quota check after five minutes; still waiting.\n' >&2
      desktop_notify \
        'CodeRabbit quota check delayed' \
        "PR #$pr — $title"$'\n''No response after five minutes. Still waiting; right-click the countdown to cancel the check.'
    fi
    quota_poll_sleep
  done

  # Older answers say nothing new.
  quota_unanswered_checks=()
  IFS=$'\t' read -r quota_remaining response_at amount unit <<<"$row"
  quota_expiry=0
  if [[ $amount =~ ^[0-9]+$ ]] && (( amount > 0 )); then
    quota_expiry=$(
      date -u -d "$response_at + $amount $unit" +%s
    )
    quota_expiry=$((quota_expiry + $(review_window_safety_for "$unit")))
  fi

  if (( quota_remaining < 0 )); then
    printf 'CodeRabbit reports reviews are available now.\n'
  elif (( quota_remaining == 0 )); then
    printf 'CodeRabbit reports no reviews currently available.\n'
  else
    printf 'CodeRabbit reports %s review(s) available.\n' "$quota_remaining"
  fi
}

coderabbit_commit_statuses() {
  local head_sha=$1 since=$2 statuses checks
  # CodeRabbit publishes CheckRuns now. Poll those first so a running review
  # costs one request; only legacy installations also need commit statuses.
  checks=$(github_get --slurp "repos/$repo/commits/$head_sha/check-runs?check_name=CodeRabbit&per_page=100") || return $?
  checks=$(jq -c -L "$script_dir/lib" '
    include "coderabbit-checks";
    [(if type == "array" then .[] else . end)
      | objects | .check_runs[]? | coderabbit_check_context
      | select(.context == "CodeRabbit" and .creator.login == "coderabbitai")
      | .state |= ascii_downcase]
  ' <<<"$checks") || return 1
  if jq -e --arg since "$since" 'any(.[]; .created_at >= $since)' <<<"$checks" >/dev/null; then
    jq -c '{statuses: .}' <<<"$checks"
    return 0
  fi
  statuses=$(github_get "repos/$repo/commits/$head_sha/status") || return $?
  jq -s '{statuses: ((.[0].statuses // []) + .[1])}' < <(printf '%s\n' "$statuses" "$checks")
}

wait_for_acceptance() {
  local pr=$1
  local triggered_at=$2
  local head_sha=$3
  local title=$4
  local attempt comments statuses result

  for ((attempt = 1; attempt <= acceptance_response_attempts; attempt++)); do
    poll_github_quota "$attempt"
    comments=$(issue_comments "$pr")
    statuses=$(coderabbit_commit_statuses "$head_sha" "$triggered_at")
    result=$(
      jq -r -L "$script_dir/lib" \
        --arg since "$triggered_at" \
        --arg head "$head_sha" \
        --slurpfile statuses <(printf '%s\n' "$statuses") '
        include "coderabbit-limits";
        include "coderabbit-checks";
        ([
          .[]
          | select(.user.login == "coderabbitai[bot]" and .created_at >= $since)
          | .body | final_skip_reply | values
        ] | last) as $skip
        | if $skip != null then
          $skip
        elif (
          any(
            .[];
            .user.login == "coderabbitai[bot]"
            and .updated_at >= $since
            and (
              (.body | rate_limit_reply)
            )
          )
          or any(
            $statuses[0].statuses[];
            .context == "CodeRabbit"
            and .created_at >= $since
            and .description == "Review rate limited"
          )
        ) then
          "limited"
        elif (
          any(
            .[];
            .user.login == "coderabbitai[bot]"
            and (
              (
                .created_at >= $since
                and (.body | test("Review triggered"; "i"))
              )
              or (
                .updated_at >= $since
                and (.body | contains("No actionable comments were generated in the recent review"))
                and (.body | test("between [0-9a-f]+ and " + $head))
                and ((.body | rate_limit_reply) | not)
              )
            )
          )
          or any(
            $statuses[0].statuses[];
            .context == "CodeRabbit"
            and (
              (
                .created_at >= $since
                and .description != "Review rate limited"
              )
              or (
                .description == "Review in progress"
                and .state == "pending"
                and (.created_at | fromdateiso8601)
                    >= (($since | fromdateiso8601) - 60)
              )
            )
          )
        ) then
          "accepted"
        else
          "waiting"
        end
      ' <<<"$comments"
    )
    if [[ $result == "Review skipped:"* ]]; then
      skip_head "$pr" "$head_sha" "$title" "$result"
      return 3
    fi
    if [[ $result == accepted ]]; then
      printf 'CodeRabbit accepted PR #%s.\n' "$pr"
      return 0
    fi
    if [[ $result == limited ]]; then
      printf 'CodeRabbit rate-limited PR #%s; waiting for its updated countdown.\n' "$pr"
      desktop_notify \
        'CodeRabbit review rate-limited' \
        "PR #$pr — $title"$'\n'"Still queued until CodeRabbit's updated countdown expires."
      return 2
    fi
    sleep "$github_poll_interval"
  done

  printf 'Timed out waiting for CodeRabbit to accept PR #%s; retrying later.\n' "$pr" >&2
  desktop_notify \
    'CodeRabbit request unconfirmed' \
    "PR #$pr — $title"$'\n'"CodeRabbit has not accepted the request yet. The duplicate guard stays active; the queue retries later."
  return 1
}

# skipped-heads.tsv: "PR, head, reason". Unskipping rewrites it, so append
# under the queue order lock.
record_skipped_heads() {
  local lock_fd
  exec {lock_fd}>"$queue_order_file.lock"
  flock -x "$lock_fd"
  cat >>"$skipped_heads_file"
  exec {lock_fd}>&-
}

# Leaves the PRs' current heads out of the queue until a new push.
skip_prs() {
  local state pr head_sha rows=''
  state=$(snapshot 60) || {
    printf 'Could not load the pull requests of %s.\n' "$repo" >&2
    return 1
  }
  for pr; do
    IFS=$'\t' read -r _ head_sha < <(pr_branch_and_head "$pr" <<<"$state") || {
      printf 'PR #%s is not open.\n' "$pr" >&2
      return 1
    }
    rows+="$pr"$'\t'"$head_sha"$'\t'"$user_skip_reason"$'\n'
  done
  record_skipped_heads < <(printf '%s' "$rows")
}

# Takes back the user's skips; heads CodeRabbit refused stay skipped.
unskip_prs() {
  local lock_fd temporary
  [[ -f $skipped_heads_file ]] || return 0
  exec {lock_fd}>"$queue_order_file.lock"
  flock -x "$lock_fd"
  temporary=$(mktemp "$skipped_heads_file.XXXXXX")
  awk -F '\t' -v numbers=" $* " -v reason="$user_skip_reason" '
    !($3 == reason && index(numbers, " " $1 " "))
  ' "$skipped_heads_file" >"$temporary"
  mv -- "$temporary" "$skipped_heads_file"
  exec {lock_fd}>&-
}

# Leaves a head CodeRabbit refuses to review out of the queue until a new push.
skip_head() {
  local pr=$1 head_sha=$2 title=$3 reason=$4
  reason=${reason%.}
  record_skipped_heads < <(printf '%s\t%s\t%s\n' "$pr" "$head_sha" "$reason")
  printf 'Skipping PR #%s: %s. Continuing with the queue.\n' "$pr" "$reason"
  desktop_notify 'CodeRabbit review skipped' "PR #$pr: $title"$'\n'"$reason"
}

# CodeRabbit cancels a running review about a minute after a push, which frees
# its slot. Give the replaced head's review that long to end, so the quota
# check that follows does not see the slot still taken.
wait_for_replaced_review_end() {
  local head_sha=$1 since=$2 deadline statuses
  deadline=$(( $(date -u +%s) + replaced_review_settle_seconds ))
  while :; do
    statuses=$(coderabbit_commit_statuses "$head_sha" "$since") || statuses='{}'
    jq -e --arg since "$since" '
      [.statuses[]? | select(.context == "CodeRabbit" and .created_at >= $since)]
      | sort_by(.created_at) | last
      | (.description // "Review in progress") != "Review in progress"
    ' <<<"$statuses" >/dev/null && return 0
    (( $(date -u +%s) < deadline )) || return 0
    sleep "$github_poll_interval"
  done
}

wait_for_review_completion() {
  local pr=$1
  local triggered_at=$2
  local head_sha=$3
  local title=$4
  local attempt statuses result reviews comments failure_reason approved feedback
  local skipped_polls=0 snapshot_state started_at hung

  for ((attempt = 1; ; attempt++)); do
    poll_github_quota "$attempt"
    if (( attempt % 12 == 1 )) && snapshot_state=$(snapshot 60) &&
      ! jq -e --argjson pr "$pr" --arg head "$head_sha" '
        any(.data.repository.pullRequests.nodes[]; .number == $pr and .headRefOid == $head)
      ' <<<"$snapshot_state" >/dev/null; then
      printf 'PR #%s was closed or received a new head; no longer watching %s.\n' \
        "$pr" "${head_sha:0:7}"
      wait_for_replaced_review_end "$head_sha" "$triggered_at"
      return 5
    fi
    statuses=$(coderabbit_commit_statuses "$head_sha" "$triggered_at")
    IFS=$'\t' read -r started_at result < <(
      jq -r -L "$script_dir/lib" --arg since "$triggered_at" '
        include "coderabbit-checks";
        [
          .statuses[]
          | select(
              .context == "CodeRabbit"
              and .created_at >= $since
          )
        ]
        | sort_by(.created_at)
        | last // null
        | [.created_at // $since, (if .description == "Review completed" then "completed"
          elif .description == "Review rate limited" then "limited"
          elif ((.description // "") | final_skip) then .description
          # Legacy statuses say only "Review failed", even with state success.
          elif ((.description // "") | startswith("Review failed")) then .description
          elif .description == "Review skipped" then .description
          else "waiting"
          end)] | @tsv
      ' <<<"$statuses"
    )
    hung=0
    # Without a result, the request failed and says nothing about the review.
    if [[ -n $result ]] &&
      (( $(date -u +%s) - $(date -u -d "$started_at" +%s) >= review_hang_seconds )); then
      hung=1
    fi
    # A check run that ends without a reason (neutral, skipped) can still be
    # superseded by the real run. Treat it as final once it persists.
    if [[ $result == 'Review skipped' ]]; then
      ((skipped_polls+=1))
      if (( skipped_polls >= review_skipped_polls )); then
        printf 'CodeRabbit skipped PR #%s without a reason; rechecking the queue.\n' "$pr"
        return 4
      fi
    else
      skipped_polls=0
    fi
    if [[ $result == "Review skipped:"* ]]; then
      skip_head "$pr" "$head_sha" "$title" "$result"
      return 3
    fi
    if [[ $result == "Review failed"* ]]; then
      printf 'CodeRabbit did not complete PR #%s: %s. Rechecking the queue.\n' "$pr" "${result%.}"
      return 4
    fi
    # The check of a published review can stay in progress.
    if [[ $result == completed ]] || (( hung )); then
      reviews=$(github_get --slurp "repos/$repo/pulls/$pr/reviews?per_page=100")
      comments=$(github_get --slurp "repos/$repo/issues/$pr/comments?per_page=100")
      if jq -s -e -L "$script_dir/lib" \
        --arg since "$triggered_at" \
        --arg head "$head_sha" '
          include "coderabbit-limits";
          .[0] as $reviews | .[1] as $comments |
          any(
            $reviews[][];
            .user.login == "coderabbitai[bot]"
            and (.commit_id // "") == $head
            and (.submitted_at // "") >= $since
            and (
              (.state // "") == "APPROVED"
              or ((.body // "") | gsub("^\\s+|\\s+$"; "") | length) > 0
            )
          )
          or any(
            $comments[][];
            .user.login == "coderabbitai[bot]"
            and (.updated_at // "") >= $since
            and (
              (
                (.body | contains("No actionable comments were generated in the recent review"))
                and (.body | test("between [0-9a-f]+ and " + $head))
                # A running review already names its range in the summary.
                and (.body | contains("Currently processing new changes in this PR") | not)
              )
              or (.body | contains("No files to review."))
            )
            and ((.body | rate_limit_reply) | not)
          )
        ' < <(printf '%s\n' "$reviews" "$comments") >/dev/null; then
        write_review_completion "$pr" "$head_sha" "$title"
        printf 'CodeRabbit finished PR #%s.\n' "$pr"
        approved=$(jq -r --arg since "$triggered_at" --arg head "$head_sha" '
          any(.[][];
            .user.login == "coderabbitai[bot]"
            and (.commit_id // "") == $head
            and (.submitted_at // "") >= $since
            and (.state // "") == "APPROVED")
        ' <<<"$reviews")
        if [[ $approved == true ]]; then
          if ! feedback=$(unresolved_coderabbit_rows "$pr"); then
            desktop_notify 'CodeRabbit approved PR' \
              "PR #$pr — $title"$'\n'"Could not check whether feedback remains."
          elif [[ -n $feedback ]]; then
            desktop_notify 'CodeRabbit approved with feedback' \
              "PR #$pr — $title"$'\n'"Unresolved comments need attention before merging."
          else
            desktop_notify 'CodeRabbit approved PR' \
              "PR #$pr — $title"$'\n'"Approved with no unresolved feedback."
          fi
        else
          desktop_notify 'CodeRabbit review finished' \
            "PR #$pr — $title"$'\n'"Review finished and is ready to inspect."
        fi
        return 0
      fi
    fi
    if (( attempt % 3 == 1 )); then
      comments=$(github_get --slurp "repos/$repo/issues/$pr/comments?per_page=100")
      failure_reason=$(jq -r -L "$script_dir/lib" --arg since "$triggered_at" '
        include "coderabbit-checks";
        [ .[][]
          | select(.user.login == "coderabbitai[bot]"
              and .created_at >= $since)
          | (.body | final_skip_reply) as $skip
          | select($skip != null or (.body | contains("Action not completed")))
          | {at: .created_at, reason: ($skip // (.body | split("</summary>") | .[1] // "") | gsub("<[^>]*>"; "") | split("\n") | map(gsub("^\\s+|\\s+$"; "") | select(length > 0)) | first // "CodeRabbit could not complete the action.")}
        ] | sort_by(.at) | last | .reason // empty
        | if final_skip then "final\t" + . else . end
      ' <<<"$comments")
      # Without a CodeRabbit check on the head, only this reply shows that
      # another request would be refused the same way.
      if [[ $failure_reason == final$'\t'* ]]; then
        skip_head "$pr" "$head_sha" "$title" "${failure_reason#final$'\t'}"
        return 3
      fi
      # Re-requesting a head without new files gets the same reply forever.
      if [[ $failure_reason == 'No files to review.' ]]; then
        write_review_completion "$pr" "$head_sha" "$title"
        printf 'CodeRabbit has no new files to review on PR #%s.\n' "$pr"
        return 0
      fi
      if [[ -n $failure_reason ]]; then
        printf 'CodeRabbit did not complete PR #%s: %s Rechecking the queue.\n' "$pr" "$failure_reason"
        return 4
      fi
    fi
    if [[ $result == limited ]]; then
      printf 'CodeRabbit rate-limited PR #%s before completion.\n' "$pr"
      return 2
    fi
    if (( attempt == completion_delay_notice_attempts )); then
      printf 'CodeRabbit has not finished PR #%s after ten minutes; continuing to wait.\n' \
        "$pr" >&2
    fi
    if (( hung )); then
      printf 'CodeRabbit has not finished PR #%s %s minutes after starting; rechecking the queue.\n' \
        "$pr" "$((review_hang_seconds / 60))" >&2
      return 4
    fi
    sleep "$github_poll_interval"
  done
}

# Background job for one accepted review. Its exit status is that of
# wait_for_review_completion; the monitor reaps it in reap_review_watchers.
watch_review_completion() {
  local pr=$1 triggered_at=$2 head_sha=$3 title=$4 status=0
  trap - EXIT
  close_inherited_locks
  # Several reviews may run at once; poll less often to spare GitHub quota.
  github_poll_interval=15
  completion_delay_notice_attempts=40
  review_skipped_polls=8
  wait_for_review_completion "$pr" "$triggered_at" "$head_sha" "$title" || status=$?
  case $status in
    0|5) clear_review_request "$pr" "$head_sha" ;;
    3)
      # CodeRabbit does not count a skipped review against the limit.
      record_review_history skipped
      clear_review_request "$pr" "$head_sha"
      ;;
    2)
      clear_review_request "$pr" "$head_sha"
      remember_shared_expiry "$(latest_expiry "$(monitor_snapshot)")"
      ;;
  esac
  # A review CodeRabbit skips, cancels (after a push, for example) or does not
  # finish frees its slot, so the wait it reported can be over early. Ask again.
  if (( status >= 3 && status <= 5 && $(shared_expiry) > $(date -u +%s) )); then
    printf 'The review of PR #%s ended early; asking CodeRabbit for its quota again.\n' "$pr"
    : >"$check_quota_now_file"
  fi
  exit "$status"
}

unresolved_coderabbit_rows() {
  local pr=$1
  local cursor='' page has_next
  local thread_query
  local -a args

  read -r -d '' thread_query <<'GRAPHQL' || true
query(
  $owner: String!,
  $name: String!,
  $number: Int!,
  $cursor: String
) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      reviews(last: 100) {
        nodes {
          id
          state
          body
          submittedAt
          author { login }
          commit { oid }
        }
      }
      comments(last: 100) {
        nodes {
          createdAt
          body
          author { __typename login }
        }
      }
      reviewThreads(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          originalLine
          comments(first: 1) {
            nodes {
              author {
                login
              }
            }
          }
        }
      }
    }
  }
}
GRAPHQL

  while true; do
    args=(
      api graphql
      -f query="$thread_query"
      -F owner="$owner"
      -F name="$name"
      -F number="$pr"
    )
    [[ -z $cursor ]] || args+=(-F cursor="$cursor")
    page=$(gh "${args[@]}") || return 1
    if [[ -z $cursor ]]; then
      jq -r -L "$script_dir/lib" '
        include "review-feedback";
        .data.repository.pullRequest
        | unanswered_body_feedback
        | (if ((.body // "") | test("Nitpick comments\\s*\\([1-9][0-9]*\\)"; "i"))
           then ["nitpick:" + .id, "CodeRabbit review-body feedback", 0, false]
           else ["outside-diff:" + .id, "CodeRabbit outside-diff feedback", 0, false]
           end)
        | @tsv
      ' <<<"$page"
    fi
    jq -r '
      .data.repository.pullRequest.reviewThreads.nodes[]
      | select(
          (.isResolved | not)
          and (.comments.nodes | length) > 0
          and ((.comments.nodes[0].author.login // "") == "coderabbitai")
        )
      | [
          .id,
          .path,
          (.line // .originalLine // 0),
          .isOutdated
        ]
      | @tsv
    ' <<<"$page"

    has_next=$(
      jq -r \
        '.data.repository.pullRequest.reviewThreads.pageInfo.hasNextPage' \
        <<<"$page"
    )
    [[ $has_next == true ]] || break
    cursor=$(
      jq -r \
        '.data.repository.pullRequest.reviewThreads.pageInfo.endCursor' \
        <<<"$page"
    )
  done
}
