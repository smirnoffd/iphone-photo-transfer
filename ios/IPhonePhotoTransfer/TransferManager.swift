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
    case livePhotoNotSupported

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
        case .livePhotoNotSupported:
            return "Live Photos require separate pairing and were skipped"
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
    let isVideo: Bool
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
        var skipped = 0
        for (index, asset) in assets.enumerated() {
            status = "Exporting \(index + 1) of \(assets.count)…"
            do {
                try await exportAndUpload(asset)
                uploaded += 1
            } catch {
                if let transferError = error as? TransferError,
                   case .livePhotoNotSupported = transferError {
                    skipped += 1
                    continue
                }
                status = "Export failed: \(error.localizedDescription)"
                return false
            }
        }
        status = "Uploaded \(uploaded) file(s); skipped \(skipped) Live Photo(s)"
        return uploaded > 0 || skipped == 0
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

    private func exportAndUpload(_ asset: PHAsset) async throws {
        let file = try await exportAsset(asset)
        defer { try? FileManager.default.removeItem(at: file.url.deletingLastPathComponent()) }
        try await upload(file)
    }

    private func exportAsset(_ asset: PHAsset) async throws -> ExportedFile {
        let resourceManager = PHAssetResourceManager.default()
        let resources = resourceManager.assetResources(for: asset)
        if resources.contains(where: { $0.type == .pairedVideo }) {
            throw TransferError.livePhotoNotSupported
        }
        let isVideo = asset.mediaType == .video
        guard let resource = resources.first(where: { isVideo ? $0.type == .video : $0.type == .photo }) ??
                resources.first(where: { isVideo ? $0.type == .fullSizeVideo : $0.type == .fullSizePhoto }) else {
            throw TransferError.invalidAsset
        }
        let type = UTType(resource.uniformTypeIdentifier) ?? (isVideo ? .movie : .image)
        let filename = resource.originalFilename ?? "asset.\(type.preferredFilenameExtension ?? (isVideo ? "mov" : "jpg"))"
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let fileURL = directory.appendingPathComponent(filename)
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = true
        try await writeResource(resource, options: options, to: fileURL)
        return ExportedFile(
            url: fileURL,
            filename: filename,
            contentType: type.preferredMIMEType ?? "application/octet-stream",
            isVideo: isVideo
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
            for item in items {
                status = "Receiving \(item.name) (\(saved + 1) of \(items.count))…"
                try await receive(item)
                saved += 1
            }
            status = "Saved \(saved) original file(s) to the iPhone Photos library"
        } catch {
            status = error.localizedDescription
        }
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

    private func upload(_ file: ExportedFile) async throws {
        let boundary = "----iPhonePhotoTransfer\(UUID().uuidString)"
        let multipartURL = try makeMultipartFile(file: file, boundary: boundary)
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

    private func makeMultipartFile(file: ExportedFile, boundary: String) throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let target = directory.appendingPathComponent("body")
        guard FileManager.default.createFile(atPath: target.path, contents: nil) else {
            throw TransferError.invalidAsset
        }
        let output = try FileHandle(forWritingTo: target)
        defer { try? output.close() }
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
        output.write(Data("\r\n--\(boundary)--\r\n".utf8))
        return target
    }

    private func receive(_ item: OutgoingItem) async throws {
        let contentURL = try endpoint("/api/outgoing/content", name: item.name)
        let (downloadedURL, response) = try await session.download(for: request(contentURL))
        try ensureResponse(response)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let fileURL = directory.appendingPathComponent(item.name)
        try FileManager.default.moveItem(at: downloadedURL, to: fileURL)
        try await saveToPhotos(fileURL: fileURL, isVideo: isVideo(name: item.name))
        let acknowledgementURL = try endpoint("/api/outgoing/ack", name: item.name)
        let (_, acknowledgementResponse) = try await session.data(for: request(acknowledgementURL, method: "POST"))
        try ensureResponse(acknowledgementResponse)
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
        let current = PHPhotoLibrary.authorizationStatus(for: .writeOnly)
        if current == .authorized || current == .limited { return }
        if current == .notDetermined {
            let requested = await withCheckedContinuation { (continuation: CheckedContinuation<PHPhotoLibrary.AuthorizationStatus, Never>) in
                PHPhotoLibrary.requestAuthorization(for: .writeOnly) { status in
                    continuation.resume(returning: status)
                }
            }
            if requested == .authorized || requested == .limited { return }
        }
        throw TransferError.photosPermission
    }
}
