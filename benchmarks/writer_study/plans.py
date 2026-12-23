def plan(trial, argv):
    phase = argv[1]
    if phase == "probe":
        for k in ["base", "async", "defer", "handoff", "buffer", "spin"]:
            trial("test-" + k, k, 10000, 0, 1, 1, phase=phase, stride=int(k == "spin"))
    if phase == "causal":
        groups = [(100000, 0), (50000, 200), (100000, 30), (50000, 0), (100000, 200)]
        for i in range(3):
            for r, p in groups[i * 2 :] + groups[: i * 2]:
                trial(f"cause-{r}-{p}-{i}", rate=r, pause=p, phase=phase)
    if phase in ("idle", "detail"):
        for i in range(3):
            for rate, burst in (
                [(100000, 0)]
                if phase == "detail"
                else [(1000, 0), (100000, 0), (100000, 100), (500000, 0)]
            ):
                for k in (["base", "spin"] if i % 2 == 0 else ["spin", "base"]):
                    trial(
                        f"{phase}-{rate}-{burst}-{k}-{i}",
                        k,
                        rate,
                        burst=burst,
                        stride=int(phase == "detail"),
                        phase=phase,
                    )
    if phase == "search":
        for rate in map(int, argv[2:]):
            for k in ("cal", "base"):
                trial(f"search-{rate}-{k}", k, rate, seconds=3, phase=phase)
    if phase in ("split", "final", "standard"):
        for i in range(int(argv[3])):
            r = int(argv[2])
            candidates = argv[4:]
            for k in candidates[i:] + candidates[:i]:
                trial(
                    f"{phase}-{r}-{k}-{i}",
                    k,
                    r,
                    *((5, 15, 2) if phase == "final" else (1, 4, 1)),
                    receive="standard" if phase == "standard" else "low_latency",
                    phase=phase,
                )

    if phase == "control":
        for i in range(3):
            trial(f"control-{argv[2]}-stock-{i}", "stock", int(argv[2]), phase=phase)
