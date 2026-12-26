"""全局读写线程数上限回归测试（读取/写入文件线程最大为 6）。

需求：程序中读取文件和写入文件的工作线程最多 6 条（全程序共享，不随
标签页/任务数量叠加）。
  - config.MAX_THREAD_WORKERS = 6
  - utils.exif_utils.EXIFTOOL_MAX_CONCURRENT = 6（与线程池 worker 数一致）
  - 全程序只有 utils/io_pool.py 可以创建 ThreadPoolExecutor；各读写位置
    统一通过 io_pool() 复用同一全局池
  - 运行时：多个作用域并发提交任务，总并发线程数仍 ≤ 6；退出 with 作用域
    会等待本次提交的未完成任务结束（保留原线程池 shutdown(wait=True) 语义）
"""
import os
import re
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

IO_FILES = (
    'services/media_scanner.py',
    'services/geo_processor.py',
    'ui/date_tab.py',
    'ui/dialogs.py',
    'utils/cleanup_utils.py',
)


def test_config_max_thread_workers_is_six():
    import config
    assert config.MAX_THREAD_WORKERS == 6


def test_exiftool_concurrency_matches_thread_limit():
    from utils import exif_utils
    assert exif_utils.EXIFTOOL_MAX_CONCURRENT == 6


def test_only_io_pool_module_creates_executor():
    """除 utils/io_pool.py 外全项目不得再自行创建 ThreadPoolExecutor。"""
    offenders = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in {
            '.git', 'dist', 'build', '__pycache__', '.pytest_cache',
            '.workbuddy', '.workbuddy-ai', 'exiftool',
        }]
        for name in files:
            if not name.endswith('.py') or name == os.path.basename(__file__):
                continue
            path = os.path.join(base, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, '/')
            if rel == 'utils/io_pool.py':
                continue
            with open(path, encoding='utf-8', errors='ignore') as f:
                src = f.read()
            if 'ThreadPoolExecutor(' in src:
                offenders.append(rel)
    assert offenders == []


def test_no_dynamic_cpu_based_worker_formulas_left():
    pattern = re.compile(r'min\(\s*(32|8)\s*,\s*\(os\.cpu_count\(\)')
    offenders = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in {
            '.git', 'dist', 'build', '__pycache__', '.pytest_cache',
            '.workbuddy', '.workbuddy-ai', 'exiftool',
        }]
        for name in files:
            if not name.endswith('.py') or name == os.path.basename(__file__):
                continue
            path = os.path.join(base, name)
            with open(path, encoding='utf-8', errors='ignore') as f:
                if pattern.search(f.read()):
                    offenders.append(os.path.relpath(path, ROOT))
    assert offenders == []


def test_read_write_sites_use_global_io_pool():
    for rel in IO_FILES:
        with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
            src = f.read()
        assert 'from utils.io_pool import io_pool' in src, rel
        assert 'io_pool()' in src, rel
        assert 'ThreadPoolExecutor' not in src, rel


def test_multiple_scopes_share_one_global_pool_with_cap_six():
    from utils.io_pool import io_pool, get_io_executor

    active = []
    lock = threading.Lock()
    peak = [0]
    threads = set()

    def task():
        with lock:
            active.append(1)
            peak[0] = max(peak[0], len(active))
            threads.add(threading.current_thread().name)
        time.sleep(0.15)
        with lock:
            active.pop()
        return True

    # 两个独立作用域同时提交任务，模拟日期页 + 地理页同时运行
    with io_pool() as p1, io_pool() as p2:
        assert p1._executor is p2._executor is get_io_executor()
        futs = [p1.submit(task) for _ in range(9)]
        futs += [p2.submit(task) for _ in range(9)]
        assert all(f.result(timeout=10) for f in futs)

    assert 2 <= peak[0] <= 6, f'峰值并发 {peak[0]} 应不超过 6'
    assert len(threads) <= 6, f'工作线程数 {len(threads)} 应不超过 6'


def test_scope_exit_waits_for_pending_tasks():
    from utils.io_pool import io_pool

    done = []
    with io_pool() as pool:
        for i in range(8):
            pool.submit(lambda n=i: (time.sleep(0.05), done.append(n)))
    # 退出 with 时所有已提交任务都应已完成（对齐原 shutdown(wait=True)）
    assert sorted(done) == list(range(8))


def test_global_pool_reused_across_scopes():
    from utils.io_pool import io_pool, get_io_executor

    first = get_io_executor()
    with io_pool() as p:
        p.submit(lambda: 1).result(timeout=5)
    assert get_io_executor() is first
    assert p._executor is first
