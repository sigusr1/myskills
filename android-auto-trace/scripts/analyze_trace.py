#!/usr/bin/env python3
"""Analyze Perfetto trace: process CPU usage and slice durations."""

import argparse
import os
import subprocess
import sys
import tempfile
import urllib.request


TP_INSTALL_URL = "https://get.perfetto.dev/trace_processor"


def escape_sql(value):
    """Escape single quotes for SQLite LIKE queries."""
    return value.replace("'", "''")


def get_trace_processor():
    result = subprocess.run(["which", "trace_processor"], capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()

    cache = os.path.expanduser("~/.lingma/tools")
    tp = os.path.join(cache, "trace_processor")
    if os.path.exists(tp):
        return tp

    print("trace_processor not found. Downloading installer...")
    os.makedirs(cache, exist_ok=True)
    try:
        req = urllib.request.Request(TP_INSTALL_URL)
        with urllib.request.urlopen(req, timeout=60) as response:
            with open(tp, 'wb') as f:
                f.write(response.read())
        os.chmod(tp, 0o755)
        print(f"trace_processor installed to {tp}")
        # Pre-run to download the actual binary so later queries aren't polluted
        subprocess.run([tp, "--version"], capture_output=True)
        return tp
    except Exception as e:
        print(f"Download failed: {e}", file=sys.stderr)
        sys.exit(1)


def query(tp, trace, sql):
    with tempfile.NamedTemporaryFile(mode='w', suffix='.sql', delete=False) as f:
        f.write(sql)
        sql_file = f.name
    try:
        cmd = [tp, trace, "-q", sql_file]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"Query failed: {result.stderr}", file=sys.stderr)
            sys.exit(1)
        return result.stdout
    finally:
        os.unlink(sql_file)


def analyze_process(tp, trace, name):
    safe = escape_sql(name)

    summary_sql = f"""
    SELECT
        p.name AS process_name,
        COUNT(DISTINCT t.utid) AS threads,
        ROUND(SUM(ts.dur) / 1e6, 2) AS cpu_ms,
        ROUND((SELECT end_ts - start_ts FROM trace_bounds) / 1e6, 2) AS trace_ms,
        ROUND(SUM(ts.dur) * 100.0 / NULLIF((SELECT SUM(dur) FROM thread_state WHERE state = 'Running'), 0), 2) AS cpu_pct
    FROM process p
    JOIN thread t ON t.upid = p.upid
    JOIN thread_state ts ON ts.utid = t.utid AND ts.state = 'Running'
    WHERE p.name LIKE '%{safe}%'
    GROUP BY p.upid
    ORDER BY cpu_ms DESC;
    """

    thread_sql = f"""
    SELECT
        t.name AS thread_name,
        ROUND(SUM(ts.dur) / 1e6, 2) AS cpu_ms,
        ROUND(SUM(ts.dur) * 100.0 / NULLIF(
            (SELECT SUM(ts2.dur)
             FROM thread_state ts2
             JOIN thread t2 ON t2.utid = ts2.utid
             JOIN process p2 ON p2.upid = t2.upid
             WHERE p2.name LIKE '%{safe}%' AND ts2.state = 'Running'), 0), 2) AS cpu_pct
    FROM process p
    JOIN thread t ON t.upid = p.upid
    JOIN thread_state ts ON ts.utid = t.utid AND ts.state = 'Running'
    WHERE p.name LIKE '%{safe}%'
    GROUP BY t.utid, t.name
    ORDER BY cpu_ms DESC;
    """

    top_slices_sql = f"""
    SELECT
        s.name AS slice_name,
        COUNT(DISTINCT s.id) AS count,
        ROUND(SUM(COALESCE(cpu.cpu_dur, 0)) / 1e6, 2) AS total_cpu_ms,
        ROUND(AVG(COALESCE(cpu.cpu_dur, 0)) / 1e6, 2) AS avg_cpu_ms
    FROM slice s
    JOIN thread_track tt ON s.track_id = tt.id
    JOIN thread t ON tt.utid = t.utid
    JOIN process p ON t.upid = p.upid
    LEFT JOIN (
        SELECT
            s.id AS slice_id,
            COALESCE(SUM(
                MIN(s.ts + s.dur, ts.ts + ts.dur) - MAX(s.ts, ts.ts)
            ), 0) AS cpu_dur
        FROM slice s
        JOIN thread_track tt ON s.track_id = tt.id
        JOIN thread t ON tt.utid = t.utid
        JOIN process p ON t.upid = p.upid
        JOIN thread_state ts ON ts.utid = t.utid
            AND ts.ts < s.ts + s.dur
            AND ts.ts + ts.dur > s.ts
            AND ts.state = 'Running'
        WHERE p.name LIKE '%{safe}%'
        GROUP BY s.id
    ) cpu ON cpu.slice_id = s.id
    WHERE p.name LIKE '%{safe}%'
    GROUP BY s.name
    ORDER BY SUM(COALESCE(cpu.cpu_dur, 0)) DESC
    LIMIT 10;
    """

    summary = query(tp, trace, summary_sql)
    threads = query(tp, trace, thread_sql)
    top_slices = query(tp, trace, top_slices_sql)
    return summary + "\n=== Per-Thread Breakdown ===\n" + threads + "\n=== Top 10 Slices by CPU Time ===\n" + top_slices


def analyze_slice(tp, trace, name):
    safe = escape_sql(name)

    summary_sql = f"""
    SELECT
        s.name AS slice_name,
        COUNT(DISTINCT s.id) AS count,
        ROUND(SUM(cpu.cpu_dur) / 1e6, 2) AS total_cpu_ms,
        ROUND(AVG(cpu.cpu_dur) / 1e6, 2) AS avg_cpu_ms,
        ROUND(SUM(cpu.cpu_dur) * 100.0 / (SELECT end_ts - start_ts FROM trace_bounds), 2) AS cpu_pct
    FROM slice s
    JOIN thread_track tt ON s.track_id = tt.id
    JOIN thread t ON tt.utid = t.utid
    LEFT JOIN (
        SELECT
            s.id AS slice_id,
            COALESCE(SUM(
                MIN(s.ts + s.dur, ts.ts + ts.dur) - MAX(s.ts, ts.ts)
            ), 0) AS cpu_dur
        FROM slice s
        JOIN thread_track tt ON s.track_id = tt.id
        JOIN thread t ON tt.utid = t.utid
        JOIN thread_state ts ON ts.utid = t.utid
            AND ts.ts < s.ts + s.dur
            AND ts.ts + ts.dur > s.ts
            AND ts.state = 'Running'
        WHERE s.name LIKE '%{safe}%'
        GROUP BY s.id
    ) cpu ON cpu.slice_id = s.id
    WHERE s.name LIKE '%{safe}%'
    GROUP BY s.name
    ORDER BY total_cpu_ms DESC;
    """

    top10_sql = f"""
    SELECT
        s.ts AS timestamp,
        p.name AS process_name,
        t.name AS thread_name,
        ROUND(COALESCE(cpu.cpu_dur, 0) / 1e6, 2) AS cpu_ms
    FROM slice s
    JOIN thread_track tt ON s.track_id = tt.id
    JOIN thread t ON tt.utid = t.utid
    JOIN process p ON t.upid = p.upid
    LEFT JOIN (
        SELECT
            s.id AS slice_id,
            COALESCE(SUM(
                MIN(s.ts + s.dur, ts.ts + ts.dur) - MAX(s.ts, ts.ts)
            ), 0) AS cpu_dur
        FROM slice s
        JOIN thread_track tt ON s.track_id = tt.id
        JOIN thread t ON tt.utid = t.utid
        JOIN thread_state ts ON ts.utid = t.utid
            AND ts.ts < s.ts + s.dur
            AND ts.ts + ts.dur > s.ts
            AND ts.state = 'Running'
        WHERE s.name LIKE '%{safe}%'
        GROUP BY s.id
    ) cpu ON cpu.slice_id = s.id
    WHERE s.name LIKE '%{safe}%'
    ORDER BY COALESCE(cpu.cpu_dur, 0) DESC
    LIMIT 10;
    """

    summary = query(tp, trace, summary_sql)
    top10 = query(tp, trace, top10_sql)
    return summary + "\n=== Top 10 Instances by CPU Time ===\n" + top10


def main():
    parser = argparse.ArgumentParser(description="Analyze Perfetto trace")
    parser.add_argument("trace", help="Path to .perfetto-trace file")
    parser.add_argument("-p", "--process", help="Process name to analyze")
    parser.add_argument("-s", "--slice", help="Slice name to analyze")
    args = parser.parse_args()

    if not os.path.exists(args.trace):
        print(f"File not found: {args.trace}", file=sys.stderr)
        sys.exit(1)

    tp = get_trace_processor()

    if args.process:
        print(f"\n=== Process CPU: '{args.process}' ===")
        print(analyze_process(tp, args.trace, args.process))

    if args.slice:
        print(f"\n=== Slice CPU: '{args.slice}' ===")
        print(analyze_slice(tp, args.trace, args.slice))

    if not any([args.process, args.slice]):
        print("Specify --process or --slice", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
