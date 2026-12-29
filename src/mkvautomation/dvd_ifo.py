"""DVD IFO binary metadata parser for audio and subpicture stream extensions."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

AUDIO_EXTENSIONS: dict[int, str] = {
    0: "unspecified",
    1: "normal",
    2: "visually_impaired",
    3: "directors_comments",
    4: "alt_directors_comments",
}

SUBTITLE_EXTENSIONS: dict[int, str] = {
    0: "unspecified",
    1: "normal",
    2: "large",
    3: "children",
    5: "normal_cc",
    6: "large_cc",
    7: "children_cc",
    9: "forced",
    13: "directors_comments",
    14: "large_directors_comments",
    15: "children_directors_comments",
}


@dataclass
class IfoStreamAttr:
    index: int
    lang: str
    channels: int | None
    ext: int
    ext_label: str


@dataclass
class VtsIfoInfo:
    vts_number: int
    audio_streams: list[IfoStreamAttr] = field(default_factory=list)
    subtitle_streams: list[IfoStreamAttr] = field(default_factory=list)


def parse_vts_ifo_bytes(data: bytes, vts_number: int = 1) -> VtsIfoInfo:
    """Parse VTS_XX_0.IFO binary bytes for audio and subpicture attributes."""
    info = VtsIfoInfo(vts_number=vts_number)
    if len(data) < 0x320:
        return info

    # VTSI_MAT header: audio count at 0x202 (big-endian uint16), 8 bytes per entry starting at 0x204
    num_audio = min(struct.unpack(">H", data[0x202:0x204])[0], 8)
    for i in range(num_audio):
        off = 0x204 + i * 8
        if off + 8 > len(data):
            break
        b = data[off : off + 8]
        lang_type = (b[0] >> 2) & 0x3
        channels = (b[1] & 0x7) + 1
        lang = b[2:4].decode("ascii", errors="replace") if lang_type == 1 else ""
        ext = b[5]
        info.audio_streams.append(
            IfoStreamAttr(
                index=i,
                lang=lang,
                channels=channels,
                ext=ext,
                ext_label=AUDIO_EXTENSIONS.get(ext, f"unknown_{ext}"),
            )
        )

    # Subpicture count at 0x254 (big-endian uint16), 6 bytes per entry starting at 0x256
    num_sub = min(struct.unpack(">H", data[0x254:0x256])[0], 32)
    for i in range(num_sub):
        off = 0x256 + i * 6
        if off + 6 > len(data):
            break
        b = data[off : off + 6]
        lang_type = b[0] & 0x3
        lang = b[2:4].decode("ascii", errors="replace") if lang_type == 1 else ""
        ext = b[5]
        info.subtitle_streams.append(
            IfoStreamAttr(
                index=i,
                lang=lang,
                channels=None,
                ext=ext,
                ext_label=SUBTITLE_EXTENSIONS.get(ext, f"unknown_{ext}"),
            )
        )

    return info


def parse_video_ts_ifos(video_ts_dir: str | Path) -> dict[int, VtsIfoInfo]:
    """Parse all VTS_XX_0.IFO files in a DVD VIDEO_TS directory."""
    vts_map: dict[int, VtsIfoInfo] = {}
    base = Path(video_ts_dir)
    if not base.is_dir():
        return vts_map
    pat = re.compile(r"^VTS_(\d{2})_0\.IFO$", re.IGNORECASE)
    for p in sorted(base.iterdir()):
        m = pat.match(p.name)
        if not m:
            continue
        vts_num = int(m.group(1))
        try:
            vts_map[vts_num] = parse_vts_ifo_bytes(p.read_bytes(), vts_number=vts_num)
        except OSError:
            continue
    return vts_map
