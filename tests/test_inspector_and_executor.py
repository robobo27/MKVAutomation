import subprocess
from pathlib import Path

from mkvautomation.config import AppConfig
from mkvautomation.executor import apply_plan, finalize_ripped_files
from mkvautomation.mkv_inspector import analyze_tracks, inspect_mkv
from mkvautomation.models import MkvFileInfo, MkvTrack, TvEpisodeAnalysis, TvShowAudit
from mkvautomation.planner import (
    _append_duplicate_number,
    analyze_movie_folder,
    build_movie_plan,
    build_tv_show_plan,
)


def _make_synthetic_movie_dir(tmp_path: Path) -> tuple[Path, Path, Path]:
    movie_dir = tmp_path / "Test Movie"
    movie_dir.mkdir(parents=True)

    # Create tiny synthetic video+2 audio+2 srt streams via ffmpeg
    vid = tmp_path / "v.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=2",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", "2", "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-c:v", "mpeg2video", "-c:a", "ac3",
            str(vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    srt_full = tmp_path / "full.srt"
    lines = []
    for i in range(1, 21):
        lines.append(f"{i}\n00:00:00,{i:03d} --> 00:00:00,{i+10:03d}\nLine {i}\n")
    srt_full.write_text("\n".join(lines), encoding="utf-8")

    srt_forced = tmp_path / "forced.srt"
    srt_forced.write_text("1\n00:00:00,100 --> 00:00:01,000\nAlien text\n", encoding="utf-8")

    main_mkv = movie_dir / "Test Movie-B1_t00.mkv"
    subprocess.run(
        [
            "mkvmerge", "-o", str(main_mkv),
            "--title", "F:/Movies/Test Movie",
            "--language", "1:eng", "--track-name", "1:Surround 5.1", "--default-track-flag", "1:1",
            "--language", "2:eng", "--track-name", "2:Stereo", "--default-track-flag", "2:0",
            str(vid),
            "--language", "0:eng", str(srt_full),
            "--language", "0:eng", str(srt_forced),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    extra_mkv = movie_dir / "Test Movie-C1_t02.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=blue:s=160x120:d=1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", "1", "-c:v", "mpeg2video", "-c:a", "ac3",
            str(extra_mkv),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return movie_dir, main_mkv, extra_mkv


def test_inspector_planner_and_executor_on_tmp_mkv(tmp_path: Path):
    movie_dir, main_mkv, extra_mkv = _make_synthetic_movie_dir(tmp_path)
    cfg = AppConfig(movies_dir=str(tmp_path), tv_dir=str(tmp_path))

    analysis = analyze_movie_folder(movie_dir, cfg, generate_thumbs=False)
    assert analysis.canonical_title == "Test Movie"
    assert analysis.main_file is not None
    assert analysis.main_file.container_title == "F:/Movies/Test Movie"

    # Should detect candidate commentary track (non-default eng stereo alongside 5.1)
    assert any(s.track_type == "audio" and s.suggested_commentary for s in analysis.track_suggestions)

    # Build plan with user enabling commentary track + forced subtitle track + moving extra
    audio_sug = next(s for s in analysis.track_suggestions if s.track_type == "audio")
    forced_sub = [t for t in analysis.main_file.tracks if t.track_type == "subtitles"][-1]

    plan = build_movie_plan(
        analysis,
        canonical_title="Test Movie: Edition",
        target_filename="Test Movie- Edition.mkv",
        track_overrides=[
            {
                "track_number": audio_sug.track_number,
                "track_type": "audio",
                "name": "Director Commentary",
                "flag_commentary": True,
                "enabled": True,
            },
            {
                "track_number": forced_sub.number,
                "track_type": "subtitles",
                "name": "Forced",
                "flag_forced": True,
                "flag_default": True,
                "enabled": True,
            },
        ],
        extra_assignments=[
            {
                "path": str(extra_mkv),
                "folder": "Behind the Scenes",
                "new_filename": "Making Of.mkv",
                "container_title": "Making Of",
                "enabled": True,
            }
        ],
    )

    # Main file rename + container title are unified into one rename_and_retitle item
    main_changes = [c for c in plan.changes if c.category == "rename_and_retitle"]
    assert len(main_changes) == 1
    assert main_changes[0].params["update_title"] is True
    assert main_changes[0].params["rename_file"] is True

    # Extra move + container title are unified into one move_extra item
    extra_changes = [c for c in plan.changes if c.category == "move_extra"]
    assert len(extra_changes) == 1
    assert extra_changes[0].params["update_title"] is True

    history_file = tmp_path / "history.jsonl"
    result = apply_plan(plan, mkvpropedit_path=cfg.mkvpropedit_path, history_path=history_file)
    assert result.error_count == 0
    assert result.applied_count == 4

    renamed_main = movie_dir / "Test Movie- Edition.mkv"
    moved_extra = movie_dir / "Behind the Scenes" / "Making Of.mkv"
    assert renamed_main.is_file()
    assert moved_extra.is_file()
    assert not main_mkv.exists()
    assert not extra_mkv.exists()

    updated = inspect_mkv(renamed_main, cfg.mkvmerge_path, cfg.ffprobe_path)
    assert updated.container_title == "Test Movie: Edition"

    updated_extra = inspect_mkv(moved_extra, cfg.mkvmerge_path, cfg.ffprobe_path)
    assert updated_extra.container_title == "Making Of"

    aud = next(t for t in updated.tracks if t.number == audio_sug.track_number)
    assert aud.track_name == "Director Commentary"
    assert aud.flag_commentary is True

    sub = next(t for t in updated.tracks if t.number == forced_sub.number)
    assert sub.track_name == "Forced"
    assert sub.forced_track is True
    assert sub.default_track is True


def test_forced_subtitle_frame_ratio_heuristic():
    info = MkvFileInfo(
        path="dummy.mkv",
        filename="dummy.mkv",
        tracks=[
            MkvTrack(id=0, number=1, type_index=1, track_type="video", codec="MPEG-1/2"),
            MkvTrack(id=1, number=2, type_index=1, track_type="audio", codec="AC-3", language="eng", audio_channels=6, default_track=True),
            MkvTrack(id=2, number=3, type_index=1, track_type="subtitles", codec="VobSub", language="eng", frame_count=38),
            MkvTrack(id=3, number=4, type_index=2, track_type="subtitles", codec="VobSub", language="eng", frame_count=1542),
        ],
    )
    sugs = analyze_tracks(info)
    assert len(sugs) == 1
    assert sugs[0].track_number == 3
    assert sugs[0].suggested_forced is True
    assert "38 vs 1542" in sugs[0].reason


def test_duplicate_detection_in_plan_and_existing_disk(tmp_path: Path):
    show_dir = tmp_path / "Show"
    s1 = show_dir / "Season 01"
    s1.mkdir(parents=True)

    f1 = s1 / "Show_t00.mkv"
    f2 = s1 / "Show_t01.mkv"
    f3 = s1 / "Show_t02.mkv"
    f4 = s1 / "Show_t04.mkv"
    existing = s1 / "Show - S01E02 - Existing.mkv"
    in_place = s1 / "Show - S01E03 - Clean Name.mkv"
    for p in (f1, f2, f3, f4, existing, in_place):
        p.write_bytes(b"stub")

    audit = TvShowAudit(
        show_dir=str(show_dir),
        show_name="Show",
        episodes=[
            TvEpisodeAnalysis(
                path=str(f1),
                rel_path="Season 01/Show_t00.mkv",
                filename=f1.name,
                status="needs_metadata_fix",
                suggested_season=1,
                suggested_episode=1,
                suggested_filename="Show - S01E01 - Pilot.mkv",
                suggested_container_title="Show - S01E01 - Pilot",
            ),
            TvEpisodeAnalysis(
                path=str(f2),
                rel_path="Season 01/Show_t01.mkv",
                filename=f2.name,
                status="needs_metadata_fix",
                suggested_season=1,
                suggested_episode=1,
                suggested_filename="Show - S01E01 - Pilot.mkv",
                suggested_container_title="Show - S01E01 - Pilot",
            ),
            TvEpisodeAnalysis(
                path=str(f3),
                rel_path="Season 01/Show_t02.mkv",
                filename=f3.name,
                status="needs_metadata_fix",
                suggested_season=1,
                suggested_episode=2,
                suggested_filename="Show - S01E02 - Existing.mkv",
                suggested_container_title="Show - S01E02 - Existing",
            ),
            TvEpisodeAnalysis(
                path=str(in_place),
                rel_path="Season 01/Show - S01E03 - Clean Name.mkv",
                filename=in_place.name,
                container_title="Wrong Container Title",
                status="needs_metadata_fix",
                suggested_season=1,
                suggested_episode=3,
                suggested_filename="Show - S01E03 - Clean Name.mkv",
                suggested_container_title="Show - S01E03 - Clean Name",
            ),
            TvEpisodeAnalysis(
                path=str(f4),
                rel_path="Season 01/Show_t04.mkv",
                filename=f4.name,
                status="needs_metadata_fix",
                suggested_season=1,
                suggested_episode=3,
                suggested_filename="Show - S01E03 - Clean Name.mkv",
                suggested_container_title="Show - S01E03 - Clean Name",
            ),
        ],
    )

    plan = build_tv_show_plan(audit)
    assert len(plan.changes) == 5
    by_src = {c.target_path: c for c in plan.changes}

    # First colliding item keeps original target name cleanly
    assert by_src[str(f1)].auto_numbered is False
    assert by_src[str(f1)].is_duplicate is False
    assert by_src[str(f1)].params["dest_path"] == str(s1 / "Show - S01E01 - Pilot.mkv")

    # Second colliding item auto-numbers to (2) in both filename & container title
    assert by_src[str(f2)].auto_numbered is True
    assert by_src[str(f2)].is_duplicate is True
    assert by_src[str(f2)].will_overwrite_existing is False
    assert by_src[str(f2)].params["dest_path"] == str(s1 / "Show - S01E01 - Pilot (2).mkv")
    assert by_src[str(f2)].params["title"] == "Show - S01E01 - Pilot (2)"
    assert "(2)" in by_src[str(f2)].after
    assert "auto-numbered" in by_src[str(f2)].duplicate_reason.lower()

    # File targeting existing disk file auto-numbers to (2) instead of overwriting
    assert by_src[str(f3)].auto_numbered is True
    assert by_src[str(f3)].is_duplicate is True
    assert by_src[str(f3)].will_overwrite_existing is False
    assert by_src[str(f3)].params["dest_path"] == str(s1 / "Show - S01E02 - Existing (2).mkv")
    assert by_src[str(f3)].params["title"] == "Show - S01E02 - Existing (2)"

    # In-place container-title-only fix stays un-numbered while colliding f4 gets (2)
    assert by_src[str(in_place)].is_duplicate is False
    assert by_src[str(in_place)].auto_numbered is False
    assert by_src[str(in_place)].will_overwrite_existing is False
    assert by_src[str(in_place)].params["rename_file"] is False
    assert by_src[str(in_place)].params["update_title"] is True

    assert by_src[str(f4)].auto_numbered is True
    assert by_src[str(f4)].params["dest_path"] == str(s1 / "Show - S01E03 - Clean Name (2).mkv")
    assert by_src[str(f4)].params["title"] == "Show - S01E03 - Clean Name (2)"

    # Plex {edition-...} syntax is preserved before numbering
    ed_dest, ed_title = _append_duplicate_number(
        s1 / "Show - S01E01 - Pilot {edition-Uncut}.mkv",
        "Show - S01E01 - Pilot {edition-Uncut}",
        2,
    )
    assert ed_dest.name == "Show - S01E01 - Pilot (2) {edition-Uncut}.mkv"
    assert ed_title == "Show - S01E01 - Pilot (2) {edition-Uncut}"


def test_finalize_ripped_files_renames_main_to_folder_and_extras_to_menu_name(tmp_path: Path):
    movie_dir = tmp_path / "Kangaroo Jack (2003)"
    movie_dir.mkdir(parents=True)

    # Create synthetic main + 2 extras using ffmpeg/mkvmerge
    src_vid = tmp_path / "base.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=2",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", "2", "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-c:v", "mpeg2video", "-c:a", "ac3",
            str(src_vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    main_rip = movie_dir / "KANGAROO JACK-A1_t00.mkv"
    subprocess.run(
        [
            "mkvmerge", "-o", str(main_rip),
            "--language", "1:eng", "--language", "2:eng",
            str(src_vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    ex1_rip = movie_dir / "KANGAROO JACK-C1_t01.mkv"
    ex2_rip = movie_dir / "KANGAROO JACK-C2_t02.mkv"
    subprocess.run(["mkvmerge", "-o", str(ex1_rip), str(src_vid)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["mkvmerge", "-o", str(ex2_rip), str(src_vid)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    cfg = AppConfig(movies_dir=str(tmp_path), tv_dir=str(tmp_path))
    res = finalize_ripped_files(
        ripped_files=[main_rip, ex1_rip, ex2_rip],
        dest_dir=movie_dir,
        title_mappings=[
            {
                "title_id": 0,
                "output_filename": main_rip.name,
                "duration_sec": 5320,
                "role_guess": "main_feature",
                "is_main_feature": True,
                "menu_label": "Play",
                "suggested_folder": "",
                "track_edits": [
                    {
                        "track_type": "audio",
                        "type_index": 2,
                        "lang_code": "eng",
                        "name": "Commentary",
                        "flag_commentary": True,
                        "flag_visual_impaired": False,
                    }
                ],
            },
            {
                "title_id": 1,
                "output_filename": ex1_rip.name,
                "duration_sec": 200,
                "role_guess": "extra",
                "is_main_feature": False,
                "menu_label": "Gag Reel",
                "suggested_folder": "Featurettes",
                "track_edits": [],
            },
            {
                "title_id": 2,
                "output_filename": ex2_rip.name,
                "duration_sec": 180,
                "role_guess": "extra",
                "is_main_feature": False,
                "menu_label": "Deleted Scenes",
                "suggested_folder": "Deleted Scenes",
                "track_edits": [],
            },
        ],
        media_type="movie",
        selected_title="Kangaroo Jack",
        selected_year="2003",
        mkvmerge_path=cfg.mkvmerge_path,
        mkvpropedit_path=cfg.mkvpropedit_path,
    )

    final_main = movie_dir / "Kangaroo Jack (2003).mkv"
    final_ex1 = movie_dir / "Featurettes" / "Gag Reel.mkv"
    final_ex2 = movie_dir / "Deleted Scenes" / "Deleted Scenes.mkv"
    assert final_main.is_file()
    assert final_ex1.is_file()
    assert final_ex2.is_file()
    assert not main_rip.exists()
    assert not ex1_rip.exists()
    assert not ex2_rip.exists()

    main_info = inspect_mkv(final_main, cfg.mkvmerge_path, cfg.ffprobe_path)
    assert main_info.container_title == "Kangaroo Jack"
    comm_track = next(t for t in main_info.tracks if t.track_type == "audio" and t.type_index == 2)
    assert comm_track.track_name == "Commentary"
    assert comm_track.flag_commentary is True

    ex1_info = inspect_mkv(final_ex1, cfg.mkvmerge_path, cfg.ffprobe_path)
    assert ex1_info.container_title == "Gag Reel"
    assert len(res["track_edits_applied"]) == 1
