//! Optional note scans and edit hooks. Python owns scope, resolution, policy and all note writes.
mod guard;
mod post;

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

// Join in input order. A failed read must discard the whole scan before any output.
fn scan<T: Sync, R: Send>(
    notes: &[T],
    read: impl Fn(&T) -> io::Result<R> + Send + Clone,
) -> io::Result<Vec<R>> {
    let workers = thread::available_parallelism()
        .map_or(1, usize::from)
        .min(8);
    thread::scope(|scope| {
        let mut workers_out = vec![];
        let chunk = notes.len().div_ceil(workers).max(1);
        for batch in notes.chunks(chunk) {
            let read = read.clone();
            workers_out
                .push(scope.spawn(move || batch.iter().map(read).collect::<io::Result<Vec<_>>>()));
        }
        let mut rows = Vec::with_capacity(notes.len());
        for worker in workers_out {
            rows.extend(
                worker
                    .join()
                    .map_err(|_| io::Error::other("scan failed"))??,
            );
        }
        Ok(rows)
    })
}

fn rank(input: &[u8]) -> io::Result<()> {
    let (queries, notes): (Vec<Vec<String>>, Vec<(String, String)>) =
        serde_json::from_slice(input)?;
    let queries: Vec<Vec<_>> = queries
        .iter()
        .map(|terms| terms.iter().map(Finder::new).collect())
        .collect();
    let wiki = Regex::new(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]").map_err(io::Error::other)?;
    let queries = &queries;
    let rows = scan(&notes, move |(name, path)| {
        Ok(scores(
            name,
            &std::fs::read_to_string(path)?,
            queries,
            &wiki,
        ))
    })?;
    serde_json::to_writer(io::stdout().lock(), &rows)?;
    Ok(())
}

fn links(input: &[u8]) -> io::Result<()> {
    let notes: Vec<String> = serde_json::from_slice(input)?;
    // Match vault_links.py's paired fences, which differ from the recall heading rules.
    let fence =
        Regex::new(r"(?ms)^```.*?^```[^\n]*$|^~~~.*?^~~~[^\n]*$").map_err(io::Error::other)?;
    let inline = Regex::new(r"`[^`\n]*`").map_err(io::Error::other)?;
    let link = Regex::new(r"\[\[([^\[\]|#^]*)((?:#[^\[\]|]*)?)(?:\|[^\[\]]*)?\]\]")
        .map_err(io::Error::other)?;
    let rows = scan(&notes, move |path| {
        let text = std::fs::read_to_string(path)?;
        let body = fence.replace_all(text.strip_prefix('\u{feff}').unwrap_or(&text), "");
        let body = inline.replace_all(&body, "");
        Ok(link
            .captures_iter(&body)
            .map(|m| {
                let start = m.get(0).unwrap().start();
                (
                    body[..start].ends_with('!'),
                    m[1].to_owned(),
                    m[2].to_owned(),
                )
            })
            .collect::<Vec<_>>())
    })?;
    serde_json::to_writer(io::stdout().lock(), &rows)?;
    Ok(())
}

fn main() -> io::Result<ExitCode> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() == 1 && args[0] == "--version" {
        println!("brain-native-v2");
        return Ok(ExitCode::SUCCESS);
    }
    match args.as_slice() {
        [mode] if mode == "rank-v1" || mode == "links-v1" => {
            let mut input = Vec::new();
            io::stdin().read_to_end(&mut input)?;
            if mode == "rank-v1" {
                rank(&input)?;
            } else {
                links(&input)?;
            }
        }
        [mode, python, script] if mode == "guard-v1" => {
            return Ok(guard::run("claude", "PreToolUse", python, script));
        }
        [mode, agent, python, script] if mode == "post-v1" => {
            if let Some(agent @ ("claude" | "codex")) = agent.to_str() {
                return Ok(guard::run(agent, "PostToolUse", python, script));
            }
            return Ok(ExitCode::FAILURE);
        }
        _ => return Ok(ExitCode::FAILURE),
    }
    Ok(ExitCode::SUCCESS)
}
