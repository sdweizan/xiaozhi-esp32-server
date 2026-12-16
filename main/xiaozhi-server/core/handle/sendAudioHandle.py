import json
import time
import asyncio
import opuslib_next
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils import textUtils
from core.utils.util import audio_to_data
from core.providers.tts.dto.dto import SentenceType
from core.utils.audioRateController import AudioRateController

TAG = __name__
AUDIO_FRAME_DURATION = 60  # 音频帧时长（毫秒），与 Opus 编码 60ms/帧对齐
PRE_BUFFER_COUNT = 2  # 首段发送时不入队的帧数，避免流控延迟拉高首帧到达时间


async def sendAudioMessage(conn: "ConnectionHandler", sentenceType, audios, text, sentence_id=None):
    # 跳过旧句子残留音频
    if sentence_id is not None and sentence_id != conn.sentence_id:
        return

    if conn.tts.tts_audio_first_sentence and audios:
        # 性能打点：TTS首段音频开始下发（本轮总耗时，跳过无音频的启动占位消息）
        now = time.monotonic()
        # 优先取该句子的耗时快照
        perf_sid = sentence_id or getattr(conn, "sentence_id", None)
        perf = (getattr(conn, "_perf_turns", None) or {}).get(perf_sid)
        if perf:
            asr_end_ts = perf.get("asr_end_ts")
            speech_end_ts = perf.get("speech_end_ts") if asr_end_ts else None
            vad_stop_ts = perf.get("vad_stop_ts") if asr_end_ts else None
            llm_first_ts = perf.get("llm_first_ts")
            llm_start_ts = perf.get("llm_start_ts")
            synth_start_ts = perf.get("tts_synth_start_ts")
            asr_cost_ms = perf.get("asr_cost_ms")
        else:
            asr_end_ts = getattr(conn, "_asr_end_ts", None)
            speech_end_ts = getattr(conn, "_speech_end_ts", None) if asr_end_ts else None
            vad_stop_ts = getattr(conn, "_vad_stop_ts", None) if asr_end_ts else None
            llm_first_ts = getattr(conn, "_llm_first_ts", None)
            llm_start_ts = getattr(conn, "_llm_start_ts", None)
            synth_start_ts = getattr(conn, "_tts_synth_start_ts", None)
            asr_cost_ms = getattr(conn, "_asr_cost_ms", None)
        # 识别结束到听到
        wait_after_asr = (now - asr_end_ts) * 1000 if asr_end_ts else None
        # 说完到听到：从最后一帧有效语音算起，包含 ASR 收尾/出最终文本耗时
        say_to_hear = (now - speech_end_ts) * 1000 if speech_end_ts else None
        # ASR收尾：最后一帧有效语音 → 最终识别文本就绪
        asr_tail_ms = (
            (asr_end_ts - speech_end_ts) * 1000
            if speech_end_ts and asr_end_ts
            else None
        )
        # VAD静音确认：最后一帧有效语音 → VAD 判定说完（静音阈值等待）
        vad_silence_ms = (
            (vad_stop_ts - speech_end_ts) * 1000
            if speech_end_ts and vad_stop_ts
            else None
        )
        # ASR封句：VAD 判定说完 → 最终识别文本就绪
        asr_finalize_ms = (
            (asr_end_ts - vad_stop_ts) * 1000
            if asr_end_ts and vad_stop_ts
            else None
        )
        voice_to_audio = (
            wait_after_asr + asr_cost_ms
            if wait_after_asr is not None and asr_cost_ms is not None
            else None
        )
        llm_ttft_ms = (
            (llm_first_ts - llm_start_ts) * 1000
            if llm_first_ts and llm_start_ts
            else None
        )
        tts_first_ms = (now - synth_start_ts) * 1000 if synth_start_ts else None

        def _fmt_ms(v):
            return f"{v:.0f}ms" if v is not None else "无"

        # 其他间隙 = 识别结束到听到 - 大模型首字 - 首段合成下发（含意图/队列交接/工具调用等）
        other_gap_ms = None
        if wait_after_asr is not None:
            other_gap_ms = (
                wait_after_asr - (llm_ttft_ms or 0) - (tts_first_ms or 0)
            )

        # 带关系式的展示：说完到听到=(ASR收尾+其他间隙+大模型首字+首段合成下发)
        say_formula = _fmt_ms(say_to_hear)
        if say_to_hear is not None:
            tail_text = _fmt_ms(asr_tail_ms)
            if vad_silence_ms is not None and asr_finalize_ms is not None:
                tail_text = (
                    f"{_fmt_ms(asr_tail_ms)}[VAD静音确认{_fmt_ms(vad_silence_ms)}"
                    f"+ASR封句{_fmt_ms(asr_finalize_ms)}]"
                )
            say_formula = (
                f"{say_to_hear:.0f}ms(ASR收尾{tail_text}"
                f"+其他间隙{_fmt_ms(other_gap_ms)}"
                f"+大模型首字{_fmt_ms(llm_ttft_ms)}"
                f"+首段合成下发{_fmt_ms(tts_first_ms)})"
            )
        # 开口到听到=(语音识别+识别结束到听到)
        voice_formula = _fmt_ms(voice_to_audio)
        if voice_to_audio is not None:
            voice_formula = (
                f"{voice_to_audio:.0f}ms(语音识别{_fmt_ms(asr_cost_ms)}"
                f"+识别结束到听到{_fmt_ms(wait_after_asr)})"
            )

        conn.logger.bind(tag=TAG).info(
            f"[trackId:{(perf.get('track_id') if perf else None) or getattr(conn, '_track_id', '')}] 本轮总耗时 "
            f"说完到听到={say_formula} "
            f"开口到听到={voice_formula} "
            f"语音识别={_fmt_ms(asr_cost_ms)} "
            f"ASR收尾={_fmt_ms(asr_tail_ms)} "
            f"VAD静音确认={_fmt_ms(vad_silence_ms)} "
            f"ASR封句={_fmt_ms(asr_finalize_ms)} "
            f"识别结束到听到={_fmt_ms(wait_after_asr)} "
            f"大模型首字={_fmt_ms(llm_ttft_ms)} "
            f"首段合成下发={_fmt_ms(tts_first_ms)} "
            f"其他间隙={_fmt_ms(other_gap_ms)}"
        )
        conn.logger.bind(tag=TAG).info(f"发送第一段语音: {text or '音频流'}")
        conn.tts.tts_audio_first_sentence = False

    if sentenceType == SentenceType.FIRST:
        # 同一句子的后续消息加入流控队列，其他情况立即发送
        if (
            hasattr(conn, "audio_rate_controller")
            and conn.audio_rate_controller
            and getattr(conn, "audio_flow_control", {}).get("sentence_id")
            == conn.sentence_id
        ):
            conn.audio_rate_controller.add_message(
                lambda: send_tts_message(conn, "sentence_start", text)
            )
        else:
            # 新句子或流控器未初始化，立即发送
            await send_tts_message(conn, "sentence_start", text)

    await sendAudio(conn, audios)
    # 发送句子开始消息
    if sentenceType is not SentenceType.MIDDLE:
        conn.logger.bind(tag=TAG).info(f"发送音频消息: {sentenceType}, {text}")

    # 发送结束消息（如果是最后一个文本）
    # 通话需要维持speaking状态
    if not conn.calling and sentenceType == SentenceType.LAST:
        await send_tts_message(conn, "stop", None)
        if conn.close_after_chat:
            await conn.close()


async def _wait_for_audio_completion(conn: "ConnectionHandler"):
    """
    等待音频队列清空并等待预缓冲包播放完成

    Args:
        conn: 连接对象
    """
    if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
        rate_controller = conn.audio_rate_controller
        send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
        conn.logger.bind(tag=TAG).debug(
            f"等待音频发送完成，队列中还有 {len(rate_controller.queue)} 个包"
        )
        await rate_controller.queue_empty_event.wait()

        if send_delay_ms > 0:
            # 自定义节奏：等待最后帧在客户端播放完成
            playback_time = 2 * rate_controller.interval_ms / 1000.0
        else:
            # 默认节奏：前 N 帧预缓冲已直接发出，需要等待它们播放完成
            playback_time = (PRE_BUFFER_COUNT + 2) * rate_controller.interval_ms / 1000.0
        await asyncio.sleep(playback_time)

        conn.logger.bind(tag=TAG).debug("音频发送完成")


async def _send_to_mqtt_gateway(
    conn: "ConnectionHandler", opus_packet, timestamp, sequence
):
    """
    发送带16字节头部的opus数据包给mqtt_gateway，同时缓存音频用于AEC处理
    Args:
        conn: 连接对象
        opus_packet: opus数据包
        timestamp: 时间戳
        sequence: 序列号
    """
    # 如果启用了服务端AEC，缓存PCM数据用于后续AEC处理
    if conn.client_aec and timestamp > 0:
        if not hasattr(conn, "aec_audio_cache"):
            conn.aec_audio_cache = {}
            conn.aec_audio_cache_time = {}
            conn._send_opus_decoder = opuslib_next.Decoder(16000, 1)
        # 解码opus为PCM后缓存
        pcm_data = conn._send_opus_decoder.decode(bytes(opus_packet), 960)
        conn.aec_audio_cache[timestamp] = bytes(pcm_data)
        conn.aec_audio_cache_time[timestamp] = time.time()

    # 为opus数据包添加16字节头部
    header = bytearray(16)
    header[0] = 1  # type
    header[2:4] = len(opus_packet).to_bytes(2, "big")  # payload length
    header[4:8] = sequence.to_bytes(4, "big")  # sequence
    header[8:12] = timestamp.to_bytes(4, "big")  # 时间戳
    header[12:16] = len(opus_packet).to_bytes(4, "big")  # opus长度

    # 发送包含头部的完整数据包
    complete_packet = bytes(header) + opus_packet
    await conn.websocket.send(complete_packet)


async def sendAudio(
    conn: "ConnectionHandler", audios, frame_duration=AUDIO_FRAME_DURATION
):
    """
    发送音频包，使用 AudioRateController 进行精确的流量控制

    Args:
        conn: 连接对象
        audios: 单个opus包(bytes) 或 opus包列表
        frame_duration: 帧时长（毫秒），默认使用全局常量AUDIO_FRAME_DURATION
    """
    if audios is None or len(audios) == 0:
        return

    send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
    is_single_packet = isinstance(audios, bytes)

    # 初始化或获取 RateController
    rate_controller, flow_control = _get_or_create_rate_controller(
        conn, frame_duration, is_single_packet, send_delay_ms
    )

    # 统一转换为列表处理
    audio_list = [audios] if is_single_packet else audios

    # 发送音频包
    await _send_audio_with_rate_control(
        conn, audio_list, rate_controller, flow_control, send_delay_ms
    )


def _get_or_create_rate_controller(
    conn: "ConnectionHandler", frame_duration, is_single_packet, send_delay_ms=0
):
    """
    获取或创建 RateController 和 flow_control

    Args:
        conn: 连接对象
        frame_duration: 帧时长
        is_single_packet: 是否单包模式（True: TTS流式单包, False: 批量包）
        send_delay_ms: 自定义发送间隔（毫秒）。

    Returns:
        (rate_controller, flow_control)
    """
    # 检查是否需要重置控制器
    need_reset = False

    if not hasattr(conn, "audio_rate_controller"):
        # 控制器不存在，需要创建
        need_reset = True
    else:
        rate_controller = conn.audio_rate_controller

        # 后台发送任务已停止, 则需要重置
        if (
            not rate_controller.pending_send_task
            or rate_controller.pending_send_task.done()
        ):
            need_reset = True
        # 当sentence_id 变化，需要重置
        elif (
            getattr(conn, "audio_flow_control", {}).get("sentence_id")
            != conn.sentence_id
        ):
            need_reset = True

    if need_reset:
        # 创建或获取 rate_controller
        if not hasattr(conn, "audio_rate_controller"):
            conn.audio_rate_controller = AudioRateController(
                frame_duration, send_delay=send_delay_ms
            )
        else:
            conn.audio_rate_controller.reset()

        # 初始化 flow_control
        conn.audio_flow_control = {
            "packet_count": 0,
            "sequence": 0,
            "sentence_id": conn.sentence_id,
        }

        # 启动后台发送循环
        _start_background_sender(
            conn, conn.audio_rate_controller, conn.audio_flow_control
        )

    return conn.audio_rate_controller, conn.audio_flow_control


def _start_background_sender(conn: "ConnectionHandler", rate_controller, flow_control):
    """
    启动后台发送循环任务

    Args:
        conn: 连接对象
        rate_controller: 速率控制器
        flow_control: 流控状态
    """

    async def send_callback(packet):
        # 检查是否应该中止
        if conn.client_abort:
            raise asyncio.CancelledError("客户端已中止")

        conn.last_activity_time = time.time() * 1000
        await _do_send_audio(conn, packet, flow_control)

    # 使用 start_sending 启动后台循环
    rate_controller.start_sending(send_callback)


async def _send_audio_with_rate_control(
    conn: "ConnectionHandler", audio_list, rate_controller, flow_control, send_delay_ms
):
    """
    使用 rate_controller 发送音频包

    Args:
        conn: 连接对象
        audio_list: 音频包列表
        rate_controller: 速率控制器
        flow_control: 流控状态
        send_delay_ms: 自定义发送间隔（毫秒）。
    """
    for packet in audio_list:
        if conn.client_abort:
            return

        conn.last_activity_time = time.time() * 1000

        if send_delay_ms > 0:
            # 自定义节奏模式：所有包入队按 send_delay 发（关闭预缓冲）
            rate_controller.add_audio(packet)
        else:
            # 默认节奏模式（60ms/包）：前 N 包预缓冲直接发，后续入队由后台任务按 interval_ms 节奏发
            if flow_control["packet_count"] < PRE_BUFFER_COUNT:
                await _do_send_audio(conn, packet, flow_control)
            else:
                rate_controller.add_audio(packet)


async def _do_send_audio(conn: "ConnectionHandler", opus_packet, flow_control):
    """
    执行实际的音频发送
    """
    packet_index = flow_control.get("packet_count", 0)
    sequence = flow_control.get("sequence", 0)

    if conn.conn_from_mqtt_gateway:
        # 计算时间戳（基于播放位置）
        start_time = time.time()
        timestamp = int(start_time * 1000) % (2**32)
        await _send_to_mqtt_gateway(conn, opus_packet, timestamp, sequence)
    else:
        # 直接发送opus数据包
        await conn.websocket.send(opus_packet)

    # 更新流控状态
    flow_control["packet_count"] = packet_index + 1
    flow_control["sequence"] = sequence + 1


async def send_tts_message(conn: "ConnectionHandler", state, text=None):
    """发送 TTS 状态消息"""
    if text is None and state == "sentence_start":
        return
    message = {"type": "tts", "state": state, "session_id": conn.session_id}
    if text is not None:
        message["text"] = textUtils.check_emoji(text)

    # TTS播放结束
    if state == "stop":
        # 保存当前的 sentence_id，用于后续判断是否是当前轮次
        current_sentence_id = conn.sentence_id
        # 播放提示音
        tts_notify = conn.config.get("enable_stop_tts_notify", False)
        if tts_notify:
            stop_tts_notify_voice = conn.config.get(
                "stop_tts_notify_voice", "config/assets/tts_notify.mp3"
            )
            audios = await audio_to_data(stop_tts_notify_voice, is_opus=True)
            await sendAudio(conn, audios)
        # 等待所有音频包发送完成
        await _wait_for_audio_completion(conn)

        # 检查是否是当前轮次
        if current_sentence_id != conn.sentence_id:
            return

        # 停止音频发送循环（仅在流控器已初始化时调用）
        if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
            conn.audio_rate_controller.stop_sending()
        conn.clearSpeakStatus()

    # 发送消息到客户端
    await conn.websocket.send(json.dumps(message))


async def send_stt_message(conn: "ConnectionHandler", text):
    """发送 STT 状态消息"""
    end_prompt_str = conn.config.get("end_prompt", {}).get("prompt")
    if end_prompt_str and end_prompt_str == text:
        await send_tts_message(conn, "start")
        return

    # 解析JSON格式，提取实际的用户说话内容
    display_text = text
    try:
        # 尝试解析JSON格式
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                # 如果是包含说话人信息的JSON格式，只显示content部分
                display_text = parsed_data["content"]
                # 保存说话人信息到conn对象
                if "speaker" in parsed_data:
                    conn.current_speaker = parsed_data["speaker"]
    except (json.JSONDecodeError, TypeError):
        # 如果不是JSON格式，直接使用原始文本
        display_text = text
    stt_text = textUtils.get_string_no_punctuation_or_emoji(display_text)
    await conn.websocket.send(
        json.dumps({"type": "stt", "text": stt_text, "session_id": conn.session_id})
    )
    await send_tts_message(conn, "start")
    # 发送start消息后客户端状态会处于说话中状态，同步服务端状态
    conn.client_is_speaking = True


async def send_display_message(conn: "ConnectionHandler", text):
    """发送纯显示消息"""
    message = {
        "type": "stt",
        "text": text,
        "session_id": conn.session_id
    }
    await conn.websocket.send(json.dumps(message))
