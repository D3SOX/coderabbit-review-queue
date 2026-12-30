# SPDX-License-Identifier: GPL-3.0-or-later

# CodeRabbit's PR summary after it refused a PR with too many files. Although
# waiting does not help, it carries the "rate limited by coderabbit.ai" marker.
def file_limit_summary:
  test("This PR contains [0-9]+ files, which is [0-9]+ over the limit of [0-9]+");

# CodeRabbit has worded its rate-limit replies in several ways: "rate limited
# by coderabbit.ai", "More reviews will be available in N minutes", "Next review
# available in: **N minutes**", and under its Fair Usage Limits Policy "You're
# currently rate limited ... Your next review will be available in N minutes".
# On the free plan for public repositories: "Review limit reached ... Next
# included review available in N minutes". Its chat limit, which the queue's
# commands also count against: "exceeded the limit for the number of chat
# messages per hour. Please wait **13 minutes and 24 seconds** before sending
# another message."
def rate_limit_reply:
  test("rate limited by coderabbit\\.ai|currently rate limited|(more reviews|next review) will be available in|next included review available in|exceeded the limit for the number of chat messages"; "i")
  and (file_limit_summary | not);

# The chat limit alone. It refuses a message, but does not end a review that
# already runs. jq 1.8.2 crashes if rate_limit_reply calls this.
def chat_limit_reply:
  test("exceeded the limit for the number of chat messages"; "i");

# {amount, unit} of the wait a rate-limit reply names, or null.
def rate_limit_timer:
  ([capture("(?:refills? in|next (?:included )?review available in:?\\*{0,2}|(?:more reviews|next review) will be available in)\\s*\\*{0,2}(?<amount>[0-9]+)\\s+(?<unit>seconds?|minutes?|hours?)"; "i")]
    | first)
  // ([capture("please wait\\s*\\*{0,2}(?<wait>[^*]+?)\\*{0,2}\\s+before sending"; "i").wait
      | [scan("([0-9]+)\\s*(hour|minute|second)"; "i")
          | (.[0] | tonumber) * {hour: 3600, minute: 60, second: 1}[.[1] | ascii_downcase]]
      | select(length > 0)
      | {amount: add, unit: "seconds"}]
    | first)
  // null;

# A PR's CodeRabbit rate-limit reply, or null once a later reply says reviews
# are available or a review was triggered. Replies to the queue's quota checks
# land on whichever PR it checked, so an old limit must not outlive them.
def current_rate_limit_reply:
  [.comments.nodes[]?
    | select((.author.login // "") == "coderabbitai")
    | select((.body | rate_limit_reply)
        or (.body | test("Reviews are available now|Review triggered"; "i")))]
  | sort_by(.updatedAt)
  | last // null
  | if . != null and (.body | rate_limit_reply) then . else null end;
