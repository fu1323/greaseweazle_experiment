#!/usr/bin/python3
"""
lha_unpack_partial.py — 从完整或存在局部坏块的 DOS LHA 自解压包 (.EXE / .LZH) 中抢救所有完好子文件

用法:
  ./lha_unpack_partial.py ~/recovered_files/UTILS-Z.EXE ~/unpacked_utils
"""

import io
import os
import sys
import lhafile


def main():
    if len(sys.argv) < 3:
        print("用法: ./lha_unpack_partial.py <输入.EXE或.LZH> <输出目录>")
        sys.exit(1)

    in_path, out_dir = sys.argv[1], sys.argv[2]
    raw = open(in_path, "rb").read()
    idx = raw.find(b"-lh")
    if idx < 2:
        print(f"未在 {in_path} 中找到 LHA (-lh*-) 归档头！")
        sys.exit(1)

    os.makedirs(out_dir, exist_ok=True)
    lh = lhafile.LhaFile(io.BytesIO(raw[idx - 2 :]))
    ok = total = 0
    for info in lh.infolist():
        total += 1
        out_file = os.path.join(out_dir, info.filename.replace("\\", "_").replace("/", "_"))
        try:
            dat = lh.read(info.filename)
            open(out_file, "wb").write(dat)
            ok += 1
            print(f"  [OK - CRC16通过] {info.filename:<16} ({len(dat):6d} bytes) -> {out_file}")
        except Exception as e:
            print(f"  [损坏跳过]       {info.filename:<16} ({e})")
    print(f"\n成功解出 {ok} / {total} 个子文件。")


if __name__ == "__main__":
    main()
