"""Audio helpers for the phone line (#1683 outbound, #1696 inbound agent).

Pure functions on 16-bit little-endian PCM; no I/O. The phone side always speaks
mono slin: 8 kHz for the outbound announcement (``telephony_outbound``), 16 kHz for
the inbound agent's audio connection (``telephony_call``).
"""

from __future__ import annotations

import io
import wave


class AudioFormatError(ValueError):
    """Not a mono/stereo 16-bit PCM WAV with content."""


def resample_pcm(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    if src_rate == dst_rate or not pcm:
        return pcm
    from math import gcd

    import numpy as np
    from scipy.signal import resample_poly

    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    g = gcd(dst_rate, src_rate)
    y = resample_poly(x, dst_rate // g, src_rate // g)
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


def wav_to_mono_pcm(wav_bytes: bytes) -> tuple[bytes, int]:
    """(mono 16-bit PCM, sample rate) of a mono/stereo 16-bit WAV."""
    try:
        with wave.open(io.BytesIO(wav_bytes)) as w:
            channels, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            pcm = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        raise AudioFormatError("not a WAV") from None
    if width != 2 or channels not in (1, 2) or not pcm:
        raise AudioFormatError("unsupported WAV")
    if channels == 2:
        import numpy as np

        pcm = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2).mean(axis=1).astype("<i2").tobytes()
    return pcm, rate


def wav_to_rate(wav_bytes: bytes, rate: int) -> bytes:
    """Any mono/stereo 16-bit WAV -> raw mono PCM at ``rate``."""
    pcm, src = wav_to_mono_pcm(wav_bytes)
    return resample_pcm(pcm, src, rate)


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()
