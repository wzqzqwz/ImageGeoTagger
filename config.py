"""配置常量和文件类型定义

本模块定义了所有支持的媒体文件扩展名、日期解析模式、
默认参数以及各种服务的 URL 等全局常量。
"""

# 支持的图像文件扩展名（用于 EXIF 读取/写入）
# 包含常见格式和各大相机厂商的 RAW 格式
IMAGE_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.tiff', '.tif', '.bmp', '.gif', '.webp',
    '.heic', '.heif', '.jxl',
    '.nef', '.cr2', '.cr3', '.arw', '.dng', '.orf',
    '.rw2', '.pef', '.srw', '.raf', '.x3f', '.mrw', '.erf', '.kdc',
    '.dcr', '.raw', '.srf', '.sr2', '.mef', '.mos', '.fff', '.iiq',
    '.nrw', '.cap', '.3fr', '.r3d', '.bay', '.tga', '.exr', '.hdr',
}

# RAW 文件扩展名（需要 ExifTool 第三方工具处理）
# RAW 文件通常不包含标准 EXIF，需要通过 ExifTool 读写元数据
RAW_EXTENSIONS = {
    '.nef', '.cr2', '.cr3', '.arw', '.orf', '.rw2', '.dng', '.pef',
    '.srw', '.raf', '.x3f', '.sr2', '.mef', '.mrw', '.kdc', '.dcr',
    '.erf', '.3fr', '.fff', '.mos', '.iiq', '.nrw', '.r3d', '.raw',
    '.bay', '.srf', '.cap',
}

# 支持的视频文件扩展名
# 视频文件同样通过 ExifTool 进行元数据读写
VIDEO_EXTENSIONS = {
    '.mov', '.mp4', '.avi', '.mkv', '.wmv', '.flv', '.webm', '.m4v',
    '.3gp', '.3g2', '.asf', '.rm', '.rmvb', '.vob', '.ogv', '.mts',
    '.m2ts', '.ts',
}

# 支持的音频文件扩展名
# 通过 ExifTool 写入 XMP 标签来存储元数据
AUDIO_EXTENSIONS = {
    '.mp3', '.wav', '.flac', '.aac', '.ogg', '.wma', '.m4a', '.m4b',
    '.m4r', '.aiff', '.au', '.ra',
}

# 所有媒体文件扩展名的合集（用于日期页/媒体工具扫描过滤）
ALL_MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

# 地理位置处理页扫描/处理的扩展名：仅图像文件（不包含音频、视频）
GEO_SCAN_EXTENSIONS = IMAGE_EXTENSIONS

# 扫描结果文件扩展名（地理位置处理页「导出结果」中的「扫描结果」格式，
# 保存「提取图像信息」的结果；再次导入可跳过重复扫描）
SCAN_RESULT_EXTENSION = '.igtscan'

# 可直接用 piexif 库写入 EXIF 的图像扩展名。
# piexif 的 insert() 只支持 JPEG/WebP，对 TIFF/PNG 会抛 InvalidImageDataError；
# 且无 EXIF 的 WebP 在 piexif.load() 阶段就会抛 ValueError，无法作为统一入口。
# 因此这里只列 JPEG，其余图像格式（PNG/TIFF/WebP/HEIC/GIF/BMP 等）写入时
# 直接走 ExifTool，避免每次写入先失败一次再回退（既刷 ERROR traceback 日志，
# 又多一次同目录临时文件复制）。
PIE_SUPPORTED_EXTENSIONS = {'.jpg', '.jpeg'}

# exifread 3.5.x 实际能解析的图像格式（JPEG / PNG / WebP / HEIC / JPEG XL 与
# TIFF 系 RAW）。对不在此集合的格式（GIF / BMP / TGA / EXR / HDR、CR3 / RAF /
# X3F、MRW / R3D（非 TIFF 容器，ExifTool 兜底）、音频、视频等）调用 exifread
# 只会让它向日志处理器打印 "File format not recognized."（每个文件一条）
# 并且拿不到任何标签，因此读取路径必须先按此集合过滤，再由 PIL / ExifTool /
# QuickTime 兜底。此集合必须是 IMAGE_EXTENSIONS 的子集（仅图像会进 exifread
# 读取链路），无对应读写工具的扩展名（如 .rsd）不应列入。
EXIFREAD_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.jxl',
    '.tif', '.tiff',
    # TIFF 系 RAW
    '.nef', '.cr2', '.arw', '.dng', '.orf', '.rw2', '.pef', '.srw',
    '.kdc', '.dcr', '.erf', '.mef', '.mos', '.iiq', '.nrw',
    '.fff', '.sr2', '.srf', '.cap', '.raw', '.3fr', '.bay',
}

# 无标准 EXIF 容器（或 EXIF 不被 exifread 支持）的图像格式：扫描回读需用
# ExifTool 读取 EXIF:/XMP:/Composite: GPS 键（exifread 与 Pillow 都读不到）。
# 注意此集合是「读取兜底集合」而非「可写集合」：其中只有 GIF 可经 ExifTool
# 写入（元数据落入 XMP-exif）；BMP/TGA/EXR/HDR 不被 ExifTool 13.x 支持写入
# （会明确报「暂不支持写入 .EXT 文件格式」），列入仅为扫描时读取外部工具
# 已写入的 GPS。
EXIFTOOL_XMP_GPS_EXTENSIONS = {'.gif', '.bmp', '.tga', '.exr', '.hdr'}

# Pillow 无法识别的图像格式（同样不在 EXIFREAD_EXTENSIONS 中：CR3/RAF/X3F
# 与 MRW/EXR/HDR）：extract_pil_gps 对这类扩展名直接返回空，避免每个文件
# Image.open 抛 UnidentifiedImageError 刷 ERROR traceback 日志；这些格式的
# 日期/GPS 由 ExifTool 路径兜底。
PIL_UNSUPPORTED_EXTENSIONS = {'.cr3', '.raf', '.x3f', '.mrw', '.exr', '.hdr'}

# Date-time patterns for filename parsing
# WARNING: Patterns without 4-digit year (e.g. YYMMDD) are ambiguous with DDMMYY.
# Year-first patterns are placed first to take priority. If you encounter date
# misparses, consider reordering or constraining with separators.
DATETIME_PATTERNS = [
    # 年在前（优先级高，避免歧义）
    # 使用 (?<!\d) 和 (?!\d) 单词边界防止嵌入长数字串中误匹配
    r'(?<!\d)(\d{4})-(\d{2})-(\d{2})[_\s](\d{2})-(\d{2})-(\d{2})(?!\d)',
    r'(?<!\d)(\d{4})-(\d{2})-(\d{2})[_\s](\d{2}):(\d{2}):(\d{2})(?!\d)',
    r'(?<!\d)(\d{4})(\d{2})(\d{2})[_\s](\d{2})(\d{2})(\d{2})(?!\d)',
    # 截图类命名（Screenshot_20240115-103000）：日期与时间之间为连字符
    r'(?<!\d)(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?!\d)',
    r'(?<!\d)(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?!\d)',
    # 时间在前（无分隔符时无法与年优先区分，要求显式分隔符）
    # 必须位于纯日期模式之前，否则日期部分会被先行匹配导致时间静默丢失
    r'(?<!\d)(\d{2})-(\d{2})-(\d{2})[_\s](\d{4})-(\d{2})-(\d{2})(?!\d)',
    r'(?<!\d)(\d{2})(\d{2})(\d{2})[_\s](\d{4})(\d{2})(\d{2})(?!\d)',
    r'(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)',
    r'(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)',
]

# RAW 文件 GPS 写入策略
# True（默认）：GPS 写入同名 XMP sidecar 文件，RAW 本体不修改，
#   相机固件必能读回（改写 RAW 会导致部分相机报"无法显示此文件"）。
# False：直接改写 RAW 本体（旧行为），可能使相机无法读取该文件。
RAW_XMP_SIDECAR = True

# 默认设置
DEFAULT_TIME_THRESHOLD_MINUTES = 30  # 时间匹配阈值（分钟），用于 GPS 轨迹点与文件拍摄时间的匹配
MAX_ITERATIONS = 10  # 位置信息处理的最大迭代次数
DEFAULT_DRY_RUN = True  # 默认启用试运行模式，只预览不实际修改
DEFAULT_RECURSIVE = True  # 默认递归扫描子目录
DEFAULT_SKIP_EXISTING = True  # 默认跳过已有 EXIF 日期的文件

# 全局最大并发线程数（所有线程池 worker 上限）
# 扫描、日期处理、地理处理、批量编辑等所有 ThreadPoolExecutor 统一使用该值，
# 不再按 CPU 核数动态放大，避免多核机器上同时开启过多线程把磁盘/NAS 带宽打满。
MAX_THREAD_WORKERS = 6

# ExifTool 搜索路径（Windows 系统）
# ExifTool 是一个功能强大的元数据读写工具，用于处理 RAW/视频等文件
# 如果用户在自定义位置安装了 ExifTool，可在此处添加搜索路径
WINDOWS_EXIFTOOL_PATHS = [
    r"C:\Program Files\ExifTool",
    r"C:\Program Files (x86)\ExifTool",
    r"C:\Tools\ExifTool",
    r"C:\exiftool",
]

# ExifTool 搜索路径（macOS/Linux 系统）
UNIX_EXIFTOOL_PATHS = [
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/usr/bin",
    "/opt/exiftool",
    "/Applications/ExifTool",
]

# 地图服务 URL（用于在地图中显示拍摄位置）
# 支持高德地图、百度地图、腾讯地图和苹果地图
# {lat} 和 {lon} 在调用时会被实际经纬度替换（注意坐标系：
# 高德/腾讯/苹果使用 GCJ-02，百度使用 BD-09，由 utils.coord_utils 转换）
AMAP_URL = "https://uri.amap.com/marker?position={lon},{lat}&name={name}&src=myapp&coordinate=gaode&callnative=0"
BMAP_URL = "https://api.map.baidu.com/marker?location={lat},{lon}&title={name}&content={name}&output=html"
TMAP_URL = "https://apis.map.qq.com/uri/v1/marker?marker=coord:{lat},{lon};title:{name};addr:{name}"
# Apple 统一 Maps URL：/place?coordinate=...&name=... 可在地点卡上显示自定义名称（文件名）
APPLE_MAPS_URL = "https://maps.apple.com/place?coordinate={lat},{lon}&name={name}"
