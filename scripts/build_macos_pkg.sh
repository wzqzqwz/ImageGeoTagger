#!/bin/bash
# 把已构建并签名的 dist/ImageGeoTagger.app 打包成 macOS 安装包（.pkg）。
#
# 安装包内置完整的 ImageGeoTagger.app（已含 Python 运行时、Tcl/Tk、Pillow、
# tkinterdnd2、ExifTool 13.33 与内置 Perl 5.44.0 运行时），安装到
# /Applications/ImageGeoTagger.app，目标电脑无需另外安装任何程序/插件。
#
# 用法：bash scripts/build_macos_pkg.sh
# 前置：已执行 PyInstaller 构建并完成 dist/ImageGeoTagger.app 的 codesign。
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$PROJECT_ROOT/dist/ImageGeoTagger.app"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$PROJECT_ROOT/__init__.py" | head -1)"
OUT="$PROJECT_ROOT/dist/ImageGeoTagger_v${VERSION}_macOS.pkg"

if [ -z "$VERSION" ]; then
    echo "无法从 __init__.py 读取版本号" >&2
    exit 1
fi
if [ ! -d "$APP" ]; then
    echo "未找到 $APP，请先运行 PyInstaller 构建并签名" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d /tmp/igt-pkg-build.XXXXXX)"
cleanup() { rm -rf "$WORK_DIR"; }
trap cleanup EXIT

echo "[1/3] 准备载荷目录..."
mkdir -p "$WORK_DIR/root"
# ditto 保留符号链接/权限/xattr 与既有签名
ditto "$APP" "$WORK_DIR/root/ImageGeoTagger.app"
find "$WORK_DIR/root" -name '.DS_Store' -delete

echo "[2/3] 生成组件包（安装到 /Applications）..."
pkgbuild --root "$WORK_DIR/root" \
    --identifier com.imagegeotagger.app \
    --version "$VERSION" \
    --install-location /Applications \
    --ownership recommended \
    "$WORK_DIR/ImageGeoTagger_component.pkg"

echo "[3/3] 生成带中文欢迎页/完成页的安装包..."
mkdir -p "$WORK_DIR/resources"
cat > "$WORK_DIR/resources/welcome.html" <<EOF
<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, 'PingFang SC', sans-serif; font-size: 13px;">
<h3>安装 ImageGeoTagger ${VERSION}</h3>
<p>本安装包会把 <b>ImageGeoTagger.app</b> 安装到「应用程序（/Applications）」文件夹。</p>
<p>应用已内置 Python 运行时、Tcl/Tk、Pillow、tkinterdnd2、ExifTool 13.33 与
内置 Perl 5.44.0 运行时，<b>无需另外安装 Python、ExifTool 或 Perl</b>。</p>
<p>要求：Apple 芯片（arm64）Mac，macOS 11 及以上。</p>
<p>说明：本安装包未做 Apple 公证。若首次打开被系统拦截，请右键应用图标选择
「打开」→「打开」，或到「系统设置 → 隐私与安全性」中点击「仍要打开」。</p>
</body></html>
EOF
cat > "$WORK_DIR/resources/conclusion.html" <<EOF
<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, 'PingFang SC', sans-serif; font-size: 13px;">
<h3>安装完成</h3>
<p>可在「启动台」或「应用程序」中打开 <b>ImageGeoTagger</b>。</p>
<p>若首次启动提示无法验证开发者，请右键应用选择「打开」，或前往
「系统设置 → 隐私与安全性」点击「仍要打开」。</p>
</body></html>
EOF
cat > "$WORK_DIR/distribution.xml" <<EOF
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="2">
    <title>ImageGeoTagger ${VERSION}</title>
    <options customize="never" require-scripts="false" hostArchitectures="arm64"/>
    <domains enable_localSystem="true"/>
    <welcome file="welcome.html" mime-type="text/html"/>
    <conclusion file="conclusion.html" mime-type="text/html"/>
    <choices-outline>
        <line choice="default"/>
    </choices-outline>
    <choice id="default" title="ImageGeoTagger">
        <pkg-ref id="com.imagegeotagger.app"/>
    </choice>
    <pkg-ref id="com.imagegeotagger.app" version="${VERSION}" onConclusion="none">ImageGeoTagger_component.pkg</pkg-ref>
</installer-gui-script>
EOF
rm -f "$OUT"
productbuild --distribution "$WORK_DIR/distribution.xml" \
    --resources "$WORK_DIR/resources" \
    --package-path "$WORK_DIR" \
    "$OUT"

echo "完成：$OUT"
ls -lh "$OUT"
