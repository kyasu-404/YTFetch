//! Check packet timelines independently. Matroska often has no stream.duration.
use super::{StreamCandidate, positive};
use crate::{Task, media, process, runtime::Runtime};
use anyhow::{Context, Result, ensure};
use serde_json::Value as V;
use std::{
    collections::HashMap,
    io::{BufRead, BufReader},
    path::Path,
};

#[derive(Default)]
struct Timeline {
    first: Option<f64>,
    end: Option<f64>,
    next_dts: Option<f64>,
}

fn timestamp(s: &str) -> Option<f64> {
    s.parse::<f64>().ok().filter(|n| n.is_finite())
}

impl Timeline {
    fn push(&mut self, pts: f64, dts: Option<f64>, length: f64) -> Result<()> {
        self.first = Some(self.first.map_or(pts, |v| v.min(pts)));
        let end = pts + length;
        self.end = Some(self.end.map_or(end, |v| v.max(end)));
        // B-frames can arrive out of presentation order. Check gaps in decode order only.
        if let (Some(next), Some(at)) = (self.next_dts, dts) {
            ensure!(at - next <= 1.0, "В дорожке обнаружен пропуск фрагмента.");
        }
        self.next_dts = dts.filter(|_| length > 0.).map(|at| at + length);
        Ok(())
    }

    fn duration(&self) -> Result<f64> {
        let span = self.first.zip(self.end).map(|(start, end)| end - start);
        span.filter(|n| n.is_finite() && *n > 0.)
            .context("Не удалось проверить длительность дорожки.")
    }
}

fn packets(mut reader: impl BufRead) -> Result<HashMap<u64, Timeline>> {
    let mut tracks = HashMap::<u64, Timeline>::new();
    let mut line = String::new();
    loop {
        line.clear();
        if reader.read_line(&mut line)? == 0 {
            break;
        }
        let Some(fields) = line.trim_end().strip_prefix("packet|") else {
            continue;
        };
        let mut index = None;
        let mut pts = None;
        let mut dts = None;
        let mut length = 0.;
        for field in fields.split('|') {
            match field.split_once('=') {
                Some(("stream_index", s)) => index = s.parse().ok(),
                Some(("pts_time", s)) => pts = timestamp(s),
                Some(("dts_time", s)) => dts = timestamp(s),
                Some(("duration_time", s)) => length = timestamp(s).unwrap_or(0.).max(0.),
                Some(("flags", s)) => ensure!(!s.contains('C'), "Повреждённый пакет в дорожке."),
                _ => {}
            }
        }
        let index = index.context("Не определена дорожка пакета.")?;
        tracks.entry(index).or_default().push(
            pts.or(dts).context("Нет временной метки пакета.")?,
            dts,
            length,
        )?;
    }
    Ok(tracks)
}

pub(super) fn check(
    rt: &Runtime,
    file: &Path,
    probe: &V,
    meta: &V,
    candidate: &StreamCandidate,
    task: &Task,
) -> Result<()> {
    // Stream compact rows rather than storing all packet data for long videos.
    let tracks = process::stream(
        media::tool(rt, "ffprobe")?
            .args([
                "-v",
                "error",
                "-show_packets",
                "-show_entries",
                "packet=stream_index,pts_time,dts_time,duration_time,flags",
                "-of",
                "compact",
            ])
            .arg(file),
        1800,
        task,
        |out| packets(BufReader::new(out)),
    )?;
    let mut video = None;
    for kind in ["video", "audio"] {
        if kind == "audio" && candidate.acodec.is_none() {
            continue;
        }
        let stream = probe["streams"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|s| {
                s["codec_type"] == kind
                    && s["disposition"]["attached_pic"] != 1
                    && s["disposition"]["attached_pic"] != true
            })
            .context("Нет выбранной дорожки.")?;
        let timeline = stream["index"]
            .as_u64()
            .and_then(|id| tracks.get(&id))
            .context("Дорожка не содержит пакетов.")?;
        let actual = timeline.duration()?;
        let id = if kind == "audio" {
            candidate
                .audio_format_id
                .as_ref()
                .unwrap_or(&candidate.video_format_id)
        } else {
            &candidate.video_format_id
        };
        let track_length = meta["formats"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|f| f["format_id"] == id.as_str())
            .and_then(|f| positive(&f["duration"]));
        let clip_length = positive(&meta["duration"]);
        let container_length = &probe["format"]["duration"];
        let fallback = if track_length.is_none() && clip_length.is_none() {
            positive(container_length)
                .or_else(|| timestamp(container_length.as_str()?).filter(|n| *n > 0.))
        } else {
            None
        };
        for expected in [track_length, clip_length, fallback].into_iter().flatten() {
            // YouTube rounds clip lengths to seconds. Account for rounding and
            // encoder delay without allowing a percentage of a long video to go missing.
            let tolerance = if expected.fract() == 0. {
                (expected * 0.5).min(1.1)
            } else {
                0.25
            };
            let label = if kind == "audio" {
                "звука"
            } else {
                "видео"
            };
            ensure!(
                (actual - expected).abs() <= tolerance,
                "Длительность дорожки {label} не совпадает с роликом."
            );
        }
        if let Some((start, duration)) = video {
            let offset: f64 = timeline.first.unwrap() - start;
            let diff: f64 = actual - duration;
            ensure!(
                offset.abs() <= 0.75 && diff.abs() <= 0.75,
                "Длительность или начало звука и видео не совпадают."
            );
        } else {
            video = Some((timeline.first.unwrap(), actual));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn mkv_offsets_and_reordered_pts_are_measured_per_track() -> Result<()> {
        let rows = b"packet|stream_index=0|pts_time=4.5|dts_time=N/A|duration_time=0.5\npacket|stream_index=0|pts_time=4|dts_time=4|duration_time=0.5\npacket|stream_index=1|pts_time=3.993|dts_time=3.993|duration_time=0.25\n";
        let t = packets(&rows[..])?;
        assert_eq!(t[&0].duration()?, 1.);
        assert!((t[&1].duration()? - 0.25).abs() < 0.001);
        assert!(Timeline::default().duration().is_err());
        Ok(())
    }

    #[test]
    fn rejects_missing_timestamps_corrupt_packets_and_internal_gaps() {
        for row in [
            "pts_time=N/A",
            "pts_time=1|flags=K_C",
            "pts_time=5|dts_time=5",
        ] {
            let rows = format!(
                "packet|stream_index=0|pts_time=0|dts_time=0|duration_time=1\npacket|stream_index=0|{row}\n"
            );
            assert!(packets(rows.as_bytes()).is_err());
        }
    }
}
