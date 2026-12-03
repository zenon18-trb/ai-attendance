"""Lightweight face detection + embedding engine (no dlib / cmake required).

Uses two small ONNX models stored in ./models:
  - det_500m.onnx   : SCRFD face detector with 5 facial landmarks
  - w600k_mbf.onnx  : ArcFace MobileFaceNet, 512-d face embeddings
Runs on onnxruntime (CPU) + OpenCV, so it works on Vercel / serverless.
"""
import os
import threading
from typing import List, Optional, Tuple

import cv2
import numpy as np

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
DET_PATH = os.path.join(MODEL_DIR, "det_500m.onnx")
REC_PATH = os.path.join(MODEL_DIR, "w600k_mbf.onnx")

DET_SIZE = 640
DET_THRESH = 0.5
NMS_THRESH = 0.4
_STRIDES = (8, 16, 32)
_NUM_ANCHORS = 2

# Standard ArcFace 112x112 landmark template.
_ARCFACE_DST = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
     [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)

_lock = threading.Lock()
_det = None
_rec = None


def engine_available() -> bool:
    """True when the model files and onnxruntime are present."""
    if not (os.path.exists(DET_PATH) and os.path.exists(REC_PATH)):
        return False
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _load():
    global _det, _rec
    if _det is not None and _rec is not None:
        return
    with _lock:
        if _det is None or _rec is None:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            _det = ort.InferenceSession(DET_PATH, opts, providers=["CPUExecutionProvider"])
            _rec = ort.InferenceSession(REC_PATH, opts, providers=["CPUExecutionProvider"])


def _nms(dets: np.ndarray, thresh: float) -> List[int]:
    x1, y1, x2, y2, scores = dets[:, 0], dets[:, 1], dets[:, 2], dets[:, 3], dets[:, 4]
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(int(i))
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
        ovr = inter / (areas[i] + areas[order[1:]] - inter)
        order = order[np.where(ovr <= thresh)[0] + 1]
    return keep


def detect_faces(rgb: np.ndarray) -> List[Tuple[np.ndarray, float, np.ndarray]]:
    """Return [(bbox[x1,y1,x2,y2], score, kps[5,2])] sorted by score desc (RGB uint8 input)."""
    _load()
    h, w = rgb.shape[:2]
    scale = DET_SIZE / max(h, w)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = cv2.resize(rgb, (nw, nh))
    canvas = np.zeros((DET_SIZE, DET_SIZE, 3), dtype=np.uint8)
    canvas[:nh, :nw] = resized
    # Input is RGB already, so no channel swap is needed here.
    blob = cv2.dnn.blobFromImage(canvas, 1.0 / 128, (DET_SIZE, DET_SIZE), (127.5, 127.5, 127.5), swapRB=False)
    outs = _det.run(None, {_det.get_inputs()[0].name: blob})

    scores_all, boxes_all, kps_all = [], [], []
    fmc = len(_STRIDES)
    for idx, stride in enumerate(_STRIDES):
        scores = outs[idx].reshape(-1)
        bbox_preds = outs[idx + fmc].reshape(-1, 4) * stride
        kps_preds = outs[idx + fmc * 2].reshape(-1, 10) * stride
        g = DET_SIZE // stride
        centers = np.stack(np.mgrid[:g, :g][::-1], axis=-1).astype(np.float32)
        centers = (centers * stride).reshape(-1, 2)
        centers = np.stack([centers] * _NUM_ANCHORS, axis=1).reshape(-1, 2)
        pos = np.where(scores >= DET_THRESH)[0]
        if pos.size == 0:
            continue
        boxes = np.stack([
            centers[:, 0] - bbox_preds[:, 0], centers[:, 1] - bbox_preds[:, 1],
            centers[:, 0] + bbox_preds[:, 2], centers[:, 1] + bbox_preds[:, 3]], axis=1)
        kps = np.stack(
            [centers[:, i % 2] + kps_preds[:, i] for i in range(10)], axis=1).reshape(-1, 5, 2)
        scores_all.append(scores[pos]); boxes_all.append(boxes[pos]); kps_all.append(kps[pos])

    if not scores_all:
        return []
    scores = np.concatenate(scores_all); boxes = np.concatenate(boxes_all) / scale
    kps = np.concatenate(kps_all) / scale
    dets = np.hstack([boxes, scores[:, None]]).astype(np.float32)
    keep = _nms(dets, NMS_THRESH)
    out = [(boxes[i], float(scores[i]), kps[i]) for i in keep]
    out.sort(key=lambda d: d[1], reverse=True)
    return out


def embed_face(rgb: np.ndarray, kps: np.ndarray) -> np.ndarray:
    """Align a face using its 5 landmarks and return an L2-normalised 512-d embedding."""
    _load()
    matrix, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), _ARCFACE_DST, method=cv2.LMEDS)
    aligned = cv2.warpAffine(rgb, matrix, (112, 112), borderValue=0.0)
    blob = cv2.dnn.blobFromImage(aligned, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=False)
    feat = _rec.run(None, {_rec.get_inputs()[0].name: blob})[0].reshape(-1).astype(np.float32)
    return feat / (np.linalg.norm(feat) + 1e-9)


def faces_in_image(rgb: np.ndarray) -> List[np.ndarray]:
    """Embeddings for every detected face (best-scoring first)."""
    return [embed_face(rgb, kps) for _, _, kps in detect_faces(rgb)]


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity of two normalised embeddings (higher = more alike)."""
    return float(np.dot(a, b))
