"""移至回收站失败时询问「是否永久删除（不可恢复）？」（按钮「是」/「否」）回归测试"""

import os
import sys
import threading
from types import SimpleNamespace

import pytest

import ui.results_window as rw
import ui.date_tab as dt
import ui.custom_msgbox as cmb
from utils.recycle_bin import delete_files_permanently
from utils import cleanup_utils as cu


class _SyncThread:
    def __init__(self, target=None, daemon=None, **kw):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class _FakeApp:
    def __init__(self):
        self.lock = threading.Lock()
        self.is_processing = False
        self.a = []
        self.b = []
        self.acquire_calls = 0
        self.release_calls = 0
        self.acquired_during_worker = []

    def acquire_processing(self):
        self.acquire_calls += 1
        if self.is_processing:
            return False
        self.is_processing = True
        return True

    def release_processing(self):
        self.release_calls += 1
        self.is_processing = False

    def post_to_ui(self, cb):
        # 模拟主线程稍后执行（此处同步执行以简化测试），记录拿锁状态
        self.acquired_during_worker.append(self.is_processing)
        cb()

    def register_thread(self, t):
        pass


def _make_rw(app, alive=True):
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = app
    obj.window = SimpleNamespace(winfo_exists=lambda: alive,
                                 after=lambda delay, fn: fn())
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {}
    obj.refresh = lambda: None
    return obj


def _run_initial_trash_with_failure(monkeypatch, app, paths, fail_paths, ask_result,
                                    fail_err='未能将文件移到废纸篓，因为宗卷没有废纸篓'):
    """模拟 _delete_items 完整流程（同步线程），回收站对 fail_paths 失败"""
    def fake_send(sent):
        ok_list = [p for p in sent if p not in fail_paths]
        for p in ok_list:
            if os.path.exists(p):
                os.remove(p)
        failed = [(p, fail_err) for p in sent if p in fail_paths]
        return len(ok_list), failed

    monkeypatch.setattr(rw, 'send_to_recycle_bin', fake_send)
    monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(
        rw.messagebox, 'askyesno_labels',
        lambda *a, **k: prompts.append((a, k)) or ask_result, raising=False)
    return prompts, fake_send


# ---------------------------------------------------------------------------
# custom_msgbox 自定义按钮对话框
# ---------------------------------------------------------------------------

def _collect_buttons(widget):
    out = []
    for child in widget.winfo_children():
        if child.winfo_class() == 'TButton':
            out.append(child)
        out.extend(_collect_buttons(child))
    return out


def _make_tk_root():
    """创建真实 Tk 根窗口；无图形显示环境时跳过。

    Windows 下 transient 子窗口在父窗口 withdraw 时不会映射显示，因此
    Windows 保持根窗口可见并先处理一次事件循环，其它平台隐藏根窗口即可。
    """
    import tkinter as tk
    try:
        root = tk.Tk()
        if sys.platform == 'win32':
            root.update()
        else:
            root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')
    return root


def test_custom_msgbox_labels_order_and_confirm_returns_true(monkeypatch):
    root = _make_tk_root()
    seen = {}

    orig_wait = cmb.tk.Misc.wait_window

    def fake_wait(self, window=None):
        target = window or self
        btns = _collect_buttons(target)
        seen['labels'] = [b.cget('text') for b in btns]
        # 点第一个按钮「是」（与 askyesno 一致：左肯定、右否定）
        btns[0].invoke()

    monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait)
    try:
        res = cmb.askyesno_labels('确认删除', '失败: x.jpg\n\n是否永久删除？删除后无法从回收站恢复。',
                                  '是', '否', parent=root, dialog_type='question')
    finally:
        monkeypatch.setattr(cmb.tk.Misc, 'wait_window', orig_wait)
        root.destroy()
    assert res is True
    assert seen['labels'] == ['是', '否']


def test_custom_msgbox_labels_no_and_default_return_is_no(monkeypatch):
    root = _make_tk_root()
    seen = {}

    def fake_wait_close(self, window=None):
        target = window or self
        seen['labels'] = [b.cget('text') for b in _collect_buttons(target)]
        # 先映射窗口再发真实按键事件（未映射窗口 Tk 不派发按键），
        # default_yes=False 时应落到「否」，True 时落到「是」
        target.deiconify()
        target.update()
        target.focus_force()
        target.update()
        target.event_generate('<KeyPress-Return>', keysym='Return')
        assert not target.winfo_exists(), '回车必须触发按钮绑定并关闭对话框'

    def fake_wait_no(self, window=None):
        target = window or self
        btns = _collect_buttons(target)
        btns[1].invoke()  # 第二个按钮「否」

    try:
        monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait_close)
        r1 = cmb.askyesno_labels('确认删除', 'msg', '是', '否', parent=root, default_yes=False)
        monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait_no)
        r2 = cmb.askyesno_labels('确认删除', 'msg', '是', '否', parent=root, default_yes=False)
        # default_yes=True 时回车落到左侧「是」
        monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait_close)
        r3 = cmb.askyesno_labels('确认删除', 'msg', '是', '否', parent=root, default_yes=True)
    finally:
        root.destroy()
    assert r1 is False and r2 is False and r3 is True
    assert seen['labels'] == ['是', '否']


@pytest.mark.parametrize('kind', ['msgbox', 'askstring'])
def test_dialog_hidden_until_final_geometry_set_once(monkeypatch, kind):
    """回归：对话框必须先隐藏创建、一次性设置最终位置尺寸后再显示，禁止先闪后跳"""
    import tkinter as tk
    root = _make_tk_root()
    created = []
    orig_toplevel = tk.Toplevel

    class _TrackedToplevel(orig_toplevel):
        def __init__(self, *a, **k):
            self.events = []
            super().__init__(*a, **k)

        def withdraw(self):
            self.events.append(('withdraw', self.winfo_viewable()))
            return super().withdraw()

        def geometry(self, *args):
            if args:
                self.events.append(('geometry', args[0], self.winfo_viewable()))
            return super().geometry(*args)

        def deiconify(self):
            self.events.append(('deiconify', self.winfo_viewable()))
            return super().deiconify()

        def grab_set(self):
            self.events.append(('grab_set', self.winfo_viewable()))
            return super().grab_set()

    def factory(*a, **k):
        w = _TrackedToplevel(*a, **k)
        created.append(w)
        return w

    def fake_wait(self, window=None):
        target = window or self
        try:
            target.update_idletasks()
        except Exception:
            pass
        # state() 跨平台可靠：deiconify 后应为 normal（不再 withdrawn）
        assert target.state() == 'normal', '进入 wait_window 时窗口应已显示（非 withdrawn）'
        target.destroy()

    monkeypatch.setattr(cmb.tk, 'Toplevel', factory)
    monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait)
    try:
        if kind == 'msgbox':
            cmb.askyesno('确认删除', '失败文件列表\n\n是否永久删除？删除后无法从回收站恢复。', parent=root)
        else:
            cmb.askstring('输入', '请输入新的日期：', parent=root)
    finally:
        root.destroy()

    assert len(created) == 1
    events = created[0].events
    kinds = [e[0] for e in events]
    assert kinds[0] == 'withdraw'
    geo_idx = [i for i, k in enumerate(kinds) if k == 'geometry']
    assert len(geo_idx) == 1, f'最终 geometry 只能设置一次，实际事件: {events}'
    gi = geo_idx[0]
    assert events[gi][2] == 0, '设置最终 geometry 时窗口必须仍处于隐藏状态'
    assert 'deiconify' in kinds[gi:], '最终 geometry 之后必须显式 deiconify'
    di = kinds.index('deiconify', gi)
    assert kinds[di + 1:].count('geometry') == 0, '显示后不得再次改 geometry/位置'



# ---------------------------------------------------------------------------
# 永久删除工具函数
# ---------------------------------------------------------------------------

def test_delete_files_permanently_real_files(tmp_path):
    a = tmp_path / 'a.jpg'
    b = tmp_path / 'b.xmp'
    a.write_bytes(b'A')
    b.write_bytes(b'B')
    missing = tmp_path / 'gone.jpg'
    n, failed = delete_files_permanently([str(a), str(b), str(missing)])
    assert n == 3 and failed == []
    assert not a.exists() and not b.exists()


def test_delete_files_permanently_error_reported(tmp_path, monkeypatch):
    a = tmp_path / 'a.jpg'
    b = tmp_path / 'b.jpg'
    a.write_bytes(b'A')
    b.write_bytes(b'B')
    orig_remove = os.remove

    def fake_remove(p):
        if str(p) == str(b):
            raise PermissionError(13, 'Permission denied', str(p))
        return orig_remove(p)

    monkeypatch.setattr('utils.recycle_bin.os.remove', fake_remove)
    n, failed = delete_files_permanently([str(a), str(b)])
    assert n == 1 and len(failed) == 1
    assert failed[0][0] == str(b) and 'Permission denied' in failed[0][1]
    assert not a.exists() and b.exists()


# ---------------------------------------------------------------------------
# 结果窗口移至回收站失败后的弹窗与直接删除流程
# ---------------------------------------------------------------------------

def test_trash_failure_prompt_has_expected_text_and_buttons(monkeypatch, tmp_path):
    f = tmp_path / 'photo_001.JPG'
    f.write_bytes(b'JPG')
    item = SimpleNamespace(path=str(f))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    warns = []
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('placeholder')),
                        raising=False)
    captured = {}

    def _fake_ask(title, body, yes_label, no_label, **kw):
        captured.update(title=title, body=body, yes=yes_label, no=no_label, kw=kw)
        return False

    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', _fake_ask, raising=False)
    obj._apply_delete_results([item], 0, [(str(f), '宗卷没有废纸篓')], [str(f)])

    assert captured['title'] == '永久删除（不可恢复）'
    assert captured['yes'] == '是' and captured['no'] == '否'
    assert captured['kw'].get('dialog_type') == 'question'
    assert captured['kw'].get('default_yes', False) is False
    assert '已将 0 个文件移至回收站' in captured['body']
    assert '失败:' in captured['body'] and 'photo_001.JPG' in captured['body']
    assert captured['body'].endswith('是否永久删除？删除后无法从回收站恢复。')
    assert warns == []
    assert item in app.a and f.exists()
    assert app.release_calls == 1 and app.is_processing is False


def test_user_confirm_deletes_failed_media_and_sidecar(monkeypatch, tmp_path):
    f1 = tmp_path / 'bad1.jpg'
    f2 = tmp_path / 'bad2.jpg'
    x1 = tmp_path / 'bad1.jpg.xmp'
    for p in (f1, f2, x1):
        p.write_bytes(b'data')
    items = [SimpleNamespace(path=str(p)) for p in (f1, f2)]
    app = _FakeApp()
    app.is_processing = True
    app.a = list(items)
    obj = _make_rw(app)
    progress_texts = []
    monkeypatch.setattr(rw, 'pulse_progress', lambda w, bar, lbl, text: progress_texts.append(text))
    monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
    warns = []
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

    obj._apply_delete_results(items, 0, [(str(f1), 'no trash'), (str(f2), 'no trash')],
                              [str(f1), str(f2)])

    assert not f1.exists() and not f2.exists() and not x1.exists()
    assert app.a == []
    assert warns == []
    assert any('已永久删除' in t and '2' in t for t in progress_texts)
    assert app.acquire_calls == 1 and app.is_processing is False
    # 直接删除 worker 在释放上一段互斥锁后才重新拿锁
    assert app.acquired_during_worker and all(app.acquired_during_worker)


def test_user_decline_keeps_files(monkeypatch, tmp_path):
    f1 = tmp_path / 'keep.jpg'
    f1.write_bytes(b'keep')
    item = SimpleNamespace(path=str(f1))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', lambda *a, **k: False, raising=False)
    monkeypatch.setattr(rw, 'delete_files_permanently',
                        lambda *a, **k: pytest.fail('点击否时绝不能执行直接删除'),
                        raising=False)

    obj._apply_delete_results([item], 0, [(str(f1), 'no trash')], [str(f1)])
    assert f1.exists() and item in app.a
    assert app.is_processing is False


def test_direct_delete_never_removes_protected_or_pending(monkeypatch, tmp_path):
    norm = tmp_path / 'normal.jpg'
    bak = tmp_path / 'p.igt_backup_20200101-000000.jpg'
    pend = tmp_path / 'pending.jpg'
    for p in (norm, bak, pend):
        p.write_bytes(b'x')
    cu.protect_backup_path(str(bak))
    # 直接打桩 pending 检查以模拟待恢复登记（避免跨测试全局状态残留）
    orig_pending = rw.has_pending_restore
    monkeypatch.setattr(rw, 'has_pending_restore',
                        lambda p: str(p) == str(pend) or orig_pending(p))
    try:
        items = [SimpleNamespace(path=str(p)) for p in (norm, bak, pend)]
        app = _FakeApp()
        app.is_processing = True
        app.a = list(items)
        obj = _make_rw(app)
        warns = []
        monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(rw.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
        monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))
        monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)

        obj._apply_delete_results(items, 0,
                                  [(str(norm), 't'), (str(bak), 't'), (str(pend), 't')],
                                  [str(norm), str(bak), str(pend)])

        assert not norm.exists()
        assert bak.exists() and pend.exists()
        assert item_path_set(app.a) == {str(bak), str(pend)}
        assert any('延迟恢复保护中' in w[1] for w in warns)
        assert any('尚待自动恢复' in w[1] for w in warns)
        assert app.is_processing is False
    finally:
        cu.unprotect_backup_path(str(bak))


def item_path_set(items):
    return {getattr(i, 'path', None) for i in items}


def test_window_closed_no_dialog(monkeypatch, tmp_path):
    f1 = tmp_path / 'dead.jpg'
    f1.write_bytes(b'x')
    item = SimpleNamespace(path=str(f1))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app, alive=False)
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: pytest.fail('窗口已关闭不能弹框'), raising=False)
    monkeypatch.setattr(rw.messagebox, 'showwarning',
                        lambda *a, **k: pytest.fail('窗口已关闭不能弹警告'), raising=False)
    obj._apply_delete_results([item], 0, [(str(f1), 'err')], [str(f1)])
    assert item in app.a and app.is_processing is False


def test_direct_delete_second_failure_warns_once_and_keeps_item(monkeypatch, tmp_path):
    f1 = tmp_path / 'locked.jpg'
    f1.write_bytes(b'x')
    item = SimpleNamespace(path=str(f1))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    prompts = []
    warns = []
    monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append(a) or True, raising=False)
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))
    monkeypatch.setattr(rw, 'delete_files_permanently',
                        lambda paths: (0, [(p, 'Permission denied: /secret/x') for p in paths]),
                        raising=False)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)

    obj._apply_delete_results([item], 0, [(str(f1), 'no trash')], [str(f1)])

    assert len(prompts) == 1  # 直接删除失败不再二次追问
    assert len(warns) == 1
    assert str(f1) not in warns[0][1]  # 界面提示不含完整路径
    assert item in app.a and f1.exists() and app.is_processing is False


def test_direct_delete_acquire_busy_releases_cleanly(monkeypatch, tmp_path):
    f1 = tmp_path / 'busy.jpg'
    f1.write_bytes(b'x')
    item = SimpleNamespace(path=str(f1))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    warns = []
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

    orig_release = app.release_processing
    state = {'released_first': False}

    def release_first():
        orig_release()
        state['released_first'] = True
    app.release_processing = release_first

    def acquire_check():
        if not state['released_first']:
            return True  # 模拟上一轮锁未释放时直接二次拿锁
        # 上一轮锁已释放，模拟此时其它任务正占用锁
        return False

    app.acquire_processing = acquire_check
    obj._apply_delete_results([item], 0, [(str(f1), 'err')], [str(f1)])
    assert any('其他任务正在处理中' in w[1] for w in warns)
    assert f1.exists() and app.is_processing is False


def test_e2e_trash_failure_then_confirm(monkeypatch, tmp_path):
    """从 _delete_items 入口走完整链路：回收站失败 -> 弹「是否永久删除？（不可恢复）」-> 点「是」直删"""
    f = tmp_path / '2019-09-03_10-59-51_001.JPG'
    f.write_bytes(b'photo')
    item = SimpleNamespace(path=str(f))
    app = _FakeApp()
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append((a, k)) or True, raising=False)
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(rw, 'send_to_recycle_bin',
                        lambda paths: (0, [(p, '宗卷“wzqzq”没有废纸篓') for p in paths]))
    obj.is_processing_dummy = None

    obj._delete_items(None, [item], None)

    assert f.exists() is False  # 已被直接永久删除
    assert item not in app.a
    assert len(prompts) == 1
    assert '是否永久删除？删除后无法从回收站恢复。' in prompts[0][0][1]
    assert app.is_processing is False


# ---------------------------------------------------------------------------
# 日期页移至回收站失败后的「是否永久删除？删除后无法从回收站恢复。」流程
# ---------------------------------------------------------------------------

class _DateVar:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _DateFakeTree:
    def __init__(self, paths=()):
        self.rows = {f'i{i}': str(p) for i, p in enumerate(paths, 1)}
        self.deleted = []

    def get_children(self):
        return list(self.rows)

    def item(self, item_id, option=None):
        p = self.rows[item_id]
        values = ['1', os.path.basename(p), '', '', '', '', '', '', p]
        if option == 'values':
            return tuple(values)
        return self.rows[item_id]

    def delete(self, item_id):
        self.deleted.append(item_id)
        self.rows.pop(item_id, None)


def _make_date_tab_for_trash(paths=(), alive=True, is_processing=False):
    tab = dt.DateTab.__new__(dt.DateTab)
    app = _FakeApp()
    app.is_processing = is_processing
    app._closing = False
    app.root = SimpleNamespace(winfo_exists=lambda: alive)
    tab.app = app
    tab.files_to_process = [{'path': str(p)} for p in paths]
    tab.date_tree = _DateFakeTree(paths)
    tab.status_var = _DateVar()
    tab.logs = []
    tab._append_log = lambda s, *a, **k: tab.logs.append(s)
    tab._update_preview = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    return tab, app


def test_date_tab_failure_prompt_text_buttons_and_decline(monkeypatch, tmp_path):
    f = tmp_path / '2019-09-03_10-59-51_001.JPG'
    f.write_bytes(b'photo')
    tab, app = _make_date_tab_for_trash([f], is_processing=True)
    prompts, warns = [], []
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append((a, k)) or False, raising=False)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

    tab._apply_delete_results(0, [(str(f), '宗卷“wzqzq”没有废纸篓')], [str(f)])

    assert len(prompts) == 1 and warns == []
    args, kw = prompts[0]
    assert args[0] == '永久删除（不可恢复）'
    assert args[2] == '是' and args[3] == '否'
    assert args[1].endswith('是否永久删除？删除后无法从回收站恢复。')
    assert '已将 0 个文件移至回收站' in args[1] and f.name in args[1]
    assert kw.get('default_yes', False) is False
    assert kw.get('dialog_type') == 'question'
    assert kw.get('parent') is app.root
    assert f.exists() and len(tab.files_to_process) == 1 and not tab.date_tree.deleted
    assert app.release_calls == 1 and app.is_processing is False


def test_date_tab_confirm_deletes_failed_media_sidecar_and_rows(monkeypatch, tmp_path):
    f1 = tmp_path / 'bad1.jpg'
    f2 = tmp_path / 'bad2.jpg'
    x1 = tmp_path / 'bad1.jpg.xmp'
    for p in (f1, f2, x1):
        p.write_bytes(b'data')
    tab, app = _make_date_tab_for_trash([f1, f2], is_processing=True)
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
    warns = []
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

    tab._apply_delete_results(
        0, [(str(f1), 'no trash'), (str(f2), 'no trash')], [str(f1), str(f2)])

    assert not f1.exists() and not f2.exists() and not x1.exists()
    assert tab.files_to_process == []
    assert sorted(tab.date_tree.deleted) == ['i1', 'i2']
    assert warns == []
    assert '已永久删除' in tab.status_var.get() and '2' in tab.status_var.get()
    assert any('已永久删除' in s for s in tab.logs)
    assert app.acquire_calls == 1 and app.release_calls == 2
    assert app.is_processing is False
    assert app.acquired_during_worker and all(app.acquired_during_worker)


def test_date_tab_direct_delete_protects_backup_and_pending(monkeypatch, tmp_path):
    norm = tmp_path / 'normal.jpg'
    bak = tmp_path / 'p.igt_backup_20200101-000000.jpg'
    pend = tmp_path / 'pending.jpg'
    for p in (norm, bak, pend):
        p.write_bytes(b'x')
    cu.protect_backup_path(str(bak))
    orig_pending = dt.has_pending_restore
    monkeypatch.setattr(dt, 'has_pending_restore',
                        lambda p: str(p) == str(pend) or orig_pending(p))
    try:
        tab, app = _make_date_tab_for_trash([norm, bak, pend], is_processing=True)
        warns = []
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

        tab._apply_delete_results(
            0, [(str(p), 't') for p in (norm, bak, pend)], [str(p) for p in (norm, bak, pend)])

        assert not norm.exists() and bak.exists() and pend.exists()
        assert {f['path'] for f in tab.files_to_process} == {str(bak), str(pend)}
        assert list(tab.date_tree.rows.values()) == [str(bak), str(pend)]
        assert any('延迟恢复保护中' in w[1] for w in warns)
        assert any('尚待自动恢复' in w[1] for w in warns)
        assert app.is_processing is False
    finally:
        cu.unprotect_backup_path(str(bak))


def test_date_tab_direct_delete_second_failure_no_reask(monkeypatch, tmp_path):
    f1 = tmp_path / 'locked.jpg'
    f1.write_bytes(b'x')
    tab, app = _make_date_tab_for_trash([f1], is_processing=True)
    prompts, warns = [], []
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append(a) or True, raising=False)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dt, 'delete_files_permanently',
                        lambda paths: (0, [(p, 'Permission denied: /secret/x') for p in paths]),
                        raising=False)

    tab._apply_delete_results(0, [(str(f1), 'no trash')], [str(f1)])

    assert len(prompts) == 1 and len(warns) == 1
    assert str(f1) not in warns[0][1]
    assert f1.exists() and len(tab.files_to_process) == 1
    assert app.is_processing is False and app.release_calls == 2


def test_date_tab_closing_or_dead_root_no_dialog(monkeypatch, tmp_path):
    f1 = tmp_path / 'dead.jpg'
    f1.write_bytes(b'x')
    tab, app = _make_date_tab_for_trash([f1], alive=False, is_processing=True)
    app._closing = True
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: pytest.fail('关闭时不能弹询问框'), raising=False)
    monkeypatch.setattr(dt.messagebox, 'showwarning',
                        lambda *a, **k: pytest.fail('关闭时不能弹警告框'))
    tab._apply_delete_results(0, [(str(f1), 'err')], [str(f1)])
    assert f1.exists() and len(tab.files_to_process) == 1
    assert app.release_calls == 1 and app.is_processing is False


def test_date_tab_direct_delete_acquire_busy_releases_cleanly(monkeypatch, tmp_path):
    f1 = tmp_path / 'busy.jpg'
    f1.write_bytes(b'x')
    tab, app = _make_date_tab_for_trash([f1], is_processing=True)
    warns = []
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels', lambda *a, **k: True, raising=False)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: warns.append(a))
    state = {'released_first': False}
    orig_release = app.release_processing

    def release_first():
        orig_release()
        state['released_first'] = True
    app.release_processing = release_first

    def acquire_check():
        if not state['released_first']:
            return True
        return False
    app.acquire_processing = acquire_check

    tab._apply_delete_results(0, [(str(f1), 'err')], [str(f1)])
    assert any('其他任务正在处理中' in w[1] for w in warns)
    assert f1.exists() and app.is_processing is False


def test_date_tab_e2e_trash_failure_then_confirm(monkeypatch, tmp_path):
    f = tmp_path / '2019-09-03_10-59-51_001.JPG'
    f.write_bytes(b'photo')
    tab, app = _make_date_tab_for_trash([f], is_processing=False)
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append((a, k)) or True, raising=False)
    monkeypatch.setattr(dt, 'send_to_recycle_bin',
                        lambda paths: (0, [(p, '宗卷“wzqzq”没有废纸篓') for p in paths]))

    tab._delete_items([], selected_paths=[str(f)])

    assert f.exists() is False
    assert tab.files_to_process == [] and tab.date_tree.deleted == ['i1']
    assert len(prompts) == 1 and '是否永久删除？删除后无法从回收站恢复。' in prompts[0][0][1]
    assert app.is_processing is False and app.release_calls == 2


# ---------------------------------------------------------------------------
# 「文件不存在」失败改问「是否从序列中删除？」（只移出列表，不碰磁盘）
# ---------------------------------------------------------------------------

def test_results_missing_file_prompts_remove_from_sequence_confirm(monkeypatch, tmp_path):
    missing = str(tmp_path / '2009-01-01 00-00-33.JPG')  # 磁盘上不存在
    item = SimpleNamespace(path=missing)
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    progress_texts = []
    monkeypatch.setattr(rw, 'pulse_progress', lambda w, b, l, text: progress_texts.append(text))
    monkeypatch.setattr(rw, 'delete_files_permanently',
                        lambda *a, **k: pytest.fail('文件不存在时绝不能调用磁盘删除'), raising=False)
    prompts = []

    def _ask(title, body, yes, no, **kw):
        prompts.append((title, body, yes, no, kw))
        return True

    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', _ask, raising=False)
    warns = []
    monkeypatch.setattr(rw.messagebox, 'showwarning', lambda *a, **k: warns.append(a))

    obj._apply_delete_results([item], 0, [(missing, '文件不存在')], [missing])

    assert len(prompts) == 1 and warns == []
    title, body, yes, no, kw = prompts[0]
    assert title == '从序列中删除' and yes == '是' and no == '否'
    assert kw.get('dialog_type') == 'question'
    assert body.endswith('是否从序列中删除？') and '是否永久删除？删除后无法从回收站恢复。' not in body
    assert '已将 0 个文件移至回收站' in body and '2009-01-01 00-00-33.JPG' in body
    assert kw.get('default_yes', False) is False
    assert item not in app.a  # 已从序列移除
    assert any('已从序列中删除' in t and '1' in t for t in progress_texts)
    assert app.acquire_calls == 0 and app.release_calls == 1 and app.is_processing is False


def test_results_missing_file_decline_keeps_in_sequence(monkeypatch, tmp_path):
    missing = str(tmp_path / 'gone.JPG')
    item = SimpleNamespace(path=missing)
    app = _FakeApp()
    app.is_processing = True
    app.a = [item]
    obj = _make_rw(app)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    prompts = []
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append(a) or False, raising=False)

    obj._apply_delete_results([item], 0, [(missing, '文件不存在')], [missing])
    assert len(prompts) == 1 and prompts[0][1].endswith('是否从序列中删除？')
    assert item in app.a and app.release_calls == 1


def test_date_tab_missing_file_confirm_removes_from_list_only(monkeypatch, tmp_path):
    missing = str(tmp_path / '2009-01-01 00-00-33.JPG')
    tab, app = _make_date_tab_for_trash([missing], is_processing=True)
    monkeypatch.setattr(dt, 'delete_files_permanently',
                        lambda *a, **k: pytest.fail('文件不存在时绝不能调用磁盘删除'), raising=False)
    prompts = []
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append((a, k)) or True, raising=False)

    tab._apply_delete_results(0, [(missing, '文件不存在')], [missing])

    assert len(prompts) == 1
    args, kw = prompts[0]
    assert args[1].endswith('是否从序列中删除？') and '是否永久删除？删除后无法从回收站恢复。' not in args[1]
    assert args[0] == '从序列中删除' and args[2] == '是' and args[3] == '否' and kw.get('default_yes') is False
    assert kw.get('dialog_type') == 'question'
    assert tab.files_to_process == [] and tab.date_tree.deleted == ['i1']
    assert '已从序列中删除' in tab.status_var.get() and '1' in tab.status_var.get()
    assert app.acquire_calls == 0 and app.release_calls == 1 and app.is_processing is False


def test_date_tab_missing_file_decline_keeps_row(monkeypatch, tmp_path):
    missing = str(tmp_path / 'gone.JPG')
    tab, app = _make_date_tab_for_trash([missing], is_processing=True)
    prompts = []
    monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append(a) or False, raising=False)
    tab._apply_delete_results(0, [(missing, '文件不存在')], [missing])
    assert len(prompts) == 1 and prompts[0][1].endswith('是否从序列中删除？')
    assert len(tab.files_to_process) == 1 and tab.date_tree.deleted == []
    assert app.release_calls == 1


def test_mixed_missing_and_other_trash_failures_handled_separately(monkeypatch, tmp_path):
    missing = str(tmp_path / 'missing.JPG')
    locked = tmp_path / 'locked.JPG'
    locked.write_bytes(b'locked')  # 真实存在但回收站失败
    item_m = SimpleNamespace(path=missing)
    item_l = SimpleNamespace(path=str(locked))
    app = _FakeApp()
    app.is_processing = True
    app.a = [item_m, item_l]
    obj = _make_rw(app)
    monkeypatch.setattr(rw, 'pulse_progress', lambda *a, **k: None)
    monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw, 'delete_files_permanently',
                        lambda *a, **k: pytest.fail('点否时不应调用永久删除'), raising=False)
    prompts = []

    def _ask(title, body, yes, no, **kw):
        prompts.append(body)
        # 对缺失文件点「是」从序列移除；对真实回收站失败点「否」保留
        return body.endswith('是否从序列中删除？')

    monkeypatch.setattr(rw.messagebox, 'askyesno_labels', _ask, raising=False)
    obj._apply_delete_results(
        [item_m, item_l], 0, [(missing, '文件不存在'), (str(locked), '宗卷没有废纸篓')],
        [missing, str(locked)])

    assert len(prompts) == 2
    assert prompts[0].endswith('是否从序列中删除？')
    assert prompts[1].endswith('是否永久删除？删除后无法从回收站恢复。')
    assert missing not in {i.path for i in app.a}  # 缺失项已移出序列
    assert locked.exists() and str(locked) in {i.path for i in app.a}  # 其它失败文件保留
    assert app.is_processing is False



def test_standard_askyesno_uses_yes_no_buttons(monkeypatch):
    """普通确认框同样使用左「是」右「否」与蓝色 ? 图标"""
    import tkinter as tk
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')
    seen = {}

    def fake_wait(self, window=None):
        target = window or self
        btns = _collect_buttons(target)
        seen['labels'] = [b.cget('text') for b in btns]
        btns[0].invoke()

    monkeypatch.setattr(cmb.tk.Misc, 'wait_window', fake_wait)
    try:
        res = cmb.askyesno('确认删除', '确定要从序列中删除 1 个文件吗？', parent=root)
    finally:
        root.destroy()
    assert res is True and seen['labels'] == ['是', '否']
