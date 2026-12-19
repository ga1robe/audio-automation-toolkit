# Audio Automation Toolkit

An automated audio-processing pipeline for source separation, music analysis, MIDI conversion, vocal transcription, and spectrogram generation.

Portfolio: [portfolio-website-development-eta-ten.vercel.app](https://portfolio-website-development-eta-ten.vercel.app/)

The project runs in Docker and uses three independent Python environments:

- Base environment — Demucs, audio analysis, and heuristics.
- TensorFlow environment — Basic Pitch.
- ASR environment — Whisper/faster-whisper or a compatible transcription module.

## Features

The toolkit can:

- separate audio into stems with Demucs using the `htdemucs_6s` model,
- analyze tempo/BPM, key, and tonality,
- convert melodic stems to MIDI,
- generate MIDI for drums using heuristics,
- generate MIDI for bass using heuristics,
- transcribe vocals to TXT, JSON, and SRT,
- generate spectrograms,
- save a consolidated JSON report.

## Supported input formats

The program searches the input directory for files with these extensions:

- `.wav`
- `.mp3`
- `.flac`
- `.m4a`
- `.ogg`

Files are processed in alphabetical order.

## Requirements

To run the project, you need:

- Docker,
- Docker Compose (optional),
- Internet access while building the image if dependencies are not cached,
- sufficient memory and disk space.

Basic Pitch, Whisper, and source separation can require significant hardware resources. For longer recordings, use a machine with more RAM or a GPU configured for the relevant libraries.

The Docker images use the digest-pinned `pytorch/pytorch:2.8.0-cuda12.6-cudnn9-runtime` base and Python 3.11. The base, TensorFlow, and ASR virtual environments install their separately pinned dependencies from `requirements/`. Dependency downloads use a persistent BuildKit cache and extended pip timeouts/retries to make large wheel downloads more reliable across builds. To use an NVIDIA GPU, install the NVIDIA Container Toolkit on the host and pass `--gpus all` to `docker run`; the container image does not include host GPU drivers.

## Project structure

```text
.
├── data
│   ├── input_audio
│   │   ├── [soundtrack] example 01.wav
│   │   └── [soundtrack] example 02.wav
│   └── output_results
├── Dockerfile
├── README.md
├── requirements
│   ├── asr.all.txt
│   ├── base.all.txt
│   └── tf.all.txt
└── src
    ├── audio_toolkit.py
    └── modules
        ├── analysis.py
        ├── conversion_basicpitch.py
        ├── heuristics.py
        ├── spectrogram.py
        └── transcription.py
```

## Build the Docker image

Run this command from the project root:

```/bin/bash
docker build -t audio-automation-toolkit .
```

To confirm that the image was created:

```/bin/bash
docker images audio-automation-toolkit
```

## Quickstart

Start by placing one or more supported audio files in a directory. The CLI
currently processes one directory per invocation, so to process a single file,
copy it into a dedicated input directory:

```/bin/bash
mkdir -p quickstart/input quickstart/output
cp /path/to/song.wav quickstart/input/song.wav

docker build -t audio-automation-toolkit .
docker run --rm -it \
  -v "$(pwd)/quickstart:/app/quickstart" \
  audio-automation-toolkit \
  /app/quickstart/input \
  /app/quickstart/output \
  --stage full
```

The default run selects 6 stems and the `small` Whisper model. Results for
`song.wav` are written under `quickstart/output/song/`, and the run-wide
manifest is written to `quickstart/output/manifest.json`.

## Basic usage

The `data/input_audio` and `data/output_results` directories are mounted in the container under `/app/data`.

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results
```

## Process a batch with Docker Compose

Put audio files in `./input` and run the following from the project root. Compose builds the image if needed, processes the full batch, and writes results to `./output`:

```/bin/bash
docker compose run --build --rm audio-toolkit
```

The input folder is mounted read-only. The output folder is mounted for writing.

### Defaults

- Stem separation: 6 stems using `htdemucs_6s`.
- Transcription language: `en`.
- ASR model: `small`.
- Spectrogram generation: disabled.

## Write a JSON report

To save a consolidated report to a file:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --json-out /app/data/output_results/manifest.json
```

The report includes:

- processed files,
- each source file's SHA-256 checksum, duration, sample rate, and channel count,
- output locations,
- audio analysis, including BPM and detected key/tonality,
- Demucs, Basic Pitch, and Whisper package/model versions where each stage ran,
- generated stems,
- MIDI files and transcription text,
- spectrograms, if enabled.
- per-track and overall processing time, status, and warnings.

Each track retains the existing `stems`, `midi`, `transcription`, and
`spectrograms` fields. The `outputs` field also provides lists of generated
stem, MIDI, and lyrics paths. Model package versions are read from the pinned
requirements files used to build the corresponding environments; the selected
model name is recorded separately.

## Vocal transcription

Use `--model` to choose the ASR model.

Example using a larger model:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --model medium \
  --lang en
```

Example for Polish:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --lang pl
```

Available models depend on the implementation used by `transcription.py`. Larger models usually provide better transcription quality but require more memory and processing time.

## Generate spectrograms

Enable spectrogram generation with `--spectro`:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --spectro
```

`--spectrogram` is an alias for `--spectro`:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --spectrogram
```

## Number of stems

The CLI accepts `--stems 6`, which selects Demucs' `htdemucs_6s` model:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --stems 6
```

The default is `6`. If Demucs is terminated by the operating system or exceeds the per-chunk timeout, the toolkit retries with the four-stem `htdemucs` model.

## Large-stem heuristic processing

Drum and bass stems larger than 200 MiB are decoded and processed in five-minute
chunks to limit memory use. The toolkit applies the chunk start time when it
merges the generated MIDI files, and removes temporary audio and MIDI chunks
after processing. Smaller stems continue to use the normal single-process path.

## Long-source audio analysis

Before analyzing a source, the toolkit uses `src/modules/splitter.py` to cut at
silence gaps of at least three seconds and further caps each analysis chunk at
five minutes. Each analysis entry includes a `segment` object with the source
audio's `start_seconds` and `end_seconds`, rather than the temporary chunk
filename. Adjacent chunks with matching tempo, key, measure, and tonality are
merged into one entry and their segment range is extended. For a merged entry,
`bass_estimate.median_hz` is recomputed from the voiced pitch frames of all
merged chunks; segment medians are not averaged. A single chunk is returned as
an object, while multiple resulting entries are returned as a list. Temporary
audio chunks are removed after analysis.

The `full` stage also runs a librosa spectral-novelty pass over the complete
source mix, including mixes without silence gaps. It records detected change
timestamps and novelty scores in `<track>/structural_changes.json` and in the
track's `structural_changes` manifest field. This reports candidate cut points;
it does not modify or split the source audio.

## Outputs / Manifest

For an input file such as:

```text
data/input_audio/example.wav
```

results are saved in a directory similar to:

```text
data/output_results/example/
├── analysis.json
├── stems
│   ├── vocals.wav
│   ├── drums.wav
│   ├── bass.wav
│   ├── other.wav
│   ├── guitar.wav
│   └── piano.wav
├── midi
│   ├── vocals.mid
│   ├── drums.mid
│   ├── bass.mid
│   ├── other.mid
│   ├── guitar.mid
│   └── piano.mid
├── asr
│   ├── vocals.txt
│   ├── vocals.json
│   └── vocals.srt
└── spectrograms
    ├── spectrogram.vocals.png
    ├── spectrogram.drums.png
    └── ...
```

The `spectrograms` directory is created only when `--spectro` or `--spectrogram` is enabled.

Each track in the JSON report includes a `stages` object for Demucs, analysis,
MIDI, ASR, and spectrogram generation. Every stage records its
`elapsed_time_seconds` and a `status` of `success`, `failed`, or `skipped`;
skipped stages also include a reason.

The default manifest path is `OUTPUT/manifest.json`. It can be changed with
`--json-out`.

The run-level manifest contains:

| Field | Contents |
|---|---|
| `toolkit_version` | Toolkit manifest format/version identifier |
| `input_dir`, `output_dir` | Absolute or container-visible input and output paths |
| `pipeline_stage` | Requested stage, or `demucs` / `spectrogram` for an only-stage run |
| `input_files` | Supported input filenames found in the input directory |
| `processed_files_count` | Number of input files submitted to the pipeline |
| `asr_language` | Normalized ASR language, or `null` |
| `status` | Run status: `success` or `failed` |
| `results` | Per-track manifests |
| `processing_time_seconds` | Total pipeline wall time |

Each entry in `results` contains the track name and source metadata:

- `file_name`, `source_file`, `original_path`, SHA-256 `checksum`, and
  `checksum_algorithm`
- `duration_seconds`, `sample_rate`, `channels`
- `analysis`, including tempo/key/tonality segments and optional structural
  change timestamps
- `structural_changes` and `structural_changes_file`
- `stems`, `midi`, `transcription`, and `spectrograms`
- `outputs.stems`, `outputs.midi`, and `outputs.lyrics` with relative paths
- `models.demucs`, `models.basic_pitch`, and `models.whisper`, including pinned
  package versions and selected model names
- `stages.demucs`, `stages.analysis`, `stages.midi`, `stages.asr`, and
  `stages.spectrogram`; each has `status`, `elapsed_time_seconds`, and, when
  skipped or unavailable, `reason`
- `warnings`, `logs`, `processing_time_seconds`, and track `status`

The default 6-stem layout is:

```text
stems/{vocals,drums,bass,other,guitar,piano}.wav
midi/{vocals,drums,bass,other,guitar,piano}.mid
asr/vocals.{txt,json,srt}
```

Files omitted from these lists were not generated. Demucs can fall back to the
4-stem model, and stage failures are retained in the track and run statuses.

## CLI parameters

```text
audio_toolkit.py INPUT OUTPUT [OPTIONS]
```

### Positional arguments

| Argument | Description |
|---|---|
| `INPUT` | Directory containing audio files |
| `OUTPUT` | Directory where results are saved |

### Options

| Option | Default | Description |
|---|---:|---|
| `--stage` | `full` | Pipeline stage: `base`, `tf`, `asr`, or `full` |
| `--stems` | `6` | Number of stems to request; valid value: `6` |
| `--skip-demucs` | disabled | Reuse existing stems in the output directory instead of separating again |
| `--only-demucs`, `--only-generate-stems` | disabled | Generate stems only; skip analysis and all subsequent processing |
| `--only-spectro`, `--only-spectrogram` | disabled | Generate spectrograms only; skip stems, analysis, ASR |
| `--lang` | `en` | Transcription language |
| `--model` | `small` | ASR model |
| `--json-out` | none | Path for the consolidated JSON report |
| `--spectro` | disabled | Generate spectrograms |
| `--spectrogram` | disabled | Alias for `--spectro` |

To rerun analysis and base-stage processing without separating the source again,
reuse the complete stem set already present under the track's output directory:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --stage base \
  --skip-demucs
```

The existing stems must be a complete 4-stem or 6-stem Demucs set under
`OUTPUT/<track>/stems/`. The command still runs source analysis and the selected
stage's remaining processing.

For long tracks, separation and analysis can be run as two separate operations.
First generate only the stems:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --only-demucs
```

Then run the desired processing stage using those stems without repeating
separation:

```/bin/bash
docker run --rm -it \
  -v "$(pwd)/data:/app/data" \
  audio-automation-toolkit \
  /app/data/input_audio \
  /app/data/output_results \
  --skip-demucs
```

`--only-demucs` and `--skip-demucs` cannot be used together. The former also
requires only the base runtime environment, regardless of the selected pipeline
stage.

The `base` stage generates heuristic MIDI for bass and drums, but does not run
Basic Pitch; its manifest logs this for stems without MIDI. Basic Pitch MIDI is
generated in the `full` and `tf` stages. Large stems are split into five-minute
chunks for Basic Pitch conversion, then the MIDI chunks are merged.

To display help:

```/bin/bash
docker run --rm -it audio-automation-toolkit --help
```

## Processing pipeline

For each audio file, the toolkit:

1. Finds supported audio files.
2. Splits the source into chunks of up to five minutes and separates each with Demucs.
3. Joins the chunks for each stem into one WAV file without loading the entire result into memory.
4. Splits each source into silence-separated chunks of up to five minutes and
   analyzes tempo, key, and tonality for each chunk.
5. Detects the vocal stem.
6. Transcribes vocals with ASR.
7. Converts the vocal stem to MIDI.
8. Converts drums to MIDI using heuristics.
9. Converts bass to MIDI using heuristics.
10. Converts the remaining stems to MIDI with Basic Pitch. Large stems are
    processed in five-minute chunks, with the MIDI chunks merged afterward.
11. Optionally generates spectrograms.
12. Saves the JSON report.

## Python environments

The Docker image contains three independent virtual environments:

```text
/opt/venv311-base
/opt/venv311-tf
/opt/venv311-asr
```

This separates dependencies:

- `venv311-base` — audio tools, Demucs, and analysis,
- `venv311-tf` — TensorFlow and Basic Pitch,
- `venv311-asr` — speech-recognition libraries.

The application uses these environment variables:

```text
VENV_BASE
VENV_TF
VENV_ASR
```

## Input and output data

Audio files can take up a lot of disk space. We recommend:

- not adding large output files to the repository,
- keeping personal recordings local,
- using Git LFS if audio files need to be version-controlled,
- ignoring output directories in `.gitignore`.

## Component licenses

The repository license applies to the toolkit source. It does not relicense
third-party software, models, Docker layers, weights, audio, or presets. Before
redistribution or commercial use, check the upstream terms and the terms of
everything included in your final image or asset pack:

| Component | License / distribution note |
|---|---|
| Audio Automation Toolkit source | Personal-use license in this repository; written permission is required for commercial use |
| FFmpeg / FFmpeg package in the image | FFmpeg licensing depends on build options and linked codecs; this image uses a Debian FFmpeg package and must be reviewed for LGPL/GPL obligations |
| Demucs | MIT; model weights have their own upstream distribution terms |
| Basic Pitch | MIT project/license terms; verify the exact model-weight terms used by your build |
| OpenAI Whisper | MIT |
| TensorFlow | Apache License 2.0 |
| PyTorch | BSD-3-Clause |
| CUDA, NVIDIA runtime, and the PyTorch Docker base | Separate NVIDIA and third-party terms; host GPU drivers are not distributed by this repository |
| GeneralUser GS SoundFont / presets | Separate attribution or redistribution terms; confirm the exact bundled SoundFont license before sharing asset packs |

Model weights and user-recorded audio are not granted by this project license.
Sharing a Docker image or deployment package may require source or attribution
notices for LGPL/GPL dependencies and is subject to all upstream terms.

## Limitations

- Separation quality depends on the recording and its quality.
- Audio-to-MIDI conversion may require manual correction.
- Heuristic bass and drum detection is not a substitute for full musical analysis.
- Transcription may contain errors when music includes reverb, noise, or multiple vocalists.
- The first run may take longer because models need to be downloaded.
- Processing multiple long files may require substantial RAM and disk space.

## Development ideas

Possible future improvements:

- configuration through YAML or TOML,
- support for processing a single file,
- logging to a file,
- Docker image integration tests,
- validation of generated MIDI files,
- broader model/license automation for released images.

## License

The code in this repository is licensed under the [MIT License](LICENSE).

The MIT License covers the toolkit code only. It does not grant rights to
audio, MIDI, graphics, videos, music projects or asset packs produced or sold
separately; ready-made packs are available under their own terms on
[itch.io](https://ga1robe.itch.io/).

Third-party tools, libraries and models used by the pipeline — including
Demucs, Basic Pitch, Whisper/faster-whisper and TensorFlow — remain subject
to their respective licenses. Review those terms before commercial deployment.
