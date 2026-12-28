import SwiftUI
import Photos
import PhotosUI

struct ContentView: View {
    @StateObject private var manager = TransferManager()
    @State private var selectedAssets: [PHAsset] = []
    @State private var showPicker = false

    var body: some View {
        NavigationView {
            Form {
                Section(header: Text("Desktop connection")) {
                    TextField("http://192.168.1.2:8765", text: $manager.serverURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .disableAutocorrection(true)
                    SecureField("Transfer token", text: $manager.token)
                        .textInputAutocapitalization(.never)
                        .disableAutocorrection(true)
                    Button("Check connection") {
                        Task {
                            await manager.checkConnection()
                        }
                    }
                    .disabled(manager.isBusy)
                }

                Section(header: Text("iPhone to computer")) {
                    Button("Choose photos or videos") {
                        Task {
                            showPicker = await manager.requestLibraryAccess()
                        }
                    }
                    Button("Send all photos and videos") {
                        Task {
                            _ = await manager.sendAllAssets()
                        }
                    }
                    .disabled(manager.isBusy)
                    Button("Upload selected files") {
                        Task {
                            let uploaded = await manager.sendAssets(selectedAssets)
                            if uploaded {
                                selectedAssets = []
                            }
                        }
                    }
                    .disabled(manager.isBusy || selectedAssets.isEmpty)
                    if !selectedAssets.isEmpty {
                        Text("\(selectedAssets.count) asset(s) selected")
                            .font(.callout)
                            .foregroundColor(.secondary)
                    }
                }

                Section(header: Text("Computer to iPhone Photos")) {
                    Text("Files added in migration mode appear here. Receiving saves original files to the iPhone Photos library.")
                        .font(.callout)
                        .foregroundColor(.secondary)
                    Button("Receive pending files") {
                        Task {
                            await manager.receivePending()
                        }
                    }
                    .disabled(manager.isBusy)
                }

                Section {
                    if manager.isBusy {
                        ProgressView()
                    }
                    Text(manager.status)
                        .font(.callout)
                        .foregroundColor(.secondary)
                        .textSelection(.enabled)
                }
            }
            .navigationTitle("iPhone Photo Transfer")
            .fullScreenCover(isPresented: $showPicker) {
                AssetPicker { assets in
                    showPicker = false
                    selectedAssets = assets
                }
            }
        }
    }
}

struct AssetPicker: UIViewControllerRepresentable {
    let onFinish: ([PHAsset]) -> Void

    func makeUIViewController(context: Context) -> PHPickerViewController {
        var configuration = PHPickerConfiguration(photoLibrary: .shared())
        configuration.filter = .any(of: [.images, .videos])
        configuration.selectionLimit = 0
        let picker = PHPickerViewController(configuration: configuration)
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ uiViewController: PHPickerViewController, context: Context) {
    }

    func makeCoordinator() -> Coordinator {
        Coordinator(onFinish: onFinish)
    }

    final class Coordinator: NSObject, PHPickerViewControllerDelegate {
        let onFinish: ([PHAsset]) -> Void

        init(onFinish: @escaping ([PHAsset]) -> Void) {
            self.onFinish = onFinish
        }

        func picker(_ picker: PHPickerViewController, didFinishPicking results: [PHPickerResult]) {
            picker.dismiss(animated: true)
            let identifiers = results.compactMap { $0.assetIdentifier }
            let fetchResult = PHAsset.fetchAssets(withLocalIdentifiers: identifiers, options: nil)
            var assets: [PHAsset] = []
            for index in 0..<fetchResult.count {
                assets.append(fetchResult.object(at: index))
            }
            onFinish(assets)
        }

        func pickerDidCancel(_ picker: PHPickerViewController) {
            picker.dismiss(animated: true)
            onFinish([])
        }
    }
}
