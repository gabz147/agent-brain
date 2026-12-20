//! Record one ordinary edit using vault_gate.post_tool's log format and vault_core's lock.
use chrono::{SecondsFormat, Utc};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};

// Only the unambiguous single-update envelope. Python handles moves, adds and mixed patches.
pub fn patch_path(payload: &Value, command: &str) -> Option<PathBuf> {
    let mut lines = command.lines();
    if lines.next()? != "*** Begin Patch" || lines.next_back()? != "*** End Patch" {
        return None;
    }
    let name = lines.next()?.strip_prefix("*** Update File: ")?;
    if name.is_empty() || name.trim() != name || lines.any(|line| line.starts_with("*** ")) {
        return None;
    }
    let path = Path::new(name);
    if path.is_absolute() {
        return Some(path.to_owned());
    }
    let cwd = Path::new(payload.get("cwd")?.as_str()?);
    if !cwd.is_absolute() || !path.components().all(|c| matches!(c, Component::Normal(_))) {
        return None;
    }
    Some(cwd.components().chain(path.components()).collect())
}

fn eligible(payload: &Value, path: &Path, config: &Value) -> Option<PathBuf> {
    if config.get("native_version")? != 2
        || env::var_os("BRAIN_STATE_DIR").is_some()
        || env::var_os("BRAIN_VAULT_ROOT").is_some()
    {
        return None;
    }
    let vault = Path::new(config.get("vault_root")?.as_str()?)
        .canonicalize()
        .ok()?;
    let actual = path.canonicalize().ok()?;
    if actual.starts_with(vault)
        || actual
            .iter()
            .any(|part| part.eq_ignore_ascii_case("scratchpad"))
    {
        return None;
    }
    // Let Python decide whether a system-temp write is scratch when the session works elsewhere.
    let cwd = Path::new(payload.get("cwd")?.as_str()?)
        .canonicalize()
        .ok()?;
    for temp in ["TMPDIR", "TEMP", "TMP"]
        .into_iter()
        .filter_map(env::var_os)
        .map(PathBuf::from)
        .chain([env::temp_dir()])
    {
        if let Ok(dir) = temp.canonicalize() {
            if actual.starts_with(&dir) && !cwd.starts_with(dir) {
                return None;
            }
        }
    }
    Some(Path::new(config.get("automation_dir")?.as_str()?).join("state-v2"))
}

fn digest(value: &str) -> String {
    format!("{:x}", Sha256::digest(value.as_bytes()))
}

pub fn record(agent: &str, payload: &Value, path: &Path, config: &Value) -> io::Result<bool> {
    let Some(session) = payload["session_id"].as_str().filter(|s| !s.is_empty()) else {
        return Ok(false);
    };
    let Some(state) = eligible(payload, path, config) else {
        return Ok(false);
    };
    let logs = state.join("turnlog");
    let locks = state.join("locks");
    fs::create_dir_all(&logs)?;
    fs::create_dir_all(&locks)?;
    let key = digest(&format!("{agent}:{session}"));
    let log = logs.canonicalize()?.join(format!("{key}.jsonl"));
    let Some(name) = log.to_str() else {
        return Ok(false);
    };
    // Python hashes str(Path.resolve()), without the Windows extended path prefix.
    #[cfg(windows)]
    let name = match name.strip_prefix(r"\\?\") {
        Some(s) if s.as_bytes().get(1) == Some(&b':') => s,
        _ => return Ok(false),
    };
    let lock_path = locks.join(format!("{}.lock", digest(name)));
    if log.is_symlink() || lock_path.is_symlink() {
        return Ok(false);
    }
    let mut lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(lock_path)?;
    // Delegate contention to the existing timeout policy before appending anything.
    if lock.try_lock().is_err() {
        return Ok(false);
    }
    if lock.metadata()?.len() == 0 {
        lock.write_all(b"0")?;
    }
    let row = json!({"at": Utc::now().to_rfc3339_opts(SecondsFormat::Micros, false),
                     "tool":payload["tool_name"], "paths":[path], "durable":false});
    let mut file = OpenOptions::new().create(true).append(true).open(log)?;
    let mut data = serde_json::to_vec(&row)?;
    data.push(b'\n');
    file.write_all(&data)?;
    file.sync_all()?;
    Ok(true)
}
