"""给已构建的 next/study 增加尾部诊断，原文件和无探针程序保持不动。"""
import concurrent.futures
import json
import shlex
import subprocess as sp
import sys
from pathlib import Path

from parallel import _once
import tail_probe

HERE = Path(__file__).resolve().parent
def with_book(source):
    # 只保存慢操作和快照。停机后单独导出，不在线写日志。
    source = _once(source, 'void ExportRecordBlocks() {', r"""
struct Act { long long kind, start, stop; };
static Act acts[100000];
static unsigned nact;
static bool watch = [] {
    auto p = std::getenv("QN_TAIL");
    return p && std::atoi(p) > 0;
}();
static void note(int kind, long long x, long long y) {
  if (kind != 2 && y-x < 50000) return;
  if (nact == 100000) throw std::runtime_error("book probe overflow");
  acts[nact++] = {kind, x, y};
}
void ExportRecordBlocks() {
  if (watch) {
    std::ofstream a;
    a.exceptions(std::ios::failbit | std::ios::badbit);
    a.open("book_work.csv");
    a << "kind,begin,end\n";
    for (unsigned i=0; i<nact; ++i) a<<acts[i].kind<<','<<acts[i].start<<','<<acts[i].stop<<'\n';
    a.close();
  }""")
    source = '#include <cstdlib>\n' + source
    source = _once(source, 'const auto before = latency::Detail() ? latency::Now() : 0;', 'const auto before = latency::Detail() || latency::watch ? latency::Now() : 0;')
    source = _once(source, 'if (before) latency::Mark(seq, 7, before);', '''if (latency::Detail()) latency::Mark(seq, 7, before);
  if (latency::watch) latency::note(1, before, after);''')
    source = _once(source, 'const auto snap = latency::Detail() ? latency::Now() : 0;', 'const auto snap = latency::Detail() || latency::watch ? latency::Now() : 0;')
    return _once(source, 'if (snap) latency::Waited(latency::Snapshot, snap);','''if (latency::Detail()) latency::Waited(latency::Snapshot, snap);
      if (latency::watch) latency::note(2, snap, latency::Now());''')

def build(b):
    main=b/'next/study'
    last=sp.check_output(['ninja','-t','commands','qbook_latency'],text=True,cwd=b).splitlines()[-1]
    link=shlex.split(last.split('&&')[1])
    link[link.index('-o')+1]=str(main/'tail')
    cmds=[]
    for e in json.loads((b/'compile_commands.json').read_text()):
        if 'qbook_latency.dir/' not in e['command']: continue
        p=Path(e['file'])
        if p.stem not in ('WriterThread','ServiceTrial','Validate','ParquetWriter','Service','FeedThread','BookThread'): continue
        cc=shlex.split(e['command'])
        idx=cc.index('-o')+1
        obj=(b/'study' if p.stem in ('FeedThread','BookThread') else main)/(p.name+'.o')
        if p.stem in ('ParquetWriter','BookThread'):
            target=main/('tail_'+p.name)
            code=(obj.parent/p.name).read_text()
            code=tail_probe.transform(code) if p.stem=='ParquetWriter' else with_book(code)
            target.write_text(code)
            obj=target.with_suffix('.o')
            cc[cc.index(str(p))]=str(target)
            cmds.append(cc)
        link[link.index(cc[idx])]=str(obj)
        cc[idx]=str(obj)
        cc[1:1]=['-I'+str(main),'-I'+str(HERE)]
    assert len(cmds)==2
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda c: sp.run(c,cwd=b,check=True),cmds))
    sp.run(link+['-Wl,--export-dynamic','-ldl'],cwd=b,check=True)

if __name__=='__main__': build(Path(sys.argv[1]).resolve())
