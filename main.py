import asyncio
import copy
import json
import math
import os
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiohttp
import croniter

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response, request
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr

try:  # AstrBot 4.26+ 的公开导入位置
    from astrbot.api.util import SessionController, session_waiter
except ImportError:  # 兼容旧版本的模块位置
    from astrbot.core.utils.session_waiter import SessionController, session_waiter

try:  # 目前 astrbot.api.util 未导出 SessionFilter，旧版本同样走回退分支
    from astrbot.api.util import SessionFilter
except ImportError:
    from astrbot.core.utils.session_waiter import SessionFilter

try:  # AstrBot LLM 请求钩子类型
    from astrbot.api.provider import ProviderRequest
except ImportError:
    ProviderRequest = object

from . import alert_logic
from .chart_generator import ExchangeRateChartGenerator

PLUGIN_NAME = "astrbot_plugin_exchangerate_icbc"
# 记录会话 UMO 的上限，超出后按最近活跃顺序淘汰最早的一条
_KNOWN_SESSION_LIMIT = 500

# 常见币种代码到工行标准中文名的兜底映射。
# 只有在还没有拿到过实时牌价时才用到，拿到牌价后以接口返回的
# `currencyENName -> currencyCHName` 为准（见 _remember_currency_names）。
_COMMON_CURRENCY_NAMES = {
    "USD": "美元",
    "HKD": "港币",
    "EUR": "欧元",
    "JPY": "日元",
    "GBP": "英镑",
}


_CURRENCY_SYNONYMS = {
    "美金": "USD", "美刀": "USD", "日币": "JPY", "港元": "HKD",
    "澳元": "AUD", "加元": "CAD", "瑞郎": "CHF", "纽元": "NZD",
}


def _is_admin(event) -> bool:
    check = getattr(event, "is_admin", None)
    return callable(check) and check() is True


@dataclass
class _PendingRule:
    text: str
    rule: dict
    before: dict
    after: dict


class _SenderSessionFilter(SessionFilter):
    """把会话控制器精确绑定到「开启者」的会话过滤器。

    AstrBot 4.29.0 的 `handle_session_control_agent` 会遍历**全部**已注册的
    `FILTERS`，任何一个 filter 返回的键命中 `USER_SESSIONS` 就会触发对应会话。
    所以 filter 不能「见谁都返回同一个键」：这里只在来信会话与发送者都和开启者
    完全一致时返回唯一键，其余一律返回空字符串（空键不会命中任何已注册会话），
    避免同群或跨群同时打开多个菜单时同一个 waiter 被重复触发。
    提醒设置本身仍然保存在群会话的 unified_msg_origin 下。
    """

    def __init__(self, target_umo: str, target_sender: str = ""):
        self.target_umo = str(target_umo or "").strip()
        self.target_sender = str(target_sender or "").strip()

    @staticmethod
    def key_for(umo, sender) -> str:
        """会话控制器的唯一键：会话 + 发送者。"""
        return f"{str(umo or '').strip()}::{str(sender or '').strip()}"

    @staticmethod
    def peek(event: AstrMessageEvent) -> tuple[str, str]:
        """尽力取出事件的 (会话标识, 发送者标识)，取不到时用空串。"""
        try:
            umo = str(event.unified_msg_origin or "").strip()
        except Exception:  # noqa: BLE001 - 取不到会话时回退为空串
            umo = ""
        try:
            sender = str(event.get_sender_id() or "").strip()
        except Exception:  # noqa: BLE001 - 平台未提供发送者时回退为空串
            sender = ""
        return umo, sender

    @property
    def session_key(self) -> str:
        return self.key_for(self.target_umo, self.target_sender)

    def filter(self, event: AstrMessageEvent) -> str:
        umo, sender = self.peek(event)
        if not self.target_umo:
            return ""
        if umo != self.target_umo or sender != self.target_sender:
            # 不匹配必须是空键：返回别人的键会让本会话被别人的消息触发
            return ""
        return self.session_key

    def __repr__(self) -> str:  # pragma: no cover - 仅便于调试
        return f"_SenderSessionFilter({self.session_key!r})"


@register(PLUGIN_NAME, "Yuuu0109", "工商银行汇率监控插件", "1.7.0")
class ICBCExchangeRatePlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self._closing = False
        self._session: aiohttp.ClientSession | None = None
        self.data: dict = {
            "cron": "*/30 * * * *",
            "monitors": {},  # userId/groupId -> list of monitor rules
            "chart_monitors": {},  # userId/groupId -> list of currency names
            "chart_data": {},  # currency -> list of {time, buy, sell}
            "chart_auto_send": {},  # userId/groupId -> bool
            "chart_cron": "0 12 * * 1-5",  # 图表推送默认cron，未单独设置的会话使用
            "chart_cron_by_session": {},  # userId/groupId -> 该会话专属的推送cron
            "price_extremes": {},  # currency -> {"buy_high": {price, time}, "buy_low": {price, time}, "sell_high": {price, time}, "sell_low": {price, time}}
            "known_sessions": {},  # UMO -> 可读名称，记录收到过消息的会话
            "notify_settings": {},  # UMO -> 防刷屏/重复提醒/免打扰/波动提醒开关
            "alert_params": {},  # 防刷屏与波动加速的全局参数，缺省项用默认值
            "recent_ticks": {},  # currency -> 近期价格明细（含加速期间），与走势图数据分开
            "volatility_state": {},  # currency -> 加速模式与转折识别状态
            "pending_digest": {},  # UMO -> 免打扰期间暂存的提醒
            "currency_names": {},  # 币种代码/别名 -> 工行标准中文名（拉牌价时学到，持久化）
        }

        self.monitor_task: asyncio.Task | None = None
        self.chart_push_task: asyncio.Task | None = None
        self._monitor_wakeup = asyncio.Event()
        self._chart_wakeup = asyncio.Event()
        # 会话 -> (生效的 cron, 已计算的下一次触发时间)。只保存在内存中，
        # 避免超时唤醒后用当前时间重新计算而跳过已经到期的推送。
        self._chart_next_times: dict[str, tuple[str, datetime]] = {}
        self._lock = asyncio.Lock()
        # 已打开提醒菜单的 (会话, 发送者)：首次 yield 前就占坑，防止同一人并发连发
        # 两次 /icbc_set 重复注册会话控制器。
        self._active_alert_menus: set[tuple[str, str]] = set()
        # currency_names 有未成功落盘的改动时置位，下次拉到牌价时自动重试保存
        self._currency_names_dirty = False
        # 最近一次成功获取的牌价条目（仅内存，保持原始顺序与真实代码）。本地归一
        # 的第一阶段只认这里的真实牌价，绝不用静态表给无代码币种反补代码。
        self._latest_rate_currencies: list[dict] = []

        data_dir = StarTools.get_data_dir(
            plugin_name="astrbot_plugin_exchangerate_icbc"
        )
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_file = str(data_dir / "exchangerate_icbc_data.json")

        self.load_data()

    def load_data(self):
        try:
            if os.path.exists(self.data_file):
                with open(self.data_file, encoding="utf-8") as f:
                    # NaN/Infinity 以及合法 JSON 数字 1e309 都可能读成非有限值。
                    file_data = json.load(
                        f,
                        parse_constant=alert_logic.finite_number,
                        parse_float=alert_logic.finite_number,
                    )
                    self.data.update(
                        {k: v for k, v in file_data.items() if k in self.data}
                    )
                logger.info(f"成功加载汇率监控数据: {self.data_file}")
        except Exception as e:
            logger.error(f"加载汇率监控配置失败: {e}")
        for key in (
            "currency_names",
            "monitors",
            "chart_monitors",
            "recent_ticks",
            "chart_data",
            "price_extremes",
            "pending_digest",
            "volatility_state",
        ):
            if not isinstance(self.data.get(key), dict):
                logger.warning(f"忽略损坏的数据字段 {key}")
                self.data[key] = {}

        self.data["alert_params"] = (
            self._alert_params() if self.data.get("alert_params") else {}
        )
        stored = self.data.get("notify_settings")
        self.data["notify_settings"] = {
            sid: alert_logic.effective_notify(value)
            for sid, value in (stored.items() if isinstance(stored, dict) else ())
            if isinstance(value, dict)
        }
        self._normalize_monitors()
        self._normalize_price_history()
        self.data["volatility_state"] = {
            name: alert_logic.normalize_volatility_state(state)
            for name, state in self.data["volatility_state"].items()
        }

    def _normalize_monitors(self):
        for sid, rules in self.data["monitors"].items():
            clean = []
            for rule in rules if isinstance(rules, list) else []:
                if not (
                    isinstance(rule, dict)
                    and isinstance(rule.get("currency"), str)
                    and rule["currency"].strip()
                    and rule.get("condition") in ("高于", "低于")
                    and rule.get("type", "sell") in ("buy", "sell")
                ):
                    continue
                rule.setdefault("type", "sell")
                rule["currency"] = rule["currency"].strip()
                if not alert_logic.valid_prices(rule, "threshold"):
                    # 保留身份完整的规则供用户修正，禁用非法阈值。
                    rule["threshold"] = None
                if not alert_logic.valid_prices(rule, "notified_price"):
                    rule.pop("notified_price", None)
                clean.append(rule)
            if not isinstance(rules, list) or len(clean) != len(rules):
                logger.warning(f"已跳过会话 {sid} 中结构损坏的监控规则")
            self.data["monitors"][sid] = clean
        for sid, names in self.data["chart_monitors"].items():
            self.data["chart_monitors"][sid] = (
                [
                    name.strip()
                    for name in names
                    if isinstance(name, str) and name.strip()
                ]
                if isinstance(names, list)
                else []
            )

    def _normalize_price_history(self):
        """只剔除不可用的明细、极值或汇总条目，保留其他币种与会话。"""
        for key in ("recent_ticks", "chart_data"):
            for name, records in self.data[key].items():
                self.data[key][name] = (
                    [
                        item
                        for item in records
                        if alert_logic.valid_prices(item, "buy", "sell")
                        and isinstance(item.get("time"), str)
                    ]
                    if isinstance(records, list)
                    else []
                )
        for name, extremes in self.data["price_extremes"].items():
            self.data["price_extremes"][name] = (
                {
                    key: item
                    for key, item in extremes.items()
                    if alert_logic.valid_prices(item, "price")
                    and isinstance(item.get("time"), str)
                }
                if isinstance(extremes, dict)
                else {}
            )

        digests = self.data["pending_digest"]
        for sid, digest in list(digests.items()):
            if not isinstance(digest, dict):
                del digests[sid]
                continue
            events = digest.get("events")
            digest["events"] = (
                [e for e in events if isinstance(e, str)]
                if isinstance(events, list)
                else []
            )
            rules = digest.get("rules")
            digest["rules"] = {}
            for key, entry in rules.items() if isinstance(rules, dict) else ():
                if not (
                    alert_logic.valid_prices(
                        entry, "threshold", "first_price", "extreme_price"
                    )
                    and isinstance(entry.get("currency"), str)
                    and entry.get("type") in ("buy", "sell")
                    and entry.get("condition") in ("高于", "低于")
                ):
                    continue
                if type(entry.get("count")) is not int or entry["count"] < 1:
                    entry["count"] = 1
                alert_logic.restore_digest_rule(digest["rules"], key, entry)

    async def _save_settings(self, changes: dict) -> bool:
        previous = {key: self.data[key] for key in changes}
        self.data.update(changes)
        if not await self.save_data():
            self.data.update(previous)
            return False
        if changes.keys() & {"cron", "alert_params"}:
            self._monitor_wakeup.set()
        if changes.keys() & {"chart_cron", "chart_cron_by_session", "chart_auto_send"}:
            self._chart_wakeup.set()
        return True

    async def save_data(self) -> bool:
        """序列化成功后再替换数据文件，写盘失败返回 False。"""
        try:
            async with self._lock:
                content = json.dumps(
                    self.data, ensure_ascii=False, indent=2, allow_nan=False
                )
                temp = self.data_file + ".tmp"
                with open(temp, "w", encoding="utf-8") as f:
                    f.write(content)
                os.replace(temp, self.data_file)
            return True
        except Exception as e:
            logger.error(f"保存汇率监控配置失败: {e}")
            return False

    @staticmethod
    def _display_name_from_event(event: AstrMessageEvent) -> str:
        """从入站事件取可读名称：群聊取群名，私聊取发送者名。"""
        try:
            group_id = event.get_group_id() or ""
        except Exception:  # noqa: BLE001 - 取不到会话信息时视为无名
            group_id = ""
        if group_id:
            group = getattr(event.message_obj, "group", None)
            group_name = getattr(group, "group_name", None) if group else None
            return group_name.strip() if isinstance(group_name, str) else ""
        try:
            sender_name = event.get_sender_name()
        except Exception:  # noqa: BLE001
            sender_name = ""
        return sender_name.strip() if isinstance(sender_name, str) else ""

    async def _remember_umo_alias(self, umo: str, name: str) -> None:
        """记录会话标识与可读名称，仅在新增或名称变化时写盘。"""
        known = self.data.setdefault("known_sessions", {})
        if umo in known and known[umo] == name:
            return
        # 重新插入到末尾，让最近活跃的会话排在最后，便于按数量裁剪
        known.pop(umo, None)
        known[umo] = name
        overflow = len(known) - _KNOWN_SESSION_LIMIT
        if overflow > 0:
            for stale in list(known)[:overflow]:
                known.pop(stale, None)
        await self.save_data()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def remember_session(self, event: AstrMessageEvent):
        """记录收到过消息的会话，供 WebUI 选择 UMO。

        QQ 官方机器人的会话 ID 是随机 openid，官方接口无法主动列出群聊，
        用户先向机器人发一条消息后，插件才能在这里记下该会话。
        """
        umo = (event.unified_msg_origin or "").strip()
        parts = umo.split(":", 2)
        if len(parts) != 3 or not all(parts):
            return
        await self._remember_umo_alias(umo, self._display_name_from_event(event))

    async def initialize(self):
        logger.info("初始化工商银行汇率监控插件...")
        self._session = aiohttp.ClientSession()
        self.monitor_task = asyncio.create_task(self.monitor_loop())
        self.chart_push_task = asyncio.create_task(self.chart_push_loop())
        self._register_web_apis()

    def _register_web_apis(self):
        """注册供 Dashboard 插件 WebUI 调用的接口。"""
        for route, handler, methods, desc in (
            ("state", self.page_get_state, ["GET"], "获取汇率控制台完整状态"),
            (
                "umo-options",
                self.page_get_umo_options,
                ["GET"],
                "列出可选的会话标识（UMO）",
            ),
            (
                "platform-targets",
                self.page_get_platform_targets,
                ["GET"],
                "列出机器人实例及其群组/好友，用于添加 UMO",
            ),
            ("rates", self.page_get_rates, ["GET"], "获取工商银行实时牌价"),
            ("monitors/save", self.page_save_monitor, ["POST"], "新增或更新监控规则"),
            ("monitors/delete", self.page_delete_monitor, ["POST"], "删除监控规则"),
            ("charts/add", self.page_chart_add, ["POST"], "添加汇率曲线追踪"),
            ("charts/delete", self.page_chart_delete, ["POST"], "移除汇率曲线追踪"),
            ("charts/data", self.page_chart_data, ["GET"], "查询曲线历史数据"),
            ("settings", self.page_save_settings, ["POST"], "修改轮询与推送设置"),
        ):
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{route}", handler, methods, desc
            )

    async def terminate(self):
        logger.info("销毁工商银行汇率监控插件...")
        self._closing = True
        tasks = [t for t in (self.monitor_task, self.chart_push_task) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._session and not self._session.closed:
            await self._session.close()

    async def fetch_exchange_rates(self) -> list[dict]:
        url = "https://papi.icbc.com.cn/exchanges/ns/getLatest"
        headers = {
            "Content-Type": "application/json",
            "Referer": "https://www.icbc.com.cn/column/1438058341489590354.html",
            "Origin": "https://www.icbc.com.cn",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

        ssl_context = ssl.create_default_context()
        ssl_context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            if self._closing:
                return []
            try:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession()
                async with self._session.post(
                    url,
                    headers=headers,
                    json={},
                    ssl=ssl_context,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("code") == 0:
                            rates = data.get("data", [])
                            # 学到新映射、或上次写盘失败留下脏标记时都尝试落盘，
                            # 只有真正写成功才清标记，否则下次拉到牌价继续重试。
                            if (
                                self._remember_currency_names(rates)
                                or self._currency_names_dirty
                            ):
                                if await self.save_data():
                                    self._currency_names_dirty = False
                            return rates
                        else:
                            logger.error(f"API请求返回错误代码: {data}")
                    else:
                        logger.error(f"API请求失败，状态码: {resp.status}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(
                    f"获取汇率数据网络异常 (第{attempt}/{max_retries}次): {e}"
                )
                if self._session and not self._session.closed:
                    await self._session.close()
                self._session = None
                if attempt < max_retries:
                    await asyncio.sleep(2 * attempt)
                else:
                    logger.error(f"获取汇率数据失败，已重试{max_retries}次")
            except Exception as e:
                logger.warning(f"获取汇率数据异常 (第{attempt}/{max_retries}次): {e}")
                if self._session and not self._session.closed:
                    await self._session.close()
                self._session = None
                if attempt < max_retries:
                    await asyncio.sleep(2 * attempt)
                else:
                    logger.error(f"获取汇率数据失败，已重试{max_retries}次")
        return []

    @staticmethod
    def _find_rate_by_currency(rates: list, currency: str) -> dict | None:
        """在汇率列表中查找匹配的币种，返回匹配的条目或 None。"""
        # 第一遍：精准匹配
        for rate in rates:
            if currency == rate.get(
                "currencyCHName", ""
            ) or currency.upper() == rate.get("currencyENName", ""):
                return rate
        code = _CURRENCY_SYNONYMS.get(currency)
        if code:
            for rate in rates:
                if rate.get("currencyENName") == code:
                    return rate
        # 第二遍：部分匹配
        for rate in rates:
            if currency in rate.get(
                "currencyCHName", ""
            ) or currency.upper() in rate.get("currencyENName", ""):
                return rate
        return None

    async def _resolve_currency_name(self, currency: str) -> str | None:
        rates = await self.fetch_exchange_rates()
        if not rates:
            return None
        matched = self._find_rate_by_currency(rates, currency)
        if matched:
            return matched.get("currencyCHName") or None
        return None

    @staticmethod
    def _get_cron_interval_minutes(cron_expr: str) -> int:
        """根据 cron 表达式计算相邻两次执行之间的分钟数。"""
        try:
            now = datetime.now()
            cron = croniter.croniter(cron_expr, now)
            next1 = cron.get_next(datetime)
            next2 = cron.get_next(datetime)
            return max(1, int((next2 - next1).total_seconds() / 60))
        except Exception:
            return 60

    def format_rate_info(self, rate_info: dict, session_id: str = None) -> str:
        name = rate_info.get("currencyCHName", "")
        code = rate_info.get("currencyENName", "")
        buy = rate_info.get("foreignBuy", "N/A")
        sell = rate_info.get("foreignSell", "N/A")
        c_buy = rate_info.get("cashBuy", "N/A")
        c_sell = rate_info.get("cashSell", "N/A")
        pub_time = (
            f"{rate_info.get('publishDate', '')} {rate_info.get('publishTime', '')}"
        )

        result = f"【{name}({code})】\n结汇价: {buy}  购汇价: {sell}\n现钞买入: {c_buy}  现钞卖出: {c_sell}\n更新时间: {pub_time}"

        # 根据该会话的监控类型决定显示哪些极值
        if session_id:
            monitors = self.data.get("monitors", {}).get(session_id, [])
            has_buy_monitor = any(
                r["currency"] == name and r.get("type") == "buy" for r in monitors
            )
            has_sell_monitor = any(
                r["currency"] == name and r.get("type") == "sell" for r in monitors
            )

            price_extremes = self.data.get("price_extremes", {})
            extremes = price_extremes.get(name, {})
            if extremes:
                lines = []
                if has_buy_monitor:
                    if extremes.get("buy_high"):
                        high = extremes["buy_high"]
                        lines.append(f"结汇价最高: {high['price']} ({high['time']})")
                    if extremes.get("buy_low"):
                        low = extremes["buy_low"]
                        lines.append(f"结汇价最低: {low['price']} ({low['time']})")
                if has_sell_monitor:
                    if extremes.get("sell_high"):
                        high = extremes["sell_high"]
                        lines.append(f"购汇价最高: {high['price']} ({high['time']})")
                    if extremes.get("sell_low"):
                        low = extremes["sell_low"]
                        lines.append(f"购汇价最低: {low['price']} ({low['time']})")
                if lines:
                    result += "\n\n※ 监控历史极值:\n" + "\n".join(lines)

        return result

    @filter.command("icbc")
    async def query_rate(self, event: AstrMessageEvent, currency: str = ""):
        """实时查询工商银行外汇牌价。用法: /icbc [币种，如：美元]"""
        rates = await self.fetch_exchange_rates()
        if not rates:
            yield event.plain_result("无法获取最新汇率数据，请稍后重试。")
            return

        if currency:
            matched = self._find_rate_by_currency(rates, currency)
            if matched:
                session_id = event.unified_msg_origin
                yield event.plain_result(self.format_rate_info(matched, session_id))
                return
            yield event.plain_result(f"未找到关于包含 {currency} 的汇率信息。")
        else:
            # 默认展示常见货币
            focus_currencies = ["USD", "HKD", "EUR", "JPY", "GBP"]
            results = []
            for rate in rates:
                if rate.get("currencyENName") in focus_currencies:
                    buy = rate.get("foreignBuy", "N/A")
                    sell = rate.get("foreignSell", "N/A")
                    results.append(
                        f"{rate.get('currencyCHName')}({rate.get('currencyENName')}): 结汇价 {buy}, 购汇价 {sell}"
                    )

            summary = (
                "实时工商银行汇率 (部分):\n"
                + "\n".join(results)
                + "\n* 发送 '/icbc 美元' 获取详细信息"
            )
            yield event.plain_result(summary)

    @filter.command("icbc_add_buy")
    async def add_monitor_buy(
        self, event: AstrMessageEvent, currency: str, condition: str, threshold: float
    ):
        """添加购汇价监控规则。用法: /icbc_add_buy 美元 低于 7.0"""
        async for res in self._add_monitor_impl(
            event, currency, condition, threshold, "sell"
        ):
            yield res

    @filter.command("icbc_add_sell")
    async def add_monitor_sell(
        self, event: AstrMessageEvent, currency: str, condition: str, threshold: float
    ):
        """添加结汇价监控规则。用法: /icbc_add_sell 美元 高于 7.2"""
        async for res in self._add_monitor_impl(
            event, currency, condition, threshold, "buy"
        ):
            yield res

    async def _add_monitor_impl(
        self, event, currency, condition, threshold, price_type
    ):
        if condition not in ["高于", "低于"]:
            yield event.plain_result("条件必须为 '高于' 或 '低于'。")
            return

        session_id = event.unified_msg_origin
        if not session_id:
            yield event.plain_result("无法识别当前会话。")
            return

        try:
            threshold = alert_logic.parse_positive_threshold(threshold)
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        currency = self._canonical_currency(currency)
        monitors = self.data.setdefault("monitors", {})
        session_monitors = monitors.setdefault(session_id, [])

        # 检查是否已存在相同 币种+条件+类型 的规则，若存在则更新阈值
        for rule in session_monitors:
            if (
                self._canonical_currency(rule["currency"]) == currency
                and rule["condition"] == condition
                and rule.get("type", "sell") == price_type
            ):
                old_threshold = rule["threshold"]
                if old_threshold == threshold:
                    yield event.plain_result(
                        f"检测到重复的监控规则: {currency} {condition} {threshold}，请勿重复添加。"
                    )
                    return
                rule["threshold"] = threshold
                rule["last_triggered"] = False
                rule.pop("notified_price", None)
                rule.pop("notified_at", None)
                if not await self.save_data():
                    yield event.plain_result("保存失败，改动仅在内存中生效。")
                    return

                type_name = "结汇价" if price_type == "buy" else "购汇价"
                yield event.plain_result(
                    f"已更新监控: {currency} {type_name} {condition} {old_threshold} → {threshold}"
                )
                return

        rule = {
            "currency": currency,
            "condition": condition,
            "threshold": threshold,
            "type": price_type,
            "last_triggered": False,
        }
        session_monitors.append(rule)
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return

        type_name = "结汇价" if price_type == "buy" else "购汇价"

        cron_expr = self.data.get("cron", "*/30 * * * *")
        interval_minutes = self._get_cron_interval_minutes(cron_expr)

        yield event.plain_result(
            f"成功添加监控: 当 {currency} {type_name} {condition} {threshold} 时将通知您。\n(当前后台约每 {interval_minutes} 分钟获取一次数据)"
        )

    @filter.command("icbc_del_buy")
    async def remove_monitor_buy(self, event: AstrMessageEvent, currency: str):
        """删除特定币种的购汇价监控。用法: /icbc_del_buy 美元"""
        async for res in self._del_monitor_impl(event, currency, "sell"):
            yield res

    @filter.command("icbc_del_sell")
    async def remove_monitor_sell(self, event: AstrMessageEvent, currency: str):
        """删除特定币种的结汇价监控。用法: /icbc_del_sell 美元"""
        async for res in self._del_monitor_impl(event, currency, "buy"):
            yield res

    async def _del_monitor_impl(self, event, currency, price_type=None):
        """删除监控规则的共享实现。price_type 为 None 时删除该币种所有规则。"""
        session_id = event.unified_msg_origin
        monitors = self.data.get("monitors", {})
        if session_id not in monitors:
            yield event.plain_result("当前没有任何监控规则。")
            return

        currency = self._canonical_currency(currency)
        initial_len = len(monitors[session_id])
        if price_type:
            monitors[session_id] = [
                r
                for r in monitors[session_id]
                if not (
                    self._canonical_currency(r["currency"]) == currency and r.get("type", "sell") == price_type
                )
            ]
        else:
            monitors[session_id] = [
                r for r in monitors[session_id] if self._canonical_currency(r["currency"]) != currency
            ]

        if len(monitors[session_id]) < initial_len:
            self.data["monitors"] = monitors
            if not await self.save_data():
                yield event.plain_result("保存失败，改动仅在内存中生效。")
                return
            if price_type:
                type_name = "结汇价" if price_type == "buy" else "购汇价"
                yield event.plain_result(f"已删除 {currency} 的{type_name}监控规则。")
            else:
                yield event.plain_result(f"已删除 {currency} 的所有监控规则。")
        else:
            if price_type:
                type_name = "结汇价" if price_type == "buy" else "购汇价"
                yield event.plain_result(f"未找到 {currency} 的{type_name}监控规则。")
            else:
                yield event.plain_result(f"未找到 {currency} 的监控规则。")

    @filter.command("icbc_list")
    async def list_monitors(self, event: AstrMessageEvent):
        """查看当前会话的监控规则和曲线追踪。用法: /icbc_list"""
        session_id = event.unified_msg_origin
        parts = []

        # ===== 监控规则部分 =====
        monitors = self.data.get("monitors", {}).get(session_id, [])
        if monitors:
            cron_expr = self.data.get("cron", "*/30 * * * *")
            interval_minutes = self._get_cron_interval_minutes(cron_expr)
            results = []
            for r in monitors:
                type_name = "结汇价" if r.get("type", "sell") == "buy" else "购汇价"
                results.append(
                    f"- {r['currency']} {type_name} {r['condition']} {r['threshold']}"
                )
            parts.append(
                f"※ 监控规则 (后台约每 {interval_minutes} 分钟获取一次数据):\n"
                + "\n".join(results)
            )

        # ===== 曲线追踪部分 =====
        tracked = self.data.get("chart_monitors", {}).get(session_id, [])
        if tracked:
            chart_data = self.data.get("chart_data", {})
            info_parts = []
            for c in tracked:
                count = len(chart_data.get(c, []))
                info_parts.append(f"- {c}: {count} 条数据")

            auto_send = self.data.get("chart_auto_send", {}).get(session_id, False)
            auto_status = "已开启" if auto_send else "未开启"

            parts.append(
                "※ 汇率曲线追踪:\n"
                + "\n".join(info_parts)
                + f"\n定时推送走势图: {auto_status}"
            )

        if not parts and session_id not in self.data["notify_settings"]:
            yield event.plain_result("当前没有任何监控规则或曲线追踪。")
            return

        parts.append(
            "※ 提醒设置:\n"
            + self._notify_summary(session_id)
            + "\n（发 /icbc_set 快速调整）"
        )
        yield event.plain_result("\n\n".join(parts))

    @filter.command("icbc_cron")
    async def set_cron(self, event: AstrMessageEvent, cron_expr: GreedyStr):
        """设置后台监控刷新频率的Cron表达式。用法: /icbc_cron 0 * * * *"""
        if not _is_admin(event):
            yield event.plain_result("仅管理员可修改全局设置。")
            return
        cron_expr = cron_expr.strip().strip('"').strip("'")
        if not croniter.croniter.is_valid(cron_expr):
            yield event.plain_result(
                "Cron表达式格式不正确，请查看 /icbc_help 获取常用格式示例。"
            )
            return

        self.data["cron"] = cron_expr
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return

        # 唤醒现有的 monitor_loop 以应用新 cron
        self._monitor_wakeup.set()

        yield event.plain_result(f"汇率后台监控频率已成功修改为: {cron_expr}。")

    # ========== 汇率曲线追踪 ==========

    @filter.command("icbc_chart_add")
    async def chart_add(self, event: AstrMessageEvent, currency: str):
        """添加汇率曲线追踪。用法: /icbc_chart_add 美元"""
        session_id = event.unified_msg_origin
        if not session_id:
            yield event.plain_result("无法识别当前会话。")
            return

        # 统一规范化为标准中文币种名，确保追踪列表与历史数据命名一致
        standard_name = await self._resolve_currency_name(currency)
        if not standard_name:
            yield event.plain_result(f"未找到关于包含 {currency} 的汇率信息。")
            return

        chart_monitors = self.data.setdefault("chart_monitors", {})
        session_monitors = chart_monitors.setdefault(session_id, [])

        if standard_name in session_monitors:
            yield event.plain_result(
                f"{standard_name} 已在曲线追踪列表中，无需重复添加。"
            )
            return

        session_monitors.append(standard_name)
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return

        yield event.plain_result(
            f"已添加 {standard_name} 到汇率曲线追踪列表。\n"
            f"后台将定时采集数据，使用 /icbc_chart {standard_name} 可查看最近走势图。"
        )

    @filter.command("icbc_chart_del")
    async def chart_del(self, event: AstrMessageEvent, currency: str):
        """删除汇率曲线追踪。用法: /icbc_chart_del 美元"""
        session_id = event.unified_msg_origin
        chart_monitors = self.data.get("chart_monitors", {})
        session_list = chart_monitors.get(session_id, [])

        # 优先按用户输入直接匹配，未命中再尝试解析为标准中文名（兼容英文代码输入与历史数据）
        target_name = currency if currency in session_list else None
        if target_name is None:
            standard_name = await self._resolve_currency_name(currency)
            if standard_name and standard_name in session_list:
                target_name = standard_name

        if target_name is None:
            yield event.plain_result(f"未找到 {currency} 的曲线追踪记录。")
            return

        session_list.remove(target_name)
        chart_monitors[session_id] = session_list
        self.data["chart_monitors"] = chart_monitors
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return
        yield event.plain_result(f"已移除 {target_name} 的汇率曲线追踪。")

    @staticmethod
    async def _delayed_remove_file(path: str, delay: int = 60):
        """延迟删除生成的图片文件，避免发送冲突"""
        await asyncio.sleep(delay)
        try:
            os.unlink(path)
        except OSError:
            pass

    @filter.command("icbc_chart")
    async def chart_view(self, event: AstrMessageEvent, currency: str):
        """查看指定币种的汇率走势图。用法: /icbc_chart 美元"""
        chart_data = self.data.get("chart_data", {})
        records = chart_data.get(currency, [])

        # 直接命中失败时回退到币种名解析，兼容英文代码与中文名混用
        if not records:
            standard_name = await self._resolve_currency_name(currency)
            if standard_name:
                fallback = chart_data.get(standard_name, [])
                if fallback:
                    currency = standard_name
                    records = fallback

        if not records:
            yield event.plain_result(
                f"暂无 {currency} 的历史数据。\n"
                f"请先使用 /icbc_chart_add {currency} 添加追踪，等待数据采集后再试。"
            )
            return

        chart_path = await asyncio.to_thread(
            ExchangeRateChartGenerator.generate, currency, records
        )
        if chart_path:
            try:
                yield event.image_result(chart_path)
            finally:
                # 挂起异步延迟清理任务，取代立即删除
                asyncio.create_task(self._delayed_remove_file(chart_path))
        else:
            yield event.plain_result("图表生成失败，请稍后重试。")

    @filter.command("icbc_chart_auto")
    async def chart_auto(self, event: AstrMessageEvent, switch: str):
        """开启/关闭定时自动推送汇率走势图。用法: /icbc_chart_auto on 或 /icbc_chart_auto off"""
        session_id = event.unified_msg_origin
        if not session_id:
            yield event.plain_result("无法识别当前会话。")
            return

        if switch.lower() not in ["on", "off"]:
            yield event.plain_result(
                "参数错误，请使用 on 或 off。\n用法: /icbc_chart_auto on"
            )
            return

        enabled = switch.lower() == "on"

        # 检查是否有追踪的币种
        tracked = self.data.get("chart_monitors", {}).get(session_id, [])
        if enabled and not tracked:
            yield event.plain_result(
                "请先使用 /icbc_chart_add [币种] 添加追踪后再开启自动推送。"
            )
            return

        chart_auto_send = self.data.get("chart_auto_send", {})
        chart_auto_send[session_id] = enabled
        self.data["chart_auto_send"] = chart_auto_send
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return

        chart_cron = self.data.get("chart_cron", "0 12 * * 1-5")
        if enabled:
            yield event.plain_result(
                f"已开启定时推送汇率走势图。\n"
                f"当前推送频率: {chart_cron}\n"
                f"使用 /icbc_chart_cron 可修改推送频率。"
            )
        else:
            yield event.plain_result("已关闭定时推送汇率走势图。")

    @filter.command("icbc_chart_cron")
    async def chart_cron_cmd(self, event: AstrMessageEvent, cron_expr: GreedyStr):
        """设置走势图定时推送频率。用法: /icbc_chart_cron 0 12 * * 1-5"""
        if not _is_admin(event):
            yield event.plain_result("仅管理员可修改全局设置。")
            return
        cron_expr = cron_expr.strip().strip('"').strip("'")
        if not croniter.croniter.is_valid(cron_expr):
            yield event.plain_result(
                "Cron表达式格式不正确，请查看 /icbc_help 获取常用格式示例。"
            )
            return

        self.data["chart_cron"] = cron_expr
        if not await self.save_data():
            yield event.plain_result("保存失败，改动仅在内存中生效。")
            return

        # 唤醒现有的 chart_push_loop 以应用新 cron
        self._chart_wakeup.set()

        yield event.plain_result(f"走势图定时推送频率已修改为: {cron_expr}")

    # ========== 提醒设置指令 ==========

    @staticmethod
    def _parse_switch(switch: str) -> bool | None:
        value = (switch or "").strip().lower()
        if value in ("on", "开", "开启"):
            return True
        if value in ("off", "关", "关闭"):
            return False
        return None

    def _notify_summary(self, session_id: str) -> str:
        settings = self._notify_for(session_id)
        repeat = settings["repeat_hours"]
        repeat_text = f"每 {repeat:g} 小时" if repeat else "关闭"
        quiet_text = (
            f"{settings['quiet_start']}-{settings['quiet_end']}"
            if settings["quiet_enabled"]
            else "关闭"
        )
        return (
            f"防刷屏 {'开启' if settings['anti_spam'] else '关闭'} · "
            f"重复提醒 {repeat_text} · 免打扰 {quiet_text} · "
            f"波动提醒 {'开启' if settings['volatility'] else '关闭'}"
        )

    @property
    def _currency_aliases(self) -> dict:
        """币种代码/别名 -> 标准中文名的持久化映射（存在数据文件的 currency_names）。"""
        store = self.data.get("currency_names")
        if not isinstance(store, dict):
            store = {}
            self.data["currency_names"] = store
        return store

    def _remember_currency_names(self, rates) -> bool:
        """用最近一次成功获取的牌价刷新「代码/别名 -> 标准中文名」映射。

        后台的 `_currency_interest` 与 `volatility_state` 都以工行返回的中文名
        作键，但监控规则里可能存的是 `AUD` 这类英文代码，这里把两者对上，
        并持久化到 `self.data["currency_names"]`，冷启动未拉价时也能命中。
        映射的插入顺序与本次牌价顺序一致（Python dict 保序）：本地解析会直接
        复用后台 `_find_rate_by_currency`，按牌价顺序做精准匹配与部分匹配，
        所以「澳」在 `澳大利亚元` 排在 `澳门元` 前时命中的是前者。本次牌价没
        出现的旧条目按原顺序保留在后面，无英文代码的中文名也不会丢。
        返回本次是否有新增/变化；有变化时同时置脏标记，落盘成功后才清除，
        这样上一次写盘失败时下次拉到同样牌价仍会重试保存。
        """
        if not isinstance(rates, list):
            return False
        # 记录本次牌价的原始顺序：无英文代码就保持空串，供阶段 1 做与后台
        # 完全一致的精准/部分匹配，绝不在这里补 `_COMMON_CURRENCY_NAMES` 的代码。
        latest: list[dict] = []
        for rate in rates:
            if not isinstance(rate, dict):
                continue
            name = rate.get("currencyCHName")
            code = rate.get("currencyENName")
            name = name.strip() if isinstance(name, str) else ""
            code = code.strip() if isinstance(code, str) else ""
            if not name and not code:
                continue
            latest.append({"currencyCHName": name, "currencyENName": code})
        self._latest_rate_currencies = latest

        store = self._currency_aliases
        previous = list(store.items())
        ordered: dict[str, str] = {}
        for rate in rates:
            if not isinstance(rate, dict):
                continue
            name = rate.get("currencyCHName")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            pairs = [(name, name), (name.lower(), name)]
            code = rate.get("currencyENName")
            if isinstance(code, str) and code.strip():
                code = code.strip()
                pairs.extend(
                    [(code, name), (code.upper(), name), (code.lower(), name)]
                )
            for key, value in pairs:
                ordered[key] = value
        # 本次牌价里没有的旧映射按原顺序补在后面，保证历史缓存不丢失
        for key, value in previous:
            if key not in ordered:
                ordered[key] = value
        changed = list(store.items()) != list(ordered.items())
        if changed:
            store.clear()
            store.update(ordered)
            self._currency_names_dirty = True
        return changed

    def _latest_currency_candidates(self) -> list[dict]:
        """阶段 1：本次牌价的原始 `(中文名, 英文代码)` 顺序，不做静态补全。"""
        return [dict(item) for item in self._latest_rate_currencies]

    def _fallback_currency_candidates(self, primary: list[dict]) -> list[dict]:
        """阶段 2：历史持久化记录、波动状态键与静态兜底。

        只包含中文名未出现在阶段 1 真实牌价里的条目，并在这里按持久化映射
        反推英文代码；因此绝不会给阶段 1 里无代码的真实币种反补静态代码。
        """
        primary_names = {
            item["currencyCHName"].strip()
            for item in primary
            if isinstance(item.get("currencyCHName"), str)
            and item["currencyCHName"].strip()
        }
        # 反推「标准中文名 -> 英文代码」：别名键里可打印的 ASCII 代码才算
        codes: dict[str, str] = {}
        for key, value in self._currency_aliases.items():
            if (
                isinstance(key, str)
                and isinstance(value, str)
                and key.strip()
                and key.isascii()
                and not value.isascii()
            ):
                codes.setdefault(value.strip(), key.strip().upper())

        candidates: list[dict] = []
        index: dict[str, int] = {}

        def add(name, code="") -> None:
            if not isinstance(name, str):
                return
            text = name.strip()
            if not text or text in primary_names:
                return
            code_text = code.strip().upper() if isinstance(code, str) else ""
            position = index.get(text)
            if position is not None:
                # 仅在兜底候选内部补全代码，不影响阶段 1 的真实牌价
                if code_text and not candidates[position]["currencyENName"]:
                    candidates[position]["currencyENName"] = code_text
                return
            index[text] = len(candidates)
            candidates.append(
                {"currencyCHName": text, "currencyENName": code_text}
            )

        # 历史持久化记录（按最近牌价学到的顺序）里本次牌价没出现的条目
        for value in self._currency_aliases.values():
            if isinstance(value, str):
                add(value, codes.get(value.strip(), ""))
        for key in self.data.get("volatility_state") or {}:
            add(key)
        for code, value in _COMMON_CURRENCY_NAMES.items():
            add(value, code)
        return candidates

    def _known_currency_names(self) -> list[str]:
        """已知的标准中文币种名，顺序与两阶段匹配的候选一致。"""
        primary = self._latest_currency_candidates()
        names: list[str] = []
        for item in [*primary, *self._fallback_currency_candidates(primary)]:
            text = item["currencyCHName"]
            if text and text not in names:
                names.append(text)
        return names

    def _contained_currency(self, raw: str) -> str:
        """按后台 `_find_rate_by_currency` 的「部分匹配」顺序解析简称。

        与 `_canonical_currency` 一样先查本次真实牌价，再查历史与静态兜底；
        只做**单向正向包含**（`澳大利亚` -> `澳大利亚元`、`AU` -> `AUD`），
        绝不反向（`伪美元` 不会被当成 `美元`），多个候选时按牌价顺序取第一个。
        """
        if not isinstance(raw, str):
            return ""
        needle = raw.strip()
        if not needle:
            return ""
        upper = needle.upper()
        primary = self._latest_currency_candidates()
        for candidate in [*primary, *self._fallback_currency_candidates(primary)]:
            if (
                needle in candidate["currencyCHName"]
                or upper in candidate["currencyENName"]
            ):
                return candidate["currencyCHName"]
        return ""

    def _canonical_currency(self, name) -> str:
        """把币种代码或别名归一到插件本地使用的标准中文名；只查本地数据。

        严格分两阶段复用后台 `_find_rate_by_currency`：阶段 1 只用本次牌价
        原始 `(中文名, 英文代码)`，无代码就保持空串；只有阶段 1 未命中时才用
        历史持久化记录、波动状态键与静态兜底（排除阶段 1 已有中文名）。
        """
        if not isinstance(name, str):
            return ""
        raw = name.strip()
        if not raw:
            return ""
        primary = self._latest_currency_candidates()
        matched = self._find_rate_by_currency(primary, raw)
        if not matched:
            matched = self._find_rate_by_currency(
                self._fallback_currency_candidates(primary), raw
            )
        if matched:
            canonical = matched.get("currencyCHName")
            if isinstance(canonical, str) and canonical.strip():
                return canonical.strip()
        return raw

    def _session_currencies(self, session_id: str) -> list[str]:
        """收集当前会话关注的币种，按标准中文名去重（保序）。"""
        names: list[str] = []

        def add(value) -> None:
            canonical = self._canonical_currency(value)
            if canonical and canonical not in names:
                names.append(canonical)

        for rule in (self.data.get("monitors") or {}).get(session_id) or []:
            if isinstance(rule, dict):
                add(rule.get("currency"))
        for name in (self.data.get("chart_monitors") or {}).get(session_id) or []:
            add(name)
        return names

    def _volatility_state_for(self, name: str) -> dict:
        """按币种名取本地波动状态。

        顺序：① 规则里的原始名精确命中；② 归一后的标准中文名精确命中；
        ③ 状态键归一后与目标等值；④ 最后才按后台 `_find_rate_by_currency`
        的「部分匹配」语义用简称解析（`澳大利亚` → `澳大利亚元`）。
        全程只做单向正向包含，绝不反向，因此后台匹配不到牌价的 `伪美元`
        永远不会被误报成 `美元` 的加速状态。
        """
        states = self.data.get("volatility_state") or {}
        if not isinstance(states, dict) or not isinstance(name, str) or not name.strip():
            return {}
        canonical = self._canonical_currency(name)
        for candidate in (name.strip(), canonical):
            if not candidate:
                continue
            value = states.get(candidate)
            if isinstance(value, dict):
                return value
        target = canonical.strip().lower()
        if not target:
            return {}
        for key, item in states.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            if self._canonical_currency(key).strip().lower() == target:
                return item
        # 简称（如 `澳大利亚`）按单向包含解析到标准名后再查一次
        contained = self._contained_currency(name.strip())
        if contained and contained != name.strip():
            value = states.get(contained)
            if isinstance(value, dict):
                return value
        return {}

    def _session_fast_currencies(self, session_id: str) -> list[str]:
        """返回当前会话关注币种中处于加速模式的标准中文名（去重）。"""
        return [
            name
            for name in self._session_currencies(session_id)
            if self._volatility_state_for(name).get("mode") == "fast"
        ]

    def _pending_digest_count(self, session_id: str) -> int:
        """返回当前会话免打扰期间暂存的提醒条数（触发次数 + 事件数）。"""
        digest = (self.data.get("pending_digest") or {}).get(session_id)
        if not isinstance(digest, dict):
            return 0
        return sum(
            entry.get("count", 1)
            if isinstance(entry, dict) and isinstance(entry.get("count"), int)
            else 1
            for entry in (digest.get("rules") or {}).values()
        ) + len(digest.get("events") or [])

    async def _apply_notify_patch_with_notes(
        self, session_id: str, patch: dict
    ) -> tuple[dict, list[str]]:
        """应用提醒设置补丁，并返回需要顺带提示的事项。"""
        prev = self._notify_for(session_id)
        settings = await self._update_notify(session_id, patch)
        notes: list[str] = []
        if (
            prev.get("quiet_enabled")
            and not settings.get("quiet_enabled")
            and self._pending_digest_count(session_id)
        ):
            notes.append("已暂存的提醒会在下次检查时发送。")
        if settings.get("volatility") and not prev.get("volatility"):
            has_targets = bool(
                (self.data.get("monitors") or {}).get(session_id)
            ) or bool((self.data.get("chart_monitors") or {}).get(session_id))
            if not has_targets:
                notes.append("当前会话还没有监控规则或曲线追踪，添加后才会生效。")
        if settings.get("repeat_hours") and not settings.get("anti_spam"):
            notes.append("当前未开启防刷屏，重复提醒不会生效。")
        return settings, notes

    def _render_alert_menu(self, session_id: str, feedback: str = "") -> str:
        """渲染当前会话的提醒设置菜单。"""
        settings = self._notify_for(session_id)
        return alert_logic.format_alert_menu(
            settings,
            quiet_now=alert_logic.quiet_active(settings, datetime.now()),
            pending_count=self._pending_digest_count(session_id),
            fast_currencies=self._session_fast_currencies(session_id),
            feedback=feedback,
        )

    @staticmethod
    def _event_sender_id(event: AstrMessageEvent) -> str:
        """取事件发送者标识；取不到或异常时返回空串。"""
        try:
            return str(event.get_sender_id() or "").strip()
        except Exception:  # noqa: BLE001 - 平台没实现 get_sender_id 时视为未知
            return ""

    @staticmethod
    def _is_group_event(event: AstrMessageEvent, session_id: str) -> bool:
        """判断事件是否来自群聊会话。"""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:  # noqa: BLE001 - 平台没实现 get_group_id 时看会话类型
            group_id = ""
        if group_id:
            return True
        return "GroupMessage" in str(session_id or "")

    def _wake_prefixes(self, session_id: str) -> list[str]:
        """返回当前会话配置的唤醒前缀，取不到时用 `/` 兜底。"""
        prefixes: list[str] = []
        try:
            config = self.context.get_config(umo=session_id) if self.context else None
            raw = config.get("wake_prefix") if hasattr(config, "get") else None
        except Exception:  # noqa: BLE001 - 取不到配置不影响菜单
            raw = None
        if isinstance(raw, (list, tuple)):
            prefixes = [str(item) for item in raw if str(item)]
        if "/" not in prefixes:
            prefixes.append("/")
        return prefixes

    @staticmethod
    def _command_names(event: AstrMessageEvent) -> list[str]:
        """列出本次事件里被刷新命中的指令名（含别名）。"""
        names: list[str] = []
        try:
            handlers = event.get_extra("activated_handlers") or []
        except Exception:  # noqa: BLE001 - 取不到激活列表时跳过
            handlers = []
        for handler in handlers:
            for event_filter in getattr(handler, "event_filters", None) or []:
                getter = getattr(event_filter, "get_complete_command_names", None)
                if not callable(getter):
                    continue
                try:
                    names.extend(str(name) for name in getter())
                except Exception:  # noqa: BLE001 - 单个过滤器异常不影响判断
                    continue
        return names

    @staticmethod
    def _reply_texts(event: AstrMessageEvent) -> list[str]:
        """收集这条输入所有可用的文本候选（平台原文 + 已剥前缀的文本）。"""
        candidates: list[str] = []
        for value in (
            getattr(getattr(event, "message_obj", None), "message_str", ""),
            getattr(event, "message_str", ""),
        ):
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)
        return candidates

    @classmethod
    def _strip_wake_prefix(cls, text: str, prefixes: list[str]) -> str:
        """去掉文本开头的一个唤醒前缀（没有就原样返回）。"""
        for prefix in prefixes:
            if prefix and text.startswith(prefix):
                return text[len(prefix) :].strip()
        return text

    @staticmethod
    def _fold_whitespace(text: str) -> str:
        """折叠连续空白（空格、制表符等）为单个空格并转小写。

        与 AstrBot 指令解析 `re.sub(r"\\s+", " ", ...)` 的行为保持一致，
        否则 `plugin  list`、`plugin\\tlist` 这类输入会漏判成非指令。
        """
        return " ".join(str(text or "").split()).lower()

    def _menu_reply_is_command(self, event: AstrMessageEvent, session_id: str) -> bool:
        """判断菜单里收到的这条输入其实是一条新指令。

        AstrBot 的 waking_check 会把 `event.message_str` 开头的唤醒前缀（如 `/`）
        剥掉，而 `message_obj.message_str` 保留平台原文；两者都可能缺失或残缺，
        因此对所有可用候选文本都检查「/ + 配置里的全部 wake_prefix」。没有前缀的
        私聊场景再按已注册指令名兜底，候选文本与指令名都先折叠连续空白，
        支持多词指令（如 `plugin list foo`），也不会误伤菜单数字输入（如 `2 4`）。
        """
        prefixes = self._wake_prefixes(session_id)
        candidates = self._reply_texts(event)
        if not candidates:
            return False
        for text in candidates:
            if any(prefix and text.startswith(prefix) for prefix in prefixes):
                return True

        commands = [
            folded
            for folded in (
                self._fold_whitespace(name) for name in self._command_names(event)
            )
            if folded
        ]
        if not commands:
            return False
        for text in candidates:
            normalized = self._fold_whitespace(
                self._strip_wake_prefix(text, prefixes)
            )
            if not normalized:
                continue
            for command in commands:
                # 完整指令名 + 词边界：`plugin list` 与 `plugin list foo` 都算，
                # `plugin lists` 这类只是前缀相同的普通文本不算
                if normalized == command or normalized.startswith(command + " "):
                    return True
        return False

    @filter.command("icbc_set")
    async def alert_menu_cmd(self, event: AstrMessageEvent, action: GreedyStr):
        """提醒设置交互菜单。用法: /icbc_set；也支持 /icbc_set 高频、/icbc_set 2 4 一步直达"""
        session_id = event.unified_msg_origin
        if not session_id:
            yield event.plain_result("无法识别当前会话。")
            return

        # action 是无默认值的 GreedyStr，AstrBot 会把指令（含别名）之后的
        # 全部剩余文本原样交过来：无参为空串、`高频` 与 `2 4` 都能完整拿到。
        raw_action = str(action or "").strip()
        sender_id = self._event_sender_id(event)
        menu_key = (session_id, sender_id)

        # 同一开启者并发连发两次 /icbc_set 时，第一次可能正卡在首次 yield 后、
        # waiter 尚未注册进 USER_SESSIONS 的窗口期；这里在**任何 yield 之前**
        # 同步占坑，避免先后注册两个 filter + 一个 waiter 导致后续输入被触发两次。
        # 只有「要打开交互菜单」的调用需要占坑，一步直达不注册 waiter，不受限制。
        if not raw_action and menu_key in self._active_alert_menus:
            yield event.plain_result(
                "你已打开提醒设置菜单，直接回复序号即可（回复 0 退出）。"
            )
            event.stop_event()
            return

        if raw_action:
            result = alert_logic.parse_menu_action(
                raw_action, self._notify_for(session_id)
            )
            kind = result.get("action")
            if kind == "vol_status":
                yield event.plain_result(await self._volatility_report(session_id))
                return
            if kind == "exit":
                yield event.plain_result(
                    "提醒设置菜单未打开。发送 /icbc_set 打开交互菜单，"
                    "或直接发送 /icbc_set 高频 这类快捷操作。"
                )
                return
            if kind == "error":
                yield event.plain_result(result.get("message") or "无法识别的操作。")
                return
            if kind == "patch":
                try:
                    _, notes = await self._apply_notify_patch_with_notes(
                        session_id, result.get("patch") or {}
                    )
                except ValueError as e:
                    yield event.plain_result(str(e))
                    return
                lines = [result.get("summary") or "提醒设置已更新。"]
                lines.extend(notes)
                lines.append(self._notify_summary(session_id))
                yield event.plain_result("\n".join(lines))
                return
            yield event.plain_result("无法识别的操作。")
            return

        if not sender_id and self._is_group_event(event, session_id):
            # 群聊取不到发送者时无法把菜单绑定到具体的人，宁可不开菜单：
            # 否则只能退化成共享群键，群内任何人发数字都会改到别人的设置。
            yield event.plain_result(
                self._render_alert_menu(session_id)
                + "\n\n当前会话无法识别发送者，为避免群内其他人误操作，"
                "交互菜单已停用。请改用一步指令，例如 /icbc_set 高频、"
                "/icbc_set 4、/icbc_set 2 4。"
            )
            return

        # 占坑已经在上面同步完成；这里用 try/finally 保证正常退出、超时、异常
        # 都会释放，否则用户会一直被告知「你已打开提醒设置菜单」。
        self._active_alert_menus.add(menu_key)
        try:
            yield event.plain_result(self._render_alert_menu(session_id))

            @session_waiter(timeout=60, record_history_chains=False)
            async def waiter(
                controller: SessionController, waiter_event: AstrMessageEvent
            ):
                """交互式菜单的一轮输入处理：全程只用 send，不产生 yield。"""
                if self._menu_reply_is_command(waiter_event, session_id):
                    result = {"action": "exit", "reason": "command"}
                else:
                    text = str(getattr(waiter_event, "message_str", "") or "").strip()
                    result = alert_logic.parse_menu_action(
                        text, self._notify_for(session_id)
                    )
                kind = result.get("action")
                try:
                    if kind == "exit":
                        if result.get("reason") == "command":
                            await waiter_event.send(
                                waiter_event.plain_result(
                                    "检测到新指令，已自动退出提醒设置，请重新发送该指令。"
                                )
                            )
                        else:
                            await waiter_event.send(
                                waiter_event.plain_result("已退出提醒设置。")
                            )
                        controller.stop()
                        return
                    if kind == "vol_status":
                        # 查询本地波动状态前续期，避免回复过程中菜单超时。
                        if not controller.future.done():
                            controller.keep(timeout=60, reset_timeout=True)
                        report = await self._volatility_report(session_id)
                        # 报告与「可继续回复」分开发：报告必发，提示只在会话
                        # 仍然存活时补，避免会话已结束后还误导用户继续回复。
                        await waiter_event.send(waiter_event.plain_result(report))
                        if not controller.future.done():
                            controller.keep(timeout=60, reset_timeout=True)
                            await waiter_event.send(
                                waiter_event.plain_result(
                                    "可继续回复序号修改设置，或回复 0 退出。"
                                )
                            )
                        return
                    if kind == "patch":
                        try:
                            _, notes = await self._apply_notify_patch_with_notes(
                                session_id, result.get("patch") or {}
                            )
                        except ValueError as e:
                            await waiter_event.send(waiter_event.plain_result(str(e)))
                            controller.keep(timeout=60, reset_timeout=True)
                            return
                        feedback = result.get("summary") or "提醒设置已更新。"
                        if notes:
                            feedback = "\n".join([feedback, *notes])
                        await waiter_event.send(
                            waiter_event.plain_result(
                                self._render_alert_menu(
                                    session_id, feedback=feedback
                                )
                            )
                        )
                        controller.keep(timeout=60, reset_timeout=True)
                        return
                    message = result.get("message") or "无法识别的输入。"
                    await waiter_event.send(
                        waiter_event.plain_result(
                            message + "\n可重新回复序号修改设置，或回复 0 退出。"
                        )
                    )
                    controller.keep(timeout=60, reset_timeout=True)
                finally:
                    waiter_event.stop_event()

            try:
                # 过滤器绑定本次开启者（会话 + 发送者）：同群其他成员、其他群的消息
                # 都不会触发这个 waiter；提醒设置仍保存在群会话的 session_id 下。
                await waiter(
                    event,
                    session_filter=_SenderSessionFilter(session_id, sender_id),
                )
            except TimeoutError:
                yield event.plain_result("提醒设置已超时退出。")
            finally:
                event.stop_event()
        finally:
            self._active_alert_menus.discard(menu_key)

    def _session_label(self, session_id: str) -> str:
        """生成会话的简短可读标识，供跨会话查询摘要展示。"""
        known = self.data.get("known_sessions") or {}
        name = known.get(session_id, "")
        name = name.strip() if isinstance(name, str) else ""
        parts = str(session_id or "").split(":", 2)
        if len(parts) == 3:
            platform, msg_type, raw_id = parts
            kind = (
                "群"
                if msg_type == "GroupMessage"
                else "私聊"
                if msg_type == "FriendMessage"
                else msg_type
            )
            tail = f"{name}（{raw_id}）" if name else raw_id
            return f"{platform} · {kind} {tail}"
        return f"{name}（{session_id}）" if name else str(session_id)

    def _configured_sessions(self) -> list[str]:
        """返回至少配置了监控规则、曲线追踪或自定义提醒设置的全部会话。"""
        monitors = self.data.get("monitors") or {}
        chart_monitors = self.data.get("chart_monitors") or {}
        notify_settings = self.data.get("notify_settings") or {}
        chart_auto = self.data.get("chart_auto_send") or {}
        sessions: set[str] = set()
        for sid, rules in monitors.items():
            if isinstance(sid, str) and sid and rules:
                sessions.add(sid)
        for sid, names in chart_monitors.items():
            if isinstance(sid, str) and sid and names:
                sessions.add(sid)
        for sid, raw in notify_settings.items():
            if isinstance(sid, str) and sid and isinstance(raw, dict) and raw:
                sessions.add(sid)
        for sid, enabled in chart_auto.items():
            if isinstance(sid, str) and sid and enabled:
                sessions.add(sid)
        return sorted(sessions)

    def _format_session_config_lines(
        self, session_id: str, now: datetime, *, include_header: bool = False
    ) -> list[str]:
        """格式化单个会话的完整监控规则、曲线追踪、提醒设置与波动状态。"""
        lines: list[str] = []
        if include_header:
            lines.append(f"【{self._session_label(session_id)}】")

        rules = (self.data.get("monitors") or {}).get(session_id) or []
        if rules:
            lines.append("监控规则：")
            for rule in rules:
                cur = rule.get("currency", "")
                type_name = alert_logic.PRICE_TYPE_NAMES.get(
                    rule.get("type", "sell"), "购汇价"
                )
                cond = rule.get("condition", "")
                threshold = rule.get("threshold", "")
                status = "已推送" if rule.get("last_triggered") else "等待中"
                extra = ""
                if rule.get("last_triggered") and rule.get("notified_price"):
                    extra = (
                        f"，上次提醒 {alert_logic.fmt_price(rule['notified_price'])}"
                    )
                lines.append(
                    f"- {cur} {type_name} {cond} {threshold}（{status}{extra}）"
                )
        else:
            lines.append("监控规则：无")

        tracked = (self.data.get("chart_monitors") or {}).get(session_id) or []
        chart_data = self.data.get("chart_data") or {}
        auto_send = bool((self.data.get("chart_auto_send") or {}).get(session_id))
        effective_chart_cron = self._chart_cron_for(session_id)
        if tracked:
            tracked_text = "、".join(
                f"{c}（{len(chart_data.get(c) or [])} 条）" for c in tracked
            )
            lines.append(
                f"曲线追踪：{tracked_text}；定时推图：{'已开启' if auto_send else '未开启'}"
                f"（推送计划：{effective_chart_cron}）"
            )
        else:
            lines.append(
                f"曲线追踪：无；定时推图：{'已开启' if auto_send else '未开启'}"
                f"（推送计划：{effective_chart_cron}）"
            )

        settings = self._notify_for(session_id)
        quiet_now = alert_logic.quiet_active(settings, now)
        lines.append("当前会话的提醒设置：" + self._notify_summary(session_id))
        lines.append(
            f"免打扰时段：{settings['quiet_start']}-{settings['quiet_end']}，"
            f"当前{'处于' if quiet_now else '不处于'}免打扰时段"
        )
        lines.append(f"待汇总提醒：{self._pending_digest_count(session_id)} 条")

        names = self._session_currencies(session_id)
        if not names:
            lines.append("当前会话还没有监控规则或曲线追踪，波动提醒不会生效。")
        else:
            lines.append("关注币种的本地波动状态：")
            for name in names:
                state = self._volatility_state_for(name)
                if not state:
                    lines.append(f"- {name}：暂无波动状态数据")
                    continue
                mode = "加速中" if state.get("mode") == "fast" else "常规"
                change_label = alert_logic.PRICE_TYPE_NAMES.get(
                    state.get("change_type"), "购汇价"
                )
                try:
                    change = float(state.get("change_pct") or 0)
                except (TypeError, ValueError):
                    change = 0.0
                text = (
                    f"- {name}：{mode}，窗口 {change_label} "
                    f"{alert_logic.fmt_pct(change)}"
                )
                if state.get("mode") == "fast" and state.get("since"):
                    text += f"（{alert_logic.short_time(state.get('since'))} 起）"
                lines.append(text)
        return lines

    def _local_known_currencies(self) -> set[str]:
        """汇总本地已出现过的币种名，供牌价接口暂不可用时兜底校验。"""
        known: set[str] = set(self._known_currency_names())
        known.update((self.data.get("chart_data") or {}).keys())
        known.update((self.data.get("price_extremes") or {}).keys())
        for rules in (self.data.get("monitors") or {}).values():
            for rule in rules or []:
                if rule.get("currency"):
                    known.add(rule["currency"])
        for names in (self.data.get("chart_monitors") or {}).values():
            known.update(names or [])
        return known

    @staticmethod
    def _tool_entry_meta(tool) -> tuple[str, bool]:
        """兼容 FunctionTool、dict 与字符串，返回 (工具名, 是否激活)。"""
        if isinstance(tool, str):
            return tool.strip(), True
        if isinstance(tool, dict):
            return str(tool.get("name") or "").strip(), bool(tool.get("active", True))
        return str(getattr(tool, "name", "") or "").strip(), bool(
            getattr(tool, "active", True)
        )

    @classmethod
    def _iter_func_tools(cls, func_tool) -> list:
        """从 ProviderRequest.func_tool 取出底层工具条目列表。"""
        if not func_tool:
            return []
        raw_tools = getattr(func_tool, "tools", None)
        if raw_tools is not None:
            return list(raw_tools)
        if isinstance(func_tool, (list, tuple, set)):
            return list(func_tool)
        return []

    @classmethod
    def _all_tool_names(cls, func_tool) -> list[str]:
        """提取本次请求中所有工具名（用于未命中 icbc_* 时的诊断日志）。"""
        names: list[str] = []
        seen: set[str] = set()
        for tool in cls._iter_func_tools(func_tool):
            name, active = cls._tool_entry_meta(tool)
            if active and name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    @classmethod
    def _active_icbc_tool_names(cls, func_tool) -> list[str]:
        """从 ProviderRequest.func_tool 中提取当前处于激活状态的 icbc_* 工具名。"""
        names: list[str] = []
        seen: set[str] = set()
        for tool in cls._iter_func_tools(func_tool):
            name, active = cls._tool_entry_meta(tool)
            if active and name.startswith("icbc_") and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    @classmethod
    def _suppress_web_search_tools(cls, func_tool):
        """对单次请求的 func_tool 副本移除内置联网搜索工具，返回 (新工具集, 移除列表)。"""
        if not func_tool:
            return func_tool, []
        has_tools_attr = getattr(func_tool, "tools", None) is not None
        raw_tools = (
            list(func_tool.tools)
            if has_tools_attr
            else (
                list(func_tool)
                if isinstance(func_tool, (list, tuple, set))
                else None
            )
        )
        if raw_tools is None:
            return func_tool, []

        kept = []
        removed: list[str] = []
        for tool in raw_tools:
            name, _ = cls._tool_entry_meta(tool)
            if alert_logic.is_web_search_tool_name(name):
                removed.append(name)
            else:
                kept.append(tool)
        if not removed:
            return func_tool, []

        if has_tools_attr:
            try:
                cloned = copy.copy(func_tool)
                cloned.tools = kept
                return cloned, removed
            except Exception:  # noqa: BLE001 - 自定义容器无法浅拷贝时回退 remove_tool
                if hasattr(func_tool, "remove_tool"):
                    for name in removed:
                        func_tool.remove_tool(name)
                    return func_tool, removed
                return func_tool, []

        return type(func_tool)(kept), removed

    @filter.on_llm_request()
    async def inject_icbc_tool_hint(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在启用了 icbc_* 工具且用户询问汇率/提醒时，注入优先指引并单轮让位内置搜索。"""
        if req is None:
            return
        prompt = str(getattr(req, "prompt", "") or "").strip()
        if not prompt and event is not None:
            prompt = str(getattr(event, "message_str", "") or "").strip()
        known_currencies = self._local_known_currencies()
        if not alert_logic.should_hint_icbc_tools(
            prompt, extra_currencies=known_currencies
        ):
            return

        func_tool = getattr(req, "func_tool", None)
        active_tools = self._active_icbc_tool_names(func_tool)
        if not active_tools:
            logger.info(
                f"[icbc_llm_route] 命中汇率意图但当前请求无激活 icbc_* 工具，"
                f"跳过路由（现有工具={self._all_tool_names(func_tool)}）"
            )
            return

        removed_web: list[str] = []
        if alert_logic.should_suppress_web_search_for_icbc(
            prompt,
            extra_currencies=known_currencies,
            active_icbc_tools=active_tools,
        ):
            new_func_tool, removed_web = self._suppress_web_search_tools(func_tool)
            if removed_web:
                req.func_tool = new_func_tool

        current_system = str(getattr(req, "system_prompt", "") or "")
        hint_injected = False
        if alert_logic.LLM_RATE_TOOL_HINT_MARKER not in current_system:
            hint = alert_logic.build_llm_tool_hint(active_tools)
            if hint:
                req.system_prompt = (
                    f"{current_system}\n{hint}" if current_system else hint
                )
                hint_injected = True

        if removed_web or hint_injected:
            logger.info(
                f"[icbc_llm_route] 已优先路由至本地汇率工具: "
                f"active={active_tools}, suppressed_web={removed_web}"
            )

    @filter.llm_tool(name="icbc_query_rate")
    async def llm_query_rate(
        self, event: AstrMessageEvent, currency: str = ""
    ) -> str:
        """实时查询外币外汇牌价（基于工商银行实时接口）。

        当用户询问任意外币的实时汇率、购汇价（现汇卖出价）、结汇价（现汇买入价）、
        现钞买卖价、人民币换算或常用汇率汇总时（即使未提及“工行”），只要未明确指定其他银行，
        请优先直接调用本工具获取实时报价，不要改用网页搜索/Tavily 抓取银行网页，也不要声称取不到实时行情。

        Args:
            currency(string): 币种名称或英文代码（如 美元、USD、日元、JPY、欧元、EUR）；留空则查询常见币种（美元、港币、欧元、日元、英镑）汇总。
        """
        rates = await self.fetch_exchange_rates()
        if not rates:
            return "无法获取最新汇率数据，请稍后重试。"

        query = str(currency or "").strip()
        if query:
            matched = self._find_rate_by_currency(rates, query)
            if matched:
                return self.format_rate_info(matched, event.unified_msg_origin)
            return f"未找到关于包含 {query} 的汇率信息。"

        focus_currencies = ["USD", "HKD", "EUR", "JPY", "GBP"]
        results = []
        for rate in rates:
            if rate.get("currencyENName") in focus_currencies:
                buy = rate.get("foreignBuy", "N/A")
                sell = rate.get("foreignSell", "N/A")
                results.append(
                    f"{rate.get('currencyCHName')}({rate.get('currencyENName')}): "
                    f"结汇价 {buy}, 购汇价 {sell}"
                )
        if not results:
            return "暂未获取到常用币种牌价，请稍后重试。"
        return "实时工商银行汇率（部分常用币种）：\n" + "\n".join(results)

    @filter.llm_tool(name="icbc_get_alert_settings")
    async def llm_get_alert_settings(
        self,
        event: AstrMessageEvent,
        scope: str = "current",
        include_global_params: str = "",
    ) -> str:
        """查询当前或全部会话的汇率监控规则、曲线追踪、定时推图、提醒设置、波动状态与全局参数。

        只读取插件本地保存的配置与状态，不会请求工商银行实时接口。
        当用户查看自己的汇率监控规则、追踪币种、提醒开关、免打扰、波动状态或全局参数时，
        请优先直接调用本工具，不要凭记忆猜测。仅管理员可使用 scope='all' 查看全部会话概览。

        Args:
            scope(string): 查询范围，current（默认）查看当前会话，all 仅管理员可查看全部已配置会话概览。
            include_global_params(string): 是否附带 10 项全局防刷屏与波动加速参数，传 on 附带，留空不附带。
        """
        try:
            resolved_scope = alert_logic.parse_query_scope(scope)
        except ValueError as e:
            return f"查询失败：{e}"

        show_params = False
        if alert_logic._is_given(include_global_params):
            try:
                show_params = alert_logic.parse_switch_value(include_global_params)
            except ValueError as e:
                return f"查询失败：{e}"

        now = datetime.now()
        cron_expr = self.data.get("cron", "*/30 * * * *")
        interval_minutes = self._get_cron_interval_minutes(cron_expr)
        global_chart_cron = self.data.get("chart_cron", "0 12 * * 1-5")

        if resolved_scope == "all" and _is_admin(event):
            sessions = self._configured_sessions()
            header = [
                f"后台检查频率：{cron_expr}（约每 {interval_minutes} 分钟一次）",
                f"走势图默认推送计划：{global_chart_cron}",
            ]
            if not sessions:
                header.append("目前所有会话都没有配置监控规则、曲线追踪或自定义提醒设置。")
            else:
                current_sid = event.unified_msg_origin or ""
                header.append(f"共找到 {len(sessions)} 个已配置会话：")
                blocks = ["\n".join(header)]
                for sid in sessions:
                    tag = "（当前会话）" if sid == current_sid else ""
                    section = self._format_session_config_lines(
                        sid, now, include_header=True
                    )
                    if tag:
                        section[0] = section[0] + tag
                    blocks.append("\n".join(section))
                if show_params:
                    blocks.append(
                        "全局提醒参数：\n"
                        + alert_logic.format_alert_params(self._alert_params())
                    )
                return "\n\n".join(blocks)
            if show_params:
                header.append(
                    "\n全局提醒参数：\n"
                    + alert_logic.format_alert_params(self._alert_params())
                )
            return "\n".join(header)

        session_id = event.unified_msg_origin
        if not session_id:
            return "无法识别当前会话。"

        lines = [
            f"后台检查频率：{cron_expr}（约每 {interval_minutes} 分钟一次）",
            *self._format_session_config_lines(session_id, now, include_header=False),
        ]

        # 当前会话无任何监控或追踪时，主动告知其他会话是否存在配置，避免误以为数据丢失
        has_local_targets = bool(
            (self.data.get("monitors") or {}).get(session_id)
            or (self.data.get("chart_monitors") or {}).get(session_id)
        )
        if not has_local_targets and _is_admin(event):
            others = [
                sid
                for sid in self._configured_sessions()
                if sid != session_id
                and (
                    (self.data.get("monitors") or {}).get(sid)
                    or (self.data.get("chart_monitors") or {}).get(sid)
                )
            ]
            if others:
                preview = "、".join(self._session_label(sid) for sid in others[:5])
                if len(others) > 5:
                    preview += f" 等 {len(others)} 个会话"
                lines.append(
                    f"提示：其他会话中检测到 {len(others)} 个已配置监控或追踪的会话（{preview}），"
                    "如需查看全部会话配置，请使用 scope='all'。"
                )

        if show_params:
            lines.append(
                "\n全局提醒参数：\n"
                + alert_logic.format_alert_params(self._alert_params())
            )
        return "\n".join(lines)

    @filter.llm_tool(name="icbc_update_alert_settings")
    async def llm_update_alert_settings(
        self,
        event: AstrMessageEvent,
        preset: str = "",
        anti_spam: str = "",
        repeat_hours: str = "",
        quiet_enabled: str = "",
        quiet_range: str = "",
        volatility: str = "",
    ) -> str:
        """修改当前会话的汇率提醒设置，或按预设一键调整。

        只修改明确传入的参数，留空的参数保持原有设置不变；
        预设与显式参数同时传入时，先应用预设再覆盖显式参数。

        Args:
            preset(string): 快捷预设，可选 安静 / 默认 / 高频；留空表示不修改。
            anti_spam(string): 防刷屏开关，支持 on / off；留空表示不修改。
            repeat_hours(string): 持续越线时的重复提醒间隔，单位小时，0 为关闭；留空表示不修改。
            quiet_enabled(string): 免打扰开关，支持 on / off；留空表示不修改。
            quiet_range(string): 免打扰时段，格式 HH:MM-HH:MM，例如 22:30-07:30；仅修改起止时间，如需同时开启请传 quiet_enabled='on'；留空表示不修改。
            volatility(string): 波动提醒开关，支持 on / off；留空表示不修改。
        """
        session_id = event.unified_msg_origin
        if not session_id:
            return "无法识别当前会话。"
        try:
            clean, summary = alert_logic.build_llm_notify_patch(
                preset=preset,
                anti_spam=anti_spam,
                repeat_hours=repeat_hours,
                quiet_enabled=quiet_enabled,
                quiet_range=quiet_range,
                volatility=volatility,
            )
        except ValueError as e:
            return f"修改提醒设置失败：{e}"
        try:
            _, notes = await self._apply_notify_patch_with_notes(session_id, clean)
        except ValueError as e:
            return f"修改提醒设置失败：{e}"
        lines = [summary or "提醒设置已更新。"]
        lines.extend(notes)
        lines.append("当前配置：" + self._notify_summary(session_id))
        return "\n".join(lines)

    @filter.llm_tool(name="icbc_manage_monitor")
    async def llm_manage_monitor(
        self,
        event: AstrMessageEvent,
        action: str,
        currency: str,
        price_type: str = "",
        condition: str = "",
        threshold: str = "",
    ) -> str:
        """新增、更新或删除当前会话的汇率阈值监控规则。

        注意价格类型区分：用户买外汇用「购汇价」（sell），用户把外币换回人民币用「结汇价」（buy）。

        Args:
            action(string): 操作类型，add 表示新增或更新规则，delete 表示删除规则。
            currency(string): 币种名称或英文代码，例如 美元、USD、日元、JPY、欧元、EUR。
            price_type(string): 价格类型，可选 购汇价（sell）或 结汇价（buy）；新增时必填，删除时留空则删除该币种全部监控规则。
            condition(string): 触发条件，可选 高于 或 低于；新增或更新时必填，删除时可选（传入则只删该条件）。
            threshold(string): 阈值数值（大于 0 的数字，例如 7.15）；仅新增或更新时必填。
        """
        session_id = event.unified_msg_origin
        if not session_id:
            return "无法识别当前会话。"

        act = str(action or "").strip().lower()
        cur_input = str(currency or "").strip()
        if not cur_input:
            return "操作失败：请提供币种名称或代码。"

        if act in ("add", "save", "update", "新增", "添加", "更新", "修改"):
            try:
                ptype = alert_logic.parse_price_type(price_type, allow_empty=False)
                cond = alert_logic.parse_condition(condition, allow_empty=False)
                val = alert_logic.parse_positive_threshold(threshold)
            except ValueError as e:
                return f"保存监控规则失败：{e}"

            standard_name = await self._resolve_currency_name(cur_input)
            if not standard_name:
                canonical = self._canonical_currency(cur_input)
                if canonical in self._local_known_currencies():
                    standard_name = canonical
                else:
                    return (
                        f"保存监控规则失败：未找到币种「{cur_input}」的实时牌价，请核对名称。"
                    )

            monitors = self.data.setdefault("monitors", {})
            session_rules = monitors.setdefault(session_id, [])
            type_name = alert_logic.PRICE_TYPE_NAMES[ptype]

            for rule in session_rules:
                rule_cur = self._canonical_currency(rule.get("currency", ""))
                if (
                    (rule.get("currency") == standard_name or rule_cur == standard_name)
                    and rule.get("condition") == cond
                    and rule.get("type", "sell") == ptype
                ):
                    old_threshold = rule.get("threshold")
                    if old_threshold == val:
                        return (
                            f"已存在相同监控规则：{standard_name} {type_name} {cond} {val}，"
                            "无需重复添加。"
                        )
                    rule["currency"] = standard_name
                    rule["threshold"] = val
                    rule["last_triggered"] = False
                    rule.pop("notified_price", None)
                    rule.pop("notified_at", None)
                    if not await self.save_data():
                        return "保存失败，改动仅在内存中生效。"
                    return (
                        f"已更新监控规则：{standard_name} {type_name} {cond} "
                        f"{old_threshold} → {val}"
                    )

            session_rules.append(
                {
                    "currency": standard_name,
                    "condition": cond,
                    "threshold": val,
                    "type": ptype,
                    "last_triggered": False,
                }
            )
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            cron_expr = self.data.get("cron", "*/30 * * * *")
            interval_minutes = self._get_cron_interval_minutes(cron_expr)
            return (
                f"已添加监控规则：当 {standard_name} {type_name} {cond} {val} 时通知当前会话"
                f"（后台约每 {interval_minutes} 分钟检查一次）。"
            )

        if act in ("delete", "del", "remove", "删除", "移除"):
            try:
                ptype = alert_logic.parse_price_type(price_type, allow_empty=True)
                cond = alert_logic.parse_condition(condition, allow_empty=True)
            except ValueError as e:
                return f"删除监控规则失败：{e}"

            monitors = self.data.get("monitors") or {}
            session_rules = monitors.get(session_id) or []
            if not session_rules:
                return "当前会话没有任何监控规则。"

            canonical = self._canonical_currency(cur_input)
            match_keys = {cur_input, cur_input.upper(), canonical}

            def _matches(rule: dict) -> bool:
                rcur = str(rule.get("currency") or "")
                rcanon = self._canonical_currency(rcur)
                if not (rcur in match_keys or rcur.upper() in match_keys or rcanon in match_keys):
                    return False
                if ptype is not None and rule.get("type", "sell") != ptype:
                    return False
                if cond is not None and rule.get("condition") != cond:
                    return False
                return True

            remaining = [r for r in session_rules if not _matches(r)]
            if len(remaining) == len(session_rules):
                resolved = await self._resolve_currency_name(cur_input)
                if resolved:
                    match_keys.add(resolved)
                    remaining = [r for r in session_rules if not _matches(r)]

            removed = len(session_rules) - len(remaining)
            if removed == 0:
                type_hint = f"的{alert_logic.PRICE_TYPE_NAMES[ptype]}" if ptype else ""
                return f"未找到 {cur_input} {type_hint}监控规则。"

            self.data.setdefault("monitors", {})[session_id] = remaining
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            type_hint = alert_logic.PRICE_TYPE_NAMES[ptype] if ptype else "全部"
            return (
                f"已删除 {canonical or cur_input} 的 {removed} 条{type_hint}监控规则，"
                f"当前会话剩余 {len(remaining)} 条监控规则。"
            )

        return f"未知操作类型：{action}，仅支持 add（新增/更新）或 delete（删除）。"

    @filter.llm_tool(name="icbc_manage_chart")
    async def llm_manage_chart(
        self,
        event: AstrMessageEvent,
        action: str,
        currency: str = "",
        enabled: str = "",
        cron_expr: str = "",
        scope: str = "session",
    ) -> str:
        """管理汇率曲线追踪、立即发送走势图、开关定时推图或修改推图时间。

        Args:
            action(string): 操作类型，可选 add（添加追踪）、delete（移除追踪）、send_chart（立即生成并发送走势图图片）、set_auto（开关定时推送走势图）、set_cron（修改定时推送 Cron）。
            currency(string): 币种名称或英文代码（如 美元、USD）；执行 add、delete、send_chart 时必填。
            enabled(string): 定时推图开关，支持 on / off；执行 set_auto 时必填。
            cron_expr(string): 5 段 Cron 表达式（如 0 12 * * 1-5），或传 default 恢复默认；执行 set_cron 时必填。
            scope(string): 仅执行 set_cron 时有效，session（默认，只改当前会话推送时间）或 global（修改全局默认推送时间）。
        """
        session_id = event.unified_msg_origin
        act = str(action or "").strip().lower()
        cur_input = str(currency or "").strip()

        if act in ("add", "新增", "添加"):
            if not session_id:
                return "无法识别当前会话。"
            if not cur_input:
                return "添加曲线追踪失败：请提供币种名称或代码。"
            standard_name = await self._resolve_currency_name(cur_input)
            if not standard_name:
                canonical = self._canonical_currency(cur_input)
                if canonical in self._local_known_currencies():
                    standard_name = canonical
                else:
                    return f"添加曲线追踪失败：未找到币种「{cur_input}」的实时牌价，请核对名称。"
            session_charts = self.data.setdefault("chart_monitors", {}).setdefault(
                session_id, []
            )
            if standard_name in session_charts:
                return f"{standard_name} 已在当前会话的曲线追踪列表中，无需重复添加。"
            session_charts.append(standard_name)
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            return (
                f"已将 {standard_name} 加入当前会话的汇率曲线追踪列表，"
                "后台将按定时检查频率持续采集历史走势数据。"
            )

        if act in ("delete", "del", "remove", "删除", "移除"):
            if not session_id:
                return "无法识别当前会话。"
            if not cur_input:
                return "移除曲线追踪失败：请提供币种名称或代码。"
            chart_monitors = self.data.get("chart_monitors") or {}
            session_list = chart_monitors.get(session_id) or []
            canonical = self._canonical_currency(cur_input)
            target_name = (
                cur_input
                if cur_input in session_list
                else canonical
                if canonical in session_list
                else None
            )
            if target_name is None:
                resolved = await self._resolve_currency_name(cur_input)
                if resolved and resolved in session_list:
                    target_name = resolved
            if target_name is None:
                return f"未找到 {cur_input} 的曲线追踪记录。"
            session_list.remove(target_name)
            self.data.setdefault("chart_monitors", {})[session_id] = session_list
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            return f"已移除 {target_name} 的汇率曲线追踪。"

        if act in ("send_chart", "chart", "view", "发图", "查看走势图", "走势图"):
            if not cur_input:
                return "查看走势图失败：请提供币种名称或代码。"
            chart_data = self.data.get("chart_data") or {}
            target_cur = cur_input
            records = chart_data.get(target_cur) or []
            if not records:
                canonical = self._canonical_currency(cur_input)
                if canonical and chart_data.get(canonical):
                    target_cur = canonical
                    records = chart_data[canonical]
            if not records:
                resolved = await self._resolve_currency_name(cur_input)
                if resolved and chart_data.get(resolved):
                    target_cur = resolved
                    records = chart_data[resolved]
            if not records:
                return (
                    f"暂无 {cur_input} 的历史走势数据。"
                    "请先将其加入曲线追踪，等待后台采集后再查看。"
                )

            chart_path = await asyncio.to_thread(
                ExchangeRateChartGenerator.generate, target_cur, records
            )
            if not chart_path:
                return f"{target_cur} 走势图生成失败，请稍后重试。"
            try:
                await event.send(event.image_result(chart_path))
            finally:
                asyncio.create_task(self._delayed_remove_file(chart_path))
            start_t = records[0].get("time", "")
            end_t = records[-1].get("time", "")
            return (
                f"已生成并发送 {target_cur} 的汇率走势图"
                f"（共 {len(records)} 条历史记录，时间范围 {start_t} 至 {end_t}）。"
            )

        if act in ("set_auto", "auto", "定时推送"):
            if not session_id:
                return "无法识别当前会话。"
            try:
                is_on = alert_logic.parse_switch_value(enabled)
            except ValueError as e:
                return f"修改定时推送失败：{e}"
            tracked = (self.data.get("chart_monitors") or {}).get(session_id) or []
            if is_on is None:
                return "修改定时推送失败：请提供 on 或 off。"
            if is_on and not tracked:
                return "当前会话还没有曲线追踪币种，请先添加追踪后再开启定时推送。"
            self.data.setdefault("chart_auto_send", {})[session_id] = is_on
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            self._chart_wakeup.set()
            if is_on:
                return (
                    f"已开启当前会话的定时走势图推送，当前生效推送计划：{self._chart_cron_for(session_id)}。"
                )
            return "已关闭当前会话的定时走势图推送。"

        if act in ("set_cron", "cron", "推送时间"):
            raw_cron = str(cron_expr or "").strip().strip('"').strip("'")
            if not raw_cron:
                return "修改推送时间失败：请提供 5 段 Cron 表达式（或传 default 恢复默认）。"
            scope_val = str(scope or "session").strip().lower()
            if scope_val in ("global", "全局"):
                if not _is_admin(event):
                    return "仅管理员可修改全局设置。"
                if raw_cron.lower() in ("default", "reset", "默认", "恢复默认"):
                    raw_cron = "0 12 * * 1-5"
                if not croniter.croniter.is_valid(raw_cron):
                    return f"修改失败：Cron 表达式不合法（{raw_cron}）。"
                self.data["chart_cron"] = raw_cron
                if not await self.save_data():
                    return "保存失败，改动仅在内存中生效。"
                self._chart_wakeup.set()
                return f"已将全局默认走势图推送时间修改为：{raw_cron}。"
            if scope_val not in ("session", "current", "当前", "本会话"):
                return f"未知作用范围：{scope}，可选 session（当前会话）或 global（全局）。"
            if not session_id:
                return "无法识别当前会话。"
            overrides = self.data.setdefault("chart_cron_by_session", {})
            if raw_cron.lower() in ("default", "reset", "默认", "恢复默认"):
                overrides.pop(session_id, None)
                if not await self.save_data():
                    return "保存失败，改动仅在内存中生效。"
                self._chart_wakeup.set()
                return (
                    f"已恢复当前会话为全局默认推送计划：{self._chart_cron_for(session_id)}。"
                )
            if not croniter.croniter.is_valid(raw_cron):
                return f"修改失败：Cron 表达式不合法（{raw_cron}）。"
            overrides[session_id] = raw_cron
            if not await self.save_data():
                return "保存失败，改动仅在内存中生效。"
            self._chart_wakeup.set()
            return f"已将当前会话的走势图推送时间修改为：{raw_cron}。"

        return (
            f"未知操作类型：{action}，可选 add / delete / send_chart / set_auto / set_cron。"
        )

    @filter.llm_tool(name="icbc_update_global_settings")
    async def llm_update_global_settings(
        self,
        event: AstrMessageEvent,
        monitor_cron: str = "",
        param_name: str = "",
        param_value: str = "",
    ) -> str:
        """修改全局后台监控刷新频率（Cron）或全局防刷屏/波动加速参数。

        注意：仅管理员可用。本工具修改的配置为全局生效，会影响所有会话。留空的参数保持原值不变。

        Args:
            monitor_cron(string): 后台监控刷新频率的 5 段 Cron 表达式（如 */30 * * * *、0 * * * *）；留空表示不修改。
            param_name(string): 全局提醒参数名，支持中文名（缓冲、步长、窗口、触发、退出、确认、间隔、时长、冷却、转折）或英文键名（如 trigger_pct、rearm_pct）；留空表示不修改。
            param_value(string): 与 param_name 对应的参数数值；留空表示不修改。
        """
        if not _is_admin(event):
            return "仅管理员可修改全局设置。"
        raw_cron = str(monitor_cron or "").strip().strip('"').strip("'")
        has_cron = bool(raw_cron)
        has_name = alert_logic._is_given(param_name)
        has_value = alert_logic._is_given(param_value)

        if not has_cron and not has_name and not has_value:
            names = "、".join(alert_logic.PARAM_ALIASES)
            return f"未指定需要修改的全局配置。可修改 monitor_cron，或修改参数：{names}。"
        if has_name != has_value:
            return "修改全局参数失败：param_name 与 param_value 必须同时提供。"

        if has_cron and not croniter.croniter.is_valid(raw_cron):
            return f"修改失败：后台监控 Cron 表达式不合法（{raw_cron}）。"

        merged_params = None
        resolved_key = ""
        if has_name:
            try:
                resolved_key = alert_logic.resolve_alert_param_key(str(param_name))
                merged_params = alert_logic.validate_params_patch(
                    self._alert_params(), {resolved_key: str(param_value).strip()}
                )
            except ValueError as e:
                return f"修改全局参数失败：{e}"

        summaries: list[str] = []
        changes = {}
        if has_cron:
            changes["cron"] = raw_cron
            interval_minutes = self._get_cron_interval_minutes(raw_cron)
            summaries.append(
                f"后台监控刷新频率已修改为 {raw_cron}（约每 {interval_minutes} 分钟一次）"
            )
        if merged_params is not None:
            changes["alert_params"] = merged_params
            spec = alert_logic.ALERT_PARAM_SPECS[resolved_key]
            summaries.append(
                f"全局参数「{spec[4]}（{resolved_key}）」已设为 {merged_params[resolved_key]:g} {spec[5]}"
            )

        if not await self._save_settings(changes):
            return "全局设置保存失败。"
        return "；".join(summaries) + "。（全局生效）"

    @filter.command("icbc_antispam")
    async def antispam_cmd(self, event: AstrMessageEvent, switch: str = ""):
        """开启/关闭防刷屏。用法: /icbc_antispam on 或 /icbc_antispam off"""
        session_id = event.unified_msg_origin
        enabled = self._parse_switch(switch)
        if not session_id or enabled is None:
            yield event.plain_result("用法: /icbc_antispam on 或 /icbc_antispam off")
            return
        try:
            await self._update_notify(session_id, {"anti_spam": enabled})
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        if enabled:
            params = self._alert_params()
            yield event.plain_result(
                "已开启防刷屏：越线只提醒一次，继续创新低/新高 "
                f"{params['step_pct']:g}% 时再提醒，同一次检查的提醒合并为一条。"
            )
        else:
            yield event.plain_result("已关闭防刷屏：越线期间每次检查都会提醒。")

    @filter.command("icbc_repeat")
    async def repeat_cmd(self, event: AstrMessageEvent, hours: str = ""):
        """设置持续越线时的重复提醒间隔。用法: /icbc_repeat 4（0 为关闭）"""
        session_id = event.unified_msg_origin
        if not session_id or not hours.strip():
            yield event.plain_result("用法: /icbc_repeat 小时数，0 为关闭")
            return
        try:
            settings = await self._update_notify(
                session_id, {"repeat_hours": hours.strip()}
            )
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        value = settings["repeat_hours"]
        if not value:
            yield event.plain_result("已关闭重复提醒。")
            return
        tail = (
            ""
            if settings["anti_spam"]
            else "\n当前未开启防刷屏，越线期间本就每次检查都会提醒。"
        )
        yield event.plain_result(f"价格持续越线时，每 {value:g} 小时再提醒一次。{tail}")

    @filter.command("icbc_quiet")
    async def quiet_cmd(
        self, event: AstrMessageEvent, switch: str = "", time_range: str = ""
    ):
        """开启/关闭免打扰。用法: /icbc_quiet on 23:00-08:00 或 /icbc_quiet off"""
        session_id = event.unified_msg_origin
        enabled = self._parse_switch(switch)
        if not session_id or enabled is None:
            yield event.plain_result(
                "用法: /icbc_quiet on [23:00-08:00] 或 /icbc_quiet off"
            )
            return
        patch: dict = {"quiet_enabled": enabled}
        if enabled and time_range.strip():
            rng = alert_logic.parse_quiet_range(time_range)
            if rng is None:
                yield event.plain_result(
                    "时段格式应为 HH:MM-HH:MM，例如 23:00-08:00，且起止不能相同。"
                )
                return
            patch["quiet_start"], patch["quiet_end"] = rng
        try:
            settings = await self._update_notify(session_id, patch)
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        if enabled:
            yield event.plain_result(
                f"已开启免打扰：{settings['quiet_start']}-{settings['quiet_end']} "
                "期间的提醒会在结束时合并为一条汇总发送。"
            )
        else:
            pending = session_id in (self.data.get("pending_digest") or {})
            tail = "\n已暂存的提醒会在下次检查时发送。" if pending else ""
            yield event.plain_result(f"已关闭免打扰。{tail}")

    @filter.command("icbc_vol")
    async def volatility_cmd(self, event: AstrMessageEvent, switch: str = ""):
        """波动提醒开关与状态。用法: /icbc_vol on、/icbc_vol off，或 /icbc_vol 查看状态"""
        session_id = event.unified_msg_origin
        if not session_id:
            yield event.plain_result("无法识别当前会话。")
            return
        if switch.strip():
            enabled = self._parse_switch(switch)
            if enabled is None:
                yield event.plain_result(
                    "用法: /icbc_vol on、/icbc_vol off 或 /icbc_vol"
                )
                return
            try:
                await self._update_notify(session_id, {"volatility": enabled})
            except ValueError as e:
                yield event.plain_result(str(e))
                return
            if not enabled:
                yield event.plain_result("已关闭波动提醒。")
                return
            has_targets = (self.data.get("monitors") or {}).get(session_id) or (
                self.data.get("chart_monitors") or {}
            ).get(session_id)
            tail = (
                ""
                if has_targets
                else "\n当前会话还没有监控规则或曲线追踪，添加后才会生效。"
            )
            yield event.plain_result(
                "已开启波动提醒：对本会话监控和追踪的币种生效。" + tail
            )
            return

        yield event.plain_result(await self._volatility_report(session_id))

    async def _volatility_report(self, session_id: str) -> str:
        settings = self._notify_for(session_id)
        params = self._alert_params()
        lines = [
            f"波动提醒：{'已开启' if settings['volatility'] else '未开启'}",
            f"{params['window_minutes']} 分钟内涨跌 ≥{params['trigger_pct']:g}% 时每 "
            f"{params['fast_interval_minutes']} 分钟检查，最长 "
            f"{params['max_fast_minutes']} 分钟，结束后冷却 "
            f"{params['cooldown_minutes']} 分钟；转折幅度 {params['reversal_pct']:g}%",
        ]

        names = self._session_currencies(session_id)
        if not names:
            lines.append("当前会话没有可用的监控或追踪币种。")
            return "\n".join(lines)

        for name in names:
            vstate = alert_logic.normalize_volatility_state(self._volatility_state_for(name))
            types = {
                rule.get("type", "sell")
                for rule in self.data["monitors"].get(session_id, [])
                if self._canonical_currency(rule.get("currency")) == name
            } or {"sell", "buy"}
            if vstate.get("mode") == "fast":
                mode = f"加速中（{alert_logic.short_time(vstate.get('since'))} 起）"
            else:
                mode = "常规"
            change_label = alert_logic.PRICE_TYPE_NAMES.get(
                vstate.get("change_type"), "购汇价"
            )
            parts = [
                f"【{name}】{mode}",
                f"{params['window_minutes']} 分钟 {change_label} "
                f"{alert_logic.fmt_pct(float(vstate.get('change_pct') or 0))}",
            ]
            for ptype in ("sell", "buy"):
                if ptype not in types:
                    continue
                track = vstate.get(ptype) or {}
                label = alert_logic.PRICE_TYPE_NAMES[ptype]
                if track.get("dir") == "up":
                    parts.append(
                        f"{label}上涨中，高点 {alert_logic.fmt_price(track['ext'])}"
                    )
                elif track.get("dir") == "down":
                    parts.append(
                        f"{label}下跌中，低点 {alert_logic.fmt_price(track['ext'])}"
                    )
                turn = track.get("last_turn")
                if turn:
                    verb = "见顶回落" if turn["dir"] == "down" else "见底回升"
                    parts.append(
                        f"最近转折 {alert_logic.short_time(turn['time'])} {label}{verb}"
                    )
            lines.append("\n".join(parts))
        return "\n\n".join([lines[0] + "\n" + lines[1]] + lines[2:])

    @filter.command("icbc_param")
    async def param_cmd(self, event: AstrMessageEvent, name: str = "", value: str = ""):
        """查看或修改防刷屏与波动参数。用法: /icbc_param 或 /icbc_param 触发 0.3"""
        params = self._alert_params()
        if not name.strip():
            lines = ["当前参数（/icbc_param 名称 数值 修改）："]
            for key, spec in alert_logic.ALERT_PARAM_SPECS.items():
                lines.append(
                    f"{spec[4]}：{params[key]:g} {spec[5]}（{spec[1]:g}~{spec[2]:g}）"
                )
            yield event.plain_result("\n".join(lines))
            return

        if not _is_admin(event):
            yield event.plain_result("仅管理员可修改全局设置。")
            return
        key = alert_logic.PARAM_ALIASES.get(name.strip(), name.strip())
        if key not in alert_logic.ALERT_PARAM_SPECS:
            names = "、".join(alert_logic.PARAM_ALIASES)
            yield event.plain_result(f"未知参数：{name}。可用参数：{names}")
            return
        if not value.strip():
            yield event.plain_result(f"用法: /icbc_param {name} 数值")
            return
        try:
            merged = alert_logic.validate_params_patch(params, {key: value.strip()})
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        if not await self._save_settings({"alert_params": merged}):
            yield event.plain_result("全局参数保存失败。")
            return
        spec = alert_logic.ALERT_PARAM_SPECS[key]
        yield event.plain_result(f"已将{spec[4]}设为 {merged[key]:g} {spec[5]}。")

    async def _collect_chart_data(self, rates: list):
        """采集追踪币种的历史数据，保留最近7个工作日（约9自然天）的数据。"""
        now = datetime.now()

        chart_monitors = self.data.get("chart_monitors", {})
        # 汇总所有会话中追踪的币种（去重）
        all_currencies = set()
        for currencies in chart_monitors.values():
            all_currencies.update(currencies)

        chart_data = self.data.get("chart_data", {})
        now_str = now.strftime("%Y-%m-%d %H:%M")

        # 采集新数据
        for cur_name in all_currencies:
            target_rate = self._find_rate_by_currency(rates, cur_name)
            if not target_rate:
                continue

            try:
                buy_price = float(target_rate.get("foreignBuy", 0))
                sell_price = float(target_rate.get("foreignSell", 0))
            except (ValueError, TypeError, OverflowError):
                continue
            if not all(math.isfinite(p) and p > 0 for p in (buy_price, sell_price)):
                continue

            record = {
                "time": now_str,
                "buy": buy_price,
                "sell": sell_price,
            }

            chart_data.setdefault(cur_name, []).append(record)

        # 清理超期数据：遍历 chart_data 所有 key（而非仅 all_currencies），
        # 避免已取消追踪的币种数据残留导致存储泄漏
        cutoff = (now - timedelta(days=9)).strftime("%Y-%m-%d %H:%M")
        stale_keys = []
        for cur_name in list(chart_data.keys()):
            chart_data[cur_name] = [
                r for r in chart_data[cur_name] if r.get("time", "") >= cutoff
            ]
            # 如果清理后为空且已不在追踪列表中，则直接删除该 key
            if not chart_data[cur_name] and cur_name not in all_currencies:
                stale_keys.append(cur_name)
        for key in stale_keys:
            del chart_data[key]

        self.data["chart_data"] = chart_data
        await self.save_data()

    async def _update_price_extremes(self, rates: list):
        """更新监控币种的最高最低价，仅针对已添加监控规则的币种"""
        monitors = self.data.get("monitors", {})
        if not monitors:
            return

        # 汇总所有监控的币种
        monitored_currencies = set()
        for rules in monitors.values():
            for rule in rules:
                monitored_currencies.add(rule["currency"])

        if not monitored_currencies:
            return

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        price_extremes = self.data.get("price_extremes", {})

        for cur_name in monitored_currencies:
            target_rate = self._find_rate_by_currency(rates, cur_name)
            if not target_rate:
                continue

            try:
                buy_price = float(target_rate.get("foreignBuy", 0))
                sell_price = float(target_rate.get("foreignSell", 0))
            except (ValueError, TypeError, OverflowError):
                continue
            if not all(math.isfinite(p) for p in (buy_price, sell_price)):
                continue

            if cur_name not in price_extremes:
                price_extremes[cur_name] = {}

            # 更新结汇价(foreignBuy)最高最低
            if buy_price > 0:
                if (
                    "buy_high" not in price_extremes[cur_name]
                    or buy_price > price_extremes[cur_name]["buy_high"]["price"]
                ):
                    price_extremes[cur_name]["buy_high"] = {
                        "price": buy_price,
                        "time": now_str,
                    }
                if (
                    "buy_low" not in price_extremes[cur_name]
                    or buy_price < price_extremes[cur_name]["buy_low"]["price"]
                ):
                    price_extremes[cur_name]["buy_low"] = {
                        "price": buy_price,
                        "time": now_str,
                    }

            # 更新购汇价(foreignSell)最高最低
            if sell_price > 0:
                if (
                    "sell_high" not in price_extremes[cur_name]
                    or sell_price > price_extremes[cur_name]["sell_high"]["price"]
                ):
                    price_extremes[cur_name]["sell_high"] = {
                        "price": sell_price,
                        "time": now_str,
                    }
                if (
                    "sell_low" not in price_extremes[cur_name]
                    or sell_price < price_extremes[cur_name]["sell_low"]["price"]
                ):
                    price_extremes[cur_name]["sell_low"] = {
                        "price": sell_price,
                        "time": now_str,
                    }

        self.data["price_extremes"] = price_extremes
        await self.save_data()

    def _chart_cron_for(self, session_id: str) -> str:
        """返回某个会话实际生效的走势图推送 cron。

        优先使用该会话单独设置的值，没有设置或值非法时回退到全局默认。

        Args:
            session_id: 会话标识（UMO）。

        Returns:
            合法的 cron 表达式。
        """
        default_cron = self.data.get("chart_cron", "0 12 * * 1-5")
        if not croniter.croniter.is_valid(default_cron):
            default_cron = "0 12 * * 1-5"

        per_session = (self.data.get("chart_cron_by_session") or {}).get(session_id)
        if isinstance(per_session, str) and croniter.croniter.is_valid(per_session):
            return per_session
        return default_cron

    def _chart_next_time(self, session_id: str, now: datetime) -> datetime:
        """返回并缓存会话下一次触发时间，直到该计划被执行或 cron 改变。"""
        cron_expr = self._chart_cron_for(session_id)
        cached = self._chart_next_times.get(session_id)
        if cached is not None and cached[0] == cron_expr:
            return cached[1]
        next_time = croniter.croniter(cron_expr, now).get_next(datetime)
        self._chart_next_times[session_id] = (cron_expr, next_time)
        return next_time

    def _advance_chart_schedule(self, session_ids, now: datetime):
        """发送完成后为会话计算下一次未来触发时间。"""
        for session_id in session_ids:
            cron_expr = self._chart_cron_for(session_id)
            try:
                next_time = croniter.croniter(cron_expr, now).get_next(datetime)
            except Exception as e:  # noqa: BLE001 - 单个会话配置异常不应中断调度
                logger.warning(f"会话 {session_id} 的推送计划无效: {e}")
                self._chart_next_times.pop(session_id, None)
                continue
            self._chart_next_times[session_id] = (cron_expr, next_time)

    async def _auto_send_charts(self, session_ids=None):
        """向开启了自动推送的会话发送追踪币种的走势图。

        Args:
            session_ids: 只推送给这些会话；为 None 时推送给所有已开启的会话。
        """
        chart_auto_send = self.data.get("chart_auto_send", {})
        chart_monitors = self.data.get("chart_monitors", {})
        chart_data = self.data.get("chart_data", {})

        targets = session_ids if session_ids is not None else list(chart_auto_send)
        for session_id in targets:
            if not chart_auto_send.get(session_id):
                continue

            tracked = chart_monitors.get(session_id, [])
            if not tracked:
                continue

            for currency in tracked:
                records = chart_data.get(currency, [])
                if not records:
                    continue

                chart_path = await asyncio.to_thread(
                    ExchangeRateChartGenerator.generate, currency, records
                )
                if not chart_path:
                    continue

                try:
                    await self.context.send_message(
                        session_id,
                        MessageChain(chain=[Image.fromFileSystem(chart_path)]),
                    )
                    logger.info(f"自动推送 {currency} 走势图给 {session_id}")
                except Exception as e:
                    logger.error(f"自动推送走势图失败 ({session_id}, {currency}): {e}")
                finally:
                    # 挂起异步延迟清理任务，取代立即删除
                    asyncio.create_task(self._delayed_remove_file(chart_path))

    @filter.command("icbc_help")
    async def help_cmd(self, event: AstrMessageEvent):
        """获取工商银行汇率监控插件的使用帮助。用法: /icbc_help"""
        help_text = (
            "工商银行汇率监控插件使用说明：\n"
            "/icbc [币种名称]：实时查询汇率。\n"
            "/icbc_add_buy [币种] [高于/低于] [数值]：添加/更新购汇价监控规则。\n"
            "/icbc_add_sell [币种] [高于/低于] [数值]：添加/更新结汇价监控规则。\n"
            "/icbc_del_buy [币种]：删除特定币种的购汇价监控规则。\n"
            "/icbc_del_sell [币种]：删除特定币种的结汇价监控规则。\n"
            "/icbc_list：查看当前监控规则和曲线追踪。\n\n"
            "※ 汇率曲线追踪：\n"
            "/icbc_chart_add [币种]：添加汇率曲线追踪。\n"
            "/icbc_chart_del [币种]：删除汇率曲线追踪。\n"
            "/icbc_chart [币种]：查看汇率走势折线图。\n"
            "/icbc_chart_auto [on/off]：开启/关闭定时推送走势图。\n"
            "/icbc_chart_cron [cron表达式]：设置走势图推送频率（默认工作日中午12点）。\n\n"
            "※ 提醒设置（按会话生效）：\n"
            "/icbc_set [快捷操作]：交互式提醒设置菜单，回复序号即可修改，内置 安静 / 默认 / 高频 "
            "三档预设；也支持 /icbc_set 高频、/icbc_set 2 4 一步直达，或直接自然语言对话修改。\n"
            "/icbc_antispam [on/off]：防刷屏，越线只提醒一次，继续创新低/新高再提醒（默认开启）。\n"
            "/icbc_repeat [小时]：持续越线时的重复提醒间隔，0 为关闭（默认关闭）。\n"
            "/icbc_quiet [on/off] [23:00-08:00]：免打扰，期间的提醒在结束时合并汇总。\n"
            "/icbc_vol [on/off]：波动提醒，大幅波动时临时加快检查并提醒转折；不带参数查看状态。\n"
            "/icbc_param [名称] [数值]：查看或修改防刷屏与波动参数（全局）。\n\n"
            "※ 其他设置：\n"
            "/icbc_cron [cron表达式]：自定义后台监控刷新频率。\n"
            "/icbc_help：查看此帮助信息。\n"
            "开启大模型工具调用后，也可直接用自然语言查汇率、增删监控规则、管理曲线追踪、发走势图及修改提醒与频率设置。\n\n"
            "※ Cron 表达式简易教程：\n"
            "建议：后台轮询间隔尽量设置在 60 分钟或更长，防止过于频繁请求导致数据获取失败。\n"
            "格式: 分 时 日 月 周\n"
            "举例:\n"
            "0 * * * *        (每小时的第0分执行一次，约每60分钟)\n"
            "*/30 * * * *     (每30分钟执行一次)\n"
            "0 8 * * *        (每天早上8点执行)\n"
            "0 9,13,18 * * *  (每天9、13、18点执行)\n"
            "0 12 * * 1-5     (工作日中午12点执行)"
        )
        yield event.plain_result(help_text)

    # 监控类型 -> (价格字段, 中文名) 的映射
    _PRICE_TYPE_MAP = {
        "buy": ("foreignBuy", "结汇价"),
        "sell": ("foreignSell", "购汇价"),
    }

    # ========== 提醒设置、防刷屏、免打扰与波动加速 ==========

    def _notify_for(self, session_id: str) -> dict:
        """返回会话实际生效的提醒设置（未设置的字段取默认值）。"""
        return alert_logic.effective_notify(
            (self.data.get("notify_settings") or {}).get(session_id)
        )

    def _alert_params(self) -> dict:
        return alert_logic.effective_params(self.data.get("alert_params"))

    async def _update_notify(self, session_id: str, patch: dict) -> dict:
        """校验并保存会话提醒设置的局部更新，返回更新后的生效值。"""
        clean = alert_logic.validate_notify_patch(patch, self._notify_for(session_id))
        store = self.data["notify_settings"]
        merged = {**store.get(session_id, {}), **clean}
        if not await self._save_settings(
            {"notify_settings": {**store, session_id: merged}}
        ):
            raise ValueError("提醒设置保存失败。")
        return alert_logic.effective_notify(merged)

    def _currency_interest(self, rates: list) -> dict[str, dict[str, set]]:
        """汇总各币种（标准中文名）被哪些会话关注，以及关注的价格类型。

        只有曲线追踪、没有阈值规则的会话，价格类型集合为空，表示两种都关注。
        """
        interest: dict[str, dict[str, set]] = {}
        for session_id, rules in (self.data.get("monitors") or {}).items():
            for rule in rules or []:
                currency = rule.get("currency") or ""
                rate = (
                    self._find_rate_by_currency(rates, currency) if currency else None
                )
                if not rate or not rate.get("currencyCHName"):
                    continue
                interest.setdefault(rate["currencyCHName"], {}).setdefault(
                    session_id, set()
                ).add(rule.get("type", "sell"))
        for session_id, names in (self.data.get("chart_monitors") or {}).items():
            for currency in names or []:
                rate = (
                    self._find_rate_by_currency(rates, currency) if currency else None
                )
                if not rate or not rate.get("currencyCHName"):
                    continue
                interest.setdefault(rate["currencyCHName"], {}).setdefault(
                    session_id, set()
                )
        return interest

    def _any_fast(self, rates: list) -> bool:
        # 缺报价时保留加速状态，但不能因此无限高频请求。
        available = {rate.get("currencyCHName") for rate in rates}
        return any(
            name in available and isinstance(item, dict) and item.get("mode") == "fast"
            for name, item in (self.data.get("volatility_state") or {}).items()
        )

    def _digest_for(self, session_id: str, settings: dict, now: datetime) -> dict:
        digests = self.data.setdefault("pending_digest", {})
        if session_id not in digests:
            digests[session_id] = alert_logic.new_digest(settings, now)
        return digests[session_id]

    async def _check_and_notify_monitors(
        self, rates: list, now: datetime, outbox: dict[str, list[str | _PendingRule]]
    ):
        """检查阈值规则；需要提醒的消息放入 outbox，免打扰期间写入汇总。"""
        monitors = self.data.get("monitors", {})
        if not monitors:
            return

        params = self._alert_params()
        digests = self.data.setdefault("pending_digest", {})
        is_changed = False
        for session_id, rules in monitors.items():
            settings = self._notify_for(session_id)
            quiet = alert_logic.quiet_active(settings, now)
            for rule in rules:
                price_type = rule.get("type", "sell")
                target_rate = self._find_rate_by_currency(rates, rule["currency"])
                if not target_rate:
                    continue

                # 使用映射获取价格字段和中文名
                field_key, type_name = self._PRICE_TYPE_MAP.get(
                    price_type, ("foreignSell", "购汇价")
                )
                try:
                    price = float(target_rate.get(field_key, 0))
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(price) or price <= 0:
                    continue

                base = rule.get("notified_price")
                candidate = rule.copy()
                kind = alert_logic.evaluate_rule(
                    candidate,
                    price,
                    now,
                    settings["anti_spam"],
                    settings["repeat_hours"],
                    params,
                )
                if (quiet or not kind) and candidate != rule:
                    rule.clear()
                    rule.update(candidate)
                    is_changed = True

                name = target_rate.get("currencyCHName") or rule["currency"]
                if quiet:
                    # 免打扰期间：有新提醒时建立汇总条目，之后每次检查更新期间极值
                    if rule.get("threshold") is None:
                        continue
                    key = alert_logic.digest_rule_key(
                        rule["currency"], price_type, rule["condition"], rule["threshold"]
                    )
                    if kind:
                        digest = self._digest_for(session_id, settings, now)
                    else:
                        digest = digests.get(session_id)
                    if digest is not None and alert_logic.digest_update_rule(
                        digest,
                        key,
                        {
                            "currency": name,
                            "type": price_type,
                            "condition": rule["condition"],
                            "threshold": rule["threshold"],
                        },
                        price,
                        now,
                        create=bool(kind),
                    ):
                        is_changed = True
                elif kind:
                    text = alert_logic.format_rule_message(
                        kind, name, type_name, candidate, price, base
                    )
                    outbox.setdefault(session_id, []).append(
                        _PendingRule(text, rule, rule.copy(), candidate)
                    )

        # 所有规则遍历完毕后统一保存一次
        if is_changed:
            await self.save_data()

    async def _process_volatility(
        self, rates: list, now: datetime, outbox: dict[str, list[str | _PendingRule]]
    ):
        """记录近期明细、计算窗口涨跌幅、切换加速模式并识别转折。"""
        params = self._alert_params()
        interest = self._currency_interest(rates)
        ticks_all = self.data.setdefault("recent_ticks", {})
        vstates = self.data.setdefault("volatility_state", {})

        changed = False
        for name, sessions in interest.items():
            rate = self._find_rate_by_currency(rates, name)
            if not rate:
                continue
            try:
                buy = float(rate.get("foreignBuy", 0))
                sell = float(rate.get("foreignSell", 0))
            except (TypeError, ValueError, OverflowError):
                continue
            if not all(math.isfinite(p) and p > 0 for p in (buy, sell)):
                continue

            publish = (
                f"{rate.get('publishDate', '')} {rate.get('publishTime', '')}"
            ).strip()
            ticks = ticks_all.setdefault(name, [])
            # 牌价未重新发布时不追加明细，也不参与转折判断
            previous_count = len(ticks)
            appended = alert_logic.append_tick(ticks, now, buy, sell, publish)

            vstate = vstates.get(name)
            if not isinstance(vstate, dict):
                vstate = vstates[name] = {}
            previous = vstate.copy()
            vstate.update(alert_logic.normalize_volatility_state(previous))

            pct_buy, pct_sell = alert_logic.window_change(
                ticks, now, params["window_minutes"]
            )
            change_type, change = (
                ("buy", pct_buy) if abs(pct_buy) > abs(pct_sell) else ("sell", pct_sell)
            )
            vstate["change_pct"] = round(change, 4)
            vstate["change_type"] = change_type

            subscribers = {
                sid: types
                for sid, types in sessions.items()
                if self._notify_for(sid)["volatility"]
            }
            was_fast = vstate.get("mode") == "fast"
            event = alert_logic.update_mode(
                vstate, abs(change), now, params, bool(subscribers)
            )

            turns = {}
            if event == "enter":
                vstate.update(buy={}, sell={})
            if appended and (was_fast or vstate["mode"] == "fast"):
                for ptype, price in (("buy", buy), ("sell", sell)):
                    turn = alert_logic.update_zigzag(
                        vstate.setdefault(ptype, {}),
                        price,
                        now,
                        params["reversal_pct"],
                    )
                    if turn:
                        turns[ptype] = turn

            if appended or previous_count != len(ticks) or previous != vstate:
                changed = True
            if not event and not turns:
                continue

            type_label = alert_logic.PRICE_TYPE_NAMES[change_type]
            for session_id, types in subscribers.items():
                lines = []
                if event == "enter":
                    lines.append(
                        f"波动提醒: {name} {params['window_minutes']} 分钟内{type_label} "
                        f"{alert_logic.fmt_pct(change)}，检查频率提高到每 "
                        f"{params['fast_interval_minutes']} 分钟（最长 "
                        f"{params['max_fast_minutes']} 分钟）"
                    )
                elif event == "exit":
                    lines.append(f"波动提醒: {name} 波动趋缓，恢复常规检查频率")
                elif event == "timeout":
                    lines.append(
                        f"波动提醒: {name} 加速已满 {params['max_fast_minutes']} 分钟，"
                        f"恢复常规检查频率"
                    )
                if turns:
                    for ptype in ("sell", "buy"):
                        if ptype in turns and (not types or ptype in types):
                            lines.append(
                                alert_logic.format_turn(
                                    name,
                                    alert_logic.PRICE_TYPE_NAMES[ptype],
                                    turns[ptype],
                                )
                            )
                if not lines:
                    continue

                settings = self._notify_for(session_id)
                if alert_logic.quiet_active(settings, now):
                    digest = self._digest_for(session_id, settings, now)
                    for line in lines:
                        alert_logic.digest_add_event(
                            digest, now, line.split(": ", 1)[-1]
                        )
                else:
                    outbox.setdefault(session_id, []).extend(lines)

        # 当次缺报价不代表用户取消了关注。
        referenced = set(interest)
        for sid in set(self.data["monitors"]) | set(self.data["chart_monitors"]):
            referenced.update(self._session_currencies(sid))
        for store in (ticks_all, vstates):
            for name in store.keys() - referenced:
                if self._canonical_currency(name) not in referenced:
                    del store[name]
                    changed = True
        if changed:
            await self.save_data()

    async def _deliver_outbox(self, outbox: dict[str, list[str | _PendingRule]]):
        """发送本次检查产生的提醒；开启防刷屏的会话合并为一条消息。"""
        changed = False
        for session_id, messages in outbox.items():
            if not messages:
                continue
            batches = (
                [messages]
                if self._notify_for(session_id)["anti_spam"]
                else [[m] for m in messages]
            )
            for batch in batches:
                text = "\n\n".join(
                    m.text if isinstance(m, _PendingRule) else m for m in batch
                )
                try:
                    sent = await self.context.send_message(
                        session_id, MessageChain(chain=[Plain(text)])
                    )
                    if sent is False:
                        logger.error(f"未找到消息推送平台: {session_id}")
                        continue
                except Exception as e:
                    logger.error(f"消息推送失败: {e}")
                    continue
                for item in batch:
                    # 投递期间用户可能修改了阈值，不能覆盖新规则。
                    if isinstance(item, _PendingRule) and item.rule == item.before:
                        item.rule.update(item.after)
                        changed = True
        if changed:
            await self.save_data()

    def _price_lookup(self, rates: list):
        """返回 price_of(currency, type)，供汇总消息查询当前价。"""

        def price_of(currency, price_type):
            if not rates or not currency:
                return None
            rate = self._find_rate_by_currency(rates, currency)
            if not rate:
                return None
            field = self._PRICE_TYPE_MAP.get(price_type, ("foreignSell", ""))[0]
            try:
                value = float(rate.get(field, 0))
            except (TypeError, ValueError, OverflowError):
                return None
            return value if math.isfinite(value) and value > 0 else None

        return price_of

    async def _flush_digests(self, rates: list, now: datetime):
        """免打扰结束（或被关闭）后，把暂存的提醒合并成一条汇总发出。"""
        digests = self.data.get("pending_digest") or {}
        if not digests:
            return
        price_of = self._price_lookup(rates)
        changed = False
        for session_id in list(digests):
            if alert_logic.quiet_active(self._notify_for(session_id), now):
                continue
            digest = digests[session_id]
            try:
                if not alert_logic.digest_is_empty(digest):
                    text = alert_logic.format_digest(digest, price_of)
                    sent = await self.context.send_message(
                        session_id, MessageChain(chain=[Plain(text)])
                    )
                    if sent is False:
                        logger.error(f"未找到汇总推送平台: {session_id}")
                        continue
                del digests[session_id]
                changed = True
            except Exception as e:
                logger.error(f"免打扰汇总推送失败 ({session_id}): {e}")
        if changed:
            await self.save_data()

    def _next_digest_time(self, now: datetime) -> datetime | None:
        """最近一个有暂存提醒的会话结束免打扰的时间。"""
        times = []
        for session_id in self.data.get("pending_digest") or {}:
            settings = self._notify_for(session_id)
            if not alert_logic.quiet_active(settings, now):
                continue
            end = alert_logic.next_quiet_end(now, settings["quiet_end"])
            if end:
                times.append(end)
        return min(times) if times else None

    async def monitor_loop(self):
        # 下一次 cron 定时检查的时间；None 表示下一轮按定时检查处理
        next_cron: datetime | None = None
        while True:
            try:
                now = datetime.now()
                # 到达 cron 时间为定时检查，其余为加速检查或汇总检查
                is_cron_tick = next_cron is None or now >= next_cron - timedelta(
                    seconds=1
                )
                rates = await self.fetch_exchange_rates()

                if rates:
                    outbox: dict[str, list[str | _PendingRule]] = {}
                    # 走势图数据只在定时检查时采集，加速期间的数据不影响曲线
                    if is_cron_tick:
                        await self._collect_chart_data(rates)
                    # 更新监控币种的最高最低价
                    await self._update_price_extremes(rates)
                    # 近期明细、加速模式与转折识别
                    await self._process_volatility(rates, now, outbox)
                    # 检查阈值
                    await self._check_and_notify_monitors(rates, now, outbox)
                    await self._deliver_outbox(outbox)
                await self._flush_digests(rates, now)

                # 无论 rates/monitors 是否为空，都必须执行休眠
                cron_expr = self.data.get("cron", "*/30 * * * *")
                if not croniter.croniter.is_valid(cron_expr):
                    cron_expr = "*/30 * * * *"

                now = datetime.now()
                if is_cron_tick or next_cron is None or next_cron <= now:
                    next_cron = croniter.croniter(cron_expr, now).get_next(datetime)
                wake_at = next_cron
                # 获取失败时不按加速间隔重试，避免接口异常时请求更密集
                if rates and self._any_fast(rates):
                    fast_at = now + timedelta(
                        minutes=self._alert_params()["fast_interval_minutes"]
                    )
                    wake_at = min(wake_at, fast_at)
                digest_at = self._next_digest_time(now)
                if digest_at:
                    # 多留 2 秒，避免提前几毫秒醒来时仍处于免打扰而多请求一次
                    wake_at = min(wake_at, digest_at + timedelta(seconds=2))

                sleep_seconds = max((wake_at - now).total_seconds(), 1)
                try:
                    await asyncio.wait_for(
                        self._monitor_wakeup.wait(), timeout=sleep_seconds
                    )
                    self._monitor_wakeup.clear()
                    # 配置变更后立即按完整流程检查一次
                    next_cron = None
                except asyncio.TimeoutError:
                    pass

            except asyncio.CancelledError:
                break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.error(f"汇率监控后台任务网络异常: {e}")
                await asyncio.sleep(60)
            except Exception as e:
                logger.error(f"汇率监控后台任务报错: {e}")
                # 退避补偿：防止异常发生在 sleep 之前导致死循环炸 CPU
                await asyncio.sleep(60)

    async def chart_push_loop(self):
        """独立的图表推送后台任务。

        每个会话可以使用各自的 cron：先算出所有待推送会话的下一个触发时刻，
        取最近的那个作为休眠时长；到点后只推送给同一时刻到期的会话。
        """
        while True:
            try:
                now = datetime.now()
                pending: list[tuple[datetime, str]] = []
                active_sessions = set()
                for session_id, enabled in (
                    self.data.get("chart_auto_send") or {}
                ).items():
                    if not enabled:
                        continue
                    if not (self.data.get("chart_monitors") or {}).get(session_id):
                        continue
                    active_sessions.add(session_id)
                    try:
                        next_time = self._chart_next_time(session_id, now)
                    except Exception as e:  # noqa: BLE001 - 单个会话配置异常不应中断调度
                        logger.warning(f"会话 {session_id} 的推送计划无效: {e}")
                        continue
                    pending.append((next_time, session_id))

                # 关闭自动推送或移除最后一个追踪币种后，丢弃旧计划，
                # 重新开启时从当前时间计算下一次触发点。
                for session_id in set(self._chart_next_times) - active_sessions:
                    self._chart_next_times.pop(session_id, None)

                if not pending:
                    # 没有需要推送的会话：等唤醒或定期复查，以便及时接上新增的会话
                    try:
                        await asyncio.wait_for(self._chart_wakeup.wait(), timeout=60)
                        self._chart_wakeup.clear()
                    except asyncio.TimeoutError:
                        pass
                    continue

                next_time, _ = min(pending, key=lambda item: item[0])
                sleep_seconds = (next_time - now).total_seconds()
                if sleep_seconds > 0:
                    try:
                        await asyncio.wait_for(
                            self._chart_wakeup.wait(), timeout=sleep_seconds
                        )
                        self._chart_wakeup.clear()
                        # 被唤醒说明配置已变更，重新计算等待时间，
                        # 已缓存的计划会继续保留，除非 cron 已发生变化。
                        continue
                    except asyncio.TimeoutError:
                        pass

                # 超时后使用缓存的触发时间，收集所有已经到期的会话，
                # 不能用当前时间重新调用 croniter，否则会跳过本次推送。
                due_now = datetime.now()
                due = [sid for fire_at, sid in pending if fire_at <= due_now]
                if due:
                    await self._auto_send_charts(due)
                    self._advance_chart_schedule(due, datetime.now())

            except asyncio.CancelledError:
                break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.error(f"图表推送后台任务网络异常: {e}")
                await asyncio.sleep(60)
            except Exception as e:
                logger.error(f"图表推送后台任务报错: {e}")
                # 退避补偿：防止异常发生在 sleep 之前导致死循环炸 CPU
                await asyncio.sleep(60)

    # ========== Dashboard 插件 WebUI 接口 ==========

    async def page_get_state(self):
        """返回控制台首屏所需的全部配置与统计。"""
        monitors = self.data.get("monitors", {})
        chart_monitors = self.data.get("chart_monitors", {})
        chart_auto_send = self.data.get("chart_auto_send", {})
        chart_data = self.data.get("chart_data", {})
        # 只保留形如 platform:MessageType:id 且确实有内容的键，
        # 避免历史遗留的裸会话 ID（如纯数字）混进下拉与默认选中项
        sessions = sorted(
            umo
            for umo in set(monitors)
            | set(chart_monitors)
            | set(self.data["notify_settings"])
            if isinstance(umo, str)
            and len(umo.strip().split(":", 2)) == 3
            and all(umo.strip().split(":", 2))
            and (
                monitors.get(umo)
                or chart_monitors.get(umo)
                or umo in self.data["notify_settings"]
            )
        )
        return json_response(
            {
                "cron": self.data.get("cron", "*/30 * * * *"),
                "chart_cron": self.data.get("chart_cron", "0 12 * * 1-5"),
                "chart_cron_by_session": self.data.get("chart_cron_by_session", {}),
                "sessions": sessions,
                "monitors": monitors,
                "chart_monitors": chart_monitors,
                "chart_auto_send": chart_auto_send,
                "chart_points": {
                    name: len(items) for name, items in chart_data.items()
                },
                "price_extremes": self.data.get("price_extremes", {}),
                **self._alert_state(sessions),
            }
        )

    def _alert_state(self, sessions: list[str]) -> dict:
        """提醒设置页所需的数据：会话开关、全局参数与各币种波动状态。"""
        now = datetime.now()
        stored = self.data.get("notify_settings") or {}
        targets = sorted(set(sessions) | {k for k in stored if isinstance(k, str)})
        notify = {sid: self._notify_for(sid) for sid in targets}
        specs = {
            key: {
                "min": spec[1],
                "max": spec[2],
                "integer": spec[3],
                "label": spec[4],
                "unit": spec[5],
            }
            for key, spec in alert_logic.ALERT_PARAM_SPECS.items()
        }
        volatility = {
            name: {
                "mode": item.get("mode", "normal"),
                "since": item.get("since", ""),
                "change_pct": item.get("change_pct", 0),
                "change_type": item.get("change_type", "sell"),
            }
            for name, item in (self.data.get("volatility_state") or {}).items()
            if isinstance(item, dict)
        }
        digests = self.data.get("pending_digest") or {}
        return {
            "notify_settings": notify,
            "notify_defaults": dict(alert_logic.DEFAULT_NOTIFY_SETTINGS),
            "alert_params": self._alert_params(),
            "alert_param_specs": specs,
            "volatility_state": volatility,
            "quiet_active": {
                sid: alert_logic.quiet_active(value, now)
                for sid, value in notify.items()
            },
            "pending_digest": {
                sid: self._pending_digest_count(sid)
                for sid, item in digests.items()
                if isinstance(item, dict)
            },
        }

    async def _get_umo_display_names(self) -> dict[str, str]:
        """返回插件记录的会话与 AstrBot UMO 别名，名称可能为空字符串。

        复用 AstrBot 4.28+ 的 `umo_aliases` 表：通过 `/name` 指令设置或自动
        记录的别名会覆盖插件自己记下的名称；旧版本没有该表时直接跳过。
        """
        names: dict[str, str] = {}
        for umo, name in (self.data.get("known_sessions") or {}).items():
            if isinstance(umo, str) and umo:
                names[umo] = name.strip() if isinstance(name, str) else ""

        try:
            from astrbot.core.umo_alias import serialize_umo_alias

            aliases = await self.context.get_db().get_umo_aliases()
        except Exception:  # noqa: BLE001 - 旧版本或数据库不可用时不影响主流程
            return names

        for alias in aliases or []:
            umo = getattr(alias, "umo", "")
            if not isinstance(umo, str) or not umo:
                continue
            display = serialize_umo_alias(alias, umo).get("display_name", "").strip()
            if display and display != umo:
                names[umo] = display
        return names

    async def page_get_umo_options(self):
        """返回数据文件中真正配置过内容的会话标识（UMO）。

        统计有监控规则、曲线追踪或提醒设置的会话，无配置与格式非法的键
        （例如缺少冒号的纯用户 ID）会被忽略，保证下拉里只出现有用的会话。
        """
        monitors = self.data.get("monitors") or {}
        chart_monitors = self.data.get("chart_monitors") or {}
        chart_auto_send = self.data.get("chart_auto_send") or {}
        display_names = await self._get_umo_display_names()

        sessions = []
        for umo in dict.fromkeys(
            [*monitors, *chart_monitors, *self.data["notify_settings"]]
        ):
            if not isinstance(umo, str):
                continue
            parts = umo.strip().split(":", 2)
            if len(parts) != 3 or not all(parts):
                continue

            rules = monitors.get(umo) or []
            charts = chart_monitors.get(umo) or []
            if not rules and not charts and umo not in self.data["notify_settings"]:
                continue

            sessions.append(
                {
                    "umo": umo,
                    "name": display_names.get(umo, ""),
                    "platform_id": parts[0],
                    "message_type": parts[1],
                    "session_id": parts[2],
                    "rule_count": len(rules),
                    "chart_count": len(charts),
                    "auto_send": bool(chart_auto_send.get(umo)),
                }
            )

        sessions.sort(key=lambda item: (item["platform_id"], item["session_id"]))
        return json_response({"sessions": sessions})

    async def page_get_platform_targets(self):
        """列出可用于新建监控的机器人实例及其群组/好友。

        数据来自四处并合并去重：
        1. 平台适配器实时返回的群列表与好友列表；
        2. 插件记录过消息的会话与 AstrBot 的 UMO 别名；
        3. AstrBot 历史会话中实际出现过的会话；
        4. 已配置过规则或追踪的会话。
        """
        registry: dict[str, dict] = {}

        def entry_for(platform_id: str, display: str = "") -> dict:
            """取得（或创建）某个机器人实例的登记项。"""
            item = registry.get(platform_id)
            if item is None:
                item = {
                    "platform_id": platform_id,
                    "display": display or platform_id,
                    "targets": {},
                    "can_query": False,
                    "errors": [],
                }
                registry[platform_id] = item
            elif display and item["display"] == item["platform_id"]:
                item["display"] = display
            return item

        def add_target(
            item: dict,
            umo: str,
            message_type: str,
            session_id: str,
            name: str = "",
        ) -> None:
            """登记一个可选会话，重名或重复时不产生第二条。"""
            target = item["targets"].get(umo)
            if target is None:
                item["targets"][umo] = {
                    "umo": umo,
                    "message_type": message_type,
                    "session_id": str(session_id),
                    "name": name,
                }
            elif name and not target["name"]:
                target["name"] = name

        # 1) 平台实例实时返回的群与好友
        for platform in getattr(self.context.platform_manager, "platform_insts", []):
            try:
                meta = platform.meta()
            except Exception:  # noqa: BLE001 - 单个适配器异常不应影响整体列表
                continue
            platform_id = getattr(meta, "id", "") or ""
            if not platform_id:
                continue
            display = (
                getattr(meta, "adapter_display_name", None)
                or getattr(meta, "name", "")
                or platform_id
            )
            item = entry_for(platform_id, display)

            get_client = getattr(platform, "get_client", None)
            if not callable(get_client):
                continue
            try:
                client = get_client()
            except Exception:  # noqa: BLE001
                continue
            call_action = getattr(client, "call_action", None)
            if not callable(call_action):
                if getattr(meta, "name", "") in (
                    "qq_official",
                    "qq_official_webhook",
                ):
                    item["errors"].append(
                        "QQ 官方机器人无法列出群聊/好友；请先在目标群 @机器人 "
                        "或私聊机器人发送一条消息，再点开此对话框"
                    )
                else:
                    item["errors"].append("该平台不支持主动调用接口")
                continue

            # OneBot 反向 WebSocket 在存在多个连接时，必须显式指定 self_id
            # 才能定位到具体的机器人账号（aiocqhttp 内部按 self_id 索引连接）。
            self_ids: list[str] = []
            clients_map = getattr(client, "_wsr_api_clients", None)
            if isinstance(clients_map, dict):
                self_ids = [str(key) for key in clients_map if str(key) != "*"]
            if self_ids:
                item["can_query"] = True
                routed = [{"self_id": self_id} for self_id in self_ids]
            else:
                # 无法枚举账号（例如 HTTP 上报或其它适配器）时，先不带 self_id 尝试
                routed = [{}]

            for action, message_type, id_key, name_keys in (
                ("get_group_list", "GroupMessage", "group_id", ("group_name",)),
                ("get_friend_list", "FriendMessage", "user_id", ("remark", "nickname")),
            ):
                entries: list = []
                last_error = ""
                for extra in routed:
                    try:
                        result = await call_action(action=action, **extra)
                    except Exception as e:  # noqa: BLE001 - 记录原因而非吞掉
                        last_error = f"{type(e).__name__}: {e}"
                        continue
                    item["can_query"] = True
                    if isinstance(result, list):
                        entries.extend(result)

                if not entries and last_error:
                    label = "群列表" if action == "get_group_list" else "好友列表"
                    item["errors"].append(f"获取{label}失败（{last_error}）")
                    continue

                for raw in entries:
                    if not isinstance(raw, dict):
                        continue
                    session_id = raw.get(id_key)
                    if session_id in (None, ""):
                        continue
                    name = ""
                    for key in name_keys:
                        value = raw.get(key)
                        if isinstance(value, str) and value.strip():
                            name = value.strip()
                            break
                    add_target(
                        item,
                        f"{platform_id}:{message_type}:{session_id}",
                        message_type,
                        session_id,
                        name,
                    )

        # 2) 插件记录过消息的会话与 AstrBot 的 UMO 别名。
        # QQ 官方机器人的会话 ID 是随机 openid，官方接口无法列出群聊，
        # 只能等用户先发一条消息，由插件把 UMO 记下来后在这里展示。
        for umo, name in (await self._get_umo_display_names()).items():
            parts = umo.strip().split(":", 2)
            if len(parts) != 3 or not all(parts):
                continue
            add_target(entry_for(parts[0]), umo.strip(), parts[1], parts[2], name)

        # 3) 历史会话中出现过的会话
        try:
            (
                conversations,
                _,
            ) = await self.context.conversation_manager.get_filtered_conversations(
                page=1,
                page_size=200,
                include_history=False,
                group_by_session=True,
            )
            for conv in conversations:
                umo = getattr(conv, "user_id", "")
                if not isinstance(umo, str):
                    continue
                parts = umo.strip().split(":", 2)
                if len(parts) != 3 or not all(parts):
                    continue
                title = getattr(conv, "title", None)
                add_target(
                    entry_for(parts[0]),
                    umo.strip(),
                    parts[1],
                    parts[2],
                    title.strip() if isinstance(title, str) else "",
                )
        except Exception as e:  # noqa: BLE001 - 数据库不可用不应阻塞页面
            logger.warning(f"读取历史会话失败: {e}")

        # 4) 已经配置过规则或追踪的会话
        for source in ("monitors", "chart_monitors"):
            for umo in self.data.get(source) or {}:
                if not isinstance(umo, str):
                    continue
                parts = umo.strip().split(":", 2)
                if len(parts) != 3 or not all(parts):
                    continue
                add_target(entry_for(parts[0]), umo.strip(), parts[1], parts[2])

        platforms = []
        for item in registry.values():
            targets = sorted(
                item["targets"].values(),
                key=lambda t: (t["message_type"], t["name"] or t["session_id"]),
            )
            if targets:
                # 已有可选对象时，仅把失败原因作为补充说明，不阻断选择
                unavailable = "；".join(item["errors"])
            elif item["errors"]:
                unavailable = "；".join(item["errors"])
            elif item["can_query"]:
                unavailable = "机器人未返回任何群组或好友"
            else:
                unavailable = "该机器人不支持列出群组或好友"
            platforms.append(
                {
                    "platform_id": item["platform_id"],
                    "display": item["display"],
                    "targets": targets,
                    "unavailable": unavailable,
                }
            )
        platforms.sort(key=lambda p: p["platform_id"])
        return json_response({"platforms": platforms})

    async def page_get_rates(self):
        """返回工商银行实时牌价原始列表。"""
        rates = await self.fetch_exchange_rates()
        if not rates:
            return error_response("暂时无法获取工商银行牌价，请稍后重试。")
        return json_response(
            {
                "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "rates": [
                    {
                        "name": item.get("currencyCHName", ""),
                        "code": item.get("currencyENName", ""),
                        "buy": item.get("foreignBuy", ""),
                        "sell": item.get("foreignSell", ""),
                        "cash_buy": item.get("cashBuy", ""),
                        "cash_sell": item.get("cashSell", ""),
                        "published": (
                            f"{item.get('publishDate', '')} "
                            f"{item.get('publishTime', '')}"
                        ).strip(),
                    }
                    for item in rates
                    if item.get("currencyENName")
                ],
            }
        )

    async def page_save_monitor(self):
        """新增或更新一条监控规则，返回最新的规则列表。"""
        payload = await request.json(default={})
        session_id = str(payload.get("session_id", "")).strip()
        currency = str(payload.get("currency", "")).strip()
        price_type = payload.get("type")
        condition = payload.get("condition")

        if not session_id:
            return error_response("请先选择或填写会话标识。")
        if not currency:
            return error_response("请填写币种名称。")
        if price_type not in self._PRICE_TYPE_MAP:
            return error_response("监控类型只能为结汇价或购汇价。")
        if condition not in ("高于", "低于"):
            return error_response("条件只能为高于或低于。")
        try:
            threshold = alert_logic.parse_positive_threshold(payload.get("threshold"))
        except ValueError as e:
            return error_response(str(e))

        rates = await self.fetch_exchange_rates()
        matched = self._find_rate_by_currency(rates, currency) if rates else None
        if not matched:
            return error_response(f"未找到币种「{currency}」的实时牌价，请核对名称。")

        # 统一使用工商银行返回的中文币种名，避免中英文混写产生重复规则
        currency = matched.get("currencyCHName") or currency

        # 以下修改之间没有 await，内存中的规则列表不会被并发打断
        session_rules = self.data.setdefault("monitors", {}).setdefault(session_id, [])
        for rule in session_rules:
            if (
                self._canonical_currency(rule["currency"]) == currency
                and rule["condition"] == condition
                and rule.get("type", "sell") == price_type
            ):
                rule["threshold"] = threshold
                rule["last_triggered"] = False
                rule.pop("notified_price", None)
                rule.pop("notified_at", None)
                action = "更新"
                break
        else:
            session_rules.append(
                {
                    "currency": currency,
                    "condition": condition,
                    "threshold": threshold,
                    "type": price_type,
                    "last_triggered": False,
                }
            )
            action = "添加"

        if not await self.save_data():
            return error_response("保存失败，改动仅在内存中生效。")
        logger.info(
            f"WebUI {action}监控规则: {session_id} {currency} {condition} {threshold}"
        )
        return json_response(
            {
                "action": action,
                "currency": currency,
                "monitors": self.data.get("monitors", {}),
            }
        )

    async def page_delete_monitor(self):
        """删除指定会话下的监控规则，返回删除后的规则列表。"""
        payload = await request.json(default={})
        session_id = str(payload.get("session_id", "")).strip()
        currency = str(payload.get("currency", "")).strip()
        price_type = payload.get("type")

        if not session_id or not currency:
            return error_response("缺少会话标识或币种名称。")

        session_rules = self.data.get("monitors", {}).get(session_id, [])
        condition = payload.get("condition")
        if condition not in ("高于", "低于"):
            return error_response("请指定要删除的监控条件。")
        currency = self._canonical_currency(currency)
        remaining = [
            rule
            for rule in session_rules
            if not (
                self._canonical_currency(rule["currency"]) == currency
                and rule.get("condition") == condition
                and rule.get("type", "sell") == price_type
            )
        ]
        if len(remaining) == len(session_rules):
            return error_response(f"未找到 {currency} 的对应监控规则。")

        self.data.setdefault("monitors", {})[session_id] = remaining
        if not await self.save_data():
            return error_response("保存失败，改动仅在内存中生效。")
        logger.info(f"WebUI 删除监控规则: {session_id} {currency}")
        return json_response({"monitors": self.data.get("monitors", {})})

    async def page_chart_add(self):
        """把币种加入曲线追踪列表。"""
        payload = await request.json(default={})
        session_id = str(payload.get("session_id", "")).strip()
        currency = str(payload.get("currency", "")).strip()

        if not session_id:
            return error_response("请先选择或填写会话标识。")
        if not currency:
            return error_response("请填写币种名称。")

        standard_name = await self._resolve_currency_name(currency)
        if not standard_name:
            # 牌价接口暂时不可用时，允许继续操作本地已有的币种，
            # 避免因外部接口故障导致无法管理已追踪的币种
            canonical = self._canonical_currency(currency)
            if canonical in self._local_known_currencies():
                standard_name = canonical
            else:
                return error_response(
                    f"未找到币种「{currency}」的实时牌价，请核对名称。"
                )

        session_charts = self.data.setdefault("chart_monitors", {}).setdefault(
            session_id, []
        )
        if any(
            self._canonical_currency(item) == standard_name for item in session_charts
        ):
            return error_response(f"{standard_name} 已在曲线追踪列表中。")

        session_charts.append(standard_name)
        if not await self.save_data():
            return error_response("保存失败，改动仅在内存中生效。")
        logger.info(f"WebUI 添加曲线追踪: {session_id} {standard_name}")
        return json_response({"chart_monitors": self.data.get("chart_monitors", {})})

    async def page_chart_delete(self):
        """把币种移出曲线追踪列表。"""
        payload = await request.json(default={})
        session_id = str(payload.get("session_id", "")).strip()
        currency = str(payload.get("currency", "")).strip()

        if not session_id or not currency:
            return error_response("缺少会话标识或币种名称。")

        session_charts = self.data.get("chart_monitors", {}).get(session_id, [])
        target = next(
            (
                item
                for item in session_charts
                if self._canonical_currency(item) == self._canonical_currency(currency)
            ),
            None,
        )
        if target is None:
            standard_name = await self._resolve_currency_name(currency)
            if standard_name in session_charts:
                target = standard_name
        if target is None:
            return error_response(f"未找到 {currency} 的曲线追踪记录。")

        session_charts.remove(target)
        self.data.setdefault("chart_monitors", {})[session_id] = session_charts
        if not await self.save_data():
            return error_response("保存失败，改动仅在内存中生效。")
        logger.info(f"WebUI 移除曲线追踪: {session_id} {target}")
        return json_response({"chart_monitors": self.data.get("chart_monitors", {})})

    async def page_chart_data(self):
        """返回指定币种的历史曲线数据点。"""
        currency = (request.query.get("currency") or "").strip()
        if not currency:
            return error_response("缺少币种名称。")
        records = self.data.get("chart_data", {}).get(currency, [])
        return json_response({"currency": currency, "records": records})

    async def page_save_settings(self):
        """修改轮询频率、推送频率与自动推送开关。"""
        payload = await request.json(default={})
        changed = []
        changes = {}

        if "cron" in payload:
            cron_expr = str(payload.get("cron", "")).strip().strip('"').strip("'")
            if not croniter.croniter.is_valid(cron_expr):
                return error_response("监控轮询的 Cron 表达式不合法。")
            changes["cron"] = cron_expr
            changed.append("监控轮询")

        if "chart_cron" in payload and payload.get("session_id"):
            # 会话级推送时间：传空字符串表示清除覆盖，回退到全局默认
            session_id = str(payload.get("session_id", "")).strip()
            if not session_id:
                return error_response("缺少会话标识。")
            cron_expr = str(payload.get("chart_cron", "")).strip().strip('"').strip("'")
            overrides = changes.setdefault(
                "chart_cron_by_session", self.data["chart_cron_by_session"].copy()
            )
            if not cron_expr:
                if overrides.pop(session_id, None) is not None:
                    changed.append("会话推送频率")
            else:
                if not croniter.croniter.is_valid(cron_expr):
                    return error_response("走势图推送的 Cron 表达式不合法。")
                overrides[session_id] = cron_expr
                changed.append("会话推送频率")
        elif "chart_cron" in payload:
            # 全局默认推送时间
            cron_expr = str(payload.get("chart_cron", "")).strip().strip('"').strip("'")
            if not croniter.croniter.is_valid(cron_expr):
                return error_response("走势图推送的 Cron 表达式不合法。")
            changes["chart_cron"] = cron_expr
            changed.append("走势图默认推送频率")

        if "session_id" in payload and "chart_auto_send" in payload:
            session_id = str(payload.get("session_id", "")).strip()
            if not session_id:
                return error_response("缺少会话标识。")
            enabled = payload["chart_auto_send"]
            if not isinstance(enabled, bool):
                return error_response("自动推送开关必须为布尔值。")
            if enabled and not self.data.get("chart_monitors", {}).get(session_id):
                return error_response("该会话还没有曲线追踪，无法开启自动推送。")
            changes.setdefault("chart_auto_send", self.data["chart_auto_send"].copy())[
                session_id
            ] = enabled
            changed.append("自动推送开关")

        if "alert_params" in payload:
            try:
                merged = alert_logic.validate_params_patch(
                    self._alert_params(), payload.get("alert_params")
                )
            except ValueError as e:
                return error_response(str(e))
            changes["alert_params"] = merged
            changed.append("提醒参数")

        if "notify" in payload:
            session_id = str(payload.get("session_id", "")).strip()
            if not session_id:
                return error_response("缺少会话标识。")
            try:
                clean = alert_logic.validate_notify_patch(
                    payload.get("notify"), self._notify_for(session_id)
                )
            except ValueError as e:
                return error_response(str(e))
            store = changes.setdefault(
                "notify_settings", self.data["notify_settings"].copy()
            )
            store[session_id] = {**(store.get(session_id) or {}), **clean}
            changed.append("提醒设置")

        if not changed:
            return error_response("没有需要保存的设置项。")

        if not await self._save_settings(changes):
            return error_response("设置保存失败。")
        logger.info(f"WebUI 更新设置: {', '.join(changed)}")
        return json_response(
            {
                "changed": changed,
                "quiet_active": alert_logic.quiet_active(
                    self._notify_for(session_id), datetime.now()
                )
                if "notify" in payload
                else None,
                "cron": self.data.get("cron", ""),
                "chart_cron": self.data.get("chart_cron", ""),
                "chart_cron_by_session": self.data.get("chart_cron_by_session", {}),
                "chart_auto_send": self.data.get("chart_auto_send", {}),
                "notify_settings": {
                    sid: self._notify_for(sid)
                    for sid in (self.data.get("notify_settings") or {})
                },
                "alert_params": self._alert_params(),
            }
        )
