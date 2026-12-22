#!/usr/bin/env python3
# 剪映专业版 macOS 快速逐槽替换（2026-12-23 实测通道）
#
# 流程(每槽): 左键点时间线条带槽位(选中片段) -> SysEvents ⌘⇧Y(替换片段快捷键,原生面板)
#   -> ⌘⇧G 前往 -> AX set-value 素材绝对路径 -> Return(前往并选中文件)
#   -> 等“导入”成为默认按钮后 Return(导入) -> 等面板关闭 -> 等替换确认弹窗(小区域青色检测)
#   -> SysEvents Return(默认按钮=替换片段;“复用原视频效果”默认勾选) -> 青色消失=完成
#
# 关键点(macOS 专用):
#  - 右键菜单是 CEF 自绘、AX 不稳定 -> 不用菜单，用 ⌘⇧Y。
#  - 文件面板是原生 NSOpenPanel -> set-value + Return 即可选中文件；再按 Return 触发默认按钮(导入)。
#  - 替换确认弹窗是 CEF 自绘、AX 不可见 -> 用 screencapture -R 小区域青色像素检测，Return 确认。
#  - 组合键用 System Events keystroke（本环境 CGEvent 合成组合键不能可靠到达 CEF）。
#  - AX 快照(get-app-state)在大媒体库下会变慢/截断 -> 面板/按钮判断只用于降级诊断，主链用 Return 链 + 区域检测。
#
# 用法:
#   mac_fast_replace.py PID SLOT_X0 SLOT_DX STRIP_Y IMG1 [IMG2 ...]
#   SLOT_X0=第1个目标槽中心x(pt), SLOT_DX=槽宽pt(按当前缩放标定), STRIP_Y=图片轨道条带中心y(pt), IMG*=绝对路径(按槽序)
#   输出: 每槽一行 JSON(状态+分段耗时), 便于断点接续。
import subprocess, json, re, sys, time

PID = sys.argv[1]
X0, DX, Y = float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
IMGS = sys.argv[5:]
PROC = '剪映专业版'
CYAN_REGION = '1150,740,240,80'   # 完成页/确认弹窗默认按钮区(pt),按当前编辑器窗口标定

def sh(c): return subprocess.run(c, capture_output=True, text=True).stdout
def orca(*a):
    try: return json.loads(sh(['orca', 'computer', *a, '--json']))
    except Exception: return {'ok': False}
def se(script):
    return sh(['osascript', '-e', f'tell application "System Events" to tell process "{PROC}" to {script}'])
def tree():
    d = orca('get-app-state', '--app', f'pid:{PID}', '--json', '--no-screenshot')
    return d['result']['snapshot']['treeText'] if d.get('ok') else ''
def click(x, y):
    sh(['osascript', '-l', 'JavaScript', '-e',
        'ObjC.import("CoreGraphics");ObjC.import("Foundation");function s(t){var d=new Date();while((new Date()-d)<t){};}'
        f'var p=$.CGPointMake({x},{y});'
        '$.CGEventPost(1,$.CGEventCreateMouseEvent(null,5,p,0));s(150);'
        '$.CGEventPost(1,$.CGEventCreateMouseEvent(null,1,p,0));s(120);'
        '$.CGEventPost(1,$.CGEventCreateMouseEvent(null,2,p,0));"ok"'])

def cyan():
    sh(['screencapture', '-x', '-R', CYAN_REGION, '-o', '/tmp/mfr_reg.png'])
    from PIL import Image
    try: im = Image.open('/tmp/mfr_reg.png').convert('RGB')
    except Exception: return 0
    px = im.load(); n = 0
    for yy in range(0, im.height, 3):
        for xx in range(0, im.width, 3):
            r, g, b = px[xx, yy]
            if g > 150 and b > 150 and r < 120: n += 1
    return n

def reset():
    sh(['osascript', '-e', f'tell application "System Events" to tell process "{PROC}"\nkey code 53\ndelay 0.4\nkey code 53\nend tell'])
    time.sleep(0.8)

def main_win():
    d = orca('list-windows', '--app', f'pid:{PID}')
    for w in d.get('result', {}).get('windows', []):
        if w['width'] > 1500: return str(w['id'])
    return None

def panel_open(t): return 'sheet 打开' in t or '请选择媒体资源' in t

def replace_one(win, x, img):
    t0 = time.time(); ev = []
    def mark(n): ev.append((n, round(time.time() - t0, 2)))
    def fail(r): reset(); return ('FAIL ' + r, ev)

    click(x, Y); mark('click')
    se('keystroke "y" using {command down, shift down}'); mark('opt-replace')

    # 等原生面板 + 前往字段
    fidx = None; sent_g = False
    for i in range(8):
        t = tree()
        if panel_open(t):
            m = re.search(r'focused UI element is (\d+) text field', t)
            if m: fidx = m.group(1); break
            if not sent_g:
                se('keystroke "g" using {command down, shift down}'); sent_g = True
        time.sleep(0.4)
    if fidx is None: return fail('no-goto-field')
    mark('panel')

    sv = orca('set-value', '--app', f'pid:{PID}', '--window-id', win, '--element-index', fidx, '--value', img, '--json')
    if not sv.get('ok'): return fail('set-value')
    mark('setvalue')

    se('key code 36'); mark('goto-return')          # 前往 -> 选中文件
    time.sleep(1.0)
    se('key code 36'); mark('import-return')        # 默认按钮 = 导入
    for i in range(10):                              # 等面板关闭后才发确认键
        time.sleep(0.6)
        if not panel_open(tree()): break
    else:
        return fail('panel-stuck')
    mark('panel-closed')

    for i in range(20):                              # 等替换确认弹窗
        if cyan() > 30: break
        time.sleep(0.4)
    else:
        return fail('no-dialog')
    mark('dialog')
    se('key code 36'); mark('confirm')               # 默认按钮 = 替换片段
    for i in range(12):
        time.sleep(0.5)
        if cyan() < 30: mark('gone'); return ('DONE', ev)
    return ('WARN dialog-still', ev)

if __name__ == '__main__':
    win = main_win()
    if not win: sys.exit('no editor window')
    ok = 0
    for i, img in enumerate(IMGS):
        st, ev = replace_one(win, X0 + DX * i, img)
        if st == 'DONE': ok += 1
        print(json.dumps({'slot_x': round(X0 + DX * i, 1), 'img': img.split('/')[-1],
                          'status': st, 'events': ev}, ensure_ascii=False), flush=True)
    print(f'SUMMARY {ok}/{len(IMGS)}')
