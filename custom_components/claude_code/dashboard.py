"""Claude Code 仪表盘：设置里有 claude-code 仪表盘就沿用它，没有就由集成自己提供一个。"""

from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.lovelace.const import LOVELACE_DATA, ConfigNotFound
from homeassistant.components.lovelace.dashboard import LovelaceStorage
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DASHBOARD,
    DASHBOARD_ICON,
    DASHBOARD_STORAGE_ID,
    DASHBOARD_VERSION,
    DASHBOARD_VERSION_KEY,
    DATE_COLLECTION,
    DOMAIN,
    KINDS,
    LABELS,
    MODEL_KINDS,
    SUM_KIND,
    TITLE,
    TOTAL_NAME,
    TOTAL_SOURCE,
    UNITS,
)

_LOGGER = logging.getLogger(__name__)


@callback
def async_register_panel(hass: HomeAssistant) -> bool:
    """设置里没有 claude-code 仪表盘时注册集成自己的，返回是否注册了。"""
    data = hass.data.get(LOVELACE_DATA)
    if data is None or DASHBOARD in data.dashboards:
        return False
    data.dashboards[DASHBOARD] = LovelaceStorage(hass, {
        "id": DASHBOARD_STORAGE_ID,
        "url_path": DASHBOARD,
        "title": TITLE,
        "icon": DASHBOARD_ICON,
        "show_in_sidebar": True,
        "require_admin": False,
        "mode": "storage",
    })
    frontend.async_register_built_in_panel(
        hass, "lovelace", sidebar_title=TITLE, sidebar_icon=DASHBOARD_ICON,
        frontend_url_path=DASHBOARD, config={"mode": "storage"},
    )
    return True


@callback
def async_remove_panel(hass: HomeAssistant) -> None:
    frontend.async_remove_panel(hass, DASHBOARD)
    if data := hass.data.get(LOVELACE_DATA):
        data.dashboards.pop(DASHBOARD, None)


async def async_update(hass: HomeAssistant, names: dict[str, str]) -> None:
    """仪表盘还是旧版布局、或有电脑或模型没出现在图表里时，重新生成；手改过的布局只在这两种情况下被覆盖。

    names 是各电脑和合计的统计 id → 显示名。
    """
    data = hass.data.get(LOVELACE_DATA)
    if data is None or (dashboard := data.dashboards.get(DASHBOARD)) is None:
        return
    # id 是哈希，按显示名排，图例顺序才有规律
    ids = sorted(names, key=lambda i: (names[i].lower(), i))
    # 固定的合计图删掉就删掉了，只有新电脑和新模型才值得重新生成
    prefixes = tuple(f"{DOMAIN}:{k}_" for k in ("cost", *KINDS)) + tuple(f"{TOTAL_SOURCE}:{k}_" for k in MODEL_KINDS)
    required = [i for i in ids if i.startswith(prefixes)]
    try:
        current = await dashboard.async_load(False)
    except ConfigNotFound:
        current = None
    if (
        current
        and current.get(DASHBOARD_VERSION_KEY, 1) >= DASHBOARD_VERSION
        and all(f'"{i}"' in json.dumps(current) for i in required)
    ):
        return
    try:
        await dashboard.async_save(_build(ids))
    except HomeAssistantError as err:
        _LOGGER.warning("Cannot update dashboard %s: %s", DASHBOARD, err)


def _build(ids: list[str]) -> dict[str, Any]:
    # 标题放在单独的 heading 里：图表自带标题时右上角会出现跳 HA 历史页的箭头，
    # 而外部统计不是实体，那个页面只会显示「未找到实体」
    def heading(kind: str, label: str | None = None) -> dict[str, Any]:
        _, unit, unit_cn = UNITS[kind]
        text = f"{label or LABELS[kind]} · {unit}（{unit_cn}）"
        return {"type": "heading", "heading": text, "heading_style": "subtitle"}

    def totals(kind: str) -> list[str]:
        return [f"{TOTAL_SOURCE}:{kind}"]

    def devices(kind: str) -> list[str]:
        return [i for i in ids if i.startswith(f"{DOMAIN}:{kind}_")]

    def models(kind: str) -> list[str]:
        return [i for i in ids if i.startswith(f"{TOTAL_SOURCE}:{kind}_")]

    def graph(entities: list[str], stack: bool = False, **options: Any) -> dict[str, Any]:
        return {
            "type": "statistics-graph",
            "entities": entities,
            "stat_types": ["change"],
            # 模型多，并排画柱子会细得看不清
            "chart_type": "bar-stack" if stack else "bar",
            "grid_options": {"columns": "full"},
            **options,
        }

    # 每组是 (标题, [(小标题, 统计 id, 是否堆叠)])
    groups = [
        (TOTAL_NAME, [(heading(k), totals(k), False) for k in KINDS]),
        ("各电脑", [(heading(k), devices(k), False) for k in KINDS]),
    ]
    # 费用放最前面；还没有电脑推过按模型的明细时，相关的图先不放
    detailed = f"{TOTAL_SOURCE}:cost" in ids
    ttl = (heading("write_5m", "缓存写入按保留时长"), totals("write_5m") + totals("write_1h"), True)
    if detailed:
        groups[0][1].insert(0, (heading("cost"), totals("cost"), False))
        groups[0][1].append(ttl)
        groups[1][1].insert(0, (heading("cost"), devices("cost"), False))
        groups.insert(1, ("按模型", [(heading(k), models(k), True) for k in MODEL_KINDS]))

    # 每组一行，左边按天，右边按周
    overview = [
        {
            "type": "grid",
            "cards": [{"type": "heading", "heading": f"{group} · {title}"}]
            + [c for h, e, s in charts for c in (h, graph(e, s, period=period, days_to_show=days))],
        }
        for group, charts in groups
        for title, period, days in (("按天（近 30 天）", "day", 30), ("按周（近半年）", "week", 182))
    ]
    # 最上面是今天、本周、本月、上月的数字，每个时段一列：费用在上，token 总数在下
    # token 总数由各电脑的四类 token 算出，升级后要等第一次推送才生成，而仪表盘在重启时就重建了，
    # 所以有 token 数据就放，最多一小时后有数字
    shown = [
        (kind, label, icon, unit)
        for kind, label, icon, unit, ok in (
            ("cost", "费用 (USD)", "mdi:currency-usd", None, detailed),
            # 写成 M tokens 时，手机上四位数的月用量会被截断
            (SUM_KIND, "token", "mdi:counter", "M", f"{TOTAL_SOURCE}:input" in ids),
        )
        if ok
    ]
    if shown:
        overview.insert(0, {
            "type": "grid",
            "column_span": 2,
            "cards": [{"type": "heading", "heading": f"{TOTAL_NAME} · 本期用量"}] + [
                {
                    "type": "vertical-stack",
                    "grid_options": {"columns": 6},
                    "cards": [
                        {
                            "type": "statistic",
                            "entity": f"{TOTAL_SOURCE}:{kind}",
                            "name": f"{name} · {label}",
                            "icon": icon,
                            "stat_type": "change",
                            "period": {"calendar": {"period": period, "offset": offset}},
                            **({"unit": unit} if unit else {}),
                        }
                        for kind, label, icon, unit in shown
                    ],
                }
                for name, period, offset in (("今天", "day", 0), ("本周", "week", 0), ("本月", "month", 0), ("上月", "month", -1))
            ],
        })
    # 历史页：用日期选择器任意翻看某天 / 周 / 月 / 年，图表粒度随选择自动变（一天按小时，一年按月）
    # 每类上面是合计，下面按电脑分开；费用和 token 总数另有按模型的
    selection = {"energy_date_selection": True, "collection_key": DATE_COLLECTION}

    def column(*cards: dict[str, Any]) -> dict[str, Any]:
        return {"type": "vertical-stack", "grid_options": {"columns": 12}, "cards": list(cards)}

    def pair(kind: str) -> dict[str, Any]:
        return column(heading(kind), graph(totals(kind), **selection), graph(devices(kind), **selection))

    columns = [pair(k) for k in KINDS]
    if detailed:
        by_model = [c for k in MODEL_KINDS for c in (heading(k, f"{LABELS[k]}按模型"), graph(models(k), True, **selection))]
        columns = [pair("cost"), column(*by_model), *columns, column(ttl[0], graph(ttl[1], True, **selection))]

    history = [{
        "type": "grid",
        "column_span": 2,
        "cards": [
            {"type": "energy-date-selection", "collection_key": DATE_COLLECTION, "grid_options": {"columns": "full"}},
            *columns,
        ],
    }]
    return {
        "title": TITLE,
        DASHBOARD_VERSION_KEY: DASHBOARD_VERSION,
        "views": [
            {"title": "概览", "path": "usage", "type": "sections", "max_columns": 2, "sections": overview},
            {"title": "历史", "path": "history", "type": "sections", "max_columns": 2, "sections": history},
        ],
    }
