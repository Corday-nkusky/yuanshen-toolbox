"""系统托盘图标（Windows），不依赖第三方库。

Tk 自己没有托盘。这里用 Shell_NotifyIconW 挂一个图标，配一个隐藏的顶层窗口
接收它的消息：左键单击（或双击）把主窗口叫回来，右键弹菜单「显示工具箱 /
退出」。窗口、图标和菜单都跑在一条专门的线程上，有自己的消息循环；回调也
发生在那个线程里 —— 调用方负责转回 Tk 线程（工具箱里走 _q 队列）。

图标只在「窗口收进托盘」期间显示：``show()`` 挂上，``hide()`` 摘掉，平时
通知区域是干净的。explorer 重启（TaskbarCreated 广播）会自己补挂；用普通
隐藏窗口而不是 message-only 窗口，就是为了能收到这个广播。
"""

import ctypes
import os
import threading
from ctypes import wintypes as _w

_WM_APP = 0x8000
WM_TRAY_ADD = _WM_APP + 1      # 挂图标（Tk 线程 Post 过来）
WM_TRAY_DEL = _WM_APP + 2      # 摘图标
WM_TRAY_QUIT = _WM_APP + 3     # 收摊退出
WM_TRAY_CB = _WM_APP + 4       # 图标本身的事件回传

_WM_CLOSE = 0x0010
_WM_DESTROY = 0x0002
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONUP = 0x0205

_NIM_ADD = 0
_NIM_DELETE = 2
_NIF_MESSAGE = 0x1
_NIF_ICON = 0x2
_NIF_TIP = 0x4

_MF_STRING = 0x0
_MF_SEPARATOR = 0x800
_TPM_RETURNCMD = 0x100
_TPM_RIGHTBUTTON = 0x2
_TPM_NONOTIFY = 0x80

_ID_SHOW = 1
_ID_QUIT = 2

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, _w.HWND, _w.UINT, _w.WPARAM, _w.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", _w.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", _w.HINSTANCE),
        ("hIcon", _w.HICON),
        ("hCursor", _w.HANDLE),
        ("hbrBackground", _w.HBRUSH),
        ("lpszMenuName", _w.LPCWSTR),
        ("lpszClassName", _w.LPCWSTR),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", _w.DWORD),
        ("hWnd", _w.HWND),
        ("uID", _w.UINT),
        ("uFlags", _w.UINT),
        ("uCallbackMessage", _w.UINT),
        ("hIcon", _w.HICON),
        ("szTip", _w.WCHAR * 128),
        ("dwState", _w.DWORD),
        ("dwStateMask", _w.DWORD),
        ("szInfo", _w.WCHAR * 256),
        ("uVersion", _w.UINT),
        ("szInfoTitle", _w.WCHAR * 64),
        ("dwInfoFlags", _w.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", _w.HICON),
    ]


_USER32 = None
_KERNEL32 = None
_SHELL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    k = ctypes.windll.kernel32
    k.GetModuleHandleW.argtypes = [_w.LPCWSTR]
    k.GetModuleHandleW.restype = _w.HMODULE
    _KERNEL32 = k
    return k


def _user32():
    """声明过参数类型的 user32。

    句柄在 64 位下是 8 字节，ctypes 默认按 C int 传会把高位截掉；
    只声明本模块用到的函数，不去动别的模块也用的那几个（GetForegroundWindow 等）。
    """
    global _USER32
    if _USER32 is not None:
        return _USER32
    u = ctypes.windll.user32
    u.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    u.RegisterClassW.restype = _w.ATOM
    u.UnregisterClassW.argtypes = [_w.LPCWSTR, _w.HINSTANCE]
    u.UnregisterClassW.restype = _w.BOOL
    u.CreateWindowExW.argtypes = [
        _w.DWORD, _w.LPCWSTR, _w.LPCWSTR, _w.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        _w.HWND, _w.HMENU, _w.HINSTANCE, _w.LPVOID]
    u.CreateWindowExW.restype = _w.HWND
    u.DefWindowProcW.argtypes = [_w.HWND, _w.UINT, _w.WPARAM, _w.LPARAM]
    u.DefWindowProcW.restype = _LRESULT
    u.DestroyWindow.argtypes = [_w.HWND]
    u.DestroyWindow.restype = _w.BOOL
    u.PostMessageW.argtypes = [_w.HWND, _w.UINT, _w.WPARAM, _w.LPARAM]
    u.PostMessageW.restype = _w.BOOL
    u.PostQuitMessage.argtypes = [ctypes.c_int]
    u.GetMessageW.argtypes = [ctypes.POINTER(_w.MSG), _w.HWND, _w.UINT, _w.UINT]
    u.GetMessageW.restype = ctypes.c_int
    u.TranslateMessage.argtypes = [ctypes.POINTER(_w.MSG)]
    u.DispatchMessageW.argtypes = [ctypes.POINTER(_w.MSG)]
    u.DispatchMessageW.restype = _LRESULT
    u.RegisterWindowMessageW.argtypes = [_w.LPCWSTR]
    u.RegisterWindowMessageW.restype = _w.UINT
    u.LoadImageW.argtypes = [_w.HINSTANCE, _w.LPCWSTR, _w.UINT,
                             ctypes.c_int, ctypes.c_int, _w.UINT]
    u.LoadImageW.restype = _w.HANDLE
    u.LoadIconW.argtypes = [_w.HINSTANCE, ctypes.c_void_p]
    u.LoadIconW.restype = _w.HICON
    u.DestroyIcon.argtypes = [_w.HICON]
    u.DestroyIcon.restype = _w.BOOL
    u.GetSystemMetrics.argtypes = [ctypes.c_int]
    u.GetSystemMetrics.restype = ctypes.c_int
    u.CreatePopupMenu.restype = _w.HMENU
    u.AppendMenuW.argtypes = [_w.HMENU, _w.UINT, ctypes.c_size_t, _w.LPCWSTR]
    u.AppendMenuW.restype = _w.BOOL
    u.SetMenuDefaultItem.argtypes = [_w.HMENU, _w.UINT, _w.UINT]
    u.SetMenuDefaultItem.restype = _w.BOOL
    u.TrackPopupMenu.argtypes = [_w.HMENU, _w.UINT, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, _w.HWND, _w.LPVOID]
    u.TrackPopupMenu.restype = ctypes.c_int
    u.DestroyMenu.argtypes = [_w.HMENU]
    u.DestroyMenu.restype = _w.BOOL
    u.SetForegroundWindow.argtypes = [_w.HWND]
    u.SetForegroundWindow.restype = _w.BOOL
    u.GetCursorPos.argtypes = [ctypes.POINTER(_w.POINT)]
    u.GetCursorPos.restype = _w.BOOL
    _USER32 = u
    return u


def _shell32():
    global _SHELL32
    if _SHELL32 is not None:
        return _SHELL32
    s = ctypes.windll.shell32
    s.Shell_NotifyIconW.argtypes = [_w.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
    s.Shell_NotifyIconW.restype = _w.BOOL
    _SHELL32 = s
    return s


class TrayIcon:
    """一个托盘图标。``show()`` 挂上、``hide()`` 摘掉，可反复来回。

    on_show / on_quit 在托盘线程里被调用，调用方自己负责转回 Tk 线程。
    """

    _CLASS = "YuanshenToolboxTray"

    def __init__(self, tip, icon_path="", on_show=None, on_quit=None):
        self._tip = (tip or "YuanshenToolbox")[:127]
        self._icon_path = icon_path or ""
        self._on_show = on_show
        self._on_quit = on_quit
        self._hwnd = 0
        self._hicon = 0
        self._want = False         # 想不想让图标显示（explorer 重启后据此补挂）
        self._added = False
        self._add_evt = None
        self._add_ok = False
        self._taskbar_created = 0
        # 回调对象必须留引用：WNDPROC 被 GC 掉之后再收到消息就崩了
        self._wndproc = _WNDPROC(self._proc)
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tray-icon",
                                        daemon=True)
        self._thread.start()
        self._ready.wait(3.0)

    # ------------------------------------------------------------ Tk 线程
    def show(self):
        """把图标挂到通知区域；失败（没有窗口 / Shell 拒绝）返回 False。

        总是把 ADD 排进托盘线程的队列，不按 ``_added`` 走捷径：刚 hide() 过
        的时候 DEL 可能还没处理，捷径会让两个请求的先后颠倒，图标就丢了。
        """
        if not self._hwnd:
            return False
        self._add_evt = threading.Event()
        self._add_ok = False
        self._want = True
        if not self._post(WM_TRAY_ADD):
            self._want = False
            return False
        self._add_evt.wait(2.0)
        return self._add_ok

    def hide(self):
        self._want = False
        self._post(WM_TRAY_DEL)

    def destroy(self):
        """摘图标、关掉消息窗口、等线程退出。可重复调用。"""
        hwnd = self._hwnd
        self._want = False
        if hwnd:
            self._post(WM_TRAY_QUIT)
            self._thread.join(1.5)
        elif self._thread.is_alive():
            self._thread.join(0.2)

    @property
    def alive(self):
        return bool(self._hwnd) and self._thread.is_alive()

    def _post(self, msg):
        if not self._hwnd:
            return False
        try:
            return bool(_user32().PostMessageW(self._hwnd, msg, 0, 0))
        except Exception:
            return False

    # ------------------------------------------------------------ 托盘线程
    def _run(self):
        u = _user32()
        try:
            hinst = _kernel32().GetModuleHandleW(None)
            cls = _WNDCLASSW()
            cls.lpfnWndProc = self._wndproc
            cls.hInstance = hinst
            cls.lpszClassName = self._CLASS
            u.RegisterClassW(ctypes.byref(cls))
            # 普通（不显示）的顶层窗口：TaskbarCreated 这类广播只发给顶层窗口
            hwnd = u.CreateWindowExW(0, self._CLASS, self._tip, 0,
                                     0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = int(hwnd)
            self._taskbar_created = u.RegisterWindowMessageW("TaskbarCreated")
        except Exception:
            return
        finally:
            self._ready.set()
        msg = _w.MSG()
        try:
            while True:
                ret = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._added = False
            if self._hicon:                     # 图标句柄随线程一起清掉
                try:
                    u.DestroyIcon(self._hicon)
                except Exception:
                    pass
                self._hicon = 0
            try:
                u.UnregisterClassW(self._CLASS, hinst)
            except Exception:
                pass
            self._hwnd = 0

    # ------------------------------------------------------------ 窗口过程
    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY_ADD:
                self._add()
                return 0
            if msg == WM_TRAY_DEL:
                self._remove()
                return 0
            if msg == WM_TRAY_QUIT:
                self._remove()
                _user32().DestroyWindow(hwnd)
                return 0
            if msg == WM_TRAY_CB:
                ev = int(lparam) & 0xFFFF
                if ev in (_WM_LBUTTONUP, _WM_LBUTTONDBLCLK):
                    self._emit(self._on_show)
                elif ev == _WM_RBUTTONUP:
                    self._menu(hwnd)
                return 0
            if self._taskbar_created and msg == self._taskbar_created:
                # explorer 换了新实例：旧图标已经没了，按用户意愿重挂
                self._added = False
                if self._want:
                    self._add()
                return 0
            if msg == _WM_CLOSE:
                _user32().DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                _user32().PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return _user32().DefWindowProcW(hwnd, msg, wparam, lparam)

    def _add(self):
        ok = False
        try:
            u = _user32()
            if self._added or not self._hwnd:
                ok = self._added
                return
            if not self._hicon:
                self._hicon = self._load_icon()
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
            nid.uCallbackMessage = WM_TRAY_CB
            nid.hIcon = self._hicon
            nid.szTip = self._tip
            ok = bool(_shell32().Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)))
            self._added = ok
        except Exception:
            ok = False
        finally:
            self._add_ok = ok
            if self._add_evt is not None:
                self._add_evt.set()

    def _remove(self):
        if not self._added or not self._hwnd:
            return
        try:
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            _shell32().Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
        self._added = False

    def _load_icon(self):
        u = _user32()
        if self._icon_path and os.path.isfile(self._icon_path):
            # 托盘按系统小图标尺寸画，按实际像素 LoadImage 才是 1:1，不会糊
            cx = u.GetSystemMetrics(49)      # SM_CXSMICON
            cy = u.GetSystemMetrics(50)      # SM_CYSMICON
            h = u.LoadImageW(None, self._icon_path, 1, cx, cy, 0x10)
            #                              IMAGE_ICON     | LR_LOADFROMFILE
            if h:
                return h
        return u.LoadIconW(None, ctypes.c_void_p(32512))   # IDI_APPLICATION

    def _menu(self, hwnd):
        u = _user32()
        menu = u.CreatePopupMenu()
        if not menu:
            return
        try:
            u.AppendMenuW(menu, _MF_STRING, _ID_SHOW, "显示工具箱")
            u.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
            u.AppendMenuW(menu, _MF_STRING, _ID_QUIT, "退出")
            u.SetMenuDefaultItem(menu, _ID_SHOW, 0)
            pt = _w.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            # 不先抢前台的话，点菜单外面菜单不消失（微软文档里的老坑）
            u.SetForegroundWindow(hwnd)
            cmd = u.TrackPopupMenu(
                menu, _TPM_RETURNCMD | _TPM_RIGHTBUTTON | _TPM_NONOTIFY,
                pt.x, pt.y, 0, hwnd, None)
            u.PostMessageW(hwnd, 0, 0, 0)      # WM_NULL，规范要求的收尾
            if cmd == _ID_SHOW:
                self._emit(self._on_show)
            elif cmd == _ID_QUIT:
                self._emit(self._on_quit)
        finally:
            u.DestroyMenu(menu)

    @staticmethod
    def _emit(cb):
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass
