# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses calendar-independent release tags.

## Unreleased

### Added
- Quickstart and detailed outputs/manifest documentation.
- Component and model license guidance.
- This changelog.
- Repository licensing and metadata updates.

## v0.1.0-simple-docker - 2026-09-15

### Added
- Docker-based audio-processing pipeline.
- Three isolated Python environments for base audio processing, TensorFlow
  Basic Pitch conversion, and Whisper ASR.
- Demucs stem separation with 4/6-stem support and fallback handling.
- BPM, key, tonality, bass estimate, and structural-change analysis.
- Bass, drums, and Basic Pitch MIDI conversion.
- Whisper transcription to TXT, JSON, and SRT.
- Spectrogram generation and stage-aware JSON manifests.
- Chunking for long recordings and large stems.
- Existing-stem reuse and stage selection options.
