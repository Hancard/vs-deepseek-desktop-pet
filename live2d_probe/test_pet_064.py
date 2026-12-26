# -*- coding: utf-8 -*-
"""test_pet_064.py — 0.5.0 watcher 单文件模式：首次就干净时不丢 pending。

## 缺陷

`watcher.py` 的 `watch_single_file()` 用 `pending` 暂存"未送达"的载荷
（0.3.47）。桌宠没起来时：

  ① 文件有错 A → `pending = (sigA, 诊断 A)`，投递失败留在 pending
  ② 用户把文件改**干净** → 这轮 `last_signature is None` 且必须执行
     原来的"干净启动不打扰"分支：只写了 `last_signature = '[]'`，
     **没有清 pending** —— 于是 A 仍挂在那儿
  ③ 桌宠启动 → pending 被投递：对着一个已经干净的文件说"还有 1 个错误"，
     而且 `last_signature` 被写成 A 的签名；"干净"这一版因为 mtime 已
     提交、循环不再重查，**永远不会再播**

这与 0.3.48 修的那条（文件回到已送达的版本、pending 过期）是同一个
不变量：pending 必须始终对应当前文件内容。修法：干净首检分支同时
`pending = None`。

## 判据

全部用真 `watch_single_file`（daemon 线程）+ 真 HTTP 捕获端；
用捕获端返回 500 来模拟"桌宠没起来"（urlopen 对 5xx 抛 HTTPError，
watcher 的 `except Exception: pass` 走的是同一条失败路径），这样不用
停/重绑同一个端口。
"""
import ast
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PASS = FAIL = 0


def check(name, ok, detail=''):
    global PASS, FAIL
    if ok:
        PASS += 1
        print('PASS  %s' % name)
    else:
        FAIL += 1
        print('FAIL  %s  %s' % (name, detail))


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WATCHER = os.path.join(ROOT, 'desktop_pet', 'watcher.py')
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))
sys.path.insert(0, os.path.join(ROOT, 'python_backend'))

ERR_A = 'def f(:\n    pass\n'                 # SyntaxError line 1
ERR_B = 'x = 1\n\ndef g(:\n    pass\n'        # SyntaxError line 3

print('--- 0.5.0 watcher 单文件模式 pending 不变量 ---')

# ===========================================================================
# A 静态
# ===========================================================================
try:
    src = io.open(WATCHER, encoding='utf-8-sig').read()
    try:
        ast.parse(src)
        parse_ok = True
    except SyntaxError as exc:
        parse_ok = False
        bad_parse = repr(exc)
    check('A1 watcher.py 语法可解析', parse_ok,
          '' if parse_ok else bad_parse)
    anchor = 'if is_first_check and error_count == 0:'
    i = src.find(anchor)
    j = src.find('else:', i + len(anchor)) if i >= 0 else -1
    seg = src[i:j] if 0 <= i < j else ''
    check('A2 干净首检分支同时清 pending（不再把过期错误投出去）',
          bool(seg) and 'last_signature = signature' in seg
          and 'pending = None' in seg,
          'seg=%r' % seg[:240])
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

import watcher  # noqa: E402


# ===========================================================================
# B 动态：真 watch_single_file + 真 HTTP 捕获端
# ===========================================================================
def free_port():
    s = socket.socket()
    try:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


class Capture(object):
    """捕获 /push：ok=False 时回 500（模拟"桌宠没起来"，watcher 抛 HTTPError→失败）。"""

    def __init__(self, port):
        outer = self
        self.port = port
        self.ok = False
        self.received = []      # [(ok_at_time, payload_dict)]

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n)
                try:
                    payload = json.loads(raw.decode('utf-8'))
                except Exception:
                    payload = {'__bad__': raw[:200].decode('utf-8', 'replace')}
                outer.received.append((outer.ok, payload))
                if outer.ok:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"pushed"}')
                else:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b'{"error":"down"}')

        self.srv = ThreadingHTTPServer(('127.0.0.1', port), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass

    def delivered(self):
        return [p for ok, p in self.received if ok]


def write(path, text, bump):
    with io.open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)
    ts = time.time() + bump
    os.utime(path, (ts, ts))


def start_watch(path, port):
    t = threading.Thread(target=watcher.watch_single_file,
                         args=(path, port), daemon=True)
    t.start()
    time.sleep(2.0)          # 循环 1.5s 一拍：保证首轮检查已发生
    return t


def stop_watch(path, t):
    try:
        os.remove(path)
    except OSError:
        pass
    t.join(timeout=5.0)
    return not t.is_alive()


def diag_info(p):
    pl = p.get('payload') or {}
    items = pl.get('items') or []
    line = items[0].get('line') if items and isinstance(items[0], dict) else None
    return p.get('type'), pl.get('count'), line


TMP = tempfile.mkdtemp(prefix='airi_test064_')

# B1 缺陷复现：先报错(桌宠没起) → 改干净 → 再起桌宠：不许投过期错误、也不打扰
try:
    port = free_port()
    cap = Capture(port)
    fp = os.path.join(TMP, 'b1.py')
    write(fp, ERR_A, 1)
    th = start_watch(fp, port)           # 首轮：pending=A，投递 500 失败
    write(fp, 'def f():\n    pass\n', 2)  # 改干净
    time.sleep(2.0)                      # 第二轮：干净首检
    cap.ok = True                        # 桌宠起来了
    time.sleep(2.4)
    got = cap.delivered()
    check('B1 报错未送达→文件已改干净→桌宠起来：0 条过期播报（旧码投出 1 个错误）',
          got == [], 'delivered=%r' % (got,))
    check('B1b 线程正常退出', stop_watch(fp, th), 'thread still alive')
    cap.stop()
except Exception as exc:
    check('B1 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# B2 控制组：报错后一直没改，桌宠起来 → 必须补送同一批错误（重试语义不能坏）
try:
    port = free_port()
    cap = Capture(port)
    fp = os.path.join(TMP, 'b2.py')
    write(fp, ERR_A, 1)
    th = start_watch(fp, port)           # 首轮 pending，500 失败
    cap.ok = True
    time.sleep(2.4)
    got = cap.delivered()
    info = [diag_info(p) for p in got]
    check('B2 控制组：错误仍在 → 桌宠起来后补送 1 条 diagnostics(1 个错误/第1行)',
          len(got) == 1 and info[0] == ('diagnostics', 1, 1)
          and got[0] != {} and 'payload' in got[0],
          'info=%r' % (info,))
    check('B2b 线程正常退出', stop_watch(fp, th), 'thread still alive')
    cap.stop()
except Exception as exc:
    check('B2 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# B3 控制组：干净启动不打扰 → 之后写错照常报
try:
    port = free_port()
    cap = Capture(port)
    cap.ok = True
    fp = os.path.join(TMP, 'b3.py')
    write(fp, 'x = 1\n', 1)
    th = start_watch(fp, port)
    n0 = len(cap.delivered())
    write(fp, ERR_A, 2)
    time.sleep(2.1)
    got = cap.delivered()
    info = [diag_info(p) for p in got]
    check('B3 控制组：干净启动 0 条；之后写错照常报 1 条(第1行)',
          n0 == 0 and len(got) == 1 and info[0] == ('diagnostics', 1, 1),
          'n0=%d info=%r' % (n0, info))
    check('B3b 线程正常退出', stop_watch(fp, th), 'thread still alive')
    cap.stop()
except Exception as exc:
    check('B3 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# B4 0.3.48 回归：A 已送达 → 改成 B（投递失败默认）→ 撤回成 A → 桌宠起来后不许重播 B
try:
    port = free_port()
    cap = Capture(port)
    cap.ok = True
    fp = os.path.join(TMP, 'b4.py')
    write(fp, ERR_A, 1)
    th = start_watch(fp, port)           # A 送达
    n_first = len(cap.delivered())
    cap.ok = False
    write(fp, ERR_B, 2)                  # pending=B，送不出去
    time.sleep(2.0)
    write(fp, ERR_A, 3)                  # 撤回成 A（== last_signature）→ pending 清空
    time.sleep(2.0)
    cap.ok = True
    time.sleep(2.3)
    got = cap.delivered()
    check('B4 控制组（0.3.48）：送达 A→改 B 失败→撤回 A→起来后不重播 B（仍只 1 条 A）',
          n_first == 1 and len(got) == 1
          and diag_info(got[0]) == ('diagnostics', 1, 1),
          'n_first=%d info=%r' % (n_first, [diag_info(p) for p in got]))
    check('B4b 线程正常退出', stop_watch(fp, th), 'thread still alive')
    cap.stop()
except Exception as exc:
    check('B4 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# B5 控制组：pending 期间内容又变了（A→B 都没送达）→ 只补送当前 B
try:
    port = free_port()
    cap = Capture(port)
    fp = os.path.join(TMP, 'b5.py')
    write(fp, ERR_A, 1)
    th = start_watch(fp, port)           # pending=A（500）
    write(fp, ERR_B, 2)                  # pending=B（覆盖 A）
    time.sleep(2.0)
    cap.ok = True
    time.sleep(2.4)
    got = cap.delivered()
    info = [diag_info(p) for p in got]
    check('B5 控制组：未送达期间 A→B，最终只送当前 B（1 条，第 3 行）',
          len(got) == 1 and info[0] == ('diagnostics', 1, 3),
          'info=%r' % (info,))
    check('B5b 线程正常退出', stop_watch(fp, th), 'thread still alive')
    cap.stop()
except Exception as exc:
    check('B5 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

try:
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
