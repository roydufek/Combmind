# Restoring Combmind

Everything Combmind knows lives in one folder — the one you mount as `/data` (`./data` next to your `compose.yaml`) — plus
one secret outside it, `BRAIN_SECRET_KEY` in your `.env`. Back up both. This page is how to get them back.

## What gets backed up by itself

| Where (inside `data/`) | What | Kept |
|---|---|---|
| `backups/<date>/records.db`, `console.db` | every record with its full history; accounts, connections, settings — copied every night (03:30) | 14 nights |
| `backups/<date>/archive.db` | the conversation archive and its search vectors — copied on Sundays | the last 2 |
| `backups/before-<version>-<time>/` | records, console and archive, copied the first time a new version starts | the last 3 |
| `dump/` | one readable JSON file per record (current version + history), rewritten on every change | always current |

These copies sit on the same disk as the brain. **Also back up the whole `data/` folder your usual way** (a NAS, a backup
tool, your VM's snapshots) — that is what saves you when the disk or the machine is gone.

**The secret key.** `BRAIN_SECRET_KEY` encrypts what Combmind stores for you: the single-sign-on client secret and the
ChatGPT connection. It lives only in `.env`, on purpose, so a copy of `data/` alone can't decrypt them. Keep a copy of it
in your password manager. Lost it? Everything else still restores; you re-enter the sign-on secret (Settings) and reconnect
ChatGPT (Settings → AI model) — and set a new key first.

## Roll back an upgrade

A new version misbehaves and you want the previous one back:

1. `docker compose down`
2. Copy the files from `data/backups/before-<version>-<time>/` back: `records.db` and `console.db` to `data/`,
   `archive.db` to `data/archive/`. Delete the `-wal` and `-shm` files next to each file you replaced.
3. In `compose.yaml`, pin the previous image: `image: ghcr.io/roydufek/combmind:<previous version>`.
4. `docker compose up -d`, then check the console's Health page.

## Restore from a nightly backup

Something went wrong with the records (a bad bulk change, a damaged file):

1. `docker compose down`
2. Copy `data/backups/<date>/records.db` (and `console.db` if accounts or connections are affected) over the ones in `data/`.
   Delete their `-wal` / `-shm` files.
3. Only if the archive is damaged too: copy the newest Sunday's `archive.db` to `data/archive/`. Conversations after that
   Sunday come back by themselves on this machine (the collector re-reads every session file still on disk) and from
   your other machines' collectors.
4. `docker compose up -d`.

Records written after that night are gone. The curator does not re-read conversations it already read, so ask an agent to
go through those days' conversations (the chat viewer, or `search` with `archive="only"`) and record what matters.

## Rebuild a lost machine

1. Install Docker on the new machine and make the same folder with your `compose.yaml` and `.env` (from your backup).
2. Put your backed-up `data/` folder back next to them. Make it owned by the user the container runs as (`user:` in the
   compose file — the same uid as before).
3. `docker compose up -d`. The meaning-search model downloads again on the first start (~640 MB); the search index of your
   projects (`brain.db`) and the duplicate-check cache (`dupes.db`) rebuild themselves.
4. Your agents and collectors keep their keys — if the address changed, update `BRAIN_VIEWER_URL` and each harness's MCP URL.

## Test a restore without touching the live one

Run a second, throwaway Combmind on a **copy** of the data, with no network (so no jobs reach out and nothing else connects):

```sh
mkdir -p /tmp/combmind-drill && cp -a data/. /tmp/combmind-drill/
docker run -d --name combmind-drill --network none --user "$(id -u):$(id -g)" --init \
  -v /tmp/combmind-drill:/data --env-file .env -e BRAIN_HOST=drill \
  -e BRAIN_TOKEN="$(openssl rand -hex 24)" ghcr.io/roydufek/combmind:latest
docker exec combmind-drill python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8790/healthz').read())"
```

Ask an agent to call its MCP endpoint from inside the container (`http://127.0.0.1:8790/mcp` with that `BRAIN_TOKEN` as
the bearer key) — a `brief` for one of your projects proves records, settings and the key all came back. Then
`docker rm -f combmind-drill && rm -rf /tmp/combmind-drill`.
