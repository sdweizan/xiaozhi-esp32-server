"""启动时自动检查故事/音乐目录，把缺失 .p3 的 mp3/wav 离线转码为 .p3。

背景
----
运行时播放 mp3/wav 会走「ffmpeg 整文件解码 + 逐帧 opus 编码」，这个 Python 长循环
会长时间抢占 GIL、饿死 asyncio 事件循环，导致收 TTS 音频的协程停摆（音频卡顿/静音）。
.p3 是「预编码好的 opus 帧序列」，运行时只读 4 字节头 + 负载，零解码零编码。

本模块在服务启动后，扫描 story_dir / music_dir，对每一个缺少同名 .p3 的
mp3/wav 源文件，调用与运行时一致的编码路径离线生成 .p3。幂等：已有 .p3 直接跳过。

格式与 core/utils/p3.py 解析一致：每帧 = |type 1B|reserved 1B|len 2B(大端)|opus 负载|。
"""

import os
import struct
import threading
import time

from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

SOURCE_EXTS = (".mp3", ".wav")
P3_TYPE_OPUS = 1
P3_RESERVED = 0
SAMPLE_RATE = 16000


def _scan_missing(dir_path):
    """扫描目录，返回缺少同名 .p3 的源文件列表（绝对路径，按路径排序）"""
    missing = []
    if not dir_path or not os.path.isdir(dir_path):
        return missing
    for root, _dirs, files in os.walk(dir_path):
        for name in sorted(files):
            ext = os.path.splitext(name)[1].lower()
            if ext not in SOURCE_EXTS:
                continue
            src = os.path.join(root, name)
            dst = os.path.splitext(src)[0] + ".p3"
            if not os.path.exists(dst):
                missing.append(src)
    return missing


def _convert_one(src, dst):
    """把单个音频文件转码为 .p3，返回帧数

    先写临时文件，转码成功后再原子替换到目标路径。这样转码中途失败/进程被杀时，
    不会留下半截 .p3 被 _scan_missing 误判为"已转换"而永远跳过。
    """
    from core.utils.util import audio_to_data_stream

    frames = 0
    tmp = dst + ".tmp"
    try:
        with open(tmp, "wb") as out:

            def _on_opus_frame(opus_frame):
                nonlocal frames
                if not opus_frame:
                    return
                out.write(struct.pack(">BBH", P3_TYPE_OPUS, P3_RESERVED, len(opus_frame)))
                out.write(opus_frame)
                frames += 1

            # 复用运行时同一条解码+编码路径，保证与设备端解码行为一致
            audio_to_data_stream(
                src,
                is_opus=True,
                callback=_on_opus_frame,
                sample_rate=SAMPLE_RATE,
                opus_encoder=None,
            )
        os.replace(tmp, dst)
        return frames
    except Exception:
        # 转码失败：清理残留临时文件，下次启动会重新扫描并重试
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _transcode_dir(dir_path):
    """转码单个目录下所有缺失 .p3 的源文件，返回处理数量"""
    missing = _scan_missing(dir_path)
    if not missing:
        logger.bind(tag=TAG).debug(f"[P3] {dir_path} 无缺失，跳过")
        return 0

    logger.bind(tag=TAG).info(f"[P3] {dir_path} 待转码 {len(missing)} 个文件")
    ok = 0
    for src in missing:
        dst = os.path.splitext(src)[0] + ".p3"
        try:
            t0 = time.monotonic()
            frames = _convert_one(src, dst)
            logger.bind(tag=TAG).info(
                f"[P3] ok {os.path.basename(src)} -> {os.path.basename(dst)} "
                f"帧数={frames} 耗时={time.monotonic() - t0:.1f}s"
            )
            ok += 1
        except Exception as e:
            logger.bind(tag=TAG).error(f"[P3] fail {src}: {e}")
    return ok


def start_background_transcode(dirs):
    """在后台线程里对给定目录做增量转码，不阻塞启动。

    dirs: 目录绝对路径列表（可包含不存在的路径，会被安全跳过）
    """
    def _run():
        for d in dirs:
            try:
                _transcode_dir(d)
            except Exception as e:
                logger.bind(tag=TAG).error(f"[P3] 目录 {d} 处理失败: {e}")
        logger.bind(tag=TAG).info("[P3] 启动转码任务完成")

    threading.Thread(target=_run, name="p3-transcoder", daemon=True).start()
