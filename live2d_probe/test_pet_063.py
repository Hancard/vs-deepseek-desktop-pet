# -*- coding: utf-8 -*-
"""test_pet_063.py — 0.4.9 端口解析两端口径：Python `\\d` 是 Unicode 感知、
JS `\\d` 恒为 ASCII（0.3.50 修 `_NUM_RE` 时漏了 `_PORT_RE`）。

## 缺陷

`desktop_pet/standalone.py` 的 `_PORT_RE = re.compile(r'^[+-]?\\d+$')` 用的是
`\\d` —— Python 的 str 正则里它匹配**所有十进制数字**（Nd 类，含阿拉伯-印度
数字 `٢٠٠٠٠`、全角 `２００００` 等），而 `src/extension.ts` 的
`/^[+-]?\\d+$/` 里 `\\d` 恒为 ASCII。于是同一个环境变量值两端算出不同端口：

    AIRI_STANDALONE_PORT=٢٠٠٠٠   Python → 20000（监听 20000，且不告警）
                                 扩展   → 19876（往 19876 推）
    AIRI_STANDALONE_PORT=２００００ 同理（中文输入法下很容易打出来）

结果：扩展往 A 端口推、桌宠在 B 端口听 —— 状态栏永远"未运行"、气泡一条
都没有，两边日志都正常（与 0.3.48 那段注释里描述的故障一模一样）。

修法：`_PORT_RE` 改用 `[0-9]`（与 `_NUM_RE` / `_SEQ_RE` 同一个口径）。
"""
import io
import os
import re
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

TMP = tempfile.mkdtemp(prefix='airi_test063_')
os.environ['AIRI_PET_LOG'] = os.path.join(TMP, 'pet.log')
os.environ['AIRI_PET_SETTINGS'] = os.path.join(TMP, 'settings.json')
os.environ['AIRI_PET_CORPUS'] = os.path.join(TMP, 'corpus.jsonc')
os.environ.pop('AIRI_STANDALONE_PORT', None)
os.environ.pop('DEEPSEEK_API_KEY', None)
sys.path.insert(0, os.path.join(ROOT, 'desktop_pet'))

EXT = os.path.join(ROOT, 'src', 'extension.ts')
ST = os.path.join(ROOT, 'desktop_pet', 'standalone.py')
ST_SRC = io.open(ST, encoding='utf-8-sig').read()
EXT_SRC = io.open(EXT, encoding='utf-8').read()

print('--- 0.4.9 端口解析：Python 与 JS 都只认 ASCII 十进制数字 ---')

# ===========================================================================
# A 静态
# ===========================================================================
try:
    m_port = re.search(r'^_PORT_RE = re\.compile\((r.*)\)\s*$', ST_SRC, re.M)
    pat_port = m_port.group(1) if m_port else ''
    check('A1 _PORT_RE 用 [0-9] 而不是 \\d',
          bool(m_port) and '[0-9]' in pat_port and '\\d' not in pat_port,
          'pattern=%r' % pat_port)
    for name in ('_NUM_RE', '_SEQ_RE'):
        m = re.search(r'^%s = re\.compile\((r.*)\)\s*$' % name, ST_SRC, re.M)
        p = m.group(1) if m else ''
        check('A2 %s 也不含 \\d（同一口径）' % name,
              bool(m) and '\\d' not in p, 'pattern=%r' % p)
    check('A3 extension.ts 仍是 ASCII 的 /^[+-]?\\d+$/',
          '/^[+-]?\\\\d+$/' in EXT_SRC or '/^[+-]?\\d+$/' in EXT_SRC)
except Exception as exc:
    check('A 段未崩', False, '%s: %r' % (type(exc).__name__, exc))


def run_node(js, env_extra):
    d = tempfile.mkdtemp(prefix='airi_test063n_')
    p = os.path.join(d, 't.js')
    try:
        io.open(p, 'w', encoding='utf-8', newline='').write(js)
        env = os.environ.copy()
        env.update(env_extra)
        r = subprocess.run([NODE, p], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=30,
                           env=env, stdin=subprocess.DEVNULL)
        return (r.stdout or '').strip(), (r.stderr or ''), r.returncode
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ===========================================================================
# B 逐值对撞（与 test_pet_048 A 段同一套 harness，加了 Unicode 数字样本）
# ===========================================================================
try:
    start = 'const STANDALONE_PORT = (() => {'
    i = EXT_SRC.find(start)
    j = EXT_SRC.find('})();', i + len(start))
    seg = EXT_SRC[i:j + 5] if 0 <= i < j else ''
    check('B0 抠到 STANDALONE_PORT 段', bool(seg) and 'AIRI_STANDALONE_PORT' in seg,
          'seg=%r' % seg[:80])

    import standalone  # noqa: E402

    harness = seg + '\nprocess.stdout.write(String(STANDALONE_PORT));\n'

    cases = [
        # 控制组：ASCII 合法值必须照常认
        '19876', '19999', ' 23456 ', '+12345', '65535', '1',
        # 控制组：ASCII 垃圾继续回落
        '', 'abc', '0x10', '1e3', '12345.0', '1_0', '0', '65536',
        # 本轮目标：Unicode 十进制数字 —— 两端都必须回落 19876
        '\u0662\u0660\u0660\u0660\u0660',   # ٢٠٠٠٠  阿拉伯-印度数字 20000
        '\uff12\uff10\uff10\uff10\uff10',   # ２００００ 全角 20000
        '\u0661\u0662\u0663\u0664\u0665',   # ١٢٣٤٥  12345
        '\uff11\uff12\uff13',               # １２３   123
        '\uff16\uff15\uff15\uff13\uff15',   # ６５５３５ 65535
        '\u0967\u0968\u0969',               # १२३   天城文 123
    ]
    expect_fallback = cases[-6:]
    rows = []
    for v in cases:
        js_out, jerr, rc = run_node(harness, {'AIRI_STANDALONE_PORT': v})
        os.environ['AIRI_STANDALONE_PORT'] = v
        try:
            standalone._port_warning.clear()
            py = standalone.resolve_port()
            warned = list(standalone._port_warning)
        finally:
            os.environ.pop('AIRI_STANDALONE_PORT', None)
        rows.append((v, js_out, py, rc, warned))
        shown = v if all(ord(c) < 128 for c in v) else 'U+' + ' '.join(
            '%04X' % ord(c) for c in v[:3]) + '...'
        print('      %-22s ext=%-6s pet=%-6s %s'
              % (shown, js_out, py, 'OK' if str(py) == js_out else '** 分歧 **'))

    bad = [r for r in rows if rc != 0 or str(r[2]) != r[1]]
    check('B1 全部 %d 个取值两端算出同一个端口' % len(rows), not bad,
          '不一致: %r' % [(r[0], r[1], r[2]) for r in bad][:6])

    d = {r[0]: r for r in rows}
    check('B2 控制组：ASCII 合法值照常认（19999/23456/+12345/65535）',
          d['19999'][2] == 19999 and d[' 23456 '][2] == 23456
          and d['+12345'][2] == 12345 and d['65535'][2] == 65535
          and all(str(d[k][2]) == d[k][1] for k in
                  ('19999', ' 23456 ', '+12345', '65535')),
          repr([(k, d[k][1], d[k][2]) for k in ('19999', ' 23456 ', '+12345', '65535')]))
    check('B3 Unicode 数字两端都回落 19876（旧码 Python 认成 20000/12345/123…）',
          all(d[v][2] == 19876 and d[v][1] == '19876' for v in expect_fallback),
          repr([(v, d[v][1], d[v][2]) for v in expect_fallback]))
    check('B4 Unicode 数字回落时 Python 也留了告警（不是静默换端口）',
          all(d[v][4] for v in expect_fallback),
          repr([(v, d[v][4]) for v in expect_fallback]))
    check('B5 对照：合法 ASCII 值不产生告警',
          not any(d[k][4] for k in ('19876', '19999', ' 23456 ', '+12345',
                                    '65535', '1')),
          repr([(k, d[k][4]) for k in ('19876', '19999')]))
except Exception as exc:
    check('B 段未崩', False, '%s: %r' % (type(exc).__name__, exc))
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print('\n==== %d PASS / %d FAIL ====' % (PASS, FAIL))
if FAIL:
    sys.exit(1)
