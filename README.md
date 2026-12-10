# catalog-gate

**简体中文** · [English](README.en.md)

本地 **TNS** 与 **VSX** 星表、跨进程限流器，以及给瞬变管线用的失败关闭
（fail-closed）新鲜度契约。

瞬变核验管线每个候选都要问一句：*「这个位置 N 角秒内有没有已知的 TNS 天体或
VSX 变星？」* 每个候选都去查在线 API 是不可扩展的：一夜能排几万个问题，
共享限流器把它们串行化，API 早在批次跑完之前就回 HTTP 429 了。

视场是固定的，天体也不会动，所以答案可以缓存：每个观测场做一次区域查询
（cone search），每个天体只查一次详情，之后每个候选都是本地大圆距离判断。

## 安装

```bash
pip install -e .
pip install -e ".[test]"   # pytest
```

Python 3.10+，只用标准库（无运行时依赖）。

## 失败关闭契约

新鲜度规则不是「假定」，而是由调用方使用的 API 强制执行：

```python
from catalog_gate import trusted_cone_search

rows, reason = trusted_cone_search(
    ra_deg, dec_deg,
    radius_arcsec=10.0,
    max_age_hours=36.0,
)

if rows is None:
    # 星表对这个位置不构成证据。
    # 去查在线 TNS API；那边也失败就失败关闭。
    rows = live_tns_query(...)
else:
    # 有日期、有覆盖的答案。reason 说明是哪个来源回答的。
    ...
```

`rows is None` 表示星表不能为这个位置作证，可能是：

- 位置不在任何已缓存的锥内；
- 该锥从未查询过，或数据早于 `max_age_hours`；
- 数据库读不了。

这时应查询在线 TNS/VSX API；如果在线查询也失败，就把结果当作「未知」并保留原因。
不要因为星表返回 `None` 就认为「附近没有已知天体」。
成功时也会返回 reason 字符串，说明是哪个来源回答的。

VSX 遵循同一契约：`catalog_gate.vsx_catalogue.trusted_cone_search`。

## 跨进程限流

所有访问同一 API 的进程可以通过一个小 SQLite 文件共享同一个间隔预算：

```python
from catalog_gate import CrossProcessIntervalLimiter

limiter = CrossProcessIntervalLimiter()   # 默认共享 SQLite 文件
reservation = await limiter.acquire(
    "tns", min_interval_seconds=4.0, max_wait_seconds=120.0,
)
```

多个进程同时申请时，只有一个能拿到这个时间片：预留记录写在同一个 SQLite 文件里，
不会出现两个进程都以为自己拿到了同一个间隔。截止时间内拿不到会抛异常，
而不是继续请求 API。

## 路径与配置

代码不假定任何工作区布局。环境变量：

| 变量 | 默认 | 含义 |
|---|---|---|
| `CATALOG_GATE_STATE_DIR` | `./runtime/state` | 星表与限流 SQLite 文件所在目录 |
| `CATALOG_RATE_LIMIT_DB` | `<state>/catalog_rate_limits.sqlite3` | 限流数据库覆盖 |
| `TNS_ENV_PATH` | `./.env` | 提供 `TNS_API_KEY` 的文件（key 从不写进代码） |

## 刷新 TNS 星表

`catalog_gate.tns_catalogue_sync.sync` 可断点续跑，遵守共享限流器与 TNS 的
`Retry-After`：

```python
import asyncio
from catalog_gate.tns_catalogue_sync import sync

asyncio.run(sync(interval=10.0, log=print))
```

它从 env 文件读取 `TNS_API_KEY`，每个区域做一次 `/search` box 查询，每个还没有
位置的天体做一次 `/object` 详情请求。

## 测试

```bash
pytest
```

测试覆盖：

- TNS 包围盒预筛与逐点暴力扫描结果一致（包括 RA=0 接缝和两极附近）；
- 星表未覆盖、数据过期、数据库损坏等情况都会拒绝回答；
- VSX 响应解析；
- 多个进程同时申请限流时间片时不会重复占用。

## 许可证

MIT，见 [LICENSE](LICENSE)。
