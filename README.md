# CodeRabbit Review Queue

A Linux desktop queue for CodeRabbit reviews. It tracks each repository's review
window, starts the next eligible review, and shows the queue in a Qt window and
system tray.

## Why this exists

CodeRabbit's rolling limits make several active PRs awkward to manage by hand:
the next window, the reviewed head, and the order of pending PRs can all change.
The queue keeps that state per repository and guards against duplicate review
requests.

## Features

- Queues unreviewed PR heads per repository, with manual ordering and separate
  top/bottom placement options for newly discovered and requeued PRs (both
  default to the top). Drafts, branches, authors, and titles can be excluded;
  `pull` and `dependabot` are excluded by default. Title patterns ignore case
  and accept `*` and `?` wildcards, as in `chore(deps)*`.
- Pins PRs to the top or bottom of the queue: right-click one or more rows in the
  queue table. A pinned PR keeps its end of the queue when other PRs arrive or
  it returns with new commits, until you choose **Unpin** or it closes.
- Leaves a PR out of the queue until its next push: choose **Skip until next
  push** in the same menu. The **Skipped** button below the table lists these
  PRs and puts them back.
- Uses CodeRabbit's quota response to time the next request, rechecks before
  posting, and guards against duplicate `@coderabbitai review` comments.
  Once CodeRabbit accepts a review, the next PR is checked right away, so plans
  with more reviews can run several at once.
  PR heads that CodeRabbit refuses to review, such as oversized PRs, are
  skipped rather than blocking the queue. A PR whose review is still running
  45 minutes after it started counts as hung and returns to the queue.
- Requests `@coderabbitai full review` when CodeRabbit withholds its approval
  until a full review completes. A PR whose review ended that way returns to the
  queue on its own. With findings on its head, it returns after the next push or
  once CodeRabbit refuses `@coderabbitai approve`.
- Can wait for other review bots, per repository. A PR then waits while a bot's
  check run is still running on its head or on a commit pushed before it
  (for up to an hour after the check started), while Codex has not finished
  reviewing it, or while any reviewer other than CodeRabbit has an unresolved
  thread. Codex gets 15 minutes after a push to start, so a bot that skips a
  head does not hold the queue. Once Codex ignores a head that long, no PR
  waits for Codex until it comments or reacts again. Code scanning's check only
  counts while a CodeQL workflow runs.
- Estimates when each queued PR's review starts. The monitor learns how many
  reviews CodeRabbit allows per hour from its own requests and limit replies.
  While it waits, right-click the countdown and choose **Check CodeRabbit now**
  to ask right away, for example after a plan upgrade. While the monitor waits
  for CodeRabbit to answer a check, **Cancel CodeRabbit check** stops waiting,
  and the next check asks again.
- Shows pending and in-progress reviews separately from finished reviews,
  approvals, unresolved feedback, CI check status, and the progress of the
  Codex or Claude task that works on the PR, on this device or on an SSH host.
  Queue order, the last status, and unexpired review windows survive an app
  restart.
- Runs separate monitors for separate repositories, on this device or on
  another one over SSH, and refuses to run two for the same repository. The GUI
  can start, stop, and move them; the tray icon shows the time to the next window, running reviews,
  available reviews, and a stopped monitor, and can show or hide the window.
- Shows an icon for each repository in the repository selector and the tray's
  project menu. The GUI detects it from the repository's icon, logo, or favicon
  images and falls back to colored initials. A green play sign marks repositories
  whose monitor is running, here or on another device. **Project icon** lets you choose
  another repository image, a local file, or the initials. **Reorder
  projects…** sets the order of both lists; newly found repositories go last.
- Shows the images from a PR's description in a grid when you hover its row in
  either table.
- Retries transient GitHub failures and pauses near GitHub API quota limits.
  Desktop notifications are grouped by outcome; the review-available sound can
  be changed, previewed, or disabled, with volume defaulting to 30%.

## Requirements

Required:

- Linux with Bash 4 or newer
- Python 3 and PySide6
- [GitHub CLI](https://cli.github.com/) authenticated with `gh auth login`
- `jq`, `git`, `ripgrep`, and `flock`

Recommended:

- `notify-send` from libnotify for desktop notifications
- Passwordless SSH and an installed queue on the other device, only for agent
  tasks or monitors that run there

The GitHub token remains managed by `gh`; the tool does not read or store it.

## Install

```bash
git clone <repository-url>
cd coderabbit-review-queue
./install.sh
```

The installer uses only user-owned locations:

- executable: `~/.local/bin/coderabbit-review-queue`
- application files: `${XDG_DATA_HOME:-~/.local/share}`
- runtime state: `${XDG_STATE_HOME:-~/.local/state}/coderabbit-review-queue`

Make sure `~/.local/bin` is in the desktop session's `PATH`.
The repository keeps the CLI entry point and GUI in `src/`, Bash functions in
`src/lib/`, and GUI helpers in `src/queue_gui_*.py`. Icons and the desktop entry
are in `assets/`, and checks are in `tests/`. Installation copies the runtime
files into the same locations as earlier versions; existing settings need no
migration.

## Uninstall

From the cloned repository:

```bash
./uninstall.sh
```

Or, after installation:

```bash
coderabbit-review-queue-uninstall
```

Uninstalling preserves runtime state and settings under the XDG state
directory.

## Usage

Open **CodeRabbit Review Queue** from the application launcher, or run:

```bash
coderabbit-review-queue --gui
```

The CLI can also target one repository directly:

```bash
coderabbit-review-queue --repo OWNER/REPOSITORY
```

Useful read-only commands:

```bash
coderabbit-review-queue --repo OWNER/REPOSITORY --status
coderabbit-review-queue --list-repos
```

Set author exclusions in the GUI's **Excluded authors** field, or with the CLI:

```bash
coderabbit-review-queue --repo OWNER/REPOSITORY --set-excluded-authors 'pull,dependabot,another-user'
# Include all authors:
coderabbit-review-queue --repo OWNER/REPOSITORY --set-excluded-authors ''
```

The command saves the setting and exits. Running monitors pick it up on their
next refresh. Usernames are case-insensitive; `dependabot[bot]` and
`app/dependabot` also work. Exclusions apply to the review queue, active-review
list, and finished reviews. They do not cancel an ongoing review.
An empty saved list overrides the defaults. The old `[pull]` title filter is
replaced by these author settings.

If CodeRabbit reports that a PR exceeds its file limit, or that the PR's bot
author has no CodeRabbit review seat, the monitor logs the reason and continues
with the next PR. The queue then leaves that head out, whether CodeRabbit
reported the rejection in its status or in its reply to the review request, and
the rejection does not count toward the estimated review times. Pushing a new
head allows another attempt. The tool uses CodeRabbit's reported limit rather than imposing a
limit on every PR's total changed files.

Repository discovery uses GitHub App installation information visible to the
authenticated account and leaves out archived repositories. An
`OWNER/REPOSITORY` value can also be entered manually.

The finished-reviews table shows the matching Codex or Claude task of each PR.
The **Agent host** dialog lists hosts from `~/.ssh/config`, or you can leave it
on Local. The queue looks up tasks on that host. It only reads them: it never
messages an agent or merges a PR.

**Move monitor…** runs a repository's monitor on another device from
`~/.ssh/config`, or brings it back. The queue must be installed there. Moving
stops a running monitor, copies its settings and queue state, and starts it on
the new device. The window keeps controlling it over SSH: it shows the remote
queue and status, starts and stops it, and sends every settings change there.
Before any monitor starts, the queue asks each SSH host whether it already runs
a monitor for that repository and refuses to start a second one. Desktop
notifications and sounds from a remote monitor appear on that device.

A monitor that was running when its device shut down or crashed starts again
at boot, once you enable the unit the installer adds:

```bash
systemctl --user enable coderabbit-review-queue-monitors.service
```

Stopping a monitor on purpose, or letting it stop on an empty queue, keeps it
stopped after a reboot. On a device without a desktop session, also run
`loginctl enable-linger` so user services start at boot.

After you rename a repository on GitHub, enter its old name in the window. It
offers to move the repository's settings, queue, and monitor to the new name,
on this device and on the monitor's device. Do the same in the window on each
other device you use, or run
`coderabbit-review-queue --repo OLD/NAME --rename-repo NEW/NAME` there.

### Web page

`coderabbit-review-queue --web [PORT]` serves a small page for phones. It lists
the repositories with queue state on this device and starts or stops their
monitors. It also shows each queue and moves PRs in it, and it can start a
monitor for another repository. It listens on `127.0.0.1:8765` only. It runs
every action through the CLI, so it controls monitors on other devices over SSH
like the GUI does.

The installer adds a systemd user unit. To keep the page running and reach it
from your tailnet:

```bash
systemctl --user enable --now coderabbit-review-queue-web.service
tailscale serve --bg --tcp 8765 tcp://127.0.0.1:8765
```

Then open `http://DEVICE.TAILNET.ts.net:8765/`. The page has no login. Anyone
who can reach the port can start, stop, and reorder monitors. The page answers
only to local, IP, and `.ts.net` host names, and it refuses form posts from
other sites. The unit stops only the page, so monitors started from it keep
running when the page restarts.

## Privacy

The source contains no account identifiers, credentials, analytics, or
telemetry.

GitHub access goes through the authenticated `gh` CLI. CodeRabbit is controlled
through comments and statuses on GitHub. Agent tasks on another device are looked
up over SSH.

The GUI downloads project icons through `gh` from each repository's default
branch and caches them under the XDG state directory. Hovering a PR loads its
description through `gh` and downloads its images from GitHub's image hosts.
The GUI keeps their thumbnails in a temporary directory until it exits.

To match a PR branch or head commit to a Codex or Claude task, the tool scans the
session metadata of Codex, Claude Code, and T3 Code. Agent session files stay
where their apps store them, but the queue's local status cache can include task
titles and latest-progress snippets.

Runtime state can include:

- repository names and queue order
- PR metadata, commit hashes, and cached status text
- quota reset timestamps and per-repository settings

That state stays under the XDG state directory and should not be committed or
shared.

## Safety notes

- Review comments are posted only after an authenticated quota check.
- A per-repository lock prevents duplicate monitor processes.
- Review dispatch and quota waits are independent per repository.
- GitHub REST and GraphQL work pauses when either quota approaches its reserve.
- Closing the GUI does not stop an already-running monitor.

## License

GNU General Public License v3.0 or later (GPL-3.0-or-later)
