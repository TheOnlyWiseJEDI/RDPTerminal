# RDPTerminal development

Work in an isolated Python 3.12 environment and follow [AGENTS.md](AGENTS.md). Use isolated data and test accounts. Coordinate any actual Docker or host service work first.

## Tests

Run `python -m unittest discover -v` with Python 3.12 and the runtime requirements installed. Install Playwright and set `RDPTERMINAL_TEST_CHROMIUM` to a Chromium executable to enable the browser tests. Set `RDPTERMINAL_TEST_SCREENSHOTS` to an existing directory to capture optional screenshots. The tests use temporary data and local protocol fixtures.

## Local Compose build

For a standard bridge-mode source build, clone or extract the source and work from the checkout containing `docker-compose.yaml`. Use a fresh development data directory and a free port, separate from any production installation. For example, create an optional `.env` with:

```dotenv
RDPTERMINAL_DATA_DIR=./dev-data
RDPTERMINAL_PUBLISH_ADDRESS=127.0.0.1
RDPTERMINAL_PUBLISH_PORT=13320
```

```sh
mkdir -p dev-data
sudo chown 1000:1000 dev-data
sudo chmod 700 dev-data
docker compose -p rdpterminal-dev -f docker-compose.yaml build
docker compose -p rdpterminal-dev -f docker-compose.yaml run --rm --no-deps rdpterminal --init
docker compose -p rdpterminal-dev -f docker-compose.yaml up -d --wait
```

Open `http://127.0.0.1:13320` on the Docker host. For source-build updates, keep the existing data and repeat the build and up commands; do not reinitialize an existing administrator password.

### Optional host-network development

The checkout builds a local image. Bridge mode publishes the web port on all IPv4 interfaces by default. Set `RDPTERMINAL_PUBLISH_ADDRESS=127.0.0.1` for an isolated local run. The example uses the optional Linux host-network override to exercise that mode. Use a unique Compose project name, a fresh bind directory writable by UID/GID 1000, and free app and guacd loopback ports. Create a separate `.env.dev` with these settings.

```dotenv
RDPTERMINAL_DATA_DIR=./dev-data
RDPTERMINAL_PUBLISH_ADDRESS=127.0.0.1
RDPTERMINAL_PUBLISH_PORT=13320
RDPTERMINAL_GUACD_LOOPBACK_PORT=14823
RDPTERMINAL_SECURE_COOKIE=0
RDPTERMINAL_ORIGINS=
```

```sh
install -d -m 0700 ./dev-data
docker compose --env-file .env.dev -p rdpterminal-dev -f docker-compose.yaml -f compose.host.yaml build
docker compose --env-file .env.dev -p rdpterminal-dev -f docker-compose.yaml -f compose.host.yaml run --rm --no-deps rdpterminal --init
docker compose --env-file .env.dev -p rdpterminal-dev -f docker-compose.yaml -f compose.host.yaml up -d --wait
```

Open the loopback URL for the selected app port on the Docker host. Use the same Compose flags for logs or shutdown. To update a local build, keep its data directory, rebuild, and run the same `up` command.

## Native development

Use Python 3.12, iputils `ping` on Linux, and an approved private guacd 1.6.0 endpoint. Install the requirements with `python -m pip install -r requirements.txt -c requirements.lock`. Use `./start --help` for options, including `--data-dir`, `--host`, `--port`, `--guacd-host`, and `--guacd-port`. Initialize a fresh data directory with `--init` before starting. For local testing, explicitly bind the app to loopback and choose an unused port. For HTTPS testing, use `--secure-cookie` and `--origin` with the browser's HTTPS origin.

## Live desktop smoke test

Use an approved Windows machine during a planned test window. Check that the machine is still running when you switch targets, close and reopen the browser, and return from a second browser. Verify that only the current viewer can control the desktop.

Resize the browser and navigator and enter and exit fullscreen. Compare the displayed desktop with the Windows display settings where dynamic size changes are supported. Check keyboard and pointer alignment near the edges. With HTTPS configured, copy multiline text including Unicode in both directions. Disconnect one target and confirm another stays connected.

Verify physical Wake-on-LAN delivery on the target subnet if needed. Local transport and networking fixtures cannot verify Windows session persistence or physical LAN delivery.
