"""
standalone.py — deepseek 桌面宠物独立启动器

一键启动：python standalone.py
不依赖 VS Code 扩展，内置 SSE 服务器 + pywebview 窗口。

可选：VS Code 扩展可向 http://127.0.0.1:<port>/push POST 消息来推送诊断事件
（端口默认 19876，可用环境变量 AIRI_STANDALONE_PORT 覆盖）。
"""

import sys
import os
import json
import random
import re
import shutil
import socket
import subprocess
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
import urllib.request
from urllib.parse import urlsplit, parse_qs

from common import (get_screen_size, get_dpi_scale, WindowAPI, find_character_image,
                    load_html, start_asset_server, disable_window_backdrop,
                    fix_window_background, win_bg_mode,
                    PET_SIZE_MIN, PET_SIZE_MAX, PET_SIZE_STEP, PET_SIZE_DEFAULT,
                    pet_window_size, resize_window_to_pet_size)
import live2d_assets

# 导入 Python 后端（回复生成器）
_script_dir = os.path.dirname(os.path.abspath(__file__))
_backend_dir = os.path.join(os.path.dirname(_script_dir), 'python_backend')
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)
try:
    from response_generator import generate_response
    _backend_available = True
except Exception as e:
    _backend_available = False
    print(f'[airi-standalone] WARNING: Python backend not available: {e!r}')

# "这次触发是不是**故意不说话**"（0.4.2）。
# ⚠️ 判据必须来自生成器**同一份实现**：`generate_response` 用 `_as_trigger`
# 决定要不要 `return None`，而这边要判"None 是决定不说、还是生成失败"。
# 自己再写一份 `== 'heartbeat'` 的后果见 `is_silent_trigger` 的注释 ——
# 多一个空格就把心跳当成"全部清零"念出来。
# 单独一个 try 而不是并进上面那个：生成器可用但版本偏旧（缺这个函数）时，
# 不该把整个后端判成不可用 —— 那会让所有播报退化成内置台词。
try:
    from response_generator import is_silent_trigger as _is_silent_trigger
except Exception:
    def _is_silent_trigger(value):
        """回落口径：strip 之后是 heartbeat 才算"故意不说"。

        与 `_as_trigger` 的 strip 保持一致（这是修复前那个 bug 的全部内容）。
        """
        return isinstance(value, str) and value.strip() == 'heartbeat'

# 台词库（语料）。单独 try：它是**用户可编辑**的，而且点击台词也归它管
# （原来的 CLICK_LINES 已迁进 corpus.py）—— 不能因为 response_generator
# 那条链出问题就连"点一下有反应"都没了。
try:
    import corpus
except Exception as e:
    corpus = None
    print(f'[airi-standalone] WARNING: corpus module not available: {e!r}')

# ---------------------------------------------------------------------------
# 启动诊断 —— 同时打控制台和落盘
# ---------------------------------------------------------------------------
# 为什么必须落盘：VS Code 扩展是这样起桌宠的（src/extension.ts:launchStandalonePet）
#
#     spawn(python, [standalone.py], { cwd: petDir, detached: true,
#                                      stdio: 'ignore', windowsHide: true })
#
# **stdio:'ignore' 意味着这里 print 的任何东西都被丢掉。** 于是「Live2D 悄悄降级成
# 立绘」这类问题在用户侧零痕迹可查 —— 只能猜。所以关键诊断同时写一份到
# desktop_pet/.airi-pet.log（已 gitignore）。
#
# 每次启动会截断重写，只保留本次的日志，不会无限增长。
#
# ⚠️ 落点可用 AIRI_PET_LOG 覆盖，**测试必须覆盖它**（v0.3.27）。
# 原因：测试是 `import standalone` 之后直接 `start_server()` 起**进程内**服务器的，
# 于是测试自己的请求也会走这里的 log()，写进开发者的这份排障日志里 ——
# 而且没有任何标记能区分"这条是活的桌宠写的"还是"这条是我跑测试打进去的"。
# 实锤：test_push_hardening.py 那条故意投毒的非 UTF-8 `/event` 用例，
# 每跑一次就往真实日志追加一行
#     [airi-standalone] /event parse failed: JSONDecodeError(...)
# 上一轮（0.3.26）把它当成了"产品里一条来路不明的 parse 失败"记进 CHANGELOG
# 悬而未决 —— 就是被这个假线索带偏的。测试请设 AIRI_PET_LOG 到 %TEMP%，
# 见 live2d_probe/test_pet_log_isolation.py。
LOG_PATH = os.environ.get('AIRI_PET_LOG') or os.path.join(_script_dir, '.airi-pet.log')


# ---------------------------------------------------------------------------
# 桌宠设置（右键菜单可改，v0.3.28）
# ---------------------------------------------------------------------------
# 「检测周期」= 扩展侧那个桌宠响应时钟（petTick）的间隔：每 N 秒，桌宠最多主动
# 说一条（当前文件 bug 变化 / 工作区诊断变化）。范围 1~60 秒，默认 30 秒。
#
# 为什么设置存放在桌宠这一侧，而不是 VS Code 的 settings.json：
#   菜单在桌宠页面里，而真正跑时钟的是扩展 —— 两边之间本来**没有任何
#   「桌宠 → 扩展」的反向通道**（扩展只在 /push 上一路往桌宠送）。这里拿
#   「桌宠落盘一个 JSON、扩展 fs.watchFile 监听它」当通道，好处是：
#     * 只有桌宠一个写入方，不存在两边互相覆盖
#     * 天然持久化（重启 VS Code / 重开桌宠都还在）
#     * 扩展不需要轮询 HTTP（1 秒周期就意味着一秒一次本机请求）
#   代价是两边要约定同一个路径 —— 用 ~/.dsh/pets/（Live2D core 缓存也在那儿，
#   见 live2d_assets.py:ensure_core），不是为这个功能新发明的目录。
#
# ⚠️ 落点可用 AIRI_PET_SETTINGS 覆盖，**测试必须覆盖它**（与 AIRI_PET_LOG 同理）：
#   测试若直接 POST /settings，改掉的是用户真实的检测周期。
SETTINGS_PATH = (os.environ.get('AIRI_PET_SETTINGS')
                 or os.path.join(os.path.expanduser('~'), '.dsh', 'pets',
                                 'airi-pet-settings.json'))

DETECT_MIN_SEC = 1        # 用户指定：最短 1 秒
DETECT_MAX_SEC = 60       # 用户指定：最长 60 秒
DETECT_DEFAULT_SEC = 30   # 与扩展 petTick 的默认值保持一致

#: 设置文件里**本程序认得**的键。写盘时"已知键用归一化值、未知键原样保留"
#: 就是按这个集合分的（见 _persist_locked 的 ③-b）。
_SETTINGS_KEYS = frozenset(('detectIntervalSec', 'openCorpusSeq', 'petSize'))

DEFAULT_PORT = 19876      # 与扩展侧 extension.ts 的默认值必须一致
PORT_MIN = 1
PORT_MAX = 65535

#: 端口只认"十进制整数"（允许前后空白与正负号）—— 与 extension.ts 的
#: STANDALONE_PORT 判据逐字对应（0.3.48）。
#:
#: ⚠️ 以前这里直接用 `int(...)`，而扩展那边用 `Number()` + `Number.isInteger`：
#: 同一个环境变量值，两边算出**不同的端口**。实测分歧（两端各跑一次对撞）：
#: ```
#:   AIRI_STANDALONE_PORT    extension   standalone
#:     '0x10'                    16         19876
#:     '1e3'                   1000         19876
#:     '12345.0'              12345         19876
#: ```
#: 后果不是"端口错了"这么轻：扩展往 A 端口推、桌宠在 B 端口听，于是状态栏
#: 永远显示"未运行"、气泡一条都没有，而两边日志都完全正常 —— 用户以为桌宠
#: 没启动，重启多少次都一样。int() 还认 `'1_0'`（下划线分隔，Python 3.6+
#: 合法）这种 JS 永远算不出同一个数的写法。
#: 这一类"两实现同一件事、口径不同"本项目已经踩过三次（_as_number /
#: round 的银行家舍入 / 布尔的 int 子类），所以这里不再让两端各自解释。
#:
#: ⚠️ 数字类必须写 `[0-9]` 而**不是** `\d`（0.4.9，与 `_NUM_RE` 0.3.50 同一条教训）。
#: Python 的 `re` 对 str 模式的 `\d` 是 Unicode 感知的（匹配 Nd 类全部十进制数字），
#: 而 JS 的 `\d` 恒为 ASCII。于是 `AIRI_STANDALONE_PORT=٢٠٠٠٠`（阿拉伯-印度数字
#: 20000）或 `２００００`（全角，中文输入法下很容易打出来）时：
#:     Python: `int('٢٠٠٠٠')` = 20000 → 监听 20000（且不告警）
#:     JS:     /^[+-]?\d+$/ 不匹配 → 回落 19876
#: 扩展往 19876 推、桌宠在 20000 听 —— 状态栏永远"未运行"、气泡一条都没有，
#: 两边日志全正常。实测（0.4.9 修复前）：resolve_port('٢٠٠٠٠')=20000 /
#: 扩展表达式=19876；改 `[0-9]` 后两端都回落 19876 并留一条告警。
_PORT_RE = re.compile(r'^[+-]?[0-9]+$')


_port_warning = []      # resolve_port() 攒下的告警，由 flush_port_warning() 落盘


def resolve_port():
    """解析监听端口，坏输入 / 越界一律回落 DEFAULT_PORT（0.3.39）。

    ⚠️ 为什么要夹范围：端口 **0** 是合法整数，绑 0 = 让内核随机分配一个
    端口，绑定**成功** → server_ready 被 set → 启动守卫不触发 → 窗口照常
    弹出。但 load_html 往页面里注入的是 `http://127.0.0.1:0`，页面里的
    SSE / fetch 全部打到一个不存在的端口；扩展却仍往 19876 推。桌宠站得
    住、不说话、菜单读不到设置，而日志里一条异常都没有（实测：绑 0 拿到
    2106）。扩展侧 0.3.37 已经夹过 [1,65535]，这边一直没夹 —— 两头必须
    同一口径，否则"环境变量被设了个怪值"时表现完全对不上。

    ⚠️ "同一口径"包括**接受哪些写法**（0.3.48）：这里不再裸 `int()`，而是
    与 extension.ts 共用"十进制整数"这条判据，见 _PORT_RE 的注释。
    """
    raw = (os.environ.get('AIRI_STANDALONE_PORT') or '').strip()
    if not raw:
        return DEFAULT_PORT
    if not _PORT_RE.match(raw):
        _port_warning.append(
            'AIRI_STANDALONE_PORT=%r not a decimal integer, fallback to %d'
            % (os.environ.get('AIRI_STANDALONE_PORT'), DEFAULT_PORT))
        return DEFAULT_PORT
    port = int(raw)
    if not (PORT_MIN <= port <= PORT_MAX):
        _port_warning.append(
            'AIRI_STANDALONE_PORT=%r out of range [%d..%d], fallback to %d'
            % (os.environ.get('AIRI_STANDALONE_PORT'), PORT_MIN, PORT_MAX,
               DEFAULT_PORT))
        return DEFAULT_PORT
    return port


def flush_port_warning():
    """把 resolve_port() 攒下的告警真正写进日志（0.3.40）。

    ⚠️ 为什么不能在 resolve_port() 里直接 log：__main__ 里 `resolve_port()`
    跑在 `_ping_ok()` 守卫**之前**（要先知道端口才能探测），而守卫命中意味着
    "已经有实例在跑"——那份日志属于那个还在跑的进程。0.3.39 花了很大力气
    保证第二个进程不截断、不写那个日志，结果 resolve_port 自己往里追加了
    一行 `AIRI_STANDALONE_PORT='0' out of range`（实测：日志 +98 字节，
    且没有本次的 `--- boot ---`，看不出是哪个进程写的）。
    所以这里改成"先攒着，等守卫放行、_init_log() 之后再由 main() 落盘"。
    """
    while _port_warning:
        log('[airi-standalone] ' + _port_warning.pop(0))


#: 严格的"数字字面量"形态（0.3.45）。**只认十进制小数与科学计数**。
#:
#: ⚠️ 为什么不能用 `float(value)` 直接兜：Python 的 float() 认一堆 JS 的
#: `Number()` **不认**的写法，两边于是对同一个设置文件给出不同答案：
#:   · `float('1_0')` == 10（下划线分隔，Python 3.6+ 合法），`Number('1_0')` 是 NaN；
#:   · `float('  ')` 抛异常 → 回落 30，而 `Number('  ')` 是 **0**；
#:   · `float(True)` == 1.0 —— 布尔**是** int 的子类，设置文件里写
#:     `"detectIntervalSec": true`（合法 JSON）会把周期从 30 秒打成 **1 秒**。
#:     0.3.44 只在扩展侧挡了这半（`readDetectIntervalMs`），桌宠自己
#:     `load_settings()` 仍读成 1，而且下一次任何保存都会把这个 1 写回磁盘。
#: 统一成"先照这个正则判形态，再转换"，两边才可能真正一致。
#:
#: ⚠️ 数字类必须写 `[0-9]` 而**不是** `\d`（0.3.50）。Python 的 `re` 对 str
#: 模式的 `\d` 是 Unicode 感知的（匹配 Nd 类的**所有**十进制数字），而 JS 的
#: `\d` 恒为 ASCII。于是 `"detectIntervalSec": "٥"`（阿拉伯-印度数字 5）、
#: `"５"`（全角）、`"५"`（天城文）这些值：`float()` 真的能转成 5.0，两边却
#: 一个认一个不认 —— 桌宠按 5 秒跑、`GET /settings` 也回 5，而扩展按 30 秒跑。
#: 菜单写着 5 秒、实际 30 秒，正是 0.3.45 立这个正则要消灭的那种不一致。
_NUM_RE = re.compile(r'[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?')

#: 序号的形态：与扩展侧 `coerceCorpusSeq` 的 `/^[+-]?\d+$/` **逐字对应**
#: （ASCII 数字、可选正负号、整串匹配）。见 `_as_seq` 的注释。
_SEQ_RE = re.compile(r'[+-]?[0-9]+')


def _as_number(value):
    """把 JSON 值收敛成有限 float；不是"数字"就返回 None（0.3.45）。

    @returns float 或 None。**布尔一律算不可用**（见 _NUM_RE 的注释）。
    """
    if isinstance(value, bool):        # ⚠️ 必须在 int/float 之前判：bool 是 int 子类
        return None
    if isinstance(value, (int, float)):
        n = float(value)
    elif isinstance(value, str):
        # 只认整串都是数字形态的字符串：`'30px'` / `''` / `' '` / `'1_0'`
        # 一律不可用（`Number()` 与 `float()` 对它们的行为都不一致）。
        text = value.strip()
        if not _NUM_RE.fullmatch(text):
            return None
        try:
            n = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    if n != n or n in (float('inf'), float('-inf')):   # NaN / ±Inf
        return None
    return n


def clamp_detect_sec(value):
    """把任意输入收敛成 [1, 60] 整数秒；坏输入回落默认值。

    · 小数取整用**银行家舍入**（Python 的 round / 前端 0.3.45 起的
      roundHalfEven）—— 两边对同一个值给出不同结果，迟早变成
      "界面显示 3 秒、实际跑 2 秒"这种鬼问题（2.5 就是分界点：
      `Math.round(2.5)` 是 3，`round(2.5)` 是 2）。
    · ±Infinity / NaN / 布尔 / 字符串垃圾一律算"不可用" → 回落默认值。
      注意 Python 的 json **默认就接受**字面量 Infinity / NaN，而这些值真的
      能走到这里；`round(float('inf'))` 抛的是 OverflowError —— 只兜
      (TypeError, ValueError) 会让这个请求 500 断连。
    """
    n = _as_number(value)
    if n is None:
        return DETECT_DEFAULT_SEC
    try:
        sec = int(round(n))
    except (TypeError, ValueError, OverflowError):
        # 兜底：round 对有限 float 不会抛，但别让这里有第二个穿出点
        return DETECT_DEFAULT_SEC
    return max(DETECT_MIN_SEC, min(DETECT_MAX_SEC, sec))


def clamp_pet_size(value):
    """把桌宠大小收敛成 [PET_SIZE_MIN, PET_SIZE_MAX] 的整数百分比；坏输入回落 100。

    与 clamp_detect_sec 同一套口径（0.4.3）：
      · 复用 _as_number → 布尔 / NaN / ±Inf / 字符串垃圾 / 数组 / 对象一律算"不可用"
        → 回落默认 100（`"petSize": true` 不该把桌宠缩成 60% 或撑到最大）；
      · 小数四舍五入取整（与前端 clampPetSize 的 Math.round 对齐 —— 滑块 step=5，
        正常只会传整数，但手改文件 / 手搓 POST 什么都能进来）。
    """
    n = _as_number(value)
    if n is None:
        return PET_SIZE_DEFAULT
    try:
        pct = int(round(n))
    except (TypeError, ValueError, OverflowError):
        # 兜底：round 对有限 float 不会抛，别让这里成为第二个穿出点
        return PET_SIZE_DEFAULT
    return max(PET_SIZE_MIN, min(PET_SIZE_MAX, pct))


def _as_int(value, default=0):
    """把任意输入收敛成 int（0.3.44）。

    ⚠️ 必须连 OverflowError 一起兜：Python 的 json 默认接受字面量 `1e999` /
    `Infinity`，解析成 `float('inf')`，而 `int(inf)` 抛的是 **OverflowError** ——
    它不是 TypeError/ValueError 的子类。只写那两个的 except 会漏过去，一路
    穿到 `handle_error`（那里只吞连接类异常），客户端收到 **0 字节**、连接
    直接断，日志里一行都没有（扩展以 stdio:'ignore' 起进程）。

    这个坑本项目已经踩过三次（clamp_detect_sec、_as_seq、_corpus_open_ack），
    `/push` 的 error_count 两处是第四、第五处。收敛到一个入口，别再各写各的。

    ⚠️ 布尔也算"不是数量"（0.3.46）：`int(True)` 是 1，于是
    `{"count": true}` 会被念成"1 个错误"、`{"error_count": false}` 念成 0 个
    —— 而这条值通常来自手改坏的文件或第三方脚本，不是真的在数数。
    与 `_as_number` / `_as_seq` 同一个口径（见那里的注释）。
    """
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _nvl(value, fallback='?'):
    """把 JSON null / 空串换成占位符（0.3.44，与 response_generator._nvl 同义）。

    ⚠️ 不能写 `value or fallback`：行号**真可以是 0**（watcher 那条链路会发 0），
    `or` 会把合法值一起吃掉。而 `dict.get(k, default)` 只在**键不存在**时生效，
    键存在但值是 null 时照样返回 None → 气泡里念出"第 None 行"。
    """
    if value is None or value == '':
        return fallback
    return value


def _as_label(value, fallback='?', max_len=200):
    """把"要念给人听的标量"收敛成短字符串（0.3.52，与
    `response_generator._as_label` **逐条同口径**）。

    ⚠️ 为什么这里要再写一份：后端不可用（没装 openai）时走的就是
    `_builtin_reply`，那条路同样把 `file` / `line` / `message` 拼进气泡。
    `_nvl` 只认 None 和空串，**非标量原样放行** —— `file` 传数组时气泡念出
    "['a.py'] 里还躺着 3 个 bug"。两份实现必须给出同样的答案（test_pet_052
    的 B 段逐值对撞），否则同一个请求在"装了 openai"与"没装"的机器上
    气泡不一样 —— 本项目已经因为"两实现口径不一致"修过五次
    （`_as_number` / `Number()` 强转 / `round` 的银行家舍入 /
    `AIRI_STANDALONE_PORT` / `_NUM_RE`）。

    口径：布尔不算标签（`str(True)` 是 "True"）；整数值的 float 写成整数
    （JSON 的 3.0 念成"第3.0行"没道理）；NaN / ±Infinity 回落占位符；
    dict / list 一律回落，**绝不 str()**；按 max_len 截断。
    """
    if isinstance(value, str):
        text = value.strip()
        return text[:max_len] if text else fallback
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return str(value)[:max_len]
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return fallback
        if value.is_integer():
            return str(int(value))[:max_len]
        return ('%g' % value)[:max_len]
    return fallback


def _as_seq(value):
    """把任意输入收敛成非负整数序号（「编辑语料」请求的计次）。

    ⚠️ 必须连 OverflowError 一起兜住：Python 的 json 默认接受字面量 Infinity，
    `int(float('inf'))` 抛的就是它 —— 与 clamp_detect_sec 同源的老坑。

    ⚠️ 布尔值一律算 0（0.3.46）。`bool` 是 `int` 的子类，`int(True)` 就是 1，
    于是一份手改坏的设置文件（`"openCorpusSeq": true`）会被读成一个**合法
    序号 1**：扩展那边 `seq > 0` 成立 → 打开语料并回执，桌宠的首次点击反而
    撞上"已处理"再也不打开。0.3.45 给 `_as_number` 立的口径是"布尔不是数字"，
    这里是同一个判断的另两个入口（`_as_int` 同理），不能各写各的。

    ⚠️ 口径必须与扩展侧 `coerceCorpusSeq()` **逐条相同**（0.3.50）。
    这个函数原来只有"布尔 → 0"一条约束，剩下交给 `int()`，于是有三处与 JS
    对不上（实测见 test_pet_050 的 A 段，逐值对撞）：
      · `int("٥")` == 5（Unicode 数字），而 JS 正则的 digit 类只认 ASCII → 扩展
        那边判成"不是序号"，桌宠这边当成 5。两边对同一个文件给出不同答案。
      · `int("１２３")` == 123（全角），同上。
      · `int(2.9)` == 2 —— 扩展要求 `Number.isInteger`，小数一律不认。
    这三条今天都没有用户可见症状（序号只用来判"变没变"，差一个数下次请求
    照样能打开），但"同一个值两边算出不同序号"正是 0.3.49 那个多开窗口的
    形状；留着它们，下次谁把序号接进别的逻辑就会开花。这里一次收干净。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        # 与 Number.isInteger 对齐：2.9 / inf / nan 都不是"序号"
        if not value.is_integer():
            return 0
        n = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not _SEQ_RE.fullmatch(text):
            return 0
        try:
            n = int(text)
        except (TypeError, ValueError, OverflowError):
            return 0
    else:
        return 0
    return n if n > 0 else 0


def load_settings():
    """读设置文件；缺失/损坏/字段类型不对一律回落默认值 ——
    一个坏掉的设置文件不该有能力让桌宠起不来。

    ⚠️ 用 `utf-8-sig` 读（0.5.1）：README 教用户手改这个文件时给的命令是
    PowerShell 的 `Set-Content -Encoding utf8`，而 Windows PowerShell 5.1
    的 `utf8` 是**带 BOM** 的（实测 5.1.26100 写出的前三个字节是 EF BB BF）。
    以前这里用 `utf-8` 读，`json.load` 直接抛 "Unexpected UTF-8 BOM" →
    整份设置被静默当成默认值（用户写的 5 秒实际按 30 秒跑）；更糟的是
    `_raw_settings_from_disk` 也读不出来 → `_persist_locked` 认为"文件存在
    但不可读"而拒绝覆盖 → 右键菜单此后**任何一项都保存不了**（一直弹
    "没保存成功"）。`utf-8-sig` 对无 BOM 的文件与 `utf-8` 完全等价。
    """
    try:
        with open(SETTINGS_PATH, encoding='utf-8-sig') as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {'detectIntervalSec': clamp_detect_sec(data.get('detectIntervalSec')),
                    'openCorpusSeq': _as_seq(data.get('openCorpusSeq')),
                    'petSize': clamp_pet_size(data.get('petSize'))}
    except Exception:
        pass
    return {'detectIntervalSec': DETECT_DEFAULT_SEC, 'openCorpusSeq': 0,
            'petSize': PET_SIZE_DEFAULT}


def _raw_settings_from_disk():
    """严格读磁盘：返回**整份** dict（含用户自己加的键）；读不出来返回 None。

    ⚠️ 与 `_settings_from_disk()` 的区别（0.3.47）：那个返回的是"归一化后的
    两个已知键"，专门给"当前生效值"用；而**写盘**必须基于整份原文，否则
    用户自己往这个文件里加的键（注释、备忘、别的工具读的字段）会在下一次
    "顺手改个检测周期"时被整份抹掉 —— 和 0.3.46 修的"读坏了不许覆盖"是
    同一件事的另一半：那一条防的是"文件坏了别动"，这一条防的是"文件好的
    但内容不止两个键"。
    """
    try:
        # utf-8-sig：与 load_settings 同口径，容忍 PowerShell 写出的 UTF-8 BOM
        # （理由见 load_settings 的 docstring，0.5.1）
        with open(SETTINGS_PATH, encoding='utf-8-sig') as fh:
            data = json.load(fh)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _settings_from_disk():
    """严格读磁盘：读不到 / 不是对象 → None（0.3.45）。

    ⚠️ 与 load_settings() 的区别就在这里：load_settings 读失败时**回落默认值**，
    调用方分不清"文件里就是 30"和"文件坏了所以给你 30"。而 GET /settings
    要拿磁盘上的值去刷新内存，文件坏了的那一刻必须**什么都不做**（保持当前
    生效值），不能把内存里的 5 秒悄悄改成 30 秒。
    """
    data = _raw_settings_from_disk()
    if data is None:
        return None
    return {'detectIntervalSec': clamp_detect_sec(data.get('detectIntervalSec')),
            'openCorpusSeq': _as_seq(data.get('openCorpusSeq')),
            'petSize': clamp_pet_size(data.get('petSize'))}


def save_settings(new):
    """原子写：先写同目录临时文件再 os.replace。

    扩展在 watch 这个文件，直接覆写会留给它一个"读到半截 JSON"的窗口。
    @returns 是否落盘成功（失败不抛：设置只在内存里生效也比崩掉强）"""
    tmp = SETTINGS_PATH + '.tmp'
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(new, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_PATH)
        return True
    except (OSError, ValueError):
        # ⚠️ ValueError 一起兜（0.5.3）：未知键的值若含孤立代理（JSON 里
        # 写的 `"\ud800"` 转义——loads 合法、dumps 原样保留），utf-8 文件写
        # 出会抛 UnicodeEncodeError —— 它是 ValueError，不是 OSError。旧代码
        # 只兜 OSError 的后果：异常穿出 _persist_locked（内存里已写入新值的
        # settings[key] 不回滚 → 内存 12 / 磁盘 30）、tmp 文件留在原地、
        # /settings 处理器崩掉没有响应。按"落盘失败"正常返回 False，
        # 由调用方回滚内存并发一条"没保存成功"。
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


settings = load_settings()
settings_lock = threading.Lock()

#: 窗口高度同步的串行锁（0.4.7）。落盘在 settings_lock 内完成，但 pywebview
#: 的 resize 不能在持有设置锁时调用，只能放在锁外；服务端又是多线程的 ——
#: 两次并发 POST 可能线程 A 先落盘 130、线程 B 后落盘 150，但 B 先 resize 完
#: 150，A 慢一步才 resize 130，把窗口改成 130 而磁盘/内存/响应都是 150
#: （实测 monkeypatch 慢 apply 复现 final=130）。串行后仍按"锁内读到的当前
#: 持久化 petSize"来设窗口：无论谁后拿到锁，最终窗口都等于最后落盘的值。
_pet_resize_lock = threading.Lock()


def _persist_locked(key, value):
    """在**已持 settings_lock** 的前提下改一个键并落盘（0.3.43）。

    这里一次解决两个"内存 / 磁盘分叉"：

    ① **落盘失败要回滚内存**。这两个键都有两个消费者：桌宠自己读内存
       （GET /settings → settings_payload()），扩展读磁盘（readDetectIntervalMs
       / openCorpusSeq）。只改内存不回滚的话，目录只读 / OneDrive 占位 /
       被杀软拦下 os.replace 时，两边按不同值跑。
       openCorpusSeq 的后果尤其隐蔽：内存是 N+1、磁盘是 N，之后**任何一次
       成功的保存**（比如用户顺手改检测周期）都会把 N+1 一起写下去，扩展
       下一次 watch 到就判定"有新请求" —— 用户没点任何菜单，VS Code 却自己
       打开了语料文件。0.3.42 只给 detectIntervalSec 补了回滚，这个键漏了。

    ② **写盘前先读磁盘合并**。`settings` 是启动时 load 的一份快照，用户手改
       设置文件（扩展侧注释明确支持这种用法）之后，下一次保存会把整份快照
       写回去，静默覆盖掉他改的值 —— 用户看到的就是"我改的文件它不认，
       还给我改回去了"。

    ③ **文件存在但读不出来时，一个字节都不写**（0.3.46）。②用的是
       `load_settings()`，而它在读失败时**回落默认值** —— 调用方分不清
       "文件里就是 30"和"文件坏了所以给你 30"。于是：用户在编辑器里改这个
       文件、中途存了一个少个逗号的版本（或者网盘占位/杀掉软锁住），此时
       点一次「检测周期 → 10 秒」，`disk` 变成 `{'detectIntervalSec': 30,
       'openCorpusSeq': 0}` 再被写回磁盘 —— **用户手上那份正在编辑的内容
       被整份换成了两个键**，openCorpusSeq 也从真实值被打回 0。
       `_settings_from_disk()` 存在的全部意义就是区分这两种情况（见它的
       docstring），这里却没用它，属于"意图与实现不匹配"。
       现在的口径：文件不存在 → 用内存快照 + 新值创建（正常首次落盘）；
       文件存在但解析不了 → 返回 False（内存回滚），由前端冒一句"没保存
       成功"，用户回去就能看见自己把文件写坏了。

    ③-b **只归一化认识的键，未知键原样带回去**（0.3.47）。`_settings_from_disk`
       返回的永远只有两个键，直接把它写回去等于：用户在文件里自己加的键
       （备忘、给别的脚本读的字段）在他"顺手改个检测周期"时被静默删除。
       这与上面 ③ 是同一件事的另一半 —— ③ 防"文件坏了别动"，③-b 防
       "文件是好的，但内容不止两个键"。所以写盘用 `_raw_settings_from_disk()`
       的整份原文打底，已知键用归一化值覆盖（坏值自愈），未知键一个字节
       都不动。

    @returns 是否落盘成功
    """
    prev = settings.get(key)
    raw = _raw_settings_from_disk()     # 整份原文（写盘要用它）
    disk = _settings_from_disk()        # 严格读：读不出来返回 None，不猜
    if disk is None:
        if os.path.exists(SETTINGS_PATH):
            # ⚠️ 存在却读不出来：绝不覆盖，理由见上面 ③
            log('[airi-settings] settings file exists but is unreadable, '
                'refusing to overwrite it (fix it or delete it): %s'
                % SETTINGS_PATH)
            return False
        disk = dict(settings)       # 文件还不存在：用内存快照创建
    else:
        # ③-b（0.3.47）：把用户自己加进这个文件的键原样带回去。
        # 只写"归一化后的两个键"等于悄悄删掉他的内容 —— 而他可能只是
        # 顺手改了检测周期。已知键仍然以归一化值为准（坏值要自愈），
        # 未知键一个字节都不动。
        #
        # ⚠️ raw 可能是 None 而 disk 不是 None（0.5.3）：两次读盘之间文件刚
        # 被写回来（编辑器"截断→写回"式的保存、占位文件解锁、杀软放行），
        # 第一次读回来是半截/空文件 → raw=None，第二次已经能正常解析 →
        # disk=dict。旧代码直接 `raw.items()` → AttributeError 穿出
        # `_persist_locked`，/settings 处理器当场崩掉（客户端拿不到响应，
        # 这次保存也丢了）。重读一次原文；再取不到就按"没有额外键"写，
        # 至少让这次保存正常完成、内存/磁盘都不至于分叉。
        if not isinstance(raw, dict):
            raw = _raw_settings_from_disk()
        if not isinstance(raw, dict):
            raw = {}
        extra = {k: v for k, v in raw.items() if k not in _SETTINGS_KEYS}
        if extra:
            disk.update(extra)
    disk[key] = value
    settings[key] = value
    if save_settings(disk):
        # 内存与磁盘对齐（其它键也以磁盘为准）。
        # ⚠️ 逐键赋值，**不要** clear() + update()：settings_payload() 在
        #    锁外读（多线程服务器里 GET /settings 随时可能来），clear 与
        #    update 之间有一个空字典窗口，那一瞬间会 KeyError。
        for k, v in disk.items():
            settings[k] = v
        return True
    if prev is None:
        settings.pop(key, None)
    else:
        settings[key] = prev
    return False


def settings_payload():
    """给前端和扩展的统一视图：当前值 + 合法范围。

    范围随 payload 一起发，前端就不用自己写死 1 和 60（写死了早晚和这里不一致）。

    ⚠️ 必须**先从磁盘刷新内存**（0.3.45）。`settings` 只是启动时 load 的一份
    快照，而这个文件明确支持用户手改（README 教的改周期写法就是整份覆盖）。
    手改之后、下一次 POST 之前，GET 一直返回旧值 —— 而前端打开右键菜单时
    会把它当**权威**：菜单显示旧的周期，用户再点「+」，前端从旧值推新值发
    POST，`_persist_locked` 把磁盘上的新值覆盖掉。用户看到的就是
    "我改的文件它不认，还给我改回去了"（0.3.43 已经给 openCorpusSeq 的
    "内存 vs 磁盘"修过一次，这里是同一个坑的另一半：读的人也没刷新）。

    ⚠️ 读盘 + 合并内存必须在**同一把 settings_lock 里**整段原子完成（0.4.8）。
    旧写法在锁外读盘、再进锁里覆盖 settings，多线程服务器下会出现这样的交错
    （实测复现，见 test_pet_062）：
      ① GET 线程读到旧盘快照（petSize=100）
      ② POST 线程落盘新值 130（内存也是 130）并释放 settings_lock
      ③ GET 线程这时才进锁，把旧快照 100 盖回内存
    结果内存 100 / 磁盘 130；紧接着 POST 分支在 _pet_resize_lock 里重读
    `settings['petSize']` 当 resize 目标时就会把窗口改成旧尺寸，而磁盘与本次
    响应都是 130（与 0.4.7 的 resize 乱序同一症状，成因不同：那边是 resize
    顺序，这边是"读的人把新值盖回旧值"）。锁内多占的只是一次文件读（~0.1ms）。
    """
    with settings_lock:
        disk = _settings_from_disk()
        if disk is not None:
            for k, v in disk.items():
                settings[k] = v
        return {'detectIntervalSec': settings['detectIntervalSec'],
                'min': DETECT_MIN_SEC,
                'max': DETECT_MAX_SEC,
                'openCorpusSeq': settings.get('openCorpusSeq', 0),
                'petSize': settings.get('petSize', PET_SIZE_DEFAULT),
                'sizeMin': PET_SIZE_MIN,
                'sizeMax': PET_SIZE_MAX,
                'sizeStep': PET_SIZE_STEP}


def apply_pet_window_size(pet_size, keep_corner=True):
    """按桌宠大小把窗口高度对齐（默认保持右下角锚定不动）。

    为什么在 Python 侧做（0.4.3）：设置文件的权威方是这里；POST /settings 保存
    成功后由这里调 pywebview resize（内部 SetWindowPos，按逻辑像素换算 DPI，
    EAST|SOUTH 锚定右下角 —— 角色脚底和窗口底边在屏幕上原地不动）。
    前端只负责把角色缩放到新大小。

    0.4.4：`keep_corner=False` 走锚左上角的同一套（启动归一化用 —— pywebview
    frameless 后真实窗口是 284×441 而不是 300×480，见
    common.resize_window_to_pet_size 的注释）。

    返回 (ok, detail) 仅用于日志：窗口还没建好（测试）/ 调用失败都绝不抛，
    更不能让「保存设置」因为这个失败而返回 500。
    """
    win = getattr(_api_ref, '_window', None) if _api_ref is not None else None
    if win is None:
        return False, 'no window'
    return resize_window_to_pet_size(win, pet_size, keep_corner=keep_corner)


# ---------------------------------------------------------------------------
# 「编辑语料」的打开流程（v0.3.29）
# ---------------------------------------------------------------------------
# 三级回落，优先级从高到低：
#   1. **扩展用 VS Code 打开** —— 复用 0.3.28 建好的那条通道：这里把
#      openCorpusSeq 加一写进设置文件，扩展 fs.watchFile 看到序号变了就
#      openTextDocument 打开 .jsonc（VS Code 原生按"带注释的 JSON"处理），
#      然后 POST /event {type:'corpusOpened'} 回执。
#   2. **code 命令** —— 扩展没在跑（用户直接 start.bat 起的桌宠）时兜底。
#   3. **系统默认程序** —— 前两条都不通时 os.startfile。`.jsonc` 没关联的话
#      Windows 会弹一次"选择打开方式"，这是可接受的降级。
#
# 为什么要在第 1 步"等回执"而不是直接顺序执行：扩展在跑的时候不该再去拉起
# 一个 VS Code（code 命令会新开窗口/抢焦点）。回执就是"有人接单了"的信号；
# 超时没等到才往下走。回执**不是** HTTP 轮询 —— 就是本文件里一个 Event。
CORPUS_OPEN_ACK_TIMEOUT = 2.5   # 秒。扩展轮询设置文件 500ms 一拍，够宽裕了

_corpus_open_lock = threading.Lock()
#: seq -> {'event': Event, 'ok': bool, 'method': str|None}
_corpus_open_wait = {}

#: 本进程发出去过的最大序号（0.3.45）。见 do_POST 的「编辑语料」分支：
#: 落盘失败会把内存回滚成磁盘值，只看"内存与磁盘的较大值"就会**重发同一个
#: 序号**，从而顶掉上一个还在等回执的槽。序号只需单调，不需要等于磁盘值。
_corpus_seq_floor = 0


def _as_dict(value):
    """把外部 JSON 里的 payload 收敛成 dict。

    /event 的各个分支只按 dict 消费（`.get`），而 payload 是**外部写的**：
    null / 数字 / 字符串 / 数组都能通过 json.loads。以前写的是
    `msg.get('payload') or {}` —— 那只兜得住 falsy 值，`payload=5` 这种
    真值非 dict 会在 `.get` 上抛 AttributeError，再被外层 except 记成
    "/event parse failed"，把一条良性的畸形输入伪装成解析错误
    （v0.3.31；/push 侧早就有 `isinstance(p, dict)` 守卫，见那里的注释——
    这是同一个坑的第二个入口）。
    """
    return value if isinstance(value, dict) else {}


def _corpus_open_ack(seq, ok, method):
    """扩展回执入口（/event 的 corpusOpened 分支调）。@returns 是否有人等着它

    ⚠️ 序号统一走 `_as_seq`（0.3.47）。以前这里是裸 `int(seq)`，于是
    `{"seq": true}` 被读成 **1** —— 而 1 恰恰是全新安装后第一次点「编辑语料」
    的序号。一个畸形回执会把**别人**的等待槽唤醒成 ok=True，worker 于是
    报告"已在 VS Code 里打开"、不再走回落，而实际上没有人打开过任何文件
    （用户点了菜单，什么也没发生，日志里却写着成功）。
    `_as_seq` 的口径是"布尔不是序号 / 负数与畸形一律 0"，与 _as_int、
    _as_number、response_generator 的 error_count 完全一致 —— 这条链路上
    已经有四处各自写过判据，别再各写各的。
    """
    seq = _as_seq(seq)
    if not seq:
        return False
    with _corpus_open_lock:
        slot = _corpus_open_wait.get(seq)
        if slot is None:
            return False
        slot['ok'] = bool(ok)
        slot['method'] = str(method or '')
        slot['event'].set()
        return True


def _launch_code_cli(path):
    """用 `code` 命令行打开（2 级回落）。@returns 方法名或 None"""
    exe = (shutil.which('code') or shutil.which('code.cmd')
           or shutil.which('code-insiders') or shutil.which('code-insiders.cmd'))
    if not exe:
        return None
    # ⚠️ `code` 在 Windows 上是 .cmd 批处理，CreateProcess 不能直接执行它，
    #    必须经 cmd.exe —— 所以这里只能 shell=True。
    #
    # ⚠️⚠️ exe 的路径**必须带引号**（v0.3.30 修）：本机
    #    shutil.which('code') 返回的是 `S:\Microsoft VS Code\bin\code.CMD`
    #    —— **含空格**。旧写法只给参数加引号、exe 裸拼，交给 cmd.exe 后它
    #    拿 `S:\Microsoft` 当命令名 → 命令找不到；而 Popen 本身不抛错
    #    （stderr 早已丢进 DEVNULL），于是这里**谎报成功**：日志写
    #    "opened via code CLI"、气泡说"台词库打开了"，实际什么都没打开；
    #    并且因为返回了非 None，第三级 os.startfile 永远轮不到 ——
    #    三级回落静默退化成两级。
    #    用 list2cmdline 而不是手写 '"%s" "%s"'：它会连参数内部的引号一起处理。
    cmd = subprocess.list2cmdline([exe, path])
    try:
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = 0x00000008 | 0x08000000  # DETACHED|NO_WINDOW
        subprocess.Popen(cmd, shell=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, **kwargs)
        return 'code-cli'
    except OSError:
        return None


def _open_corpus_fallback(path):
    """2 级 / 3 级回落。@returns 方法名或 None（全挂）"""
    method = _launch_code_cli(path)
    if method:
        return method
    if os.name == 'nt' and hasattr(os, 'startfile'):
        try:
            os.startfile(path)          # noqa: S606 - 打开用户自己的语料文件
            return 'system-default'
        except OSError:
            return None
    return None


def _corpus_release(seq, slot):
    """摘掉自己的等待槽。

    只摘"还是我这一个"的时候：并发/迟到回执的情况下别误摘别人的槽
    （序号在一个进程内单调递增，正常不会撞，但显式判一下更安全）。"""
    with _corpus_open_lock:
        if _corpus_open_wait.get(seq) is slot:
            _corpus_open_wait.pop(seq, None)


def _open_corpus_worker(seq, slot=None, published=True):
    """后台线程：确保文件存在 → 等扩展回执 → 没等到就逐级回落 → 说一句结果。

    slot 允许由 /settings 处理器**预先登记好**再传进来（顺序理由见那里：
    登记必须早于"落盘发布"）。传 None 时本函数自己登记 —— 直接调用它的
    测试/脚本走这条路。

    published=False 表示"序号没能落盘，请求根本没有发布给扩展"（0.3.48）：
    设置文件存在但读不出来时 `_persist_locked` 会拒绝覆盖并返回 False，
    扩展永远看不到新序号、也就不可能回执。这种情况下**不能再等**
    CORPUS_OPEN_ACK_TIMEOUT —— 白等 2.5 秒之后照样走 `code` 回落，而
    `code` 在 VS Code 已经开着时会再拉一个窗口（正是三级回落要避免的观感），
    用户这边则是"点了、卡两三秒、然后莫名其妙多一个窗口"，一句解释都没有。
    所以直接摘槽 + 立刻回落，并在气泡里说明原因。
    """
    path = None
    try:
        if corpus is None:
            raise RuntimeError('corpus module not available')
        path = corpus.ensure_corpus_file()
    except Exception as exc:
        log('[airi-corpus] ensure failed: %r' % (exc,))
        # ⚠️ 槽可能是调用方预先登记好的 —— 这条路径提前返回，必须自己摘干净，
        #    否则它会一直挂在 _corpus_open_wait 里（测试的 drain() 也会一直等）
        if slot is not None:
            _corpus_release(seq, slot)
        push_message('errorAlert', '唔…台词库文件没生成出来，我看下日志再说。', 'angry')
        return

    if slot is None:
        slot = {'event': threading.Event(), 'ok': False, 'method': None}
        with _corpus_open_lock:
            _corpus_open_wait[seq] = slot

    if not published:
        # 没人会来唤醒这个槽：先摘掉，再立刻走回落。
        _corpus_release(seq, slot)
        log('[airi-corpus] not published (settings file unwritable) '
            '-> fallback directly (seq=%d)' % seq)
        got = False
    else:
        try:
            got = slot['event'].wait(CORPUS_OPEN_ACK_TIMEOUT)
        finally:
            _corpus_release(seq, slot)

    if got and slot['ok']:
        log('[airi-corpus] opened in VS Code (seq=%d, by=%s)'
            % (seq, slot['method'] or 'extension'))
        push_message('chatMessage',
                     '台词库给你在 VS Code 里打开了，改完保存就生效，不用重启我。',
                     'greeting')
        return
    if got:
        # 扩展接了单但打开失败（文件被占/权限…）—— 继续走回落，并留痕
        log('[airi-corpus] extension could not open it (seq=%d) -> fallback' % seq)

    # 没能"在 VS Code 里打开"时，气泡里要交代原因：设置文件坏了这条路径
    # 用户完全无从自己发现（日志在 ~/.dsh/pets/.airi-pet.log，没人会去看）。
    prefix = ''
    if not published:
        prefix = '设置文件坏了，VS Code 那条路接不了单；'

    method = _open_corpus_fallback(path)
    if method == 'code-cli':
        log('[airi-corpus] opened via code CLI (seq=%d)' % seq)
        push_message('chatMessage',
                     prefix + '台词库打开了（用 code 命令）。改完保存就生效。',
                     'angry' if prefix else 'greeting')
    elif method == 'system-default':
        log('[airi-corpus] opened via system default app (seq=%d)' % seq)
        push_message('chatMessage',
                     prefix + '台词库放到你默认的编辑器里了。改完保存就生效。',
                     'angry' if prefix else 'greeting')
    else:
        log('[airi-corpus] could not open corpus file (seq=%d, path=%s)' % (seq, path))
        push_message('errorAlert',
                     prefix + '唔，我打不开这个文件，你手动去这儿找它：%s' % path,
                     'angry')



def log(msg=''):
    line = f'[{time.strftime("%H:%M:%S")}] {msg}'
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode('ascii', 'replace').decode('ascii'), flush=True)
    try:
        with open(LOG_PATH, 'a', encoding='utf-8') as fh:
            fh.write(line + '\n')
    except (OSError, ValueError):
        # ⚠️ 必须同时兜 UnicodeError（0.3.43）：它是 ValueError 的子类，
        # **不是** OSError。msg 里只要混进一个孤立代理字符
        # （`/event` 的 method 字段来自外部；`json.dumps(..., ensure_ascii=False)`
        # 原样保留），open(...).write() 就会抛 UnicodeEncodeError，而这个
        # 调用点不在任何 try 里 —— 写日志本身把 worker 线程打死：
        # "台词库给你在 VS Code 里打开了…" 那句气泡永远发不出去，文件却
        # 真的打开了。上面 print 那一半早就兜了 UnicodeEncodeError，两半
        # 不对称本身就是线索。
        # ⚠️ 但也**不能只 pass**：日志是唯一通道（扩展以 stdio:'ignore' 起
        # 进程），丢掉整行等于什么都没记。退化成 replace 后的形式再写一次。
        try:
            with open(LOG_PATH, 'a', encoding='utf-8') as fh:
                fh.write(line.encode('utf-8', 'replace').decode('utf-8') + '\n')
        except OSError:
            pass


def _init_log():
    try:
        with open(LOG_PATH, 'w', encoding='utf-8') as fh:
            fh.write('deepseek 桌宠启动日志 —— 每次启动重写\n')
            fh.write(f'python  : {sys.executable}\n')
            fh.write(f'cwd     : {os.getcwd()}\n')
            fh.write(f'script  : {os.path.abspath(__file__)}\n')
            fh.write('-' * 60 + '\n')
    except OSError:
        pass


# 多线程 HTTP 服务器
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """吞掉「客户端提前断开」的噪声。

        桌宠关窗时 SSE 长连接会被 reset，socketserver 默认会把
        ConnectionResetError/BrokenPipeError 打成整段 traceback，看起来像崩溃。
        真正意外的错误照旧抛出去。

        ⚠️ 这个方法**必须挂在服务器类上**：socketserver 的 handle_error 是
        BaseServer 的方法，请求处理器（BaseRequestHandler）上根本没有它。
        0.3.35 之前它被写在了 AiriHandler 里 —— 实测连开三次 SSE 再断开，
        计数器一次都没被拨动（死代码），traceback 一行没少（详见
        test_server_noise.py）。
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)

# ---------------------------------------------------------------------------
# 跨源护栏（0.3.35）
#
# 桌宠的 HTTP 服务需要 CORS 才能工作：ui.html 是从**资产服务器**
# （127.0.0.1:<动态端口>）加载的，而它要请求的是**主服务**
# （127.0.0.1:<PORT>）—— 端口不同就是跨源，不带 CORS 头前端一个请求都发不出去
# （0.3.25 踩过：相对 URL 打到资产服务器 404）。
#
# 但 CORS 头写成 '*' 等于**把桌宠开放给整个互联网**：实测（0.3.35）
#   POST /push   Origin: https://evil.example.com -> 200，桌宠照着念任意文案
#   GET  /settings                                -> 200，设置被读走
#   OPTIONS 预检                                   -> 204 一路放行
# 也就是说用户随手打开的一个网页就能：① 冒充桌宠说话（"你的构建失败了，
# 点这里修复"这类钓鱼文案）② 开 /events 偷听 —— SSE 流里有 file_scan 的
# 文件名、代码行和诊断内容。
#
# 修法：只在 Origin 是**回环地址**时放行。非浏览器客户端（VS Code 扩展 /
# curl / python）根本不发 Origin，照旧放行 —— 本机进程本来就在信任边界内，
# 护栏针对的是"网页"。
# ---------------------------------------------------------------------------

# 回环地址的几种写法；IPv6 的 hostname 解析后不带方括号，两种都收
_LOOPBACK_HOSTS = frozenset(('127.0.0.1', 'localhost', '::1'))


def _origin_allowed(origin):
    """这个 Origin 是不是来自本机的页面？

    返回 True 的三种情况：
      - 没有 Origin 头（非浏览器客户端：扩展 / curl / python 脚本）
      - Origin 是回环地址（桌宠自己的页面：资产服务器动态端口）
      - 以上都不是 → False
    """
    if not origin:
        return True
    if origin == 'null':
        # file:// 页面和 sandbox iframe 都会发 'null'。桌宠页面是
        # http://127.0.0.1:<port>，用不到它；而沙箱 iframe 是攻击者
        # 随手就能造出来的（<iframe sandbox>），放行等于把护栏拆了。
        return False
    try:
        host = (urlsplit(origin).hostname or '').lower()
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS

# ---------------------------------------------------------------------------
# SSE 消息队列（线程安全，有上限防内存泄漏）
# 每条消息带递增序号：队列裁剪后客户端仍按序号取新消息，不会错位
# ---------------------------------------------------------------------------
MAX_QUEUE_SIZE = 200
SSE_REPLAY_COUNT = 20   # 新连接重播最近的消息数（含启动问候）
# SSE 空闲心跳间隔：轮询是 0.3s 一拍，50 拍 = 15 秒。它是断连探测（见
# do_GET 的 /sse 分支），太密是白耗、太疏则断连线程滞留得久。
SSE_HEARTBEAT_TICKS = 50

# 请求体上限与读超时：挡住"畸形 Content-Length 把 handler 线程永久挂死"
# （详见 AiriHandler._read_body 的注释）。桌宠的消息最大也就几 KB，1 MB 是
# 留了几个数量级的余量；5 秒足够本机任何正常请求把 body 发完。
MAX_BODY_BYTES = 1 << 20
BODY_READ_TIMEOUT_SEC = 5.0

sse_queue = []          # [(seq, json_str)]
_seq = 0
queue_lock = threading.Lock()

def _as_text(value) -> str:
    """把外部 POST 来的"文本"归一化成真的 str（0.3.42）。

    外部 POST 的内容不可信：传数字/对象时前端 typeText 的 charAt 会直接抛
    TypeError（气泡空白 + jsError 黑匣子报警），所以非字符串一律序列化成
    可读文本。以前这段只写在 /push 的 payload 分支里，而同一段注释承诺的
    "绝不让畸形 payload 炸穿链路"在 chatMessage 那条分支上没兑现 ——
    `{"message": {"a": 1}}` 会原样进 SSE，前端 showBubble 判定对象为真值，
    气泡里念出 `[object Object]`。抽出来两个分支共用。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return ''
    return str(value)


def _sse_safe(frame: str) -> str:
    """把一帧 JSON 变成"一定能用 utf-8 编码出去"的字符串（0.3.43）。

    ⚠️ 这是一个**单点故障能让桌宠永久失声**的地方，触发还不需要攻击者：
    · Python 的 str 可以合法地含**孤立代理字符**（`'\\ud83d'`）—— 它不是
      非法状态，只是不能编码成 utf-8；
    · 来源之一是本扩展自己：`clipMessage()` 用 `slice(0, maxLen-1)` 按
      **UTF-16 码元**截断（extension.ts），第 59 个码元正好是某个 emoji 的
      前半时，切出来就是孤立代理，JSON 序列化后经 /push 到这边；
    · 来源之二是任何本机客户端：`POST /push {"payload":{"text":"\\ud800"}}`；
    · `json.dumps(..., ensure_ascii=False)` 会把它原样留在串里，随后
      `f'...'.encode('utf-8')` 抛 UnicodeEncodeError —— 写帧在 try 里，
      异常被 `except Exception: pass` 吞掉、连接关闭、日志零行；
    · 更糟的是坏消息**留在 sse_queue 里**且排在所有后续消息前面：前端
      EventSource 自动重连→带 Last-Event-ID→从这条开始重播→再炸，
      3 秒一轮无限循环；新开页面也会撞上最近 20 条重播窗口。
      结果：桌宠再也不出任何气泡，只有重启进程（或再灌 200 条把它挤出去）
      才能恢复。

    修法：入队前做一次"可编码化"。replace 只会把孤立代理变成 '?'，
    正常文本一个字节都不动。
    """
    try:
        frame.encode('utf-8')
        return frame
    except UnicodeEncodeError:
        return frame.encode('utf-8', 'replace').decode('utf-8')


def _sse_write_failed(exc, where):
    """SSE 写失败：客户端断连是常态（不吵），其它一律留痕（0.3.43）。

    以前这里只有 `except Exception: pass/return`，连编码错误都不留一行 ——
    上面 _sse_safe 的注释描述的正是"无声失声"。
    """
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return
    log(f'[airi-sse] {where} failed: {exc!r}')


#: 单条气泡文本的上限（0.3.44）。只防"一条消息撑爆一帧"，不负责观感 ——
#: 气泡显示多少由前端 clipBubbleText 决定（200 字）。这里给 4000，是因为
#: LLM 偶尔返回长段解释，前端会自己裁；真正要挡住的是 1MB 级的原始 body。
MAX_PUSH_CHARS = 4000

#: 前端 `switch (msg.type)` 真正认得的类型（0.3.45）。见 _as_msg_type。
_PUSH_TYPES = frozenset({'chatMessage', 'errorAlert', 'backendExit', 'pythonMessage'})


def _as_msg_type(value):
    """把外部 POST 来的 type 收敛成前端认得的类型（0.3.45）。

    ⚠️ 以前 `t = msg.get('type', 'chatMessage')` 只在**键缺失**时回落：
    `{"type": null}` / `{"type": 123}` 原样进 SSE，前端第一行
    `if (!msg || !msg.type) return;` 就把 null 丢掉、不认识的名字则在
    switch 里落空 —— 而 HTTP 已经回了 200 `{"status":"pushed"}`。
    从发送方看"送出去了"，从用户看"没有任何反应"，日志里两行都没有。
    这与「收了就一定说得出话」是同一条契约（line: null 那个坑的兄弟）。
    """
    if isinstance(value, str) and value in _PUSH_TYPES:
        return value
    return 'chatMessage'


#: 前端 `EMOTION_EXPRESSION`（Live2D 表情）与 CSS `[data-emotion="..."]`
#: 真正认得的五个（0.4.0）。见 _as_emotion。
_EMOTIONS = frozenset({'idle', 'greeting', 'angry', 'happy', 'surprised'})


def _as_emotion(value):
    """情绪名归一化（0.3.45 收类型，0.4.0 收白名单）：只认五个，其余 idle。

    ⚠️ 除了"前端 setEmotion 收到数字会当类名拼"这种小问题，主要原因是
    **帧的合法性**：`{"emotion": 1e999}` 解析成 float('inf')，而
    `json.dumps` 默认 allow_nan=True 会写出字面量 `Infinity` —— 那不是合法
    JSON，前端 `JSON.parse` 直接抛错（被 catch 成一条 reportJS），**整条气泡
    消失**；坏帧还留在队列里，之后每次重连按 SSE_REPLAY_COUNT 重播都再炸
    一次。_sse_safe 只保证"能 utf-8 编码"，管不了 JSON 合法性。

    ⚠️ 0.4.0：原来的口径是"是字符串、非空就放行"（截到 32 字符），
    于是 `{"emotion": "nope"}` 会原样进 SSE。而 `ui.html` 的 `setEmotion`
    拿它做两件事，**两件都出事**：

      · `charBox.setAttribute('data-emotion', 'nope')` —— CSS 只有
        `[data-emotion="angry"|"greeting"|"happy"|"surprised"]` 四条规则，
        陌生值让它们**全部失配**，角色卡的表情动作直接停住（8 秒后由
        定时器刷回 idle 才恢复）；
      · `CHAR_IMG.replace(/(\\.\\w+)$/, '_' + emotion + '$1')` —— 拼出一个
        必然 404 的图片地址（`character_nope.png`），`onerror` 再闪回默认图。

        实测 `_as_emotion('../evil')` 返回 `'../evil'`（旧码），拼出来是
        `character_../evil.png`。

    这与 `_as_msg_type` 是同一个判断的两半：那个早就用 `_PUSH_TYPES`
    白名单了（注释里写着"不认识的名字则在 switch 里落空"，正是这里的情形），
    这个一直没跟上。前端的 `EMOTION_EXPRESSION` 与 CSS 都只有这五个键，
    后端放行陌生值等于把一个**前端已经判定为无效**的名字发过去。
    """
    if isinstance(value, str):
        text = value.strip()
        if text in _EMOTIONS:
            return text
    return 'idle'


def push_message(msg_type: str, text: str, emotion: str = "idle"):
    """向 SSE 客户端推送消息。超过上限时丢弃最旧的消息。

    ⚠️ 文本在这里**统一**截断（0.3.44）。以前是"哪个分支想起来了就在哪儿截"：
    `/push` 的解析失败分支和非对象分支截到 500，而 `payload.text` 分支、
    `message` 默认值分支、以及 LLM 生成的结果**都没截**。body 的上限是
    MAX_BODY_BYTES=1MB，队列上限 MAX_QUEUE_SIZE=200 —— 最坏 ~200MB 常驻，
    而且每个 SSE 连接每次都要写 1MB（慢客户端上 wfile.write 会阻塞）。
    放在这个唯一出口上，之后新增调用方不用再记得这件事。

    ⚠️ 三个字段在这里**全部归一化**（0.3.45）：type 走白名单、emotion 转
    字符串、text 走 _as_text，并且用 `allow_nan=False` 把"帧必须能被
    JSON.parse"变成一条硬约束 —— 出口只有一个，就在这里保证。
    """
    global _seq
    msg_type = _as_msg_type(msg_type)
    emotion = _as_emotion(emotion)
    try:
        text = _as_text(text)
    except Exception:
        text = ''
    # ⚠️ 没有可见文字就**不发帧**（0.4.2）。以前 `text=''` 会照常入队，
    # 前端 `showBubble` 遇到空串直接 return（连气泡都不建），但紧跟着那句
    # `setEmotion(emotion || 'idle')` 照样执行 —— 于是一条"没有话"的推送
    # 会把角色表情打回 idle，屏幕上毫无动静，日志里也看不出发生过什么。
    # 全空白（三个空格 / 两个换行）更糟：`'   '` 在 JS 里是真值，会建出一个
    # **看不见却占着 region** 的空气泡，挂满 8 秒（还会把已有气泡顶上去）。
    # 实测：`POST /push`，payload 里的 text 传三个空格 → 出一条 text
    # 全是空格的帧。这里**不要**在注释里写左花括号：test_pet_044/045 用
    # "找到第一个左花括号再配对"的方式抠本函数体，注释里的它会把切片截断，
    # 于是 MAX_PUSH_CHARS / allow_nan=False 的静态判据全部误红（0.4.2 踩过）。
    # 这与 0.4.1 定的口径一致：调用方没表达"要说什么"就不发帧（那边挡的是
    # "没有 message/text 键"，这边挡的是"有键但没内容"）。
    if not text.strip():
        return
    if len(text) > MAX_PUSH_CHARS:
        text = text[:MAX_PUSH_CHARS] + '…（已截断）'
    payload = {"type": msg_type,
               "payload": {"text": text, "emotion": emotion}}
    try:
        # allow_nan=False：宁可这里抛（下面有兜底），也不要写出 Infinity ——
        # 那是"前端整条气泡消失 + 重连无限重播"的源头。
        frame = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        frame = json.dumps({"type": 'chatMessage',
                            "payload": {"text": '（内容无法序列化）',
                                        "emotion": 'idle'}},
                           ensure_ascii=False)
    with queue_lock:
        _seq += 1
        sse_queue.append((_seq, _sse_safe(frame)))
        if len(sse_queue) > MAX_QUEUE_SIZE:
            del sse_queue[:len(sse_queue) - MAX_QUEUE_SIZE]
    _warn_if_js_stalled()


_hb_warn_state = {'at': 0.0}

def _warn_if_js_stalled():
    """推送用户可见消息时顺带检查 JS 心跳（第十轮诊断）。

    SSE 事件是网络驱动，不受页面定时器节流影响 —— 消息一定送达；但页面若
    定时器停摆（节流/冻结），气泡虽然会显示，region 更新和 8s 自动消失
    全都不会执行。在日志里留下这个状态，用户报"气泡被切/不消失"时一眼定位。
    """
    api = _api_ref
    if api is None:
        return
    try:
        lag = api.js_heartbeat_lag()
    except Exception:
        return
    if lag is not None and lag > 3.0 and time.monotonic() - _hb_warn_state['at'] > 30:
        _hb_warn_state['at'] = time.monotonic()
        log(f'[airi-js] WARNING: 推送消息时 JS 心跳滞后 {lag:.1f}s '
            '—— 页面定时器可能被节流/冻结（region 与气泡自动消失将停摆）')


_api_ref = None   # main() 里创建 WindowAPI 后回填，供 push_message 检查心跳


# ---------------------------------------------------------------------------
# 点击互动 —— 点角色身上不同位置，说不同的话
# ---------------------------------------------------------------------------
# 分区由 ui.html 的 zoneAt() 给出：canvas 上半是 head、中段是 body、底部是 desk。
# 每池多放几条，点着才不像复读机。
# 情绪词必须和 ui.html 的 EMOTION_EXPRESSION 对得上
# （idle / greeting / angry / happy / surprised），否则表情切不过去。
#
# ⚠️ v0.3.29 起台词**不再写在这里**：点击台词和诊断台词一起归 corpus.py 管
#    （右键菜单「编辑语料」能改的就是它）。这里保留一个只读别名，纯粹是为了
#    让探针（live2d_probe/verify_click_region.py）还能 `standalone.CLICK_LINES`
#    地做结构/情绪检查 —— 真值只有一份，就在 corpus.py。
CLICK_LINES = corpus.CLICK_LINES if corpus is not None else {}

#: 兜底台词：corpus 模块不可用（安装残缺）时至少还"点得动"，不至于点了没反应
_CLICK_FALLBACK = (('唔……', 'idle'),)

_last_pick = {}   # zone -> 上次选中的下标（避免连点两句一样，2026-09-23 日志实锤 #9/#10 复读）

def _pick_click_line(zone):
    """WindowAPI 的取词回调：返回 (台词, 情绪)。

    用量小而固定的本地语料，不走 response_generator —— 那个是给"诊断事件"
    生成回复的，点一下角色要的是**立刻**有反应，不该去碰网络/DEEPSEEK 那条路。
    取词走 corpus.get_click_lines()：**用户语料优先、缺失/写坏回落内置**。
    """
    pool = corpus.get_click_lines(zone) if corpus is not None else None
    if not pool:
        pool = _CLICK_FALLBACK
    last = _last_pick.get(zone, -1)
    if len(pool) > 1:
        # 池里多于一句时，只从"不是上一句"的里面挑 —— 连点不复读
        idx = random.choice([i for i in range(len(pool)) if i != last])
    else:
        idx = 0
    _last_pick[zone] = idx
    return pool[idx]

def _builtin_reply(error_count, trigger='diagnostics', file='', items=None,
                   reason='changed', _push=None):
    """后端（response_generator）不可用时的内置兜底台词。

    diagnostics 与 trigger/all_clear 两条推送分支共用 —— 后者此前漏了兜底，
    all_clear 在无后端时被静默吞掉（用户修好了 bug 却毫无反应）。

    file_scan（当前文件 bug 播报）同样要有兜底：无后端时也能说出
    文件名、数量和前几条 bug 的行号内容。reason='remind' 表示 bug 数量
    没变化的周期提醒，换一套说法避免与首播复读同一句。

    @param _push 播报出口，默认就是 push_message。`_generate_async` 传自己的
                 `_emit` 进来，好让兜底台词和成功结果**共用**同一道
                 "过期作废"闸门（0.3.44）—— 否则兜底会绕过它。
    """
    emit = _push or push_message
    if _is_silent_trigger(trigger):
        # 心跳是唯一"故意不说话"的触发词，**兜底台词也不例外**（0.4.2）。
        #
        # ⚠️ 这条分支在 0.4.2 之前是缺口，而且是**最容易踩到的那一半**：
        # 后端不可用时（`_backend_available` 为 False，比如 python_backend
        # 拷不全 / response_generator 导入失败），`/push` 的 trigger 分支
        # 根本不去 `_generate_async`，"心跳不该说话"的判据只存在于
        # `_generate_async._run` 里 —— 于是一模一样的请求
        # `{"trigger":"heartbeat"}` 在这里落进最底下那句
        # `emit('chatMessage', '哼，全部修好了…算你厉害。', 'happy')`，
        # 桌宠凭空报"全部修好了"。
        # 不写日志：心跳是**高频**事件（名字就叫心跳），逐条记会把排障日志
        # 刷满；"没说话"在心跳这个语义下不是异常。
        return
    if trigger == 'file_scan':
        # ⚠️ 走 _as_label（0.3.52）：`file or '当前文件'` 对数组/对象是**真值**，
        # 于是 `['a.py']` 被原样念进气泡（与 response_generator 同一条）。
        fname = _as_label(file, '当前文件', 120)
        if error_count > 0:
            detail = ''
            if isinstance(items, list):
                parts = []
                for it in items[:3]:
                    if isinstance(it, dict):
                        # ⚠️ line 可能是 JSON null（0.3.44）：dict.get 的默认值
                        # 只在"键不存在"时生效，null 会原样拼成"第 None 行"。
                        # 非标量（dict/list）同理要挡（0.3.52），见 _as_label。
                        parts.append('第%s行：%s' % (
                            _as_label(it.get('line'), '?', 12),
                            _as_label(it.get('message'), '', 40)))
                detail = '；'.join(parts)
            if reason == 'remind':
                text = '%s 里那 %d 个 bug 还在呢，我可都记着账的。%s' % (
                    fname, error_count, (' ' + detail) if detail else '')
            else:
                text = '%s 里还躺着 %d 个 bug，别装没看见！%s' % (
                    fname, error_count, (' ' + detail) if detail else '')
            emit('errorAlert', text, 'angry')
        else:
            emit('chatMessage',
                 '%s 干净了，零 bug。哼，勉强表扬你一下。' % fname,
                 'happy')
        return
    if error_count > 0:
        emit('errorAlert', f"喂！{error_count} 个错误！给我认真点检查！", 'angry')
    else:
        emit('chatMessage', '哼，全部修好了…算你厉害。', 'happy')


# ---------------------------------------------------------------------------
# 后台生成的调度状态（0.3.40）
#
# 0.3.39 把生成挪出请求线程时只解决了"扩展 500ms 超时"，却把「/push 一定
# 回 200」变成了「这条播报一定算送达」—— 而生成是在 200 之后才跑的：
# 它失败、返回空、或者返回得比下一条还晚，扩展那边已经把状态提交完了，
# 没有任何人会再来补一次。于是 0.3.39 换来的是三个新症状（都实测过）：
#
#   · 丢单：生成抛异常 / 返回 None / 返回空文本 → 一条气泡都不出（实测
#     三种情况 sse_queue 增量都是 0，而 /push 回了 200）
#   · 重复：0.2 秒内连发两次同内容的 /push → 两条线程各说一遍
#     （实测 sse_queue 增量 = 2）
#   · 乱序：先 file_scan「还有 3 个 bug」后 all_clear「干净了」，前一条慢
#     → 气泡先说"干净了"再说"还有 3 个 bug"，桌宠自己推翻自己
#     （实测 order = ['干净了', '还有3个bug']）
#
# 所以这里补三件事：失败回落到内置台词（保证"收了就一定说得出话"）、
# 同签名在途去重、单调序号丢弃过期结果。
# ---------------------------------------------------------------------------
_gen_lock = threading.Lock()
_gen_seq = 0          # 已受理的生成序号（单调递增）
_gen_done_seq = 0     # 已完成并播报的最大序号；比它小的结果一律作废
_gen_inflight = set() # 在途生成的签名

# 在途上限：后端挂住时（无 timeout 的 LLM 往返）不能无限堆积线程
MAX_PENDING_GENERATIONS = 4


def _gen_signature(ctx):
    """把一次生成请求压成去重用的签名。

    只取"说什么"相关的字段：同一批 bug 的重复提醒会被并成一条。
    """
    try:
        return json.dumps({
            'trigger': ctx.get('trigger'),
            'file': ctx.get('file'),
            'error_count': ctx.get('error_count'),
            'reason': ctx.get('reason'),
            'sample': ctx.get('sample_errors'),
        }, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(ctx)


def _generate_async(ctx, tag):
    """在**后台线程**里跑 generate_response（0.3.39）。

    ⚠️ 为什么不能在 HTTP 请求线程里同步生成：generate_response 会走一次真实
    的 DeepSeek 往返。而扩展侧 postJsonToPet 的超时是 **500ms**
    （extension.ts）——请求线程一旦慢于它，扩展就 `req.destroy()`、判定
    delivered=false，于是：

      · fileScanState 回滚成上一个状态、lastPushAt **倒退**（60s 提醒冷却被绕过）
      · diagPushPending / lastPushSignature 不提交
      · 下一拍重新判定 → 又是同一批错误 → **桌宠每个周期把同一句话重说一遍**

    实测：注入一个 sleep(3) 的生成函数，/push 耗时 3.00s —— 扩展在 500ms
    就已经放弃了，而桌宠这边其实**已经把话说出去了**（push_message 在响应
    之前执行）。结果是"说了 + 状态没提交"的最坏组合：复读机。

    改到后台线程后：/push 立刻回 200（扩展按时提交状态），桌宠 1~2 秒后
    说话 —— 本来就是异步气泡，晚一点到这才是符合直觉的时序。

    ⚠️ 但 200 就意味着扩展**不会再补发**，所以这条链路上任何"没说出来"都
    是永久丢失。三条不变量见上方 _gen_lock 处的说明：
    失败必须回落到内置台词、同签名在途要丢弃、过期结果要作废。
    """
    global _gen_seq, _gen_done_seq

    if not isinstance(ctx, dict):
        return
    sig = _gen_signature(ctx)

    with _gen_lock:
        if sig in _gen_inflight:
            # 同一件事还有一条没生成完：这一条直接丢掉，否则会说两遍
            log('[airi-standalone] %s duplicate generation dropped' % tag)
            return
        if len(_gen_inflight) >= MAX_PENDING_GENERATIONS:
            # 后端（LLM）挂住时不能无限起线程，宁可丢新保旧
            log('[airi-standalone] %s dropped: %d generations still pending'
                % (tag, len(_gen_inflight)))
            return
        _gen_seq += 1
        my_seq = _gen_seq
        _gen_inflight.add(sig)

    def _emit(mtype, text, emotion='idle'):
        """唯一的播报出口：成功结果与兜底台词**共用**这道"过期作废"闸门。

        ⚠️ 0.3.44 之前只有成功路径检查 `my_seq < _gen_done_seq`，而兜底是
        直接 `_builtin_reply` → `push_message` 说话的：既不作废过期结果，
        也不推进 `_gen_done_seq`。后端一次超时/异常就能让桌宠自己推翻自己：

            file_scan（seq=1，随后生成失败）→ all_clear（seq=2，说"干净了"）
            → seq=1 的兜底迟到，播出"还有 3 个 bug"，
            而内部 `_gen_done_seq` 仍认为最新的是"干净了"。

        反向也成立：兜底不推进序号，本该被判过期的**旧成功结果**会被照常
        播出（`my_seq < _gen_done_seq` 恒假）。两条都实测过。
        """
        global _gen_done_seq
        with _gen_lock:
            if my_seq < _gen_done_seq:
                log('[airi-standalone] %s stale result dropped (seq=%d < %d)'
                    % (tag, my_seq, _gen_done_seq))
                return
            _gen_done_seq = my_seq
        try:
            push_message(mtype, text, emotion)
        except Exception as exc:
            log('[airi-standalone] %s push failed: %r' % (tag, exc))

    def _fallback(exc=None):
        """生成拿不到结果时的兜底：宁可说一句内置台词，也不能什么都不说。

        扩展用 stdio:'ignore' 起进程、日志是唯一通道，而用户看的是气泡 ——
        "静默丢单"在这条链路上等于"这件事从没发生过"。
        """
        if exc is not None:
            log('[airi-standalone] %s generate failed: %r -> fallback' % (tag, exc))
        else:
            log('[airi-standalone] %s generated nothing -> fallback' % tag)
        try:
            # ⚠️ _push=_emit（0.3.44）：兜底也必须过"过期作废"这道闸门；
            # error_count 用 _as_int，`int()` 的旧写法漏 OverflowError。
            _builtin_reply(_as_int(ctx.get('error_count')),
                           str(ctx.get('trigger', 'diagnostics') or 'diagnostics'),
                           ctx.get('file') or '', ctx.get('sample_errors'),
                           str(ctx.get('reason', 'changed') or 'changed'),
                           _push=_emit)
        except Exception as fb_exc:
            log('[airi-standalone] %s fallback failed: %r' % (tag, fb_exc))

    def _run():
        try:
            try:
                r = generate_response(ctx)
            except Exception as exc:
                _fallback(exc)
                return
            if not isinstance(r, dict):
                # ⚠️ None 是"故意不说"的契约：heartbeat 这类触发本来就期望
                # 静默（response_generator 里 `elif trigger == "heartbeat":
                # return None`）。兜底绝不能把"决定不说"改成"说一句内置台词"，
                # 否则桌宠会在每次心跳时自言自语。
                # ⚠️ 判据必须走 `_is_silent_trigger`（0.4.2）：这里以前是
                # `str(ctx.get('trigger') or '') == 'heartbeat'`，而生成器那边
                # 是 strip 之后再比 —— `" heartbeat"` 被判成"要说"，于是兜底
                # 台词顶上来念了句"全部修好了"。
                if r is None and _is_silent_trigger(ctx.get('trigger')):
                    return
                _fallback()
                return
            payload = r.get('payload')
            if not isinstance(payload, dict):
                _fallback()
                return
            text = payload.get('text', '')
            if not isinstance(text, str) or not text.strip():
                _fallback()
                return
            emotion = payload.get('emotion', 'idle')
            mtype = r.get('type') or 'chatMessage'
        finally:
            with _gen_lock:
                _gen_inflight.discard(sig)

        # 过期作废 + 播报，全在 _emit 里（与兜底同一条路）
        _emit(mtype, text, emotion)

    threading.Thread(target=_run, daemon=True,
                     name='airi-gen-%s-%d' % (tag, my_seq)).start()


# ---------------------------------------------------------------------------
# HTTP 服务器
# ---------------------------------------------------------------------------
class AiriHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    # ---- 跨源护栏（见文件上方的说明）----
    def _cors_guard(self):
        """非本机来源直接 403，且**不执行**任何动作。True = 可以继续处理。"""
        origin = self.headers.get('Origin')
        if _origin_allowed(origin):
            return True
        # 留痕：这是"有人想从网页操纵桌宠"的唯一证据，静默拒绝会无从查起
        log('[airi-http] blocked cross-origin %s %s (Origin=%r)'
            % (self.command, self.path, origin))
        # 先把请求体读完再回 403：HTTP/1.0 下服务端随即关连接，若接收缓冲区
        # 里还剩没读的字节，Windows 会发 RST 把刚写出去的响应一起冲掉 ——
        # 浏览器看到的就是"连接被重置"而不是一个干净的 403。
        # （排空自己也有挂死风险，_drain_body() 内部夹了上限与读超时。）
        self._drain_body()
        self.send_response(403)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"error":"cross-origin blocked"}')
        return False

    def _cors_header(self):
        """只给允许的来源回 CORS 头。

        原来是写死的 '*'（等于对任何网页开放）。现在改回显请求里的 Origin ——
        前提是它已经过 _cors_guard；没有 Origin 头的（扩展 / curl）根本不看
        CORS，不需要这个头。
        """
        origin = self.headers.get('Origin')
        if origin and _origin_allowed(origin):
            self.send_header('Access-Control-Allow-Origin', origin)

    def _read_bounded(self, nbytes):
        """在**整体** BODY_READ_TIMEOUT_SEC 预算内读 nbytes 字节。

        返回 bytes（可能不足 nbytes，表示对端提前关了）；预算耗尽或读失败
        返回 None。

        ⚠️ 为什么不能直接 `self.rfile.read(n)` + `settimeout`：rfile 是
        `makefile('rb', -1)` 造出来的 **BufferedReader**，`read(n)` 内部会
        反复调 recv 直到凑够 n 字节或 EOF，而**每次 recv 各自重新计超时** ——
        只要对端字节到得比超时快（每 4 秒 1 字节就够），`socket.timeout`
        永远不触发。0.3.40 实测：声明 64 字节、每 2 秒发 1 字节，跨源 403
        晚了 **11 秒**才写出来（预算本该是 5 秒），也就是说 0.3.39 想封的
        那个洞只在"一字节都不发"时被封住了。

        所以这里用 `read1()` —— 它**只对底层流发一次读请求**，返回多少算
        多少，把"还要不要继续等"的决定权交回本函数的截止时间判断。
        """
        deadline = time.monotonic() + BODY_READ_TIMEOUT_SEC
        read1 = getattr(self.rfile, 'read1', None)
        buf = bytearray()
        while len(buf) < nbytes:
            left = deadline - time.monotonic()
            if left <= 0:
                return None                     # 整体预算耗尽
            try:
                self.connection.settimeout(left)
            except OSError:
                pass
            try:
                if read1 is not None:
                    chunk = read1(nbytes - len(buf))
                else:
                    chunk = self.rfile.read(min(nbytes - len(buf), 65536))
            except (socket.timeout, TimeoutError, OSError):
                return None
            if not chunk:
                break                           # 对端提前关了连接
            buf += chunk
        return bytes(buf)

    def _read_body(self):
        """读请求体。**返回 None 表示已经回过响应了，调用方直接 return。**

        ⚠️ 为什么不能直接 `self.rfile.read(int(Content-Length))`：

        ① 负数 —— `read(-1)` 是 **readall** 语义，会一直读到 EOF。而客户端
           发完请求头是在**等响应**的，不会主动关连接 ⇒ 这个 handler 线程
           永久挂死。0.3.37 实测：连发 5 次 `Content-Length: -1` 并保持连接，
           进程线程数从 2 涨到 7，之后再也没退过。
        ② 虚大 —— 声明 1000 字节只发 20，`read(1000)` 阻塞等收满 ⇒ 同样挂死。

        两者**都不抛异常**（socket 没设读超时，就是安静地等着），所以
        handle_error 不会被调用、日志一行都没有 —— 是能静默累积的线程 +
        socket 泄漏。修法两道：先夹范围（负数/超限 400），再加读超时（挡
        "声明合法但少发"）。

        ⚠️ 四处 Content-Length 里的第 4 处（_cors_guard 里那个）走
        `_drain_body()` —— 它同样要夹上限 + 加读超时，理由见那里的注释。
        0.3.37 这里原本写的是"while remaining > 0 的循环负数天然进不去，
        本来就是安全的"：那只论证了①（负数），漏了②（**声明合法但少发**）
        —— 跨源请求声明 Content-Length: 999999 却一个字节都不发，那个循环
        在无超时 socket 上安静地等到 EOF，handler 线程被占住、403 永远发
        不出去。0.3.39 实测：连发 3 条并保持连接，线程数 2→5，客户端
        3 秒读超时全部 TimeoutError。
        """
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            self.send_response(400)
            self.end_headers()
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            log('[airi-http] rejected body: Content-Length=%d (allowed 0..%d)'
                % (length, MAX_BODY_BYTES))
            self.send_response(400)
            self.end_headers()
            return None
        if length == 0:
            return ''
        # 挡"声明合法但少发"：整体预算到点就 400 收工，不让线程挂下去
        try:
            self.connection.settimeout(BODY_READ_TIMEOUT_SEC)
        except OSError:
            pass
        try:
            raw = self._read_bounded(length)
        except (socket.timeout, TimeoutError, OSError) as exc:
            raw = None
            log('[airi-http] body read failed (%s): %r'
                % (type(exc).__name__, exc))
        finally:
            # SSE 长连接不能带着读超时跑，读完必须恢复成阻塞
            try:
                self.connection.settimeout(None)
            except OSError:
                pass
        if raw is None or len(raw) < length:
            log('[airi-http] body read incomplete (%s/%d bytes, timeout=%.1fs)'
                % ('none' if raw is None else len(raw), length,
                   BODY_READ_TIMEOUT_SEC))
            self.send_response(400)
            self.end_headers()
            return None
        return raw.decode('utf-8', errors='replace')

    def _drain_body(self):
        """把请求体**排空**（不关心内容），给随后的 403 铺路。

        排空是必要的：HTTP/1.0 下服务端随即关连接，接收缓冲区里若还剩没读
        的字节，Windows 会发 RST 把刚写出去的响应一起冲掉 —— 浏览器看到
        的就是"连接被重置"而不是一个干净的 403。

        ⚠️ 但排空本身也是一次 read，同样必须夹上限 + 加读超时（0.3.39）：
        跨域请求的头是**攻击者/失控脚本**发的，声明 999999 字节却一字节
        不发是完全做得到的（浏览器做不到，raw socket / curl 做得到）。
        原来的 `while remaining > 0: self.rfile.read(...)` 两条都没有 ——
        于是一个跨源请求就能永久占住一个 handler 线程，而且那句 403 永远
        写不出去。实测：连发 3 条并保持连接 → 进程线程数 2→5，客户端
        3 秒读超时全部超时（收到的不是 403 是 TimeoutError）。
        """
        try:
            remaining = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            return
        if remaining <= 0:
            return
        # 与 _read_body 同一个按整体截止时间驱动的入口（理由见那里的注释：
        # 单次 settimeout 挡不住"慢速滴字节"）。超过上限的部分不排 ——
        # 超限的跨源请求本来就是畸形输入，剩下的字节由连接关闭处理。
        remaining = min(remaining, MAX_BODY_BYTES)
        try:
            self.connection.settimeout(BODY_READ_TIMEOUT_SEC)
        except OSError:
            pass
        try:
            self._read_bounded(remaining)
        except (socket.timeout, TimeoutError, OSError):
            pass
        finally:
            # 读完必须恢复成阻塞（SSE 长连接不能带着读超时跑）
            try:
                self.connection.settimeout(None)
            except OSError:
                pass

    def do_GET(self):
        if not self._cors_guard():
            return
        if self.path == '/events' or self.path.startswith('/events?'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self._cors_header()
            self.end_headers()
            self.wfile.write(b':ok\n\n')
            # 断线续传：EventSource 自动重连时会带上最后收到的 id（Last-Event-ID 头）。
            # 此前每条事件不带 id，重连后整批重播最近 SSE_REPLAY_COUNT(20) 条 ——
            # 一次网络抖动，桌宠就把旧对话当新气泡全弹一遍（复读机）。
            # 现在每条事件带 id: <seq>，重连只补发缺口；全新连接（无该头）维持原重播行为。
            #
            # ⚠️ 头之外还要认 `?after_seq=`（0.3.44）。前端有一条**手动重建**
            # EventSource 的路径（服务端回了非 text/event-stream 导致 CLOSED 时
            # 自己带退避重连），而 `new EventSource(url)` 是全新对象，浏览器
            # 不会替它带 Last-Event-ID —— 于是 header 为空、走"全新连接"分支、
            # 把最近 20 条全部重播，桌宠把说过的话再念一遍。前端现在把已知的
            # 最大 id 挂在查询串上，这里优先认头、没有再认查询串。
            after_seq = 0
            try:
                after_seq = int(self.headers.get('Last-Event-ID') or 0)
            except (TypeError, ValueError, OverflowError):
                after_seq = 0
            if after_seq <= 0:
                try:
                    # ⚠️ 用已导入的 urlsplit/parse_qs：这里写 `urllib.parse.xxx`
                    # 会 NameError，而它不属下面那几个 except —— 异常会一路穿到
                    # 外层 SSE 的 except，把**每一条**连接都判成写失败。
                    q = parse_qs(urlsplit(self.path).query)
                    after_seq = int((q.get('after_seq') or ['0'])[0] or 0)
                except (TypeError, ValueError, OverflowError, IndexError):
                    after_seq = 0
            # ⚠️ 必须把上界钳到当前 _seq，否则这条连接会被**永久饿死**：
            # _seq 是进程级单调计数且**重启归零**，客户端带一个比当前 _seq
            # 更大的 id 时，下面的 replay 必然为空，而 last_seq 就停在那个
            # 巨大值上 —— 此后 _seq 得一路涨到 after_seq+1 才可能有消息被
            # 选出，其间这条连接一条都收不到，而且因为循环外层是
            # `except Exception: pass`，日志里一行痕迹都没有。
            # 0.3.37 实测：同样推 3 条消息，全新连接收到 14 条，带
            # `Last-Event-ID: 99999999` 的那条收到 **0 条**。
            # 现实触发：持有上一次进程遗留 id 的客户端（旧页面残留、排障脚本）
            # 重连后就静默断流。
            with queue_lock:
                after_seq = max(0, min(after_seq, _seq))
            last_seq = after_seq   # 轮询基线从续传点起步：replay 为空时若停在 0，
                                   # 下面的轮询循环会把整个队列再发一遍（实测踩过）
            try:
                # 新连接先重播最近几条（让刚打开的窗口能看到问候语）；
                # 带 Last-Event-ID 的重连只重播 seq 大于它的部分
                with queue_lock:
                    if after_seq > 0:
                        replay = [(s, d) for (s, d) in sse_queue if s > after_seq]
                        replay = replay[-SSE_REPLAY_COUNT:]
                    else:
                        replay = sse_queue[-SSE_REPLAY_COUNT:]
                    if replay:
                        last_seq = replay[-1][0]
                for _seq_no, d in replay:
                    self.wfile.write(f'id: {_seq_no}\ndata: {d}\n\n'.encode('utf-8'))
                self.wfile.flush()
                # ⚠️ 空闲时要主动写心跳（0.3.42）。
                # 这个循环唯一的退出点以前是"写消息时抛异常"，而 wfile 是
                # makefile('wb', 0)（无缓冲）：对端 FIN 之后的**第一次** send
                # 通常仍然成功，要到第二次才抛 ConnectionResetError。桌宠空闲
                # 时可能几小时没有消息 —— 于是每次 SSE 重连（前端重连就
                # `new EventSource()` 一次）都遗留一个常驻线程 + 一个没关的
                # socket，直到进程退出才回收，而且 `except Exception: pass`
                # 让日志一行痕迹都没有。
                # 心跳是一石二鸟：写失败立刻发现断连并 return；写成功则顺带
                # 让中间设备（代理/防火墙的空闲连接回收）不要静默掐断长连接。
                # 冒号开头是 SSE 的注释行，客户端 EventSource 不会把它当事件。
                _idle_ticks = 0
                while True:
                    time.sleep(0.3)
                    with queue_lock:
                        new_msgs = [(s, d) for (s, d) in sse_queue if s > last_seq]
                        if new_msgs:
                            last_seq = new_msgs[-1][0]
                    for _seq_no, d in new_msgs:
                        try:
                            self.wfile.write(f'id: {_seq_no}\ndata: {d}\n\n'.encode('utf-8'))
                            self.wfile.flush()
                        except Exception as exc:
                            _sse_write_failed(exc, 'stream write')
                            return
                    if new_msgs:
                        _idle_ticks = 0
                        continue
                    _idle_ticks += 1
                    if _idle_ticks < SSE_HEARTBEAT_TICKS:
                        continue
                    _idle_ticks = 0
                    try:
                        self.wfile.write(b':hb\n\n')
                        self.wfile.flush()
                    except Exception as exc:
                        _sse_write_failed(exc, 'heartbeat')
                        return
            except Exception as exc:
                _sse_write_failed(exc, 'stream')
        elif self.path == '/ping':
            self._json_response({'status': 'ok', 'server': 'airi-standalone'})
        elif self.path == '/settings':
            # 只读：右键菜单打开时同步当前值；也方便从外部（脚本/排障）查
            self._json_response(settings_payload())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if not self._cors_guard():
            return
        if self.path in ('/push', '/diagnostics'):
            body = self._read_body()
            if body is None:
                return
            try:
                msg = json.loads(body)
            except Exception:
                # ⚠️ 这条和下面那条必须同口径（0.3.43）：body 的上限是
                # MAX_BODY_BYTES=1MB，解析失败时原样入队，单条 SSE 事件就接近
                # 1MB；队列上限 200 条 → 最坏 ~200MB 常驻内存，而且每个 SSE
                # 连接每次都要写 1MB。非对象分支早就截到 500 了，这条漏了，
                # 而注释只承诺了"超长截断"这一种口径。
                push_message('chatMessage', body[:500], 'idle')
                self._json_response({'status': 'pushed'})
                return
            if not isinstance(msg, dict):
                # body 是合法 JSON 但不是对象（数组/标量/null）：后面的
                # 'payload' in msg / msg.get 会 TypeError/AttributeError 炸断
                # 连接。与解析失败同路径——按原始文本进气泡，超长截断。
                push_message('chatMessage', body[:500], 'idle')
                self._json_response({'status': 'pushed'})
                return
            # payload 不可信：null / 数字 / 布尔 / 列表都会让
            # 'text' in payload 抛 TypeError（None 与 int 不可迭代），
            # 而这一句此前在 try 之外 —— 直接 500 断连（实测
            # payload=null / 123 / ["text"] 三种都断）。必须先确认是 dict。
            p = msg.get('payload')
            if isinstance(p, dict) and 'text' in p:
                t = msg.get('type', 'chatMessage')
                tx = _as_text(p['text'])
                em = p.get('emotion', 'idle')
                push_message(t, tx, em)
            elif msg.get('type') == 'diagnostics' and isinstance(p, dict):
                # items 传 null 会在这里炸出 None[:5] TypeError → 500 断连；
                # count 传字符串会让 _builtin_reply 的 > 0 比较抛 TypeError。
                # 诊断来源不止自家扩展一个，字段类型必须兜底。
                # ⚠️ 用 _as_int（0.3.44）：`int()` 只兜 TypeError/ValueError
                # 时，`{"count": 1e999}` 解析成 inf → OverflowError 穿透 →
                # 客户端收到 0 字节、日志零行（见 _as_int 的注释）。
                error_count = _as_int(p.get('count'))
                items = p.get('items')
                ctx = {
                    'trigger': p.get('trigger', 'diagnostics'),
                    'error_count': error_count,
                    'language': p.get('language', 'unknown'),
                    'sample_errors': items[:5] if isinstance(items, list) else [],
                }
                if _backend_available:
                    # 见 _generate_async 的注释：生成必须在请求线程之外，
                    # 否则扩展 500ms 超时 → 状态回滚 → 每拍复读同一条。
                    _generate_async(ctx, 'diagnostics')
                else:
                    _builtin_reply(ctx['error_count'], ctx.get('trigger', 'diagnostics'),
                                   '', ctx.get('sample_errors'))
            elif 'trigger' in msg or 'error_count' in msg:
                if _backend_available:
                    _generate_async(msg, 'trigger')
                else:
                    # 同一个坑的第五处（0.3.44）：见 _as_int。
                    _ec = _as_int(msg.get('error_count'))
                    _builtin_reply(_ec, msg.get('trigger', 'diagnostics'),
                                   msg.get('file'), msg.get('sample_errors'),
                                   str(msg.get('reason', 'changed') or 'changed'))
            else:
                # ⚠️ 这条分支同样要归一化（0.3.42）：`{"message": {"a": 1}}`
                # 会走到这里，dict 原样进 SSE 后前端念出 [object Object]
                # （见 _as_text 的注释）。
                #
                # ⚠️ 但**不能**把请求体当兜底（0.4.1）。这里以前是
                #     push_message('chatMessage', _as_text(msg.get('message', body)))
                # —— 只要 msg 里没有 `message` 键，`body`（原始请求体）就顶上来。
                # 于是任何"结构化但没写内容"的推送都让桌宠念出一坨 JSON。实测
                # （真服务端 + 真 SSE，见 test_pet_055 的 A 段）：
                #     {"type":"errorAlert","payload":{"emotion":"angry"}}
                #       -> 气泡：{"type": "errorAlert", "payload": {"emotion": "angry"}}
                #     {"type":"chatMessage","payload":"hi"} -> 念整串
                #     {"type":"chatMessage","payload":{}}  -> 念整串
                #     {"foo": 1} / {}                      -> 念 {"foo": 1} / {}
                # 这些输入的共同点是**调用方没说"要说什么"**，只是消息结构残缺。
                # 把结构本身念给用户看，既不解决问题，还让用户以为桌宠坏了。
                # 只认两种"明确表达内容"的形态，其余静默丢弃并留痕
                # （HTTP 仍是 200 + pushed：请求确实被受理了，只是没话可说）。
                content = msg.get('message')
                if content is None:
                    # 扁平写法：脚本手敲 POST /push 时最常见，文档里没有但
                    # 一直能用，不能因为这次收口就把它弄坏
                    content = msg.get('text')
                if content is None:
                    log('[airi-standalone] /push ignored: object without '
                        'message/text (keys=%s)' % ','.join(list(msg)[:6]))
                else:
                    push_message('chatMessage', _as_text(content), 'idle')
            self._json_response({'status': 'pushed'})
        elif self.path == '/event':
            body = self._read_body()
            if body is None:
                return
            # decode 已在 _read_body 里用 errors='replace' 做过（与 /push 一致）：
            # 非 UTF-8 的 body 会让 decode 抛 UnicodeDecodeError，而它原先在
            # try 之外 —— 请求直接断连，日志里连一条 /event parse failed 都留不下。
            try:
                msg = json.loads(body)
                # 顶层不是对象时 msg.get 会 AttributeError → 被下面的 except
                # 记成 "parse failed"（v0.3.31）。/event 只收对象，直接忽略。
                kind = msg.get('type') if isinstance(msg, dict) else None
                if kind is None:
                    # ⚠️ 两种"没有 type"要分开写（0.3.47）。以前两种都记成
                    # "non-object body: %s"（type(msg).__name__），于是
                    # `{"type": null, ...}` 会被记成 **non-object body: dict**
                    # —— 一句话里两个事实都错（它明明是对象，只是没有/空
                    # type），排障时照着"非对象"去查发送方，方向从一开始就是歪的。
                    if isinstance(msg, dict):
                        log('[airi-standalone] /event ignored: object without '
                            'a usable "type" (type=%r keys=%s)'
                            % (msg.get('type'), ','.join(list(msg)[:6])))
                    else:
                        log('[airi-standalone] /event ignored non-object body: %s'
                            % type(msg).__name__)
                elif kind == 'desktopReady':
                    # 这行以前是 print —— 扩展用 stdio:'ignore' 起进程，print 全被丢掉，
                    # 于是"页面到底连上没有"在 .airi-pet.log 里毫无痕迹。必须走 log()。
                    log('[airi-standalone] Desktop pet connected')
                elif kind == 'silhouetteDiag':
                    # 前端上报的轮廓诊断：桥/尺寸/alpha 读数是否可信，全靠这条
                    # （这一条只 dump，不 .get，所以 payload 是什么形状都收得下）
                    p = msg.get('payload') or {}
                    log('[airi-sil] %s' % json.dumps(p, ensure_ascii=False))
                elif kind == 'jsError':
                    # JS 黑匣子：前端任何未捕获错误都会落到这里。
                    # 没有它，"点击/拖拽/region 全部失明"时分不清是页面崩了
                    # 还是窗口层断了 —— 现在页面崩了会直接写出错误原文。
                    p = msg.get('payload') or {}
                    log('[airi-js] ERROR %s' % json.dumps(p, ensure_ascii=False))
                elif kind == 'bridgePing':
                    p = _as_dict(msg.get('payload'))
                    if p.get('ok'):
                        log('[airi-js] bridge ping OK (at=%s pid=%s)'
                            % (p.get('at'), p.get('pid')))
                    else:
                        log('[airi-js] bridge ping FAIL %s'
                            % json.dumps(p, ensure_ascii=False))
                elif kind == 'corpusOpened':
                    # 扩展对「编辑语料」的回执（v0.3.29）。它不是页面事件，
                    # 是扩展告诉我们"这次打开我接单了 / 我失败了" ——
                    # 收到就唤醒 _open_corpus_worker，让它别再走 code 命令回落
                    # （否则会在扩展已经打开的情况下再拉起一个 VS Code）。
                    p = _as_dict(msg.get('payload'))
                    seq = p.get('seq')
                    handled = _corpus_open_ack(seq, p.get('ok'), p.get('method'))
                    if not handled:
                        # 迟到的回执（超时后回落已经接管）—— 只留痕，不重复说话
                        log('[airi-corpus] late ack for seq=%s (ok=%s)'
                            % (seq, p.get('ok')))
                else:
                    # ⚠️ 不认识的 kind 必须留痕（0.5.2）。ui.html 在 SSE 解析失败时
                    # 发的 `reportJS('sseBadMessage', ...)` 走的就是这里 —— 以前
                    # 这条 elif 链没有 else，它和任何拼错/新增的事件名都被静默
                    # 吞掉：HTTP 200 ok、日志零行，前端黑匣子等于断的。
                    log('[airi-standalone] /event ignored unknown kind: %s'
                        % repr(kind)[:80])
            except Exception as exc:
                log(f'[airi-standalone] /event parse failed: {exc!r}')
            self._json_response({'status': 'ok'})
        elif self.path == '/settings':
            # 值一律夹到 [DETECT_MIN_SEC, DETECT_MAX_SEC]，无法解析时回落默认
            # 30；只有 body 非对象（上面）或缺这个键（下面）才是 400。
            # （0.3.42 更正：以前这里写"坏输入不猜、直接 400"，而实现一直是
            #  clamp_detect_sec 回落默认 + 200 —— 注释说反了，会误导后来人
            #  以为这条路径会拒绝。回落比拒绝更合理，所以改的是注释。）
            body = self._read_body()
            if body is None:
                return
            try:
                msg = json.loads(body)
            except Exception:
                msg = None
            if not isinstance(msg, dict):
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self._cors_header()
                self.end_headers()
                self.wfile.write(b'{"error":"bad request"}')
                return
            if msg.get('openCorpus'):
                # 「编辑语料」：只把序号加一写进设置文件 —— 扩展 watch 到它
                # 变了就会打开语料文件并回执。真正的打开动作在后台线程里做，
                # 因为要等回执（最多 CORPUS_OPEN_ACK_TIMEOUT 秒），
                # 不能在 HTTP 线程里阻塞前端。
                #
                # ⚠️ 顺序（v0.3.30 修）：**先登记等待槽，再落盘**。
                #    落盘 = 把这个请求"发布"给扩展，而扩展的 fs.watchFile 是
                #    500ms 轮询，它可能在下一拍立刻回执。旧写法先落盘、由后台
                #    线程稍后再登记，于是存在这个窗口：回执先到 →
                #    _corpus_open_ack 找不到槽 → 当成"迟到回执"丢掉 →
                #    worker 白等 2.5s 后走 code 回落 → **同一个文件被打开两次**
                #    （VS Code 里两个标签页/两个窗口）。登记必须早于发布。
                slot = {'event': threading.Event(), 'ok': False, 'method': None}
                global _corpus_seq_floor
                with settings_lock:
                    # ⚠️ 取**内存 / 磁盘 / 本进程已用过的最大值**再加一（0.3.45）。
                    #
                    # 前半（0.3.44）：settings 只是启动时的快照，而这个文件明确
                    # 支持用户手改（也包含"从备份/另一台机器恢复 ~/.dsh/pets"），
                    # 磁盘上的序号可能比内存大。只看内存会算出更小的序号，
                    # 扩展那边判定"已处理"从此不接单，而且被写小的值不可恢复。
                    #
                    # 后半（0.3.45）：落盘失败时 _persist_locked 会把内存回滚成
                    # 磁盘值，于是两次点击算出**同一个** seq。而下面那行是无条件
                    # 覆盖槽位 → 前一个 worker 的槽被顶掉：扩展只回执一个 seq，
                    # 前一个等满 2.5s 判成"没人接单"走 code 回落，同一个语料文件
                    # 被两个程序各打开一次（正是这段注释一直在防的事）。
                    # _corpus_seq_floor 只增不减，与"值是否真的落过盘"无关。
                    seq = max(_as_seq(settings.get('openCorpusSeq')),
                              _as_seq(load_settings().get('openCorpusSeq')),
                              _corpus_seq_floor) + 1
                    _corpus_seq_floor = seq
                    with _corpus_open_lock:
                        _corpus_open_wait[seq] = slot
                    # 落盘失败同样要回滚（0.3.43），理由见 _persist_locked：
                    # 不回滚的话内存比磁盘大 1，之后任何一次成功保存都会把
                    # 这个"没落过盘的新序号"写下去，扩展读到就自己打开语料。
                    saved = _persist_locked('openCorpusSeq', seq)
                log('[airi-corpus] open requested (seq=%d, saved=%s)' % (seq, saved))
                # ⚠️ published=saved（0.3.48）：序号没落盘 = 扩展永远不会看到
                # 这个请求、也就不可能回执。此时 worker 不该白等，见它的 docstring。
                threading.Thread(target=_open_corpus_worker, args=(seq, slot),
                                 kwargs={'published': bool(saved)},
                                 daemon=True).start()
                self._json_response({'ok': True, 'openCorpusSeq': seq,
                                     'saved': saved})
                return
            if 'petSize' in msg:
                # 「桌宠大小」（0.4.3）：只认这一个键，与 detectIntervalSec 同构。
                # 坏值夹回 60~160 / 回落 100（clamp_pet_size），落盘失败回滚内存。
                with settings_lock:
                    prev_size = settings.get('petSize', PET_SIZE_DEFAULT)
                    cur_size = clamp_pet_size(msg.get('petSize'))
                    saved = _persist_locked('petSize', cur_size)
                    if not saved:
                        log('[airi-settings] save failed -> reverted petSize to %d%%'
                            % prev_size)
                if cur_size != prev_size or not saved:
                    log('[airi-settings] pet size %d%% -> %d%% (saved=%s)'
                        % (prev_size, cur_size, saved))
                if saved:
                    # 窗口高度跟着变（保持右下角）。失败只留痕，不影响设置响应。
                    # ⚠️ 0.4.7：串行化 resize，并以**当前持久化值**为目标 ——
                    # 并发两次 POST 时，先落盘的线程若晚一步才 resize，不能把
                    # 后落盘的新尺寸改回去（见 _pet_resize_lock 的注释）。
                    with _pet_resize_lock:
                        with settings_lock:
                            cur_size = settings.get('petSize', PET_SIZE_DEFAULT)
                        wok, wdetail = apply_pet_window_size(cur_size)
                    log('[airi-settings] pet window resize %d%%: ok=%s (%s)'
                        % (cur_size, wok, wdetail))
                self._json_response(dict(settings_payload(), saved=saved))
                return
            if 'detectIntervalSec' not in msg:
                # 这条路径没有"把文本当消息说话"的语义（区别于 /push），
                # 拿不准就当坏请求，别顺手改掉用户设好的值。
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self._cors_header()
                self.end_headers()
                self.wfile.write(b'{"error":"missing detectIntervalSec"}')
                return
            with settings_lock:
                prev = settings['detectIntervalSec']
                cur = clamp_detect_sec(msg.get('detectIntervalSec'))
                # ⚠️ 落盘失败必须把内存值还原（0.3.42），并且写盘前要与磁盘
                # 合并 —— 两件事都在 _persist_locked 里，这里不再自己
                # save_settings(整份快照)。
                saved = _persist_locked('detectIntervalSec', cur)
                if not saved:
                    log('[airi-settings] save failed -> reverted to %ds' % prev)
            if cur != prev or not saved:
                # 改周期是"会影响观感"的操作，日志里留一条，省得排查
                # "为什么它突然变得这么爱说话"时无从下手。
                log('[airi-settings] detect interval %ds -> %ds (saved=%s)'
                    % (prev, cur, saved))
            self._json_response(dict(settings_payload(), saved=saved))
        else:
            self.send_response(404)
            self.end_headers()

    def do_OPTIONS(self):
        # 预检也要过护栏：放行了预检，浏览器才会把真正的 POST 发出去。
        # 不给非法来源回 ACAO，浏览器自己就会把后续请求挡掉（双保险）。
        if not _origin_allowed(self.headers.get('Origin')):
            log('[airi-http] blocked cross-origin preflight %s (Origin=%r)'
                % (self.path, self.headers.get('Origin')))
            # 与 _cors_guard 同一个理由：先排空再回，否则 RST 会把 403 冲掉
            self._drain_body()
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self._cors_header()
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def _json_response(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self._cors_header()
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))

def start_server(port: int, ready: threading.Event):
    try:
        server = ThreadingHTTPServer(('127.0.0.1', port), AiriHandler)
    except Exception as e:
        print(f'[airi-standalone] HTTP server ERROR: {e}', flush=True)
        return
    print(f'[airi-standalone] HTTP server on http://127.0.0.1:{port}', flush=True)
    ready.set()
    server.serve_forever()

#: 只连本机，**绝不走系统代理**（0.3.46）。
#:
#: ⚠️ `urllib.request.urlopen` 默认读 http_proxy / https_proxy 环境变量，而它对
#:    127.0.0.1 **不一定**绕过 —— CPython 的 proxy_bypass_registry 只认
#:    `<local>`（无点主机名）和"前缀/后缀通配"，Windows 上极常见的
#:    `ProxyOverride=...;127.*;...` 这种中间通配写法匹配不到。实测本机
#:    （ProxyOverride 里明明有 `127.*;<local>`）：
#:
#:      proxy_bypass('127.0.0.1') = False
#:      http_proxy 指向一个无人在听的端口时的 urlopen(127.0.0.1) = URLError
#:      build_opener(ProxyHandler({})).open(同一地址)                = 200
#:
#:    后果不只是"探测慢"：代理进程退出但环境变量还残留（开发者机器上很常见）
#:    时 `_ping_ok` 恒返回 False，而它在 main() 里用来区分「已有 Airi 实例」
#:    和「端口被无关程序占用」—— 本来是前者的情况会被记成后者，
#:    日志把人指向一个不存在的端口冲突。这条链路唯一的对端就是本机，
#:    绕开代理没有任何副作用。（公网下载 Cubism Core 走 live2d_assets，
#:    那条**应该**经过代理，不要一起改。）
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ping_ok(port: int) -> bool:
    """探测端口上是否已有 Airi 服务器在运行（/ping 返回 200）"""
    try:
        with _LOCAL_OPENER.open(
                f'http://127.0.0.1:{port}/ping', timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False

def _merge_webview2_args(prev: str) -> str:
    """把桌宠必需的 WebView2 开关**并进**已有的 WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS。

    ⚠️ 为什么不能用 os.environ.setdefault（0.3.32 修）：扩展拉起桌宠时，子进程
    继承 VS Code 宿主进程的完整环境 —— 只要宿主链上任何一环设过这个变量，
    setdefault 就会**整组静默放弃**我们的开关（不报错、日志无痕），四条禁节流
    形同虚设。合并策略：宿主的开关全保留，我们的补在后面（重复对 Chromium 无害）。

    ⚠️ `--disable-features` 是唯一有"后写覆盖先写"风险的开关（它的值是逗号表），
    必须把两边的 feature 取并集、合成**一个** flag，否则会把别人的 feature 顶掉。
    """
    _REQUIRED = ('--disable-background-timer-throttling',
                 '--disable-renderer-backgrounding',
                 '--disable-backgrounding-occluded-windows')
    _FEATURES = ('IntensiveWakeUpThrottling', 'CalculateNativeWinOcclusion')

    feats = set(_FEATURES)
    kept = []
    for tok in (prev or '').split():
        if tok.startswith('--disable-features='):
            feats.update(f for f in tok[len('--disable-features='):].split(',') if f)
        else:
            kept.append(tok)
    for arg in _REQUIRED:
        if arg not in kept:
            kept.append(arg)
    kept.append('--disable-features=' + ','.join(sorted(feats)))
    return ' '.join(kept)

def main(port=None):
    global _api_ref
    if port is None:
        port = resolve_port()
    # 端口告警到这里才落盘：此时 __main__ 的"已有实例在跑"守卫已经放行，
    # 可以确定这份日志属于本进程（见 flush_port_warning 的注释）。
    flush_port_warning()
    PORT = port
    server_ready = threading.Event()
    server_thread = threading.Thread(target=start_server, args=(PORT, server_ready), daemon=True)
    server_thread.start()
    if not server_ready.wait(timeout=5.0):
        # 绑定失败：区分「已有 Airi 实例」和「端口被无关程序占用」，
        # 两种情况都不能继续开窗（否则会弹出一个连不上自己服务器的僵尸窗口）
        if _ping_ok(PORT):
            log(f'[airi-standalone] Airi is already running on port {PORT}, exit.')
            sys.exit(0)
        log(f'[airi-standalone] Port {PORT} is occupied by another program, exit.')
        sys.exit(1)
    char_img = find_character_image()
    if char_img:
        log(f'[airi-standalone] Using character image: {char_img}')

    # Live2D 素材可用就上 Live2D；不可用就安静地退回图片 / CSS 角色。
    # 任何一步失败都不该让桌宠起不来 —— 素材缺失、拿不到 Cubism Core 都属可恢复。
    l2d_ok, l2d_detail = live2d_assets.check_assets()
    for _ln in l2d_detail:
        log(f'[airi-live2d] {_ln}')
    log(f'[airi-live2d] live2d {"ENABLED" if l2d_ok else "disabled (image fallback)"}')

    # 「真透明」是两件独立的事，别再混在一起（详见 common.py 里的长注释）：
    #   1. 画面透出桌面 —— 靠关掉 DWM 的 Mica 背景材质。pywebview 在**系统深色
    #      模式**下会装 Mica，它由 DWM 绘制、不在窗口的 GDI 表面里，最终盖成
    #      一整块 #202020（浅色模式下不装，所以那时是 #F0F0F0 的 Form 底色）。
    #      这一条才是用户说的"并不是透明的"。见 disable_window_backdrop()。
    #   2. 点穿 —— 靠 SetWindowRgn 把窗口形状裁成"角色轮廓 + 气泡 + 名字"，
    #      形状之外不接受鼠标消息，点击落到下层窗口（比如 VS Code）。
    #      region 裁不到 DirectComposition 合成的 WebView2 内容，所以它
    #      **不改变画面**，只改变鼠标命中。
    sil = live2d_assets.silhouette_enabled()
    log(f'[airi-live2d] silhouette {"ON" if sil else "OFF"}')
    card = live2d_assets.card_mode()
    log(f'[airi-live2d] character card {card}')

    html = load_html(PORT, char_img, live2d=l2d_ok, silhouette=sil, card=card,
                     detect_sec=settings['detectIntervalSec'],
                     pet_size=settings.get('petSize', PET_SIZE_DEFAULT))
    if not html:
        # load_html 返回 None = ui.html 读不出来。以前这里会直接抛异常，
        # traceback 进 stderr 被扩展丢掉，用户只看到"点了没反应"（0.3.38）。
        log('[airi-standalone] ERROR: cannot load ui.html, exit.')
        sys.exit(1)
    page_url, asset_port = start_asset_server(html)
    if page_url is None:
        log('[airi-standalone] ERROR: cannot start asset server, exit.')
        sys.exit(1)
    log(f'[airi-standalone] UI served on {page_url}')
    try:
        import webview
    except ImportError:
        log('[airi-standalone] ERROR: pywebview not installed. Run: pip install pywebview')
        # ⚠️ 绝不能在这里"保持进程活着"（0.3.42）。
        # 以前是 `while True: time.sleep(1)`，于是 sys.exit(1) 永远不可达。
        # 而这个分支到达时 HTTP 服务**已经在监听**（前面 ready.set() 过），
        # /ping 照常 200 —— 扩展的 checkStandaloneAlive 只问 /ping，立刻判定
        # "桌宠已启动"并弹出成功提示、开始周期推送。用户侧的实际观感是：
        # 提示说启动了、但一个窗口都没有；再点状态栏还被"已经在运行了"挡回；
        # 那个僵尸进程也永不退出（stdio:'ignore'，唯一线索只有本日志文件）。
        # 直接退出反而正确：进程一走 /ping 就不可达，扩展 8 秒守卫命中
        # "服务器未响应"告警，用户至少知道启动失败了。
        sys.exit(1)
    # WebView2 的后台节流会把"不可见/被遮挡"页面的定时器压到极低频甚至冻结。
    # 桌宠是全透明异形窗口，最容易被 Chromium 的可见性启发式误判成后台页 ——
    # 第十轮实锤：定时器停摆后 region 冻结在气泡动画中途量出的过期形状上，
    # 最新气泡的顶边被永久裁掉一截，8s 自动消失也停摆。这些开关禁掉整类节流
    # （WebView2 加载器在创建环境时读这个环境变量）。
    # 0.3.32：① 改用**合并**而非 setdefault（见 _merge_webview2_args 的注释）；
    # ② 补 CalculateNativeWinOcclusion —— 桌宠是分层（region 裁剪）+ 置顶窗口，
    #    正是 Windows 原生遮挡计算最容易误判成"被完全盖住"的形状；前三个开关
    #    都还在的情况下页面依然在最后一次点击后 ~0.4s 被冻结（心跳证据：点击
    #    那一刻心跳还是新的，23s 后截图时两条 8s TTL 的气泡都没消失），
    #    剩下的嫌疑就落在这条遮挡启发式上。
    os.environ['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = _merge_webview2_args(
        os.environ.get('WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS', ''))
    screen_w, screen_h = get_screen_size()
    # 桌宠大小（0.4.3）：窗口高度随 petSize 同步（100%=480；60%=396；160%=606）。
    win_w, win_h = pet_window_size(settings.get('petSize', PET_SIZE_DEFAULT))
    # get_screen_size() 是物理像素，pywebview 的 create_window(x=,y=) 按
    # 逻辑像素消费（内部乘 DPI scale 转物理）—— 直接传会把坐标放大 scale
    # 倍：150% 缩放 + 2560 主屏时 x=2220 被放到物理 3330，单屏下窗口整个
    # 在屏幕右侧之外；双屏拼接落进第二块屏，所以这个 bug 一直没暴露。
    # 窗口的物理尺寸是 win_w*scale（300x480 逻辑 -> 450x720 物理），
    # 右下角对齐要按物理尺寸算，再除回 scale 转成逻辑像素（v0.3.15）。
    _scale = get_dpi_scale()
    x = int((screen_w - win_w * _scale - 40) / _scale)
    y = int((screen_h - win_h * _scale - 120) / _scale)
    api = WindowAPI()
    _api_ref = api                 # push_message 借此检查 JS 心跳
    api.set_click_handler(_pick_click_line)   # 点角色 -> 取一句台词
    api.set_region_enabled(sil)               # 异形窗口开关（前端也会自己判断一次）
    # 异形窗口必须留痕：这条链路跨 JS -> pywebview 桥 -> ctypes -> Win32 四层，
    # 任何一层断了以前都是静默的（用户只看到"窗口还是个方块"）。
    api.set_region_logger(lambda m: log(f'[airi-region] {m}'))
    # 点击/拖拽同样必须留痕：用户报"点了没反应"时，日志里至少要能看出
    # 是前端没命中（没有 pet_click）还是桥/后端断了。
    api.set_input_logger(lambda m: log(f'[airi-input] {m}'))
    window = webview.create_window(title='deepseek', url=page_url, width=win_w, height=win_h, x=x, y=y, frameless=True, transparent=True, on_top=True, resizable=False, easy_drag=False, js_api=api)
    api.set_window(window)
    if _backend_available:
        from response_generator import pick_corpus
        push_message('chatMessage', pick_corpus('greeting'), 'greeting')
    else:
        push_message('chatMessage', '哼，我上线了。有错误我会骂你的，给我认真写！', 'greeting')
    def _after_window_ready():
        """窗口真正建出来之后才能做的两件事。

        1. 关掉 DWM 的 Mica 背景 —— 不关的话整窗是一块实心色（第三轮）
        2. 压掉/挖掉**宿主 Form 的浅灰底** —— 默认是 WinForms 的
           SystemColors.Control(#F0F0F0)，pywebview 走 transparent 分支时
           忘了给它赋值。它会从窗口 region 的 pad 环里露出来，就是用户报的
           "气泡/名牌周围的块状白"（第五轮）。见 common.fix_window_background()

        Form 是 webview.start() 内部才创建的，所以这里轮询等它出现（最多 20s）。
        这两样都只影响"窗口好不好看"，不是"能不能用" —— 超时只告警、不抛异常。
        """
        deadline = time.time() + 20
        detail = ''
        while time.time() < deadline:
            ok, detail = disable_window_backdrop(window)
            if ok:
                log(f'[airi-dwm] Mica backdrop disabled ({detail})')
                break
            time.sleep(0.25)
        else:
            log(f'[airi-dwm] WARNING: 没能关掉 Mica backdrop（{detail}）')

        # ⚠️ 配置就是"别动底色"时不要再重试（0.3.43）。
        # fix_window_background() 在 win_bg_mode()=='off' 时**必然**返回
        # (False, 'AIRI_WIN_BG=off（不动底色）')，而下面这个循环只认 ok，
        # 于是白白跑满 10 秒（40 × 0.25s），最后再打一条根本不是故障的
        # WARNING（"气泡/名牌周围可能还会有一圈浅色方块"）—— 排障时这条会
        # 把人往 DWM/Form 方向带。
        # 0.3.41 只在 main.py 补了这段短路，standalone（真正的主入口）漏了：
        # 同一个坑的第二个调用点。注意前面那个 Mica 循环已经吃掉了最长 20 秒，
        # 这里再来 10 秒，用户看到的就是"启动快半分钟"。
        if win_bg_mode() == 'off':
            log(f'[airi-winbg] skipped: {win_bg_mode()}（按配置不动底色）')
            return

        bg_deadline = time.time() + 10
        while time.time() < bg_deadline:
            ok, detail = fix_window_background(window)
            if ok:
                log(f'[airi-winbg] Form 底色处理完毕 [{win_bg_mode()}] {detail}')
                return
            time.sleep(0.25)
        log(f'[airi-winbg] WARNING: 没能处理 Form 底色（{detail}）—— '
            '气泡/名牌周围可能还会有一圈浅色方块')

    # ⚠️ 0.4.4：启动尺寸归一化（详见 common.resize_window_to_pet_size）。
    # pywebview 建窗时把 300×480 当**含边框**的窗口尺寸（resizable=False →
    # FormBorderStyle.FixedSingle），随后 frameless 换成 None 时 WinForms 保留
    # 的是客户区 —— 实测真实窗口只有 284×441。不归一的话第一次动「桌宠大小」
    # 会跳一下（284×441 → 公式尺寸），启动时实际右边距/下边距也比公式算的
    # 40/120 各多 16/39 px。锚**左上角**：落点 x/y 本来就是按 pet_window_size()
    # 的 w/h 算的。放独立 daemon 线程 —— window.resize 在窗口 shown 之前会等
    # 事件（最多 20s），不能把 webview.start 堵在它后面。
    def _normalize_initial_size():
        # ⚠️ 0.4.7：与 POST 的窗口同步走同一把 `_pet_resize_lock`，进锁后再读
        # 当前持久化值 —— 窗口刚 shown 时用户若已经开始拖「桌宠大小」，这个
        # 启动归一化不能拿着旧的 _pct 把新尺寸改回去。
        with _pet_resize_lock:
            with settings_lock:
                _pct = settings.get('petSize', PET_SIZE_DEFAULT)
            ok_n, detail_n = apply_pet_window_size(_pct, keep_corner=False)
        log('[airi-window] initial size %d%%: ok=%s (%s)'
            % (_pct, ok_n, detail_n))

    threading.Thread(target=_normalize_initial_size, daemon=True).start()
    log('[airi-standalone] Desktop pet starting...')
    try:
        webview.start(_after_window_ready, debug=False)
    except Exception:
        # 窗口起不来是最容易被 stdio:'ignore' 吃掉的一类失败 —— 必须留痕
        import traceback
        log('[airi-standalone] ERROR: webview.start() failed:')
        for _tln in traceback.format_exc().splitlines():
            log('    ' + _tln)
        raise

if __name__ == '__main__':
    # ⚠️ 端口守卫必须在 _init_log() **之前**（0.3.39）：_init_log 是以 'w'
    # 打开日志的（"每次启动重写，不会无限增长"）。而"已有实例在跑"这件事
    # 要等 main() 里 start_server 绑定失败才看得出来 —— 于是第二个进程
    # 先把正在运行的那个实例的全部排障记录清空，再写一行 "already running"
    # 退出。用户报障时打开日志只剩一句"已退出"，真正的现场已经被抹掉了。
    # 而且它此后继续 append 到这个被截断的文件里，两个进程的记录混在一起。
    # 真实例：点两次状态栏按钮 / 扩展重复拉起 / 双击 launch.bat。
    _port = resolve_port()
    if _ping_ok(_port):
        # 注意：这里**故意不截断日志**，也不往里写 —— 那份日志属于还在跑
        # 的那个进程。
        sys.exit(0)
    _init_log()
    log('[airi-standalone] --- boot ---')
    # 把"这一轮用的是哪个检测周期"写进日志头：用户改了周期之后，排查
    # "为什么桌宠变得这么爱说话"只需要看这一行。
    log('[airi-settings] detect interval = %ds (min=%d max=%d, file=%s)'
        % (settings['detectIntervalSec'], DETECT_MIN_SEC, DETECT_MAX_SEC,
           SETTINGS_PATH))
    log('[airi-settings] pet size = %d%% (min=%d max=%d)'
        % (settings.get('petSize', PET_SIZE_DEFAULT), PET_SIZE_MIN, PET_SIZE_MAX))
    if corpus is not None:
        # 语料模块的内部日志（读盘失败/丢弃了多少条）接到这份排障日志上。
        # 用户改了语料说"怎么没生效"时，答案就在这几行里。
        corpus.set_log_hook(log)
        # 启动就确保文件存在（存在则什么都不做）。放在这里而不是"等用户点
        # 菜单才生成"：这样用户直接去 ~/.dsh/pets/ 就能找到它改；
        # 用户把文件删了想"恢复出厂"，下次启动也会自动长回来。
        corpus.ensure_corpus_file()
        _cs = corpus.corpus_status()
        log('[airi-corpus] file=%s exists=%s scenes(user)=%d clicks(user)=%d '
            'dropped=%d%s'
            % (_cs['path'], _cs['exists'], _cs['scenes_from_user'],
               _cs['clicks_from_user'], _cs['dropped'],
               (' error=%s' % _cs['error']) if _cs['error'] else ''))
    main(_port)
