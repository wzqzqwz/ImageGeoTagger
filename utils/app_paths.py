"""程序数据目录统一解析

默认 ``~/.imagegeotagger``，可用环境变量 ``IMAGE_TAGGER_DATA_DIR`` 覆盖
（测试隔离或多实例并行时使用）。日志、写前备份缓存/台账、窗口/语言/RAW
写入方式偏好等共用同一目录，避免测试运行时读写用户真实主目录。
"""

import os

DATA_DIR_ENV = 'IMAGE_TAGGER_DATA_DIR'


def app_data_dir(create=False):
    """返回程序数据目录；create=True 时尽量创建（创建失败不抛出）。"""
    d = os.environ.get(DATA_DIR_ENV) or os.path.join(
        os.path.expanduser('~'), '.imagegeotagger')
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    return d
