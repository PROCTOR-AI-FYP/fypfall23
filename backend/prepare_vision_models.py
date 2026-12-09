"""Download the pinned, public object model during the image build, never camera images."""
from argparse import ArgumentParser
from pathlib import Path
from hashlib import file_digest
from tempfile import TemporaryDirectory
from urllib.request import urlretrieve

REVISION = 'a2bb814dd30d776dcf7e30523b00659f4f141c71'
FILES = ['added_tokens.json', 'config.json', 'model.safetensors', 'preprocessor_config.json',
         'special_tokens_map.json', 'tokenizer.json', 'tokenizer_config.json', 'vocab.txt']
BASELINE_SHA256 = '4b59100025bea1235a84c1038879a6cccc9f6c49f5e41144e91e74d99e780993'


def valid_baseline(path):
    if not path.is_file():
        return False
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest() == BASELINE_SHA256


def prepare_baseline(directory):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'efficientdet_lite0.tflite'
    if not valid_baseline(path):
        with TemporaryDirectory(dir=directory) as work:
            download = Path(work) / path.name
            urlretrieve('https://storage.googleapis.com/mediapipe-models/object_detector/efficientdet_lite0/float16/1/efficientdet_lite0.tflite', download)
            if not valid_baseline(download):
                raise RuntimeError('Unexpected EfficientDet weights checksum')
            download.replace(path)
    print(f'Prepared {path.name}', flush=True)


def main():
    parser = ArgumentParser()
    parser.add_argument('--classroom-baseline-only', action='store_true')
    args = parser.parse_args()
    if args.classroom_baseline_only:
        workspace = Path(__file__).resolve().parents[1]
        prepare_baseline(workspace / 'ai-engine/.runtime/local-web')
        return
    root = Path('/opt/proctorai/grounding-dino-tiny')
    root.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        urlretrieve(f'https://huggingface.co/IDEA-Research/grounding-dino-tiny/resolve/{REVISION}/{name}', root / name)
        print(f'Prepared {name}', flush=True)
    urlretrieve('https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task',
                root.parent / 'face_landmarker.task')
    print('Prepared face_landmarker.task', flush=True)
    prepare_baseline(root.parent)


if __name__ == '__main__':
    main()
