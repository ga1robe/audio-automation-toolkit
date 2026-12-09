#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

def _has_meaningful_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, (dict, list, tuple, set, str)):
        return len(value) > 0
    return True
    
def _is_empty_analysis_stub(value: object) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    return all(v is None for v in value.values())
    
def _merge_outputs(first_outputs: object, second_outputs: object) -> dict[str, list]:
    merged_lists: dict[str, list] = {}
    
    for source in (first_outputs, second_outputs):
        if not isinstance(source, dict):
            continue
        for key, items in source.items():
            if not isinstance(items, list) or not items:
                continue
            existing = merged_lists.setdefault(key, [])
            for item in items:
                if item not in existing:
                    existing.append(item)
                    
    return {key: items for key, items in merged_lists.items() if items}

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
    ):
        val_second = second.get(key)
        val_first = first.get(key)
        
        if key == "analysis":
            if _is_empty_analysis_stub(val_second) and _has_meaningful_value(val_first):
                merged[key] = val_first
                continue
            if isinstance(val_second, dict) and isinstance(val_first, dict):
                combined = {**val_first}
                for k, v in val_second.items():
                    if v is not None or k not in combined:
                        combined[k] = v
                merged[key] = combined
                continue
            if _has_meaningful_value(val_second):
                merged[key] = val_second
            continue
            
        if isinstance(val_second, dict) and isinstance(val_first, dict):
            merged[key] = {**val_first, **val_second}
        elif _has_meaningful_value(val_second):
            merged[key] = val_second
            
    merged["outputs"] = _merge_outputs(first.get("outputs"), second.get("outputs"))
    
    # Scalenie modeli (zachowujemy uzupełnione pola)
    models = {k: dict(v) for k, v in (first.get("models") or {}).items()}
    for m_name, m_data in (second.get("models") or {}).items():
        models.setdefault(m_name, {}).update(
            {k: v for k, v in (m_data or {}).items() if v is not None}
        )
    merged["models"] = models
    
    # Scalenie etapów
    stages = {k: dict(v) for k, v in (first.get("stages") or {}).items()}
    for s_name, s_data in (second.get("stages") or {}).items():
        if (s_data or {}).get("status") != "skipped" or s_name not in stages:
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

    failed_stage = any(
        stage.get("status") == "failed" for stage in merged["stages"].values()
    )
    if not merged["stages"]:
        failed_stage = "failed" in {first.get("status"), second.get("status")}
    merged["status"] = "failed" if failed_stage else "success"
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
    rest_file_names = {
        item.get("file_name")
        for item in (rest_manifest.get("results") or [])
        if item.get("file_name")
    }
    for item in rest_manifest.get("results") or []:
        fname = item.get("file_name")
        if fname and fname in by_name:
            combined_results.append(merge_track(by_name[fname], item))
        else:
            combined_results.append(
                {**item, "outputs": _merge_outputs(None, item.get("outputs"))}
            )
    combined_results.extend(
        {**item, "outputs": _merge_outputs(None, item.get("outputs"))}
        for item in demucs_manifest.get("results") or []
        if item.get("file_name") not in rest_file_names
    )
    
    merged["results"] = combined_results
    
    t1 = demucs_manifest.get("processing_time_seconds")
    t2 = rest_manifest.get("processing_time_seconds")
    if isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
        merged["processing_time_seconds"] = round(float(t1) + float(t2), 3)
        
    if combined_results:
        merged["status"] = (
            "failed"
            if any(result.get("status") == "failed" for result in combined_results)
            else "success"
        )
    else:
        merged["status"] = (
            "failed"
            if "failed"
            in {demucs_manifest.get("status"), rest_manifest.get("status")}
            else "success"
        )
    return merged
    
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Łączy wiele manifestów z kolejnych etapów przetwarzania."
    )
    parser.add_argument(
        "manifests",
        type=Path,
        nargs="+",
        help="Manifesty wejściowe w kolejności przetwarzania",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="Ścieżka docelowego scalonego manifestu JSON",
    )
    args = parser.parse_args()
    
    result = json.loads(args.manifests[0].read_text(encoding="utf-8"))
    for manifest_path in args.manifests[1:]:
        next_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        result = merge_manifests(result, next_manifest)
        
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    
if __name__ == "__main__":
    main()
