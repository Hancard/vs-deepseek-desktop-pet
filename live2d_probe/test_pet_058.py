# -*- coding: utf-8 -*-
"""test_pet_058.py — 0.4.4 启动窗口尺寸归一化（pywebview frameless 把 300×480 缩成 284×441）。

## 缺陷（实测取证）

pywebview 的 winforms 后端在 `BrowserForm.__init__` 里先
`self.Size = Size(300, 480)`（此时 `resizable=False` 让 FormBorderStyle 还是
FixedSingle —— 这个 Size **含边框**），紧接着 `frameless=True` 把 FormBorderStyle
换成 None：WinForms 换边框时保留的是**客户区**，于是真实顶层窗口变成
**284×441**（宽少 16、高少 39）。

它带来两处用户可见的问题：

1. **0.4.3 的「桌宠大小」一拖就跳**：`pet_window_size(100) = (300, 480)`，
   而启动时真实窗口是 284×441 —— 拖一下滑块（哪怕只是把 100 再提交一次）就
   resize 成 300×480，宽度 +16、高度比公式值再跳 39；拖回 100% 也回不到
   启动时那个大小。
2. 启动落点按 300×480 算（`x=(屏宽-300-40)`、`y=(屏高-480-120)`），真实
   284×441 于是右边距/下边距是 56/159 而不是公式里的 40/120。

实测（修复前，真 pywebview 窗口 + GetWindowRect）：
    启动（100%）          1580,480 284x441
    POST petSize=100      1564,441 300x480     ← 同一值也跳
    POST petSize=105      1564,430 300x491
    POST petSize=150      1564,336 300x585
    POST petSize=100      1564,441 300x480

修法：启动后在窗口 shown 时按 `pet_window_size(petSize)` 再 resize 一次，
**锚左上角**（落点 x/y 本来就是按目标 w/h 算的）→ 右边距/下边距精确等于
40/120，且第一次拖滑块不再跳。用独立 daemon 线程：`Window.resize` 的
`@_shown_call` 在 shown 前会等事件（最多 20s），不能挡住 `webview.start`。

本测试覆盖：
  A. 静态：新增 helper 落点 / standalone 与旧入口 main.py 都在 start 前起归一化线程 /
     standalone 传 keep_corner=False / main.py 有 import threading
  B. `resize_window_to_pet_size`：keep_corner=False → 2 参 resize（无 FixPoint）、
     True → 3 参带 FixPoint(EAST|SOUTH=12)、窗口为 None / resize 抛错只返回 False
  C. `standalone.apply_pet_window_size` 走新 helper：默认锚右下角、keep_corner=False
     锚左上角、无窗口仍返回 (False, 'no window')
"""
import ast
import io
import os
import shutil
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


def section(title):
    print('\n--- %s ---' % title)


TMP = tempfile.mkdtemp(prefix='airi_test058_')
os.environ['AIRI_PET_LOG'] = os.path.join(TMP, 'pet.log')
os.environ['AIRI_PET_SETTINGS'] = os.path.join(TMP, 'settings.json')
os.environ['AIRI_PET_CORPUS'] = os.path.join(TMP, 'corpus.jsonc')
os.environ.pop('DEEPSEEK_API_KEY', None)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))
sys.path.insert(0, os.path.join(ROOT, 'python_backend'))

print('--- 0.4.4 启动窗口尺寸归一化 ---')

try:
    import common as pc
    import standalone as st

    CM_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'common.py'),
                     encoding='utf-8-sig').read()
    ST_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'standalone.py'),
                     encoding='utf-8-sig').read()
    MN_SRC = io.open(os.path.join(ROOT, 'desktop_pet', 'main.py'),
                     encoding='utf-8').read()
except Exception as exc:
    check('A0 模块可导入', False, '%s: %r' % (type(exc).__name__, exc))
    print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
    sys.exit(1)

# ===========================================================================
section('A 静态：归一化入口两处入口都在、都锚左上角')
# ===========================================================================
try:
    check('A1 common 暴露 resize_window_to_pet_size',
          callable(getattr(pc, 'resize_window_to_pet_size', None)))
    check('A2 standalone 的 apply_pet_window_size 接受 keep_corner',
          callable(getattr(st, 'apply_pet_window_size', None))
          and st.apply_pet_window_size.__code__.co_argcount >= 2)
    check('A3 standalone 启动前起归一化线程（keep_corner=False）',
          '_normalize_initial_size' in ST_SRC
          and 'apply_pet_window_size(_pct, keep_corner=False)' in ST_SRC
          and ST_SRC.find('Thread(target=_normalize_initial_size') < ST_SRC.find('webview.start(_after_window_ready'))
    check('A4 旧入口 main.py 也归一化 + import threading',
          'resize_window_to_pet_size(window, pet_size' in MN_SRC
          and 'keep_corner=False' in MN_SRC
          and 'import threading' in MN_SRC
          and MN_SRC.find('Thread(target=_normalize_initial_size') < MN_SRC.find('webview.start(_after_window_ready'))
    _st_norm = ST_SRC.find('Thread(target=_normalize_initial_size')
    _mn_norm = MN_SRC.find('Thread(target=_normalize_initial_size')
    check('A5 归一化线程是 daemon（不许拖住退出）',
          _st_norm > 0 and 'daemon=True' in ST_SRC[_st_norm - 80:_st_norm + 160],
          'pos=%d' % _st_norm)
    check('A6 main.py 归一化线程是 daemon',
          _mn_norm > 0 and 'daemon=True' in MN_SRC[_mn_norm - 80:_mn_norm + 160],
          'pos=%d' % _mn_norm)
    # 注释/字符串里不能把 keep_corner 的顺序弄反：启动必须 False、滑块必须 True
    check('A7 POST 处理器仍用默认 keep_corner（右下角锚定）',
          'apply_pet_window_size(cur_size)' in ST_SRC)
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('B resize_window_to_pet_size 单元（假窗口记录 resize 参数）')
# ===========================================================================
try:
    class FakeWin:
        def __init__(self, raise_on_3=False):
            self.calls = []
            self.raise_on_3 = raise_on_3

        def resize(self, *args):
            if self.raise_on_3 and len(args) > 2:
                raise TypeError('old pywebview: no fix_point arg')
            self.calls.append(args)

    fw = FakeWin()
    ok, detail = pc.resize_window_to_pet_size(fw, 100, keep_corner=False)
    check('B1 启动归一化：2 参 resize (300,480)', ok and fw.calls == [(300, 480)],
          'ok=%s detail=%r calls=%r' % (ok, detail, fw.calls))
    check('B2 detail 标注 top-left', 'top-left' in detail, detail)

    fw2 = FakeWin()
    ok, detail = pc.resize_window_to_pet_size(fw2, 150)
    call = fw2.calls[0] if fw2.calls else ()
    check('B3 滑块路径：3 参带 FixPoint(EAST|SOUTH=12) 且尺寸 (300,585)',
          ok and len(call) == 3 and call[:2] == (300, 585)
          and getattr(call[2], 'value', call[2]) == 12,
          'ok=%s detail=%r call=%r' % (ok, detail, call))

    fw3 = FakeWin()
    ok, detail = pc.resize_window_to_pet_size(fw3, 60, keep_corner=False)
    check('B4 60% 启动归一化 → (300,396)', ok and fw3.calls == [(300, 396)], fw3.calls)

    ok, detail = pc.resize_window_to_pet_size(None, 100)
    check('B5 window=None → (False, "no window")', ok is False and detail == 'no window',
          (ok, detail))

    fw_old = FakeWin(raise_on_3=True)
    ok, detail = pc.resize_window_to_pet_size(fw_old, 120)
    check('B6 老版本无 FixPoint：3 参抛错回落 2 参 (300,522)',
          ok and fw_old.calls == [(300, 522)],
          'ok=%s detail=%r calls=%r' % (ok, detail, fw_old.calls))

    class BadWin:
        def resize(self, *a):
            raise RuntimeError('boom')

    ok, detail = pc.resize_window_to_pet_size(BadWin(), 100)
    check('B7 resize 抛错不冒出去：(False, ...)', ok is False and 'resize failed' in detail,
          (ok, detail))
except Exception as exc:
    check('B 段未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
section('C standalone.apply_pet_window_size 经新 helper 的两条路径')
# ===========================================================================
try:
    class _Api:
        def __init__(self, win):
            self._window = win

    fw = FakeWin()
    st._api_ref = _Api(fw)
    ok, detail = st.apply_pet_window_size(130, keep_corner=False)
    check('C1 standalone keep_corner=False → 2 参 (300,543)',
          ok and fw.calls == [(300, 543)], 'ok=%s calls=%r' % (ok, fw.calls))

    fw2 = FakeWin()
    st._api_ref = _Api(fw2)
    ok, detail = st.apply_pet_window_size(130)
    c = fw2.calls[0] if fw2.calls else ()
    check('C2 默认 keep_corner=True → 3 参 + FixPoint 12',
          ok and len(c) == 3 and c[:2] == (300, 543)
          and getattr(c[2], 'value', c[2]) == 12, 'call=%r' % (c,))
except Exception as exc:
    check('C 段未崩', False, '%s: %r' % (type(exc).__name__, exc))
finally:
    st._api_ref = None

try:
    check('C3 无窗口仍 (False, "no window")',
          st.apply_pet_window_size(100) == (False, 'no window'),
          st.apply_pet_window_size(100))
except Exception as exc:
    check('C3 未崩', False, '%s: %r' % (type(exc).__name__, exc))

# ===========================================================================
shutil.rmtree(TMP, ignore_errors=True)
print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
