"""Train a single-class YOLOX-Nano model on labelled visible weapons.

Training runs outside the application. The exported ONNX uses the raw YOLOX
416x416 BGR output contract consumed by edge/app/weapon_detector.py.
"""
import argparse
import json
import random
import sys
from pathlib import Path

import cv2
import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from weapon_detector import SIZE, decode_output, prepare_image


def records(synthetic, sohas):
    train, val, test = [], [], []
    for image in sorted((synthetic / "images").glob("*.png")):
        group = image.stem.split("_")[0]
        target = val if group == "Scene5" else test if group == "Scene6" else train
        target.append((image, synthetic / "labels" / (image.stem + ".txt"), {1}))
    for image, label in json.loads((sohas / "manifest.json").read_text()):
        target = train if "/train/" in image else test
        target.append((sohas / image, sohas / label, {0, 2}))
    return train, val, test


def get_boxes(path, classes, width, height):
    boxes = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        cls, x, y, w, h = map(float, line.split()[:5])
        if int(cls) in classes:
            boxes.append([x * width, y * height, w * width, h * height])
    return np.asarray(boxes, dtype=np.float32).reshape(-1, 4)


class WeaponDataset(Dataset):
    def __init__(self, items):
        self.items = items

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        path, label, classes = self.items[index]
        image = cv2.imread(str(path))
        if image is None:
            raise ValueError(f"Cannot read {path}")
        height, width = image.shape[:2]
        boxes = get_boxes(label, classes, width, height)
        if random.random() < 0.5:
            image = np.ascontiguousarray(image[:, ::-1])
            boxes[:, 0] = width - boxes[:, 0]
        if random.random() < 0.6:
            image = np.clip(image.astype(np.float32) * random.uniform(0.75, 1.25) +
                            random.uniform(-15, 15), 0, 255).astype(np.uint8)
        image, scale = prepare_image(image)
        targets = np.zeros((50, 5), dtype=np.float32)
        count = min(len(boxes), len(targets))
        targets[:count, 1:] = boxes[:count] * scale
        return torch.from_numpy(image.transpose(2, 0, 1).copy()).float(), torch.from_numpy(targets)


def iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    overlap = max(0, min(ax + aw, bx + bw) - max(ax, bx)) * max(0, min(ay + ah, by + bh) - max(ay, by))
    return overlap / max(aw * ah + bw * bh - overlap, 1e-6)


@torch.no_grad()
def evaluate(model, items, device):
    model.eval()
    entries, total, negatives, false_alert_images = [], 0, 0, 0
    for path, label, classes in items:
        image = cv2.imread(str(path))
        height, width = image.shape[:2]
        targets = get_boxes(label, classes, width, height)
        targets[:, :2] -= targets[:, 2:] / 2
        total += len(targets)
        if not len(targets):
            negatives += 1
        image, scale = prepare_image(image)
        x = torch.from_numpy(image.transpose(2, 0, 1).copy()).float().unsqueeze(0).to(device)
        detections = decode_output(model(x).cpu().numpy(), scale, width, height, 0.01)
        matched = set()
        if not len(targets) and any(d["score"] >= 0.5 for d in detections):
            false_alert_images += 1
        for det in sorted(detections, key=lambda d: d["score"], reverse=True):
            best = max(((iou(det["box"], box), j) for j, box in enumerate(targets) if j not in matched), default=(0, -1))
            correct = best[0] >= 0.5
            if correct:
                matched.add(best[1])
            entries.append((det["score"], correct))
    entries.sort(reverse=True)
    scores = np.array([e[0] for e in entries])
    tp = np.array([e[1] for e in entries], dtype=np.float32)
    cum_tp = np.cumsum(tp)
    precision = cum_tp / np.arange(1, len(tp) + 1)
    recall = cum_tp / max(1, total)
    ap = np.mean([max(precision[recall >= r], default=0) for r in np.linspace(0, 1, 101)])
    selected = scores >= 0.5
    found = int(tp[selected].sum())
    return {"images": len(items), "weapons": total, "negative_images": negatives,
            "ap50": float(ap), "precision_at_0_5": found / max(1, int(selected.sum())),
            "recall_at_0_5": found / max(1, total), "false_alert_negative_images": false_alert_images}


def train(args):
    sys.path.insert(0, str(args.yolox.resolve()))
    from yolox.models import YOLOX, YOLOPAFPN, YOLOXHead
    random.seed(42)
    np.random.seed(42)
    torch.manual_seed(42)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print("Device:", device, torch.cuda.get_device_name(0) if device.type == "cuda" else "", flush=True)
    if device.type != "cuda":
        raise RuntimeError("GPU training needs CUDA PyTorch")
    train_items, val_items, test_items = records(args.synthetic, args.sohas)
    print("Split sizes:", len(train_items), len(val_items), len(test_items), flush=True)
    model = YOLOX(YOLOPAFPN(0.33, 0.25, in_channels=[256, 512, 1024], depthwise=True),
                  YOLOXHead(1, 0.25, in_channels=[256, 512, 1024], depthwise=True))
    for module in model.modules():
        if isinstance(module, torch.nn.BatchNorm2d):
            module.eps, module.momentum = 1e-3, 0.03
    model.head.initialize_biases(0.01)
    pretrained = torch.load(args.checkpoint, map_location="cpu", weights_only=True)["model"]
    matching = {k: v for k, v in pretrained.items() if k in model.state_dict() and v.shape == model.state_dict()[k].shape}
    model.load_state_dict(matching, strict=False)
    print("Transferred tensors:", len(matching), flush=True)
    model.head.decode_in_inference = False
    model.to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0005, weight_decay=0.0005)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, args.epochs, eta_min=0.00005)
    loader = DataLoader(WeaponDataset(train_items), batch_size=args.batch, shuffle=True, num_workers=0, drop_last=True)
    args.output.mkdir(parents=True, exist_ok=True)
    history = []
    best = -1
    best_path = args.output / "weapon-best.pt"
    for epoch in range(args.epochs):
        model.train()
        losses = []
        for i, (image, target) in enumerate(loader):
            optimizer.zero_grad(set_to_none=True)
            loss = model(image.to(device), target.to(device))["total_loss"]
            if not torch.isfinite(loss):
                raise RuntimeError("Training loss is not finite")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 10)
            optimizer.step()
            losses.append(float(loss.detach()))
            if i % 20 == 0:
                print(f"Epoch {epoch + 1}/{args.epochs}, step {i}/{len(loader)} loss {losses[-1]:.3f}", flush=True)
        scheduler.step()
        metrics = evaluate(model, val_items, device)
        history.append({"epoch": epoch+1, "loss": float(np.mean(losses)), "validation": metrics})
        print(json.dumps(history[-1]), flush=True)
        if metrics["ap50"] > best:
            best = metrics["ap50"]
            torch.save(model.state_dict(), best_path)
        (args.output / "history.json").write_text(json.dumps(history, indent=2))
    model.load_state_dict(torch.load(best_path, weights_only=True, map_location=device))
    real_test = [item for item in test_items if item[0].is_relative_to(args.sohas)]
    synthetic_test = [item for item in test_items if item[0].is_relative_to(args.synthetic)]
    result = {"training_images": len(train_items), "validation": evaluate(model, val_items, device),
              "real_test": evaluate(model, real_test, device),
              "synthetic_test": evaluate(model, synthetic_test, device), "epochs": args.epochs,
              "architecture": "YOLOX-Nano 416 single-class", "note": "Dataset-only evaluation; site performance unverified."}
    print(json.dumps(result, indent=2), flush=True)
    (args.output / "metrics.json").write_text(json.dumps(result, indent=2))
    model.cpu().eval()
    torch.onnx.export(model, torch.zeros((1, 3, SIZE, SIZE)), str(args.output / "weapon_yolox.onnx"),
                      input_names=["images"], output_names=["output"], opset_version=12,
                      dynamo=False, do_constant_folding=True)
    net = cv2.dnn.readNetFromONNX(str(args.output / "weapon_yolox.onnx"))
    net.setInput(np.zeros((1, 3, SIZE, SIZE), dtype=np.float32))
    print("OpenCV ONNX output:", net.forward().shape, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--yolox", type=Path, required=True)
    parser.add_argument("--synthetic", type=Path, required=True)
    parser.add_argument("--sohas", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=15)
    parser.add_argument("--batch", type=int, default=16)
    train(parser.parse_args())
