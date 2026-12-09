# Classroom models

Teacher → Live Monitor loads the existing ONNX export when it is configured.
The Docker image also includes pinned public EfficientDet and MediaPipe models.
They provide a fallback and a separate check for suspected phones. The public
detector has no calculator class. It presents its phone-like matches as
**Uncertain device**.

## Use the exported models

Extract the existing `ProctorAI_Models.zip` to a versioned directory that the
backend can read. Keep `manifest.json`, the three `proctor_*.onnx` files, and
their JSON receipts together. Keep the bundle outside Git and the Vercel frontend.

```dotenv
ROOM_VISION_BUNDLE_PATH=/opt/proctorai/classroom-models
```

Railway can fetch the fixed release from the project's private Supabase
`classroom-models` bucket. Its folder name is the SHA-256 of `manifest.json`.
Upload the manifest and six ONNX and JSON files under that folder and configure
the following variables on the backend. The service streams the downloads and
verifies every checksum before accepting traffic. Warmup runs a synthetic frame
through the actual model pipeline before Railway promotes the deployment.

```dotenv
ROOM_VISION_BUNDLE_PATH=/tmp/proctorai-classroom-models
ROOM_VISION_BUNDLE_MANIFEST_SHA256=<SHA-256 of manifest.json>
ROOM_VISION_WARMUP=true
```

For local development, use the extracted folder's absolute Windows path and
install `backend/requirements-vision.txt`. The README setup command downloads
the public verifier to the development runtime folder. On both platforms,
restart the backend after changing model files or settings. One backend worker
owns the current camera runs and results. The Vercel frontend forwards API
requests to that service.

The optional `ROOM_VISION_PREVIEW_PERSON_ONNX` and
`ROOM_VISION_PREVIEW_PERSON_SHA256` settings use a verified COCO YOLO11s ONNX
export for person detection. The trained object and head exports still supply
their corresponding observations. `ROOM_VISION_MODE` controls the older mapped
API. The current website camera uses an anonymous room run in every mode.

## Verify camera coverage

Start an exam as its assigned Teacher and open **Live Monitor**. Compare the
moving video and the latest checked image. Try two or more people, near and far
objects, a normal calculator, books on the desk, and a partially visible device.
Small or obscured items may go undetected. Camera-relative head angles appear
only when a usable face is detected. Room observations are for invigilator
inspection and cannot create a student case.
