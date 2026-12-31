# Running on a schedule

Once you trust the pipeline, automate it with timers on a Linux VPS. autoloop then triages and builds while you sleep, and you review the PRs in the morning. It still never merges.

Before you start, run `autoloop setup` and `autoloop doctor` in the repo on that server, and sign in to `claude` and `gh` there.

## With systemd timers (Linux VPS)

A build doesn't update your checkout, and autoloop reads `autoloop.toml` from there. So let each job run `git pull --ff-only` first, as below. If the pull fails, the job stops, and `systemctl --user status` shows why.

Create a service and timer for both triage and implement. Adjust `OnCalendar` to set the frequency:

```ini
# ~/.config/systemd/user/myapp-triage.service
[Service]
Type=oneshot
WorkingDirectory=/home/user/my-project
ExecStartPre=/usr/bin/git pull --ff-only
ExecStart=/home/user/.local/bin/autoloop triage

# ~/.config/systemd/user/myapp-triage.timer
[Timer]
# Once daily at midnight
OnCalendar=*-*-* 00:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

```ini
# ~/.config/systemd/user/myapp-implement.service
[Service]
Type=oneshot
WorkingDirectory=/home/user/my-project
ExecStartPre=/usr/bin/git pull --ff-only
ExecStart=/home/user/.local/bin/autoloop implement --max-issues 5
# Must outlast the whole run: up to impl_timeout per attempt, plus tests and review, for each issue
TimeoutStartSec=14400

# ~/.config/systemd/user/myapp-implement.timer
[Timer]
# Once daily at 2am
OnCalendar=*-*-* 02:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

If Claude or GitHub can't be reached, for example because your usage limit is reached, `autoloop implement` stops with exit code 1. systemd then shows the service as failed, and `journalctl --user -u myapp-implement` has the reason. You don't have to do anything: the issue stays `ready`, and the next run of the timer tries it again. After three such runs in a row, [the issue gets `needs-human`](how-it-works.md#if-claude-or-github-cant-be-reached).

If you stop the service during a build, or it reaches `TimeoutStartSec`, the issue is `ready` again too. systemd then shows the exit code 143. See [If you stop a build](how-it-works.md#if-you-stop-a-build).

### Let a timer start `autoloop run`

[`autoloop run`](how-it-works.md#build-until-nothing-is-left) waits for your merges and goes on by itself, so issues that depend on each other don't have to wait for the next scheduled time. When nothing is left, it ends, and the timer starts it again later. Timers that start `implement` work as before, and can stay: while `run` is active, they skip their run.

```ini
# ~/.config/systemd/user/myapp-run.service
[Service]
Type=oneshot
WorkingDirectory=/home/user/my-project
ExecStartPre=/usr/bin/git pull --ff-only
ExecStart=/home/user/.local/bin/autoloop run --auto-fix
# For everything it starts together: the agent, the tests and what they start
MemoryMax=8G

# ~/.config/systemd/user/myapp-run.timer
[Timer]
# Every 6 hours, if it isn't running
OnCalendar=*-*-* 00/6:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

- **Don't set a time limit** such as `TimeoutStartSec` or `RuntimeMaxSec`. It would end `run` in the middle of a build. A `oneshot` service has none by itself.
- **After `autoloop run --stop`, the timer starts it again** at the next scheduled time. To keep it off, turn off the timer too: `systemctl --user disable --now myapp-run.timer`. To go on, use `enable --now`.
- **Triage keeps its own timer.** `run` builds what is `ready`, and doesn't triage.

`--max-parallel 2` also works with both kinds of timers. On a small server, leave it out: see [when to stay at 1](how-it-works.md#build-several-issues-at-the-same-time).

### Turn the timers on

Common frequencies:
- Daily: `OnCalendar=*-*-* 00:00:00 UTC`
- Every 6 hours: `OnCalendar=*-*-* 00/6:00:00 UTC`
- Every 2 hours: `OnCalendar=*-*-* 00/2:00:00 UTC`

```bash
systemctl --user daemon-reload
systemctl --user enable --now myapp-triage.timer
systemctl --user enable --now myapp-implement.timer   # or myapp-run.timer

# Enable lingering so timers run when you're not logged in
loginctl enable-linger $USER

# Verify timers are active
systemctl --user list-timers | grep myapp
```

The `timer_prefix` in `autoloop.toml` controls which timers `autoloop status` looks for. Name your timers with your app's prefix. It doesn't have to be "autoloop":

```toml
# If your timers are named myapp-triage.timer / myapp-implement.timer:
timer_prefix = "myapp"

# Default matches autoloop-triage.timer / autoloop-implement.timer:
# timer_prefix = "autoloop"
```

This supports multiple repos on the same VPS. Each repo has its own `autoloop.toml` with a distinct prefix.

## From your phone

You can also start runs by hand from anywhere: see [Using autoloop from Claude](mcp.md).
