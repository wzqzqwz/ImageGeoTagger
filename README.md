# ImageGeoTagger - 图像地理信息处理工具

一款跨平台的桌面工具，用于批量处理媒体文件的拍摄日期和 GPS 地理信息。

## 功能

- **日期处理** - 批量修改/清除照片、视频、音频文件的拍摄日期（EXIF/QuickTime/XMP）；支持从文件名解析日期并自动重命名；文件预览支持按列排序，并新增「类型」列显示文件后缀名、「文件大小」列显示文件大小（B/KB/MB/GB/TB，可按大小数值排序）；右键菜单支持「按顺序播放」（单选从当前文件起、多选按列表顺序播放全部选中文件，←/→ 切换、空格暂停/继续、回车用系统程序打开当前文件、+/- 增加/减少每张显示时间、Esc 退出；每张显示完成后立即开始计时并在后台预读取下一项；播放切换时在「文件预览」列表中自动选中当前播放项并滚动可见）；播放窗口支持 JPEG/PNG/TIFF/BMP/GIF/WebP/TGA 等常见图像，以及 RAW/HEIC/HEIF/AVIF/HDR/EXR 等格式（RAW 源文件即使被 Pillow 当 TIFF 打开解出 IFD0 小缩略图也不会误用小图，会继续走完整解码链取最大结果）：内置自研纯 Python 解码器（Radiance HDR、OpenEXR 的 NONE/RLE/ZIPS/ZIP 压缩、TIFF 容器 RAW——DNG/CR2/未压缩 NEF、ARW 等，Bayer 去马赛克 / LinearRaw，无压缩 / Lossless JPEG / Deflate / PackBits，无内嵌预览图也能真正解码），并依次以 macOS 系统 sips、ExifTool 内嵌预览图（同时读取 PreviewImage 与 JpgFromRaw，取像素面积最大的全尺寸预览，避免只显示小缩略图）、ImageMagick、ffmpeg（若已安装）兜底；播放窗口以普通窗口打开（不自动全屏占满屏幕，可手动最大化），图像按宽高比等比缩放适应显示区（大图等比缩小、小图按实际尺寸居中显示，只缩小不放大），文件计数与文件名移至窗口标题栏，显示区占满整个窗口内容区、图像水平垂直居中显示，底部快捷键提示以浮层叠加显示（不占用显示区空间，启动或鼠标移动/按键后短暂显示约 3 秒自动隐藏）；视频、音频仍提示后用系统程序打开
- **GPS 处理（地理位置处理页）** - 仅处理图像文件（JPG/PNG/TIFF/WebP/HEIC/GIF/RAW 等），不扫描也不处理音频、视频文件；为无 GPS 信息的图像批量添加位置信息，支持 GPX 轨迹匹配、手动输入坐标、地图选择；「处理结果详情」列表右键菜单同样支持「按顺序播放」（单选/多选均可），播放切换时在结果列表中自动选中当前播放项并滚动可见
- **文件扫描** - 递归扫描文件夹，自动识别支持的媒体格式
- **删除与回收站回退** - 「从磁盘中删除」/移至回收站优先将文件连同同名 `.xmp` sidecar 移入系统回收站；若回收站失败会按原因分支处理：文件在磁盘上已不存在时询问是否从序列中移除（仅改列表，不触碰磁盘）；其它失败（如卷没有回收站、权限/占用等）询问是否永久删除——**永久删除不可恢复、无法从回收站恢复**，确认框默认按钮为「否」（←/→ 可切换，回车/Esc 均不删除），仅删除普通文件本身、绝不递归删除目录，Windows 上只读文件会先清除只读属性重试一次；处于「延迟恢复」保护中的备份与待恢复文件在任何删除路径都始终跳过并提示。右键「打开」/「显示文件位置」时若文件已不存在，也会询问是否从序列中删除。所有确认对话框按钮统一为左「是」右「否」
- **拖放支持** - 直接将文件夹拖入路径输入框
- **导出** - 导出处理结果为 CSV/TXT/GPX/JSON 格式；地理位置处理页与日期处理页的「导出结果」均提供「扫描结果」文件类型（`.igtscan`），用于缓存扫描结果、避免大量文件重复扫描：
  - **地理位置处理页**：保存「提取图像信息」得到的拍摄日期、GPS、文件大小与 GPX 轨迹点；之后在「文件夹路径」中导入该 `.igtscan` 文件（点击「浏览...」即可选择：macOS 可在同一面板直接选文件夹或 `.igtscan` 文件；Windows/Linux 会先弹出「扫描结果 / 选择文件夹 / 取消」三选一对话框，选「扫描结果」进入文件选择（过滤 `*.igtscan`）、选「选择文件夹」进入文件夹选择、选「取消」不弹后续窗口；也可把 `.igtscan` 路径填入、直接拖入或粘贴路径），再点击「提取图像信息」即可直接导入，跳过重复扫描与元数据提取
  - **日期处理页**：保存扫描得到的拍摄日期（`original_date`）、文件名解析日期（`new_date`）、文件大小、读取失败占位标记以及手动编辑/手动重命名标记；之后在「文件夹路径」中导入该 `.igtscan` 文件（点击「浏览...」即可选择：macOS 可混选文件夹或 `.igtscan` 文件；Windows/Linux 同样先弹出「扫描结果 / 选择文件夹 / 取消」三选一对话框，分别进入文件选择（过滤 `*.igtscan`）或文件夹选择，选「取消」不弹后续窗口；也可填入/拖放/粘贴 `.igtscan` 路径），再点击「扫描文件」即可直接导入——导入不逐文件 stat、不重读 EXIF，也不在预览阶段列目录枚举原扫描文件夹（在内存中按导入记录的文件名构建 provisional 临时预览索引，保证导入与预览在慢速网络盘上不卡顿；因此未记录进快照的同名文件或 `.xmp` sidecar 以实际写入/改名 worker 实时检查为准，由 worker 实时防覆盖并自动追加 `_001` 后缀、侧车实时随迁，不会因预览索引缺项漏迁 `.xmp`）；导出时保存了模式与跳过选项的新版文件会恢复导出时的操作模式、跳过选项与重命名前后缀（无设置字段的旧版文件由记录状态推断，推断不出才沿用当前界面设置），普通记录按上述模式与跳过选项重新计算状态，手动修改过的记录保留手动标记与状态、不会被旧文件名日期覆盖；导入失败保留原列表。注意：因导入刻意不做逐文件 stat，不会回退读取文件系统创建/修改时间兜底，无 EXIF 拍摄日期的文件在重命名模式下会按「跳过」处理（若在更改日期模式导出后导入重命名尤为如此）；如需文件系统时间回退请直接扫描文件夹
  - **文件路径位置说明**：`.igtscan` 默认记录导出时的绝对路径。原扫描文件夹仍在磁盘上时，导入后继续使用原路径；若原文件夹已被移动/重命名而 `.igtscan` 随文件一起放入新目录（或放在新目录旁的同名子文件夹中），导入会在后台按目录列项（不逐文件 stat）自动把匹配到同名文件的记录重定位到新目录，并在导入摘要中注明重定位条数与目标目录；若原目录不存在且未能重定位，摘要中会明确警告仍沿用旧路径的记录条数，请在写入/改名前先核对路径
  - 两类 `.igtscan` 使用独立的格式标识（地理页文件含 GPS/轨迹，日期页文件含文件名日期/读取失败标记）：若在一个标签页误用了另一标签页的 `.igtscan` 文件，点击「提取图像信息」/「扫描文件」导入时程序会快速读取文件头部识别归属（不在主线程全量解析整个文件），**自动切换到对应标签页并直接导入使用**；若目标标签页正在扫描/处理，则保持目标原有路径不变并明确提示忙碌状态，不会静默无响应或覆盖路径栏；若因窗口状态等原因无法自动切换，提示信息会明确说明该文件属于哪个标签页、应在何处导入（不会误报为「文件格式损坏」）

## 系统要求

- Windows 8+（推荐 Windows 10/11）
- Linux（X11 桌面环境）
- macOS：
  - **源码运行**：macOS 10.15+（若需 ExifTool 支持 RAW/视频/音频/非 JPEG 图像，需系统已安装 Perl，或按下方说明放置内置 Perl 运行时）
  - **官方发布产物**（`ImageGeoTagger_v<版本>_macOS.pkg` / `ImageGeoTagger_v<版本>_macOS.zip`）：Apple 芯片（arm64）Mac，macOS 11 及以上（内置 Perl 二进制最低要求 macOS 11；官方产物为 arm64，Intel Mac 无法运行，请从源码运行或自行在 Intel Mac 上打包）
  （打包工具链 PyInstaller 6.x 官方支持 Windows 8+ / macOS 10.15+；spec 的 `LSMinimumSystemVersion` 默认按是否放置内置 Perl 取 11.0 / 10.15，可用环境变量 `IGT_LS_MINIMUM_SYSTEM_VERSION` 显式覆盖。官方 arm64 发布产物内置 Perl，最低系统为 11.0）
- Python 3.9+（源码运行）
- ExifTool（可选但推荐：RAW、视频、音频以及非 JPEG 图像（PNG/TIFF/WebP/HEIC 等）的元数据读写依赖它；JPEG 的读写不依赖 ExifTool）

## 下载安装

> **跨平台产物说明**：自 `v3.1.68` 起，GitHub Releases 官方预编译产物包含 macOS、Windows 与 Linux 三个平台（均由 GitHub Actions 在对应平台原生执行同一 `ImageGeoTagger.spec` 构建，并经启动冒烟验证）：
> - **macOS（Apple 芯片 arm64）**：`ImageGeoTagger_v<版本>_macOS.pkg`（安装包）或 `ImageGeoTagger_v<版本>_macOS.zip`（绿色版）
> - **Windows（x64）**：`ImageGeoTagger_v<版本>_win64.zip`（自 v3.1.68 起恢复提供 Windows 预编译包，替代此前 v3.1.15～v3.1.67 仅从源码运行的方式）
> - **Linux（x86_64）**：`ImageGeoTagger_v<版本>_linux-x86_64.deb`（Debian/Ubuntu 安装包）或 `ImageGeoTagger_v<版本>_linux-x86_64.tar.gz`（免安装压缩包）
>
> 三类预编译包均已内置 Python 运行时、Tcl/Tk 与 ExifTool（Windows 包内置 ExifTool 自带 Perl 运行时；Linux 包内置 ExifTool Perl 脚本与库，依赖系统 `perl-base` 解释器，`.deb` 已通过依赖声明自动安装）。无需在目标电脑另外安装 Python 或 ExifTool；Windows / Linux 预编译包面向 x86_64（64 位）系统，32 位或 ARM Linux 系统请从源码运行或自行打包。所有产物的 SHA-256 见对应 Release 正文清单。

### macOS（Apple 芯片 arm64）

在 GitHub Releases 下载 `ImageGeoTagger_v<版本>_macOS.pkg` 安装（安装包会把
`ImageGeoTagger.app` 安装到「应用程序（/Applications）」文件夹）。

- 应用为单文件自包含打包，已内置 Python 运行时、Tcl/Tk、Pillow、tkinterdnd2、
  ExifTool 13.33 与内置 Perl 5.44.0 运行时（以发布包实际内置版本为准），目标电脑**无需另外安装 Python、ExifTool 或 Perl**
- 要求：Apple 芯片（arm64）Mac，macOS 11 及以上
- **签名与放行说明**：`.pkg` 安装包本身无数字签名、应用仅 ad-hoc 签名，且均未做 Apple 公证。
  在 macOS Sequoia 15 等较新系统上，双击 `.pkg` 若弹出「无法验证开发者」且弹窗内只有关闭按钮
  （或右键菜单没有「打开」项），请前往「系统设置 → 隐私与安全性」底部点击「仍要打开」/「仍要安装」；
  安装完成后首次启动应用可右键 `ImageGeoTagger.app` 选「打开」→「打开」，或在「隐私与安全性」中点「仍要打开」
- 完整性校验：官方 Releases 附有对应 `.sha256` 校验值，下载后可在终端执行
  `shasum -a 256 ImageGeoTagger_v<版本>_macOS.pkg`（或 `.zip`）核对一致后再安装
- 也提供 `ImageGeoTagger_v<版本>_macOS.zip` 绿色版（解压后直接双击 `.app`，效果相同）
- 重新生成安装包：构建并签名 `dist/ImageGeoTagger.app` 后运行 `bash scripts/build_macos_pkg.sh`

### Windows（x64）

下载并解压 `ImageGeoTagger_v<版本>_win64.zip`，直接双击其中的 `ImageGeoTagger.exe` 即可运行（已内置 ExifTool，目标电脑无需另外安装 Python、ExifTool 或 Perl）。

- 要求：64 位 Windows（推荐 Windows 10/11）
- **签名说明**：`.exe` 未做商业代码签名，首次双击若出现 Windows SmartScreen「Windows 已保护你的电脑」提示，请点击「更多信息」→「仍要运行」；企业/受管电脑若策略拦截请改用源码运行
- 完整性校验：在 PowerShell 执行 `Get-FileHash ImageGeoTagger_v<版本>_win64.zip -Algorithm SHA256` 与 Release 正文清单核对一致后再使用
- 自行重新生成：在 Windows 上按「各平台环境准备 → Windows」放好 `exiftool/` 后执行 `pyinstaller ImageGeoTagger.spec --noconfirm`，产物为 `dist/ImageGeoTagger.exe`

### Linux（x86_64）

- **Debian / Ubuntu 安装包**：下载 `ImageGeoTagger_v<版本>_linux-x86_64.deb` 后执行 `sudo apt install ./ImageGeoTagger_v<版本>_linux-x86_64.deb`；程序安装到 `/opt/imagegeotagger/`，同时在应用菜单注册「ImageGeoTagger」图标，并可通过命令 `imagegeotagger` 启动
- **免安装压缩包**：下载 `ImageGeoTagger_v<版本>_linux-x86_64.tar.gz` 后执行 `tar -xzf ImageGeoTagger_v<版本>_linux-x86_64.tar.gz && ./ImageGeoTagger/ImageGeoTagger` 运行
- 要求：x86_64 Linux、X11 桌面环境、glibc ≥ 2.35（与 Ubuntu 22.04 构建环境一致；Ubuntu 22.04+、Debian 12+ 等可直接使用），系统自带 `perl-base`（Debian/Ubuntu 默认已安装）；内置 ExifTool 可直接读写元数据。如需用系统默认程序打开文件/文件夹，建议安装 `xdg-utils`
- 自行重新生成：在 Linux 上放好 `exiftool/` 后执行 `pyinstaller ImageGeoTagger.spec --noconfirm`，产物为 `dist/ImageGeoTagger`

## 快速开始

```bash
# 克隆
git clone https://github.com/wzqzqwz/ImageGeoTagger.git
cd ImageGeoTagger

# 安装依赖
pip install -r requirements.txt

# 运行
python -m main
```

## 各平台环境准备

### Windows

- ExifTool：源码仓库**不包含** `exiftool/`（已由 `.gitignore` 排除）。请从 [exiftool.org](https://exiftool.org) 下载 Windows 版，把 `exiftool.exe` 连同 `exiftool_files/` 放到项目根目录的 `exiftool/` 下（或将 `exiftool.exe` 安装到系统 PATH）；运行与打包前都必须先放好。**注意**：官方 zip 解压出的原始文件名是 `exiftool(-k).exe`，请先把 `exiftool(-k).exe` 重命名（rename）为 `exiftool.exe`——文件名中的 `(-k)` 等价于 `-k`/`-pause`，会让 ExifTool 退出前等待按键（程序已对独立子进程关闭 stdin 防挂起，但仍建议重命名以避免触发该分支）
- Python 从 [python.org](https://www.python.org) 安装（勾选 tcl/tk 组件）

### Linux (Debian/Ubuntu 示例)

```bash
sudo apt install python3 python3-tk
pip install -r requirements.txt
# 可选依赖：
#   ExifTool（RAW/视频/音频/非 JPEG 图像处理）：sudo apt install libimage-exiftool-perl
#   xdg-utils（打开文件/文件夹）：sudo apt install xdg-utils
#   gio 或 trash-cli（移至回收站）：sudo apt install trash-cli
```

### macOS

```bash
brew install python-tk
pip install -r requirements.txt
# ExifTool（RAW/视频/音频/非 JPEG 图像处理）：brew install exiftool
```

## 格式说明

- **坐标输入**：支持十进制度、度分秒（如 `39°54′15″N`）及半球标识（N/S/E/W、北纬/南纬/东经/西经）；兼容全角数字/标点与 Unicode 负号（−）；带「高度/海拔/altitude」标签时同时识别高度。无法可靠解析的文本会提示错误，不会静默猜测
- **JPEG**：GPS 与日期读写由 piexif 完成，不依赖 ExifTool；若 JPEG 内已含 XMP GPS/日期标签（如其他软件写入），会在写入成功后用 ExifTool 同步更新对应的 XMP 标签，避免旧值残留（普通无 XMP 的 JPEG 不额外调用 ExifTool）
- **PNG / TIFF / WebP / HEIC / JPEG XL（.jxl）**：GPS 与日期写入经 ExifTool 写入 EXIF（本程序可重新扫描回读）
- **GIF**：无标准 EXIF 容器，GPS 与日期经 ExifTool 写入 XMP（本程序可重新扫描回读）
- **RAW**：GPS 默认写入同名 `.xmp` sidecar（不修改 RAW 本体），日期写入 RAW 的 EXIF 标签；.3fr / .bay / .r3d 等 ExifTool 不支持写入本体的 RAW 仍可扫描查看与导出，写入失败时会明确报错。日期页对 RAW 重命名（按日期重命名、右键手动改名、右键批量改名）会自动同步移动 `<file>.xmp` sidecar（不覆盖目标已有 sidecar），移至回收站时也会一并带走同名 `.xmp`，避免 GPS 随改名脱钩丢失
- **视频 / 音频**：仅日期处理页支持（日期通过 ExifTool 写入容器标签；更新日期会同步 `QuickTime:CreationDate`（Keys）；MP3/WAV/FLAC/OGG/AIFF 等部分音频容器不支持写入，会明确报错「不支持的音频文件格式」（底层原因为「暂不支持写入 .XXX 文件格式」；M4A/M4B/M4R 可写））。**地理位置处理页不再扫描或处理音频、视频文件**，只处理图像文件；文件夹中的音频、视频会被忽略，不会被提取、匹配位置或写入任何标签
- **BMP / TGA / EXR / HDR**：可扫描查看与导出，但 ExifTool 不支持写入这些格式的 GPS/日期，处理时会明确报错「暂不支持写入 .BMP 文件格式」（相应扩展名）；仅 GIF 无标准 EXIF 容器时可经 ExifTool 写入（元数据落入 XMP）
- **写入前备份与错误提示**：经 ExifTool 写入的文件会先完整复制原文件作临时备份（依序尝试程序所在目录 `backups` → 程序数据目录 `backups` → 系统临时目录，**绝不写入原照片所在目录**），写入成功即删除备份，失败自动回滚；批量处理前先做一次可写性预检（同样不探测原照片目录），所有候选位置均不可写时只提示一次即中止，不会逐文件重试（预检中止前也会先重试一次既有待恢复文件）。若写入失败且自动回滚也失败，会先尝试在备份缓存目录（不可写时用原始备份所在目录）保留一份 `<原文件名>.igt_backup_<时间戳>` 副本，不写到原照片旁边；即使该副本复制失败，原始备份也会登记保护（调用方收尾与自动清理都不会删除/截断它），待本批其它文件全部处理完后自动重试恢复原文件（恢复成功才清理备份与副本；仍失败则继续保留，供后续再次尝试）。EXIF/XMP 同步与 GPS 清理阶段若遇到「延迟恢复」会原样向上传递，不再被当作普通同步失败吞掉；ExifTool 写入超时按文件大小自适应（60–900 秒），超时后不再更换容器方法重试或继续批内/跨轮重试，直接标记超时失败并跳过该文件后续重试。处理结果区只显示可读原因（如「写入失败(1/3): 文件名 - 无法创建写入前备份：没有写入权限」「无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复」「ExifTool 写入超时」），完整路径、目录、临时文件名与 Errno 仅写入 `imagegeotagger.log`；GPX 导入与导出均忽略 `NaN`/`±Inf` 非有限海拔

- **日期页扫描与 `.igt_bak_*` 备份残留**：日期页「扫描文件」会纳入非隐藏目录中的 `.igt_bak_*` 写前备份文件（扩展名需在媒体白名单内），便于统一改日期或按日期重命名恢复为正常可见文件；文件名解析会先连续剥掉所有嵌套的 `.igt_bak_YYYYMMDD-HHMMSS_` 前缀，取原照片名中的日期而不误用备份生成时间。其它隐藏文件（`._*` AppleDouble、`.DS_Store`、`.hidden.jpg`、`.igt_tmp_*`）与隐藏子目录仍排除；正处于「延迟恢复」保护中的备份（用于还原原照片的唯一副本）在扫描、处理、右键改名及移至回收站时都会被跳过。日期页扫描/处理收尾的目录自动清理只清理临时残留，**不会自动删除 `.igt_bak_*` 备份文件**（地理页扫描收尾与备份缓存的 7 天自动清理策略不变）。注意：延迟恢复保护仅在当前运行会话的内存中有效，程序重启或崩溃后不保留，重要备份请尽快重命名为普通可见文件名，或通过备份台账恢复

- **处理中可点击「停止」**：点击「处理位置信息」或日期页的「开始重命名」「开始更改日期」后，对应处理按钮会变为可点击的「停止」（其它按钮仍保持禁用）。按下「停止」后按钮立即恢复原按钮文字（当前文件安全完成或回滚的短暂收尾期间保持禁用，收尾结束后恢复可点击）；正在写入的单个文件安全完成后停止，尚未开始处理的文件不再写入/重命名并保持原待处理状态（下次点击开始可继续处理剩余文件），批末仍会自动执行一次遗留待恢复文件的原文件恢复重试。点击「停止」后状态栏保持显示「操作被取消」，不再被收尾进度回调覆盖；地理页结果区汇总标题在取消时显示「===== 操作被取消 =====」，匹配阶段也会在停止置位后尽快结束消费剩余任务

## 项目结构

```
__init__.py               # 包定义
__main__.py               # 入口
main.py                   # 主启动
config.py                 # 配置常量
models/                   # 数据模型
  gps_data.py
  media_file.py
services/                 # 核心业务逻辑
  date_processor.py
  geo_processor.py
  media_scanner.py
  export_service.py
  scan_result_service.py  # 扫描结果（.igtscan）导入/导出
ui/                       # 图形界面
  main_window.py
  date_tab.py
  geo_tab.py
  dialogs.py
  native_dialog.py
  custom_msgbox.py
  results_window.py
  slideshow.py
  tk_safe.py
utils/                    # 工具函数
  exif_utils.py
  image_decoders.py       # 自研纯 Python 解码器（HDR/EXR/TIFF RAW/LJPEG）
  platform_utils.py
  app_paths.py
  cleanup_utils.py
  coord_utils.py
  datetime_utils.py
  io_pool.py
  logging_utils.py
  i18n.py
  media_utils.py
  gpx_utils.py
  recycle_bin.py
scripts/                  # 跨平台构建脚本（三平台打包、内置 Perl 编译、源码包与冒烟）
  build_macos_pkg.sh      # 生成 macOS .pkg 安装包（pkgbuild + productbuild）
  build_bundled_perl.sh   # 下载并编译可重定位内置 Perl 运行时到 exiftool/perl/
locales/                  # 多语言文件
icons/                    # 图标
ImageGeoTagger.spec       # PyInstaller 打包配置
```

## 打包为独立可执行文件

```bash
pip install -r requirements-build.txt   # 或 pip install pyinstaller（锁定版本见 requirements-build.txt）
python scripts/build_cross_platform.py  # 一键完成本机平台构建、签名、冒烟与安装包/源码包组装
```

- **一键脚本 `scripts/build_cross_platform.py`**（Windows / macOS / Linux 直接运行，自动识别当前平台）：
  - 在目标操作系统本机执行（PyInstaller 不支持交叉编译）；macOS 自动 ad-hoc 深度签名并产出 `.pkg` + `.zip`；Windows 产出含 `ImageGeoTagger.exe` 与 `README.md` 的 `win64.zip`；Linux 产出便携 `.tar.gz` 与 `.deb`（装到 `/opt/imagegeotagger/`，带菜单图标与 `imagegeotagger` 命令，需 `dpkg-deb`）；默认同批次生成 `src.tar.gz`/`src.zip`（加 `--no-src` 可跳过）
  - 默认使用全新临时 PyInstaller 缓存目录并清理本地 `build/ImageGeoTagger`，打包后自动做 12s 存活 + 内置 ExifTool `-ver` 冒烟（Linux 无桌面环境时自动用 `xvfb-run`；macOS 额外强制 `--require-bundled-perl`，在清空宿主 Perl 环境变量且 `PATH` 指向空目录的条件下用内置 Perl 自检）；常用参数：`--prepare-exiftool`（自动准备内置 ExifTool，Windows 可加 `--install-deps` 走 Chocolatey）、`--run-tests`（打包前先跑全量 pytest）、`--skip-build`（只重新封装）、`--upload`（用 `gh` 把本次产物以 `--clobber` 覆盖同名附件上传到 `v<版本>` Release，不影响其它平台附件）
  - **一键全平台打包（一次出 macOS + Windows + Linux）**：在任意一台装有 `gh` 并已 `gh auth login` 的电脑上执行 `python scripts/build_cross_platform.py --all`（或 `--platform all`）。脚本会先预检远端分支含三平台工作流，触发 GitHub Actions `Build macOS / Windows / Linux Packages` 在三台原生 runner 上并行构建与冒烟，全绿后自动把 **5 个安装包**下载到 `dist/`、逐个校验文件魔数/zip CRC/内部结构并生成 `*_all_platforms_SHA256SUMS.txt`；`--all --upload` 会在下载核验后再把 5 个安装包以 `--clobber` 传到 `v<版本>` Release（不动源码包附件；远端版本号与本地不一致时拒绝上传）。可选参数：`--ref <分支>`（默认 `master`，须含三平台工作流）、`--out-dir <目录>`、`--prefer-local`（额外在本机原生构建当前平台并覆盖对应本地包，如 macOS 本机构建保留内置 Perl 运行时的版本）、`--timeout-minutes`（默认 45，含 CI 编译内置 Perl 的耗时）、`--allow-system-perl-macos`（默认关闭：默认拒绝上传未内置 Perl 或 `LSMinimumSystemVersion` 低于 11 的 macOS 包）。自第七十五轮起 CI 的 macOS job 会先构建可重定位内置 Perl 5.44.0（锁定源码包 SHA-256）再打包，产物最低系统为 macOS 11.0 并带内置 Perl，与本机构建契约一致；`--prefer-local` 仍可用于额外在本机原生构建并覆盖本机平台的安装包（在 Mac 上执行时），也可在本机平台单独运行默认构建模式。
- 也可以手动分步执行：

```bash
pyinstaller ImageGeoTagger.spec
```

- 必须在**目标操作系统**上打包（PyInstaller 不支持跨平台交叉编译）
- 生成产物：`dist/ImageGeoTagger`（Linux）或 `dist/ImageGeoTagger.exe`（Windows）；macOS 额外生成标准应用包 `dist/ImageGeoTagger.app`
- 打包前必须把 `exiftool/` 目录替换为当前平台对应的 ExifTool（源码仓库不含该目录）：
  - Windows：`exiftool.exe`（连同 `exiftool_files/` 一并放入 `exiftool/`）
  - macOS/Linux：`exiftool` 脚本与 `lib/` 等 perl 库（macOS 可用 `brew install exiftool` 后复制，Linux 同理）
- 内置 Perl 运行时（可选，推荐打包时放入，使产物完全摆脱对系统 perl 的依赖）：
  - 在 `exiftool/perl/` 放入可重定位的 Perl（`perl/bin/perl` + `perl/lib/<版本>/...`），可运行 `bash scripts/build_bundled_perl.sh`（仅支持 macOS，默认 Perl 5.44.0，最低系统 11）自动下载源码、以 `-Duserelocatableinc -Duseshrplib=false` 编译并复制到位；可设置环境变量 `PERL_SHA256=<sha256>` 强制校验源码包，脚本会先在临时目录自检再原子替换 `exiftool/perl/`（失败保留原目录）
  - 存在内置 Perl 时程序用 `[内置 perl, exiftool 脚本]` 启动 ExifTool（含 `-stay_open` 常驻进程池与幻灯片内嵌预览读取），不依赖系统 `/usr/bin/perl` 与脚本 shebang；未放置或内置 Perl 运行失败时自动回退直接运行 exiftool 脚本（shebang/系统 perl）或 PATH 中的 exiftool
- macOS 安装包：构建并签名 `dist/ImageGeoTagger.app` 后运行 `bash scripts/build_macos_pkg.sh`，生成 `dist/ImageGeoTagger_v<版本>_macOS.pkg`。脚本会校验 `Info.plist` 版本与 `__init__.py` 一致、执行 `codesign --verify --deep --strict`、拒绝 `exiftool/` 在 `.app` 构建之后又被更新的过期组合，并在 `ui/`、`services/`、`utils/`、`models/`、`locales/` 或根目录 `main.py`/`config.py`/`__init__.py`/`__main__.py` 源码/语言包新于 `.app` 可执行文件时拒绝打包（需先重新运行 PyInstaller）、按 `lipo -archs` 推导 `hostArchitectures`、从 `Info.plist` 读取 `LSMinimumSystemVersion` 生成欢迎页最低系统要求，并从实际文件动态读取内置 ExifTool/Perl 版本；官方 macOS 发布产物为 arm64、最低系统 macOS 11.0（`LSMinimumSystemVersion` = 11.0）
- `ImageGeoTagger.spec` 在未找到 `exiftool/` 时会中止构建并提示（避免静默产出缺少内置 ExifTool 的残缺包）；确需构建不带 ExifTool 的版本时可设置环境变量 `IGT_ALLOW_NO_EXIFTOOL=1`（不推荐：非 JPEG 图像/RAW/视频/音频功能将不可用）
- spec 已按平台自动选择图标（Windows `.ico` / macOS `.icns` / Linux `.png`）与 UPX 压缩

## 多语言支持

内置国际化支持，当前支持以下语言：

| 语言 | 代码 |
|------|------|
| 中文 (简体) | `zh` |
| English | `en` |
| Español | `es` |
| Français | `fr` |
| Русский | `ru` |
| العربية | `ar` |

可在设置菜单中切换语言。

## 许可证

MIT License
