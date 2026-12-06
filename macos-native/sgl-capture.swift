// sgl-capture - low-latency screen capture + H.264 encode for Shramko Goggles Link (macOS).
//
// ScreenCaptureKit hands over the screen already scaled to 1920x1080 by the GPU; VideoToolbox
// encodes it in real-time mode with no frame reordering, so pictures come out in the order they go in.
// Each encoded picture is written to stdout at once as one record:
//
//     "SGLF"  u32 length (LE)  u8 flags (bit0 = keyframe)  u64 capture time in microseconds (LE)
//     <length bytes: one Annex-B access unit = AUD, SPS/PPS on keyframes, slices>
//
// The time is sampled at screen-frame arrival or when repeating the last picture. It uses
// the host clock (mach absolute time), the same clock Python's time.monotonic() reads.
//
// Build:  swiftc -O -o sgl-capture sgl-capture.swift        (see build.sh)
// Usage:  sgl-capture --fps 100 --bitrate 40000000 --display 0 --keyint 100 [--frames N] [--probe]
//         sgl-capture --list                 displays and windows that can be captured, as JSON on stdout
//         sgl-capture --list --thumbs DIR    also a small picture of each one (JPEG in DIR; macOS 14+)
//                                            the caller removes DIR when it quits: it holds a picture
//                                            of every open window (#62: the app deletes it on quit)
//         sgl-capture --window ID ...        one window (ID from --list) instead of a whole display
//         sgl-capture --zoom 1.5 ...         the centre of the display, enlarged (displays only)
//         sgl-capture --annexb ...           plain Annex-B on stdout, no SGLF record headers
//                                            (what eyepiece_pc.py reads, like ffmpeg's output)
//
// Part of Shramko Goggles Link (AGPL-3.0-or-later).

import CoreMedia
import CoreVideo
import Foundation
import ImageIO
import ScreenCaptureKit
import VideoToolbox

struct Options {
    var fps = 100
    var bitrate = 40_000_000
    var display = 0
    var window = 0                 // window ID from --list; 0 = capture the display
    var zoom = 1.0                 // > 1: only the centre of the display (1/zoom of each side)
    var annexB = false             // raw access units on stdout, without the SGLF header
    var list = false
    var thumbs = ""                // --list: folder for a small picture of every display and window
    var keyint = 100
    var width = 1920
    var height = 1080
    var frames = 0
    var probe = false
    // tuning / measurement (see bench.sh)
    var lowLatency = false         // VideoToolbox low-latency rate control: measured on an M-series
                                   // Mac it drops half the pictures and makes the rest ~30x larger
    var profile = "high"           // baseline | main | high
    var realPTS = false            // timestamps from the clock instead of frame index / fps
    var repeatFrames = true        // repeat the last picture while the screen is still
    var seconds = 0.0              // stop after this long and print a RESULT line to stderr
    var label = ""
}

/// Counters for --seconds runs: how many pictures, how long the encoder takes, how big they are.
final class Stats {
    private let lock = NSLock()
    private var captured = 0, repeated = 0, emitted = 0, bytes = 0
    private var callNanos: UInt64 = 0, latencyNanos: UInt64 = 0
    private let start = DispatchTime.now().uptimeNanoseconds

    func input(repeated isRepeat: Bool, callNanos n: UInt64) {
        lock.lock()
        if isRepeat { repeated += 1 } else { captured += 1 }
        callNanos += n
        lock.unlock()
    }

    func output(latencyNanos n: UInt64, bytes b: Int) {
        lock.lock()
        emitted += 1
        latencyNanos += n
        bytes += b
        lock.unlock()
    }

    func report(label: String) {
        lock.lock()
        let secs = max(Double(DispatchTime.now().uptimeNanoseconds - start) / 1e9, 0.001)
        let inputs = max(captured + repeated, 1)
        let outs = max(emitted, 1)
        let line = String(format: "RESULT %@  out %.1f fps | screen %.1f fps | repeats %.1f fps | encode call %.1f ms | encoder delay %.1f ms | %.0f KB/frame",
                          label, Double(emitted) / secs, Double(captured) / secs, Double(repeated) / secs,
                          Double(callNanos) / Double(inputs) / 1e6, Double(latencyNanos) / Double(outs) / 1e6,
                          Double(bytes) / Double(outs) / 1024.0)
        lock.unlock()
        logLine(line)
    }
}

let stats = Stats()

func parseOptions() -> Options {
    var o = Options()
    var it = CommandLine.arguments.dropFirst().makeIterator()
    while let a = it.next() {
        switch a {
        case "--probe": o.probe = true
        case "--fps": o.fps = Int(it.next() ?? "") ?? o.fps
        case "--bitrate": o.bitrate = Int(it.next() ?? "") ?? o.bitrate
        case "--display": o.display = Int(it.next() ?? "") ?? o.display
        case "--window": o.window = Int(it.next() ?? "") ?? o.window
        case "--zoom": o.zoom = Double(it.next() ?? "") ?? o.zoom
        case "--annexb": o.annexB = true
        case "--list": o.list = true
        case "--thumbs": o.thumbs = it.next() ?? o.thumbs
        case "--keyint": o.keyint = Int(it.next() ?? "") ?? o.keyint
        case "--width": o.width = Int(it.next() ?? "") ?? o.width
        case "--height": o.height = Int(it.next() ?? "") ?? o.height
        case "--frames": o.frames = Int(it.next() ?? "") ?? o.frames
        case "--no-lowlatency": o.lowLatency = false
        case "--lowlatency": o.lowLatency = true
        case "--profile": o.profile = it.next() ?? o.profile
        case "--pts-real": o.realPTS = true
        case "--no-repeat": o.repeatFrames = false
        case "--seconds": o.seconds = Double(it.next() ?? "") ?? o.seconds
        case "--label": o.label = it.next() ?? o.label
        default: break
        }
    }
    if o.fps < 1 { o.fps = 60 }
    if o.keyint < 1 { o.keyint = o.fps }
    if o.probe && o.frames == 0 { o.frames = 5 }
    return o
}

func logLine(_ s: String) {
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
}

func nowMicros() -> UInt64 {
    return DispatchTime.now().uptimeNanoseconds / 1000
}

func writeAll(_ bytes: [UInt8]) {
    bytes.withUnsafeBytes { buf in
        guard let base = buf.baseAddress else { return }
        var done = 0
        while done < buf.count {
            let n = write(1, base + done, buf.count - done)
            if n <= 0 { exit(0) }          // the reader went away
            done += n
        }
    }
}

final class Encoder {
    private var session: VTCompressionSession?
    private let opts: Options
    private var frameIndex: Int64 = 0
    private let outputLock = NSLock()
    private var minimumCaptureMicros: UInt64 = 0
    private var emitted = 0
    private let startCode: [UInt8] = [0, 0, 0, 1]

    init(opts: Options) throws {
        self.opts = opts
        // Optional low-latency rate control (--lowlatency); off by default, see Options.
        let lowLatency = [kVTVideoEncoderSpecification_EnableLowLatencyRateControl as String: true] as CFDictionary
        var created: VTCompressionSession?
        var status: OSStatus = -1
        if opts.lowLatency {
            status = VTCompressionSessionCreate(
                allocator: kCFAllocatorDefault, width: Int32(opts.width), height: Int32(opts.height),
                codecType: kCMVideoCodecType_H264, encoderSpecification: lowLatency,
                imageBufferAttributes: nil, compressedDataAllocator: nil,
                outputCallback: nil, refcon: nil, compressionSessionOut: &created)
        }
        if status != noErr || created == nil {
            if opts.lowLatency { logLine("low-latency encoder not available (\(status)); using the standard one") }
            created = nil
            status = VTCompressionSessionCreate(
                allocator: kCFAllocatorDefault, width: Int32(opts.width), height: Int32(opts.height),
                codecType: kCMVideoCodecType_H264, encoderSpecification: nil,
                imageBufferAttributes: nil, compressedDataAllocator: nil,
                outputCallback: nil, refcon: nil, compressionSessionOut: &created)
        }
        guard status == noErr, let s = created else {
            throw NSError(domain: "sgl-capture", code: Int(status),
                          userInfo: [NSLocalizedDescriptionKey: "cannot create the H.264 encoder (\(status))"])
        }
        session = s
        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        var level = kVTProfileLevel_H264_High_AutoLevel
        if opts.profile == "baseline" { level = kVTProfileLevel_H264_Baseline_AutoLevel }
        if opts.profile == "main" { level = kVTProfileLevel_H264_Main_AutoLevel }
        if set(kVTCompressionPropertyKey_ProfileLevel, level) != noErr {
            set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_Main_AutoLevel)
        }
        set(kVTCompressionPropertyKey_MaxKeyFrameInterval, NSNumber(value: opts.keyint))
        set(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: opts.fps))
        set(kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: opts.bitrate))
        // Newer systems only; passed by name so this still compiles against older SDKs, ignored if unknown.
        set("ReferenceBufferCount" as CFString, NSNumber(value: 1))
        set("PrioritizeEncodingSpeedOverQuality" as CFString, kCFBooleanTrue)
        set("MaxFrameDelayCount" as CFString, NSNumber(value: 0))
        VTCompressionSessionPrepareToEncodeFrames(s)
    }

    @discardableResult
    private func set(_ key: CFString, _ value: CFTypeRef) -> OSStatus {
        guard let s = session else { return -1 }
        return VTSessionSetProperty(s, key: key, value: value)
    }

    func encode(_ pixelBuffer: CVPixelBuffer, captureMicros: UInt64, isRepeat: Bool = false) {
        guard let s = session else { return }
        let began = DispatchTime.now().uptimeNanoseconds
        var pts = CMTime(value: frameIndex, timescale: CMTimeScale(opts.fps))
        if opts.realPTS {
            pts = CMTime(value: Int64(began / 1000), timescale: 1_000_000)
        }
        var props: CFDictionary?
        if frameIndex % Int64(opts.keyint) == 0 {
            props = [kVTEncodeFrameOptionKey_ForceKeyFrame as String: true] as CFDictionary
        }
        frameIndex += 1
        let status = VTCompressionSessionEncodeFrame(
            s, imageBuffer: pixelBuffer, presentationTimeStamp: pts, duration: CMTime.invalid,
            frameProperties: props, infoFlagsOut: nil
        ) { [weak self] status, _, sampleBuffer in
            guard status == noErr, let sb = sampleBuffer, let me = self else { return }
            me.emit(sb, captureMicros: captureMicros, began: began)
        }
        stats.input(repeated: isRepeat, callNanos: DispatchTime.now().uptimeNanoseconds - began)
        if status != noErr {
            logLine("encode failed: \(status)")
        }
    }

    private func emit(_ sb: CMSampleBuffer, captureMicros: UInt64, began: UInt64) {
        // Keep timestamp assignment and the complete stdout write in the same order.
        outputLock.lock()
        defer { outputLock.unlock() }

        var key = true
        if let list = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[CFString: Any]],
           let first = list.first,
           let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool, notSync {
            key = false
        }
        guard let block = CMSampleBufferGetDataBuffer(sb) else { return }
        let total = CMBlockBufferGetDataLength(block)
        if total <= 0 { return }
        var data = [UInt8](repeating: 0, count: total)
        if CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: total, destination: &data) != noErr { return }

        var out = [UInt8]()
        out.reserveCapacity(total + 128)
        out += [0, 0, 0, 1, 0x09, 0xF0]                       // access unit delimiter
        var nalLength: Int32 = 4
        if let fmt = CMSampleBufferGetFormatDescription(sb) {
            var count = 0
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                fmt, parameterSetIndex: 0, parameterSetPointerOut: nil, parameterSetSizeOut: nil,
                parameterSetCountOut: &count, nalUnitHeaderLengthOut: &nalLength)
            if key {
                for i in 0..<count {                           // SPS, PPS in front of every keyframe
                    var p: UnsafePointer<UInt8>?
                    var n = 0
                    let st = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                        fmt, parameterSetIndex: i, parameterSetPointerOut: &p, parameterSetSizeOut: &n,
                        parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil)
                    if st == noErr, let p = p, n > 0 {
                        out += startCode
                        out += UnsafeBufferPointer(start: p, count: n)
                    }
                }
            }
        }
        let header = Int(nalLength) > 0 && Int(nalLength) <= 4 ? Int(nalLength) : 4
        var off = 0
        while off + header <= total {                          // length-prefixed NAL units -> start codes
            var len = 0
            for k in 0..<header { len = (len << 8) | Int(data[off + k]) }
            off += header
            if len <= 0 || off + len > total { break }
            let type = data[off] & 0x1F
            if type != 9 && type != 7 && type != 8 {           // our own AUD / SPS / PPS are already in
                out += startCode
                out += data[off..<(off + len)]
            }
            off += len
        }

        if opts.annexB {
            writeAll(out)
        } else {
            var record = [UInt8]()
            record.reserveCapacity(out.count + 17)
            record += Array("SGLF".utf8)
            var length = UInt32(out.count).littleEndian
            withUnsafeBytes(of: &length) { record += $0 }
            record.append(key ? 1 : 0)
            // Uptime is converted from UInt64 nanoseconds, leaving room for the microsecond step.
            let orderedMicros = max(captureMicros, minimumCaptureMicros)
            minimumCaptureMicros = orderedMicros + 1
            var stamp = orderedMicros.littleEndian
            withUnsafeBytes(of: &stamp) { record += $0 }
            record += out
            writeAll(record)
        }
        stats.output(latencyNanos: DispatchTime.now().uptimeNanoseconds - began, bytes: out.count)

        emitted += 1
        if opts.frames > 0 && emitted >= opts.frames { exit(0) }
    }
}

@available(macOS 12.3, *)
final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    private let encoder: Encoder
    private let opts: Options
    private var stream: SCStream?
    private let queue = DispatchQueue(label: "sgl.capture", qos: .userInteractive)
    private var lastBuffer: CVPixelBuffer?
    private var lastEncodeNanos: UInt64 = 0
    private var timer: DispatchSourceTimer?

    init(encoder: Encoder, opts: Options) {
        self.encoder = encoder
        self.opts = opts
    }

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard !content.displays.isEmpty else {
            throw NSError(domain: "sgl-capture", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display found"])
        }
        let display = content.displays[min(max(opts.display, 0), content.displays.count - 1)]
        var filter = SCContentFilter(display: display, excludingWindows: [])
        var what = "display \(display.displayID) (\(display.width)x\(display.height) points)"
        let cfg = SCStreamConfiguration()
        if opts.window != 0 {
            // One window, wherever it is and whatever covers it. It is scaled to fit 1920x1080 and
            // keeps its shape; the rest of the picture is black.
            guard let w = content.windows.first(where: { Int($0.windowID) == opts.window }) else {
                throw NSError(domain: "sgl-capture", code: 7, userInfo: [NSLocalizedDescriptionKey:
                    "window \(opts.window) not found (closed, minimised or on another desktop?)"])
            }
            filter = SCContentFilter(desktopIndependentWindow: w)
            what = "window \(w.windowID) \"\(w.title ?? "")\" of \(w.owningApplication?.applicationName ?? "?") "
                + "(\(Int(w.frame.width))x\(Int(w.frame.height)) points)"
        } else if opts.zoom > 1.0 {
            let w = Double(display.width) / opts.zoom, h = Double(display.height) / opts.zoom
            cfg.sourceRect = CGRect(x: (Double(display.width) - w) / 2, y: (Double(display.height) - h) / 2,
                                    width: w, height: h)
        }
        cfg.width = opts.width
        cfg.height = opts.height
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(opts.fps))
        cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        cfg.queueDepth = 3
        cfg.showsCursor = true
        cfg.backgroundColor = CGColor.black
        if #available(macOS 13.0, *) {
            cfg.scalesToFit = true
        }
        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        try await s.startCapture()
        stream = s
        logLine("capturing \(what) -> \(opts.width)x\(opts.height) at up to \(opts.fps) fps")

        // The system only delivers frames when the screen changes. Repeat the last one when it has
        // been quiet for two frame intervals, so the goggles keep receiving a steady stream.
        let interval = 1.0 / Double(opts.fps)
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + interval, repeating: interval, leeway: .milliseconds(1))
        t.setEventHandler { [weak self] in
            guard let me = self, me.opts.repeatFrames, let buffer = me.lastBuffer else { return }
            let now = DispatchTime.now().uptimeNanoseconds
            if now &- me.lastEncodeNanos >= UInt64(interval * 2.0 * 1_000_000_000) {
                me.lastEncodeNanos = now
                me.encoder.encode(buffer, captureMicros: now / 1000, isRepeat: true)
            }
        }
        t.resume()
        timer = t
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        let arrivalMicros = nowMicros()
        guard type == .screen, CMSampleBufferIsValid(sampleBuffer) else { return }
        if let list = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
           let raw = list.first?[.status] as? Int,
           let status = SCFrameStatus(rawValue: raw), status != .complete {
            return                                             // idle / blank / suspended: no new picture
        }
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        lastBuffer = pixelBuffer
        lastEncodeNanos = DispatchTime.now().uptimeNanoseconds
        encoder.encode(pixelBuffer, captureMicros: arrivalMicros)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        logLine("screen capture stopped: \(error.localizedDescription)"
                + (opts.window != 0 ? " (was the window closed?)" : ""))
        exit(3)
    }
}

/// One still picture of a display or window, at most 640 points wide, written as JPEG. Returns the
/// path, or nil when it could not be made (macOS 13: no screenshot call; the list then has no pictures).
@available(macOS 12.3, *)
func thumbnail(_ filter: SCContentFilter, width: Int, height: Int, to path: String) async -> String? {
    guard #available(macOS 14.0, *), width > 0, height > 0 else { return nil }
    let cfg = SCStreamConfiguration()
    let scale = min(1.0, 640.0 / Double(width))
    cfg.width = max(Int(Double(width) * scale), 2)
    cfg.height = max(Int(Double(height) * scale), 2)
    cfg.showsCursor = false
    guard let image = try? await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg),
          let dest = CGImageDestinationCreateWithURL(URL(fileURLWithPath: path) as CFURL,
                                                     "public.jpeg" as CFString, 1, nil) else { return nil }
    CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: 0.8] as CFDictionary)
    return CGImageDestinationFinalize(dest) ? path : nil
}

/// --list: what can be captured, as one JSON object on stdout:
///   {"displays": [{"index": 0, "id": 1, "width": 3440, "height": 1440}],
///    "windows":  [{"id": 1234, "app": "Safari", "title": "Apple", "width": 1200, "height": 800}]}
/// Windows: normal application windows on the current desktop, at least 160x120 points, front to back
/// as the system lists them.
@available(macOS 12.3, *)
func listContent() async throws {
    let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
    let me = ProcessInfo.processInfo.processIdentifier
    let thumbs = options.thumbs
    var displays = [[String: Any]]()
    for (i, d) in content.displays.enumerated() {
        var item: [String: Any] = ["index": i, "id": Int(d.displayID), "width": d.width, "height": d.height]
        if !thumbs.isEmpty, let path = await thumbnail(SCContentFilter(display: d, excludingWindows: []),
                                                       width: d.width, height: d.height,
                                                       to: "\(thumbs)/display-\(i).jpg") {
            item["thumb"] = path
        }
        displays.append(item)
    }
    var windows = [[String: Any]]()
    for w in content.windows {
        guard w.windowLayer == 0, w.isOnScreen, let app = w.owningApplication, app.processID != me,
              w.frame.width >= 160, w.frame.height >= 120 else { continue }
        var item: [String: Any] = ["id": Int(w.windowID), "app": app.applicationName, "title": w.title ?? "",
                                   "width": Int(w.frame.width), "height": Int(w.frame.height)]
        if !thumbs.isEmpty, let path = await thumbnail(SCContentFilter(desktopIndependentWindow: w),
                                                       width: Int(w.frame.width), height: Int(w.frame.height),
                                                       to: "\(thumbs)/window-\(w.windowID).jpg") {
            item["thumb"] = path
        }
        windows.append(item)
    }
    let data = try JSONSerialization.data(withJSONObject: ["displays": displays, "windows": windows])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}

// ---- main ---------------------------------------------------------------------------------------

signal(SIGPIPE, SIG_IGN)
let options = parseOptions()
/// Objects that must live until exit (SCStream does not retain its outputs).
var keepAlive: [AnyObject] = []

if #available(macOS 12.3, *), options.list {
    Task {
        do {
            try await listContent()
            exit(0)
        } catch {
            logLine("cannot list displays and windows: \(error.localizedDescription) "
                    + "(allow Screen Recording for this app in System Settings > Privacy & Security)")
            exit(2)
        }
    }
    dispatchMain()
} else if #available(macOS 12.3, *) {
    do {
        let encoder = try Encoder(opts: options)
        let capture = Capture(encoder: encoder, opts: options)
        // SCStream holds its stream output weakly and nothing else here keeps `capture` once the Task
        // below finishes, so without this the output is freed right after start and no frame arrives.
        keepAlive = [encoder, capture]
        Task {
            do {
                try await capture.start()
            } catch {
                if (error as NSError).domain == "sgl-capture" {
                    logLine("cannot start screen capture: \(error.localizedDescription)")
                } else {
                    logLine("cannot start screen capture: \(error.localizedDescription) "
                            + "(allow Screen Recording for this app in System Settings > Privacy & Security)")
                }
                exit(2)
            }
        }
        if options.seconds > 0 {
            DispatchQueue.global().asyncAfter(deadline: .now() + options.seconds) {
                stats.report(label: options.label)
                exit(0)
            }
        }
        if options.probe {
            DispatchQueue.global().asyncAfter(deadline: .now() + 10) {
                logLine("probe: no frames within 10 s")
                exit(4)
            }
        }
        dispatchMain()
    } catch {
        logLine(error.localizedDescription)
        exit(5)
    }
} else {
    logLine("the native capture helper needs macOS 12.3 or newer")
    exit(6)
}
