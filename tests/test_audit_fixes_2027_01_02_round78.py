"""第七十八轮审核确认问题的回归测试（A78-1：三态对话框按钮动态宽度）

跨平台/无头约束：全程使用轻量控件替身实例化真实 ``_MessageBoxDialog``，
不创建真实 ``tk.Tk`` / ``Toplevel``，不弹出任何窗口。
"""

import json
import os

import pytest

from ui import custom_msgbox as cm


class _FakeWidget:
    """覆盖 _MessageBoxDialog 布局流程用到的控件接口，并记录构造参数"""

    instances = []

    def __init__(self, master=None, *args, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.opts = kwargs
        self.destroyed = False
        self._bindings = {}
        if kwargs.get('command') is not None:
            _FakeWidget.instances.append(self)

    def pack(self, *a, **kw):
        pass

    def title(self, *a):
        pass

    def resizable(self, *a):
        pass

    def transient(self, *a):
        pass

    def protocol(self, *a):
        pass

    def withdraw(self):
        pass

    def deiconify(self):
        pass

    def grab_set(self):
        pass

    def bind(self, seq, fn):
        self._bindings[seq] = fn

    def geometry(self, *a):
        pass

    def update_idletasks(self):
        pass

    def wait_window(self, *a):
        pass

    def destroy(self):
        self.destroyed = True

    def winfo_reqwidth(self):
        return 360

    def winfo_reqheight(self):
        return 200

    def winfo_width(self):
        return 400

    def winfo_height(self):
        return 300

    def winfo_rootx(self):
        return 0

    def winfo_rooty(self):
        return 0

    def winfo_screenwidth(self):
        return 1920

    def winfo_screenheight(self):
        return 1080

    def winfo_exists(self):
        return not self.destroyed


@pytest.fixture
def fake_dialog_widgets(monkeypatch):
    _FakeWidget.instances = []
    monkeypatch.setattr(cm.tk, 'Toplevel', _FakeWidget)
    monkeypatch.setattr(cm.tk, 'Label', _FakeWidget)
    monkeypatch.setattr(cm.ttk, 'Frame', _FakeWidget)
    monkeypatch.setattr(cm.ttk, 'Button', _FakeWidget)
    monkeypatch.setattr(cm.tk, '_default_root', _FakeWidget())
    return _FakeWidget.instances


def _make_three_dialog(yes_label, no_label, cancel_label):
    return cm._MessageBoxDialog(
        '标题', '正文', dialog_type='question',
        yes_label=yes_label, no_label=no_label,
        extra_label=cancel_label)


def _load_locale_buttons():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    labels = []
    for code in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
        with open(os.path.join(root, 'locales', f'{code}.json'),
                  encoding='utf-8') as fh:
            data = json.load(fh)
        labels.append((
            data.get('扫描结果', '扫描结果'),
            data.get('选择文件夹', '选择文件夹'),
            data.get('取消', '取消'),
        ))
    return labels


def test_a78_1_three_mode_buttons_fit_all_six_locales(fake_dialog_widgets):
    """6 种语言包真实按钮文案均不得超出按钮 width（Tk width 按字符数计）"""
    for yes_text, no_text, cancel_text in _load_locale_buttons():
        _FakeWidget.instances.clear()
        _make_three_dialog(yes_text, no_text, cancel_text)
        buttons = list(_FakeWidget.instances)
        assert len(buttons) == 3
        for btn in buttons:
            text = btn.kwargs.get('text', '')
            width = btn.kwargs.get('width')
            assert isinstance(width, int)
            assert width >= max(10, len(text) + 2), (
                f'按钮文案 {text!r}（{len(text)} 字符）在 width={width} 下会被截断')


@pytest.mark.parametrize('labels,expected_min', [
    (('Результат сканирования', 'Выбрать папку', 'Отмена'), 24),  # 俄文 22 字符
    (('Resultado del escaneo', 'Elegir carpeta', 'Cancelar'), 23),  # 西文 21 字符
    (('Résultat d\'analyse', 'Choisir un dossier', 'Annuler'), 20),
    (('Scan Result File', 'Choose Folder', 'Cancel'), 18),
])
def test_a78_1_three_mode_long_labels_expand_uniformly(
        fake_dialog_widgets, labels, expected_min):
    _make_three_dialog(*labels)
    buttons = list(_FakeWidget.instances)
    widths = [b.kwargs.get('width') for b in buttons]
    # 三个按钮等宽对齐，且能容纳最长标签
    assert len(set(widths)) == 1, f'三态按钮宽度不一致：{widths}'
    assert widths[0] >= expected_min


def test_a78_1_short_labels_keep_minimum_width_and_callbacks(fake_dialog_widgets):
    dlg = _make_three_dialog('扫描结果', '选择文件夹', '取消')
    buttons = list(_FakeWidget.instances)
    assert [b.kwargs['text'] for b in buttons] == ['扫描结果', '选择文件夹', '取消']
    assert all(b.kwargs['width'] >= 10 for b in buttons)

    # 回调行为不变：左 yes、中 no、右 cancel
    buttons[0].kwargs['command']()
    assert dlg.result == 'yes'
    dlg2 = _make_three_dialog('扫描结果', '选择文件夹', '取消')
    buttons2 = list(_FakeWidget.instances)[3:]
    buttons2[1].kwargs['command']()
    assert dlg2.result == 'no'
    dlg3 = _make_three_dialog('扫描结果', '选择文件夹', '取消')
    buttons3 = list(_FakeWidget.instances)[6:]
    buttons3[2].kwargs['command']()
    assert dlg3.result == 'cancel'


def test_a78_1_two_state_and_default_widths_unchanged(fake_dialog_widgets):
    """两态自定义按钮（width=8）与默认确定按钮（width=10）不受本次改动影响"""
    _FakeWidget.instances.clear()
    cm._MessageBoxDialog('t', 'm', yes_label='是', no_label='否')
    assert [b.kwargs['width'] for b in _FakeWidget.instances] == [8, 8]

    _FakeWidget.instances.clear()
    cm._MessageBoxDialog('t', 'm')
    assert [b.kwargs['width'] for b in _FakeWidget.instances] == [10]
