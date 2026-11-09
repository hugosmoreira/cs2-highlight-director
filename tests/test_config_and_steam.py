"""Config loading, the VDF reader and demo discovery."""

from pathlib import Path

import pytest

from cs2hd.config import ConfigError, load_config
from cs2hd.steam import find_demos, logged_in_steamid, steam_libraries
from cs2hd.vdf import parse_vdf

LIBRARY_FOLDERS = r'''
"libraryfolders"
{
	"0"
	{
		"path"		"C:\\Program Files (x86)\\Steam"
		"apps" { "730" "76055536788" }
	}
	// a second library
	"1"
	{
		"path"		"D:\\Games\\SteamLibrary"
		"label"		""
	}
}
'''

LOGIN_USERS = '''
"users"
{
	"76561190000000001" { "PersonaName" "old" "MostRecent" "0" }
	"76561190000000002" { "PersonaName" "me" "MostRecent" "1" }
}
'''


def test_parse_vdf():
    data = parse_vdf(LIBRARY_FOLDERS)
    assert data["libraryfolders"]["0"]["path"] == r"C:\Program Files (x86)\Steam"
    assert data["libraryfolders"]["0"]["apps"] == {"730": "76055536788"}
    assert data["libraryfolders"]["1"]["label"] == ""


def test_steam_libraries_and_login(tmp_path):
    (tmp_path / "steamapps").mkdir()
    (tmp_path / "steamapps" / "libraryfolders.vdf").write_text(LIBRARY_FOLDERS)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "loginusers.vdf").write_text(LOGIN_USERS)
    assert steam_libraries(tmp_path)[1:] == [Path(r"C:\Program Files (x86)\Steam"), Path(r"D:\Games\SteamLibrary")]
    assert logged_in_steamid(tmp_path) == ("76561190000000002", "me")


def test_find_demos_newest_first(tmp_path):
    import os

    for i, name in enumerate(["a.dem", "b.dem", "c.txt"]):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (1000 + i, 1000 + i))
    assert [d.path.name for d in find_demos([tmp_path, tmp_path])] == ["b.dem", "a.dem"]


def test_load_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('steamid64 = "76561198000000000"\n[highlights]\npre_seconds = 4\n[dev]\ntest_demo = "x.dem"\n')
    config = load_config(cfg)
    assert config.steamid64 == "76561198000000000"
    assert config.highlights.pre_seconds == 4
    assert config.test_demo == Path("x.dem")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('steamid64 = "12345"', "17 digits"),
        ("[highlights]\nmerge_gap = 3", "merge_gap"),
        ("steamid64 = ", "c.toml"),
    ],
)
def test_bad_config_is_reported(tmp_path, text, message):
    cfg = tmp_path / "c.toml"
    cfg.write_text(text)
    with pytest.raises(ConfigError, match=message):
        load_config(cfg)


def test_example_config_is_valid():
    example = Path(__file__).parents[1] / "config.example.toml"
    config = load_config(example)
    assert config.steamid64 is None and config.test_demo is None
