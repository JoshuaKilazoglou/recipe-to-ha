#!/bin/sh
# Pull the latest version and restart. Run inside the container: /opt/recipe-to-ha/update.sh
set -e
cd "$(dirname "$0")"
git pull --ff-only
systemctl restart recipe-to-ha
systemctl --no-pager --lines=5 status recipe-to-ha
