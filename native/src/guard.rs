use serde_json::{json, Value};
use std::ffi::OsStr;
use std::io::{self, Read, Write};
use std::path::{Component, Path};
use std::process::{Command, ExitCode, Stdio};
use std::time::SystemTime;
use std::{env, fs};

// Only existing, single, non-note files are eligible. Check both names in case of links.
fn ordinary(path: &Path) -> bool {
    path.components().all(|part| match part {
        Component::Normal(name) => name.to_str().is_some_and(|name| {
            !name.contains(':')
                && !name.ends_with(['.', ' '])
                && !name.eq_ignore_ascii_case(".obsidian")
                && !name.to_ascii_lowercase().ends_with(".md")
        }),
        Component::ParentDir => false,
        _ => true,
    })
}

fn ordinary_edit(input: &[u8]) -> Option<bool> {
    let payload: Value = serde_json::from_slice(input).ok()?;
    let tool = payload.get("tool_input")?;
    if !matches!(payload.get("tool_name")?.as_str()?, "Edit" | "Write")
        || tool.get("edits").is_some()
        || tool.get("notebook_path").is_some()
    {
        return None;
    }
    let path = Path::new(tool.get("file_path")?.as_str()?);
    if !path.is_absolute() || !ordinary(path) || !path.is_file() {
        return None;
    }
    // A custom path extractor could name another file. Leave it to the adapter.
    if env::var_os("BRAIN_AUTOMATION_DIR").is_some()
        || env::var_os("VAULT_AUTOMATION_DIR").is_some()
    {
        return None;
    }
    let config = fs::read(env::home_dir()?.join(".agent-brain/config.json")).ok()?;
    let config: Value = serde_json::from_slice(&config).ok()?;
    let dir = Path::new(config.get("automation_dir")?.as_str()?);
    if config.get("native")? != true
        || dir.canonicalize().ok()? != env::current_exe().ok()?.parent()?.canonicalize().ok()?
    {
        return None;
    }
    let adapter = fs::read(dir.join("adapters/claude.json")).ok()?;
    let adapter: Value = serde_json::from_slice(&adapter).ok()?;
    let paths = json!([
        "tool_input.file_path",
        "tool_input.notebook_path",
        "tool_input.edits[].file_path"
    ]);
    Some(adapter.pointer("/hooks/paths")? == &paths && ordinary(&path.canonicalize().ok()?))
}

fn dispatch(python: &OsStr, script: &OsStr) -> io::Result<ExitCode> {
    let mut input = Vec::new();
    io::stdin().read_to_end(&mut input)?;
    if ordinary_edit(&input) == Some(true) {
        return Ok(ExitCode::SUCCESS);
    }
    if !Path::new(script).is_file() {
        return Err(io::ErrorKind::NotFound.into());
    }
    let mut cmd = Command::new(python);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let mut child = cmd
        .arg(script)
        .args(["claude", "PreToolUse"])
        .stdin(Stdio::piped())
        .spawn()?;
    let sent = child.stdin.take().map(|mut pipe| pipe.write_all(&input));
    let status = child.wait()?;
    sent.transpose()?;
    match status.code() {
        Some(0) => Ok(ExitCode::SUCCESS),
        Some(2) => Ok(ExitCode::from(2)),
        _ => Err(io::Error::other("Python hook did not finish normally")),
    }
}

pub fn run(python: &OsStr, script: &OsStr) -> ExitCode {
    if env::var_os("VAULT_AUTOMATION").as_deref() == Some(OsStr::new("1")) {
        return ExitCode::SUCCESS;
    }
    dispatch(python, script).unwrap_or_else(|error| {
        // Same fail-open behavior as agent-hook.py. Never log the tool payload.
        if let Ok(exe) = env::current_exe() {
            let at = SystemTime::UNIX_EPOCH
                .elapsed()
                .unwrap_or_default()
                .as_secs();
            let row = json!({"at":at, "hook":"claude PreToolUse", "error":error.to_string()});
            if let Ok(mut log) = fs::OpenOptions::new()
                .append(true)
                .create(true)
                .open(exe.with_file_name("hook-errors.jsonl"))
            {
                let _ = writeln!(log, "{row}");
            }
        }
        ExitCode::SUCCESS
    })
}
