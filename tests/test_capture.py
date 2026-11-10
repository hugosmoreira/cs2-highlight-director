"""Capture planning, resume, presets and clip finishing (no CS2 needed)."""

import dataclasses
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cs2hd.camera import Key, Pose
from cs2hd.capture import SPEC_CHASE, CaptureSettings, Record, look_commands, pending, plan_takes
from cs2hd.shots import Failed, Shot
from cs2hd.encode import CODECS, count_frames, finish_clip, hlae_preset, timecode
from cs2hd.game import marker_pattern
from cs2hd.highlights import detect
from cs2hd.hlae import launch_command
from cs2hd.model import CT, Kill, Match, Player, Round, T

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _match():
    def kill(tick, attacker, victim):
        return Kill(tick=tick, round=1, victim=victim, victim_name=victim.upper(), victim_team=CT, attacker=attacker,
                    attacker_name=attacker.upper(), attacker_team=T, weapon="ak47")

    players = {s: Player(s, s.upper()) for s in ("t1", "c1", "c2")}
    rnd = Round(1, 0, 640, 5000, T, "bomb_exploded", {"t1": T, "c1": CT, "c2": CT})
    return Match("x.dem", "de_test", 64, "", players, [rnd], [kill(1000, "t1", "c1"), kill(1200, "t1", "c2")])


def _plan(tmp_path, settings=None, slots=None, log=None):
    match = _match()
    h = detect(match)[0]
    slots = slots if slots is not None else {h.start_tick: {"t1": 3, "c1": 7, "c2": 8}}
    return match, h, plan_takes([(1, h)], slots, settings or CaptureSettings(), tmp_path, log or (lambda m: None))


def test_settings_validation():
    s = CaptureSettings.from_dict({"fps": 120, "codec": "prores", "angles": ["killer_pov"]})
    assert (s.fps, s.codec, s.angles) == (120, "prores", ("killer_pov",))
    for bad, message in [({"codec": "avi"}, "codec"), ({"hud": "minimal"}, "hud"), ({"fps": 50}, "fps"),
                         ({"angles": []}, "empty"), ({"width": 1921}, "even"), ({"volum": 1}, "volum")]:
        with pytest.raises(ValueError, match=message):
            CaptureSettings.from_dict(bad)
    drone = CaptureSettings.from_dict({"angles": ["killer_pov", "drone"]})  # recipe names are checked later
    with pytest.raises(ValueError, match="drone"):
        drone.validate(known_angles=["killer_pov", "orbit"])


def test_look_commands():
    s = CaptureSettings(hud="none", viewmodel=True, crosshair=False)
    assert look_commands(s, first_person=True) == ["cl_drawhud 0", "r_drawviewmodel 1", "crosshair 0"]
    assert "r_drawviewmodel 0" in look_commands(s, first_person=False)
    killfeed = look_commands(CaptureSettings(hud="killfeed", crosshair=True), first_person=True)
    assert killfeed[:2] == ["cl_drawhud 1", "cl_draw_only_deathnotices 1"] and "crosshair 1" in killfeed


def test_plan_has_every_angle_with_names_and_cameras(tmp_path):
    _, h, takes = _plan(tmp_path, CaptureSettings(angles=("killer_pov", "victim_pov", "chase", "tactical_2d")))
    assert [t.angle for t in takes] == ["killer_pov", "victim_pov_k1", "victim_pov_k2", "chase", "tactical_2d"]
    assert takes[0].file == tmp_path / h.id / f"{h.id}_killer_pov.mp4"
    assert takes[0].commands[:2] == ["spec_mode 1", "spec_player 3"]
    assert takes[1].commands[:2] == ["spec_mode 1", "spec_player 7"]
    assert takes[3].commands[:2] == [f"spec_mode {SPEC_CHASE}", "spec_player 3"]
    assert takes[3].camera["spec_mode"] == SPEC_CHASE and takes[1].camera["target"]["name"] == "C1"
    assert takes[4].commands == [] and not takes[4].in_game
    assert all('"' not in c for t in takes for c in t.commands)  # mirv_cmd entries cannot contain quotes


def test_plan_skips_players_without_a_slot(tmp_path):
    messages = []
    match = _match()
    h = detect(match)[0]
    _, _, takes = _plan(tmp_path, slots={h.start_tick: {"t1": 3, "c1": 7}}, log=messages.append)
    assert "victim_pov_k2" not in [t.angle for t in takes]
    assert any("C2" in m for m in messages)


def test_plan_free_cameras(tmp_path):
    match = _match()
    h = detect(match)[0]
    pose = Pose(1, 2, 3, 10, 20, 70)
    placed = {h.id: {
        "overhead": [Shot("overhead", "overhead", [Key(h.start_tick, pose), Key(h.end_tick, pose)], h.start_tick,
                          h.end_tick, info={"keys": 2})],
        "orbit": [Shot("orbit_k1", "orbit", [Key(900, pose)], 900, 1100, slow_motion=4, aligned=False),
                  Failed("orbit_k2", ["orbit: no clear circle"])],
    }}
    settings = CaptureSettings(angles=("overhead", "orbit"), crosshair=True)
    takes = plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, settings, tmp_path, lambda m: None, shots=placed)
    assert [t.angle for t in takes] == ["overhead", "orbit_k1", "orbit_k2"]
    overhead, orbit, failed = takes
    assert overhead.commands[:2] == ["spec_mode 1", "spec_player 3"]  # audio follows the player
    assert "crosshair 0" in overhead.commands and "r_drawviewmodel 0" in overhead.commands
    assert overhead.camera["type"] == "free" and overhead.camera["keys"][0][1:4] == [1, 2, 3]
    assert (orbit.start_tick, orbit.end_tick, orbit.slow_motion) == (900, 1100, 4) and not orbit.camera["aligned"]
    assert failed.skip_reason == "orbit: no clear circle" and failed.keys is None


def test_free_camera_clip_is_redone_only_when_its_path_changes(tmp_path):
    match = _match()
    h = detect(match)[0]
    settings = CaptureSettings(angles=("overhead",))

    def plan(pose, info):
        shot = Shot("overhead", "overhead", [Key(h.start_tick, pose)], h.start_tick, h.end_tick, info=info)
        return plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, settings, tmp_path, lambda m: None,
                          shots={h.id: {"overhead": [shot]}})

    takes = plan(Pose(1, 2, 3, 10, 20, 70), {"score": 1.0})
    takes[0].file.parent.mkdir(parents=True)
    takes[0].file.write_bytes(b"x")
    Record(match, h, 1, settings, tmp_path / h.id).update(takes[0], status="done", frames=1)
    assert pending(match, plan(Pose(1, 2, 3, 10, 20, 70), {"score": 2.0, "note": "new"}), settings, tmp_path) == []
    moved = plan(Pose(9, 2, 3, 10, 20, 70), {"score": 1.0})
    assert pending(match, moved, settings, tmp_path) == moved


def test_plan_records_a_fallback_once_under_its_own_name(tmp_path):
    match = _match()
    h = detect(match)[0]
    pose = Pose(1, 2, 3, 10, 20, 70)

    def wide(instead_of=None):
        info = {"fallback_because": ["overhead: blocked"]} if instead_of else {}
        return Shot("wide", "wide", [Key(h.start_tick, pose)], h.start_tick, h.end_tick, info=info,
                    instead_of=instead_of)

    placed = {h.id: {"overhead": [wide(instead_of="overhead")], "wide": [wide()]}}

    def plan(angles):
        takes = plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, CaptureSettings(angles=angles), tmp_path,
                           lambda m: None, shots=placed)
        return [(t.angle, bool(t.skip_reason)) for t in takes]

    # wide is also asked for: overhead is marked as replaced, the wide shot is recorded once
    assert plan(("overhead", "wide")) == [("overhead", True), ("wide", False)]
    # wide is not asked for: the fallback is still recorded, as wide
    assert plan(("overhead",)) == [("overhead", True), ("wide", False)]


def test_plan_uses_the_codec_container(tmp_path):
    _, _, takes = _plan(tmp_path, CaptureSettings(codec="prores", angles=("killer_pov",)))
    assert [t.file.suffix for t in takes] == [".mov"]


def test_resume_skips_done_clips_with_the_same_settings(tmp_path):
    settings = CaptureSettings(angles=("killer_pov", "victim_pov", "chase", "tactical_2d"))
    match, h, takes = _plan(tmp_path, settings)
    record = Record(match, h, 1, settings, tmp_path / h.id)
    takes[0].file.parent.mkdir(parents=True)
    takes[0].file.write_bytes(b"x")
    record.update(takes[0], status="done", frames=1)
    record.update(takes[1], status="failed", error="boom")
    saved = json.loads((tmp_path / h.id / "highlight.json").read_text(encoding="utf-8"))
    assert saved["schema"] == "cs2hd.capture/1" and saved["highlight"]["id"] == h.id
    assert saved["angles"]["killer_pov"]["camera"]["slot"] == 3

    assert takes[0] not in pending(match, takes, settings, tmp_path)
    assert takes[1] in pending(match, takes, settings, tmp_path)  # failed -> retried
    other = dataclasses.replace(settings, fps=120)
    _, _, takes120 = _plan(tmp_path, other)
    assert takes120[0] in pending(match, takes120, other, tmp_path)  # different fps -> redo
    takes[0].file.unlink()
    assert takes[0] in pending(match, takes, settings, tmp_path)  # file gone -> redo


def test_timecode():
    assert timecode(190 * 64, 64, 60) == "00:03:10:00"
    assert timecode(190 * 64 + 32, 64, 60) == "00:03:10:30"
    assert timecode(3600 * 64, 64, 120) == "01:00:00:000"


def test_presets():
    for name in ("h264", "h265"):
        assert "-bf 0" in CODECS[name].video_args  # frame-exact cutting needs no B-frames
    assert hlae_preset(CODECS["h264"]).endswith("{QUOTE}{AFX_STREAM_PATH}\\\\video.mp4{QUOTE}")


def test_launch_command(tmp_path):
    hlae = tmp_path / "HLAE.exe"
    (tmp_path / "x64").mkdir()
    (tmp_path / "x64" / "AfxHookSource2.dll").write_bytes(b"")
    cmd = launch_command(hlae, Path("cs2.exe"), "-insecure -novid", {"SteamAppId": "730"})
    assert cmd[1:5] == ["-noGui", "-noConfig", "-autoStart", "-customLoader"]
    assert cmd[cmd.index("-cmdLine") + 1] == "-insecure -novid"
    assert cmd[-2:] == ["-addEnv", "SteamAppId=730"]


def test_marker_pattern_matches_only_the_echo_line():
    pattern = re.compile(marker_pattern("CS2HD_TAKE_1"))
    assert pattern.search("noise\nCS2HD_TAKE_1\r\nmore")
    assert not pattern.search('>>> mirv_cmd addAtTick 5 "echo CS2HD_TAKE_1"')
    assert not pattern.search("CS2HD_TAKE_12")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not on PATH")
@pytest.mark.parametrize("codec", ["h264", "prores"])
def test_finish_clip_cuts_to_exact_frames_with_audio_and_timecode(tmp_path, codec):
    c = CODECS[codec]
    raw = tmp_path / f"video{c.extension}"
    wav = tmp_path / "audio.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60", "-frames:v", "70",
                    *c.video_args.split(), str(raw)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.9", str(wav)], check=True)
    out = tmp_path / f"clip{c.extension}"
    finish_clip("ffmpeg", raw, wav, out, c, 60, "00:03:10:00")
    assert count_frames("ffprobe", out) == 60
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_tags=timecode",
                                       "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    kinds = [s["codec_type"] for s in probe["streams"]]
    assert "audio" in kinds and any(s.get("tags", {}).get("timecode") == "00:03:10:00" for s in probe["streams"])
    assert not list(tmp_path.glob("*.part*"))
