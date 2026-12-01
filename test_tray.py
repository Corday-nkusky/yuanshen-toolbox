"""托盘图标 / 关闭窗口行为 / 元扫雷启动后自动最小化的回归。

跑法：python test_tray.py —— 全过退出码 0，否则 1。
通知区域会短暂出现托盘图标（共约 2 秒）；不会启动真实元扫雷（进程探测打桩）。
依赖本机录像目录（%APPDATA%\\Metasweeper3.3.4\\replay），找不到就跳过界面部分。
"""

import json
import os
import time

import uitest  # 后台跑界面：窗口对用户透明，见 app.py 里 MS_PB_QUIET
import app as A
import paths
import tray

REPLAY = os.path.join(os.environ.get("APPDATA", ""), "Metasweeper3.3.4", "replay")
checks = []


def check(label, ok):
    checks.append((label, bool(ok)))
    print("%s %s" % ("OK  " if ok else "FAIL", label))


def pump(win, cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        win.update()
        if cond():
            return True
        time.sleep(0.03)
    return False


def wait_tray(cond, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def pills_of(widget):
    out = []
    for c in widget.winfo_children():
        if isinstance(c, A.Pill):
            out.append(c)
        out += pills_of(c)
    return out


def restore_config(saved):
    """测试改过的两个键还原：原来没有的键要整个删掉，别留 false。"""
    data = A.load_config()
    for k, v in saved.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    with open(paths.config_path(), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def main():
    # ---------------------------------------------------- 托盘模块本身
    ev = []
    ti = tray.TrayIcon("YuanshenToolbox 测试", A.icon_path() or "",
                       lambda: ev.append("show"), lambda: ev.append("quit"))
    check("托盘消息窗口建出来了", ti.alive)
    check("图标挂上（Shell_NotifyIcon 成功）", ti.show() and ti._added)
    ti.hide()
    check("图标能摘掉", wait_tray(lambda: not ti._added))
    check("能再挂回来（反复显隐）", ti.show() and ti._added)
    # 摘完立刻再挂：DEL 可能还没处理，show 不能按旧状态走捷径，否则图标会丢
    ti.hide()
    immediate = ti.show()
    check("hide 后立刻 show 也挂得上（请求不串序）",
          immediate and ti._added and wait_tray(lambda: ti._added))
    ti.destroy()
    check("销毁后线程退出、窗口句柄清空", not ti.alive and ti._hwnd == 0)
    check("销毁后 show 返回 False（不会假装挂上）", ti.show() is False)

    if not os.path.isdir(REPLAY):
        print("跳过界面部分：找不到录像目录 %s" % REPLAY)
        return finish()

    saved = {k: A.load_config().get(k)
             for k in ("close_to_tray", "ms_tray_after_launch")}
    # 不扫盘、不联网、不真启动：只验窗口行为
    A.App.start_scan = lambda self, auto=False: None
    A.App._restore_session = lambda self: None
    A.App._lsf_start = lambda self: None
    win = A.App(REPLAY)
    win._ms_probe = lambda: (True, "")          # 当作元扫雷正在跑
    win.update()

    # ---------------------------------------------------- 启动后自动最小化
    check("一开始不收窗口、也没有托盘图标",
          win.state() == "normal" and win._tray is None)
    win._ms_tray_after_launch = True
    win._ms_running = False
    win._ms_launch_at = time.time()             # 模拟横幅按钮刚拉起
    win._poll_ms()
    win.update()
    check("按钮/自动启动拉起、确认运行后收进托盘",
          win._hidden_to_tray and win.state() == "withdrawn"
          and win._tray is not None and win._tray._added)

    win._show_from_tray()
    win.update()
    check("从托盘恢复窗口", not win._hidden_to_tray and win.state() == "normal")

    # 播放录像（open_replay → mslaunch.open_file）不走 launch_game，不记
    # _ms_launch_at；进程确认起来也不能把用户的窗口收走。
    win._ms_running = False
    win._ms_launch_at = 0.0
    win._poll_ms()
    win.update()
    check("播放录像打开的元扫雷不触发最小化",
          not win._hidden_to_tray and win.state() == "normal")

    # ---------------------------------------------------- 点 X 的行为
    win.set_close_to_tray(True)
    win._on_close_window()
    win.update()
    check("X = 收进托盘（窗口藏起、图标挂上、不退出）",
          win._hidden_to_tray and win.state() == "withdrawn"
          and win._tray._added and not win._quitting)
    win._q.put(("tray_show", None))             # 托盘线程左键点击走的就是这条路
    pump(win, lambda: not win._hidden_to_tray)
    check("托盘点击经队列恢复窗口", not win._hidden_to_tray
          and win.state() == "normal")
    check("恢复后图标摘掉", wait_tray(lambda: not win._tray._added))

    # 托盘挂不上时不能把窗口藏起来（否则用户没有入口）
    real_ensure = win._ensure_tray
    win._ensure_tray = lambda: None
    win.set_close_to_tray(True)
    hidden = win._hide_to_tray()
    win.update()
    check("托盘不可用时保持窗口显示", hidden is False
          and not win._hidden_to_tray and win.state() == "normal")
    win._on_close_window()
    check("托盘不可用时点 X 也保留主窗口",
          not win._quitting and win.state() == "normal")
    win._ensure_tray = real_ensure

    # close_to_tray 关着时点 X = 退出（不真销毁，看它有没有走退出分支）
    calls = []
    real_quit = win._real_quit
    win._real_quit = lambda: calls.append(1)
    win.set_close_to_tray(False)
    win._on_close_window()
    check("X = 直接退出（设置关闭时）", calls == [1] and not win._hidden_to_tray)
    win._real_quit = real_quit

    # ---------------------------------------------------- 设置弹窗
    win.set_ms_tray_after_launch(False)         # 复位：前面的最小化测试只改了内存
    win.open_settings()
    dlg = win._settings_dlg
    dlg.update_idletasks()
    dlg.update()
    labels = {p._text: p for p in pills_of(dlg)}
    check("设置里有「直接退出程序 / 最小化到托盘」两个药丸",
          "直接退出程序" in labels and "最小化到托盘" in labels)
    labels["最小化到托盘"]._on_click()
    win.update()
    check("选「最小化到托盘」立即生效并落盘",
          win._close_to_tray is True
          and A.load_config().get("close_to_tray") is True
          and labels["最小化到托盘"]._sel
          and not labels["直接退出程序"]._sel)
    labels["直接退出程序"]._on_click()
    win.update()
    check("选「直接退出程序」立即生效并落盘",
          win._close_to_tray is False
          and A.load_config().get("close_to_tray") is False)
    check("勾选框初始跟随当前值",
          dlg.var_ms_tray.get() is bool(win._ms_tray_after_launch))
    dlg.chk_ms_tray.invoke()
    win.update()
    check("勾「元扫雷启动后自动最小化」落盘",
          win._ms_tray_after_launch is True
          and A.load_config().get("ms_tray_after_launch") is True)
    dlg.chk_ms_tray.invoke()
    win.update()
    check("取消勾选也落盘", win._ms_tray_after_launch is False
          and A.load_config().get("ms_tray_after_launch") is False)
    dlg.close()

    # ---------------------------------------------------- 托盘菜单「退出」
    win._q.put(("tray_quit", None))
    win._poll()
    check("托盘菜单「退出」：摘图标并销毁窗口",
          win._quitting and win._tray is None)

    restore_config(saved)
    return finish()


def finish():
    bad = [c for c in checks if not c[1]]
    print("\n%d 项检查，%d 项失败" % (len(checks), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
