import Foundation
import Combine
import Photos
import UniformTypeIdentifiers

enum TransferError: LocalizedError {
    case invalidServer
    case invalidResponse
    case http(Int, String)
    case photosPermission
    case invalidAsset
    case noFiles
    case incompleteLivePhoto

    var errorDescription: String? {
        switch self {
        case .invalidServer:
            return "Enter a valid desktop server address"
        case .invalidResponse:
            return "The desktop server returned an invalid response"
        case .http(let code, let message):
            return "Server error \(code)\n\(message)"
        case .photosPermission:
            return "Allow photo library access in Settings to save received files"
        case .invalidAsset:
            return "The original asset could not be exported or saved"
        case .noFiles:
            return "No photos or videos were found"
        case .incompleteLivePhoto:
            return "A Live Photo is missing its photo or video part"
        }
    }
}

struct OutgoingItem: Decodable {
    let name: String
    let size: Int64
}

struct OutgoingResponse: Decodable {
    let items: [OutgoingItem]
}

struct ExportedFile {
    let url: URL
    let filename: String
    let contentType: String
}

private final class PhotoChangeState: @unchecked Sendable {
    var failed = false
}

@MainActor
final class TransferManager: ObservableObject {
    @Published var serverURL = UserDefaults.standard.string(forKey: "transferServer") ?? ""
    @Published var token = ""
    @Published var status = "Enter the desktop server address and token"
    @Published var isBusy = false

    private let session: URLSession

    init(session: URLSession = .shared) {
        self.session = session
    }

    func checkConnection() async {
        guard !isBusy else { return }
        isBusy = true
        status = "Checking connection…"
        defer { isBusy = false }
        do {
            let items = try await fetchOutgoing()
            UserDefaults.standard.set(serverURL, forKey: "transferServer")
            status = "Connected. Pending files: \(items.count)"
        } catch {
            status = error.localizedDescription
        }
    }

    @discardableResult
    func sendAssets(_ assets: [PHAsset]) async -> Bool {
        guard !isBusy else { return false }
        guard !assets.isEmpty else {
            status = TransferError.noFiles.localizedDescription
            return false
        }
        isBusy = true
        defer { isBusy = false }
        return await performSend(assets)
    }

    @discardableResult
    func sendAllAssets() async -> Bool {
        guard !isBusy else { return false }
        isBusy = true
        status = "Loading photo library…"
        defer { isBusy = false }
        guard await requestLibraryAccess() else { return false }
        let assets = fetchAllAssets()
        guard !assets.isEmpty else {
            status = TransferError.noFiles.localizedDescription
            return false
        }
        return await performSend(assets)
    }

    func requestLibraryAccess() async -> Bool {
        let access = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        if access == .authorized || access == .limited { return true }
        status = "Allow photo library access in Settings to send files"
        return false
    }

    private func performSend(_ assets: [PHAsset]) async -> Bool {
        var uploaded = 0
        var livePhotos = 0
        var stillOnly = 0
        for (index, asset) in assets.enumerated() {
            status = "Exporting \(index + 1) of \(assets.count)…"
            do {
                if try await exportAndUpload(asset) {
                    livePhotos += 1
                } else if asset.mediaSubtypes.contains(.photoLive) {
                    stillOnly += 1
                }
                uploaded += 1
            } catch {
                status = "Export failed at item \(index + 1): \(error.localizedDescription)"
                return false
            }
        }
        status = "Uploaded \(uploaded) item(s), including \(livePhotos) Live Photo(s)"
        if stillOnly > 0 {
            status += "; \(stillOnly) Live Photo(s) had no video and were sent as still photos"
        }
        return true
    }

    private func fetchAllAssets() -> [PHAsset] {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: true)]
        let images = PHAsset.fetchAssets(with: .image, options: options)
        let videos = PHAsset.fetchAssets(with: .video, options: options)
        var assets: [PHAsset] = []
        for result in [images, videos] {
            for index in 0..<result.count {
                assets.append(result.object(at: index))
            }
        }
        return assets
    }

    /// Returns true when the asset was sent as a Live Photo pair.
    private func exportAndUpload(_ asset: PHAsset) async throws -> Bool {
        let resources = PHAssetResource.assetResources(for: asset)
        let isVideo = asset.mediaType == .video
        let primaryType: PHAssetResourceType = isVideo ? .video : .photo
        let fallbackType: PHAssetResourceType = isVideo ? .fullSizeVideo : .fullSizePhoto
        guard let main = resources.first(where: { $0.type == primaryType })
                ?? resources.first(where: { $0.type == fallbackType }) else {
            throw TransferError.invalidAsset
        }
        var motion: PHAssetResource?
        if !isVideo {
            motion = resources.first(where: { $0.type == .pairedVideo })
                ?? resources.first(where: { $0.type == .fullSizePairedVideo })
        }
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        // Both halves of a Live Photo share a marker, so the receiver can pair them.
        let marker = motion == nil
            ? ""
            : "__live-" + UUID().uuidString.replacingOccurrences(of: "-", with: "")
        let mainFile = try await export(main, to: directory, marker: marker)
        var files = [mainFile]
        if let motion = motion {
            let motionFile = try await export(motion, to: directory, marker: marker)
            files.append(motionFile)
        }
        try await upload(files)
        return motion != nil
    }

    private func export(_ resource: PHAssetResource, to directory: URL, marker: String) async throws -> ExportedFile {
        let original = resource.originalFilename as NSString
        let type = UTType(resource.uniformTypeIdentifier)
        let pathExtension = original.pathExtension.isEmpty
            ? (type?.preferredFilenameExtension ?? "dat")
            : original.pathExtension
        let filename = "\(original.deletingPathExtension)\(marker).\(pathExtension)"
        let fileURL = directory.appendingPathComponent(filename)
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = true
        try await writeResource(resource, options: options, to: fileURL)
        return ExportedFile(
            url: fileURL,
            filename: filename,
            contentType: type?.preferredMIMEType ?? "application/octet-stream"
        )
    }

    private func writeResource(_ resource: PHAssetResource, options: PHAssetResourceRequestOptions, to fileURL: URL) async throws {
        guard FileManager.default.createFile(atPath: fileURL.path, contents: nil) else {
            throw TransferError.invalidAsset
        }
        let output = try FileHandle(forWritingTo: fileURL)
        let lock = NSLock()
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            PHAssetResourceManager.default().requestData(for: resource, options: options) { data in
                lock.lock()
                output.write(data)
                lock.unlock()
            } completionHandler: { error in
                lock.lock()
                try? output.close()
                lock.unlock()
                if let error = error {
                    continuation.resume(throwing: error)
                } else {
                    continuation.resume(returning: ())
                }
            }
        }
    }

    func receivePending() async {
        guard !isBusy else { return }
        isBusy = true
        status = "Checking for pending files…"
        defer { isBusy = false }
        do {
            let items = try await fetchOutgoing()
            guard !items.isEmpty else {
                status = "No pending files on the computer"
                return
            }
            var saved = 0
            var failed = 0
            var lastError = ""
            let groups = Dictionary(grouping: items, by: { livePhotoKey($0.name) ?? $0.name })
            for (index, key) in groups.keys.sorted().enumerated() {
                let group = groups[key] ?? []
                status = "Receiving \(index + 1) of \(groups.count)…"
                do {
                    try await receive(group)
                    saved += 1
                } catch {
                    failed += 1
                    lastError = error.localizedDescription
                }
            }
            status = "Saved \(saved) item(s) to Photos"
            if failed > 0 {
                status += "; \(failed) failed and stayed on the computer. \(lastError)"
            }
        } catch {
            status = error.localizedDescription
        }
    }

    private func livePhotoKey(_ name: String) -> String? {
        let stem = (name as NSString).deletingPathExtension
        guard let range = stem.range(of: "__live-", options: .backwards) else { return nil }
        return String(stem[range.lowerBound...])
    }

    private func baseURL() throws -> URL {
        let raw = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { throw TransferError.invalidServer }
        let withScheme = raw.lowercased().hasPrefix("http://") || raw.lowercased().hasPrefix("https://")
            ? raw
            : "http://" + raw
        let trimmed = withScheme.hasSuffix("/") ? String(withScheme.dropLast()) : withScheme
        guard let url = URL(string: trimmed), url.host != nil, url.scheme != nil else {
            throw TransferError.invalidServer
        }
        return url
    }

    private func endpoint(_ path: String, name: String? = nil) throws -> URL {
        guard var components = URLComponents(url: try baseURL(), resolvingAgainstBaseURL: false) else {
            throw TransferError.invalidServer
        }
        components.path = path
        if let name = name {
            components.queryItems = [URLQueryItem(name: "name", value: name)]
            // The server reads a literal "+" in a query as a space.
            components.percentEncodedQuery = components.percentEncodedQuery?
                .replacingOccurrences(of: "+", with: "%2B")
        }
        guard let url = components.url else { throw TransferError.invalidServer }
        return url
    }

    private func request(_ url: URL, method: String = "GET") -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = 120
        request.setValue(token, forHTTPHeaderField: "X-Transfer-Token")
        return request
    }

    private func ensureResponse(_ response: URLResponse, data: Data = Data()) throws {
        guard let http = response as? HTTPURLResponse else { throw TransferError.invalidResponse }
        guard (200..<300).contains(http.statusCode) else {
            let message = String(data: data, encoding: .utf8) ?? ""
            throw TransferError.http(http.statusCode, message)
        }
    }

    private func fetchOutgoing() async throws -> [OutgoingItem] {
        let url = try endpoint("/api/outgoing")
        let (data, response) = try await session.data(for: request(url))
        try ensureResponse(response, data: data)
        do {
            return try JSONDecoder().decode(OutgoingResponse.self, from: data).items
        } catch {
            throw TransferError.invalidResponse
        }
    }

    private func upload(_ files: [ExportedFile]) async throws {
        let boundary = "----iPhonePhotoTransfer\(UUID().uuidString)"
        let multipartURL = try makeMultipartFile(files: files, boundary: boundary)
        defer { try? FileManager.default.removeItem(at: multipartURL.deletingLastPathComponent()) }
        let url = try endpoint("/upload")
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 120
        request.setValue(token, forHTTPHeaderField: "X-Transfer-Token")
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await session.upload(for: request, fromFile: multipartURL)
        try ensureResponse(response, data: data)
    }

    private func makeMultipartFile(files: [ExportedFile], boundary: String) throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let target = directory.appendingPathComponent("body")
        guard FileManager.default.createFile(atPath: target.path, contents: nil) else {
            throw TransferError.invalidAsset
        }
        let output = try FileHandle(forWritingTo: target)
        defer { try? output.close() }
        for file in files {
            let filename = file.filename
                .replacingOccurrences(of: "\\", with: "_")
                .replacingOccurrences(of: "\"", with: "_")
                .replacingOccurrences(of: "\r", with: "_")
                .replacingOccurrences(of: "\n", with: "_")
            let header = "--\(boundary)\r\nContent-Disposition: form-data; name=\"photos\"; filename=\"\(filename)\"\r\nContent-Type: \(file.contentType)\r\n\r\n"
            output.write(Data(header.utf8))
            let input = try FileHandle(forReadingFrom: file.url)
            defer { try? input.close() }
            while true {
                let data = input.readData(ofLength: 1024 * 1024)
                if data.isEmpty { break }
                output.write(data)
            }
            output.write(Data("\r\n".utf8))
        }
        output.write(Data("--\(boundary)--\r\n".utf8))
        return target
    }

    private func receive(_ group: [OutgoingItem]) async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        var photo: URL?
        var video: URL?
        for item in group {
            let contentURL = try endpoint("/api/outgoing/content", name: item.name)
            let (downloadedURL, response) = try await session.download(for: request(contentURL))
            try ensureResponse(response)
            let fileURL = directory.appendingPathComponent(item.name)
            try FileManager.default.moveItem(at: downloadedURL, to: fileURL)
            if isVideo(name: item.name) {
                video = fileURL
            } else {
                photo = fileURL
            }
        }

        if let first = group.first, livePhotoKey(first.name) != nil {
            guard group.count == 2, let photo = photo, let video = video else {
                throw TransferError.incompleteLivePhoto
            }
            try await saveLivePhoto(photo: photo, video: video)
        } else if let fileURL = photo ?? video {
            try await saveToPhotos(fileURL: fileURL, isVideo: video != nil)
        }

        for item in group {
            let acknowledgementURL = try endpoint("/api/outgoing/ack", name: item.name)
            let (_, response) = try await session.data(for: request(acknowledgementURL, method: "POST"))
            try ensureResponse(response)
        }
    }

    nonisolated private func saveLivePhoto(photo: URL, video: URL) async throws {
        try await ensurePhotosAccess()
        try await PHPhotoLibrary.shared().performChanges {
            let request = PHAssetCreationRequest.forAsset()
            request.addResource(with: .photo, fileURL: photo, options: nil)
            request.addResource(with: .pairedVideo, fileURL: video, options: nil)
        }
    }

    private func isVideo(name: String) -> Bool {
        let extensions: Set<String> = ["mov", "mp4", "m4v", "avi", "quicktime", "hevc"]
        return extensions.contains((name as NSString).pathExtension.lowercased())
    }

    private func saveToPhotos(fileURL: URL, isVideo: Bool) async throws {
        try await ensurePhotosAccess()
        try await performPhotoLibraryChange(fileURL: fileURL, isVideo: isVideo)
    }

    private func performPhotoLibraryChange(fileURL: URL, isVideo: Bool) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            let state = PhotoChangeState()
            PHPhotoLibrary.shared().performChanges({
                let request: PHAssetChangeRequest?
                if isVideo {
                    request = PHAssetChangeRequest.creationRequestForAssetFromVideo(atFileURL: fileURL)
                } else {
                    request = PHAssetChangeRequest.creationRequestForAssetFromImage(atFileURL: fileURL)
                }
                if request == nil {
                    state.failed = true
                }
            }) { success, error in
                if state.failed {
                    continuation.resume(throwing: TransferError.invalidAsset)
                } else if let error = error {
                    continuation.resume(throwing: error)
                } else if !success {
                    continuation.resume(throwing: TransferError.invalidAsset)
                } else {
                    continuation.resume(returning: ())
                }
            }
        }
    }

    private func ensurePhotosAccess() async throws {
        let current = PHPhotoLibrary.authorizationStatus(for: .addOnly)
        if current == .authorized || current == .limited { return }
        if current == .notDetermined {
            let requested = await withCheckedContinuation { (continuation: CheckedContinuation<PHAuthorizationStatus, Never>) in
                PHPhotoLibrary.requestAuthorization(for: .addOnly) { status in
                    continuation.resume(returning: status)
                }
            }
            if requested == .authorized || requested == .limited { return }
        }
        throw TransferError.photosPermission
    }
}
