# Docker recipes

Each recipe: **Task → Command → Example → Notes**. Docker Desktop on macOS. Read commands auto-run; run/rm/prune ask first.

## List running / all containers
Command: `docker ps` (running) · `docker ps -a` (all)
Example: `docker ps`
Notes: add `--format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'` for a tidy view.

## Disk used by Docker
Command: `docker system df`
Example: `docker system df`
Notes: shows images, containers, volumes, and reclaimable space. `docker system prune` frees space but is destructive (asks first).

## View / follow a container's logs
Command: `docker logs <name>` · follow: `docker logs -f --tail 100 <name>`
Example: `docker logs -f --tail 50 mongodb`
Notes: `-f` follows (Ctrl-C to stop), `--tail N` limits history. Read-only.

## List images
Command: `docker images`
Example: `docker images`
Notes: `docker image inspect <img>` for details. Remove with `docker rmi <img>` (asks first).

## Inspect / stats
Command: `docker inspect <name>` · live resource use: `docker stats --no-stream`
Example: `docker stats --no-stream`
Notes: `--no-stream` prints one snapshot instead of a live view (better for the agent).

## Start / stop a container (mutating — asks first)
Command: `docker start <name>` · `docker stop <name>`
Example: `docker stop n8n`
Notes: `docker restart <name>` too. The user runs MongoDB and n8n in Docker; check `dev status` first.

## Exec a command inside a container
Command: `docker exec <name> <cmd>`
Example: `docker exec mongodb mongosh --eval "db.stats()"`
Notes: avoid `-it` (interactive) for the agent; run a single non-interactive command instead.
