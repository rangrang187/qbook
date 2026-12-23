"""从逐轮归档重画资源、吞吐、延迟和 CPU 火焰图。"""

import html, json, math
from pathlib import Path


def preview(m):
    # 不依赖时间戳文件的单轮预览，生成后才能释放该轮正常原始证据。
    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="960" height="300" viewBox="0 0 960 300">',
        '<rect width="960" height="300" fill="#f6f9fb"/><g font-family="sans-serif" fill="#143954">',
        f'<text x="25" y="32" font-size="20">{html.escape(m["trial"])} · {m["status"]}</text>',
    ]
    series = [
        (
            "Completed / s",
            m.get(
                "output_windows",
                [m["added"], m["with_close"]] if "with_close" in m else [m["added"]],
            ),
        ),
        ("Estimated backlog", m.get("queue", [0, 0])),
        ("Component P99 (µs)", m.get("component_p99_us", [])),
    ]
    if "with_close" in m:
        series = [("Add/s and including close/s", series[0][1])]
    for j, (title, x) in enumerate(series):
        if not x:
            continue
        left = 25 + 310 * j
        ymax = max(1, max(x))
        coords = " ".join(
            f"{left+i*275/max(1,len(x)-1):.1f},{250-142*v/ymax:.1f}"
            for i, v in enumerate(x)
        )
        out.extend(
            [
                f'<text x="{left}" y="68">{title}</text>',
                f'<text x="{left}" y="91" font-size="13">peak {max(x):,.2f}</text>',
                f'<polyline fill="none" stroke="#037b79" stroke-width="2" points="{coords}"/>',
            ]
        )
    return "".join(out) + "</g></svg>"


def flame(d):
    root = dict(n=0, k="Writer · cycles:u", c={})
    for line in (d / "stacks.folded").read_text().splitlines():
        stack, ct = line.rsplit(" ", 1)
        node = root
        node["n"] += int(ct)
        for name in stack.split(";"):
            node = node["c"].setdefault(name, dict(n=0, k=name, c={}))
            node["n"] += int(ct)

    def depth(n):
        return 1 + max((depth(x) for x in n["c"].values()), default=0)

    width, height = 1600, 125 + depth(root) * 23
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" style="width:100%;height:auto;background:#faf8f2;font-family:sans-serif">',
        "<style>g:hover rect{stroke:#092742;stroke-width:2}g{cursor:pointer}text{pointer-events:none}</style>",
        f'<text x="25" y="34" font-size="24" fill="#173954" font-weight="bold">{html.escape(d.name)} · {root["n"]:,} 个用户态 CPU 样本</text>',
        '<text x="25" y="61" font-size="16">从下往上读调用栈，宽度表示样本数。点击放大，双击空白恢复。橘色为 ZSTD，蓝色为 qbook，灰色为未解析帧。</text>',
        '<text id="info" x="25" y="92" font-size="16" fill="#006b6c">悬停显示函数和占比</text>',
    ]

    def frame(n, x, y):
        name = n["k"]
        w = 1550 * n["n"] / root["n"]
        if w < 0.15:
            return
        color = (
            "#ed9957"
            if "zstd" in name.lower()
            else (
                "#86bddc"
                if "qbook" in name
                else "#c5cbd0" if "[unknown]" in name else "#91cfbd"
            )
        )
        desc = html.escape(
            f"{n['n']} / {root['n']} · {100*n['n']/root['n']:.2f}% · {name}"
        )
        label = html.escape(name[: max(0, int(w / 8) - 1)])
        svg.append(
            f'<g data-x="{x:.4f}" data-w="{w:.4f}" data-y="{y}"><title>{desc}</title><rect x="{x:.3f}" y="{y}" width="{max(.1,w-.4):.3f}" height="22" fill="{color}"/><text x="{x+4:.3f}" y="{y+16}" font-size="13" font-family="monospace">{label}</text></g>'
        )
        for child in sorted(n["c"].values(), key=lambda e: -e["n"]):
            frame(child, x, y - 23)
            x += 1550 * child["n"] / root["n"]

    frame(root, 25, height - 36)
    svg.append("""<script><![CDATA[
const frames=Array.from(document.querySelectorAll("g"));
function zoom(x,w,y) {
 for(const g of frames) {
 const a=+g.dataset.x,b=+g.dataset.w,c=+g.dataset.y;
 const left=Math.max(x,a),right=Math.min(x+w,a+b);
 g.style.display=right-left<.001?'none':'';
 const pos=25+(left-x)*1550/w,size=(right-left)*1550/w;
 const r=g.querySelector("rect"),t=g.querySelector("text");
 r.setAttribute("x",pos);r.setAttribute("width",Math.max(.1,size-.4));
 t.setAttribute("x",pos+4);
 t.textContent=g.querySelector("title").textContent.split(' · ').slice(2).join(" · ").slice(0,Math.max(0,Math.floor(size/8)-1));
 g.style.opacity=c>y?.55:1;
 }
}
for(const g of frames){
 g.onclick=()=>zoom(+g.dataset.x,+g.dataset.w,+g.dataset.y);
 g.onmouseenter=()=>document.getElementById("info").textContent=g.querySelector("title").textContent.slice(0,158);
}
document.documentElement.ondblclick=()=>zoom(25,1550,100000);
]]></script></svg>""")
    (d / "flame.svg").write_text("".join(svg))
