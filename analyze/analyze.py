#!/usr/bin/env python3

import argparse
import csv
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CSV = HERE / "results.csv"

STYLE = {"rust":               ("Rust",                          "#93bdf0", "o", "--"),
         "rust+cap":           ("Rust + capacity",               "#2a78d6", "o", "-"),
         "dotnet":             (".NET (DATAS)",                  "#f4ad8f", "s", "--"),
         "dotnet+cap":         (".NET (DATAS) + capacity",       "#eb6834", "s", "-"),
         "dotnet-classic":     (".NET (классический GC)",        "#c9a7e6", "^", "--"),
         "dotnet-classic+cap": (".NET (классический GC) + cap.", "#8a4fc4", "^", "-")}
plt.rcParams.update({"axes.grid": True, "axes.axisbelow": True, "grid.color": "#e4e3df",
                     "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False})


# -----------------------------------------------------------------------------
# Запуск замеров
# -----------------------------------------------------------------------------

def sh(cmd, cwd, env=None):
    print("$", " ".join(f"{k}={v}" for k, v in (env or {}).items()), *map(str, cmd), flush=True)
    subprocess.run(list(map(str, cmd)), cwd=cwd, check=True, env={**os.environ, **(env or {})})


def run_benchmarks(runs, n, secs, classic=True):
    sh(["cargo", "build", "--release", "-q"], ROOT / "rust")
    sh(["dotnet", "build", "-c", "Release", "--nologo", "-v", "q"], ROOT / "dotnet")
    CSV.unlink(missing_ok=True)
    common = ["bench", "--out", CSV, "--n", n, "--secs", secs]
    dotnet = ["dotnet", "run", "-c", "Release", "--no-build", "--"]
    # В каждом запуске все варианты по очереди: если машина была занята, заденет всех.
    for r in range(1, runs + 1):
        for cap in ([], ["--capacity"]):
            sh(["cargo", "run", "--release", "-q", "--"] + common + ["--run", r] + cap, ROOT / "rust")
            sh(dotnet + common + ["--run", r] + cap, ROOT / "dotnet")
            if classic:  # тот же .NET, но классический Server GC: DATAS выключен
                sh(dotnet + common + ["--run", r] + cap, ROOT / "dotnet", {"DOTNET_GCDynamicAdaptationMode": "0"})


# -----------------------------------------------------------------------------
# Чтение и усреднение
# -----------------------------------------------------------------------------

def load():
    with open(CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k, v in r.items():
            if k != "impl":
                r[k] = float(v)
    return rows


def avg(rows, impl, col, threads=None):
    """Среднее по запускам; для прогрева берём одну строку на запуск."""
    vals = {}
    for r in rows:
        if r["impl"] == impl and (threads is None or r["threads"] == threads):
            vals[(r["run"], r["threads"] if threads is not None else 0)] = r[col]
    return mean(vals.values()) if vals else float("nan")


def rss_end(rows, impl):
    last = {}
    for r in rows:
        if r["impl"] == impl and (r["run"] not in last or r["threads"] > last[r["run"]]["threads"]):
            last[r["run"]] = r
    return mean(r["rss_mb"] for r in last.values())


# -----------------------------------------------------------------------------
# Графики
# -----------------------------------------------------------------------------

def lines(ax, rows, impls, threads, col, scale=1.0):
    for impl in impls:
        name, color, marker, style = STYLE[impl]
        ax.plot(range(len(threads)), [avg(rows, impl, col, t) / scale for t in threads],
                color=color, marker=marker, markersize=8, linewidth=2, linestyle=style, label=name)
    ax.set_xticks(range(len(threads)), [str(int(t)) for t in threads])
    ax.set_xlabel("читателей (+1 писатель)")
    ax.set_ylim(bottom=0)


def bar_values(ax, labels, values, colors, unit):
    bars = ax.bar(labels, values, color=colors, width=0.6)
    for b, v in zip(bars, values):
        ax.annotate(f"{v:.0f} {unit}", (b.get_x() + b.get_width() / 2, v),
                    xytext=(0, 4), textcoords="offset points", ha="center")
    ax.grid(axis="x", visible=False)
    ax.margins(y=0.2)
    if len(labels) > 3:  # длинные подписи вариантов — наклоняем, чтобы не наезжали
        ax.tick_params(axis="x", labelrotation=25)
        for lab in ax.get_xticklabels():
            lab.set_horizontalalignment("right")

# -----------------------------------------------------------------------------
# HTTP: тот же кеш за настоящим сервером, нагрузка по сети через oha
# -----------------------------------------------------------------------------

HTTP_CSV = HERE / "http_results.csv"
HTTP_COLS = ["impl", "run", "conns", "ready_ms", "rss_ready_mb", "rps", "p50_us", "p99_us", "p999_us",
             "max_ms", "ok_share", "cpu_us_per_req", "rss_mb"]
PORT = 18080


def proc_cpu_seconds(pid):
    """Сколько процессорного времени процесс уже съел (все потоки, включая GC)."""
    with open(f"/proc/{pid}/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")  # utime + stime


def proc_rss_mb(pid):
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024


def wait_ready(started, proc, log, timeout=180):
    """Ждём 200 на /health. Возвращаем мс от запуска процесса: старт рантайма + прогрев кеша.
    Если процесс упал — сразу ошибка с его выводом, а не ожидание 3 минуты."""
    while time.perf_counter() - started < timeout:
        if proc.poll() is not None:
            raise RuntimeError(f"сервер завершился с кодом {proc.returncode}, не дождавшись готовности.\n"
                               f"Последние строки его вывода ({log}):\n{tail(log)}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=1) as r:
                if r.status == 200:
                    return (time.perf_counter() - started) * 1000
        except (urllib.error.URLError, ConnectionError, OSError):
            pass  # ещё не слушает порт или отвечает 503
        time.sleep(0.005)
    raise RuntimeError(f"сервер не стал готов за {timeout} с. Последние строки его вывода ({log}):\n{tail(log)}")


def tail(path, lines=20):
    try:
        return "\n".join(Path(path).read_text(errors="replace").splitlines()[-lines:]) or "(пусто)"
    except OSError:
        return "(лога нет)"


def dotnet_dll():
    """Путь к сборке ровно под TargetFramework из .csproj.
    Раньше брали первую попавшуюся net*/ — и если в bin/Release осталась старая net9.0,
    запускалась она: без команды serve и без нужного рантайма."""
    tfm = re.search(r"<TargetFramework>\s*(\S+?)\s*</TargetFramework>",
                    (ROOT / "dotnet" / "CacheDotnet.csproj").read_text()).group(1)
    dll = ROOT / "dotnet" / "bin" / "Release" / tfm / "CacheDotnet.dll"
    if not dll.exists():
        raise RuntimeError(f"нет {dll} — dotnet build не собрал проект?")
    return dll


def oha(conns, secs, cpus):
    url = f"http://127.0.0.1:{PORT}/pizzerias/p-[1-9][0-9]{{0,5}}"  # случайный id от 1 до 999999
    out = subprocess.run(["taskset", "-c", cpus, "oha", "-z", f"{secs}s", "-c", str(conns), "--no-tui",
                          "--output-format", "json", "--rand-regex-url", url],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def run_http(runs, n, secs, conns_list, classic):
    sh(["cargo", "build", "--release", "-q"], ROOT / "rust")
    sh(["dotnet", "build", "-c", "Release", "--nologo", "-v", "q"], ROOT / "dotnet")
    rust_bin = ROOT / "rust" / "target" / "release" / "cache-rust"
    dll = dotnet_dll()
    print(f".NET сборка: {dll.relative_to(ROOT)}")
    logs = ROOT / "analyze" / "logs"
    logs.mkdir(exist_ok=True)
    # Сервер и нагрузка на разных ядрах, чтобы oha не отнимал процессор у сервера.
    cpus = os.cpu_count()
    half = max(1, cpus // 2)
    server_cpus, load_cpus = f"0-{half - 1}", (f"{half}-{cpus - 1}" if cpus > 1 else "0")
    print(f"ядра сервера: {server_cpus}, ядра нагрузки: {load_cpus}")
    variants = [("rust", [rust_bin, "serve"], {}), ("dotnet", ["dotnet", dll, "serve"], {})]
    if classic:
        variants.append(("dotnet-classic", ["dotnet", dll, "serve"], {"DOTNET_GCDynamicAdaptationMode": "0"}))

    with open(HTTP_CSV, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HTTP_COLS)
        for r in range(1, runs + 1):
            for name, cmd, env in variants:
                log = logs / f"{name}-{r}.log"  # вывод сервера: stdout и stderr
                started = time.perf_counter()
                with open(log, "w") as log_f:
                    proc = subprocess.Popen(["taskset", "-c", server_cpus] + list(map(str, cmd)) +
                                            ["--n", str(n), "--port", str(PORT)],
                                            env={**os.environ, **env}, stdout=log_f, stderr=subprocess.STDOUT)
                try:
                    ready_ms = wait_ready(started, proc, log)
                    rss_ready = proc_rss_mb(proc.pid)
                    oha(max(conns_list), 2, load_cpus)  # разогрев 2 с, не считаем (JIT, пулы соединений)
                    for c in conns_list:
                        cpu0 = proc_cpu_seconds(proc.pid)
                        res = oha(c, secs, load_cpus)
                        cpu = proc_cpu_seconds(proc.pid) - cpu0
                        s, p = res["summary"], res["latencyPercentiles"]
                        total = sum(res["statusCodeDistribution"].values())
                        ok = res["statusCodeDistribution"].get("200", 0)
                        row = [name, r, c, f"{ready_ms:.0f}", f"{rss_ready:.0f}", f"{s['requestsPerSec']:.0f}",
                               f"{p['p50'] * 1e6:.0f}", f"{p['p99'] * 1e6:.0f}", f"{p['p99.9'] * 1e6:.0f}",
                               f"{s['slowest'] * 1e3:.2f}", f"{ok / max(total, 1):.4f}",
                               f"{cpu / max(total, 1) * 1e6:.2f}", f"{proc_rss_mb(proc.pid):.0f}"]
                        w.writerow(row)
                        f.flush()
                        print(f"[{name}] запуск {r}, {c:4} соединений: {s['requestsPerSec']:9.0f} RPS | "
                              f"p50 {p['p50'] * 1e6:6.0f} мкс | p99 {p['p99'] * 1e6:6.0f} мкс | "
                              f"max {s['slowest'] * 1e3:7.1f} мс | CPU {cpu / max(total, 1) * 1e6:5.1f} мкс/запрос | "
                              f"RSS {proc_rss_mb(proc.pid):5.0f} МБ | готов за {ready_ms:.0f} мс", flush=True)
                finally:
                    proc.terminate()
                    proc.wait()


def plot_http():
    with open(HTTP_CSV, newline="", encoding="utf-8") as f:
        rows = [{k: (v if k == "impl" else float(v)) for k, v in r.items()} for r in csv.DictReader(f)]
    for r in rows:
        r["impl"] += "+cap"          # сервис всегда предвыделяет таблицу: те же цвета, что у +capacity
        r["threads"] = r["conns"]    # чтобы работали общие avg() и lines()
    impls = [i for i in STYLE if any(r["impl"] == i for r in rows)]
    conns = sorted({r["conns"] for r in rows})
    short = {"rust+cap": "Rust", "dotnet+cap": ".NET DATAS", "dotnet-classic+cap": ".NET классич. GC"}
    names = [short[i] for i in impls]
    colors = [STYLE[i][1] for i in impls]

    fig, axes = plt.subplots(2, 3, figsize=(17, 9))
    for ax, (col, title, scale) in zip(axes[0], [("rps", "Тыс. запросов в секунду (больше — лучше)", 1000),
                                                 ("p99_us", "Задержка p99, мкс (меньше — лучше)", 1),
                                                 ("cpu_us_per_req", "CPU на запрос, мкс (меньше — лучше)", 1)]):
        lines(ax, rows, impls, conns, col, scale)
        for ln, i in zip(ax.get_lines(), impls):
            ln.set_label(short[i])
        ax.set_xlabel("одновременных соединений")
        ax.set_title(title, loc="left")
    axes[0][0].legend()
    bar_values(axes[1][0], names, [avg(rows, i, "ready_ms") for i in impls], colors, "мс")
    axes[1][0].set_title("От запуска процесса до готовности, мс", loc="left")
    bar_values(axes[1][1], names, [avg(rows, i, "rss_ready_mb") for i in impls], colors, "МБ")
    axes[1][1].set_title("Память сразу после прогрева, МБ", loc="left")
    top = max(conns)
    bar_values(axes[1][2], names, [avg(rows, i, "rss_mb", top) for i in impls], colors, "МБ")
    axes[1][2].set_title(f"Память под нагрузкой ({int(top)} соединений), МБ", loc="left")
    runs = len({r["run"] for r in rows})
    fig.suptitle(f"HTTP-сервис: oha → сервер, 1 млн записей в кеше, ~1000 обновлений/с, среднее по запускам ({runs})",
                 x=0.01, ha="left", fontsize=10, color="#52514e")
    fig.tight_layout()
    fig.savefig(HERE / "http.png", dpi=130)

    md = ["# HTTP-сервис: Rust (axum) vs .NET (Kestrel)\n", f"Среднее по запускам ({runs}).\n",
          "| | " + " | ".join(names) + " |", "|---|" + "---|" * len(impls),
          "| Готов после запуска, мс | " + " | ".join(f"{avg(rows, i, 'ready_ms'):.0f}" for i in impls) + " |",
          "| Память после прогрева, МБ | " + " | ".join(f"{avg(rows, i, 'rss_ready_mb'):.0f}" for i in impls) + " |", "",
          "| Соединений | Вариант | RPS | p50, мкс | p99, мкс | p99.9, мкс | max, мс | CPU, мкс/запрос | RSS, МБ | доля 200 |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for c in conns:
        for i in impls:
            v = [avg(rows, i, k, c) for k in ["rps", "p50_us", "p99_us", "p999_us", "max_ms", "cpu_us_per_req", "rss_mb", "ok_share"]]
            md.append(f"| {int(c)} | {short[i]} | {v[0]:.0f} | {v[1]:.0f} | {v[2]:.0f} | {v[3]:.0f} | {v[4]:.1f} | {v[5]:.1f} | {v[6]:.0f} | {v[7]:.3f} |")
    (HERE / "http_summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run", action="store_true", help="сначала прогнать замеры Rust и .NET")
    p.add_argument("--runs", type=int, default=None, help="запусков, по умолчанию 3")
    p.add_argument("--n", type=int, default=1_000_000, help="записей в кеше")
    p.add_argument("--secs", type=float, default=3, help="секунд на каждую ступень")
    p.add_argument("--no-classic", action="store_true", help="не гонять .NET с классическим GC")
    p.add_argument("--http", action="store_true", help="HTTP-замер: сервисы под нагрузкой oha")
    p.add_argument("--conns", default="16,64,256", help="соединений для --http, через запятую")
    a = p.parse_args()
    if a.run:
        run_benchmarks(a.runs or 3, a.n, a.secs, classic=not a.no_classic)
    if a.http:
        run_http(a.runs or 3, a.n, int(a.secs) if a.secs >= 1 else 1,
                 [int(c) for c in a.conns.split(",")], classic=not a.no_classic)

    if HTTP_CSV.exists():
        plot_http()

    if CSV.exists():
        plot_compare()


def plot_prealloc(rows):
    """Главный график про предвыделение: прогрев и память, Rust и .NET, без и с capacity."""
    def spread(impl, col):
        vals = {}
        for r in rows:
            if r["impl"] == impl:
                vals[r["run"]] = r[col]  # одно значение на запуск
        xs = list(vals.values())
        return mean(xs), min(xs), max(xs)

    present = {r["impl"] for r in rows}
    langs = [(l, c) for l, c in [("Rust", "rust"), (".NET (DATAS)", "dotnet"), (".NET (классич. GC)", "dotnet-classic")]
             if {c, c + "+cap"} <= present]
    fig, axes = plt.subplots(1, 2, figsize=(14, 4.8))
    for ax, (col, title, unit) in zip(axes, [("warmup_ms", "Прогрев кеша, мс (меньше — лучше)", "мс"),
                                            ("rss_after_warmup_mb", "Память после прогрева, МБ (меньше — лучше)", "МБ")]):
        for k, suffix in enumerate(["", "+cap"]):
            xs = [j + (k - 0.5) * 0.38 for j in range(len(langs))]
            st = [spread(code + suffix, col) for _, code in langs]
            err = [[m - lo for m, lo, _ in st], [hi - m for m, _, hi in st]]
            ax.bar(xs, [m for m, _, _ in st], width=0.34, yerr=err, capsize=4, ecolor="#0b0b0b",
                   color=[STYLE[code + suffix][1] for _, code in langs],
                   label="без предвыделения" if not suffix else "with_capacity(n)")
            for x, (m, _, hi) in zip(xs, st):
                ax.annotate(f"{m:.0f} {unit}", (x, hi), xytext=(0, 4), textcoords="offset points", ha="center")
        for j, (_, code) in enumerate(langs):  # во сколько раз помогло
            before, after = spread(code, col)[0], spread(code + "+cap", col)[0]
            ax.annotate(f"{before / after:.1f}×" if col == "warmup_ms" else f"{(after - before) / before:+.0%}",
                        (j, 0), xytext=(0, -32), textcoords="offset points", ha="center", color="#52514e")
        ax.set_xticks(range(len(langs)), [l for l, _ in langs])
        ax.set_title(title, loc="left")
        ax.grid(axis="x", visible=False)
        ax.margins(y=0.18)
    from matplotlib.patches import Patch
    axes[0].legend(handles=[Patch(color="#c9c8c3", label="светлый — без предвыделения"),
                            Patch(color="#52514e", label="насыщенный — with_capacity(n)")], loc="upper left")
    runs = len({r["run"] for r in rows})
    fig.suptitle(f"Предвыделение таблицы: среднее по запускам ({runs}), усы — разброс. "
                 "Под осью: ускорение прогрева / изменение памяти.", x=0.01, ha="left", fontsize=10, color="#52514e")
    fig.tight_layout()
    fig.savefig(HERE / "prealloc.png", dpi=130)


def plot_compare():
    rows = load()
    impls = [i for i in STYLE if any(r["impl"] == i for r in rows)]
    threads = sorted({r["threads"] for r in rows})
    names = [STYLE[i][0] for i in impls]
    colors = [STYLE[i][1] for i in impls]

    if {"rust", "rust+cap", "dotnet", "dotnet+cap"} <= set(impls):
        plot_prealloc(rows)

    # Прогрев и память
    fig, ax = plt.subplots(1, 3, figsize=(17, 5))
    bar_values(ax[0], names, [avg(rows, i, "warmup_ms") for i in impls], colors, "мс")
    ax[0].set_title("Прогрев кеша, мс (меньше — лучше)", loc="left")
    bar_values(ax[1], names, [avg(rows, i, "rss_after_warmup_mb") for i in impls], colors, "МБ")
    ax[1].set_title("Память после прогрева, МБ", loc="left")
    bar_values(ax[2], names, [rss_end(rows, i) for i in impls], colors, "МБ")
    ax[2].set_title("Память в конце, МБ", loc="left")
    fig.tight_layout()
    fig.savefig(HERE / "warmup_memory.png", dpi=130)

    # Пропускная способность
    fig, ax = plt.subplots(figsize=(7, 4))
    lines(ax, rows, impls, threads, "mops")
    ax.set_title("Млн get в секунду (больше — лучше)", loc="left")
    ax.legend()
    fig.tight_layout()
    fig.savefig(HERE / "throughput.png", dpi=130)

    # Задержки: три отдельные панели, у каждой своя ось
    fig, ax = plt.subplots(1, 3, figsize=(14, 4))
    for axis, col, title in zip(ax, ["p95_ns", "p99_ns", "p999_ns"], ["p95", "p99", "p99.9"]):
        lines(axis, rows, impls, threads, col, scale=1000)
        axis.set_title(f"Задержка get {title}, мкс", loc="left")
    ax[0].legend()
    fig.tight_layout()
    fig.savefig(HERE / "latency.png", dpi=130)

    # Паузы GC .NET: столбики рядом для каждого варианта .NET
    nets = [i for i in impls if i.startswith("dotnet")]
    if nets:
        fig, ax = plt.subplots(figsize=(8, 4))
        width = 0.8 / len(nets)
        for k, impl in enumerate(nets):
            xs = [j + (k - (len(nets) - 1) / 2) * width for j in range(len(threads))]
            vals = [avg(rows, impl, "gc_pause_ms", t) for t in threads]
            ax.bar(xs, vals, width=width * 0.9, color=STYLE[impl][1], label=STYLE[impl][0])
            for x, v in zip(xs, vals):
                ax.annotate(f"{v:.0f}", (x, v), xytext=(0, 3), textcoords="offset points", ha="center", fontsize=9)
        ax.set_xticks(range(len(threads)), [str(int(t)) for t in threads])
        ax.set_xlabel("читателей (+1 писатель)")
        ax.set_title("Паузы сборщика мусора .NET за ступень, мс", loc="left")
        ax.grid(axis="x", visible=False)
        ax.margins(y=0.2)
        ax.legend()
        fig.tight_layout()
        fig.savefig(HERE / "gc.png", dpi=130)

    # Таблица
    runs = len({r["run"] for r in rows})
    md = [f"# Rust vs .NET: кеш справочников\n", f"Среднее по {runs} запускам.\n",
          "| | " + " | ".join(names) + " |", "|---|" + "---|" * len(impls),
          "| Прогрев, мс | " + " | ".join(f"{avg(rows, i, 'warmup_ms'):.0f}" for i in impls) + " |",
          "| Память после прогрева, МБ | " + " | ".join(f"{avg(rows, i, 'rss_after_warmup_mb'):.0f}" for i in impls) + " |",
          "| Память в конце, МБ | " + " | ".join(f"{rss_end(rows, i):.0f}" for i in impls) + " |", "",
          "| Читателей | Язык | млн get/с | p50, нс | p95, нс | p99, нс | p99.9, нс | max, нс | паузы GC, мс |",
          "|---|---|---|---|---|---|---|---|---|"]
    for t in threads:
        for i in impls:
            v = [avg(rows, i, c, t) for c in ["mops", "p50_ns", "p95_ns", "p99_ns", "p999_ns", "max_ns", "gc_pause_ms"]]
            md.append(f"| {int(t)} | {STYLE[i][0]} | {v[0]:.2f} | {v[1]:.0f} | {v[2]:.0f} | {v[3]:.0f} | {v[4]:.0f} | {v[5]:.0f} | {v[6]:.1f} |")
    (HERE / "summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    print(f"\nГрафики: {', '.join(sorted(p.name for p in HERE.glob('*.png')))}")


if __name__ == "__main__":
    main()
