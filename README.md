# ddcs-scraper

External worker for [ddcs-app](https://github.com/Nico-AP/ddcs-app): claims TikTok
videos from the app's queues, scrapes them and posts the results back. Several
workers can run at once; the app never hands out a video twice.

## Quick start

1. **In the app's admin:** create a user with a token (Auth Token → Tokens) and
   the permission *Can claim scrape targets and submit scraped results*
   (metadata) and/or *Can claim media targets and submit media results* (media).
2. **Install** (Python 3.12+, [uv](https://docs.astral.sh/uv/)):
   `git clone https://github.com/Nico-AP/ddcs-scraper.git && cd ddcs-scraper && cp .env.example .env && uv sync --no-dev`
3. **Configure:** set `DDCS_API_URL` and `DDCS_API_TOKEN` in `.env`.
   For media also see [Media mode](#media-mode): ffmpeg, SSH key, `SFTP_HOST`,
   `SFTP_USER`, VPN.

| Command                                       | Does                                        |
|-----------------------------------------------|---------------------------------------------|
| `uv run ddcs-scraper --max-videos 10`         | Test: scrape metadata for 10 videos, exit   |
| `uv run ddcs-scraper`                         | Scrape metadata until stopped               |
| `uv run ddcs-scraper check-store`             | Check the connection to ddcs-store          |
| `uv run ddcs-scraper media --max-videos 10`   | Test: store media of 10 videos, exit        |
| `uv run ddcs-scraper media`                   | Store media until stopped                   |

`--once` does a single round and exits. **Ctrl+C** finishes the current video,
reports and gives the rest back; a second Ctrl+C quits at once.

## Configuration

Set in `.env` or the environment (which wins). All options, with comments, are in
`.env.example`.

| Variable                 | Default   | Effect                                                                   |
|--------------------------|-----------|--------------------------------------------------------------------------|
| `DDCS_API_URL`           | required  | Base URL of ddcs-app, e.g. `https://ddcs.example.org`                    |
| `DDCS_API_TOKEN`         | required  | Token of the worker's account                                            |
| `DDCS_SCRAPER_ID`        | host name | This worker's name; must differ between workers on one host              |
| `DDCS_CLAIM_LIMIT`       | `100`     | Videos claimed per metadata round (1–500)                                |
| `DDCS_SUBMIT_BATCH_SIZE` | `10`      | Results per request (1–50; media at most 10)                             |
| `DDCS_IDLE_SECONDS`      | `300`     | Pause when the queue is empty or a service is unreachable                |
| `TIKTOK_RATE_DELAY`      | `1.0`     | Minimum seconds between two page requests                                |
| `TIKTOK_RATE_JITTER`     | `0.3`     | Random variation of that delay (0.3 = ±30%)                              |
| `TIKTOK_FETCH_CAPTIONS`  | `True`    | Also fetch each video's original-language caption                        |
| `STATS_FILE`             | not set   | Append one JSON line of statistics per round, e.g. `logs/rounds.jsonl`   |

Claimed videos are reserved for 60 minutes; claim what this worker manages well
within that. The pace is per worker: workers behind one IP address add up for
TikTok.

The statistics file holds each round's counts, duration and seconds per stage
(page, caption; for media also download, compress, upload). Read it with
`pandas.read_json("logs/rounds.jsonl", lines=True)`.

## How it works

A round claims videos, loads each page with
[tiktok-metadata-kit](https://github.com/Nico-AP/tiktok-metadata-kit), sends the
results in batches and gives back what it didn't get to.

| What happened                                       | Reported as   | In the app                                  |
|-----------------------------------------------------|---------------|---------------------------------------------|
| Page loaded                                         | `success`     | Stored                                      |
| TikTok says the video is gone or private            | `unavailable` | Not retried (media: re-checked a few times) |
| No data, unexpected page, network error             | `failed`      | Retried, a limited number of times          |
| TikTok refused (403/429), or the round ended        | `released`    | Back in the queue, no attempt counted       |

**Blocks** follow the rules of ddcs-app's built-in scraper. A refused page is
tried once more in a new session. 3 refused or 5 failed videos in a row abort
the round; those videos are released, not counted as failed. After an abort the
worker pauses 1 hour, doubling with each further abort up to 24 hours. Rounds
that keep aborting with `consecutive_failures` usually mean TikTok changed its
page; the fix then goes into tiktok-metadata-kit and ddcs-app.

**If the app is unreachable,** requests are retried for about two minutes, then
the worker waits `DDCS_IDLE_SECONDS`. Unsent results are lost; their videos
return to the queue when the reservation runs out. A rejected token or request
stops the worker (exit code 2).

## Media mode

`ddcs-scraper media` downloads each video (or a slideshow's images and music),
compresses videos to 360p at 1 fps, uploads the files to ddcs-store over SFTP
and reports back.

**Setup**, on top of the quick start:

1. Install ffmpeg 4.4+ with libx264 (`brew install ffmpeg`, `sudo apt install ffmpeg`).
2. Send your public key (`~/.ssh/id_ed25519.pub`; create one with
   `ssh-keygen -t ed25519 -N ""`) to the ddcs-store admin.
   A key with a passphrase works only via the SSH agent: unlock it with
   `ssh-add` and set `SFTP_USE_AGENT=true` (not for unattended servers).
3. Set `SFTP_HOST` and `SFTP_USER` in `.env`.
4. Connect to the VPN and run `uv run ddcs-scraper check-store`. The first
   connection saves the store's host key; a changed key is refused later.

| Variable                 | Default     | Effect                                               |
|--------------------------|-------------|------------------------------------------------------|
| `DDCS_MEDIA_CLAIM_LIMIT` | `50`        | Videos claimed per round (1–100)                     |
| `MEDIA_COMPRESS_WORKERS` | `2`         | ffmpeg processes at once                             |
| `FFMPEG_THREADS`         | `1`         | Threads per ffmpeg process; `0` lets ffmpeg decide   |
| `MEDIA_TMP_DIR`          | system temp | Where files wait for upload; needs 2 GB free         |
| `MEDIA_MAX_DOWNLOAD_MB`  | `500`       | Larger files count as a failed download              |
| `MEDIA_SOURCE`           | `clean`     | `watermarked`: TikTok's download file instead        |

Failures are reported with their stage (`page`, `download`, `compress`), which
the app counts separately. A refused download counts as a block. Videos over the
app's length limit are reported as `too_long`. If ddcs-store fails, unstored
videos are released and the worker waits `DDCS_IDLE_SECONDS`.

## Running on a server

Use systemd, `tmux` or a container. A minimal systemd unit (add `media` to
`ExecStart` for media mode):

```ini
[Unit]
Description=ddcs-scraper
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/ddcs-scraper
ExecStart=/opt/ddcs-scraper/.venv/bin/ddcs-scraper
Restart=on-failure
RestartSec=300

[Install]
WantedBy=multi-user.target
```

Exit codes: `0` stopped, `1` round aborted (with `--once` or `--max-videos`),
`2` configuration error or request rejected.

## Development

```bash
uv sync && uv run pytest && uv run ruff check . && uv run ruff format --check .
```

The tests run offline; those that need ffmpeg are skipped without it.
