<p align="center">
  <img src="rdptlogo.png" width="350" alt="RDPTerminal">
</p>

<p align="center"><em>One Portable Terminal, Multiple Desktops.</em></p>

# RDPTerminal

RDPTerminal centralizes your remote desktop connections in a browser-based WebUI making access portable. It maintains persistent RDP connections running on the server so you can close the browser, change seats and log in from another location to resume working.

RDPTerminal is especially ideal for IT professionals and administrators who keep multiple RDP connections open. If your work takes you from computer to computer you need portability, with RDPTerminal you can login from any browser and pick up where you left off. No need to reconnect/sign-in to every desktop that you need access to as they all remain connected and ready the way you left them.

- Use fullscreen
- Copy/paste between your browser and remote desktops.
- Optionally monitor machine availability with Ping or use the NetAlertX API
- Wake supported machines with Wake-on-LAN.
- Back up saved configuration and credentials in a portable, encrypted file.

<p align="center">
  <a href="screenshots/screenshot1.png"><img src="screenshots/screenshot1.png" width="32%"></a>
  <a href="screenshots/screenshot2.png"><img src="screenshots/screenshot2.png" width="32%"></a>
  <a href="screenshots/screenshot3.png"><img src="screenshots/screenshot3.png" width="32%"></a>
</p>
<p align="center"><sub>Click any screenshot to enlarge.</sub></p>


## Install with Docker Compose

**No source build, Git clone or Docker Hub login is required.** The public [RDPTerminal Docker Hub image](https://hub.docker.com/r/theonlywisejedi/rdpterminal) is available for Linux amd64 (x86-64). Use Docker Engine 28 or newer with a current Docker Compose plugin.

### 1. Create your Compose file

Create an empty installation directory and save the following as `docker-compose.yaml`. Alternatively, [download compose.release.yaml](https://raw.githubusercontent.com/TheOnlyWiseJEDI/RDPTerminal/1.0.0/compose.release.yaml) and save it with that filename. Only this file is required to get started; the optional `.env` file is for custom settings.

```yaml
name: rdpterminal
services:
  rdpterminal:
    image: theonlywisejedi/rdpterminal:1.0.0
    init: true
    restart: "on-failure:3"
    stop_grace_period: 30s
    read_only: true
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    sysctls:
      net.ipv4.ping_group_range: "1000 1000"
    environment:
      RDPTERMINAL_DATA_DIR: /data
      RDPTERMINAL_HOST: 0.0.0.0
      RDPTERMINAL_PORT: "3320"
      RDPTERMINAL_GUACD_HOST: guacd
      RDPTERMINAL_GUACD_PORT: "4822"
      RDPTERMINAL_SECURE_COOKIE: ${RDPTERMINAL_SECURE_COOKIE:-0}
      RDPTERMINAL_ORIGINS: ${RDPTERMINAL_ORIGINS:-}
      RDPTERMINAL_TRANSPORT_DEBUG: ${RDPTERMINAL_TRANSPORT_DEBUG:-0}
    ports:
      - target: 3320
        published: "${RDPTERMINAL_PUBLISH_PORT:-3320}"
        host_ip: ${RDPTERMINAL_PUBLISH_ADDRESS:-0.0.0.0}
    volumes:
      - type: bind
        source: ${RDPTERMINAL_DATA_DIR:-./data}
        target: /data
        bind:
          create_host_path: false
    depends_on:
      guacd:
        condition: service_healthy
    healthcheck:
      test:
        - CMD
        - python
        - -c
        - >
          import http.client, os, sys;
          host = os.environ["RDPTERMINAL_HOST"];
          port = int(os.environ["RDPTERMINAL_PORT"]);
          conn = http.client.HTTPConnection("127.0.0.1" if host == "0.0.0.0" else host, port, timeout=2);
          conn.request("GET", "/login");
          sys.exit(conn.getresponse().status != 200)
      interval: 10s
      timeout: 3s
      start_period: 5s
      retries: 3

  guacd:
    image: guacamole/guacd:1.6.0
    restart: unless-stopped
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    environment:
      LOG_LEVEL: warning
    healthcheck:
      test: ["CMD", "nc", "-z", "127.0.0.1", "4822"]
      interval: 5s
      timeout: 2s
      start_period: 5s
      retries: 6
```

### 2. Initialize and start

From the directory containing your new `docker-compose.yaml`, run these commands in order:

```sh
mkdir -p data
sudo chown 1000:1000 data
sudo chmod 700 data
docker compose pull
docker compose run --rm --no-deps rdpterminal --init
docker compose up -d --wait
```

Enter and confirm your administrator password (8–1024 characters) when prompted by `--init`. Initialization is required only once per new data directory, before starting the application. The data directory stores your settings, credentials and encryption key; keep it private and persistent. If Docker remaps user IDs, use the corresponding host IDs for ownership.

Open `http://<docker-host-ip>:3320` in your browser and sign in with your password. See [Getting started](docs/getting-started.md) to add your first machine.

The default configuration publishes HTTP on all IPv4 interfaces. Use direct HTTP only on a trusted or firewall-restricted network. For remote access, configure [HTTPS](#https-access). The guacd gateway stays on the private Compose network; connect only to trusted RDP servers. See the [deployment and security guide](docs/deployment.md#upstream-guacd-security) for upstream dependency limitations.

For developers who want to build from source, see [DEVELOPMENT.md](DEVELOPMENT.md). The repository's source-build Compose file is not required for normal installation.

### Docker settings

For the default installation, no `.env` file is needed. To customize the configuration, create `.env` beside your Compose file or use the provided [.env.example](.env.example) as a template. The bridge configuration listens at `0.0.0.0:3320` inside the container and publishes the web port at `0.0.0.0:3320` on the host by default. Plain HTTP on all interfaces is suitable only on trusted networks or where access is restricted by a firewall. HTTPS through a reverse proxy is strongly recommended for remote access. Saved **Application listener** fields have lower priority than Compose's listener settings.

| Variable | Purpose |
| --- | --- |
| `RDPTERMINAL_DATA_DIR` | Host directory mounted at `/data` in the app container. |
| `RDPTERMINAL_SECURE_COOKIE` | Set to `1` to restrict browser session cookies to HTTPS. The default is `0` for direct HTTP. |
| `RDPTERMINAL_ORIGINS` | Space-separated browser origins, including the scheme and a port if needed. Use the exact address users open, without a path. |
| `RDPTERMINAL_PUBLISH_ADDRESS`, `RDPTERMINAL_PUBLISH_PORT` | Set the host publication in bridge mode (defaults `0.0.0.0` and `3320`) or the direct application listener in Linux host-network mode (defaults `127.0.0.1` and `3320`). |
| `RDPTERMINAL_GUACD_LOOPBACK_PORT` | In Linux host-network mode, choose the host-only guacd port if the default `4823` is busy. Keep it on loopback. |

To restrict access to a same-host proxy in either mode or change the web port, set the address and port in `.env`. An existing `.env` with `RDPTERMINAL_PUBLISH_ADDRESS=127.0.0.1` restricts bridge publication to loopback when you apply the configuration. Here is a loopback example using port 3330.

```dotenv
RDPTERMINAL_PUBLISH_ADDRESS=127.0.0.1
RDPTERMINAL_PUBLISH_PORT=3330
```

The optional Linux host-network override is useful for Wake-on-LAN when a broadcast cannot reach the LAN from the Docker bridge. Download [compose.host.yaml](compose.host.yaml) from the same release and use `docker compose -f docker-compose.yaml -f compose.host.yaml` instead of `docker compose` in every command. If you kept the original `compose.release.yaml` filename, use that filename for the first `-f` option. guacd stays on the project network and is published to the Docker host on loopback. If Ping needs permission in this mode, check that the host allows unprivileged ping for the app's group (GID 1000). [Linux host-network override](compose.host.yaml) · [Docker host networking](https://docs.docker.com/engine/network/drivers/host/)

### HTTPS access

For remote access, put an HTTPS reverse proxy in front of RDPTerminal. Bind the upstream HTTP endpoint to loopback for a proxy on the same host, or restrict the endpoint to the proxy on a private network. Expose only HTTPS to users. Set these values in `.env`, using your own HTTPS origin:

```dotenv
RDPTERMINAL_SECURE_COOKIE=1
RDPTERMINAL_ORIGINS=https://rdp.example.net
```

Point the proxy at the Docker host's web endpoint. Preserve the browser's Host and Origin headers and allow long-lived WebSocket connections. Apply Compose settings by repeating the `up -d --wait` command from your installation. With secure cookies enabled, sign in through the HTTPS proxy.

For Nginx, put both `map` blocks and `limit_req_zone` in the `http` context. Add the remaining directives to the `server` block that serves your TLS certificate. Match both `proxy_pass` directives to your upstream port. The body limit allows large backup uploads. The example limits sign-in submissions per client IP to six per minute, with room for three immediate extra attempts. Rejected submissions receive HTTP 429. [Nginx WebSocket proxying](https://nginx.org/en/docs/http/websocket.html) · [Nginx rate limiting](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html)

```nginx
map $http_upgrade $rdp_connection {
    default upgrade;
    '' close;
}

map $request_method $rdp_login_client {
    default "";
    POST $binary_remote_addr;
}

limit_req_zone $rdp_login_client zone=rdp_login:1m rate=6r/m;
```

```nginx
proxy_http_version 1.1;
proxy_set_header Host $http_host;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection $rdp_connection;
proxy_cache off;

location = /api/login {
    limit_req zone=rdp_login burst=3 nodelay;
    limit_req_status 429;
    proxy_pass http://127.0.0.1:3320;
}

location / {
    proxy_pass http://127.0.0.1:3320;
    proxy_read_timeout 1h;
    proxy_send_timeout 1h;
    client_max_body_size 6m;
}
```

The rate limit uses the address of the direct peer. If a load balancer or CDN sits in front of Nginx, configure the Nginx real IP module for that proxy's client-address header and restrict `set_real_ip_from` to the proxy's trusted addresses. [Nginx real IP module](https://nginx.org/en/docs/http/ngx_http_realip_module.html)

## Back up and update

Keep the persistent data directory and its contents together. It holds saved configuration, activity history, and the key that protects stored credentials. Restrict access to it. For a whole-installation copy, stop the deployment before copying the entire directory and preserve its permissions and ownership.

Before updating, use **Settings → Backup and restore → Download backup**. Keep its passphrase separately. Plan for active RDP connections to end when the service restarts. See [Backup and restore](docs/backup-restore.md) for portable recovery.

For a Docker Hub upgrade, replace your `docker-compose.yaml` with the release Compose file for the desired version (and the matching host-network override, if used). Keep your existing data directory, optional `.env` file and Compose project name. Run:

```sh
docker compose pull
docker compose up -d --wait
```

Use the same Compose file flags as at installation if you kept the original filename or use host networking. Do not initialize the password again when reusing existing data.

Source-build updates are documented in [DEVELOPMENT.md](DEVELOPMENT.md).

## User guide

In the app, open **Documentation** from the information icon or the configuration drawer.

- [Getting started](docs/getting-started.md)
- [Using RDPTerminal](docs/workspace.md)
- [Machine configuration and Wake-on-LAN](docs/machines.md)
- [Controls](docs/settings.md)
- [Backup and restore](docs/backup-restore.md)
- [HTTPS, security and troubleshooting](docs/deployment.md)

## License

RDPTerminal is source-available under the PolyForm Strict License 1.0.0. See the [project license](LICENSE), [copyright notice](COPYRIGHT), and [official license text](https://polyformproject.org/licenses/strict/1.0.0).

The license permits installation, configuration, and use free of charge for personal and other noncommercial purposes covered by its terms. It also permits use by charitable organizations, educational institutions, public research organizations, public safety or health organizations, environmental protection organizations, and government institutions regardless of their funding or obligations arising from that funding.

The project license grants no general permission to modify or redistribute RDPTerminal. Commercial use outside the license's permitted purposes requires separate authorization. Fair use and other applicable statutory rights still apply. GitHub's terms govern viewing and forking public repositories through GitHub. [GitHub Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#5-license-grant-to-other-users)

## Third-party notices

The bundled Apache Guacamole 1.6.0 browser library retains its [license](rdpterminal/static/vendor/LICENSE), [notice](rdpterminal/static/vendor/NOTICE), and [source information](rdpterminal/static/vendor/SOURCE.md).

Third-party components retain their own licenses and notices. In the RDPTerminal image, the project license and copyright notice are in `/app`. Python package notices are in their distribution metadata, and Debian package copyright files are under `/usr/share/doc`. The [native library notices](licenses/README.md) are in `/app/licenses`.
