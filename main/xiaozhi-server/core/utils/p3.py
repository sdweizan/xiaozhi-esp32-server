import struct

def decode_opus_from_file(input_file):
    """
    从p3文件中解码 Opus 数据，并返回一个 Opus 数据包的列表以及总时长。
    """
    opus_datas = []
    total_frames = 0
    sample_rate = 16000  # 文件采样率
    frame_duration_ms = 60  # 帧时长
    frame_size = int(sample_rate * frame_duration_ms / 1000)

    with open(input_file, 'rb') as f:
        while True:
            # 读取头部（4字节）：[1字节类型，1字节保留，2字节长度]
            header = f.read(4)
            if not header:
                break

            # 解包头部信息
            _, _, data_len = struct.unpack('>BBH', header)

            # 根据头部指定的长度读取 Opus 数据
            opus_data = f.read(data_len)
            if len(opus_data) != data_len:
                raise ValueError(f"Data length({len(opus_data)}) mismatch({data_len}) in the file.")

            opus_datas.append(opus_data)
            total_frames += 1

    # 计算总时长
    total_duration = (total_frames * frame_duration_ms) / 1000.0
    return opus_datas, total_duration

def decode_opus_from_bytes(input_bytes):
    """
    从p3二进制数据中解码 Opus 数据，并返回一个 Opus 数据包的列表以及总时长。
    """
    import io
    opus_datas = []
    total_frames = 0
    sample_rate = 16000  # 文件采样率
    frame_duration_ms = 60  # 帧时长
    frame_size = int(sample_rate * frame_duration_ms / 1000)

    f = io.BytesIO(input_bytes)
    while True:
        header = f.read(4)
        if not header:
            break
        _, _, data_len = struct.unpack('>BBH', header)
        opus_data = f.read(data_len)
        if len(opus_data) != data_len:
            raise ValueError(f"Data length({len(opus_data)}) mismatch({data_len}) in the bytes.")
        opus_datas.append(opus_data)
        total_frames += 1

    total_duration = (total_frames * frame_duration_ms) / 1000.0
    return opus_datas, total_duration


def decode_opus_from_file_stream(input_file, callback):
    """流式读取 p3 文件，逐帧回调 opus 数据。

    p3 本身就是预编码好的 opus 帧序列，这里只做「读 4 字节头 + 读负载 + 回调」：
    不调用 ffmpeg、不重采样、不做 opus 编码，CPU 开销可忽略，
    因此不会长时间持有 GIL 饿死 asyncio 事件循环。

    对比 mp3 路径（AudioSegment.from_file 整文件解码 + 逐帧编码）：
    一个几分钟的故事要占住 GIL 数秒，导致收 TTS 音频的协程停摆，
    实测出现 2277ms 推流停顿（终端表现为卡顿/静音）。
    实测同一素材：mp3 路径 165.7ms，p3 路径 1.0ms（约 166 倍）。
    """
    with open(input_file, 'rb') as f:
        while True:
            # 读取头部（4字节）：[1字节类型，1字节保留，2字节长度]
            header = f.read(4)
            if not header or len(header) < 4:
                break

            _, _, data_len = struct.unpack('>BBH', header)
            if data_len == 0:
                continue

            opus_data = f.read(data_len)
            if len(opus_data) != data_len:
                raise ValueError(
                    f"Data length({len(opus_data)}) mismatch({data_len}) in the file."
                )

            callback(opus_data)


def decode_opus_from_bytes_stream(input_bytes, callback):
    """流式读取 p3 二进制数据，逐帧回调 opus 数据（decode_opus_from_file_stream 的内存版）。"""
    import io

    f = io.BytesIO(input_bytes)
    while True:
        header = f.read(4)
        if not header or len(header) < 4:
            break

        _, _, data_len = struct.unpack('>BBH', header)
        if data_len == 0:
            continue

        opus_data = f.read(data_len)
        if len(opus_data) != data_len:
            raise ValueError(
                f"Data length({len(opus_data)}) mismatch({data_len}) in the bytes."
            )

        callback(opus_data)