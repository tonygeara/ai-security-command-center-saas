# Visible weapon detection model

The model is a single-class YOLOX-Nano detector with 416x416 input, transferred from the official YOLOX-Nano COCO checkpoint and trained for suspected visible weapons. It identifies possible weapons as a single category. It does not identify weapon types or determine a person's intentions.

## Source and attribution

- YOLOX: Megvii BaseDetection, https://github.com/Megvii-BaseDetection/YOLOX, commit 6ddff4824372906469a7fae2dc3206c7aa4bbaee, Apache License 2.0. Original source license accompanies the model.
- Initial checkpoint: https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.pth
- Synthetic CCTV Weapon Detection Dataset: Simuletic, https://huggingface.co/datasets/Simuletic/cctv-weapon-dataset, revision 399e79f, CC BY 4.0. Person annotations were excluded and weapon annotations remapped to one class.
- Small Objects Handled Similarly to a Weapon (SOHAS): DASCI / University of Granada, https://github.com/ari-dasci/OD-WeaponDetection, commit 48860b990e4d4f57fe100248887fceb248475dc8. The repository includes CC BY 4.0 license terms and the README references CC BY-SA 4.0. The selected pistol and knife classes were remapped to one weapon class, and ordinary handled objects serve as negatives. The trained weights are distributed under CC BY-SA 4.0, with the source-model Apache 2.0 license retained. License text: https://creativecommons.org/licenses/by-sa/4.0/legalcode.

No source training photographs are bundled in the application.

## Intended use

Experimental decision support for security operators reviewing fixed-camera images. The feature defaults to enabled in V11.33.0. Admins can persistently disable it from the Weapons page. Detections require repeated non-identical frames, create an annotated event and incident, and require human review. The detector cannot reliably identify obscured or concealed weapons, and should be evaluated in the actual operating environment. Model confidence is distinct from accuracy. No automatic emergency action, physical intervention or drone dispatch is triggered by the weapon detector.

## Reproduction

Run from the repository root in a Python environment with CUDA-compatible PyTorch, torchvision, NumPy, OpenCV, ONNX, loguru, thop and the YOLOX dependencies. The runtime app requires only its existing OpenCV and NumPy.

```powershell
git clone https://github.com/Megvii-BaseDetection/YOLOX.git .training-yolox
git -C .training-yolox checkout 6ddff4824372906469a7fae2dc3206c7aa4bbaee
python edge/tools/fetch_weapon_training_data.py --synthetic .training-data --sohas .training-sohas --checkpoint .training-yolox-nano.pth
python edge/tools/train_weapon_detector.py --yolox .training-yolox --synthetic .training-data --sohas .training-sohas --checkpoint .training-yolox-nano.pth --output .training-results --epochs 15 --batch 16
```

The training program selects the checkpoint with the best AP50 on the synthetic validation scene, then evaluates it on the held-out CCTV scene and the sampled SOHAS test set. The SOHAS official split may contain related frames and does not constitute independent field validation. The static ONNX model emits raw YOLOX predictions and is decoded locally. The training program checks that the exported file can execute in OpenCV.

See metrics.json for the measured results of the included model.

## Runtime evaluation

The deployed inference path examines the whole frame and four overlapping crops for frames at least 320 pixels in both dimensions. It uses a 0.35 confidence threshold, non-maximum suppression, and a second non-identical frame before creating an event. The following are per-image results before temporal filtering, using JPEG images up to 720 pixels high and matching each prediction at IoU 0.5. This small test does not measure operational incident-level false alarm rates.

| Evaluation set | Images | Precision | Recall | Weapon-free images with an alert |
| --- | ---: | ---: | ---: | ---: |
| Synthetic validation scene | 18 | 66.7% | 30.8% | 1 / 5 |
| SOHAS sampled test set | 184 | 60.4% | 71.2% | 16 / 66 |
| Held-out synthetic CCTV scene | 15 | 60.0% | 60.0% | No negative images |

The baseline full-frame model achieved AP50 of 70.8% on the sampled SOHAS set and failed to detect weapons above 0.50 confidence in the held-out CCTV scene. Overlapping crops improved that scene's recall to 60% at the runtime threshold. More varied real CCTV training and field validation are required before this feature can support safety-critical operational claims. Full results are in metrics.json and runtime_metrics.json.

```powershell
python edge/tools/evaluate_weapon_detector.py --synthetic .training-data --sohas .training-sohas --model edge/app/models/weapon_yolox.onnx --output .training-results/runtime_metrics.json
```
