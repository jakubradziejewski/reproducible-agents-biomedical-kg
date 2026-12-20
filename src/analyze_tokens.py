"""Do T2CSS and CYGNET cost more tokens, and does spending more buy accuracy?

1. tokens_per_run.png    median total tokens per run, model x condition (grouped bars);
                         Claude models ran through Claude Code (cached prompt tokens, another
                         agent loop) and stand apart, labelled "via Claude Code"
2. tokens_vs_accuracy.png  one dot per (model, method): x = % change in median tokens against
                         that model's baseline, y = change in exact rate (percentage points).
                         Only within a model, so tokenizers are never compared.
3. tokens.csv            the numbers behind both plots

    uv run python src/analyze_tokens.py
"""
import argparse
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from analyze_repeatability import ROOT, load_runs, via_claude_code  # noqa: E402

OUT_DIR = os.path.join(ROOT, "results", "figures")
CONDITIONS = ["baseline", "t2css", "cygnet", "t2css_cygnet"]
METHODS = CONDITIONS[1:]
LABELS = {"baseline": "baseline", "t2css": "T2CSS", "cygnet": "CYGNET", "t2css_cygnet": "T2CSS + CYGNET"}
# baseline is a neutral grey; the three methods take the first three categorical slots, which
# stay apart for colour-blind readers even all together (as in the scatter plot)
COLORS = {"baseline": "#9c9c9c", "t2css": "#257de0", "cygnet": "#f47230", "t2css_cygnet": "#00b894"}
MARKERS = {"t2css": "o", "cygnet": "s", "t2css_cygnet": "D"}
TEXT, MUTED, GRID = "#191919", "#666666", "#e5e5e5"


def token_table(runs):
    """One row per (model, condition): median tokens, exact rate, and changes vs baseline."""
    df = pd.DataFrame(runs)
    df["exact"] = df["exact"].fillna(False).astype(bool)
    models = list(dict.fromkeys(df["model"]))
    g = df.groupby(["model", "condition"])
    table = pd.DataFrame({
        "n_runs": g.size(),
        "median_tokens": g["tokens"].median(),
        "exact_rate": g["exact"].mean(),
    }).reset_index()
    order = {c: i for i, c in enumerate(CONDITIONS)}
    table["_m"] = table["model"].map({m: i for i, m in enumerate(models)})
    table["_c"] = table["condition"].map(order).fillna(len(order))
    table = table.sort_values(["_m", "_c"]).drop(columns=["_m", "_c"]).reset_index(drop=True)
    table.insert(2, "via_claude_code", table["model"].map(via_claude_code))

    base = table[table["condition"] == "baseline"].set_index("model")
    changes_pct, changes_pp = [], []
    for _, r in table.iterrows():
        if r["condition"] == "baseline" or r["model"] not in base.index:
            changes_pct.append(float("nan"))
            changes_pp.append(float("nan"))
            continue
        b = base.loc[r["model"]]
        tokens = b["median_tokens"]
        changes_pct.append(100 * (r["median_tokens"] - tokens) / tokens if tokens else float("nan"))
        changes_pp.append(100 * (r["exact_rate"] - b["exact_rate"]))
    table["token_change_pct"] = changes_pct
    table["exact_change_pp"] = changes_pp
    return table


def _style(ax):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelcolor=TEXT)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def plot_tokens(table, path):
    """Grouped bars; returns {(model, condition): bar height}."""
    models = list(dict.fromkeys(table["model"]))
    api = [m for m in models if not via_claude_code(m)]
    claude = [m for m in models if via_claude_code(m)]
    gap = 0.8 if api and claude else 0
    x_of = {m: i for i, m in enumerate(api)}
    x_of.update({m: len(api) + gap + i for i, m in enumerate(claude)})

    width = 0.2
    fig, ax = plt.subplots(figsize=(12, 5.2), dpi=150)
    heights = {}
    for k, condition in enumerate(CONDITIONS):
        part = table[table["condition"] == condition]
        if part.empty:
            continue
        xs = [x_of[m] + (k - 1.5) * width for m in part["model"]]
        ax.bar(xs, part["median_tokens"], width=width * 0.9, color=COLORS[condition],
               label=LABELS[condition], edgecolor="white", linewidth=0.5)
        for m, h in zip(part["model"], part["median_tokens"]):
            heights[(m, condition)] = h
    ax.set_xticks([x_of[m] for m in models], [m.replace("claude-", "") if via_claude_code(m) else m
                                              for m in models], rotation=20, ha="right")
    ax.set_ylabel("median total tokens per run", color=TEXT)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
    if claude:
        left, right = min(x_of[m] for m in claude) - 0.5, max(x_of[m] for m in claude) + 0.5
        ax.annotate("Claude, via Claude Code (cached prompt tokens, own agent loop)",
                    xy=((left + right) / 2, 1.0), xycoords=("data", "axes fraction"),
                    ha="center", va="bottom", color=MUTED, fontsize=9)
        ax.axvline(len(api) - 0.5 + gap / 2, color=GRID, linewidth=1.2)
    ax.set_title("Tokens per run, by model and condition", loc="left", color=TEXT, pad=22)
    _style(ax)
    ax.legend(frameon=False, ncol=4, loc="upper left", bbox_to_anchor=(0, 1.0), fontsize=9)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return heights


def _place_labels(fig, ax, labels):
    """Put each label at the first of a few spots next to its dot that does not overlap
    a label placed before."""
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    # every dot is an obstacle too
    taken = []
    for collection in ax.collections:
        for px, py in ax.transData.transform(collection.get_offsets()):
            taken.append(matplotlib.transforms.Bbox([[px - 6, py - 6], [px + 6, py + 6]]))
    spots = [((7, 4), "left"), ((7, -11), "left"), ((-7, 4), "right"), ((-7, -11), "right"),
             ((7, 14), "left"), ((-7, 14), "right")]
    for (x, y), text in sorted(labels.items(), key=lambda kv: (-kv[0][1], kv[0][0])):
        for offset, ha in spots:
            note = ax.annotate(text, (x, y), xytext=offset, textcoords="offset points",
                               fontsize=7, color=MUTED, ha=ha)
            box = note.get_window_extent(renderer).expanded(1.05, 1.15)
            if not any(box.overlaps(other) for other in taken):
                taken.append(box)
                break
            note.remove()
        else:
            taken.append(ax.annotate(text, (x, y), xytext=spots[0][0], textcoords="offset points",
                                     fontsize=7, color=MUTED).get_window_extent(renderer))


def plot_tradeoff(table, path):
    """One dot per (model, method); returns {(model, method): (x, y)}."""
    dots = {}
    fig, ax = plt.subplots(figsize=(9, 6.5), dpi=150)
    ax.axhline(0, color=MUTED, linewidth=0.8)
    ax.axvline(0, color=MUTED, linewidth=0.8)
    labels = {}
    for k, method in enumerate(METHODS):
        part = table[(table["condition"] == method)
                     & table["token_change_pct"].notna() & table["exact_change_pp"].notna()]
        if part.empty:
            continue
        # later methods are drawn smaller on top, so dots at the same place stay visible
        ax.scatter(part["token_change_pct"], part["exact_change_pp"], s=120 - 35 * k,
                   color=COLORS[method], marker=MARKERS[method], label=LABELS[method],
                   edgecolors="white", linewidths=1.5, zorder=3 + k)
        for _, r in part.iterrows():
            point = (r["token_change_pct"], r["exact_change_pp"])
            dots[(r["model"], method)] = point
            name = r["model"].replace("claude-", "") + ("*" if r["via_claude_code"] else "")
            labels.setdefault((round(point[0], 1), round(point[1], 1)), []).append(name)
    # direct labels only off the zero line; the crowd on it is in tokens.csv
    _place_labels(fig, ax, {p: ", ".join(dict.fromkeys(n)) for p, n in labels.items() if p[1] != 0})
    ax.set_xlabel("change in median tokens vs. the same model's baseline (%)", color=TEXT)
    ax.set_ylabel("change in exact rate (percentage points)", color=TEXT)
    ax.text(0.01, 0.99, "cheaper and better", transform=ax.transAxes, va="top", color=MUTED, fontsize=9)
    ax.text(0.99, 0.01, "costlier and worse", transform=ax.transAxes, ha="right", color=MUTED, fontsize=9)
    ax.set_title("Does spending more tokens buy accuracy?", loc="left", color=TEXT)
    ax.annotate("* via Claude Code", xy=(1, 1.01), xycoords="axes fraction", ha="right",
                va="bottom", color=MUTED, fontsize=8)
    _style(ax)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=3, fontsize=9)
    ax.annotate("dots on the 0 line: same exact rate as baseline (all models in tokens.csv)",
                xy=(0.99, 0.5), xycoords="axes fraction", ha="right", va="bottom",
                color=MUTED, fontsize=7)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return dots


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args(argv)
    os.makedirs(args.out_dir, exist_ok=True)
    table = token_table(load_runs())
    table.to_csv(os.path.join(args.out_dir, "tokens.csv"), index=False)
    plot_tokens(table, os.path.join(args.out_dir, "tokens_per_run.png"))
    plot_tradeoff(table, os.path.join(args.out_dir, "tokens_vs_accuracy.png"))
    show = table.copy()
    show["exact_rate"] = (100 * show["exact_rate"]).round(1)
    print(show.round(1).to_string(index=False))
    print(f"\nWrote tokens.csv, tokens_per_run.png and tokens_vs_accuracy.png to {args.out_dir}")


if __name__ == "__main__":
    main()
