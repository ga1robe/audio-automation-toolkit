import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import audio_toolkit


def test_demucs_retries_all_chunks_after_oom_and_combines_each_stem(tmp_path):
    chunk_requests = []

    class FakeSegment:
        @classmethod
        def from_file(cls, _audio_path, start_second, duration):
            chunk_requests.append((start_second, duration))
            return cls(1000 if start_second == 0 else 500 if start_second == 1 else 0)

        def __init__(self, duration_ms):
            self.duration_ms = duration_ms

        def __len__(self):
            return self.duration_ms

        def export(self, path, format):
            assert format == "wav"
            Path(path).touch()

    stem_names = ("vocals", "drums", "bass", "other")
    expected_frames = {
        stem_name: [bytes([index, 0, index, 0]) for index in (1, 2)]
        for stem_name in stem_names
    }
    models_used = []

    def fake_demucs(cmd, check, timeout):
        assert check is True
        assert timeout == audio_toolkit.DEMUCS_CHUNK_TIMEOUT_SECONDS
        chunk_path = Path(cmd[-1])
        chunk_index = int(chunk_path.stem.rsplit("_", 1)[1])
        model = cmd[cmd.index("-n") + 1]
        models_used.append(model)
        if model == "htdemucs_6s" and chunk_index == 1:
            raise audio_toolkit.subprocess.CalledProcessError(137, cmd)

        output_dir = Path(cmd[cmd.index("-o") + 1]) / model / chunk_path.stem
        output_dir.mkdir(parents=True)
        for stem_name, chunk_frames in expected_frames.items():
            with wave.open(str(output_dir / f"{stem_name}.wav"), "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(44100)
                output.writeframes(chunk_frames[chunk_index])

    source_path = tmp_path / "long_mix.mp3"
    stems_dir = tmp_path / "stems"
    with (
        patch.dict(sys.modules, {"pydub": SimpleNamespace(AudioSegment=FakeSegment)}),
        patch.object(audio_toolkit, "DEMUCS_CHUNK_DURATION_MS", 1000),
        patch.object(audio_toolkit.subprocess, "run", side_effect=fake_demucs) as run,
    ):
        result = audio_toolkit.run_demucs_with_fallback(source_path, stems_dir, 6)

    assert result == 4
    assert run.call_count == 4
    assert models_used == ["htdemucs_6s", "htdemucs_6s", "htdemucs", "htdemucs"]
    assert chunk_requests == [(0.0, 1.0), (1.0, 1.0)]
    for stem_name, chunk_frames in expected_frames.items():
        combined_path = stems_dir / "long_mix" / f"{stem_name}.wav"
        with wave.open(str(combined_path), "rb") as combined:
            assert combined.getnframes() == len(chunk_frames)
            assert combined.readframes(combined.getnframes()) == b"".join(chunk_frames)


def test_pipeline_runs_analysis_after_demucs_stems_are_ready(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()

    def fake_demucs(_audio_path, stems_dir, _stems_count, _debug_steps):
        track_stems_dir = stems_dir / "mix"
        track_stems_dir.mkdir(parents=True)
        (track_stems_dir / "vocals.wav").touch()
        (track_stems_dir / "drums.wav").touch()
        return 4

    def fake_run(cmd, check):
        assert check is True
        if Path(cmd[1]).name == "analysis.py":
            analysis_path = Path(cmd[cmd.index("--output") + 1])
            analysis_path.write_text('{"tempo": 120}', encoding="utf-8")

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(audio_toolkit, "run_demucs_with_fallback", side_effect=fake_demucs),
        patch.object(audio_toolkit.subprocess, "run", side_effect=fake_run) as run,
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="base",
            skip_asr=True,
        )

    assert run.call_count == 2
    assert manifest["results"][0]["analysis"]["tempo"] == 120
    assert set(manifest["results"][0]["stems"]) == {"vocals", "drums"}
    track_manifest = manifest["results"][0]
    assert track_manifest["source_file"] == "mix.wav"
    assert track_manifest["checksum"] == (
        "e3b0c44298fc1c149afbf4c8996fb924"
        "27ae41e4649b934ca495991b7852b855"
    )
    assert track_manifest["duration_seconds"] == 1.0
    assert track_manifest["sample_rate"] == 44100
    assert track_manifest["channels"] == 2
    assert track_manifest["analysis"]["bpm"] == 120
    assert track_manifest["analysis"]["key"] is None
    assert track_manifest["models"]["demucs"]["model"] == "htdemucs"
    assert track_manifest["status"] == "success"
    assert set(track_manifest["outputs"]["stems"]) == {
        "stems/vocals.wav",
        "stems/drums.wav",
    }
    assert track_manifest["outputs"]["midi"]
    assert track_manifest["processing_time_seconds"] >= 0
    assert set(track_manifest["stages"]) == {
        "demucs", "analysis", "midi", "asr", "spectrogram"
    }
    assert all(
        stage["elapsed_time_seconds"] >= 0
        for stage in track_manifest["stages"].values()
    )
    assert track_manifest["stages"]["demucs"]["status"] == "success"
    assert track_manifest["stages"]["analysis"]["status"] == "success"
    assert track_manifest["stages"]["midi"]["status"] == "success"
    assert track_manifest["stages"]["asr"]["status"] == "skipped"
    assert track_manifest["stages"]["spectrogram"]["status"] == "skipped"


def test_pipeline_reuses_existing_stems_when_demucs_is_skipped(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()
    stems_dir = output_dir / "mix" / "stems"
    stems_dir.mkdir(parents=True)
    for stem_name in audio_toolkit.DEMUCS_STEM_NAMES[6]:
        (stems_dir / stem_name).write_bytes(b"existing stem")

    def fake_run(cmd, check):
        assert check is True
        if Path(cmd[1]).name == "analysis.py":
            analysis_path = Path(cmd[cmd.index("--output") + 1])
            analysis_path.write_text('{"tempo": 120}', encoding="utf-8")

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(audio_toolkit, "run_demucs_with_fallback") as run_demucs,
        patch.object(audio_toolkit.subprocess, "run", side_effect=fake_run) as run,
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="base",
            skip_asr=True,
            skip_demucs=True,
        )

    run_demucs.assert_not_called()
    assert run.call_count == 3
    assert all(
        "--novelty-output" not in call.args[0]
        for call in run.call_args_list
    )
    track_manifest = manifest["results"][0]
    assert set(track_manifest["stems"]) == {
        "vocals", "drums", "bass", "other", "guitar", "piano"
    }
    assert track_manifest["analysis"]["tempo"] == 120
    assert track_manifest["models"]["demucs"]["model"] is None
    skipped_basic_pitch = {
        entry["message"]
        for entry in track_manifest["logs"]
        if entry["level"] == "info"
    }
    assert (
        "Basic Pitch MIDI skipped for vocals.wav: pipeline stage 'base' "
        "does not include Basic Pitch."
    ) in skipped_basic_pitch
    assert (
        "Basic Pitch MIDI skipped for guitar.wav: pipeline stage 'base' "
        "does not include Basic Pitch."
    ) in skipped_basic_pitch


def test_pipeline_can_generate_stems_without_running_later_stages(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()

    def fake_demucs(_audio_path, stems_dir, _stems_count, _debug_steps):
        track_stems_dir = stems_dir / "mix"
        track_stems_dir.mkdir(parents=True)
        (track_stems_dir / "vocals.wav").touch()
        (track_stems_dir / "drums.wav").touch()
        return 4

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(
            audio_toolkit, "run_demucs_with_fallback", side_effect=fake_demucs
        ) as run_demucs,
        patch.object(audio_toolkit.subprocess, "run") as run,
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="full",
            only_demucs=True,
        )

    run_demucs.assert_called_once()
    run.assert_not_called()
    track_manifest = manifest["results"][0]
    assert manifest["pipeline_stage"] == "demucs"
    assert track_manifest["status"] == "success"
    assert set(track_manifest["stems"]) == {"vocals", "drums"}
    assert set(track_manifest["outputs"]["stems"]) == {
        "stems/vocals.wav",
        "stems/drums.wav",
    }
    assert track_manifest["midi"] == {}
    assert track_manifest["models"]["basic_pitch"]["model"] is None
    assert track_manifest["models"]["whisper"]["model"] is None
    assert track_manifest["stages"]["demucs"]["status"] == "success"
    assert track_manifest["stages"]["analysis"]["status"] == "skipped"
    assert track_manifest["stages"]["midi"]["status"] == "skipped"
    assert track_manifest["stages"]["asr"]["status"] == "skipped"
    assert track_manifest["stages"]["spectrogram"]["status"] == "skipped"


def test_pipeline_reports_demucs_failure_without_marking_it_successful(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(
            audio_toolkit,
            "run_demucs_with_fallback",
            side_effect=RuntimeError("Demucs exhausted its retries"),
        ),
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir, output_dir, only_demucs=True
        )

    track_manifest = manifest["results"][0]
    assert manifest["status"] == "failed"
    assert track_manifest["status"] == "failed"
    assert track_manifest["stages"]["demucs"]["status"] == "failed"
    assert track_manifest["stages"]["demucs"]["elapsed_time_seconds"] >= 0
    assert track_manifest["stages"]["analysis"]["status"] == "skipped"


def test_run_command_writes_manifest_to_requested_path(tmp_path, monkeypatch):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    json_out = tmp_path / "reports" / "manifest.json"
    manifest = {"status": "ok"}
    calls = {}

    monkeypatch.setattr(audio_toolkit, "ensure_venv_interpreters", lambda **kwargs: None)
    monkeypatch.setattr(
        audio_toolkit,
        "run_process_pipeline",
        lambda **kwargs: calls.update(kwargs) or manifest,
    )

    result = CliRunner().invoke(
        audio_toolkit.app,
        [
            str(input_dir),
            str(output_dir),
            "--no-asr",
            "--spectrogram",
            "--json-out",
            str(json_out),
        ],
    )

    assert result.exit_code == 0, result.output
    assert json_out.read_text(encoding="utf-8") == '{\n  "status": "ok"\n}'
    assert calls["input_dir"] == input_dir
    assert calls["skip_asr"] is True
    assert calls["spectro_bool"] is True


def test_only_demucs_and_skip_demucs_are_mutually_exclusive():
    result = CliRunner().invoke(
        audio_toolkit.app,
        ["input", "output", "--skip-demucs", "--only-demucs"],
    )

    assert result.exit_code == 2


def test_pipeline_records_analysis_failure_in_manifest(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()

    def fake_demucs(_audio_path, stems_dir, _stems_count, _debug_steps):
        track_stems_dir = stems_dir / "mix"
        track_stems_dir.mkdir(parents=True)
        (track_stems_dir / "other.wav").touch()
        return 4

    def fail_analysis(cmd, check):
        assert check is True
        raise audio_toolkit.subprocess.CalledProcessError(1, cmd)

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(audio_toolkit, "run_demucs_with_fallback", side_effect=fake_demucs),
        patch.object(audio_toolkit.subprocess, "run", side_effect=fail_analysis),
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="base",
            skip_asr=True,
        )

    track_manifest = manifest["results"][0]
    assert manifest["status"] == "failed"
    assert track_manifest["status"] == "failed"
    assert track_manifest["warnings"] == [
        "Audio analysis failed with exit code 1"
    ]
    assert track_manifest["stages"]["analysis"]["status"] == "failed"
    assert track_manifest["stages"]["analysis"]["elapsed_time_seconds"] >= 0
    assert track_manifest["logs"][-1]["level"] == "info"
    assert "failed" in track_manifest["logs"][-1]["message"]


def test_pipeline_continues_when_spectrogram_is_killed(tmp_path, capsys):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()

    def fake_demucs(_audio_path, stems_dir, _stems_count, _debug_steps):
        track_stems_dir = stems_dir / "mix"
        track_stems_dir.mkdir(parents=True)
        (track_stems_dir / "other.wav").touch()
        return 4

    def fake_run(cmd, check):
        assert check is True
        if Path(cmd[1]).name == "analysis.py":
            analysis_path = Path(cmd[cmd.index("--output") + 1])
            analysis_path.write_text('{"tempo": 120}', encoding="utf-8")
        elif Path(cmd[1]).name == "spectrogram.py":
            output_path = Path(cmd[cmd.index("--output") + 1])
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"partial image")
            raise audio_toolkit.subprocess.CalledProcessError(-9, cmd)

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 1.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(audio_toolkit, "run_demucs_with_fallback", side_effect=fake_demucs),
        patch.object(audio_toolkit.subprocess, "run", side_effect=fake_run),
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="base",
            spectro_bool=True,
            skip_asr=True,
        )

    track_manifest = manifest["results"][0]
    spectrogram_path = output_dir / "mix" / "spectrograms" / "spectrogram.other.png"
    assert track_manifest["analysis"]["tempo"] == 120
    assert track_manifest["stems"]["other"]
    assert track_manifest["spectrograms"] == {}
    assert track_manifest["status"] == "failed"
    assert manifest["status"] == "failed"
    assert track_manifest["stages"]["spectrogram"]["status"] == "failed"
    assert track_manifest["stages"]["spectrogram"]["elapsed_time_seconds"] >= 0
    assert track_manifest["warnings"] == [
        "Spectrogram generation failed for other.wav (exit code -9)"
    ]
    assert not spectrogram_path.exists()
    assert "skipping it" in capsys.readouterr().err


def test_normalize_asr_language_supports_us_alias():
    assert audio_toolkit.normalize_asr_language("us") == "en"
    assert audio_toolkit.normalize_asr_language("en-US") == "en"
    assert audio_toolkit.normalize_asr_language("pl") == "pl"


def test_normalize_asr_language_supports_automatic_detection():
    assert audio_toolkit.normalize_asr_language("None") is None
    assert audio_toolkit.normalize_asr_language("auto") is None


def test_full_stage_records_structural_change_timestamps(tmp_path):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mix.wav").touch()
    stems_dir = output_dir / "mix" / "stems"
    stems_dir.mkdir(parents=True)
    (stems_dir / "other.wav").touch()
    expected_changes = {
        "method": "librosa.onset.onset_strength",
        "sample_rate": 22050,
        "hop_length": 512,
        "changes": [{"timestamp_seconds": 18.75, "novelty_score": 0.42}],
    }

    def fake_run(cmd, check):
        assert check is True
        if Path(cmd[1]).name == "analysis.py":
            analysis_path = Path(cmd[cmd.index("--output") + 1])
            analysis_path.write_text('{"tempo": 120}', encoding="utf-8")
            novelty_path = Path(cmd[cmd.index("--novelty-output") + 1])
            novelty_path.write_text(
                json.dumps(expected_changes),
                encoding="utf-8",
            )

    with (
        patch.object(
            audio_toolkit,
            "get_audio_metadata",
            return_value={
                "duration_seconds": 30.0,
                "sample_rate": 44100,
                "channels": 2,
            },
        ),
        patch.object(
            audio_toolkit,
            "get_existing_demucs_stems",
            return_value=stems_dir,
        ),
        patch.object(
            audio_toolkit,
            "run_basic_pitch_with_chunking",
            return_value=tmp_path / "other.mid",
        ),
        patch.object(audio_toolkit.subprocess, "run", side_effect=fake_run),
    ):
        manifest = audio_toolkit.run_process_pipeline(
            input_dir,
            output_dir,
            stage="full",
            skip_asr=True,
            skip_demucs=True,
        )

    track_manifest = manifest["results"][0]
    assert track_manifest["structural_changes"] == expected_changes
    assert track_manifest["structural_changes_file"] == "structural_changes.json"
    assert track_manifest["status"] == "success"
