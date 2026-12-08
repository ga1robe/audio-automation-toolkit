#!/usr/bin/env python3
"""
Audio Automation Toolkit - Unified CLI
Zarządza potokiem przetwarzania: Separacja -> Analiza -> Konwersja MIDI / ASR -> JSON Output
"""

import hashlib
import json
import os
import re
import shlex
import signal
import sys
import shutil
import subprocess
import tempfile
import time
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, List, Optional

import typer

# Definicje ścieżek środowisk wirtualnych wewnątrz kontenera
PROJECT_DIR = Path(__file__).resolve().parent.parent
DEMUCS_CHUNK_DURATION_MS = 5 * 60 * 1000
DEMUCS_CHUNK_TIMEOUT_SECONDS = int(
    os.environ.get("DEMUCS_CHUNK_TIMEOUT_SECONDS", "900")
)
HEURISTICS_MAX_STEM_SIZE_BYTES = 200 * 1024 * 1024
HEURISTICS_CHUNK_DURATION_MS = 5 * 60 * 1000
BASIC_PITCH_MAX_STEM_SIZE_BYTES = 200 * 1024 * 1024
BASIC_PITCH_CHUNK_DURATION_MS = 5 * 60 * 1000
SPECTROGRAM_MAX_STEM_SIZE_BYTES = 200 * 1024 * 1024
SPECTROGRAM_CHUNK_DURATION_MS = 5 * 60 * 1000
DEMUCS_STEM_NAMES = {
    4: {"vocals.wav", "drums.wav", "bass.wav", "other.wav"},
    6: {"vocals.wav", "drums.wav", "bass.wav", "other.wav", "guitar.wav", "piano.wav"},
}
REQUIREMENTS_DIR = PROJECT_DIR / "requirements"

VENV_BASE = Path(
    os.environ.get("VENV_BASE", "/opt/venv311-base")
) / "bin/python3.11"

VENV_TF = Path(
    os.environ.get("VENV_TF", "/opt/venv311-tf")
) / "bin/python3.11"

VENV_ASR = Path(
    os.environ.get("VENV_ASR", "/opt/venv311-asr")
) / "bin/python3.11"

def ensure_venv_interpreters(stage: str = "full", skip_asr: bool = False) -> None:
    required = {
        "base": (VENV_BASE,),
        "tf": (VENV_TF,),
        "asr": (VENV_ASR,),
        "full": (VENV_BASE, VENV_TF, VENV_ASR),
    }

    interpreters = required.get(stage, required["full"])
    if skip_asr:
        interpreters = tuple(python for python in interpreters if python != VENV_ASR)

    for venv_python in interpreters:
        if not venv_python.is_file():
            raise RuntimeError(
                f"Nie znaleziono interpretera środowiska wirtualnego: {venv_python}"
            )


def log_command(stage: str, cmd: list[str], debug_stages: set[str] | None = None) -> None:
    if debug_stages is None or stage not in debug_stages:
        return
    quoted_cmd = " ".join(shlex.quote(str(part)) for part in cmd)
    print(f"[audio-toolkit][{stage}] running: {quoted_cmd}", flush=True)


@contextmanager
def timed_stage(stage_record: dict[str, str | float]) -> Generator[None, None, None]:
    stage_record.pop("reason", None)
    if stage_record["status"] != "failed":
        stage_record["status"] = "running"
    started_at = time.perf_counter()
    try:
        yield
    except Exception:
        stage_record["status"] = "failed"
        raise
    else:
        if stage_record["status"] == "running":
            stage_record["status"] = "success"
    finally:
        stage_record["elapsed_time_seconds"] = round(
            float(stage_record["elapsed_time_seconds"])
            + max(0.0, time.perf_counter() - started_at),
            3,
        )


def skipped_stage(reason: str) -> dict[str, str | float]:
    return {
        "status": "skipped",
        "elapsed_time_seconds": 0.0,
        "reason": reason,
    }


def normalize_asr_language(language: str | None) -> str | None:
    if language is None:
        return None

    normalized = str(language).strip().lower().replace("_", "-")
    if not normalized or normalized in {"none", "auto"}:
        return None

    locale = normalized.split("-", 1)[0]
    aliases = {
        "us": "en",
        "usa": "en",
        "en": "en",
        "english": "en",
        "gb": "en",
        "uk": "en",
        "ca": "en",
        "au": "en",
    }
    return aliases.get(locale, normalized)


def sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as audio_file:
        for chunk in iter(lambda: audio_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_audio_metadata(file_path: Path) -> dict[str, float | int]:
    from pydub.utils import mediainfo_json

    media_info = mediainfo_json(str(file_path))
    audio_stream = next(
        stream for stream in media_info["streams"]
        if stream.get("codec_type") == "audio"
    )
    duration = audio_stream.get("duration") or media_info["format"].get("duration")
    if duration is None:
        raise ValueError(f"Audio duration is unavailable for {file_path}")

    return {
        "duration_seconds": float(duration),
        "sample_rate": int(audio_stream["sample_rate"]),
        "channels": int(audio_stream["channels"]),
    }


def get_pinned_package_version(requirements_file: Path, package_name: str) -> str | None:
    normalized_name = re.sub(r"[-_.]+", "-", package_name).lower()
    with requirements_file.open("r", encoding="utf-8") as requirements:
        for line in requirements:
            requirement = line.strip()
            if not requirement or requirement.startswith("#") or "==" not in requirement:
                continue
            name, version = requirement.split("==", 1)
            if re.sub(r"[-_.]+", "-", name).lower() == normalized_name:
                return version.strip()
    return None


def is_kernel_kill_exit(returncode: int) -> bool:
    return returncode in (-signal.SIGKILL, signal.SIGKILL, 137, -137) or abs(returncode) == signal.SIGKILL


def split_audio_into_chunks(
    audio_path: Path,
    chunks_dir: Path,
    chunk_duration_ms: int | None = None,
) -> list[Path]:
    from pydub import AudioSegment

    if chunk_duration_ms is None:
        chunk_duration_ms = DEMUCS_CHUNK_DURATION_MS
    if chunk_duration_ms <= 0:
        raise ValueError("Audio chunk duration must be greater than zero.")

    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunks = []
    start_ms = 0

    while True:
        segment = AudioSegment.from_file(
            str(audio_path),
            start_second=start_ms / 1000,
            duration=chunk_duration_ms / 1000,
        )
        segment_duration_ms = len(segment)
        if segment_duration_ms == 0:
            break

        chunk_path = chunks_dir / f"chunk_{len(chunks):06d}.wav"
        segment.export(chunk_path, format="wav")
        del segment
        chunks.append(chunk_path)

        if segment_duration_ms < chunk_duration_ms:
            break
        start_ms += chunk_duration_ms

    if not chunks:
        raise RuntimeError(f"Nie udało się odczytać audio z pliku: {audio_path}")

    return chunks


def merge_midi_chunks(
    midi_paths: list[Path],
    output_path: Path,
    chunk_duration_ms: int,
    tempo_bpm: float,
) -> None:
    import mido

    if not midi_paths:
        raise ValueError("At least one MIDI chunk is required.")
    if chunk_duration_ms <= 0 or tempo_bpm <= 0:
        raise ValueError("Chunk duration and tempo must be greater than zero.")

    source_midis = [mido.MidiFile(path) for path in midi_paths]
    ticks_per_beat = source_midis[0].ticks_per_beat
    track_count = len(source_midis[0].tracks)
    if track_count == 0:
        raise RuntimeError("Heuristics produced MIDI chunks with no tracks.")
    if any(
        midi.ticks_per_beat != ticks_per_beat
        or len(midi.tracks) != track_count
        for midi in source_midis
    ):
        raise RuntimeError("Heuristics produced incompatible MIDI chunks.")

    merged = mido.MidiFile(type=1, ticks_per_beat=ticks_per_beat)
    tempo_microseconds = int(round(60_000_000 / tempo_bpm))

    for track_index in range(track_count):
        events: list[tuple[int, int, int, object]] = []
        for chunk_index, midi in enumerate(source_midis):
            offset_ticks = round(
                mido.second2tick(
                    chunk_index * chunk_duration_ms / 1000,
                    ticks_per_beat,
                    tempo_microseconds,
                )
            )
            absolute_tick = 0
            for event_index, message in enumerate(midi.tracks[track_index]):
                absolute_tick += message.time
                if message.type != "end_of_track":
                    events.append(
                        (
                            absolute_tick + offset_ticks,
                            chunk_index,
                            event_index,
                            message,
                        )
                    )

        track = mido.MidiTrack()
        previous_tick = 0
        for absolute_tick, _, _, message in sorted(
            events, key=lambda event: event[:3]
        ):
            track.append(message.copy(time=absolute_tick - previous_tick))
            previous_tick = absolute_tick
        track.append(mido.MetaMessage("end_of_track", time=0))
        merged.tracks.append(track)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    merged.save(str(output_path))


def run_heuristics_with_chunking(
    heuristic_type: str,
    stem_file: Path,
    output_midi: Path,
    tempo_bpm: float,
    debug_steps: set[str] | None = None,
) -> None:
    if heuristic_type not in {"drums", "bass"}:
        raise ValueError(f"Unsupported heuristic type: {heuristic_type}")

    heuristic_script = PROJECT_DIR / "src/modules/heuristics.py"
    output_midi.parent.mkdir(parents=True, exist_ok=True)
    if stem_file.stat().st_size <= HEURISTICS_MAX_STEM_SIZE_BYTES:
        cmd = [
            str(VENV_BASE), str(heuristic_script),
            "--type", heuristic_type,
            "--input", str(stem_file),
            "--output", str(output_midi),
            "--tempo", str(tempo_bpm),
        ]
        log_command("base", cmd, debug_steps)
        subprocess.run(cmd, check=True)
        return

    with tempfile.TemporaryDirectory(
        prefix="heuristics_chunks_",
        dir=output_midi.parent,
    ) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        chunk_paths = split_audio_into_chunks(
            stem_file,
            temp_dir / "audio_chunks",
            chunk_duration_ms=HEURISTICS_CHUNK_DURATION_MS,
        )
        midi_chunk_paths = []
        for chunk_index, chunk_path in enumerate(chunk_paths):
            chunk_midi_path = temp_dir / "midi_chunks" / f"chunk_{chunk_index:06d}.mid"
            cmd = [
                str(VENV_BASE), str(heuristic_script),
                "--type", heuristic_type,
                "--input", str(chunk_path),
                "--output", str(chunk_midi_path),
                "--tempo", str(tempo_bpm),
            ]
            print(
                f"[audio-toolkit][base] Processing {heuristic_type} stem chunk "
                f"{chunk_index + 1}/{len(chunk_paths)}.",
                flush=True,
            )
            log_command("base", cmd, debug_steps)
            subprocess.run(cmd, check=True)
            midi_chunk_paths.append(chunk_midi_path)

        merged_midi_path = temp_dir / "merged.mid"
        merge_midi_chunks(
            midi_chunk_paths,
            merged_midi_path,
            chunk_duration_ms=HEURISTICS_CHUNK_DURATION_MS,
            tempo_bpm=tempo_bpm,
        )
        os.replace(merged_midi_path, output_midi)


def run_basic_pitch_with_chunking(
    stem_file: Path,
    output_midi: Path,
    debug_steps: set[str] | None = None,
) -> None:
    basic_pitch_script = PROJECT_DIR / "src/modules/conversion_basicpitch.py"
    output_midi.parent.mkdir(parents=True, exist_ok=True)
    if stem_file.stat().st_size <= BASIC_PITCH_MAX_STEM_SIZE_BYTES:
        cmd = [
            str(VENV_TF), str(basic_pitch_script),
            str(stem_file), str(output_midi),
        ]
        log_command("tf", cmd, debug_steps)
        subprocess.run(cmd, check=True)
        return

    with tempfile.TemporaryDirectory(
        prefix="basic_pitch_chunks_",
        dir=output_midi.parent,
    ) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        chunk_paths = split_audio_into_chunks(
            stem_file,
            temp_dir / "audio_chunks",
            chunk_duration_ms=BASIC_PITCH_CHUNK_DURATION_MS,
        )
        midi_chunk_paths = []
        for chunk_index, chunk_path in enumerate(chunk_paths):
            chunk_midi_path = (
                temp_dir / "midi_chunks" / f"chunk_{chunk_index:06d}.mid"
            )
            cmd = [
                str(VENV_TF), str(basic_pitch_script),
                str(chunk_path), str(chunk_midi_path),
            ]
            print(
                f"[audio-toolkit][tf] Processing Basic Pitch stem chunk "
                f"{chunk_index + 1}/{len(chunk_paths)}.",
                flush=True,
            )
            log_command("tf", cmd, debug_steps)
            subprocess.run(cmd, check=True)
            midi_chunk_paths.append(chunk_midi_path)

        merged_midi_path = temp_dir / "merged.mid"
        merge_midi_chunks(
            midi_chunk_paths,
            merged_midi_path,
            chunk_duration_ms=BASIC_PITCH_CHUNK_DURATION_MS,
            tempo_bpm=120.0,
        )
        os.replace(merged_midi_path, output_midi)


def combine_demucs_stems(
    chunk_stem_paths: list[Path],
    output_path: Path,
) -> None:
    with wave.open(str(chunk_stem_paths[0]), "rb") as first_chunk:
        first_params = first_chunk.getparams()
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with wave.open(str(output_path), "wb") as combined:
            combined.setparams(first_params)
            for chunk_stem_path in chunk_stem_paths:
                with wave.open(str(chunk_stem_path), "rb") as chunk:
                    params = chunk.getparams()
                    if (
                        params.nchannels != first_params.nchannels
                        or params.sampwidth != first_params.sampwidth
                        or params.framerate != first_params.framerate
                        or params.comptype != first_params.comptype
                        or params.compname != first_params.compname
                    ):
                        raise RuntimeError(
                            f"Incompatible audio format in Demucs stem: {chunk_stem_path}"
                        )

                    while frames := chunk.readframes(65536):
                        combined.writeframesraw(frames)


def get_existing_demucs_stems(stems_dir: Path) -> Path:
    stem_files = {
        path.name: path
        for path in stems_dir.glob("*.wav")
        if path.is_file()
    }
    stem_names = set(stem_files)

    for stems_count in (6, 4):
        if stem_names == DEMUCS_STEM_NAMES[stems_count]:
            empty_stems = [
                path.name for path in stem_files.values() if path.stat().st_size == 0
            ]
            if empty_stems:
                raise RuntimeError(
                    f"Cannot reuse empty stem files in {stems_dir}: "
                    f"{sorted(empty_stems)}"
                )
            return stems_dir

    raise RuntimeError(
        f"Cannot reuse stems in {stems_dir}: found {sorted(stem_names)}; "
        "expected the complete 4-stem or 6-stem Demucs set."
    )


def run_demucs_with_fallback(audio_path: Path, stems_dir: Path, stems_count: int, debug_steps: set[str] | None = None) -> int:
    if stems_count == 6:
        candidate_counts = [6, 4]
    elif stems_count == 4:
        candidate_counts = [4]
    else:
        raise ValueError(f"Unsupported Demucs stem count: {stems_count}")

    last_exc: subprocess.CalledProcessError | subprocess.TimeoutExpired | None = None
    stems_dir.mkdir(parents=True, exist_ok=True)
    track_name = audio_path.stem

    with tempfile.TemporaryDirectory(
        prefix="demucs_chunks_",
        dir=stems_dir,
    ) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        chunk_paths = split_audio_into_chunks(audio_path, temp_dir / "chunks")

        for attempt_stems in candidate_counts:
            active_model = "htdemucs_6s" if attempt_stems >= 6 else "htdemucs"
            attempt_dir = temp_dir / f"separated_{attempt_stems}stems"
            attempt_dir.mkdir(exist_ok=True)
            try:
                for chunk_index, chunk_path in enumerate(chunk_paths, start=1):
                    print(
                        f"[audio-toolkit][base] Separating chunk {chunk_index}/{len(chunk_paths)} "
                        f"using Demucs model '{active_model}' ({attempt_stems} stems).",
                        flush=True,
                    )
                    cmd = [
                        str(VENV_BASE), "-m", "demucs.separate",
                        "-n", active_model,
                        "-o", str(attempt_dir),
                        str(chunk_path),
                    ]
                    log_command("base", cmd, debug_steps)
                    subprocess.run(
                        cmd,
                        check=True,
                        timeout=DEMUCS_CHUNK_TIMEOUT_SECONDS,
                    )

                # Demucs tworzy strukturę: attempt_dir / model_name / chunk_stem / stem_files.wav
                chunk_output_dirs = [
                    attempt_dir / active_model / chunk_path.stem
                    for chunk_path in chunk_paths
                ]
                
                stem_names = sorted(
                    path.name for path in chunk_output_dirs[0].glob("*.wav")
                )
                expected_stems = DEMUCS_STEM_NAMES[attempt_stems]
                
                if set(stem_names) != expected_stems:
                    raise RuntimeError(
                        f"Demucs produced unexpected stems for {audio_path}: "
                        f"{stem_names}; expected {sorted(expected_stems)}"
                    )

                for chunk_output_dir in chunk_output_dirs[1:]:
                    actual_stem_names = {
                        path.name for path in chunk_output_dir.glob("*.wav")
                    }
                    if actual_stem_names != expected_stems:
                        raise RuntimeError(
                            "Demucs produced inconsistent stems between audio chunks: "
                            f"{chunk_output_dir}"
                        )

                assembled_dir = temp_dir / f"assembled_{attempt_stems}stems"
                assembled_dir.mkdir(exist_ok=True)
                
                for stem_name in stem_names:
                    combine_demucs_stems(
                        [
                            chunk_output_dir / stem_name
                            for chunk_output_dir in chunk_output_dirs
                        ],
                        assembled_dir / stem_name,
                    )

                final_stems_dir = stems_dir / track_name
                if final_stems_dir.exists():
                    shutil.rmtree(final_stems_dir)
                os.replace(assembled_dir, final_stems_dir)
                print(
                    f"[audio-toolkit][base] Assembled {len(stem_names)} stems from "
                    f"{len(chunk_paths)} chunks using Demucs: {final_stems_dir}",
                    flush=True,
                )
                return attempt_stems
                
            except subprocess.CalledProcessError as exc:
                last_exc = exc
                if not is_kernel_kill_exit(exc.returncode):
                    raise
                print(
                    f"[audio-toolkit][base] Demucs was killed (likely OOM) using {attempt_stems} stems. Retrying with fewer stems.",
                    file=sys.stderr,
                    flush=True,
                )
            except subprocess.TimeoutExpired as exc:
                last_exc = exc
                print(
                    f"[audio-toolkit][base] Demucs exceeded timeout using {attempt_stems} stems.",
                    file=sys.stderr,
                    flush=True,
                )

    raise RuntimeError(f"Demucs failed for {audio_path}: {last_exc}")

def run_spectrogram_with_chunking(
    stem_file: Path,
    output_spectro: Path,
    stage: str = "full",
    debug_steps: set[str] | None = None,
) -> None:
    """
    Generuje spektrogram dla stemu. Dla dużych plików dzieli na okna 5-minutowe:
    - dla stage == 'full' przelicza pełną oś czasu na wspólnym wykresie,
    - dla pozostałych etapów skleja kafelki PNG oszczędnie pamięciowo.
    """
    spectrogram_script = PROJECT_DIR / "src/modules/spectrogram.py"
    output_spectro.parent.mkdir(parents=True, exist_ok=True)

    if stem_file.stat().st_size <= SPECTROGRAM_MAX_STEM_SIZE_BYTES:
        cmd = [
            str(VENV_BASE),
            str(spectrogram_script),
            "--input",
            str(stem_file),
            "--output",
            str(output_spectro),
        ]
        log_command("base", cmd, debug_steps)
        subprocess.run(cmd, check=True)
        return

    try:
        metadata = get_audio_metadata(stem_file)
        total_duration_s = float(metadata["duration_seconds"])
    except Exception:
        total_duration_s = None

    chunk_duration_s = SPECTROGRAM_CHUNK_DURATION_MS / 1000.0
    chunk_specs: list[dict[str, float]] = []

    if total_duration_s is not None and total_duration_s > 0:
        start_s = 0.0
        while start_s < total_duration_s:
            dur_s = min(chunk_duration_s, total_duration_s - start_s)
            chunk_specs.append(
                {
                    "offset_seconds": round(start_s, 6),
                    "duration_seconds": round(dur_s, 6),
                }
            )
            start_s += chunk_duration_s
    else:
        # Fallback gdy metadata nie podaje czasu trwania: iterujemy po 300s aż do błędu pustego chunka
        start_s = 0.0
        while True:
            chunk_specs.append(
                {
                    "offset_seconds": round(start_s, 6),
                    "duration_seconds": round(chunk_duration_s, 6),
                }
            )
            start_s += chunk_duration_s
            if len(chunk_specs) > 200:
                break

    with tempfile.TemporaryDirectory(
        prefix="spectrogram_chunks_",
        dir=output_spectro.parent,
    ) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        merged_tmp = temp_dir / "merged_spectrogram.png"

        if stage == "full":
            specs_file = temp_dir / "chunk_specs.json"
            specs_file.write_text(
                json.dumps(chunk_specs, ensure_ascii=False), encoding="utf-8"
            )
            cmd = [
                str(VENV_BASE),
                str(spectrogram_script),
                "--input",
                str(stem_file),
                "--output",
                str(merged_tmp),
                "--combine-full-axis-from-chunks",
                str(specs_file),
            ]
            print(
                f"[audio-toolkit][base] Rendering combined full-axis spectrogram "
                f"from {len(chunk_specs)} chunks for {stem_file.name}.",
                flush=True,
            )
            log_command("base", cmd, debug_steps)
            subprocess.run(cmd, check=True)
            os.replace(merged_tmp, output_spectro)
            return

        tile_paths: list[Path] = []
        for idx, spec in enumerate(chunk_specs, start=1):
            tile_path = temp_dir / f"tile_{idx:06d}.png"
            cmd = [
                str(VENV_BASE),
                str(spectrogram_script),
                "--input",
                str(stem_file),
                "--output",
                str(tile_path),
                "--offset-seconds",
                str(spec["offset_seconds"]),
                "--duration-seconds",
                str(spec["duration_seconds"]),
                "--bare-panel",
            ]
            print(
                f"[audio-toolkit][base] Rendering spectrogram tile "
                f"{idx}/{len(chunk_specs)} for {stem_file.name}.",
                flush=True,
            )
            log_command("base", cmd, debug_steps)
            try:
                subprocess.run(cmd, check=True)
            except subprocess.CalledProcessError:
                if total_duration_s is None and idx > 1:
                    break
                raise
            tile_paths.append(tile_path)

        stitch_cmd = [
            str(VENV_BASE),
            str(spectrogram_script),
            "--input",
            str(stem_file),
            "--output",
            str(merged_tmp),
            "--stitch-tiles",
            *(str(p) for p in tile_paths),
        ]
        log_command("base", stitch_cmd, debug_steps)
        subprocess.run(stitch_cmd, check=True)
        os.replace(merged_tmp, output_spectro)

def run_process_pipeline(
    input_dir: Path,
    output_dir: Path,
    stems_count: int = 6,
    asr_language: str = "en",
    asr_model: str = "small",
    spectro_bool: bool = False,
    debug_steps: set[str] | None = None,
    stage: str = "full",
    skip_asr: bool = False,
    skip_demucs: bool = False,
    only_demucs: bool = False,
    only_spectro: bool = False,
    spectro_stem: str | None = None,
) -> dict:
    """Uruchamia potok przetwarzania audio dla wybranego etapu lub pełnej konfiguracji."""
    if skip_demucs and only_demucs:
        raise ValueError("skip_demucs and only_demucs cannot both be enabled.")
    if only_demucs and only_spectro:
        raise ValueError("--only-demucs and --only-spectro cannot both be enabled.")
    if spectro_stem and not only_spectro:
        raise ValueError("A spectrogram stem can only be specified with --only-spectro.")
    if only_spectro and spectro_stem:
        spectro_stem = Path(spectro_stem).stem.lower().removeprefix("spectrogram.")

    pipeline_started_at = time.perf_counter()
    input_dir = input_dir.resolve()
    output_dir = output_dir.resolve()
    
    """
    audio_files = [
        p for p in input_dir.iterdir() 
        if p.is_file() and p.suffix.lower() in [".wav", ".mp3", ".flac", ".m4a", ".ogg"]
    ]
    """
    
    if not input_dir.exists():
        raise FileNotFoundError(
            f"Katalog wejściowy nie istnieje: {input_dir}"
        )
    
    if not input_dir.is_dir():
        raise NotADirectoryError(
            f"Ścieżka wejściowa nie jest katalogiem: {input_dir}"
        )
    
    output_dir.mkdir(parents=True, exist_ok=True)
    
    supported_extensions = {
        ".wav", ".mp3", ".flac", ".m4a", ".ogg"
    }
    
    audio_files = sorted(
        (
            p for p in input_dir.iterdir()
            if p.is_file() and p.suffix.lower() in supported_extensions
        ),
        key=lambda p: p.name.lower()
    )
    
    if not audio_files:
        raise RuntimeError(
            f"Nie znaleziono plików audio w katalogu {input_dir}. "
            f"Znalezione elementy: {[p.name for p in input_dir.iterdir()]}"
        )
    
    normalized_lang = normalize_asr_language(asr_language)
    model_versions = {
        "demucs": get_pinned_package_version(REQUIREMENTS_DIR / "base.all.txt", "demucs"),
        "basic_pitch": get_pinned_package_version(REQUIREMENTS_DIR / "tf.all.txt", "basic-pitch"),
        "whisper": get_pinned_package_version(REQUIREMENTS_DIR / "asr.all.txt", "openai-whisper"),
    }

    execution_manifest = {
        "toolkit_version": "1.0.0",
        "input_dir": str(input_dir),
        "output_dir": str(output_dir),
        "pipeline_stage": (
            "demucs" if only_demucs else "spectrogram" if only_spectro else stage
        ),
        "input_files": [p.name for p in audio_files],
        "processed_files_count": len(audio_files),
        "results": [],
        "asr_language": normalized_lang,
        "status": "success",
    }
    
    write_absolute_paths_bool = False
    for audio_path in audio_files:
        track_started_at = time.perf_counter()
        track_name = audio_path.stem
        track_out_dir = output_dir / track_name
        stems_dir = track_out_dir / "stems"
        midi_dir = track_out_dir / "midi"
        asr_dir = track_out_dir / "asr"
        spectro_dir = (
            track_out_dir / "spectrograms"
            if spectro_bool or only_spectro
            else None
        )
        
        warnings: list[str] = []
        logs: list[dict[str, str]] = []
        try:
            source_metadata: dict[str, float | int] | None = get_audio_metadata(audio_path)
        except (OSError, RuntimeError, ValueError, KeyError, StopIteration) as exc:
            source_metadata = None
            warnings.append(f"Could not read source audio metadata: {exc}")
            logs.append({"level": "warning", "message": warnings[-1]})

        track_manifest = {
            "file_name": audio_path.name,
            "original_path": str(audio_path) if write_absolute_paths_bool else os.path.relpath(audio_path, output_dir),
            "source_file": audio_path.name,
            "checksum": sha256_file(audio_path),
            "checksum_algorithm": "sha256",
            "duration_seconds": source_metadata["duration_seconds"] if source_metadata else None,
            "sample_rate": source_metadata["sample_rate"] if source_metadata else None,
            "channels": source_metadata["channels"] if source_metadata else None,
            "analysis": {},
            "structural_changes": None,
            "structural_changes_file": None,
            "stems": {},
            "midi": {},
            "transcription": None,
            "spectrograms": {} if spectro_bool or only_spectro else None,
            "models": {
                "demucs": {
                    "package_version": model_versions["demucs"],
                    "model": None,
                },
                "basic_pitch": {
                    "package_version": model_versions["basic_pitch"],
                    "model": (
                        "ICASSP_2022"
                        if not only_demucs
                        and not only_spectro
                        and stage in {"full", "tf"}
                        else None
                    ),
                },
                "whisper": {
                    "package_version": model_versions["whisper"],
                    "model": (
                        asr_model
                        if not only_demucs
                        and not only_spectro
                        and stage in {"full", "asr"}
                        and not skip_asr
                        else None
                    ),
                },
            },
            "warnings": warnings,
            "logs": logs,
            "stages": {
                "demucs": skipped_stage(
                    "Demucs was skipped because existing stems are being reused."
                    if skip_demucs or only_spectro
                    else "Not included in the requested pipeline stage."
                    if not only_demucs and stage not in {"full", "base"}
                    else "Demucs was not run."
                ),
                "analysis": skipped_stage(
                    "Only Demucs was requested."
                    if only_demucs
                    else "Only spectrogram generation was requested."
                    if only_spectro
                    else "Not included in the requested pipeline stage."
                    if stage not in {"full", "base"}
                    else "No analysis was run."
                ),
                "midi": skipped_stage(
                    "Only Demucs was requested."
                    if only_demucs
                    else "Only spectrogram generation was requested."
                    if only_spectro
                    else "No eligible stems were processed for MIDI."
                ),
                "asr": skipped_stage(
                    "Only Demucs was requested."
                    if only_demucs
                    else "Only spectrogram generation was requested."
                    if only_spectro
                    else "ASR was disabled by the --no-asr option."
                    if skip_asr
                    else "Not included in the requested pipeline stage."
                    if stage not in {"full", "asr"}
                    else "No vocal stems were available for transcription."
                ),
                "spectrogram": skipped_stage(
                    "Only Demucs was requested."
                    if only_demucs
                    else "Spectrogram generation was not requested."
                    if not spectro_bool and not only_spectro
                    else "Not included in the requested pipeline stage."
                    if stage not in {"full", "base"}
                    else "No eligible stems were processed."
                ),
            },
            "status": "processing",
        }

        demucs_failed = False
        if only_demucs or only_spectro or stage in {"full", "base"}:
            if skip_demucs or only_spectro:
                actual_stems_path = get_existing_demucs_stems(stems_dir)
                print(
                    f"[audio-toolkit][base] Reusing existing stems from "
                    f"{actual_stems_path}; skipping Demucs.",
                    flush=True,
                )
            else:
                # 1. Separate audio with Demucs.
                try:
                    with timed_stage(track_manifest["stages"]["demucs"]):
                        actual_stems_count = run_demucs_with_fallback(
                            audio_path, stems_dir, stems_count, debug_steps
                        )
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    demucs_failed = True
                    message = f"Demucs failed: {exc}"
                    track_manifest["status"] = "failed"
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                    actual_stems_path = stems_dir / track_name
                else:
                    track_manifest["models"]["demucs"]["model"] = (
                        "htdemucs_6s" if actual_stems_count == 6 else "htdemucs"
                    )

                    short_actual_stems_path_bool = True
                    actual_stems_path = stems_dir / track_name
                    if short_actual_stems_path_bool:
                        shutil.copytree(str(stems_dir / track_name),str(stems_dir), dirs_exist_ok=True)
                        shutil.rmtree(str(stems_dir / track_name), ignore_errors=False)
                        actual_stems_path = stems_dir / track_name
                        if not actual_stems_path.exists():
                            actual_stems_path = stems_dir

            if not demucs_failed and not actual_stems_path.is_dir():
                demucs_failed = True
                track_manifest["stages"]["demucs"]["status"] = "failed"
                message = (
                    "Demucs did not create the expected stem directory: "
                    f"{actual_stems_path}"
                )
                track_manifest["status"] = "failed"
                track_manifest["warnings"].append(message)
                track_manifest["logs"].append(
                    {"level": "warning", "message": message}
                )
        else:
            actual_stems_path = input_dir

        if only_demucs:
            track_out_dir.mkdir(parents=True, exist_ok=True)
            for stem_file in (
                () if demucs_failed else actual_stems_path.glob("*.wav")
            ):
                stem_type = stem_file.stem.lower()
                track_manifest["stems"][stem_type] = os.path.relpath(
                    stem_file, track_out_dir
                )
            track_manifest["outputs"] = {
                "stems": list(track_manifest["stems"].values()),
                "midi": [],
                "lyrics": [],
            }
            track_manifest["processing_time_seconds"] = round(
                time.perf_counter() - track_started_at, 3
            )
            if track_manifest["status"] == "processing":
                track_manifest["status"] = "success"
            if track_manifest["status"] == "failed":
                execution_manifest["status"] = "failed"
            track_manifest["logs"].append(
                {
                    "level": "info",
                    "message": (
                        "Demucs stem generation failed; later processing was skipped."
                        if demucs_failed
                        else "Demucs stem generation finished; later processing was skipped."
                    ),
                }
            )
            execution_manifest["results"].append(track_manifest)
            continue

        track_out_dir.mkdir(parents=True, exist_ok=True)

        if not only_spectro and stage in {"full", "base"}:
            # 2. Analiza Audio (BPM, Key, Tonality)
            print(
                f"[audio-toolkit][base] Analyzing {audio_path.name}.",
                flush=True,
            )
            analysis_json_path = track_out_dir / "analysis.json"
            structural_changes_path = track_out_dir / "structural_changes.json"
            cmd_analysis = [
                str(VENV_BASE), str(PROJECT_DIR / "src/modules/analysis.py"),
                str(audio_path),
                "--output", str(analysis_json_path)
            ]
            if stage == "full":
                structural_changes_path.unlink(missing_ok=True)
                cmd_analysis.extend(
                    ["--novelty-output", str(structural_changes_path)]
                )
            try:
                log_command("base", cmd_analysis, debug_steps)
                with timed_stage(track_manifest["stages"]["analysis"]):
                    subprocess.run(cmd_analysis, check=True)
            except subprocess.CalledProcessError as exc:
                print(f"Analiza zakończyła się kodem: {exc.returncode}", file=sys.stderr)
                print(f"Polecenie: {exc.cmd}", file=sys.stderr)
                track_manifest["status"] = "failed"
                track_manifest["warnings"].append(
                    f"Audio analysis failed with exit code {exc.returncode}"
                )
                track_manifest["logs"].append(
                    {"level": "warning", "message": track_manifest["warnings"][-1]}
                )

            if analysis_json_path.exists():
                with open(analysis_json_path, "r", encoding="utf-8") as jf:
                    track_manifest["analysis"] = json.load(jf)
            if stage == "full" and structural_changes_path.exists():
                with structural_changes_path.open("r", encoding="utf-8") as jf:
                    track_manifest["structural_changes"] = json.load(jf)
                track_manifest["structural_changes_file"] = os.path.relpath(
                    structural_changes_path, track_out_dir
                )
            elif stage == "full" and track_manifest["status"] != "failed":
                message = "Structural novelty analysis did not produce an output file"
                track_manifest["status"] = "failed"
                track_manifest["warnings"].append(message)
                track_manifest["logs"].append(
                    {"level": "warning", "message": message}
                )

            """
            determining whether 'track_manifest["analysis"]' is a list or a dictionary
            Next, check whether the ‘tempo’ parameter exists and get it to 'detected_tempo'
            """
            detected_tempo = 120.0
            analysis = track_manifest["analysis"]
            if isinstance(analysis, dict):
                detected_tempo = float(analysis.get("tempo", 120.0))
            elif isinstance(analysis, list):
                for item in analysis:
                    if isinstance(item, dict) and "tempo" in item:
                        detected_tempo = float(item["tempo"])
                        break
        else:
            detected_tempo = 120.0

        # 3. Przetwarzanie Poszczególnych Ścieżek (MIDI / ASR / Heurystyka)
        if not only_spectro:
            midi_dir.mkdir(parents=True, exist_ok=True)
        spectro_stem_found = False
        for stem_file in (
            () if demucs_failed else actual_stems_path.glob("*.wav")
        ):
            stem_type = stem_file.stem.lower()
            if only_spectro:
                if spectro_stem and stem_type != spectro_stem:
                    continue
                spectro_stem_found = True
                spectro_dir.mkdir(parents=True, exist_ok=True)
                out_spectro = spectro_dir / f"spectrogram.{stem_type}.png"
                try:
                    with timed_stage(track_manifest["stages"]["spectrogram"]):
                        run_spectrogram_with_chunking(
                            stem_file,
                            out_spectro,
                            stage="base",
                            debug_steps=debug_steps,
                        )
                except subprocess.CalledProcessError as exc:
                    out_spectro.unlink(missing_ok=True)
                    message = (
                        f"Spectrogram generation failed for {stem_file.name} "
                        f"(exit code {exc.returncode})"
                    )
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                    track_manifest["status"] = "failed"
                else:
                    track_manifest["spectrograms"][stem_type] = os.path.relpath(
                        out_spectro, track_out_dir
                    )
                continue

            print(
                f"[audio-toolkit] Processing stem {stem_file.name} for {audio_path.name}.",
                flush=True,
            )
            track_manifest["stems"][stem_type] = str(stem_file) if write_absolute_paths_bool else os.path.relpath(stem_file, track_out_dir)

            if stem_type in ["vocals", "vocal"] and stage in {"full", "asr"} and not skip_asr:
                # Whisper ASR
                cmd_asr = [
                    str(VENV_ASR), str(PROJECT_DIR / "src/modules/transcription.py"),
                    str(stem_file), str(asr_dir),
                    "--model", asr_model,
                    "--language", normalized_lang or "None",
                ]
                try:
                    log_command("asr", cmd_asr, debug_steps)
                    with timed_stage(track_manifest["stages"]["asr"]):
                        subprocess.run(cmd_asr, check=True)
                except subprocess.CalledProcessError as exc:
                    message = (
                        f"ASR failed for {stem_file.name} "
                        f"(exit code {exc.returncode})"
                    )
                    track_manifest["status"] = "failed"
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                else:
                    track_manifest["transcription"] = {
                        "txt": str(asr_dir / f"{stem_file.stem}.txt") if write_absolute_paths_bool else os.path.relpath(str(asr_dir / f"{stem_file.stem}.txt"), track_out_dir),
                        "json": str(asr_dir / f"{stem_file.stem}.json") if write_absolute_paths_bool else os.path.relpath(str(asr_dir / f"{stem_file.stem}.json"), track_out_dir),
                        "srt": str(asr_dir / f"{stem_file.stem}.srt") if write_absolute_paths_bool else os.path.relpath(str(asr_dir / f"{stem_file.stem}.srt"), track_out_dir)
                    }

            if "drum" in stem_type and stage in {"full", "base"}:
                # Heurystyka perkusyjna
                out_midi = midi_dir / f"drums.mid"
                try:
                    with timed_stage(track_manifest["stages"]["midi"]):
                        run_heuristics_with_chunking(
                            "drums", stem_file, out_midi, detected_tempo, debug_steps
                        )
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    out_midi.unlink(missing_ok=True)
                    message = (
                        f"Drum MIDI generation failed for {stem_file.name}: {exc}"
                    )
                    track_manifest["status"] = "failed"
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                else:
                    track_manifest["midi"]["drums"] = str(out_midi) if write_absolute_paths_bool else os.path.relpath(out_midi, track_out_dir)
            elif "bass" in stem_type and stage in {"full", "base"}:
                # Heurystyka basowa
                out_midi = midi_dir / f"bass.mid"
                try:
                    with timed_stage(track_manifest["stages"]["midi"]):
                        run_heuristics_with_chunking(
                            "bass", stem_file, out_midi, detected_tempo, debug_steps
                        )
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    out_midi.unlink(missing_ok=True)
                    message = (
                        f"Bass MIDI generation failed for {stem_file.name}: {exc}"
                    )
                    track_manifest["status"] = "failed"
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                else:
                    track_manifest["midi"]["bass"] = str(out_midi) if write_absolute_paths_bool else os.path.relpath(out_midi, track_out_dir)
            elif stage in {"full", "tf"}:
                out_midi = midi_dir / f"{stem_type}.mid"
                out_midi.unlink(missing_ok=True)
                try:
                    with timed_stage(track_manifest["stages"]["midi"]):
                        run_basic_pitch_with_chunking(
                            stem_file, out_midi, debug_steps
                        )
                except subprocess.CalledProcessError as exc:
                    out_midi.unlink(missing_ok=True)
                    message = (
                        f"Basic Pitch MIDI generation failed for {stem_file.name} "
                        f"(exit code {exc.returncode})"
                    )
                    print(f"[audio-toolkit][tf] {message}.", file=sys.stderr, flush=True)
                    track_manifest["status"] = "failed"
                    track_manifest["warnings"].append(message)
                    track_manifest["logs"].append(
                        {"level": "warning", "message": message}
                    )
                else:
                    track_manifest["midi"][stem_type] = str(out_midi) if write_absolute_paths_bool else os.path.relpath(out_midi, track_out_dir)
            else:
                message = (
                    f"Basic Pitch MIDI skipped for {stem_file.name}: "
                    f"pipeline stage '{stage}' does not include Basic Pitch."
                )
                track_manifest["logs"].append(
                    {"level": "info", "message": message}
                )
            if spectro_bool and stage in {"full", "base"}:
                spectro_dir.mkdir(parents=True, exist_ok=True)
                out_spectro = spectro_dir.joinpath(f"spectrogram.{stem_type}.png")
                try:
                    with timed_stage(track_manifest["stages"]["spectrogram"]):
                        run_spectrogram_with_chunking(
                            stem_file, out_spectro, stage=stage, debug_steps=debug_steps
                        )
                except subprocess.CalledProcessError as exc:
                    out_spectro.unlink(missing_ok=True)
                    print(
                        f"[audio-toolkit][base] Spectrogram generation failed for "
                        f"{stem_file.name} (exit code {exc.returncode}); skipping it.",
                        file=sys.stderr,
                        flush=True,
                    )
                    track_manifest["warnings"].append(
                        f"Spectrogram generation failed for {stem_file.name} "
                        f"(exit code {exc.returncode})"
                    )
                    track_manifest["logs"].append(
                        {"level": "warning", "message": track_manifest["warnings"][-1]}
                    )
                    track_manifest["status"] = "failed"
                else:
                    track_manifest["spectrograms"][stem_type] = str(out_spectro) if write_absolute_paths_bool else os.path.relpath(out_spectro, track_out_dir)
        if only_spectro and spectro_stem and not spectro_stem_found:
            raise FileNotFoundError(
                f"Stem '{spectro_stem}' was not found in {actual_stems_path}."
            )
        analysis_data = track_manifest["analysis"]
        if isinstance(analysis_data, list):
            analysis_data = next(
                (item for item in analysis_data if isinstance(item, dict)), {}
            )
        if isinstance(analysis_data, dict):
            analysis_data["bpm"] = analysis_data.get("tempo")
            analysis_data["key"] = analysis_data.get("tonality")
        track_manifest["outputs"] = {
            "stems": list(track_manifest["stems"].values()),
            "midi": list(track_manifest["midi"].values()),
            "lyrics": (
                list(track_manifest["transcription"].values())
                if track_manifest["transcription"]
                else []
            ),
        }
        track_manifest["processing_time_seconds"] = round(
            time.perf_counter() - track_started_at, 3
        )
        if track_manifest["status"] == "processing":
            track_manifest["status"] = "success"
        track_manifest["logs"].append(
            {"level": "info", "message": f"Processing finished with status: {track_manifest['status']}"}
        )
        if track_manifest["status"] == "failed":
            execution_manifest["status"] = "failed"
        execution_manifest["results"].append(track_manifest)

    execution_manifest["processing_time_seconds"] = round(
        time.perf_counter() - pipeline_started_at, 3
    )
    return execution_manifest

app = typer.Typer(
    name="audio-toolkit",
    help="Automatyczny potok separacji stemów, analizy, MIDI, ASR i spektrogramów.",
    add_completion=False,
)


@app.command()
def run(
    input_dir: Path = typer.Argument(..., help="Katalog wejściowy z plikami audio"),
    output_dir: Path = typer.Argument(..., help="Katalog wyjściowy na wyniki"),
    spectro_stem: Optional[str] = typer.Argument(
        None, help="Opcjonalna nazwa pojedynczego stemu dla --only-spectro"
    ),
    stage: str = typer.Option("full", help="Etap: base, tf, asr lub full"),
    stems: int = typer.Option(6, help="Liczba stemów (domyślnie: 6)"),
    lang: str = typer.Option("en", help="Język transkrypcji ASR (domyślnie: en)"),
    model: str = typer.Option("small", help="Model Whisper (domyślnie: small)"),
    skip_asr: bool = typer.Option(
        False,
        "--no-asr",
        "--no-whisper",
        "--no-whisper-ai",
        help="Pomija transkrypcję ASR/Whisper.",
    ),
    skip_demucs: bool = typer.Option(
        False, "--skip-demucs", help="Używa istniejących stemów"
    ),
    spectro: bool = typer.Option(
        False, "--spectro", "--spectrogram", help="Generuje spektrogramy"
    ),
    json_out: Optional[Path] = typer.Option(
        None, "--json-out", help="Ścieżka raportu JSON"
    ),
    only_demucs: bool = typer.Option(
        False,
        "--only-demucs",
        "--only-generate-stems",
        help="Generuje wyłącznie stemy, pomijając kolejne etapy.",
    ),
    only_spectro: bool = typer.Option(
        False,
        "--only-spectro",
        "--only-spectrogram",
        help="Generuje wyłącznie brakujące spektrogramy z istniejących stemów.",
    ),
    debug_steps: Optional[List[str]] = typer.Option(
        None,
        "--debug-steps",
        help="Włącza logowanie komend dla wybranych etapów: base, tf, asr.",
    ),
    debug: bool = typer.Option(
        False, "--debug", help="Włącza logowanie komend dla wszystkich etapów."
    ),
) -> None:
    """Uruchamia potok przetwarzania audio."""
    if skip_demucs and only_demucs:
        raise typer.BadParameter(
            "--skip-demucs and --only-demucs cannot both be enabled."
        )
    if only_demucs and only_spectro:
        raise typer.BadParameter(
            "--only-demucs and --only-spectro cannot both be enabled."
        )
    if spectro_stem and not only_spectro:
        raise typer.BadParameter(
            "A spectrogram stem can only be specified with --only-spectro."
        )

    debug_steps_set = set(debug_steps) if debug_steps is not None else None
    if debug and debug_steps_set is None:
        debug_steps_set = {"base", "tf", "asr"}

    ensure_venv_interpreters(
        stage="base" if only_demucs or only_spectro else stage,
        skip_asr=skip_asr,
    )
    manifest = run_process_pipeline(
        input_dir=input_dir,
        output_dir=output_dir,
        stems_count=stems,
        asr_language=lang,
        asr_model=model,
        spectro_bool=spectro,
        debug_steps=debug_steps_set,
        stage=stage,
        skip_asr=skip_asr,
        skip_demucs=skip_demucs,
        only_demucs=only_demucs,
        only_spectro=only_spectro,
        spectro_stem=spectro_stem,
    )

    target_json = json_out or (output_dir.resolve() / "manifest.json")
    target_json.parent.mkdir(parents=True, exist_ok=True)
    target_json.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    typer.secho(f"Zapisano manifest: {target_json}", fg=typer.colors.GREEN)


if __name__ == "__main__":
    app()
