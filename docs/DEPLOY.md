# Running the public portal

The portal is a read-only web surface over the same store the CLI uses: one Python
process serving JSON and a built React app, behind nginx, on a machine that also runs the
nightly pull by cron. It writes nothing. Corrections arrive as mail and are made in the
CLI, where the confirmation prompt lives.

There is no CI in this repository, so **every check that would have run in a pipeline runs
here, before the service is restarted.** The order below is not a suggestion: a failed
build must never reach a restart, because a restart is the only irreversible step.

## First install

```bash
sudo useradd --system --home /srv/people_tracker tracker
sudo -u tracker git clone https://github.com/SoftHeinrich/people-tracker.git /srv/people_tracker
cd /srv/people_tracker

sudo -u tracker python3 -m venv .venv
sudo -u tracker .venv/bin/pip install -e '.[web]'

sudo -u tracker npm --prefix web ci
sudo -u tracker npm --prefix web run build      # writes web/dist, which the API mounts

sudo cp deploy/tracker-api.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now tracker-api

sudo cp deploy/nginx.conf.example /etc/nginx/sites-available/tracker
sudo ln -s /etc/nginx/sites-available/tracker /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx

sudo -u tracker crontab deploy/crontab.example   # edit the addresses and the ping URL first
```

Then a first pull, bounded — two years is plenty for "what has been published lately" and
keeps it to minutes rather than an afternoon:

```bash
sudo -u tracker -i
cd /srv/people_tracker && .venv/bin/tracker pull --since 2024-01-01
```

## Deploying a change

```bash
cd /srv/people_tracker
sudo -u tracker git pull

# 1. Everything that would be CI. Stop here if any of it fails.
sudo -u tracker .venv/bin/pip install -e '.[web,dev]'
sudo -u tracker .venv/bin/pytest -q            # must pass
sudo -u tracker npm --prefix web ci
sudo -u tracker npm --prefix web run build     # runs tsc --noEmit first; must pass

# 2. Only now.
sudo systemctl restart tracker-api
curl -fsS https://publications.example.org/api/v1/meta | head -c 200
```

If the build fails, the running service is still serving the previous `web/dist` and the
previous code — leave it that way and fix forward. `git pull` alone changes nothing until
the restart.

## When something breaks

| symptom | where to look |
|---|---|
| site is up, data is stale | `tracker runs`, then the cron mail for the last few nights |
| pull mail says "quarantined" | `tracker quarantine --review` — the gate held records back, by design |
| pull mail says a stage failed | `tracker audit --run <id>`, then `tracker pull --resume <id>` |
| no cron mail at all for days | the dead-man's-switch monitor should already have alerted; check the box is up and `crontab -l` still lists the job |
| 502 from nginx | `systemctl status tracker-api`, `journalctl -u tracker-api -n 50` |
| every page 500s right after a CLI run | the service is running older code than wrote the store — a new enum value (a classification method, a rank) fails validation in the old process. `systemctl restart tracker-api`. Deploy order prevents it: restart before running a CLI that writes with the new code |
| slow pages | `journalctl -u tracker-api | grep -c 500ms` — see "when to stop reading JSONL" below |
| disk filling | `tracker prune --dry-run`, then `tracker prune` |

The service logs one line per request — method, path, status, duration — to the journal.

## Two decisions written down

**The API re-reads the store on every request.** ~100 ms of CPU and ~34 MB per call at
1673 papers. That is a deliberate, provisional choice for a small audience, and the nginx
rate limit is what makes it safe to expose. Revisit it — an in-process cache keyed on the
file's mtime, or a SQLite read model written at the end of each pull — when p95 request
time crosses 500 ms or the store passes 10k papers. The request log is how you find out.

**There is no store schema version.** Additive model changes work (new optional fields
default on load); a rename or a type change will fail validation against the live store
with no migration path but hand-editing JSONL. If you make one, back up first
(`scripts/backup.sh`), and be ready to rebuild `papers.jsonl` with a full pull.

## What the portal deliberately does not do

- **No writes.** No POST, PUT or DELETE exists. `tests/test_api.py` asserts it.
- **No auth.** Everything published is derived from public bibliographic sources.
- **No indexing.** `robots.txt` and `X-Robots-Tag: noindex` on every response: the site is
  about named people and is not meant to be the first search result for any of them. The
  About page states what is shown and where to write to have a record corrected or a
  person removed.
- **No verification verdicts, no flags.** The model's judgement about a specific paper is
  operational detail for the maintainer's CLI, not a public statement about a person.
- **No SMTP.** The process holds no mail credentials and cannot be turned into a relay.
