//! Optional scoring and edit preflight. Python owns scope, sorting, hook policy and all note writes.
mod guard;

use memchr::memmem::Finder;
use regex::Regex;
use std::env;
use std::io::{self, Read};
use std::process::ExitCode;
use std::thread;

// Match Python splitlines(), ignoring the extra empty line at CRLF.
fn headings(text: &str) -> String {
    let mut headings = Vec::new();
    let mut fence = None;
    for line in text.split([
        '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
    ]) {
        let left = line.trim_start_matches(' ');
        if line.len() - left.len() <= 3 && (left.starts_with("~~~") || left.starts_with("```")) {
            let ch = left.as_bytes()[0];
            let len = left.bytes().take_while(|&c| c == ch).count();
            match fence {
                None => fence = Some((ch, len)),
                Some((mark, n)) if mark == ch && len >= n && left[len..].trim().is_empty() => {
                    fence = None
                }
                _ => {}
            }
        } else if fence.is_none() && line.starts_with('#') {
            headings.push(line);
        }
    }
    headings.join("\n").to_lowercase()
}

fn scores(name: &str, text: &str, queries: &[Vec<Finder<'_>>], wiki: &Regex) -> Vec<usize> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let body = text.to_lowercase();
    let titles = headings(text);
    let links = wiki
        .captures_iter(text)
        .filter_map(|m| m.get(1).map(|v| v.as_str()))
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    queries
        .iter()
        .map(|terms| {
            terms
                .iter()
                .map(|term| {
                    8 * usize::from(term.find(name.as_bytes()).is_some())
                        + 4 * usize::from(term.find(titles.as_bytes()).is_some())
                        + 2 * usize::from(term.find(links.as_bytes()).is_some())
                        + term.find_iter(body.as_bytes()).take(3).count()
                })
                .sum()
        })
        .collect()
}

fn rank(input: &[u8]) -> io::Result<()> {
    let (queries, notes): (Vec<Vec<String>>, Vec<(String, String)>) =
        serde_json::from_slice(input)?;
    let queries: Vec<Vec<_>> = queries
        .iter()
        .map(|terms| terms.iter().map(Finder::new).collect())
        .collect();
    let wiki = Regex::new(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]").map_err(io::Error::other)?;
    let workers = thread::available_parallelism()
        .map_or(1, usize::from)
        .min(8);
    let mut rows = vec![Vec::new(); notes.len()];
    thread::scope(|scope| -> io::Result<()> {
        let mut workers_out = vec![];
        let chunk = notes.len().div_ceil(workers).max(1);
        for (batch, result) in notes.chunks(chunk).zip(rows.chunks_mut(chunk)) {
            let wiki = wiki.clone();
            let queries = &queries;
            workers_out.push(scope.spawn(move || -> io::Result<()> {
                for ((name, path), row) in batch.iter().zip(result) {
                    *row = scores(name, &std::fs::read_to_string(path)?, queries, &wiki);
                }
                Ok(())
            }));
        }
        for worker in workers_out {
            worker
                .join()
                .map_err(|_| io::Error::other("scoring failed"))??;
        }
        Ok(())
    })?;
    serde_json::to_writer(io::stdout().lock(), &rows)?;
    Ok(())
}

fn main() -> io::Result<ExitCode> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() == 1 && args[0] == "--version" {
        println!("brain-native-v1");
        return Ok(ExitCode::SUCCESS);
    }
    match args.as_slice() {
        [mode] if mode == "rank-v1" => {
            let mut input = Vec::new();
            io::stdin().read_to_end(&mut input)?;
            rank(&input)?;
        }
        [mode, python, script] if mode == "guard-v1" => return Ok(guard::run(python, script)),
        _ => return Ok(ExitCode::FAILURE),
    }
    Ok(ExitCode::SUCCESS)
}
