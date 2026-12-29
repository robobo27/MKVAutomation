import struct
from pathlib import Path

import pytest

from mkvautomation.disc_watcher import list_optical_drives
from mkvautomation.dvd_ifo import parse_vts_ifo_bytes


def _build_synthetic_vts_ifo() -> bytes:
    buf = bytearray(0x400)
    # 2 audio streams: stream 0 = normal en 6ch, stream 1 = director commentary en 2ch
    struct.pack_into(">H", buf, 0x202, 2)
    # Audio 0: lang_type=1 (0x04), ch=6 (5 -> 0x05), 'en', ext=1
    buf[0x204:0x20C] = bytes([0x04, 0x05, ord("e"), ord("n"), 0x00, 0x01, 0x00, 0x00])
    # Audio 1: lang_type=1 (0x04), ch=2 (1 -> 0x01), 'en', ext=3 (directors_comments)
    buf[0x20C:0x214] = bytes([0x04, 0x01, ord("e"), ord("n"), 0x00, 0x03, 0x00, 0x00])

    # 2 subpicture streams: sub 0 = normal en, sub 1 = forced en (ext=9)
    struct.pack_into(">H", buf, 0x254, 2)
    buf[0x256:0x25C] = bytes([0x01, 0x00, ord("e"), ord("n"), 0x00, 0x01])
    buf[0x25C:0x262] = bytes([0x01, 0x00, ord("e"), ord("n"), 0x00, 0x09])
    return bytes(buf)


def test_parse_synthetic_vts_ifo():
    info = parse_vts_ifo_bytes(_build_synthetic_vts_ifo(), vts_number=1)
    assert info.vts_number == 1
    assert len(info.audio_streams) == 2
    assert info.audio_streams[0].lang == "en"
    assert info.audio_streams[0].channels == 6
    assert info.audio_streams[0].ext_label == "normal"
    assert info.audio_streams[1].ext == 3
    assert info.audio_streams[1].ext_label == "directors_comments"

    assert len(info.subtitle_streams) == 2
    assert info.subtitle_streams[1].ext == 9
    assert info.subtitle_streams[1].ext_label == "forced"


def test_parse_loaded_hulk_ifo_readonly():
    ifo_path = Path(r"H:\VIDEO_TS\VTS_01_0.IFO")
    hulk_loaded = any(
        d.drive_letter.upper().startswith("H:")
        and d.loaded
        and "HULK" in (d.volume_name or "").upper()
        for d in list_optical_drives()
    )
    if not hulk_loaded or not ifo_path.is_file():
        pytest.skip("Incredible Hulk reference DVD is not currently loaded in H:\\")
    info = parse_vts_ifo_bytes(ifo_path.read_bytes(), vts_number=1)
    assert len(info.audio_streams) == 6
    assert info.audio_streams[4].ext_label == "visually_impaired"
    assert info.audio_streams[5].ext_label == "directors_comments"
    assert info.subtitle_streams[3].ext_label == "directors_comments"
