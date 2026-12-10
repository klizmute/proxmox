#!/usr/bin/env python3
"""Live nginx + system monitor (Linux/WSL, standard library only)."""
import argparse
import csv
import glob
import os
import time
import urllib.request

TICKS = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")


def read(path):
    with open(path) as f:
        return f.read()


def stub_status(url):
    start = time.monotonic()
    lines = urllib.request.urlopen(url, timeout=2).read().decode().splitlines()
    ms = (time.monotonic() - start) * 1000
    accepts, handled, requests = map(int, lines[2].split())
    states = lines[3].split()
    return {
        "active": int(lines[0].split(":")[1]),
        "accepts": accepts, "handled": handled, "requests": requests,
        "reading": int(states[1]), "writing": int(states[3]),
        "waiting": int(states[5]), "probe_ms": ms,
    }


def cpu_times():
    v = list(map(int, read("/proc/stat").split("\n")[0].split()[1:9]))
    return sum(v), v[3] + v[4]  # total, idle + iowait


def nginx_procs():
    """Return ({pid: cpu_ticks}, summed RSS in MB) for all nginx processes."""
    cpu, rss = {}, 0
    for path in glob.glob("/proc/[0-9]*/stat"):
        try:
            name, rest = read(path).rsplit(")", 1)
        except OSError:
            continue  # process exited
        if name.split("(", 1)[1] != "nginx":
            continue
        f = rest.split()
        cpu[path.split("/")[2]] = int(f[11]) + int(f[12])
        rss += int(f[21]) * PAGE
    return cpu, rss / 1048576


def tcp_counters():
    rows = [l.split() for l in read("/proc/net/netstat").splitlines()
            if l.startswith("TcpExt:")]
    ext = dict(zip(rows[0][1:], map(int, rows[1][1:])))
    return ext.get("ListenOverflows", 0), ext.get("ListenDrops", 0)


def sockets():
    for line in read("/proc/net/sockstat").splitlines():
        if line.startswith("TCP:"):
            f = line.split()
            d = dict(zip(f[1::2], map(int, f[2::2])))
            return d.get("inuse", 0), d.get("tw", 0)
    return 0, 0


def mem_used():
    m = {l.split(":")[0]: int(l.split()[1])
         for l in read("/proc/meminfo").splitlines()}
    total, free = m["MemTotal"], m["MemAvailable"]
    return (total - free) / 1048576, total / 1048576


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8000/nginx_status")
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--csv", default="nginx_metrics.csv")
    args = p.parse_args()

    prev = None
    peak_rps = peak_active = errors = total_reqs = 0
    total_secs = 0.0
    base_over, base_drop = tcp_counters()
    writer = None

    with open(args.csv, "w", newline="") as out:
        try:
            while True:
                try:
                    s = stub_status(args.url)
                    now = time.monotonic()
                    cpu = cpu_times()
                    procs, rss = nginx_procs()
                except Exception as e:
                    errors += 1
                    print(f"[{time.strftime('%H:%M:%S')}] Error #{errors}: {e}", flush=True)
                    time.sleep(args.interval)
                    continue

                if prev and s["requests"] >= prev["s"]["requests"]:
                    dt = now - prev["t"]
                    reqs = s["requests"] - prev["s"]["requests"]
                    conns = s["accepts"] - prev["s"]["accepts"]
                    rps = reqs / dt
                    total_reqs += reqs
                    total_secs += dt
                    peak_rps = max(peak_rps, rps)
                    peak_active = max(peak_active, s["active"])

                    cpu_total = cpu[0] - prev["cpu"][0]
                    sys_cpu = 100 * (1 - (cpu[1] - prev["cpu"][1]) / cpu_total) if cpu_total else 0
                    # 100% = one full core
                    ng_cpu = 100 * sum(t - prev["procs"].get(pid, t)
                                       for pid, t in procs.items()) / TICKS / dt
                    over, drop = tcp_counters()
                    inuse, tw = sockets()
                    used, total = mem_used()
                    load = os.getloadavg()[0]

                    row = {
                        "time": time.strftime("%H:%M:%S"),
                        "rps": round(rps), "new_conns_s": round(conns / dt),
                        "reqs_per_conn": round(reqs / conns, 1) if conns else "",
                        "active": s["active"], "reading": s["reading"],
                        "writing": s["writing"], "waiting": s["waiting"],
                        "dropped": s["accepts"] - s["handled"],
                        "listen_overflows": over - base_over,
                        "listen_drops": drop - base_drop,
                        "tcp_inuse": inuse, "tcp_timewait": tw,
                        "probe_ms": round(s["probe_ms"], 1),
                        "cpu_pct": round(sys_cpu), "nginx_cpu_pct": round(ng_cpu),
                        "nginx_rss_mb": round(rss), "load1": round(load, 2),
                        "mem_used_gb": round(used, 2), "errors": errors,
                    }
                    if writer is None:
                        writer = csv.DictWriter(out, fieldnames=row)
                        writer.writeheader()
                    writer.writerow(row)
                    out.flush()

                    print("\033[2J\033[H", end="")
                    print(f"""nginx monitor  {row['time']}   (Ctrl+C to stop)

REQUESTS     now {rps:>10,.0f}/s   avg {total_reqs / total_secs:>10,.0f}/s   peak {peak_rps:>10,.0f}/s
             total {s['requests']:,}   new conns {row['new_conns_s']:,}/s   reqs/conn {row['reqs_per_conn']}
CONNECTIONS  active {s['active']:,} (peak {peak_active:,})
             reading {s['reading']:,}   writing {s['writing']:,}   waiting {s['waiting']:,}
FAILURES     dropped {row['dropped']:,}   listen overflows {row['listen_overflows']:,}   listen drops {row['listen_drops']:,}
             probe errors {errors}   probe latency {row['probe_ms']} ms
SOCKETS      in use {inuse:,}   TIME_WAIT {tw:,}
SYSTEM       CPU {row['cpu_pct']}%   load {row['load1']}   memory {used:.1f}/{total:.1f} GB
NGINX        CPU {row['nginx_cpu_pct']}% (100% = 1 core)   RSS {row['nginx_rss_mb']} MB   processes {len(procs)}""", flush=True)

                prev = {"s": s, "t": now, "cpu": cpu, "procs": procs}
                time.sleep(args.interval)
        except KeyboardInterrupt:
            avg = total_reqs / total_secs if total_secs else 0
            print(f"\nAvg RPS {avg:,.0f} | Peak RPS {peak_rps:,.0f} | "
                  f"Peak active {peak_active:,} | Errors {errors} | Log: {args.csv}")


if __name__ == "__main__":
    main()