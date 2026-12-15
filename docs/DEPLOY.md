# Deploy with an AI agent

Campus ships a `campus-deploy` skill (see `../skills/campus-deploy/SKILL.md`) that guides an agent through setup. The one hard requirement is an OpenAI-compatible `/v1` endpoint with tool calling, and the skill also covers every optional service and a verifiable preflight. Point your agent at it:

> Use the campus-deploy skill in this repo to set up Campus. My goal: <your goal>.

Replace `<your goal>` with what you actually want, for example "I have an OpenAI API key and want chat working against my Brightspace courses." The skill tells the agent the real prerequisites so it doesn't guess.


## Deploying on every push (optional)

If you host Campus on a machine you push to from somewhere else, a two-minute
timer closes the gap between "pushed" and "running" — no manual pull. The
important part is what it refuses to do:

- **Uncommitted edits or unpushed local commits** — skip. A checkout someone is
  editing is not a deploy target.
- **CI unfinished or failed** — skip. Deploy what the suite has already passed.
- **The same commit that failed to start last time** — skip, so a bad push does
  not become a restart loop.

Otherwise it fast-forwards, rebuilds the web bundle (`scripts/build-web.sh`),
restarts the service, then polls `/api/health`. If the app does not come up, the
previous commit is restored, rebuilt and restarted, and the failure is reported.

```ini
# /etc/systemd/system/campus-deploy.service  (oneshot, runs as the repo owner)
[Service]
Type=oneshot
User=campus
WorkingDirectory=/srv/campus
ExecStart=/srv/campus/scripts/autodeploy.sh
```

```ini
# /etc/systemd/system/campus-deploy.timer
[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
RandomizedDelaySec=20s

[Install]
WantedBy=timers.target
```

`scripts/autodeploy.sh` is the logic above — keep it on the host rather than in
the checkout, so a broken commit cannot break the thing that deploys commits.
The same shape works with a CI job that SSHes in, if you would rather push than
poll.

With a two-minute poll, a push is live roughly CI time + 2 minutes after it
lands on the branch the timer watches.

A deploy that cannot be rolled back is a restart loop with extra steps.

A commit that needs to be live now can say so: `deploy-now` in the subject
takes the fast path and settles with CI afterwards.

With the fast path, a `deploy-now` commit goes live in roughly 20 seconds; an
ordinary commit waits for CI (about a minute) and then for the next poll.

A push that touches neither `web/` nor the lockfile skips the web build, which is
the slowest step.
