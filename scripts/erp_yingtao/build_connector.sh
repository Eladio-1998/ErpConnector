#!/bin/bash
# 打包樱桃云外部 ERP 连接器（macOS，universal2：Intel + Apple 芯片）
# 产物：tools/erp-connectors/yingtao/macos/yingtao-connector/（目录形式，主程序里选其中的 yingtao-connector 可执行文件）
# 用法：scripts/erp_yingtao/build_connector.sh [pyinstaller 路径]
# 要求：python.org 的 universal2 Python（最低 macOS 10.15），已安装 PyInstaller
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PYINSTALLER="${1:-pyinstaller}"
OUT="$ROOT/tools/erp-connectors/yingtao/macos"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

python3 -m unittest discover -s "$HERE" -p "test_yingtao_connector.py"

"$PYINSTALLER" --noconfirm --clean --onedir --console \
    --name yingtao-connector \
    --target-arch universal2 \
    --paths "$HERE" \
    --add-data "$HERE/yingtao_icon.png:." \
    --distpath "$WORK/dist" --workpath "$WORK/build" --specpath "$WORK" \
    "$HERE/yingtao_connector.py"

rm -rf "$OUT/yingtao-connector"
mkdir -p "$OUT"
cp -R "$WORK/dist/yingtao-connector" "$OUT/"
rm -rf "$HERE/__pycache__"

# 冒烟：握手必须返回协议版本 1（输出里的 icon 是 base64，较长）
printf '{"id":1,"method":"hello"}\n{"id":2,"method":"shutdown"}\n' \
    | "$OUT/yingtao-connector/yingtao-connector" --data-dir "$WORK/data" | head -1
echo "done: $OUT/yingtao-connector"
