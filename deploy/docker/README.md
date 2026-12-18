# Docker deployment (public demo instance)

Runs mcprack from the same `.deb` package published on `repo.vitexsoftware.com`,
inside a container instead of a host-level systemd service. Intended for a
public-facing **demo** instance (`DEMO_MODE=true`) that sits behind an existing
reverse proxy on the same host, so a native `mcprack.service` install on that
host can be dedicated to a real, credentialed instance instead.

`network_mode: host` is deliberate: it lets the container reach a database
already listening on `localhost` (e.g. an existing MySQL demo DB) without any
port mapping or data migration, and keeps `gunicorn`'s own `--bind
127.0.0.1:8913` from colliding with a native `mcprack.service` on 8912 on the
same host.

## Setup

1. Provide an `env` file here with mcprack's usual `/etc/mcprack/env`
   variables (see main `README.md` / `debian/README.Debian`, including
   optional `OAUTH_ENABLED` / `PUBLIC_BASE_URL`) — for a demo instance
   this normally means `DEMO_MODE=true` and no real Vaultwarden
   credentials.
2. `docker compose build && docker compose up -d`
   (`Dockerfile.full` needs the repository root as build context, see
   `Makefile`; `make full` also **pushes** the image to Docker Hub).
3. Point the host's existing reverse proxy (Apache/nginx) at
   `http://localhost:8913/` instead of the native `mcprack.service` port.

## Web chat

The chat appears when an LLM is configured. For a public instance use the
gateway, so users never see the upstream address:

```
PUBLIC_BASE_URL=https://mcprack.example.com
LLM_UPSTREAM_BASE_URL=http://llm.example.com:8080/v1
```

then add and enable a model (Admin → LLM models, or `mcprack llm model add`).
`PUBLIC_BASE_URL` must be reachable from the container itself. The images run
threaded gunicorn workers (`gthread`); keep it that way, `sync` workers starve
the aggregate proxy the chat depends on.

## Upgrading

A new image may bring database migrations. Back up the database, start the new
container and run:

```sh
docker exec -w /usr/lib/mcprack -e PYTHONPATH=/usr/lib/mcprack \
  -e FLASK_APP=mcprack.app:create_app mcprack-demo python3 -m flask db upgrade
```

`env` is intentionally not committed (host/secret specific) — see `.gitignore` in this directory.
