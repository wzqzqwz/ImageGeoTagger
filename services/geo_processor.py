"""地理位置处理服务

核心功能：为没有 GPS 信息的文件自动匹配位置。
使用基于时间的迭代匹配算法，将文件的拍摄时间与已知的 GPS 参考点（
来自其他有 GPS 的文件和 GPX 轨迹数据）进行匹配。

核心算法：
  1. 将所有已知 GPS 位置按时间排序
  2. 对每个无 GPS 的文件，二分查找时间最接近的参考点
  3. 如果时间差在阈值内，分配该位置
  4. 迭代多轮，每轮新获得位置的文件可作为下一轮的参考点
"""

import os
import threading
import traceback
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    RAW_EXTENSIONS, VIDEO_EXTENSIONS, AUDIO_EXTENSIONS,
    DEFAULT_TIME_THRESHOLD_MINUTES, MAX_ITERATIONS,
)
from utils.exif_utils import (
    update_image_gps, update_raw_gps, update_video_gps, update_audio_gps,
    preflight_backup_writability, retry_pending_restores,
    has_pending_restore, RestorePendingError, WriteTimeoutError, format_write_error,
)
from utils.i18n import _
from utils.logging_utils import log_exc, log_warning
from utils.datetime_utils import to_local_naive


def _get_dt(obj):
    """从 MediaFileInfo (.dt) 或 GpsPoint (.timestamp) 获取 datetime"""
    return getattr(obj, 'dt', getattr(obj, 'timestamp', None))


def _to_local_naive(dt):
    """将任意 datetime 转为本地无时区 datetime，确保比较基准一致

    照片 EXIF 日期、GPX 时间等在数据引入时均已按"本地时间"存储，
    因此这里统一把带时区的值先转成本地时间再剥离 tzinfo，
    保证带偏移值（如视频 +08:00）与本地 naive 值在同一条时间线上比较。

    在"相机时区 == 本机时区"的假设下自洽；跨时区拍摄、回国后处理的
    场景会系统性偏移，需要 UI 层提供时区修正选项（当前未实现）。

    若 dt 已是 naive datetime，直接返回。

    实现委托 utils.datetime_utils.to_local_naive，与导出/GPX 侧归一化一致。
    """
    return to_local_naive(dt)


def process_location_info(a_list, b_list, gps_data,
                          threshold_minutes=DEFAULT_TIME_THRESHOLD_MINUTES,
                          max_iterations=MAX_ITERATIONS, progress_callback=None,
                          iteration_callback=None, log_callback=None,
                          lock=None, should_stop=None):
    """处理无 GPS 文件的位置信息

    通过时间匹配算法，为没有 GPS 坐标的文件分配位置。
    算法迭代多轮，每轮新匹配的文件可作为后续轮次的参考点。

    Args:
        a_list: 已有 GPS 数据的 MediaFileInfo 列表
        b_list: 没有 GPS 数据的 MediaFileInfo 列表
        gps_data: 来自 GPX 文件的 GpsPoint 列表
        threshold_minutes: 时间匹配阈值（分钟）
        max_iterations: 最大迭代轮数
        progress_callback: 进度回调函数(百分比, 已处理, 总数, 标签)
        iteration_callback: 迭代回调函数(当前轮次, 总轮次)
        log_callback: 日志回调函数(消息字符串)
        lock: 并发访问 a_list/b_list 的互斥锁

    Returns:
        tuple: (更新文件数, 最终 a_list, 最终 b_list)
    """
    if lock is None:
        lock = threading.Lock()

    def _stopping():
        """协作式停止检查（用户点击「停止」时置位）：返回 True 后不再启动新写入"""
        if should_stop is None:
            return False
        try:
            return bool(should_stop())
        except Exception:
            return False

    def _write_guarded(path, loc):
        # 已在池中执行但尚未开始写盘的后续任务在检查到停止后直接放弃，
        # 返回 False 让调用方按「跳过（非失败）」处理
        if _stopping():
            return False
        _update_file_location(path, loc)
        return True

    # 重置上次运行遗留的写入失败重试计数：一次临时故障不应耗尽
    # 后续运行的重试额度（_write_retries 存于文件对象上会跨运行累积）
    with lock:
        for img in b_list:
            if getattr(img, '_write_retries', 0):
                img._write_retries = 0
        preflight_paths = [
            getattr(img, 'path', None)
            for img in b_list
            if getattr(img, 'path', None)
            and getattr(img, 'dt', None) and img.dt != datetime.min
        ]

    # 批量写入前只做一次写前备份可写性预检：当程序目录/数据目录备份缓存
    # 与系统临时目录都不可写时一次性提示并中止（绝不回退到源文件所在目录），
    # 避免每个文件在备份阶段失败后反复重试(1/3)(2/3)(3/3)刷屏。
    # 只要备份缓存或系统临时目录有任一可用位置就继续正常处理。
    if preflight_paths:
        try:
            backup_ok, backup_msg = preflight_backup_writability(
                preflight_paths)
        except Exception:
            log_exc()
            backup_ok, backup_msg = True, ''
        if not backup_ok:
            if log_callback:
                try:
                    log_callback(backup_msg)
                except Exception:
                    log_exc()
            # 本批虽然因备份目录不可写而中止，上一批遗留的待恢复文件仍可能
            # 位于其它可写目录，必须给予一次批末恢复重试机会。
            try:
                retry_pending_restores(log_callback=log_callback)
            except Exception:
                log_exc()
            return 0, a_list, b_list

    updated_count = 0

    # 构建按时间排序的参考点列表（统一转为 UTC naive 再排序）
    # 参考点来自：已有 GPS 的文件 + GPX 轨迹点
    # 加锁快照：主线程的编辑/删除对话框会并发修改 app.a/app.b
    with lock:
        all_reference = list(a_list) + list(gps_data)
    sorted_ref = sorted(
        [x for x in all_reference if _get_dt(x) is not None],
        key=lambda x: _to_local_naive(_get_dt(x)) or datetime.min
    )

    iteration = 0
    updated_in_iteration = True

    # 创建线程池，在整个处理过程中复用
    max_workers = min(32, (os.cpu_count() or 4) * 2)
    match_pool = ThreadPoolExecutor(max_workers=max_workers)
    write_pool = ThreadPoolExecutor(max_workers=max_workers)

    try:
        # 迭代处理，直到没有文件可以匹配或达到最大迭代次数
        while iteration < max_iterations and updated_in_iteration and not _stopping():
            with lock:
                has_b = bool(b_list)
            if not has_b:
                break
            iteration += 1
            updated_in_iteration = False
            updated_files = []

            if iteration_callback:
                iteration_callback(iteration, max_iterations)

            # 只处理有日期信息的文件（没有日期无法进行时间匹配）
            # datetime.min（清空日期后的占位值）也视为无有效时间
            # 加锁快照迭代，避免与主线程列表修改产生 "list changed size during iteration"
            with lock:
                b_with_time = [img for img in b_list
                               if img.dt and img.dt != datetime.min]
            total = len(b_with_time)
            processed = 0

            futs = {}
            for img in b_with_time:
                futs[match_pool.submit(
                    _match_single_image, img, sorted_ref, threshold_minutes
                )] = img

            for fut in as_completed(futs):
                if _stopping():
                    # 用户已停止：不再消费/回调剩余匹配任务（池中已提交任务由
                    # finally 的 shutdown(wait=True) 安全收尾），未写入项留在 b_list
                    break
                try:
                    result = fut.result()
                except Exception:
                    # 匹配阶段真实异常：不应静默吞掉；若未提供日志回调则至少在控制台可查
                    log_exc()
                    if log_callback:
                        try:
                            log_callback(_("匹配异常: ") + repr(futs[fut]) + " - " + (traceback.format_exc(limit=1)))
                        except Exception:
                            log_exc()
                    result = None
                processed += 1
                try:
                    if progress_callback:
                        progress_callback(processed / total * 100, processed, total, _("比对进度"))
                except Exception:
                    log_exc()

                if result:
                    # result = (img, loc)；写盘成功前不修改 img 对象属性，
                    # 避免列表渲染读到预置坐标及对象与磁盘不一致
                    updated_files.append(result)
                    updated_in_iteration = True

            # 将本轮匹配到的文件写入实际的 GPS 数据
            if updated_files and not _stopping():
                write_total = len(updated_files)
                write_done = 0
                write_futs = {}
                for f, loc in updated_files:
                    write_futs[write_pool.submit(_write_guarded, f.path, loc)] = (f, loc)
                moved_files = []
                for wfut in as_completed(write_futs):
                    f, loc = write_futs[wfut]
                    succeeded = False
                    err_msg = ""
                    try:
                        wrote = wfut.result()
                        write_done += 1
                        if not wrote:
                            # 因用户停止而未写入的文件：保持 b_list 原状与未重试状态，
                            # 下次点击「处理位置信息」可继续处理（不再刷进度回调覆盖停止提示）
                            continue
                        moved_files.append((f, loc))
                        succeeded = True
                    except Exception as write_err:
                        write_done += 1
                        is_restore_pending = isinstance(
                            write_err, RestorePendingError) or \
                            bool(getattr(write_err, 'restore_pending', False))
                        is_timeout = isinstance(write_err, WriteTimeoutError) or \
                            bool(getattr(write_err, 'is_timeout', False))
                        # 结果区只显示可读原因（不含绝对路径/Errno/ExifTool 原文），
                        # 完整异常写入 imagegeotagger.log 便于排障
                        err_msg = format_write_error(write_err, f.path)
                        if not is_restore_pending:
                            try:
                                log_warning(
                                    f"写入位置失败: {f.path} - "
                                    f"{type(write_err).__name__}: {write_err}")
                            except Exception:
                                log_exc()
                        if is_restore_pending:
                            # 原文件待延迟恢复：本批不再重复写入同一文件
                            # （避免在未恢复的文件上重复写入/反复报告失败），
                            # 本批其它文件处理完后统一重试恢复
                            f._write_retries = 3
                            f._restore_pending = True
                        elif is_timeout:
                            # 网络盘/慢盘超时不得跨迭代重放，避免 3 轮放大。
                            f._write_retries = 3
                        else:
                            retries = getattr(f, '_write_retries', 0) + 1
                            f._write_retries = retries
                    # 回调无论成功失败都要执行，但回调异常绝不能干扰业务结果判定
                    try:
                        if log_callback:
                            # 写盘成功后才输出"已更新"日志，避免先报成功再报失败
                            if succeeded:
                                log_callback(
                                    _("已更新: ") + f"{f.filename} - "
                                    + _("位置: ") + f"({loc['latitude']:.8f}, {loc['longitude']:.8f})"
                                )
                            elif is_restore_pending or is_timeout:
                                log_callback(
                                    _("写入失败") + ": " + f"{f.filename} - " + err_msg
                                )
                            else:
                                log_callback(
                                    _("写入失败") + f"({retries}/3): {f.filename} - {err_msg}"
                                )
                    except Exception:
                        log_exc()
                    try:
                        if progress_callback:
                            progress_callback(write_done / write_total * 100, write_done, write_total, _("写入进度"))
                    except Exception:
                        # 与匹配阶段一致：回调异常只记日志，不能中断收尾流程
                        # （否则 moved_files 的列表迁移/统计被跳过，磁盘已写而 UI 状态失真）
                        log_exc()
                if moved_files:
                    # 批量移动分类：O(n) 重建列表，避免锁内逐文件 in/remove 的 O(n²)
                    with lock:
                        ids_in_b = {id(x) for x in b_list}
                        to_move = [(f, loc) for f, loc in moved_files if id(f) in ids_in_b]
                        if to_move:
                            rset = {id(f) for f, _ in to_move}
                            b_list[:] = [x for x in b_list if id(x) not in rset]
                            a_list.extend(f for f, _ in to_move)
                            # 只在文件确实移入 a_list 时计数，与 UI 列表状态一致，
                            # 避免处理期间被编辑对话框移出列表的文件造成统计虚高
                            updated_count += len(to_move)
                        # 写盘成功即回填坐标（含处理期间被移出 b_list 的文件），
                        # 保证对象与磁盘实际状态一致且主线程渲染无撕裂读
                        for f, loc in moved_files:
                            f.latitude = loc['latitude']
                            f.longitude = loc['longitude']
                            f.altitude = loc['altitude']

            # 重新构建排序参考列表（包含本轮新匹配的文件，统一时区后再排序）
            with lock:
                all_reference = list(a_list) + list(gps_data)
            sorted_ref = sorted(
                [x for x in all_reference if _get_dt(x) is not None],
                key=lambda x: _to_local_naive(_get_dt(x)) or datetime.min
            )
    finally:
        # wait=True 确保所有已提交的写文件任务完成后再返回，
        # 避免窗口关闭时写入被截断导致文件损坏
        try:
            match_pool.shutdown(wait=True)
            write_pool.shutdown(wait=True)
        except Exception:
            log_exc()

    # 本批其它所有文件处理完成（所有写入任务已结束）后，统一重试恢复
    # 写入失败且自动恢复失败的文件（备份受保护，恢复成功才清理）。
    try:
        retry_pending_restores(log_callback=log_callback)
    except Exception:
        log_exc()

    # 最终按时间排序两个列表（统一时区后再排序）
    with lock:
        a_list.sort(key=lambda x: _to_local_naive(x.dt) if x.dt else datetime.min)
        b_list.sort(key=lambda x: _to_local_naive(x.dt) if x.dt else datetime.min)

    return updated_count, a_list, b_list


def _match_single_image(img_info, sorted_ref, threshold_minutes, max_retries=3):
    """匹配单个文件到最近的 GPS 参考点

    如果找到时间差在阈值内的参考点，返回 (img_info, 位置字典)；
    匹配成功后不修改 img_info 对象属性，由调用方在写盘成功后再写入，
    避免对象与磁盘不一致及主线程渲染的撕裂读。
    写入失败的文件会重试最多 max_retries 次。

    Args:
        img_info: 要匹配的 MediaFileInfo 对象
        sorted_ref: 按时间排序的参考点列表
        threshold_minutes: 时间差阈值（分钟）
        max_retries: 写入失败最大重试次数（默认 3）

    Returns:
        匹配成功返回 (MediaFileInfo, dict)，否则返回 None
    """
    if img_info.dt is None or img_info.dt == datetime.min:
        return None

    # 该文件写入失败后原文件恢复失败、正等待延迟重试恢复：本批不再重复写入，
    # 待其它文件全部处理完后统一恢复（避免在未恢复的文件上继续写入）
    if has_pending_restore(getattr(img_info, 'path', None)):
        return None

    # 写入失败次数已达上限，不再重试
    retries = getattr(img_info, '_write_retries', 0)
    if retries >= max_retries:
        return None

    closest = _find_closest_by_time(img_info.dt, sorted_ref, threshold_minutes)
    if closest:
        return img_info, {
            'latitude': closest.latitude,
            'longitude': closest.longitude,
            'altitude': closest.altitude,
        }
    return None


def _find_closest_by_time(target_time, sorted_ref, threshold_minutes):
    """通过二分查找找到时间最接近的参考点

    算法：
      1. 先用二分查找定位到最接近的索引位置
      2. 然后向两边扩展，找到真正最接近的点
      3. 如果时间差超过阈值，返回 None

    Args:
        target_time: 目标时间
        sorted_ref: 按时间排序的参考点列表
        threshold_minutes: 最大时间差（分钟）

    Returns:
        最接近的参考点，或 None（如果没有在阈值内的点）
    """
    if not sorted_ref:
        return None

    dt = timedelta(minutes=threshold_minutes)
    left, right = 0, len(sorted_ref) - 1
    best = None
    best_diff = dt
    best_idx = -1

    # 统一转为本地 naive 再比较，避免时区感知 datetime 与 naive datetime 比较出错
    target_time = _to_local_naive(target_time)

    # 二分查找：找到时间最接近 target_time 的参考点
    while left <= right:
        mid = (left + right) // 2
        ref_dt = _get_dt(sorted_ref[mid])
        if ref_dt is None:
            left = mid + 1
            continue
        ref_dt = _to_local_naive(ref_dt)
        diff = abs(ref_dt - target_time)

        # 用 <= 确保时间差恰好等于阈值的点也能被匹配（边界情况）
        if diff <= best_diff:
            best_diff = diff
            best = sorted_ref[mid]
            best_idx = mid

        if ref_dt < target_time:
            left = mid + 1
        else:
            right = mid - 1

    # best 为 None 表示二分查找路径上没有任何时间差在阈值内的参考点
    # （best_diff 初始即阈值 dt，仅在 diff <= dt 时更新，故无需再判 best_diff > dt）
    if best is None:
        return None

    # 从最佳匹配点向左右两边扩展搜索
    # 因为时间排序是连续的，相邻的点可能时间差更小
    l, r = best_idx - 1, best_idx + 1
    while l >= 0:
        ref_dt = _get_dt(sorted_ref[l])
        if ref_dt is None:
            l -= 1
            continue
        ref_dt = _to_local_naive(ref_dt)
        diff = abs(ref_dt - target_time)
        if diff <= best_diff:
            best_diff = diff
            best = sorted_ref[l]
        elif diff > best_diff:
            break
        l -= 1

    while r < len(sorted_ref):
        ref_dt = _get_dt(sorted_ref[r])
        if ref_dt is None:
            r += 1
            continue
        ref_dt = _to_local_naive(ref_dt)
        diff = abs(ref_dt - target_time)
        if diff <= best_diff:
            best_diff = diff
            best = sorted_ref[r]
        elif diff > best_diff:
            break
        r += 1

    return best


def _update_file_location(file_path, location_info):
    """根据文件类型将位置信息写入文件

    根据文件扩展名自动选择对应的 GPS 写入方法。

    Args:
        file_path: 文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    ext = os.path.splitext(file_path)[1].lower()

    if ext in RAW_EXTENSIONS:
        update_raw_gps(file_path, location_info)
    elif ext in VIDEO_EXTENSIONS:
        update_video_gps(file_path, location_info)
    elif ext in AUDIO_EXTENSIONS:
        update_audio_gps(file_path, location_info)
    else:
        update_image_gps(file_path, location_info)


def find_files_with_same_location(app, target_lat, target_lon, target_alt,
                                   tolerance=1e-6, alt_tolerance=1.0):
    """查找所有与目标位置相同的文件

    用于批量编辑时，找出所有与当前编辑文件位置相同的文件。

    Args:
        app: 主应用对象（包含 a 和 b 列表）
        target_lat: 目标纬度
        target_lon: 目标经度
        target_alt: 目标高度（可选）
        tolerance: 经纬度比较容差（度，默认 1e-6 度 ≈ 0.11 米）
        alt_tolerance: 高度比较容差（米，默认 1.0 米）。高度单位为米，
            不能沿用经纬度的 1e-6 容差（等价于要求高度完全相等，过严）

    Returns:
        list: 位置匹配的文件列表
    """
    matches = []
    with app.lock:
        all_files = list(app.a) + list(app.b)
    for f in all_files:
        lat = f.latitude if hasattr(f, 'latitude') else None
        lon = f.longitude if hasattr(f, 'longitude') else None
        alt = f.altitude if hasattr(f, 'altitude') else None
        if lat is not None and lon is not None:
            if abs(lat - target_lat) < tolerance and abs(lon - target_lon) < tolerance:
                # 高度语义：目标无高度=不参与比较；目标有高度时
                # 无高度文件（None）视为不相等，避免误匹配
                if target_alt is None:
                    matches.append(f)
                elif alt is not None and abs(alt - target_alt) < alt_tolerance:
                    matches.append(f)
    return matches
