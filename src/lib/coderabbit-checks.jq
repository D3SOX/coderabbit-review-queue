# SPDX-License-Identifier: GPL-3.0-or-later

include "coderabbit-limits";
include "review-feedback";

# A skip that another request for the same head cannot change. A new head
# can be queued again.
def final_skip_pattern:
  "Review skipped: (?:[0-9]+ files exceed the limit of [0-9]+|bot user not eligible for review)";

def final_skip: test("^" + final_skip_pattern);

# The final skip a reply to the review command starts with, or null. The reply
# is only that sentence, or wraps it in an "Action not completed" block.
def final_skip_reply:
  if test(final_skip_pattern) then
    [gsub("<summary>[^<]*</summary>|<[^>]*>"; "") | split("\n")[]
      | gsub("^\\s+|\\s+$"; "") | select(length > 0)]
    | first // ""
    | [capture("^(?<reason>" + final_skip_pattern + ")").reason]
    | first // null
  else null end;

# Convert CodeRabbit's GitHub Checks API entries to the status-context shape
# used by the queue. Leave other apps and legacy statuses untouched.
def coderabbit_check_context:
  if .name == "CodeRabbit" and (.app.slug // .checkSuite.app.slug) == "coderabbitai" then
    (.status | ascii_upcase) as $status
    | (.conclusion // "" | ascii_upcase) as $conclusion
    | ((.output.title // .title // "") + "\n" + (.output.summary // .summary // "")) as $detail
    # CodeRabbit reviews incrementally; a head with no new files is done.
    | ($status == "COMPLETED" and ($detail | test("No files to review"; "i"))) as $nothing_new
    | . + {
        context: "CodeRabbit",
        creator: {login: "coderabbitai"},
        created_at: (.started_at // .startedAt),
        createdAt: (.started_at // .startedAt),
        updatedAt: (.completed_at // .completedAt // .started_at // .startedAt),
        state: (if $status != "COMPLETED" then "PENDING"
                elif $conclusion == "SUCCESS" or $nothing_new then "SUCCESS" else "ERROR" end),
        description: (
          if $status != "COMPLETED" then "Review in progress"
          elif $detail | test("Review rate limited|rate limit exceeded|currently rate limited|(more reviews|next review) will be available|next included review available"; "i") then "Review rate limited"
          elif $detail | test(final_skip_pattern) then
            ($detail | capture("(?<reason>" + final_skip_pattern + ")").reason)
          elif $conclusion == "SUCCESS" or $nothing_new then "Review completed"
          elif $conclusion | IN("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE") then
            "Review failed: " + $conclusion
          else "Review skipped" end
        )
      }
  else . end;

# CodeRabbit is reviewing the PR's head. A review can hang: its check or summary
# then says so forever, so neither counts once it is $hang_seconds old. A check
# without a start time has not started yet. Run on eligible_state's converted
# check contexts.
def review_running($hang_seconds):
  def recent: . == null or now - fromdateiso8601 < $hang_seconds;
  any(
    .comments.nodes[]?;
    (.author.login // "") == "coderabbitai"
    and (.body | contains(
      "Currently processing new changes in this PR. This may take a few minutes, please wait"
    ))
    and (.updatedAt | recent)
  )
  or any(
    .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
    (.context // "") == "CodeRabbit"
    and (.creator.login // "") == "coderabbitai"
    and (
      (.state // "") == "PENDING"
      or ((.description // "") | test("review (in progress|processing)"; "i"))
    )
    and (.createdAt | recent)
  );

# CodeRabbit withholds its approval until a full review completes, because an
# earlier review did not finish its checks. Its summary, usually the PR's first
# comment, says so until then. Normal reviews do not clear it.
def full_review_notice:
  any(
    (.firstComments.nodes[]?, .comments.nodes[]?);
    (.author.login // "") == "coderabbitai"
    and (.body | split("<!-- approval_notice_start -->")[1] // ""
      | split("<!-- approval_notice_end -->")[0] // ""
      | contains("@coderabbitai full review"))
  );

# The reviewed head needs a full review before CodeRabbit approves it. Findings
# on the head usually bring a push that needs a review anyway, so they wait for
# one, or for CodeRabbit to refuse an approval after them. One full review per
# head: another would not clear a notice that the first one left.
def full_review_due:
  . as $pr
  | [.reviews.nodes[]?
      | select((.author.login // "") == "coderabbitai" and (.commit.oid // "") == $pr.headRefOid)]
    as $reviews
  | ([$reviews[] | select(.state != "DISMISSED" and ((.body // "") | test("\\S"))) | .submittedAt // ""]
      | max) as $findings_at
  | ([.comments.nodes[]?
      | select((.author.login // "") != "coderabbitai" and (.body | requested_review) == "full review")
      | .createdAt] | max) as $requested_at
  | full_review_notice
    and (any($reviews[]; .state == "APPROVED") | not)
    and ($findings_at == null or any(.comments.nodes[]?;
      (.author.login // "") == "coderabbitai"
      and (.createdAt // "") > $findings_at
      and (.body | test("Approval (is still )?withheld.*full review"; "i"))))
    and ($requested_at == null or (any(.commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
      (.context // "") == "CodeRabbit"
      and (.creator.login // "") == "coderabbitai"
      and (.description // "") == "Review completed"
      and (.createdAt // "") >= $requested_at) | not));

# CodeRabbit finished reviewing the PR's head and does not ask for a full review
# of it. A review without new findings leaves no review on the head, only a
# completed status or a summary whose last reviewed range ends at it. Run on
# eligible_state's converted check contexts.
def head_reviewed:
  . as $pr
  | (full_review_due | not) and (any(
      .reviews.nodes[]?;
      (.author.login // "") == "coderabbitai"
      and (.commit.oid // "") == $pr.headRefOid
      # Empty-body reviews are resolve/reply events, not a head review,
      # except an approval: `@coderabbitai approve` marks the head done.
      and (
        (.state // "") == "APPROVED"
        or ((.body // "") | gsub("^\\s+|\\s+$"; "") | length) > 0
      )
    )
    or any(
      .commits.nodes[0].commit.statusCheckRollup.contexts.nodes[]?;
      (.context // "") == "CodeRabbit"
      and (.creator.login // "") == "coderabbitai"
      and (.state // "") == "SUCCESS"
      and (.description // "") == "Review completed"
    )
    or any(
      .comments.nodes[]?;
      (.author.login // "") == "coderabbitai"
      # The summary names the range its last review covered. That range
      # must end at the head; a skip notice elsewhere in the comment can
      # also link the head.
      and (.body | test("(No actionable comments were generated in the recent review|Reviewing files that changed from the base of the PR)"))
      and (.body | test("between [0-9a-f]+ and " + $pr.headRefOid))
      # While a review runs, the summary already names the range it reviews.
      and (.body | contains("Currently processing new changes in this PR") | not)
      and (.body | (rate_limit_reply or file_limit_summary) | not)
    ));
