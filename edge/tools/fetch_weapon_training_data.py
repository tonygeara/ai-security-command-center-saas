"""Download pinned, attributed training sample sources outside the app runtime."""
import argparse
import collections
import concurrent.futures
import json
from pathlib import Path
import random
import re
import time
import urllib.parse
import urllib.request

SYNTHETIC_REF = "399e79f"
SOHAS_COMMIT = "48860b990e4d4f57fe100248887fceb248475dc8"
SOHAS_TREE = "715e1ed5a40d405ce7ce757be03eb50a19bd64ce"


def get_json(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def download(source, destination, size=None):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and (size is None or destination.stat().st_size == size):
        return
    for attempt in range(4):
        try:
            with urllib.request.urlopen(source, timeout=60) as response:
                data = response.read()
            if size is not None and len(data) != size:
                raise ValueError("Downloaded file length differs from source metadata")
            destination.write_bytes(data)
            return
        except Exception:
            if attempt == 3:
                raise
            time.sleep(2)


def download_all(jobs):
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for index, _ in enumerate(pool.map(lambda job: download(*job), jobs), 1):
            if index % 100 == 0 or index == len(jobs):
                print(f"Downloaded {index}/{len(jobs)} files", flush=True)


def synthetic(root):
    base = "https://huggingface.co/datasets/Simuletic/cctv-weapon-dataset"
    jobs = []
    for folder in ("images", "labels"):
        rows = get_json(f"https://huggingface.co/api/datasets/Simuletic/cctv-weapon-dataset/tree/{SYNTHETIC_REF}/samples/{folder}")
        jobs.extend((f"{base}/resolve/{SYNTHETIC_REF}/{row['path']}", root / folder / Path(row["path"]).name,
                     row["size"]) for row in rows if row["type"] == "file")
    download_all(jobs)


def sohas(root):
    base = (f"https://raw.githubusercontent.com/ari-dasci/OD-WeaponDetection/{SOHAS_COMMIT}/"
            "Weapons%20and%20similar%20handled%20objects/Sohas_weapon-Detection-YOLOv5/obj_train_data/")
    tree = get_json(f"https://api.github.com/repos/ari-dasci/OD-WeaponDetection/git/trees/{SOHAS_TREE}?recursive=1")
    listing = {row["path"]: row for row in tree["tree"] if row["type"] == "blob"}
    rng = random.Random(42)
    files, manifest = [], []
    for split, limit in (("train", 600), ("test", 180)):
        groups = collections.defaultdict(list)
        for path in listing:
            if path.startswith(f"images/{split}/") and path.lower().endswith((".jpg", ".jpeg", ".png")):
                group = re.split("[0-9_]", Path(path).stem)[0].lower()
                groups[group].append(path)
        for group, paths in sorted(groups.items()):
            rng.shuffle(paths)
            count = max(1, round(limit * len(paths) / sum(map(len, groups.values()))))
            for image in paths[:count]:
                label = f"labels/{split}/{Path(image).stem}.txt"
                if label in listing:
                    files.extend((image, label))
                    manifest.append((image, label))
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    download_all([(base + urllib.parse.quote(path), root / path, listing[path]["size"]) for path in files])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--synthetic", type=Path, required=True)
    parser.add_argument("--sohas", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args()
    synthetic(args.synthetic)
    sohas(args.sohas)
    download("https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.pth",
             args.checkpoint, 7694953)
