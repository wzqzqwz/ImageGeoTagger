"""第七十七轮审核确认问题的回归测试（A77-1～A77-4、O77-1/O77-2/O77-4）

跨平台测试约束：
- 不修改全局 ``os.name``（避免污染 pathlib/tempfile），模拟 Windows 模块属性时
  使用 ``monkeypatch.setattr(module, 'os', proxy)`` 或 ``os.sep`` 替身对象；
- 不触发真实 messagebox / NSOpenPanel（mock custom_msgbox / filedialog）；
- A77-1 的 Windows Py3.13 ``isabs`` 规则显式写成固定语义（盘符或 UNC 才算绝对路径），
  保证 Python 3.9 与 3.13 CI 结果一致。
"""

import os
import types
import unicodedata
from pathlib import Path

import pytest

import ui.native_dialog as nd
import ui.dialogs as dialogs_mod
import utils.exif_utils as eu
import utils.recycle_bin as rb
from services import scan_result_service as srs
from utils import i18n

ROOT = Path(__file__).resolve().parent.parent


def _py313_win_isabs(p):
    """固定模拟 Python 3.13 ntpath.isabs 规则（与 CI Python 3.9/3.13 无关）"""
    s = str(p).replace('/', '\\')
    return s.startswith('\\\\') or (len(s) >= 3 and s[1] == ':' and s[2] == '\\')


class _HostOsProxy:
    """委托宿主真实 os 属性，仅覆盖 sep / path.isabs 模拟 Windows Py3.13 宿主。

    保留宿主真实 isdir / listdir / join / abspath，使候选目录匹配走真实临时目录；
    只有通用分支第 856 行的 isabs 变成 Windows Py3.13 规则，从而复现线上失败。
    """

    sep = '\\'

    def __init__(self):
        self.path = self._PathProxy()

    class _PathProxy:
        def __getattr__(self, name):
            return getattr(os.path, name)

        def isabs(self, p):
            return _py313_win_isabs(p)

    def __getattr__(self, name):
        return getattr(os, name)


class _ListdirOsProxy:
    """仅替换模块内 ``os.listdir``，不 patch 全局 os 模块（避免影响其他测试）。"""

    def __init__(self, names):
        self._names = list(names)

    def __getattr__(self, name):
        return getattr(os, name)

    def listdir(self, _path):
        return list(self._names)


# ---------------------------------------------------------------------------
# A77-1：Windows 宿主导入 POSIX 路径 .igtscan 的路径重定位与 stale 警告
# ---------------------------------------------------------------------------

def test_a77_1_win_host_relocates_posix_records_to_sibling_dir(monkeypatch, tmp_path):
    # 候选新目录即 .igtscan 所在目录：内含 a.jpg 与 sub/b.jpg
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'a.jpg').write_bytes(b'x')
    (tmp_path / 'sub' / 'b.jpg').write_bytes(b'x')
    scan = str(tmp_path / 'scan.igtscan')
    src = '/Users/alice/Pictures/Trip'
    p1 = src + '/a.jpg'
    p2 = src + '/SUB/B.JPG'          # 大小写与真实磁盘不同，应由 listdir 回填
    p3 = src + '/missing.jpg'        # 属于 src 但候选目录没有 -> 计 stale
    p4 = '/other/unrelated/c.jpg'    # 不在 src 下（跨来源）-> 不计 stale
    paths = [p1, p2, p3, p4]

    monkeypatch.setattr(srs, 'os', _HostOsProxy())
    out, info = srs.relocate_scan_result_paths(paths, src, scan)

    assert out[0] == os.path.join(str(tmp_path), 'a.jpg')
    assert out[1] == os.path.join(str(tmp_path), 'sub', 'b.jpg')
    assert out[2] == p3
    assert out[3] == p4
    assert info['rebased_count'] == 2
    assert info['stale_count'] == 1
    notice = srs.format_relocation_notice(info)
    assert i18n._(
        '注意：原扫描文件夹不存在，仍有 {0} 条记录沿用原路径，写入前请确认目录是否正确'
    ).format(1) in notice


def test_a77_1_win_host_unrelocatable_posix_records_emit_stale_warning(
        monkeypatch, tmp_path):
    # .igtscan 旁没有任何同名照片 -> 绝不静默返回 stale_count=0
    scan = str(tmp_path / 'scan.igtscan')
    src = '/Users/alice/Pictures/Trip'
    paths = [src + '/a.jpg', src + '/sub/b.jpg']

    monkeypatch.setattr(srs, 'os', _HostOsProxy())
    out, info = srs.relocate_scan_result_paths(paths, src, scan)
    assert out == paths
    assert info['rebased_count'] == 0
    assert info['stale_count'] == 2
    notice = srs.format_relocation_notice(info)
    assert notice.strip() != ''
    assert '2' in notice


def test_a77_1_win_host_py313_ntpath_isabs_premise():
    # 固定语义替身确实拒绝 POSIX 路径（与 Python 3.13 实际行为一致）
    assert _py313_win_isabs('/Users/alice/a.jpg') is False
    assert _py313_win_isabs('C:\\Photos\\a.jpg') is True


# ---------------------------------------------------------------------------
# A77-2：移至回收站失败原因分类（Windows 错误码、macOS NSError、英文关键词）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('code,expected_key,expected_errno_name', [
    (5, '没有写入权限', 'EACCES'),
    (120, '没有写入权限', 'EACCES'),          # DE_ACCESSDENIEDSRC (0x78)
    (32, '文件正被其他程序占用，请关闭后重试', 'EBUSY'),
    (33, '文件正被其他程序占用，请关闭后重试', 'EBUSY'),
    (112, '磁盘空间不足', 'ENOSPC'),
])
def test_a77_2_windows_shell_error_code_mapped_to_readable_reason(
        code, expected_key, expected_errno_name):
    import errno
    err_str = i18n._('错误码: ') + str(code)
    exc = dialogs_mod._coerce_failure_error(err_str)
    # 锁定异常类型与 .errno：Windows 下 OSError(int, str) 位置参数可能被按 winerror 重解释
    assert exc.errno == getattr(errno, expected_errno_name)
    if expected_errno_name == 'EACCES':
        assert isinstance(exc, PermissionError)
    reason = dialogs_mod.format_write_error(exc, '/tmp/a.jpg')
    assert reason == i18n._(expected_key)
    assert str(code) not in reason


@pytest.mark.parametrize('code', [2, 3, 124, 999])
def test_a77_2_windows_shell_unmapped_code_never_leaks_raw_code_text(code):
    err_str = i18n._('错误码: ') + str(code)
    reason = dialogs_mod.format_write_error(
        dialogs_mod._coerce_failure_error(err_str), '/tmp/a.jpg')
    assert reason != err_str
    assert '错误码' not in reason and 'Error code' not in reason
    # 未识别码不能直接归为「文件不存在」去触发永久删除询问，走通用失败兜底
    assert reason == i18n._('写入失败（详情见日志）')


def test_a77_2_shell_error_code_mapping_in_english_lang():
    i18n.load_lang('en')
    try:
        err_str = i18n._('错误码: ') + '5'
        reason = dialogs_mod.format_write_error(
            dialogs_mod._coerce_failure_error(err_str), 'C:\\a.jpg')
        assert reason == i18n._('没有写入权限')
        unknown = dialogs_mod.format_write_error(
            dialogs_mod._coerce_failure_error(i18n._('错误码: ') + '124'), 'C:\\a.jpg')
        assert unknown == i18n._('写入失败（详情见日志）')
    finally:
        i18n.load_lang('zh')


class _FakeNSError:
    def __init__(self, code, desc):
        self._code = code
        self._desc = desc

    def code(self):
        return self._code

    def localizedDescription(self):
        return self._desc


def _fake_nserror_manager(code):
    fake_err = _FakeNSError(
        code,
        'The file couldn’t be moved to the Trash because you don’t have permission to access it.')

    class _FM:
        def trashItemAtURL_resultingItemURL_error_(self, url, _out, _err):
            return False, None, fake_err

    fm = _FM()
    fake_foundation = types.ModuleType('Foundation')
    fake_foundation.NSFileManager = types.SimpleNamespace(
        defaultManager=lambda: fm)
    fake_foundation.NSURL = types.SimpleNamespace(
        fileURLWithPath_=lambda p: p)
    return fake_foundation


def test_a77_2_macos_nserror_permission_513_mapped(tmp_path, monkeypatch):
    f = tmp_path / '照片.jpg'
    f.write_bytes(b'x')
    monkeypatch.setattr(rb.platform, 'system', lambda: 'Darwin')
    monkeypatch.setitem(sys_modules(), 'Foundation',
                        _fake_nserror_manager(513))
    ok, failed = rb._macos_trash([str(f)])
    assert ok == 0 and len(failed) == 1
    assert failed[0][1] == i18n._('没有写入权限')
    assert 'permission' not in failed[0][1].lower()


def test_a77_2_macos_nserror_unknown_code_returns_short_localized_not_english(
        tmp_path, monkeypatch):
    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x')
    monkeypatch.setattr(rb.platform, 'system', lambda: 'Darwin')
    monkeypatch.setitem(sys_modules(), 'Foundation',
                        _fake_nserror_manager(-50))
    ok, failed = rb._macos_trash([str(f)])
    assert ok == 0 and len(failed) == 1
    assert failed[0][1] != ''
    assert not any('A' <= ch <= 'z' for ch in failed[0][1]) or i18n.get_language() != 'zh'
    if i18n.get_language() == 'zh':
        # 中文环境下兜底文案不得含拉丁英文字母（直出的英文长句必含大量字母）
        assert not any(ch.isascii() and ch.isalpha() for ch in failed[0][1])


def sys_modules():
    import sys
    return sys.modules


# ---------------------------------------------------------------------------
# A77-3：非 macOS ask_path 支持选择 .igtscan 文件（文件 / 目录 / 取消三态）
# ---------------------------------------------------------------------------

def test_a77_3_non_macos_ask_path_can_choose_scan_file(monkeypatch):
    monkeypatch.setattr(nd.sys, 'platform', 'win32')
    import tkinter.filedialog as fd

    monkeypatch.setattr(nd, 'custom_msgbox', types.SimpleNamespace(
        askthree_labels=lambda *a, **kw: 'yes'), raising=False)
    calls = {}

    def fake_open(**kw):
        calls['open'] = kw
        return 'D:/photos/scan.igtscan'

    def fake_dir(**kw):
        calls['dir'] = kw
        return 'D:/dir'

    monkeypatch.setattr(fd, 'askopenfilename', fake_open)
    monkeypatch.setattr(fd, 'askdirectory', fake_dir)

    result = nd.ask_path(parent='root', initialdir='D:/photos',
                         title='选择文件夹或扫描结果文件',
                         file_extensions=['.igtscan'])
    assert result == 'D:/photos/scan.igtscan'
    assert 'dir' not in calls
    assert calls['open']['initialdir'] == 'D:/photos'
    patterns = [pat for _lbl, pat in calls['open'].get('filetypes', ())]
    assert '*.igtscan' in patterns


def test_a77_3_non_macos_ask_path_dir_and_cancel_branches(monkeypatch):
    monkeypatch.setattr(nd.sys, 'platform', 'linux')
    import tkinter.filedialog as fd

    calls = {'open': 0, 'dir': 0}
    monkeypatch.setattr(
        fd, 'askopenfilename',
        lambda **kw: calls.__setitem__('open', calls['open'] + 1) or '/f.igtscan')
    monkeypatch.setattr(
        fd, 'askdirectory',
        lambda **kw: calls.__setitem__('dir', calls['dir'] + 1) or '/chosen_dir')

    # 选择文件夹分支
    monkeypatch.setattr(nd, 'custom_msgbox', types.SimpleNamespace(
        askthree_labels=lambda *a, **kw: 'no'), raising=False)
    assert nd.ask_path(initialdir='/d', title='选择文件夹或扫描结果文件',
                       file_extensions=['.igtscan']) == '/chosen_dir'
    assert calls == {'open': 0, 'dir': 1}

    # 取消分支：不弹任何后续对话框
    monkeypatch.setattr(nd, 'custom_msgbox', types.SimpleNamespace(
        askthree_labels=lambda *a, **kw: 'cancel'), raising=False)
    assert nd.ask_path(initialdir='/d', title='t',
                       file_extensions=['.igtscan']) == ''
    assert calls == {'open': 0, 'dir': 1}

    # 未指定 file_extensions（纯选目录）：不弹类型询问框
    monkeypatch.setattr(nd, 'custom_msgbox', types.SimpleNamespace(
        askthree_labels=lambda **kw: (_ for _ in ()).throw(
            AssertionError('pure directory browse must not prompt type'))), raising=False)
    assert nd.ask_path(title='选择文件夹') == '/chosen_dir'


def test_a77_3_askthree_labels_dialog_semantics_unit(monkeypatch):
    """custom_msgbox.askthree_labels 对对话框返回值的三态映射（不弹真实窗口）"""
    from ui import custom_msgbox as cm

    class _FakeDlg:
        next_result = 'yes'
        def __init__(self, *a, **kw):
            self.result = _FakeDlg.next_result

    monkeypatch.setattr(cm, '_MessageBoxDialog', _FakeDlg)
    fn = getattr(cm, 'askthree_labels', None)
    assert callable(fn), 'custom_msgbox 需提供 askthree_labels 三态按钮对话框'
    assert fn('t', 'm', '扫描结果', '选择文件夹', cancel_label='取消') in ('yes', 'no', 'cancel')


# ---------------------------------------------------------------------------
# A77-4：_per_file_lock 在 Windows 下对大小写变体路径返回同一把锁
# ---------------------------------------------------------------------------

class _OsNameProxy:
    def __init__(self, name):
        self.name = name
        if name == 'nt':
            self.path = types.SimpleNamespace(
                abspath=lambda p: p.replace('/', '\\'),
                normcase=lambda p: p.lower().replace('/', '\\'))
        else:
            self.path = types.SimpleNamespace(
                abspath=lambda p: p, normcase=lambda p: p)

    def __getattr__(self, k):
        return getattr(os, k)


def test_a77_4_per_file_lock_normcase_on_windows(monkeypatch):
    monkeypatch.setattr(eu, 'os', _OsNameProxy('nt'))
    l1 = eu._per_file_lock('C:\\Photos\\IMG_1.JPG')
    l2 = eu._per_file_lock('c:\\photos\\img_1.jpg')
    assert l1 is l2


def test_a77_4_per_file_lock_posix_case_distinct(monkeypatch):
    monkeypatch.setattr(eu, 'os', _OsNameProxy('posix'))
    l1 = eu._per_file_lock('/data/IMG_1.JPG')
    l2 = eu._per_file_lock('/data/img_1.jpg')
    assert l1 is not l2


# ---------------------------------------------------------------------------
# O77-1 / O77-2：打包与 CI 门禁观察项
# ---------------------------------------------------------------------------

def test_o77_1_spec_upx_disabled_by_default(monkeypatch):
    spec_text = (ROOT / 'ImageGeoTagger.spec').read_text(encoding='utf-8')
    assert "shutil.which('upx') is not None" not in spec_text, (
        'UPX 不应随宿主环境是否安装自动开启（破坏构建可复现性/Mach-O 风险）')
    assert 'IGT_UPX' in spec_text


def test_o77_2_ci_pyflakes_covers_scripts():
    wf = (ROOT / '.github' / 'workflows' / 'tests.yml').read_text(encoding='utf-8')
    lines = [ln for ln in wf.splitlines() if 'python -m pyflakes' in ln]
    assert lines and any('scripts/*.py' in ln for ln in lines)


# ---------------------------------------------------------------------------
# O77-4：_listing_has 对 NFC/NFD 跨来源文件名匹配回退
# ---------------------------------------------------------------------------

def test_o77_4_listing_has_matches_nfc_query_against_nfd_listdir(monkeypatch):
    nfd_name = unicodedata.normalize('NFD', 'caf\u00e9_照片.jpg')
    nfc_name = unicodedata.normalize('NFC', 'caf\u00e9_照片.jpg')
    assert nfd_name != nfc_name

    # 只替换扫描服务模块内的 os，不 patch 全局 os.listdir
    monkeypatch.setattr(srs, 'os', _ListdirOsProxy([nfd_name]))
    cache = {}
    ok, actual = srs._listing_has(cache, '/p', nfc_name)
    assert ok is True
    # 回填仍返回目录列举的真实文件名（NFD 原样），保证拼出的路径指向磁盘真实项
    assert actual == nfd_name
