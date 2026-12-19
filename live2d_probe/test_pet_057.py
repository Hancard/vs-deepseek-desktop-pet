# -*- coding: utf-8 -*-
"""test_pet_057.py — 0.4.3 桌宠大小：右键菜单滑动条 + 窗口高度同步。

功能：右键桌宠 →「桌宠大小 ▸」→ 滑动条 60%~160%（默认 100%），
拖动即时缩放角色，150ms 防抖后 POST /settings 落盘 petSize，
Python 侧保存成功后把窗口高度按同一公式改好（保持右下角锚定）。

链路：
    ui.html 滑动条（input）
      → 本地乐观缩放（--pet-scale → .character-slot / .character-zoom）
      → POST /settings {petSize}
      → standalone 夹值 [60,160] + 原子落盘 ~/.dsh/pets/airi-pet-settings.json
      → apply_pet_window_size() → pywebview resize（300 × (480+210*(s-1))）
      → 前端 resize 监听 + 80ms 后 pushSilhouette 重推 region

本测试覆盖：
  A. 静态不变量：{{PET_SIZE}} 只出现一次 / load_html 替换干净并夹值 /
     滑动条属性与 Python 常量一致 / 仍只有一个 #contextMenu 面板（region 不变量）/
     滑动条点击不许关菜单 / 缩放后重置角色底板采样 / 窗口 resize 重推 region
  B. clamp_pet_size 与 pet_window_size 边界（含布尔、Inf、NaN、字符串垃圾）
  C. 设置文件语义：缺失/损坏/坏值回落 100，合法值读出（隔离在临时路径）
  D. 真 socket /settings：GET 形状、POST petSize 夹值落盘、未知键与并存键保留、
     旧的 detectIntervalSec 接口不受影响
  E. 假窗口验证：POST 成功后确实调了 resize（w=300, h=543 @130% / 606 @160%），
     没窗口时设置照常保存（resize 失败不许影响 /settings 的 200）

⚠️ 环境变量必须在 import standalone **之前**设好（同 054/056）。
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

PASS = FAIL = 0


def check(name, ok, detail=''):
    global PASS, FAIL
    if ok:
        PASS += 1
        print('PASS  %s' % name)
    else:
        FAIL += 1
        print('FAIL  %s  %s' % (name, detail))


def section(title):
    print('\n--- %s ---' % title)


TMP = tempfile.mkdtemp(prefix='airi_test057_')
os.environ['AIRI_PET_LOG'] = os.path.join(TMP, 'pet.log')
os.environ['AIRI_PET_SETTINGS'] = os.path.join(TMP, 'settings.json')
os.environ['AIRI_PET_CORPUS'] = os.path.join(TMP, 'corpus.jsonc')
os.environ.pop('DEEPSEEK_API_KEY', None)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))
sys.path.insert(0, os.path.join(ROOT, 'python_backend'))

print('--- 0.4.3 桌宠大小：菜单滑动条 / 窗口高度同步 ---')

UI = io.open(os.path.join(ROOT, 'desktop_pet', 'ui.html'), encoding='utf-8').read()
ST_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'standalone.py'),
                 encoding='utf-8-sig').read()
MAIN_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'main.py'),
                   encoding='utf-8').read()

try:
    import common as pc
    import standalone as st
    from http.server import ThreadingHTTPServer
except Exception as exc:
    check('A0 模块可导入', False, '%s: %r' % (type(exc).__name__, exc))
    print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
    sys.exit(1)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机不走系统代理

# ===========================================================================
section('A 静态不变量：滑动条 UI / region / 首帧')
# ===========================================================================
try:
    check('A1 {{PET_SIZE}} 只出现一次', UI.count('{{PET_SIZE}}') == 1,
          'count=%d' % UI.count('{{PET_SIZE}}'))
    rendered = pc.load_html(19876, None, live2d=False, silhouette=False,
                            card='off', detect_sec=7, pet_size=150)
    leftovers = sorted(set(re.findall(r'\{\{[^}]*\}\}', rendered)))
    check('A2 load_html 后无残留模板标记', not leftovers, leftovers)
    check('A3 pet_size 注入到首帧脚本', 'parseInt("150", 10)' in rendered)
    check('A4 不传 pet_size 默认 100',
          'parseInt("100", 10)' in pc.load_html(19876))
    check('A5 越界 999 夹到 160',
          'parseInt("160", 10)' in pc.load_html(19876, None, pet_size=999))
    check('A6 越界 5 夹到 60',
          'parseInt("60", 10)' in pc.load_html(19876, None, pet_size=5))
    check('A7 坏值 "abc" 回落 100',
          'parseInt("100", 10)' in pc.load_html(19876, None, pet_size='abc'))

    check('A8 主菜单有「桌宠大小」入口',
          'data-action="open-size"' in UI and 'id="sizeValue"' in UI)
    check('A9 二级面板 #menuSize + 滑动条 #sizeRange',
          'id="menuSize"' in UI and 'id="sizeRange"' in UI and 'type="range"' in UI)
    m = re.search(r'<input[^>]*id="sizeRange"[^>]*>', UI, re.S)
    tag = m.group(0) if m else ''

    def attr(name):
        mm = re.search(name + r'="([^"]+)"', tag)
        return mm.group(1) if mm else None

    minv = getattr(pc, 'PET_SIZE_MIN', None)
    maxv = getattr(pc, 'PET_SIZE_MAX', None)
    stepv = getattr(pc, 'PET_SIZE_STEP', None)
    check('A10 滑动条 min/max/step 与 Python 常量一致',
          attr('min') == str(minv) and attr('max') == str(maxv)
          and attr('step') == str(stepv),
          'html=(%r,%r,%r) py=(%r,%r,%r)' % (attr('min'), attr('max'), attr('step'),
                                             minv, maxv, stepv))
    check('A11 仍只有一个 #contextMenu 面板（region 不变量）',
          UI.count('class="context-menu"') == 1 and UI.count('id="contextMenu"') == 1)
    i_cm = UI.find('id="contextMenu"')
    i_size = UI.find('id="menuSize"')
    check('A12 menuSize 与 menuTick 同在 #contextMenu 里（隐藏切换视图）',
          0 < i_cm < UI.find('id="menuTick"') < i_size < UI.find('</body>'))

    check('A13 open-size 切换视图',
          "a === 'open-size'" in UI and "isSize" in UI and "'size'" in UI)
    check('A14 滑动条点击不关菜单（.menu-range-wrap 守卫）',
          "closest('.menu-range-wrap')" in UI)
    check('A15 input 绑定 setPetSize',
          "sr.addEventListener('input'" in UI
          and 'setPetSize(parseInt(sr.value, 10))' in UI)
    check('A16 缩放走 --pet-scale（slot 布局 + zoom transform）',
          'calc(160px * var(--pet-scale, 1))' in UI
          and 'calc(210px * var(--pet-scale, 1))' in UI
          and 'transform: scale(var(--pet-scale, 1))' in UI)
    check('A17 缩放后重置角色底板采样（否则水族箱停在旧尺寸）',
          'cardSamples = (typeof CARD_SAMPLES' in UI and 'cardUnion = null' in UI)
    check('A18 窗口 resize 会重推 region',
          "addEventListener('resize'" in UI)
    check('A19 保存失败有回滚 + 气泡提示',
          '大小没保存成功' in UI and 'petSizeFailed' in UI)
    check('A20 POST body 键名 petSize',
          'JSON.stringify({ petSize: pct })' in UI)
    check('A21 滑动条防抖 150ms 后 POST', 'sizePostTimer' in UI and '}, 150);' in UI)
    check('A22 半偶舍入与 Python round 对齐', 'roundHalfEvenNum' in UI)

    check('A23 设置键集合新增 petSize',
          "'openCorpusSeq', 'petSize'" in ST_SRC)
    check('A24 POST /settings 有 petSize 分支并调窗口同步',
          "if 'petSize' in msg:" in ST_SRC
          and 'apply_pet_window_size(cur_size)' in ST_SRC)
    check('A25 启动窗口尺寸走 pet_window_size（standalone + main）',
          'win_w, win_h = pet_window_size(' in ST_SRC
          and 'win_w, win_h = pet_window_size(' in MAIN_SRC)
    check('A26 standalone 把 pet_size 传给 load_html',
          'pet_size=settings.get(' in ST_SRC)
    check('A27 设置文件读写都带 petSize（load/_settings_from_disk/payload）',
          ST_SRC.count("'petSize': clamp_pet_size(") >= 2
          and "'petSize': settings.get('petSize', PET_SIZE_DEFAULT)" in ST_SRC)
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('B clamp_pet_size / pet_window_size 边界')
# ===========================================================================
try:
    clamp_pet_size = getattr(st, 'clamp_pet_size', None)
    check('B0 clamp_pet_size 存在', callable(clamp_pet_size))
    cases = [
        ('in-range', 100, 100), ('min', 60, 60), ('max', 160, 160),
        ('below-min', 0, 60), ('negative', -5, 60), ('above-max', 999, 160),
        ('str-number', '90', 90), ('float-up', '87.6', 88),
        ('half-even', 112.5, 112),
        ('bool-true', True, 100), ('bool-false', False, 100),
        ('garbage', 'abc', 100), ('none', None, 100), ('empty', '', 100),
        ('list', [120], 100), ('dict', {'a': 1}, 100),
        ('inf', float('inf'), 100), ('-inf', float('-inf'), 100),
        ('nan', float('nan'), 100),
    ]
    if callable(clamp_pet_size):
        for name, raw, want in cases:
            got = clamp_pet_size(raw)
            check('B1 clamp:%s(%r)->%s' % (name, raw, want), got == want, 'got=%r' % got)

    pws = getattr(pc, 'pet_window_size', None)
    check('B2 pet_window_size 存在', callable(pws))
    if callable(pws):
        wcases = [
            ('100%', 100, (300, 480)), ('60%', 60, (300, 396)),
            ('160%', 160, (300, 606)), ('130%', 130, (300, 543)),
            ('0->60%', 0, (300, 396)), ('999->160%', 999, (300, 606)),
            ('none->100%', None, (300, 480)), ('garbage->100%', 'abc', (300, 480)),
            ('bool->100%', True, (300, 480)), ('inf->100%', float('inf'), (300, 480)),
        ]
        for name, raw, want in wcases:
            got = pws(raw)
            check('B3 window:%s -> %s' % (name, str(want)), got == want, 'got=%r' % (got,))
        check('B4 高度公式 = 480 + 210*(s-1)',
              pws(100)[1] == 480 and pws(150)[1] == 585 and pws(80)[1] == 438,
              '150->%r 80->%r' % (pws(150)[1], pws(80)[1]))
except Exception as exc:
    check('B 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('C 设置文件语义（隔离在临时路径）')
# ===========================================================================
try:
    SETTINGS = st.SETTINGS_PATH
    check('C0 设置落点已被测试隔离',
          os.path.dirname(os.path.abspath(SETTINGS)) == os.path.abspath(TMP),
          SETTINGS)

    def read_pet_from_file(text):
        if os.path.exists(SETTINGS):
            os.remove(SETTINGS)
        if text is not None:
            io.open(SETTINGS, 'w', encoding='utf-8').write(text)
        return st.load_settings().get('petSize')

    fcases = [
        ('missing-file', None, 100), ('empty-obj', '{}', 100),
        ('valid-140', '{"petSize": 140}', 140),
        ('above-160', '{"petSize": 999}', 160), ('below-60', '{"petSize": 5}', 60),
        ('garbage', '{"petSize": "abc"}', 100), ('null', '{"petSize": null}', 100),
        ('bool', '{"petSize": true}', 100), ('corrupt', '{not json', 100),
        ('array', '[120]', 100),
    ]
    for name, text, want in fcases:
        got = read_pet_from_file(text)
        check('C1 load_settings:%s -> %s' % (name, want), got == want, 'got=%r' % got)
except Exception as exc:
    check('C 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('D 真服务端 /settings（GET/POST）')
# ===========================================================================
srv = None
try:
    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    PORT = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def req(method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        r = urllib.request.Request('http://127.0.0.1:%d%s' % (PORT, path),
                                   data=data, method=method,
                                   headers={'Content-Type': 'application/json'})
        try:
            with OPENER.open(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', 'replace')
            try:
                return e.code, json.loads(body)
            except Exception:
                return e.code, body

    # 种一份带"注释键"的设置文件：未知键必须被保留（0.3.47 的契约）
    io.open(SETTINGS, 'w', encoding='utf-8').write(json.dumps({
        'detectIntervalSec': 9, 'openCorpusSeq': 4, 'petSize': 120, 'note': 'keep'}))

    stt, d = req('GET', '/settings')
    check('D1 GET /settings 200 且带 petSize/range',
          stt == 200 and isinstance(d, dict) and d.get('petSize') == 120
          and d.get('sizeMin') == 60 and d.get('sizeMax') == 160
          and d.get('sizeStep') == 5, d)
    check('D2 GET 仍带旧的检测周期字段（没被改坏）',
          isinstance(d, dict) and d.get('detectIntervalSec') == 9
          and d.get('min') == 1 and d.get('max') == 60
          and d.get('openCorpusSeq') == 4, d)

    stt, d = req('POST', '/settings', {'petSize': 140})
    on_disk = json.load(io.open(SETTINGS, encoding='utf-8'))
    check('D3 POST petSize=140 -> 200 / 140 / saved=True',
          stt == 200 and d.get('petSize') == 140 and d.get('saved') is True, d)
    check('D4 磁盘落盘：petSize=140 且其它键原样保留',
          on_disk.get('petSize') == 140 and on_disk.get('detectIntervalSec') == 9
          and on_disk.get('openCorpusSeq') == 4 and on_disk.get('note') == 'keep',
          on_disk)

    for name, payload, want in [
        ('999->160', {'petSize': 999}, 160),
        ('30->60', {'petSize': 30}, 60),
        ('abc->100', {'petSize': 'abc'}, 100),
        ('True->100', {'petSize': True}, 100),
        ('null->100', {'petSize': None}, 100),
        ('112.5->112(half-even)', {'petSize': 112.5}, 112),
        ('140->140', {'petSize': 140}, 140),
    ]:
        stt, d = req('POST', '/settings', payload)
        check('D5 POST %s' % name,
              stt == 200 and isinstance(d, dict) and d.get('petSize') == want
              and d.get('saved') is True, 'st=%s body=%r' % (stt, d))

    stt, d = req('POST', '/settings', {'other': 1})
    check('D6 无 petSize/openCorpus/detectIntervalSec 仍 400', stt == 400, (stt, d))

    # 对照：旧的检测周期接口仍工作，且不会把 petSize 冲掉
    stt, d = req('POST', '/settings', {'detectIntervalSec': 5})
    on_disk = json.load(io.open(SETTINGS, encoding='utf-8'))
    check('D7 对照：POST detectIntervalSec=5 仍 200/5',
          stt == 200 and d.get('detectIntervalSec') == 5, (stt, d))
    check('D8 改检测周期不冲掉 petSize 与未知键',
          on_disk.get('detectIntervalSec') == 5 and on_disk.get('petSize') == 140
          and on_disk.get('note') == 'keep', on_disk)
except Exception as exc:
    check('D 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('E 窗口高度同步（假窗口）')
# ===========================================================================
try:
    class _FakeWin:
        def __init__(self):
            self.calls = []

        def resize(self, *args):
            self.calls.append(args)

    class _FakeApi:
        def __init__(self):
            self._window = _FakeWin()

    fake = _FakeApi()
    st._api_ref = fake
    stt, d = req('POST', '/settings', {'petSize': 130})
    check('E1 POST petSize=130 200/saved', stt == 200 and d.get('saved') is True, d)
    check('E2 确实调了 1 次 window.resize', len(fake._window.calls) == 1,
          fake._window.calls)
    if fake._window.calls:
        call = fake._window.calls[0]
        check('E3 resize 逻辑尺寸 (300, 543)',
              len(call) >= 2 and call[0] == 300 and call[1] == 543, call)
        check('E4 保持右下角锚定（FixPoint EAST|SOUTH = 12）',
              len(call) >= 3 and getattr(call[2], 'value', call[2]) == 12, call)

    stt, d = req('POST', '/settings', {'petSize': 160})
    call = fake._window.calls[-1] if fake._window.calls else ()
    check('E5 160% -> (300, 606)', len(call) >= 2 and call[:2] == (300, 606), call)

    # 没窗口（headless / 测试 / 窗口还没建好）时：设置照样保存成功
    st._api_ref = None
    stt, d = req('POST', '/settings', {'petSize': 110})
    check('E6 无窗口时 POST 仍 200 且 saved=True',
          stt == 200 and d.get('saved') is True and d.get('petSize') == 110, (stt, d))
    check('E7 apply_pet_window_size 无窗口返回 (False, "no window")',
          st.apply_pet_window_size(100) == (False, 'no window'),
          st.apply_pet_window_size(100))
except Exception as exc:
    check('E 段未崩', False, '%s: %r' % (type(exc).__name__, exc))
finally:
    st._api_ref = None
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass

# 清理临时目录（含设置文件与日志）
try:
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass

# ===========================================================================
print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
