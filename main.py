"""
并发测试工具 - 终端入口
多进程 + 异步协程压测引擎，Rich 实时仪表盘

用法示例（Windows 上用 py 启动器，已把 python 加进 PATH 的可用 python）:
  基本压测:      py main.py --url https://example.com --concurrency 500 --duration 30
  阶梯探测极限:  py main.py --url https://example.com --mode step --step-max 3000
  POST 表单:     py main.py --url https://api.example.com/login \
                   -F "account=5055555555" -F "password=123123" -F "code=0000"
  POST 表单+随机: py main.py --url https://api.example.com/login \
                   -F "account=7{{rand:9}}" -F "password=123123" -F "code=0000"
  POST JSON:     py main.py --url https://api.example.com/login --method POST \
                   --header "Authorization: Bearer xxx" --body '{"user":"a"}'
  超时按毫秒:    py main.py --url https://example.com --timeout-ms 3000
"""
import argparse
import json
import multiprocessing as mp
import os
import queue
import signal
import sys
import time
from collections import deque

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from engine import BenchmarkConfig, worker_process, has_placeholder

console = Console()

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


def parse_headers(header_list):
    headers = {}
    for h in header_list or []:
        if ":" not in h:
            console.print(f"[red]请求头格式错误: {h}（应为 \"Key: Value\"）[/red]")
            sys.exit(1)
        k, v = h.split(":", 1)
        headers[k.strip()] = v.strip()
    return headers


def parse_form(form_list):
    """把 -F "key=value" 列表解析成 [(key, value)]，value 里可以带 {{rand:10}} 这类占位符"""
    fields = []
    for item in form_list or []:
        if "=" not in item:
            console.print(f"[red]表单字段格式错误: {item}（应为 \"字段名=值\"）[/red]")
            sys.exit(1)
        k, v = item.split("=", 1)
        fields.append((k.strip(), v))
    return fields


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * p / 100.0))
    return sorted_vals[idx]


class Aggregator:
    """聚合各 Worker 进程上报的指标快照"""

    def __init__(self):
        self.total_reqs = 0
        self.total_succ = 0
        self.total_fail = 0
        self.total_bytes = 0
        self.status_codes = {}
        self.errors = {}
        self.qps_history = deque(maxlen=120)
        self.lat_history = deque(maxlen=120)
        self.peak_qps = 0.0
        self.inflection = None       # 拐点: (并发数, QPS)
        self.step_summaries = []     # 阶梯模式各阶梯汇总

    def ingest(self, snapshots):
        """输入一个采集周期内所有 Worker 的快照，返回周期汇总"""
        reqs = succ = fail = nbytes = 0
        delta_max = 0.0
        concurrency = 0
        latencies = []
        for s in snapshots:
            reqs += s["reqs"]
            succ += s["succ"]
            fail += s["fail"]
            nbytes += s["bytes"]
            concurrency += s["concurrency"]
            latencies.extend(s["latencies"])
            delta_max = max(delta_max, s["delta"])
            for code, n in s["codes"].items():
                self.status_codes[code] = self.status_codes.get(code, 0) + n
            for err, n in s["errors"].items():
                self.errors[err] = self.errors.get(err, 0) + n

        self.total_reqs += reqs
        self.total_succ += succ
        self.total_fail += fail
        self.total_bytes += nbytes

        elapsed = delta_max if delta_max > 0 else 1.0
        qps = reqs / elapsed
        latencies.sort()
        avg = (sum(latencies) / len(latencies)) if latencies else 0.0
        p50 = percentile(latencies, 50)
        p90 = percentile(latencies, 90)
        p99 = percentile(latencies, 99)

        self.qps_history.append(qps)
        self.lat_history.append(p99)
        self.peak_qps = max(self.peak_qps, qps)

        # 拐点检测: QPS 较峰值明显回落 且 错误率/延迟恶化
        fail_rate = fail / reqs if reqs else 0.0
        if (qps > 0 and self.peak_qps > 0
                and qps < self.peak_qps * 0.92
                and concurrency > 0
                and (fail_rate > 0.02 or (len(self.lat_history) > 5 and p99 > 0 and p99 > self.lat_history[0] * 3))):
            if self.inflection is None:
                self.inflection = (concurrency, self.peak_qps)

        return {
            "concurrency": concurrency,
            "qps": qps,
            "avg": avg, "p50": p50, "p90": p90, "p99": p99,
            "succ": succ, "fail": fail,
            "fail_rate": fail_rate,
            "mbps": nbytes * 8 / elapsed / 1_000_000,
        }


def sparkline(values, width=40):
    if not values:
        return ""
    blocks = "▁▂▃▄▅▆▇█"
    data = list(values)[-width:]
    lo, hi = min(data), max(data)
    if hi - lo < 1e-9:
        return blocks[0] * len(data)
    return "".join(blocks[int((v - lo) / (hi - lo) * (len(blocks) - 1))] for v in data)


def build_dashboard(cfg, cur, agg, phase, running_time, finished=False):
    rate_color = "green" if cur["fail_rate"] < 0.01 else ("yellow" if cur["fail_rate"] < 0.05 else "red")

    t1 = Table(show_header=False, box=None, padding=(0, 2))
    t1.add_row(
        f"[bold cyan]并发[/] {cur['concurrency']:>6}",
        f"[bold green]QPS[/] {cur['qps']:>10.1f}",
        f"[bold yellow]平均[/] {cur['avg']:.1f}ms",
        f"P90 [white]{cur['p90']:.1f}ms[/]",
        f"P99 [white]{cur['p99']:.1f}ms[/]",
        f"[{rate_color}]错误率[/] [{rate_color}]{cur['fail_rate']*100:.2f}%[/]",
        f"带宽 {cur['mbps']:.2f}Mbps",
    )

    t2 = Table(show_header=False, box=None, padding=(0, 2))
    t2.add_row(
        f"QPS走势 {sparkline(agg.qps_history)}",
        f"P99走势 {sparkline(agg.lat_history)}",
    )

    body = Group(t1, t2)

    if phase == "step":
        step_idx = len(agg.step_summaries) + 1
        body = Group(
            Text.from_markup(
                f"[bold]阶梯探测极限[/]  阶梯 #{step_idx} | 阶梯并发 {cfg.step_start + (step_idx - 1) * cfg.step_size} | "
                f"上限 {cfg.step_max} | 每阶 {cfg.step_interval}s"
            ),
            body,
        )

    title = "并发压测 · 已运行 %ds" % int(running_time)
    if finished:
        title = "并发压测 · 已完成"
    return Panel(body, title=title, border_style="blue")


def build_report(cfg, agg, total_time):
    ok_rate = (agg.total_succ / agg.total_reqs * 100) if agg.total_reqs else 0.0
    t = Table(title="压测结果报告", show_header=True, header_style="bold magenta")
    t.add_column("指标")
    t.add_column("数值", justify="right")
    t.add_row("目标地址", cfg.url)
    t.add_row("总请求数", f"{agg.total_reqs:,}")
    t.add_row("成功 / 失败", f"{agg.total_succ:,} / {agg.total_fail:,}")
    t.add_row("成功率", f"{ok_rate:.2f}%")
    t.add_row("峰值 QPS", f"{agg.peak_qps:,.1f}")
    t.add_row("总流量", f"{agg.total_bytes / 1_048_576:.2f} MB")
    t.add_row("平均吞吐", f"{agg.total_reqs / total_time:,.1f} req/s" if total_time else "-")
    if agg.inflection:
        t.add_row("[red]极限拐点[/red]",
                  f"[red]并发约 {agg.inflection[0]} 时达到极限，峰值 QPS {agg.inflection[1]:,.1f}[/red]")
    else:
        t.add_row("极限拐点", "[yellow]未探测到（服务器在当前并发下仍稳定）[/yellow]")
    console.print(t)

    if agg.status_codes:
        codes = Table(title="状态码分布", show_header=True, header_style="bold magenta")
        codes.add_column("状态码")
        codes.add_column("数量", justify="right")
        for c in sorted(agg.status_codes):
            style = "green" if 200 <= c < 400 else "red"
            codes.add_row(f"[{style}]{c}[/{style}]", f"{agg.status_codes[c]:,}")
        console.print(codes)

    if agg.errors:
        errs = Table(title="错误类型", show_header=True, header_style="bold magenta")
        errs.add_column("错误")
        errs.add_column("数量", justify="right")
        for name, n in sorted(agg.errors.items(), key=lambda x: -x[1]):
            errs.add_row(name, f"{n:,}")
        console.print(errs)

    if agg.step_summaries:
        st = Table(title="阶梯探测明细", show_header=True, header_style="bold magenta")
        st.add_column("阶梯")
        st.add_column("并发", justify="right")
        st.add_column("QPS", justify="right")
        st.add_column("P99延迟", justify="right")
        st.add_column("错误率", justify="right")
        for i, s in enumerate(agg.step_summaries, 1):
            style = "red" if s["fail_rate"] > 0.02 else "white"
            st.add_row(
                f"#{i}", str(s["concurrency"]), f"{s['qps']:,.1f}",
                f"{s['p99']:.1f}ms", f"[{style}]{s['fail_rate']*100:.2f}%[/{style}]",
            )
        console.print(st)


def collect_period(metric_queue, aggregator, timeout=0.5):
    snapshots = []
    deadline = time.time() + timeout
    while True:
        remain = deadline - time.time()
        if remain <= 0:
            break
        try:
            snapshots.append(metric_queue.get(timeout=min(remain, 0.1)))
        except queue.Empty:
            if snapshots:
                break
    if not snapshots:
        return None
    return aggregator.ingest(snapshots)


def run(args):
    headers = parse_headers(args.header)
    form_fields = parse_form(args.form)

    body = args.body
    if args.body_file:
        if body is not None:
            console.print("[red]--body 与 --body-file 只能选一个[/red]")
            sys.exit(1)
        try:
            # 用 utf-8-sig 读取，兼容记事本另存为带 BOM 的文本
            with open(args.body_file, "r", encoding="utf-8-sig") as f:
                body = f.read().rstrip("\r\n")
        except OSError as e:
            console.print(f"[red]读取请求体文件失败: {e}[/red]")
            sys.exit(1)

    if form_fields and body is not None:
        console.print("[red]--form 与 --body 只能选一个（表单会自动编码成 a=1&b=2 形式）[/red]")
        sys.exit(1)

    # 表单请求自动补 Content-Type，省得手写
    if form_fields and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = FORM_CONTENT_TYPE

    # 未显式指定方法时：有请求体走 POST，否则 GET
    method = args.method or ("POST" if (form_fields or body is not None) else "GET")

    # 超时：默认按毫秒给，老写法 --timeout 仍按秒
    if args.timeout_ms is not None and args.timeout is not None:
        console.print("[red]--timeout-ms（毫秒）与 --timeout（秒）只能选一个[/red]")
        sys.exit(1)
    if args.timeout_ms is not None:
        if args.timeout_ms <= 0:
            console.print("[red]--timeout-ms 必须是大于 0 的毫秒数，例如 5000[/red]")
            sys.exit(1)
        timeout_s = args.timeout_ms / 1000.0
    elif args.timeout is not None:
        timeout_s = args.timeout
    else:
        timeout_s = 5000 / 1000.0

    cfg = BenchmarkConfig(
        url=args.url,
        method=method,
        headers=headers,
        body=body,
        form_fields=form_fields,
        total_concurrency=args.concurrency,
        processes=args.processes or max(1, (os.cpu_count() or 4) - 1),
        duration=args.duration,
        mode=args.mode,
        step_start=args.step_start,
        step_max=args.step_max,
        step_size=args.step_size,
        step_interval=args.step_interval,
        timeout=timeout_s,
        verify_ssl=args.verify_ssl,
        keep_alive=not args.no_keepalive,
    )

    if cfg.mode == "step":
        cfg.total_concurrency = cfg.step_max  # 阶梯模式下协程池按最大并发预留

    nproc = max(1, min(cfg.processes, cfg.total_concurrency))
    base = cfg.total_concurrency // nproc
    remainder = cfg.total_concurrency % nproc

    stop_event = mp.Event()
    metric_queue = mp.Queue()
    shared_conc = mp.Value("i", cfg.total_concurrency)

    # 阶梯模式: 各进程协程池按单进程最大并发预留，初始仅放开 step_start
    per_worker_initial = cfg.step_start // nproc if cfg.mode == "step" else 0
    per_worker_pool = cfg.total_concurrency // nproc

    workers = []
    for i in range(nproc):
        init_conc = per_worker_initial if cfg.mode == "step" else (base + (1 if i < remainder else 0))
        p = mp.Process(
            target=worker_process,
            args=(i, cfg, init_conc, stop_event, metric_queue, shared_conc, nproc),
            daemon=True,
        )
        p.start()
        workers.append(p)

    if cfg.mode == "step":
        shared_conc.value = cfg.step_start

    panel_items = [Text.from_markup(
        f"[bold]{cfg.method}[/] {cfg.url}\n"
        f"总并发 [bold cyan]{cfg.total_concurrency}[/] | 进程数 [bold cyan]{nproc}[/] | "
        f"模式 [bold]{'阶梯探测' if cfg.mode == 'step' else '恒定并发'}[/]"
        + (f" | 阶梯 {cfg.step_start}→{cfg.step_max} (+{cfg.step_size}/{cfg.step_interval}s)" if cfg.mode == "step" else f" | 持续 {cfg.duration}s")
    )]
    payload_preview = None
    if cfg.form_fields:
        payload_preview = "表单 " + " & ".join(f"{k}={v}" for k, v in cfg.form_fields)
    elif cfg.body is not None:
        payload_preview = "请求体 " + cfg.body
    if payload_preview:
        if len(payload_preview) > 300:
            payload_preview = payload_preview[:300] + "…"
        panel_items.append(Text(payload_preview, style="dim"))
        if has_placeholder(payload_preview):
            panel_items.append(Text("含动态占位符：每条请求发送前重新生成", style="green"))

    console.print(Panel(Group(*panel_items), title="压测配置", border_style="green"))

    agg = Aggregator()
    start = time.time()
    finished = False
    stop_reason = None
    last_step_idx = 0
    last_cur = {"concurrency": 0, "qps": 0, "avg": 0, "p50": 0,
                "p90": 0, "p99": 0, "succ": 0, "fail": 0,
                "fail_rate": 0, "mbps": 0}

    def handle_sig(sig, frame):
        nonlocal stop_reason
        stop_reason = "用户中断 (Ctrl+C)"
        stop_event.set()

    signal.signal(signal.SIGINT, handle_sig)

    # 终端兼容性: Win11/Windows Terminal 支持 ANSI 实时刷新；
    # Win10 老式 conhost 不支持，Rich Live 会画面叠加，自动降级为滚动输出
    # 检测: 旧版 Rich 用 legacy_windows 属性（legacy Windows 下为 True）；
    #       新版 Rich(13+) 会自动启用 VT，无需降级
    is_legacy = getattr(console, "legacy_windows", False)
    use_live = (not args.plain) and console.is_terminal and not is_legacy
    if not use_live:
        console.print("[yellow]检测到老式终端或 --plain 模式，使用滚动式简化仪表盘（每秒刷新）[/yellow]")

    def poll_once():
        nonlocal stop_reason, last_step_idx, last_cur
        elapsed = time.time() - start
        step_idx = int(elapsed // cfg.step_interval) if cfg.mode == "step" else 0

        # 阶梯推进
        if cfg.mode == "step":
            cur_level = cfg.step_start + step_idx * cfg.step_size
            if cur_level > cfg.step_max:
                stop_reason = "阶梯探测完成"
                stop_event.set()
            elif cur_level != shared_conc.value:
                shared_conc.value = cur_level
        elif elapsed >= cfg.duration:
            stop_reason = "压测时长结束"
            stop_event.set()

        cur = collect_period(metric_queue, agg)
        if cur is None:
            cur = last_cur
        else:
            last_cur = cur
            if cfg.mode == "step" and step_idx > last_step_idx:
                # 进入新阶梯时，记录上一阶梯的汇总
                agg.step_summaries.append({
                    "concurrency": cfg.step_start + (step_idx - 1) * cfg.step_size,
                    **{k: cur[k] for k in ("qps", "p99", "fail_rate")},
                })
                last_step_idx = step_idx
        return elapsed, cur

    def plain_line(elapsed, cur):
        return (f"[{int(elapsed):>4d}s] 并发 {cur['concurrency']:>5d} | "
                f"QPS {cur['qps']:>9.1f} | 平均 {cur['avg']:>7.1f}ms | "
                f"P90 {cur['p90']:>7.1f}ms | P99 {cur['p99']:>7.1f}ms | "
                f"错误率 {cur['fail_rate']*100:5.2f}% | 带宽 {cur['mbps']:6.2f}Mbps")

    try:
        if use_live:
            with Live(console=console, refresh_per_second=4, screen=False) as live:
                while not stop_event.is_set():
                    elapsed, cur = poll_once()
                    live.update(build_dashboard(cfg, cur, agg, cfg.mode, elapsed))
        else:
            while not stop_event.is_set():
                elapsed, cur = poll_once()
                console.print(plain_line(elapsed, cur))
                time.sleep(1.0)
    finally:
        stop_event.set()
        for p in workers:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()
        # 收尾剩余数据
        final_cur = collect_period(metric_queue, agg, timeout=1.0)
        if final_cur:
            last_cur = final_cur
        # 阶梯模式: 记录最后一个阶梯
        if cfg.mode == "step" and last_cur["qps"] > 0:
            final_level = min(cfg.step_max,
                              cfg.step_start + int((time.time() - start) // cfg.step_interval) * cfg.step_size)
            if not agg.step_summaries or agg.step_summaries[-1]["concurrency"] != final_level:
                agg.step_summaries.append({
                    "concurrency": final_level,
                    **{k: last_cur[k] for k in ("qps", "p99", "fail_rate")},
                })
        try:
            metric_queue.close()
        except Exception:
            pass

    total_time = time.time() - start
    console.print()
    if stop_reason:
        console.print(f"[dim]结束原因: {stop_reason}[/dim]")
    build_report(cfg, agg, total_time)


def build_parser():
    p = argparse.ArgumentParser(
        description="单机高性能并发测试工具（多进程 + 异步协程）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  py main.py --url https://example.com -c 500 -d 30\n"
               "  py main.py --url https://example.com --mode step --step-max 3000\n"
               "  py main.py -u https://api.com/login -F account=5055555555 -F password=123123 -F code=0000\n"
               "  py main.py -u https://api.com/login -F 'account=7{{rand:9}}' -F password=123123 -F code=0000\n"
               "  py main.py -u https://api.com/login -X POST -H 'Content-Type: application/json' --body-file body.json\n"
               "  py main.py --url https://example.com -c 500 --timeout-ms 3000\n"
               "\n超时单位:\n"
               "  --timeout-ms 以毫秒为单位（默认 5000 = 5 秒，推荐）；--timeout 仍按秒，二者只能选一个\n"
               "\n随机占位符（每条请求发出前重新生成，写在 -F 的值 / -b 的请求体 / URL / -H 的头里都生效）:\n"
               "  {{rand:10}}         10 位随机数字        {{randn:1,99999}}   区间随机整数\n"
               "  {{alnum:12}}        12 位随机字母数字     {{hex:16}}          16 位随机十六进制\n"
               "  {{uuid}}            uuid4                {{phone}}           随机手机号\n"
               "  {{ts}} / {{ts_ms}}  秒 / 毫秒时间戳       {{seq}} / {{seq:6}} 进程内自增序号(可补零)\n"
               "  也支持 ${rand:10} 写法；字符串里有空格等特殊字符请用 --body-file\n",
    )
    p.add_argument("--url", "-u", required=True, help="压测目标 URL")
    p.add_argument("--method", "-X", default=None,
                   help="HTTP 方法 (默认: 带 -F/-b 时 POST，否则 GET)")
    p.add_argument("--header", "-H", action="append", help='自定义请求头，可多次指定: -H "Key: Value"')
    p.add_argument("--body", "-b", help="原始请求体字符串（支持随机占位符）")
    p.add_argument("--body-file", "-bf", help="从 UTF-8 文本文件读取请求体，避免命令行转义")
    p.add_argument("--form", "-F", action="append", metavar="KEY=VALUE",
                   help='表单字段 (application/x-www-form-urlencoded)，可多次指定，值支持 {{rand:10}}')
    p.add_argument("--concurrency", "-c", type=int, default=500, help="总并发数 (默认 500)")
    p.add_argument("--processes", "-p", type=int, default=0, help="工作进程数 (默认 自动=CPU核数-1)")
    p.add_argument("--duration", "-d", type=int, default=30, help="恒定模式持续秒数 (默认 30)")
    p.add_argument("--mode", choices=["constant", "step"], default="constant",
                   help="constant=恒定并发, step=阶梯探测极限")
    p.add_argument("--step-start", type=int, default=100, help="阶梯起始并发 (默认 100)")
    p.add_argument("--step-max", type=int, default=3000, help="阶梯最大并发 (默认 3000)")
    p.add_argument("--step-size", type=int, default=200, help="每阶梯增加并发 (默认 200)")
    p.add_argument("--step-interval", type=int, default=5, help="每阶梯持续秒数 (默认 5)")
    p.add_argument("--timeout-ms", type=int, default=None,
                   help="单请求超时毫秒数 (默认 5000 = 5 秒)，如 3000、5000、10000")
    p.add_argument("--timeout", type=float, default=None,
                   help="单请求超时秒数（旧写法，与 --timeout-ms 二选一）")
    p.add_argument("--verify-ssl", action="store_true", help="校验 SSL 证书 (默认不校验)")
    p.add_argument("--no-keepalive", action="store_true", help="关闭长连接复用 (默认开启)")
    p.add_argument("--plain", action="store_true",
                   help="禁用实时刷新仪表盘，使用滚动式输出（兼容 Win10 老式控制台）")
    return p


if __name__ == "__main__":
    mp.freeze_support()
    args = build_parser().parse_args()
    if sys.platform == "win32":
        mp.set_start_method("spawn", force=True)
    run(args)

