import Foundation
import Vision
import AppKit
let url = URL(fileURLWithPath: CommandLine.arguments[1])
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.automaticallyDetectsLanguage = true
let handler = VNImageRequestHandler(url: url, options: [:])
do {
    try handler.perform([request])
    let observations = request.results ?? []
    let rows = observations.compactMap { observation -> [String: Any]? in
        guard let value = observation.topCandidates(1).first else { return nil }
        return ["text": value.string, "confidence": value.confidence]
    }
    let value = try JSONSerialization.data(withJSONObject: rows)
    FileHandle.standardOutput.write(value)
} catch {
    FileHandle.standardError.write(Data("OCR failed".utf8))
    exit(1)
}
