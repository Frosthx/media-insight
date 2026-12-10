import CoreGraphics
import Foundation
import ImageIO
import Vision

struct ObsItem: Encodable {
    let text: String
    let conf: Double
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct FrameResult: Encodable {
    let file: String
    let skipped: Bool
    let obs: [ObsItem]
}

func makeGrayThumbnail(_ cgImage: CGImage, width: Int = 128, height: Int = 72) -> [UInt8]? {
    var pixels = [UInt8](repeating: 0, count: width * height)
    let colorSpace = CGColorSpaceCreateDeviceGray()
    guard let ctx = CGContext(
        data: &pixels,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: width,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.none.rawValue
    ) else { return nil }
    ctx.interpolationQuality = .low
    ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))
    return pixels
}

func meanAbsDiff(_ a: [UInt8], _ b: [UInt8], startRow: Int = 0, width: Int = 128) -> Double {
    let startIdx = startRow * width
    guard a.count == b.count, startIdx < a.count else { return 255.0 }
    var sum: Int = 0
    for i in startIdx..<a.count {
        sum += abs(Int(a[i]) - Int(b[i]))
    }
    return Double(sum) / Double(a.count - startIdx)
}

func round4(_ v: Double) -> Double {
    return (v * 10000.0).rounded() / 10000.0
}

func recognizeImage(_ cgImage: CGImage) -> [ObsItem] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US", "ja-JP"]
    request.usesLanguageCorrection = true
    request.minimumTextHeight = 0.015

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return []
    }
    guard let results = request.results else { return [] }
    var items: [ObsItem] = []
    for obs in results {
        guard let top = obs.topCandidates(1).first else { continue }
        if top.confidence < 0.40 { continue }
        let txt = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
        if txt.isEmpty { continue }
        let box = obs.boundingBox
        items.append(ObsItem(
            text: txt,
            conf: round4(Double(top.confidence)),
            x: round4(Double(box.origin.x)),
            y: round4(Double(box.origin.y)),
            w: round4(Double(box.size.width)),
            h: round4(Double(box.size.height))
        ))
    }
    return items
}

let args = CommandLine.arguments
guard args.count >= 3 else {
    fputs("Usage: vision-ocr <frames_dir> <output_json> [diff_threshold]\n", stderr)
    exit(2)
}

let framesDir = URL(fileURLWithPath: args[1], isDirectory: true)
let outputJson = URL(fileURLWithPath: args[2])
let diffThreshold = args.count >= 4 ? (Double(args[3]) ?? 2.2) : 2.2

let fm = FileManager.default
let rawFiles = (try? fm.contentsOfDirectory(at: framesDir, includingPropertiesForKeys: nil)) ?? []
let imageExts: Set<String> = ["jpg", "jpeg", "png"]
let files = rawFiles
    .filter { imageExts.contains($0.pathExtension.lowercased()) }
    .sorted { $0.lastPathComponent < $1.lastPathComponent }

// Step 1: Fast sequential thumbnail diff to mark near-identical frames
var needOCR = [Bool](repeating: true, count: files.count)
var prevThumb: [UInt8]? = nil

for i in 0..<files.count {
    autoreleasepool {
        guard let src = CGImageSourceCreateWithURL(files[i] as CFURL, nil),
              let cg = CGImageSourceCreateImageAtIndex(src, 0, nil),
              let thumb = makeGrayThumbnail(cg) else {
            return
        }
        if let prev = prevThumb {
            // Check both full frame and bottom subtitle region (rows 48..72 of 72) with tighter subtitle sensitivity
            let fullDiff = meanAbsDiff(prev, thumb, startRow: 0, width: 128)
            let bottomDiff = meanAbsDiff(prev, thumb, startRow: 48, width: 128)
            let bottomThreshold = min(diffThreshold, 1.8)
            if fullDiff < diffThreshold && bottomDiff < bottomThreshold {
                needOCR[i] = false
                return
            }
        }
        prevThumb = thumb
    }
}

// Step 2: Parallel Vision OCR on changed frames using bounded concurrency
var ocrMap = [[ObsItem]](repeating: [], count: files.count)
let lock = NSLock()
let activeIndices = (0..<files.count).filter { needOCR[$0] }
let maxWorkers = max(1, min(3, ProcessInfo.processInfo.activeProcessorCount / 2))
let sem = DispatchSemaphore(value: maxWorkers)
let group = DispatchGroup()
let queue = DispatchQueue(label: "media-insight.vision-ocr", attributes: .concurrent)

for idx in activeIndices {
    sem.wait()
    group.enter()
    queue.async {
        defer {
            sem.signal()
            group.leave()
        }
        autoreleasepool {
            guard let src = CGImageSourceCreateWithURL(files[idx] as CFURL, nil),
                  let cg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
                return
            }
            let items = recognizeImage(cg)
            lock.lock()
            ocrMap[idx] = items
            lock.unlock()
        }
    }
}
group.wait()

// Step 3: Assemble ordered frame results (skipped frames inherit previous)
var output: [FrameResult] = []
output.reserveCapacity(files.count)
var lastObs: [ObsItem] = []
for i in 0..<files.count {
    if needOCR[i] {
        lastObs = ocrMap[i]
        output.append(FrameResult(file: files[i].lastPathComponent, skipped: false, obs: lastObs))
    } else {
        output.append(FrameResult(file: files[i].lastPathComponent, skipped: true, obs: lastObs))
    }
}

let encoder = JSONEncoder()
let data = try encoder.encode(output)
try data.write(to: outputJson)
