"""提醒相关的纯逻辑：防刷屏、免打扰、波动加速与转折识别。

本模块不依赖 AstrBot，所有函数只操作传入的字典与数值，便于单独测试。
"""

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
    for key in ("anti_spam", "quiet_enabled", "volatility"):
        if key in raw:
            result[key] = bool(raw[key])
    try:
        hours = float(raw.get("repeat_hours", result["repeat_hours"]))
        if 0 <= hours <= 72:
            result["repeat_hours"] = hours
    except (TypeError, ValueError):
        pass
    if parse_quiet_range(f"{raw.get('quiet_start', '')}-{raw.get('quiet_end', '')}"):
        result["quiet_start"] = parse_hhmm(raw["quiet_start"]).strftime("%H:%M")
        result["quiet_end"] = parse_hhmm(raw["quiet_end"]).strftime("%H:%M")
    return result


def validate_notify_patch(patch: dict) -> dict:
    """校验会话设置的局部更新，返回规范化后的字段；非法时抛出 ValueError。"""
    if not isinstance(patch, dict):
        raise ValueError("提醒设置格式不正确。")
    clean = {}
    for key in ("anti_spam", "quiet_enabled", "volatility"):
        if key in patch:
            clean[key] = bool(patch[key])
    if "repeat_hours" in patch:
        try:
            hours = float(patch["repeat_hours"])
        except (TypeError, ValueError):
            raise ValueError("重复提醒间隔必须是数字。") from None
        if not 0 <= hours <= 72:
            raise ValueError("重复提醒间隔应在 0 到 72 小时之间。")
        clean["repeat_hours"] = hours
    if "quiet_start" in patch or "quiet_end" in patch:
        rng = parse_quiet_range(
            f"{patch.get('quiet_start', '')}-{patch.get('quiet_end', '')}"
        )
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
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是数字。") from None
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
    threshold = float(rule.get("threshold", 0))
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
        f"汇率提醒: {name} {type_name}为 {price}，已{condition}设定的阈值 {threshold}！"
    )


# ---------- 免打扰汇总 ----------


def new_digest(settings: dict, now: datetime) -> dict:
    return {
        "range": f"{settings.get('quiet_start')}-{settings.get('quiet_end')}",
        "since": now.strftime(TIME_FMT),
        "rules": {},
        "events": [],
    }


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
    return True


def digest_add_event(digest: dict, now: datetime, line: str) -> None:
    events = digest.setdefault("events", [])
    events.append(f"{now.strftime('%H:%M')} {line}")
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

    # 保留期外的数据只留最后一条，作为窗口计算的基准价
    cutoff = (now - timedelta(hours=TICK_RETENTION_HOURS)).strftime(TIME_FMT)
    old = [i for i, item in enumerate(ticks) if item.get("time", "") < cutoff]
    if len(old) > 1:
        del ticks[: old[-1]]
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
    base = ticks[0]
    for item in ticks:
        if item.get("time", "") <= start:
            base = item
        else:
            break
    current = ticks[-1]

    def pct(key: str) -> float:
        try:
            old, new = float(base[key]), float(current[key])
        except (KeyError, TypeError, ValueError):
            return 0.0
        if old <= 0 or new <= 0:
            return 0.0
        return (new - old) / old * 100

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


def update_mode(
    vstate: dict, change_abs: float, now: datetime, params: dict, eligible: bool
) -> str | None:
    """根据窗口涨跌幅切换加速模式。返回 enter / exit / timeout / None。"""
    now_str = now.strftime(TIME_FMT)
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
            since = now
        if now - since >= timedelta(minutes=params["max_fast_minutes"]):
            vstate.update(
                mode="normal", since="", calm_checks=0, cooldown_until=cooldown_until
            )
            return "timeout"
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

    if not eligible or change_abs < params["trigger_pct"]:
        return None
    if vstate.get("cooldown_until") and now_str < vstate["cooldown_until"]:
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
    if price <= 0:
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
