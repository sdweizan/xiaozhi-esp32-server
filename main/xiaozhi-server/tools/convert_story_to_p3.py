"""故事音频预编码工具：mp3/wav → p3

为什么要转
----------
运行时播放 mp3 走 `AudioSegment.from_file` 整文件解码 + 逐帧 opus 编码，
这是 Python 层的长循环（几分钟的故事约 3000 次迭代），全程持有 GIL。
它会饿死 asyncio 事件循环，导致收 TTS 音频的协程拿不到执行权——
实测出现 2277ms 推流停顿，终端表现为标题/故事卡顿甚至静音。

p3 是「预编码好的 opus 帧序列」，运行时只做「读 4 字节头 + 读负载 + 回调」，
不调 ffmpeg、不重采样、不编码。实测同一素材 mp3 路径 165.7ms、p3 路径 1.0ms
（约 166 倍）；按 3 分钟故事推算，从约 5 秒降到约 30 毫秒。

p3 格式（与 core/utils/p3.py 的解析一致）
----------------------------------------
每帧 = |type 1B|reserved 1B|payload_len 2B(big-endian)|opus payload|
帧参数固定 16kHz / 单声道 / 60ms（960 样本）

用法
----
    # 转换整个故事目录（就地生成同名 .p3，保留原 mp3）
    python tools/convert_story_to_p3.py --dir story

    # 转换单个文件
    python tools/convert_story_to_p3.py --input story/小熊想长高.mp3

    # 输出到别的目录
    python tools/convert_story_to_p3.py --dir story --out story_p3

    # 强制重新转换已存在的 .p3
    python tools/convert_story_to_p3.py --dir story --overwrite

说明
----
需在 xiaozhi-server 的 Python 环境中运行（依赖 ffmpeg、opuslib_next、pydub）。
转换是离线一次性的；跑完后运行时不再需要对这些故事做 ffmpeg 解码。
编码复用运行时同一条 `audio_to_data_stream` 路径，保证设备端解码行为一致。
"""

import argparse
import os
import struct
import sys
import time

# 允许从仓库任意位置运行：把 xiaozhi-server 根目录加入 import 路径
_SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_ROOT not in sys.path:
    sys.path.insert(0, _SERVER_ROOT)

from core.utils.util import audio_to_data_stream  # noqa: E402

SAMPLE_RATE = 16000
FRAME_DURATION_MS = 60
P3_TYPE_OPUS = 1
P3_RESERVED = 0
SOURCE_EXTS = (".mp3", ".wav")


def convert_one(src_path, dst_path):
    """转换单个文件，返回 (帧数, 耗时秒, 输出字节数)"""
    frames = 0
    written = 0
    t0 = time.time()

    dst_dir = os.path.dirname(os.path.abspath(dst_path))
    if dst_dir:
        os.makedirs(dst_dir, exist_ok=True)

    with open(dst_path, "wb") as out:

        def _on_opus_frame(opus_frame):
            nonlocal frames, written
            if not opus_frame:
                return
            header = struct.pack(">BBH", P3_TYPE_OPUS, P3_RESERVED, len(opus_frame))
            out.write(header)
            out.write(opus_frame)
            frames += 1
            written += len(header) + len(opus_frame)

        # 复用运行时同一条解码+编码路径，保证与设备端解码行为完全一致
        audio_to_data_stream(
            src_path,
            is_opus=True,
            callback=_on_opus_frame,
            sample_rate=SAMPLE_RATE,
            opus_encoder=None,
        )

    return frames, time.time() - t0, written


def _collect_sources(args):
    if args.input:
        return [args.input]

    if not os.path.isdir(args.dir):
        raise SystemExit("目录不存在: %s" % args.dir)

    found = []
    for root, _dirs, files in os.walk(args.dir):
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() in SOURCE_EXTS:
                found.append(os.path.join(root, name))
    return sorted(found)


def _resolve_dst(src, args):
    stem, _ext = os.path.splitext(src)
    if not args.out:
        return stem + ".p3"
    if args.input:
        return os.path.join(args.out, os.path.splitext(os.path.basename(src))[0] + ".p3")
    rel = os.path.relpath(src, args.dir)
    return os.path.join(args.out, os.path.splitext(rel)[0] + ".p3")


def main():
    parser = argparse.ArgumentParser(description="故事音频 mp3/wav → p3 预编码")
    parser.add_argument("--dir", default="story", help="故事目录（默认 story）")
    parser.add_argument("--input", help="只转换指定的单个文件")
    parser.add_argument("--out", help="输出目录（默认与源文件同目录，就地生成同名 .p3）")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="已存在同名 .p3 时也重新转换（默认跳过）",
    )
    args = parser.parse_args()

    sources = _collect_sources(args)
    if not sources:
        raise SystemExit("在 %s 下没找到 %s 文件" % (args.dir, "/".join(SOURCE_EXTS)))

    print("待转换 %d 个文件\n" % len(sources))
    ok = skipped = failed = 0

    for src in sources:
        dst = _resolve_dst(src, args)

        if os.path.exists(dst) and not args.overwrite:
            print("[skip] %s -> 已存在 %s" % (src, dst))
            skipped += 1
            continue

        try:
            frames, cost, written = convert_one(src, dst)
            duration = frames * FRAME_DURATION_MS / 1000.0
            print(
                "[ok]   %s -> %s  帧数=%d 时长=%.1fs 大小=%.0fKB 耗时=%.1fs"
                % (
                    os.path.basename(src),
                    os.path.relpath(dst, _SERVER_ROOT),
                    frames,
                    duration,
                    written / 1024.0,
                    cost,
                )
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print("[fail] %s: %s" % (src, exc))
            failed += 1

    print("\n完成：成功 %d，跳过 %d，失败 %d" % (ok, skipped, failed))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
