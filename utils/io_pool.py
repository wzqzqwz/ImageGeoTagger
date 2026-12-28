"""全局共享的文件读写线程池。

约束（用户要求）：同一时刻整个程序最多只有 MAX_THREAD_WORKERS(6) 条工作线程
在执行读取/写入文件的任务。所有扫描、位置匹配、写入、批量编辑等线程池统一
复用同一个 ThreadPoolExecutor 实例，不再各自创建独立线程池；因此即使日期页、
地理页、编辑对话框同时运行，总读写线程数也不会叠加超过 6。

用法（与原 ``with ThreadPoolExecutor(...) as pool:`` 保持相同退出语义）::

    with io_pool() as pool:
        futs = {pool.submit(fn, x): x for x in items}
        for fut in as_completed(futs):
            ...

退出 ``with`` 块时等待本作用域提交的未完成任务结束（等价于原线程池
``shutdown(wait=True)``），但绝不关闭共享线程池，后续任务仍可继续提交。
"""

import atexit
import threading
from concurrent.futures import ThreadPoolExecutor, wait

from config import MAX_THREAD_WORKERS

_executor = None
_executor_lock = threading.Lock()
_shutting_down = False


class IoPoolShutdownError(RuntimeError):
    """程序退出阶段共享读写线程池已关闭，不能再提交新任务。"""


def is_io_pool_shutting_down():
    """进程退出阶段共享线程池已关闭/正在关闭时返回 True。"""
    return _shutting_down


def get_io_executor():
    """返回进程内唯一的读写线程池（最多 MAX_THREAD_WORKERS 条工作线程）。"""
    global _executor
    if _shutting_down:
        raise IoPoolShutdownError("io pool is shutting down")
    if _executor is None:
        with _executor_lock:
            if _shutting_down:
                raise IoPoolShutdownError("io pool is shutting down")
            if _executor is None:
                ex = ThreadPoolExecutor(
                    max_workers=MAX_THREAD_WORKERS,
                    thread_name_prefix='igt-io',
                )
                atexit.register(_shutdown)
                _executor = ex
    return _executor


def _shutdown():
    """进程退出时关闭共享线程池（不阻塞解释器退出）。"""
    global _executor, _shutting_down
    _shutting_down = True
    ex = _executor
    _executor = None
    if ex is not None:
        try:
            ex.shutdown(wait=False)
        except Exception:
            pass


class _IoPoolScope:
    """单次任务作用域：共享底层线程池，只跟踪本作用域提交的 future。"""

    def __init__(self, executor):
        self._executor = executor
        self._pending = set()
        self._lock = threading.Lock()

    def submit(self, fn, /, *args, **kwargs):
        if _shutting_down or getattr(self._executor, '_shutdown', False):
            raise IoPoolShutdownError("io pool is shutting down")
        try:
            fut = self._executor.submit(fn, *args, **kwargs)
        except RuntimeError as e:
            # 解释器退出阶段 concurrent.futures 全局关闭时，统一转为
            # 可识别异常，由调用方静默跳过而非记录 ERROR traceback
            if 'cannot schedule new futures' in str(e):
                raise IoPoolShutdownError(str(e)) from e
            raise
        with self._lock:
            self._pending.add(fut)
        fut.add_done_callback(self._discard)
        return fut

    def _discard(self, fut):
        with self._lock:
            self._pending.discard(fut)

    def wait(self):
        """等待本作用域已提交的未完成任务结束（不取消、不关闭共享池）。"""
        while True:
            with self._lock:
                pending = list(self._pending)
            if not pending:
                return
            wait(pending)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.wait()
        return False


def io_pool():
    """创建绑定到全局共享读写线程池的作用域。"""
    return _IoPoolScope(get_io_executor())
