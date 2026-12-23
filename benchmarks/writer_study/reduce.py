"""用计划序号选延迟样本，墙钟选吞吐。核验后仅清理本轮可再生成的大文件。"""

from pathlib import Path
import csv, json, os, shutil
import numpy as np
import causal, idle
from latency_analysis import old, stats, due

NS = 10**9


def process(d, clean=True):
    m = json.loads((d / "trial.json").read_text())
    assert m["status"] == "CHECKED"
    r, w, s, g = [m[k] for k in ("rate", "warm", "seconds", "guard")]
    n = (w + s + g) * r
    cut = slice(w * r, (w + s) * r)
    start = int((d / "origin").read_text())
    a = start + w * NS
    b = a + s * NS
    edges = a + np.arange(s + 1) * NS

    def arr(key, dt="<i8"):
        return np.memmap(d / (key + ".bin"), dt, mode="r")

    res = {**m, "name": d.name, "n": s * r, "windows": {}, "stats": {}}

    def speed(key, v):
        assert len(v) == n and np.all(v[1:] >= v[:-1])
        c = np.diff(np.searchsorted(v, edges))
        res["windows"][key] = c.tolist()
        res[key + "_s"] = float(c.mean())

    def lat(key, v):
        res["stats"][key] = stats(v)

    if m["kind"] != "stock":
        ss = arr("send").reshape(-1, 2)
        speed("sent", ss[:, 1])
        sch = start + due(np.arange(cut.start, cut.stop), r, m["burst"])
        assert np.all(ss[:, 1] >= ss[:, 0]) and np.all(ss[1:, 0] >= ss[:-1, 1])
        late = ss[cut, 0] - sch
        lat("late", late)
        res["late_first_ns"] = float(np.median(late[:r]))
        res["late_last_ns"] = float(np.median(late[-r:]))
        res["send_ok"] = bool(
            max(abs(x - r) for x in res["windows"]["sent"]) <= max(1, r * 0.01)
            and res["late_last_ns"] - res["late_first_ns"] <= 10**6
        )
    if m["kind"] == "stock":
        svc = old.rows(d / "service.csv")[0]
        res["verified"] = int((d / "verified").read_text())
        res["close_ms"] = (svc["close_end"] - svc["close_start"]) / 1e6
        res["added_to_stop_ms"] = (svc["stop"] - start - n * NS / r) / 1e6
        res["service_ns_per_record"] = svc["cpu_ns"] / n
    if m["kind"] not in ("stock", "cal"):
        res["verified"] = int((d / "verified").read_text())
        assert res["verified"] == n + 100000
        recv, book, encoded = arr("t2"), arr("t10"), arr("add", "<u8")
        add = (encoded & ((1 << 62) - 1)).view("<i8")
        for k, v in [("received", recv), ("book", book), ("added", add)]:
            speed(k, v)
        assert np.all(recv >= ss[:, 0]) and np.all(book >= recv) and np.all(add >= book)
        batch = old.completion_times(encoded >> 62, old.rows(d / "batches.csv"), 100000)
        assert np.all(batch >= book)
        lat("market", book[cut] - recv[cut])
        lat("send_book", book[cut] - ss[cut, 0])
        lat("scheduled_book", book[cut] - sch)
        lat("writer", add[cut] - book[cut])
        lat("batch", batch[cut] - book[cut])
        lat("send_batch", batch[cut] - ss[cut, 0])
        lat("send_add", add[cut] - ss[cut, 0])
        res["over_1ms"] = int((book[cut] - recv[cut] > 1000000).sum())
        res["written_s"] = int(((batch >= a) & (batch < b)).sum()) / s
        svc = old.rows(d / "service.csv")[0]
        res["close_ms"] = (svc["close_end"] - svc["close_start"]) / 1e6
        res["drain_ms"] = max(0, int(add[-1] - ss[-1, 1])) / 1e6
        res["tail_write_ms"] = max(0, int(batch.max() - ss[-1, 1])) / 1e6
        res["tail_closed"] = int((batch[cut] >= svc["close_start"]).sum())
        h = old.resources(d, a, b, os.sysconf("SC_CLK_TCK"))
        for key in (
            "book_cpu",
            "feed_cpu",
            "writer_cpu",
            "service_cpu",
            "bg_cpu",
            "service_write_mib_s",
        ):
            res[key] = float(np.mean([x[key] for x in h]))
        res["peak_mib"] = max(x["service_mib"] for x in h)
        res["writer_total_cpu"] = res["writer_cpu"] + res["bg_cpu"]
        spans = np.loadtxt(
            d / "write.csv", delimiter=",", skiprows=1, dtype="i8", ndmin=2
        )
        x, y = spans.T
        assert np.all(x <= y) and np.all(x[1:] >= y[:-1])
        ls = np.maximum(x, a)
        rs = np.minimum(y, b)
        mask = rs > ls
        res["write_pct"] = float((rs[mask] - ls[mask]).sum()) * 100 / (s * NS)
        res["overlap_s"] = (
            int((np.searchsorted(add, rs[mask]) - np.searchsorted(add, ls[mask])).sum())
            / s
        )
        if mask.any():
            lat("write", y[mask] - x[mask])
        res.update(causal.analyze(d))
        iq = idle.analyze(d) if m["stride"] else {}
        if iq:
            res["stats"]["queue"] = iq["queue_lo"]
        ticks = a + np.arange(10 * s + 1) * 100000000
        backlog = np.searchsorted(book, ticks) - np.searchsorted(add, ticks)
        pending = np.searchsorted(book, ticks) - np.searchsorted(np.sort(batch), ticks)
        res.update(
            peak_unadded=int(backlog.max()),
            peak_unwritten=int(pending.max()),
            pending_delta=int(pending[-1] - pending[0]),
        )
        with (d / "windows.csv").open("w") as f:
            z = csv.writer(f)
            z.writerow(
                [
                    "start_ms",
                    "market_p99_us",
                    "writer_p99_us",
                    "end_unadded",
                    "end_unwritten",
                ]
            )
            for j in range(10 * s):
                i = w * r + j * r // 10
                seg = slice(i, i + r // 10)
                q = (
                    lambda v: np.partition(v, len(v) * 99 // 100 - 1)[
                        len(v) * 99 // 100 - 1
                    ]
                    / 1000
                )
                z.writerow(
                    [
                        j * 100,
                        q(book[seg] - recv[seg]),
                        q(add[seg] - book[seg]),
                        backlog[j + 1],
                        pending[j + 1],
                    ]
                )
        res["rate_ok"] = bool(
            res["send_ok"]
            and all(
                abs(res[k + "_s"] - r) <= max(1, 0.01 * r)
                for k in ("received", "book", "added")
            )
        )
        print(
            d.name,
            {
                k: round(res[k], 2)
                for k in [
                    "sent_s",
                    "book_s",
                    "writer_total_cpu",
                    "record_blocks",
                    "write_pct",
                    "overlap_s",
                ]
            },
            "p99",
            res["stats"]["market"]["p99"],
            flush=True,
        )
    (d / "summary.json").write_text(json.dumps(res, indent=1, allow_nan=False))
    if clean:
        compact(d)
    return res


def compact(d):
    m = json.loads((d / "summary.json").read_text())
    assert m["status"] == "CHECKED"
    if m["kind"] not in ("cal", "stock"):
        from PIL import Image, ImageDraw

        q = np.loadtxt(d / "windows.csv", delimiter=",", skiprows=1)
        assert q.shape == (10 * m["seconds"], 5)

        def draw():
            im = Image.new("RGB", (640, 160), "white")
            pen = ImageDraw.Draw(im)
            for i, c in [(1, "#187572"), (2, "#cf7147")]:
                pen.line(
                    [
                        (
                            int(t * 635 / (1000 * m["seconds"])),
                            150 - int(y * 140 / max(q[:, 1:3].max(), 1)),
                        )
                        for t, y in q[:, [0, i]]
                    ],
                    fill=c,
                    width=2,
                )
            return im

        draw().save(d / "check.png")
        assert Image.open(d / "check.png").tobytes() == draw().tobytes()
    for p in list(d.glob("*.bin")) + [
        d / "final.txt",
        d / "waits.csv",
        d / "check.png",
    ]:
        p.unlink(missing_ok=True)
    if (d / "parquet").is_dir():
        shutil.rmtree(d / "parquet")
