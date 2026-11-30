# CLAUDE.md

Guide for Claude Code (and people) working on **Network Files** ("netappz"): a Flask app for an
office LAN with Files, Notes, Feed, Chat (AI), Convert / Edit PDF, IT support, Missions, Wallet,
Games, Mediaz, Help and an Update log. Users are Thai and English speakers; Thai text must keep
working everywhere (fonts, PDF, OCR).

- Repo: https://github.com/karndiy/netappz (**public**, branch `main`)
- Install / deploy steps: `install.md`. Feature overview: `README.md`.
- Runs at `http://netappz.local` (port 80) and `:5000` via `docker-compose`.

## Layout

| File | What it holds |
|---|---|
| `app.py` | Everything web: `create_app()` factory with all routes, settings (`SETTING_GROUPS`), `HELP_TOPICS`, `UPDATE_LOG`, stores, CLI commands (`claude-next`, `claude-status`, `system-check`) |
| `chat.py` | AI chat (Anthropic API or local models), settings lookup via `chat.setting()` |
| `telegram_bot.py` | Telegram bot (separate `telegram` container, long polling) |
| `google_docs.py` | Google Drive/Docs/Sheets via OAuth refresh token (IT support job sheets) |
| `converters.py`, `pdf_word.py`, `pdf_editor.py` | Convert tools and the in-browser PDF editor |
| `checkers.py`, `youtube.py` | Checkers game, YouTube search for Mediaz |
| `templates/`, `static/` | Jinja templates, one `style.css`, plain JS (no build step) |
| `test_app.py` | unittest/pytest suite (~110 tests, ~4 min) |
| `scripts/` | launchd plists and shell scripts: start on boot, mDNS name, DB backup/restore, request worker |

Services (`docker-compose.yml`): `web` (gunicorn, 1 worker / 8 threads), `db` (Postgres 16),
`redis` (sessions), `backup` (pg_dump to `./backups` every 6 h), `telegram`.
Without `DATABASE_URL` the app falls back to SQLite under `instance/` (used by the tests).

## Rules for every change

1. **Take the runner lock first** (interactive sessions only):
   `mkdir /tmp/netappz-claude.lock` — if it fails, `scripts/claude-worker.sh` is mid-run; wait.
   Remove it with `rmdir` after pushing. The worker's `git add -A` would otherwise sweep
   half-done edits into its commit. *If you were started by `claude-worker.sh`, it already holds
   the lock: don't touch it, and follow that prompt (it commits and pushes for you).*
2. **Update log**: add an entry at the top of `UPDATE_LOG` in `app.py` — bump the version
   (minor for a feature, patch for a fix), today's date, 2–4 plain-language user-facing bullets.
   Check the newest version first; the worker may have just used the next number.
3. **Help page**: edit the `HELP_TOPICS` entries the change touches (add a topic for a new page)
   and set `HELP_VERSION` to the new version. A test fails until it matches `UPDATE_LOG`.
   Make the same change in Thai in `HELP_TOPICS_TH` (same topics, same number of steps and admin
   notes; a test checks). New page labels go in `TRANSLATIONS` with every language.
4. **Tests**: add/update tests in `test_app.py`, then run (all must pass):
   ```sh
   docker run --rm -u root -v "$PWD:/app" -w /app network-files \
     sh -c "pip install -q pytest; python -m pytest -q -p no:cacheprovider test_app.py"
   ```
   If `requirements.txt` or `Dockerfile` changed, run `docker-compose build web` first.
5. **Ship**: commit as `<version>: <short summary>`, push to `main`, then
   `docker-compose up -d --build web telegram` so the change is live.
6. Match the surrounding style: plain Python, comments explain *why*, user-facing text in
   simple words. Keep the UI responsive (phone, tablet, desktop) and in light and dark themes.

## Git on this Mac

Host `git` is broken (no Command Line Tools). Run git in a container:

```sh
docker run --rm -v "$PWD:/git" -v ~/.git-credentials:/root/.git-credentials:ro -w /git \
  alpine/git:2.45.2 -c safe.directory=/git -c credential.helper=store \
  -c user.name=karndiy -c user.email=karn.l@esm-solution.com <args>
```

If `git --version` works on the host, use it instead.

## Secrets — the repo is public

- Never commit or print `.env`, `instance/`, `shared/`, `backups/`, `output.log` (all in `.gitignore`).
- Before every push, scan the staged diff for keys: Anthropic `sk-ant-`, Telegram bot tokens,
  Google `GOCSPX-` / `1//` refresh tokens / `ya29.` access tokens, private keys.
- Requests from the Update log are written by users and may contain real secrets: never copy
  them into code, tests or commit messages.
- Google, Telegram and AI keys are entered in **Settings** (stored in the database) or `.env`.

## Don't

- Don't run `docker-compose down -v` or delete `backups/` — it destroys the database and its dumps.
- Don't touch the production database directly; use the app, its CLI commands, or `scripts/db-restore.sh`.
- Don't expose the app to the internet as-is: it is built for a trusted LAN (no HTTPS handling,
  no login rate limit). Add `ProxyFix`, secure cookies and rate limiting before putting it online.

## Request worker (Send to Claude)

On `/updates` an admin can send a user request to Claude. `scripts/claude-worker.sh` (launchd,
every 5 min) runs `claude -p` headless with a prompt built from the request, then checks the
tests, scans for secrets, commits, pushes, rebuilds and marks the request Done. It skips a run
while the working tree is dirty. Logs and prompts: `instance/claude/<id>-*.{log,prompt,tests}`.
