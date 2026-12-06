"""Train a genuine on-device MLP forecasting temperature and humidity +5 minutes.

Usage:
  python train_t04.py --csv path/to/coreiot_export.csv

Requires: numpy, pandas, scikit-learn.
Outputs model_t04.h and evaluation.txt in --output-dir (default: this script's directory).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

BASE = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    epilog = (
        "How to export CSV from CoreIOT:\n"
        "  1. Open your CoreIOT Dashboard (or Device -> Latest Telemetry / Time-series widget).\n"
        "  2. Select the time range covering continuous sensor readings (>= 40 valid 1-min windows).\n"
        "  3. Export as CSV containing columns: timestamp, temperature, humidity.\n"
        "     CoreIOT typically exports semicolon-delimited CSV (';'); '--sep auto' handles both ';'\n"
        "     and ','.\n"
        "  4. Alternatively, collect samples locally using:\n"
        "     python collect_data.py --url http://127.0.0.1:8000/api/status --output data.csv\n"
    )
    parser = argparse.ArgumentParser(
        description="Train the T04 TinyML MLP model (+5m temperature/humidity) and export model_t04.h.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--csv",
        required=True,
        type=Path,
        help="Path to the CoreIOT CSV export (or collect_data.py CSV) with timestamp, temperature, humidity.",
    )
    parser.add_argument(
        "--sep",
        choices=("auto", ";", ","),
        default="auto",
        help="CSV delimiter ('auto' inspects the header line; default: auto).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=BASE,
        help=f"Directory to write model_t04.h and evaluation.txt (default: {BASE}).",
    )
    return parser.parse_args()


def detect_separator(csv_path: Path) -> str:
    with csv_path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        header = handle.readline()
    if ";" in header and "," not in header:
        return ";"
    if "," in header and ";" not in header:
        return ","
    return ";" if header.count(";") >= header.count(",") else ","


def floats(values, np_mod) -> str:
    def cpp_float(x: float) -> str:
        if not np_mod.isfinite(x):
            return "0.0f"
        number = f"{float(x):.9g}"
        if "." not in number and "e" not in number:
            number += ".0"
        return number + "f"

    return ", ".join(cpp_float(x) for x in np_mod.asarray(values).flatten())


def main() -> int:
    args = parse_args()
    csv_path = args.csv.expanduser().resolve()

    if not csv_path.exists():
        print(
            f"ERROR: CSV file not found: {csv_path}\n"
            "Export a telemetry CSV from CoreIOT (columns: timestamp, temperature, humidity)\n"
            "or collect one locally with collect_data.py, then re-run with --csv <path>.",
            file=sys.stderr,
        )
        return 1
    if not csv_path.is_file():
        print(f"ERROR: --csv path is not a file: {csv_path}", file=sys.stderr)
        return 1

    try:
        import numpy as np
        import pandas as pd
        from sklearn.metrics import mean_absolute_error, mean_squared_error
        from sklearn.neural_network import MLPRegressor
        from sklearn.preprocessing import StandardScaler
    except ImportError as exc:
        print(
            f"ERROR: Missing required Python package ({exc}).\n"
            "Install dependencies with:\n"
            "  pip install numpy pandas scikit-learn",
            file=sys.stderr,
        )
        return 1

    sep = detect_separator(csv_path) if args.sep == "auto" else args.sep
    df = pd.read_csv(csv_path, sep=sep)
    df.columns = [c.strip().lower() for c in df.columns]
    required = {"timestamp", "temperature", "humidity"}
    if not required.issubset(df.columns):
        raise ValueError(f"CSV must contain {required}. Found {list(df.columns)} (sep={sep!r})")

    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    for col in ("temperature", "humidity"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["timestamp", "temperature", "humidity"]).sort_values("timestamp")
    df = df[(df.temperature.between(-10, 60)) & (df.humidity.between(0, 100))]
    df = df.drop_duplicates("timestamp", keep="last").set_index("timestamp")

    # A new segment begins at each outage > 2 minutes: never interpolate across outages.
    segment_id = (df.index.to_series().diff().dt.total_seconds().fillna(0) > 120).cumsum()
    xs, ys, groups = [], [], []
    for seg_no, (_, segment) in enumerate(df.groupby(segment_id)):
        # 1-minute values; interpolate at most a single missing minute within a segment.
        minute = segment[["temperature", "humidity"]].resample("1min").mean()
        minute = minute.interpolate(limit=1, limit_area="inside")
        vals = minute.to_numpy(dtype=np.float32)
        # Six input minutes [t-5,...,t], target t+5 => 12 features and 2 outputs.
        for i in range(5, len(vals) - 5):
            history = vals[i - 5 : i + 1]
            target = vals[i + 5]
            if not np.isfinite(history).all() or not np.isfinite(target).all():
                continue
            xs.append(history.flatten())
            ys.append(target)
            groups.append(seg_no)

    x = np.asarray(xs, dtype=np.float32)
    y = np.asarray(ys, dtype=np.float32)
    if len(x) < 40:
        raise ValueError(f"Only {len(x)} valid windows; collect more sensor history first.")

    # Chronological holdout within each continuous segment, purged by 10 min to
    # prevent overlapping history/labels between training and evaluation.
    train_ids, test_ids = [], []
    for group in sorted(set(groups)):
        ids = np.flatnonzero(np.asarray(groups) == group)
        if len(ids) < 40:
            continue
        cut = int(len(ids) * 0.75)
        train_ids.extend(ids[: max(0, cut - 10)])
        test_ids.extend(ids[cut:])
    train_ids = np.asarray(train_ids, dtype=int)
    test_ids = np.asarray(test_ids, dtype=int)
    if len(train_ids) < 30 or len(test_ids) < 10:
        raise ValueError("Not enough time-separated training/evaluation windows.")

    sx, sy = StandardScaler(), StandardScaler()
    xtrain = sx.fit_transform(x[train_ids])
    ytrain = sy.fit_transform(y[train_ids])
    model = MLPRegressor(
        hidden_layer_sizes=(16, 8),
        activation="relu",
        solver="lbfgs",
        alpha=1.0,
        max_iter=800,
        random_state=42,
    )
    model.fit(xtrain, ytrain)
    pred = sy.inverse_transform(model.predict(sx.transform(x[test_ids])))
    baseline = x[test_ids, -2:]  # Persistence: current T/H as the +5m forecast.

    def metrics(predictions):
        return [
            (
                mean_absolute_error(y[test_ids, c], predictions[:, c]),
                np.sqrt(mean_squared_error(y[test_ids, c], predictions[:, c])),
            )
            for c in range(2)
        ]

    mlp_metrics = metrics(pred)
    base_metrics = metrics(baseline)

    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # Export standard dense-layer inference; no TensorFlow dependency on YoloUNO.
    header = [
        "#pragma once",
        "#include <math.h>",
        "// Generated by train_t04.py. Inputs: six 1-minute samples oldest -> newest.",
        "// Output: temperature and humidity forecast +5 minutes from newest sample.",
        "namespace TinyRoom {",
        f"static constexpr float XMEAN[12] = {{{floats(sx.mean_, np)}}};",
        f"static constexpr float XSCALE[12] = {{{floats(sx.scale_, np)}}};",
        f"static constexpr float YMEAN[2] = {{{floats(sy.mean_, np)}}};",
        f"static constexpr float YSCALE[2] = {{{floats(sy.scale_, np)}}};",
    ]
    for i, (w, b) in enumerate(zip(model.coefs_, model.intercepts_)):
        header += [
            f"static constexpr float W{i}[{w.size}] = {{{floats(w, np)}}};",
            f"static constexpr float B{i}[{b.size}] = {{{floats(b, np)}}};",
        ]
    header += [
        "inline void predict(const float samples[12], float out[2]) {",
        "  float a[12], h1[16], h2[8], y[2];",
        "  for (int i=0;i<12;++i) a[i]=(samples[i]-XMEAN[i])/XSCALE[i];",
        "  for (int j=0;j<16;++j) { float v=B0[j]; for(int i=0;i<12;++i) v+=a[i]*W0[i*16+j]; h1[j]=fmaxf(0.0f,v); }",
        "  for (int j=0;j<8;++j) { float v=B1[j]; for(int i=0;i<16;++i) v+=h1[i]*W1[i*8+j]; h2[j]=fmaxf(0.0f,v); }",
        "  for (int j=0;j<2;++j) { float v=B2[j]; for(int i=0;i<8;++i) v+=h2[i]*W2[i*2+j]; y[j]=v*YSCALE[j]+YMEAN[j]; }",
        "  out[0]=y[0]; out[1]=y[1];",
        "}",
        "} // namespace TinyRoom",
    ]
    model_path = output_dir / "model_t04.h"
    model_path.write_text("\n".join(header) + "\n", encoding="utf-8")

    report = [
        f"CSV records (after filtering/dedup): {len(df)}",
        f"Valid supervised windows: {len(x)}",
        f"Train windows: {len(train_ids)}",
        f"Test windows: {len(test_ids)}",
        "Horizon: 5 minutes; 6 historical observations at 1-minute resolution.",
        "Evaluation: chronological last 25% of each long segment, 10-minute purge before holdout.",
        "WARNING: only a few sessions; metrics are preliminary, not reliable generalization proof.",
    ]
    for c, name in enumerate(("temperature (C)", "humidity (%)")):
        report += [
            f"{name}: MLP MAE={mlp_metrics[c][0]:.4f}, RMSE={mlp_metrics[c][1]:.4f}; "
            f"Persistence MAE={base_metrics[c][0]:.4f}, RMSE={base_metrics[c][1]:.4f}"
        ]
    eval_path = output_dir / "evaluation.txt"
    eval_path.write_text("\n".join(report) + "\n", encoding="utf-8")
    print("\n".join(report))
    print("Exported:", model_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
