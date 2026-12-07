#!/usr/bin/env python3
"""Сравнение Rust и .NET: запускает замеры и строит графики.

    pip install matplotlib
    python3 analyze/analyze.py --run                          # собрать, прогнать оба языка 3 раза, нарисовать
    python3 analyze/analyze.py --run --runs 5 --n 1000000     # побольше
    python3 analyze/analyze.py                                # только перерисовать по готовым CSV
    python3 analyze/analyze.py --experiments                  # эксперименты с кешем Rust (папка experiments/)
    python3 analyze/analyze.py --experiments --runs 5 --n 3000000

Rust и .NET запускаются по очереди (rust, dotnet, rust, dotnet, ...): если машина
в какой-то момент была занята, это заденет оба языка поровну.

Эксперименты (--experiments) — 7 вариантов кеша на Rust: что дают ключ u128, with_capacity,
параллельный прогрев, арена, готовый HTTP-ответ. Результат:
    experiments.csv     сырые данные, строка на вариант и запуск
    experiments.md      таблица: среднее по запускам
    experiments.png     прогрев, память и время get по вариантам

В папке analyze/ появятся:
    results.csv         сырые данные — строки, которые пишут обе программы
    summary.md          таблица: среднее по запускам
    warmup_memory.png   прогрев кеша и память
    throughput.png      сколько get в секунду при разном числе читателей
    latency.png         задержки p95, p99, p99.9
    gc.png              паузы сборщика мусора .NET (у Rust его нет)
"""

import argparse
import csv
import subprocess
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")  # рисуем в файлы, окно не открываем
import matplotlib.pyplot as plt  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CSV = HERE / "results.csv"

# Цвет закреплён за языком: синий — Rust, оранжевый — .NET. С предвыделением — насыщенный цвет
# и сплошная линия, без него — светлый и пунктир. Маркеры разные, чтобы различать без цвета.
#        impl          подпись              цвет       маркер  линия
STYLE = {"rust":       ("Rust",            "#93bdf0", "o", "--"),
         "rust+cap":   ("Rust + capacity", "#2a78d6", "o", "-"),
         "dotnet":     (".NET",            "#f4ad8f", "s", "--"),
         "dotnet+cap": (".NET + capacity", "#eb6834", "s", "-")}
plt.rcParams.update({"axes.grid": True, "axes.axisbelow": True, "grid.color": "#e4e3df",
                     "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False})


# -----------------------------------------------------------------------------
# Запуск замеров
# -----------------------------------------------------------------------------

def sh(cmd, cwd):
    print("$", " ".join(map(str, cmd)), flush=True)
    subprocess.run(list(map(str, cmd)), cwd=cwd, check=True)


def run_benchmarks(runs, n, secs):
    sh(["cargo", "build", "--release", "-q"], ROOT / "rust")
    sh(["dotnet", "build", "-c", "Release", "--nologo", "-v", "q"], ROOT / "dotnet")
    CSV.unlink(missing_ok=True)
    common = ["bench", "--out", CSV, "--n", n, "--secs", secs]
    # В каждом запуске все четыре варианта по очереди: если машина была занята, заденет всех.
    for r in range(1, runs + 1):
        for cap in ([], ["--capacity"]):
            sh(["cargo", "run", "--release", "-q", "--"] + common + ["--run", r] + cap, ROOT / "rust")
            sh(["dotnet", "run", "-c", "Release", "--no-build", "--"] + common + ["--run", r] + cap, ROOT / "dotnet")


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


# -----------------------------------------------------------------------------
# Эксперименты с кешем (experiments/)
# -----------------------------------------------------------------------------

EXP_CSV = HERE / "experiments.csv"
BASELINE, ACCEPTED, REJECTED = "#52514e", "#2a78d6", "#b5b3ad"  # как сейчас / берём / отвергли


def decision(variant, accepted):
    if variant == "base":
        return "как сейчас", BASELINE
    return ("берём", ACCEPTED) if accepted else ("отвергли", REJECTED)


def spaced(n):
    return f"{int(n):,}".replace(",", " ")


def run_experiments(runs, n):
    sh(["cargo", "build", "--release", "-q"], ROOT / "experiments")
    sh(["cargo", "run", "--release", "-q", "--", "--runs", runs, "--n", n, "--out", EXP_CSV], ROOT / "experiments")


def plot_experiments():
    with open(EXP_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    order = list(dict.fromkeys(r["variant"] for r in rows))  # порядок как в файле
    info = {r["variant"]: (r["what"], r["accepted"] == "true") for r in rows}

    def stats(col):
        out = {}
        for v in order:
            xs = [float(r[col]) for r in rows if r["variant"] == v]
            out[v] = (mean(xs), min(xs), max(xs))
        return out

    panels = [("warmup_ms", "Прогрев, мс (меньше — лучше)"),
              ("cache_mb", "Память кеша, МБ (меньше — лучше)"),
              ("get_buf_ns", "Один get, нс (меньше — лучше)")]
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.6), sharey=True)
    y = list(range(len(order)))[::-1]  # первый вариант сверху
    colors = [decision(v, info[v][1])[1] for v in order]
    for ax, (col, title) in zip(axes, panels):
        s = stats(col)
        means = [s[v][0] for v in order]
        err = [[s[v][0] - s[v][1] for v in order], [s[v][2] - s[v][0] for v in order]]
        ax.barh(y, means, color=colors, height=0.6, xerr=err, ecolor="#0b0b0b", capsize=3)
        for yi, v in zip(y, order):  # подпись правее уса, чтобы не налезала
            ax.annotate(f"{s[v][0]:.0f}", (s[v][2], yi), xytext=(6, 0), textcoords="offset points",
                        va="center", fontsize=9)
        ax.set_title(title, loc="left")
        ax.grid(axis="y", visible=False)
        ax.margins(x=0.2)
    axes[0].set_yticks(y, [f"{v}: {info[v][0]}" for v in order])
    n, runs = rows[0]["n"], max(int(r["run"]) for r in rows)
    fig.suptitle(f"Варианты кеша на Rust: {spaced(n)} записей, запусков: {runs}, ядер: {rows[0]['cores']}. "
                 "Тёмный — как сейчас, синие — берём, серые — отвергли. Усы — разброс по запускам.",
                 x=0.01, ha="left", fontsize=10, color="#52514e")
    fig.tight_layout()
    fig.savefig(HERE / "experiments.png", dpi=130)

    cols = ["warmup_ms", "cache_mb", "get_copy_ns", "get_buf_ns", "http_ns", "mops"]
    s = {c: stats(c) for c in cols}
    md = [f"# Эксперименты с кешем на Rust\n",
          f"{spaced(n)} записей, среднее по запускам ({runs}), ядер: {rows[0]['cores']}.\n",
          "| Вариант | Что добавлено | Решение | Прогрев, мс | Память, МБ | get с копией, нс | get в буфер, нс | HTTP-ответ, нс | млн get/с |",
          "|---|---|---|---|---|---|---|---|---|"]
    for v in order:
        what, ok = info[v]
        m = [s[c][v][0] for c in cols]
        md.append(f"| {v} | {what} | {decision(v, ok)[0]} | {m[0]:.0f} | {m[1]:.0f} | {m[2]:.0f} | {m[3]:.0f} | {m[4]:.0f} | {m[5]:.2f} |")
    (HERE / "experiments.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run", action="store_true", help="сначала прогнать замеры Rust и .NET")
    p.add_argument("--experiments", action="store_true", help="прогнать эксперименты с кешем Rust")
    p.add_argument("--runs", type=int, default=None, help="запусков (замеры: 3, эксперименты: 5)")
    p.add_argument("--n", type=int, default=1_000_000, help="записей в кеше")
    p.add_argument("--secs", type=float, default=3, help="секунд на каждую ступень")
    a = p.parse_args()
    if a.experiments:
        run_experiments(a.runs or 5, a.n)
    if a.run:
        run_benchmarks(a.runs or 3, a.n, a.secs)

    if EXP_CSV.exists():
        plot_experiments()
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

    langs = [("Rust", "rust"), (".NET", "dotnet")]
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.5))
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

    if len(impls) == 4:
        plot_prealloc(rows)

    # Прогрев и память
    fig, ax = plt.subplots(1, 3, figsize=(16, 4))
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
