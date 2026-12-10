# catalog-gate

**简体中文** · [English](README.en.md)

本地 **TNS** 与 **VSX** 星表、跨进程限流器，以及给瞬变管线用的失败关闭
（fail-closed）新鲜度契约。

瞬变核验管线每个候选都要问一句：*「这个位置 N 角秒内有没有已知的 TNS 天体或
VSX 变星？」* 每个候选都去查在线 API 是不可扩展的：一夜能排几万个问题，
共享限流器把它们串行化，API 早在批次跑完之前就回 HTTP 429 了。

视场是固定的，天体也不会动，所以答案可以缓存：每个观测场一次 box/cone 查询、
每个天体一辈子一次详情请求，之后每个候选都是本地大圆距离判断。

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

`rows is None` 表示下列之一：

- 位置在全部已编目锥之外；
- 该锥从未列过，或列出的时间早于 `max_age_hours`；
- 数据库读不了。

**绝不能**把 `None` 读成*「没有已知天体」*。从一个无法证明日期的星表给出这个答案，
正是本包要防止的「静默假清白」。成功时也会返回 reason 字符串，方便记录是哪个来源
回答的。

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

槽位是原子预留的，两个进程不可能都认为自己占到了同一个间隔。调用方在截止时间内
拿不到槽位会得到异常，而不是悄悄猛打 API。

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

覆盖：包围盒预筛对照暴力扫描（含 RA 接缝与两极）、覆盖/年龄的拒绝分支、
VSX 响应解析、跨进程限流的原子性。

## 来源

从 MHP/SCANN 瞬变巡天管线抽出。不含凭据、天文台专属端点或数据；
TNS key 运行时从环境读取。

## 许可证

MIT，见 [LICENSE](LICENSE)。
