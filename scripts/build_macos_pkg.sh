#!/bin/bash
# 把已构建并签名的 dist/ImageGeoTagger.app 打包成 macOS 安装包（.pkg）。
#
# 安装包内置完整的 ImageGeoTagger.app（已含 Python 运行时、Tcl/Tk、Pillow、
# tkinterdnd2、ExifTool 与内置 Perl 运行时），安装到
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
    echo "未找到 ${APP}，请先运行 PyInstaller 构建并签名" >&2
    exit 1
fi

echo "[1/4] 校验应用包版本、签名与架构..."
PLIST="$APP/Contents/Info.plist"
if [ ! -f "$PLIST" ]; then
    echo "未找到 ${PLIST}，应用包不完整" >&2
    exit 1
fi
PLIST_VERSION="$(/usr/libexec/PlistBuddy \
    -c 'Print :CFBundleShortVersionString' "$PLIST" 2>/dev/null || true)"
if [ "$PLIST_VERSION" != "$VERSION" ]; then
    echo "版本不一致：__init__.py 为 ${VERSION}，Info.plist 为 ${PLIST_VERSION:-<空>}；请重新执行 PyInstaller 构建" >&2
    exit 1
fi
if ! codesign --verify --deep --strict "$APP" >/dev/null 2>&1; then
    echo "签名校验失败：${APP} 未签名或签名无效，请先执行 codesign --force --deep --sign - \"${APP}\"" >&2
    exit 1
fi
ARCHS_RAW="$(lipo -archs "$APP/Contents/MacOS/ImageGeoTagger" 2>/dev/null || true)"
if [ -z "$ARCHS_RAW" ]; then
    echo "无法读取应用可执行文件架构：$APP/Contents/MacOS/ImageGeoTagger" >&2
    exit 1
fi
HOST_ARCHS="$(printf '%s' "$ARCHS_RAW" | tr ' ' ',')"
APP_BIN="$APP/Contents/MacOS/ImageGeoTagger"
MIN_OS="$(/usr/libexec/PlistBuddy \
    -c 'Print :LSMinimumSystemVersion' "$PLIST" 2>/dev/null || true)"
if [ -z "$MIN_OS" ]; then
    MIN_OS="11.0"
fi

# 应用构建完成后再更新 exiftool/ 会让安装包文案与实际内置版本脱节，直接拒绝
for SRC_FILE in "$PROJECT_ROOT/exiftool/exiftool" "$PROJECT_ROOT/exiftool/perl/bin/perl"; do
    if [ -f "$SRC_FILE" ] && [ "$SRC_FILE" -nt "$APP_BIN" ]; then
        echo "内置组件新于应用可执行文件：${SRC_FILE}；请重新执行 PyInstaller 构建后再打包" >&2
        exit 1
    fi
done

# Python 业务源码与语言包新鲜度：任何 .py/.json 比 .app 可执行文件新，说明修改
# 代码后未重新 PyInstaller 打包；拒绝把旧二进制重打包并覆盖同名 .pkg
# 注意：必须在 set -euo pipefail 下避免「管道末段 while 最后一次条件为假返回 1」
# 以及「head 提前关管道触发上游 SIGPIPE」误杀脚本，改用进程替换在父 shell 循环。
STALE_SRC=""
STALE_N=0
while IFS= read -r SRC; do
    if [ -n "$SRC" ] && [ "$SRC" -nt "$APP_BIN" ]; then
        STALE_SRC="${STALE_SRC}${SRC}"$'\n'
        STALE_N=$((STALE_N + 1))
        if [ "$STALE_N" -ge 5 ]; then
            break
        fi
    fi
done < <(
    for f in main.py config.py __init__.py __main__.py; do
        if [ -f "$PROJECT_ROOT/$f" ]; then
            printf '%s\n' "$PROJECT_ROOT/$f"
        fi
    done
    for d in ui services utils models locales; do
        if [ -d "$PROJECT_ROOT/$d" ]; then
            find "$PROJECT_ROOT/$d" -type f \
                \( -name '*.py' -o -name '*.json' \) -not -path '*/__pycache__/*'
        fi
    done
)
STALE_SRC="${STALE_SRC%$'\n'}"
if [ -n "$STALE_SRC" ]; then
    echo "Python 源码或语言包新于应用可执行文件（改代码后未重新 PyInstaller 打包）：" >&2
    printf '%s\n' "$STALE_SRC" >&2
    exit 1
fi

# 内置组件版本从实际文件动态读取，避免脚本/欢迎页文案写死版本号
EXIFTOOL_VER=""
PERL_VER=""
if [ -x "$PROJECT_ROOT/exiftool/perl/bin/perl" ] && [ -f "$PROJECT_ROOT/exiftool/exiftool" ]; then
    EXIFTOOL_VER="$("$PROJECT_ROOT/exiftool/perl/bin/perl" "$PROJECT_ROOT/exiftool/exiftool" -ver 2>/dev/null | head -1 || true)"
    PERL_VER="$("$PROJECT_ROOT/exiftool/perl/bin/perl" -e 'print $^V' 2>/dev/null | sed 's/^v//' || true)"
elif [ -f "$PROJECT_ROOT/exiftool/exiftool" ] && command -v perl >/dev/null 2>&1; then
    EXIFTOOL_VER="$(perl "$PROJECT_ROOT/exiftool/exiftool" -ver 2>/dev/null | head -1 || true)"
fi
BUILTIN_PARTS="Python 运行时、Tcl/Tk、Pillow、tkinterdnd2 与 ExifTool"
if [ -n "$EXIFTOOL_VER" ]; then
    BUILTIN_PARTS="$BUILTIN_PARTS $EXIFTOOL_VER"
fi
if [ -n "$PERL_VER" ]; then
    BUILTIN_PARTS="${BUILTIN_PARTS}（含内置 Perl ${PERL_VER} 运行时）"
fi
if [ "$HOST_ARCHS" = "arm64" ]; then
    REQUIRE_TEXT="Apple 芯片（arm64）Mac，macOS ${MIN_OS} 及以上"
else
    REQUIRE_TEXT="支持架构 ${HOST_ARCHS}，macOS ${MIN_OS} 及以上"
fi

WORK_DIR="$(mktemp -d /tmp/igt-pkg-build.XXXXXX)"
cleanup() { rm -rf "$WORK_DIR"; }
trap cleanup EXIT

echo "[2/4] 准备载荷目录..."
mkdir -p "$WORK_DIR/root"
# ditto 保留符号链接/权限/xattr 与既有签名
ditto "$APP" "$WORK_DIR/root/ImageGeoTagger.app"
find "$WORK_DIR/root" -name '.DS_Store' -delete

echo "[3/4] 生成组件包（安装到 /Applications）..."
pkgbuild --root "$WORK_DIR/root" \
    --identifier com.imagegeotagger.app \
    --version "$VERSION" \
    --install-location /Applications \
    --ownership recommended \
    "$WORK_DIR/ImageGeoTagger_component.pkg"

echo "[4/4] 生成带中文欢迎页/完成页的安装包..."
mkdir -p "$WORK_DIR/resources"
cat > "$WORK_DIR/resources/welcome.html" <<EOF
<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, 'PingFang SC', sans-serif; font-size: 13px;">
<h3>安装 ImageGeoTagger ${VERSION}</h3>
<p>本安装包会把 <b>ImageGeoTagger.app</b> 安装到「应用程序（/Applications）」文件夹。</p>
<p>应用已内置 ${BUILTIN_PARTS}，<b>无需另外安装 Python、ExifTool 或 Perl</b>。</p>
<p>要求：${REQUIRE_TEXT}。</p>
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
    <options customize="never" require-scripts="false" hostArchitectures="${HOST_ARCHS}"/>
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
