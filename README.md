# Kairo's computer ☁️

A self-hosted remote Linux worker that runs inside a **GitHub Codespace** and is
controlled from Kairo (the phone app).

It gives the phone a real Linux box on demand: 2 vCPU, 8 GB RAM, 32 GB disk, with
`git`, `python3`, `pip`, `node`, `npm`, `ffmpeg`, `ImageMagick`, `sox`, `gcc`, `java`,
`yt-dlp` and Docker available.

## How it works

```
  phone  ──HTTPS──▶  cloudflared quick tunnel  ──▶  python3 .kairo/server.py
                                                       (127.0.0.1:7860)
```

1. `.kairo/setup.sh` runs on every Codespace start (devcontainer `postStartCommand`).
2. It fetches the newest worker files from `origin/main` and launches `.kairo/start.sh`.
3. `start.sh` starts the API server and opens a **Cloudflare quick tunnel**.
4. The live URL and a status blob are published back to this repository:
   - `status.json` on `main` — the file the app polls
   - `url.json` + `status.json` on the `kairo-url` branch
5. The tunnel URL changes every time the Codespace restarts, so always read
   `status.json` instead of hardcoding a URL.

## API

Every `/api/*` call must send the header:

```
X-Kairo-Key: <your secret>
```

The secret itself is **never** stored in this repository — only its SHA-256 hash
(`.kairo/key.sha256`), which is enough to verify a key but not to recover it.

| Endpoint | Purpose |
|---|---|
| `GET /health` | liveness probe |
| `GET /status` | worker + tunnel status |
| `GET /view/<share>/<port>` | live preview of a port (cookie based) |

## Security notes

- `.kairo/key.sha256` is the **only** credential material in the repo, and it is a
  one-way hash.
- The tunnel is protected by a random Cloudflare URL **and** the API key.
- The Codespace's native `GITHUB_TOKEN` is used for publishing; no long-lived PAT
  needs to be stored in this repository.
- Keep the repository public but never commit the plaintext secret.

## Run it yourself

```bash
# in a Codespace (or any Linux box)
bash .kairo/setup.sh
```

Then read the live URL from `status.json`.

## License

MIT
