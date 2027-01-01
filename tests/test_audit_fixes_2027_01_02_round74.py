"""第七十四轮回归测试：批量删除失败弹窗内容过长压缩

覆盖：
  1. 失败数不超过阈值时保持逐条「文件名 - 原因」展示（兼容既有行为）；
  2. 多选大量文件失败（如 SMB 卷无回收站整批失败）时按原因归并，仅展示
     首个示例原因与「（其余失败详见日志）」，弹窗行数有界；
  3. 失败总数以「失败: N 个文件」明确提示，完整明细仍逐条写入日志；
  4. 日期处理页与结果窗口共用同一压缩逻辑。
"""

import ui.date_tab as dt
import ui.results_window as rw
from ui.dialogs import format_delete_failure_lines
from utils.i18n import _


def _many(n, reason=None):
    reason = reason or (
        '未能将“IMG_0000.JPG”移到废纸篓，因为宗卷“wzqzq”没有废纸篓。')
    return [(f'/Volumes/wzqzq/照片/IMG_{i:04d}.JPG', reason)
            for i in range(n)]


def test_small_failures_keep_per_file_lines():
    failed = [('/x/a.jpg', _('文件不存在')), ('/x/b.jpg', _('文件不存在'))]
    assert format_delete_failure_lines(failed) == [
        'a.jpg - ' + _('文件不存在'),
        'b.jpg - ' + _('文件不存在'),
    ]


def test_many_same_reason_collapses_to_one_example_and_note():
    lines = format_delete_failure_lines(_many(50))
    assert len(lines) == 2
    assert lines[0].startswith('IMG_0000.JPG - ')
    assert 'wzqzq' in lines[0]
    assert lines[1] == _('（其余失败详见日志）').strip()
    assert not any('IMG_0049.JPG' in line for line in lines)


def test_many_distinct_reasons_show_at_most_two_groups():
    failed = [(f'/x/f{i}.jpg', f'卷宗错误{i}') for i in range(10)]
    lines = format_delete_failure_lines(failed)
    assert len(lines) == 3
    assert lines[0].startswith('f0.jpg - ')
    assert lines[1].startswith('f1.jpg - ')
    assert lines[2] == _('（其余失败详见日志）').strip()


def test_summary_body_is_bounded_and_states_total_count():
    for obj in (dt.DateTab.__new__(dt.DateTab),
                rw.ResultsWindow.__new__(rw.ResultsWindow)):
        body = obj._failure_summary_body(0, _many(50))
        assert body.startswith(
            _('已将 ') + '0' + _(' 个文件移至回收站') + '\n\n'
            + _('失败: ') + '50' + _(' 个文件') + '\n')
        assert body.count('\n') <= 4, '大量失败时弹窗正文必须保持短小'
        assert 'IMG_0000.JPG' in body
        assert 'IMG_0049.JPG' not in body
        assert _('（其余失败详见日志）').strip() in body


def test_small_summary_body_keeps_original_format():
    tab = dt.DateTab.__new__(dt.DateTab)
    body = tab._failure_summary_body(
        0, [('/x/a.jpg', _('文件不存在')), ('/x/b.jpg', _('文件不存在'))])
    assert body == (
        _('已将 ') + '0' + _(' 个文件移至回收站') + '\n\n'
        + _('失败: ') + 'a.jpg - ' + _('文件不存在') + '\n'
        + 'b.jpg - ' + _('文件不存在'))
