"""Descarga el "contador de ganado" que corre dentro del celular.

Contar con foto (Jaime, 2027-01-01) usa MediaPipe Object Detector
(Google, licencia Apache-2.0) con el modelo EfficientDet-Lite2 int8 de COCO
(clase "cow"). Todo corre en el navegador del celular, sin señal y sin
servicios pagos. Estos archivos pesan ~22 MB, así que NO van en git: el
Dockerfile corre este script al armar la imagen y en desarrollo se corre a
mano (``python scripts/descargar_vision.py``). Sin ellos la app sigue
funcionando y "Contar con foto" queda en modo manual (tocar cada animal).

Versiones fijas y verificadas por SHA-256: si Google o npm cambian un
archivo, la descarga falla en vez de servir algo distinto a lo probado.
Se guardan en ``src/pwa/static/vision/<VERSION>/``; al cambiar la versión
cambia la carpeta y el celular baja la nueva (la caché vieja se ignora).
"""
from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
import urllib.request

VERSION = "v1"
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESTINO = os.path.join(RAIZ, "src", "pwa", "static", "vision", VERSION)

NPM_URL = "https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-1.5.0.tgz"
NPM_SHA256 = "a7c5ae711487d0d68b30d8d725d8fd468f89b3573a80d37d22879cab57db1350"
# Archivo dentro del paquete npm -> nombre con que se sirve.
NPM_ARCHIVOS = {
    "package/vision_bundle.js": "vision_bundle.js",
    "package/wasm/vision_wasm_internal.js": "vision_wasm_internal.js",
    "package/wasm/vision_wasm_internal.wasm": "vision_wasm_internal.wasm",
    "package/LICENSE": "LICENSE-mediapipe.txt",
}

MODELO_URL = ("https://storage.googleapis.com/mediapipe-models/object_detector/"
              "efficientdet_lite2/int8/1/efficientdet_lite2.tflite")
MODELO_SHA256 = "b3f50554cb0ea559e90328845f7d9ba4d13c8bff372914d24e06bc8bb72fa896"
MODELO_NOMBRE = "efficientdet_lite2_int8.tflite"


def _bajar(url: str, sha256: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 (URL fija)
        datos = r.read()
    real = hashlib.sha256(datos).hexdigest()
    if real != sha256:
        raise RuntimeError(f"SHA-256 no coincide para {url}: {real}")
    return datos


def _listo() -> bool:
    nombres = list(NPM_ARCHIVOS.values()) + [MODELO_NOMBRE]
    return all(os.path.isfile(os.path.join(DESTINO, n)) and os.path.getsize(os.path.join(DESTINO, n)) > 0
               for n in nombres)


def main() -> int:
    if _listo():
        print(f"[vision] ya está en {DESTINO}")
        return 0
    os.makedirs(DESTINO, exist_ok=True)
    paquete = _bajar(NPM_URL, NPM_SHA256)
    with tarfile.open(fileobj=io.BytesIO(paquete), mode="r:gz") as tar:
        for interno, nombre in NPM_ARCHIVOS.items():
            f = tar.extractfile(interno)
            if f is None:
                raise RuntimeError(f"falta {interno} en el paquete de MediaPipe")
            with open(os.path.join(DESTINO, nombre), "wb") as out:
                out.write(f.read())
    with open(os.path.join(DESTINO, MODELO_NOMBRE), "wb") as out:
        out.write(_bajar(MODELO_URL, MODELO_SHA256))
    total = sum(os.path.getsize(os.path.join(DESTINO, n)) for n in os.listdir(DESTINO))
    print(f"[vision] listo en {DESTINO} ({total / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
