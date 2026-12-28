use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, VecDeque},
    env, fs, io::{self, Write},
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use whatsapp_rust::prelude::*;
use whatsapp_rust::types::events::{Event, EventKind};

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
    self_chat: Option<String>,
    #[serde(skip)]
    self_ids: Vec<String>,
    chat_names: BTreeMap<String, String>,
    #[serde(skip)]
    known_names: BTreeMap<String, String>,
    selected: Option<String>,
    selected_at: i64,
    entries: Vec<Entry>,
    #[serde(skip)]
    attempts: VecDeque<i64>,
}

impl State {
    fn remember_name(&mut self, jid: &str, name: &str, replace: bool) {
        if !(jid.ends_with("@lid") || jid.ends_with("@s.whatsapp.net") || jid.ends_with("@g.us")) {
            return;
        }
        let name: String = name.trim().chars().filter(|c| !c.is_control()).take(80).collect();
        if name.is_empty() {
            return;
        }
        if (replace || !self.known_names.contains_key(jid))
            && (self.known_names.contains_key(jid) || self.known_names.len() < 5000)
        {
            self.known_names.insert(jid.to_owned(), name.clone());
            if self.chats.iter().any(|chat| chat == jid) {
                self.chat_names.insert(jid.to_owned(), name);
            }
        }
    }

    fn set_self_chat(&mut self, ids: Vec<String>, label: &str) {
        self.self_ids = ids;
        self.self_chat = self.self_ids.first().cloned();
        if let Some(id) = self.self_chat.clone() {
            self.remember_name(&id, label, true);
            if !self.chats.contains(&id) && self.chats.len() >= 20 {
                if let Some(removed) = self.chats.pop() {
                    self.chat_names.remove(&removed);
                }
            }
            self.discover_chat(&id);
            self.chats.retain(|chat| chat == &id || !self.self_ids.contains(chat));
            self.chats.sort_by_key(|chat| chat != &id);
        }
    }

    fn canonical_chat(&self, jid: &str) -> String {
        if self.self_ids.iter().any(|id| id == jid) {
            if let Some(id) = &self.self_chat {
                return id.clone();
            }
        }
        jid.to_owned()
    }

    // Collect candidates locally; a multi-line message never triggers network lookups.
    fn detect_numbers(&mut self, numbers: Vec<String>, time: i64) {
        for number in numbers {
            if self.entries.len() >= MAX_RESULTS { break; }
            if !self.entries.iter().any(|row| row.number == number) {
                self.entries.push(Entry { number, status: "detected".into(), checked_at: time });
            }
        }
    }

    fn prepare_single_check(&mut self, number: &str, time: i64) -> bool {
        let found = self.entries.iter().position(|row| row.number == number);
        if let Some(index) = found {
            if self.entries[index].status != "detected" { return false; }
        } else if self.entries.len() >= MAX_RESULTS {
            return false;
        }
        self.attempts.retain(|t| *t > time - 3600);
        let allowed = self.attempts.len() < MAX_CHECKS_PER_HOUR;
        let status = if allowed { "pending" } else { "unknown" };
        let entry = Entry { number: number.to_owned(), status: status.into(), checked_at: time };
        if let Some(index) = found {
            self.entries[index] = entry;
        } else {
            self.entries.push(entry);
        }
        if allowed { self.attempts.push_back(time); }
        allowed
    }

    fn discover_chat(&mut self, jid: &str) -> bool {
        if self.chats.iter().any(|chat| chat == jid) || self.chats.len() >= 20 {
            return false;
        }
        self.chats.push(jid.to_owned());
        if let Some(name) = self.known_names.get(jid) {
            self.chat_names.insert(jid.to_owned(), name.clone());
        }
        true
    }
}

#[derive(Deserialize, Serialize)]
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

// Strict international-format number, written as an entire line or message.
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

// Detect only whole number lines, normalizing and deduplicating locally.
fn phone_lines(text: &str) -> Vec<String> {
    if text.len() > 8192 || text.lines().filter(|line| !line.trim().is_empty()).take(2).count() < 2 {
        return Vec::new();
    }
    let mut numbers = Vec::new();
    for line in text.lines().take(128) {
        if let Some(number) = one_phone(line) {
            if !numbers.contains(&number) {
                numbers.push(number);
                if numbers.len() == MAX_RESULTS { break; }
            }
        }
    }
    numbers
}

fn read_selection(path: &Path) -> Option<Selection> {
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

// A missing file means a new deployment session. An existing empty record
// represents an explicit Stop action and must never be overwritten.
fn default_selection(path: &Path, own_chat: &str, enabled_at: i64) -> io::Result<()> {
    let data = serde_json::to_vec(&Selection { chat: own_chat.to_owned(), enabled_at }).map_err(io::Error::other)?;
    match fs::OpenOptions::new().write(true).create_new(true).open(path) {
        Ok(mut file) => file.write_all(&data),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        Err(error) => Err(error),
    }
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
    let (connected_state, connected_path, connected_config) = (shared.clone(), state_path.clone(), selection_path.clone());
    let (name_state, name_path) = (shared.clone(), state_path.clone());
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
        .on_event_for(&[EventKind::ContactUpdate], move |event, _| {
            let (shared, path) = (name_state.clone(), name_path.clone());
            async move {
                if let Event::ContactUpdate(update) = &*event {
                    let Some(name) = update.action.full_name.as_deref().filter(|s| !s.trim().is_empty())
                        .or_else(|| update.action.first_name.as_deref()) else { return; };
                    let mut state = shared.lock().unwrap();
                    if state.connection == "Unlinked" { return; }
                    state.remember_name(&update.jid.to_string(), name, true);
                    if let Some(lid) = update.action.lid_jid.as_deref() {
                        state.remember_name(lid, name, true);
                    }
                    if let Some(pn) = update.action.pn_jid.as_deref() {
                        state.remember_name(pn, name, true);
                    }
                    if !state.chats.is_empty() {
                        let _ = write_state(&path, &state);
                    }
                }
            }
        })
        .on_connected(move |client| {
            let (state, path, config) = (connected_state.clone(), connected_path.clone(), connected_config.clone());
            async move {
                let mut state = state.lock().unwrap();
                state.connection = "Linked".into();
                let own_name = client.push_name();
                let own_label = if own_name.trim().is_empty() { "You".to_owned() } else { format!("{own_name} (You)") };
                let own_ids = [client.lid(), client.pn()].into_iter().flatten()
                    .map(|jid| jid.to_non_ad_string()).collect::<Vec<_>>();
                state.set_self_chat(own_ids, &own_label);
                if let Some(id) = &state.self_chat {
                    let _ = default_selection(&config, id, now());
                }
                select(&mut state, read_selection(&config).as_ref());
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
                state.self_chat = None;
                state.self_ids.clear();
                state.chat_names.clear();
                state.known_names.clear();
                state.entries.clear();
                state.selected = None;
                let _ = write_state(&path, &state);
            }
        })
        .on_message(move |ctx| {
            let (shared, path, config) = (msg_state.clone(), msg_path.clone(), config_path.clone());
            async move {
                // Only fresh outgoing messages are eligible for registration checks.
                let timestamp = ctx.info.timestamp.as_secs();
                let time = now();
                if timestamp < time - 120 || timestamp > time + 60 {
                    return;
                }
                let raw_jid = ctx.info.source.chat.to_non_ad_string();
                let jid = shared.lock().unwrap().canonical_chat(&raw_jid);
                if !jid.ends_with("@s.whatsapp.net") && !jid.ends_with("@lid") && !jid.ends_with("@g.us") {
                    return;
                }
                if !ctx.info.source.is_from_me {
                    // A direct correspondent's push name is only a label, never their message text.
                    if !jid.ends_with("@g.us") {
                        let mut state = shared.lock().unwrap();
                        if state.connection == "Linked" && state.chats.contains(&jid) {
                            state.remember_name(&jid, &ctx.info.push_name, false);
                            let _ = write_state(&path, &state);
                        }
                    }
                    return;
                }
                let newly_discovered = {
                    let mut state = shared.lock().unwrap();
                    if state.connection != "Linked" { return; }
                    let new_chat = state.discover_chat(&jid);
                    if new_chat { let _ = write_state(&path, &state); }
                    new_chat
                };
                if newly_discovered && jid.ends_with("@g.us") {
                    // Fetch only the title of a group the owner has just used.
                    let (shared, path, client, group, id) = (shared.clone(), path.clone(), ctx.client.clone(), ctx.info.source.chat.clone(), jid.clone());
                    tokio::spawn(async move {
                        if let Ok(Ok(metadata)) = tokio::time::timeout(Duration::from_secs(10), client.groups().fetch_metadata(&group)).await {
                            if let Some(subject) = metadata.subject {
                                let mut state = shared.lock().unwrap();
                                if state.connection == "Linked" && state.chats.contains(&id) {
                                    state.remember_name(&id, &subject, true);
                                    let _ = write_state(&path, &state);
                                }
                            }
                        }
                    });
                }
                let selection = read_selection(&config);
                let text = ctx.message.text_content();
                let number = text.as_ref().and_then(|s| one_phone(s));
                {
                    let mut state = shared.lock().unwrap();
                    if state.connection != "Linked" { return; }
                    select(&mut state, selection.as_ref());
                    let _ = write_state(&path, &state);
                    if state.selected.as_deref() != Some(jid.as_str()) || timestamp < state.selected_at {
                        return;
                    }
                    let Some(ref number) = number else {
                        if let Some(text) = text.as_ref() {
                            state.detect_numbers(phone_lines(text), time);
                            let _ = write_state(&path, &state);
                        }
                        return;
                    };
                    let allowed = state.prepare_single_check(number, time);
                    let _ = write_state(&path, &state);
                    if !allowed { return; }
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
    fn own_chat_is_first_and_both_ids_resolve_to_it() {
        let mut state = State::default();
        state.discover_chat("5555@lid");
        state.set_self_chat(vec!["1234@lid".into(), "12025550100@s.whatsapp.net".into()], "You");
        assert_eq!(state.chats[0], "1234@lid");
        assert_eq!(state.canonical_chat("12025550100@s.whatsapp.net"), "1234@lid");
        assert_eq!(state.canonical_chat("5555@lid"), "5555@lid");
        assert_eq!(state.chat_names.get("1234@lid").map(String::as_str), Some("You"));
    }

    #[test]
    fn default_selection_does_not_override_explicit_stop() {
        let dir = std::env::temp_dir().join(format!("dashboard-selection-{}-{}", std::process::id(), SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("selection.json");
        default_selection(&path, "1234@lid", 42).unwrap();
        let selected = read_selection(&path).unwrap();
        assert_eq!(selected.chat, "1234@lid");
        assert_eq!(selected.enabled_at, 42);
        fs::write(&path, "{}").unwrap();
        default_selection(&path, "1234@lid", 43).unwrap();
        assert!(read_selection(&path).is_none());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn names_do_not_change_chat_ids() {
        let mut state = State::default();
        state.remember_name("1234@lid", "Test contact", true);
        assert!(state.discover_chat("1234@lid"));
        assert_eq!(state.chats[0], "1234@lid");
        assert_eq!(state.chat_names.get("1234@lid").map(String::as_str), Some("Test contact"));
        state.remember_name("1234@lid", "Other push name", false);
        assert_eq!(state.chat_names.get("1234@lid").map(String::as_str), Some("Test contact"));
    }
    #[test]
    fn multiline_detection_normalizes_deduplicates_and_never_checks() {
        let mut state = State::default();
        let text = "+1 (202) 555-0100\r\n+12025550100\n\n+442079460000\ninvalid\n+0123456789";
        let numbers = phone_lines(text);
        assert_eq!(numbers, vec!["12025550100", "442079460000"]);
        assert!(phone_lines("+12025550100").is_empty());
        state.detect_numbers(numbers.clone(), 100);
        state.detect_numbers(numbers, 101);
        assert_eq!(state.entries.len(), 2);
        assert!(state.entries.iter().all(|row| row.status == "detected"));
        assert!(state.attempts.is_empty());
        // Resending one permissioned contact as a standalone message uses the existing check path.
        assert!(state.prepare_single_check("12025550100", 102));
        assert_eq!(state.entries.len(), 2);
        assert_eq!(state.entries[0].status, "pending");
        assert!(!state.prepare_single_check("12025550100", 103));
        assert_eq!(state.attempts.len(), 1);
    }

    #[test]
    fn detected_rows_respect_capacity_and_existing_check_limit() {
        let mut state = State::default();
        state.detect_numbers((0..MAX_RESULTS+5).map(|i| format!("1202555{i:04}")).collect(), 100);
        assert_eq!(state.entries.len(), MAX_RESULTS);
        for i in 0..MAX_CHECKS_PER_HOUR {
            assert!(state.prepare_single_check(&format!("1202555{i:04}"), 101));
        }
        assert!(!state.prepare_single_check("12025550006", 101));
        assert_eq!(state.entries[6].status, "unknown");
        assert_eq!(state.attempts.len(), MAX_CHECKS_PER_HOUR);
        assert!(!state.prepare_single_check("442079460000", 102));
    }

    #[test]
    fn accepts_only_single_international_number() {
        assert_eq!(one_phone("+1 (202) 555-0100").as_deref(), Some("12025550100"));
        assert_eq!(one_phone("Call +1 202 555 0100"), None);
        assert_eq!(one_phone("+12025550100 +12025550101"), None);
        assert_eq!(one_phone("+0123456789"), None);
        assert_eq!(one_phone("+1234"), None);
    }
}
