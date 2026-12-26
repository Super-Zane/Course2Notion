"""Local Vision OCR for PDF, Word and slide images. No network or external binaries."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

REV = "vision-de-zh-2"


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _recognize(image):
    import objc
    from Foundation import NSDictionary, NSBundle
    if not NSBundle.bundleWithPath_("/System/Library/Frameworks/Vision.framework").load():
        raise RuntimeError("无法加载 Apple Vision")
    req = objc.lookUpClass("VNRecognizeTextRequest").alloc().init()
    req.setRecognitionLevel_(0)
    req.setRecognitionLanguages_(["de-DE", "en-US", "zh-Hans"])
    req.setUsesLanguageCorrection_(True)
    req.setMinimumTextHeight_(0.003)
    handler = objc.lookUpClass("VNImageRequestHandler").alloc().initWithCGImage_options_(
        image, NSDictionary.dictionary())
    result = handler.performRequests_error_([req], objc.NULL)
    if not (result[0] if isinstance(result, tuple) else result):
        raise RuntimeError("Apple Vision 识别失败，未取得有效结果")
    lines = []
    for hit in req.results() or []:
        best = hit.topCandidates_(1)[0]
        (x, y), (w, h) = hit.boundingBox()
        lines.append({"text": str(best.string()), "score": round(best.confidence(), 3),
                      "box": [round(c, 5) for c in (x, 1-y-h, w, h)]})
    return lines


def pdf_ocr(path, number, clean=False):
    import Quartz as Q
    import objc
    from Foundation import NSURL
    with objc.autorelease_pool():
        doc = Q.PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(str(path.resolve())))
        if not doc or number > doc.pageCount():
            raise RuntimeError(f"PDFKit 无法打开第 {number} 页")
        page = doc.pageAtIndex_(number - 1)
        if clean:
            # The PDFDocument is never saved. Overlay text/ink is collected separately.
            for ann in list(page.annotations()):
                page.removeAnnotation_(ann)
        thumb = page.thumbnailOfSize_forBox_((3200, 3200), 1)
        cg = thumb.CGImageForProposedRect_context_hints_(None, None, None)[0]
        return _recognize(cg)


def image_ocr(blob):
    import Quartz as Q
    import objc
    from Foundation import NSData
    with objc.autorelease_pool():
        data = NSData.dataWithBytes_length_(blob, len(blob))
        src = Q.CGImageSourceCreateWithData(data, None)
        if not src:
            raise ValueError("图片格式暂不支持")
        options = {Q.kCGImageSourceCreateThumbnailFromImageAlways: True,
                   Q.kCGImageSourceThumbnailMaxPixelSize: 3200,
                   Q.kCGImageSourceCreateThumbnailWithTransform: True}
        return _recognize(Q.CGImageSourceCreateThumbnailAtIndex(src, 0, options))


def cached(cache, key, run):
    """Cache successful recognitions by input hash, page and rendering strategy."""
    if cache is None:
        return run()
    path = cache / (REV + "-" + key + ".json")
    if path.is_file():
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
            if result and all(isinstance(r["text"], str) and len(r["box"]) == 4
                              and 0 <= r["score"] <= 1 for r in result):
                return result
        except (KeyError, TypeError, ValueError, OSError):
            pass
    result = run()
    if result:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache, mode="w", encoding="utf-8", delete=False) as f:
            json.dump(result, f, ensure_ascii=False)
        os.replace(f.name, path)
    return result
