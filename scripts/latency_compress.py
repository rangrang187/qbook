"""异常逐笔证据用差分及 zstd 无损保存，解压逐字节核对后才移除未压缩副本。"""

from pathlib import Path
import sys, ctypes as c, hashlib, json
import numpy as np

z = c.CDLL("libzstd.so.1")


def restore(path, meta):
    data = path.read_bytes()
    result = np.empty(meta["bytes"] // 8, dtype="<u8")
    if (
        z.ZSTD_decompress(
            c.c_void_p(result.ctypes.data), result.nbytes, data, len(data)
        )
        != result.nbytes
    ):
        raise ValueError("压缩数据损坏")
    result = result.reshape(meta["columns"], -1)
    result.cumsum(axis=1, out=result)
    raw = result.T.copy().ravel()
    if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        raise ValueError("校验不匹配")
    return raw


def compress(d):
    for name in ["send", "add", "t2", "t10"]:
        f = d / (name + ".bin")
        if not f.is_file() or f.is_symlink():
            continue
        v = np.fromfile(f, dtype="<u8")
        cols = 2 if name == "send" else 1
        info = dict(
            bytes=f.stat().st_size, columns=cols, sha256=hashlib.sha256(v).hexdigest()
        )
        delta = np.diff(v.reshape(-1, cols).T, axis=1, prepend=np.uint64(0)).copy()
        buf = c.create_string_buffer(z.ZSTD_compressBound(delta.nbytes))
        n = z.ZSTD_compress(
            buf, len(buf), c.c_void_p(delta.ctypes.data), delta.nbytes, 1
        )
        if not 0 < n < len(buf):
            raise ValueError("zstd")
        target = d / (name + ".delta.zst")
        with target.open("xb") as out:
            out.write(buf[:n])
        with (d / (name + ".delta.json")).open("x") as out:
            json.dump(info, out)
        if not np.array_equal(restore(target, info), v):
            raise ValueError("恢复失败")
        f.unlink()


if __name__ == "__main__":
    for p in Path(sys.argv[1]).glob("uniform-*/summary.json"):
        if (
            not p.parent.is_symlink()
            and (p.parent / "verified").exists()
            and json.loads(p.read_text())["stats"]["market"]["p99"] > 1000
        ):
            compress(p.parent)
