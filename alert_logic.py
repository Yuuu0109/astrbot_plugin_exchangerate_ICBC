"""提醒相关的纯逻辑：防刷屏、免打扰、波动加速与转折识别。

本模块不依赖 AstrBot，所有函数只操作传入的字典与数值，便于单独测试。
"""

import math
import re
from datetime import datetime, time, timedelta

TIME_FMT = "%Y-%m-%d %H:%M:%S"

# 会话级提醒开关的默认值；会话未单独设置的字段使用这里的值
DEFAULT_NOTIFY_SETTINGS = {
    "anti_spam": True,  # 防刷屏：越线只提醒一次，继续创新低/新高再提醒
    "repeat_hours": 0,  # 持续越线时的重复提醒间隔（小时），0 表示关闭
    "quiet_enabled": False,  # 免打扰开关
    "quiet_start": "23:00",
    "quiet_end": "08:00",
    "volatility": False,  # 波动提醒：大幅波动时加速检查并提醒转折
}

# 全局参数：key -> (默认值, 最小值, 最大值, 是否整数, 指令中的中文名, 单位)
ALERT_PARAM_SPECS = {
    "rearm_pct": (0.05, 0.0, 5.0, False, "缓冲", "%"),
    "step_pct": (0.1, 0.01, 5.0, False, "步长", "%"),
    "window_minutes": (60, 10, 1440, True, "窗口", "分钟"),
    "trigger_pct": (0.3, 0.01, 10.0, False, "触发", "%"),
    "exit_pct": (0.15, 0.0, 10.0, False, "退出", "%"),
    "exit_checks": (3, 1, 20, True, "确认", "次"),
    # 加速相关参数刻意收紧上下限，避免长时间高频请求触发工行接口风控
    "fast_interval_minutes": (5, 3, 30, True, "间隔", "分钟"),
    "max_fast_minutes": (60, 10, 120, True, "时长", "分钟"),
    "cooldown_minutes": (120, 30, 720, True, "冷却", "分钟"),
    "reversal_pct": (0.1, 0.01, 5.0, False, "转折", "%"),
}

DEFAULT_ALERT_PARAMS = {key: spec[0] for key, spec in ALERT_PARAM_SPECS.items()}
PARAM_ALIASES = {spec[4]: key for key, spec in ALERT_PARAM_SPECS.items()}

# recent_ticks 的保留时长（小时）
TICK_RETENTION_HOURS = 48
# 汇总里事件行的上限，避免长时间免打扰后消息过长
DIGEST_EVENT_LIMIT = 20

PRICE_TYPE_NAMES = {"buy": "结汇价", "sell": "购汇价"}


def fmt_price(value: float) -> str:
    """价格最多保留 4 位小数并去掉末尾的 0。"""
    return f"{float(value):.4f}".rstrip("0").rstrip(".")


def fmt_pct(value: float) -> str:
    return f"{value:+.2f}%"


def short_time(stamp: str) -> str:
    """把 `YYYY-mm-dd HH:MM:SS` 压缩成 `HH:MM`，跨天时带上日期。"""
    try:
        parsed = datetime.strptime(stamp, TIME_FMT)
    except (TypeError, ValueError):
        return str(stamp or "")
    if parsed.date() == datetime.now().date():
        return parsed.strftime("%H:%M")
    return parsed.strftime("%m-%d %H:%M")


# ---------- 设置 ----------


def parse_hhmm(text) -> time | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text.strip(), "%H:%M").time()
    except ValueError:
        return None


def parse_quiet_range(text: str) -> tuple[str, str] | None:
    """解析 `23:00-08:00`，起止相同视为无效。"""
    if not isinstance(text, str) or "-" not in text:
        return None
    start, end = (part.strip() for part in text.split("-", 1))
    start_t, end_t = parse_hhmm(start), parse_hhmm(end)
    if start_t is None or end_t is None or start_t == end_t:
        return None
    return start_t.strftime("%H:%M"), end_t.strftime("%H:%M")


def effective_notify(raw) -> dict:
    """合并会话设置与默认值，并纠正非法字段。"""
    result = dict(DEFAULT_NOTIFY_SETTINGS)
    if not isinstance(raw, dict):
        return result
    for key in ("anti_spam", "quiet_enabled", "volatility", "repeat_hours"):
        if key in raw:
            try:
                result.update(validate_notify_patch({key: raw[key]}))
            except ValueError:
                continue
    if parse_quiet_range(f"{raw.get('quiet_start', '')}-{raw.get('quiet_end', '')}"):
        result["quiet_start"] = parse_hhmm(raw["quiet_start"]).strftime("%H:%M")
        result["quiet_end"] = parse_hhmm(raw["quiet_end"]).strftime("%H:%M")
    return result


def validate_notify_patch(patch: dict, current=None) -> dict:
    """校验会话设置的局部更新，返回规范化后的字段；非法时抛出 ValueError。"""
    if not isinstance(patch, dict):
        raise ValueError("提醒设置格式不正确。")
    clean = {}
    for key in ("anti_spam", "quiet_enabled", "volatility"):
        if key in patch:
            switch = parse_switch_value(patch[key])
            if switch is None:
                raise ValueError("请提供 on 或 off。")
            clean[key] = switch
    if "repeat_hours" in patch:
        # bool 是 int 的子类，float(True) 会变成 1.0，必须在转换前拒绝
        if isinstance(patch["repeat_hours"], bool):
            raise ValueError("重复提醒间隔必须是数字。")
        try:
            hours = float(patch["repeat_hours"])
        except OverflowError:
            raise ValueError("重复提醒间隔应在 0 到 72 小时之间。") from None
        except (TypeError, ValueError):
            raise ValueError("重复提醒间隔必须是数字。") from None
        if not 0 <= hours <= 72:
            raise ValueError("重复提醒间隔应在 0 到 72 小时之间。")
        clean["repeat_hours"] = hours
    if "quiet_start" in patch or "quiet_end" in patch:
        times = {**DEFAULT_NOTIFY_SETTINGS, **(current or {}), **patch}
        rng = parse_quiet_range(f"{times['quiet_start']}-{times['quiet_end']}")
        if rng is None:
            raise ValueError("免打扰时段格式应为 HH:MM，且起止时间不能相同。")
        clean["quiet_start"], clean["quiet_end"] = rng
    return clean


def effective_params(raw) -> dict:
    result = dict(DEFAULT_ALERT_PARAMS)
    if not isinstance(raw, dict):
        return result
    for key, value in raw.items():
        if key not in ALERT_PARAM_SPECS:
            continue
        try:
            result[key] = validate_param(key, value)
        except ValueError:
            continue
    if result["exit_pct"] >= result["trigger_pct"]:
        result["exit_pct"] = DEFAULT_ALERT_PARAMS["exit_pct"]
        result["trigger_pct"] = DEFAULT_ALERT_PARAMS["trigger_pct"]
    return result


def validate_param(key: str, value):
    """校验单个参数，返回转换后的数值；非法时抛出 ValueError。"""
    if key not in ALERT_PARAM_SPECS:
        raise ValueError(f"未知参数：{key}")
    _, low, high, is_int, label, unit = ALERT_PARAM_SPECS[key]
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}必须是数字。") from None
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError(f"{label}必须是有限数字。")
    if is_int:
        if number != int(number):
            raise ValueError(f"{label}必须是整数。")
        number = int(number)
    if not low <= number <= high:
        raise ValueError(f"{label}应在 {low} 到 {high}{unit} 之间。")
    return number


def validate_params_patch(current: dict, patch: dict) -> dict:
    """校验一组参数更新并返回合并结果；触发阈值必须大于退出阈值。"""
    if not isinstance(patch, dict) or not patch:
        raise ValueError("没有需要保存的参数。")
    merged = dict(current)
    for key, value in patch.items():
        merged[key] = validate_param(key, value)
    if merged["exit_pct"] >= merged["trigger_pct"]:
        raise ValueError("退出阈值必须小于触发阈值。")
    return merged


# ---------- 免打扰 ----------


def is_quiet(now: datetime, start: str, end: str) -> bool:
    start_t, end_t = parse_hhmm(start), parse_hhmm(end)
    if start_t is None or end_t is None or start_t == end_t:
        return False
    current = now.time()
    if start_t < end_t:
        return start_t <= current < end_t
    # 跨午夜，如 23:00-08:00
    return current >= start_t or current < end_t


def next_quiet_end(now: datetime, end: str) -> datetime | None:
    end_t = parse_hhmm(end)
    if end_t is None:
        return None
    candidate = datetime.combine(now.date(), end_t)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def quiet_active(settings: dict, now: datetime) -> bool:
    return bool(settings.get("quiet_enabled")) and is_quiet(
        now, settings.get("quiet_start", ""), settings.get("quiet_end", "")
    )


# ---------- 阈值提醒 ----------


def _beyond(condition: str, price: float, threshold: float) -> bool:
    return (condition == "高于" and price > threshold) or (
        condition == "低于" and price < threshold
    )


def evaluate_rule(
    rule: dict,
    price: float,
    now: datetime,
    anti_spam: bool,
    repeat_hours: float,
    params: dict,
) -> str | None:
    """判断一条阈值规则这次是否需要提醒，并更新规则上的状态字段。

    返回 None 表示不提醒，否则返回提醒类型：
    trigger（首次越线）、step（继续创新低/新高）、repeat（定时重复）。
    关闭防刷屏时与旧版行为一致：只要越线，每次检查都返回 trigger。
    """
    condition = rule.get("condition")
    try:
        threshold = parse_positive_threshold(rule.get("threshold"))
    except ValueError:
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    triggered = _beyond(condition, price, threshold)
    now_str = now.strftime(TIME_FMT)

    if not anti_spam:
        if triggered:
            rule["last_triggered"] = True
            rule["notified_price"] = price
            rule["notified_at"] = now_str
            return "trigger"
        rule["last_triggered"] = False
        return None

    if not rule.get("last_triggered"):
        if not triggered:
            return None
        rule["last_triggered"] = True
        rule["notified_price"] = price
        rule["notified_at"] = now_str
        return "trigger"

    if not triggered:
        # 价格需回到阈值另一侧并再走出一段缓冲，才重新进入待提醒状态
        margin = threshold * float(params.get("rearm_pct", 0)) / 100
        recovered = (condition == "低于" and price >= threshold + margin) or (
            condition == "高于" and price <= threshold - margin
        )
        if recovered:
            rule["last_triggered"] = False
            rule.pop("notified_price", None)
            rule.pop("notified_at", None)
        return None

    base = float(rule.get("notified_price") or price)
    step = float(params.get("step_pct", 0)) / 100
    went_further = (condition == "低于" and price <= base * (1 - step)) or (
        condition == "高于" and price >= base * (1 + step)
    )
    if step > 0 and went_further:
        rule["notified_price"] = price
        rule["notified_at"] = now_str
        return "step"

    if repeat_hours and repeat_hours > 0:
        try:
            last = datetime.strptime(rule.get("notified_at", ""), TIME_FMT)
        except (TypeError, ValueError):
            last = None
        if last is None or now - last >= timedelta(hours=repeat_hours):
            rule["notified_price"] = price
            rule["notified_at"] = now_str
            return "repeat"
    return None


def format_rule_message(
    kind: str, name: str, type_name: str, rule: dict, price: float, base=None
) -> str:
    condition = rule.get("condition")
    threshold = rule.get("threshold")
    if kind == "step" and base:
        verb = "继续下跌" if condition == "低于" else "继续上涨"
        change = (price - float(base)) / float(base) * 100
        return (
            f"汇率提醒: {name} {type_name}{verb}至 {fmt_price(price)}，"
            f"较上次提醒 {fmt_pct(change)}（阈值 {condition} {threshold}）"
        )
    if kind == "repeat":
        return (
            f"汇率提醒: {name} {type_name}仍{condition}阈值 {threshold}，"
            f"当前 {fmt_price(price)}"
        )
    return (
        f"汇率提醒: {name} {type_name}为 {fmt_price(price)}，已{condition}设定的阈值 {threshold}！"
    )


# ---------- 免打扰汇总 ----------


def new_digest(settings: dict, now: datetime) -> dict:
    return {
        "range": f"{settings.get('quiet_start')}-{settings.get('quiet_end')}",
        "since": now.strftime(TIME_FMT),
        "rules": {},
        "events": [],
    }


def digest_rule_key(currency: str, price_type: str, condition: str, threshold) -> str:
    """使用浮点数的往返表示，统一 7 和 7.0，同时保留不同阈值的精度。"""
    return f"{currency}|{price_type}|{condition}|{float(threshold)!r}"


def _digest_time(value) -> datetime | None:
    try:
        return datetime.strptime(value, TIME_FMT)
    except (TypeError, ValueError):
        return None


def restore_digest_rule(rules: dict, key: str, entry: dict) -> None:
    """沿用旧键中的币种别名，以条目中已校验的阈值为准，合并同一规则。"""
    prefix = f"|{entry['type']}|{entry['condition']}"
    currency, sep, suffix = key.rpartition(prefix)
    # 兼容无阈值的三段键和带阈值的四段键，其他格式原样保留。
    if not sep or not currency or (suffix and not suffix.startswith("|")):
        rules[key] = entry
        return
    key = digest_rule_key(
        currency, entry["type"], entry["condition"], entry["threshold"]
    )
    existing = rules.get(key)
    if existing is None:
        rules[key] = entry
        return

    existing["count"] += entry["count"]
    first = _digest_time(entry.get("first_time"))
    previous = _digest_time(existing.get("first_time"))
    if first is not None and (previous is None or first < previous):
        existing.update(first_time=entry["first_time"], first_price=entry["first_price"])
    lower = entry["condition"] == "低于"
    price = entry["extreme_price"]
    if (lower and price < existing["extreme_price"]) or (
        not lower and price > existing["extreme_price"]
    ):
        existing.update(extreme_price=price, extreme_time=entry.get("extreme_time"))
    elif price == existing["extreme_price"]:
        candidate_time = _digest_time(entry.get("extreme_time"))
        current_time = _digest_time(existing.get("extreme_time"))
        if candidate_time is not None and (
            current_time is None or candidate_time < current_time
        ):
            existing["extreme_time"] = entry["extreme_time"]


def digest_update_rule(
    digest: dict,
    key: str,
    info: dict,
    price: float,
    now: datetime,
    create: bool,
) -> bool:
    """记录或更新汇总中的一条阈值规则，返回是否有变化。"""
    rules = digest.setdefault("rules", {})
    entry = rules.get(key)
    now_str = now.strftime(TIME_FMT)
    if entry is None:
        if not create:
            return False
        rules[key] = {
            **info,
            "first_time": now_str,
            "first_price": price,
            "extreme_price": price,
            "extreme_time": now_str,
            "count": 1,
        }
        return True
    if create:
        entry["count"] = int(entry.get("count", 0)) + 1
    lower = info.get("condition") == "低于"
    better = price < entry["extreme_price"] if lower else price > entry["extreme_price"]
    if better:
        entry["extreme_price"] = price
        entry["extreme_time"] = now_str
    return create or better


def digest_add_event(digest: dict, now: datetime, line: str) -> None:
    events = digest.setdefault("events", [])
    events.append(f"{now.strftime('%m-%d %H:%M')} {line}")
    if len(events) > DIGEST_EVENT_LIMIT:
        del events[: len(events) - DIGEST_EVENT_LIMIT]


def format_digest(digest: dict, price_of) -> str:
    """生成免打扰结束时的汇总消息。price_of(currency, type) 返回当前价或 None。"""
    lines = [f"免打扰期间汇总（{digest.get('range', '')}）"]
    for entry in (digest.get("rules") or {}).values():
        condition = entry.get("condition")
        type_name = PRICE_TYPE_NAMES.get(entry.get("type"), "购汇价")
        extreme_label = "最低" if condition == "低于" else "最高"
        text = (
            f"{entry.get('currency')} {type_name} {condition} {entry.get('threshold')}："
            f"{short_time(entry.get('first_time'))} 首次触发 {fmt_price(entry['first_price'])}，"
            f"期间{extreme_label} {fmt_price(entry['extreme_price'])}"
            f"（{short_time(entry.get('extreme_time'))}）"
        )
        current = price_of(entry.get("currency"), entry.get("type"))
        if current is not None:
            text += f"，当前 {fmt_price(current)}"
            if not _beyond(condition, current, float(entry.get("threshold", 0))):
                side = "以上" if condition == "低于" else "以下"
                text += f"（已回到阈值{side}）"
        lines.append(text)
    events = digest.get("events") or []
    if events:
        lines.append("")
        lines.extend(events)
    return "\n".join(lines)


def digest_is_empty(digest: dict) -> bool:
    return not (digest.get("rules") or digest.get("events"))


# ---------- 近期明细与波动 ----------


def append_tick(
    ticks: list, now: datetime, buy: float, sell: float, publish: str
) -> bool:
    """价格或发布时间有变化时追加一条明细，并清理超期数据。返回是否追加。"""
    if not all(math.isfinite(p) and p > 0 for p in (buy, sell)):
        return False
    last = ticks[-1] if ticks else None
    appended = False
    if (
        last is None
        or last.get("publish") != publish
        or last.get("buy") != buy
        or last.get("sell") != sell
    ):
        ticks.append(
            {
                "time": now.strftime(TIME_FMT),
                "buy": buy,
                "sell": sell,
                "publish": publish,
            }
        )
        appended = True

    cutoff = (now - timedelta(hours=TICK_RETENTION_HOURS)).strftime(TIME_FMT)
    # 48 小时按每分钟一条预留容量。
    limit = TICK_RETENTION_HOURS * 60 + 1
    first = max(0, len(ticks) - limit)
    while first < len(ticks) and ticks[first].get("time", "") < cutoff:
        first += 1
    del ticks[:first]
    return appended


def window_change(
    ticks: list, now: datetime, window_minutes: int
) -> tuple[float, float]:
    """返回窗口内结汇价、购汇价的涨跌幅（%）。

    基准价取窗口起点时生效的价格（起点之前的最后一条），历史不足时取最早一条。
    """
    if len(ticks) < 2:
        return 0.0, 0.0
    start = (now - timedelta(minutes=window_minutes)).strftime(TIME_FMT)
    # 最多向窗口前再回溯一个窗口，休市后从第一条新报价重新计算。
    cutoff = (now - timedelta(minutes=2 * window_minutes)).strftime(TIME_FMT)
    base = None
    for item in ticks:
        if item.get("time", "") < cutoff:
            continue
        if base is None:
            base = item
        if item.get("time", "") <= start:
            base = item
        else:
            break
    if base is None:
        return 0.0, 0.0
    current = ticks[-1]

    def pct(key: str) -> float:
        try:
            old, new = float(base[key]), float(current[key])
        except (KeyError, TypeError, ValueError, OverflowError):
            return 0.0
        if not all(math.isfinite(p) and p > 0 for p in (old, new)):
            return 0.0
        change = (new - old) / old * 100
        return change if math.isfinite(change) else 0.0

    return pct("buy"), pct("sell")


def new_volatility_state() -> dict:
    return {
        "mode": "normal",
        "since": "",
        "calm_checks": 0,
        "cooldown_until": "",
        "change_pct": 0.0,
        "change_type": "sell",
        "buy": {},
        "sell": {},
    }


def finite_number(value) -> float | None:
    """从持久化数据读取有限数值，不把开关当成价格。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def valid_prices(record, *keys) -> bool:
    """逐项校验从 JSON 读取的价格，并统一为可比较的数值。"""
    if not isinstance(record, dict):
        return False
    for key in keys:
        price = finite_number(record.get(key))
        if price is None or price <= 0:
            return False
        record[key] = price
    return True


def normalize_volatility_state(raw) -> dict:
    """恢复可用的加速状态，分别处理两条价格轨迹，避免坏极值触发转折。"""
    state = new_volatility_state()
    if not isinstance(raw, dict):
        return state
    if raw.get("mode") == "fast":
        state["mode"] = "fast"
    for key in ("since", "cooldown_until"):
        if isinstance(raw.get(key), str):
            state[key] = raw[key]
    if type(raw.get("calm_checks")) is int:
        state["calm_checks"] = max(0, raw["calm_checks"])
    state["change_pct"] = finite_number(raw.get("change_pct")) or 0.0
    if raw.get("change_type") == "buy":
        state["change_type"] = "buy"
    for side in ("buy", "sell"):
        track = raw.get(side)
        if not isinstance(track, dict):
            continue
        track = track.copy()
        if track.get("dir") in ("up", "down"):
            if not valid_prices(track, "ext"):
                continue
        elif not valid_prices(track, "hi", "lo"):
            continue
        turn = track.get("last_turn")
        if not (
            isinstance(turn, dict)
            and turn.get("dir") in ("up", "down")
            and isinstance(turn.get("time"), str)
        ):
            track.pop("last_turn", None)
        state[side] = track
    return state


def update_mode(
    vstate: dict, change_abs: float, now: datetime, params: dict, eligible: bool
) -> str | None:
    """根据窗口涨跌幅切换加速模式。返回 enter / exit / timeout / None。"""
    now_str = now.strftime(TIME_FMT)
    params = effective_params(params)
    # 任何方式退出加速后都进入冷却期，防止连续多轮加速导致请求过密
    cooldown_until = (now + timedelta(minutes=params["cooldown_minutes"])).strftime(
        TIME_FMT
    )
    if vstate.get("mode") == "fast":
        if not eligible:
            vstate.update(
                mode="normal", since="", calm_checks=0, cooldown_until=cooldown_until
            )
            return None
        try:
            since = datetime.strptime(vstate.get("since", ""), TIME_FMT)
        except (TypeError, ValueError):
            since = None
        if (
            since is None
            or since > now
            or now - since >= timedelta(minutes=params["max_fast_minutes"])
        ):
            vstate.update(
                mode="normal", since="", calm_checks=0, cooldown_until=cooldown_until
            )
            return "timeout"
        if not math.isfinite(change_abs):
            return None
        if not isinstance(vstate.get("calm_checks"), int):
            vstate["calm_checks"] = 0
        if change_abs < params["exit_pct"]:
            vstate["calm_checks"] = int(vstate.get("calm_checks", 0)) + 1
        else:
            vstate["calm_checks"] = 0
        if vstate["calm_checks"] >= params["exit_checks"]:
            vstate.update(
                mode="normal", since="", calm_checks=0, cooldown_until=cooldown_until
            )
            return "exit"
        return None

    if (
        not eligible
        or not math.isfinite(change_abs)
        or change_abs < params["trigger_pct"]
    ):
        return None
    try:
        cooldown = datetime.strptime(vstate.get("cooldown_until", ""), TIME_FMT)
    except (TypeError, ValueError):
        cooldown = now
    if now < cooldown:
        return None
    vstate.update(mode="fast", since=now_str, calm_checks=0, cooldown_until="")
    return "enter"


def update_zigzag(
    track: dict, price: float, now: datetime, reversal_pct: float
) -> dict | None:
    """按最小反转幅度识别转折，返回转折信息或 None。

    track 记录当前方向（up/down/空）与这一段的极值。方向未定时，先等价格
    相对起点的高低点走出一个反转幅度来确定方向，这一步不算转折。
    """
    if not math.isfinite(price) or price <= 0:
        return None
    r = reversal_pct / 100
    now_str = now.strftime(TIME_FMT)
    direction = track.get("dir")

    if direction not in ("up", "down"):
        hi = float(track.get("hi") or price)
        lo = float(track.get("lo") or price)
        if price > hi:
            hi = price
            track["hi_time"] = now_str
        if price < lo:
            lo = price
            track["lo_time"] = now_str
        track["hi"], track["lo"] = hi, lo
        track.setdefault("hi_time", now_str)
        track.setdefault("lo_time", now_str)
        if price >= lo * (1 + r):
            track.update(dir="up", ext=price, ext_time=now_str)
        elif price <= hi * (1 - r):
            track.update(dir="down", ext=price, ext_time=now_str)
        return None

    ext = float(track.get("ext") or price)
    if direction == "up":
        if price > ext:
            track.update(ext=price, ext_time=now_str)
            return None
        if price <= ext * (1 - r):
            turn = {
                "dir": "down",
                "from": ext,
                "from_time": track.get("ext_time", ""),
                "to": price,
                "time": now_str,
                "pct": (price - ext) / ext * 100,
            }
            track.update(dir="down", ext=price, ext_time=now_str, last_turn=turn)
            return turn
        return None

    if price < ext:
        track.update(ext=price, ext_time=now_str)
        return None
    if price >= ext * (1 + r):
        turn = {
            "dir": "up",
            "from": ext,
            "from_time": track.get("ext_time", ""),
            "to": price,
            "time": now_str,
            "pct": (price - ext) / ext * 100,
        }
        track.update(dir="up", ext=price, ext_time=now_str, last_turn=turn)
        return turn
    return None


def format_turn(name: str, type_name: str, turn: dict) -> str:
    verb = "见顶回落" if turn["dir"] == "down" else "见底回升"
    anchor = "高点" if turn["dir"] == "down" else "低点"
    return (
        f"转折提醒: {name} {type_name}{verb}，自{anchor} {fmt_price(turn['from'])}"
        f"（{short_time(turn.get('from_time'))}）至 {fmt_price(turn['to'])}，"
        f"{fmt_pct(turn['pct'])}"
    )


# ---------- 提醒设置菜单 ----------

# 会话级快捷预设：只调整 notify_settings，不改动全局 alert_params
NOTIFY_PRESETS: dict[str, dict] = {
    # 保留会话当前免打扰时段（默认 23:00-08:00）
    "安静": {
        "anti_spam": True,
        "repeat_hours": 0,
        "quiet_enabled": True,
        "volatility": False,
    },
    "默认": {
        "anti_spam": True,
        "repeat_hours": 0,
        "quiet_enabled": False,
        "volatility": False,
    },
    "高频": {
        "anti_spam": True,
        "repeat_hours": 2,
        "quiet_enabled": False,
        "volatility": True,
    },
}

# 菜单里直接回复 2 时按这个序列轮换重复提醒间隔
REPEAT_CYCLE = (0, 2, 4, 8)

_MENU_EXIT_WORDS = ("0", "退出", "取消", "q", "quit", "exit")
_MENU_SWITCH_ON = ("on", "开", "开启")
_MENU_SWITCH_OFF = ("off", "关", "关闭")


def resolve_preset(name: str) -> tuple[str, dict] | None:
    """按预设名取出一份可安全修改的补丁副本；未匹配时返回 None。"""
    key = name.strip() if isinstance(name, str) else ""
    if key in NOTIFY_PRESETS:
        return key, dict(NOTIFY_PRESETS[key])
    return None


def _menu_switch(text: str) -> bool | None:
    """解析菜单里的 on/off/开/关，无法识别时返回 None。"""
    value = text.strip().lower() if isinstance(text, str) else ""
    if value in _MENU_SWITCH_ON:
        return True
    if value in _MENU_SWITCH_OFF:
        return False
    return None


def _menu_error(message: str) -> dict:
    return {"action": "error", "message": message}


def format_alert_menu(
    settings: dict,
    *,
    quiet_now: bool = False,
    pending_count: int = 0,
    fast_currencies: list[str] | None = None,
    feedback: str = "",
) -> str:
    """渲染提醒设置菜单，供 /icbc_set 与交互式多轮菜单使用。"""
    current = effective_notify(settings)
    lines: list[str] = []
    if feedback:
        lines.append(feedback)
        lines.append("")

    status: list[str] = []
    if quiet_now:
        status.append("免打扰中")
    try:
        pending = int(pending_count)
    except (TypeError, ValueError):
        pending = 0
    if pending > 0:
        status.append(f"待汇总 {pending} 条")
    fast_names = [
        str(name).strip()
        for name in (fast_currencies or [])
        if str(name).strip()
    ]
    if fast_names:
        status.append("加速中：" + "、".join(fast_names))
    if status:
        lines.append("当前：" + " · ".join(status))
        lines.append("")

    lines.append("提醒设置（回复序号修改，0 退出）：")
    lines.append(f"1. 防刷屏：{'已开启' if current['anti_spam'] else '已关闭'}")

    repeat = current["repeat_hours"]
    repeat_text = f"每 {repeat:g} 小时" if repeat else "关闭"
    repeat_line = f'2. 重复提醒：{repeat_text}（回复 2 轮换，或 "2 4" 设间隔）'
    if not current["anti_spam"]:
        repeat_line += "，防刷屏关闭时不生效"
    lines.append(repeat_line)

    quiet_label = "已开启" if current["quiet_enabled"] else "已关闭"
    quiet_action = "关闭" if current["quiet_enabled"] else "开启"
    lines.append(
        f"3. 免打扰：{quiet_label} · "
        f"{current['quiet_start']}-{current['quiet_end']}"
        f'（回复 3 {quiet_action}，或 "3 22:30-07:30" 改时段）'
    )
    lines.append(f"4. 波动提醒：{'已开启' if current['volatility'] else '已关闭'}")
    lines.append('5. 快捷预设：回复 "5 安静" / "5 默认" / "5 高频"')
    lines.append("   （安静=防刷屏+免打扰｜默认=仅防刷屏｜高频=防刷屏+波动+2h重复）")
    lines.append("6. 查看波动状态")
    lines.append("0. 退出")
    return "\n".join(lines)


def parse_menu_action(text: str, current_settings: dict) -> dict:
    """把菜单里的一行输入解析成统一的操作字典。

    返回值中的 action 为 exit、patch、vol_status 或 error。
    """
    raw = text.strip() if isinstance(text, str) else ""
    current = effective_notify(current_settings)
    if not raw:
        return _menu_error("请输入序号选择需要修改的设置项，回复 0 退出。")
    if raw.startswith("/"):
        return {"action": "exit", "reason": "command"}
    if raw.lower() in _MENU_EXIT_WORDS:
        return {"action": "exit", "reason": "user"}

    preset = resolve_preset(raw)
    if preset is not None:
        name, patch = preset
        return {
            "action": "patch",
            "patch": patch,
            "summary": f"已切换为「{name}」预设。",
        }

    parts = raw.split(maxsplit=1)
    head = parts[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if head == "1":
        enabled = _menu_switch(arg) if arg else not current["anti_spam"]
        if enabled is None:
            return _menu_error('1 的用法：回复 1 切换防刷屏，或回复 1 on / "1 off"。')
        return {
            "action": "patch",
            "patch": {"anti_spam": enabled},
            "summary": "已开启防刷屏。" if enabled else "已关闭防刷屏。",
        }

    if head == "2":
        if arg:
            try:
                patch = validate_notify_patch({"repeat_hours": arg})
            except ValueError as e:
                return _menu_error(str(e))
        else:
            try:
                current_hours = float(current["repeat_hours"])
            except (TypeError, ValueError):
                current_hours = -1.0
            index = -1
            for position, value in enumerate(REPEAT_CYCLE):
                if abs(float(value) - current_hours) < 1e-9:
                    index = position
                    break
            # 不在序列中或已是最后一个时回到 0（关闭）
            if 0 <= index < len(REPEAT_CYCLE) - 1:
                next_hours = REPEAT_CYCLE[index + 1]
            else:
                next_hours = REPEAT_CYCLE[0]
            patch = {"repeat_hours": float(next_hours)}
        hours = patch["repeat_hours"]
        summary = (
            "重复提醒已关闭。"
            if not hours
            else f"重复提醒已改为每 {hours:g} 小时。"
        )
        return {"action": "patch", "patch": patch, "summary": summary}

    if head == "3":
        if arg:
            quiet_range = parse_quiet_range(arg)
            if quiet_range is not None:
                start, end = quiet_range
                return {
                    "action": "patch",
                    "patch": {
                        "quiet_start": start,
                        "quiet_end": end,
                    },
                    "summary": f"免打扰时段已改为 {start}-{end}。",
                }
            toggle = _menu_switch(arg)
            if toggle is None:
                return _menu_error(
                    '3 的用法：回复 3 开关，或回复 "3 22:30-07:30" 修改时段。'
                )
            return {
                "action": "patch",
                "patch": {"quiet_enabled": toggle},
                "summary": "已开启免打扰。" if toggle else "已关闭免打扰。",
            }
        enabled = not current["quiet_enabled"]
        return {
            "action": "patch",
            "patch": {"quiet_enabled": enabled},
            "summary": "已开启免打扰。" if enabled else "已关闭免打扰。",
        }

    if head == "4":
        enabled = _menu_switch(arg) if arg else not current["volatility"]
        if enabled is None:
            return _menu_error('4 的用法：回复 4 切换波动提醒，或回复 4 on / "4 off"。')
        return {
            "action": "patch",
            "patch": {"volatility": enabled},
            "summary": "已开启波动提醒。" if enabled else "已关闭波动提醒。",
        }

    if head == "5":
        preset = resolve_preset(arg) if arg else None
        if preset is None:
            names = " / ".join(NOTIFY_PRESETS)
            return _menu_error(
                f'5 的用法：回复 "5 预设名"，可用预设：{names}。'
            )
        name, patch = preset
        return {
            "action": "patch",
            "patch": patch,
            "summary": f"已切换为「{name}」预设。",
        }

    if head == "6":
        return {"action": "vol_status"}

    return _menu_error(
        f"无法识别的输入：{raw}。请回复 0-6 之间的序号修改设置，回复 0 退出。"
    )


# ---------- 大模型提醒工具的参数解析 ----------

_LLM_SWITCH_ON = ("on", "开启", "开", "true", "1")
_LLM_SWITCH_OFF = ("off", "关闭", "关", "false", "0")


def parse_switch_value(value) -> bool | None:
    """把大模型工具传入的开关值转成布尔值；无法识别时抛出 ValueError。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in _LLM_SWITCH_ON:
        return True
    if text in _LLM_SWITCH_OFF:
        return False
    raise ValueError(f"无法识别的开关值：{value}，请使用 on 或 off。")


def describe_notify_patch(patch: dict) -> str:
    """把一组提醒设置补丁描述成简短的中文摘要。"""
    parts: list[str] = []
    if "anti_spam" in patch:
        parts.append("防刷屏已开启" if patch["anti_spam"] else "防刷屏已关闭")
    if "repeat_hours" in patch:
        hours = patch["repeat_hours"]
        parts.append("重复提醒已关闭" if not hours else f"重复提醒改为每 {hours:g} 小时")
    if "quiet_enabled" in patch:
        parts.append("免打扰已开启" if patch["quiet_enabled"] else "免打扰已关闭")
    if "quiet_start" in patch:
        parts.append(
            f"免打扰时段改为 {patch.get('quiet_start')}-{patch.get('quiet_end')}"
        )
        if "quiet_enabled" not in patch:
            parts.append("未改动免打扰开关")
    if "volatility" in patch:
        parts.append("波动提醒已开启" if patch["volatility"] else "波动提醒已关闭")
    return "；".join(parts)


def _is_given(value) -> bool:
    """判断大模型工具的参数是否真的传了值；空字符串与 None 视为未传。"""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    return True


def build_llm_notify_patch(
    *,
    preset="",
    anti_spam="",
    repeat_hours="",
    quiet_enabled="",
    quiet_range="",
    volatility="",
) -> tuple[dict, str]:
    """把大模型工具参数解析成校验后的提醒设置补丁与摘要。

    留空的参数一律不修改；传了 preset 时先应用预设，再叠加显式参数。
    `quiet_range` 只改起止时间，是否开启免打扰仍由显式 `quiet_enabled`
    或 `preset` 决定，避免「只改时段」意外打开本来关闭的免打扰。
    """
    patch: dict = {}
    head = ""
    preset_name = preset.strip() if isinstance(preset, str) else ""
    if preset_name:
        resolved = resolve_preset(preset_name)
        if resolved is None:
            names = " / ".join(NOTIFY_PRESETS)
            raise ValueError(f"未知预设：{preset_name}，可用预设：{names}。")
        head = f"已应用「{resolved[0]}」预设"
        patch.update(resolved[1])

    if _is_given(anti_spam):
        patch["anti_spam"] = parse_switch_value(anti_spam)
    if _is_given(volatility):
        patch["volatility"] = parse_switch_value(volatility)
    if _is_given(repeat_hours):
        patch["repeat_hours"] = repeat_hours
    if _is_given(quiet_enabled):
        patch["quiet_enabled"] = parse_switch_value(quiet_enabled)
    if _is_given(quiet_range):
        range_value = parse_quiet_range(str(quiet_range).strip())
        if range_value is None:
            raise ValueError(
                "免打扰时段格式应为 HH:MM-HH:MM，例如 22:30-07:30，且起止不能相同。"
            )
        patch["quiet_start"], patch["quiet_end"] = range_value

    if not patch:
        raise ValueError("未指定需要修改的提醒设置项。")

    clean = validate_notify_patch(patch)
    summary = describe_notify_patch(clean)
    if head:
        summary = f"{head}；{summary}" if summary else f"{head}。"
    return clean, summary


# ---------- 扩展大模型工具的纯参数校验 ----------

_PRICE_TYPE_ALIASES = {
    "sell": "sell",
    "购汇": "sell",
    "购汇价": "sell",
    "现汇卖出": "sell",
    "现汇卖出价": "sell",
    "foreignsell": "sell",
    "buy": "buy",
    "结汇": "buy",
    "结汇价": "buy",
    "现汇买入": "buy",
    "现汇买入价": "buy",
    "foreignbuy": "buy",
}

_CONDITION_ALIASES = {
    "高于": "高于",
    "大于": "高于",
    ">": "高于",
    "above": "高于",
    "gt": "高于",
    "低于": "低于",
    "小于": "低于",
    "<": "低于",
    "below": "低于",
    "lt": "低于",
}


def parse_price_type(raw, *, allow_empty: bool = False) -> str | None:
    """解析价格类型，返回 'sell'（购汇价）或 'buy'（结汇价）。"""
    if not _is_given(raw):
        if allow_empty:
            return None
        raise ValueError("请指定价格类型：购汇价（sell）或 结汇价（buy）。")
    key = str(raw).strip().lower()
    mapped = _PRICE_TYPE_ALIASES.get(key)
    if mapped is None:
        raise ValueError(
            f"无法识别的价格类型：{raw}，可选 购汇价（sell）或 结汇价（buy）。"
        )
    return mapped


def parse_condition(raw, *, allow_empty: bool = False) -> str | None:
    """解析监控触发条件，返回 '高于' 或 '低于'。"""
    if not _is_given(raw):
        if allow_empty:
            return None
        raise ValueError("请指定触发条件：高于 或 低于。")
    key = str(raw).strip().lower()
    mapped = _CONDITION_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f"触发条件必须为「高于」或「低于」，当前为：{raw}。")
    return mapped


def parse_positive_threshold(raw) -> float:
    """校验监控阈值必须为有限正数（拒绝布尔值、NaN、Inf 与非正数）。"""
    if isinstance(raw, bool) or not _is_given(raw):
        raise ValueError("请提供大于 0 的数值阈值。")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"阈值必须是数字，当前为：{raw}。") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("阈值必须是大于 0 的有限数值。")
    return value


def parse_query_scope(raw) -> str:
    """解析查询范围：留空或 current 为当前会话，all 为全部已配置会话。"""
    if not _is_given(raw):
        return "current"
    key = str(raw).strip().lower()
    if key in ("current", "当前", "本会话", "session"):
        return "current"
    if key in ("all", "全部", "所有"):
        return "all"
    raise ValueError(f"未知查询范围：{raw}，可选 current（当前会话）或 all（全部会话）。")


def resolve_alert_param_key(name: str) -> str:
    """把中文参数名或英文键名解析为 ALERT_PARAM_SPECS 中的规范 key。"""
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("请提供参数名称。")
    key = PARAM_ALIASES.get(raw, raw)
    if key not in ALERT_PARAM_SPECS:
        names = "、".join(PARAM_ALIASES)
        raise ValueError(f"未知参数：{raw}。可用参数：{names}。")
    return key


def format_alert_params(params: dict) -> str:
    """把全局防刷屏与波动参数格式化为易读多行文本。"""
    lines = []
    for key, spec in ALERT_PARAM_SPECS.items():
        value = params.get(key, spec[0])
        lines.append(f"- {spec[4]}（{key}）：{value:g} {spec[5]}（范围 {spec[1]:g}~{spec[2]:g}）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# LLM 工具优先路由判定（纯逻辑，不依赖 AstrBot）
# ---------------------------------------------------------------------------

LLM_RATE_TOOL_HINT_MARKER = "[汇率工具指引]"

_OTHER_BANK_CHINESE_KEYWORDS = (
    "中国银行",
    "中行",
    "招商银行",
    "招行",
    "建设银行",
    "农业银行",
    "农行",
    "交通银行",
    "浦发",
    "平安银行",
    "中信银行",
    "兴业银行",
    "民生银行",
    "光大银行",
    "邮储",
    "邮政储蓄",
    "汇丰",
    "花旗",
    "渣打",
    "广发银行",
    "华夏银行",
    "北京银行",
    "上海银行",
    "宁波银行",
)

_OTHER_BANK_ASCII_PATTERN = re.compile(
    r"(?<![a-z0-9])(boc|cmb|ccb|abc(?=\s*(?:银行|bank))|hsbc)(?![a-z0-9])",
    re.IGNORECASE,
)

_ICBC_EXPLICIT_PATTERN = re.compile(
    r"工商银行|工行|(?<![a-z0-9])icbc(?:_[a-z0-9_]+)?(?![a-z0-9])",
    re.IGNORECASE,
)

_ICBC_TOKEN_PATTERN = re.compile(
    r"(?<![a-z0-9])icbc(?:_[a-z0-9_]+)?(?![a-z0-9])",
    re.IGNORECASE,
)

_FX_STRONG_KEYWORDS = (
    "汇率",
    "外汇",
    "牌价",
    "购汇",
    "结汇",
    "现汇",
    "现钞",
    "换汇",
    "结售汇",
    "汇买",
    "汇卖",
    "钞买",
    "钞卖",
    "监控规则",
    "防刷屏",
    "波动加速",
    "波动提醒",
    "曲线追踪",
    "定时推图",
    "走势图推送",
)

_FX_CURRENCY_CHINESE_KEYWORDS = (
    "美元",
    "美金",
    "美刀",
    "日元",
    "日币",
    "欧元",
    "港币",
    "港元",
    "英镑",
    "澳元",
    "澳大利亚元",
    "加元",
    "加拿大元",
    "瑞郎",
    "瑞士法郎",
    "新元",
    "新加坡元",
    "新西兰元",
    "纽元",
    "韩元",
    "韩国元",
    "泰铢",
    "泰国铢",
    "澳门元",
    "台币",
    "新台币",
    "卢布",
    "林吉特",
    "瑞尔",
    "比索",
    "兰特",
    "里亚尔",
    "迪拉姆",
    "克朗",
    "卢比",
    "越南盾",
)

_FX_CURRENCY_ASCII_PATTERN = re.compile(
    r"(?<![a-z0-9])("
    r"usd|jpy|eur|hkd|gbp|aud|cad|chf|sgd|nzd|krw|thb|mop|twd|rub|myr"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

_FX_ACTION_KEYWORDS = (
    "价",
    "多少",
    "查",
    "看",
    "换",
    "买",
    "卖",
    "监控",
    "提醒",
    "规则",
    "追踪",
    "走势",
    "曲线",
    "图",
    "高",
    "低",
    "涨",
    "跌",
    "波动",
    "极值",
    "报价",
    "行情",
    "折算",
    "汇",
    "几块",
    "多少块",
    "rate",
    "price",
    "buy",
    "sell",
    "alert",
    "monitor",
    "chart",
)


def _mentions_any_other_bank(text: str) -> bool:
    """只要文本提及任何其他银行（即使同时提及工行）就返回 True。"""
    # 排除“提交行为”“构建行情”等跨词命中。
    if re.search(r"(?<!提)交行(?!为)|(?<!构)建行(?!情)", text):
        return True
    if any(bank in text for bank in _OTHER_BANK_CHINESE_KEYWORDS):
        return True
    return bool(_OTHER_BANK_ASCII_PATTERN.search(text))


def _mentions_other_bank_only(text: str) -> bool:
    """用户明确指定了其他银行且未同时提及工行/ICBC 时返回 True。"""
    if _ICBC_EXPLICIT_PATTERN.search(text):
        return False
    return _mentions_any_other_bank(text)


def _mentions_currency(text: str, extra_currencies=()) -> bool:
    """判断文本是否提及常见币种或插件已知币种（忽略长度小于 2 的短词以防误判）。"""
    if any(cur in text for cur in _FX_CURRENCY_CHINESE_KEYWORDS):
        return True
    if _FX_CURRENCY_ASCII_PATTERN.search(text):
        return True
    for raw in extra_currencies or ():
        token = str(raw or "").strip()
        if len(token) < 2:
            continue
        if token.isascii():
            if re.search(
                rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])",
                text,
                re.IGNORECASE,
            ):
                return True
        elif token in text:
            return True
    return False


def should_hint_icbc_tools(text: str, extra_currencies=()) -> bool:
    """判断当前用户消息是否适合注入 icbc_* 工具优先路由指引。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    if _mentions_other_bank_only(raw):
        return False
    if _ICBC_TOKEN_PATTERN.search(raw):
        return True
    if any(kw in raw for kw in _FX_STRONG_KEYWORDS + _LOCAL_ALERT_ONLY_KEYWORDS):
        return True
    if not _mentions_currency(raw, extra_currencies=extra_currencies):
        return False
    low = raw.lower()
    return any(kw in low for kw in _FX_ACTION_KEYWORDS)


def build_llm_tool_hint(active_tool_names) -> str:
    """根据本次请求中实际激活的 icbc_* 工具，构造简短的优先调用指引。"""
    names: list[str] = []
    seen: set[str] = set()
    for raw in active_tool_names or ():
        name = str(raw or "").strip()
        if name.startswith("icbc_") and name not in seen:
            seen.add(name)
            names.append(name)
    if not names:
        return ""

    tool_list = "、".join(names)
    if "icbc_query_rate" in seen:
        return (
            f"{LLM_RATE_TOOL_HINT_MARKER} 当前会话已启用本插件实时汇率工具（{tool_list}）。"
            "当用户询问外汇实时汇率、购汇价、结汇价、现钞价或常用汇率汇总时，"
            "除非用户明确指定其他银行，否则请直接调用 icbc_query_rate 获取实时牌价，"
            "用户要求联网、比较或分析原因时，可另用网页搜索（web_search / tavily）补充；"
            "涉及汇率监控规则、曲线走势图或提醒设置时，请直接调用对应的 icbc_* 工具。"
        )
    return (
        f"{LLM_RATE_TOOL_HINT_MARKER} 当前会话已启用本插件汇率管理工具（{tool_list}）。"
        "当用户查询或修改汇率监控规则、曲线追踪、走势图或提醒设置时，"
        "请优先直接调用上述 icbc_* 工具，不要臆测本地配置。"
    )


# AstrBot 内置网页搜索 / 网页抓取工具名（源自 astrbot/core/tools/web_search_tools.py）
WEB_SEARCH_TOOL_NAMES = frozenset(
    {
        "web_search_baidu",
        "web_search_tavily",
        "tavily_extract_web_page",
        "web_search_bocha",
        "web_search_brave",
        "web_search_firecrawl",
        "firecrawl_extract_web_page",
        "web_search_exa",
        "exa_get_contents",
        "web_search_anysearch",
        "web_search_deepseek",
        "deepseek_fetch_web_page",
    }
)

_WEB_SEARCH_TOOL_ALIASES = frozenset(
    {
        "tavily_search",
        "tavily_extract",
        "fetch_web_page",
        "extract_web_page",
        "search_web",
    }
)

# 出现这些词说明用户确实需要联网新闻/分析/跨行比较/指定网页，保留搜索工具不让位
_WEB_SEARCH_KEEP_KEYWORDS = (
    "官网",
    "网址",
    "电话",
    "代码",
    "教程",
    "编程",
    "示例",
    "原理",
    "搜索",
    "搜一下",
    "联网",
    "查网页",
    "网页",
    "网站",
    "链接",
    "http://",
    "https://",
    "www.",
    "新闻",
    "资讯",
    "消息",
    "报道",
    "为什么",
    "原因",
    "为何",
    "怎么回事",
    "分析",
    "预测",
    "美联储",
    "央行",
    "加息",
    "降息",
    "政策",
    "国际市场",
    "离岸",
    "在岸",
    "中间价",
    "新浪",
    "investing",
    "百度",
    "谷歌",
    "google",
    "baidu",
    "全网",
    "各大银行",
    "哪家银行",
    "哪个银行",
    "十大银行",
    "对比",
    "比较",
)

# 仅依赖本地插件配置的提醒/监控管理关键词（即使未启用 icbc_query_rate 也不应走联网搜索）
_LOCAL_ALERT_ONLY_KEYWORDS = (
    "提醒设置",
    "监控规则",
    "监控",
    "防刷屏",
    "免打扰",
    "波动加速",
    "波动提醒",
    "曲线追踪",
    "定时推图",
    "走势图",
    "推图",
)


def is_web_search_tool_name(name: str) -> bool:
    """判断工具名是否属于内置网页搜索/网页正文抓取工具。"""
    low = str(name or "").strip().lower()
    if not low:
        return False
    return (
        low in WEB_SEARCH_TOOL_NAMES
        or low in _WEB_SEARCH_TOOL_ALIASES
        or low.startswith("web_search_")
    )


def should_suppress_web_search_for_icbc(
    text: str,
    extra_currencies=(),
    active_icbc_tools=(),
) -> bool:
    """判断本轮请求是否应临时隐藏内置网页搜索工具，确保直接调用 icbc_* 工具。

    只在以下条件全部成立时返回 True：
    1. 本次请求确实启用了可用的 icbc_* 工具（查牌价需启用 icbc_query_rate，本地提醒管理需启用任意 icbc_*）；
    2. 当前提问命中汇率/提醒场景（should_hint_icbc_tools 为 True）；
    3. 未提及其他任何银行（含“对比工行和中行”也保留联网搜索）；
    4. 未出现显式联网、新闻、涨跌原因分析、跨行比较等需求。
    """
    active = {
        str(name or "").strip()
        for name in (active_icbc_tools or ())
        if str(name or "").strip().startswith("icbc_")
    }
    if not active:
        return False
    raw = str(text or "").strip()
    if not raw:
        return False
    if _mentions_any_other_bank(raw):
        return False
    low = raw.lower()
    if any(kw in low for kw in _WEB_SEARCH_KEEP_KEYWORDS):
        return False
    if not should_hint_icbc_tools(raw, extra_currencies=extra_currencies):
        return False
    if any(kw in raw for kw in _LOCAL_ALERT_ONLY_KEYWORDS):
        return True
    return "icbc_query_rate" in active and (
        _mentions_currency(raw, extra_currencies)
        or any(
            kw in raw
            for kw in ("牌价", "购汇价", "结汇价", "实时汇率", "今日汇率", "汇率汇总")
        )
    )
