# -*- coding: utf-8 -*-
"""0.5.3 回归测试：四处"文档/注释承诺了、代码在另一条路上没兑现"。

  A 段  `python_backend/corpus.py` · 点击台词池漏了占位符白名单
        README / 文件头承诺"写了用不到的占位符那一条会被忽略（免得气泡里冒出
        {xxx}）"，而 `_clean_click_pool` 只校验了情绪词。点击这条链**从不做
        占位符替换**，所以 `["{file} 又错了","angry"]` 被收下、dropped 仍是 0，
        点一下角色气泡里就是字面量 `{file} 又错了`。

  B 段  `desktop_pet/standalone.py` · 设置保存的两条异常路径
        B1 两次读盘之间文件刚被写回（raw=None / disk 可读）→ `raw.items()`
           AttributeError 穿出 `_persist_locked`，/settings 处理器崩掉；
        B3 未知键含孤立代理转义（`"\\ud800"`）→ utf-8 写出抛
           UnicodeEncodeError（ValueError 不是 OSError）→ 异常穿出，且
           `settings[key]` 已提前改成新值（内存 12 / 磁盘 30）、tmp 残留。

  C 段  `src/extension.ts` · 启动时"文件存在却读不出来"丢了基线
        启动时 `coerceCorpusSeq(readCorpusOpenSeq())` → 读不出来得 undefined
        → 用户把设置文件改好后，上一次会话留下的旧序号（如 5）被当成新请求
        → VS Code 自己把语料文件弹出来（用户没点菜单）。与 0.3.49 同一条不变量。

  D 段  `start.bat` · AIRI_PYTHON_PATH 没经 `where` 校验
        注释写着"Every candidate is checked with `where` before use"，
        但环境变量这一支直接 `goto :have` —— 指错路径时既不回落 PATH 上的
        Python，也不报错，只是子窗口一闪而过。
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading

TMP = tempfile.mkdtemp(prefix='airi_test067_')
REPO = r'S:\My event\projects\vscode-anime-assistent'
PET = os.path.join(REPO, 'desktop_pet')
EXT = os.path.join(REPO, 'src', 'extension.ts')
CORPUS_SRC = os.path.join(REPO, 'python_backend', 'corpus.py')
BAT = os.path.join(REPO, 'start.bat')

try:
    from node_finder import find_node as _find_node
    NODE = _find_node() or ''
except Exception:
    NODE = ''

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
# 环境变量必须在 import standalone / corpus 之前设好（0.3.28 的教训）
# ===========================================================================
SP = os.path.join(TMP, 'settings.json')
LOG = os.path.join(TMP, 'pet.log')
CORP = os.path.join(TMP, 'corpus.jsonc')
os.environ['AIRI_PET_SETTINGS'] = SP
os.environ['AIRI_PET_LOG'] = LOG
os.environ['AIRI_PET_CORPUS'] = CORP
os.environ['AIRI_NO_WINDOW'] = '1'
sys.path.insert(0, PET)
sys.path.insert(0, os.path.join(REPO, 'python_backend'))


def put_corpus(obj):
    with io.open(CORP, 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(obj, ensure_ascii=False))


def fresh_corpus_module():
    for m in ('corpus',):
        if m in sys.modules:
            del sys.modules[m]
    import corpus as _c
    return _c


# ===========================================================================
section('A corpus · 点击台词池的占位符白名单')
# ===========================================================================
try:
    import ast as _ast
    csrc = io.open(CORPUS_SRC, encoding='utf-8-sig').read()
    _tree = _ast.parse(csrc)
    _fn_src = ''
    for _n in _ast.walk(_tree):
        if isinstance(_n, _ast.FunctionDef) and _n.name == '_clean_click_pool':
            _fn_src = _ast.get_source_segment(csrc, _n) or ''
            break
    check('A0 抠到 _clean_click_pool', bool(_fn_src), 'len=%d' % len(_fn_src))
    check('A1 _clean_click_pool 里有占位符白名单校验（_PLACEHOLDER_RE）',
          '_PLACEHOLDER_RE' in _fn_src, _fn_src[-280:])

    corpus = fresh_corpus_module()
    put_corpus({'click_lines': {'head': [
        ['{file} 又错了', 'angry'],
        ['{ line } 看看', 'happy'],
        ['正常的摸头', 'happy'],
    ]}})
    got = list(corpus.get_click_lines('head'))
    check('A2 含占位符的点击台词被丢弃，其余保留',
          got == [('正常的摸头', 'happy')], 'got=%r' % (got,))
    check('A3 丢弃计数 = 2（旧码是 0）',
          corpus.corpus_status()['dropped'] == 2,
          'dropped=%r' % corpus.corpus_status()['dropped'])

    # 对照：整个分区都非法 → 回落内置（不能空池）
    put_corpus({'click_lines': {'head': [['{file} x', 'angry']]}})
    got2 = list(corpus.get_click_lines('head'))
    check('A4 对照：整个池都被丢掉时回落内置 head 池',
          got2 == list(corpus.CLICK_LINES['head']), 'n=%d' % len(got2))

    # 对照：花括号带空格（非占位符形态）照旧放行，不误伤台词
    put_corpus({'click_lines': {'head': [
        ['if (x) { return } 哈哈', 'happy'],
        ['摸摸头', 'happy'],
    ]}})
    got3 = list(corpus.get_click_lines('head'))
    check('A5 对照：带空格的普通花括号文本不被误杀',
          got3 == [('if (x) { return } 哈哈', 'happy'), ('摸摸头', 'happy')],
          'got=%r' % (got3,))

    # 对照：场景台词的占位符规则不变（file_scan 允许多个占位符）
    put_corpus({'scenes': {'file_scan': ['{file} 里有 {count} 个 bug，第 {line} 行']}})
    check('A6 对照：场景台词里的合法占位符照旧保留',
          corpus.get_lines('file_scan') == ['{file} 里有 {count} 个 bug，第 {line} 行'],
          'got=%r' % (corpus.get_lines('file_scan'),))
except Exception as exc:
    check('A 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('B standalone · 设置保存的两条异常路径（真 HTTP 服务端）')
# ===========================================================================
try:
    import standalone as st
    import urllib.request
    import urllib.error
    from http.server import ThreadingHTTPServer

    orig_raw = st._raw_settings_from_disk

    def write_settings_bytes(bs):
        with io.open(SP, 'wb') as fh:
            fh.write(bs)

    def write_settings(obj):
        write_settings_bytes(json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def read_disk():
        return st._raw_settings_from_disk()

    def reset_mem():
        st.settings.clear()
        st.settings.update(st.load_settings())

    # ---- B1：raw 第一次读失败（文件正被截断/占用），第二次能读 ----
    write_settings({'detectIntervalSec': 30, 'openCorpusSeq': 3,
                    'petSize': 100, 'mine': 1})
    reset_mem()
    calls = {'n': 0}

    def flaky_raw():
        calls['n'] += 1
        if calls['n'] == 1:
            return None
        return orig_raw()

    st._raw_settings_from_disk = flaky_raw
    try:
        ok1 = st._persist_locked('detectIntervalSec', 12)
    except Exception as exc:
        ok1 = 'RAISED:%s' % type(exc).__name__
    finally:
        st._raw_settings_from_disk = orig_raw
    d1 = read_disk() or {}
    check('B1 两次读盘不一致时保存不崩、照常落盘',
          ok1 is True and d1.get('detectIntervalSec') == 12,
          'ok=%r disk=%r' % (ok1, d1))
    check('B2 未知键 mine 仍保留（重读原文生效）',
          d1.get('mine') == 1 and d1.get('openCorpusSeq') == 3, 'disk=%r' % (d1,))

    # ---- B3：未知键里有孤立代理转义 → 写盘 ValueError（UnicodeEncodeError）----
    raw_sur = (b'{"detectIntervalSec": 30, "openCorpusSeq": 3, "petSize": 100, '
               b'"note": "\\ud800"}')
    write_settings_bytes(raw_sur)
    reset_mem()
    tmp_path = SP + '.tmp'
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def post_settings(obj):
        req = urllib.request.Request(
            'http://127.0.0.1:%d/settings' % port,
            data=json.dumps(obj).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
        with op.open(req, timeout=3) as r:
            return r.status, json.loads(r.read().decode('utf-8'))

    try:
        status, body = post_settings({'detectIntervalSec': 12})
        err = ''
    except Exception as exc:
        status, body, err = None, None, '%s: %s' % (type(exc).__name__, exc)
    after_bytes = io.open(SP, 'rb').read()
    check('B3 含孤立代理转义的设置文件下 POST /settings 仍拿到 200 响应',
          status == 200 and isinstance(body, dict),
          'status=%r err=%s' % (status, err))
    check('B4 响应 saved:false、回显磁盘旧值 30',
          isinstance(body, dict) and body.get('saved') is False
          and body.get('detectIntervalSec') == 30, 'body=%r' % (body,))
    check('B5 内存被回滚到 30（旧码停在 12）',
          st.settings.get('detectIntervalSec') == 30,
          'mem=%r' % st.settings.get('detectIntervalSec'))
    check('B6 磁盘文件一个字节都没动',
          after_bytes == raw_sur, 'len %d -> %d' % (len(raw_sur), len(after_bytes)))
    check('B7 tmp 文件被清掉（旧码残留 .tmp）', not os.path.exists(tmp_path))

    # ---- 对照：正常设置文件照旧保存成功 ----
    write_settings({'detectIntervalSec': 30, 'openCorpusSeq': 3,
                    'petSize': 100, 'mine': 'ok'})
    reset_mem()
    status, body = post_settings({'detectIntervalSec': 12})
    check('B8 对照：正常设置仍 200 + saved:true + 落盘 12 + 未知键保留',
          status == 200 and body.get('saved') is True
          and (read_disk() or {}).get('detectIntervalSec') == 12
          and (read_disk() or {}).get('mine') == 'ok',
          'body=%r disk=%r' % (body, read_disk()))
    srv.shutdown()
except Exception as exc:
    check('B 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('C extension.ts · 启动时"存在却读不出来"的设置文件')
# ===========================================================================
ESRC = io.open(EXT, encoding='utf-8').read().lstrip('\ufeff')
try:
    check('C0 引入"基线未定"标志并只在文件确实存在时置位',
          'corpusSeqUnseeded' in ESRC
          and 'CORPUS_SEQ_UNREADABLE' in ESRC
          and 'fs.existsSync(PET_SETTINGS_PATH)' in ESRC,
          'no corpusSeqUnseeded')
    _i = ESRC.find('async function openCorpusIfRequested(')
    _j = ESRC.find('\n}\n', _i)
    _body = ESRC[_i:_j] if _i >= 0 else ''
    _i_sent = _body.find('CORPUS_SEQ_UNREADABLE')
    _i_unseed = _body.find('corpusSeqUnseeded')
    check('C1 openCorpusIfRequested 里哨兵早退在前、"补基线"分支在其后',
          0 <= _i_sent < _i_unseed, 'sent=%d unseed=%d' % (_i_sent, _i_unseed))
except Exception as exc:
    check('C 静态段未崩', False, '%s: %s' % (type(exc).__name__, exc))

VSCODE_STUB = r"""
const CALLS = [];
class Disposable { constructor(fn) { this._fn = fn; } dispose() { if (this._fn) { this._fn(); } } }
const st = { text: '', tooltip: '', command: '', show() {}, dispose() {} };
module.exports = {
  __CALLS: CALLS,
  Disposable,
  StatusBarAlignment: { Left: 1, Right: 2 },
  ViewColumn: { Beside: -2 },
  DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
  Uri: { file(p) { return { scheme: 'file', fsPath: p, toString() { return 'file:///' + String(p).replace(/\\/g, '/'); } }; } },
  commands: { registerCommand() { return new Disposable(); }, executeCommand() { return Promise.resolve(); } },
  languages: { onDidChangeDiagnostics() { return new Disposable(); }, getDiagnostics() { return []; } },
  window: {
    activeTextEditor: undefined,
    createStatusBarItem() { return st; },
    showInformationMessage() { return Promise.resolve(undefined); },
    showWarningMessage() { return Promise.resolve(undefined); },
    showErrorMessage() { return Promise.resolve(undefined); },
    showTextDocument(doc) { CALLS.push(['showTextDocument', doc && doc.__path]); return Promise.resolve({}); },
  },
  workspace: {
    textDocuments: [],
    getConfiguration() { return { get(_k, d) { return d; } }; },
    onDidChangeConfiguration() { return new Disposable(); },
    openTextDocument(u) {
      const p = (u && u.fsPath) || String(u);
      CALLS.push(['openTextDocument', p]);
      return Promise.resolve({ __path: p, uri: u });
    },
  },
};
"""

PROBE_JS = r"""
const fs = require('fs');
const path = require('path');
const HOME = process.env.PROBE_HOME;
process.env.USERPROFILE = HOME;
process.env.HOME = HOME;
const SETTINGS = path.join(HOME, '.dsh', 'pets', 'airi-pet-settings.json');
const CORPUS = path.join(HOME, '.dsh', 'pets', 'airi-pet-corpus.jsonc');
const vscode = require('vscode');
const ext = require(process.env.PROBE_EXT);
const SPEC = JSON.parse(process.env.PROBE_SPEC);
function put(text) {
  const tmp = SETTINGS + '.probe';
  fs.writeFileSync(tmp, text, 'utf8');
  fs.renameSync(tmp, SETTINGS);
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function opens() { return vscode.__CALLS.filter((c) => c[0] === 'openTextDocument').length; }
(async () => {
  fs.mkdirSync(path.dirname(SETTINGS), { recursive: true });
  fs.writeFileSync(CORPUS, '// probe corpus\n', 'utf8');
  if (SPEC.init !== null) { put(SPEC.init); }   // init=null → 启动时设置文件根本不存在
  ext.activate({ extensionPath: process.env.PROBE_ROOT, subscriptions: [] });
  await sleep(1400);
  let prev = opens();
  const deltas = [];
  for (const step of SPEC.steps) {
    put(step);
    await sleep(1800);
    const now = opens();
    deltas.push(now - prev);
    prev = now;
  }
  console.log('DELTAS=' + JSON.stringify(deltas));
  process.exit(0);
})().catch((e) => { console.error('PROBE_FAIL', (e && e.stack) || e); process.exit(1); });
"""

SCEN = [
    ('C2 截断 JSON 启动 → 修好后同序号 5：不许弹（旧码 1 次）',
     '{"detectIntervalSec": 30, "openCorpusSeq": 5',
     ['{"detectIntervalSec": 30, "openCorpusSeq": 5}'], [0]),
    ('C3 空文件启动 → 写入有效 5：不许弹',
     '',
     ['{"detectIntervalSec": 30, "openCorpusSeq": 5}'], [0]),
    ('C4 对照：修好后只有周期键（序号被抹掉）→ 下一次 1 照常打开',
     '{"detectIntervalSec": 30, "openCorpusSeq": 5',
     ['{"detectIntervalSec": 30}',
      '{"detectIntervalSec": 30, "openCorpusSeq": 1}'], [0, 1]),
    ('C5 对照：有效 5 → 同 5 → 6',
     '{"detectIntervalSec": 30, "openCorpusSeq": 5}',
     ['{"detectIntervalSec": 30, "openCorpusSeq": 5}',
      '{"detectIntervalSec": 30, "openCorpusSeq": 6}'], [0, 1]),
    ('C6 对照：有效空对象 {} → 首个 1 要打开',
     '{}',
     ['{"detectIntervalSec": 30, "openCorpusSeq": 1}'], [1]),
    ('C7 对照：启动时设置文件不存在 → 首个 1 要打开',
     None,
     ['{"detectIntervalSec": 30, "openCorpusSeq": 1}'], [1]),
    ('C8 对照：截断启动 → 修成 5（基线）→ 下一次 6 打开',
     '{"detectIntervalSec": 30, "openCorpusSeq": 5',
     ['{"detectIntervalSec": 30, "openCorpusSeq": 5}',
      '{"detectIntervalSec": 30, "openCorpusSeq": 6}'], [0, 1]),
]

try:
    TSC = os.path.join(REPO, 'node_modules', 'typescript', 'bin', 'tsc')
    outdir = os.path.join(TMP, 'out')
    os.makedirs(os.path.join(TMP, 'node_modules', 'vscode'), exist_ok=True)
    with io.open(os.path.join(TMP, 'node_modules', 'vscode', 'index.js'),
                 'w', encoding='utf-8') as fh:
        fh.write(VSCODE_STUB)
    rr = subprocess.run(
        [NODE, TSC, EXT, '--module', 'commonjs', '--target', 'es2020',
         '--skipLibCheck', '--outDir', outdir],
        cwd=REPO, capture_output=True, text=True, timeout=300)
    emitted = os.path.join(outdir, 'extension.js')
    check('C9 从 src 现编译 extension.ts', os.path.isfile(emitted),
          ((rr.stdout or rr.stderr or '')[:200]))
    if os.path.isfile(emitted):
        probe = os.path.join(TMP, 'probe.js')
        with io.open(probe, 'w', encoding='utf-8') as fh:
            fh.write(PROBE_JS)
        for name, init, steps, expect in SCEN:
            home = tempfile.mkdtemp(dir=TMP, prefix='home_')
            env = dict(os.environ)
            env['NODE_PATH'] = os.path.join(TMP, 'node_modules')
            env['PROBE_HOME'] = home
            env['PROBE_EXT'] = emitted
            env['PROBE_ROOT'] = REPO
            env['PROBE_SPEC'] = json.dumps({'init': init, 'steps': steps})
            try:
                r = subprocess.run([NODE, probe], capture_output=True, text=True,
                                   timeout=120, env=env, cwd=TMP)
                got = None
                for line in (r.stdout or '').splitlines():
                    if line.startswith('DELTAS='):
                        got = json.loads(line.split('=', 1)[1])
                out_tail = ((r.stdout or '') + (r.stderr or ''))[-180:]
            except Exception as exc:
                got, out_tail = None, '%s: %s' % (type(exc).__name__, exc)
            check(name, got == expect,
                  'got=%r want=%r %s' % (got, expect, out_tail))
except Exception as exc:
    check('C 运行时段未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('D start.bat · AIRI_PYTHON_PATH 也要过 where 校验')
# ===========================================================================
try:
    braw = open(BAT, 'rb').read()
    btxt = braw.decode('ascii', 'replace')
    check('D0 start.bat 仍是纯 ASCII（cmd 码页陷阱）',
          all(b < 128 for b in braw))
    _k0 = btxt.find('set PYTHON=%AIRI_PYTHON_PATH%')
    _k1 = btxt.find('set PYTHON=python')
    seg = btxt[_k0:_k1] if 0 <= _k0 < _k1 else ''
    check('D1 环境变量候选后面紧跟 where 校验，不再直接 goto :have',
          'where "%PYTHON%"' in seg and 'goto :have' not in
          seg.replace('if not errorlevel 1 goto :have', '')
          and 'if not "%PYTHON%"=="" goto :have' not in seg,
          'seg=%r' % seg[:240])
    check('D2 校验失败时走 :try_path 回落（先告知再继续找 PATH）',
          'goto :try_path' in seg and ':try_path' in btxt,
          'seg=%r' % seg[:240])
    check('D3 回落到 PATH 的候选链照旧（python → python3 → py）',
          ':try_path\nset PYTHON=python' in btxt.replace('\r\n', '\n')
          and 'set PYTHON=python3' in btxt and 'set PYTHON=py' in btxt,
          'chain missing')
    check('D4 全找不到时仍报错退出（原行为不变）',
          'No Python interpreter found' in btxt and 'exit /b 1' in btxt)
except Exception as exc:
    check('D 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


print('\n'.join(LINES))
print()
print('==== %d PASS / %d FAIL ====' % (PASS, FAIL))
try:
    io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '_t067.txt'),
            'w', encoding='utf-8').write(
        '\n'.join(LINES) + '\n\n%d PASS / %d FAIL\n' % (PASS, FAIL))
except Exception:
    pass
sys.exit(1 if FAIL else 0)
