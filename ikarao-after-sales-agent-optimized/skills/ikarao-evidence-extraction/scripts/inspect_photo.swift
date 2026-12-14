// Offline macOS Vision reference. Output is evidence for review, never a verified profile.
import Darwin
import Foundation
import ImageIO
import Vision

func region(_ rect: CGRect) -> [Double] {
    // Vision uses a bottom-left origin. Return normalized, upright top-left coordinates.
    return [Double(rect.minX), Double(1 - rect.maxY), Double(rect.width), Double(rect.height)]
}

func inspect(_ url: URL) throws -> [String: Any] {
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let metadata = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
          let width = metadata[kCGImagePropertyPixelWidth] as? Int,
          let height = metadata[kCGImagePropertyPixelHeight] as? Int,
          width > 0, height > 0, width <= 30_000_000 / height
    else { throw NSError(domain: "Unreadable image or size exceeds 30 MP", code: 1) }
    let raw = (metadata[kCGImagePropertyOrientation] as? NSNumber)?.uint32Value ?? 1
    let handler = VNImageRequestHandler(url: url, orientation: CGImagePropertyOrientation(rawValue: raw) ?? .up)
    let ocr = VNRecognizeTextRequest()
    ocr.recognitionLevel = .accurate
    ocr.usesLanguageCorrection = false
    let languages = try ocr.supportedRecognitionLanguages()
    ocr.recognitionLanguages = ["en-US", "zh-Hans", "zh-Hant"].filter { languages.contains($0) }
    let barcode = VNDetectBarcodesRequest()
    let objects = VNClassifyImageRequest()
    var out: [String: Any] = ["bounds": "normalized upright x,y,width,height from top left"]
    var unavailable = [String]()
    for (key, request) in [("ocr", ocr as VNRequest), ("barcode", barcode), ("image", objects)] {
        do { try handler.perform([request]) } catch { unavailable.append(key) }
    }
    out["failed_reads"] = unavailable
    out["text_candidates"] = (ocr.results ?? []).compactMap { box -> [String: Any]? in
        guard let text = box.topCandidates(1).first else { return nil }
        return ["text": text.string, "confidence": text.confidence, "region": region(box.boundingBox)]
    }
    out["barcode_candidates"] = (barcode.results ?? []).compactMap { item -> [String: Any]? in
        guard let value = item.payloadStringValue else { return nil }
        return ["value": value, "symbology": item.symbology.rawValue, "region": region(item.boundingBox)]
    }
    // Whole-frame labels are provisional. They cannot prove colour, a broken part, or its cause.
    out["scene_candidates"] = (objects.results ?? []).filter { $0.confidence >= 0.25 }.prefix(5).map {
        ["label": $0.identifier, "confidence": $0.confidence] as [String: Any]
    }
    out["needs_scene_review"] = true
    return out
}

guard CommandLine.arguments.count == 2 else {
    FileHandle.standardError.write(Data("usage: inspect_photo IMAGE\n".utf8))
    exit(2)
}
// Some Vision runtimes log native diagnostics to stdout. Keep the JSON stream clean.
let outputFD = dup(STDOUT_FILENO)
guard outputFD >= 0, dup2(STDERR_FILENO, STDOUT_FILENO) >= 0 else { exit(1) }
let output = FileHandle(fileDescriptor: outputFD, closeOnDealloc: true)
do {
    let result = try inspect(URL(fileURLWithPath: CommandLine.arguments[1]))
    output.write(try JSONSerialization.data(withJSONObject: result, options: [.prettyPrinted, .sortedKeys]))
} catch {
    FileHandle.standardError.write(Data("Image inspection failed.\n".utf8))
    exit(1)
}
