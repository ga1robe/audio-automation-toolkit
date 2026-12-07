#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

def merge_track(first: dict, second: dict) -> dict:
    merged = dict(first)
    
    for key in (
        "analysis",
        "structural_changes",
        "structural_changes_file",
        "stems",
        "midi",
        "transcription",
        "spectrograms",
        "outputs",
    ):
        val_second = second.get(key)
        val_first = first.get(key)
        if isinstance(val_second, dict) and isinstance(val_first, dict):
            merged[key] = {**val_first, **val_second}
        elif val_second not in (None, {}, []):
            merged[key] = val_second
            
    # Scalenie modeli (zachowujemy uzupełnione pola)
    models = {k: dict(v) for k, v in (first.get("models") or {}).items()}
    for m_name, m_data in (second.get("models") or {}).items():
        models.setdefault(m_name, {}).update(
            {k: v for k, v in m_data.items() if v is not None}
        )
    merged["models"] = models
    
    # Scalenie etapów
    stages = {k: dict(v) for k, v in (first.get("stages") or {}).items()}
    for s_name, s_data in (second.get("stages") or {}).items():
        if s_data.get("status") != "skipped" or s_name not in stages:
            stages[s_name] = s_data
    merged["stages"] = stages

    merged["warnings"] = list(first.get("warnings") or []) + list(
        second.get("warnings") or []
    )
    merged["logs"] = list(first.get("logs") or []) + list(second.get("logs") or [])
    
    t1 = first.get("processing_time_seconds")
    t2 = second.get("processing_time_seconds")
    if isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
        merged["processing_time_seconds"] = round(float(t1) + float(t2), 3)
        
    statuses = {first.get("status"), second.get("status")}
    merged["status"] = "failed" if "failed" in statuses else "success"
    return merged

def merge_manifests(demucs_manifest: dict, rest_manifest: dict) -> dict:
    merged = dict(rest_manifest)
    merged["pipeline_stage"] = rest_manifest.get("pipeline_stage") or demucs_manifest.get(
        "pipeline_stage"
    )
    
    by_name = {
        item.get("file_name"): item
        for item in (demucs_manifest.get("results") or [])
        if item.get("file_name")
    }
    combined_results = []
    for item in rest_manifest.get("results") or []:
        fname = item.get("file_name")
        if fname and fname in by_name:
            combined_results.append(merge_track(by_name[fname], item))
        else:
            combined_results.append(item)
            
    merged["results"] = combined_results
    
    t1 = demucs_manifest.get("processing_time_seconds")
    t2 = rest_manifest.get("processing_time_seconds")
    if isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
        merged["processing_time_seconds"] = round(float(t1) + float(t2), 3)
        
    top_statuses = {demucs_manifest.get("status"), rest_manifest.get("status")} | {
        r.get("status") for r in combined_results
    }
    merged["status"] = "failed" if "failed" in top_statuses else "success"
    return merged
    
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Łączy manifest z etapu Demucs oraz manifest z dalszego przetwarzania."
    )
    parser.add_argument("demucs_json", type=Path, help="Manifest z pierwszego etapu")
    parser.add_argument("next_json", type=Path, help="Manifest z drugiego etapu")
    parser.add_argument("output_json", type=Path, help="Docelowy scalony manifest JSON")
    args = parser.parse_args()
    
    m1 = json.loads(args.demucs_json.read_text(encoding="utf-8"))
    m2 = json.loads(args.next_json.read_text(encoding="utf-8"))
    result = merge_manifests(m1, m2)
    
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    
if __name__ == "__main__":
    main()
