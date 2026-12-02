#!/usr/bin/python3
"""
gw_rescue.py — Greaseweazle 老软盘 SCP 波形听诊、多源扇区拼合与 FAT12 坏块定位工具

用法示例:
  1. 诊断单个 SCP 波形（查转速、峰值分布、掉粉针孔、步进电机丢步/卡轨、正反转）:
     ./gw_rescue.py inspect ~/tmp.scp

  2. 将多次不同姿势抓出的 SCP 无损拼合成一个 IMG（严格 16-bit CRC-CCITT 校验）:
     ./gw_rescue.py merge -o ~/merged.img ~/tmp.scp ~/patch_s0.scp ~/patch_s1.scp

  3. 分析 IMG 中的 FAT12 文件系统，查看哪些文件缺哪几个物理扇区，并提取完整文件:
     ./gw_rescue.py fat12 ~/recovered_360k.img --extract ~/out_files
"""

import argparse
import collections
import io
import os
import sys
import crcmod.predefined
from bitarray import bitarray
from greaseweazle.image.scp import SCP
from greaseweazle.flux import Flux
from greaseweazle.track import PLLTrack, PLL
from greaseweazle.codec.ibm.ibm import decode

CRC16_FN = crcmod.predefined.mkPredefinedCrcFun("crc-ccitt-false")
SYNC_3XA1 = bitarray("0100010010001001" * 3, endian="big")
BAD_MARKER = b"=[BAD SECTOR]=  "


def clean_index_list(index_list, sample_freq, fallback_rpm=360.0):
    """滤除低于 50ms 的 INDEX 引脚抖动毛刺，若存在重试拼接长间隔则按标准转速切分。"""
    tpr_std = int((60.0 / fallback_rpm) * sample_freq)
    cleaned = []
    acc = 0
    for ticks in index_list:
        acc += ticks
        dur = acc / sample_freq
        if dur >= 0.05:
            if 0.145 <= dur <= 0.220:
                cleaned.append(acc)
            else:
                n = max(1, round(acc / tpr_std))
                cleaned.extend([tpr_std] * n)
            acc = 0
    return cleaned if cleaned else [tpr_std]


def scan_idams_and_sectors(flux_list, sample_freq, clock_sec=2e-6, rpm_nom=300.0, pll_specs=None):
    """从单方向磁通序列中用多组 PLL 提取所有通过 CRC16 校验的 IDAM 头与扇区数据。"""
    if pll_specs is None:
        pll_specs = ("period=5:phase=60", "period=1:phase=10", "period=2:phase=30")
    tpr_std = int((60.0 / 360.0) * sample_freq)
    nrevs = max(1, round(sum(flux_list) / tpr_std))
    f = Flux([tpr_std] * nrevs, flux_list, sample_freq, index_cued=False)
    time_per_rev_nom = 60.0 / rpm_nom

    idams_seen = set()
    sectors_ok = {}

    for pspec in pll_specs:
        raw = PLLTrack(time_per_rev=time_per_rev_nom, clock=clock_sec, data=f, pll=PLL(pspec))
        bits, _ = raw.get_all_data()
        positions = list(bits.search(SYNC_3XA1))
        last_idam = None
        for p in positions:
            if p + 10 * 16 > len(bits):
                continue
            hdr = decode(bits[p : p + 10 * 16].tobytes())
            if hdr[3] == 0xFE and CRC16_FN(hdr) == 0:
                c, h, r, nb = hdr[4], hdr[5], hdr[6], hdr[7]
                idams_seen.add((c, h, r, nb))
                last_idam = (p, c, h, r, nb)
                continue
            if last_idam is not None and 400 < (p - last_idam[0]) < 1400:
                _, c, h, r, nb = last_idam
                sz = 128 << nb
                if sz == 512 and (c, h, r) not in sectors_ok:
                    mark_b = decode(bits[p + 3 * 16 : p + 4 * 16].tobytes())
                    if mark_b in (b"\xfb", b"\xf8") and p + (4 + sz + 2) * 16 <= len(bits):
                        payload = decode(bits[p + 4 * 16 : p + (4 + sz + 2) * 16].tobytes())
                        if CRC16_FN(b"\xa1\xa1\xa1" + mark_b + payload) == 0:
                            sectors_ok[(c, h, r)] = payload[:sz]
    return idams_seen, sectors_ok


def cmd_inspect(args):
    scp = SCP.from_file(args.scp_file, None, {})
    present = [(c, h) for c in range(85) for h in (0, 1) if scp.get_track(c, h) is not None]
    print(f"文件: {args.scp_file}  共包含 {len(present)} 条磁道\n")
    print(f"{'磁道':<7} {'圈数':>4} {'脉冲数':>8} {'转速RPM':>8} {'掉粉(>8.5us)':>12} {'正向CRC扇区':>11} {'实测扇区头柱面/面 (诊断提示)'}")
    print("-" * 92)

    for c, h in present:
        if args.cyls is not None and c not in args.cyls:
            continue
        fl = scp.get_track(c, h)
        sf = fl.sample_freq
        factor = 1e6 / sf
        us = [x * factor for x in fl.list]
        idx_clean = clean_index_list(fl.index_list, sf)
        rpm = 60.0 / (idx_clean[0] / sf) if idx_clean else 0.0
        dropouts = sum(1 for u in us if u > 8.5) // max(1, len(idx_clean))

        idams_f, secs_f = scan_idams_and_sectors(list(fl.list), sf, pll_specs=("period=5:phase=60", "period=1:phase=10"))
        note = ""
        if not idams_f and len(fl.list) > 10000:
            idams_r, secs_r = scan_idams_and_sectors(list(reversed(fl.list)), sf, pll_specs=("period=5:phase=60",))
            if idams_r:
                cyls_r = sorted({x[0] for x in idams_r})
                heads_r = sorted({x[1] for x in idams_r})
                note = f"[反向磁通! 需加 --reverse] IDAM c={cyls_r} h={heads_r} ({len(secs_r)} 扇区)"
            else:
                bins = collections.Counter(round(u * 5) / 5 for u in us if u <= 12.0).most_common(3)
                note = f"[无有效扇区头/底噪或磁头未贴紧] 主峰={[(k,v) for k,v in bins]}"
        else:
            cyls_seen = sorted({x[0] for x in idams_f})
            heads_seen = sorted({x[1] for x in idams_f})
            note = f"c={cyls_seen} h={heads_seen}"
            if cyls_seen and c not in cyls_seen:
                note += f"  <-- [警告: 步进偏轨/丢步! 期望 c={c}]"

        print(f"T{c:02d}.{h}  {len(idx_clean):4d} {len(us):8d} {rpm:8.1f} {dropouts:9d}/圈 {len(secs_f):8d}/9   {note}")


def cmd_merge(args):
    total_secs = args.cyls * args.heads * args.secs
    recovered = {}

    if os.path.exists(args.output) and not args.fresh:
        old = open(args.output, "rb").read()
        for idx in range(min(total_secs, len(old) // 512)):
            blk = old[idx * 512 : (idx + 1) * 512]
            if b"=[BAD SECTOR]=" not in blk and blk != b"\xf6" * 512:
                c = idx // (args.heads * args.secs)
                h = (idx // args.secs) % args.heads
                r = (idx % args.secs) + 1
                recovered[(c, h, r)] = blk
        print(f"从已有镜像 {args.output} 载入 {len(recovered)}/{total_secs} 个扇区。")

    clock_sec = 1.0 / (args.rate * 2e3)  # 250kbps -> 2e-6s; 500kbps -> 1e-6s
    rpm_nom = 360.0 if args.rate == 500 else 300.0

    for fn in args.scp_files:
        before = len(recovered)
        scp = SCP.from_file(fn, None, {})
        present = [(c, h) for c in range(85) for h in (0, 1) if scp.get_track(c, h) is not None]
        for tc, th in present:
            fl = scp.get_track(tc, th)
            if fl is None or len(fl.list) < 5000:
                continue
            for lst in (list(fl.list), list(reversed(fl.list))):
                idams, secs = scan_idams_and_sectors(
                    lst, fl.sample_freq, clock_sec=clock_sec, rpm_nom=rpm_nom,
                    pll_specs=("period=5:phase=60", "period=1:phase=10", "period=2:phase=30", "period=8:phase=75")
                )
                for (c, h, r), data in secs.items():
                    if 0 <= c < args.cyls and 0 <= h < args.heads and 1 <= r <= args.secs:
                        if (c, h, r) not in recovered:
                            recovered[(c, h, r)] = data
                if idams:
                    break
        print(f"扫描 {os.path.basename(fn):28s}: 新增 +{len(recovered) - before:3d} 扇区 -> 累计 {len(recovered)}/{total_secs}")

    # 打印可视化扇区热力图
    print("\n=== 扇区恢复全景图 (. = CRC通过, X = 缺失) ===")
    hdr1 = "Cyl -> " + "".join(str(c // 10) if c % 10 == 0 else " " for c in range(args.cyls))
    hdr2 = "H.Sec  " + "".join(str(c % 10) for c in range(args.cyls))
    print(hdr1)
    print(hdr2)
    for h in range(args.heads):
        for r in range(1, args.secs + 1):
            row = "".join("." if (c, h, r) in recovered else "X" for c in range(args.cyls))
            print(f"{h}.{r:02d} : {row}")

    img = bytearray(total_secs * 512)
    fill = (b"\xf6" * 512) if args.clean_fill else (BAD_MARKER * 32)
    for idx in range(total_secs):
        c = idx // (args.heads * args.secs)
        h = (idx // args.secs) % args.heads
        r = (idx % args.secs) + 1
        img[idx * 512 : (idx + 1) * 512] = recovered.get((c, h, r), fill)

    open(args.output, "wb").write(img)
    print(f"\n已写入镜像: {args.output} ({len(recovered)}/{total_secs} 扇区通过硬件 CRC16)")


def cmd_fat12(args):
    img = open(args.img_file, "rb").read()
    bps = int.from_bytes(img[11:13], "little")
    spc = img[13]
    rsvd = int.from_bytes(img[14:16], "little")
    nfats = img[16]
    nroot = int.from_bytes(img[17:19], "little")
    tot_sec = int.from_bytes(img[19:21], "little")
    spf = int.from_bytes(img[22:24], "little")
    spt = int.from_bytes(img[24:26], "little")
    nheads = int.from_bytes(img[26:28], "little")
    oem = img[3:11].decode("ascii", "replace")

    root_sec = rsvd + nfats * spf
    data_sec = root_sec + (nroot * 32 + bps - 1) // bps
    fat = img[rsvd * bps : (rsvd + spf) * bps]

    def fat12_next(cl):
        off = cl + (cl // 2)
        val = int.from_bytes(fat[off : off + 2], "little")
        return (val >> 4) if (cl & 1) else (val & 0xFFF)

    def lba_to_chr(lba):
        return (lba // (nheads * spt), (lba // spt) % nheads, (lba % spt) + 1)

    print(f"镜像: {args.img_file} | OEM='{oem}' | 总扇区={tot_sec} | 每轨扇区={spt} | 磁头数={nheads}\n")
    print(f"{'状态':<11} {'文件名':<14} {'大小(B)':>8} {'柱面范围':<9} {'扇区进度':<10} {'缺失物理位置 (c, h, r)'}")
    print("-" * 88)

    if args.extract:
        os.makedirs(args.extract, exist_ok=True)

    has_lha = False
    try:
        import lhafile  # noqa
        has_lha = True
    except ImportError:
        pass

    need_tracks = collections.defaultdict(set)
    ok_files = total_files = 0

    for off in range(root_sec * bps, data_sec * bps, 32):
        ent = img[off : off + 32]
        if ent[0] == 0:
            break
        if ent[0] == 0xE5 or (ent[11] & 0x08):
            continue
        name = ent[:8].decode("ascii", "replace").strip()
        ext = ent[8:11].decode("ascii", "replace").strip()
        fname = f"{name}.{ext}" if ext else name
        cl = int.from_bytes(ent[26:28], "little")
        sz = int.from_bytes(ent[28:32], "little")

        secs, cur, seen = [], cl, set()
        while 2 <= cur < 0xFF0 and cur not in seen:
            seen.add(cur)
            s0 = data_sec + (cur - 2) * spc
            for k in range(spc):
                secs.append(s0 + k)
            cur = fat12_next(cur)

        needed = secs[: (sz + bps - 1) // bps]
        miss_chr = [lba_to_chr(s) for s in needed if b"=[BAD SECTOR]=" in img[s * bps : (s + 1) * bps]]
        for c, h, _ in miss_chr:
            need_tracks[h].add(c)

        total_files += 1
        c_span = f"{lba_to_chr(needed[0])[0]:02d}..{lba_to_chr(needed[-1])[0]:02d}" if needed else "--"
        prog = f"{len(needed) - len(miss_chr)}/{len(needed)}"

        if not miss_chr:
            ok_files += 1
            tag = "[100% 完整]"
            extra = ""
            raw_bytes = b"".join(img[s * bps : (s + 1) * bps] for s in needed)[:sz]
            if args.extract:
                open(os.path.join(args.extract, fname.replace("/", "_")), "wb").write(raw_bytes)
            if has_lha and b"-lh" in raw_bytes[:4096]:
                import lhafile
                pos = raw_bytes.find(b"-lh") - 2
                try:
                    lh = lhafile.LhaFile(io.BytesIO(raw_bytes[pos:]))
                    m_ok = sum(1 for info in lh.infolist() if lh.read(info.filename) is not None)
                    extra = f"(LHA 二级CRC通过: {m_ok}/{len(lh.infolist())} 子文件)"
                except Exception as e:
                    extra = f"(LHA 校验告警: {e})"
            print(f"{tag:<11} {fname:<14} {sz:8d} {c_span:<9} {prog:<10} {extra}")
        else:
            tag = "[缺扇区]   "
            print(f"{tag:<11} {fname:<14} {sz:8d} {c_span:<9} {prog:<10} {miss_chr[:5]}")

    print(f"\n完整文件合计: {ok_files} / {total_files}")
    if need_tracks:
        print("\n=== 自动生成的定点补抓建议命令 ===")
        if 0 in need_tracks:
            cs = ",".join(str(c) for c in sorted(need_tracks[0]))
            print(f"  正面补抓: gw read --drive=A --revs=10 --tracks=c={cs}:h=0:step=2 patch_h0.scp")
        if 1 in need_tracks:
            cs = ",".join(str(c) for c in sorted(need_tracks[1]))
            print(f"  反面翻芯: gw read --drive=A --revs=10 --reverse --tracks=c={cs}:h=1:step=2:hswap:h1.off=+8 patch_h1.scp")


def main():
    p = argparse.ArgumentParser(description="Greaseweazle 老软盘 SCP 诊断、多源合并与 FAT12 文件恢复工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="诊断 SCP 波形质量、转速、掉粉针孔与真实扇区头柱面号")
    p_ins.add_argument("scp_file", help="输入的 .scp 文件路径")
    p_ins.add_argument("--cyls", type=lambda s: {int(x) for x in s.split(",")}, help="只看指定柱面，如 0,1,26")
    p_ins.set_defaults(func=cmd_inspect)

    p_mrg = sub.add_parser("merge", help="将多个 SCP 文件中通过 CRC16 的好扇区自动合并为 .img")
    p_mrg.add_argument("-o", "--output", required=True, help="输出的 .img 路径（若已存在则增量合入）")
    p_mrg.add_argument("--fresh", action="store_true", help="不读取已有 output 镜像，从零开始合并")
    p_mrg.add_argument("--clean-fill", action="store_true", help="缺失扇区填 0xF6 而非 =[BAD SECTOR]= 标记")
    p_mrg.add_argument("--cyls", type=int, default=40, help="柱面数（默认 40，即 360KB）")
    p_mrg.add_argument("--heads", type=int, default=2, help="磁头数（默认 2）")
    p_mrg.add_argument("--secs", type=int, default=9, help="每轨扇区数（默认 9；1.2MB 填 15）")
    p_mrg.add_argument("--rate", type=int, default=250, help="数据率 kbps（默认 250；1.2MB 高密填 500）")
    p_mrg.add_argument("scp_files", nargs="+", help="一个或多个 .scp 文件")
    p_mrg.set_defaults(func=cmd_merge)

    p_fat = sub.add_parser("fat12", help="解析 FAT12 文件目录、反查坏扇区归属并自动提取完整文件")
    p_fat.add_argument("img_file", help="输入的 .img 镜像路径")
    p_fat.add_argument("--extract", metavar="DIR", help="将 100%% 完整的文件提取到该目录")
    p_fat.set_defaults(func=cmd_fat12)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
