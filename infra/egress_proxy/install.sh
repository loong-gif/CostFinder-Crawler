#!/bin/sh
# 在监控主机的 WSL 中安装固定版本的 mihomo（utils/egress_proxy.py 的出网分流）；已是该版本时不做任何事。
# 由服务启动脚本（utils/monitor_launchers.services_launcher）在启动 mihomo 前运行。
set -eu
VERSION=v1.19.27
SHA256=36850c946615f5c712946b62dbbbd06f6941d6d8a7543b315198bcb24ada3ea9
DIR=/home/loong/egress_proxy
BINARY="$DIR/mihomo"
if [ -x "$BINARY" ] && "$BINARY" -v | grep -q "Mihomo Meta $VERSION "; then
  exit 0
fi
mkdir -p "$DIR"
ARCHIVE="$DIR/mihomo-$VERSION.gz"
curl -fsSL -m 300 -o "$ARCHIVE" "https://github.com/MetaCubeX/mihomo/releases/download/$VERSION/mihomo-linux-amd64-compatible-$VERSION.gz"
echo "$SHA256  $ARCHIVE" | sha256sum -c -
gunzip -c "$ARCHIVE" > "$BINARY.new"
chmod 755 "$BINARY.new"
mv "$BINARY.new" "$BINARY"
rm "$ARCHIVE"
"$BINARY" -v
