#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已构建的 PyInstaller 单文件可执行程序做隔离冒烟测试（Windows / Linux 通用）。

验证内容：
1. 隔离 ``IMAGE_TAGGER_DATA_DIR`` 与临时解包目录 ``TMPDIR``/``TEMP`` 启动程序，
   持续 12 秒进程未提前退出；
2. 在进程解包的 ``_MEI*`` 目录中找到随包内置的 ExifTool，直接执行 ``-ver``
   确认其能真正运行（Windows 为 exiftool.exe，Linux 为 Perl 脚本 exiftool）；
3. 若已生成 ``imagegeotagger.log`` 则确认不含未捕获 ``Traceback``；
4. 结束时清理整个进程树（Windows 用 taskkill /T /F，POSIX 先 terminate 后 kill）。
"""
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


def main():
    # Windows runner 管道默认 cp1252，错误日志含非 cp1252 字符时避免二次 UnicodeEncodeError
    for _name in ('stdout', 'stderr'):
        _s = getattr(sys, _name, None)
        if _s is not None and hasattr(_s, 'reconfigure'):
            try:
                _s.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass
    if len(sys.argv) < 2:
        raise SystemExit('usage: smoke_packaged_app.py <path-to-executable>')
    exe = os.path.abspath(sys.argv[1])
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
            found = None
            for d in mei_dirs:
                for cand in (
                        os.path.join(d, 'exiftool', 'exiftool.exe'),
                        os.path.join(d, 'exiftool', 'exiftool'),
                        os.path.join(d, 'exiftool', 'exiftool(-k).exe')):
                    if os.path.isfile(cand):
                        found = cand
                        break
                if found:
                    break
            if not found:
                print('tmp_root entries:', os.listdir(tmp_root))
                raise SystemExit(f'FAIL: bundled exiftool not found under {mei_dirs}')

            ver = subprocess.run(
                [found, '-ver'], capture_output=True, text=True,
                timeout=30, stdin=subprocess.DEVNULL)
            print('bundled exiftool path:', found)
            print('bundled exiftool -ver:', ver.returncode,
                  ver.stdout.strip(), ver.stderr.strip())
            if ver.returncode != 0 or not ver.stdout.strip()[:1].isdigit():
                raise SystemExit('FAIL: bundled exiftool did not run correctly')

            log_file = os.path.join(data_dir, 'imagegeotagger.log')
            if os.path.isfile(log_file):
                txt = open(log_file, encoding='utf-8', errors='replace').read()
                if 'Traceback (most recent call last)' in txt:
                    raise SystemExit('FAIL: Traceback in app log:\n' + txt[-2000:])
                print('app log OK, bytes:', len(txt))
            else:
                print('WARN: app log not yet created at', log_file)
            print('SMOKE PASSED')
        finally:
            _terminate_tree(proc)
            shutil.rmtree(data_dir, ignore_errors=True)
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == '__main__':
    main()
