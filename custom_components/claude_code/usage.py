"""接收各电脑推送的按小时用量：导入长期统计、重算全部电脑的合计。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_list_statistic_ids,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import dashboard
from .const import (
    DATA_VERSION,
    DETAIL_KINDS,
    DETAIL_VERSION,
    DOMAIN,
    EPOCH,
    HOUR,
    KINDS,
    LABELS,
    MAX_HOURS,
    MAX_MODELS,
    MODEL_FIELDS,
    MODEL_KINDS,
    MODEL_SOURCE,
    TOTAL_NAME,
    SUM_KIND,
    TOTAL_SOURCE,
    UNITS,
)

_LOGGER = logging.getLogger(__name__)

_COST = MODEL_FIELDS.index("cost")


@dataclass
class Runtime:
    """集成运行时的状态。

    data 存在 .storage/claude_code：
    devices 记每台电脑的显示名和最近一次全量推送时的 DATA_VERSION / DETAIL_VERSION，
    还有它用过的模型 models（{模型: 有没有单价}）；
    retired 是换过 id 的旧设备，不再算进合计和仪表盘。
    """

    store: Store[dict[str, Any]]
    data: dict[str, Any]
    # 一次只处理一个推送：合计要读其他电脑已经写进数据库的值
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _hour(value: Any) -> datetime:
    t = dt_util.parse_datetime(str(value))
    if t is None or t.tzinfo is None or t.minute or t.second or t.microsecond:
        raise vol.Invalid(f"不是带时区的整点时间：{value}")
    return dt_util.as_utc(t)


def _check(payload: dict[str, Any]) -> dict[str, Any]:
    start, end = payload["start"], payload["end"]
    if not start <= end <= start + MAX_HOURS * HOUR:
        raise vol.Invalid("start / end 不对")
    for usage in (payload, *payload.get("models", {}).values()):
        hours = {}
        for key, counts in usage["hours"].items():
            t = _hour(key)
            if not start <= t <= end:
                raise vol.Invalid(f"{key} 不在 start 和 end 之间")
            hours[t] = counts
        usage["hours"] = hours
    return payload


_DEVICE = vol.All(str, vol.Length(max=64), vol.Match(r"^[a-z0-9]+(_[a-z0-9]+)*$"))


def _counts(size: int) -> vol.All:
    return vol.All([vol.All(int, vol.Range(min=0))], vol.Length(min=size, max=size))


_COUNTS = _counts(len(KINDS))
_MODEL_COUNTS = _counts(len(MODEL_FIELDS))

# 推送格式：hours 里只放有用量的小时，start 到 end（含）之间没列出的小时算 0；
# base 是 start 之前的累计 token 数，各类型的顺序同 KINDS。
# models 是按模型的明细（顺序同 MODEL_FIELDS），旧版脚本不带
PAYLOAD = vol.All(
    vol.Schema(
        {
            vol.Required("device"): _DEVICE,
            vol.Required("name"): vol.All(str, vol.Strip, vol.Length(min=1, max=64)),
            vol.Required("start"): _hour,
            vol.Required("end"): _hour,
            vol.Required("base"): _COUNTS,
            vol.Required("hours"): {str: _COUNTS},
            vol.Optional("models"): vol.All(
                # 单独成 Schema：外层会丢掉不认识的键，模型名不对时要报错，不能悄悄少算
                vol.Schema({_DEVICE: {vol.Required("base"): _MODEL_COUNTS, vol.Required("hours"): {str: _MODEL_COUNTS}}}),
                vol.Length(max=MAX_MODELS),
            ),
            vol.Optional("full", default=False): bool,
            # 设备 id 变了时带上旧 id，旧统计会被删掉
            vol.Optional("replaces"): _DEVICE,
            vol.Optional("version"): int,
        },
        extra=vol.REMOVE_EXTRA,
    ),
    _check,
)


def _statistic_ids(device: str) -> list[str]:
    return [f"{DOMAIN}:{kind}_{device}" for kind in KINDS]


def _model_statistic_id(kind: str, model: str, device: str) -> str:
    return f"{MODEL_SOURCE}:{kind}_{model}_{device}"


def _model_name(model: str, priced: bool) -> str:
    """opus_5_5 → Opus 5.5；没有单价的标出来，免得以为费用里已经算了它。"""
    family, *version = model.split("_")
    name = f"{family.capitalize()} {'.'.join(version)}".strip()
    return name if priced else f"{name}（无单价）"


@dataclass
class _Series:
    """要写进一条统计的累计值，单位已换算好。"""

    name: str
    kind: str
    rows: list[tuple[datetime, float]]


def _accumulate(usage: dict[str, Any], times: list[datetime]) -> list[list[int]]:
    """每个整点的累计值；没列出的小时没有用量，累计不变。"""
    running = list(usage["base"])
    rows = []
    for t in times:
        if values := usage["hours"].get(t):
            running = [a + b for a, b in zip(running, values, strict=True)]
        rows.append(running)
    return rows


def _hours(start: datetime, end: datetime) -> list[datetime]:
    return [start + i * HOUR for i in range((end - start) // HOUR + 1)]


def _device_series(payload: dict[str, Any], times: list[datetime], priced: dict[str, bool]) -> dict[str, _Series]:
    """把一次推送展开成这台电脑的各条统计；priced 是各模型有没有单价。"""
    device, name = payload["device"], payload["name"]
    series = {}

    def put(statistic_id: str, label: str, kind: str, sums) -> None:
        series[statistic_id] = _Series(
            f"{label} {LABELS[kind]}", kind, [(t, s / UNITS[kind][0]) for t, s in zip(times, sums, strict=True)]
        )

    rows = _accumulate(payload, times)
    for i, kind in enumerate(KINDS):
        put(f"{DOMAIN}:{kind}_{device}", name, kind, [r[i] for r in rows])
    if "models" not in payload:
        return series

    models = {model: _accumulate(usage, times) for model, usage in payload["models"].items()}
    for kind in DETAIL_KINDS:
        i = MODEL_FIELDS.index(kind)
        put(f"{DOMAIN}:{kind}_{device}", name, kind, [sum(m[j][i] for m in models.values()) for j in range(len(times))])
    for model, rows in models.items():
        label = f"{name} {_model_name(model, priced[model])}"
        put(_model_statistic_id("cost", model, device), label, "cost", [r[_COST] for r in rows])
        put(_model_statistic_id("tokens", model, device), label, "tokens", [sum(r[:_COST]) for r in rows])
    return series


async def _async_write(hass: HomeAssistant, series: dict[str, _Series], start: datetime, end: datetime) -> None:
    """导入统计，只写数据库里没有或不一样的小时，等真正写完才返回。

    没有用量的小时也要有一行：缺行的话图表会把柱子画宽，看着像连用了好几个小时。
    开始使用之前（累计还是 0）的不写。
    """
    instance = get_instance(hass)
    stored = await instance.async_add_executor_job(
        statistics_during_period, hass, start, end + HOUR, set(series), "hour", None, {"sum"}
    )
    for statistic_id, item in series.items():
        existing = {r["start"]: r["sum"] for r in stored.get(statistic_id, [])}
        rows = []
        for i, (t, value) in enumerate(item.rows):
            value = round(value, 6)
            old = existing.get(t.timestamp())
            changed = value != 0 if old is None else round(old, 6) != value
            # 最后一行总是写，改了显示名时靠它更新到统计里
            if changed or i == len(item.rows) - 1:
                rows.append({"start": t, "sum": value})
        async_add_external_statistics(
            hass,
            {
                "statistic_id": statistic_id,
                "source": statistic_id.split(":", 1)[0],
                "name": item.name,
                "unit_of_measurement": UNITS[item.kind][1],
                "unit_class": None,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
            },
            rows,
        )
    # 导入是排队执行的
    await instance.async_block_till_done()


async def async_push(hass: HomeAssistant, runtime: Runtime, payload: dict[str, Any]) -> dict[str, Any]:
    device, start, end = payload["device"], payload["start"], payload["end"]
    times = _hours(start, end)
    devices = runtime.data.setdefault("devices", {})
    retired = runtime.data.setdefault("retired", [])
    info = devices.get(device, {})
    # 旧版脚本不带明细，以前记下的留着
    models = dict(info.get("models", {}))
    if "models" in payload:
        for model in models:
            # 日志被删后整个模型可能不再出现，写成 0 才能盖掉以前推的
            payload["models"].setdefault(model, {"base": [0] * len(MODEL_FIELDS), "hours": {}})
        for model, usage in payload["models"].items():
            cost = usage["base"][_COST] or any(v[_COST] for v in usage["hours"].values())
            models[model] = models.get(model, False) or bool(cost)
    await _async_write(hass, _device_series(payload, times, models), start, end)

    devices[device] = info = {
        **info,
        "name": payload["name"],
        "models": models,
        # 在诊断信息里看各电脑还在不在推、脚本是哪个版本
        "last_push": dt_util.utcnow().isoformat(),
        "client_version": payload.get("version"),
    }
    if device in retired:
        retired.remove(device)
    result: dict[str, Any] = {"imported": len(times)}

    old = payload.get("replaces")
    if old and old != device and old not in retired:
        retired.append(old)
        old_info = devices.pop(old, {})
        latest = _accumulate(payload, times)[-1]
        if await _async_clear_if_covered(hass, old, old_info, latest):
            result["cleared"] = old
        else:
            result["message"] = f"旧设备 {old} 的累计比这次推送的多（本地缓存可能丢过），没有删除，请确认后手动清理"
            _LOGGER.warning("Kept statistics of replaced device %s: they exceed the new totals", old)
    await runtime.store.async_save(runtime.data)

    await _async_update_totals(hass, runtime, start, end)
    # 合计也算完才记成全量完成；中途出错的话，下次推送还会要求全量，把合计补齐
    if payload["full"]:
        info["data_version"] = DATA_VERSION
        if "models" in payload:
            info["detail_version"] = DETAIL_VERSION
        await runtime.store.async_save(runtime.data)
    result["full_needed"] = info.get("data_version") != DATA_VERSION or (
        "models" in payload and info.get("detail_version") != DETAIL_VERSION
    )
    await async_refresh_dashboard(hass, runtime)
    return result


def _retired_ids(runtime: Runtime) -> set[str]:
    return {
        f"{DOMAIN}:{kind}_{device}" for device in runtime.data.get("retired", []) for kind in KINDS + DETAIL_KINDS
    }


def _models(runtime: Runtime) -> dict[str, bool]:
    """所有电脑用过的模型和有没有单价；有一台的脚本认识这个模型就算有。"""
    models: dict[str, bool] = {}
    for info in runtime.data.get("devices", {}).values():
        for model, priced in info.get("models", {}).items():
            models[model] = models.get(model, False) or priced
    return models


async def _async_clear_if_covered(hass: HomeAssistant, old: str, info: dict[str, Any], latest: list[int]) -> bool:
    """新 id 的累计不少于旧 id 才删旧的：本地缓存丢过时，HA 里的旧数据可能是唯一一份。"""
    instance = get_instance(hass)
    ids = _statistic_ids(old)
    stats = await instance.async_add_executor_job(
        statistics_during_period, hass, EPOCH, None, set(ids), "month", None, {"sum"}
    )
    for statistic_id, kind, total in zip(ids, KINDS, latest, strict=True):
        if (rows := stats.get(statistic_id)) and (rows[-1]["sum"] or 0) > total / UNITS[kind][0] + 1e-6:
            return False
    if stats:
        details = [f"{DOMAIN}:{kind}_{old}" for kind in DETAIL_KINDS]
        details += [_model_statistic_id(kind, model, old) for kind in MODEL_KINDS for model in info.get("models", {})]
        instance.async_clear_statistics(ids + details)
    return True


async def _async_update_totals(hass: HomeAssistant, runtime: Runtime, start: datetime, end: datetime) -> None:
    """全部电脑合计 = 每个整点各电脑累计值之和，按模型的合计也一样。

    只重算这次推送覆盖的时段就够了：哪台电脑的数据变了，它推送时会把受影响的时段重算一遍。
    """
    instance = get_instance(hass)
    listed = {s["statistic_id"] for s in await async_list_statistic_ids(hass, statistic_type="sum")}
    retired = _retired_ids(runtime)
    devices = runtime.data.get("devices", {})
    # 合计的统计 id → (显示名, 类型, {各电脑的统计 id: 换算到合计单位的倍数})
    groups: dict[str, tuple[str, str, dict[str, float]]] = {}
    for kind in KINDS + DETAIL_KINDS:
        members = {i: 1.0 for i in listed if i.startswith(f"{DOMAIN}:{kind}_") and i not in retired}
        groups[f"{TOTAL_SOURCE}:{kind}"] = (f"{TOTAL_NAME} {LABELS[kind]}", kind, members)
    # 四类单位不同（输入是千），先换算成合计的单位再相加
    groups[f"{TOTAL_SOURCE}:{SUM_KIND}"] = (
        f"{TOTAL_NAME} {LABELS[SUM_KIND]}",
        SUM_KIND,
        {i: UNITS[kind][0] / UNITS[SUM_KIND][0] for kind in KINDS for i in groups[f"{TOTAL_SOURCE}:{kind}"][2]},
    )
    for model, priced in _models(runtime).items():
        for kind in MODEL_KINDS:
            members = {
                _model_statistic_id(kind, model, d): 1.0 for d, info in devices.items() if model in info.get("models", {})
            }
            groups[f"{TOTAL_SOURCE}:{kind}_{model}"] = (_model_name(model, priced), kind, members)
    groups = {i: group for i, group in groups.items() if group[2]}
    hosts = {i for _, _, members in groups.values() for i in members}
    if not hosts:
        return

    def query(start_time: datetime, end_time: datetime | None, period: str, types: set[str]):
        return statistics_during_period(hass, start_time, end_time, hosts, period, None, types)

    # 按月汇总不带结束时间，最后一个月的 sum 就是最新累计值
    months = await instance.async_add_executor_job(query, EPOCH, None, "month", {"sum"})
    if not groups.keys() <= listed:
        # 有第一次生成的合计，从所有电脑里最早的数据算起
        if firsts := [rows[0]["start"] for rows in months.values() if rows]:
            first = dt_util.utc_from_timestamp(min(firsts)).replace(minute=0, second=0, microsecond=0)
            start = min(start, first)
    during = await instance.async_add_executor_job(query, start, end + HOUR, "hour", {"sum", "change"})

    times = _hours(start, end)
    series = {}
    for total_id, (name, kind, members) in groups.items():
        totals = [0.0] * len(times)
        for statistic_id, scale in members.items():
            rows = [r for r in during.get(statistic_id, []) if r.get("sum") is not None]
            # 缺行的小时（比如电脑关机时）累计值沿用前一行的：第一行之前的由它的累计减去增量得到（还没开始用就是 0）；
            # 一条都没有，说明这段时间里没用过，沿用它最后的累计值
            if rows:
                last = rows[0]["sum"] - (rows[0].get("change") or 0.0)
            else:
                last = (months.get(statistic_id) or [{}])[-1].get("sum") or 0.0
            by_hour = {r["start"]: r["sum"] for r in rows}
            for j, t in enumerate(times):
                last = by_hour.get(t.timestamp(), last)
                totals[j] += last * scale
        series[total_id] = _Series(name, kind, list(zip(times, totals, strict=True)))
    await _async_write(hass, series, start, end)


async def async_refresh_dashboard(hass: HomeAssistant, runtime: Runtime) -> None:
    retired = _retired_ids(runtime)
    names = {
        s["statistic_id"]: s.get("name") or s["statistic_id"]
        for s in await async_list_statistic_ids(hass, statistic_type="sum")
        if s["statistic_id"].startswith((DOMAIN + ":", TOTAL_SOURCE + ":")) and s["statistic_id"] not in retired
    }
    await dashboard.async_update(hass, names)
