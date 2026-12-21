# -*- coding: utf-8 -*-
"""test_pet_059.py — 0.4.5 调整大小时角色底板（水族箱）与桌宠本体脱离。

## 缺陷（实测取证）

`updateCharCard` 把 6 次采样取并集后**锁死**（`cardSamples >= CARD_SAMPLES`
直接 return），而并集存的是**视口坐标**、底板 `.character-card` 是
`position: fixed`。拖「桌宠大小」滑块时：

1. `applyPetScale()` 先把采样计数打回 5 并立刻 `pushSilhouette(true)` ——
   此刻窗口还没被 Python resize（要等 150ms 防抖 + POST），底板按**旧视口**
   落位并**立刻锁定**；
2. Python 随后把窗口高度改成 `480 + 210×(s-1)`（EAST|SOUTH 锚右下角）。
   页面 body 是 `justify-content:flex-end` 底部对齐，角色在屏幕上的位置不动，
   但在视口坐标里整体平移了 Δvh；
3. `resize` 事件再次 `pushSilhouette(true)` → `updateCharCard` 已锁定 → 直接
   return → fixed 底板停在旧坐标。

无头 Chrome + CDP 实测（300×480 → 150% → 300×585，模拟滑块 + 窗口 resize）：
修复前底板 top 从 106 停在 106，角色 top 从 112 变成 217；相对偏移从 -6
变成 -111（差 105px = 窗口高度差），底边也差 99px。修复后三态偏移都是 -6。

修法：`cardUnion` 改存**相对 `.character-slot` 的局部坐标**，每次落位（包括
已锁定的那一路）都用**当前锚点**换算回视口坐标 → 锁定语义（不跟 idle 摆动
抖动）不变，但窗口 resize / 布局平移时底板跟着角色走。首次显示后的补推
用 `_cardShown` 守卫，避免锁定后每次重定位都 setTimeout 回调自己形成死循环。

本测试覆盖：
  A. 静态不变量：锚点是 #charSlot / 并集相对锚点 / 锁定分支仍重新落位 /
     补推只在首次显示 / 保留 6 次采样 + 失败封顶
  B. Node 行为仿真（抽 updateCharCard 原文，假 DOM 几何随视口变化）：
     初次落位、锁定后 idle 抖动不动、窗口变高/变宽后跟随、缩放重置后
     按新尺寸落位、缩小窗口后仍跟随、失败封顶路径不崩
  C. ui.html 里锚点 DOM 与窗口 resize 重推链路仍在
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


def grab(src, start, end):
    i = src.find(start)
    if i < 0:
        return ''
    j = src.find(end, i + len(start))
    if j < 0:
        return ''
    return src[i:j + len(end)]


def run_node(js, timeout=60):
    d = tempfile.mkdtemp(prefix='airi_test059_')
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


print('--- 0.4.5 调整大小时底板随角色重定位 ---')

# ===========================================================================
# A 静态不变量
# ===========================================================================
SEG = grab(UI, '    function updateCharCard(rects) {', '\n    }\n')
try:
    check('A0 抠到 updateCharCard 函数体', bool(SEG) and 'cardUnion' in SEG,
          'len=%d' % len(SEG))
    check('A1 锚点取 #charSlot 的视口坐标',
          "getElementById('charSlot')" in SEG
          and 'getBoundingClientRect' in SEG
          and 'anchorL' in SEG and 'anchorT' in SEG)
    check('A2 cardUnion 存相对锚点的局部坐标（入参减锚点）',
          'r[0] - anchorL' in SEG and 'r[1] - anchorT' in SEG
          and 'r[2] - anchorL' in SEG and 'r[3] - anchorT' in SEG)
    check('A3 落位时把局部并集加回当前锚点',
          'anchorL + (u2[0] + u2[2]) / 2' in SEG
          and 'anchorT + (u2[1] + u2[3]) / 2' in SEG)
    check('A4 已锁定分支不再直接 return，而是按 _cardShown 继续落位',
          'if (cardSamples >= CARD_SAMPLES)' in SEG
          and 'if (!charCard._cardShown) return;' in SEG
          and 'cardSamples >= CARD_SAMPLES) return;' not in SEG.split('已锁定：不重新采样')[1].split('} else {')[0])
    check('A5 仍保留 6 次采样并集 + 失败封顶（不破坏 0.3.43 语义）',
          'CARD_SAMPLES' in SEG and 'cardSamples++' in SEG
          and '++cardFailures >= CARD_MAX_FAILURES' in SEG)
    check('A6 首次显示才补推（_cardShown 守卫防自激循环）',
          'var wasShown = !!charCard._cardShown;' in SEG
          and 'if (!wasShown && typeof pushSilhouette' in SEG)
    check('A7 CHAR_CARD=all 的名牌并集也换成相对坐标',
          'er.left - anchorL' in SEG and 'er.top - anchorT' in SEG)
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# B Node 行为仿真：视口几何变化时 updateCharCard 的实际落位
# ===========================================================================
try:
    js = r"""
var CHAR_CARD = 'square';
var CARD_PAD = 10, CARD_PAD_ALL = 14;
var CARD_SAMPLES = 6, CARD_MAX_FAILURES = 20;
var cardUnion = null, cardSamples = 0, cardFailures = 0;
var timerCalls = 0;
function setTimeout(fn, ms) { timerCalls++; return timerCalls; }
function pushSilhouette() {}
var charCard = { style: {} };

// 模拟页面布局：body column + justify-content:flex-end + align-items:center
// 角色底边距视口底固定 53px（padding + shadow + nameplate），水平居中。
var VP = { w: 300, h: 480 };
var SCALE = 1;
var SWAY = { dx: 0, dy: 0 };
function slotRect() {
  var w = 160 * SCALE, h = 210 * SCALE;
  var left = (VP.w - w) / 2;
  var top = VP.h - 53 - h;
  return { left: left, top: top, width: w, height: h,
           right: left + w, bottom: top + h };
}
function charRect() {
  var s = slotRect();
  return [s.left + SWAY.dx, s.top + SWAY.dy,
          s.right + SWAY.dx, s.bottom + SWAY.dy];
}
var slotEl = { getBoundingClientRect: slotRect };
var bodyCls = [];
var document = {
  documentElement: { get clientWidth() { return VP.w; },
                     get clientHeight() { return VP.h; } },
  getElementById: function (id) { return id === 'charSlot' ? slotEl : null; },
  querySelector: function () { return null; },
  body: { classList: { add: function (c) { if (bodyCls.indexOf(c) < 0) bodyCls.push(c); },
                       contains: function (c) { return bodyCls.indexOf(c) >= 0; } } }
};
var window = { get innerWidth() { return VP.w; }, get innerHeight() { return VP.h; } };
__SEG__
function st() {
  return [parseFloat(charCard.style.left), parseFloat(charCard.style.top),
          parseFloat(charCard.style.width), parseFloat(charCard.style.height)];
}
function eq(a, b) { return Math.abs(a - b) < 0.01; }
function rel() {
  var r = charRect();
  var s = st();
  return [s[0] - r[0], s[1] - r[1], s[2] - (r[2] - r[0]), s[3] - (r[3] - r[1])];
}

// 1) 100% 取满 6 次并集锁定
for (var i = 0; i < 6; i++) updateCharCard([charRect()]);
var base = st();
var baseRel = rel();
console.log('B1_PLACED=' + (charCard._cardShown === true && bodyCls.indexOf('card-on') >= 0));
console.log('B1_SIZE=' + (eq(base[2], 230) && eq(base[3], 230)));
console.log('B1_POS=' + (eq(base[0], 35) && eq(base[1], 207)));
console.log('B1_REL=' + baseRel.join(','));
console.log('B1_TIMER=' + timerCalls);

// 2) 锁定后 idle 摆动（锚点不动）不许让底板抖
SWAY.dx = 3; SWAY.dy = -2;
updateCharCard([charRect()]);
var afterSway = st();
console.log('B2_LOCK_STABLE=' + (eq(afterSway[0], base[0]) && eq(afterSway[1], base[1])
                               && eq(afterSway[2], base[2]) && eq(afterSway[3], base[3])));
SWAY.dx = 0; SWAY.dy = 0;

// 3) 窗口变高 +105（150%：480 -> 585）：锚点/角色整体在视口里下移 105，
//    底板必须跟着 top +105（修复前停在旧 top，与角色错开 105px）
VP.h = 585;
updateCharCard([charRect()]);
var afterH = st();
console.log('B3_TOP_SHIFTED=' + eq(afterH[1], base[1] + 105));
console.log('B3_REL_SAME=' + (rel().join(',') === baseRel.join(',')));
console.log('B3_SIZE_SAME=' + (eq(afterH[2], base[2]) && eq(afterH[3], base[3])));

// 4) 窗口变宽 +40：锚点水平右移 20，底板 left 也要 +20
VP.w = 340;
updateCharCard([charRect()]);
var afterW = st();
console.log('B4_LEFT_SHIFTED=' + eq(afterW[0], base[0] + 20));
console.log('B4_TOP_KEPT=' + eq(afterW[1], afterH[1]));
console.log('B4_REL_SAME=' + (rel().join(',') === baseRel.join(',')));

// 5) 缩放重置（applyPetScale 的语义）：scale 0.6，采样打回 5、并集清空，
//    下一次调用按新尺寸落位，宽高变成 146x146（126+20 的方卡）
SCALE = 0.6;
cardUnion = null;
cardFailures = 0;
cardSamples = CARD_SAMPLES - 1;
updateCharCard([charRect()]);
var afterScale = st();
var r60 = charRect();
console.log('B5_RESIZED=' + (eq(afterScale[2], 146) && eq(afterScale[3], 146)));
console.log('B5_TOP=' + eq(afterScale[1], r60[1] - 10));
console.log('B5_LEFT=' + eq(afterScale[0], (VP.w - Math.max(afterScale[2], 0)) / 2));

// 6) 缩小窗口 585 -> 396（60% 目标高度）：底板 top 仍贴角色
VP.h = 396;
updateCharCard([charRect()]);
var afterShrink = st();
var rS = charRect();
console.log('B6_TOP=' + eq(afterShrink[1], rS[1] - 10));
console.log('B6_LEFT=' + eq(afterShrink[0], afterScale[0]));
console.log('B6_SIZE=' + (eq(afterShrink[2], 146) && eq(afterShrink[3], 146)));

// 7) 锁定后的重定位不能再排 setTimeout 回调自己（否则自激死循环）
console.log('B7_NO_RETIMER=' + (timerCalls === 1));
console.log('B7_TIMERS=' + timerCalls);

// 8) 视口恒 0 的失败封顶路径：25 次后锁死、不显示、不崩
var reset = function () {
  cardUnion = null; cardSamples = 0; cardFailures = 0;
  charCard = { style: {} }; bodyCls.length = 0; timerCalls = 0;
  VP.w = 0; VP.h = 0; SCALE = 1;
};
reset();
for (var k = 0; k < 25; k++) updateCharCard([10, 10, 100, 100]);
console.log('B8_FAILURES_GE20=' + (cardFailures >= 20));
console.log('B8_FAILURES=' + cardFailures);
console.log('B8_SAMPLES=' + cardSamples);
console.log('B8_SHOWN=' + (!!charCard._cardShown));
console.log('B8_NO_STYLE=' + (charCard.style.left === undefined));
"""
    js = js.replace('__SEG__', SEG)
    out, err, rc = run_node(js)
    kv = kv_of(out)
    check('B0 node 跑通', rc == 0, 'rc=%d err=%s out=%s' % (rc, err[:300], out[:200]))
    check('B1 100% 六次采样后落位（230x230 方卡、左上 35,207）',
          kv.get('B1_PLACED') == 'true' and kv.get('B1_SIZE') == 'true'
          and kv.get('B1_POS') == 'true' and kv.get('B1_TIMER') == '1',
          'out=%r' % (out[:500],))
    check('B2 锁定后 idle 摆动不移动底板（锁定语义保留）',
          kv.get('B2_LOCK_STABLE') == 'true', 'out=%r' % (out[:500],))
    check('B3 窗口变高 +105 后底板 top 同步 +105 且相对偏移不变',
          kv.get('B3_TOP_SHIFTED') == 'true' and kv.get('B3_REL_SAME') == 'true'
          and kv.get('B3_SIZE_SAME') == 'true', 'out=%r' % (out[:700],))
    check('B4 窗口变宽 +40 后底板 left +20 且相对偏移不变',
          kv.get('B4_LEFT_SHIFTED') == 'true' and kv.get('B4_TOP_KEPT') == 'true'
          and kv.get('B4_REL_SAME') == 'true', 'out=%r' % (out[:800],))
    check('B5 缩放重置按新尺寸落位（60% → 146x146，top 贴角色）',
          kv.get('B5_RESIZED') == 'true' and kv.get('B5_TOP') == 'true'
          and kv.get('B5_LEFT') == 'true', 'out=%r' % (out[:900],))
    check('B6 缩小窗口到 396 后底板仍贴角色',
          kv.get('B6_TOP') == 'true' and kv.get('B6_LEFT') == 'true'
          and kv.get('B6_SIZE') == 'true', 'out=%r' % (out[:1000],))
    check('B7 锁定后的每次重定位不排额外 setTimeout',
          kv.get('B7_NO_RETIMER') == 'true' and kv.get('B7_TIMERS') == '1',
          'got=%r timers=%r' % (kv.get('B7_NO_RETIMER'), kv.get('B7_TIMERS')))
    check('B8 视口取不到时仍按 20 次失败封顶且不显示',
          kv.get('B8_FAILURES_GE20') == 'true' and kv.get('B8_SAMPLES') == '6'
          and kv.get('B8_SHOWN') == 'false' and kv.get('B8_NO_STYLE') == 'true',
          'out=%r' % (out[:1200],))
except Exception as exc:
    check('B 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
# C 锚点 DOM 与 resize 重推链路
# ===========================================================================
try:
    m = UI.find('id="charSlot"')
    check('C1 页面有 #charSlot 锚点（且 class=character-slot）',
          0 < m and 'class="character-slot"' in UI[m - 80:m + 80])
    check('C2 resize 监听仍调 pushSilhouette(true)',
          "window.addEventListener('resize'" in UI
          and 'pushSilhouette(true);' in UI[UI.find("window.addEventListener('resize'"):
                                             UI.find("window.addEventListener('resize'") + 400])
    check('C3 updateCharCard 仍在 collectUiRects 之前被 pushSilhouette 调用',
          UI.find('updateCharCard(ch.rects)') > 0
          and UI.find('updateCharCard(ch.rects)') < UI.find('if (!SILHOUETTE) return;'))
except Exception as exc:
    check('C 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
