"""
音频播放器：Windows 使用 winsound，其他系统使用 simpleaudio。
生成音频先解码为 PCM，播放在子进程中隔离。
"""

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class AudioPlayer:
    """音频播放器类"""

    def __init__(self):
        """初始化音频播放器"""
        self._playing = False
        self._volume = 1.0
        self._current_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._play_obj = None
        self._proc = None

    def set_volume(self, volume: float):
        """
        设置播放音量

        Args:
            volume: 音量值 (0.0 - 1.0)
        """
        self._volume = max(0.0, min(1.0, volume))
        logger.debug(f"[AudioPlayer] 音量设置为: {self._volume}")

    def get_volume(self) -> float:
        """获取当前音量"""
        return self._volume

    def is_playing(self) -> bool:
        """检查是否正在播放"""
        return self._playing

    async def play(self, audio_path: str, volume: Optional[float] = None):
        """
        播放音频文件（异步）

        Args:
            audio_path: 音频文件路径
            volume: 播放音量（可选，默认使用当前设置的音量）
        """
        if self._playing:
            logger.warning("[AudioPlayer] 已有音频在播放，停止当前播放")
            self.stop()

        play_volume = volume if volume is not None else self._volume

        if not Path(audio_path).exists():
            logger.error(f"[AudioPlayer] 音频文件不存在: {audio_path}")
            return

        self._playing = True
        self._stop_event.clear()

        # 在后台任务中播放
        self._current_task = asyncio.create_task(self._play_in_background(audio_path, play_volume))

        try:
            await self._current_task
        except asyncio.CancelledError:
            logger.debug("[AudioPlayer] 播放任务被取消")
        finally:
            self._playing = False

    async def _play_in_background(self, audio_path: str, volume: float):
        """在独立子进程中播放音频（隔离 simpleaudio 崩溃）"""
        loop = asyncio.get_event_loop()

        def _start_proc():
            return start_audio_subprocess(audio_path, volume)

        proc = await loop.run_in_executor(None, _start_proc)
        self._proc = proc
        if proc is None:
            raise RuntimeError("Audio playback process could not start")

        while proc.is_alive():
            if self._stop_event.is_set():
                break
            await asyncio.sleep(0.2)
        if not self._stop_event.is_set() and proc.exitcode != 0:
            raise RuntimeError(f"Audio playback failed (exit {proc.exitcode})")

    def stop(self):
        """停止当前播放"""
        if self._proc is not None:
            with contextlib.suppress(Exception):
                if self._proc.is_alive():
                    self._proc.terminate()
            self._proc = None
            logger.debug("[AudioPlayer] 停止播放")

        if self._current_task and not self._current_task.done():
            self._current_task.cancel()
            logger.debug("[AudioPlayer] 停止播放任务")

        self._stop_event.set()

    async def wait_until_finished(self):
        """等待播放完成"""
        if self._current_task:
            with contextlib.suppress(asyncio.CancelledError):
                await self._current_task

    def cleanup(self):
        """清理资源"""
        self.stop()
        logger.info("[AudioPlayer] 音频播放器已清理")


# 单例实例
_audio_player_instance: Optional[AudioPlayer] = None


def get_audio_player() -> AudioPlayer:
    """
    获取音频播放器单例

    Returns:
        AudioPlayer: 音频播放器实例
    """
    global _audio_player_instance
    if _audio_player_instance is None:
        _audio_player_instance = AudioPlayer()
    return _audio_player_instance


def _subprocess_play_worker(audio_path: str, volume: float = 1.0):
    """Decode MP3/WAV before playback; failures produce a nonzero child exit."""
    import sys

    from core.tts.audio import encode_audio

    wav, _ = encode_audio(audio_path, volume=volume)
    if sys.platform == "win32":
        import tempfile
        import winsound

        # Synchronous file playback avoids the asynchronous SND_MEMORY limitation.
        with tempfile.TemporaryDirectory(prefix="miya-playback-") as directory:
            path = Path(directory) / "playback.wav"
            path.write_bytes(wav)
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        return

    import io
    import wave

    import simpleaudio as sa

    with wave.open(io.BytesIO(wav), "rb") as audio:
        play_obj = sa.play_buffer(audio.readframes(audio.getnframes()), audio.getnchannels(), 2, audio.getframerate())
    play_obj.wait_done()


def start_audio_subprocess(audio_path: str, volume: float = 1.0):
    """启动音频播放子进程，返回 Process（供 stop/wait 控制）。

    simpleaudio 在 Windows 上播放某些 WAV（如 GPT-SoVITS 合成）时可能触发
    access violation 拖垮整个守护进程，因此播放必须隔离到子进程。
    """
    import multiprocessing

    path = str(audio_path)
    if not path or not Path(path).exists():
        return None
    try:
        proc = multiprocessing.Process(target=_subprocess_play_worker, args=(path, volume), daemon=True)
        proc.start()
        return proc
    except Exception:
        logger.exception("Could not start audio playback process")
        return None


_playback_lock = asyncio.Lock()


async def play_audio_file(audio_path: str, volume: float = 1.0) -> None:
    """Keep an owned copy alive while queued, and report playback failures."""
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory(prefix="miya-audio-") as directory:
        owned = Path(directory) / Path(audio_path).name
        await asyncio.to_thread(shutil.copyfile, audio_path, owned)
        async with _playback_lock:
            proc = start_audio_subprocess(str(owned), volume)
            if proc is None:
                raise RuntimeError("Audio playback process could not start")
            try:
                await asyncio.to_thread(proc.join)
                if proc.exitcode != 0:
                    raise RuntimeError(f"Audio playback failed (exit {proc.exitcode})")
            finally:
                if proc.is_alive():
                    proc.terminate()
                    await asyncio.to_thread(proc.join)


def play_audio_isolated(audio_path: str, volume: float = 1.0) -> bool:
    """fire-and-forget 子进程播放（用于 TTS 本地播放等无需控制的生命周期）。"""
    return start_audio_subprocess(audio_path, volume) is not None
