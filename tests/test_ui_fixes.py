"""界面逻辑修复的单元测试（无需创建 Tk 窗口）"""
import json
import os

from utils.i18n import _


class TestCalcTabWidth:
    """P1-1: 两个标签页的宽度计算都不能引用未定义变量"""

    def test_geo_tab_width(self):
        from ui.main_window import _calc_tab_width_for
        w = _calc_tab_width_for(0, lambda s: len(s) * 7)
        assert isinstance(w, int) and w > 50

    def test_date_tab_width(self):
        from ui.main_window import _calc_tab_width_for
        # 修复前 idx=1 引用未定义的 row2b 抛 UnboundLocalError
        w = _calc_tab_width_for(1, lambda s: len(s) * 7)
        assert isinstance(w, int) and w > 50


class TestRenameFailureStatus:
    """P2-5: 重命名遇到 OSError 必须置 FAILED（计入失败并进入重试）"""

    def test_oserror_sets_failed(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        from models.media_file import FileStatus
        src = tmp_path / '2024-01-15_10-30-45.jpg'
        src.write_bytes(b'x')
        fi = {
            'path': str(src),
            'original_date': '2024-01-15 10:30:45',
            'status': FileStatus.PENDING_RENAME,
        }

        def fake_rename(a, b):
            raise PermissionError('permission denied')

        log_msgs = []
        monkeypatch.setattr(dt, 'log_warning', log_msgs.append)
        monkeypatch.setattr(dt, '_no_clobber_rename', fake_rename)

        class FakeSelf:
            def _cached_original_dt(self, info):
                return dt.DateTab._cached_original_dt(self, info)

            def _gen_new_name(self, *a, **kw):
                return 'new_name.jpg'

        # 修复（第五轮审核 P4-1）：worker 不再直接改写 fi，改为返回待回填字段字典
        updates = dt.DateTab._process_single_file_rename(
            FakeSelf(), fi, dry_run=False, prefix_val='', suffix_val='')
        assert updates['status'] == FileStatus.FAILED
        # 第二十轮 P3-1：界面状态只显示可读文案（本地化），原始错误写入日志
        assert updates.get('status_detail') == _('重命名失败: ') + _('没有写入权限')
        # 直调方（非 worker）可自行回填，行为与旧版最终状态一致
        fi.update(updates)
        assert fi['status'] == FileStatus.FAILED
        assert fi.get('status_detail') == _('重命名失败: ') + _('没有写入权限')
        assert any('permission denied' in m and str(src) in m for m in log_msgs)

    def test_oserror_counts_as_failed_in_process_single_file(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        from models.media_file import FileStatus
        src = tmp_path / '2024-01-15_10-30-45.jpg'
        src.write_bytes(b'x')
        fi = {
            'path': str(src),
            'original_date': '2024-01-15 10:30:45',
            'status': FileStatus.PENDING_RENAME,
        }
        log_msgs = []
        monkeypatch.setattr(dt, 'log_warning', log_msgs.append)
        monkeypatch.setattr(dt, '_no_clobber_rename',
                            lambda a, b: (_ for _ in ()).throw(PermissionError('denied')))

        class FakeSelf:
            def _cached_original_dt(self, info):
                return dt.DateTab._cached_original_dt(self, info)

            def _gen_new_name(self, *a, **kw):
                return 'new_name.jpg'

            def _process_single_file_rename(self, fi, dry_run, prefix_val, suffix_val):
                return dt.DateTab._process_single_file_rename(
                    self, fi, dry_run, prefix_val, suffix_val)

        outcome, updates = dt.DateTab._process_single_file(
            FakeSelf(), fi, 'rename', False, False, '', '')
        assert outcome == 'failed'
        fi.update(updates)
        assert fi['status'] == FileStatus.FAILED
        # 确认走的是 OSError 分支而非替身对象缺方法导致的 AttributeError
        assert fi.get('status_detail') == _('重命名失败: ') + _('没有写入权限')
        assert any('denied' in m and str(src) in m for m in log_msgs)


class TestLocaleKeys:
    """P3-1: 新增/此前缺失的翻译键在 6 个语言包中均存在"""

    REQUIRED = [
        '选择文件夹',
        'ExifTool 临时文件为空',
        'ExifTool 写 sidecar 失败（退出码 ',
        '未生成 sidecar 文件',
        '备份文件不完整，跳过恢复以保护当前文件',
        '备份文件大小与源文件不一致',
        '时长: ',
        '跳过状态不符的文件',
        'GPX 文件 {0} 声明坐标系为 {1}，已转换为 WGS84',
        'GPX 文件 {0} 坐标系声明冲突，已按 WGS84 处理',
        '地图选择提示:\n已打开规划云坐标拾取器：点击地图选点（可搜索或拖动标记），在右侧「WGS-84」一栏点「复制」，回到本窗口按 ⌘V / Ctrl+V 粘贴。',
        '支持粘贴带 lat/lon 标签或无标签的「经度, 纬度」坐标；若复制「GCJ-02」一栏，请将坐标类型选为 GCJ-02（会自动转为 WGS84）。Apple 地图网页版点击已不显示坐标。',
        ' 个文件读取失败，详见日志',
        '恢复文件大小与备份不一致',
    ]

    def test_all_locales_have_keys(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        locale_dir = os.path.join(root, 'locales')
        for name in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            with open(os.path.join(locale_dir, name + '.json'), encoding='utf-8') as f:
                data = json.load(f)
            for key in self.REQUIRED:
                assert key in data, f'{name}.json 缺少键: {key!r}'
                assert data[key], f'{name}.json 键值为空: {key!r}'
