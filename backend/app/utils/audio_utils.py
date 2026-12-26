"""
Audio Utilities Module
Provides audio format validation and utility functions for VoIP audio processing
"""
from typing import Tuple, Optional
import struct
import logging

import numpy as np

logger = logging.getLogger(__name__)


def validate_pcm_format(
    audio_data: bytes,
    expected_rate: int = 16000,
    expected_channels: int = 1,
    expected_bit_depth: int = 16
) -> Tuple[bool, Optional[str]]:
    """
    Validate PCM audio format based on chunk size and expected parameters.
    
    Since we receive raw PCM data without headers, we validate based on:
    - Chunk size should be divisible by (channels * bytes_per_sample)
    - Chunk size should represent reasonable duration (20-200ms)
    
    Args:
        audio_data: Raw PCM audio bytes
        expected_rate: Expected sample rate in Hz (default: 16000)
        expected_channels: Expected number of channels (default: 1 for mono)
        expected_bit_depth: Expected bit depth (default: 16)
        
    Returns:
        Tuple of (is_valid: bool, error_message: Optional[str])
    """
    if not audio_data:
        return False, "Audio data is empty"
    
    # Calculate bytes per sample
    bytes_per_sample = expected_bit_depth // 8
    frame_size = expected_channels * bytes_per_sample
    
    # Check if chunk size is valid (divisible by frame size)
    if len(audio_data) % frame_size != 0:
        return False, (
            f"Invalid chunk size: {len(audio_data)} bytes is not divisible by "
            f"frame size {frame_size} (channels={expected_channels}, "
            f"bit_depth={expected_bit_depth})"
        )
    
    # Calculate duration
    num_frames = len(audio_data) // frame_size
    duration_ms = (num_frames / expected_rate) * 1000
    
    # Validate duration is reasonable (20ms to 500ms for streaming)
    if duration_ms < 10:
        return False, f"Chunk too small: {duration_ms:.1f}ms (minimum 10ms)"
    
    if duration_ms > 1000:
        return False, f"Chunk too large: {duration_ms:.1f}ms (maximum 1000ms)"
    
    return True, None


def calculate_audio_duration_ms(
    audio_data: bytes,
    sample_rate: int = 16000,
    channels: int = 1,
    bit_depth: int = 16
) -> float:
    """
    Calculate the duration of PCM audio data in milliseconds.
    
    Args:
        audio_data: Raw PCM audio bytes
        sample_rate: Sample rate in Hz
        channels: Number of audio channels
        bit_depth: Bit depth (8, 16, 24, or 32)
        
    Returns:
        Duration in milliseconds
    """
    if not audio_data:
        return 0.0
    
    bytes_per_sample = bit_depth // 8
    frame_size = channels * bytes_per_sample
    num_frames = len(audio_data) // frame_size
    
    duration_seconds = num_frames / sample_rate
    return duration_seconds * 1000


def calculate_expected_chunk_size(
    duration_ms: float,
    sample_rate: int = 16000,
    channels: int = 1,
    bit_depth: int = 16
) -> int:
    """
    Calculate expected chunk size in bytes for a given duration.
    
    Useful for generating test audio or validating chunk sizes.
    
    Args:
        duration_ms: Desired duration in milliseconds
        sample_rate: Sample rate in Hz
        channels: Number of audio channels
        bit_depth: Bit depth (8, 16, 24, or 32)
        
    Returns:
        Expected chunk size in bytes
    """
    bytes_per_sample = bit_depth // 8
    frame_size = channels * bytes_per_sample
    
    duration_seconds = duration_ms / 1000
    num_frames = int(sample_rate * duration_seconds)
    
    return num_frames * frame_size


def generate_silence(
    duration_ms: float,
    sample_rate: int = 16000,
    channels: int = 1,
    bit_depth: int = 16
) -> bytes:
    """
    Generate silent PCM audio (all zeros).
    
    Useful for testing and padding.
    
    Args:
        duration_ms: Duration in milliseconds
        sample_rate: Sample rate in Hz
        channels: Number of audio channels
        bit_depth: Bit depth (8, 16, 24, or 32)
        
    Returns:
        Raw PCM audio bytes (silence)
    """
    chunk_size = calculate_expected_chunk_size(
        duration_ms, sample_rate, channels, bit_depth
    )
    return bytes(chunk_size)


def generate_sine_wave(
    frequency: float,
    duration_ms: float,
    sample_rate: int = 16000,
    channels: int = 1,
    amplitude: float = 0.5
) -> bytes:
    """
    Generate a sine wave PCM audio for testing.
    
    Args:
        frequency: Frequency in Hz (e.g., 440 for A4)
        duration_ms: Duration in milliseconds
        sample_rate: Sample rate in Hz
        channels: Number of audio channels
        amplitude: Amplitude (0.0 to 1.0)
        
    Returns:
        Raw PCM audio bytes (16-bit signed)
    """
    import math
    
    duration_seconds = duration_ms / 1000
    num_samples = int(sample_rate * duration_seconds)
    
    # Generate sine wave samples
    samples = []
    for i in range(num_samples):
        t = i / sample_rate
        value = amplitude * math.sin(2 * math.pi * frequency * t)
        # Convert to 16-bit signed integer
        sample_value = int(value * 32767)
        # Clamp to valid range
        sample_value = max(-32768, min(32767, sample_value))
        samples.append(sample_value)
    
    # Pack as 16-bit signed integers (little-endian)
    audio_data = struct.pack(f'<{len(samples)}h', *samples)
    
    # Duplicate for stereo if needed
    if channels == 2:
        stereo_samples = []
        for sample in samples:
            stereo_samples.extend([sample, sample])
        audio_data = struct.pack(f'<{len(stereo_samples)}h', *stereo_samples)
    
    return audio_data


def resample_audio(
    audio_data: bytes,
    from_rate: int,
    to_rate: int,
    channels: int = 1,
    bit_depth: int = 16,
    res_type: str = "soxr_hq",
) -> bytes:
    """
    Resample PCM audio from one sample rate to another using soxr.

    soxr is the same band-limited-sinc resampler librosa delegates to for
    its ``soxr_*`` res_types, but as a tiny standalone C library — so we
    call it directly and avoid pulling in the heavy librosa/numba/scipy
    stack (which was never installed on prod, silently breaking every
    16->8 kHz TTS encode and leaving callers with a silent agent).

    Args:
        audio_data: Raw PCM audio bytes (16-bit or 32-bit float)
        from_rate: Source sample rate in Hz
        to_rate: Target sample rate in Hz
        channels: Number of audio channels
        bit_depth: Bit depth (16 for int16, 32 for float32)
        res_type: librosa-style soxr preset ("soxr_hq" default, "soxr_mq" on
            telephony hot paths — ~3x faster, perceptually identical on
            phone-bandwidth audio). Mapped to the soxr quality code.

    Returns:
        Resampled PCM audio bytes (same format as input)
    """
    if from_rate == to_rate:
        return audio_data

    import numpy as np

    try:
        import soxr
    except ImportError:
        raise ImportError("soxr is required for resampling. Install with: pip install soxr")

    # Convert bytes to numpy array
    if bit_depth == 16:
        audio_array = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32) / 32768.0
    elif bit_depth == 32:
        audio_array = np.frombuffer(audio_data, dtype=np.float32)
    else:
        raise ValueError(f"Unsupported bit depth: {bit_depth}")

    # Map librosa-style "soxr_mq"/"soxr_hq" presets to soxr quality codes
    # (QQ/LQ/MQ/HQ/VHQ). Anything unrecognised falls back to HQ.
    quality = res_type[5:].upper() if res_type.lower().startswith("soxr_") else "HQ"
    if quality not in {"QQ", "LQ", "MQ", "HQ", "VHQ"}:
        quality = "HQ"

    resampled = soxr.resample(audio_array, from_rate, to_rate, quality=quality)

    # Convert back to original format
    if bit_depth == 16:
        resampled_int = np.clip(resampled * 32768.0, -32768, 32767).astype(np.int16)
        return resampled_int.tobytes()
    else:
        return resampled.astype(np.float32).tobytes()


def pcm_float32_to_int16(pcm_f32: bytes) -> bytes:
    """
    Convert 32-bit float PCM to 16-bit integer PCM.
    
    Cartesia outputs pcm_f32le, VoIP typically needs 16-bit PCM.
    
    Args:
        pcm_f32: Raw PCM audio bytes in 32-bit float format
        
    Returns:
        Raw PCM audio bytes in 16-bit signed integer format
    """
    import numpy as np
    
    # Convert bytes to float32 array
    audio_f32 = np.frombuffer(pcm_f32, dtype=np.float32)
    
    audio_int16 = np.clip(audio_f32 * 32768.0, -32768, 32767).astype(np.int16)
    
    return audio_int16.tobytes()


def pcm_int16_to_float32(pcm_int16: bytes) -> bytes:
    """
    Convert 16-bit integer PCM to 32-bit float PCM.
    
    Args:
        pcm_int16: Raw PCM audio bytes in 16-bit signed integer format
        
    Returns:
        Raw PCM audio bytes in 32-bit float format
    """
    import numpy as np
    
    audio_int16 = np.frombuffer(pcm_int16, dtype=np.int16)
    audio_f32 = audio_int16.astype(np.float32) / 32768.0
    
    return audio_f32.tobytes()


# G.711 mu-law encoding table constants
ULAW_BIAS = 0x84
ULAW_CLIP = 32635


def _linear_to_ulaw(sample) -> int:
    """Convert a single 16-bit linear sample to 8-bit mu-law (scalar).

    Kept as the *reference* implementation: the vectorised ``pcm_to_ulaw``
    LUT below is built by running this over all 65536 int16 values at import,
    so the fast path is bit-identical to this by construction. Also used by
    the exhaustive equivalence test.
    """
    sample = int(sample)  # Ensure Python int to avoid numpy overflow
    # Get sign bit
    sign = (sample >> 8) & 0x80
    if sign:
        sample = -sample

    # Clip to valid range
    if sample > ULAW_CLIP:
        sample = ULAW_CLIP

    # Add bias for mu-law
    sample = sample + ULAW_BIAS

    # Find exponent and mantissa
    exponent = 7
    exp_mask = 0x4000

    for _ in range(7):
        if sample & exp_mask:
            break
        exponent -= 1
        exp_mask >>= 1

    # Extract mantissa
    mantissa = (sample >> (exponent + 3)) & 0x0F

    # Combine sign, exponent, and mantissa, then invert
    ulaw_byte = ~(sign | (exponent << 4) | mantissa) & 0xFF

    return ulaw_byte


def _ulaw_to_linear(ulaw_byte) -> int:
    """Convert a single 8-bit mu-law sample to 16-bit linear (scalar).

    Reference implementation used to build the 256-entry decode LUT below and
    by the exhaustive equivalence test.
    """
    ulaw_byte = int(ulaw_byte)  # Ensure Python int to avoid numpy overflow
    # Invert bits
    ulaw_byte = ~ulaw_byte & 0xFF

    # Extract components
    sign = ulaw_byte & 0x80
    exponent = (ulaw_byte >> 4) & 0x07
    mantissa = ulaw_byte & 0x0F

    # Compute linear value
    sample = ((mantissa << 3) + ULAW_BIAS) << exponent
    sample -= ULAW_BIAS

    if sign:
        sample = -sample

    return sample


# ---------------------------------------------------------------------------
# Vectorised G.711 mu-law via numpy lookup tables (built once at import).
#
# These codecs run per-frame on every telephony call — a per-sample Python
# loop is a real CPU hotspot. We precompute the full mapping once:
#
#   * decode: 256-entry int16 LUT indexed by the mu-law byte.
#   * encode: 65536-entry uint8 LUT indexed by the int16 sample's bit pattern
#     viewed as uint16 (index i ↔ int16 value i-65536 when i >= 32768).
#
# Both LUTs are generated by running the scalar reference functions above over
# every possible input, so the vectorised path is bit-identical to the old
# per-sample loop BY CONSTRUCTION (including the bias/clip quirks and the
# -32768 → clip-to-ULAW_CLIP corner). numpy is a hard dependency (see
# requirements.txt + every other function here), so there is no scalar
# fallback path — a broken numpy is a broken install, surfaced at import.
# ---------------------------------------------------------------------------

# Encode LUT: index by the uint16 view of an int16 sample. Value i maps to the
# signed sample (i if i < 32768 else i - 65536), matching np.int16.view(uint16).
_ULAW_ENCODE_LUT = np.array(
    [_linear_to_ulaw(i if i < 32768 else i - 65536) for i in range(65536)],
    dtype=np.uint8,
)

# Decode LUT: index by the 8-bit mu-law byte → int16 linear sample.
_ULAW_DECODE_LUT = np.array(
    [_ulaw_to_linear(b) for b in range(256)],
    dtype=np.int16,
)


def pcm_to_ulaw(pcm_data: bytes) -> bytes:
    """
    Convert 16-bit linear PCM to G.711 mu-law encoding.

    ITU-T G.711 mu-law is used in North America and Japan.
    Compresses 16-bit PCM to 8-bit mu-law (2:1 compression).

    Vectorised via a precomputed 65536-entry LUT — bit-identical to the scalar
    ``_linear_to_ulaw`` for every input (the LUT is built from it).

    Args:
        pcm_data: Raw PCM audio bytes (16-bit signed, little-endian)

    Returns:
        G.711 mu-law encoded audio bytes (8-bit)
    """
    # native int16 (matches the original), reinterpreted as uint16 to index the
    # LUT. Empty input → empty output; odd-length input raises ValueError from
    # frombuffer, exactly as the original per-sample implementation did.
    samples = np.frombuffer(pcm_data, dtype=np.int16)
    return _ULAW_ENCODE_LUT[samples.view(np.uint16)].tobytes()


def ulaw_to_pcm(ulaw_data: bytes) -> bytes:
    """
    Convert G.711 mu-law to 16-bit linear PCM.

    Vectorised via a precomputed 256-entry LUT — bit-identical to the scalar
    ``_ulaw_to_linear`` for every input.

    Args:
        ulaw_data: G.711 mu-law encoded audio bytes (8-bit)

    Returns:
        Raw PCM audio bytes (16-bit signed, little-endian)
    """
    ulaw_samples = np.frombuffer(ulaw_data, dtype=np.uint8)
    return _ULAW_DECODE_LUT[ulaw_samples].tobytes()


# G.711 A-law encoding constants
ALAW_CLIP = 32635

def pcm_to_alaw(pcm_data: bytes) -> bytes:
    """
    Convert 16-bit linear PCM to G.711 A-law encoding.
    
    ITU-T G.711 A-law is used in Europe and most of the world.
    Compresses 16-bit PCM to 8-bit A-law (2:1 compression).
    
    Args:
        pcm_data: Raw PCM audio bytes (16-bit signed, little-endian)
        
    Returns:
        G.711 A-law encoded audio bytes (8-bit)
    """
    import numpy as np
    
    samples = np.frombuffer(pcm_data, dtype=np.int16)
    encoded = np.zeros(len(samples), dtype=np.uint8)
    
    for i, sample in enumerate(samples):
        encoded[i] = _linear_to_alaw(sample)
    
    return encoded.tobytes()


def _linear_to_alaw(sample) -> int:
    """Convert a single 16-bit linear sample to 8-bit A-law."""
    sample = int(sample)  # Ensure Python int to avoid numpy overflow
    # G.711 A-law sets the sign bit for zero and positive samples.
    # Negative intervals mirror [0, 15] as [-16, -1], including at segment edges.
    sign = 0x80 if sample >= 0 else 0
    if not sign:
        sample = -1 - sample
    
    # Clip to valid range
    if sample > ALAW_CLIP:
        sample = ALAW_CLIP
    
    # Find segment and compute mantissa
    if sample >= 256:
        exponent = 7
        exp_mask = 0x4000
        
        for _ in range(7):
            if sample & exp_mask:
                break
            exponent -= 1
            exp_mask >>= 1
        
        mantissa = (sample >> (exponent + 3)) & 0x0F
    else:
        exponent = 0
        mantissa = sample >> 4
    
    # Combine and XOR with 0x55 for better idle channel noise
    alaw_byte = (sign | (exponent << 4) | mantissa) ^ 0x55
    
    return alaw_byte


def alaw_to_pcm(alaw_data: bytes) -> bytes:
    """
    Convert G.711 A-law to 16-bit linear PCM.
    
    Args:
        alaw_data: G.711 A-law encoded audio bytes (8-bit)
        
    Returns:
        Raw PCM audio bytes (16-bit signed, little-endian)
    """
    import numpy as np
    
    alaw_samples = np.frombuffer(alaw_data, dtype=np.uint8)
    pcm_samples = np.zeros(len(alaw_samples), dtype=np.int16)
    
    for i, alaw_byte in enumerate(alaw_samples):
        pcm_samples[i] = _alaw_to_linear(alaw_byte)
    
    return pcm_samples.tobytes()


def _alaw_to_linear(alaw_byte) -> int:
    """Convert a single 8-bit A-law sample to 16-bit linear."""
    alaw_byte = int(alaw_byte)  # Ensure Python int to avoid numpy overflow
    # XOR to undo encoding
    alaw_byte ^= 0x55
    
    # Extract components
    sign = alaw_byte & 0x80
    exponent = (alaw_byte >> 4) & 0x07
    mantissa = alaw_byte & 0x0F
    
    # Compute linear value
    if exponent == 0:
        sample = (mantissa << 4) + 8
    else:
        sample = ((mantissa << 4) + 0x108) << (exponent - 1)
    
    return sample if sign else -sample


def convert_for_rtp(
    audio_data: bytes,
    source_rate: int,
    source_format: str = "pcm_f32le",
    codec: str = "ulaw"
) -> bytes:
    """
    Convert audio to RTP-ready format (G.711 at 8000Hz).
    
    Full pipeline: Format conversion → Resample → Encode
    
    Args:
        audio_data: Input audio bytes
        source_rate: Source sample rate in Hz
        source_format: Source format ("pcm_f32le", "pcm_s16le")
        codec: Target codec ("ulaw" or "alaw")
        
    Returns:
        G.711 encoded audio at 8000Hz
    """
    # Step 1: Convert to 16-bit PCM if needed
    if source_format == "pcm_f32le":
        pcm_16 = pcm_float32_to_int16(audio_data)
    else:
        pcm_16 = audio_data
    
    # Step 2: Resample to 8000Hz (G.711 standard)
    if source_rate != 8000:
        # Convert to float for resampling
        pcm_resampled = resample_audio(
            pcm_16,
            from_rate=source_rate,
            to_rate=8000,
            bit_depth=16
        )
    else:
        pcm_resampled = pcm_16
    
    # Step 3: Encode to G.711
    if codec == "ulaw":
        return pcm_to_ulaw(pcm_resampled)
    elif codec == "alaw":
        return pcm_to_alaw(pcm_resampled)
    else:
        raise ValueError(f"Unknown codec: {codec}. Use 'ulaw' or 'alaw'")


# =============================================================================
# Text-to-speech text normalisation
# =============================================================================

def clean_text_for_tts(text: str) -> str:
    """
    Sanitise LLM output for voice synthesis.

    Removes markdown, special characters, emojis, and code blocks so the TTS
    engine receives clean natural-language prose.  Order of steps is important:
    complex patterns are processed before simpler character replacements.

    Args:
        text: Raw text from LLM or greeting script.

    Returns:
        Cleaned text suitable for TTS (e.g. Deepgram Aura, Google Chirp).
    """
    import re

    if not text:
        return text

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # 1. Remove hidden reasoning / XML-style wrappers before any other cleanup.
    cleaned = re.sub(r'<think\b[^>]*>[\s\S]*?</think>', ' ', text, flags=re.IGNORECASE)
    cleaned = re.sub(r'<reasoning\b[^>]*>[\s\S]*?</reasoning>', ' ', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'<analysis\b[^>]*>[\s\S]*?</analysis>', ' ', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'<[^>]+>', ' ', cleaned)

    # 2. Resolve markdown links [label](url) → label  (before generic URL removal)
    cleaned = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', cleaned)

    # 3. Remove fenced code blocks; replace inline code with bare text
    cleaned = re.sub(r'```[\s\S]*?```', ' code block ', cleaned)
    cleaned = re.sub(r'`([^`]+)`', r'\1', cleaned)

    # 4. Normalize brand/domain phrasing and common conversational patterns.
    cleaned = re.sub(
        r"(?i)\btalky\.ai('s)?\b",
        lambda match: f"Talky AI{match.group(1) or ''}",
        cleaned,
    )
    cleaned = re.sub(r'(?i)\b24/7\b', ' twenty four seven ', cleaned)
    cleaned = re.sub(r'(?<!\w)\$([\d,]+(?:\.\d+)?)', r'\1 dollars', cleaned)

    # 5. Normalize subscription-style slashes into spoken phrasing.
    cleaned = re.sub(r'(?i)\b/month\b', ' per month', cleaned)
    cleaned = re.sub(r'(?i)\b/mo\b', ' per month', cleaned)
    cleaned = re.sub(r'(?i)\b/year\b', ' per year', cleaned)
    cleaned = re.sub(r'(?i)\b/yr\b', ' per year', cleaned)
    cleaned = re.sub(r'(?i)\b/week\b', ' per week', cleaned)
    cleaned = re.sub(r'(?i)\b/day\b', ' per day', cleaned)

    # 6. Remove bare URLs (after markdown links so we don't clobber them)
    cleaned = re.sub(r'https?://\S+', ' link ', cleaned)
    cleaned = re.sub(r'www\.\S+', ' website ', cleaned)

    # 7. Strip markdown emphasis / strikethrough
    cleaned = re.sub(r'\*\*\*?|\*\*?|__?|~~', '', cleaned)

    # 8. Strip ATX headers
    cleaned = re.sub(r'^#{1,6}\s*', '', cleaned, flags=re.MULTILINE)

    # 9. Strip blockquotes
    cleaned = re.sub(r'^>\s*', '', cleaned, flags=re.MULTILINE)

    # 10. Remove emoji codepoints
    _emoji_re = re.compile(
        "["
        "\U0001F600-\U0001F64F"  # emoticons
        "\U0001F300-\U0001F5FF"  # symbols & pictographs
        "\U0001F680-\U0001F6FF"  # transport & map symbols
        "\U0001F1E0-\U0001F1FF"  # flags
        "\U00002702-\U000027B0"  # dingbats
        "\U000024C2-\U0001F251"  # enclosed characters
        "\U0001F900-\U0001F9FF"  # supplemental symbols
        "\U00002600-\U000026FF"  # miscellaneous symbols
        "]+",
        flags=re.UNICODE,
    )
    cleaned = _emoji_re.sub('', cleaned)

    # 11. Expand common symbols to their spoken form
    _symbol_map = {
        '&': ' and ', '@': ' at ', '#': ' number ',
        '$': ' dollars ', '%': ' percent ', '+': ' plus ',
        '=': ' equals ', '→': ' to ', '←': ' from ',
        '•': ', ', '·': ', ', '…': '...', '|': ', ',
        '™': ' trademark ', '®': ' registered ', '©': ' copyright ',
        '°': ' degrees ', '×': ' times ', '÷': ' divided by ',
        '–': '-', '—': '-',
    }
    for symbol, spoken in _symbol_map.items():
        cleaned = cleaned.replace(symbol, spoken)

    # 12. Turn standalone dash separators into spoken pauses.
    cleaned = re.sub(r'(?<=\S)\s+-\s+(?=\S)', ', ', cleaned)

    # 13. Strip leading bullet / list markers from lines
    cleaned = re.sub(r'^[\s]*[-*+•]\s+', '', cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r'^[\s]*\d+[.)]\s+', '', cleaned, flags=re.MULTILINE)

    # 14. Preserve line-separated markdown items as sentence boundaries.
    cleaned = re.sub(r'[ \t]*\n+[ \t]*', '. ', cleaned)

    # Numbered lists often arrive flattened onto one line in streamed output.
    # Convert those inline markers into sentence boundaries so providers get
    # complete spoken clauses instead of one run-on package list.
    cleaned = re.sub(r'^\d+[.)]\s+(?=[A-Za-z])', '', cleaned)
    cleaned = re.sub(r'(?<=\S)\s+\d+[.)]\s+(?=[A-Za-z])', '. ', cleaned)

    # 15. Collapse whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned)

    # 16. Normalise repeated punctuation
    cleaned = re.sub(r'!{2,}', '!', cleaned)
    cleaned = re.sub(r'\?{2,}', '?', cleaned)
    cleaned = re.sub(r'\.{3,}', '...', cleaned)
    cleaned = re.sub(r'(?:\.\s*){2,}', '. ', cleaned)

    return cleaned.strip()
