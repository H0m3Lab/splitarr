"""Splitarr worker: split one audio file into vocals + instrumental.

Runs in its own process so the GPU memory is freed as soon as the job ends,
and so the server can choose GPU or CPU per job (CUDA_VISIBLE_DEVICES).
Prints one JSON line {"vocals": path, "instrumental": path, "device": ...}
or, when the model did not give the two expected files, {"error": ...} and exit code 2.

Started only by worker.py (split), which reads the last line of stdout. Writes WAV files into --outdir; a model that is
missing in --models-dir is downloaded there by audio-separator.
"""
import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--models-dir", required=True)
    a = ap.parse_args()

    # imported here, not at the top: loading them takes seconds, and wrong arguments should fail at once
    import torch
    from audio_separator.separator import Separator

    device = "gpu" if torch.cuda.is_available() else "cpu"
    out = Path(a.outdir)
    out.mkdir(parents=True, exist_ok=True)
    sep = Separator(output_dir=str(out), model_file_dir=a.models_dir, output_format="WAV")
    sep.load_model(model_filename=a.model)
    files = [out / Path(f).name for f in sep.separate(a.input)]

    # The model names its files "<song>_(Vocals)_..." and "(Instrumental)" or "(Other)": sort them by that.
    result = {"device": device}
    for f in files:
        name = f.name.lower()
        if "(vocals)" in name:
            result["vocals"] = str(f)
        elif "(instrumental)" in name or "(other)" in name:
            result["instrumental"] = str(f)
    if "vocals" not in result or "instrumental" not in result:
        print(json.dumps({"error": f"unexpected output files: {[f.name for f in files]}"}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
