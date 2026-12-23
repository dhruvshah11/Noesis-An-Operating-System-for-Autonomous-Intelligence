# Noesis on NVIDIA Jetson Orin

Noesis runs entirely on the device: the dashboard and API in two containers, the model in Ollama on the Jetson GPU. Nothing leaves the board unless you configure a hosted provider.

## Requirements

- Jetson Orin Nano, Orin NX or AGX Orin with JetPack 6 (Jetson Linux R36) or JetPack 5 (R35)
- Docker and the Docker Compose plugin (`sudo apt install docker-compose-plugin` if `docker compose version` fails); your user in the `docker` group
- About 15 GB free disk for images and models; NVMe storage strongly recommended over SD card
- For the Orin Nano 8 GB: 8 GB of swap while building the images (the script prints the commands)

## Install

```bash
git clone https://github.com/dhruvshah11/Noesis-An-Operating-System-for-Autonomous-Intelligence.git noesis
cd noesis/deploy/jetson
./setup.sh
```

The script:

1. Checks it is on aarch64 and reads the Jetson Linux release.
2. Picks a chat model from total memory — override with `CHAT_MODEL=... ./setup.sh`:

   | Board | Memory | Default model |
   |---|---|---|
   | Orin Nano | 8 GB | `qwen2.5-coder:3b` |
   | Orin NX | 16 GB | `qwen2.5-coder:7b` |
   | AGX Orin | 32/64 GB | `qwen2.5-coder:14b` |

3. Writes `.env` with a random `SECRET_KEY` (mode 600). Edit it to set `ADMIN_EMAIL` / `ADMIN_PASSWORD` for an unattended first account, otherwise the first browser visit creates the account.
4. Installs Ollama with the official installer (it supports JetPack 5 and 6), starts it, and pulls the chat model and `nomic-embed-text`.
5. Builds and starts the API (port 8000) and dashboard (port 3000), then prints the URL.

Before downloading anything it checks that your user can run Docker and that ports 8000 and 3000 are free. If your user is not in the `docker` group yet, it tells you to run `sudo usermod -aG docker $USER && newgrp docker`. If another service on the board already uses one of the ports, set `API_PORT` / `WEB_PORT` in `.env` to free ports and run `./setup.sh` again.

Options:

- `--container-ollama`: run Ollama from a [jetson-containers](https://github.com/dusty-nv/jetson-containers) image (`dustynv/ollama:r36.4.0` on R36, `r35.4.1` on R35; set `OLLAMA_IMAGE` to choose another tag) instead of a native install.
- `--max-performance`: switch to MAXN (`nvpmodel -m 0`) and run `jetson_clocks` for the fastest generation, at higher power draw.

## Networking

All services use host networking. Ollama stays on `127.0.0.1:11434`; only the dashboard (`WEB_PORT`, default 3000) and API (`API_PORT`, default 8000) are reachable from the LAN. If the board is on an untrusted network, put it behind a firewall or a reverse proxy with TLS. The dashboard proxies API calls itself, so exposing only the dashboard port is enough.

## Operating it

```bash
docker compose --env-file .env logs -f backend    # follow the API
docker compose --env-file .env restart backend
docker compose --env-file .env down               # stop (data is kept in Docker volumes)
ollama ps                                         # what the GPU has loaded
tegrastats                                        # GPU/CPU/memory load
```

The API re-checks the model every 30 seconds in `LLM_MODE=auto`, so pulling another model and pressing **Settings → Re-check model** (or simply waiting) is enough after changing `CHAT_MODEL` in `.env` and restarting the backend.

Containers restart automatically after a reboot (`restart: unless-stopped`); the native Ollama service is enabled with systemd.

## Building images on a faster machine

Building on an 8 GB board is slow. On an x86 machine with Docker Buildx and QEMU:

```bash
docker buildx build --platform linux/arm64 -t noesis-backend:local --load ../../backend
docker buildx build --platform linux/arm64 -t noesis-frontend:local --load ../../frontend
docker save noesis-backend:local noesis-frontend:local | ssh jetson 'docker load'
```

Then on the Jetson run `NOESIS_SKIP_BUILD=1 ./setup.sh` so Compose starts the loaded images instead of rebuilding.

## Performance expectations

Generation speed depends on the board, power mode and model size; measure your setup from the **Benchmarks → Runner** page or `GET /llm/benchmark`. Practical guidance:

- One run at a time (`MAX_CONCURRENT_RUNS=1`): a second concurrent generation only slows both down.
- Models stay loaded for 24 h (`OLLAMA_KEEP_ALIVE`; set by the compose file for containerised Ollama and by a systemd override that `setup.sh` writes for native Ollama), so they are not reloaded for every request.
- If runs time out on the Orin Nano, use a smaller model (`qwen2.5-coder:1.5b`) or raise `LLM_TIMEOUT` in `.env`.

## Troubleshooting

Problems seen on a real Orin (JetPack 6, L4T R36.4.7) and their fixes:

| Symptom | Cause | Fix |
|---|---|---|
| `permission denied while trying to connect to the docker API` | Your user is not in the `docker` group yet. | `sudo usermod -aG docker $USER`, then log out and back in (or run `newgrp docker` in each open terminal). Until then, `sudo docker compose ...` works. |
| `setup.sh` says a port is already in use | Another service on the board listens on 8000 or 3000 (host networking shares the board's ports). | Set `API_PORT` / `WEB_PORT` in `.env` to free ports and run `./setup.sh` again. `sudo ss -ltnp 'sport = :8000'` shows what holds a port. |
| Building the images runs out of memory | 8 GB boards have little swap by default. | `sudo fallocate -l 8G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile` |
| Chromium or Firefox does not open on the board | The snap packages of both browsers fail on JetPack 6 with recent `snapd` versions. | Open the dashboard from a phone or laptop on the same network (`http://<board-ip>:3000`), or install a browser that is not a snap: `sudo apt install -y epiphany-browser`. |
| Clicking the URL in the terminal opens the page source in a text editor | No default web browser is set. | Open the URL in a browser instead. |
| The dashboard address stops working after a reboot | The board got a new IP address from the router. | `hostname -I` shows the current one. |

To restart the stack later (data, accounts and documents are kept in Docker volumes):

```bash
cd ~/noesis/deploy/jetson && docker compose --env-file .env up -d
```

## Checking the install and running the evaluation

`test.sh` does both with one command each (it uses `sudo docker` by itself if your user cannot use Docker yet):

```bash
./test.sh check        # containers, database, model, dashboard, and the model's speed in tokens/s
./test.sh quick-eval   # 5 HumanEval tasks through Noesis (~5-10 min): a smoke test
./test.sh eval         # full HumanEval: baseline, then Noesis, then the statistical comparison
./test.sh eval mbpp    # the same for MBPP
```

`eval` takes hours on an Orin Nano. To keep it running after the terminal closes, start it as `nohup ./test.sh eval > eval.log 2>&1 &` and follow it with `tail -f eval.log`. Results are copied to `deploy/jetson/eval-results/` (ignored by git) and the end of the run prints pass@1 for both systems. See [`docs/eval/README.md`](../../docs/eval/README.md) for what the numbers mean.
