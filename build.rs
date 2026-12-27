fn main() {
    println!("cargo:rerun-if-changed=src/app.manifest");
    println!("cargo:rerun-if-changed=src/app.ico");
    winresource::WindowsResource::new()
        .set("ProductName", "YTFetch")
        .set("OriginalFilename", "YTFetch.exe")
        .set("FileDescription", "YTFetch")
        .set("FileVersion", env!("CARGO_PKG_VERSION"))
        .set("ProductVersion", env!("CARGO_PKG_VERSION"))
        .set_icon("src/app.ico")
        .set_manifest_file("src/app.manifest")
        .compile()
        .expect("Не удалось встроить ресурсы Windows");
}
