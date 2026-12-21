"""提醒设置菜单与大模型提醒工具（1.7.0）的单元测试。

测试分三部分：
1. `alert_logic` 里的纯逻辑：预设、菜单渲染、菜单输入解析、大模型工具参数解析；
2. `main.py` 里的 `/icbc_set` 一步直达与多轮交互、多人群聊隔离、新指令自动退出；
3. 两个大模型工具与既有指令的回归。

`main.py` 依赖 AstrBot，本文件注入一套轻量 stub：`session_waiter` 按真实框架的
`FILTERS` / `USER_SESSIONS` 路由机制实现（含自定义 SessionFilter），因此「同群两人
并发」「不同群并发」这类隔离用例是真的按会话键派发事件，而不是提前写死的脚本。
全部测试只用标准库。
"""

import asyncio
import functools
import importlib.util
import inspect
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

PACKAGE_NAME = "icbc_plugin_under_test"
EMOJI_PATTERN = __import__("re").compile("[\U0001f000-\U0001faff\u2600-\u27bf\ufe0f]")


# --------------------------------------------------------------------------
# 虚拟 astrbot 模块
# --------------------------------------------------------------------------


class FakeLogger:
    """收集日志，避免依赖真实 logger。"""

    def __init__(self):
        self.records = []

    def _log(self, level, message, *args, **kwargs):
        self.records.append((level, str(message)))

    def info(self, message, *args, **kwargs):
        self._log("info", message)

    def warning(self, message, *args, **kwargs):
        self._log("warning", message)

    def error(self, message, *args, **kwargs):
        self._log("error", message)

    def debug(self, message, *args, **kwargs):
        self._log("debug", message)


FILTER_CALLS = []


class FakeFilter:
    """只记录装饰器参数，保持被装饰函数原样。"""

    @staticmethod
    def dispatch_menu(handler, event):
        action = inspect.signature(handler).parameters["action"]
        tokens = event.message_str.split()[1:]
        value = " ".join(tokens) if action.annotation is MAIN.GreedyStr else tokens[0]
        return handler(event, value)

    class EventMessageType:
        ALL = "all"

    @staticmethod
    def command(*args, **kwargs):
        def decorator(func):
            FILTER_CALLS.append(("command", args[0] if args else kwargs.get("name")))
            return func

        return decorator

    @staticmethod
    def event_message_type(message_type):
        def decorator(func):
            return func

        return decorator

    @staticmethod
    def llm_tool(name=None, **kwargs):
        def decorator(func):
            FILTER_CALLS.append(("llm_tool", name or func.__name__))
            return func

        return decorator

    @staticmethod
    def on_llm_request(**kwargs):
        def decorator(func):
            FILTER_CALLS.append(("on_llm_request", func.__name__))
            return func

        return decorator


class FakePlain:
    def __init__(self, text=""):
        self.text = text

    @classmethod
    def fromFileSystem(cls, path):
        return cls(path)


class FakeImage(FakePlain):
    pass


class FakeMessageChain:
    def __init__(self, chain=None):
        self.chain = chain or []


class FakeStar:
    def __init__(self, context=None):
        self.context = context


class FakeContext:
    """模拟 AstrBot Context 中本插件用到的最小子集。"""

    def __init__(self, wake_prefix=("/",)):
        self.routes = {}
        self.platform_manager = None
        self.conversation_manager = None
        self._config = {"wake_prefix": list(wake_prefix)}

    def register_web_api(self, path, handler, methods, desc):
        self.routes[path] = (handler, methods)

    def get_config(self, umo=None):
        return self._config


class FakeStarTools:
    data_dir = None

    @staticmethod
    def get_data_dir(plugin_name=None, *args, **kwargs):
        if FakeStarTools.data_dir is None:
            raise RuntimeError("测试未设置数据目录")
        return Path(FakeStarTools.data_dir)


class FakeRequest:
    query = {}

    @staticmethod
    async def json(default=None):
        return dict(default or {})


# --------------------------------------------------------------------------
# 会话控制器 stub：按 FILTERS / USER_SESSIONS 路由，贴近真实框架行为
# --------------------------------------------------------------------------


class StubSessionFilter:
    """对应 astrbot 的 SessionFilter 抽象基类。"""

    def filter(self, event):
        raise NotImplementedError


class StubDefaultSessionFilter(StubSessionFilter):
    def filter(self, event):
        return event.unified_msg_origin


class StubController:
    """替代真实的 SessionController：stop / keep / future 语义保持一致。"""

    def __init__(self):
        self.stopped = False
        self.timed_out = False
        self.keeps = []
        self.stop_error = None
        try:
            self.future = asyncio.get_running_loop().create_future()
        except RuntimeError:  # 非事件循环里构造时留空，register_wait 会补
            self.future = None

    def stop(self, error=None):
        self.stopped = True
        self.stop_error = error
        if self.future is not None and not self.future.done():
            if error:
                self.future.set_exception(error)
            else:
                self.future.set_result(None)

    def keep(self, timeout=0, reset_timeout=False):
        self.keeps.append((timeout, reset_timeout))

    def expire(self):
        """测试辅助：模拟等待超时。"""
        self.timed_out = True
        if self.future is not None and not self.future.done():
            self.future.set_result(None)


STUB_SESSIONS = {}
STUB_FILTERS = []
# 记录每次派发实际触发过的会话键，用来断言「单发一次只触发一次」
STUB_TRIGGER_LOG = []


class StubSessionWaiter:
    def __init__(self, session_filter, session_id, record_history_chains=False):
        self.session_filter = session_filter
        self.session_id = session_id
        self.handler = None
        self.record_history_chains = record_history_chains
        self.session_controller = StubController()
        self._lock = asyncio.Lock()

    async def register_wait(self, handler, timeout=30):
        self.handler = handler
        STUB_SESSIONS[self.session_id] = self
        controller = self.session_controller
        if controller.future is None:
            controller.future = asyncio.get_running_loop().create_future()
        try:
            controller.keep(timeout, reset_timeout=True)
            await controller.future
        finally:
            STUB_SESSIONS.pop(self.session_id, None)
        if controller.timed_out:
            raise TimeoutError("等待超时")
        return None


def stub_session_waiter(timeout=30, record_history_chains=False):
    """对应 @session_waiter：注册 handler 并等待输入或超时。"""

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(event, session_filter=None, *args, **kwargs):
            if not session_filter:
                session_filter = StubDefaultSessionFilter()
            if not isinstance(session_filter, StubSessionFilter):
                raise ValueError("session_filter 必须是 SessionFilter")
            session_id = session_filter.filter(event)
            STUB_FILTERS.append(session_filter)
            waiter = StubSessionWaiter(
                session_filter, session_id, record_history_chains
            )
            waiter.timeout = timeout
            try:
                return await waiter.register_wait(func, timeout)
            finally:
                try:
                    STUB_FILTERS.remove(session_filter)
                except ValueError:
                    pass

        return wrapper

    return decorator


async def stub_trigger(event) -> int:
    """模拟 AstrBot 4.29.0 的 `handle_session_control_agent`。

    真实实现会 **遍历全部已注册的 FILTERS 且不提前 return/break**，每个 filter
    返回的键一旦命中 USER_SESSIONS 就触发对应 waiter、把事件标记为已停止，然后继续
    遍历下一个 filter。这里保持完全一致，才能复现「同一个 waiter 被触发两次」。
    返回本次派发实际触发了几次。
    """
    triggered = 0
    for session_filter in list(STUB_FILTERS):
        key = session_filter.filter(event)
        waiter = STUB_SESSIONS.get(key) if key else None
        if waiter is None:
            continue
        controller = waiter.session_controller
        if controller.future.done():
            continue
        async with waiter._lock:
            if not controller.future.done():
                try:
                    await waiter.handler(controller, event)
                except Exception as exc:
                    controller.stop(exc)
        event.stop_event()
        triggered += 1
        STUB_TRIGGER_LOG.append((key, event))
    return triggered


def install_astrbot_stubs():
    """把虚拟 astrbot 模块写入 sys.modules。"""
    logger = FakeLogger()
    modules = {
        name: types.ModuleType(name)
        for name in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.event",
            "astrbot.api.message_components",
            "astrbot.api.provider",
            "astrbot.api.star",
            "astrbot.api.util",
            "astrbot.api.web",
            "astrbot.core",
            "astrbot.core.message",
            "astrbot.core.message.message_event_result",
            "astrbot.core.star",
            "astrbot.core.star.filter",
            "astrbot.core.star.filter.command",
            "astrbot.core.utils",
            "astrbot.core.utils.session_waiter",
        )
    }
    for name, module in modules.items():
        sys.modules[name] = module

    modules["astrbot"].__path__ = []
    modules["astrbot.api"].__path__ = []
    modules["astrbot.api"].logger = logger

    event_module = modules["astrbot.api.event"]
    event_module.AstrMessageEvent = object
    event_module.filter = FakeFilter

    components = modules["astrbot.api.message_components"]
    components.Image = FakeImage
    components.Plain = FakePlain

    class FakeProviderRequest:
        def __init__(self, prompt="", system_prompt="", func_tool=None):
            self.prompt = prompt
            self.system_prompt = system_prompt
            self.func_tool = func_tool

    modules["astrbot.api.provider"].ProviderRequest = FakeProviderRequest

    star_module = modules["astrbot.api.star"]
    star_module.Context = FakeContext
    star_module.Star = FakeStar
    star_module.StarTools = FakeStarTools

    def register(*args, **kwargs):
        def decorator(cls):
            return cls

        return decorator

    star_module.register = register

    web_module = modules["astrbot.api.web"]
    web_module.error_response = lambda message: {"error": message}
    web_module.json_response = lambda payload: payload
    web_module.request = FakeRequest

    modules["astrbot.core.message.message_event_result"].MessageChain = FakeMessageChain
    command_module = modules["astrbot.core.star.filter.command"]

    class StubGreedyStr(str):
        """对应 astrbot 的 GreedyStr 标记类（真实框架里是 str 的子类）。"""

    command_module.GreedyStr = StubGreedyStr

    # 公开位置（astrbot.api.util）不导出 SessionFilter，用来验证回退分支
    public_util = modules["astrbot.api.util"]
    public_util.SessionController = StubController
    public_util.session_waiter = stub_session_waiter

    fallback = modules["astrbot.core.utils.session_waiter"]
    fallback.SessionController = StubController
    fallback.SessionFilter = StubSessionFilter
    fallback.session_waiter = stub_session_waiter
    return logger


def load_plugin_modules():
    """把插件目录当作包加载，返回 (alert_logic, main)。"""
    install_astrbot_stubs()

    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PACKAGE_NAME] = package

    chart_stub = types.ModuleType(f"{PACKAGE_NAME}.chart_generator")

    class FakeChartGenerator:
        @staticmethod
        def generate(*args, **kwargs):
            return None

    chart_stub.ExchangeRateChartGenerator = FakeChartGenerator
    sys.modules[f"{PACKAGE_NAME}.chart_generator"] = chart_stub

    alert_spec = importlib.util.spec_from_file_location(
        f"{PACKAGE_NAME}.alert_logic", PLUGIN_DIR / "alert_logic.py"
    )
    alert_module = importlib.util.module_from_spec(alert_spec)
    sys.modules[f"{PACKAGE_NAME}.alert_logic"] = alert_module
    alert_spec.loader.exec_module(alert_module)

    main_spec = importlib.util.spec_from_file_location(
        f"{PACKAGE_NAME}.main", PLUGIN_DIR / "main.py"
    )
    main_module = importlib.util.module_from_spec(main_spec)
    sys.modules[f"{PACKAGE_NAME}.main"] = main_module
    main_spec.loader.exec_module(main_module)
    return alert_module, main_module


ALERT, MAIN = load_plugin_modules()

DEFAULT_MENU = """提醒设置（回复序号修改，0 退出）：
1. 防刷屏：已开启
2. 重复提醒：关闭（回复 2 轮换，或 "2 4" 设间隔）
3. 免打扰：已关闭 · 23:00-08:00（回复 3 开启，或 "3 22:30-07:30" 改时段）
4. 波动提醒：已关闭
5. 快捷预设：回复 "5 安静" / "5 默认" / "5 高频"
   （安静=防刷屏+免打扰｜默认=仅防刷屏｜高频=防刷屏+波动+2h重复）
6. 查看波动状态
0. 退出"""


# --------------------------------------------------------------------------
# alert_logic 纯逻辑
# --------------------------------------------------------------------------


class PresetTests(unittest.TestCase):
    def test_presets_match_contract(self):
        self.assertEqual(ALERT.REPEAT_CYCLE, (0, 2, 4, 8))
        self.assertEqual(set(ALERT.NOTIFY_PRESETS), {"安静", "默认", "高频"})
        self.assertEqual(
            ALERT.NOTIFY_PRESETS["安静"],
            {
                "anti_spam": True,
                "repeat_hours": 0,
                "quiet_enabled": True,
                "volatility": False,
            },
        )
        self.assertEqual(
            ALERT.NOTIFY_PRESETS["默认"],
            {
                "anti_spam": True,
                "repeat_hours": 0,
                "quiet_enabled": False,
                "volatility": False,
            },
        )
        self.assertEqual(
            ALERT.NOTIFY_PRESETS["高频"],
            {
                "anti_spam": True,
                "repeat_hours": 2,
                "quiet_enabled": False,
                "volatility": True,
            },
        )

    def test_presets_do_not_override_quiet_range(self):
        for name in ALERT.NOTIFY_PRESETS:
            self.assertNotIn("quiet_start", ALERT.NOTIFY_PRESETS[name])
            self.assertNotIn("quiet_end", ALERT.NOTIFY_PRESETS[name])

    def test_resolve_preset(self):
        name, patch = ALERT.resolve_preset("  安静 ")
        self.assertEqual(name, "安静")
        self.assertEqual(patch, ALERT.NOTIFY_PRESETS["安静"])
        self.assertIsNot(patch, ALERT.NOTIFY_PRESETS["安静"])
        patch["anti_spam"] = False
        self.assertTrue(ALERT.NOTIFY_PRESETS["安静"]["anti_spam"])

    def test_resolve_preset_unknown(self):
        self.assertIsNone(ALERT.resolve_preset("安静一下"))
        self.assertIsNone(ALERT.resolve_preset(""))
        self.assertIsNone(ALERT.resolve_preset(None))


class FormatAlertMenuTests(unittest.TestCase):
    def test_default_menu(self):
        self.assertEqual(ALERT.format_alert_menu({}), DEFAULT_MENU)

    def test_menu_has_no_emoji(self):
        menu = ALERT.format_alert_menu(
            {"quiet_enabled": True, "volatility": True},
            quiet_now=True,
            pending_count=2,
            fast_currencies=["美元"],
            feedback="已切换为「安静」预设。",
        )
        self.assertIsNone(EMOJI_PATTERN.search(menu))

    def test_feedback_first_then_status(self):
        menu = ALERT.format_alert_menu(
            {"anti_spam": False},
            quiet_now=True,
            pending_count=3,
            fast_currencies=["美元", "欧元"],
            feedback="已关闭防刷屏。",
        )
        self.assertTrue(menu.startswith("已关闭防刷屏。\n\n当前："))
        self.assertIn(
            "当前：免打扰中 · 待汇总 3 条 · 加速中：美元、欧元\n\n"
            "提醒设置（回复序号修改，0 退出）：",
            menu,
        )

    def test_repeat_line_and_anti_spam_hint(self):
        menu = ALERT.format_alert_menu({"anti_spam": False, "repeat_hours": 4})
        self.assertIn("1. 防刷屏：已关闭", menu)
        self.assertIn(
            '2. 重复提醒：每 4 小时（回复 2 轮换，或 "2 4" 设间隔），'
            "防刷屏关闭时不生效",
            menu,
        )

    def test_quiet_line_switches_action_word(self):
        enabled_menu = ALERT.format_alert_menu(
            {"quiet_enabled": True, "quiet_start": "22:30", "quiet_end": "07:30"}
        )
        self.assertIn(
            "3. 免打扰：已开启 · 22:30-07:30（回复 3 关闭，"
            '或 "3 22:30-07:30" 改时段）',
            enabled_menu,
        )
        disabled_menu = ALERT.format_alert_menu({"quiet_enabled": False})
        self.assertIn("3. 免打扰：已关闭 · 23:00-08:00（回复 3 开启", disabled_menu)

    def test_partial_and_invalid_settings_fall_back_to_defaults(self):
        menu = ALERT.format_alert_menu(
            {"repeat_hours": "abc", "quiet_start": "25:00", "quiet_end": "??"}
        )
        self.assertIn("2. 重复提醒：关闭", menu)
        self.assertIn("23:00-08:00", menu)

    def test_huge_repeat_hours_does_not_crash(self):
        menu = ALERT.format_alert_menu({"repeat_hours": 10**400})
        self.assertIn("2. 重复提醒：关闭", menu)

    def test_pending_count_ignores_non_numeric(self):
        menu = ALERT.format_alert_menu({}, pending_count="abc")
        self.assertNotIn("待汇总", menu)

    def test_quiet_status_uses_given_now(self):
        settings = {
            "quiet_enabled": True,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
        }
        in_quiet = alert_quiet(settings, datetime(2026, 1, 1, 23, 30))
        out_quiet = alert_quiet(settings, datetime(2026, 1, 1, 12, 0))
        self.assertTrue(in_quiet)
        self.assertFalse(out_quiet)


def alert_quiet(settings, now):
    """固定时钟下判定免打扰状态，避免依赖真实 datetime.now()。"""
    return ALERT.quiet_active(ALERT.effective_notify(settings), now)


class ParseMenuActionTests(unittest.TestCase):
    def test_exit_words(self):
        for text in ("0", "退出", "取消", "q", "Q", "quit", "Exit", " 0 "):
            self.assertEqual(
                ALERT.parse_menu_action(text, {}),
                {"action": "exit", "reason": "user"},
                text,
            )

    def test_command_exit(self):
        self.assertEqual(
            ALERT.parse_menu_action("/icbc_list", {}),
            {"action": "exit", "reason": "command"},
        )

    def test_direct_presets(self):
        for text, name in (
            ("安静", "安静"),
            (" 默认 ", "默认"),
            ("高频", "高频"),
            ("5 安静", "安静"),
            ("5 默认", "默认"),
            ("5 高频", "高频"),
        ):
            result = ALERT.parse_menu_action(text, {})
            self.assertEqual(result["action"], "patch", text)
            self.assertEqual(result["patch"], ALERT.NOTIFY_PRESETS[name], text)
            self.assertEqual(result["summary"], f"已切换为「{name}」预设。", text)

    def test_preset_missing_or_unknown_argument(self):
        for text in ("5", "5 超高频", "5 未知"):
            result = ALERT.parse_menu_action(text, {})
            self.assertEqual(result["action"], "error", text)
            self.assertIn("5 的用法", result["message"])

    def test_anti_spam_toggle_and_explicit(self):
        self.assertEqual(
            ALERT.parse_menu_action("1", {"anti_spam": True})["patch"],
            {"anti_spam": False},
        )
        self.assertEqual(
            ALERT.parse_menu_action("1", {"anti_spam": False})["patch"],
            {"anti_spam": True},
        )
        for text in ("1 off", "1 关", "1 关闭", "1 OFF"):
            self.assertEqual(
                ALERT.parse_menu_action(text, {})["patch"], {"anti_spam": False}, text
            )
        for text in ("1 on", "1 开", "1 开启"):
            self.assertEqual(
                ALERT.parse_menu_action(text, {})["patch"], {"anti_spam": True}, text
            )
        self.assertEqual(ALERT.parse_menu_action("1 abc", {})["action"], "error")

    def test_repeat_cycle(self):
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 0})["patch"],
            {"repeat_hours": 2.0},
        )
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 2})["patch"],
            {"repeat_hours": 4.0},
        )
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 4})["patch"],
            {"repeat_hours": 8.0},
        )
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 8})["patch"],
            {"repeat_hours": 0.0},
        )
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 3})["patch"],
            {"repeat_hours": 0.0},
        )
        # 非法存量值会被 effective_notify 归零，再按序列轮换到 2 小时
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": "bad"})["patch"],
            {"repeat_hours": 2.0},
        )

    def test_repeat_summary(self):
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 0})["summary"],
            "重复提醒已改为每 2 小时。",
        )
        self.assertEqual(
            ALERT.parse_menu_action("2", {"repeat_hours": 8})["summary"],
            "重复提醒已关闭。",
        )

    def test_repeat_explicit_value(self):
        self.assertEqual(
            ALERT.parse_menu_action("2 5", {})["patch"], {"repeat_hours": 5.0}
        )
        self.assertEqual(
            ALERT.parse_menu_action("2 0", {})["patch"], {"repeat_hours": 0.0}
        )
        for text in ("2 73", "2 -1", "2 abc"):
            self.assertEqual(ALERT.parse_menu_action(text, {})["action"], "error", text)

    def test_repeat_rejects_huge_number(self):
        result = ALERT.parse_menu_action("2 999999999999999999999999", {})
        self.assertEqual(result["action"], "error")

    def test_quiet_toggle_and_range(self):
        self.assertEqual(
            ALERT.parse_menu_action("3", {"quiet_enabled": False})["patch"],
            {"quiet_enabled": True},
        )
        self.assertEqual(
            ALERT.parse_menu_action("3", {"quiet_enabled": True})["patch"],
            {"quiet_enabled": False},
        )
        for text in ("3 off", "3 关", "3 关闭"):
            self.assertEqual(
                ALERT.parse_menu_action(text, {})["patch"],
                {"quiet_enabled": False},
                text,
            )
        result = ALERT.parse_menu_action("3 22:30-07:30", {})
        self.assertEqual(
            result["patch"],
            {
                "quiet_start": "22:30",
                "quiet_end": "07:30",
            },
        )
        self.assertEqual(result["summary"], "免打扰时段已改为 22:30-07:30。")

    def test_quiet_invalid_range(self):
        for text in ("3 25:00-07:00", "3 10:00-10:00", "3 22:30", "3 abc"):
            self.assertEqual(ALERT.parse_menu_action(text, {})["action"], "error", text)

    def test_volatility_toggle(self):
        self.assertEqual(
            ALERT.parse_menu_action("4", {"volatility": False})["patch"],
            {"volatility": True},
        )
        self.assertEqual(
            ALERT.parse_menu_action("4 off", {})["patch"], {"volatility": False}
        )
        self.assertEqual(
            ALERT.parse_menu_action("4 on", {})["patch"], {"volatility": True}
        )
        self.assertEqual(ALERT.parse_menu_action("4 maybe", {})["action"], "error")

    def test_vol_status(self):
        self.assertEqual(ALERT.parse_menu_action("6", {}), {"action": "vol_status"})

    def test_unknown_and_empty_input(self):
        for text in ("", "   ", "7", "abc", "0 1", "1.5"):
            self.assertEqual(ALERT.parse_menu_action(text, {})["action"], "error", text)
        self.assertIn("无法识别", ALERT.parse_menu_action("abc", {})["message"])


class BuildLlmNotifyPatchTests(unittest.TestCase):
    def test_nothing_given(self):
        with self.assertRaises(ValueError) as ctx:
            ALERT.build_llm_notify_patch()
        self.assertEqual(str(ctx.exception), "未指定需要修改的提醒设置项。")

    def test_blank_strings_are_not_changes(self):
        with self.assertRaises(ValueError):
            ALERT.build_llm_notify_patch(
                preset="  ",
                anti_spam=" ",
                repeat_hours="",
                quiet_enabled="\t",
                quiet_range=" ",
                volatility="",
            )

    def test_preset_only(self):
        patch, summary = ALERT.build_llm_notify_patch(preset="安静")
        self.assertEqual(
            patch,
            {
                "anti_spam": True,
                "repeat_hours": 0.0,
                "quiet_enabled": True,
                "volatility": False,
            },
        )
        self.assertTrue(summary.startswith("已应用「安静」预设；"))
        self.assertIn("免打扰已开启", summary)

    def test_unknown_preset(self):
        with self.assertRaises(ValueError) as ctx:
            ALERT.build_llm_notify_patch(preset="超高频")
        self.assertIn("未知预设", str(ctx.exception))

    def test_quiet_range_only_does_not_touch_switch(self):
        """回归：只传时段时不得写入 quiet_enabled（不能意外开启免打扰）。"""
        patch, summary = ALERT.build_llm_notify_patch(quiet_range="22:30-07:30")
        self.assertEqual(
            patch, {"quiet_start": "22:30", "quiet_end": "07:30"}
        )
        self.assertNotIn("quiet_enabled", patch)
        self.assertIn("免打扰时段改为 22:30-07:30", summary)
        self.assertIn("未改动免打扰开关", summary)

    def test_quiet_range_with_preset_keeps_preset_switch(self):
        patch, _ = ALERT.build_llm_notify_patch(
            preset="安静", quiet_range="22:30-07:30"
        )
        self.assertTrue(patch["quiet_enabled"])
        self.assertEqual(patch["quiet_start"], "22:30")

        patch, _ = ALERT.build_llm_notify_patch(
            preset="高频", quiet_range="22:30-07:30"
        )
        self.assertFalse(patch["quiet_enabled"])
        self.assertEqual(patch["quiet_start"], "22:30")

    def test_explicit_quiet_switch_wins(self):
        patch, _ = ALERT.build_llm_notify_patch(
            quiet_range="23:30-06:30", quiet_enabled="off"
        )
        self.assertFalse(patch["quiet_enabled"])
        patch_on, _ = ALERT.build_llm_notify_patch(
            quiet_range="23:30-06:30", quiet_enabled="on"
        )
        self.assertTrue(patch_on["quiet_enabled"])

    def test_quiet_range_invalid(self):
        for value in ("25:00-07:00", "10:00-10:00", "22:30"):
            with self.assertRaises(ValueError, msg=value):
                ALERT.build_llm_notify_patch(quiet_range=value)

    def test_switch_values(self):
        true_values = (True, "on", "ON", "开启", "开", "true", "True", "1")
        false_values = (False, "off", "OFF", "关闭", "关", "false", "False", "0")
        for value in true_values:
            patch, _ = ALERT.build_llm_notify_patch(anti_spam=value)
            self.assertIs(patch["anti_spam"], True, repr(value))
        for value in false_values:
            patch, _ = ALERT.build_llm_notify_patch(anti_spam=value)
            self.assertIs(patch["anti_spam"], False, repr(value))
        with self.assertRaises(ValueError):
            ALERT.build_llm_notify_patch(volatility="maybe")

    def test_repeat_hours_values(self):
        for value, expected in ((4, 4.0), ("8", 8.0), (0, 0.0), (1.5, 1.5)):
            patch, _ = ALERT.build_llm_notify_patch(repeat_hours=value)
            self.assertEqual(patch["repeat_hours"], expected, repr(value))
        for value in (73, -1, "abc"):
            with self.assertRaises(ValueError, msg=repr(value)):
                ALERT.build_llm_notify_patch(repeat_hours=value)

    def test_repeat_hours_rejects_bool(self):
        """回归：True/False 不能被当成 1/0 小时。"""
        for value in (True, False):
            with self.assertRaises(ValueError) as ctx:
                ALERT.build_llm_notify_patch(repeat_hours=value)
            self.assertIn("必须是数字", str(ctx.exception))

    def test_repeat_hours_rejects_huge_int(self):
        """回归：超大整数不能抛 OverflowError，要给出可读错误。"""
        for value in (10**30, 10**400, "999999999999999999999999999999"):
            with self.assertRaises(ValueError) as ctx:
                ALERT.build_llm_notify_patch(repeat_hours=value)
            self.assertIn("0 到 72 小时之间", str(ctx.exception))

    def test_combined_parameters(self):
        patch, summary = ALERT.build_llm_notify_patch(
            anti_spam="off", repeat_hours="4", volatility="on"
        )
        self.assertEqual(
            patch,
            {"anti_spam": False, "repeat_hours": 4.0, "volatility": True},
        )
        self.assertIn("防刷屏已关闭", summary)
        self.assertIn("重复提醒改为每 4 小时", summary)
        self.assertIn("波动提醒已开启", summary)


# --------------------------------------------------------------------------
# 测试用的消息事件与方法
# --------------------------------------------------------------------------


class FakeMessageObj:
    """对应 AstrBotMessage：message_str 是平台原始文本（不会被剥唤醒前缀）。"""

    def __init__(self, message_str=""):
        self.message_str = message_str
        self.message = []


class FakeEvent:
    def is_admin(self):
        return False

    """模拟 AstrMessageEvent；`no_message_obj=True` 复现 message_obj 缺失的场景。"""

    def __init__(
        self,
        umo="",
        text="",
        sender="",
        raw_text=None,
        group_id="",
        no_message_obj=False,
    ):
        self.unified_msg_origin = umo
        self.message_str = text
        self.message_obj = (
            None if no_message_obj else FakeMessageObj(text if raw_text is None else raw_text)
        )
        self._sender = sender
        self._group_id = group_id
        self.sent = []
        self.stop_event_calls = 0
        self._extras = {}
        # 测试可在发送期间插入副作用（如模拟 I/O 期间超时）
        self.send_hook = None

    def get_sender_id(self):
        return self._sender

    def get_group_id(self):
        return self._group_id

    def plain_result(self, text):
        return ("plain", text)

    def image_result(self, path):
        return ("image", path)

    async def send(self, result):
        if self.send_hook is not None:
            self.send_hook(result)
        self.sent.append(result)

    def stop_event(self):
        self.stop_event_calls += 1

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_activated_commands(self, *names):
        """模拟 waking_check 写入的已激活指令处理器（带别名与完整指令名）。"""

        class _CommandFilter:
            def __init__(self, name):
                self._name = name

            def get_complete_command_names(self):
                return [self._name]

        class _Handler:
            def __init__(self, name):
                self.event_filters = [_CommandFilter(name)]

        self._extras["activated_handlers"] = [_Handler(name) for name in names]

    def sent_texts(self):
        return [text for kind, text in self.sent if kind == "plain"]


def collect_plain(results):
    return [item[1] for item in results if item and item[0] == "plain"]


def run_async(coro_factory):
    return asyncio.run(coro_factory())


async def collect(agen):
    return [item async for item in agen]


def menu_key(event) -> str:
    """本次开启者对应的会话控制器键（与生产代码的绑定规则一致）。"""
    umo, sender = MAIN._SenderSessionFilter.peek(event)
    return MAIN._SenderSessionFilter.key_for(umo, sender)


def menu_slot(event) -> tuple[str, str]:
    """本次开启者对应的占坑键（与 _active_alert_menus 的元素一致）。"""
    return MAIN._SenderSessionFilter.peek(event)


async def wait_until_registered(event, steps=200):
    """等 alert_menu_cmd 把 waiter 注册进会话表。"""
    key = menu_key(event)
    for _ in range(steps):
        if key in STUB_SESSIONS:
            return key
        await asyncio.sleep(0)
    raise AssertionError(f"waiter 未注册：{key}")


async def wait_unregistered(event, steps=200):
    """等 controller.stop() 后 waiter 真正从会话表摘除。"""
    key = menu_key(event)
    for _ in range(steps):
        if key not in STUB_SESSIONS:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"waiter 未注销：{key}")


async def wait_until(predicate, steps=200, message="条件未满足"):
    for _ in range(steps):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError(message)


async def open_menu(plugin, event):
    """打开交互菜单：返回 (后台任务, 已产出的文本列表)。"""
    texts = []

    async def drain():
        async for item in plugin.alert_menu_cmd(event, ""):
            if item and item[0] == "plain":
                texts.append(item[1])

    task = asyncio.create_task(drain())
    await wait_until_registered(event)
    return task, texts


async def expire_waiter(event):
    key = menu_key(event)
    waiter = STUB_SESSIONS.get(key)
    if waiter is None:
        return False
    waiter.session_controller.expire()
    return True


# --------------------------------------------------------------------------
# main.py 测试基类
# --------------------------------------------------------------------------


class PluginTestBase(unittest.TestCase):
    wake_prefix = ("/",)

    def setUp(self):
        STUB_SESSIONS.clear()
        STUB_FILTERS.clear()
        STUB_TRIGGER_LOG.clear()
        self.addCleanup(setattr, FakeStarTools, "data_dir", FakeStarTools.data_dir)
        FakeStarTools.data_dir = tempfile.mkdtemp(
            prefix="icbc_alert_menu_", dir=os.environ.get("ICBC_TEST_TMPDIR")
        )
        self.addCleanup(shutil.rmtree, FakeStarTools.data_dir, ignore_errors=True)
        self.context = FakeContext(wake_prefix=self.wake_prefix)
        self.plugin = MAIN.ICBCExchangeRatePlugin(self.context)
        self.umo = "webchat:GroupMessage:session-1"
        self.sender = "user-A"

    def event(self, text="", umo=None, sender=None, raw_text=None, no_message_obj=False):
        return FakeEvent(
            umo=self.umo if umo is None else umo,
            text=text,
            sender=self.sender if sender is None else sender,
            raw_text=raw_text,
            no_message_obj=no_message_obj,
        )

    def reply(self, raw, umo=None, sender=None, activated=()):
        """构造菜单期间的回复：模拟 waking_check 剥掉开头的唤醒前缀。"""
        stripped = raw
        for prefix in self.context._config["wake_prefix"]:
            if prefix and stripped.startswith(prefix):
                stripped = stripped[len(prefix) :]
                break
        event = self.event(
            text=stripped.strip(),
            umo=umo,
            sender=sender,
            raw_text=raw,
        )
        if activated:
            event.set_activated_commands(*activated)
        return event

    def offline_rates(self, rates=None):
        """让检查波动状态时不去请求真实接口。"""

        async def fake_fetch():
            return rates or []

        self.plugin.fetch_exchange_rates = fake_fetch

    def stored_settings(self, umo=None):
        return (self.plugin.data.get("notify_settings") or {}).get(
            self.umo if umo is None else umo, {}
        )


class ChartScheduleTests(PluginTestBase):
    def setUp(self):
        super().setUp()
        self.plugin.data["chart_auto_send"][self.umo] = True
        self.plugin.data["chart_monitors"][self.umo] = ["美元"]

    def test_cached_due_time_is_not_skipped_after_timeout(self):
        monday_before_noon = datetime(2026, 1, 5, 11, 59, 30)
        monday_after_noon = datetime(2026, 1, 5, 12, 0, 1)

        first = self.plugin._chart_next_time(self.umo, monday_before_noon)
        self.assertEqual(first, datetime(2026, 1, 5, 12, 0))

        # 模拟 asyncio.wait_for 超时后的下一轮。缓存的周一 12 点计划
        # 必须保留，不能被重新计算成下一个工作日。
        due = self.plugin._chart_next_time(self.umo, monday_after_noon)
        self.assertEqual(due, first)
        self.assertLessEqual(due, monday_after_noon)

    def test_schedule_advances_to_next_workday_after_delivery(self):
        monday_after_noon = datetime(2026, 1, 5, 12, 0, 1)
        self.plugin._chart_next_time(
            self.umo, datetime(2026, 1, 5, 11, 59, 30)
        )

        self.plugin._advance_chart_schedule([self.umo], monday_after_noon)

        self.assertEqual(
            self.plugin._chart_next_time(self.umo, monday_after_noon),
            datetime(2026, 1, 6, 12, 0),
        )

    def test_loop_dispatches_cached_due_session(self):
        async def scenario():
            plugin = self.plugin
            plugin._chart_next_times[self.umo] = (
                plugin._chart_cron_for(self.umo),
                datetime.now() - timedelta(seconds=1),
            )
            dispatched = []

            async def send(session_ids):
                dispatched.append(session_ids)
                # 让本次循环在完成一次调度后结束，避免测试进入下一轮等待。
                raise asyncio.CancelledError

            plugin._auto_send_charts = send
            await plugin.chart_push_loop()
            self.assertEqual(dispatched, [[self.umo]])

        run_async(scenario)


# --------------------------------------------------------------------------
# 一步直达
# --------------------------------------------------------------------------


class AlertMenuDirectTests(PluginTestBase):
    def test_no_session(self):
        event = self.event(umo="")
        results = run_async(lambda: collect(self.plugin.alert_menu_cmd(event, "")))
        self.assertEqual(collect_plain(results), ["无法识别当前会话。"])

    def test_direct_preset(self):
        event = self.event()
        results = run_async(lambda: collect(self.plugin.alert_menu_cmd(event, "高频")))
        texts = collect_plain(results)
        self.assertEqual(len(texts), 1)
        self.assertIn("已切换为「高频」预设。", texts[0])
        self.assertIn("当前会话还没有监控规则或曲线追踪", texts[0])
        self.assertIn("防刷屏 开启", texts[0])
        self.assertIn("重复提醒 每 2 小时", texts[0])
        self.assertEqual(self.stored_settings()["repeat_hours"], 2.0)
        self.assertTrue(self.stored_settings()["volatility"])

    def test_direct_preset_does_not_touch_global_params(self):
        run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "高频")))
        self.assertEqual(self.plugin.data["alert_params"], {})

    def test_direct_repeat(self):
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "2 4")))
        )
        self.assertIn("重复提醒已改为每 4 小时。", texts[0])
        self.assertIn("重复提醒 每 4 小时", texts[0])
        self.assertEqual(self.stored_settings()["repeat_hours"], 4.0)

    def test_direct_quiet_range(self):
        self.offline_rates()
        texts = collect_plain(
            run_async(
                lambda: collect(
                    self.plugin.alert_menu_cmd(self.event(), "3 22:30-07:30")
                )
            )
        )
        self.assertIn("免打扰时段已改为 22:30-07:30。", texts[0])
        self.assertEqual(self.stored_settings()["quiet_start"], "22:30")
        self.assertEqual(self.stored_settings()["quiet_end"], "07:30")
        self.assertFalse(self.plugin._notify_for(self.umo)["quiet_enabled"])

    def test_direct_vol_status(self):
        self.offline_rates()
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "6")))
        )
        self.assertIn("波动提醒：未开启", texts[0])
        self.assertIn("当前会话没有可用的监控或追踪币种。", texts[0])

    def test_direct_error(self):
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "9")))
        )
        self.assertIn("无法识别的输入", texts[0])
        self.assertEqual(self.stored_settings(), {})

    def test_direct_exit(self):
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "0")))
        )
        self.assertIn("提醒设置菜单未打开", texts[0])
        self.assertEqual(self.stored_settings(), {})

    def test_direct_repeat_invalid_value(self):
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.alert_menu_cmd(self.event(), "2 99")))
        )
        self.assertIn("重复提醒间隔应在 0 到 72 小时之间。", texts[0])

    def test_signature_uses_bare_greedy_str(self):
        """回归：action 必须是无默认值的 GreedyStr，否则多词参数会被截断。"""
        signature = inspect.signature(MAIN.ICBCExchangeRatePlugin.alert_menu_cmd)
        action = signature.parameters["action"]
        self.assertIs(action.default, inspect.Parameter.empty)
        self.assertIs(action.annotation, MAIN.GreedyStr)

    def test_multi_token_actions_reach_parser(self):
        """AstrBot 会把整段剩余文本交给 GreedyStr，三步动作都要能解析。"""
        cases = {
            "2 6": "重复提醒已改为每 6 小时。",
            "5 安静": "已切换为「安静」预设。",
            "3 23:30-06:30": "免打扰时段已改为 23:30-06:30。",
        }
        for action, expected in cases.items():
            plugin = self.plugin
            if action.startswith("3"):
                self.offline_rates()
            texts = collect_plain(
                run_async(lambda a=action: collect(FakeFilter.dispatch_menu(plugin.alert_menu_cmd, self.event("/icbc_set  " + a))))
            )
            self.assertIn(expected, texts[0], action)


# --------------------------------------------------------------------------
# 多轮交互（含隔离与指令识别）
# --------------------------------------------------------------------------


class AlertMenuInteractiveTests(PluginTestBase):
    def test_first_message_is_menu(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, texts = await open_menu(self.plugin, event)
            await expire_waiter(event)
            await task
            return event, texts

        event, texts = run_async(scenario)
        self.assertEqual(texts[0], DEFAULT_MENU)
        self.assertIn("提醒设置已超时退出。", texts)
        self.assertEqual(event.stop_event_calls, 1)

    def test_timeout(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, texts = await open_menu(self.plugin, event)
            self.assertTrue(await expire_waiter(event))
            await task
            return texts

        texts = run_async(scenario)
        self.assertEqual(texts[0], DEFAULT_MENU)
        self.assertEqual(texts[-1], "提醒设置已超时退出。")

    def test_user_exit(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, texts = await open_menu(self.plugin, event)
            reply = self.reply("0")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return event, texts, reply

        event, texts, reply = run_async(scenario)
        self.assertEqual(reply.sent_texts(), ["已退出提醒设置。"])
        # 一次来自 waiter 的 finally，一次来自框架的会话控制代理
        self.assertEqual(reply.stop_event_calls, 2)
        self.assertEqual(event.stop_event_calls, 1)
        self.assertEqual(texts, [DEFAULT_MENU])
        self.assertEqual(STUB_SESSIONS, {})

    def test_command_exit_with_prefix(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("/icbc_list")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts(),
            ["检测到新指令，已自动退出提醒设置，请重新发送该指令。"],
        )
        self.assertEqual(reply.stop_event_calls, 2)
        self.assertEqual(STUB_SESSIONS, {})

    def test_other_plugin_command_exits_menu(self):
        """回归：`/help` 等其他插件/内置指令不能被当成非法输入续期。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            # AstrBot 已经剥掉 `/`：message_str 变成 help，原始文本仍是 /help
            reply = self.reply("/help")
            self.assertEqual(reply.message_str, "help")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts(),
            ["检测到新指令，已自动退出提醒设置，请重新发送该指令。"],
        )

    def test_command_detected_by_activated_handler_without_prefix(self):
        """私聊可能不带 `/`，此时靠已命中的指令名识别。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("help", activated=("help",))
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts(),
            ["检测到新指令，已自动退出提醒设置，请重新发送该指令。"],
        )

    def test_number_is_not_treated_as_command(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("1")
            self.assertEqual(await stub_trigger(reply), 1)
            exit_event = self.reply("0")
            self.assertEqual(await stub_trigger(exit_event), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertIn("已关闭防刷屏。", reply.sent_texts()[0])

    def test_custom_wake_prefix(self):
        self.context._config["wake_prefix"] = ["!", "/"]

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("!help")
            self.assertEqual(reply.message_str, "help")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_toggle_anti_spam_then_exit(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            first = self.reply("1")
            self.assertEqual(await stub_trigger(first), 1)
            exit_event = self.reply("0")
            self.assertEqual(await stub_trigger(exit_event), 1)
            await task
            return first, exit_event

        first, exit_event = run_async(scenario)
        menu = first.sent_texts()[0]
        self.assertIn("已关闭防刷屏。", menu)
        self.assertIn("1. 防刷屏：已关闭", menu)
        self.assertFalse(self.stored_settings()["anti_spam"])
        self.assertEqual(exit_event.sent_texts(), ["已退出提醒设置。"])

    def test_repeat_rotation_keeps_session(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("2")
            await stub_trigger(reply)
            exit_event = self.reply("0")
            await stub_trigger(exit_event)
            await task
            return reply

        reply = run_async(scenario)
        menu = reply.sent_texts()[0]
        self.assertIn("重复提醒已改为每 2 小时。", menu)
        self.assertIn("2. 重复提醒：每 2 小时", menu)
        self.assertEqual(self.stored_settings()["repeat_hours"], 2.0)

    def test_quiet_range(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("3 22:30-07:30")
            await stub_trigger(reply)
            exit_event = self.reply("0")
            await stub_trigger(exit_event)
            await task
            return reply

        reply = run_async(scenario)
        menu = reply.sent_texts()[0]
        self.assertIn("免打扰时段已改为 22:30-07:30。", menu)
        self.assertIn("3. 免打扰：已关闭 · 22:30-07:30", menu)
        self.assertEqual(self.stored_settings()["quiet_start"], "22:30")

    def test_preset(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("5 安静")
            await stub_trigger(reply)
            exit_event = self.reply("0")
            await stub_trigger(exit_event)
            await task
            return reply

        reply = run_async(scenario)
        menu = reply.sent_texts()[0]
        self.assertIn("已切换为「安静」预设。", menu)
        self.assertTrue(self.stored_settings()["quiet_enabled"])
        self.assertEqual(self.stored_settings()["repeat_hours"], 0.0)

    def test_vol_status_keeps_menu_and_extends_timeout(self):
        """回归：查波动状态（选项 6）耗时应正常续期并能继续处理输入。"""
        observed = {}

        async def slow_report(session_id):
            # 查询发起时应当已经续过期；这里记录证据，再模拟耗时
            observed["keeps_at_query_start"] = list(
                observed["controller"].keeps
            )
            observed["stopped_at_query_start"] = observed["controller"].stopped
            observed["future_done_at_query_start"] = (
                observed["controller"].future.done()
            )
            await asyncio.sleep(0)
            return "波动提醒：未开启"

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            waiter = STUB_SESSIONS[menu_key(event)]
            observed["controller"] = waiter.session_controller
            reply = self.reply("6")
            with patch.object(self.plugin, "_volatility_report", slow_report):
                await stub_trigger(reply)
            # 续期发生在查询之前：查询开始时已经有一次 keep，且会话仍然存活
            self.assertEqual(observed["keeps_at_query_start"], [(60, True)] * 2)
            self.assertFalse(observed["stopped_at_query_start"])
            self.assertFalse(observed["future_done_at_query_start"])
            # 查询结束后再续期一次，参数为 60 秒并重置超时
            self.assertEqual(waiter.session_controller.keeps[-1], (60, True))
            self.assertEqual(len(waiter.session_controller.keeps), 3)
            self.assertFalse(waiter.session_controller.stopped)
            self.assertFalse(waiter.session_controller.future.done())
            # 续期后仍然能处理下一条输入
            next_reply = self.reply("4")
            await stub_trigger(next_reply)
            self.assertIn("已开启波动提醒。", next_reply.sent_texts()[0])
            exit_event = self.reply("0")
            await stub_trigger(exit_event)
            await task
            return reply, next_reply

        reply, next_reply = run_async(scenario)
        texts = reply.sent_texts()
        # 报告与「可继续回复」现在是两条独立消息，顺序固定
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[0].startswith("波动提醒：未开启"))
        self.assertEqual(texts[1], "可继续回复序号修改设置，或回复 0 退出。")
        self.assertNotIn("可继续回复", texts[0])
        self.assertIn("4. 波动提醒：已开启", next_reply.sent_texts()[0])

    def test_vol_status_send_timeout_stops_hint_and_keep(self):
        """回归：发送报告期间超时，不得再发「可继续回复」，也不得再调 keep。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            controller = STUB_SESSIONS[menu_key(event)].session_controller

            async def report(session_id):
                return "波动提醒：未开启"

            def send_hook(_result):
                # 模拟 send 的 I/O 期间原剩余超时到点
                controller.expire()

            reply = self.reply("6")
            reply.send_hook = send_hook
            with patch.object(self.plugin, "_volatility_report", report):
                await stub_trigger(reply)
            await task
            return reply, controller

        reply, controller = run_async(scenario)
        # 只发出纯报告，没有误导性的「可继续回复」
        self.assertEqual(reply.sent_texts(), ["波动提醒：未开启"])
        self.assertTrue(controller.future.done())
        # 查询前的那一次 keep 之后，done=True 时不再续期
        self.assertEqual(controller.keeps, [(60, True)] * 2)

    def test_vol_status_does_not_outlive_short_remaining_timeout(self):
        """回归：剩余超时极短时慢查询不能先销毁 waiter 再误导提示「可继续回复」。

        真实框架里 keep(reset_timeout=True) 会重建 60 秒的计时；这里用控制器状态
        断言顺序：查询开始时不得已结束，查询结束若已结束则不得再续期。
        """

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            waiter = STUB_SESSIONS[menu_key(event)]
            controller = waiter.session_controller

            async def slow_report(session_id):
                # 模拟查询期间原超时已到期（真实框架会 set_exception / 销毁会话）
                await asyncio.sleep(0)
                controller.expire()
                return "波动提醒：未开启"

            reply = self.reply("6")
            keeps_before = len(controller.keeps)
            with patch.object(self.plugin, "_volatility_report", slow_report):
                await stub_trigger(reply)
            # 查询前先续期了一次，因此查询期间「到期」只能是被显式结束
            self.assertEqual(keeps_before + 1, len(controller.keeps))
            self.assertTrue(controller.future.done())
            # 已结束就只发报告，不再发「可继续回复」的误导尾巴，也不再续期
            self.assertEqual(reply.sent_texts(), ["波动提醒：未开启"])
            self.assertEqual(len(controller.keeps), keeps_before + 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertNotIn("可继续回复", reply.sent_texts()[0])

    def test_vol_status_skips_reply_tail_when_controller_already_done(self):
        """controller.future.done() 为真时不再派发。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            controller = STUB_SESSIONS[menu_key(event)].session_controller
            controller.stop()  # 外部原因先把会话停掉
            reply = self.reply("6")

            async def report(session_id):
                return "波动提醒：未开启"

            with patch.object(self.plugin, "_volatility_report", report):
                await stub_trigger(reply)
            await task
            return reply, controller

        reply, controller = run_async(scenario)
        self.assertEqual(reply.sent_texts(), [])
        # 只有注册时的 keep
        self.assertEqual(controller.keeps, [(60, True)])

    def test_custom_prefix_without_message_obj(self):
        """回归：message_obj 缺失但 message_str 带自定义前缀也要识别为新指令。"""
        self.context._config["wake_prefix"] = ["!", "/"]

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.event(text="!help", no_message_obj=True)
            self.assertIsNone(reply.message_obj)
            self.assertEqual(
                await stub_trigger(reply), 1, "缺原始文本的 !help 必须退出菜单"
            )
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_slash_without_message_obj(self):
        """回归：只有 message_str 且带 `/` 时同样算新指令。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.event(text="/help", no_message_obj=True)
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_multiword_registered_command_exits_menu(self):
        """回归：私聊里已注册的多词指令（plugin list / plugin list foo）也要退出。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            bare = self.event(text="plugin list", raw_text="plugin list")
            bare.set_activated_commands("plugin list")
            self.assertEqual(await stub_trigger(bare), 1)
            await task
            return bare

        bare = run_async(scenario)
        self.assertEqual(
            bare.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_multiword_command_with_trailing_args_exits_menu(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.event(text="plugin list foo", raw_text="plugin list foo")
            reply.set_activated_commands("plugin list")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_multiword_command_without_original_text(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.event(text="plugin list", no_message_obj=True)
            reply.set_activated_commands("plugin list")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_similar_but_not_matching_command_keeps_menu(self):
        """`plugin lists` 只是前缀相同：当作非法输入续期，不能退出菜单也不能改设置。"""

        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            waiter = STUB_SESSIONS[menu_key(event)]
            reply = self.event(text="plugin lists")
            reply.set_activated_commands("plugin list")
            self.assertEqual(await stub_trigger(reply), 1)
            self.assertFalse(waiter.session_controller.stopped)
            self.assertIn("无法识别的输入", reply.sent_texts()[0])
            self.assertEqual(self.stored_settings(), {})
            await stub_trigger(self.reply("0"))
            await task
            return reply

        run_async(scenario)

    def test_command_match_is_case_insensitive_and_stripped(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.event(text="  PLUGIN LIST  foo ")
            reply.set_activated_commands("Plugin List")
            self.assertEqual(await stub_trigger(reply), 1)
            await task
            return reply

        reply = run_async(scenario)
        self.assertEqual(
            reply.sent_texts()[0], "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
        )

    def test_whitespace_variants_of_multiword_command_exit_menu(self):
        """回归：双空格/制表符分隔的多词指令也要识别为新指令并退出菜单。"""
        cases = (
            ("plugin  list", "plugin list"),
            ("plugin\tlist", "plugin list"),
            ("plugin list\tfoo", "plugin list"),
            ("plugin \t list  foo", "plugin list"),
            ("  plugin   list  ", "plugin list"),
        )
        for raw, command in cases:
            with self.subTest(raw=raw):

                async def scenario():
                    event = self.event("/icbc_set")
                    task, _ = await open_menu(self.plugin, event)
                    reply = self.event(text=raw)
                    reply.set_activated_commands(command)
                    self.assertEqual(await stub_trigger(reply), 1)
                    await task
                    return reply

                reply = run_async(scenario)
                self.assertEqual(
                    reply.sent_texts(),
                    ["检测到新指令，已自动退出提醒设置，请重新发送该指令。"],
                    raw,
                )

    def test_whitespace_folding_does_not_break_menu_input(self):
        """折叠空白后，正常菜单输入仍不能被误判为指令。"""
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            for raw in ("2 4", "2  4", "5 高频", "5\t高频", "3 22:30-07:30"):
                reply = self.event(text=raw)
                reply.set_activated_commands("plugin list")
                await stub_trigger(reply)
                self.assertNotIn(
                    "检测到新指令",
                    "".join(reply.sent_texts()),
                    f"{raw!r} 不应被判成新指令",
                )
            await stub_trigger(self.reply("0"))
            await task

        run_async(scenario)

    def test_invalid_input_then_exit(self):
        async def scenario():
            event = self.event("/icbc_set")
            task, _ = await open_menu(self.plugin, event)
            reply = self.reply("abc")
            await stub_trigger(reply)
            exit_event = self.reply("0")
            await stub_trigger(exit_event)
            await task
            return reply

        reply = run_async(scenario)
        text = reply.sent_texts()[0]
        self.assertIn("无法识别的输入", text)
        self.assertIn("可重新回复序号修改设置，或回复 0 退出。", text)

    def test_status_line_shows_pending_and_fast(self):
        self.plugin.data["pending_digest"][self.umo] = {
            "rules": {"美元|sell|低于": {}},
            "events": ["10:00 汇率提醒"],
        }
        self.plugin.data["chart_monitors"][self.umo] = ["美元"]
        self.plugin.data["volatility_state"]["美元"] = {
            "mode": "fast",
            "since": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        async def scenario():
            event = self.event("/icbc_set")
            task, texts = await open_menu(self.plugin, event)
            await expire_waiter(event)
            await task
            return texts

        texts = run_async(scenario)
        self.assertIn("当前：待汇总 2 条 · 加速中：美元", texts[0])

    def test_quiet_status_uses_frozen_clock(self):
        """固定时钟下菜单的运行态标签不依赖真实 datetime.now()。"""
        self.plugin.data["notify_settings"][self.umo] = {
            "quiet_enabled": True,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
        }

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 1, 23, 30)

        with patch.object(MAIN, "datetime", FrozenDatetime):
            menu = self.plugin._render_alert_menu(self.umo)
        self.assertIn("免打扰中", menu)

        class NoonDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 1, 12, 0)

        with patch.object(MAIN, "datetime", NoonDatetime):
            menu = self.plugin._render_alert_menu(self.umo)
        self.assertNotIn("免打扰中", menu)


class SenderIsolationTests(PluginTestBase):
    """回归：真实的「遍历全部 filters」派发下，菜单只被自己的开启者触发。"""

    def test_filter_returns_key_only_for_its_owner(self):
        owner = self.event("/icbc_set", sender="user-A")
        session_filter = MAIN._SenderSessionFilter(
            owner.unified_msg_origin, "user-A"
        )
        self.assertEqual(session_filter.filter(owner), f"{self.umo}::user-A")
        # 同群其他人 → 空键（不能命中任何已注册会话）
        other = self.event("/icbc_set", sender="user-B")
        self.assertEqual(session_filter.filter(other), "")
        # 其他群 → 空键
        other_group = self.event("/icbc_set", umo="webchat:GroupMessage:x", sender="user-A")
        self.assertEqual(session_filter.filter(other_group), "")
        # 同群但发送者取不到 → 空键
        anonymous = self.event("/icbc_set", sender="")
        self.assertEqual(session_filter.filter(anonymous), "")
        # 没有目标会话的过滤器永远返回空键
        self.assertEqual(MAIN._SenderSessionFilter("", "user-A").filter(owner), "")

    def test_same_group_single_input_triggers_once(self):
        """同一个群里两人各开一个菜单，单发一次 `1` 只能触发 1 次、只翻转 1 次。"""

        async def scenario():
            event_a = self.event("/icbc_set", sender="user-A")
            event_b = self.event("/icbc_set", sender="user-B")
            task_a, _ = await open_menu(self.plugin, event_a)
            task_b, _ = await open_menu(self.plugin, event_b)
            self.assertEqual(len(STUB_SESSIONS), 2)

            STUB_TRIGGER_LOG.clear()
            reply_a = self.reply("1", sender="user-A")
            triggered = await stub_trigger(reply_a)
            self.assertEqual(triggered, 1, "单发一次不能被两个菜单各触发一次")
            self.assertEqual(len(reply_a.sent_texts()), 1)
            # 防刷屏默认开启，翻转一次应为「已关闭」；翻转两次会回到开启
            self.assertFalse(self.stored_settings()["anti_spam"])
            self.assertIn("1. 防刷屏：已关闭", reply_a.sent_texts()[0])
            # B 的菜单完全没被 A 的消息打扰
            self.assertEqual(STUB_SESSIONS[menu_key(event_b)].session_controller.keeps, [(60, True)])

            reply_b = self.reply("1", sender="user-B")
            self.assertEqual(await stub_trigger(reply_b), 1)
            self.assertIn("1. 防刷屏：已开启", reply_b.sent_texts()[0])

            for event, sender in ((event_a, "user-A"), (event_b, "user-B")):
                await stub_trigger(self.reply("0", sender=sender))
            await task_a
            await task_b
            return reply_a, reply_b

        reply_a, reply_b = run_async(scenario)
        self.assertEqual(len(reply_a.sent_texts()), 1)
        self.assertEqual(len(reply_b.sent_texts()), 1)
        self.assertEqual(STUB_SESSIONS, {})

    def test_cross_group_single_input_triggers_once(self):
        """两个群各开一个菜单，在某一个群里单发 `1` 只触发该群的菜单一次。"""
        umo_2 = "webchat:GroupMessage:session-2"

        async def scenario():
            event_1 = self.event("/icbc_set", umo=self.umo, sender="user-A")
            event_2 = self.event("/icbc_set", umo=umo_2, sender="user-A")
            task_1, _ = await open_menu(self.plugin, event_1)
            task_2, _ = await open_menu(self.plugin, event_2)
            self.assertEqual(len(STUB_SESSIONS), 2)

            reply_1 = self.reply("1", umo=self.umo, sender="user-A")
            self.assertEqual(await stub_trigger(reply_1), 1)
            self.assertEqual(len(reply_1.sent_texts()), 1)
            self.assertFalse(self.stored_settings(self.umo)["anti_spam"])
            # 另一个群的设置没被碰过
            self.assertEqual(self.stored_settings(umo_2), {})
            self.assertEqual(
                STUB_SESSIONS[menu_key(event_2)].session_controller.keeps, [(60, True)]
            )

            reply_2 = self.reply("1", umo=umo_2, sender="user-A")
            self.assertEqual(await stub_trigger(reply_2), 1)
            self.assertFalse(self.stored_settings(umo_2)["anti_spam"])

            await stub_trigger(self.reply("0", umo=self.umo, sender="user-A"))
            await stub_trigger(self.reply("0", umo=umo_2, sender="user-A"))
            await task_1
            await task_2
            return reply_1, reply_2

        reply_1, reply_2 = run_async(scenario)
        self.assertEqual(len(reply_1.sent_texts()), 1)
        self.assertEqual(len(reply_2.sent_texts()), 1)
        self.assertEqual(STUB_SESSIONS, {})

    def test_two_menus_same_user_two_groups_isolation(self):
        """同一用户在两个群各开菜单：按键位区分，互不串用。"""
        umo_2 = "webchat:GroupMessage:session-2"

        async def scenario():
            event_1 = self.event("/icbc_set", umo=self.umo, sender="user-A")
            event_2 = self.event("/icbc_set", umo=umo_2, sender="user-A")
            task_1, _ = await open_menu(self.plugin, event_1)
            task_2, _ = await open_menu(self.plugin, event_2)
            reply_1 = self.reply("4", umo=self.umo, sender="user-A")
            self.assertEqual(await stub_trigger(reply_1), 1)
            self.assertTrue(self.stored_settings(self.umo)["volatility"])
            self.assertEqual(self.stored_settings(umo_2), {})
            exit_2 = self.reply("0", umo=umo_2, sender="user-A")
            await stub_trigger(exit_2)
            await wait_unregistered(event_2)
            # 群 2 的菜单已退出，群 1 的还在
            self.assertIn(menu_key(event_1), STUB_SESSIONS)
            await stub_trigger(self.reply("0", umo=self.umo, sender="user-A"))
            await task_1
            await task_2

        run_async(scenario)
        self.assertEqual(STUB_SESSIONS, {})

    def test_same_group_third_member_ignored(self):
        async def scenario():
            event_a = self.event("/icbc_set", sender="user-A")
            task_a, _ = await open_menu(self.plugin, event_a)
            outsider = self.reply("1", sender="user-Z")
            self.assertEqual(await stub_trigger(outsider), 0)
            self.assertEqual(outsider.sent_texts(), [])
            self.assertEqual(outsider.stop_event_calls, 0)
            self.assertEqual(self.stored_settings(), {})
            exit_event = self.reply("0", sender="user-A")
            self.assertEqual(await stub_trigger(exit_event), 1)
            await task_a
            return outsider

        outsider = run_async(scenario)
        self.assertEqual(outsider.stop_event_calls, 0)

    def test_menu_exit_only_removes_owner_session(self):
        async def scenario():
            event_a = self.event("/icbc_set", sender="user-A")
            event_b = self.event("/icbc_set", sender="user-B")
            task_a, _ = await open_menu(self.plugin, event_a)
            task_b, _ = await open_menu(self.plugin, event_b)
            reply_a_exit = self.reply("0", sender="user-A")
            self.assertEqual(await stub_trigger(reply_a_exit), 1)
            await wait_unregistered(event_a)
            self.assertIn(menu_key(event_b), STUB_SESSIONS)
            self.assertNotIn(menu_key(event_a), STUB_SESSIONS)
            await stub_trigger(self.reply("0", sender="user-B"))
            await task_a
            await task_b
            return reply_a_exit

        reply_a_exit = run_async(scenario)
        self.assertEqual(reply_a_exit.sent_texts(), ["已退出提醒设置。"])
        self.assertEqual(STUB_SESSIONS, {})

    def test_group_without_sender_degrades_to_one_step(self):
        """群聊取不到 sender_id 时不能退化成共享群键，改为提示使用一步指令。"""

        async def scenario():
            event = self.event("/icbc_set", sender="")
            self.assertEqual(MAIN.ICBCExchangeRatePlugin._event_sender_id(event), "")
            self.assertTrue(self.plugin._is_group_event(event, event.unified_msg_origin))
            results = await collect(self.plugin.alert_menu_cmd(event, ""))
            return event, collect_plain(results)

        event, texts = run_async(scenario)
        self.assertEqual(len(texts), 1)
        self.assertIn("提醒设置（回复序号修改，0 退出）", texts[0])
        self.assertIn("无法识别发送者", texts[0])
        self.assertIn("/icbc_set 高频", texts[0])
        self.assertEqual(STUB_SESSIONS, {})
        self.assertEqual(STUB_FILTERS, [])
        # 一步指令仍然可用
        settings = collect_plain(
            run_async(
                lambda: collect(self.plugin.alert_menu_cmd(self.event(sender=""), "高频"))
            )
        )
        self.assertIn("已切换为「高频」预设。", settings[0])

    def test_group_detected_by_session_type(self):
        """平台没实现 get_group_id 时，靠 GroupMessage 判断群聊。"""
        event = self.event("/icbc_set", sender="")
        event._group_id = ""
        self.assertTrue(
            self.plugin._is_group_event(event, "webchat:GroupMessage:session-1")
        )
        self.assertFalse(
            self.plugin._is_group_event(event, "webchat:FriendMessage:session-1")
        )
        event._group_id = "123456"
        self.assertTrue(
            self.plugin._is_group_event(event, "webchat:FriendMessage:session-1")
        )

    def test_private_chat_without_sender_binds_umo(self):
        """私聊没有 sender_id 时可以只绑 umo，但同样只认那一个会话。"""
        private_umo = "webchat:FriendMessage:user-9"

        async def scenario():
            event = self.event("/icbc_set", umo=private_umo, sender="")
            self.assertFalse(self.plugin._is_group_event(event, private_umo))
            task, texts = await open_menu(self.plugin, event)
            self.assertIn(menu_key(event), STUB_SESSIONS)
            reply = self.reply("1", umo=private_umo, sender="")
            self.assertEqual(await stub_trigger(reply), 1)
            # 同群的另一会话发同样的内容不会命中
            stranger = self.reply("1", umo="webchat:FriendMessage:other", sender="")
            self.assertEqual(await stub_trigger(stranger), 0)
            await stub_trigger(self.reply("0", umo=private_umo, sender=""))
            await task
            return texts, reply

        texts, reply = run_async(scenario)
        self.assertEqual(texts[0], DEFAULT_MENU)
        self.assertIn("已关闭防刷屏。", reply.sent_texts()[0])
        self.assertEqual(STUB_SESSIONS, {})


# --------------------------------------------------------------------------
# 同一开启者并发连发两次 /icbc_set（首次 yield 与 waiter 注册之间的窗口）
# --------------------------------------------------------------------------


class ConcurrentOpenTests(PluginTestBase):
    """回归：同一个人在首次 yield 尚未注册 waiter 的窗口期再次发 /icbc_set。"""

    async def pump_first_yield(self, event):
        """把 alert_menu_cmd 推进到首次 yield 并挂起（此时 waiter 还没注册）。"""
        agen = self.plugin.alert_menu_cmd(event, "")
        item = await agen.__anext__()
        self.assertEqual(item[1], DEFAULT_MENU)
        return agen

    def test_concurrent_open_registers_only_one_filter(self):
        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            agen = await self.pump_first_yield(event)
            # 窗口期：菜单已发出，但 waiter 还没注册进 USER_SESSIONS
            self.assertEqual(STUB_SESSIONS, {})
            self.assertEqual(STUB_FILTERS, [])
            self.assertIn(menu_slot(event), self.plugin._active_alert_menus)

            second_event = self.event("/icbc_set", sender="user-A")
            second = await collect(self.plugin.alert_menu_cmd(second_event, ""))
            self.assertEqual(
                collect_plain(second),
                ["你已打开提醒设置菜单，直接回复序号即可（回复 0 退出）。"],
            )
            self.assertGreaterEqual(second_event.stop_event_calls, 1)
            # 第二次调用不能注册任何 filter/waiter
            self.assertEqual(STUB_FILTERS, [])
            self.assertEqual(STUB_SESSIONS, {})

            # 恢复第一次：它此时才真正注册 waiter
            async def drain():
                async for _ in agen:
                    pass

            task = asyncio.create_task(drain())
            await wait_until_registered(event)
            self.assertEqual(len(STUB_FILTERS), 1)
            self.assertEqual(len(STUB_SESSIONS), 1)

            # 单发一次 `1` 只触发 1 次、防刷屏只翻转一次
            STUB_TRIGGER_LOG.clear()
            reply = self.reply("1", sender="user-A")
            self.assertEqual(await stub_trigger(reply), 1)
            self.assertEqual(len(reply.sent_texts()), 1)
            self.assertIn("1. 防刷屏：已关闭", reply.sent_texts()[0])
            self.assertFalse(self.stored_settings()["anti_spam"])

            await stub_trigger(self.reply("0", sender="user-A"))
            await task
            return second_event

        run_async(scenario)
        self.assertEqual(STUB_SESSIONS, {})
        self.assertEqual(self.plugin._active_alert_menus, set())

    def test_reopen_after_exit_is_allowed(self):
        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            task, _ = await open_menu(self.plugin, event)
            self.assertIn(menu_slot(event), self.plugin._active_alert_menus)
            await stub_trigger(self.reply("0", sender="user-A"))
            await task
            # 退出后占坑必须释放，可以再次打开
            self.assertEqual(self.plugin._active_alert_menus, set())
            again = self.event("/icbc_set", sender="user-A")
            task2, texts2 = await open_menu(self.plugin, again)
            self.assertEqual(texts2[0], DEFAULT_MENU)
            await stub_trigger(self.reply("0", sender="user-A"))
            await task2
            self.assertEqual(self.plugin._active_alert_menus, set())

        run_async(scenario)
        self.assertEqual(STUB_SESSIONS, {})

    def test_slot_released_on_timeout(self):
        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            task, texts = await open_menu(self.plugin, event)
            await expire_waiter(event)
            await task
            return texts

        texts = run_async(scenario)
        self.assertIn("提醒设置已超时退出。", texts)
        self.assertEqual(self.plugin._active_alert_menus, set())

    def test_slot_released_on_exception(self):
        """会话控制器注册过程抛异常时，占坑也必须释放。"""

        def exploding_waiter(timeout=30, record_history_chains=False):
            def decorator(func):
                async def wrapper(event, session_filter=None, *args, **kwargs):
                    raise RuntimeError("模拟会话控制器异常")

                return wrapper

            return decorator

        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            with patch.object(MAIN, "session_waiter", exploding_waiter):
                agen = self.plugin.alert_menu_cmd(event, "")
                await agen.__anext__()  # 菜单已发出，占坑已建立
                self.assertIn(menu_slot(event), self.plugin._active_alert_menus)
                with self.assertRaises(RuntimeError):
                    await agen.__anext__()
            await agen.aclose()

        run_async(scenario)
        self.assertEqual(self.plugin._active_alert_menus, set())

    def test_other_sender_and_other_group_not_blocked(self):
        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            agen = await self.pump_first_yield(event)
            # 同群另一人 / 另一个群都可以正常开始自己的菜单
            for umo, sender in ((self.umo, "user-B"), ("webchat:GroupMessage:x", "user-A")):
                other = self.event("/icbc_set", umo=umo, sender=sender)
                agen_other = self.plugin.alert_menu_cmd(other, "")
                first = await agen_other.__anext__()
                self.assertEqual(first[1], DEFAULT_MENU)
                await agen_other.aclose()
                self.assertNotIn(
                    (umo, sender), self.plugin._active_alert_menus
                )
            await agen.aclose()

        run_async(scenario)
        self.assertEqual(self.plugin._active_alert_menus, set())

    def test_one_step_action_not_blocked_by_open_menu(self):
        """一步直达不注册 waiter，不应被占坑拦住。"""

        async def scenario():
            event = self.event("/icbc_set", sender="user-A")
            agen = await self.pump_first_yield(event)
            texts = collect_plain(
                await collect(
                    self.plugin.alert_menu_cmd(
                        self.event("高频", sender="user-A"), "高频"
                    )
                )
            )
            self.assertIn("已切换为「高频」预设。", texts[0])
            await agen.aclose()

        run_async(scenario)
        self.assertEqual(self.plugin._active_alert_menus, set())


# --------------------------------------------------------------------------
# 币种代码归一
# --------------------------------------------------------------------------


class CurrencyAliasTests(PluginTestBase):
    def test_static_fallback_maps_common_codes(self):
        self.assertEqual(self.plugin._canonical_currency("USD"), "美元")
        self.assertEqual(self.plugin._canonical_currency(" usd "), "美元")
        self.assertEqual(self.plugin._canonical_currency("美元"), "美元")
        self.assertEqual(self.plugin._canonical_currency("澳大利亚元"), "澳大利亚元")
        self.assertEqual(self.plugin._canonical_currency(""), "")
        self.assertEqual(self.plugin._canonical_currency(None), "")

    def test_cache_from_rates_takes_precedence(self):
        self.plugin._remember_currency_names(
            [
                {"currencyENName": "AUD", "currencyCHName": "澳大利亚元"},
                {"currencyENName": "USD", "currencyCHName": "美元"},
                {"currencyENName": "", "currencyCHName": "日元"},
                {"currencyENName": "BAD", "currencyCHName": ""},
            ]
        )
        self.assertEqual(self.plugin._canonical_currency("AUD"), "澳大利亚元")
        self.assertEqual(self.plugin._canonical_currency("aud"), "澳大利亚元")
        self.assertEqual(self.plugin._canonical_currency("日元"), "日元")
        self.assertNotIn("BAD", self.plugin._currency_aliases)

    def test_fetch_caches_currency_names(self):
        class FakeResponse:
            status = 200

            async def json(self):
                return {
                    "code": 0,
                    "data": [
                        {"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}
                    ],
                }

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            closed = False

            def post(self, *args, **kwargs):
                return FakeResponse()

        self.plugin._session = FakeSession()
        rates = run_async(lambda: self.plugin.fetch_exchange_rates())
        self.assertEqual(rates[0]["currencyCHName"], "澳大利亚元")
        self.assertEqual(self.plugin._canonical_currency("AUD"), "澳大利亚元")

    def test_session_currencies_dedup_by_canonical_name(self):
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "USD"},
            {"currency": "美元"},
            {"currency": "欧元"},
        ]
        self.plugin.data["chart_monitors"][self.umo] = ["USD", "日元"]
        self.assertEqual(
            self.plugin._session_currencies(self.umo), ["美元", "欧元", "日元"]
        )

    def test_session_fast_currencies_with_english_rules(self):
        """回归：规则写 USD、volatility_state 以「美元」为键时也要命中且去重。"""
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "USD"},
            {"currency": "美元"},
            {"currency": "EUR"},
        ]
        self.plugin.data["chart_monitors"][self.umo] = ["USD", "JPY"]
        self.plugin.data["volatility_state"] = {
            "美元": {"mode": "fast"},
            "欧元": {"mode": "normal"},
            "日元": {"mode": "fast"},
        }
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["美元", "日元"]
        )

    def test_session_fast_currencies_with_cached_code(self):
        self.plugin._remember_currency_names(
            [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        )
        self.plugin.data["monitors"][self.umo] = [{"currency": "AUD"}]
        self.plugin.data["volatility_state"] = {"澳大利亚元": {"mode": "fast"}}
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["澳大利亚元"]
        )
        self.assertIn("加速中：澳大利亚元", self.plugin._render_alert_menu(self.umo))

    def test_menu_shows_fast_currency_by_chinese_name(self):
        self.plugin.data["monitors"][self.umo] = [{"currency": "USD"}]
        self.plugin.data["volatility_state"] = {"美元": {"mode": "fast"}}
        self.assertIn("加速中：美元", self.plugin._render_alert_menu(self.umo))

    def test_volatility_state_for_ignores_bad_input(self):
        self.plugin.data["volatility_state"] = {"美元": {"mode": "fast"}}
        self.assertEqual(self.plugin._volatility_state_for(""), {})
        self.assertEqual(self.plugin._volatility_state_for(None), {})
        self.assertEqual(self.plugin._volatility_state_for("不存在"), {})
        self.assertEqual(self.plugin._volatility_state_for("USD"), {"mode": "fast"})

    def test_save_data_returns_write_result(self):
        """save_data 必须回报写盘结果（向后兼容：忽略返回值的调用方不受影响）。"""
        self.assertTrue(run_async(lambda: self.plugin.save_data()))
        with patch("builtins.open", side_effect=OSError("磁盘只读")):
            self.assertFalse(run_async(lambda: self.plugin.save_data()))

    def _fake_rates_session(self, rates):
        class FakeResponse:
            status = 200

            async def json(self):
                return {"code": 0, "data": rates}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            closed = False

            def post(self, *args, **kwargs):
                return FakeResponse()

        self.plugin._session = FakeSession()

    def test_currency_names_retry_after_failed_save(self):
        """回归：首次落盘失败后，同一份牌价下次仍要重试保存。"""
        rates = [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        self._fake_rates_session(rates)

        with patch("builtins.open", side_effect=OSError("磁盘只读")):
            run_async(lambda: self.plugin.fetch_exchange_rates())
            # 内存已更新，但写盘失败：脏标记必须保留
            self.assertEqual(self.plugin.data["currency_names"]["AUD"], "澳大利亚元")
            self.assertTrue(self.plugin._currency_names_dirty)

        # 同样的牌价再来一次：即使 _remember_currency_names 返回 False 也要重试落盘
        save_calls = []
        original_save = self.plugin.save_data

        async def counting_save():
            ok = await original_save()
            save_calls.append(ok)
            return ok

        self.plugin.save_data = counting_save
        run_async(lambda: self.plugin.fetch_exchange_rates())
        self.assertEqual(save_calls, [True])
        self.assertFalse(self.plugin._currency_names_dirty)
        # 落盘成功后不再重复写
        run_async(lambda: self.plugin.fetch_exchange_rates())
        self.assertEqual(save_calls, [True])
        self.assertFalse(self.plugin._currency_names_dirty)

    def test_remember_currency_names_sets_dirty_flag(self):
        """学到新映射时置脏；重复同一份牌价返回 False 但脏标记保持原状。"""
        self.assertFalse(self.plugin._currency_names_dirty)
        rates = [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        self.assertTrue(self.plugin._remember_currency_names(rates))
        self.assertTrue(self.plugin._currency_names_dirty)
        # 落盘成功后由调用方清除；重复牌价本身不会再置脏
        self.plugin._currency_names_dirty = False
        self.assertFalse(self.plugin._remember_currency_names(rates))
        self.assertFalse(self.plugin._currency_names_dirty)

    def test_pseudo_currency_is_not_matched(self):
        """回归：`伪美元` 后台根本匹配不到牌价，不能被反向子串匹配成 `美元` 加速。"""
        self.plugin.data["monitors"][self.umo] = [{"currency": "伪美元"}]
        self.plugin.data["volatility_state"] = {"美元": {"mode": "fast"}}
        self.assertEqual(self.plugin._volatility_state_for("伪美元"), {})
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), [])
        menu = self.plugin._render_alert_menu(self.umo)
        self.assertNotIn("加速中", menu)
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 伪美元：暂无波动状态数据", text)

    def test_reverse_substring_cases_not_matched(self):
        """反向子串（状态键被规则名包含）绝不命中；正向简称仍按后台语义解析。"""
        self.plugin.data["volatility_state"] = {
            "美元": {"mode": "fast"},
            "澳大利亚元": {"mode": "fast"},
        }
        # 绝不允许的反向匹配：`伪美元`/`美元指数` 都不该被当成 `美元`
        for bogus in ("伪美元", "美元指数"):
            self.assertEqual(
                self.plugin._volatility_state_for(bogus), {}, f"{bogus} 不应命中"
            )
        # 正常精确与非简称的归一匹配仍然有效
        self.assertEqual(self.plugin._volatility_state_for("美元"), {"mode": "fast"})
        self.assertEqual(self.plugin._volatility_state_for("USD"), {"mode": "fast"})
        self.plugin.data["currency_names"]["AUD"] = "澳大利亚元"
        self.assertEqual(self.plugin._volatility_state_for("AUD"), {"mode": "fast"})

    def test_short_name_resolves_to_standard_name(self):
        """回归：规则写简称 `澳大利亚` 要对齐后台的部分匹配语义命中 `澳大利亚元`。"""
        self.plugin.data["monitors"][self.umo] = [{"currency": "澳大利亚"}]
        self.plugin.data["volatility_state"] = {"澳大利亚元": {"mode": "fast"}}
        self.assertEqual(
            self.plugin._canonical_currency("澳大利亚"), "澳大利亚元"
        )
        self.assertEqual(
            self.plugin._volatility_state_for("澳大利亚"), {"mode": "fast"}
        )
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["澳大利亚元"]
        )
        self.assertIn("加速中：澳大利亚元", self.plugin._render_alert_menu(self.umo))
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 澳大利亚元：加速中", text)
        self.assertEqual(text.count("澳大利亚元"), 1)

    def test_short_name_from_currency_names(self):
        """简称解析也覆盖 currency_names 里的值（无 volatility_state 键时）。"""
        self.plugin.data["currency_names"]["AUD"] = "澳大利亚元"
        self.assertEqual(self.plugin._canonical_currency("澳大利亚"), "澳大利亚元")
        self.plugin.data["volatility_state"] = {"澳大利亚元": {"mode": "fast"}}
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), [])
        self.plugin.data["chart_monitors"][self.umo] = ["澳大利亚"]
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["澳大利亚元"]
        )

    def test_pseudo_currency_still_never_matches(self):
        """简称解析放开后，`伪美元` 依然绝不能命中 `美元`。"""
        self.plugin.data["monitors"][self.umo] = [{"currency": "伪美元"}]
        self.plugin.data["volatility_state"] = {"美元": {"mode": "fast"}}
        self.assertEqual(self.plugin._canonical_currency("伪美元"), "伪美元")
        self.assertEqual(self.plugin._contained_currency("伪美元"), "")
        self.assertEqual(self.plugin._volatility_state_for("伪美元"), {})
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), [])
        self.assertNotIn("加速中", self.plugin._render_alert_menu(self.umo))

    def test_currency_names_persisted_to_data(self):
        """回归：学到映射要写进 self.data['currency_names'] 并落盘。"""
        self.assertIn("currency_names", self.plugin.data)
        changed = self.plugin._remember_currency_names(
            [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        )
        self.assertTrue(changed)
        self.assertEqual(self.plugin.data["currency_names"]["AUD"], "澳大利亚元")
        # 同样的牌价再来一次不算变化，避免每轮都写盘
        self.assertFalse(
            self.plugin._remember_currency_names(
                [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
            )
        )

    def test_currency_names_survive_reload(self):
        """回归：冷启动（老数据缺字段 / 有字段）都能正确加载映射。"""
        self.plugin._remember_currency_names(
            [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        )
        run_async(lambda: self.plugin.save_data())

        reloaded = MAIN.ICBCExchangeRatePlugin(self.context)
        self.assertEqual(reloaded._canonical_currency("AUD"), "澳大利亚元")

        # 老数据里没有 currency_names 时补空字典，不应报错
        raw = json.loads(Path(self.plugin.data_file).read_text(encoding="utf-8"))
        raw.pop("currency_names", None)
        Path(self.plugin.data_file).write_text(
            json.dumps(raw, ensure_ascii=False), encoding="utf-8"
        )
        legacy = MAIN.ICBCExchangeRatePlugin(self.context)
        self.assertEqual(legacy.data["currency_names"], {})
        # 字段被写坏时同样回退为空映射
        raw["currency_names"] = "broken"
        Path(self.plugin.data_file).write_text(
            json.dumps(raw, ensure_ascii=False), encoding="utf-8"
        )
        broken = MAIN.ICBCExchangeRatePlugin(self.context)
        self.assertEqual(broken.data["currency_names"], {})

    def test_aud_hits_after_cold_start_without_fetching(self):
        """回归：AUD 只靠持久化的 currency_names，冷启动未拉价也要命中中文键。"""
        self.plugin._remember_currency_names(
            [{"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}]
        )
        run_async(lambda: self.plugin.save_data())

        cold = MAIN.ICBCExchangeRatePlugin(self.context)

        async def boom():
            raise AssertionError("只读工具不应请求实时接口")

        cold.fetch_exchange_rates = boom
        cold.data["monitors"][self.umo] = [
            {"currency": "AUD", "condition": "低于", "threshold": 4.5, "type": "sell"},
            {"currency": "澳大利亚元", "condition": "高于", "threshold": 5.0, "type": "buy"},
        ]
        cold.data["volatility_state"] = {
            "澳大利亚元": {"mode": "fast", "change_pct": -0.6, "change_type": "sell"}
        }
        self.assertEqual(
            cold._session_fast_currencies(self.umo), ["澳大利亚元"]
        )
        self.assertEqual(cold._session_currencies(self.umo), ["澳大利亚元"])
        self.assertIn("加速中：澳大利亚元", cold._render_alert_menu(self.umo))
        text = run_async(lambda: cold.llm_get_alert_settings(self.event()))
        vol_section = text.split("关注币种的本地波动状态：", 1)[1]
        self.assertIn("- 澳大利亚元：加速中", vol_section)
        self.assertEqual(vol_section.count("澳大利亚元"), 1)


# --------------------------------------------------------------------------
# 本地与后台币种匹配对照
# --------------------------------------------------------------------------


class CurrencyMatchParityTests(PluginTestBase):
    """本地归一必须与后台 `_find_rate_by_currency` 的按序匹配完全一致。"""

    AUD = {"currencyENName": "AUD", "currencyCHName": "澳大利亚元"}
    MOP = {"currencyENName": "MOP", "currencyCHName": "澳门元"}

    def _assert_backend_and_local(self, rates, raw, expected):
        backend = self.plugin._find_rate_by_currency(rates, raw)
        self.assertIsNotNone(backend, f"后台未匹配到 {raw}")
        self.assertEqual(backend["currencyCHName"], expected)
        self.assertEqual(self.plugin._canonical_currency(raw), expected)

    def _forbid_fetch(self, plugin=None):
        async def boom():
            raise AssertionError("本地币种归一不应请求实时接口")

        (plugin or self.plugin).fetch_exchange_rates = boom

    def test_aud_before_mop_matches_backend(self):
        """AUD 排在 MOP 前：`澳` 与 `AU` 都和后台一样命中 `澳大利亚元`。"""
        rates = [self.AUD, self.MOP]
        self.plugin._remember_currency_names(rates)
        for raw in ("澳", "AU"):
            self._assert_backend_and_local(rates, raw, "澳大利亚元")
        self._assert_backend_and_local(rates, "澳大利亚", "澳大利亚元")
        self.assertEqual(self.plugin._contained_currency("澳"), "澳大利亚元")

        self._forbid_fetch()
        self.plugin.data["monitors"][self.umo] = [{"currency": "澳"}]
        self.plugin.data["volatility_state"] = {"澳大利亚元": {"mode": "fast"}}
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["澳大利亚元"]
        )
        self.assertIn("加速中：澳大利亚元", self.plugin._render_alert_menu(self.umo))
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 澳大利亚元：加速中", text)
        self.assertNotIn("澳门元", text)

    def test_mop_before_aud_matches_backend(self):
        """MOP 排在 AUD 前：`澳` 在后台与本地都命中 `澳门元`，`AU` 仍命中 AUD。"""
        rates = [self.MOP, self.AUD]
        self.plugin._remember_currency_names(rates)
        self._assert_backend_and_local(rates, "澳", "澳门元")
        self._assert_backend_and_local(rates, "AU", "澳大利亚元")
        self.assertEqual(self.plugin._contained_currency("澳"), "澳门元")

        self._forbid_fetch()
        self.plugin.data["monitors"][self.umo] = [{"currency": "澳"}]
        self.plugin.data["volatility_state"] = {"澳门元": {"mode": "fast"}}
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), ["澳门元"])
        self.assertIn("加速中：澳门元", self.plugin._render_alert_menu(self.umo))
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 澳门元：加速中", text)

    def test_pseudo_currency_never_matches_backend(self):
        """`伪美元` 后台匹配不到牌价，本地也绝不能误报 `美元`。"""
        rates = [self.AUD, self.MOP]
        self.plugin._remember_currency_names(rates)
        self.assertIsNone(self.plugin._find_rate_by_currency(rates, "伪美元"))
        self.assertEqual(self.plugin._canonical_currency("伪美元"), "伪美元")
        self.assertEqual(self.plugin._contained_currency("伪美元"), "")

    def test_no_code_rate_does_not_inherit_static_code(self):
        """无代码的真实牌价不能被静态表补出 USD；`D` 必须按牌价顺序命中 AUD。"""
        rates = [
            {"currencyENName": "", "currencyCHName": "美元"},
            self.AUD,
        ]
        self.plugin._remember_currency_names(rates)
        # 与后台完全一致：`D` 部分匹配到 AUD，`USD` 在本次牌价里没有命中
        self.assertEqual(
            self.plugin._find_rate_by_currency(rates, "D")["currencyCHName"],
            "澳大利亚元",
        )
        self.assertIsNone(self.plugin._find_rate_by_currency(rates, "USD"))
        self.assertEqual(self.plugin._canonical_currency("D"), "澳大利亚元")
        self.assertEqual(self.plugin._canonical_currency("USD"), "USD")

        self._forbid_fetch()
        self.plugin.data["monitors"][self.umo] = [{"currency": "D"}]
        self.plugin.data["volatility_state"] = {
            "美元": {"mode": "fast"},
            "澳大利亚元": {"mode": "fast"},
        }
        self.assertEqual(
            self.plugin._session_fast_currencies(self.umo), ["澳大利亚元"]
        )
        self.assertIn("加速中：澳大利亚元", self.plugin._render_alert_menu(self.umo))
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 澳大利亚元：加速中", text)
        self.assertNotIn("美元", text)

        # 规则 USD 不能被误补成无代码「美元」的加速状态
        self.plugin.data["monitors"][self.umo] = [{"currency": "USD"}]
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), [])
        self.assertNotIn("加速中", self.plugin._render_alert_menu(self.umo))
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- USD：暂无波动状态数据", text)

    def test_cold_start_without_rates_uses_static_fallback(self):
        """冷启动没有牌价（阶段 1 为空）时，USD 仍由静态兜底命中美元。"""
        self._forbid_fetch()
        self.assertEqual(self.plugin._latest_rate_currencies, [])
        self.assertIsNone(self.plugin._find_rate_by_currency([], "USD"))
        self.assertEqual(self.plugin._canonical_currency("USD"), "美元")

        self.plugin.data["monitors"][self.umo] = [{"currency": "USD"}]
        self.plugin.data["volatility_state"] = {"美元": {"mode": "fast"}}
        self.assertEqual(self.plugin._session_fast_currencies(self.umo), ["美元"])
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 美元：加速中", text)

    def test_currency_names_follow_rates_order_and_keep_history(self):
        """映射顺序跟随牌价；本次没出现的旧条目（含无代码中文名）保留在后面。"""

        def names():
            return list(dict.fromkeys(self.plugin._currency_aliases.values()))

        self.assertTrue(self.plugin._remember_currency_names([self.AUD, self.MOP]))
        self.assertEqual(names(), ["澳大利亚元", "澳门元"])
        # 新牌价顺序变了：新顺序排在前列，旧条目补在后面
        self.assertTrue(self.plugin._remember_currency_names([self.MOP]))
        self.assertEqual(names(), ["澳门元", "澳大利亚元"])
        # 同一份牌价重复到达不再算变化，避免每轮写盘
        self.assertFalse(self.plugin._remember_currency_names([self.MOP]))
        self.assertEqual(names(), ["澳门元", "澳大利亚元"])
        # 无英文代码的中文名也要保持顺序、不丢失
        self.assertTrue(
            self.plugin._remember_currency_names([{"currencyCHName": "日元"}, self.AUD])
        )
        self.assertEqual(names(), ["日元", "澳大利亚元", "澳门元"])

    def test_cold_start_code_matches_backend_without_fetching(self):
        """冷启动只靠持久化映射：AUD / AU / USD 均零网络命中且去重。"""
        self.plugin._remember_currency_names([self.AUD, self.MOP])
        run_async(lambda: self.plugin.save_data())

        cold = MAIN.ICBCExchangeRatePlugin(self.context)
        self._forbid_fetch(cold)
        backend = cold._find_rate_by_currency([self.MOP, self.AUD], "AU")
        self.assertEqual(backend["currencyCHName"], "澳大利亚元")
        self.assertEqual(cold._canonical_currency("AUD"), "澳大利亚元")
        self.assertEqual(cold._canonical_currency("AU"), "澳大利亚元")
        self.assertEqual(cold._canonical_currency("USD"), "美元")

        cold.data["monitors"][self.umo] = [
            {"currency": "AUD"},
            {"currency": "AU"},
            {"currency": "澳大利亚元"},
            {"currency": "USD"},
            {"currency": "美元"},
        ]
        cold.data["volatility_state"] = {
            "澳大利亚元": {"mode": "fast"},
            "美元": {"mode": "normal"},
        }
        self.assertEqual(cold._session_fast_currencies(self.umo), ["澳大利亚元"])
        self.assertEqual(cold._session_currencies(self.umo), ["澳大利亚元", "美元"])
        text = run_async(lambda: cold.llm_get_alert_settings(self.event()))
        vol_section = text.split("关注币种的本地波动状态：", 1)[1]
        self.assertIn("- 澳大利亚元：加速中", vol_section)
        self.assertIn("- 美元：常规", vol_section)
        self.assertEqual(vol_section.count("澳大利亚元"), 1)
        self.assertEqual(vol_section.count("美元"), 1)


# --------------------------------------------------------------------------
# 其它辅助方法
# --------------------------------------------------------------------------


class AlertMenuHelperTests(PluginTestBase):
    def test_pending_digest_count(self):
        self.assertEqual(self.plugin._pending_digest_count(self.umo), 0)
        self.plugin.data["pending_digest"][self.umo] = {
            "rules": {"a": {}, "b": {}},
            "events": ["x"],
        }
        self.assertEqual(self.plugin._pending_digest_count(self.umo), 3)
        self.plugin.data["pending_digest"][self.umo] = {"rules": {}}
        self.assertEqual(self.plugin._pending_digest_count(self.umo), 0)
        self.plugin.data["pending_digest"][self.umo] = "bad"
        self.assertEqual(self.plugin._pending_digest_count(self.umo), 0)

    def test_apply_patch_pending_note(self):
        self.plugin.data["notify_settings"][self.umo] = {"quiet_enabled": True}
        self.plugin.data["pending_digest"][self.umo] = {
            "rules": {"a": {}},
            "events": [],
        }

        settings, notes = run_async(
            lambda: self.plugin._apply_notify_patch_with_notes(
                self.umo, {"quiet_enabled": False}
            )
        )
        self.assertFalse(settings["quiet_enabled"])
        self.assertIn("已暂存的提醒会在下次检查时发送。", notes)

    def test_apply_patch_repeat_note(self):
        self.plugin.data["notify_settings"][self.umo] = {"anti_spam": False}
        _, notes = run_async(
            lambda: self.plugin._apply_notify_patch_with_notes(
                self.umo, {"repeat_hours": 4}
            )
        )
        self.assertIn("当前未开启防刷屏，重复提醒不会生效。", notes)

    def test_apply_patch_no_notes_on_plain_toggle(self):
        _, notes = run_async(
            lambda: self.plugin._apply_notify_patch_with_notes(
                self.umo, {"anti_spam": False}
            )
        )
        self.assertEqual(notes, [])

    def test_wake_prefixes_falls_back_to_slash(self):
        self.assertEqual(self.plugin._wake_prefixes(self.umo), ["/"])
        self.context._config["wake_prefix"] = ["!", "/"]
        self.assertEqual(self.plugin._wake_prefixes(self.umo), ["!", "/"])

    def test_wake_prefixes_survives_broken_context(self):
        self.plugin.context = None
        self.assertEqual(self.plugin._wake_prefixes(self.umo), ["/"])

    def test_menu_reply_is_command_variants(self):
        self.assertTrue(
            self.plugin._menu_reply_is_command(
                self.event(text="help", raw_text="/help"), self.umo
            )
        )
        self.assertFalse(
            self.plugin._menu_reply_is_command(
                self.event(text="2 4", raw_text="2 4"), self.umo
            )
        )
        self.assertFalse(
            self.plugin._menu_reply_is_command(
                self.event(text="", raw_text=""), self.umo
            )
        )


# --------------------------------------------------------------------------
# 大模型工具
# --------------------------------------------------------------------------


class LlmToolTests(PluginTestBase):
    def test_get_alert_settings_does_not_fetch_rates(self):
        async def boom():
            raise AssertionError("查询提醒设置不应请求实时接口")

        self.plugin.fetch_exchange_rates = boom
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "美元", "condition": "低于", "threshold": 7.0, "type": "sell"}
        ]
        self.plugin.data["chart_monitors"][self.umo] = ["欧元"]
        self.plugin.data["volatility_state"] = {
            "美元": {
                "mode": "fast",
                "since": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "change_pct": -0.42,
                "change_type": "sell",
            },
            "欧元": {"mode": "normal", "change_pct": 0.1, "change_type": "buy"},
        }
        self.plugin.data["pending_digest"][self.umo] = {
            "rules": {"a": {}},
            "events": ["10:00 汇率提醒"],
        }
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("当前会话的提醒设置：", text)
        self.assertIn("防刷屏 开启", text)
        self.assertIn("当前不处于免打扰时段", text)
        self.assertIn("待汇总提醒：2 条", text)
        self.assertIn("- 美元：加速中", text)
        self.assertIn("-0.42%", text)
        self.assertIn("- 欧元：常规", text)
        self.assertIn("购汇价", text)

    def test_get_alert_settings_matches_english_rules(self):
        """回归：规则里写 USD 也要命中以「美元」为键的本地波动状态，且不重复。"""

        async def boom():
            raise AssertionError("查询提醒设置不应请求实时接口")

        self.plugin.fetch_exchange_rates = boom
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "USD", "condition": "低于", "threshold": 7.0, "type": "sell"}
        ]
        self.plugin.data["chart_monitors"][self.umo] = ["美元"]
        self.plugin.data["volatility_state"] = {
            "美元": {"mode": "fast", "change_pct": -0.5, "change_type": "sell"}
        }
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- USD 购汇价 低于 7.0", text)
        self.assertIn("曲线追踪：美元", text)
        vol_section = text.split("关注币种的本地波动状态：", 1)[1]
        self.assertIn("- 美元：加速中", vol_section)
        self.assertEqual(vol_section.count("美元"), 1)

    def test_get_alert_settings_without_targets(self):
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("当前会话还没有监控规则或曲线追踪", text)

    def test_get_alert_settings_unknown_state(self):
        self.plugin.data["monitors"][self.umo] = [{"currency": "美元"}]
        text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("- 美元：暂无波动状态数据", text)

    def test_get_alert_settings_quiet_active_with_frozen_clock(self):
        self.plugin.data["notify_settings"][self.umo] = {
            "quiet_enabled": True,
            "quiet_start": "00:00",
            "quiet_end": "23:59",
        }

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 1, 12, 0)

        with patch.object(MAIN, "datetime", FrozenDatetime):
            text = run_async(
                lambda: self.plugin.llm_get_alert_settings(self.event())
            )
        self.assertIn("当前处于免打扰时段", text)

    def test_get_alert_settings_no_session(self):
        text = run_async(
            lambda: self.plugin.llm_get_alert_settings(self.event(umo=""))
        )
        self.assertEqual(text, "无法识别当前会话。")

    def test_update_alert_settings_preset(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(self.event(), preset="安静")
        )
        self.assertIn("已应用「安静」预设", text)
        self.assertIn("当前配置：", text)
        self.assertTrue(self.stored_settings()["quiet_enabled"])

    def test_update_alert_settings_partial_keeps_other_fields(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(self.event(), anti_spam="off")
        )
        self.assertIn("防刷屏已关闭", text)
        self.assertIn("当前配置：防刷屏 关闭 · 重复提醒 关闭", text)
        self.assertEqual(self.stored_settings(), {"anti_spam": False})

    def test_update_alert_settings_range_keeps_switch_unchanged(self):
        """回归：只传时段不能意外开启原本关闭的免打扰。"""
        self.plugin.data["notify_settings"][self.umo] = {
            "quiet_enabled": False,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
        }
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(), quiet_range="22:30-07:30"
            )
        )
        self.assertIn("免打扰时段改为 22:30-07:30", text)
        self.assertIn("未改动免打扰开关", text)
        self.assertEqual(self.stored_settings()["quiet_start"], "22:30")
        self.assertFalse(self.stored_settings()["quiet_enabled"])

    def test_update_alert_settings_range_with_switch_on(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(), quiet_range="22:30-07:30", quiet_enabled="on"
            )
        )
        self.assertIn("免打扰已开启", text)
        self.assertIn("免打扰时段改为 22:30-07:30", text)
        self.assertTrue(self.stored_settings()["quiet_enabled"])

    def test_update_alert_settings_range_with_switch_off(self):
        self.plugin.data["notify_settings"][self.umo] = {
            "quiet_enabled": True,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
        }
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(), quiet_range="22:30-07:30", quiet_enabled="off"
            )
        )
        self.assertIn("免打扰已关闭", text)
        self.assertFalse(self.stored_settings()["quiet_enabled"])
        self.assertEqual(self.stored_settings()["quiet_start"], "22:30")

    def test_update_alert_settings_notes(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(self.event(), volatility="on")
        )
        self.assertIn("当前会话还没有监控规则或曲线追踪，添加后才会生效。", text)

    def test_update_alert_settings_repeat_note(self):
        self.plugin.data["notify_settings"][self.umo] = {"anti_spam": False}
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(), repeat_hours="4"
            )
        )
        self.assertIn("当前未开启防刷屏，重复提醒不会生效。", text)

    def test_update_alert_settings_invalid_switch(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(), volatility="maybe"
            )
        )
        self.assertTrue(text.startswith("修改提醒设置失败："))
        self.assertIn("无法识别的开关值", text)
        self.assertEqual(self.stored_settings(), {})

    def test_update_alert_settings_invalid_preset(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(self.event(), preset="超高频")
        )
        self.assertIn("未知预设", text)
        self.assertEqual(self.stored_settings(), {})

    def test_update_alert_settings_nothing_given(self):
        text = run_async(lambda: self.plugin.llm_update_alert_settings(self.event()))
        self.assertIn("未指定需要修改的提醒设置项。", text)

    def test_update_alert_settings_no_session(self):
        text = run_async(
            lambda: self.plugin.llm_update_alert_settings(
                self.event(umo=""), preset="高频"
            )
        )
        self.assertEqual(text, "无法识别当前会话。")

    def test_tool_docstrings_declare_args(self):
        registered = [call for kind, call in FILTER_CALLS if kind == "llm_tool"]
        for name in (
            "icbc_query_rate",
            "icbc_get_alert_settings",
            "icbc_update_alert_settings",
            "icbc_manage_monitor",
            "icbc_manage_chart",
            "icbc_update_global_settings",
        ):
            self.assertIn(name, registered)
        doc = MAIN.ICBCExchangeRatePlugin.llm_update_alert_settings.__doc__
        for param in (
            "preset(string)",
            "anti_spam(string)",
            "repeat_hours(string)",
            "quiet_enabled(string)",
            "quiet_range(string)",
            "volatility(string)",
        ):
            self.assertIn(param, doc)
        self.assertIn("仅修改起止时间", doc)
        get_doc = MAIN.ICBCExchangeRatePlugin.llm_get_alert_settings.__doc__
        self.assertIn("scope(string)", get_doc)
        self.assertIn("include_global_params(string)", get_doc)


class ExtendedLlmToolsTests(PluginTestBase):
    """覆盖扩展后的全功能大模型工具与新增纯参数校验。"""

    SAMPLE_RATES = [
        {
            "currencyCHName": "美元",
            "currencyENName": "USD",
            "foreignBuy": "7.1000",
            "foreignSell": "7.1300",
            "cashBuy": "7.0400",
            "cashSell": "7.1300",
            "publishDate": "2026-12-09",
            "publishTime": "18:00:00",
        },
        {
            "currencyCHName": "日元",
            "currencyENName": "JPY",
            "foreignBuy": "0.0470",
            "foreignSell": "0.0475",
            "cashBuy": "0.0455",
            "cashSell": "0.0475",
            "publishDate": "2026-12-09",
            "publishTime": "18:00:00",
        },
    ]

    def test_pure_validators(self):
        self.assertEqual(ALERT.parse_price_type("购汇价"), "sell")
        self.assertEqual(ALERT.parse_price_type("sell"), "sell")
        self.assertEqual(ALERT.parse_price_type("结汇价"), "buy")
        self.assertEqual(ALERT.parse_price_type("buy"), "buy")
        self.assertIsNone(ALERT.parse_price_type("", allow_empty=True))
        with self.assertRaises(ValueError):
            ALERT.parse_price_type("unknown")
        self.assertEqual(ALERT.parse_condition("高于"), "高于")
        self.assertEqual(ALERT.parse_condition("<"), "低于")
        self.assertIsNone(ALERT.parse_condition("", allow_empty=True))
        with self.assertRaises(ValueError):
            ALERT.parse_condition("等于")
        self.assertAlmostEqual(ALERT.parse_positive_threshold("7.12"), 7.12)
        for bad in ("", "0", "-1", "abc", "nan", "inf", True, False):
            with self.assertRaises(ValueError):
                ALERT.parse_positive_threshold(bad)
        self.assertEqual(ALERT.parse_query_scope(""), "current")
        self.assertEqual(ALERT.parse_query_scope("all"), "all")
        with self.assertRaises(ValueError):
            ALERT.parse_query_scope("other")
        self.assertEqual(ALERT.resolve_alert_param_key("触发"), "trigger_pct")
        self.assertEqual(ALERT.resolve_alert_param_key("trigger_pct"), "trigger_pct")
        with self.assertRaises(ValueError):
            ALERT.resolve_alert_param_key("不存在")
        formatted = ALERT.format_alert_params(ALERT.DEFAULT_ALERT_PARAMS)
        self.assertIn("trigger_pct", formatted)
        self.assertIn("rearm_pct", formatted)

    def test_query_rate_single_and_summary(self):
        self.offline_rates(self.SAMPLE_RATES)
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "美元", "condition": "低于", "threshold": 7.1, "type": "sell"}
        ]
        self.plugin.data["price_extremes"]["美元"] = {
            "sell_low": {"price": 7.08, "time": "2026-12-09 10:00:00"}
        }
        single = run_async(lambda: self.plugin.llm_query_rate(self.event(), "USD"))
        self.assertIn("美元(USD)", single)
        self.assertIn("购汇价: 7.1300", single)
        self.assertIn("购汇价最低: 7.08", single)

        summary = run_async(lambda: self.plugin.llm_query_rate(self.event(), ""))
        self.assertIn("美元(USD)", summary)
        self.assertIn("日元(JPY)", summary)

        missing = run_async(lambda: self.plugin.llm_query_rate(self.event(), "火星币"))
        self.assertIn("未找到", missing)

        self.offline_rates([])
        offline = run_async(lambda: self.plugin.llm_query_rate(self.event(), "美元"))
        self.assertIn("无法获取最新汇率数据", offline)

    @patch.object(FakeEvent, "is_admin", lambda self: True)
    def test_get_alert_settings_includes_rules_and_cross_session_hint(self):
        other_umo = "qq_official:GroupMessage:999999"
        self.plugin.data["known_sessions"][other_umo] = "换汇交流群"
        self.plugin.data["monitors"][other_umo] = [
            {
                "currency": "美元",
                "condition": "低于",
                "threshold": 7.1,
                "type": "sell",
                "last_triggered": True,
                "notified_price": 7.09,
            }
        ]
        self.plugin.data["chart_monitors"][other_umo] = ["美元"]
        self.plugin.data["chart_data"]["美元"] = [{"time": "2026-12-09 12:00", "buy": 7.1, "sell": 7.13}]

        # 当前会话没有规则时，明确提示其他会话存在配置
        cur_text = run_async(lambda: self.plugin.llm_get_alert_settings(self.event()))
        self.assertIn("监控规则：无", cur_text)
        self.assertIn("其他会话中检测到 1 个已配置监控或追踪的会话", cur_text)
        self.assertIn("换汇交流群", cur_text)
        self.assertIn("scope='all'", cur_text)

        # scope=all 可查看全部已配置会话详情并支持附带全局参数
        all_text = run_async(
            lambda: self.plugin.llm_get_alert_settings(
                self.event(), scope="all", include_global_params="on"
            )
        )
        self.assertIn("共找到 1 个已配置会话", all_text)
        self.assertIn("换汇交流群", all_text)
        self.assertIn("- 美元 购汇价 低于 7.1（已推送，上次提醒 7.09）", all_text)
        self.assertIn("曲线追踪：美元（1 条）", all_text)
        self.assertIn("全局提醒参数：", all_text)
        self.assertIn("trigger_pct", all_text)

        bad_scope = run_async(
            lambda: self.plugin.llm_get_alert_settings(self.event(), scope="invalid")
        )
        self.assertIn("查询失败", bad_scope)

    def test_manage_monitor_add_update_and_delete(self):
        self.offline_rates(self.SAMPLE_RATES)

        # 新增购汇价规则（传入英文代码应归一为标准中文名「美元」）
        added = run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "add", "USD", "购汇价", "低于", "7.15"
            )
        )
        self.assertIn("已添加监控规则：当 美元 购汇价 低于 7.15", added)
        rules = self.plugin.data["monitors"][self.umo]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["currency"], "美元")
        self.assertEqual(rules[0]["type"], "sell")
        self.assertEqual(rules[0]["threshold"], 7.15)

        # 重复添加同阈值拒绝
        dup = run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "add", "美元", "sell", "低于", "7.15"
            )
        )
        self.assertIn("无需重复添加", dup)

        # 更新阈值并清空防刷屏残留字段
        rules[0]["last_triggered"] = True
        rules[0]["notified_price"] = 7.14
        rules[0]["notified_at"] = "2026-12-09 12:00:00"
        updated = run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "add", "美元", "购汇价", "低于", "7.08"
            )
        )
        self.assertIn("已更新监控规则", updated)
        self.assertFalse(rules[0]["last_triggered"])
        self.assertNotIn("notified_price", rules[0])

        # 再加一条结汇价规则，按价格类型精准删除
        run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "add", "美元", "结汇价", "高于", "7.20"
            )
        )
        self.assertEqual(len(self.plugin.data["monitors"][self.umo]), 2)

        del_buy = run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "delete", "USD", "结汇价"
            )
        )
        self.assertIn("已删除 美元 的 1 条结汇价监控规则", del_buy)
        self.assertEqual(len(self.plugin.data["monitors"][self.umo]), 1)

        # 不传价格类型删除剩余全部
        del_all = run_async(
            lambda: self.plugin.llm_manage_monitor(self.event(), "delete", "美元")
        )
        self.assertIn("剩余 0 条监控规则", del_all)

        # 非法阈值拦截
        bad_val = run_async(
            lambda: self.plugin.llm_manage_monitor(
                self.event(), "add", "美元", "购汇价", "低于", "-5"
            )
        )
        self.assertIn("保存监控规则失败", bad_val)

    @patch.object(FakeEvent, "is_admin", lambda self: True)
    def test_manage_chart_lifecycle_and_send_chart(self):
        self.offline_rates(self.SAMPLE_RATES)

        # 无追踪时开定时推图被拦截
        no_track = run_async(
            lambda: self.plugin.llm_manage_chart(
                self.event(), "set_auto", enabled="on"
            )
        )
        self.assertIn("还没有曲线追踪币种", no_track)

        # 添加追踪（英文代码归一为中文名）
        add_res = run_async(
            lambda: self.plugin.llm_manage_chart(self.event(), "add", currency="USD")
        )
        self.assertIn("已将 美元 加入", add_res)
        self.assertEqual(self.plugin.data["chart_monitors"][self.umo], ["美元"])

        # 开启定时推图并设置会话级 Cron，然后恢复默认
        auto_on = run_async(
            lambda: self.plugin.llm_manage_chart(
                self.event(), "set_auto", enabled="on"
            )
        )
        self.assertIn("已开启当前会话的定时走势图推送", auto_on)
        self.assertTrue(self.plugin.data["chart_auto_send"][self.umo])

        cron_ok = run_async(
            lambda: self.plugin.llm_manage_chart(
                self.event(), "set_cron", cron_expr="0 9 * * *"
            )
        )
        self.assertIn("0 9 * * *", cron_ok)
        self.assertEqual(self.plugin.data["chart_cron_by_session"][self.umo], "0 9 * * *")

        cron_reset = run_async(
            lambda: self.plugin.llm_manage_chart(
                self.event(), "set_cron", cron_expr="default"
            )
        )
        self.assertIn("已恢复当前会话为全局默认推送计划", cron_reset)
        self.assertNotIn(self.umo, self.plugin.data["chart_cron_by_session"])

        cron_global = run_async(
            lambda: self.plugin.llm_manage_chart(
                self.event(), "set_cron", cron_expr="0 10 * * 1-5", scope="global"
            )
        )
        self.assertIn("全局默认走势图推送时间", cron_global)
        self.assertEqual(self.plugin.data["chart_cron"], "0 10 * * 1-5")

        # 立即生成并发送走势图图片
        self.plugin.data["chart_data"]["美元"] = [
            {"time": "2026-12-09 10:00", "buy": 7.10, "sell": 7.13},
            {"time": "2026-12-09 12:00", "buy": 7.11, "sell": 7.14},
        ]
        ev = self.event()
        fake_path = os.path.join(FakeStarTools.data_dir, "usd_chart.png")
        with patch.object(
            MAIN.ExchangeRateChartGenerator, "generate", return_value=fake_path
        ), patch.object(self.plugin, "_delayed_remove_file", new=AsyncMock()) as remove:
            async def send_chart():
                result = await self.plugin.llm_manage_chart(ev, "send_chart", currency="USD")
                await asyncio.sleep(0)
                remove.assert_awaited_once_with(fake_path)
                return result

            sent_res = run_async(send_chart)
        self.assertIn("已生成并发送 美元 的汇率走势图", sent_res)
        self.assertEqual(ev.sent, [("image", fake_path)])

        # 移除追踪
        del_res = run_async(
            lambda: self.plugin.llm_manage_chart(self.event(), "delete", currency="USD")
        )
        self.assertIn("已移除 美元 的汇率曲线追踪", del_res)
        self.assertEqual(self.plugin.data["chart_monitors"][self.umo], [])

    @patch.object(FakeEvent, "is_admin", lambda self: True)
    def test_update_global_settings_atomic_validation(self):
        # 单独改全局监控 Cron 与单个全局参数
        res = run_async(
            lambda: self.plugin.llm_update_global_settings(
                self.event(),
                monitor_cron="0 * * * *",
                param_name="触发",
                param_value="0.45",
            )
        )
        self.assertIn("0 * * * *", res)
        self.assertIn("trigger_pct", res)
        self.assertEqual(self.plugin.data["cron"], "0 * * * *")
        self.assertEqual(self.plugin.data["alert_params"]["trigger_pct"], 0.45)

        # 原子性：若参数非法（退出阈值 >= 触发阈值），即使 Cron 合法也不能半截写入
        bad = run_async(
            lambda: self.plugin.llm_update_global_settings(
                self.event(),
                monitor_cron="*/15 * * * *",
                param_name="exit_pct",
                param_value="0.5",
            )
        )
        self.assertIn("修改全局参数失败", bad)
        self.assertEqual(self.plugin.data["cron"], "0 * * * *")

        # 缺参拦截
        half = run_async(
            lambda: self.plugin.llm_update_global_settings(
                self.event(), param_name="步长"
            )
        )
        self.assertIn("必须同时提供", half)

        empty = run_async(
            lambda: self.plugin.llm_update_global_settings(self.event())
        )
        self.assertIn("未指定需要修改的全局配置", empty)


class LlmToolRoutingTests(PluginTestBase):
    """覆盖 LLM 工具优先路由纯逻辑与 @filter.on_llm_request 条件注入。"""

    def test_should_hint_positive_cases(self):
        positives = [
            "查看日元汇率",
            "当前日元的购汇价",
            "美元现在多少钱",
            "100日元换多少人民币",
            "JPY 现在多少",
            "看看现在的汇率提醒设置",
            "把防刷屏关掉",
            "对比工行和中行的日元汇率",
            "你现在有哪些 icbc_ 工具",
            "帮我把美元监控规则删掉",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(ALERT.should_hint_icbc_tools(text))

        # 插件历史出现过的自定义币种也能匹配
        self.assertTrue(
            ALERT.should_hint_icbc_tools(
                "丹麦克朗现在多少", extra_currencies=("丹麦克朗", "DKK")
            )
        )
        self.assertTrue(
            ALERT.should_hint_icbc_tools(
                "DKK price", extra_currencies=("丹麦克朗", "DKK")
            )
        )

    def test_should_hint_negative_cases(self):
        negatives = [
            "",
            "   ",
            "今天吃什么",
            "明天早上8点提醒我开会",
            "工行信用卡积分怎么换",
            "中国银行当前日元购汇价",
            "中行美元汇率",
            "BOC JPY 卖出价",
            "招行欧元现汇卖出价",
            "昨天去日本旅游买了手办",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(ALERT.should_hint_icbc_tools(text))

        # 长度小于 2 的历史规则简称（如「澳」）不会误伤无关语句
        self.assertFalse(
            ALERT.should_hint_icbc_tools("明天澳门天气怎么样", extra_currencies=("澳",))
        )

    def test_build_llm_tool_hint_variants(self):
        self.assertEqual(ALERT.build_llm_tool_hint([]), "")
        self.assertEqual(ALERT.build_llm_tool_hint(["web_search_tavily"]), "")

        with_query = ALERT.build_llm_tool_hint(
            ["icbc_query_rate", "icbc_get_alert_settings", "icbc_query_rate"]
        )
        self.assertIn(ALERT.LLM_RATE_TOOL_HINT_MARKER, with_query)
        self.assertIn("icbc_query_rate", with_query)
        self.assertIn("tavily", with_query.lower())

        without_query = ALERT.build_llm_tool_hint(["icbc_get_alert_settings"])
        self.assertIn(ALERT.LLM_RATE_TOOL_HINT_MARKER, without_query)
        self.assertIn("icbc_get_alert_settings", without_query)
        self.assertNotIn("icbc_query_rate", without_query)

    def test_inject_hint_when_active_and_idempotent(self):
        tool_set = types.SimpleNamespace(
            tools=[
                types.SimpleNamespace(name="web_search_tavily", active=True),
                types.SimpleNamespace(name="icbc_query_rate", active=True),
                types.SimpleNamespace(name="icbc_get_alert_settings", active=True),
            ]
        )
        req = types.SimpleNamespace(
            prompt="当前日元的购汇价",
            system_prompt="你是助手。",
            func_tool=tool_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req))
        self.assertIn(ALERT.LLM_RATE_TOOL_HINT_MARKER, req.system_prompt)
        self.assertIn("icbc_query_rate", req.system_prompt)

        # 幂等：重复触发不会重复拼接
        once = req.system_prompt
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req))
        self.assertEqual(req.system_prompt, once)

    def test_inject_skipped_when_disabled_or_irrelevant_or_other_bank(self):
        # 1) 未启用任何 icbc_* 工具
        req_no_tool = types.SimpleNamespace(
            prompt="当前日元的购汇价",
            system_prompt="base",
            func_tool=types.SimpleNamespace(
                tools=[types.SimpleNamespace(name="web_search_tavily", active=True)]
            ),
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_no_tool))
        self.assertEqual(req_no_tool.system_prompt, "base")

        # 2) icbc_* 工具存在但 active=False
        req_inactive = types.SimpleNamespace(
            prompt="当前日元的购汇价",
            system_prompt="base",
            func_tool=types.SimpleNamespace(
                tools=[types.SimpleNamespace(name="icbc_query_rate", active=False)]
            ),
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_inactive))
        self.assertEqual(req_inactive.system_prompt, "base")

        # 3) 普通闲聊
        active_set = types.SimpleNamespace(
            tools=[types.SimpleNamespace(name="icbc_query_rate", active=True)]
        )
        req_chat = types.SimpleNamespace(
            prompt="今天吃什么",
            system_prompt="base",
            func_tool=active_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_chat))
        self.assertEqual(req_chat.system_prompt, "base")

        # 4) 明确指定中国银行
        req_boc = types.SimpleNamespace(
            prompt="中国银行当前日元的购汇价",
            system_prompt="base",
            func_tool=active_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_boc))
        self.assertEqual(req_boc.system_prompt, "base")

    def test_inject_falls_back_to_event_message_str_and_hook_registered(self):
        req = types.SimpleNamespace(
            prompt="",
            system_prompt="",
            func_tool=[{"name": "icbc_query_rate", "active": True}],
        )
        ev = self.event(text="查看日元汇率")
        run_async(lambda: self.plugin.inject_icbc_tool_hint(ev, req))
        self.assertTrue(req.system_prompt.startswith(ALERT.LLM_RATE_TOOL_HINT_MARKER))

        self.assertIn(("on_llm_request", "inject_icbc_tool_hint"), FILTER_CALLS)
        doc = MAIN.ICBCExchangeRatePlugin.llm_query_rate.__doc__ or ""
        self.assertIn("不要改用网页搜索", doc)
        self.assertIn("购汇价", doc)

    def test_suppress_web_search_pure_logic(self):
        tools_all = ("icbc_query_rate", "icbc_get_alert_settings")
        for text in (
            "查看日元汇率",
            "当前日元的购汇价",
            "美元现在多少钱",
            "100日元换多少人民币",
            "看看现在的汇率提醒设置",
            "帮我把美元监控删掉",
        ):
            with self.subTest(suppress=text):
                self.assertTrue(
                    ALERT.should_suppress_web_search_for_icbc(
                        text, active_icbc_tools=tools_all
                    )
                )

        # 仅启用提醒管理工具、未启用 icbc_query_rate 时：提醒设置让位，但查实时汇率不让位
        alert_only = ("icbc_get_alert_settings",)
        self.assertTrue(
            ALERT.should_suppress_web_search_for_icbc(
                "看看现在的汇率提醒设置", active_icbc_tools=alert_only
            )
        )
        self.assertFalse(
            ALERT.should_suppress_web_search_for_icbc(
                "当前日元的购汇价", active_icbc_tools=alert_only
            )
        )

        # 他行对比、新闻/原因分析、显式联网、跨行比价必须保留联网搜索
        for text in (
            "中国银行当前日元购汇价",
            "对比工行和中行的日元汇率",
            "日元为什么又跌了",
            "哪家银行日元购汇最划算",
            "联网搜一下最近美元汇率新闻",
            "分析一下欧元近期走势原因",
            "今天离岸人民币美元汇率多少",
        ):
            with self.subTest(keep_web=text):
                self.assertFalse(
                    ALERT.should_suppress_web_search_for_icbc(
                        text, active_icbc_tools=tools_all
                    )
                )

    def test_inject_suppresses_web_search_without_mutating_original_toolset(self):
        original_tools = [
            types.SimpleNamespace(name="web_search_tavily", active=True),
            types.SimpleNamespace(name="tavily_extract_web_page", active=True),
            types.SimpleNamespace(name="future_task", active=True),
            types.SimpleNamespace(name="icbc_query_rate", active=True),
        ]
        orig_set = types.SimpleNamespace(tools=list(original_tools))
        req = types.SimpleNamespace(
            prompt="当前日元的购汇价",
            system_prompt="你是助手。",
            func_tool=orig_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req))

        kept_names = [t.name for t in req.func_tool.tools]
        self.assertEqual(kept_names, ["future_task", "icbc_query_rate"])
        # 绝不原地修改原 ToolSet 对象的 tools 列表
        self.assertEqual(
            [t.name for t in orig_set.tools],
            ["web_search_tavily", "tavily_extract_web_page", "future_task", "icbc_query_rate"],
        )

        # 对比工行和中行：保留联网搜索，但仍追加提示词
        req_cmp = types.SimpleNamespace(
            prompt="对比工行和中行的日元汇率",
            system_prompt="你是助手。",
            func_tool=orig_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_cmp))
        self.assertIn("tavily_extract_web_page", [t.name for t in req_cmp.func_tool.tools])
        self.assertIn(ALERT.LLM_RATE_TOOL_HINT_MARKER, req_cmp.system_prompt)

        # 问涨跌原因：保留联网搜索，仍追加提示词
        req_why = types.SimpleNamespace(
            prompt="今天日元汇率为什么跌了",
            system_prompt="你是助手。",
            func_tool=orig_set,
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req_why))
        self.assertIn("web_search_tavily", [t.name for t in req_why.func_tool.tools])
        self.assertIn(ALERT.LLM_RATE_TOOL_HINT_MARKER, req_why.system_prompt)

    def test_inject_logs_when_icbc_tools_missing_on_fx_query(self):
        before_len = len(MAIN.logger.records)
        req = types.SimpleNamespace(
            prompt="当前日元的购汇价",
            system_prompt="base",
            func_tool=types.SimpleNamespace(
                tools=[
                    types.SimpleNamespace(name="web_search_tavily", active=True),
                    types.SimpleNamespace(name="tavily_extract_web_page", active=True),
                ]
            ),
        )
        run_async(lambda: self.plugin.inject_icbc_tool_hint(self.event(), req))
        self.assertEqual(req.system_prompt, "base")
        self.assertEqual(
            [t.name for t in req.func_tool.tools],
            ["web_search_tavily", "tavily_extract_web_page"],
        )
        new_logs = [msg for _, msg in MAIN.logger.records[before_len:]]
        self.assertTrue(
            any("[icbc_llm_route]" in msg and "跳过路由" in msg for msg in new_logs),
            new_logs,
        )


# --------------------------------------------------------------------------
# 文案与既有指令回归
# --------------------------------------------------------------------------


class DocsAndRegressionTests(PluginTestBase):
    def test_help_mentions_icbc_set(self):
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.help_cmd(self.event())))
        )
        help_text = texts[0]
        self.assertIn("/icbc_set [快捷操作]", help_text)
        self.assertIn("安静 / 默认 / 高频", help_text)
        for line in (
            "/icbc_antispam [on/off]",
            "/icbc_repeat [小时]",
            "/icbc_quiet [on/off]",
            "/icbc_vol [on/off]",
            "/icbc_param [名称] [数值]",
        ):
            self.assertIn(line, help_text)

    def test_list_mentions_icbc_set(self):
        self.plugin.data["monitors"][self.umo] = [
            {"currency": "美元", "condition": "低于", "threshold": 7.0, "type": "sell"}
        ]
        texts = collect_plain(
            run_async(lambda: collect(self.plugin.list_monitors(self.event())))
        )
        self.assertIn("（发 /icbc_set 快速调整）", texts[0])
        self.assertIn("※ 提醒设置:", texts[0])

    def test_legacy_notify_commands_unchanged(self):
        async def scenario():
            event = self.event()
            antispam = await collect(self.plugin.antispam_cmd(event, "off"))
            repeat = await collect(self.plugin.repeat_cmd(event, "4"))
            quiet = await collect(self.plugin.quiet_cmd(event, "on", "23:00-08:00"))
            usage = await collect(self.plugin.antispam_cmd(event, "maybe"))
            vol_usage = await collect(self.plugin.volatility_cmd(event, "maybe"))
            return antispam, repeat, quiet, usage, vol_usage

        antispam, repeat, quiet, usage, vol_usage = run_async(scenario)
        self.assertIn("已关闭防刷屏", collect_plain(antispam)[0])
        self.assertIn("每 4 小时再提醒一次", collect_plain(repeat)[0])
        self.assertIn("已开启免打扰：23:00-08:00", collect_plain(quiet)[0])
        self.assertIn("用法", collect_plain(usage)[0])
        self.assertIn("用法", collect_plain(vol_usage)[0])

    def test_legacy_repeat_rejects_bool_and_huge(self):
        self.plugin.data["notify_settings"][self.umo] = {"repeat_hours": 4}
        # 存量数据里的超大值不会让菜单渲染崩溃
        self.plugin.data["notify_settings"][self.umo] = {"repeat_hours": 10**400}
        menu = self.plugin._render_alert_menu(self.umo)
        self.assertIn("2. 重复提醒：关闭", menu)

    def test_parse_switch_unchanged(self):
        self.assertIs(MAIN.ICBCExchangeRatePlugin._parse_switch("on"), True)
        self.assertIs(MAIN.ICBCExchangeRatePlugin._parse_switch("关闭"), False)
        self.assertIsNone(MAIN.ICBCExchangeRatePlugin._parse_switch("maybe"))

    def test_command_registered(self):
        self.assertIn(("command", "icbc_set"), FILTER_CALLS)

    def test_readme_documents_menu_and_tools(self):
        readme = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("/icbc_set", readme)
        self.assertIn("icbc_get_alert_settings", readme)
        self.assertIn("icbc_update_alert_settings", readme)
        self.assertIn("安静", readme)

    def test_no_emoji_in_help_and_menu(self):
        help_text = collect_plain(
            run_async(lambda: collect(self.plugin.help_cmd(self.event())))
        )[0]
        self.assertIsNone(EMOJI_PATTERN.search(help_text))
        self.assertIsNone(EMOJI_PATTERN.search(self.plugin._render_alert_menu(self.umo)))


class AlertRegressionTests(PluginTestBase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 14, 9)
        self.rates = ExtendedLlmToolsTests.SAMPLE_RATES[:1]
        self.rule = {
            "currency": "USD",
            "type": "sell",
            "condition": "高于",
            "threshold": 7.0,
            "last_triggered": False,
        }
        self.plugin.data["monitors"][self.umo] = [self.rule]

    def post(self, handler, **payload):
        with patch.object(FakeRequest, "json", AsyncMock(return_value=payload)):
            return run_async(handler)

    def test_invalid_numbers_and_recovery(self):
        for value in (True, "nan", "-inf", "1e309", 10**400):
            with self.assertRaises(ValueError):
                ALERT.validate_param("window_minutes", value)
            result = self.post(
                self.plugin.page_save_monitor,
                threshold=value,
                currency="美元",
                type="sell",
                condition="高于",
                session_id=self.umo,
            )
            self.assertIn("error", result)
        self.assertEqual(self.rule["threshold"], 7)
        Path(self.plugin.data_file).write_text(
            '{"alert_params":{"window_minutes":"inf"},"notify_settings":{"a":{"volatility":"off","repeat_hours":true}},"monitors":{"a":[{"threshold":NaN}]}}',
            encoding="utf8",
        )
        self.plugin.load_data()
        self.assertEqual(self.plugin._alert_params()["window_minutes"], 60)
        self.assertFalse(self.plugin._notify_for("a")["volatility"])
        self.assertEqual(self.plugin._notify_for("a")["repeat_hours"], 0)
        MAIN.json.dumps(run_async(self.plugin.page_get_state), allow_nan=False)

    def test_bad_rules_do_not_block_other_monitors(self):
        p = self.plugin
        legacy = dict(self.rule, notified_price="bad")
        del legacy["type"]
        data = {
            "monitors": {
                "broken": [
                    None,
                    42,
                    {"threshold": 1},
                    {"currency": "美元"},
                    dict(self.rule, currency=[]),
                    dict(self.rule, type="bad"),
                ],
                "wrong": "not a list",
                self.umo: [False, legacy],
            }
        }
        Path(p.data_file).write_text(MAIN.json.dumps(data), encoding="utf8")
        p.load_data()
        self.assertFalse(p.data["monitors"]["broken"])
        self.assertFalse(p.data["monitors"]["wrong"])
        self.assertEqual(p.data["monitors"][self.umo], [self.rule])
        self.context.send_message = AsyncMock(return_value=True)

        async def stop_after_check(waiter, timeout):
            waiter.close()
            raise asyncio.CancelledError

        with (
            patch.object(p, "fetch_exchange_rates", AsyncMock(return_value=self.rates)),
            patch.object(MAIN.asyncio, "wait_for", stop_after_check),
            patch.object(MAIN.asyncio, "sleep", side_effect=AssertionError("不应退避")),
        ):
            run_async(p.monitor_loop)
        self.context.send_message.assert_awaited_once()
        self.assertTrue(p.data["monitors"][self.umo][0]["last_triggered"])

    def test_integer_digest_threshold_survives_reload(self):
        p = self.plugin
        now = self.now.replace(hour=23)
        p.data["notify_settings"][self.umo] = {
            "quiet_enabled": True,
            "anti_spam": False,
        }
        self.rule["threshold"] = 7
        run_async(lambda: p._check_and_notify_monitors(self.rates, now, {}))
        rules = p.data["pending_digest"][self.umo]["rules"]
        # 模拟旧版本首次触发时用整数拼键，条目里的展示名则是中文。
        rules["USD|sell|高于|7"] = rules.pop("USD|sell|高于|7.0")
        self.assertTrue(run_async(p.save_data))
        p.load_data()
        run_async(lambda: p._check_and_notify_monitors(self.rates, now, {}))
        p.load_data()
        digest = p.data["pending_digest"][self.umo]
        self.assertEqual(list(digest["rules"]), ["USD|sell|高于|7.0"])
        self.assertEqual(p._pending_digest_count(self.umo), 2)
        self.assertEqual(
            ALERT.format_digest(digest, p._price_lookup(self.rates)).count("美元"), 1
        )

    def test_merge_legacy_digest_preserves_first_extreme_and_distinct_thresholds(self):
        for condition, first, extreme in (("高于", 7.1, 7.5), ("低于", 6.9, 6.5)):
            info = dict(self.rule, condition=condition)
            earlier, later = self.now, self.now + timedelta(minutes=5)
            digest = ALERT.new_digest({}, earlier)
            prefix = f"USD|sell|{condition}"
            ALERT.digest_update_rule(
                digest, prefix + "|7.0", info, extreme, later, True
            )
            ALERT.digest_update_rule(digest, prefix + "|7", info, first, earlier, True)
            other = 7.000000000000001
            ALERT.digest_update_rule(
                digest, prefix, dict(info, threshold=other), first, earlier, True
            )
            self.plugin.data["pending_digest"][self.umo] = digest
            for _ in range(2):
                self.assertTrue(run_async(self.plugin.save_data))
                self.plugin.load_data()
                rules = self.plugin.data["pending_digest"][self.umo]["rules"]
                self.assertEqual(len(rules), 2)
                self.assertEqual(rules[prefix + "|" + str(other)]["count"], 1)
                merged = rules[prefix + "|7.0"]
                self.assertEqual(merged["count"], 2)
                self.assertEqual(merged["first_price"], first)
                self.assertEqual(merged["first_time"], earlier.strftime(ALERT.TIME_FMT))
                self.assertEqual(merged["extreme_price"], extreme)
                self.assertEqual(merged["extreme_time"], later.strftime(ALERT.TIME_FMT))

    def test_digest_key_conflict_uses_stored_threshold_in_either_order(self):
        rows = [
            ("USD|sell|高于|7", 7),
            ("USD|sell|高于|7.0", 8),
            ("美元|sell|高于|7", 7),
        ]
        for order in (rows, rows[::-1]):
            digest = ALERT.new_digest({}, self.now)
            for key, threshold in order:
                info = dict(self.rule, currency="美元", threshold=threshold)
                ALERT.digest_update_rule(
                    digest, key, info, threshold + 0.1, self.now, True
                )
            self.plugin.data["pending_digest"][self.umo] = digest
            for _ in range(2):
                self.assertTrue(run_async(self.plugin.save_data))
                self.plugin.load_data()
                rules = self.plugin.data["pending_digest"][self.umo]["rules"]
                self.assertEqual(
                    {
                        key: (entry["threshold"], entry["count"])
                        for key, entry in rules.items()
                    },
                    {
                        "USD|sell|高于|7.0": (7, 1),
                        "USD|sell|高于|8.0": (8, 1),
                        "美元|sell|高于|7.0": (7, 1),
                    },
                )

    def test_digest_first_time_keeps_matching_price(self):
        early = "2026-03-01 23:50:00"
        late = "2026-03-02 00:05:00"
        invalid = "2026-02-30 10:00:00"
        for current, incoming, winner in (
            (early, late, 0),
            (late, early, 1),
            (early, invalid, 0),
            (invalid, early, 1),
            (None, early, 1),
            (early, 42, 0),
            (None, invalid, 0),
            (invalid, 42, 0),
            (early, early, 0),
        ):
            with self.subTest(current=current, incoming=incoming):
                rules = {}
                times = (current, incoming)
                prices = (7.15, 7.12)
                for i, suffix in enumerate(("7", "7.0")):
                    entry = dict(
                        self.rule, count=1, first_price=prices[i], extreme_price=7.25
                    )
                    if times[i] is not None:
                        entry["first_time"] = times[i]
                    ALERT.restore_digest_rule(rules, f"USD|sell|高于|{suffix}", entry)
                merged = rules["USD|sell|高于|7.0"]
                self.assertEqual(merged.get("first_time"), times[winner])
                self.assertEqual(merged["first_price"], prices[winner])
                self.assertEqual(merged["count"], 2)

    def test_equal_digest_extremes_keep_earliest_valid_time(self):
        early = "2026-12-14 23:20:00"
        for condition, price in (("高于", 7.25), ("低于", 6.75)):
            for other in ("2026-12-15 00:05:00", None, "2026-02-30 10:00:00", 42):
                for times in ((early, other), (other, early)):
                    with self.subTest(condition=condition, times=times):
                        rules = {}
                        for suffix, stamp in zip(("7", "7.0"), times):
                            entry = dict(
                                self.rule,
                                condition=condition,
                                count=1,
                                first_time=early,
                                first_price=price,
                                extreme_price=price,
                            )
                            if stamp is not None:
                                entry["extreme_time"] = stamp
                            ALERT.restore_digest_rule(
                                rules, f"USD|sell|{condition}|{suffix}", entry
                            )
                        merged = rules[f"USD|sell|{condition}|7.0"]
                        self.assertEqual(merged["extreme_time"], early)
                        self.assertEqual(merged["count"], 2)

    def test_nonfinite_history_round_trip(self):
        p = self.plugin
        tick = {"time": "2026-12-14 08:55:00", "buy": 7, "sell": 7.1}
        digest = ALERT.new_digest(p._notify_for(self.umo), self.now)
        ALERT.digest_update_rule(digest, "good", self.rule, 7.1, self.now, True)
        digest["rules"]["bad"] = dict(digest["rules"]["good"], first_price=float("inf"))
        digest["events"] = ["有效事件", float("nan")]
        data = {
            "volatility_state": {"美元": {"change_pct": float("nan")}},
            "chart_data": {"美元": [tick, dict(tick, buy=float("-inf"))]},
            "recent_ticks": {"美元": [dict(tick, sell="overflow"), tick]},
            "pending_digest": {self.umo: digest},
            "price_extremes": {
                "美元": {
                    "sell_high": {"price": float("inf"), "time": tick["time"]},
                    "buy_low": {"price": 7, "time": tick["time"]},
                }
            },
        }
        path = Path(p.data_file)
        path.write_text(
            MAIN.json.dumps(data).replace('"overflow"', "1e309"), encoding="utf8"
        )
        p.load_data()
        self.assertTrue(run_async(p.save_data))
        self.assertNotIn(
            "error",
            self.post(p.page_save_settings, alert_params={"window_minutes": 30}),
        )
        p = MAIN.ICBCExchangeRatePlugin(self.context)
        self.assertEqual(p._alert_params()["window_minutes"], 30)
        self.assertEqual(p.data["volatility_state"]["美元"]["change_pct"], 0)
        for key in ("chart_data", "recent_ticks"):
            self.assertEqual(p.data[key]["美元"], [tick])
        self.assertEqual(list(p.data["price_extremes"]["美元"]), ["buy_low"])
        saved = p.data["pending_digest"][self.umo]
        self.assertEqual(list(saved["rules"]), ["good"])
        self.assertIn(
            "有效事件", ALERT.format_digest(saved, p._price_lookup(self.rates))
        )
        run_async(lambda: p._update_price_extremes(self.rates))
        MAIN.json.dumps(run_async(p.page_get_state), allow_nan=False)
        self.assertTrue(run_async(p.save_data))

    def test_damaged_volatility_state_recovery(self):
        p = self.plugin
        for broken in (
            "bad",
            {
                "sell": {"dir": "up", "ext": "bad"},
                "buy": [],
                "change_pct": "bad",
                "change_type": [],
            },
            {"buy": {"hi": "bad", "lo": 1}, "sell": {"dir": "down", "ext": 0}},
        ):
            with self.subTest(broken=broken):
                Path(p.data_file).write_text(
                    MAIN.json.dumps({"volatility_state": {"美元": broken}}),
                    encoding="utf8",
                )
                p.load_data()
                self.assertIn("美元", run_async(lambda: p._volatility_report(self.umo)))
                self.assertFalse(p.data["volatility_state"]["美元"]["sell"])
                p.data["volatility_state"]["美元"] = broken
                self.assertIn("美元", run_async(lambda: p._volatility_report(self.umo)))
                run_async(lambda: p._process_volatility(self.rates, self.now, {}))
                self.assertEqual(p.data["volatility_state"]["美元"]["mode"], "normal")
        state = ALERT.normalize_volatility_state(
            {
                "mode": "fast",
                "since": self.now.strftime(ALERT.TIME_FMT),
                "sell": {"dir": "up", "ext": "7.2", "last_turn": {"dir": "up"}},
                "buy": {"hi": "bad", "lo": 7},
            }
        )
        self.assertEqual(state["mode"], "fast")
        self.assertEqual(state["sell"], {"dir": "up", "ext": 7.2})
        self.assertFalse(state["buy"])

    def test_settings_validation_write_failure_and_wakeup(self):
        p = self.plugin
        old = p.data["cron"]
        data = {
            "cron": "*/5 * * * *",
            "session_id": self.umo,
            "chart_cron": "0 * * * *",
        }
        self.assertIn(
            "error",
            self.post(
                p.page_save_settings, **data, alert_params={"window_minutes": "inf"}
            ),
        )
        with patch.object(p, "save_data", AsyncMock(return_value=False)):
            self.assertIn("error", self.post(p.page_save_settings, **data))
            self.assertIn(
                "失败",
                run_async(
                    lambda: p.llm_update_alert_settings(self.event(), volatility="on")
                ),
            )
        self.assertEqual(p.data["cron"], old)
        self.assertFalse(p.data["chart_cron_by_session"])
        self.assertFalse(p._monitor_wakeup.is_set())
        self.assertFalse(p._chart_wakeup.is_set())
        self.assertFalse(p._notify_for(self.umo)["volatility"])
        self.post(p.page_save_settings, alert_params={"fast_interval_minutes": 3})
        self.assertTrue(p._monitor_wakeup.is_set())

    def test_notify_only_session_and_partial_range(self):
        p = self.plugin
        p.data["monitors"].clear()
        for key, value in (("quiet_end", "07:00"), ("quiet_start", "22:00")):
            result = self.post(
                p.page_save_settings, session_id=self.umo, notify={key: value}
            )
            self.assertNotIn("error", result)
        self.assertEqual(p._notify_for(self.umo)["quiet_end"], "07:00")
        self.assertIn(self.umo, run_async(p.page_get_state)["sessions"])
        self.assertIn(self.umo, str(run_async(p.page_get_umo_options)))
        self.assertIn(
            "/icbc_set",
            collect_plain(run_async(lambda: collect(p.list_monitors(self.event()))))[0],
        )

    def test_member_scope_and_required_switch(self):
        p, ev = self.plugin, self.event()
        other = "qq:GroupMessage:secret"
        p.data["monitors"][other] = p.data["monitors"].pop(self.umo)
        for scope in ("current", "all"):
            self.assertNotIn(
                other, run_async(lambda: p.llm_get_alert_settings(ev, scope=scope))
            )
        self.assertIn(
            "管理员", run_async(lambda: p.llm_update_global_settings(ev, "0 * * * *"))
        )
        self.assertIn(
            "管理员",
            run_async(
                lambda: p.llm_manage_chart(
                    ev, "set_cron", scope="global", cron_expr="default"
                )
            ),
        )
        for cmd in (
            p.param_cmd(ev, "触发", "1"),
            p.set_cron(ev, "* * * * *"),
            p.chart_cron_cmd(ev, "* * * * *"),
        ):
            self.assertIn("管理员", collect_plain(run_async(lambda: collect(cmd)))[0])
        p.data["chart_auto_send"][self.umo] = True
        self.assertIn("失败", run_async(lambda: p.llm_manage_chart(ev, "set_auto")))
        self.assertIs(p.data["chart_auto_send"][self.umo], True)

    def test_alias_update_and_delete_only_one_direction(self):
        p = self.plugin
        self.rule.update(notified_price=7.1, notified_at="old", last_triggered=True)
        run_async(
            lambda: collect(
                p._add_monitor_impl(self.event(), "美金", "高于", 8, "sell")
            )
        )
        rules = p.data["monitors"][self.umo]
        self.assertEqual(len(rules), 1)
        self.assertNotIn("notified_price", self.rule)
        rules.append(dict(self.rule, condition="低于"))
        self.post(
            p.page_delete_monitor,
            session_id=self.umo,
            currency="美元",
            condition="高于",
            type="sell",
        )
        self.assertEqual(
            [r["condition"] for r in p.data["monitors"][self.umo]], ["低于"]
        )

    def test_delivery_retry_and_rearm(self):
        async def scenario():
            p = self.plugin
            self.context.send_message = AsyncMock(
                side_effect=[RuntimeError(), False, True]
            )
            for expected in (False, False, True):
                box = {}
                await p._check_and_notify_monitors(self.rates, self.now, box)
                self.assertFalse(self.rule["last_triggered"])
                await p._deliver_outbox(box)
                self.assertEqual(self.rule["last_triggered"], expected)
            box = {}
            await p._check_and_notify_monitors(self.rates, self.now, box)
            self.assertFalse(box)
            for price, expected in ((7.2, "step"), (7.2, "repeat"), (6.9, None)):
                self.now += timedelta(hours=2)
                self.assertEqual(
                    ALERT.evaluate_rule(
                        self.rule, price, self.now, True, 1, ALERT.DEFAULT_ALERT_PARAMS
                    ),
                    expected,
                )
            self.assertFalse(self.rule["last_triggered"])

        run_async(scenario)

    def test_quiet_boundaries_and_digest_retry(self):
        p = self.plugin
        for hour, expected in ((23, True), (0, True), (8, False), (22, False)):
            self.assertEqual(
                ALERT.is_quiet(self.now.replace(hour=hour), "23:00", "08:00"), expected
            )
        self.assertFalse(ALERT.is_quiet(self.now, "09:00", "09:00"))
        self.assertTrue(ALERT.is_quiet(self.now, "09:00", "10:00"))
        p.data["notify_settings"][self.umo] = {"quiet_enabled": True}
        digests = p.data["pending_digest"]
        digests["bad"] = {"rules": {"bad": {}}}
        night = self.now - timedelta(hours=10)
        run_async(lambda: p._check_and_notify_monitors(self.rates, night, {}))
        digest = digests[self.umo]
        key, entry = next(iter(digest["rules"].items()))
        self.assertFalse(
            ALERT.digest_update_rule(digest, key, entry, 7.13, night, False)
        )
        ALERT.digest_add_event(digest, night, "波动")
        self.assertIn("12-13 23:00", ALERT.format_digest(digest, lambda *_: None))
        self.context.send_message = AsyncMock(side_effect=[False, RuntimeError(), True])
        for retained in (True, True, False):
            run_async(lambda: p._flush_digests(self.rates, self.now))
            self.assertEqual(self.umo in digests, retained)
            self.assertIn("bad", digests)

    def test_gap_invalid_prices_and_corrupt_mode(self):
        ticks = []
        ALERT.append_tick(ticks, self.now - timedelta(hours=40), 7, 7, "old")
        ALERT.append_tick(ticks, self.now, 7.1, 7.1, "new")
        self.assertEqual(ALERT.window_change(ticks, self.now, 60), (0, 0))
        self.assertFalse(ALERT.append_tick(ticks, self.now, float("inf"), 7, "x"))
        state = {"mode": "fast", "since": None}
        self.assertEqual(ALERT.update_mode(state, 1, self.now, {}, True), "timeout")
        self.assertIsNone(ALERT.update_mode(state, 1, self.now, {}, True))
        state["cooldown_until"] = 42
        self.assertIsNone(ALERT.update_mode(state, float("nan"), self.now, {}, True))
        self.assertEqual(ALERT.update_mode(state, 1, self.now, {}, True), "enter")

    def test_turn_on_exit_missing_quote_and_local_report(self):
        p = self.plugin
        p.data["notify_settings"][self.umo] = {"volatility": True}
        run_async(lambda: p._process_volatility(self.rates, self.now, {}))
        state = p.data["volatility_state"]["美元"]
        self.assertFalse(state["sell"])
        state.update(
            mode="fast",
            since=self.now.strftime(ALERT.TIME_FMT),
            calm_checks=2,
            sell={"dir": "up", "ext": 7.2},
        )
        run_async(lambda: p._process_volatility([], self.now, {}))
        self.assertIs(p.data["volatility_state"]["美元"], state)
        self.assertTrue(p.data["recent_ticks"]["美元"])
        box = {}
        rates = [dict(self.rates[0], foreignSell=7.129)]
        run_async(
            lambda: p._process_volatility(rates, self.now + timedelta(minutes=5), box)
        )
        self.assertEqual(state["mode"], "normal")
        self.assertIn("见顶回落", "".join(box[self.umo]))
        with patch.object(p, "fetch_exchange_rates", AsyncMock()) as fetch:
            self.assertIn("美元", run_async(lambda: p._volatility_report(self.umo)))
            fetch.assert_not_awaited()

    def test_loop_and_shutdown(self):
        async def scenario():
            p = self.plugin
            self.context.send_message = AsyncMock(return_value=True)
            session = types.SimpleNamespace(closed=False, close=AsyncMock())
            with patch.object(
                MAIN.aiohttp, "ClientSession", return_value=session
            ) as factory:
                with patch.object(
                    p, "fetch_exchange_rates", AsyncMock(return_value=self.rates)
                ):
                    await p.initialize()
                    self.assertEqual(len(self.context.routes), 10)
                    await asyncio.sleep(0)
                    await p.terminate()
                self.assertTrue(p.monitor_task.done() and p.chart_push_task.done())
                session.close.assert_awaited_once()
                session.closed = True
                self.assertEqual(await p.fetch_exchange_rates(), [])
                factory.assert_called_once()
            self.assertTrue(self.rule["last_triggered"])

        run_async(scenario)

    def test_stale_delivery_does_not_overwrite_edits(self):
        p = self.plugin

        async def send(*args):
            self.rule.update(threshold=9.0)
            return True

        self.context.send_message = send
        box = {}
        run_async(lambda: p._check_and_notify_monitors(self.rates, self.now, box))
        run_async(lambda: p._deliver_outbox(box))
        self.assertEqual(self.rule["threshold"], 9.0)
        self.assertNotIn("notified_price", self.rule)

    def test_volatility_reentry_and_noop(self):
        p = self.plugin
        p.data["notify_settings"][self.umo] = {"volatility": True}
        run_async(lambda: p._process_volatility(self.rates, self.now, {}))
        with patch.object(p, "save_data", AsyncMock()) as save:
            run_async(lambda: p._process_volatility(self.rates, self.now, {}))
            save.assert_not_awaited()
        state = p.data["volatility_state"]["美元"]
        state["sell"] = {"dir": "up", "ext": 8.0}
        rates = [dict(self.rates[0], foreignSell=7.3)]
        box = {}
        run_async(
            lambda: p._process_volatility(rates, self.now + timedelta(minutes=10), box)
        )
        self.assertEqual(state["mode"], "fast")
        self.assertNotIn("转折提醒", "".join(box[self.umo]))
        self.assertFalse(p._any_fast(ExtendedLlmToolsTests.SAMPLE_RATES[1:]))
        self.assertTrue(p._any_fast(rates))

    def test_offline_chart_api_and_tool_errors(self):
        p = self.plugin
        self.offline_rates()
        self.post(p.page_chart_add, currency="美金", session_id=self.umo)
        self.assertEqual(p.data["chart_monitors"][self.umo], ["美元"])
        self.post(p.page_chart_delete, currency="USD", session_id=self.umo)
        self.assertEqual(p.data["chart_monitors"][self.umo], [])
        ev = self.event()
        for call, hint in (
            (p.llm_manage_chart(ev, "invalid"), "未知"),
            (
                p.llm_manage_chart(
                    ev, "set_cron", scope="invalid", cron_expr="default"
                ),
                "未知",
            ),
            (p.llm_manage_chart(ev, "set_cron", cron_expr="bad"), "不合法"),
            (p.llm_manage_monitor(ev, "invalid", currency="USD"), "未知"),
            (p.llm_query_rate(ev, "美元"), "无法获取"),
        ):
            self.assertIn(hint, run_async(lambda: call))

    def test_tool_intents(self):
        for text in (
            "查看我的提醒设置",
            "帮我关掉免打扰",
            "查看监控",
            "提交行为 美元汇率",
            "构建行情 美元汇率",
        ):
            self.assertTrue(ALERT.should_hint_icbc_tools(text))
        for text in (
            "查一下 ICBC 官网",
            "写汇率换算代码",
            "美元汇率为什么跌了",
            "汇率",
            "icbc",
        ):
            self.assertFalse(
                ALERT.should_suppress_web_search_for_icbc(
                    text, active_icbc_tools=["icbc_query_rate"]
                )
            )


if __name__ == "__main__":
    unittest.main()
