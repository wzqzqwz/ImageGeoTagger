"""一键全平台打包（--all）编排逻辑回归测试（mock gh 命令，不访问真实网络）"""

import base64
import importlib.util
import json
import os
import subprocess
import tarfile
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'scripts', 'build_cross_platform.py')
VER = '9.9.9'
SHA = 'a' * 40


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location('build_cross_platform_all', SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _make_root(tmp_path, ver=VER):
    root = tmp_path / 'repo'
    root.mkdir(exist_ok=True)
    (root / '__init__.py').write_text(f'__version__ = "{ver}"\n', encoding='utf-8')
    return str(root)


def _fake_artifact_payloads():
    """生成各格式的最小合法文件内容"""
    import io
    def _zip(entry):
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, 'w') as zf:
            zf.writestr(entry, b'payload-' * 20)
        return bio.getvalue()
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode='w:gz') as tf:
        ti = tarfile.TarInfo('ImageGeoTagger/ImageGeoTagger')
        data = b'elf-binary-' * 20
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    import plistlib
    mzip = io.BytesIO()
    with zipfile.ZipFile(mzip, 'w') as zf:
        zf.writestr('ImageGeoTagger.app/Contents/Info.plist', plistlib.dumps({
            'CFBundleExecutable': 'ImageGeoTagger',
            'LSMinimumSystemVersion': '11.0',
        }))
        zf.writestr('ImageGeoTagger.app/Contents/MacOS/ImageGeoTagger',
                    b'mach-o ' + b'exiftool/perl/bin/perl')
    return {
        'ImageGeoTagger_v{ver}_macOS.pkg': b'xar!' + b'0' * 200,
        'ImageGeoTagger_v{ver}_macOS.zip': mzip.getvalue(),
        'ImageGeoTagger_v{ver}_win64.zip': _zip('ImageGeoTagger.exe'),
        'ImageGeoTagger_v{ver}_linux-x86_64.deb': b'!<arch>\n' + b'0' * 200,
        'ImageGeoTagger_v{ver}_linux-x86_64.tar.gz': bio.getvalue(),
    }


class FakeGh:
    """模拟 gh CLI 的可配置响应器"""

    def __init__(self, ver=VER, workflow_text=None, url_in_dispatch=True,
                 run_list_sequences=None, conclusions=('success',), fail_download=False):
        self.ver = ver
        self.workflow_text = workflow_text if workflow_text is not None else (
            'jobs:\n  build-macos:\n  steps:\n    - run: python scripts/build_cross_platform.py\n')
        self.url_in_dispatch = url_in_dispatch
        self.run_list_sequences = run_list_sequences or []
        self.run_lists_returned = []
        self.conclusions = list(conclusions)
        self.view_calls = 0
        self.fail_download = fail_download
        self.calls = []
        self.downloaded = False
        self.uploaded = None

    def __call__(self, cmd, **kw):
        assert cmd[0] == '/fake/gh'
        args = cmd[1:]
        self.calls.append(args)

        def ok(out=''):
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr='')

        def fail(msg):
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=msg)

        if args[:2] == ['auth', 'status']:
            return ok('Logged in')
        if args[0] == 'api' and '/commits/' in args[1]:
            return ok(SHA)
        if args[0] == 'api' and '/contents/.github/workflows/build_packages.yml' in args[1]:
            self.workflow_api_path = args[1]
            return ok(json.dumps({'content': base64.b64encode(self.workflow_text.encode()).decode()}))
        if args[0] == 'api' and '/contents/__init__.py' in args[1]:
            body = f'__version__ = "{self.ver}"\n'
            return ok(json.dumps({'content': base64.b64encode(body.encode()).decode()}))
        if args[:2] == ['run', 'list']:
            if self.run_list_sequences:
                data = self.run_list_sequences.pop(0)
            else:
                data = []
            self.run_lists_returned.append(data)
            return ok(json.dumps(data))
        if args[:2] == ['workflow', 'run']:
            return ok('https://github.com/wzqzqwz/ImageGeoTagger/actions/runs/1001\n' if self.url_in_dispatch else '')
        if args[:2] == ['run', 'view']:
            self.view_calls += 1
            if self.view_calls == 1:
                data = {'status': 'in_progress', 'conclusion': '',
                        'jobs': [{'name': 'Build macOS', 'status': 'in_progress', 'conclusion': ''}]}
            else:
                conc = self.conclusions[0]
                data = {'status': 'completed', 'conclusion': conc,
                        'jobs': [{'name': 'Build macOS', 'status': 'completed', 'conclusion': conc}]}
            return ok(json.dumps(data))
        if args[:2] == ['run', 'download']:
            if self.fail_download:
                return fail('network error')
            self.downloaded = True
            d = args[args.index('--dir') + 1]
            for idx, (name, blob) in enumerate(_fake_artifact_payloads().items()):
                sub = os.path.join(d, f'artifact-{idx}')
                os.makedirs(sub, exist_ok=True)
                with open(os.path.join(sub, name.format(ver=self.ver)), 'wb') as f:
                    f.write(blob)
            return ok('')
        if args[:2] == ['release', 'upload']:
            self.uploaded = args
            return ok('')
        return fail('unexpected gh args: ' + repr(args))

    def patch_subprocess(self, monkeypatch, mod):
        monkeypatch.setattr(mod.subprocess, 'run', self.__call__)


def _no_sleep(_s):
    return None


def test_all_happy_path_with_stale_run_trap_and_upload(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    # URL 未回显时走 run list 匹配：旧 run 999 与本次同 SHA 但在 before_ids 中，绝不能误选
    fake = FakeGh(url_in_dispatch=False, run_list_sequences=[
        [{'databaseId': 999, 'headSha': SHA, 'status': 'completed', 'conclusion': 'success'}],  # before
        [{'databaseId': 999, 'headSha': SHA, 'status': 'completed', 'conclusion': 'success'}],  # poll 1 尚未出现
        [{'databaseId': 1001, 'headSha': SHA, 'status': 'in_progress'},
         {'databaseId': 999, 'headSha': SHA, 'status': 'completed', 'conclusion': 'success'}],
    ])
    fake.patch_subprocess(monkeypatch, mod)
    # .pkg 为假字节不展开校验（真实 _verify_macos_pkg_bundled_perl 由 round75 测试覆盖）；
    # .macOS.zip 已构造含 Info.plist 与内置 Perl 标记，走真实 zip 门禁。
    monkeypatch.setattr(mod, '_verify_macos_pkg_bundled_perl', lambda p: None)
    out_dir = tmp_path / 'collected'
    outs = mod.run_all_platforms(
        root, out_dir=str(out_dir), upload=True, poll_interval=0, sleep_fn=_no_sleep, gh='/fake/gh')

    assert len(outs) == 5
    for p in outs:
        assert os.path.isfile(p) and os.path.dirname(p) == str(out_dir)
    assert fake.downloaded and fake.uploaded is not None
    assert '--clobber' in fake.uploaded and 'v9.9.9' in fake.uploaded
    uploaded_files = [a for a in fake.uploaded if a.endswith(('.pkg', '.zip', '.deb', '.tar.gz'))]
    assert len(uploaded_files) == 5  # 不携带 src.tar.gz / src.zip
    sums_files = list(out_dir.glob('*_all_platforms_SHA256SUMS.txt'))
    assert len(sums_files) == 1
    assert sums_files[0].read_text(encoding='utf-8').count('\n') == 5


def test_all_url_fast_path_does_not_rely_on_run_list(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    fake = FakeGh(url_in_dispatch=True, run_list_sequences=[
        [{'databaseId': 1001, 'headSha': SHA, 'status': 'in_progress'}],  # before 查询若拿到它，也能用 URL 里的新 ID
    ])
    # URL 快路径下 before_ids 返回空列表
    fake.run_list_sequences = [[], []]
    fake.patch_subprocess(monkeypatch, mod)
    outs = mod.run_all_platforms(root, out_dir=str(tmp_path / 'out'), poll_interval=0, sleep_fn=_no_sleep, gh='/fake/gh')
    assert len(outs) == 5 and fake.downloaded and fake.uploaded is None


def test_all_failed_ci_never_downloads_or_uploads(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    fake = FakeGh(conclusions=('failure',))
    fake.patch_subprocess(monkeypatch, mod)
    with pytest.raises(RuntimeError, match='未下载也未上传'):
        mod.run_all_platforms(root, out_dir=str(tmp_path / 'out'), upload=True,
                              poll_interval=0, sleep_fn=_no_sleep, gh='/fake/gh')
    assert not fake.downloaded and fake.uploaded is None
    assert not list((tmp_path / 'out').glob('*')) if (tmp_path / 'out').exists() else True


def test_all_old_tag_preflight_rejected_without_dispatch(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    fake = FakeGh(workflow_text='jobs:\n  build-windows:\n    steps:\n      - run: pyinstaller ImageGeoTagger.spec\n')
    fake.patch_subprocess(monkeypatch, mod)
    with pytest.raises(RuntimeError, match='尚不支持三平台一键构建'):
        mod.run_all_platforms(root, ref='v3.1.68', out_dir=str(tmp_path / 'out'), gh='/fake/gh')
    assert not any(c[:2] == ['workflow', 'run'] for c in fake.calls)
    assert '.github/workflows/build_packages.yml?ref=' in fake.workflow_api_path


def test_all_upload_version_mismatch_aborts_before_dispatch(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path, ver='9.9.9')
    fake = FakeGh(ver='9.9.8')  # 远端 ref 版本与本地不一致
    fake.patch_subprocess(monkeypatch, mod)
    with pytest.raises(RuntimeError, match='版本 9.9.8 与本地版本 9.9.9 不一致'):
        mod.run_all_platforms(root, out_dir=str(tmp_path / 'out'), upload=True, gh='/fake/gh')
    assert not any(c[:2] == ['workflow', 'run'] for c in fake.calls)


def test_collect_rejects_corrupt_zip_and_leaves_out_dir_untouched(mod, tmp_path):
    dl = tmp_path / 'dl'
    dl.mkdir()
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    sentinel = out_dir / 'keep.txt'
    sentinel.write_text('original', encoding='utf-8')
    payloads = _fake_artifact_payloads()
    for name, blob in payloads.items():
        name = name.format(ver=VER)
        (dl / name).write_bytes(blob)
    # 损坏 zip
    (dl / f'ImageGeoTagger_v{VER}_win64.zip').write_bytes(b'PK\x05\x06 corrupted bytes...')
    with pytest.raises(Exception):
        mod.collect_and_verify_artifacts(str(dl), VER, str(out_dir))
    # 所有验证在写入 out_dir 之前完成：未拷贝进任何安装包，sentinel 原样保留
    assert sorted(os.listdir(out_dir)) == ['keep.txt']
    assert sentinel.read_text(encoding='utf-8') == 'original'


def test_collect_missing_artifact_reports_count(mod, tmp_path):
    dl = tmp_path / 'dl'
    dl.mkdir()
    with pytest.raises(RuntimeError, match='匹配到 0 个'):
        mod.collect_and_verify_artifacts(str(dl), VER, str(tmp_path / 'out'))


def test_find_perl_image_dir_homebrew_cellar(mod, tmp_path, monkeypatch):
    # 真实 Homebrew 13.68 布局：bin/exiftool 是 shell wrapper，真脚本在 libexec/bin/exiftool，
    # 模块在 libexec/lib/perl5/Image/ExifTool.pm
    cellar = tmp_path / 'Cellar' / 'exiftool' / '13.68'
    wrapper = cellar / 'bin' / 'exiftool'
    real_ex = cellar / 'libexec' / 'bin' / 'exiftool'
    img = cellar / 'libexec' / 'lib' / 'perl5' / 'Image'
    for d in (wrapper.parent, real_ex.parent, img):
        d.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(f'#!/bin/sh\nPERL5LIB={cellar}/libexec/lib/perl5 exec {real_ex} "$@"\n')
    real_ex.write_text("#!/usr/bin/env perl\nmy $version = '13.68';\nuse Image::ExifTool;\n")
    (img / 'ExifTool.pm').write_text('package Image::ExifTool;\n1;\n')
    (cellar / 'libexec' / 'lib' / 'perl5' / 'File').mkdir(parents=True)
    (cellar / 'libexec' / 'lib' / 'perl5' / 'File' / 'RandomAccess.pm').write_text('1;\n')
    monkeypatch.setattr(mod.shutil, 'which', lambda name: None)  # 强制不走 PATH perl

    found = mod._find_perl_image_dir(str(wrapper))
    assert found == str(img)
    script = mod._resolve_real_exiftool_script(str(wrapper), found)
    assert script == str(real_ex)  # 不能选成 bin/exiftool shell wrapper

    root = tmp_path / 'proj'
    (root / 'exiftool').mkdir(parents=True)
    # 模拟 script 不存在、img_dst 不存在，并从真实路径读取 shebang 验证（_check_exe_ver mock 掉避免运行 perl）
    monkeypatch.setattr(mod.shutil, 'which', lambda name: str(wrapper) if name == 'exiftool' else None)
    monkeypatch.setattr(mod, '_check_exe_ver', lambda cmd, label: '13.68')
    mod.prepare_exiftool_posix(str(root))
    dst_ex = root / 'exiftool' / 'exiftool'
    assert dst_ex.read_text(encoding='utf-8').startswith('#!/usr/bin/env perl')
    assert (root / 'exiftool' / 'lib' / 'Image' / 'ExifTool.pm').is_file()
    assert (root / 'exiftool' / 'lib' / 'File' / 'RandomAccess.pm').is_file()


def test_all_upload_blocked_when_macos_zip_lacks_bundled_perl(mod, tmp_path, monkeypatch):
    import io
    import zipfile
    root = _make_root(tmp_path)
    fake = FakeGh()
    fake.patch_subprocess(monkeypatch, mod)
    monkeypatch.setattr(mod, '_verify_macos_pkg_bundled_perl', lambda p: None)

    # 让 FakeGh 下载下来的 macOS.zip 不含内置 Perl（旧 CI 行为）
    bad_zip_io = io.BytesIO()
    with zipfile.ZipFile(bad_zip_io, 'w') as zf:
        zf.writestr('ImageGeoTagger.app/Contents/Info.plist',
                    b'<?xml version="1.0"?><plist><dict>'
                    b'<key>CFBundleExecutable</key><string>ImageGeoTagger</string>'
                    b'<key>LSMinimumSystemVersion</key><string>10.15</string>'
                    b'</dict></plist>')
        zf.writestr('ImageGeoTagger.app/Contents/MacOS/ImageGeoTagger', b'no perl marker')
    orig_fake_call = fake.__call__

    def wrapped_gh(cmd, **kw):
        res = orig_fake_call(cmd, **kw)
        if cmd[1:3] == ['run', 'download'] and res.returncode == 0:
            # 覆盖刚写入的假 macOS.zip 为坏包
            d = cmd[cmd.index('--dir') + 1]
            for sub in os.listdir(d):
                for fn in os.listdir(os.path.join(d, sub)):
                    if fn.endswith('_macOS.zip'):
                        with open(os.path.join(d, sub, fn), 'wb') as fh:
                            fh.write(bad_zip_io.getvalue())
        return res

    monkeypatch.setattr(mod.subprocess, 'run', wrapped_gh)
    with pytest.raises(Exception):
        mod.run_all_platforms(
            root, out_dir=str(tmp_path / 'out'), upload=True,
            poll_interval=0, sleep_fn=_no_sleep, gh='/fake/gh')
    assert fake.uploaded is None

    # 显式允许无内置 Perl 开关时可上传
    mod.run_all_platforms(
        root, out_dir=str(tmp_path / 'out2'), upload=True,
        poll_interval=0, sleep_fn=_no_sleep, gh='/fake/gh',
        allow_system_perl_macos=True)
    assert fake.uploaded is not None


def test_cli_platform_all_routes_to_run_all(mod, monkeypatch):
    called = {}
    monkeypatch.setattr(mod, 'run_all_platforms', lambda root, **kw: called.update(root=root, **kw) or [])
    mod.main(['--platform', 'all', '--ref', 'master', '--out-dir', '/tmp/igt-x'])
    assert called['ref'] == 'master' and called['out_dir'] == '/tmp/igt-x'
