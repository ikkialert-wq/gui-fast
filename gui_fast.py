"""Run a validated Windows desktop instruction and write a JSON result."""
from contextlib import ExitStack, contextmanager
import msvcrt
import ctypes, codecs, datetime, hashlib, json, math, os, re, subprocess, sys, tempfile, time, uuid
from ctypes import wintypes

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # physical pixels for GetWindowRect / UIA rectangles / SetCursorPos
except Exception:
    pass

P = time.perf_counter
HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- hard limits (cannot be raised by the instruction)
HARD_MAX_RETRIES = 2      # re-clicks of the same click (per click)
HARD_MAX_RESTARTS = 2     # restarts from the first click (per request, cumulative via the ledger)
HARD_MAX_CLICKS_PER_STEP = 3  # physical clicks per click step, cumulative over retries / restarts / process restarts
DEADLINE_DEFAULT = 120.0  # whole-run deadline, seconds
DEADLINE_MAX = 300.0

# ---------------------------------------------------------------- win32
u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
HWND = wintypes.HWND
u32.GetForegroundWindow.restype = HWND
u32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowRect.restype = wintypes.BOOL
u32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
u32.SetWindowPos.restype = wintypes.BOOL
u32.WindowFromPoint.argtypes = [wintypes.POINT]
u32.WindowFromPoint.restype = HWND
u32.GetAncestor.argtypes = [HWND, ctypes.c_uint]
u32.GetAncestor.restype = HWND
u32.SetForegroundWindow.argtypes = [HWND]
u32.IsIconic.argtypes = [HWND]
u32.ShowWindow.argtypes = [HWND, ctypes.c_int]
u32.IsWindow.argtypes = [HWND]
u32.IsWindow.restype = wintypes.BOOL
u32.IsWindowVisible.argtypes = [HWND]
u32.IsWindowVisible.restype = wintypes.BOOL
u32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
u32.SetCursorPos.restype = wintypes.BOOL
u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
u32.SendInput.restype = wintypes.UINT
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM)
u32.EnumChildWindows.argtypes = [HWND, WNDENUMPROC, wintypes.LPARAM]
u32.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetDC.argtypes = [HWND]
u32.GetDC.restype = wintypes.HDC
u32.ReleaseDC.argtypes = [HWND, wintypes.HDC]
u32.PrintWindow.argtypes = [HWND, wintypes.HDC, ctypes.c_uint]
u32.PrintWindow.restype = wintypes.BOOL
gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi.CreateCompatibleDC.restype = wintypes.HDC
gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi.SelectObject.restype = wintypes.HGDIOBJ
gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi.DeleteDC.argtypes = [wintypes.HDC]
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.OpenProcess.restype = wintypes.HANDLE
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]


def hwnd_int(h):
    return int(h or 0)


def win_pid(h):
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


def win_class(h):
    b = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(h, b, 256)
    return b.value


def win_title(h):
    b = ctypes.create_unicode_buffer(512)
    u32.GetWindowTextW(h, b, 512)
    return b.value


u32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]


def top_windows(spec):
    """Visible top-level HWNDs whose class / title equal spec['class_name'] / spec['name'] (all given keys must match)."""
    out = []

    def cb(h, _):
        if u32.IsWindowVisible(h):
            if ("class_name" not in spec or win_class(h) == spec["class_name"]) and ("name" not in spec or win_title(h) == spec["name"]):
                out.append(hwnd_int(h))
        return True
    u32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def child_pids(h):
    out = set()

    def cb(ch, _):
        out.add(win_pid(ch))
        return True
    u32.EnumChildWindows(h, WNDENUMPROC(cb), 0)
    return out


def proc_info(pid):
    """(image base name without .exe, creation time as unix seconds) or (None, None)."""
    hp = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not hp:
        return None, None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wintypes.DWORD(1024)
        name = None
        if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n)):
            name = os.path.splitext(os.path.basename(buf.value))[0]
        c, e, kk, uu = (wintypes.FILETIME() for _ in range(4))
        ct = None
        if k32.GetProcessTimes(hp, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kk), ctypes.byref(uu)):
            ct = (((c.dwHighDateTime << 32) | c.dwLowDateTime) - 116444736000000000) / 1e7
        return name, ct
    finally:
        k32.CloseHandle(hp)


# ---------------------------------------------------------------- UIA
PID_RuntimeId, PID_ControlType, PID_Name, PID_AutomationId, PID_ClassName, PID_Bounding = 30000, 30003, 30005, 30011, 30012, 30001
PAT_Invoke, PAT_Value, PAT_ExpandCollapse, PAT_Window, PAT_Toggle, PAT_SelItem = 10000, 10002, 10005, 10009, 10015, 10010
SCOPE_CHILDREN, SCOPE_DESC = 2, 4
CTYPES = {"button": 50000, "checkbox": 50002, "combobox": 50003, "edit": 50004, "hyperlink": 50005, "listitem": 50007,
          "list": 50008, "menu": 50009, "menubar": 50010, "menuitem": 50011, "radiobutton": 50013, "tab": 50018,
          "tabitem": 50019, "text": 50020, "tree": 50023, "treeitem": 50024, "group": 50026, "document": 50030,
          "window": 50032, "pane": 50033}


def initialize_uia():
    global comtypes, U, uia, root
    import comtypes, comtypes.client

    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as U
    uia = comtypes.CoCreateInstance(U.CUIAutomation8._reg_clsid_, interface=U.IUIAutomation2,
                                    clsctx=comtypes.CLSCTX_INPROC_SERVER)
    root = uia.GetRootElement()


class StepError(Exception):
    pass


class DeadlineError(StepError):
    pass


class ClickLimitError(StepError):
    pass


class FindError(Exception):
    """A UIA (COM) error during a lookup. Deliberately NOT the same as 'not found'."""


class Ambig:
    def __init__(self, n):
        self.n = n


def ms(a, b=None):
    return round(((b if b is not None else P()) - a) * 1000, 1)


def alive(e):
    try:
        return e is not None and bool(e)
    except Exception:
        return False


def rid_of(e):
    return tuple(e.GetRuntimeId())


# ================================================================ validation (runs before ANY step)
RID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
VAR_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
TPL_RE = re.compile(r"\$\{(\w+)\}")
MATCH_KEYS = ("automation_id", "name", "class_name", "control_type")
TARGET_KEYS = set(MATCH_KEYS) | {"fresh", "scope", "within"}
TOP_KEYS = {"request_id", "mode", "app", "steps", "max_retries", "max_restarts", "verify_timeout", "click_gap_ms",
            "deadline_sec", "comment"}
APP_KEYS = {"launch", "window", "ready", "process", "screenshot_app", "launch_timeout"}
COMPARE_KEYS = ("equals", "contains", "not_contains", "regex", "equals_var")


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Validator:
    def __init__(self):
        self.errs = []

    def err(self, path, msg):
        self.errs.append(f"{path}: {msg}")

    # -- primitive checks; each returns True when the value is acceptable
    def str_(self, p, v, empty=False):
        if not isinstance(v, str):
            self.err(p, f"must be a string (got {type(v).__name__})"); return False
        if not empty and v == "":
            self.err(p, "must be a non-empty string"); return False
        return True

    def bool_(self, p, v):
        if not isinstance(v, bool):
            self.err(p, f"must be JSON true/false (got {type(v).__name__} {v!r})"); return False
        return True

    def num(self, p, v, lo, hi):
        if not is_num(v):
            self.err(p, f"must be a finite number (got {v!r})"); return False
        if not (lo <= v <= hi):
            self.err(p, f"out of range [{lo}, {hi}] (got {v})"); return False
        return True

    def int_(self, p, v, lo, hi):
        if not is_int(v):
            self.err(p, f"must be an integer (got {v!r})"); return False
        if not (lo <= v <= hi):
            self.err(p, f"out of range [{lo}, {hi}] (got {v})"); return False
        return True

    def var(self, p, v):
        if not isinstance(v, str) or not VAR_RE.match(v):
            self.err(p, f"must be a variable name [A-Za-z0-9_]{{1,64}} (got {v!r})"); return False
        return True

    def regex(self, p, v):
        if self.str_(p, v):
            try:
                re.compile(v)
            except re.error as ex:
                self.err(p, f"invalid regex: {ex}")

    def target(self, p, v, depth=0):
        if not isinstance(v, dict):
            self.err(p, "must be an element object"); return
        for k in v:
            if k not in TARGET_KEYS:
                self.err(f"{p}.{k}", "unknown key in element spec")
        if not any(k in v for k in MATCH_KEYS):
            self.err(p, "needs automation_id / name / class_name / control_type")
        for k in ("automation_id", "name", "class_name"):
            if k in v:
                self.str_(f"{p}.{k}", v[k])
        if "control_type" in v:
            ct = v["control_type"]
            if isinstance(ct, str):
                if ct.lower() not in CTYPES:
                    self.err(f"{p}.control_type", f"unknown control type {ct!r} (known: {sorted(CTYPES)})")
            elif not (is_int(ct) and 50000 <= ct <= 50100):
                self.err(f"{p}.control_type", f"must be a known name or an int 50000..50100 (got {ct!r})")
        if "fresh" in v:
            self.bool_(f"{p}.fresh", v["fresh"])
        if "scope" in v and v["scope"] not in ("children", "descendants"):
            self.err(f"{p}.scope", "must be 'children' or 'descendants'")
        if "within" in v:
            if depth >= 3:
                self.err(f"{p}.within", "nesting too deep (max 3)")
            else:
                self.target(f"{p}.within", v["within"], depth + 1)


# type checkers used by the action schema: f(V, path, value)
def T_str(V, p, x): V.str_(p, x)
def T_str_e(V, p, x): V.str_(p, x, empty=True)
def T_bool(V, p, x): V.bool_(p, x)
def T_num(lo, hi): return lambda V, p, x: V.num(p, x, lo, hi)
def T_int(lo, hi): return lambda V, p, x: V.int_(p, x, lo, hi)
def T_target(V, p, x): V.target(p, x)
def T_var(V, p, x): V.var(p, x)
def T_regex(V, p, x): V.regex(p, x)


def T_source(V, p, x):
    if x not in ("auto", "value", "name"):
        V.err(p, "must be 'auto', 'value' or 'name'")


def T_args(V, p, x):
    if not isinstance(x, list) or len(x) > 50:
        V.err(p, "must be a list of at most 50 strings"); return
    for i, a in enumerate(x):
        V.str_(f"{p}[{i}]", a, empty=True)


def T_encoding(V, p, x):
    if V.str_(p, x):
        try:
            codecs.lookup(x)
        except LookupError:
            V.err(p, f"unknown encoding {x!r}")


def T_maxch(V, p, x):
    if not isinstance(x, dict) or set(x) != {"target", "max"}:
        V.err(p, "must be {target, max}"); return
    V.target(f"{p}.target", x["target"])
    V.int_(f"{p}.max", x["max"], 0, 1000)


VERIFY_ITEM_KEYS = {"target", "equals", "contains", "not_contains", "regex", "source"}


def T_verify(V, p, x):
    """click verify: one object or a list (1..8). Each needs target and a NON-EMPTY equals or contains."""
    items = x if isinstance(x, list) else [x]
    if isinstance(x, list) and not (1 <= len(x) <= 8):
        V.err(p, "verify list must hold 1..8 items"); return
    for i, it in enumerate(items):
        q = f"{p}[{i}]" if isinstance(x, list) else p
        if not isinstance(it, dict):
            V.err(q, "verify item must be an object"); continue
        for k in it:
            if k not in VERIFY_ITEM_KEYS:
                V.err(f"{q}.{k}", "unknown key in verify item")
        if "target" not in it:
            V.err(q, "verify item needs target")
        else:
            V.target(f"{q}.target", it["target"])
        if not any(isinstance(it.get(k), str) and it.get(k) != "" for k in ("equals", "contains")):
            V.err(q, "verify item needs a non-empty 'equals' or 'contains' (a verify without a comparison is not allowed)")
        for k in ("equals", "contains", "not_contains"):
            if k in it:
                V.str_(f"{q}.{k}", it[k], empty=(k == "equals"))
        if "regex" in it:
            V.regex(f"{q}.regex", it["regex"])
        if "source" in it:
            T_source(V, f"{q}.source", it["source"])


TMO = T_num(0, 300)
# action -> (required {key: checker}, optional {key: checker})
SCHEMA = {
    "launch": ({}, {"exe": T_str, "args": T_args, "always": T_bool, "timeout": T_num(0.1, 300),
                    "settle_ms": T_num(0, 10000), "ready": T_target}),
    "invoke": ({"target": T_target}, {"timeout": TMO, "optional": T_bool}),
    "set_value": ({"target": T_target, "value": T_str}, {"timeout": TMO, "require_empty": T_bool, "save_as": T_var}),
    "expand": ({"target": T_target}, {"timeout": TMO}),
    "collapse": ({"target": T_target}, {"timeout": TMO}),
    "toggle": ({"target": T_target}, {"timeout": TMO}),
    "select": ({"target": T_target}, {"timeout": TMO}),
    "focus": ({"target": T_target}, {"timeout": TMO}),
    "get_text": ({"target": T_target}, {"source": T_source, "timeout": TMO, "save_as": T_var, "as_result": T_bool}),
    "verify_text": ({"target": T_target}, {"source": T_source, "timeout": TMO, "as_result": T_bool, "equals": T_str_e,
                                           "contains": T_str, "not_contains": T_str, "regex": T_regex, "equals_var": T_var}),
    "wait_text": ({"target": T_target}, {"source": T_source, "timeout": TMO, "as_result": T_bool, "equals": T_str_e,
                                         "contains": T_str, "not_contains": T_str, "regex": T_regex, "equals_var": T_var}),
    "wait_element": ({"target": T_target}, {"timeout": TMO}),
    "wait_gone": ({"target": T_target}, {"timeout": TMO}),
    "wait_window_title": ({}, {"startswith": T_str, "starts_with": T_str, "contains": T_str, "equals": T_str, "timeout": TMO}),
    "count_children": ({"target": T_target}, {"timeout": TMO, "save_as": T_var}),
    "capture_new_child": ({"target": T_target, "baseline": T_var, "save_as": T_var}, {"timeout": TMO}),
    "verify_tab_selected": ({"tab_list": T_target, "tab_var": T_var}, {"timeout": TMO}),
    "verify_count": ({"target": T_target}, {"equals": T_int(0, 100000), "equals_var": T_var, "offset": T_int(-1000, 1000),
                                            "timeout": TMO, "save_as": T_var}),
    "close_own_tab": ({"tab_list": T_target, "tab_var": T_var}, {"title_startswith": T_str, "expect_count_var": T_var,
                                                                 "timeout": TMO}),
    "verify_file": ({"path": T_str}, {"equals": T_str_e, "equals_var": T_var, "encoding": T_encoding,
                                      "modified_after_start": T_bool, "as_result": T_bool, "timeout": TMO}),
    "close_window": ({}, {"only_if_launched": T_bool, "max_children": T_maxch, "timeout": TMO}),
    "move_window": ({}, {"x": T_int(-20000, 20000), "y": T_int(-20000, 20000), "dx": T_int(-10000, 10000),
                         "dy": T_int(-10000, 10000), "settle_ms": T_num(0, 5000)}),
    "sleep": ({"ms": T_num(0, 60000)}, {}),
    "click": ({"target": T_target, "verify": T_verify}, {"max_retries": T_int(0, 10 ** 9), "verify_timeout": T_num(0.05, 10),
                                                        "gap_ms": T_num(0, 2000)}),
}
KNOWN_ACTIONS = sorted(SCHEMA)
TPL_FIELDS = ("value", "equals", "contains", "not_contains", "regex", "startswith", "starts_with", "title_startswith", "path")


def validate(ins):
    """Whole-instruction check. Returns (errors, limits). Nothing is executed here."""
    V = Validator()
    limits = {}
    if not isinstance(ins, dict):
        return ["instruction: must be a JSON object"], limits
    for k in ins:
        if k not in TOP_KEYS:
            V.err(k, f"unknown top-level key (known: {sorted(TOP_KEYS)})")
    rid = ins.get("request_id")
    if not isinstance(rid, str) or not RID_RE.fullmatch(rid):
        V.err("request_id", f"required: string of 1..64 chars [A-Za-z0-9_-] (got {rid!r}); "
                            "there is no automatic id: an instruction without request_id is never executed")
    mode = ins.get("mode")
    if mode not in ("uia", "coord"):
        V.err("mode", f"must be 'uia' or 'coord' (got {mode!r})")
    if "comment" in ins:
        V.str_("comment", ins["comment"], empty=True)

    # limits: negative / non-integer -> error, above the hard limit -> clamped (recorded)
    for key, hard in (("max_retries", HARD_MAX_RETRIES), ("max_restarts", HARD_MAX_RESTARTS)):
        if key in ins:
            if V.int_(key, ins[key], 0, 10 ** 9):
                limits[key] = {"requested": ins[key], "effective": min(ins[key], hard), "hard_max": hard}
        else:
            limits[key] = {"requested": None, "effective": hard, "hard_max": hard}
    if "deadline_sec" in ins:
        if V.num("deadline_sec", ins["deadline_sec"], 0.001, 10 ** 9):
            limits["deadline_sec"] = {"requested": ins["deadline_sec"], "effective": min(float(ins["deadline_sec"]), DEADLINE_MAX),
                                      "hard_max": DEADLINE_MAX}
    else:
        limits["deadline_sec"] = {"requested": None, "effective": DEADLINE_DEFAULT, "hard_max": DEADLINE_MAX}
    if "verify_timeout" in ins:
        V.num("verify_timeout", ins["verify_timeout"], 0.05, 10)
    if "click_gap_ms" in ins:
        V.num("click_gap_ms", ins["click_gap_ms"], 0, 2000)

    app = ins.get("app")
    if not isinstance(app, dict):
        V.err("app", "required object")
        app = {}
    for k in app:
        if k not in APP_KEYS:
            V.err(f"app.{k}", f"unknown key (known: {sorted(APP_KEYS)})")
    w = app.get("window")
    if not isinstance(w, dict) or not w:
        V.err("app.window", "required object with class_name and/or name")
    else:
        for k in w:
            if k not in ("class_name", "name"):
                V.err(f"app.window.{k}", "only class_name / name are allowed")
            else:
                V.str_(f"app.window.{k}", w[k])
    for k in ("launch", "process", "screenshot_app"):
        if k in app:
            V.str_(f"app.{k}", app[k])
    if "ready" in app:
        V.target("app.ready", app["ready"])
    if "launch_timeout" in app:
        V.num("app.launch_timeout", app["launch_timeout"], 0.1, 300)

    steps = ins.get("steps")
    if not isinstance(steps, list) or not steps:
        V.err("steps", "required non-empty list")
        steps = []
    if len(steps) > 500:
        V.err("steps", "at most 500 steps")
    defined = {"now"}
    snaps, tabs = set(), set()

    def need_var(p, name, pool=None, what="variable"):
        if isinstance(name, str) and name not in (pool if pool is not None else defined):
            V.err(p, f"{what} {name!r} is not set by an earlier step")

    for i, st in enumerate(steps):
        p = f"steps[{i}]"
        if not isinstance(st, dict):
            V.err(p, "must be an object"); continue
        act = st.get("action")
        if act not in SCHEMA:
            V.err(f"{p}.action", f"unknown action {act!r} (known: {KNOWN_ACTIONS})"); continue
        req, opt = SCHEMA[act]
        for k in st:
            if k in ("action", "comment"):
                continue
            if k in req:
                req[k](V, f"{p}.{k}", st[k])
            elif k in opt:
                opt[k](V, f"{p}.{k}", st[k])
            else:
                V.err(f"{p}.{k}", f"unknown key for action {act!r} (allowed: {sorted(set(req) | set(opt))})")
        for k in req:
            if k not in st:
                V.err(f"{p}.{k}", f"required for action {act!r}")
        if "comment" in st:
            V.str_(f"{p}.comment", st["comment"], empty=True)
        # templates must reference known variables
        for k in TPL_FIELDS:
            if isinstance(st.get(k), str):
                for m in TPL_RE.finditer(st[k]):
                    need_var(f"{p}.{k}", m.group(1))
        # templates / variable references inside click verify items are checked too
        vraw = st.get("verify")
        for j, it in enumerate(vraw if isinstance(vraw, list) else ([vraw] if isinstance(vraw, dict) else [])):
            if isinstance(it, dict):
                for k in ("equals", "contains", "not_contains", "regex"):
                    if isinstance(it.get(k), str):
                        for m in TPL_RE.finditer(it[k]):
                            need_var(f"{p}.verify[{j}].{k}", m.group(1))
                if "equals_var" in it:
                    need_var(f"{p}.verify[{j}].equals_var", it.get("equals_var"))
        # action specific
        if act == "launch":
            if not st.get("exe") and not app.get("launch"):
                V.err(p, "launch needs step.exe or app.launch (neither is given)")
        if act in ("verify_text", "wait_text"):
            if not any(k in st for k in COMPARE_KEYS):
                V.err(p, f"{act} needs a comparison: one of {COMPARE_KEYS}")
            need_var(f"{p}.equals_var", st.get("equals_var"))
        elif act == "wait_window_title":
            if not any(k in st for k in ("startswith", "starts_with", "contains", "equals")):
                V.err(p, "wait_window_title needs startswith / contains / equals")
        elif act == "verify_count":
            if ("equals" in st) == ("equals_var" in st):
                V.err(p, "verify_count needs exactly one of equals / equals_var")
            need_var(f"{p}.equals_var", st.get("equals_var"))
        elif act == "verify_file":
            if ("equals" in st) == ("equals_var" in st):
                V.err(p, "verify_file needs exactly one of equals / equals_var")
            need_var(f"{p}.equals_var", st.get("equals_var"))
        elif act == "capture_new_child":
            need_var(f"{p}.baseline", st.get("baseline"), snaps, "count_children snapshot")
        elif act in ("verify_tab_selected", "close_own_tab"):
            need_var(f"{p}.tab_var", st.get("tab_var"), tabs, "captured tab (capture_new_child)")
            need_var(f"{p}.expect_count_var", st.get("expect_count_var"))
        elif act == "move_window":
            has_abs = "x" in st or "y" in st
            if has_abs and not ("x" in st and "y" in st):
                V.err(p, "move_window: give both x and y")
            if has_abs and ("dx" in st or "dy" in st):
                V.err(p, "move_window: use x,y OR dx,dy")
            if not has_abs and not ("dx" in st or "dy" in st):
                V.err(p, "move_window needs x,y or dx/dy")
        elif act == "click":
            if mode != "coord":
                V.err(p, "click is only available in mode=coord (use invoke in mode=uia)")
            # step max_retries above HARD_MAX_RETRIES is clamped at run time (recorded in the step detail)
        # variables defined by this step (for later steps)
        if act == "count_children":
            name = st.get("save_as", "count")
            defined.add(name); snaps.add(name)
        elif act == "capture_new_child" and isinstance(st.get("save_as"), str):
            defined.add(st["save_as"]); tabs.add(st["save_as"])
        elif isinstance(st.get("save_as"), str):
            defined.add(st["save_as"])
        if act == "close_own_tab":
            defined.add("tabs_after")
        if act == "verify_file":
            defined.add("file_match")
    return V.errs, limits


def _bad_const(x):
    raise ValueError(f"non-finite number {x!r} is not allowed")


def _parse_float(s):
    v = float(s)
    if not math.isfinite(v):
        raise ValueError(f"non-finite number {s!r} is not allowed")
    return v


def _no_dup(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError(f"duplicate key {k!r}")
        d[k] = v
    return d


def load_strict(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f, parse_constant=_bad_const, parse_float=_parse_float, object_pairs_hook=_no_dup)


def norm_rid(rid):
    """request ids are case-insensitive: lower case everywhere (folders, ledger, result JSON)."""
    return rid.lower()


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def step_key(i, st):
    """Ledger key of a step: index + action + hash of the whole step (target / verify included)."""
    h = hashlib.sha256(json.dumps(st, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return f"{i}:{st.get('action')}:{h}"


class LedgerError(Exception):
    pass


@contextmanager
def locked_ledger(path, rid, ins_sha):
    # Lock a stable sibling. Replacing attempts.json must not replace the lock.
    with open(path + ".lock", "a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as ex:
            raise LedgerError("ledger busy or unavailable") from ex
        # Closing the handle releases the byte lock on every exit.
        yield Ledger(path, rid, ins_sha)


def check_ledger(d, rid):
    def count(n):
        return is_int(n) and n >= 0

    if not isinstance(d, dict) or d.get("request_id") != rid or not isinstance(d.get("steps"), dict):
        raise ValueError("wrong request or malformed steps")
    if not count(d.get("runs", 0)) or not count(d.get("restarts")):
        raise ValueError("invalid ledger counters")
    for key in ("history", "sha_changes"):
        entries = d.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(v, dict) for v in entries):
            raise ValueError(f"invalid {key}")
        del entries[:-200]
    for key, step in d["steps"].items():
        if not isinstance(step, dict) or not all(count(step.get(k)) for k in
                ("clicks_reserved", "clicks_sent", "restarts_from_here")):
            raise ValueError(f"invalid counters for {key}")
        if step["clicks_sent"] > step["clicks_reserved"]:
            raise ValueError("more sent clicks than reservations")


class Ledger:
    """attempts.json in the request folder. Counts physical clicks per step and restarts per request.
    Every increment is written (fsync + atomic replace) BEFORE the input it allows, so a killed process
    leaves the count behind. Limits are judged on these cumulative numbers, never on per-pass counters."""

    def __init__(self, path, rid, ins_sha):
        self.path = path
        self.d = {"request_id": rid, "instruction_sha256": ins_sha, "steps": {}, "restarts": 0, "runs": 0,
                  "history": []}
        if os.path.exists(path):
            try:
                d = load_strict(path)
                check_ledger(d, rid)
            except Exception as ex:
                raise LedgerError(f"attempts ledger {path} unreadable ({ex!r}) -> refusing to run (cannot prove the "
                                  "cumulative click count)")
            self.d = d
            self.d.setdefault("history", [])
            if d.get("instruction_sha256") != ins_sha:
                self.d.setdefault("sha_changes", []).append({"at": now_iso(), "from": d.get("instruction_sha256"),
                                                              "to": ins_sha})
                del self.d["sha_changes"][:-200]
                self.d["instruction_sha256"] = ins_sha
        self.loaded_restarts = self.d["restarts"]
        self.loaded_clicks = {k: dict(v) for k, v in self.d["steps"].items()}

    def _ev(self, **kw):
        h = self.d["history"]
        h.append(dict(kw, at=now_iso()))
        if len(h) > 200:
            del h[:len(h) - 200]

    def save(self):
        _atomic_write_json(self.path, self.d)

    def begin_run(self, execution_id):
        self.d["runs"] = self.d.get("runs", 0) + 1
        self._ev(event="run_start", execution_id=execution_id)
        self.save()

    def step(self, key):
        return self.d["steps"].setdefault(key, {"clicks_reserved": 0, "clicks_sent": 0, "restarts_from_here": 0})

    def reserve_click(self, key, cap):
        """Write-ahead: count the click BEFORE any physical input. Raises when the cumulative cap is reached."""
        s = self.step(key)
        if s["clicks_reserved"] >= cap:
            raise ClickLimitError(f"cumulative click limit reached for step {key}: {s['clicks_reserved']} physical "
                                  f"click attempts already recorded (cap {cap}, hard max {HARD_MAX_CLICKS_PER_STEP}) "
                                  "-> no input sent, stopped")
        s["clicks_reserved"] += 1
        self._ev(event="reserve", step=key, n=s["clicks_reserved"])
        self.save()
        return s["clicks_reserved"]

    def click_sent(self, key):
        s = self.step(key)
        s["clicks_sent"] += 1
        self._ev(event="sent", step=key, n=s["clicks_sent"])
        self.save()

    def reserve_restart(self, key, cap):
        if self.d["restarts"] >= cap:
            return False
        self.d["restarts"] += 1
        self.step(key)["restarts_from_here"] += 1
        self._ev(event="restart", step=key, n=self.d["restarts"])
        self.save()
        return True


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def ledger_dir_for(ins_path, rid, explicit=None):
    if explicit:
        return explicit, "runner"
    par = os.path.dirname(os.path.abspath(ins_path))
    if os.path.basename(par).lower() == rid and os.path.basename(os.path.dirname(par)).lower() == "requests":
        return par, "request_folder"
    return os.path.join(tempfile.gettempdir(), "gui_fast_attempts", rid), "temp"


# ================================================================ runtime
def spec_key(spec):
    return json.dumps(spec, sort_keys=True, ensure_ascii=False)


def ctype_id(v):
    return v if isinstance(v, int) else CTYPES[str(v).lower()]


def spec_cond(spec):
    c = None
    for k, pid in (("automation_id", PID_AutomationId), ("name", PID_Name), ("class_name", PID_ClassName)):
        if k in spec:
            p = uia.CreatePropertyCondition(pid, spec[k])
            c = p if c is None else uia.CreateAndCondition(c, p)
    if "control_type" in spec:
        p = uia.CreatePropertyCondition(PID_ControlType, ctype_id(spec["control_type"]))
        c = p if c is None else uia.CreateAndCondition(c, p)
    return c


def spec_matches(spec, aid, name, cls, ct):
    if "automation_id" in spec and spec["automation_id"] != aid: return False
    if "name" in spec and spec["name"] != name: return False
    if "class_name" in spec and spec["class_name"] != cls: return False
    if "control_type" in spec and ctype_id(spec["control_type"]) != ct: return False
    return True


def is_static(spec):
    return isinstance(spec, dict) and not spec.get("fresh") and "within" not in spec and spec.get("scope", "descendants") == "descendants"


def short(spec):
    return json.dumps(spec, ensure_ascii=False)


class Ctx:
    def __init__(self, ins, limits, progress_path=None, execution_id=None, ledger=None):
        self.ins = ins
        self.rid = norm_rid(ins["request_id"])
        self.ledger = ledger
        self.cache_rid = {}         # spec key -> RuntimeId at caching time
        self.plog = []              # write-ahead progress entries
        self.sendinput_clicks = 0   # physical clicks actually sent by THIS process
        self.cur_step_key = None
        self.mode = ins["mode"]
        self.app = ins["app"]
        self.proc_name = self.app.get("process") or self.app.get("screenshot_app")
        self.limits = limits
        self.deadline_sec = limits["deadline_sec"]["effective"]
        self.t0 = P()
        self.deadline = self.t0 + self.deadline_sec
        self.win = None
        self.hwnd = None
        self.hwnd_pid = None
        self.launched_hwnd = None   # HWND this run started (only this one may be closed with only_if_launched)
        self.cache = {}
        self.snaps = {}             # count_children save_as -> list of child RuntimeIds
        self.tabs = {}              # capture_new_child save_as -> RuntimeId
        self.vars = {"now": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.t_start_wall = time.time()
        self.result_text = None
        self.retries = 0
        self.restarts = 0
        self.findall_calls = 0
        self.lazy_finds = 0
        self.cur0 = None
        self.progress_path = progress_path
        self.execution_id = execution_id

    # ---- deadline
    def tick(self):
        if P() > self.deadline:
            raise DeadlineError(f"deadline exceeded (deadline_sec={self.deadline_sec}) -> stopped")

    def until(self, timeout):
        return min(P() + timeout, self.deadline)

    def tpl(self, s):
        if not isinstance(s, str):
            return s
        return re.sub(r"\$\{(\w+)\}", lambda m: str(self.vars.get(m.group(1), m.group(0))), s)

    # ---- window (unique by HWND)
    def window_candidates(self):
        """ALL visible top-level windows matching app.window (class_name / title), unique by HWND.
        Win32 EnumWindows is used (a UIA FindAll over the desktop children took ~700 ms because of slow windows)."""
        hs = top_windows(self.app["window"])
        out = []
        for h in hs:
            try:
                out.append((h, uia.ElementFromHandle(h)))
            except comtypes.COMError as ex:
                raise FindError(f"ElementFromHandle({hex(h)}): {ex!r}")
        return out

    def need_win(self):
        if self.win is None:
            try:
                cands = self.window_candidates()
            except FindError as ex:
                raise StepError(f"window lookup failed (UIA error): {ex}")
            if not cands:
                raise StepError("target window not found (add a launch step?)")
            if len(cands) > 1:
                raise StepError(f"ambiguous: {len(cands)} top-level windows match app.window "
                                f"(hwnds={[hex(h) for h, _ in cands]}) -> stopped")
            want = expected_process(self, {})
            if want:
                pm = process_match(cands[0][0], want)
                if not pm["ok"]:
                    raise StepError(f"window {hex(cands[0][0])} matches app.window but its process is not {want!r} "
                                    f"({pm['processes']}) -> stopped")
            self.attach(cands[0][1])
        return self.win

    def attach(self, w):
        self.win = w
        self.hwnd = w.CurrentNativeWindowHandle
        self.hwnd_pid = win_pid(self.hwnd)

    def check_bound(self):
        if not self.hwnd or not u32.IsWindow(self.hwnd):
            raise StepError(f"bound window {hex(self.hwnd or 0)} no longer exists")
        if win_pid(self.hwnd) != self.hwnd_pid:
            raise StepError(f"bound window {hex(self.hwnd)} now belongs to another process -> stopped")

    # ---- the ONE collective element fetch (unique by RuntimeId)
    def prefetch(self, specs):
        todo = {}
        for s in specs:
            if is_static(s):
                k = spec_key(s)
                if k not in self.cache:
                    todo[k] = s
        if not todo:
            return 0
        c = None
        for s in todo.values():
            p = spec_cond(s)
            c = p if c is None else uia.CreateOrCondition(c, p)
        cr = uia.CreateCacheRequest()
        for pid in (PID_RuntimeId, PID_AutomationId, PID_Name, PID_ClassName, PID_ControlType):
            cr.AddProperty(pid)
        arr = self.need_win().FindAllBuildCache(SCOPE_DESC, c, cr)
        self.findall_calls += 1
        hits = {k: {} for k in todo}
        for i in range(arr.Length):
            e = arr.GetElement(i)
            aid, name, cls, ct = e.CachedAutomationId, e.CachedName, e.CachedClassName, e.CachedControlType
            for k, s in todo.items():
                if spec_matches(s, aid, name, cls, ct):
                    try:
                        rid = tuple(e.GetCachedPropertyValue(PID_RuntimeId))
                    except Exception:
                        rid = rid_of(e)
                    hits[k][rid] = e
        got = 0
        for k, d in hits.items():
            if len(d) == 1:
                (r, e), = d.items()
                self.cache[k] = e; self.cache_rid[k] = r; got += 1
            elif len(d) > 1:
                self.cache[k] = Ambig(len(d))
        return got

    # ---- lookups. find_all: distinct elements (RuntimeId), FindError on COM errors.
    def find_all(self, spec):
        parent = self.need_win()
        if "within" in spec:
            parent = self.find_now(spec["within"])
            if parent is None:
                return []
        scope = SCOPE_CHILDREN if spec.get("scope") == "children" else SCOPE_DESC
        try:
            arr = parent.FindAll(scope, spec_cond(spec))
            self.lazy_finds += 1
            out = {}
            for i in range(arr.Length):
                e = arr.GetElement(i)
                out.setdefault(rid_of(e), e)
            return list(out.values())
        except comtypes.COMError as ex:
            raise FindError(repr(ex))

    def find_now(self, spec):
        lst = self.find_all(spec)
        if len(lst) > 1:
            raise StepError(f"ambiguous: {len(lst)} distinct elements match {short(spec)} -> stopped")
        return lst[0] if lst else None

    def el(self, spec, timeout=5.0, required=True):
        k = spec_key(spec)
        if is_static(spec) and k in self.cache:
            e = self.cache[k]
            if isinstance(e, Ambig):
                raise StepError(f"ambiguous: {e.n} distinct elements match {short(spec)} -> stopped")
            return e, "cache"
        end = self.until(timeout)
        last_err = None
        while True:
            try:
                e = self.find_now(spec)
            except FindError as ex:
                e, last_err = None, str(ex)
            if e is not None:
                if is_static(spec):
                    self.cache[k] = e
                    try:
                        self.cache_rid[k] = rid_of(e)
                    except comtypes.COMError:
                        self.cache.pop(k, None)
                return e, "find"
            if P() > end:
                self.tick()
                if required:
                    raise StepError(f"element not found within {timeout}s: {short(spec)}"
                                    + (f" (last UIA error: {last_err})" if last_err else ""))
                return None, "missing"
            time.sleep(0.01)

    def drop(self, spec):
        self.cache.pop(spec_key(spec), None)
        self.cache_rid.pop(spec_key(spec), None)

    def el_checked(self, spec, timeout=5.0, required=True):
        """Element for an INPUT action (invoke / set_value / expand / toggle / select / focus).
        A cached element is never used blindly: the spec is searched again right now and the unique hit's RuntimeId
        is compared with the cached one. Same -> the fresh element is used. Different but unique -> the fresh one is
        used and the replacement is recorded. Several -> ambiguous stop. None -> waits like a normal lookup."""
        k = spec_key(spec)
        if not (is_static(spec) and k in self.cache):
            e, how = self.el(spec, timeout, required)   # just looked up now (unique): fresh by construction
            return e, {"via": how}
        cached = self.cache[k]
        if isinstance(cached, Ambig):
            raise StepError(f"ambiguous: {cached.n} distinct elements match {short(spec)} -> stopped")
        old = self.cache_rid.get(k)
        end = self.until(timeout)
        last_err = None
        while True:
            try:
                lst = self.find_all(spec)
            except FindError as ex:
                lst, last_err = [], str(ex)
            if len(lst) > 1:
                raise StepError(f"ambiguous: {len(lst)} distinct elements match {short(spec)} at input time -> stopped")
            if len(lst) == 1:
                e = lst[0]
                new = rid_of(e)
                self.cache[k] = e; self.cache_rid[k] = new
                if old is not None and new != old:
                    return e, {"via": "cache+recheck", "runtime_id_replaced": {"cached": list(old), "now": list(new)}}
                return e, {"via": "cache+recheck", "runtime_id": list(new)}
            if P() > end:
                self.tick()
                self.drop(spec)
                if required:
                    raise StepError(f"cached element is gone and was not found again within {timeout}s: {short(spec)}"
                                    + (f" (last UIA error: {last_err})" if last_err else ""))
                return None, {"via": "missing"}
            time.sleep(0.01)

    def read_text(self, spec, source="auto", timeout=0.0):
        for attempt in (0, 1):
            e, _ = self.el(spec, timeout=timeout, required=False)
            if e is None:
                return None
            try:
                if source in ("auto", "value"):
                    p = e.GetCurrentPattern(PAT_Value)
                    if p:
                        return p.QueryInterface(U.IUIAutomationValuePattern).CurrentValue or ""
                    if source == "value":
                        return None
                return e.CurrentName or ""
            except comtypes.COMError:
                self.drop(spec)
        return None

    def winrect(self):
        r = wintypes.RECT()
        if not u32.GetWindowRect(self.hwnd, ctypes.byref(r)):
            raise StepError(f"GetWindowRect failed (GetLastError={ctypes.get_last_error()})")
        return r

    def root_at(self, x, y):
        return hwnd_int(u32.GetAncestor(u32.WindowFromPoint(wintypes.POINT(x, y)), 2))

    def foreground(self, timeout=1.5):
        h = self.hwnd
        if hwnd_int(u32.GetForegroundWindow()) == h:
            return True
        for how in ("uia", "sfw", "alt"):
            try:
                if how == "uia":
                    self.win.SetFocus()
                else:
                    if how == "alt":
                        key_alt()
                    if u32.IsIconic(h):
                        u32.ShowWindow(h, 9)
                    u32.SetForegroundWindow(h)
            except comtypes.COMError:
                pass
            end = self.until(timeout / 3)
            while P() < end:
                if hwnd_int(u32.GetForegroundWindow()) == h:
                    return True
                time.sleep(0.005)
        return False

    def progress(self, steps_out):
        if not self.progress_path:
            return
        try:
            tmp = self.progress_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"request_id": self.rid, "execution_id": self.execution_id,
                           "current": self.plog[-1] if self.plog and self.plog[-1]["status"] == "in_progress" else None,
                           "log": self.plog, "steps_done": steps_out}, f, ensure_ascii=False)
            os.replace(tmp, self.progress_path)
        except OSError:
            pass

    def step_begin(self, i, act, steps_out):
        """write-ahead: the step is recorded as in_progress BEFORE it runs (survives a kill mid-step)."""
        self.plog.append({"step_index": i, "action": act, "status": "in_progress", "at": now_iso()})
        self.progress(steps_out)

    def step_end(self, status, steps_out):
        if self.plog and self.plog[-1]["status"] == "in_progress":
            self.plog[-1]["status"] = status
            self.plog[-1]["end_at"] = now_iso()
        self.progress(steps_out)


# ---------------------------------------------------------------- raw input (coord mode only)
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _IU(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _IU)]


def send_click():
    """Left down + up in ONE SendInput call. Returns the number of events the system accepted."""
    arr = (INPUT * 2)()
    arr[0].type = 0; arr[0].u.mi = MOUSEINPUT(0, 0, 0, 0x0002, 0, 0)
    arr[1].type = 0; arr[1].u.mi = MOUSEINPUT(0, 0, 0, 0x0004, 0, 0)
    accepted = u32.SendInput(2, arr, ctypes.sizeof(INPUT))
    if accepted == 1:
        released = u32.SendInput(1, ctypes.byref(arr[1]), ctypes.sizeof(INPUT))
        raise StepError(f"SendInput accepted 1/2 events, compensating LEFTUP accepted {released}/1")
    return accepted


def key_alt():
    arr = (INPUT * 2)()
    arr[0].type = 1; arr[0].u.ki = KEYBDINPUT(0x12, 0, 0, 0, 0)
    arr[1].type = 1; arr[1].u.ki = KEYBDINPUT(0x12, 0, 2, 0, 0)
    return u32.SendInput(2, arr, ctypes.sizeof(INPUT))


# ---------------------------------------------------------------- checks
def text_check(got, st):
    if got is None:
        return False
    if "equals" in st and got != st["equals"]: return False
    if "contains" in st and st["contains"] not in got: return False
    if "not_contains" in st and st["not_contains"] in got: return False
    if "regex" in st and not re.search(st["regex"], got): return False
    return True


def expect_of(c, st):
    out = {}
    for k in ("equals", "contains", "not_contains", "regex"):
        if k in st:
            out[k] = c.tpl(st[k])
    if "equals_var" in st:
        out["equals"] = str(c.vars.get(st["equals_var"]))
    if not out:   # defence in depth: validation already requires a comparison
        raise StepError("verify without a comparison condition is not allowed")
    return out


def wait_text(c, st, timeout):
    exp = expect_of(c, st)
    src = st.get("source", "auto")
    end = c.until(timeout)
    while True:
        got = c.read_text(st["target"], src)
        if text_check(got, exp):
            return got, True, exp
        if P() > end:
            c.tick()
            return got, False, exp
        time.sleep(0.005)


def children_of(c, spec, timeout=5.0):
    e, _ = c.el(spec, timeout=timeout)
    arr = e.FindAll(SCOPE_CHILDREN, uia.CreateTrueCondition())
    return [arr.GetElement(i) for i in range(arr.Length)]


def pat(e, pid, iface, what):
    p = e.GetCurrentPattern(pid)
    if not p:
        raise StepError(f"element does not support {what}")
    return p.QueryInterface(iface)


# ---------------------------------------------------------------- actions
def owner_check(h, pid, t_launch, proc_name):
    """Does window h belong to the process we just started?  direct: window (or a child window) PID == Popen PID.
    hosted: launcher-stub apps (UWP calc.exe -> CalculatorApp.exe in ApplicationFrameHost, notepad.exe alias):
    a process named app.process that was created after the launch hosts a child window of h."""
    wp = win_pid(h)
    pids = {wp} | child_pids(h)
    if pid in pids:
        return {"ok": True, "how": "direct_pid", "window_pid": wp, "launched_pid": pid}
    seen = []
    for q in sorted(pids):
        name, ct = proc_info(q)
        seen.append({"pid": q, "name": name, "created": ct})
        # the hosting process must have been CREATED after our launch (50 ms tolerance for clock granularity)
        if proc_name and name and name.lower() == proc_name.lower() and ct is not None and ct >= t_launch - 0.05:
            return {"ok": True, "how": "hosted_new_process", "window_pid": wp, "launched_pid": pid, "host_pid": q,
                    "process": name, "host_created_after_launch_s": round(ct - t_launch, 3)}
    return {"ok": False, "window_pid": wp, "launched_pid": pid, "processes": seen}


def expected_process(c, st):
    """Process name the target app runs as: app.process, else the launch exe's base name."""
    if c.proc_name:
        return c.proc_name
    exe = st.get("exe") or c.app.get("launch")
    return os.path.splitext(os.path.basename(exe))[0] if exe else None


def process_match(h, want):
    """Does window h (or one of its child windows, e.g. a UWP app hosted in ApplicationFrameHost) belong to a
    process named `want`?"""
    pids = {win_pid(h)} | child_pids(h)
    seen = []
    for q in sorted(pids):
        name, _ = proc_info(q)
        seen.append({"pid": q, "name": name})
        if want and name and name.lower() == want.lower():
            return {"ok": True, "how": "existing_window_process_match", "pid": q, "process": name}
    return {"ok": False, "want": want, "processes": seen}


def a_launch(c, st):
    exe = st.get("exe") or c.app.get("launch")
    timeout = st.get("timeout", c.app.get("launch_timeout", 15))
    end = c.until(timeout)
    try:
        pre = c.window_candidates()
    except FindError as ex:
        raise StepError(f"window lookup failed (UIA error): {ex}")
    binding = {"how": "existing_window"}
    if pre and not st.get("always"):
        if len(pre) > 1:
            raise StepError(f"ambiguous: {len(pre)} windows match app.window (hwnds={[hex(h) for h, _ in pre]}) -> stopped")
        want = expected_process(c, st)
        pm = process_match(pre[0][0], want)
        if not pm["ok"]:
            raise StepError(f"existing window {hex(pre[0][0])} matches app.window but its process is not {want!r} "
                            f"({pm['processes']}) -> not used, stopped")
        c.attach(pre[0][1])
        binding = pm
    else:
        if not exe:
            raise StepError("launch: no exe (step.exe or app.launch)")
        pre_set = {h for h, _ in pre}
        t_launch = time.time()
        proc = subprocess.Popen([exe] + list(st.get("args", [])))
        try:
            return finish_launch(c, st, end, timeout, binding, proc, pre_set, t_launch)
        except BaseException as original:
            try:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            except Exception as cleanup:
                raise StepError(f"{original} (cleanup of PID {proc.pid} failed: {cleanup})") from original
            raise
    return finish_launch(c, st, end, timeout, binding)


def finish_launch(c, st, end, timeout, binding, proc=None, pre_set=None, t_launch=None):
    started = proc is not None
    if started:
        last = None
        while True:
            try:
                new = [(h, w) for h, w in c.window_candidates() if h not in pre_set]
            except FindError:
                new = []
            if len(new) > 1:
                raise StepError(f"ambiguous: {len(new)} new windows appeared after launch -> stopped")
            if len(new) == 1:
                last = owner_check(new[0][0], proc.pid, t_launch, c.proc_name)
                if last["ok"]:
                    c.attach(new[0][1])
                    c.launched_hwnd = c.hwnd
                    binding = last
                    break
            if P() > end:
                c.tick()
                raise StepError("no window owned by the launched process appeared within "
                                f"{timeout}s (last check: {last}) -> stopped")
            time.sleep(0.02)
    ready = st.get("ready") or c.app.get("ready")
    if ready:
        while True:
            try:
                if c.find_now(ready) is not None:
                    break
            except FindError:
                pass
            if P() > end:
                c.tick()
                raise StepError(f"window not ready within {timeout}s")
            time.sleep(0.02)
    if started and st.get("settle_ms"):
        time.sleep(min(st["settle_ms"] / 1000, max(0.0, c.deadline - P())))
    return {"started": started, "hwnd": c.hwnd, "pid": c.hwnd_pid, "binding": binding}


def a_invoke(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0), required=not st.get("optional"))
    if e is None:
        return {"skipped": "optional target not present"}
    pat(e, PAT_Invoke, U.IUIAutomationInvokePattern, "InvokePattern").Invoke()
    return how


def a_set_value(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0))
    v = pat(e, PAT_Value, U.IUIAutomationValuePattern, "ValuePattern")
    if st.get("require_empty") and (v.CurrentValue or "") != "":
        raise StepError("require_empty: the target already holds text -> refusing to overwrite")
    val = c.tpl(st["value"])
    v.SetValue(val)
    if st.get("save_as"):
        c.vars[st["save_as"]] = val
    return dict(how, chars=len(val))


def a_expand(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0))
    p = pat(e, PAT_ExpandCollapse, U.IUIAutomationExpandCollapsePattern, "ExpandCollapsePattern")
    p.Expand() if st["action"] == "expand" else p.Collapse()
    return how


def a_toggle(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0))
    pat(e, PAT_Toggle, U.IUIAutomationTogglePattern, "TogglePattern").Toggle()
    return how


def a_select(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0))
    pat(e, PAT_SelItem, U.IUIAutomationSelectionItemPattern, "SelectionItemPattern").Select()
    return how


def a_focus(c, st):
    e, how = c.el_checked(st["target"], st.get("timeout", 5.0))
    e.SetFocus()
    return how


def a_get_text(c, st):
    got = c.read_text(st["target"], st.get("source", "auto"), timeout=st.get("timeout", 5.0))
    if got is None:
        raise StepError("get_text: element not found")
    if st.get("save_as"):
        c.vars[st["save_as"]] = got
    if st.get("as_result", True):
        c.result_text = got
    return {"text": got[:500]}


def a_verify_text(c, st):
    timeout = st.get("timeout", 3.0 if st["action"] == "verify_text" else 10.0)
    got, ok, exp = wait_text(c, st, timeout)
    if st.get("as_result"):
        c.result_text = got
    if not ok:
        raise StepError(f"text mismatch: got={got!r} expected={exp}")
    return {"text": (got or "")[:500], "expected": exp}


def a_wait_element(c, st):
    _, how = c.el(st["target"], st.get("timeout", 10.0))
    return {"via": how}


def a_wait_gone(c, st):
    """Gone = a successful lookup that finds nothing. A UIA (COM) error is NOT 'gone': it is retried until the
    timeout and, if the last state was an error, the step fails."""
    timeout = st.get("timeout", 10.0)
    end = c.until(timeout)
    com_errors, last = 0, None
    while True:
        try:
            if not c.find_all(st["target"]):
                c.drop(st["target"])
                return {"com_errors_seen": com_errors}
            last = "present"
        except FindError as ex:
            com_errors += 1
            last = f"uia_error: {ex}"
        if P() > end:
            c.tick()
            if last == "present":
                raise StepError("element still present")
            raise StepError(f"wait_gone: disappearance could not be confirmed ({com_errors} UIA errors, last={last})")
        time.sleep(0.01)


def a_wait_window_title(c, st):
    exp = {k.replace("starts_with", "startswith"): c.tpl(v) for k, v in st.items() if k in ("startswith", "starts_with", "contains", "equals")}
    end = c.until(st.get("timeout", 5.0))
    while True:
        t = c.need_win().CurrentName or ""
        ok = (("startswith" not in exp or t.startswith(exp["startswith"])) and ("contains" not in exp or exp["contains"] in t)
              and ("equals" not in exp or t == exp["equals"]))
        if ok:
            return {"title": t}
        if P() > end:
            c.tick()
            raise StepError(f"window title {t!r} does not match {exp}")
        time.sleep(0.01)


def a_count_children(c, st):
    """Count direct children of target and keep a RuntimeId snapshot (baseline for capture_new_child)."""
    ch = children_of(c, st["target"], st.get("timeout", 5.0))
    name = st.get("save_as", "count")
    c.vars[name] = len(ch)
    c.snaps[name] = [rid_of(x) for x in ch]
    return {"count": len(ch), "save_as": name}


def a_capture_new_child(c, st):
    """Wait until EXACTLY ONE child not in the baseline snapshot exists; remember its RuntimeId (e.g. my new tab)."""
    base = set(c.snaps[st["baseline"]])
    end = c.until(st.get("timeout", 5.0))
    while True:
        ch = children_of(c, st["target"])
        newe = [x for x in ch if rid_of(x) not in base]
        new = [rid_of(x) for x in newe]
        if len(new) > 1:
            raise StepError(f"ambiguous: {len(new)} new children appeared -> cannot tell which one is mine")
        if len(new) == 1:
            # even a single new child is adopted only if it lives in the bound window and in the target app's process
            x = newe[0]
            top = top_hwnd_of(x)
            if top != c.hwnd:
                raise StepError(f"new child belongs to window {hex(top or 0)}, not the bound window {hex(c.hwnd)} -> not adopted")
            epid = x.CurrentProcessId
            ename, _ = proc_info(epid)
            want = expected_process(c, {})
            if not (epid == c.hwnd_pid or epid in child_pids(c.hwnd)) or (want and (ename or "").lower() != want.lower()):
                raise StepError(f"new child process pid={epid} name={ename!r} does not match the bound window / app "
                                f"process {want!r} -> not adopted")
            c.tabs[st["save_as"]] = new[0]
            c.vars[st["save_as"]] = "rid:" + ".".join(map(str, new[0]))
            return {"runtime_id": list(new[0]), "count": len(ch), "baseline_count": len(base),
                    "owner": {"top_hwnd": top, "pid": epid, "process": ename}}
        if P() > end:
            c.tick()
            raise StepError("no new child appeared")
        time.sleep(0.02)


def find_tab(c, tab_list, rid):
    ch = [x for x in children_of(c, tab_list) if rid_of(x) == rid]
    if len(ch) != 1:
        raise StepError(f"my tab (RuntimeId {list(rid)}) found {len(ch)} times -> stopped")
    return ch[0]


def tab_selected(t):
    p = t.GetCurrentPattern(PAT_SelItem)
    return bool(p) and bool(p.QueryInterface(U.IUIAutomationSelectionItemPattern).CurrentIsSelected)


def a_verify_tab_selected(c, st):
    rid = c.tabs[st["tab_var"]]
    end = c.until(st.get("timeout", 3.0))
    while True:
        t = find_tab(c, st["tab_list"], rid)
        if tab_selected(t):
            return {"runtime_id": list(rid), "selected": True}
        if P() > end:
            c.tick()
            raise StepError("the active tab is not my tab -> stopped (nothing typed / saved)")
        time.sleep(0.02)


def a_verify_count(c, st):
    want = st["equals"] if "equals" in st else c.vars[st["equals_var"]] + st.get("offset", 0)
    end = c.until(st.get("timeout", 5.0))
    while True:
        n = len(children_of(c, st["target"]))
        if n == want:
            if st.get("save_as"):
                c.vars[st["save_as"]] = n
            return {"count": n, "expected": want}
        if P() > end:
            c.tick()
            raise StepError(f"count={n} expected={want}")
        time.sleep(0.02)


def a_close_own_tab(c, st):
    """Close ONLY the tab whose RuntimeId was captured by capture_new_child (main check).
    The close button is looked up INSIDE that tab element. Auxiliary guards: title_startswith, expect_count_var."""
    rid = c.tabs[st["tab_var"]]
    t = find_tab(c, st["tab_list"], rid)
    before = len(children_of(c, st["tab_list"]))
    expect = c.vars[st["expect_count_var"]] if "expect_count_var" in st else None
    if expect is not None and before != expect + 1:
        raise StepError(f"refusing to close: tab count {before} != recorded {expect} + 1")
    if not tab_selected(t):
        pat(t, PAT_SelItem, U.IUIAutomationSelectionItemPattern, "SelectionItemPattern").Select()
        end = c.until(2.0)
        while not tab_selected(t):
            if P() > end:
                raise StepError("could not select my tab -> nothing closed")
            time.sleep(0.02)
    title = c.need_win().CurrentName or ""
    if "title_startswith" in st and not title.startswith(c.tpl(st["title_startswith"])):
        raise StepError(f"refusing to close: active title {title!r} does not start with {c.tpl(st['title_startswith'])!r}")
    btn_end = c.until(3.0)
    while True:
        try:
            arr = t.FindAll(SCOPE_DESC, uia.CreateAndCondition(uia.CreatePropertyCondition(PID_AutomationId, "CloseButton"),
                                                               uia.CreatePropertyCondition(PID_ControlType, 50000)))
            n = arr.Length
        except comtypes.COMError:
            n = 0
        if n == 1:
            break
        if n > 1:
            raise StepError("ambiguous: several close buttons inside my tab")
        if P() > btn_end:
            raise StepError("close button of my tab not found -> nothing closed")
        time.sleep(0.02)
    if rid_of(find_tab(c, st["tab_list"], rid)) != rid:   # re-check right before closing
        raise StepError("tab identity changed -> nothing closed")
    pat(arr.GetElement(0), PAT_Invoke, U.IUIAutomationInvokePattern, "InvokePattern").Invoke()
    end = c.until(st.get("timeout", 5.0))
    while True:
        ch = children_of(c, st["tab_list"])
        if all(rid_of(x) != rid for x in ch):
            break
        if P() > end:
            c.tick()
            raise StepError("my tab is still open after close")
        time.sleep(0.02)
    c.vars["tabs_after"] = len(ch)
    return {"closed_runtime_id": list(rid), "closed_title": title, "tabs_before_close": before, "tabs_after": len(ch),
            "expected": expect}


def a_verify_file(c, st):
    path = c.tpl(st["path"])
    want = c.vars[st["equals_var"]] if "equals_var" in st else c.tpl(st["equals"])
    norm = lambda s: s.replace("\r\n", "\n").replace("\r", "\n")
    end = c.until(st.get("timeout", 10.0))
    why = "missing"
    while True:
        if os.path.exists(path):
            try:
                raw = open(path, "rb").read()
                got = raw.decode(st.get("encoding", "utf-8-sig"))
                fresh = (not st.get("modified_after_start")) or os.path.getmtime(path) >= c.t_start_wall - 1
                if norm(got) == norm(want) and fresh:
                    c.vars["file_match"] = True
                    if st.get("as_result"):
                        c.result_text = got
                    return {"path": path, "bytes": len(raw), "match": True, "written_this_run": fresh}
                why = "content differs" if fresh else "file is older than this run"
            except (OSError, UnicodeDecodeError) as ex:
                why = repr(ex)
        if P() > end:
            c.tick()
            c.vars["file_match"] = False
            raise StepError(f"verify_file failed: {why}: {path}")
        time.sleep(0.03)


def a_close_window(c, st):
    """Close exactly ONE HWND: the one this run launched (only_if_launched=true, default) or, with
    only_if_launched=false, the window bound by need_win (unique match). Nothing else is ever closed."""
    if st.get("only_if_launched", True):
        if not c.launched_hwnd:
            return {"closed": False, "reason": "no window was launched by this run"}
        target = c.launched_hwnd
    else:
        c.need_win()
        target = c.hwnd
    if not u32.IsWindow(target):
        return {"closed": False, "reason": "bound window already gone", "hwnd": target}
    if target != c.hwnd:
        raise StepError("internal: bound HWND mismatch")
    c.check_bound()
    g = st.get("max_children")
    if g:
        n = len(children_of(c, g["target"]))
        if n > g["max"]:
            return {"closed": False, "reason": f"guard: {n} children > max {g['max']} (other tabs present) -> window left open"}
    w = uia.ElementFromHandle(target)
    pat(w, PAT_Window, U.IUIAutomationWindowPattern, "WindowPattern").Close()
    end = c.until(st.get("timeout", 5.0))
    while True:
        if not u32.IsWindow(target) or not u32.IsWindowVisible(target):
            c.win = None
            return {"closed": True, "hwnd": target}
        if P() > end:
            c.tick()
            raise StepError("window did not close")
        time.sleep(0.02)


def a_move_window(c, st):
    c.need_win()
    c.check_bound()
    r = c.winrect()
    x = st["x"] if "x" in st else r.left + st.get("dx", 0)
    y = st["y"] if "y" in st else r.top + st.get("dy", 0)
    if not u32.SetWindowPos(c.hwnd, None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010):
        raise StepError(f"SetWindowPos failed (GetLastError={ctypes.get_last_error()})")
    time.sleep(min(st.get("settle_ms", 100) / 1000, max(0.0, c.deadline - P())))
    r2 = c.winrect()
    return {"from": [r.left, r.top], "to": [r2.left, r2.top]}


def a_sleep(c, st):
    time.sleep(min(st["ms"] / 1000, max(0.0, c.deadline - P())))
    c.tick()
    return {}


ACTIONS = {
    "launch": a_launch, "invoke": a_invoke, "set_value": a_set_value, "expand": a_expand, "collapse": a_expand,
    "toggle": a_toggle, "select": a_select, "focus": a_focus, "get_text": a_get_text, "verify_text": a_verify_text,
    "wait_text": a_verify_text, "wait_element": a_wait_element, "wait_gone": a_wait_gone,
    "wait_window_title": a_wait_window_title, "count_children": a_count_children, "capture_new_child": a_capture_new_child,
    "verify_tab_selected": a_verify_tab_selected, "verify_count": a_verify_count,
    "close_own_tab": a_close_own_tab, "verify_file": a_verify_file, "close_window": a_close_window,
    "move_window": a_move_window, "sleep": a_sleep,
}
assert set(ACTIONS) | {"click"} == set(SCHEMA)


# ---------------------------------------------------------------- coord mode click
def verify_list(st):
    v = st.get("verify")
    return [] if not v else (v if isinstance(v, list) else [v])


def read_state(c, vl):
    return tuple(c.read_text(v["target"], v.get("source", "auto")) for v in vl)


def state_ok(c, vl, state):
    return all(text_check(s, expect_of(c, v)) for v, s in zip(vl, state))


def wait_state(c, vl, timeout):
    end = c.until(timeout)
    while True:
        s = read_state(c, vl)
        if state_ok(c, vl, s):
            return s
        if P() > end:
            c.tick()
            return s
        time.sleep(0.004)


def top_hwnd_of(e):
    """HWND of the top-level window the element belongs to (walk the raw view up to the desktop root)."""
    walker = uia.RawViewWalker
    cur = e
    for _ in range(64):
        p = walker.GetParentElement(cur)
        if not alive(p):
            return None
        if uia.CompareElements(p, root):
            return cur.CurrentNativeWindowHandle
        cur = p
    return None


def resolve_click_target(c, spec):
    """Look the element up NOW (no cached coordinates), unique, inside the bound window, visible and enabled."""
    try:
        lst = c.find_all(spec)
    except FindError as ex:
        raise StepError(f"click target lookup failed (UIA error): {ex} -> click NOT sent")
    if not lst:
        raise StepError(f"click target not found: {short(spec)} -> click NOT sent")
    if len(lst) > 1:
        raise StepError(f"ambiguous: {len(lst)} distinct elements match click target {short(spec)} -> click NOT sent")
    e = lst[0]
    top = top_hwnd_of(e)
    if top != c.hwnd:
        raise StepError(f"click target belongs to window {hex(top or 0)}, not the bound window {hex(c.hwnd)} -> click NOT sent")
    b = e.CurrentBoundingRectangle
    if not (b.right > b.left and b.bottom > b.top):
        raise StepError("click target has no rectangle -> click NOT sent")
    if e.CurrentIsOffscreen:
        raise StepError("click target is offscreen -> click NOT sent")
    if not e.CurrentIsEnabled:
        raise StepError("click target is disabled -> click NOT sent")
    return e, (b.left, b.top, b.right, b.bottom)


def hit_matches(pt, rid_e, max_up=4):
    """Element under the point (UIA ElementFromPoint) is the target itself or a descendant of it (<= max_up levels,
    e.g. the text block inside a button). Returns (ok, depth, hit_runtime_id)."""
    h = uia.ElementFromPoint(U.tagPOINT(pt[0], pt[1]))
    cur, first = h, None
    walker = uia.RawViewWalker
    for depth in range(max_up + 1):
        if not alive(cur):
            break
        r = rid_of(cur)
        if first is None:
            first = r
        if r == rid_e:
            return True, depth, list(first)
        cur = walker.GetParentElement(cur)
    return False, None, list(first) if first else None


def click_once(c, st, key, cap):
    """One physical click. Order (fix2):
      1. cumulative limit (ledger, write-ahead reservation; at the cap NOTHING is sent, not even a refront key)
      2. target re-resolved (unique, bound HWND, visible, enabled) + its RuntimeId; point inside the window
      3. hover: SetCursorPos(point) + short wait  (all waiting happens HERE, before the final check)
      4. FINAL CHECK: element RuntimeId unchanged, element under the point == target (RuntimeId), rectangle
         unchanged, WindowFromPoint root == bound HWND, cursor still at the point
      5. immediately SetCursorPos -> SendInput(down+up). No UIA call / wait between 4 and 5.
    Any failed check re-resolves (max 4 passes) or stops, without clicking."""
    c.check_bound()
    n_res = c.ledger.reserve_click(key, cap)      # raises ClickLimitError at the cap (before any input)
    refront, moved = False, 0
    t_resolve = P()
    why = None
    for attempt in range(4):
        c.tick()
        e, rc = resolve_click_target(c, st["target"])
        rid_e = rid_of(e)
        pt = ((rc[0] + rc[2]) // 2, (rc[1] + rc[3]) // 2)
        wr = c.winrect()
        if not (wr.left <= pt[0] < wr.right and wr.top <= pt[1] < wr.bottom):
            raise StepError(f"click point {pt} is outside the bound window -> click NOT sent")
        if c.root_at(*pt) != c.hwnd:
            if attempt >= 2:
                raise StepError(f"target window is not on top at {pt} -> click NOT sent")
            refront = True
            c.foreground()
            time.sleep(0.05)
            continue
        resolve_ms = ms(t_resolve)
        # ---- 3. hover + wait (before the final check)
        if not u32.SetCursorPos(pt[0], pt[1]):
            raise StepError(f"SetCursorPos failed (GetLastError={ctypes.get_last_error()}) -> click NOT sent, stopped")
        time.sleep(0.015)
        c.tick()
        # ---- 4. final check
        t_fc = P()
        if rid_of(e) != rid_e:
            moved += 1; why = "target RuntimeId changed"; continue
        okh, depth, hit_rid = hit_matches(pt, rid_e)
        if not okh:
            moved += 1; why = f"element at the point is not the target (hit RuntimeId {hit_rid})"; continue
        b2 = e.CurrentBoundingRectangle
        if (b2.left, b2.top, b2.right, b2.bottom) != rc:
            moved += 1; why = "target rectangle changed"; continue
        if c.root_at(*pt) != c.hwnd or win_pid(c.hwnd) != c.hwnd_pid:
            moved += 1; why = "bound window not on top at the point"; continue
        cur = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(cur))
        if (cur.x, cur.y) != pt:
            raise StepError(f"cursor moved during the wait ({(cur.x, cur.y)} != {pt}; user input?) -> click NOT sent")
        # ---- 5. input, back to back
        okc = u32.SetCursorPos(pt[0], pt[1])
        n = send_click() if okc else 0
        t_in = P()
        if not okc:
            raise StepError(f"SetCursorPos failed (GetLastError={ctypes.get_last_error()}) -> click NOT sent, stopped")
        if n:
            c.sendinput_clicks += 1
            c.ledger.click_sent(key)
        if n != 2:
            raise StepError(f"SendInput accepted {n}/2 events (GetLastError={ctypes.get_last_error()}) -> stopped")
        time.sleep(st.get("gap_ms", c.ins.get("click_gap_ms", 30)) / 1000)
        return {"pt": list(pt), "win": [wr.left, wr.top], "resolve_ms": resolve_ms, "refront": refront,
                "recheck_moved": moved, "sendinput": n, "runtime_id": list(rid_e), "hit_depth": depth,
                "final_check_to_input_ms": ms(t_fc, t_in), "ledger_attempt": n_res}
    raise StepError(f"target / window kept changing right before the click ({why}) -> click NOT sent")


def run_coord_click(c, st, key):
    """('ok'|'restart', detail).
    - verify already satisfied BEFORE the click -> the click could not be proven -> fails without clicking.
    - after the click: expected state -> ok; unchanged -> re-click; changed-but-wrong -> caller restarts.
    - the number of physical clicks of this step is CUMULATIVE (ledger): cap = min(1 + max_retries, 3) over
      re-clicks, restarts and process restarts."""
    vl = verify_list(st)
    if not vl:
        raise StepError("click without verify is not allowed")
    req = st.get("max_retries", c.ins.get("max_retries", HARD_MAX_RETRIES))
    max_retries = min(req, HARD_MAX_RETRIES)
    cap = min(1 + max_retries, HARD_MAX_CLICKS_PER_STEP)
    vt = st.get("verify_timeout", c.ins.get("verify_timeout", 0.4))
    clicks, tries = [], 0
    lim = {"max_retries_requested": req, "max_retries_effective": max_retries,
           "clicks_cap": {"requested": 1 + req, "effective": cap, "hard_max": HARD_MAX_CLICKS_PER_STEP}}

    def led():
        return dict(c.ledger.step(key))

    while True:
        before = read_state(c, vl)
        if state_ok(c, vl, before):
            ex = StepError(f"verify already satisfied BEFORE the click (pre_value={list(before)}): the click's effect "
                           "cannot be proven -> not treated as success, no click sent")
            ex.detail = dict(lim, clicks=clicks, reclicks=tries, pre_value=list(before), post_value=None, ledger=led())
            raise ex
        try:
            clicks.append(click_once(c, st, key, cap))
        except StepError as ex0:
            ex0.detail = dict(getattr(ex0, "detail", None) or {}, **lim, clicks=clicks, reclicks=tries,
                              pre_value=list(before), ledger=led())
            raise
        after = wait_state(c, vl, vt)
        d = dict(lim, clicks=clicks, reclicks=tries, pre_value=list(before), post_value=list(after), ledger=led())
        if state_ok(c, vl, after):
            return "ok", d
        if after != before:
            return "restart", dict(d, note="wrong element hit")
        if led()["clicks_reserved"] >= cap:
            ex = StepError(f"click had no effect; cumulative physical clicks of this step = {led()['clicks_reserved']} "
                           f"reached the cap {cap} (hard max {HARD_MAX_CLICKS_PER_STEP}): state={list(after)} "
                           f"expected={[expect_of(c, v) for v in vl]}")
            ex.detail = d
            raise ex
        tries += 1
        c.retries += 1


# ---------------------------------------------------------------- runner
def all_specs(steps):
    out = []
    for st in steps:
        if st.get("action") == "click":
            pass   # click targets are always resolved fresh right before the click
        elif isinstance(st.get("target"), dict):
            out.append(st["target"])
        if isinstance(st.get("tab_list"), dict):
            out.append(st["tab_list"])
        for v in verify_list(st):
            out.append(v["target"])
    return out


def run(c, steps_out):
    steps = c.ins["steps"]
    fetched = False
    first_click = next((i for i, s in enumerate(steps) if s.get("action") == "click"), None)
    max_restarts = c.limits["max_restarts"]["effective"]

    def ensure_prefetch(i):
        nonlocal fetched
        if fetched or steps[i].get("action") == "launch":
            return
        fetched = True
        try:
            if c.win is None and not c.window_candidates():
                return
        except FindError:
            return
        s = P()
        n = c.prefetch(all_specs(steps[i:]))
        steps_out.append({"action": "_prefetch", "ok": True, "ms": ms(s),
                          "detail": {"elements_cached": n, "findall_calls": c.findall_calls}})

    i = 0
    while i < len(steps):
        st = steps[i]
        act = st.get("action")
        s = P()
        c.step_begin(i, act, steps_out)          # write-ahead: "step i is being executed"
        try:
            c.tick()
            ensure_prefetch(i)
            if act == "click":
                key = step_key(i, st)
                status, detail = run_coord_click(c, st, key)
                if status == "restart":
                    # cumulative restart count (ledger, written BEFORE jumping back)
                    if not c.ledger.reserve_restart(key, max_restarts):
                        ex = StepError(f"wrong element hit; cumulative restart limit {max_restarts} (effective, hard max "
                                       f"{HARD_MAX_RESTARTS}) reached (ledger restarts={c.ledger.d['restarts']}): "
                                       f"state={detail.get('post_value')}")
                        ex.detail = detail
                        raise ex
                    c.restarts += 1
                    entry = {"action": act, "ok": False, "ms": ms(s),
                             "detail": dict(detail, recovered="restart from first click", step_index=i)}
                    steps_out.append(entry)
                    c.step_end("restarted", steps_out)
                    i = first_click
                    continue
            else:
                detail = ACTIONS[act](c, st)
            steps_out.append({"action": act, "ok": True, "ms": ms(s), "detail": detail})
            c.step_end("done", steps_out)
        except (StepError, comtypes.COMError, KeyError, OSError, TypeError, ValueError, FindError) as ex:
            msg = str(ex) if isinstance(ex, StepError) else repr(ex)
            steps_out.append({"action": act, "ok": False, "ms": ms(s),
                              "detail": dict(getattr(ex, "detail", None) or {}, error=msg, step_index=i)})
            c.step_end("failed", steps_out)
            return False, f"step {i} ({act}): {msg}"
        i += 1
    # whole-run deadline re-checked AFTER the last step: a last step that finished late is not a success
    if P() > c.deadline:
        return False, (f"deadline exceeded: all steps finished but after the whole-run deadline "
                       f"(deadline_sec={c.deadline_sec}, elapsed={round(P() - c.t0, 3)}s) -> not reported as success")
    return True, None


# ---------------------------------------------------------------- failure screenshot (bound HWND only)
class BMIH(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class BMI(ctypes.Structure):
    _fields_ = [("h", BMIH), ("colors", wintypes.DWORD * 4)]


def capture_hwnd(hwnd, out, max_width=1600, quality=80):
    """PrintWindow(hwnd, PW_RENDERFULLCONTENT): the window renders ITSELF into our bitmap, so the image can only
    contain that HWND (not a screen region; overlapping windows are not included)."""
    t = P()
    if not hwnd or not u32.IsWindow(hwnd):
        return {"path": None, "bytes": 0, "error": f"bound window {hex(hwnd or 0)} does not exist"}
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if not (0 < w <= 16384 and 0 < h <= 16384):
        return {"path": None, "bytes": 0, "error": f"bad window size {w}x{h} (minimized?)"}
    hdc = u32.GetDC(None)
    mdc = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
    old = gdi.SelectObject(mdc, bmp)
    try:
        okp = u32.PrintWindow(hwnd, mdc, 2)
        gdi.SelectObject(mdc, old)
        bi = BMI()
        bi.h.biSize, bi.h.biWidth, bi.h.biHeight, bi.h.biPlanes, bi.h.biBitCount = ctypes.sizeof(BMIH), w, -h, 1, 32
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    finally:
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(mdc)
        u32.ReleaseDC(None, hdc)
    if not okp or lines != h:
        return {"path": None, "bytes": 0, "error": f"PrintWindow={okp} GetDIBits lines={lines}/{h}"}
    from PIL import Image
    im = Image.frombuffer("RGB", (w, h), buf.raw, "raw", "BGRX", 0, 1)
    blank = all(lo == hi for lo, hi in im.getextrema())
    if max_width and im.width > max_width:
        im = im.resize((max_width, round(im.height * max_width / im.width)), Image.LANCZOS)
    im.save(out, "WEBP", quality=quality, method=4)
    return {"path": out, "bytes": os.path.getsize(out), "capture_ms": ms(t), "method": "PrintWindow(PW_RENDERFULLCONTENT)",
            "hwnd": hwnd, "pid": win_pid(hwnd), "class": win_class(hwnd), "title": win_title(hwnd),
            "rect": [r.left, r.top, r.right, r.bottom], "size": [w, h], "blank": blank}


def screenshot(c):
    if c is None or not c.hwnd:
        return {"path": None, "bytes": 0, "error": "no bound HWND (window never identified) -> not captured"}
    if not u32.IsWindow(c.hwnd):
        return {"path": None, "bytes": 0, "error": f"bound window {hex(c.hwnd)} no longer exists -> not captured"}
    now_pid = win_pid(c.hwnd)
    if now_pid != c.hwnd_pid:
        return {"path": None, "bytes": 0, "error": f"bound HWND {hex(c.hwnd)} now belongs to pid {now_pid}, bound pid "
                                                   f"{c.hwnd_pid} -> another window, not captured"}
    stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
    out = os.path.join(HERE, f"gui_fast_fail_{stamp}_{(c.execution_id or 'x')[:8]}.webp")
    try:
        return capture_hwnd(c.hwnd, out)
    except Exception as ex:
        return {"path": None, "bytes": 0, "error": f"capture failed: {ex!r}"}


# ---------------------------------------------------------------- main
def write_result(path, res):
    line = json.dumps(res, ensure_ascii=False)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(line)
    os.replace(tmp, path)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(line)


def main():
    with ExitStack() as resources:
        return execute(resources)


def execute(resources):
    a = sys.argv[1:]
    if len(a) < 2:
        print("usage: python gui_fast.py <instruction.json> <result.json> [--progress <file>] [--expect-request-id <id>]")
        return 2
    ins_path, res_path, opts = a[0], a[1], a[2:]
    progress_path, expect_rid, ledger_dir = None, None, None
    while opts:
        if opts[0] == "--progress" and len(opts) > 1:
            progress_path, opts = opts[1], opts[2:]
        elif opts[0] == "--expect-request-id" and len(opts) > 1:
            expect_rid, opts = opts[1], opts[2:]
        elif opts[0] == "--ledger-dir" and len(opts) > 1:
            ledger_dir, opts = opts[1], opts[2:]
        else:
            print(f"unknown option {opts[0]!r}")
            return 2
    t0 = P()
    res = {"ok": False, "request_id": None, "execution_id": uuid.uuid4().hex,
           "executed_at": now_iso(),
           "mode": None, "steps": [], "total_ms": 0, "result_text": None, "retries": 0, "restarts": 0, "screenshot": None}
    # ---- phase 1: load + validate. On any error NOTHING is executed.
    ins_sha = None
    try:
        with open(ins_path, "rb") as f:
            ins_sha = hashlib.sha256(f.read()).hexdigest()
        ins = load_strict(ins_path)
        errs, limits = validate(ins)
    except Exception as ex:
        ins, errs, limits = None, [f"instruction JSON rejected: {ex}"], {}
    res["instruction_sha256"] = ins_sha
    if isinstance(ins, dict):
        r0 = ins.get("request_id")
        res["request_id"] = norm_rid(r0) if isinstance(r0, str) and RID_RE.fullmatch(r0) else None
        res["mode"] = ins.get("mode") if isinstance(ins.get("mode"), str) else None
    if expect_rid is not None and (res["request_id"] is None or res["request_id"] != norm_rid(expect_rid)):
        errs.append(f"request_id: {res['request_id']!r} differs from the runner's request id {expect_rid!r}")
    res["limits"] = limits
    ledger = None
    if not errs:
        ldir, lhow = ledger_dir_for(ins_path, res["request_id"], ledger_dir)
        try:
            os.makedirs(ldir, exist_ok=True)
            ledger = resources.enter_context(locked_ledger(
                os.path.join(ldir, "attempts.json"), res["request_id"], ins_sha))
            ledger.begin_run(res["execution_id"])
            res["ledger"] = {"path": ledger.path, "location": lhow}
            if progress_path is None:
                progress_path = os.path.join(ldir, "progress.json")
        except (LedgerError, OSError) as ex:
            errs.append(f"attempts ledger: {ex}")
    if errs:
        res["error"] = "validation: " + "; ".join(errs[:30])
        res["validation_errors"] = errs
        res["executed_steps"] = 0
        res["total_ms"] = ms(t0)
        write_result(res_path, res)
        return 1
    # ---- phase 2: execute
    c = None
    try:
        initialize_uia()
        c = Ctx(ins, limits, progress_path, res["execution_id"], ledger)
        res["request_id"] = c.rid
        if c.mode == "coord":
            c.cur0 = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(c.cur0))
        ok, err = run(c, res["steps"])
        res["ok"] = ok
        if err:
            res["error"] = err
    except Exception as ex:
        res["error"] = str(ex) if isinstance(ex, StepError) else repr(ex)
    if c is not None:
        if c.cur0 is not None:
            u32.SetCursorPos(c.cur0.x, c.cur0.y)
        res["result_text"] = c.result_text
        res["retries"] = c.retries
        res["restarts"] = c.restarts
        res["vars"] = c.vars
        res["findall_calls"] = c.findall_calls
        res["lazy_finds"] = c.lazy_finds
        res["bound"] = {"hwnd": c.hwnd, "pid": c.hwnd_pid, "launched_hwnd": c.launched_hwnd}
        res["sendinput_clicks"] = c.sendinput_clicks
        if c.ledger is not None:
            res["cumulative_clicks"] = c.ledger.d["steps"]
            res["cumulative_restarts"] = c.ledger.d["restarts"]
            res["ledger"]["loaded_before_run"] = {"restarts": c.ledger.loaded_restarts, "steps": c.ledger.loaded_clicks}
            res["ledger"]["runs"] = c.ledger.d.get("runs")
        res["limits"] = dict(limits, clicks_per_step={"hard_max": HARD_MAX_CLICKS_PER_STEP,
                                                      "effective_default": min(1 + limits["max_retries"]["effective"],
                                                                               HARD_MAX_CLICKS_PER_STEP)})
    res["executed_steps"] = len([s for s in res["steps"] if not s["action"].startswith("_")])
    res["total_ms"] = ms(t0)          # work time; the failure screenshot below is not included
    res["screenshot"] = None if res["ok"] else screenshot(c)
    write_result(res_path, res)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
