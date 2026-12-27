# -*- coding: utf-8 -*-
"""0.5.1 回归测试：设置文件带 UTF-8 BOM 时两端都把它当成"不可读"。

缺陷（0.5.1 修复）：
  README 教用户手改 `~/.dsh/pets/airi-pet-settings.json` 的命令是 PowerShell 的
  `Set-Content -Encoding utf8`，而 Windows PowerShell 5.1 的 `utf8` 会写
  **UTF-8 BOM**（实测 5.1.26100 写出 EF BB BF + JSON）。两端原来的读法都不认：

    · Python `open(SETTINGS_PATH, encoding='utf-8')` → `json.load` 抛
      "Unexpected UTF-8 BOM" → `load_settings()` 回落默认（写的 5 秒按 30 秒跑），
      `_raw_settings_from_disk()` 返回 None → `_persist_locked` 认为"文件存在
      但不可读"拒绝覆盖 → 右键菜单**任何一项**（检测周期 / 桌宠大小 / 编辑语料）
      都保存不了（一直回 saved:false）。
    · 扩展 `JSON.parse(fs.readFileSync(..., 'utf8'))` → SyntaxError →
      `readDetectIntervalMs()` 返回 undefined（沿用默认周期 / 改周期不生效）、
      `readCorpusOpenSeq()` 返回 `<unreadable>`（编辑语料请求永远读不到、
      不打开也不回执）。

判据：
  A 段 静态：两处读取都用了 utf-8-sig / 剥 BOM，且没有残留裸读设置文件的写法
  B 段 Python 真实行为：BOM 设置文件读得出值、GET 看得到、POST 能落盘
        （落盘后 BOM 被规整掉、其余键保留）；对照：真坏 JSON 仍拒绝覆盖
  C 段 真跑扩展（从 src 现编译 + vscode 桩 + 真 activate）：
        初始检测周期读到 5s（不是默认 30s）；BOM 文件改成 10 → 时钟换挡；
        BOM 里写 openCorpusSeq=1 → openTextDocument 打开一次；
        对照：无 BOM 写 seq=2 → 再打开一次（证明 watch 链路本身是通的）
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading

TMP = tempfile.mkdtemp(prefix='airi_test065_')
REPO = r'S:\My event\projects\vscode-anime-assistent'
try:
    from node_finder import find_node as _find_node
    NODE = _find_node() or ''
except Exception:
    NODE = ''
TSC = os.path.join(REPO, 'node_modules', 'typescript', 'bin', 'tsc')
EXT = os.path.join(REPO, 'src', 'extension.ts')
PET = os.path.join(REPO, 'desktop_pet')
BOM = b'\xef\xbb\xbf'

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


def grab(src, start, end_marker='\n}\n'):
    i = src.find(start)
    if i < 0:
        return ''
    j = src.find(end_marker, i + len(start))
    return src[i:j + len(end_marker)] if j > i else ''


# ===========================================================================
section('A 静态：两端的设置读取都认 BOM')
# ===========================================================================
try:
    ST = io.open(os.path.join(PET, 'standalone.py'), encoding='utf-8-sig').read()
    EX = io.open(EXT, encoding='utf-8-sig').read()

    def grab_py_func(src, sig):
        # 这些函数的末行就是字典字面量的 `}`，没有单独一行的 `}`，所以按下一个顶层 def 切
        i = src.find(sig)
        if i < 0:
            return ''
        j = src.find('\n\n\ndef ', i + len(sig))
        return src[i:j] if j > i else ''

    ls = grab_py_func(ST, 'def load_settings():')
    check('A0 抠到 load_settings', bool(ls), 'len=%d' % len(ls))
    check("A1 load_settings 用 utf-8-sig 读设置", "encoding='utf-8-sig'" in ls,
          'body=%r' % ls[:300])
    raw = grab_py_func(ST, 'def _raw_settings_from_disk():')
    check('A2 _raw_settings_from_disk 用 utf-8-sig 读设置',
          bool(raw) and "encoding='utf-8-sig'" in raw,
          'body=%r' % raw[:300])

    fn_c = grab(EX, 'function readCorpusOpenSeq(): unknown {')
    fn_d = grab(EX, 'function readDetectIntervalMs(): number | undefined {')
    check('A3 两处设置读取函数都抠到了',
          bool(fn_c) and bool(fn_d), 'c=%d d=%d' % (len(fn_c), len(fn_d)))
    check('A4 readCorpusOpenSeq 读设置时剥 UTF-8 BOM',
          '.replace(/^\\uFEFF/, \'\')' in fn_c, 'body=%r' % fn_c[:300])
    check('A5 readDetectIntervalMs 读设置时也剥 UTF-8 BOM',
          '.replace(/^\\uFEFF/, \'\')' in fn_d, 'body=%r' % fn_d[:300])
    check('A6 两处读取都直接走 readFileSync + 剥 BOM（没有漏掉 BOM 处理的写法）',
          EX.count("fs.readFileSync(PET_SETTINGS_PATH, 'utf8').replace(/^\\uFEFF/, '')") == 2
          and "fs.readFileSync(PET_SETTINGS_PATH, 'utf8'))" not in EX)
except Exception as exc:
    check('A 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('B Python 真实行为：BOM 设置文件可读、可保存')
# ===========================================================================
SP = os.path.join(TMP, 'airi-pet-settings.json')
LOG = os.path.join(TMP, 'pet.log')
CORP = os.path.join(TMP, 'airi-pet-corpus.jsonc')
# 环境变量必须在 import standalone 之前设（否则路径在 import 时定死）
os.environ['AIRI_PET_SETTINGS'] = SP
os.environ['AIRI_PET_LOG'] = LOG
os.environ['AIRI_PET_CORPUS'] = CORP
os.environ['AIRI_NO_WINDOW'] = '1'
sys.path.insert(0, PET)

import urllib.request  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


def write_bytes(p, data):
    with open(p, 'wb') as fh:
        fh.write(data)


def read_bytes(p):
    with open(p, 'rb') as fh:
        return fh.read()


def bom_json(obj):
    return BOM + json.dumps(obj, ensure_ascii=False).encode('utf-8')


try:
    import standalone as st
    check('B0 SETTINGS_PATH 指向临时文件', st.SETTINGS_PATH == SP,
          'got=%r' % st.SETTINGS_PATH)

    # ---- B1/B2：读得出用户写的值（旧码：回落默认 30/0/100） ----
    write_bytes(SP, bom_json({'detectIntervalSec': 5, 'openCorpusSeq': 7,
                              'petSize': 130}))
    got = st.load_settings()
    check('B1 BOM 文件里的值被读出来（旧码回落默认）',
          got == {'detectIntervalSec': 5, 'openCorpusSeq': 7, 'petSize': 130},
          'got=%r' % (got,))
    check('B2 _raw_settings_from_disk 不再是 None（写盘才能合并）',
          isinstance(st._raw_settings_from_disk(), dict)
          and st._raw_settings_from_disk().get('detectIntervalSec') == 5,
          'raw=%r' % (st._raw_settings_from_disk(),))

    # ---- 真服务端 ----
    srv = ThreadingHTTPServer(('127.0.0.1', 0), st.AiriHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(path):
        with op.open('http://127.0.0.1:%d%s' % (port, path), timeout=3) as r:
            return r.status, json.loads(r.read().decode('utf-8'))

    def post(path, obj):
        req = urllib.request.Request(
            'http://127.0.0.1:%d%s' % (port, path),
            data=json.dumps(obj).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
        with op.open(req, timeout=3) as r:
            return r.status, json.loads(r.read().decode('utf-8'))

    # ---- B3：GET /settings 看到 5 / 130（不是默认 30 / 100） ----
    status, body = get('/settings')
    check('B3 GET /settings 读到 BOM 文件里的 5 秒 / 130%',
          status == 200 and body.get('detectIntervalSec') == 5
          and body.get('petSize') == 130,
          'got=%r' % (body,))

    # ---- B4：POST 能保存（旧码 saved:false + 磁盘原样） ----
    status, body = post('/settings', {'detectIntervalSec': 10})
    disk = read_bytes(SP)
    ok_b4 = (status == 200 and body.get('saved') is True
             and body.get('detectIntervalSec') == 10
             and disk[:3] != BOM
             and json.loads(disk.decode('utf-8')).get('detectIntervalSec') == 10)
    check('B4 POST detectIntervalSec=10 保存成功且磁盘 BOM 被规整掉',
          ok_b4, 'resp=%r head=%r' % (body, disk[:24]))

    # ---- B5：BOM 文件上保存 petSize 不丢其它键（读改写合并） ----
    write_bytes(SP, bom_json({'detectIntervalSec': 6, 'petSize': 130}))
    status, body = post('/settings', {'petSize': 120})
    disk = read_bytes(SP)
    try:
        disk_obj = json.loads(disk.decode('utf-8'))
    except Exception:
        disk_obj = {}
    check('B5 BOM 文件上保存 petSize=120：成功、保留 detectIntervalSec=6、无 BOM 残留',
          status == 200 and body.get('saved') is True
          and disk_obj.get('petSize') == 120
          and disk_obj.get('detectIntervalSec') == 6
          and disk[:3] != BOM,
          'resp=%r disk=%r' % (body, disk[:80]))

    # ---- B6 对照：真坏 JSON 仍拒绝覆盖（0.3.46 的口径不许回归） ----
    bad = BOM + b'{ not json'
    write_bytes(SP, bad)
    status, body = post('/settings', {'detectIntervalSec': 10})
    check('B6 对照：真坏 JSON 仍 saved:false 且一个字节都不动',
          status == 200 and body.get('saved') is False and read_bytes(SP) == bad,
          'resp=%r disk=%r' % (body, read_bytes(SP)[:40]))

    # ---- B7 对照：无 BOM 的正常文件照旧（证明 B 段变化只来自 BOM） ----
    write_bytes(SP, json.dumps({'detectIntervalSec': 7}).encode('utf-8'))
    check('B7 对照：无 BOM 文件照旧读得出 7', st.load_settings()['detectIntervalSec'] == 7,
          repr(st.load_settings()))
    srv.shutdown()
except Exception as exc:
    check('B 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


# ===========================================================================
section('C 真跑扩展：BOM 设置文件下的检测周期与「编辑语料」')
# ===========================================================================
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
const LOGS = [];
console.log = function () { LOGS.push(Array.prototype.join.call(arguments, ' ')); };
const vscode = require('vscode');
const ext = require(process.env.PROBE_EXT);
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function writeSettings(obj, withBom) {
  fs.mkdirSync(path.dirname(SETTINGS), { recursive: true });
  const tmp = SETTINGS + '.probe';
  fs.writeFileSync(tmp, (withBom ? '\uFEFF' : '') + JSON.stringify(obj), 'utf8');
  fs.renameSync(tmp, SETTINGS);
}
(async () => {
  fs.mkdirSync(path.dirname(SETTINGS), { recursive: true });
  fs.writeFileSync(CORPUS, '// probe corpus\n', 'utf8');
  writeSettings({ detectIntervalSec: 5, openCorpusSeq: 0, petSize: 130 }, true);
  ext.activate({ extensionPath: process.env.PROBE_ROOT, subscriptions: [] });
  await sleep(1200);
  const ready = LOGS.filter((l) => l.indexOf('Ready.') >= 0);
  writeSettings({ detectIntervalSec: 10, openCorpusSeq: 0, petSize: 130 }, true);
  await sleep(1900);
  writeSettings({ detectIntervalSec: 10, openCorpusSeq: 1, petSize: 130 }, true);
  await sleep(1900);
  const opensAfterBom = vscode.__CALLS.filter((c) => c[0] === 'openTextDocument').length;
  writeSettings({ detectIntervalSec: 10, openCorpusSeq: 2, petSize: 130 }, false);
  await sleep(1900);
  const opensAfterPlain = vscode.__CALLS.filter((c) => c[0] === 'openTextDocument').length;
  process.stdout.write('RESULT=' + JSON.stringify({
    ready: ready,
    logs: LOGS,
    opensAfterBom: opensAfterBom,
    opensAfterPlain: opensAfterPlain,
  }) + '\n');
  process.exit(0);
})().catch((e) => {
  process.stdout.write('PROBE_FAIL ' + ((e && e.stack) || e) + '\n');
  process.exit(1);
});
"""


def compile_ext():
    outdir = os.path.join(TMP, 'out')
    os.makedirs(os.path.join(TMP, 'node_modules', 'vscode'), exist_ok=True)
    with io.open(os.path.join(TMP, 'node_modules', 'vscode', 'index.js'),
                 'w', encoding='utf-8') as fh:
        fh.write(VSCODE_STUB)
    r = subprocess.run(
        [NODE, TSC, EXT, '--module', 'commonjs', '--target', 'es2020',
         '--skipLibCheck', '--outDir', outdir],
        cwd=REPO, capture_output=True, text=True, timeout=300)
    emitted = os.path.join(outdir, 'extension.js')
    if not os.path.isfile(emitted):
        return None, 'tsc emit failed: %s' % ((r.stdout or r.stderr or '')[:300])
    return emitted, ''


try:
    emitted, err = compile_ext()
    if not emitted:
        check('C0 从 src 现编译', False, err)
    else:
        check('C0 从 src 现编译', True)
        home = tempfile.mkdtemp(dir=TMP, prefix='home_')
        probe = os.path.join(TMP, 'probe.js')
        with io.open(probe, 'w', encoding='utf-8') as fh:
            fh.write(PROBE_JS)
        env = dict(os.environ)
        env['NODE_PATH'] = os.path.join(TMP, 'node_modules')
        env['PROBE_HOME'] = home
        env['PROBE_EXT'] = emitted
        env['PROBE_ROOT'] = REPO
        env['AIRI_STANDALONE_PORT'] = '19899'   # 避开真的在跑的桌宠
        r = subprocess.run([NODE, probe], capture_output=True, text=True,
                           timeout=300, env=env, cwd=TMP)
        data = None
        for line in (r.stdout or '').splitlines():
            if line.startswith('RESULT='):
                try:
                    data = json.loads(line.split('=', 1)[1])
                except ValueError:
                    data = None
        check('C1 探针跑完并回传结果', data is not None,
              'rc=%s out=%r err=%r' % (r.returncode, (r.stdout or '')[-240:],
                                       (r.stderr or '')[-240:]))
        if data:
            ready_txt = ' '.join(data.get('ready') or [])
            logs = data.get('logs') or []
            check('C2 初始检测周期读到 BOM 文件里的 5s（旧码是默认 30s）',
                  'detect interval: 5s' in ready_txt,
                  'ready=%r' % (data.get('ready'),))
            check('C3 BOM 文件改成 10s 后时钟换挡（旧码读不出来、不换）',
                  any('detect interval 5s -> 10s' in l for l in logs),
                  'logs=%r' % (logs[-8:],))
            check('C4 BOM 文件里 openCorpusSeq=1 会打开语料（旧码 0 次）',
                  data.get('opensAfterBom') == 1,
                  'opens=%r' % (data.get('opensAfterBom'),))
            check('C5 对照：无 BOM 的 seq=2 再打开一次（watch 链路本身通）',
                  data.get('opensAfterPlain') == 2,
                  'opens=%r' % (data.get('opensAfterPlain'),))
except Exception as exc:
    check('C 段整体未崩', False, '%s: %s' % (type(exc).__name__, exc))


print('\n'.join(LINES))
print()
print('==== %d PASS / %d FAIL ====' % (PASS, FAIL))
try:
    io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '_t065.txt'),
            'w', encoding='utf-8').write(
        '\n'.join(LINES) + '\n\n%d PASS / %d FAIL\n' % (PASS, FAIL))
except Exception:
    pass
sys.exit(1 if FAIL else 0)
