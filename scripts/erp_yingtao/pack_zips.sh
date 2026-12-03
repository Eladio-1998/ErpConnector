#!/bin/bash
# 把 macOS、Windows 两个打包目录各压成一个 zip，下载时一个平台只下一个文件
# 产物：tools/erp-connectors/yingtao/yingtao-connector-{macos,windows}-<版本>.zip，解压后是 yingtao-connector/ 目录；旧版本的 zip 一并删掉
# 用法：两个平台都重新打包、产物放回仓库后，在 macOS 上运行 scripts/erp_yingtao/pack_zips.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DIST="$(cd "$HERE/../../tools/erp-connectors/yingtao" && pwd)"
VERSION="$(sed -n 's/^CONNECTOR_VERSION = "\(.*\)"$/\1/p' "$HERE/yingtao_connector.py")"
if [ -z "$VERSION" ]; then
    echo "CONNECTOR_VERSION not found" >&2
    exit 1
fi

rm -f "$DIST"/yingtao-connector-*.zip
for PLATFORM in macos windows; do
    ZIP="$DIST/yingtao-connector-$PLATFORM-$VERSION.zip"
    # -y 保留 macOS 包里 Python.framework 的软链接，-X 不带属主和扩展属性
    (cd "$DIST/$PLATFORM" && zip -qry -X "$ZIP" yingtao-connector -x '*.DS_Store')
    echo "done: $ZIP"
done
