#!/bin/bash
# 构建可重定位的 Perl 运行时并放入 exiftool/perl/，供打包产物内置使用。
#
# 产物结构：
#   exiftool/perl/bin/perl
#   exiftool/perl/lib/<版本>/...
#
# 采用 -Duserelocatableinc -Duseshrplib=false 从源码构建：@INC 相对 perl
# 可执行文件定位，二进制不依赖系统 libperl，可整体放进 PyInstaller 单文件包；
# 程序运行时由 utils/exif_utils.py::get_bundled_perl() 自动发现并优先使用，
# 不再依赖系统 /usr/bin/perl。
#
# 仅支持 macOS（使用 clang、MACOSX_DEPLOYMENT_TARGET 与 sysctl）。
#
# 用法：bash scripts/build_bundled_perl.sh [perl-版本]（默认 5.44.0）
# 可选环境变量：
#   PERL_SHA256=<64 位十六进制>  下载源码包的预期 SHA-256，设置后强制校验
#   MACOSX_DEPLOYMENT_TARGET      默认 11.0
set -euo pipefail

PERL_VERSION="${1:-5.44.0}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK_DIR="$(mktemp -d /tmp/igt-perl-build.XXXXXX)"
STAGE="$WORK_DIR/stage"
DEST="$PROJECT_ROOT/exiftool/perl"
DEST_NEW="$PROJECT_ROOT/exiftool/.perl.new.$$"
DEST_OLD="$PROJECT_ROOT/exiftool/.perl.old.$$"

cleanup() {
    # 若在两次 mv 之间被信号中断（DEST 暂缺而 DEST_OLD 存在），先恢复原有目录再清理
    if [ ! -d "$DEST" ] && [ -d "$DEST_OLD" ]; then
        mv "$DEST_OLD" "$DEST" 2>/dev/null || true
    fi
    rm -rf "$WORK_DIR" "$DEST_NEW" "$DEST_OLD"
}
trap cleanup EXIT

echo "[1/4] 下载 perl-$PERL_VERSION 源码..."
SRC_TARBALL="$WORK_DIR/perl.tar.gz"
curl -fsSL "https://www.cpan.org/src/5.0/perl-$PERL_VERSION.tar.gz" -o "$SRC_TARBALL"
if [ -n "${PERL_SHA256:-}" ]; then
    ACTUAL_SHA256="$(shasum -a 256 "$SRC_TARBALL" | awk '{print $1}')"
    if [ "${ACTUAL_SHA256}" != "$PERL_SHA256" ]; then
        echo "源码包校验失败：预期 ${PERL_SHA256}，实际 ${ACTUAL_SHA256}" >&2
        exit 1
    fi
    echo "源码包 SHA-256 校验通过"
else
    echo "提示：未设置 PERL_SHA256，跳过源码包校验和验证（可设置 PERL_SHA256=<sha256> 强制校验）" >&2
fi
tar xzf "$SRC_TARBALL" -C "$WORK_DIR"
cd "$WORK_DIR/perl-$PERL_VERSION"

echo "[2/4] 配置（静态 libperl + 可重定位 @INC）..."
MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-11.0}" ./Configure -des \
    -Dprefix="$STAGE" -Duserelocatableinc -Duseshrplib=false \
    -Dcc="${CC:-clang}" -Doptimize='-O2' -Dinstallusrbinperl=none

echo "[3/4] 编译安装..."
make -j"$(sysctl -n hw.ncpu 2>/dev/null || nproc)"
make install

echo "[4/4] 复制到 exiftool/perl/ ..."
mkdir -p "$PROJECT_ROOT/exiftool"
rm -rf "$DEST_NEW"
mkdir -p "$DEST_NEW/bin" "$DEST_NEW/lib"
cp "$STAGE/bin/perl" "$DEST_NEW/bin/perl"
chmod 755 "$DEST_NEW/bin/perl"
cp -R "$STAGE/lib/$PERL_VERSION" "$DEST_NEW/lib/$PERL_VERSION"
rm -rf "$DEST_NEW/lib/$PERL_VERSION/pods"   # 仅文档，不需要随程序分发

# 先在新目录中自检核心模块可加载，再原子替换旧目录；任何一步失败保留原有目录
if ! "$DEST_NEW/bin/perl" -e 'use Encode; print "perl $^V\n"'; then
    echo "新构建的内置 Perl 自检失败，保留原有目录不变" >&2
    exit 1
fi
if [ -d "$DEST" ]; then
    mv "$DEST" "$DEST_OLD"
fi
if mv "$DEST_NEW" "$DEST"; then
    rm -rf "$DEST_OLD"
else
    if [ -d "$DEST_OLD" ]; then
        mv "$DEST_OLD" "$DEST"
    fi
    echo "替换内置 Perl 目录失败，已恢复原有目录" >&2
    exit 1
fi

echo "完成：$DEST"
"$DEST/bin/perl" -e 'print "perl $^V\n"'
