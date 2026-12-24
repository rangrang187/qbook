"""按独立运行顺序复核入围组合。一次只启动一组发送器和服务。"""

from run import trial, out, b
import sys, json, subprocess, itertools


def follow(parts, candidate, rate):
    plus = list(dict.fromkeys(["F"] + candidate.split("+") + [candidate]))
    executable = "+".join(
        v for v in candidate.split("+") if v not in ["pair2", "pair3", "pin3", "avoid3"]
    )
    if executable and not (b / "variants" / executable / "service").exists():
        subprocess.run(
            ["python3", "-B", "benchmarks/f_study/build.py", executable], check=True
        )
    if executable and executable != candidate and "+" in executable:
        plus.insert(-1, executable)
    for part in parts:
        if part == "matrix":
            for speed in [800000, 1000000, 1250000, 100000]:
                for a in plus:
                    if speed in (100000, 1250000) and a not in (
                        candidate,
                        executable,
                        "F",
                    ):
                        continue
                    trial("matrix", a, speed, 1)
        elif part == "contrast":
            for phase, burst, mode, speed in [
                ("burst", 100, "standard", rate),
                ("fast", 0, "low_latency", rate),
            ]:
                for i in (1, 2):
                    for a in (["F", candidate] if i == 1 else [candidate, "F"]):
                        trial(phase, a, speed, i, burst=burst, mode=mode)
        elif part == "diagnose":
            for mode, arms in [
                ("switch", ["F", "pair3", candidate]),
                ("stat", ["F", candidate]),
            ]:
                for a in dict.fromkeys(arms):
                    trial(mode, a, rate, 1, perf=mode)
        elif part == "long":
            for i in range(1, 7):
                for a in (["F", candidate] if i % 2 else [candidate, "F"]):
                    trial("long", a, rate, i, 60)
        else:
            raise ValueError(part)


if __name__ == "__main__":
    follow(sys.argv[3:], sys.argv[1], int(sys.argv[2]))
