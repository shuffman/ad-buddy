#!/bin/sh
# Build the image and deploy the Worker + container. Needs Docker (colima start).
# Deploying replaces the running container, so any unsaved ad is lost.
# The secrets live on the Worker; set one with:
#   cd worker && npx wrangler@4.176.2 secret put NAME
set -eu
cd "$(dirname "$0")"
[ -z "$(git status --porcelain)" ] || { echo "Commit first: the live site reports the commit it runs." >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running: colima start" >&2; exit 1; }
cd worker
exec npx --yes wrangler@4.176.2 deploy --var "COMMIT:$(git rev-parse --short HEAD)" "$@"
