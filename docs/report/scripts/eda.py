"""EDA on the release-inactivity v1 dataset (train split only) for the report."""
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu

data_dir, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
out_dir.mkdir(parents=True, exist_ok=True)
splits = {s: pd.read_parquet(data_dir / f"{s}.parquet") for s in ("train", "validation", "test")}
core = ["package_age_days", "releases_total", "days_since_latest_release",
        "release_count_3m", "release_count_6m", "release_count_12m"]
extra = ["active_release_months_12m", "release_count_previous_12m", "median_release_gap_days_24m"]
result = {"splits": {}}
for name, df in splits.items():
    result["splits"][name] = {
        "rows": len(df), "label_1": int((df.label == 1).sum()), "label_0": int((df.label == 0).sum()),
        "packages": int(df.package_id.nunique()), "repo_groups": int(df.repo_group_id.nunique()),
        "cutoff_min": str(df.cutoff_at.min())[:10], "cutoff_max": str(df.cutoff_at.max())[:10],
    }
train = splits["train"]
result["train_by_year"] = (
    train.assign(year=train.cutoff_at.astype(str).str[:4]).groupby(["year", "label"]).size()
    .unstack(fill_value=0).rename(columns=str).to_dict(orient="index"))
stats = {}
for col in core + extra:
    a, b = train.loc[train.label == 0, col].dropna(), train.loc[train.label == 1, col].dropna()
    p = mannwhitneyu(a, b).pvalue
    stats[col] = {"missing_pct": float(train[col].isna().mean() * 100),
                  "released_median": float(a.median()), "released_iqr": [float(a.quantile(.25)), float(a.quantile(.75))],
                  "inactive_median": float(b.median()), "inactive_iqr": [float(b.quantile(.25)), float(b.quantile(.75))],
                  "mannwhitney_p": float(p)}
result["feature_stats"] = stats
corr = train[core].rank().corr()  # Spearman
result["spearman_core"] = corr.round(3).to_dict()
(out_dir / "eda.json").write_text(json.dumps(result, indent=2))

# Figure 1: distributions by class (log1p scale)
labels = {"package_age_days": "Package age (days)", "releases_total": "Total releases",
          "days_since_latest_release": "Days since latest release", "release_count_3m": "Releases, last 3 months",
          "release_count_6m": "Releases, last 6 months", "release_count_12m": "Releases, last 12 months"}
fig, axes = plt.subplots(2, 3, figsize=(11, 6))
for ax, col in zip(axes.flat, core):
    groups = [np.log1p(train.loc[train.label == k, col].dropna()) for k in (0, 1)]
    bp = ax.boxplot(groups, widths=0.55, patch_artist=True, showfliers=False)
    for patch, color in zip(bp["boxes"], ("#4C78A8", "#F58518")):
        patch.set_facecolor(color); patch.set_alpha(0.75)
    ax.set_xticks([1, 2], ["Released (0)", "Inactive (1)"])
    ax.set_title(labels[col], fontsize=10); ax.set_ylabel("log(1 + value)", fontsize=8)
    ax.grid(axis="y", alpha=0.3)
fig.suptitle("Feature distributions by outcome, training split (n = %d)" % len(train), fontsize=11)
fig.tight_layout(); fig.savefig(out_dir / "eda-feature-distributions.png", dpi=200); plt.close(fig)

# Figure 2: Spearman correlation heatmap
short = ["age", "total", "recency", "rel_3m", "rel_6m", "rel_12m"]
fig, ax = plt.subplots(figsize=(5.6, 4.8))
im = ax.imshow(corr.values, cmap="RdBu_r", vmin=-1, vmax=1)
ax.set_xticks(range(6), short, rotation=45, ha="right"); ax.set_yticks(range(6), short)
for i in range(6):
    for j in range(6):
        ax.text(j, i, f"{corr.values[i, j]:.2f}", ha="center", va="center", fontsize=8,
                color="white" if abs(corr.values[i, j]) > 0.6 else "black")
fig.colorbar(im, ax=ax, fraction=0.046, label="Spearman correlation")
ax.set_title("Correlation of the six release features (train)", fontsize=10)
fig.tight_layout(); fig.savefig(out_dir / "eda-correlation.png", dpi=200); plt.close(fig)

# Figure 3: label share by cutoff year
by_year = train.assign(year=train.cutoff_at.astype(str).str[:4]).groupby("year").label.agg(["mean", "size"])
fig, ax = plt.subplots(figsize=(6.5, 3.2))
ax.bar(by_year.index, by_year["size"], color="#9ecae1", label="snapshots")
ax2 = ax.twinx(); ax2.plot(by_year.index, by_year["mean"] * 100, color="#d62728", marker="o", label="% inactive")
ax.set_ylabel("snapshots"); ax2.set_ylabel("% with no release next 12 months"); ax2.set_ylim(0, 100)
ax.set_xlabel("cutoff year"); ax.set_title("Training snapshots and inactivity rate by cutoff year", fontsize=10)
fig.tight_layout(); fig.savefig(out_dir / "eda-by-year.png", dpi=200); plt.close(fig)
print(json.dumps(result, indent=1)[:6000])
