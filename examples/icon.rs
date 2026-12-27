//! Generate the original YTFetch waveform and download mark.
//! cargo run --example icon -- <destination>
use image::{
    ExtendedColorType, Rgba, RgbaImage,
    codecs::ico::{IcoEncoder, IcoFrame},
    imageops::{FilterType, resize},
};
use std::{fs, path::PathBuf};

fn mark(x: u32, y: u32) -> Rgba<u8> {
    let x = x as f32;
    let y = y as f32;
    let segment = |x1: f32, y1: f32, x2: f32, y2: f32, radius: f32| {
        let dx = x2 - x1;
        let dy = y2 - y1;
        let t = (((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)).clamp(0., 1.);
        (x - x1 - t * dx).hypot(y - y1 - t * dy) <= radius
    };
    if segment(256., 100., 256., 379., 22.)
        || segment(183., 344., 256., 416., 21.5)
        || segment(256., 416., 329., 344., 21.5)
    {
        return Rgba([142, 255, 215, 255]);
    }
    for (cx, start, end) in [
        (84., 207., 301.),
        (170., 135., 359.),
        (342., 135., 265.),
        (428., 207., 265.),
    ] {
        if segment(cx, start + 21., cx, end - 21., 21.) {
            return Rgba([255; 4]);
        }
    }
    if (x - x.clamp(123., 388.)).hypot(y - y.clamp(123., 388.)) <= 123. {
        Rgba([8, 120, 106, 255])
    } else {
        Rgba([0; 4])
    }
}
fn main() -> anyhow::Result<()> {
    let dest = std::env::args_os()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("src"));
    fs::create_dir_all(&dest)?;
    let icon = RgbaImage::from_fn(512, 512, mark);
    let scaled = |size| resize(&icon, size, size, FilterType::Lanczos3);
    let mut frames = Vec::new();
    for size in [16, 24, 32, 48, 64, 128, 256] {
        frames.push(IcoFrame::as_png(
            &scaled(size),
            size,
            size,
            ExtendedColorType::Rgba8,
        )?);
    }
    IcoEncoder::new(fs::File::create(dest.join("app.ico"))?).encode_images(&frames)?;
    scaled(34).save(dest.join("logo.png"))?;
    Ok(())
}
