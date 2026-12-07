"""
高性能并发测试核心引擎
采用 多进程 (多核CPU绑定) + 异步协程 (aiohttp Keep-Alive 连接池) 架构
突破 Python GIL 限制，最大化单机硬件发包吞吐量
"""
import asyncio
import multiprocessing as mp
import random
import re
import time
import ssl
import json
import uuid
from dataclasses import dataclass, field, asdict
from typing import Dict, Any, Optional, List
from urllib.parse import urlencode
import aiohttp

# ---------------------------------------------------------------------------
# 请求模板: 在【每一条请求发出前】把 URL / 请求头 / 请求体里的占位符替换成动态值
#
#   {{rand:10}}         10 位随机数字(0-9)
#   {{randn:1,99999}}   区间内随机整数
#   {{alnum:12}}        12 位随机字母+数字
#   {{hex:16}}          16 位随机十六进制
#   {{uuid}}            uuid4(32 位)
#   {{phone}}           随机手机号 1[3-9]xxxxxxxxx
#   {{ts}} / {{ts_ms}}  秒级 / 毫秒级时间戳
#   {{seq}} / {{seq:6}} 进程内自增序号, 可补零到指定位数
#
# ${...} 写法等价: ${rand:10}
# 同一个占位符写两次会各自生成不同的值(每次出现都独立生成)
# ---------------------------------------------------------------------------
_PLACEHOLDER_RE = re.compile(r"\$\{([^{}]+)\}|\{\{([^{}]+)\}\}")
_DIGITS = "0123456789"
_ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_HEX = "0123456789abcdef"


def has_placeholder(text) -> bool:
    """判断一个字符串里是否含有需要动态生成的占位符"""
    return bool(text) and _PLACEHOLDER_RE.search(text) is not None


class ValueGenerator:
    """
    工作进程内的动态值生成器
    每个进程一个实例，随机源由系统熵自动播种，各进程之间不会重复同一条种子序列
    """

    def __init__(self, worker_id: int = 0, start_seq: int = 1):
        self.worker_id = worker_id
        self._rng = random.Random()
        self._seq = int(start_seq) - 1

    def render(self, text: Optional[str]) -> Optional[str]:
        if not text:
            return text
        return _PLACEHOLDER_RE.sub(self._sub, text)

    def _sub(self, m):
        spec = (m.group(1) or m.group(2) or "").strip()
        return self._expand(spec, m.group(0))

    def _expand(self, spec: str, raw: str) -> str:
        key, _, arg = spec.partition(":")
        key = key.strip().lower()
        arg = arg.strip()

        if key in ("rand", "randnum", "digits", "num", "number"):
            n = _parse_int(arg, 6, 1, 128)
            return "".join(self._rng.choice(_DIGITS) for _ in range(n))

        if key in ("randn", "randint", "range", "int"):
            pair = [p for p in arg.replace(" ", "").split(",") if p]
            if len(pair) == 2:
                try:
                    lo, hi = int(pair[0]), int(pair[1])
                    if lo > hi:
                        lo, hi = hi, lo
                    return str(self._rng.randint(lo, hi))
                except ValueError:
                    return raw
            return raw

        if key in ("alnum", "str", "string"):
            n = _parse_int(arg, 8, 1, 128)
            return "".join(self._rng.choice(_ALNUM) for _ in range(n))

        if key == "hex":
            n = _parse_int(arg, 16, 1, 128)
            return "".join(self._rng.choice(_HEX) for _ in range(n))

        if key in ("uuid", "guid"):
            return uuid.uuid4().hex

        if key in ("phone", "mobile"):
            return "1" + self._rng.choice("3456789") + "".join(
                self._rng.choice(_DIGITS) for _ in range(9))

        if key in ("ts", "timestamp", "time"):
            return str(int(time.time()))

        if key in ("ts_ms", "timestamp_ms", "ms"):
            return str(int(time.time() * 1000))

        if key in ("seq", "index", "n"):
            self._seq += 1
            pad = _parse_int(arg, 0, 0, 32)
            return str(self._seq).zfill(pad) if pad else str(self._seq)

        # 未知写法原样保留，方便在服务端日志里一眼看出写错了
        return raw


def _parse_int(arg: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(arg)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


@dataclass
class BenchmarkConfig:
    url: str
    method: str = "GET"
    headers: Dict[str, str] = field(default_factory=dict)
    body: Optional[str] = None
    # application/x-www-form-urlencoded 表单字段: [(字段名, 值模板)]
    form_fields: List[tuple] = field(default_factory=list)
    total_concurrency: int = 100       # 总并发协程数
    processes: int = 0                 # 进程数，0表示自动根据CPU核心数分配
    duration: int = 10                 # 测试持续时间(秒)
    mode: str = "constant"             # constant (恒定并发) 或 step (阶梯探测)
    step_start: int = 50               # 阶梯探测起始并发
    step_max: int = 1000               # 阶梯探测最大并发
    step_size: int = 50                # 每阶梯增加并发数
    step_interval: int = 5             # 每阶梯持续秒数
    timeout: float = 5.0               # 单次请求超时(秒)
    verify_ssl: bool = False           # 是否校验证书
    keep_alive: bool = True            # 是否保持长连接

@dataclass
class MetricSnapshot:
    timestamp: float
    current_concurrency: int
    interval_requests: int
    interval_success: int
    interval_fail: int
    interval_bytes: int
    current_qps: float
    avg_latency_ms: float
    p50_latency_ms: float
    p90_latency_ms: float
    p99_latency_ms: float
    status_codes: Dict[int, int]
    error_reasons: Dict[str, int]
    is_saturated: bool = False          # 是否检测到网站饱和/拐点


def worker_process(
    worker_id: int,
    config: BenchmarkConfig,
    concurrency_per_worker: int,
    stop_event: mp.Event,
    metric_queue: mp.Queue,
    concurrency_value: mp.Value = None,
    worker_count: int = 1
):
    """
    单个工作进程，运行独立的高性能 asyncio 事件循环
    """
    try:
        # Windows 上优先选择 selector 循环或默认
        asyncio.run(run_worker_loop(
            worker_id=worker_id,
            config=config,
            initial_concurrency=concurrency_per_worker,
            stop_event=stop_event,
            metric_queue=metric_queue,
            concurrency_value=concurrency_value,
            worker_count=worker_count
        ))
    except Exception as e:
        pass


async def http_client_task(
    session: aiohttp.ClientSession,
    config: BenchmarkConfig,
    stats: dict,
    stop_event: mp.Event,
    active_semaphore: asyncio.Semaphore,
    gen: ValueGenerator
):
    """
    单个并发协程：在生命周期内循环发起请求并记录响应统计
    带占位符的 URL / 请求头 / 请求体在每条请求发出前重新渲染，因此每条请求的值都不同
    """
    method = config.method.upper()

    # 静态部分在这里预判一次，避免每条请求重复做正则匹配
    url_tpl = config.url
    url_dynamic = has_placeholder(url_tpl)

    body_tpl = config.body
    body_dynamic = has_placeholder(body_tpl)

    form_fields = [(k, v, has_placeholder(v)) for k, v in (config.form_fields or [])]
    # 表单里全是没有占位符的固定值，就只编码一次，避免每条请求重复 urlencode
    form_static = None
    if form_fields and not any(dyn for _, _, dyn in form_fields):
        form_static = urlencode([(k, v) for k, v, _ in form_fields])

    base_headers = config.headers.copy()
    # 如果有自定义鉴权或默认头
    if "User-Agent" not in base_headers:
        base_headers["User-Agent"] = "ExtremeBench-Pro/1.0"
    header_dynamic = any(has_placeholder(v) for v in base_headers.values())

    timeout = aiohttp.ClientTimeout(total=config.timeout)
    render = gen.render

    while not stop_event.is_set():
        async with active_semaphore:
            if stop_event.is_set():
                break

            # 每条请求重新生成动态内容
            url = render(url_tpl) if url_dynamic else url_tpl
            if form_static is not None:
                data = form_static
            elif form_fields:
                data = urlencode([(k, render(v) if dyn else v) for k, v, dyn in form_fields])
            elif body_tpl is not None:
                data = render(body_tpl) if body_dynamic else body_tpl
            else:
                data = None
            headers = (
                {k: (render(v) if v and has_placeholder(v) else v) for k, v in base_headers.items()}
                if header_dynamic else base_headers
            )

            start_t = time.perf_counter()
            try:
                async with session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    data=data,
                    timeout=timeout,
                    ssl=config.verify_ssl
                ) as resp:
                    content = await resp.read()
                    latency_ms = (time.perf_counter() - start_t) * 1000.0
                    content_len = len(content)
                    status = resp.status

                    stats["req_count"] += 1
                    stats["bytes_count"] += content_len
                    stats["latencies"].append(latency_ms)
                    stats["status_codes"][status] = stats["status_codes"].get(status, 0) + 1
                    if 200 <= status < 400:
                        stats["succ_count"] += 1
                    else:
                        stats["fail_count"] += 1
            except asyncio.CancelledError:
                break
            except Exception as e:
                latency_ms = (time.perf_counter() - start_t) * 1000.0
                err_msg = type(e).__name__
                stats["req_count"] += 1
                stats["fail_count"] += 1
                stats["latencies"].append(latency_ms)
                stats["errors"][err_msg] = stats["errors"].get(err_msg, 0) + 1


async def stats_reporter_task(
    worker_id: int,
    stats: dict,
    metric_queue: mp.Queue,
    stop_event: mp.Event,
    current_concurrency_getter
):
    """
    定时每秒将该进程内的统计快照发送到中央聚合队列
    """
    last_report_t = time.perf_counter()
    while not stop_event.is_set():
        await asyncio.sleep(0.5)
        now = time.perf_counter()
        delta = now - last_report_t
        if delta <= 0:
            continue

        # 抽取并重置周期数据
        reqs = stats["req_count"]
        succ = stats["succ_count"]
        fail = stats["fail_count"]
        bytes_trans = stats["bytes_count"]
        latencies = stats["latencies"].copy()
        codes = stats["status_codes"].copy()
        errs = stats["errors"].copy()

        # 重置局部增量
        stats["req_count"] = 0
        stats["succ_count"] = 0
        stats["fail_count"] = 0
        stats["bytes_count"] = 0
        stats["latencies"].clear()
        stats["status_codes"].clear()
        stats["errors"].clear()

        last_report_t = now

        snapshot = {
            "worker_id": worker_id,
            "timestamp": now,
            "delta": delta,
            "concurrency": current_concurrency_getter(),
            "reqs": reqs,
            "succ": succ,
            "fail": fail,
            "bytes": bytes_trans,
            "latencies": latencies,
            "codes": codes,
            "errors": errs
        }
        metric_queue.put(snapshot)


async def run_worker_loop(
    worker_id: int,
    config: BenchmarkConfig,
    initial_concurrency: int,
    stop_event: mp.Event,
    metric_queue: mp.Queue,
    concurrency_value: mp.Value = None,
    worker_count: int = 1
):
    # 高压下服务器会主动重置连接，忽略 asyncio 回调中的 ConnectionReset 噪音
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda lp, ctx: None)

    # 连接池优化
    conn = aiohttp.TCPConnector(
        limit=0,                   # 无上限
        limit_per_host=0,
        ssl=False if not config.verify_ssl else None,
        enable_cleanup_closed=True,
        force_close=not config.keep_alive
    )

    stats = {
        "req_count": 0,
        "succ_count": 0,
        "fail_count": 0,
        "bytes_count": 0,
        "latencies": [],
        "status_codes": {},
        "errors": {}
    }

    # 动态值生成器: 每进程独立随机源
    gen = ValueGenerator(worker_id=worker_id)

    # 动态并发控制
    max_workers_limit = 20000
    active_semaphore = asyncio.Semaphore(initial_concurrency)

    current_concurrency = initial_concurrency

    def get_cur_concurrency():
        nonlocal current_concurrency
        if concurrency_value is not None:
            # 共享值是全局总并发，按进程数均分到本进程
            return max(1, concurrency_value.value // max(1, worker_count))
        return current_concurrency

    async with aiohttp.ClientSession(connector=conn) as session:
        tasks = []
        # 创建足够多的协程以支持动态提升并发（按进程均分）
        per_worker_max = config.step_max if config.mode == "step" else config.total_concurrency
        pool_size = max(initial_concurrency, -(-per_worker_max // max(1, worker_count)))
        for _ in range(pool_size):
            t = asyncio.create_task(http_client_task(
                session=session,
                config=config,
                stats=stats,
                stop_event=stop_event,
                active_semaphore=active_semaphore,
                gen=gen
            ))
            tasks.append(t)

        reporter = asyncio.create_task(stats_reporter_task(
            worker_id=worker_id,
            stats=stats,
            metric_queue=metric_queue,
            stop_event=stop_event,
            current_concurrency_getter=get_cur_concurrency
        ))

        # 动态调节并发监听
        while not stop_event.is_set():
            await asyncio.sleep(0.1)
            target = get_cur_concurrency()
            if target != current_concurrency:
                diff = target - current_concurrency
                if diff > 0:
                    for _ in range(diff):
                        active_semaphore.release()
                elif diff < 0:
                    for _ in range(abs(diff)):
                        try:
                            # 尝试占用信号量来减少并发
                            await asyncio.wait_for(active_semaphore.acquire(), timeout=0.01)
                        except asyncio.TimeoutError:
                            pass
                current_concurrency = target

        # 等待停止
        for t in tasks:
            t.cancel()
        reporter.cancel()
        await asyncio.gather(*tasks, reporter, return_exceptions=True)
