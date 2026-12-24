# -*- coding: utf-8 -*-
"""test_pet_062.py — 0.4.8 GET /settings 的"读盘+合并内存"与 POST 落盘并发时
旧盘快照把内存新值盖回去（0.4.7 修的是 resize 顺序，这是同一个症状的另一半）。

## 缺陷

`settings_payload()` 旧写法在 **锁外**读盘、再进 `settings_lock` 把整份快照
覆盖到内存 `settings`。服务端是多线程的：

  ① GET 线程读到旧盘快照（petSize=100）
  ② POST 线程落盘 130（内存也 130）并释放 settings_lock
  ③ GET 线程这时才进锁，把旧快照 100 盖回内存

结果 **内存 100 / 磁盘 130**。紧接着 POST 分支在 `_pet_resize_lock` 里重读
`settings['petSize']` 当 resize 目标时，就会把窗口改成 100，而磁盘与本次
响应都是 130（旧码实测 target=100，响应 petSize=130）。

修法：`settings_payload()` 把读盘与合并放进**同一把 settings_lock** 里整段
原子完成。

## 覆盖

  A. 静态/AST：`settings_payload` 的 `_settings_from_disk()` 与 return 都在
     `with settings_lock:` 之内
  B. 真 ThreadingHTTPServer + 事件阻塞：GET 读到旧快照后卡住 → POST 落盘
     petSize=130 → 放行 GET → 断言内存/磁盘/响应一致（旧码内存=100）
  C. 同构验证 detectIntervalSec（同一个函数，不是只修一个键）
  D. 用户可见后果：POST 分支的 resize 目标 `apply_pet_window_size` 收到的是
     旧值 100（旧码）还是 130（修复后）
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
TMP = tempfile.mkdtemp(prefix='airi_test062_')
os.environ['AIRI_PET_LOG'] = os.path.join(TMP, 'pet.log')
os.environ['AIRI_PET_SETTINGS'] = os.path.join(TMP, 'settings.json')
os.environ['AIRI_PET_CORPUS'] = os.path.join(TMP, 'corpus.jsonc')
os.environ.pop('DEEPSEEK_API_KEY', None)
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))
sys.path.insert(0, os.path.join(ROOT, 'python_backend'))

print('--- 0.4.8 GET /settings 读盘合并 vs POST 落盘：内存不许被旧快照盖回 ---')

ST_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'standalone.py'),
                 encoding='utf-8-sig').read()

# ===========================================================================
# A 静态 / AST 不变量
# ===========================================================================
try:
    st_ast = ast.parse(ST_SRC)
    fn_node = None
    for node in st_ast.body:
        if isinstance(node, ast.FunctionDef) and node.name == 'settings_payload':
            fn_node = node
            break
    check('A0 settings_payload 函数存在', fn_node is not None)

    with_nodes = [n for n in ast.walk(fn_node) if isinstance(n, ast.With)] \
        if fn_node is not None else []
    lock_with = None
    for w in with_nodes:
        for item in w.items:
            ce = item.context_expr
            if isinstance(ce, ast.Name) and ce.id == 'settings_lock':
                lock_with = w
    check('A1 settings_payload 里有 with settings_lock', lock_with is not None)

    calls = []
    rets = []
    if lock_with is not None:
        for n in ast.walk(lock_with):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == '_settings_from_disk'):
                calls.append(n)
            if isinstance(n, ast.Return):
                rets.append(n)
    check('A2 读盘 _settings_from_disk 与 return 都在 with settings_lock 内',
          bool(calls) and bool(rets), 'calls=%d rets=%d' % (len(calls), len(rets)))
    if fn_node is not None:
        # 函数体顶层（不在 with 里）不许出现读盘调用：否则又是"锁外读、锁里写"
        top_calls = []
        for stmt in fn_node.body:
            if isinstance(stmt, ast.With):
                continue
            for n in ast.walk(stmt):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                        and n.func.id == '_settings_from_disk'):
                    top_calls.append(n)
        check('A3 函数体顶层没有锁外读盘调用', not top_calls,
              'top_calls=%d' % len(top_calls))
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# B / C / D 真服务端并发
# ===========================================================================
srv = None
orig_sfd = None
orig_apply = None
orig_resize_lock = None
try:
    import standalone as st
    from http.server import ThreadingHTTPServer

    SETTINGS = os.environ['AIRI_PET_SETTINGS']

    def reset_settings(pet=100, detect=30):
        with open(SETTINGS, 'w', encoding='utf-8') as fh:
            json.dump({'detectIntervalSec': detect, 'openCorpusSeq': 0,
                       'petSize': pet}, fh)
        st.settings = st.load_settings()

    def disk():
        with open(SETTINGS, encoding='utf-8') as fh:
            return json.load(fh)

    reset_settings()
    orig_sfd = st._settings_from_disk
    orig_apply = st.apply_pet_window_size
    orig_resize_lock = st._pet_resize_lock

    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def http_get():
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        conn.request('GET', '/settings')
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return r.status, json.loads(raw)

    def http_post(obj):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        conn.request('POST', '/settings', body=json.dumps(obj),
                     headers={'Content-Type': 'application/json'})
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return r.status, json.loads(raw)

    # ---------- 确定性竞态装置：第一次读盘拿到旧快照后卡住 ----------
    race = {'paused': False, 'entered': None, 'gate': None}

    def make_race():
        race['paused'] = False
        race['entered'] = threading.Event()
        race['gate'] = threading.Event()

        def patched():
            snap = orig_sfd()
            if not race['paused']:
                race['paused'] = True
                race['entered'].set()
                race['gate'].wait(6)
            return snap
        st._settings_from_disk = patched

    def restore_sfd():
        st._settings_from_disk = orig_sfd

    # ---------- B: petSize ----------
    reset_settings(pet=100)
    make_race()
    b_get = {}

    def b_get_run():
        try:
            b_get['r'] = http_get()
        except Exception as exc:
            b_get['err'] = repr(exc)

    tg = threading.Thread(target=b_get_run)
    tg.start()
    entered = race['entered'].wait(5)
    b_post = {}

    def b_post_run():
        try:
            b_post['r'] = http_post({'petSize': 130})
        except Exception as exc:
            b_post['err'] = repr(exc)

    tp = threading.Thread(target=b_post_run)
    tp.start()
    time.sleep(0.45)          # 旧码：POST 此刻已完成；新码：等 settings_lock
    race['gate'].set()
    tg.join(timeout=8)
    tp.join(timeout=8)
    restore_sfd()
    d = disk()
    check('B1 GET/POST 都返回 200（saved=True, petSize=130）',
          entered and b_get.get('r', (0,))[0] == 200
          and b_post.get('r', (0,))[0] == 200
          and b_post['r'][1].get('saved') is True
          and b_post['r'][1].get('petSize') == 130,
          'get=%r post=%r' % (b_get, b_post))
    check('B2 并发后内存 == 磁盘 == 130（旧码内存被旧快照盖回 100）',
          st.settings.get('petSize') == 130 and d.get('petSize') == 130,
          'mem=%r disk=%r' % (st.settings.get('petSize'), d.get('petSize')))
    check('B3 GET 自己读到的要么是并发前的 100、要么是落盘后的 130，不是垃圾',
          b_get.get('r', (0, {None: None}))[1].get('petSize') in (100, 130),
          repr(b_get))

    # ---------- C: detectIntervalSec 同构 ----------
    reset_settings(pet=100, detect=30)
    make_race()
    c_get = {}
    tg = threading.Thread(target=lambda: c_get.setdefault('r', http_get()))
    tg.start()
    entered_c = race['entered'].wait(5)
    c_post = {}
    tp = threading.Thread(
        target=lambda: c_post.setdefault('r', http_post({'detectIntervalSec': 5})))
    tp.start()
    time.sleep(0.45)
    race['gate'].set()
    tg.join(timeout=8)
    tp.join(timeout=8)
    restore_sfd()
    d = disk()
    check('C1 detectIntervalSec 并发后内存 == 磁盘 == 5（同一个函数同一口径）',
          entered_c and c_post.get('r', (0, {}))[0] == 200
          and st.settings.get('detectIntervalSec') == 5
          and d.get('detectIntervalSec') == 5,
          'mem=%r disk=%r post=%r' % (
              st.settings.get('detectIntervalSec'),
              d.get('detectIntervalSec'), c_post))

    # ---------- D: 用户可见后果 —— resize 目标不许是旧值 ----------
    reset_settings(pet=100)
    applied = []
    st.apply_pet_window_size = lambda pct, keep_corner=True: (
        applied.append(pct), (True, 'fake %s' % pct))[1]

    make_race()
    resize_entered = threading.Event()
    merged = threading.Event()

    class GateLock:
        """把 POST 分支的 `with _pet_resize_lock:` 停一下，让 GET 的旧快照合并
        先落地（只拦第一次；真实锁照常串行）。"""
        def __init__(self, real):
            self.real = real
            self.used = False

        def __enter__(self):
            if not self.used:
                self.used = True
                resize_entered.set()
                merged.wait(6)
            self.real.acquire()
            return self

        def __exit__(self, *a):
            self.real.release()
            return False

    st._pet_resize_lock = GateLock(orig_resize_lock)
    d_get = {}
    tg = threading.Thread(target=lambda: d_get.setdefault('r', http_get()))
    tg.start()
    entered_d = race['entered'].wait(5)
    d_post = {}
    tp = threading.Thread(
        target=lambda: d_post.setdefault('r', http_post({'petSize': 130})))
    tp.start()
    time.sleep(0.45)
    race['gate'].set()        # 放行 GET：它把旧快照 100 合并进内存（旧码）
    tg.join(timeout=8)        # GET 完成后才放行 resize 段
    merged.set()
    tp.join(timeout=8)
    restore_sfd()
    st._pet_resize_lock = orig_resize_lock
    d = disk()
    check('D1 响应与磁盘是 130，resize 目标也必须是 130（旧码 target=100）',
          entered_d and d_post.get('r', (0, {}))[0] == 200
          and d_post['r'][1].get('petSize') == 130 and d.get('petSize') == 130
          and applied == [130],
          'resize_entered=%s applied=%r disk=%r post=%r'
          % (resize_entered.is_set(), applied, d, d_post))
except Exception as exc:
    check('B/C/D 段未崩', False, '%s: %r' % (type(exc).__name__, exc))
finally:
    try:
        if srv is not None:
            srv.shutdown()
    except Exception:
        pass
    try:
        st._settings_from_disk = orig_sfd
    except Exception:
        pass
    try:
        st.apply_pet_window_size = orig_apply
    except Exception:
        pass
    try:
        st._pet_resize_lock = orig_resize_lock
    except Exception:
        pass
    shutil.rmtree(TMP, ignore_errors=True)

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
