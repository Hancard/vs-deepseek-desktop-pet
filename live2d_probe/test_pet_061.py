# -*- coding: utf-8 -*-
"""test_pet_061.py — 0.4.7 并发 POST /settings petSize 时窗口 resize 乱序。

## 缺陷

`POST /settings {petSize}` 在 `settings_lock` 内原子落盘（`_persist_locked`），
但 pywebview 的 `apply_pet_window_size()` 放在**锁外**执行。服务端是多线程的：

  · 线程 A 先收到 130 → 落盘 130 → 进入 resize（被 GUI 线程/慢磁盘拖慢）
  · 线程 B 后收到 150 → 落盘 150 → resize 150 完成
  · 线程 A 慢一步才执行 resize 130 → **窗口变成 130**，而磁盘/内存/响应
    全是 150

实测（monkeypatch `apply_pet_window_size`：130 的 resize sleep 0.35s，150 很快）：
  修复前  completed=[150, 130]，disk=150 mem=150 → 最终窗口 130
  修复后  completed=[130, 150]，disk=150 mem=150 → 最终窗口 150

修法：`_pet_resize_lock` 串行化 resize；进入锁后**重新从 settings 读当前
持久化 petSize** 作为目标（不是本线程落盘时的快照）—— 无论两个线程谁后拿到
锁，最终窗口都等于最后落盘的值。旧行为在锁外直接用 `cur_size`。

本测试覆盖：
  A. 静态不变量：锁存在 / 分支在锁内重读 settings / resize 调用在锁内
  B. 真 ThreadingHTTPServer + 并发 POST 行为（慢 130、快 150）：
     完成顺序、最终窗口目标、磁盘/内存/响应一致
  C. 三次并发（慢 130 → 150 → 120）：最终窗口 = 最后落盘的 120
"""
import ast
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time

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
TMP = tempfile.mkdtemp(prefix='airi_test061_')
os.environ['AIRI_PET_LOG'] = os.path.join(TMP, 'pet.log')
os.environ['AIRI_PET_SETTINGS'] = os.path.join(TMP, 'settings.json')
os.environ['AIRI_PET_CORPUS'] = os.path.join(TMP, 'corpus.jsonc')
os.environ.pop('DEEPSEEK_API_KEY', None)
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))
sys.path.insert(0, os.path.join(ROOT, 'python_backend'))

print('--- 0.4.7 并发 petSize：窗口 resize 串行且以最新落盘值为准 ---')

ST_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'standalone.py'),
                 encoding='utf-8-sig').read()
try:
    st_ast = ast.parse(ST_SRC)
except Exception as exc:
    st_ast = None
    check('A0 standalone.py AST 可解析', False, '%r' % (exc,))

# ===========================================================================
# A 静态不变量
# ===========================================================================
try:
    fn_branch = ''
    if st_ast is not None:
        # 取 `if 'petSize' in msg:` 分支所在函数源码段（按文本切到下一个 if）
        i = ST_SRC.find("if 'petSize' in msg:")
        j = ST_SRC.find("if 'detectIntervalSec' not in msg:", i)
        fn_branch = ST_SRC[i:j] if 0 <= i < j else ''
    check('A1 新增 _pet_resize_lock = threading.Lock()',
          '_pet_resize_lock = threading.Lock()' in ST_SRC)
    check('A2 petSize 分支拿到锁后重读 settings 的当前 petSize（不是本线程快照）',
          'with _pet_resize_lock:' in fn_branch
          and "cur_size = settings.get('petSize', PET_SIZE_DEFAULT)" in fn_branch
          and fn_branch.find('with _pet_resize_lock:')
          < fn_branch.find("cur_size = settings.get('petSize', PET_SIZE_DEFAULT)")
          < fn_branch.find('apply_pet_window_size(cur_size)'),
          fn_branch[:400])
    seg_start = ST_SRC.find('with _pet_resize_lock:')
    seg_end = ST_SRC.find('log(\'[airi-settings] pet window resize', seg_start)
    check('A3 apply_pet_window_size 在锁内调用（锁覆盖整个 resize）',
          0 <= seg_start < seg_end
          and 'apply_pet_window_size(cur_size)' in ST_SRC[seg_start:seg_end],
          'start=%d end=%d' % (seg_start, seg_end))
    i_norm = ST_SRC.find('def _normalize_initial_size():')
    j_norm = ST_SRC.find('threading.Thread(target=_normalize_initial_size', i_norm)
    norm = ST_SRC[i_norm:j_norm] if 0 <= i_norm < j_norm else ''
    check('A4 启动归一化也走 _pet_resize_lock 并按当前 settings 取目标',
          'with _pet_resize_lock:' in norm
          and "settings.get('petSize', PET_SIZE_DEFAULT)" in norm
          and 'apply_pet_window_size(_pct, keep_corner=False)' in norm
          and norm.find('with _pet_resize_lock:')
          < norm.find("settings.get('petSize', PET_SIZE_DEFAULT)")
          < norm.find('apply_pet_window_size(_pct, keep_corner=False)'),
          repr(norm[:300]))
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# B/C 真服务端并发行为
# ===========================================================================
srv = None
try:
    import standalone as st
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    orig_apply = st.apply_pet_window_size
    lock_state = {'done': [], 'guard': threading.Lock(),
                  'enter_130': threading.Event()}

    def fake_apply(pct, keep_corner=True):
        if pct == 130:
            lock_state['enter_130'].set()
            time.sleep(0.35)     # slow first resize
        with lock_state['guard']:
            lock_state['done'].append(pct)
        return True, 'fake %s' % pct

    st.apply_pet_window_size = fake_apply

    def post(pct):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        conn.request('POST', '/settings', body=json.dumps({'petSize': pct}),
                     headers={'Content-Type': 'application/json'})
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return r.status, json.loads(raw)

    def disk_pet():
        with open(os.environ['AIRI_PET_SETTINGS'], encoding='utf-8') as fh:
            return json.load(fh).get('petSize')

    # ---- B: A=130 slow, B=150 fast ----
    res = {}

    def first():
        res[130] = post(130)

    th = threading.Thread(target=first)
    th.start()
    entered = lock_state['enter_130'].wait(5)
    t0 = time.time()
    res[150] = post(150)
    th.join(timeout=8)
    elapsed = time.time() - t0
    check('B1 两个并发 POST 都返回 200 且已保存',
          entered and res.get(130, (0,))[0] == 200
          and res.get(150, (0,))[0] == 200
          and res[130][1].get('saved') is True
          and res[150][1].get('saved') is True,
          'entered=%s res=%r' % (entered, res))
    check('B2 resize 串行完成且顺序为 [130, 150]（旧码为 [150, 130]）',
          lock_state['done'] == [130, 150], 'done=%r' % (lock_state['done'],))
    check('B3 最终窗口尺寸 = 最后落盘的 150%（磁盘/内存/响应一致）',
          disk_pet() == 150 and st.settings.get('petSize') == 150
          and lock_state['done'] and lock_state['done'][-1] == 150
          and res[150][1].get('petSize') == 150,
          'disk=%r mem=%r done=%r r150=%r'
          % (disk_pet(), st.settings.get('petSize'), lock_state['done'],
             res.get(150)))
    check('B4 后一个请求确实等前一个 resize 释放（串行而非并行）',
          elapsed >= 0.25, 'elapsed=%.3f' % elapsed)

    # ---- C: 三次并发：慢 130 持锁期间又落盘 150、120 → 最终 120 ----
    lock_state['done'] = []
    lock_state['enter_130'] = threading.Event()
    res3 = {}

    def first3():
        res3[130] = post(130)

    th3 = threading.Thread(target=first3)
    th3.start()
    entered3 = lock_state['enter_130'].wait(5)
    # 130 还在慢 resize 里：150 落盘后在锁上等；120 落盘后也在锁上等
    r150 = post(150)
    r120 = post(120)
    th3.join(timeout=8)
    check('C1 三次 POST 全部 200/saved',
          entered3 and res3.get(130, (0,))[0] == 200
          and r150[0] == 200 and r120[0] == 200,
          'res3=%r r150=%r r120=%r' % (res3, r150, r120))
    check('C2 最终窗口目标 = 最后落盘的 120（等待者按当前 settings 定目标）',
          disk_pet() == 120 and st.settings.get('petSize') == 120
          and lock_state['done'] and lock_state['done'][-1] == 120,
          'disk=%r mem=%r done=%r'
          % (disk_pet(), st.settings.get('petSize'), lock_state['done']))
except Exception as exc:
    check('B/C 段未崩', False, '%s: %r' % (type(exc).__name__, exc))
finally:
    try:
        if srv is not None:
            srv.shutdown()
    except Exception:
        pass
    try:
        st.apply_pet_window_size = orig_apply
    except Exception:
        pass
    shutil.rmtree(TMP, ignore_errors=True)

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
