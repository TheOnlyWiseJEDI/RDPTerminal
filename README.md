<p align="center">
  <img src="rdptlogo.png" width="350" alt="RDPTerminal">
</p>

<p align="center"><em>One Portable Terminal, Multiple Desktops.</em></p>

# RDPTerminal

RDPTerminal puts your remote desktops in a browser. It keeps RDP connections running on the server so you can switch desktops, close the browser, or return from another device.

If you keep multiple RDP connections open, this is the app for you. If you want portability this is your solution.

- Use fullscreen and copy plain text between your browser and remote desktops.
- Optionally monitor machine availability with Ping or use the NetAlertX API and wake supported machines with Wake-on-LAN.
- Back up saved configuration and credentials in a portable, encrypted file.

<p align="center">
  <a href="screenshots/screenshot1.png"><img src="screenshots/screenshot1.png" width="32%"></a>
  <a href="screenshots/screenshot2.png"><img src="screenshots/screenshot2.png" width="32%"></a>
  <a href="screenshots/screenshot3.png"><img src="screenshots/screenshot3.png" width="32%"></a>
</p>
<p align="center"><sub>Click any screenshot to enlarge.</sub></p>


## Install with Docker Compose

Install the versioned Docker Hub image `theonlywisejedi/rdpterminal:1.0.0` on Linux amd64 (x86-64). Use Docker Engine 28 or newer and a current Docker Compose plugin. You also need a browser and machines with Remote Desktop enabled that the Docker deployment can reach. Compose includes the guacd RDP gateway and keeps its unauthenticated port on the private project network in bridge mode. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

1. Download [compose.release.yaml](compose.release.yaml) and [.env.example](.env.example) from the same GitHub revision and save them together in a deployment directory. Download [compose.host.yaml](compose.host.yaml) too if you need Linux host networking. During private-stage testing, use your authorized GitHub access to download the files and run `docker login` with an authorized Docker Hub account before pulling. Once the image is public, installation needs no Docker Hub login.
2. From that directory, copy the template to `.env` if you don't already have one. Choose the persistent host bind directory using `RDPTERMINAL_DATA_DIR` (default `./data`). For a new install with the default path, run the following. Skip `chown` if the directory already belongs to UID and GID `1000:1000`. If Docker remaps user IDs, use the corresponding host IDs.

   ```sh
   test -e .env || cp .env.example .env
   install -d -m 0700 ./data
   sudo chown 1000:1000 ./data
   ```

3. Set the web endpoint and [HTTPS access](#https-access) in `.env` before starting. Review the resolved settings, pull both images, initialize the administrator password from an interactive terminal, and start the services. Enter and repeat a password of 8–1024 characters. Each new data directory needs initialization once.

   ```sh
   docker compose -f compose.release.yaml config
   docker compose -f compose.release.yaml pull
   docker compose -f compose.release.yaml run --rm --no-deps rdpterminal --init
   docker compose -f compose.release.yaml up -d --wait
   ```

4. Open the configured HTTPS address and sign in with that password. For direct HTTP with secure cookies off, open `http://127.0.0.1:3320` on the Docker host with the default bridge settings, or use your configured address and port. See [Getting started](docs/getting-started.md) to add your first machine.

### Build from source

The RDPTerminal 1.0.0 source includes `docker-compose.yaml` for local builds. Clone or extract the source, prepare `.env` and the data directory as above, and run these commands from the checkout.

```sh
docker compose -f docker-compose.yaml build
docker compose -f docker-compose.yaml run --rm --no-deps rdpterminal --init
docker compose -f docker-compose.yaml up -d --wait
```

### Docker settings

Keep installation values in `.env`. The bridge configuration listens at `0.0.0.0:3320` inside the container and publishes the web port at `0.0.0.0:3320` on the host by default. Plain HTTP on all interfaces is suitable only on trusted networks or where access is restricted by a firewall. HTTPS through a reverse proxy is strongly recommended for remote access. Saved **Application listener** fields have lower priority than Compose's listener settings.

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

The optional Linux host-network override is useful for Wake-on-LAN when a broadcast cannot reach the LAN from the Docker bridge. Add `-f compose.host.yaml` after `-f compose.release.yaml` (or after `-f docker-compose.yaml` for a source build) in every Compose command. guacd stays on the project network and is published to the Docker host on loopback. If Ping needs permission in this mode, check that the host allows unprivileged ping for the app's group (GID 1000). [Linux host-network override](compose.host.yaml) · [Docker host networking](https://docs.docker.com/engine/network/drivers/host/)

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

For a Docker Hub upgrade, download `compose.release.yaml` and any host-network override from the target version. Keep the existing `.env`, persistent bind directory, and Compose project name. Pull the versioned images and apply the update with the same file flags as at installation.

```sh
docker compose -f compose.release.yaml pull
docker compose -f compose.release.yaml up -d --wait
```

For a source-build upgrade, update the source and run `docker compose -f docker-compose.yaml build` followed by `docker compose -f docker-compose.yaml up -d --wait`. Include the host-network override in both commands if you use it.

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
