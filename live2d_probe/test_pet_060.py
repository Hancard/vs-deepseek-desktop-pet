# -*- coding: utf-8 -*-
"""test_pet_060.py — 0.4.6 两处与 0.4.3 桌宠大小 / 菜单同步相关的回归。

## Bug 1：窗口按桌宠大小 resize 时右键菜单飘走

`contextMenu` 是 `position: fixed`，`menuAnchorX/Y` 记的是**打开那一刻**的
视口坐标。窗口按 `EAST|SOUTH`（右下角）缩放时，屏幕上的同一点在新视口里的
坐标会平移 `(Δw, Δh)`，但 `resize` 监听直接 `positionMenu()` 用旧锚点重排。
无头 Chrome + CDP 实测（300×480 → 150% → 300×585，菜单打开中）：
    修复前  fromBottom 4 → 104（菜单在屏幕上飘走 100px，滑块从指下滑走）
    修复后  fromBottom 4 → 4

修法：resize 监听记 `lastWinW/lastWinH`，把 `menuAnchorX/Y += (dw, dh)`
再 `positionMenu()`。

## Bug 2：设置保存失败的回滚被"菜单同步 GET"作废

`detectFailed` / `petSizeFailed` 用 `seq !== settingsSeq`（/`petSizeSeq`）
判断"有没有更新的操作"。但右键开菜单会调 `syncDetectSec` / `syncPetSize`，
它们开头 `++settingsSeq` / `++petSizeSeq`。于是 POST 在途时再右键一次：
  · POST 失败（`saved:false` 或网络错误）→ 失败回调 seq 对不上直接 return；
  · 界面停在乐观值、磁盘没变、没有"没保存成功"气泡（三方不一致）。
另外两个同源问题一并修：
  · 失败回滚目标用发出时的 `prev` 快照；并发两次写时（A 成功 31、B 失败 32）
    会回滚到 30 而不是磁盘上的 31 → 改成回滚到 `diskDetectSec/diskPetSize`；
  · 同步 GET 在写请求在途时发出，若 POST 先成功、GET 的旧值后到，GET 会用
    旧值覆盖界面和回滚基准 → 改成发出时记 `issuedDuringWrite`，是则只渲染
    标签、不覆盖；且 GET 不再自增写序号（只记发出时的 seq 当闸门）。

本测试覆盖：
  A. 静态不变量（锚点平移 / 写序号 / 回滚到 disk / sync 不自增）
  B. Node 仿真 resize 监听：变高/变回/菜单隐藏时的锚点与 top/fromBottom
  C. Node 仿真 detect 设置：失败被右键同步 GET 打断仍回滚 + 提示；
     POST 成功后的迟到旧 GET 不覆盖；并发写 A 成功 B 失败回滚到 31
  D. Node 仿真 petSize 设置：同 C 的三类场景（含 applyPetScale 回滚调用）
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile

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
sys.path.insert(0, HERE)
try:
    from node_finder import find_node as _find_node
    NODE = _find_node() or ''
except Exception:
    NODE = ''

UI = io.open(os.path.join(ROOT, 'desktop_pet', 'ui.html'), encoding='utf-8').read()


def strip_comments(code):
    return '\n'.join(ln for ln in code.splitlines()
                     if not ln.strip().startswith('//'))


def grab_fn(src, needle):
    i = src.find(needle)
    if i < 0:
        return ''
    j = src.find('{', i)
    if j < 0:
        return ''
    depth = 0
    k = j
    while k < len(src):
        ch = src[k]
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
        k += 1
    return ''


def run_node(js, timeout=60):
    d = tempfile.mkdtemp(prefix='airi_test060_')
    p = os.path.join(d, 't.js')
    try:
        with io.open(p, 'w', encoding='utf-8', newline='') as fh:
            fh.write(js)
        r = subprocess.run([NODE, p], capture_output=True, text=True,
                           encoding='utf-8', errors='replace',
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return r.stdout or '', r.stderr or '', r.returncode
    except Exception as exc:
        return '', '%s: %s' % (type(exc).__name__, exc), -1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def kv_of(out):
    d = {}
    for ln in (out or '').splitlines():
        if '=' in ln:
            k, v = ln.split('=', 1)
            d[k.strip()] = v.strip()
    return d


print('--- 0.4.6 菜单锚点平移 + 设置回滚不被同步 GET 作废 ---')

CLEAN = strip_comments(UI)

# ===========================================================================
# A 静态不变量
# ===========================================================================
try:
    check('A1 resize 监听记录上一帧视口尺寸',
          'var lastWinW = window.innerWidth, lastWinH = window.innerHeight;' in UI
          and 'var dw = nw - lastWinW, dh = nh - lastWinH;' in UI)
    check('A2 resize 时锚点按 (dw, dh) 平移后再 positionMenu',
          'menuAnchorX += dw;' in UI and 'menuAnchorY += dh;' in UI)
    check('A3 detect 有独立写序号，失败闸门看它而不是 settingsSeq',
          'var detectWriteSeq = 0;' in UI
          and 'if (writeSeq !== detectWriteSeq) return;' in UI
          and 'var writeSeq = detectWriteSeq;' in UI)
    check('A4 petSize 同构：独立写序号',
          'var petSizeWriteSeq = 0;' in UI
          and 'if (writeSeq !== petSizeWriteSeq) return;' in UI
          and 'var writeSeq = petSizeWriteSeq;' in UI)
    check('A5 回滚目标是最后确认落盘的 disk 值（不是发请求时快照）',
          'detectSec = diskDetectSec;' in UI and 'petSize = diskPetSize;' in UI)
    fn_d = grab_fn(CLEAN, 'function syncDetectSec(')
    fn_p = grab_fn(CLEAN, 'function syncPetSize(')
    check('A6 两个 sync 不再自增写序号（只记发出时 seq）',
          bool(fn_d) and bool(fn_p)
          and 'var seq = ++settingsSeq;' not in fn_d
          and 'var seq = settingsSeq;' in fn_d
          and 'var seq = ++petSizeSeq;' not in fn_p
          and 'var seq = petSizeSeq;' in fn_p,
          'd=%d p=%d' % (len(fn_d), len(fn_p)))
    check('A7 sync 标出"发出时有写在途"，此时不覆盖界面/基准',
          'issuedDuringWrite' in fn_d and 'issuedDuringWrite' in fn_p
          and 'pendingDetectSec !== null || postInFlight > 0' in fn_d
          and 'pendingPetSize !== null || petSizeInFlight > 0' in fn_p)
    fn_set_d = grab_fn(CLEAN, 'function setDetectSec(')
    fn_set_p = grab_fn(CLEAN, 'function setPetSize(')
    check('A8 用户变更时两个写序号都自增',
          'detectWriteSeq++' in fn_set_d and 'petSizeWriteSeq++' in fn_set_p)
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# B Node 仿真：resize 监听如何平移菜单锚点
# ===========================================================================
try:
    i0 = UI.find('var lastWinW = window.innerWidth')
    if i0 < 0:
        i0 = UI.find("window.addEventListener('resize'")
    i1 = UI.find('\n    });', i0)
    seg_resize = UI[i0:i1 + len('\n    });')] if i0 >= 0 and i1 >= 0 else ''
    seg_pos = grab_fn(CLEAN, 'function positionMenu(')
    js = r"""
var window = { innerWidth: 300, innerHeight: 480, addEventListener: function (ev, fn) {
  if (ev === 'resize') RESIZE = fn;
} };
var RESIZE = null, PUSH = 0;
var contextMenu = { offsetWidth: 192, offsetHeight: 101, style: {},
  classList: { _show: true, contains: function (c) { return this._show; } } };
var menuAnchorX = 150, menuAnchorY = 360;
function repushMenuRegion() {}
function pushSilhouette() { PUSH++; }
__POS__
__RESIZE__
window.innerHeight = 585; RESIZE();
console.log('TOP1=' + contextMenu.style.top);
console.log('AX1=' + menuAnchorX);
console.log('AY1=' + menuAnchorY);
console.log('FB1=' + (window.innerHeight - (parseFloat(contextMenu.style.top) + 101)));
window.innerHeight = 480; RESIZE();
console.log('TOP2=' + contextMenu.style.top);
console.log('AY2=' + menuAnchorY);
contextMenu.classList._show = false; menuAnchorX = 10; menuAnchorY = 20;
window.innerHeight = 400; RESIZE();
console.log('HID_A=' + menuAnchorX + ',' + menuAnchorY);
console.log('PUSH=' + PUSH);
"""
    js = js.replace('__POS__', seg_pos).replace('__RESIZE__', seg_resize)
    out, err, rc = run_node(js)
    kv = kv_of(out)
    check('B0 node 跑通', rc == 0 and bool(seg_resize) and bool(seg_pos),
          'rc=%d err=%s out=%s' % (rc, err[:200], out[:200]))
    check('B1 窗口变高 +105 后菜单跟到新视口坐标（top 360→465，fromBottom 19 不变）',
          kv.get('TOP1') == '465px' and kv.get('AY1') == '465'
          and kv.get('FB1') == '19' and kv.get('AX1') == '150',
          'kv=%r' % (kv,))
    check('B2 窗口变回 480 后锚点/top 回到 360',
          kv.get('TOP2') == '360px' and kv.get('AY2') == '360', 'kv=%r' % (kv,))
    check('B3 菜单隐藏时 resize 不动锚点（但仍更新视口尺寸基线 + 推 region）',
          kv.get('HID_A') == '10,20' and kv.get('PUSH') == '3', 'kv=%r' % (kv,))
except Exception as exc:
    check('B 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# C Node 仿真：detect 设置的回滚/覆盖竞态
# ===========================================================================
try:
    fns = [grab_fn(CLEAN, n) for n in (
        'function clampDetect(', 'function renderDetectLabels(',
        'function detectFailed(', 'function postDetectSec(',
        'function setDetectSec(', 'function syncDetectSec(')]
    js = r"""
var __realST = require('timers').setTimeout;
function setTimeout(fn, ms) { if (ms === 150) { fn(); return 0; } return 0; }
function clearTimeout() {}
var SETTINGS_URL = '/settings';
var detectSec = 30, detectMin = 1, detectMax = 60;
var settingsSeq = 0, detectWriteSeq = 0, detectPostTimer = null, pendingDetectSec = null;
var postInFlight = 0, diskDetectSec = 30;
var bubbles = [], fetchQ = [];
globalThis.document = { getElementById: function () { return null; },
                        querySelectorAll: function () { return []; } };
function showBubble(t) { bubbles.push(t); }
function repushMenuRegion() {}
function fetch(url, opts) {
  return new Promise(function (res, rej) {
    fetchQ.push({ method: (opts && opts.method) || 'GET',
      resolve: function (d) { res({ json: function () { return Promise.resolve(d); } }); },
      reject: rej });
  });
}
__FNS__
function tick() { return new Promise(function (r) { __realST(r, 20); }); }
function reset() {
  detectSec = 30; detectMin = 1; detectMax = 60; settingsSeq = 0;
  detectWriteSeq = 0; detectPostTimer = null; pendingDetectSec = null;
  postInFlight = 0; diskDetectSec = 30; bubbles.length = 0; fetchQ.length = 0;
}
function reqs(m) {
  var a = [];
  for (var i = 0; i < fetchQ.length; i++) if (fetchQ[i].method === m) a.push(fetchQ[i]);
  return a;
}
async function main() {
  // S1: POST 在途 → 右键 sync GET 回来旧值 → POST 失败（reject）
  reset();
  setDetectSec(31);
  var p1 = reqs('POST')[0];
  syncDetectSec();
  var g1 = reqs('GET')[0];
  if (g1) g1.resolve({ detectIntervalSec: 30, min: 1, max: 60 });
  await tick();
  console.log('S1_GET=' + detectSec);
  if (p1) p1.reject(new Error('disk full'));
  await tick();
  console.log('S1_END=' + detectSec);
  console.log('S1_BUB=' + bubbles.length);
  console.log('S1_INF=' + postInFlight);

  // S2: saved:false，且 POST 成功（saved:true）后迟到的旧 GET 不能覆盖
  reset();
  setDetectSec(41);
  var p2 = reqs('POST')[0];
  syncDetectSec();
  var g2 = reqs('GET')[0];
  if (p2) p2.resolve({ detectIntervalSec: 41, min: 1, max: 60, saved: true });
  await tick();
  var s2AfterPost = detectSec;
  if (g2) g2.resolve({ detectIntervalSec: 30, min: 1, max: 60 });
  await tick();
  console.log('S2_POST=' + s2AfterPost);
  console.log('S2_LATE_GET=' + detectSec);
  console.log('S2_BUB=' + bubbles.length);

  // S3: 并发两次写：A 成功 31，B 失败 32 → 回滚到磁盘 31（不是发 B 时的快照 30）
  reset();
  setDetectSec(31);
  var pa = reqs('POST')[0];
  setDetectSec(32);
  var pb = reqs('POST')[1];
  if (pa) pa.resolve({ detectIntervalSec: 31, min: 1, max: 60, saved: true });
  await tick();
  if (pb) pb.resolve({ detectIntervalSec: 32, min: 1, max: 60, saved: false });
  await tick();
  console.log('S3_END=' + detectSec);
  console.log('S3_BUB=' + bubbles.length);

  // S4: 更新的写作废旧失败（旧 POST 失败不滚/不冒泡；新 POST 失败才滚）
  reset();
  setDetectSec(31);
  var p4a = reqs('POST')[0];
  setDetectSec(32);
  var p4b = reqs('POST')[1];
  if (p4a) p4a.reject(new Error('old'));
  await tick();
  console.log('S4_MID=' + detectSec + ',' + bubbles.length);
  if (p4b) p4b.reject(new Error('new'));
  await tick();
  console.log('S4_END=' + detectSec + ',' + bubbles.length);
}
main().catch(function (e) { console.log('ERR=' + (e && e.stack || e)); });
"""
    js = js.replace('__FNS__', '\n'.join(fns))
    out, err, rc = run_node(js)
    kv = kv_of(out)
    check('C0 node 跑通（6 个函数都抠到）',
          rc == 0 and all(len(x) > 0 for x in fns) and 'ERR=' not in out,
          'rc=%d err=%s out=%s' % (rc, err[:300], out[:300]))
    check('C1 POST 在途时右键同步 GET：界面不被旧值打回',
          kv.get('S1_GET') == '31', 'got=%r' % kv.get('S1_GET'))
    check('C2 POST 失败：回滚到 30 + 冒提示 + 在途归零（旧码被 seq 闸门吞掉）',
          kv.get('S1_END') == '30' and kv.get('S1_BUB') == '1'
          and kv.get('S1_INF') == '0', 'kv=%r' % (kv,))
    check('C3 POST 成功后迟到的旧 GET（30）不能把界面打回旧值',
          kv.get('S2_POST') == '41' and kv.get('S2_LATE_GET') == '41'
          and kv.get('S2_BUB') == '0', 'kv=%r' % (kv,))
    check('C4 并发写 A 成功 31、B 失败 32 → 回滚到磁盘 31（不是 30）',
          kv.get('S3_END') == '31' and kv.get('S3_BUB') == '1', 'kv=%r' % (kv,))
    check('C5 更新写作废旧失败：旧失败不滚，新失败才回滚 30',
          kv.get('S4_MID') == '32,0' and kv.get('S4_END') == '30,1',
          'kv=%r' % (kv,))
except Exception as exc:
    check('C 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# D Node 仿真：petSize 设置的回滚/覆盖竞态（同 C）
# ===========================================================================
try:
    fns = [grab_fn(CLEAN, n) for n in (
        'function roundHalfEvenNum(', 'function clampPetSize(',
        'function renderPetSizeLabels(', 'function petSizeFailed(',
        'function postPetSize(', 'function setPetSize(',
        'function syncPetSize(')]
    js = r"""
var __realST = require('timers').setTimeout;
function setTimeout(fn, ms) { if (ms === 150) { fn(); return 0; } return 0; }
function clearTimeout() {}
var SETTINGS_URL = '/settings';
var petSizeMin = 60, petSizeMax = 160, petSizeStep = 5, petSize = 100;
var petSizeSeq = 0, petSizeWriteSeq = 0, sizePostTimer = null, pendingPetSize = null;
var petSizeInFlight = 0, diskPetSize = 100;
var bubbles = [], fetchQ = [], applied = [];
globalThis.document = { getElementById: function () {
  return { textContent: '', min: '', max: '', step: '', value: '' };
} };
function showBubble(t) { bubbles.push(t); }
function repushMenuRegion() {}
function applyPetScale(p) { applied.push(p); }
function fetch(url, opts) {
  return new Promise(function (res, rej) {
    fetchQ.push({ method: (opts && opts.method) || 'GET',
      resolve: function (d) { res({ json: function () { return Promise.resolve(d); } }); },
      reject: rej });
  });
}
__FNS__
function tick() { return new Promise(function (r) { __realST(r, 20); }); }
function reset() {
  petSize = 100; petSizeSeq = 0; petSizeWriteSeq = 0; sizePostTimer = null;
  pendingPetSize = null; petSizeInFlight = 0; diskPetSize = 100;
  bubbles.length = 0; fetchQ.length = 0; applied.length = 0;
}
function reqs(m) {
  var a = [];
  for (var i = 0; i < fetchQ.length; i++) if (fetchQ[i].method === m) a.push(fetchQ[i]);
  return a;
}
async function main() {
  // D1: POST 在途 → sync GET 旧值 100 → POST saved:false
  reset();
  setPetSize(150);
  var p1 = reqs('POST')[0];
  syncPetSize();
  var g1 = reqs('GET')[0];
  if (g1) g1.resolve({ petSize: 100, sizeMin: 60, sizeMax: 160, sizeStep: 5 });
  await tick();
  console.log('D1_GET=' + petSize);
  if (p1) p1.resolve({ petSize: 150, sizeMin: 60, sizeMax: 160, sizeStep: 5, saved: false });
  await tick();
  console.log('D1_END=' + petSize);
  console.log('D1_APPLIED=' + (applied.length ? applied[applied.length - 1] : 'none'));
  console.log('D1_BUB=' + bubbles.length);
  console.log('D1_INF=' + petSizeInFlight);

  // D2: POST 成功后迟到的旧 GET（100）不能覆盖 150
  reset();
  setPetSize(150);
  var p2 = reqs('POST')[0];
  syncPetSize();
  var g2 = reqs('GET')[0];
  if (p2) p2.resolve({ petSize: 150, sizeMin: 60, sizeMax: 160, sizeStep: 5, saved: true });
  await tick();
  var d2AfterPost = petSize;
  if (g2) g2.resolve({ petSize: 100, sizeMin: 60, sizeMax: 160, sizeStep: 5 });
  await tick();
  console.log('D2_POST=' + d2AfterPost);
  console.log('D2_LATE_GET=' + petSize);
  console.log('D2_APPLIED=' + applied.join(','));

  // D3: 并发写 A 成功 130、B 失败 140 → 回滚到磁盘 130（不是 100）
  reset();
  setPetSize(130);
  var pa = reqs('POST')[0];
  setPetSize(140);
  var pb = reqs('POST')[1];
  if (pa) pa.resolve({ petSize: 130, sizeMin: 60, sizeMax: 160, sizeStep: 5, saved: true });
  await tick();
  if (pb) pb.resolve({ petSize: 140, sizeMin: 60, sizeMax: 160, sizeStep: 5, saved: false });
  await tick();
  console.log('D3_END=' + petSize);
  console.log('D3_APPLIED=' + (applied.length ? applied[applied.length - 1] : 'none'));
  console.log('D3_BUB=' + bubbles.length);
}
main().catch(function (e) { console.log('ERR=' + (e && e.stack || e)); });
"""
    js = js.replace('__FNS__', '\n'.join(fns))
    out, err, rc = run_node(js)
    kv = kv_of(out)
    check('D0 node 跑通（7 个函数都抠到）',
          rc == 0 and all(len(x) > 0 for x in fns) and 'ERR=' not in out,
          'rc=%d err=%s out=%s' % (rc, err[:300], out[:300]))
    check('D1 POST 失败（菜单同步 GET 在途）：回滚 100 + 调 applyPetScale(100) + 提示',
          kv.get('D1_GET') == '150' and kv.get('D1_END') == '100'
          and kv.get('D1_APPLIED') == '100' and kv.get('D1_BUB') == '1'
          and kv.get('D1_INF') == '0', 'kv=%r' % (kv,))
    check('D2 POST 成功后迟到的旧 GET（100）不能把大小改回 100',
          kv.get('D2_POST') == '150' and kv.get('D2_LATE_GET') == '150'
          and kv.get('D2_APPLIED') == '150', 'kv=%r' % (kv,))
    check('D3 并发写 A 成功 130、B 失败 140 → 回滚到 130',
          kv.get('D3_END') == '130' and kv.get('D3_APPLIED') == '130'
          and kv.get('D3_BUB') == '1', 'kv=%r' % (kv,))
except Exception as exc:
    check('D 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
