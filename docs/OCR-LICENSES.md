# OCR 第三方组件许可证（v0.71.0）

> 本文件是交付说明；**发布包/镜像必须同时附带各许可证全文**。
> 版本以 `requirements-ocr.txt` 的锁定值为准；升级引擎时必须重新核对。

## RapidOCR / ONNX Runtime

- RapidOCR：Apache License 2.0。
- RapidOCR 随包分发的 PP-OCR 模型来自 PaddleOCR 上游，Apache License 2.0；
  模型权重的版权归百度及 PaddleOCR 相关权利人，RapidOCR 不拥有上游模型所有权。
- 二次分发要求（RapidOCR 模型许可声明原文摘要）：
  1. 提供完整 Apache 2.0 许可证副本；
  2. 对模型文件做过修改时显著标注修改记录；
  3. 保留上游版权、专利、商标及归属声明；
  4. 上游若含 NOTICE，完整保留。
- 模型来源与哈希以 RapidOCR 官方 `model_licenses` 文档 / 发布时锁定版本为准：
  <https://rapidai.github.io/RapidOCRDocs/main/model_licenses/>
- ONNX Runtime：MIT License。

## PaddleOCR / PaddlePaddle

- PaddleOCR / PaddlePaddle：Apache License 2.0。
- 具体模型（检测/识别/方向）逐个核对 PaddleOCR 官方 model card；本项目使用
  锁定版本的官方模型，模型版权归百度及 PaddleOCR 权利人。
- 二次分发同样需要 Apache 2.0 许可证副本、归属声明与修改标注（如有）。

## Tesseract / Leptonica / tessdata

- `tesserocr`：Apache License 2.0（Python wrapper）。
- `tesserocr` 的预编译轮子内置 Tesseract（Apache License 2.0）与
  Leptonica（BSD-2-Clause）；随包/镜像分发时保留相应版权与许可证文本。
- `tessdata_fast` 的 `chi_sim.traineddata` / `eng.traineddata` 来自
  <https://github.com/tesseract-ocr/tessdata_fast>，其仓库 LICENSE 为 Apache License 2.0；
  N-Guard 首次使用时自动下载固定 commit 的文件并用 Git blob SHA-1 校验。
- 不使用 Tesseract/Google 商标暗示背书。

## 传递依赖（按锁定版本生成清单）

典型包括：OpenCV（Apache-2.0）、NumPy（BSD-3-Clause）、Pillow（HPND）、
pyclipper（MIT）、Shapely（BSD-3-Clause）、six（MIT）等。
发布前用 `pip-licenses`/人工清单生成 `THIRD_PARTY_LICENSES`，随 OCR 包和 Docker 镜像携带。

## 商标与免责

Apache 2.0 不授予 RapidOCR、百度、PaddleOCR、Tesseract、Google 的商品名/商标使用权；
只可客观描述来源，不得暗示官方背书。所有识别结果按“现状”提供，不承诺 100% 准确；
OCR 只作为本地文字词表的辅助通道，最终处置由用户配置的词表决定。
