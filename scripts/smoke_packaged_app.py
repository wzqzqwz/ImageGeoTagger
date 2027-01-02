#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已构建的 PyInstaller 单文件可执行程序做隔离冒烟测试（Windows / Linux / macOS 通用）。

验证内容：
1. 隔离 ``IMAGE_TAGGER_DATA_DIR`` 与临时解包目录 ``TMPDIR``/``TEMP`` 启动程序，
   持续 12 秒进程未提前退出；
2. 在进程解包的 ``_MEI*`` 目录中找到随包内置的 ExifTool，直接执行 ``-ver``
   确认其能真正运行（Windows 为 exiftool.exe，Linux/macOS 为 Perl 脚本 exiftool）。
   传入 ``--require-bundled-perl``（macOS 官方包强制）时，还必须存在内置
   ``exiftool/perl/bin/perl``，并在清空宿主 ``PERL5LIB``/``PERL5OPT``、把 ``PATH``
   指向空目录的环境中用内置 perl 执行 ``-ver``，杜绝回退宿主 Perl 造成假阳性；
3. 确认已生成 ``imagegeotagger.log`` 且不含未捕获 ``Traceback``（日志缺失视为
   日志初始化回归，直接失败）；
4. 结束时清理整个进程树（Windows 用 taskkill /T /F，POSIX 先 terminate 后 kill）。
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time


def _terminate_tree(proc):
    if proc.poll() is not None:
        return
    try:
        if sys.platform == 'win32':
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, stdin=subprocess.DEVNULL)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    except Exception as exc:
        print('WARN terminate failed:', exc)


def _check_app_log(data_dir):
    """确认 app 启动后已生成 ``imagegeotagger.log`` 且不含未捕获 Traceback。

    日志文件缺失视为日志初始化回归（``utils.logging_utils.setup_logging``
    未执行或写文件失败），直接抛 SystemExit 让发布门禁失败。
    """
    log_file = os.path.join(data_dir, 'imagegeotagger.log')
    if not os.path.isfile(log_file):
        raise SystemExit(
            'FAIL: app log not created at ' + log_file
            + ' (setup_logging may have failed)')
    with open(log_file, encoding='utf-8', errors='replace') as log_f:
        txt = log_f.read()
    if 'Traceback (most recent call last)' in txt:
        raise SystemExit('FAIL: Traceback in app log:\n' + txt[-2000:])
    print('app log OK, bytes:', len(txt))


def _find_bundled_exiftool(mei_dirs):
    for d in mei_dirs:
        for cand in (
                os.path.join(d, 'exiftool', 'exiftool.exe'),
                os.path.join(d, 'exiftool', 'exiftool'),
                os.path.join(d, 'exiftool', 'exiftool(-k).exe')):
            if os.path.isfile(cand):
                return cand
    return None


def _check_bundled_exiftool(mei_dirs, require_bundled_perl=False):
    """运行内置 ExifTool -ver；失败抛 SystemExit，成功返回版本字符串。"""
    found = _find_bundled_exiftool(mei_dirs)
    if not found:
        raise SystemExit(f'FAIL: bundled exiftool not found under {mei_dirs}')

    env = None
    if require_bundled_perl:
        perl_bin = None
        for base in [os.path.dirname(found)] + [os.path.join(d, 'exiftool') for d in mei_dirs]:
            cand = os.path.join(base, 'perl', 'bin', 'perl')
            if os.path.isfile(cand):
                perl_bin = cand
                break
        if not perl_bin or not os.access(perl_bin, os.X_OK):
            raise SystemExit(
                f'FAIL: bundled Perl (exiftool/perl/bin/perl) not found or not executable '
                f'under {mei_dirs}; refusing fallback to host Perl')
        env = dict(os.environ)
        for k in ('PERL5LIB', 'PERL5OPT', 'PERLLIB'):
            env.pop(k, None)
        ver_cmd = [perl_bin, found, '-ver']
    else:
        ver_cmd = [found, '-ver']

    if env is not None:
        # 空 PATH 目录证明内置 Perl + ExifTool 不依赖宿主 perl/exiftool 路径
        with tempfile.TemporaryDirectory(prefix='igt-smoke-empty-path-') as empty_bin:
            env['PATH'] = empty_bin
            ver = subprocess.run(
                ver_cmd, capture_output=True, text=True, timeout=30,
                stdin=subprocess.DEVNULL, env=env)
    else:
        ver = subprocess.run(
            ver_cmd, capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL)

    print('bundled exiftool path:', found)
    print('bundled exiftool -ver:', ver.returncode,
          ver.stdout.strip(), ver.stderr.strip())
    if ver.returncode != 0 or not ver.stdout.strip()[:1].isdigit():
        raise SystemExit('FAIL: bundled exiftool did not run correctly')
    return ver.stdout.strip()


def main():
    # Windows runner 管道默认 cp1252，错误日志含非 cp1252 字符时避免二次 UnicodeEncodeError
    for _name in ('stdout', 'stderr'):
        _s = getattr(sys, _name, None)
        if _s is not None and hasattr(_s, 'reconfigure'):
            try:
                _s.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass
    parser = argparse.ArgumentParser(description='Isolated smoke test for packaged ImageGeoTagger')
    parser.add_argument('exe', help='path to packaged executable')
    parser.add_argument('--require-bundled-perl', action='store_true',
                        help='require bundled exiftool/perl/bin/perl and run exiftool via it (macOS official builds)')
    args = parser.parse_args()
    exe = os.path.abspath(args.exe)
    if not os.path.isfile(exe):
        raise SystemExit(f'FAIL: executable not found: {exe}')
    data_dir = tempfile.mkdtemp(prefix='igt-smoke-data-')
    tmp_root = tempfile.mkdtemp(prefix='igt-smoke-tmp-')
    env = dict(os.environ)
    env['IMAGE_TAGGER_DATA_DIR'] = data_dir
    env['TMPDIR'] = tmp_root
    env['TEMP'] = tmp_root
    env['TMP'] = tmp_root

    out_path = os.path.join(data_dir, 'stdout.log')
    err_path = os.path.join(data_dir, 'stderr.log')
    with open(out_path, 'wb') as out_f, open(err_path, 'wb') as err_f:
        proc = subprocess.Popen([exe], env=env, stdout=out_f, stderr=err_f)
        print(f'started pid={proc.pid} exe={exe}', flush=True)
        try:
            time.sleep(12)
            rc = proc.poll()
            if rc is not None:
                print('stdout:', open(out_path, 'rb').read().decode('utf-8', 'replace')[-2000:])
                print('stderr:', open(err_path, 'rb').read().decode('utf-8', 'replace')[-2000:])
                raise SystemExit(f'FAIL: app exited early rc={rc}')
            print(f'OK: app alive after 12s (pid={proc.pid})')

            mei_dirs = sorted(
                (os.path.join(tmp_root, d) for d in os.listdir(tmp_root)
                 if d.startswith('_MEI')),
                key=lambda p: os.path.getmtime(p), reverse=True)
            _check_bundled_exiftool(
                mei_dirs, require_bundled_perl=args.require_bundled_perl)

            _check_app_log(data_dir)
            print('SMOKE PASSED')
        finally:
            _terminate_tree(proc)
            shutil.rmtree(data_dir, ignore_errors=True)
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == '__main__':
    main()
