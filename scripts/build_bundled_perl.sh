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
# 用法：bash scripts/build_bundled_perl.sh [perl-版本]（默认 5.44.0）
set -euo pipefail

PERL_VERSION="${1:-5.44.0}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK_DIR="$(mktemp -d /tmp/igt-perl-build.XXXXXX)"
STAGE="$WORK_DIR/stage"

cleanup() { rm -rf "$WORK_DIR"; }
trap cleanup EXIT

echo "[1/4] 下载 perl-$PERL_VERSION 源码..."
curl -fsSL "https://www.cpan.org/src/5.0/perl-$PERL_VERSION.tar.gz" -o "$WORK_DIR/perl.tar.gz"
tar xzf "$WORK_DIR/perl.tar.gz" -C "$WORK_DIR"
cd "$WORK_DIR/perl-$PERL_VERSION"

echo "[2/4] 配置（静态 libperl + 可重定位 @INC）..."
MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-11.0}" ./Configure -des \
    -Dprefix="$STAGE" -Duserelocatableinc -Duseshrplib=false \
    -Dcc="${CC:-clang}" -Doptimize='-O2' -Dinstallusrbinperl=none

echo "[3/4] 编译安装..."
make -j"$(sysctl -n hw.ncpu 2>/dev/null || nproc)"
make install

echo "[4/4] 复制到 exiftool/perl/ ..."
DEST="$PROJECT_ROOT/exiftool/perl"
rm -rf "$DEST"
mkdir -p "$DEST/bin" "$DEST/lib"
cp "$STAGE/bin/perl" "$DEST/bin/perl"
chmod 755 "$DEST/bin/perl"
cp -R "$STAGE/lib/$PERL_VERSION" "$DEST/lib/$PERL_VERSION"
rm -rf "$DEST/lib/$PERL_VERSION/pods"   # 仅文档，不需要随程序分发

echo "完成：$DEST"
"$DEST/bin/perl" -e 'print "perl $^V\n"'
