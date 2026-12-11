"""Runner for the serialization benchmark (PRD section 10).

Iterates subjects x sizes x formats, builds each fixture once, measures every format
against it, prints a readable table, and writes a CSV. Targets for the PRD's N1
("binary/columnar materially faster than JSON") are set from the numbers this emits.

Examples
--------
Quick baseline (default, small sizes, fast)::

    python -m compas_benchmarks.serialization.run

Full PRD corpus (large; slow and memory-hungry)::

    python -m compas_benchmarks.serialization.run --preset full

Subset::

    python -m compas_benchmarks.serialization.run --subjects mesh pointcloud --formats json

Also measure ``json`` and ``compas_pb`` against compas 3, reported as ``json@compas3`` and
``compas_pb@compas3`` (the variant resolves the latest compas_pb that supports compas 3)::

    python -m compas_benchmarks.serialization.run --variant compas3=compas==3.0.0 --variant-formats json compas_pb
"""

import argparse
import contextlib
import csv
import importlib.metadata
import os
import sys
import time

import compas

from compas_benchmarks.serialization import fixtures
from compas_benchmarks.serialization import formats
from compas_benchmarks.serialization import metrics
from compas_benchmarks.serialization import report
from compas_benchmarks.serialization import samples
from compas_benchmarks.serialization import variants

# Results are written next to where the benchmark is invoked from (the repository root in
# normal use), never into the installed package.
RESULTS_DIR = os.path.join(os.getcwd(), "results")

# Sizes are element counts (vertices / points / nodes / primitives). DEFAULT_SIZES applies
# to any subject not given explicit sizes in PRESETS.
#
# The PRD (10.1) lists 5e6 vertices / 5e7 points as the largest sizes; the "full" preset caps
# at 1e6 elements so a run completes in reasonable time and memory. (Larger sizes are dominated
# by the tracemalloc peak-memory probe, which traces every allocation during deserialize.) The
# binary-vs-JSON scaling trend for N1 is already clear across the 1e3 -> 1e6 sweep.
DEFAULT_SIZES = {
    "quick": [1000, 10000],
    "full": [1000, 100000, 1000000],
}
PRESETS = {
    "quick": {
        "pointcloud": [10000, 100000],
    },
    "full": {
        "mesh": [1000, 100000, 1000000],
        "mesh_attrs": [1000, 100000, 1000000],
        "pointcloud": [10000, 100000, 1000000],
    },
}


def _sizes_for(preset, subject):
    return PRESETS[preset].get(subject, DEFAULT_SIZES[preset])


CSV_COLUMNS = [
    "subject",
    "size",
    "format",
    "size_bytes",
    "compression_vs_json",
    # timing (seconds; median over --repeat runs, with spread)
    "dump_median_s",
    "dump_stdev_s",
    "load_median_s",
    "load_stdev_s",
    "roundtrip_median_s",
    # throughput on the serialized payload (MB of wire per second)
    "dump_mb_s",
    "load_mb_s",
    "peak_mem_bytes",
    "lossless",
    "data_equal",
    "canonical_hash_equal",
    # fidelity of lossy profiles (float32 etc.) — quantified coordinate error
    "max_abs_error",
    "rms_error",
    "note",
]


def _mb_per_s(size_bytes, seconds):
    if not seconds:
        return float("nan")
    return round((size_bytes / 1e6) / seconds, 3)


def _human_bytes(n):
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024 or unit == "GB":
            return "{:.1f}{}".format(n, unit)
        n /= 1024.0


def _human_time(seconds):
    if seconds < 1:
        return "{:.0f}ms".format(seconds * 1000)
    if seconds < 60:
        return "{:.1f}s".format(seconds)
    return "{:.0f}m{:02.0f}s".format(seconds // 60, seconds % 60)


def _progress(enabled, message):
    """Report progress on stderr, where it cannot be mistaken for part of the results table.

    Every call happens between measurements, never inside one: the timed regions live in
    :func:`metrics.measure`, so no I/O of this function is ever inside a stopwatch.
    """
    if enabled:
        print(message, file=sys.stderr, flush=True)


def _coverage():
    """How many of compas_pb's native serializable types the corpus exercises.

    Returns ``{"benchmarked", "serializable", "missing"}`` or ``None`` if compas_pb is absent.
    """
    try:
        import compas_pb.conversions  # noqa: F401  (import registers the serializers)
        from compas_pb.registry import SerializerRegistry

        serializable = {t.__name__ for t in SerializerRegistry._SERIALIZERS}
    except Exception:
        return None
    benchmarked = set()
    for factory in fixtures.SUBJECTS.values():
        obj = factory(2)
        item = obj[0] if isinstance(obj, (list, tuple)) else obj
        benchmarked.add(type(item).__name__)
    return {
        "benchmarked": len(benchmarked & serializable),
        "serializable": len(serializable),
        "missing": sorted(serializable - benchmarked),
    }


def run(subjects, preset, format_names, repeat, seed, progress=True):
    """Measure every format against every subject at every size of the preset.

    Parameters
    ----------
    progress : bool, optional
        Report each batch on stderr as it completes. A full run takes minutes with nothing
        else to show for it, so this is on by default; the results themselves go to stdout.

    Returns
    -------
    list[dict]
    """
    active_formats = [f for f in formats.formats() if f.available and (not format_names or f.name in format_names)]
    if not active_formats:
        raise SystemExit("No matching available formats.")

    batches = [(subject, size) for subject in subjects for size in _sizes_for(preset, subject)]
    _progress(
        progress,
        "Benchmarking {} formats over {} batches ({} timed runs each): {}".format(len(active_formats), len(batches), repeat, ", ".join(f.name for f in active_formats)),
    )
    started = time.perf_counter()
    rows = []

    for index, (subject, size) in enumerate(batches, start=1):
        factory = fixtures.SUBJECTS[subject]
        _progress(progress, "[{}/{}] {} @ {:,}".format(index, len(batches), subject, size))

        # Build a fresh fixture per format: serializing accesses .guid on some paths (JSON
        # forces it), which would mutate a shared object and unfairly change what a later
        # format encodes. A pristine object per format keeps each measurement independent.
        measured = {}
        for fmt in active_formats:
            measured[fmt.name] = metrics.measure(fmt, factory(size, seed), repeat=repeat)
            # Printed after the measurement returns, so it cannot land inside a timed region.
            _progress(
                progress,
                "         {:<22} {:>9} {:>8} {}".format(
                    fmt.name,
                    _human_bytes(measured[fmt.name]["size_bytes"]),
                    _human_time(measured[fmt.name]["dump_median_s"] + measured[fmt.name]["load_median_s"]),
                    "" if measured[fmt.name]["lossless"] else "lossy",
                ).rstrip(),
            )
        json_size = measured.get("json", {}).get("size_bytes")

        for fmt in active_formats:
            m = measured[fmt.name]
            ratio = (json_size / m["size_bytes"]) if json_size else float("nan")
            roundtrip = m["dump_median_s"] + m["load_median_s"]
            rows.append(
                {
                    "subject": subject,
                    "size": size,
                    "format": fmt.name,
                    "size_bytes": m["size_bytes"],
                    "compression_vs_json": round(ratio, 3),
                    "dump_median_s": round(m["dump_median_s"], 6),
                    "dump_stdev_s": round(m["dump_stdev_s"], 6),
                    "load_median_s": round(m["load_median_s"], 6),
                    "load_stdev_s": round(m["load_stdev_s"], 6),
                    "roundtrip_median_s": round(roundtrip, 6),
                    "dump_mb_s": _mb_per_s(m["size_bytes"], m["dump_median_s"]),
                    "load_mb_s": _mb_per_s(m["size_bytes"], m["load_median_s"]),
                    "peak_mem_bytes": m["peak_mem_bytes"],
                    "lossless": m["lossless"],
                    "data_equal": m["data_equal"],
                    "canonical_hash_equal": m["canonical_hash_equal"],
                    "max_abs_error": m["max_abs_error"],
                    "rms_error": m["rms_error"],
                    "note": fmt.note,
                }
            )

    _progress(progress, "Done: {} rows in {}\n".format(len(rows), _human_time(time.perf_counter() - started)))
    return rows


def add_variants(rows, environments, subjects, preset, format_names, repeat, seed, progress=True):
    """Measure ``format_names`` in each prepared variant environment and merge them into ``rows``.

    Each variant runs in its own environment (see :mod:`variants`); its formats are reported
    as ``<format>@<variant>`` and slotted in after the main formats of the same batch.

    Returns
    -------
    list[dict]
    """
    merged = list(rows)
    for environment in environments:
        variant_rows = variants.measure(environment, subjects, preset, format_names, repeat, seed, progress=progress)
        merged += variants.relabel(variant_rows, environment.name, rows)

    order = {subject: index for index, subject in enumerate(subjects)}
    merged.sort(key=lambda row: (order[row["subject"]], int(row["size"])))
    return merged


def print_table(rows):
    header = "{:<12} {:>10} {:>10} {:>10} {:>10} {:>10} {:>10} {:>10} {:>8}".format("subject", "size", "format", "size", "dump_s", "load_s", "trip_s", "peak", "lossless")
    print(header)
    print("-" * len(header))
    for r in rows:
        print(
            "{:<12} {:>10} {:>10} {:>10} {:>10.5f} {:>10.5f} {:>10.5f} {:>10} {:>8}".format(
                r["subject"],
                r["size"],
                r["format"],
                _human_bytes(r["size_bytes"]),
                r["dump_median_s"],
                r["load_median_s"],
                r["roundtrip_median_s"],
                _human_bytes(r["peak_mem_bytes"]),
                str(r["lossless"]),
            )
        )


def write_csv(rows, out_path):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
    return out_path


def _installed_version(distribution):
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def main():
    parser = argparse.ArgumentParser(description="COMPAS serialization benchmark (PRD phase 1).")
    parser.add_argument("--subjects", nargs="+", choices=sorted(fixtures.SUBJECTS), default=sorted(fixtures.SUBJECTS))
    parser.add_argument("--preset", choices=sorted(PRESETS), default="quick")
    parser.add_argument("--formats", nargs="*", default=None, help="Subset of format names; default all available.")
    parser.add_argument("--repeat", type=int, default=5, help="Timed runs per measurement (median reported).")
    parser.add_argument("--seed", type=int, default=fixtures.DEFAULT_SEED)
    parser.add_argument("--out", default=os.path.join(RESULTS_DIR, "baseline_quick.csv"), help="CSV output path.")
    parser.add_argument("--no-samples", action="store_true", help="Skip writing encoded-format samples.")
    parser.add_argument("--quiet", action="store_true", help="Suppress the per-batch progress reported on stderr.")
    parser.add_argument(
        "--variant",
        action="append",
        default=[],
        metavar="NAME=SOURCE",
        help="Also measure --variant-formats against another compas, reported as <format>@NAME. "
        "SOURCE is git:<ref> of compas-dev/compas or any requirement uv pip accepts. Repeatable; needs uv.",
    )
    parser.add_argument("--variant-formats", nargs="+", default=["json"], help="Formats measured against each --variant (default: json).")
    args = parser.parse_args()

    try:
        specs = [variants.parse(spec) for spec in args.variant]
    except ValueError as error:
        parser.error(str(error))

    with contextlib.ExitStack() as stack:
        # Variants are set up before the baseline runs, so a branch that does not install
        # fails the run in seconds rather than after the whole benchmark.
        environments = [stack.enter_context(variants.prepared(spec, progress=not args.quiet)) for spec in specs]
        rows = run(args.subjects, args.preset, args.formats, args.repeat, args.seed, progress=not args.quiet)
        rows = add_variants(rows, environments, args.subjects, args.preset, args.variant_formats, args.repeat, args.seed, progress=not args.quiet)
        variant_descriptions = {environment.name: environment.description for environment in environments}
    print_table(rows)
    out = write_csv(rows, args.out)
    meta = {"preset": args.preset, "repeat": args.repeat, "seed": args.seed, "compas": compas.__version__}
    compas_pb_version = _installed_version("compas_pb")
    if compas_pb_version:
        meta["compas_pb"] = compas_pb_version
    meta["variants"] = variant_descriptions
    meta["coverage"] = _coverage()
    html_out = report.write_html(rows, os.path.splitext(out)[0] + ".html", meta=meta)
    print("\nWrote {} rows to {}\nWrote report to {}".format(len(rows), out, html_out))

    if not args.no_samples:
        sample_files = samples.dump_samples(os.path.join(os.path.dirname(out) or ".", "samples"), seed=args.seed)
        print("Wrote {} encoded-format samples to {}/samples/".format(len(sample_files), os.path.dirname(out) or "."))


if __name__ == "__main__":
    main()
