from merge_manifests import merge_manifests


def _manifest(file_name: str, *, stage: str, status: str) -> dict:
    return {
        "pipeline_stage": stage,
        "status": status,
        "results": [
            {
                "file_name": file_name,
                "status": status,
                "stages": {stage: {"status": status}},
                "warnings": [],
                "logs": [],
            }
        ],
    }


def test_merge_manifests_keeps_unique_results_and_combines_matching_results():
    demucs = _manifest("first.wav", stage="demucs", status="success")
    post = _manifest("second.wav", stage="analysis", status="success")
    post["results"].append(
        {
            "file_name": "first.wav",
            "status": "success",
            "stages": {"analysis": {"status": "success"}},
            "warnings": [],
            "logs": [],
        }
    )

    merged = merge_manifests(demucs, post)

    assert [item["file_name"] for item in merged["results"]] == [
        "second.wav",
        "first.wav",
    ]
    assert merged["results"][1]["stages"] == {
        "demucs": {"status": "success"},
        "analysis": {"status": "success"},
    }


def test_later_successful_stage_recovers_earlier_failure():
    failed_post = _manifest("track.wav", stage="spectrogram", status="failed")
    failed_post["results"][0]["stages"]["analysis"] = {"status": "success"}
    recovered_spectrogram = _manifest(
        "track.wav", stage="spectrogram", status="success"
    )

    merged = merge_manifests(failed_post, recovered_spectrogram)

    assert merged["status"] == "success"
    assert merged["results"][0]["status"] == "success"
    assert merged["results"][0]["stages"]["spectrogram"]["status"] == "success"
