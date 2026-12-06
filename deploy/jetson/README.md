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

3. Writes `.env` with a random `SECRET_KEY` (mode 600). Edit it to set `ADMIN_EMAIL` / `ADMIN_PASSWORD` for an unattended admin, otherwise the first browser visit creates the admin account.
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
