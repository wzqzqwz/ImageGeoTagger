"""「打开」「显示文件位置」时文件不存在提示移出序列 + 打开失败本地化文案测试"""

import os
from types import SimpleNamespace

import pytest

import ui.results_window as rw
import ui.date_tab as dt
import utils.platform_utils as pu

import threading


class _FakeApp:
    def __init__(self):
        self.lock = threading.Lock()
        self.is_processing = False
        self.a = []
        self.b = []

    def release_processing(self):
        self.is_processing = False


def _make_rw(app):
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = app
    obj.window = SimpleNamespace(winfo_exists=lambda: True,
                                 after=lambda delay, fn: fn())
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {}
    obj.refresh = lambda: None
    return obj


class _DateVar:
    def __init__(self, value=''):
        self.value = value

    def set(self, v):
        self.value = v

    def get(self):
        return self.value


class _DateFakeTree:
    def __init__(self, paths):
        self.rows = {f'i{i}': str(p) for i, p in enumerate(paths, 1)}
        self.deleted = []

    def get_children(self):
        return list(self.rows)

    def item(self, item_id, option=None):
        p = self.rows[item_id]
        values = ('1', os.path.basename(p), '', '', '', '', '', '', p)
        return values if option == 'values' else self.rows[item_id]

    def delete(self, item_id):
        self.deleted.append(item_id)
        self.rows.pop(item_id, None)


def _make_date_tab_for_trash(paths):
    tab = dt.DateTab.__new__(dt.DateTab)
    app = _FakeApp()
    app._closing = False
    app.root = SimpleNamespace(winfo_exists=lambda: True)
    tab.app = app
    tab.files_to_process = [{'path': str(p)} for p in paths]
    tab.date_tree = _DateFakeTree(paths)
    tab.status_var = _DateVar()
    tab._append_log = lambda *a, **k: None
    tab._update_preview = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    return tab, app


# ---------------------------------------------------------------------------
# 结果窗口：打开 / 显示文件位置 文件不存在
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('action', ['open', 'show'])
def test_results_missing_file_prompts_remove_and_confirm(monkeypatch, tmp_path, action):
    missing = str(tmp_path / '2009-01-01 00-00-38.JPG')
    item = SimpleNamespace(path=missing)
    app = _FakeApp()
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(rw, 'open_file_with_system',
                        lambda p: pytest.fail('文件不存在不应调用系统打开'))
    monkeypatch.setattr(rw, 'show_file_in_explorer',
                        lambda p: pytest.fail('文件不存在不应调用定位'))
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    monkeypatch.setattr(rw, 'log_warning', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(
        rw.messagebox, 'askyesno',
        lambda title, msg, parent=None: prompts.append((title, msg, parent)) or True)
    monkeypatch.setattr(
        rw.messagebox, 'askyesno_labels',
        lambda *a, **k: pytest.fail('文件不存在应走标准 askyesno（是/否）'), raising=False)

    if action == 'open':
        obj._open_file_with_system(missing)
    else:
        obj._show_file_in_explorer(missing)

    assert len(prompts) == 1
    title, msg, parent = prompts[0]
    assert title == '文件不存在' and msg == '文件不存在，是否从序列中删除'
    assert parent is obj.window
    assert item not in app.a  # 点「是」已从序列移除
    assert not os.path.exists(missing)


@pytest.mark.parametrize('action', ['open', 'show'])
def test_results_missing_file_decline_keeps_item(monkeypatch, tmp_path, action):
    missing = str(tmp_path / 'gone.JPG')
    item = SimpleNamespace(path=missing)
    app = _FakeApp()
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(rw, 'open_file_with_system',
                        lambda p: pytest.fail('不应调用系统打开'))
    monkeypatch.setattr(rw, 'show_file_in_explorer',
                        lambda p: pytest.fail('不应调用定位'))
    monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: False)
    monkeypatch.setattr(rw, 'log_warning', lambda *a, **k: None)

    if action == 'open':
        obj._open_file_with_system(missing)
    else:
        obj._show_file_in_explorer(missing)
    assert item in app.a  # 点「否」保留


def test_results_open_race_filenotfound_also_prompts(monkeypatch, tmp_path):
    """预检存在但 open 调用瞬间被外部移走（抛 FileNotFoundError）同样询问"""
    f = tmp_path / 'race.jpg'
    f.write_bytes(b'x')
    item = SimpleNamespace(path=str(f))
    app = _FakeApp()
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(
        rw, 'open_file_with_system',
        lambda p: (_ for _ in ()).throw(FileNotFoundError('文件不存在')))
    errors = []
    monkeypatch.setattr(rw.messagebox, 'showerror', lambda *a, **k: errors.append(a))
    monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    monkeypatch.setattr(rw, 'log_exc', lambda *a, **k: None)
    monkeypatch.setattr(rw, 'log_warning', lambda *a, **k: None)

    obj._open_file_with_system(str(f))
    assert errors == [] and item not in app.a


# ---------------------------------------------------------------------------
# 日期页：打开 / 显示文件位置 文件不存在
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('action', ['open', 'show'])
@pytest.mark.parametrize('confirm', [True, False])
def test_date_tab_missing_file_prompt(monkeypatch, tmp_path, action, confirm):
    missing = str(tmp_path / '2009-01-01 00-00-38.JPG')
    tab, app = _make_date_tab_for_trash([missing])
    monkeypatch.setattr(dt, 'open_file_with_system',
                        lambda p: pytest.fail('文件不存在不应调用系统打开'))
    monkeypatch.setattr(dt, 'show_file_in_explorer',
                        lambda p: pytest.fail('文件不存在不应调用定位'))
    monkeypatch.setattr(dt, 'log_warning', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(
        dt.messagebox, 'askyesno',
        lambda title, msg, parent=None: prompts.append((title, msg, parent)) or confirm)

    if action == 'open':
        tab._open_file_with_system(missing)
    else:
        tab._show_file_in_explorer(missing)

    assert len(prompts) == 1
    title, msg, parent = prompts[0]
    assert title == '文件不存在' and msg == '文件不存在，是否从序列中删除'
    assert parent is tab.app.root
    if confirm:
        assert tab.files_to_process == [] and tab.date_tree.deleted == ['i1']
    else:
        assert len(tab.files_to_process) == 1 and tab.date_tree.deleted == []


# ---------------------------------------------------------------------------
# open_file_with_system 错误文案本地化（不再向用户展示 open (1)）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('system', ['Darwin', 'Linux', 'Windows'])
def test_open_file_missing_raises_localized_filenotfound(monkeypatch, tmp_path, system):
    missing = str(tmp_path / 'no_such.jpg')
    monkeypatch.setattr(pu.platform, 'system', lambda: system)
    monkeypatch.setattr(pu.subprocess, 'run',
                        lambda *a, **k: pytest.fail('文件不存在不应调子进程'))
    with pytest.raises(FileNotFoundError) as ei:
        pu.open_file_with_system(missing)
    assert str(ei.value) == '文件不存在'


@pytest.mark.parametrize('system,cmd_name', [('Darwin', 'open'), ('Linux', 'xdg-open')])
def test_open_file_nonzero_returns_localized_text_and_logs_rc(
        monkeypatch, tmp_path, system, cmd_name):
    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x')
    monkeypatch.setattr(pu.platform, 'system', lambda: system)
    monkeypatch.setattr(
        pu.subprocess, 'run',
        lambda cmd, **k: SimpleNamespace(returncode=1 if system == 'Darwin' else 3,
                                         stderr='The application cannot be opened'))
    logs = []
    monkeypatch.setattr(pu, 'log_warning', lambda m: logs.append(m))

    with pytest.raises(Exception) as ei:
        pu.open_file_with_system(str(f))
    msg = str(ei.value)
    assert msg == '无法打开文件：没有关联的默认程序或文件已损坏'
    assert cmd_name not in msg and '(1)' not in msg and '(3)' not in msg
    assert logs and cmd_name in logs[0] and '退出码' in logs[0]


def test_open_file_vanished_during_open_raises_filenotfound(monkeypatch, tmp_path):
    f = tmp_path / 'vanish.jpg'
    f.write_bytes(b'x')
    monkeypatch.setattr(pu.platform, 'system', lambda: 'Darwin')

    def _run(cmd, **k):
        f.unlink()  # 模拟 open 执行时文件已被外部删除
        return SimpleNamespace(returncode=1, stderr='LSOpenURLsWithRole failed')

    monkeypatch.setattr(pu.subprocess, 'run', _run)
    with pytest.raises(FileNotFoundError) as ei:
        pu.open_file_with_system(str(f))
    assert str(ei.value) == '文件不存在'
