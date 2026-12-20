"""
main.py - Airi 桌面宠物入口（pywebview 窗口）

通过 SSE 连接到 Airi 桌宠服务器（standalone.py，v0.2 起扩展内不再内置
HTTP 服务器），接收消息并显示为可拖动的透明无边框桌面窗口。

【运行方式】
  python main.py --port <PORT>

  PORT: Airi 桌宠服务器端口（standalone.py，默认 19876）

【依赖】
  pip install pywebview
"""

import sys
import argparse
import threading

from common import (get_screen_size, get_dpi_scale, WindowAPI, load_html, start_asset_server,
                    disable_window_backdrop, fix_window_background, win_bg_mode,
                    find_character_image, PET_SIZE_DEFAULT, pet_window_size,
                    resize_window_to_pet_size)
import live2d_assets


def main():
    parser = argparse.ArgumentParser(description='deepseek Desktop Pet')
    parser.add_argument('--port', type=int, required=True,
                        help='VS Code extension HTTP server port')
    args = parser.parse_args()
    port = args.port

    try:
        import webview
    except ImportError:
        print("[airi-desktop] pywebview not installed. Run: pip install pywebview")
        sys.exit(1)

    l2d_ok, l2d_detail = live2d_assets.check_assets()
    for ln in l2d_detail:
        print(f'[airi-live2d] {ln}')
    print(f'[airi-live2d] live2d {"ENABLED" if l2d_ok else "disabled (image fallback)"}')

    # 真透明分两件事：画面靠关掉 DWM 的 Mica 背景（系统深色模式下 pywebview 会装），
    # 鼠标点穿靠 SetWindowRgn。详见 common.py 里的长注释。
    sil = live2d_assets.silhouette_enabled()
    print(f'[airi-live2d] silhouette {"ON" if sil else "OFF"}')
    card = live2d_assets.card_mode()
    print(f'[airi-live2d] character card {card}')

    # 检测周期的**权威值**在 standalone 的设置文件里（右键菜单改的就是它），
    # 这里只用于菜单首帧渲染。以前这个旧入口没传 detect_sec，于是首帧菜单
    # 永远显示 load_html 的默认 30 —— 用户把周期设成 5 秒，右键打开的菜单却
    # 写着 30，要等菜单打开后 GET /settings 复核才被纠正（0.3.49）。
    #
    # 用 kwargs 而不是直接写 `detect_sec=30` 兜底：默认值只该有一个出处
    # （load_html 的签名）。import 失败就不传，让那个默认生效。
    # 桌宠大小（0.4.3）：与检测周期一样，权威值在 standalone 的设置文件里，
    # 这里顺手读出来注入首帧 + 算窗口高度。
    detect_kwargs = {}
    pet_size = PET_SIZE_DEFAULT
    try:
        from standalone import load_settings
        detect_kwargs['detect_sec'] = load_settings()['detectIntervalSec']
        # 桌宠大小（0.4.3）：同一个设置文件里的 petSize，读不到就用默认 100
        pet_size = load_settings().get('petSize', PET_SIZE_DEFAULT)
        detect_kwargs['pet_size'] = pet_size
    except Exception as exc:  # 读不到设置不该让窗口起不来
        print(f'[airi-desktop] WARNING: settings unavailable, using default: {exc!r}')

    html = load_html(port, find_character_image(), live2d=l2d_ok,
                     silhouette=sil, card=card, **detect_kwargs)
    if not html:
        print('[airi-desktop] ERROR: cannot load ui.html, exit.')
        sys.exit(1)
    page_url, _asset_port = start_asset_server(html)
    if page_url is None:
        print('[airi-desktop] ERROR: cannot start asset server, exit.')
        sys.exit(1)

    screen_w, screen_h = get_screen_size()

    # 桌宠大小（0.4.3）：高度随 petSize 同步（与 standalone.py 同一公式）
    win_w, win_h = pet_window_size(pet_size)
    # ⚠️ 高度必须与 standalone.py 一致（0.3.47）。这里原来写的是 450，而
    # common.move_window 的钳制兜底默认值按 480 写（注释还特意说"两处不
    # 一致会让钳制边界差 30px"）—— standalone 也是 480，只有这个旧入口没跟上。
    # 正常情况下窗口属性读得到，差别只在"属性取不到时按 480 兜底"这条路上
    # 显形：那 30px 会让窗口能被多拖出屏幕 30px。
    # 顺带：custom 立绘（AIRI_CHARACTER_IMAGE / assets/character.*）也必须
    # 传进去 —— 只调 load_html(port, ...) 而不给 char_img，这条 documented
    # 的功能在这个入口上是**静默失效**的（页面退化成 CSS 角色，一句提示都没有）。
    # 物理像素 -> 逻辑像素换算（窗口物理尺寸是 win_w*scale，详见 standalone.py）
    _scale = get_dpi_scale()
    x = int((screen_w - win_w * _scale - 40) / _scale)
    y = int((screen_h - win_h * _scale - 120) / _scale)

    api = WindowAPI()
    # 点击互动只在 standalone.py（当前入口）接线；这里是旧入口，保持最小改动
    api.set_region_enabled(sil)
    # 但"点击/拖拽到底走到哪一层"必须留痕：这里没接 click handler，
    # 留痕能让"点了没反应"一眼看出是前端没命中还是本入口没接线。
    api.set_input_logger(lambda m: print(f'[airi-input] {m}', flush=True))

    window = webview.create_window(
        title='deepseek',
        url=page_url,
        width=win_w,
        height=win_h,
        x=x,
        y=y,
        frameless=True,
        transparent=True,
        on_top=True,
        resizable=False,
        easy_drag=False,
        js_api=api,
    )

    api.set_window(window)

    def _after_window_ready():
        """窗口建出来后：关 Mica 背景 + 处理宿主 Form 的浅灰底。

        后者不处理的话，窗口 region 的 pad 环里会露出一圈 #F0F0F0 —— 就是
        气泡/名牌周围那几块"白色方块"。见 common.fix_window_background()。
        """
        import time
        deadline = time.time() + 20
        while time.time() < deadline:
            ok, detail = disable_window_backdrop(window)
            if ok:
                print(f'[airi-dwm] Mica backdrop disabled ({detail})')
                break
            time.sleep(0.25)
        else:
            print('[airi-dwm] WARNING: 没能关掉 Mica backdrop')

        # ⚠️ 配置就是"别动底色"时不要再重试（0.3.41）：fix_window_background()
        # 在 win_bg_mode()=='off' 时**必然**返回 (False, 'AIRI_WIN_BG=off
        # （不动底色）')，而这个循环只认 ok，于是白白把 10 秒（40 × 0.25s）
        # 跑满，最后还打出一条并不是故障的 WARNING —— 用户被误导，启动也
        # 平白多花 10 秒（前面还有 20 秒的 Mica 循环）。
        if win_bg_mode() == 'off':
            print(f'[airi-winbg] skipped: {win_bg_mode()}（按配置不动底色）')
            return

        bg_deadline = time.time() + 10
        while time.time() < bg_deadline:
            ok, detail = fix_window_background(window)
            if ok:
                print(f'[airi-winbg] Form 底色处理完毕 [{win_bg_mode()}] {detail}')
                return
            time.sleep(0.25)
        print(f'[airi-winbg] WARNING: 没能处理 Form 底色（{detail}）')

    # 0.4.4：启动尺寸归一化（保持左上角）—— pywebview frameless 后真实窗口是
    # 284×441 而不是 300×480，详见 common.resize_window_to_pet_size。独立线程：
    # window.resize 在 shown 之前会等事件，不能挡住 webview.start。
    def _normalize_initial_size():
        ok_n, detail_n = resize_window_to_pet_size(window, pet_size,
                                                  keep_corner=False)
        print(f'[airi-window] initial size {pet_size}%: ok={ok_n} ({detail_n})')

    threading.Thread(target=_normalize_initial_size, daemon=True).start()
    webview.start(_after_window_ready, debug=False)


if __name__ == '__main__':
    main()
