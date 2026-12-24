#!/bin/sh
set -eu
mkdir -p /opt/harbor/lists /opt/harbor/feed /opt/harbor/edge-data /opt/harbor/edge-config
for f in /opt/harbor/seeds/*.yaml; do
  [ -e "$f" ] || continue
  b=$(basename "$f")
  [ -f "/opt/harbor/lists/$b" ] || cp "$f" "/opt/harbor/lists/$b"
done
