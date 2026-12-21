"""Claude Code 用量集成的常量。"""

from datetime import UTC, datetime, timedelta

DOMAIN = "claude_code"
TITLE = "Claude Code"

KINDS = ("input", "output", "cache_write", "cache_read")
LABELS = {"input": "输入", "output": "输出", "cache_write": "缓存写入", "cache_read": "缓存读取"}
# 原始数字位数太多不好读：输入量小用千，其余用百万
UNITS = {
    "input": (1e3, "K tokens", "千"),
    "output": (1e6, "M tokens", "百万"),
    "cache_write": (1e6, "M tokens", "百万"),
    "cache_read": (1e6, "M tokens", "百万"),
}
# 推送里带了按模型的明细时，每台电脑多记这几类；费用由推送脚本按 API 官方价折算
DETAIL_KINDS = ("cost", "write_5m", "write_1h")
# 推送里每个模型每小时的数组，顺序固定；cost 的单位是百万分之一美元
MODEL_FIELDS = ("input", "output", "write_5m", "write_1h", "cache_read", "cost")
# 每个模型记两类：费用和 token 总数（不分输入输出和缓存）
MODEL_KINDS = ("cost", "tokens")
LABELS |= {"cost": "折合费用", "write_5m": "缓存写入 5 分钟", "write_1h": "缓存写入 1 小时", "tokens": "token 总数"}
UNITS |= {
    "cost": (1e6, "USD", "美元，按 API 官方价"),
    "write_5m": (1e6, "M tokens", "百万"),
    "write_1h": (1e6, "M tokens", "百万"),
    "tokens": (1e6, "M tokens", "百万"),
}
# 全部电脑四类 token 相加，单独一条合计，不分电脑：claude_code_total:tokens
SUM_KIND = "tokens"
# 每台电脑一组 claude_code:<类型>_<设备 id>；合计用单独的来源，各电脑的统计列表里就不会混进它
TOTAL_SOURCE = "claude_code_total"
TOTAL_NAME = "全部电脑"
# 各电脑按模型的明细 claude_code_model:<类型>_<模型>_<设备 id>，只用来算合计 claude_code_total:<类型>_<模型>
MODEL_SOURCE = "claude_code_model"
# 改了统计的格式（如单位）就加一，各电脑下次推送时会被要求全量重推
DATA_VERSION = 2
# 同上，只管按模型的明细；旧版脚本不带明细，不受影响
DETAIL_VERSION = 1

DASHBOARD = "claude-code"
DASHBOARD_ICON = "mdi:robot-outline"
# 设置里没有 claude-code 仪表盘时，集成自己提供一个，配置存在 .storage/lovelace.<这个 id>
DASHBOARD_STORAGE_ID = "claude_code_usage"
# 改了仪表盘布局就加一，下次推送时会把旧布局换掉
DASHBOARD_VERSION = 7
DASHBOARD_VERSION_KEY = "cc_usage_version"
# 历史页的日期选择器和图表靠这个 key 联动，不用默认 key，免得和能源面板的日期互相影响
DATE_COLLECTION = "energy_claude_code"

HOUR = timedelta(hours=1)
EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
# 一次最多接收三年的小时数据，防止误传超大请求
MAX_HOURS = 3 * 366 * 24
MAX_MODELS = 50
