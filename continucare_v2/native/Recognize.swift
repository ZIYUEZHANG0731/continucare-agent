import Foundation
import ImageIO
import UniformTypeIdentifiers
import Vision

struct Recognition: Encodable {
    let text: String
    let lines: Int
    let uncertain: Int
    let truncated: Bool
}

let maxBytes = 8 * 1024 * 1024
let accepted = [UTType.png, .jpeg, .heic, .heif]

func recognize() throws -> Recognition {
    let data = try FileHandle.standardInput.read(upToCount: maxBytes + 1) ?? Data()
    guard !data.isEmpty && data.count <= maxBytes,
          let source = CGImageSourceCreateWithData(data as CFData, nil),
          CGImageSourceGetCount(source) == 1,
          let imageType = CGImageSourceGetType(source),
          let type = UTType(imageType as String),
          accepted.contains(where: { type.conforms(to: $0) }),
          let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
          let width = properties[kCGImagePropertyPixelWidth] as? Int,
          let height = properties[kCGImagePropertyPixelHeight] as? Int,
          (1...10000).contains(width), (1...10000).contains(height),
          width * height <= 36_000_000 else {
        throw CocoaError(.fileReadCorruptFile)
    }

    let options: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: 2800,
        kCGImageSourceShouldCacheImmediately: true,
    ]
    guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
        throw CocoaError(.fileReadCorruptFile)
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    let supported = try request.supportedRecognitionLanguages()
    request.recognitionLanguages = ["zh-Hans", "en-US"].filter(supported.contains)
    try VNImageRequestHandler(cgImage: image).perform([request])

    let rows = (request.results ?? [])
        .sorted { $0.boundingBox.midY > $1.boundingBox.midY }
        .compactMap { $0.topCandidates(1).first }
    let bodies = rows.map(\.string).filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    let full = bodies.joined(separator: "\n")
    return Recognition(
        text: String(full.prefix(4000)), lines: bodies.count,
        uncertain: rows.filter { $0.confidence < 0.6 }.count, truncated: full.count > 4000
    )
}

do {
    let output = try JSONEncoder().encode(recognize())
    FileHandle.standardOutput.write(output)
} catch {
    exit(65)
}
