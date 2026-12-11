// Extract observations from the supplied pixels. No network or project filesystem access.
import Foundation
import Vision

struct TextRegion: Encodable {
    let text: String
    let confidence: Float
    let box: [Double]
}
struct Observation: Encodable {
    let textRegions: [TextRegion]
    let labels: [String]
}

let bytes = FileHandle.standardInput.readDataToEndOfFile()
let handler = VNImageRequestHandler(data: bytes)
let text = VNRecognizeTextRequest()
text.recognitionLevel = .accurate
text.recognitionLanguages = ["zh-Hans", "en-US"]
text.usesLanguageCorrection = false
try handler.perform([text])
let regions = (text.results ?? []).prefix(60).compactMap { observation -> TextRegion? in
    guard let candidate = observation.topCandidates(1).first else { return nil }
    let box = observation.boundingBox
    return TextRegion(text: String(candidate.string.prefix(240)), confidence: candidate.confidence,
                      box: [box.minX, 1 - box.maxY, box.width, box.height])
}
let classifier = VNClassifyImageRequest()
try? handler.perform([classifier])
let labels = (classifier.results ?? []).filter { $0.confidence >= 0.5 }.prefix(8).map { $0.identifier }
let output = Observation(textRegions: Array(regions), labels: labels)
FileHandle.standardOutput.write(try JSONEncoder().encode(output))
