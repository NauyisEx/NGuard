# OCR 引擎及依赖许可证说明

N-Guard 基础发行包不包含 OCR 引擎。用户在控制台选择引擎后，插件会从已配置的 Python 包索引下载对应软件包。引擎依赖和版本由当前发行包中的安装配置指定：

| 引擎 | 当前配置的软件包 | 上游声明的许可证 |
| --- | --- | --- |
| RapidOCR | `rapidocr==3.10.0`、`onnxruntime==1.31.1` | RapidOCR 为 Apache-2.0，ONNX Runtime 为 MIT。RapidOCR 项目另有模型来源及模型许可说明。 |
| PaddleOCR | `paddleocr==3.7.0`、`paddlepaddle==3.3.1` | PaddleOCR 和 PaddlePaddle 上游声明为 Apache-2.0。具体模型权重和下载来源以对应上游说明为准。 |
| Tesseract | `tesserocr==2.12.0` | `tesserocr` Python 封装为 MIT。预编译 wheel 包含的 Tesseract 和 Leptonica 各自适用其上游许可证。Tesseract 为 Apache-2.0，Leptonica 为 BSD 系列许可证。 |

Tesseract 使用的 `chi_sim` 和 `eng` 语言数据由 `tessdata_fast` 项目提供，该项目声明使用 Apache-2.0。RapidOCR 注册的 OCR 模型也应依据其当前模型许可证和来源说明核对。

## 上游许可证与来源

- [RapidOCR 源码许可证](https://github.com/RapidAI/RapidOCR/blob/main/LICENSE)
- [RapidOCR 模型许可和归属说明](https://github.com/RapidAI/RapidOCR/blob/main/python/MODEL_LICENSES.md)
- [ONNX Runtime 许可证](https://github.com/microsoft/onnxruntime/blob/main/LICENSE)
- [PaddleOCR 许可证](https://github.com/PaddlePaddle/PaddleOCR/blob/main/LICENSE)
- [PaddlePaddle 许可证](https://github.com/PaddlePaddle/Paddle/blob/develop/LICENSE)
- [tesserocr 项目与许可证信息](https://pypi.org/project/tesserocr/2.12.0/)
- [Tesseract 许可证说明](https://github.com/tesseract-ocr/tesseract#license)
- [Leptonica 上游许可证](https://github.com/DanBloomberg/leptonica/blob/master/README.md)
- [tessdata_fast 许可证](https://github.com/tesseract-ocr/tessdata_fast/blob/main/LICENSE)

OCR 引擎安装时还会安装其传递依赖。本文只列出直接组件及主要模型数据的许可证摘要，不构成完整的依赖清单。若重新分发 OCR 引擎、模型或依赖，请随实际分发内容提供相应许可证和归属声明，并按所选版本重新核对上游要求。N-Guard 项目名称和说明不代表上述项目的官方背书。
