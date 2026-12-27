//! Repage OpusTags and repair granule positions on FFmpeg's single-stream Ogg.
//! Keep compressed packets intact, including the final packet's end trimming.
use super::Tags;
use crate::Task;
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use std::{
    fs::File,
    io::{BufReader, BufWriter, Read, Write},
    path::Path,
    sync::LazyLock,
};

const BAD_PACKET: &str = "Некорректный пакет Opus.";
const BAD_PAGE: &str = "Необычная разбивка Ogg. Импорт остановлен.";

fn packet_samples(packet: &[u8]) -> Result<u64> {
    // RFC 6716 section 3.1. Ogg Opus always uses the 48 kHz time base.
    let toc = *packet.first().context(BAD_PACKET)?;
    let config = (toc >> 3) as usize;
    let frame = match config {
        0..=11 => [480, 960, 1920, 2880][config % 4],
        12..=15 => [480, 960][config % 2],
        _ => [120, 240, 480, 960][config % 4],
    };
    let count = match toc & 3 {
        0 => 1,
        3 => (packet.get(1).context(BAD_PACKET)? & 63) as u64,
        _ => 2,
    };
    let samples = frame * count;
    ensure!((1..=5760).contains(&samples), BAD_PACKET);
    Ok(samples)
}

fn page_crc(bytes: &[u8]) -> u32 {
    static CRC: LazyLock<[u32; 256]> = LazyLock::new(|| {
        std::array::from_fn(|i| {
            let mut r = (i as u32) << 24;
            for _ in 0..8 {
                r = (r << 1) ^ if r >> 31 == 1 { 0x04c11db7 } else { 0 };
            }
            r
        })
    });
    bytes.iter().fold(0, |crc, &b| {
        (crc << 8) ^ CRC[((crc >> 24) as u8 ^ b) as usize]
    })
}

struct Page(Vec<u8>);

impl Page {
    fn read(input: &mut impl Read) -> Result<Self> {
        let mut bytes = vec![0; 27];
        input.read_exact(&mut bytes).context(BAD_PAGE)?;
        ensure!(bytes.starts_with(b"OggS\0") && bytes[26] != 0, BAD_PAGE);
        let start = 27 + bytes[26] as usize;
        bytes.resize(start, 0);
        input.read_exact(&mut bytes[27..])?;
        let len = bytes[27..].iter().map(|&n| n as usize).sum::<usize>();
        bytes.resize(start + len, 0);
        input.read_exact(&mut bytes[start..])?;
        let expected = u32::from_le_bytes(bytes[22..26].try_into()?);
        bytes[22..26].fill(0);
        ensure!(
            page_crc(&bytes) == expected,
            "Ошибка контрольной суммы Ogg."
        );
        Ok(Self(bytes))
    }

    fn write(&mut self, out: &mut impl Write, seq: u32, position: u64) -> Result<()> {
        self.0[6..14].copy_from_slice(&position.to_le_bytes());
        self.0[18..22].copy_from_slice(&seq.to_le_bytes());
        self.0[22..26].fill(0);
        let crc = page_crc(&self.0);
        self.0[22..26].copy_from_slice(&crc.to_le_bytes());
        out.write_all(&self.0)?;
        Ok(())
    }

    fn segments(&self) -> &[u8] {
        &self.0[27..27 + self.0[26] as usize]
    }

    fn payload(&self) -> &[u8] {
        &self.0[27 + self.0[26] as usize..]
    }

    fn samples(&self) -> Result<u64> {
        ensure!(
            self.0[5] & 1 == 0 && self.segments().last() != Some(&255),
            BAD_PAGE
        );
        let mut count = 0;
        let mut offset = 0;
        let mut end = 0;
        for &segment in self.segments() {
            end += segment as usize;
            if segment < 255 {
                count += packet_samples(&self.payload()[offset..end])?;
                offset = end;
            }
        }
        Ok(count)
    }
}

fn read_comments(input: &mut impl Read) -> Result<Vec<u8>> {
    let mut comments = Vec::new();
    loop {
        let page = Page::read(input)?;
        ensure!(page.0[5] == u8::from(!comments.is_empty()), BAD_PAGE);
        let segments = page.segments();
        ensure!(
            segments[..segments.len() - 1].iter().all(|&s| s == 255),
            BAD_PAGE
        );
        comments.extend_from_slice(page.payload());
        if segments.last() != Some(&255) {
            break;
        }
    }
    ensure!(comments.starts_with(b"OpusTags"), "Не найден OpusTags.");
    Ok(comments)
}

fn comments(tags: &Tags, image: &[u8], width: u32, height: u32) -> Result<Vec<u8>> {
    // METADATA_BLOCK_PICTURE is a FLAC picture block (big-endian).
    let mut picture = 3u32.to_be_bytes().to_vec();
    let mime = if image.starts_with(&[0xff, 0xd8]) {
        "image/jpeg"
    } else {
        "image/png"
    };
    for text in [mime, "Cover (front)"] {
        picture.extend_from_slice(&(text.len() as u32).to_be_bytes());
        picture.extend_from_slice(text.as_bytes());
    }
    for value in [width, height, 24, 0, u32::try_from(image.len())?] {
        picture.extend_from_slice(&value.to_be_bytes());
    }
    picture.extend_from_slice(image);
    // Vorbis comment lengths, on the other hand, are little-endian.
    let mut bytes = b"OpusTags\x07\0\0\0YTFetch".to_vec();
    bytes.extend_from_slice(&u32::try_from(tags.len() + 1)?.to_le_bytes());
    let mut append = |key: &str, value: &str| -> Result<()> {
        bytes.extend_from_slice(&u32::try_from(key.len() + 1 + value.len())?.to_le_bytes());
        bytes.extend_from_slice(key.as_bytes());
        bytes.push(b'=');
        bytes.extend_from_slice(value.as_bytes());
        Ok(())
    };
    for (key, value) in tags {
        append(key, value)?;
    }
    append("METADATA_BLOCK_PICTURE", &STANDARD.encode(picture))?;
    Ok(bytes)
}

fn write_comments(out: &mut impl Write, serial: &[u8], packet: &[u8]) -> Result<u32> {
    // Always include a terminating lacing value < 255, even for exact multiples.
    let mut lengths = vec![255; packet.len() / 255];
    lengths.push((packet.len() % 255) as u8);
    let mut seq = 1;
    let mut offset = 0;
    for segments in lengths.chunks(255) {
        let mut bytes = vec![0; 27];
        bytes[..4].copy_from_slice(b"OggS");
        bytes[5] = u8::from(seq > 1);
        bytes[14..18].copy_from_slice(serial);
        bytes[26] = segments.len() as u8;
        bytes.extend_from_slice(segments);
        let len = segments.iter().map(|&n| n as usize).sum::<usize>();
        bytes.extend_from_slice(&packet[offset..offset + len]);
        let position = if segments.last() == Some(&255) {
            u64::MAX
        } else {
            0
        };
        Page(bytes).write(out, seq, position)?;
        seq += 1;
        offset += len;
    }
    Ok(seq)
}

/// Return the number of compressed audio bytes, excluding headers, tags and artwork.
pub(super) fn package(
    source: &Path,
    target: &Path,
    tags: &Tags,
    cover: &[u8],
    size: (u32, u32),
    total: u64,
    task: &Task,
) -> Result<u64> {
    let mut input = BufReader::new(File::open(source)?);
    let mut out = BufWriter::new(File::create_new(target)?);
    let mut head = Page::read(&mut input)?;
    ensure!(
        head.payload().starts_with(b"OpusHead") && head.payload().len() >= 12,
        "Не найден OpusHead."
    );
    let delay = u16::from_le_bytes(head.payload()[10..12].try_into()?) as u64;
    head.write(&mut out, 0, 0)?;
    read_comments(&mut input)?;
    let packet = comments(tags, cover, size.0, size.1)?;
    let serial = &head.0[14..18];
    let mut seq = write_comments(&mut out, serial, &packet)?;
    let mut position = 0;
    let mut audio_bytes = 0;
    loop {
        task.check()?;
        let mut page = Page::read(&mut input)?;
        ensure!(&page.0[14..18] == serial, BAD_PAGE);
        let last = page.0[5] & 4 != 0;
        let before = position;
        position += page.samples()?;
        audio_bytes += page.payload().len() as u64;
        let granule = if last { total + delay } else { position };
        ensure!(
            (before..=position).contains(&granule),
            "Конец потока Opus не согласуется с числом отсчётов."
        );
        page.write(&mut out, seq, granule)?;
        if last {
            break;
        }
        seq += 1;
    }
    ensure!(
        input.read(&mut [0])? == 0,
        "После потока Ogg найдены лишние данные."
    );
    out.flush()?;
    drop(out);
    let mut check = BufReader::new(File::open(target)?);
    Page::read(&mut check)?;
    ensure!(
        read_comments(&mut check)? == packet,
        "Ошибка записи тегов Opus."
    );
    Ok(audio_bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn durations_cover_silk_hybrid_celt_and_packet_counts() {
        assert_eq!(packet_samples(&[0]).unwrap(), 480);
        assert_eq!(packet_samples(&[25]).unwrap(), 5760);
        assert_eq!(packet_samples(&[104]).unwrap(), 960);
        assert_eq!(packet_samples(&[128]).unwrap(), 120);
        assert_eq!(packet_samples(&[250]).unwrap(), 1920);
        assert_eq!(packet_samples(&[251, 0x86]).unwrap(), 5760);
        for bad in [&[][..], &[3], &[3, 0], &[251, 7]] {
            assert!(packet_samples(bad).is_err());
        }
    }

    #[test]
    fn ogg_uses_non_reflected_crc32_with_zero_seed() {
        assert_eq!(page_crc(b"123456789"), 0x89a1_897f);
    }

    #[test]
    fn exact_boundary_tags_need_an_empty_final_segment() {
        let mut packet = vec![1; 255 * 255];
        packet[..8].copy_from_slice(b"OpusTags");
        let mut data = Vec::new();
        assert_eq!(
            write_comments(&mut data, &[1, 2, 3, 4], &packet).unwrap(),
            3
        );
        assert_eq!(read_comments(&mut &data[..]).unwrap(), packet);
        let last = data.len() - 1;
        data[last] ^= 1;
        assert!(read_comments(&mut &data[..]).is_err());
    }
}
