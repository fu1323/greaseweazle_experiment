import struct
import sys

def inspect_scp(filepath):
    with open(filepath, "rb") as f:
        header = f.read(16)
        if len(header) < 16 or header[:3] != b"SCP":
            raise ValueError("不是有效的 SCP 文件")

        magic, ver, disk_type, revs, start_trk, end_trk, flags, cell_width, heads, res, checksum = \
            struct.unpack("<3sBBBBBBBBBI", header)

        # 读取标准 168 个轨道偏移量 (0x10 ~ 0x2AF)
        offsets = struct.unpack("<168I", f.read(168 * 4))

        # 找出所有非零偏移量（真正保存了原始数据的轨道槽位）
        present = [i for i, off in enumerate(offsets) if off != 0]

        # 校验第一个和最后一个轨道块头是否为 "TRK"
        valid_trks = []
        for idx in present:
            f.seek(offsets[idx])
            trk_hdr = f.read(4)
            if trk_hdr[:3] == b"TRK":
                valid_trks.append((idx, trk_hdr[3]))

    heads_map = {0: "双面 (Both H0 & H1)", 1: "单面 (仅 Head 0)", 2: "单面 (仅 Head 1)"}
    print(f"文件: {filepath}")
    print(f"文件头声明: Start Track = {start_trk}, End Track = {end_trk}, 圈数 = {revs}")
    print(f"磁头模式 (0x0A): {heads} -> {heads_map.get(heads, '未知')}")

    if not present:
        print("偏移表全为 0，文件内没有包含任何轨道数据。")
        return

    print(f"实际有数据的 SCP 槽位范围: {present[0]} ~ {present[-1]} (共 {len(present)} 条轨道)")

    # 判断单面是否为交错存储并换算为物理 Cylinder / Head
    if heads == 0:
        ch_list = [(t // 2, t % 2) for t in present]
    elif heads == 1:
        interleaved = all(t % 2 == 0 for t in present) and len(present) > 1
        ch_list = [(t // 2 if interleaved else t, 0) for t in present]
    elif heads == 2:
        interleaved = all(t % 2 == 1 for t in present)
        ch_list = [(t // 2 if interleaved else t, 1) for t in present]
    else:
        ch_list = [(t, 0) for t in present]

    cyls = sorted(set(c for c, _ in ch_list))
    hs = sorted(set(h for _, h in ch_list))
    print(f"换算物理范围: Cylinder {cyls[0]} ~ {cyls[-1]}, Head {hs}")
    print(f"对应 Greaseweazle 参数风格: c={cyls[0]}-{cyls[-1]}:h={','.join(map(str, hs))}")

    # 检查范围中间是否有空缺轨道
    expected_step = 2 if (heads in (1, 2) and len(present) > 1 and all((t - present[0]) % 2 == 0 for t in present)) else 1
    expected = set(range(present[0], present[-1] + 1, expected_step))
    missing = sorted(expected - set(present))
    if missing:
        print(f"注意：起止范围内缺失的 SCP 轨道槽位: {missing}")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python inspect_scp.py <你的文件.scp>")
    else:
        inspect_scp(sys.argv[1])

