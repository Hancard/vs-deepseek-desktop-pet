# -*- coding: utf-8 -*-
"""0.5.2 回归测试：SSE/事件协议里两处"白名单有、两端对不上"的静默丢弃。

缺陷（0.5.2 修复）：
  1. `pythonMessage` 帧被前端静默丢弃：
     standalone.push_message 的帧统一是 `{type, payload: {text, emotion}}`，
     而 ui.html 的 `case 'pythonMessage'` 只读 `pl.message` —— 全仓没有任何
     地方产出 payload.message。实测（真服务端 + 真页面）：
       POST /push {"type":"pythonMessage","payload":{"text":"from-python-message"}}
       → 200 {"status":"pushed"}、SSE 帧确实发出、页面 0 个新气泡、表情不变、
         日志零行。
  2. `/event` 不认识的 kind 静默吞掉（包括前端自己发的 `sseBadMessage`）：
     ui.html 在 SSE 解析失败时 `reportJS('sseBadMessage', ...)`，而
     standalone 的 /event elif 链没有 else —— HTTP 200 ok、日志零行，前端
     黑匣子这条线等于断的。

判据：
  A 段 静态：ui.html 的 pythonMessage 分支读 pl.text；/event 有 unknown else 日志
  B 段 真服务端 /event：未知 kind 留痕；已知 kind / 缺 type / 迟到回执三条对照不回归
  C 段 Node 真跑 ui.html 的 es.onmessage：pythonMessage(payload.text) 出气泡+情绪；
       对照：旧形态 payload.message、chatMessage 两条照常
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='airi_test066_')
REPO = r'S:\My event\projects\vscode-anime-assistent'
try:
    from node_finder import find_node as _find_node
    NODE = _find_node() or ''
except Exception:
    NODE = ''
PET = os.path.join(REPO, 'desktop_pet')
UI = os.path.join(PET, 'ui.html')

PASS = 0
FAIL = 0
LINES = []


def check(name, ok, detail=''):
    global PASS, FAIL
    if ok:
        PASS += 1
        LINES.append('PASS  %s' % name)
    else:
        FAIL += 1
        LINES.append('FAIL  %s   %s' % (name, detail))


def section(t):
    LINES.append('')
    LINES.append('--- %s ---' % t)


# ===========================================================================
section('A 静态')
# ===========================================================================
try:
    HSRC = io.open(UI, encoding='utf-8').read()
    i = HSRC.find("case 'pythonMessage':")
    j = HSRC.find("case 'chatMessage':", i)
    # pythonMessage 分支到下一个 case 之前（或 switch 结束）
    seg = HSRC[i:i + 700]
    check('A0 抠到 pythonMessage 分支', i >= 0 and bool(seg), 'i=%d' % i)
    check("A1 pythonMessage 分支读 pl.text（不再只认 pl.message）",
          'pl.text' in seg, 'seg=%r' % seg[:260])
    check("A2 旧形态 pl.message 仍保留兼容",
          'pl.message' in seg, 'seg=%r' % seg[:260])

    ST = io.open(os.path.join(PET, 'standalone.py'), encoding='utf-8-sig').read()
    k = ST.find("elif kind == 'corpusOpened':")
    tail = ST[k:k + 1400] if k >= 0 else ''
    check('A3 抠到 /event 的 corpusOpened 分支', k >= 0 and bool(tail), 'k=%d' % k)
    check("A4 corpusOpened 之后有 else 分支记 unknown kind",
          '\n                else:' in tail and 'ignored unknown kind' in tail,
          'tail=%r' % tail[-260:])
except Exception as exc:
    check('A 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('B 真服务端：/event 未知 kind 留痕 + 已知分支不回归')
# ===========================================================================
SP = os.path.join(TMP, 'settings.json')
LOG = os.path.join(TMP, 'pet.log')
CORP = os.path.join(TMP, 'corpus.jsonc')
os.environ['AIRI_PET_SETTINGS'] = SP
os.environ['AIRI_PET_LOG'] = LOG
os.environ['AIRI_PET_CORPUS'] = CORP
os.environ['AIRI_NO_WINDOW'] = '1'
sys.path.insert(0, PET)

import urllib.request  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

try:
    import standalone as st  # noqa: E402
    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def post_event(obj):
        req = urllib.request.Request(
            'http://127.0.0.1:%d/event' % port,
            data=json.dumps(obj).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
        with op.open(req, timeout=3) as r:
            return r.status, r.read().decode('utf-8')

    def logs():
        try:
            return io.open(LOG, encoding='utf-8').read()
        except OSError:
            return ''

    status, _ = post_event({'type': 'sseBadMessage', 'payload': {'m': 'boom'}})
    time.sleep(0.1)
    lg = logs()
    check('B1 未知 kind=sseBadMessage 返回 200 且日志留痕',
          status == 200 and 'ignored unknown kind' in lg and 'sseBadMessage' in lg,
          'status=%r log=%r' % (status, lg[-200:]))

    status, _ = post_event({'type': 123, 'payload': {}})
    time.sleep(0.1)
    check('B2 非字符串未知 kind=123 也留痕',
          status == 200 and 'ignored unknown kind: 123' in logs(),
          'log=%r' % logs()[-200:])

    status, _ = post_event({'type': 'desktopReady'})
    time.sleep(0.1)
    check('B3 对照：已知 desktopReady 仍记 Desktop pet connected',
          status == 200 and 'Desktop pet connected' in logs(),
          'log=%r' % logs()[-200:])

    status, _ = post_event({'payload': {}})
    time.sleep(0.1)
    check('B4 对照：缺 type 仍记 without a usable "type"',
          status == 200 and 'without a usable "type"' in logs(),
          'log=%r' % logs()[-260:])

    status, _ = post_event({'type': 'corpusOpened',
                            'payload': {'seq': 9999, 'ok': True}})
    time.sleep(0.1)
    check('B5 对照：迟到 corpusOpened 仍记 late ack',
          status == 200 and 'late ack' in logs(),
          'log=%r' % logs()[-200:])
    srv.shutdown()
except Exception as exc:
    check('B 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('C Node 真跑 ui.html 的 es.onmessage（pythonMessage / 对照）')
# ===========================================================================
try:
    s = HSRC.find('      es.onmessage = function(event) {')
    e = HSRC.find('\n      };\n      es.onerror', s)
    handler = HSRC[s:e + len('\n      };')] if s >= 0 and e > s else ''
    check('C0 抠到 es.onmessage 处理器', bool(handler), 'len=%d' % len(handler))

    js = r"""
var shown = [], emos = [], online = [];
function showBubble(t, err) { shown.push([String(t), !!err]); }
function setEmotion(e) { emos.push(e); }
function setOnline(v) { online.push(v); }
function reportJS() {}
function adoptSSESeq(eid, last, first) { if (!isFinite(eid) || eid <= 0) return last; if (first && eid < last) return eid; return eid > last ? eid : last; }
var lastSSESeq = 0, firstEvent = true;
var es = {};
function fire(obj) {
  shown = []; emos = []; online = [];
  es.onmessage({ lastEventId: '1', data: JSON.stringify(obj) });
  return JSON.stringify({ shown: shown, emos: emos, online: online });
}
__HANDLER__
console.log('P1=' + fire({ type: 'pythonMessage', payload: { text: '来自 py', emotion: 'happy' } }));
console.log('P2=' + fire({ type: 'pythonMessage', payload: { message: 'legacy-text', emotion: 'angry' } }));
console.log('P3=' + fire({ type: 'chatMessage', payload: { text: 'hi', emotion: 'grin' } }));
"""
    js = js.replace('__HANDLER__', handler)
    js_path = os.path.join(TMP, 'probe.js')
    io.open(js_path, 'w', encoding='utf-8').write(js)
    r = subprocess.run([NODE, js_path], capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=60)
    kv = {}
    for line in (r.stdout or '').splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            kv[k] = v
    check('C1 Node 跑通', r.returncode == 0, 'rc=%s err=%r' % (r.returncode, (r.stderr or '')[-300:]))
    p1 = json.loads(kv.get('P1') or '{}')
    check('C2 pythonMessage(payload.text) 出气泡并换情绪（旧码 0 气泡）',
          p1.get('shown') == [['来自 py', False]] and p1.get('emos') == ['happy'],
          'P1=%r' % (p1,))
    p2 = json.loads(kv.get('P2') or '{}')
    check('C3 对照：旧形态 payload.message 照旧显示',
          p2.get('shown') == [['legacy-text', False]] and p2.get('emos') == ['angry'],
          'P2=%r' % (p2,))
    p3 = json.loads(kv.get('P3') or '{}')
    check('C4 对照：chatMessage(payload.text) 照旧',
          p3.get('shown') == [['hi', False]] and p3.get('emos') == ['grin'],
          'P3=%r' % (p3,))
except Exception as exc:
    check('C 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


print('\n'.join(LINES))
print()
print('==== %d PASS / %d FAIL ====' % (PASS, FAIL))
try:
    io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '_t066.txt'),
            'w', encoding='utf-8').write(
        '\n'.join(LINES) + '\n\n%d PASS / %d FAIL\n' % (PASS, FAIL))
except Exception:
    pass
sys.exit(1 if FAIL else 0)
