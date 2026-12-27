"""Model downloader CLI: argument handling, never the network (both downloaders are mocked)."""

import download_models
import pytest


@pytest.fixture
def downloads(monkeypatch):
    """Replace both downloaders; the dict records what the script asked them to fetch."""
    calls = {"hf": [], "rapidocr": []}
    monkeypatch.setattr(download_models, "snapshot_download", lambda **kw: calls["hf"].append(kw))
    monkeypatch.setattr(download_models, "download_models", lambda path, **kw: calls["rapidocr"].append((path, kw)))
    return calls


def test_help_exits_zero_prints_usage_and_downloads_nothing(downloads, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        download_models.main(["--help"])
    assert exc.value.code == 0
    assert "usage:" in capsys.readouterr().out
    assert downloads == {"hf": [], "rapidocr": []}
    assert list(tmp_path.iterdir()) == []  # no directory named "--help"


def test_short_help_flag_behaves_like_help(downloads, capsys):
    with pytest.raises(SystemExit) as exc:
        download_models.main(["-h"])
    assert exc.value.code == 0
    assert "output_dir" in capsys.readouterr().out
    assert downloads == {"hf": [], "rapidocr": []}


def test_missing_directory_is_a_usage_error(downloads, capsys):
    with pytest.raises(SystemExit) as exc:
        download_models.main([])
    assert exc.value.code == 2
    assert "output_dir" in capsys.readouterr().err
    assert downloads == {"hf": [], "rapidocr": []}


@pytest.mark.parametrize("argv", [["--bogus"], ["--bogus", "models"], ["models", "--bogus"], ["models", "extra"]])
def test_unknown_option_or_extra_argument_is_rejected(downloads, tmp_path, monkeypatch, argv):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        download_models.main(argv)
    assert exc.value.code == 2
    assert downloads == {"hf": [], "rapidocr": []}
    assert list(tmp_path.iterdir()) == []


def test_valid_directory_is_created_and_reaches_every_download(downloads, tmp_path):
    out = tmp_path / "nested" / "models"
    download_models.main([str(out)])
    assert out.is_dir()
    assert [c["repo_id"] for c in downloads["hf"]] == list(download_models.PINNED_HF_MODELS)
    for call in downloads["hf"]:
        assert call["revision"] == download_models.PINNED_HF_MODELS[call["repo_id"]]
        assert call["local_dir"] == out / call["repo_id"].replace("/", "--")
    assert downloads["rapidocr"] == [
        (
            out,
            {
                "with_layout": False,
                "with_tableformer": False,
                "with_code_formula": False,
                "with_picture_classifier": False,
                "with_rapidocr": True,
            },
        )
    ]
