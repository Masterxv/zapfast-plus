use serde::{Deserialize, Serialize};
use std::{
    collections::VecDeque,
    env, fs, io,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use whatsapp_rust::prelude::*;

const MAX_RESULTS: usize = 30;
const MAX_CHECKS_PER_HOUR: usize = 6;

#[derive(Clone, Serialize)]
struct Entry {
    number: String,
    status: String,
    checked_at: i64,
}

#[derive(Default, Serialize)]
struct State {
    connection: String,
    qr: Option<String>,
    qr_until: i64,
    chats: Vec<String>,
    selected: Option<String>,
    selected_at: i64,
    entries: Vec<Entry>,
    #[serde(skip)]
    attempts: VecDeque<i64>,
}

#[derive(Deserialize)]
struct Selection {
    chat: String,
    enabled_at: i64,
}

fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

fn write_state(path: &Path, state: &State) -> io::Result<()> {
    let data = serde_json::to_vec(state).map_err(io::Error::other)?;
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, data)?;
    fs::rename(temporary, path)
}

// Only a single, international-format number, explicitly written by the
// account owner as the entire message. No arbitrary lists or generated numbers.
fn one_phone(text: &str) -> Option<String> {
    let tail = text.trim().strip_prefix('+')?;
    if !tail.chars().all(|c| c.is_ascii_digit() || [' ', '-', '(', ')'].contains(&c)) {
        return None;
    }
    let digits = tail.chars().filter(char::is_ascii_digit).collect::<String>();
    if !(8..=15).contains(&digits.len()) || digits.starts_with('0') {
        return None;
    }
    Some(digits)
}

fn read_selection(path: &Path) -> Option<Selection> {
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

fn select(state: &mut State, selection: Option<&Selection>) {
    let chosen = selection.map(|s| s.chat.as_str());
    let at = selection.map_or(0, |s| s.enabled_at);
    if state.selected.as_deref() != chosen || state.selected_at != at {
        state.selected = chosen.map(str::to_owned);
        state.selected_at = at;
        state.entries.clear();
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let root = PathBuf::from(env::var("DASHBOARD_RUNTIME").unwrap_or_else(|_| "/run/number-dashboard".into()));
    let data = PathBuf::from(env::var("DASHBOARD_DATA").unwrap_or_else(|_| "/data".into()));
    fs::create_dir_all(&root)?;
    fs::create_dir_all(&data)?;
    let state_path = Arc::new(root.join("state.json"));
    let selection_path = Arc::new(root.join("selection.json"));
    let shared = Arc::new(Mutex::new(State { connection: "Connecting".into(), ..Default::default() }));
    write_state(&state_path, &shared.lock().unwrap())?;
    let session_path = data.join("session.db");
    let store = SqliteStore::open(session_path.to_string_lossy().as_ref()).await?;
    let (qr_state, qr_path) = (shared.clone(), state_path.clone());
    let (connected_state, connected_path) = (shared.clone(), state_path.clone());
    let (logout_state, logout_path, logout_config) = (shared.clone(), state_path.clone(), selection_path.clone());
    let (msg_state, msg_path, config_path) = (shared.clone(), state_path.clone(), selection_path.clone());

    let bot = Bot::builder()
        .with_backend(store)
        .on_qr_code(move |code, timeout| {
            let (state, path) = (qr_state.clone(), qr_path.clone());
            async move {
                let mut state = state.lock().unwrap();
                state.connection = "Pairing".into();
                state.qr = Some(code);
                state.qr_until = now() + timeout.as_secs() as i64;
                let _ = write_state(&path, &state);
            }
        })
        .on_connected(move |_| {
            let (state, path) = (connected_state.clone(), connected_path.clone());
            async move {
                let mut state = state.lock().unwrap();
                state.connection = "Linked".into();
                state.qr = None;
                state.qr_until = 0;
                let _ = write_state(&path, &state);
            }
        })
        .on_logged_out(move |_| {
            let (state, path, config) = (logout_state.clone(), logout_path.clone(), logout_config.clone());
            async move {
                let _ = fs::remove_file(&*config);
                let mut state = state.lock().unwrap();
                state.connection = "Unlinked".into();
                state.qr = None;
                state.chats.clear();
                state.entries.clear();
                state.selected = None;
                let _ = write_state(&path, &state);
            }
        })
        .on_message(move |ctx| {
            let (shared, path, config) = (msg_state.clone(), msg_path.clone(), config_path.clone());
            async move {
                // Ignore incoming messages, old history and non-chat events.
                let timestamp = ctx.info.timestamp.as_secs();
                let time = now();
                if !ctx.info.source.is_from_me || timestamp < time - 120 || timestamp > time + 60 {
                    return;
                }
                let jid = ctx.info.source.chat.to_string();
                if !jid.ends_with("@s.whatsapp.net") && !jid.ends_with("@lid") && !jid.ends_with("@g.us") {
                    return;
                }
                let selection = read_selection(&config);
                let number = ctx.message.text_content().and_then(|s| one_phone(&s));
                {
                    let mut state = shared.lock().unwrap();
                    if state.connection != "Linked" { return; }
                    if !state.chats.contains(&jid) && state.chats.len() < 20 { state.chats.push(jid.clone()); }
                    select(&mut state, selection.as_ref());
                    let _ = write_state(&path, &state);
                    if state.selected.as_deref() != Some(jid.as_str()) || timestamp < state.selected_at {
                        return;
                    }
                    let Some(ref number) = number else { return; };
                    if state.entries.len() >= MAX_RESULTS || state.entries.iter().any(|r| &r.number == number) { return; }
                    state.attempts.retain(|t| *t > time - 3600);
                    if state.attempts.len() >= MAX_CHECKS_PER_HOUR {
                        state.entries.push(Entry { number: number.clone(), status: "unknown".into(), checked_at: time });
                        let _ = write_state(&path, &state);
                        return;
                    }
                    state.attempts.push_back(time);
                    state.entries.push(Entry { number: number.clone(), status: "pending".into(), checked_at: time });
                    let _ = write_state(&path, &state);
                }
                let number = number.expect("number checked before lookup");
                let status = match tokio::time::timeout(
                    Duration::from_secs(20),
                    ctx.client.contacts().is_on_whatsapp(&[Jid::pn(&number)]),
                ).await {
                    Ok(Ok(results)) if results.iter().any(|row| row.is_registered) => "registered",
                    Ok(Ok(results)) if !results.is_empty() => "unregistered",
                    _ => "unknown",
                };
                let final_selection = read_selection(&config);
                let mut state = shared.lock().unwrap();
                select(&mut state, final_selection.as_ref());
                if state.selected.as_deref() == Some(jid.as_str()) && state.selected_at == selection.as_ref().map_or(0, |s| s.enabled_at) {
                    if let Some(entry) = state.entries.iter_mut().find(|row| row.number == number) {
                        entry.status = status.into();
                        entry.checked_at = now();
                    }
                }
                let _ = write_state(&path, &state);
            }
        })
        .build().await?;
    bot.run().await;
    let mut state = shared.lock().unwrap();
    if state.connection != "Unlinked" {
        state.connection = "Disconnected".into();
    }
    state.qr = None;
    let _ = write_state(&state_path, &state);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn accepts_only_single_international_number() {
        assert_eq!(one_phone("+1 (202) 555-0100").as_deref(), Some("12025550100"));
        assert_eq!(one_phone("Call +1 202 555 0100"), None);
        assert_eq!(one_phone("+12025550100 +12025550101"), None);
        assert_eq!(one_phone("+0123456789"), None);
        assert_eq!(one_phone("+1234"), None);
    }
}
