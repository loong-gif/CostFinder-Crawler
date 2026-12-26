from __future__ import annotations

# 实测 3633 个事件的用时：中位数 2 秒、95% 107 秒、99% 381 秒；最长 54 分钟，是 nakedmd 等 /collections/ 页面逐个渲染商品链接。

# 没有历史用时记录的事件的预估，约为最近 14 天事件用时的 95 分位（107 秒）
DEFAULT_ESTIMATE_SECONDS = 120
# 单个事件上限的下限：远高于 99 分位（381 秒），正常事件不会被截断
MIN_EVENT_LIMIT_SECONDS = 600
# 单个事件上限的上限：40 分钟，低于实测最长的 54 分钟，长页面逐个渲染商品链接的事件到此停止
MAX_EVENT_LIMIT_SECONDS = 2400
# 超过上限后先 SIGTERM，等待这么多秒仍未退出再 SIGKILL，给浏览器与渲染槽位释放的时间
EVENT_KILL_GRACE_SECONDS = 30


def estimate(seconds: float | None) -> float:
    """开始一个事件前预估它需要的秒数；没有历史用时时取默认预估。
    历史预估封顶在单项上限，避免超长记录导致事件永远进不了有截止时间的任务。"""
    return DEFAULT_ESTIMATE_SECONDS if seconds is None else min(seconds, MAX_EVENT_LIMIT_SECONDS)


def event_limit(seconds: float | None) -> float:
    """单个事件的运行上限：上次用时的 2 倍，限制在 MIN 与 MAX 之间；没有历史用时时取 MIN。"""
    if seconds is None:
        return MIN_EVENT_LIMIT_SECONDS
    return min(MAX_EVENT_LIMIT_SECONDS, max(MIN_EVENT_LIMIT_SECONDS, 2 * seconds))
