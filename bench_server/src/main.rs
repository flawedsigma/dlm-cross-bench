//! Neutral loopback HTTP/1.1 test server for the download-manager benchmark.
//!
//! Design goals (strictness):
//! - Serves ONE fixed file over HTTP/1.1 with full Range/206 support.
//! - No project code involved; std-only, thread-per-connection, no async runtime.
//! - Reads the file with positional reads (file lives on tmpfs => RAM speed),
//!   writes to the socket in large chunks so the server is not the bottleneck.
//! - Keeps connections alive (segmented downloaders issue many range requests
//!   per socket and expect keep-alive).
//! - Optional per-connection throttle (--throttle BYTES_PER_SEC) for shaped runs.
//!
//! Usage: bench-server <file> <port> [--throttle BPS]

use std::fs::File;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::os::unix::fs::FileExt;

/// Positional read: `read_at` on Unix, `seek_read` on Windows (std equivalents).
#[cfg(unix)]
fn pread_at(file: &File, buf: &mut [u8], off: u64) -> std::io::Result<usize> {
    file.read_at(buf, off)
}

/// Positional read: `read_at` on Unix, `seek_read` on Windows (std equivalents).
#[cfg(windows)]
fn pread_at(file: &File, buf: &mut [u8], off: u64) -> std::io::Result<usize> {
    use std::os::windows::fs::FileExt;
    file.seek_read(buf, off)
}

const WRITE_CHUNK: usize = 512 * 1024;
const REQ_BUF: usize = 16 * 1024;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 3 {
        eprintln!("usage: bench-server <file> <port> [--throttle BPS]");
        std::process::exit(2);
    }
    let path = &args[1];
    let port: u16 = args[2].parse().expect("bad port");
    let throttle: Option<u64> = {
        match args.iter().position(|a| a == "--throttle") {
            Some(t) => {
                let v: u64 = args
                    .get(t + 1)
                    .expect("--throttle needs a value")
                    .parse()
                    .expect("bad throttle value");
                if v > 0 { Some(v) } else { None }
            }
            None => None,
        }
    };

    let file = File::open(path).expect("open file");
    let total = file.metadata().expect("metadata").len();
    if total == 0 {
        eprintln!("bench-server: refusing to serve an empty file");
        std::process::exit(2);
    }
    let total_conn = Arc::new(AtomicU64::new(0));

    let listener = TcpListener::bind(("127.0.0.1", port)).expect("bind");
    eprintln!("bench-server: serving {} bytes on 127.0.0.1:{} throttle={:?}", total, port, throttle);

    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        let file = file.try_clone().expect("clone file handle");
        let total_conn = Arc::clone(&total_conn);
        std::thread::spawn(move || {
            let _ = stream.set_nodelay(true);
            if let Err(e) = handle_conn(stream, &file, total, throttle, &total_conn) {
                if e.kind() != std::io::ErrorKind::UnexpectedEof
                    && e.kind() != std::io::ErrorKind::ConnectionReset
                    && e.to_string() != "closed"
                {
                    eprintln!("conn error: {e}");
                }
            }
        });
    }
}

fn handle_conn(
    mut stream: TcpStream,
    file: &File,
    total: u64,
    throttle: Option<u64>,
    total_conn: &AtomicU64,
) -> std::io::Result<()> {
    let mut buf = vec![0u8; REQ_BUF];
    let mut carry: Vec<u8> = Vec::new();

    loop {
        // Read until we have a full header block ("\r\n\r\n") in `carry`.
        let header_block: Vec<u8>;
        loop {
            if let Some(pos) = find_subsequence(&carry, b"\r\n\r\n") {
                header_block = carry[..pos].to_vec();
                carry.drain(..pos + 4);
                break;
            }
            let n = stream.read(&mut buf)?;
            if n == 0 {
                return Ok(()); // client closed
            }
            carry.extend_from_slice(&buf[..n]);
        }
        let header_text = String::from_utf8_lossy(&header_block).into_owned();
        let mut lines = header_text.split("\r\n");
        let req_line = lines.next().unwrap_or("");
        let mut range: Option<(u64, Option<u64>)> = None;
        let mut head_only = false;
        for line in lines {
            let Some((k, v)) = line.split_once(':') else { continue };
            if k.eq_ignore_ascii_case("range") {
                range = parse_range(v.trim(), total);
            } else if k.eq_ignore_ascii_case("expect") && v.eq_ignore_ascii_case("100-continue") {
                stream.write_all(b"HTTP/1.1 100 Continue\r\n\r\n")?;
            }
        }
        let method = req_line.split(' ').next().unwrap_or("");
        head_only = method == "HEAD";

        let (start, end, status) = match range {
            Some((s, Some(e))) if s > e || s >= total => (s, 0, 416u16),
            Some((s, e)) => {
                let e = e.unwrap_or(total - 1).min(total - 1);
                (s, e, 206)
            }
            None => (0, total.saturating_sub(1), 200),
        };
        let len = if status == 416 { 0 } else { end - start + 1 };

        // Request-pattern log for the benchmark report: one line per request.
        if !head_only {
            eprintln!("REQ {start}-{end}");
        }

        let head = build_head(status, start, end, total, len);
        let _ = head_only;
        stream.write_all(&head)?;

        if !head_only && status != 416 && len > 0 {
            let started = Instant::now();
            let mut sent = 0u64;
            let mut rbuf = vec![0u8; WRITE_CHUNK];
            let mut off = start;
            while off <= end {
                let want = ((end - off + 1) as usize).min(WRITE_CHUNK);
                let nread = pread_at(file, &mut rbuf[..want], off)?;
                if nread == 0 {
                    break;
                }
                stream.write_all(&rbuf[..nread])?;
                off += nread as u64;
                sent += nread as u64;
                if let Some(bps) = throttle {
                    let target = (bps as f64 * started.elapsed().as_secs_f64()) as u64;
                    if sent > target {
                        std::thread::sleep(Duration::from_nanos(
                            ((sent - target) as f64 / bps as f64 * 1e9) as u64,
                        ));
                    }
                }
            }
            total_conn.fetch_add(sent, Ordering::Relaxed);
        }
    }
}

fn build_head(status: u16, start: u64, end: u64, total: u64, len: u64) -> Vec<u8> {
    let cr = if status == 206 {
        format!("bytes {}-{}/{}\r\n", start, end, total)
    } else {
        String::new()
    };
    let status_line = match status {
        200 => "200 OK",
        206 => "206 Partial Content",
        416 => "416 Range Not Satisfiable",
        _ => "500 Internal Server Error",
    };
    let head = format!(
        "HTTP/1.1 {}\r\nServer: bench-server\r\nAccept-Ranges: bytes\r\n{}Content-Length: {}\r\nConnection: keep-alive\r\n\r\n",
        status_line,
        if status == 206 { format!("Content-Range: {cr}") } else { String::new() },
        if status == 416 { 0 } else { len }
    );
    head.into_bytes()
}

/// Parses `bytes=A-B` / `bytes=A-` / `bytes=-N` (suffix) against `total`.
fn parse_range(v: &str, total: u64) -> Option<(u64, Option<u64>)> {
    let v = v.strip_prefix("bytes=")?;
    if v.starts_with('-') {
        let n: u64 = v[1..].trim().parse().ok()?;
        let start = total.saturating_sub(n);
        return Some((start, Some(total - 1)));
    }
    let (a, b) = v.split_once('-')?;
    let start: u64 = a.trim().parse().ok()?;
    let end = if b.trim().is_empty() { None } else { Some(b.trim().parse().ok()?) };
    Some((start, end))
}

fn find_subsequence(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}
