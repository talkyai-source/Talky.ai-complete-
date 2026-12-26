"""
Unit Tests for Audio Utilities
Tests G.711 codecs, resampling, and format conversion
"""
import pytest
import struct
import numpy as np


class TestPCMConversion:
    """Tests for PCM format conversion functions."""
    
    def test_pcm_float32_to_int16(self):
        """Test F32 to int16 conversion."""
        from app.utils.audio_utils import pcm_float32_to_int16
        
        # Create test F32 data (sine wave)
        samples = np.array([0.0, 0.5, 1.0, -0.5, -1.0], dtype=np.float32)
        f32_bytes = samples.tobytes()
        
        # Convert
        int16_bytes = pcm_float32_to_int16(f32_bytes)
        
        # Verify
        int16_samples = np.frombuffer(int16_bytes, dtype=np.int16)
        assert len(int16_samples) == 5
        assert int16_samples[0] == 0  # 0.0 -> 0
        assert int16_samples[1] == 16384  # 0.5 -> ~16384
        assert int16_samples[2] == 32767  # 1.0 -> 32767 (clipped)
        assert int16_samples[3] == -16384  # -0.5 -> ~-16384
        assert int16_samples[4] == -32768  # -1.0 -> -32768 (clipped)
    
    def test_pcm_int16_to_float32(self):
        """Test int16 to F32 conversion."""
        from app.utils.audio_utils import pcm_int16_to_float32
        
        # Create test int16 data
        samples = np.array([0, 16384, 32767, -16384, -32768], dtype=np.int16)
        int16_bytes = samples.tobytes()
        
        # Convert
        f32_bytes = pcm_int16_to_float32(int16_bytes)
        
        # Verify
        f32_samples = np.frombuffer(f32_bytes, dtype=np.float32)
        assert len(f32_samples) == 5
        assert abs(f32_samples[0]) < 0.001  # 0 -> 0.0
        assert abs(f32_samples[1] - 0.5) < 0.001  # 16384 -> ~0.5
        assert f32_samples[2] > 0.99  # 32767 -> ~1.0
        

class TestG711MuLaw:
    """Tests for G.711 mu-law codec."""
    
    def test_pcm_to_ulaw_silence(self):
        """Test that silence encodes correctly."""
        from app.utils.audio_utils import pcm_to_ulaw
        
        # Silence (zeros)
        silence = bytes(160 * 2)  # 160 samples, 16-bit
        encoded = pcm_to_ulaw(silence)
        
        assert len(encoded) == 160  # 2:1 compression
    
    def test_ulaw_roundtrip(self):
        """Test encode then decode produces similar output."""
        from app.utils.audio_utils import pcm_to_ulaw, ulaw_to_pcm
        
        # Create a simple sine wave
        samples = []
        for i in range(160):
            value = int(16384 * np.sin(2 * np.pi * 440 * i / 8000))
            samples.append(value)
        
        original = struct.pack(f'<{len(samples)}h', *samples)
        
        # Encode and decode
        encoded = pcm_to_ulaw(original)
        decoded = ulaw_to_pcm(encoded)
        
        # Check sizes
        assert len(encoded) == 160
        assert len(decoded) == len(original)
        
        # Check that decoded is reasonably close to original
        original_arr = np.frombuffer(original, dtype=np.int16)
        decoded_arr = np.frombuffer(decoded, dtype=np.int16)
        
        # Allow some error due to lossy compression
        max_error = np.max(np.abs(original_arr.astype(float) - decoded_arr.astype(float)))
        assert max_error < 4000  # Within acceptable range for 8-bit encoding


class TestG711MuLawLUTExactness:
    """The vectorised LUT codecs must be BYTE-IDENTICAL to the scalar
    reference across every possible input — not approximate."""

    def test_encode_lut_matches_scalar_for_all_65536_inputs(self):
        from app.utils.audio_utils import pcm_to_ulaw, _linear_to_ulaw

        # Every int16 value, in ascending uint16 bit-pattern order so the
        # bytes line up 1:1 with pcm_to_ulaw's output.
        all_samples = np.arange(0, 65536, dtype=np.uint16).view(np.int16)
        pcm_bytes = all_samples.tobytes()

        vectorised = pcm_to_ulaw(pcm_bytes)
        scalar = bytes(_linear_to_ulaw(int(s)) for s in all_samples)

        assert vectorised == scalar
        assert len(vectorised) == 65536

    def test_decode_lut_matches_scalar_for_all_256_inputs(self):
        from app.utils.audio_utils import ulaw_to_pcm, _ulaw_to_linear

        ulaw_bytes = bytes(range(256))

        vectorised = ulaw_to_pcm(ulaw_bytes)
        scalar = np.array(
            [_ulaw_to_linear(b) for b in range(256)], dtype=np.int16
        ).tobytes()

        assert vectorised == scalar
        assert len(vectorised) == 512  # 256 samples * 2 bytes

    def test_encode_handles_int16_min_max_corners(self):
        # -32768 exercises the -sample overflow / clip-to-ULAW_CLIP quirk.
        from app.utils.audio_utils import pcm_to_ulaw, _linear_to_ulaw

        for val in (-32768, -1, 0, 1, 32767):
            pcm = np.array([val], dtype=np.int16).tobytes()
            assert pcm_to_ulaw(pcm) == bytes([_linear_to_ulaw(val)])

    def test_encode_empty_input_returns_empty(self):
        from app.utils.audio_utils import pcm_to_ulaw

        assert pcm_to_ulaw(b"") == b""

    def test_decode_empty_input_returns_empty(self):
        from app.utils.audio_utils import ulaw_to_pcm

        assert ulaw_to_pcm(b"") == b""

    def test_encode_odd_length_raises_like_original(self):
        # np.frombuffer(int16) rejects a buffer whose size isn't a multiple of
        # 2 — the original per-sample implementation behaved identically.
        from app.utils.audio_utils import pcm_to_ulaw

        with pytest.raises(ValueError):
            pcm_to_ulaw(b"\x01\x02\x03")

    def test_ulaw_roundtrip_is_stable(self):
        # decode∘encode∘decode == decode (mu-law encode is idempotent on
        # values it already produced).
        from app.utils.audio_utils import pcm_to_ulaw, ulaw_to_pcm

        all_ulaw = bytes(range(256))
        pcm = ulaw_to_pcm(all_ulaw)
        re_encoded = pcm_to_ulaw(pcm)
        assert ulaw_to_pcm(re_encoded) == pcm


class TestG711ALaw:
    """Tests for G.711 A-law codec."""

    def test_pcm_to_alaw_signs_and_boundaries(self):
        """Check the wire bytes independently of our own decoder."""
        from app.utils.audio_utils import pcm_to_alaw

        samples = (-32768, -257, -256, -17, -16, -1, 0, 15, 16, 255, 256, 32767)
        expected = bytes.fromhex("2a 45 5a 54 55 55 d5 d5 d4 da c5 aa")
        assert pcm_to_alaw(struct.pack("<12h", *samples)) == expected

    def test_alaw_to_pcm_wire_polarity(self):
        from app.utils.audio_utils import alaw_to_pcm

        encoded = bytes.fromhex("2a 45 5a 54 55 d5 d4 da c5 aa")
        assert struct.unpack("<10h", alaw_to_pcm(encoded)) == (
            -32256, -264, -248, -24, -8, 8, 24, 248, 264, 32256,
        )
    
    def test_pcm_to_alaw_silence(self):
        """Test that silence encodes correctly."""
        from app.utils.audio_utils import pcm_to_alaw
        
        silence = bytes(160 * 2)
        encoded = pcm_to_alaw(silence)
        
        assert len(encoded) == 160
    
    def test_alaw_roundtrip(self):
        """Test encode then decode produces similar output."""
        from app.utils.audio_utils import pcm_to_alaw, alaw_to_pcm
        
        # Create a simple sine wave
        samples = []
        for i in range(160):
            value = int(16384 * np.sin(2 * np.pi * 440 * i / 8000))
            samples.append(value)
        
        original = struct.pack(f'<{len(samples)}h', *samples)
        
        # Encode and decode
        encoded = pcm_to_alaw(original)
        decoded = alaw_to_pcm(encoded)
        
        # Check sizes
        assert len(encoded) == 160
        assert len(decoded) == len(original)


class TestConvertForRTP:
    """Tests for the full RTP conversion pipeline."""
    
    def test_convert_f32_to_ulaw(self):
        """Test full pipeline: F32 -> resample -> G.711 mu-law."""
        from app.utils.audio_utils import convert_for_rtp
        
        # Create F32 audio at 22050Hz (like Cartesia output)
        duration_seconds = 0.02  # 20ms
        num_samples = int(22050 * duration_seconds)
        samples = np.zeros(num_samples, dtype=np.float32)
        f32_audio = samples.tobytes()
        
        # Convert
        g711_audio = convert_for_rtp(
            f32_audio,
            source_rate=22050,
            source_format="pcm_f32le",
            codec="ulaw"
        )
        
        assert g711_audio == b"\xff" * 160
    
    def test_convert_f32_to_alaw(self):
        """Test full pipeline with A-law codec."""
        from app.utils.audio_utils import convert_for_rtp
        
        num_samples = 441  # ~20ms at 22050Hz
        samples = np.zeros(num_samples, dtype=np.float32)
        f32_audio = samples.tobytes()
        
        g711_audio = convert_for_rtp(
            f32_audio,
            source_rate=22050,
            source_format="pcm_f32le",
            codec="alaw"
        )
        
        assert g711_audio == b"\xd5" * 160


class TestAudioValidation:
    """Tests for existing audio validation functions."""
    
    def test_validate_pcm_format_valid(self):
        """Test validation passes for correct format."""
        from app.utils.audio_utils import validate_pcm_format
        
        # 20ms at 16kHz = 320 samples = 640 bytes
        audio = bytes(640)
        is_valid, error = validate_pcm_format(audio)
        
        assert is_valid
        assert error is None
    
    def test_validate_pcm_format_empty(self):
        """Test validation fails for empty audio."""
        from app.utils.audio_utils import validate_pcm_format
        
        is_valid, error = validate_pcm_format(b'')
        
        assert not is_valid
        assert "empty" in error.lower()
    
    def test_calculate_audio_duration(self):
        """Test duration calculation."""
        from app.utils.audio_utils import calculate_audio_duration_ms
        
        # 16kHz, 16-bit, mono: 640 bytes = 320 samples = 20ms
        audio = bytes(640)
        duration = calculate_audio_duration_ms(audio, sample_rate=16000)
        
        assert abs(duration - 20.0) < 0.1


class TestTTSCleaning:
    """Tests for voice-safe text cleanup."""

    def test_clean_text_for_tts_removes_reasoning_and_markdown(self):
        from app.utils.audio_utils import clean_text_for_tts

        raw = """
<think>I should compare all plans first.</think>
### Packages
1. **Basic** - $29/month
2. **Professional** - $79/month
Talky.ai works 24/7.
"""

        cleaned = clean_text_for_tts(raw)

        assert "<think>" not in cleaned
        assert "I should compare all plans first" not in cleaned
        assert "**" not in cleaned
        assert "#" not in cleaned
        assert "1." not in cleaned
        assert "2." not in cleaned
        assert "/month" not in cleaned
        assert "Talky.ai" not in cleaned
        assert "Talky AI" in cleaned
        assert "twenty four seven" in cleaned
        assert "29 dollars per month" in cleaned
        assert "79 dollars per month" in cleaned

    def test_clean_text_for_tts_preserves_package_boundaries_as_sentences(self):
        from app.utils.audio_utils import clean_text_for_tts

        raw = "1. Basic - $29/month 2. Professional - $79/month 3. Enterprise - $199/month"

        cleaned = clean_text_for_tts(raw)

        assert "Basic, 29 dollars per month." in cleaned
        assert "Professional, 79 dollars per month." in cleaned
        assert "Enterprise, 199 dollars per month" in cleaned
        assert " - " not in cleaned
        assert "2." not in cleaned
