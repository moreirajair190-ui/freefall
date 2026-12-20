//! The AT-SPI bus over zbus (Linux only): the registry's applications, the
//! pid behind each connection, and per-object Accessible, Component, Text,
//! Action and EditableText calls. The walk rules live in `atspi`.
//!
//! Never run on real Linux by its author: cross-checked from macOS; the Xvfb
//! end-to-end test exercises it against at-spi2-core and a GTK app.

use std::time::Duration;

use serde::Serialize;
use serde::de::DeserializeOwned;
use zbus::blocking::Connection;
use zbus::zvariant::{DynamicType, OwnedObjectPath, OwnedValue, Type, Value};

use std::collections::HashMap;

use crate::atspi::{
    NodeInfo, ObjRef, Source, TopWindow, is_window_role, press_action_index, window_coordinates_only, window_origin,
};

const REGISTRY: &str = "org.a11y.atspi.Registry";
const ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE: &str = "org.a11y.atspi.Accessible";
const COMPONENT: &str = "org.a11y.atspi.Component";
const TEXT: &str = "org.a11y.atspi.Text";
const EDITABLE: &str = "org.a11y.atspi.EditableText";
const ACTION: &str = "org.a11y.atspi.Action";
const SELECTION: &str = "org.a11y.atspi.Selection";
const APPLICATION: &str = "org.a11y.atspi.Application";
/// ATSPI_COORD_TYPE_WINDOW.
const COORD_WINDOW: u32 = 1;
/// ATSPI_COORD_TYPE_SCREEN.
const COORD_SCREEN: u32 = 0;
/// A busy application must not stall the client.
const CALL_TIMEOUT: Duration = Duration::from_millis(1500);

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("at-spi: {err}")
}

/// The target's top-level windows on the screen, by process id.
pub type WindowLister = Box<dyn FnMut(u32) -> Vec<TopWindow>>;

pub struct DbusSource {
    conn: Connection,
    /// Per connection: whether its toolkit reports window coordinates only.
    window_only: HashMap<String, bool>,
    /// Per such connection: the screen origin of the window being walked.
    origin: HashMap<String, [i32; 2]>,
    windows: Option<WindowLister>,
}

impl DbusSource {
    /// Connect to the accessibility bus, turning toolkit accessibility on
    /// for apps that wait for it. Called only when a target app is bound;
    /// full-screen sessions never connect, so they never switch it on.
    ///
    /// The bus address is looked for in every place a desktop keeps it,
    /// because a launcher may start this client with a broken environment
    /// (Claude Desktop on Linux passes `DBUS_SESSION_BUS_ADDRESS=disabled:`,
    /// seen on Linux Mint 19/12/2026): `AT_SPI_BUS_ADDRESS`, then
    /// `org.a11y.Bus.GetAddress` on the session bus (the environment's, else
    /// the user's standard socket), then the `AT_SPI_BUS` property the bus
    /// launcher leaves on the X root window.
    pub fn connect() -> Result<DbusSource, String> {
        let env = |k: &str| std::env::var(k).ok();
        let mut tried: Vec<String> = Vec::new();
        let mut addresses: Vec<(String, &'static str)> = Vec::new();
        if let Some(a) = env("AT_SPI_BUS_ADDRESS").filter(|a| usable_address(a)) {
            addresses.push((a, "AT_SPI_BUS_ADDRESS"));
        }
        let mut session_ok = false;
        for candidate in session_bus_candidates(&env, crate::my_uid()) {
            match session_at(&candidate) {
                Ok(session) => {
                    session_ok = true;
                    // org.a11y.Status.IsEnabled = true: GTK4 and Qt only expose
                    // their trees once an assistive technology is announced.
                    // Best effort.
                    let _ = session.call_method(
                        Some("org.a11y.Bus"),
                        "/org/a11y/bus",
                        Some("org.freedesktop.DBus.Properties"),
                        "Set",
                        &("org.a11y.Status", "IsEnabled", Value::from(true)),
                    );
                    let got: Result<String, String> = session
                        .call_method(
                            Some("org.a11y.Bus"),
                            "/org/a11y/bus",
                            Some("org.a11y.Bus"),
                            "GetAddress",
                            &(),
                        )
                        .map_err(e)
                        .and_then(|m| m.body().deserialize().map_err(e));
                    match got {
                        Ok(a) if usable_address(&a) => {
                            addresses.push((a, "the session bus"));
                            break;
                        }
                        Ok(a) => tried.push(format!("the session bus gave an unusable address {a:?}")),
                        Err(err) => tried.push(format!("org.a11y.Bus on the session bus: {err}")),
                    }
                }
                Err(err) => tried.push(format!("session bus {candidate}: {err}")),
            }
        }
        if let Some(a) = crate::x11::root_string_property("AT_SPI_BUS").filter(|a| usable_address(a)) {
            addresses.push((a, "the X root window"));
        }
        for (address, from) in &addresses {
            let built = zbus::blocking::connection::Builder::address(address.as_str())
                .map_err(e)
                .and_then(|b| b.method_timeout(CALL_TIMEOUT).build().map_err(e));
            match built {
                Ok(conn) => {
                    return Ok(DbusSource {
                        conn,
                        window_only: HashMap::new(),
                        origin: HashMap::new(),
                        windows: None,
                    });
                }
                Err(err) => tried.push(format!("accessibility bus from {from}: {err}")),
            }
        }
        if tried.is_empty() {
            tried.push("no session bus and no accessibility bus address was found".into());
        }
        let hint = if session_ok {
            "the accessibility service (at-spi2-core) is not answering: check that the package is installed and \
             that accessibility is on in the desktop's settings"
        } else {
            "this program was started without the desktop session's D-Bus"
        };
        Err(format!("{hint} ({})", tried.join("; ")))
    }

    fn call<B, R>(&self, dest: &str, path: &str, iface: &str, method: &str, body: &B) -> Result<R, String>
    where
        B: Serialize + DynamicType,
        R: DeserializeOwned + Type,
    {
        self.conn
            .call_method(Some(dest), path, Some(iface), method, body)
            .map_err(e)?
            .body()
            .deserialize::<R>()
            .map_err(e)
    }

    fn prop<T>(&self, dest: &str, path: &str, iface: &str, name: &str) -> Result<T, String>
    where
        T: TryFrom<OwnedValue>,
        T::Error: std::fmt::Display,
    {
        let v: OwnedValue = self.call(dest, path, "org.freedesktop.DBus.Properties", "Get", &(iface, name))?;
        T::try_from(v).map_err(e)
    }

    /// How to find the target's windows on the screen (X11), for toolkits
    /// that report positions inside their window only.
    pub fn set_windows(&mut self, windows: WindowLister) {
        self.windows = Some(windows);
    }

    fn window_only(&mut self, bus: &str) -> bool {
        if let Some(known) = self.window_only.get(bus) {
            return *known;
        }
        let toolkit: String = self.prop(bus, ROOT, APPLICATION, "ToolkitName").unwrap_or_default();
        let version: String = self.prop(bus, ROOT, APPLICATION, "Version").unwrap_or_default();
        let only = window_coordinates_only(&toolkit, &version);
        self.window_only.insert(bus.to_string(), only);
        only
    }

    /// Extents on the screen. Toolkits with window coordinates only get the
    /// origin of the window the object is in: each window accessible sets it
    /// for what the walk reads under it.
    fn extents(&mut self, o: &ObjRef, role_name: &str, name: &str) -> Option<[i32; 4]> {
        let (b, p) = (o.bus.as_str(), o.path.as_str());
        if !self.window_only(b) {
            return self
                .call::<_, (i32, i32, i32, i32)>(b, p, COMPONENT, "GetExtents", &(COORD_SCREEN,))
                .ok()
                .map(|(x, y, w, h)| [x, y, w, h]);
        }
        let (x, y, w, h) = self
            .call::<_, (i32, i32, i32, i32)>(b, p, COMPONENT, "GetExtents", &(COORD_WINDOW,))
            .ok()?;
        // GTK 4 calls its top-level window "application" (the application
        // root above it has no Component and never gets here).
        if is_window_role(role_name) || role_name == "application" {
            let pid = self.pid(b);
            let windows = match (pid, self.windows.as_mut()) {
                (Some(pid), Some(list)) => list(pid),
                _ => Vec::new(),
            };
            match window_origin(name, [w, h], &windows) {
                Some(origin) => self.origin.insert(b.to_string(), origin),
                None => self.origin.remove(b),
            };
        }
        // Without a known window the position is unknown: no extents, so
        // the element is not listed at a wrong place.
        let [ox, oy] = *self.origin.get(b)?;
        Some([x + ox, y + oy, w, h])
    }

    /// Application names for `--private`, with each application's pid.
    pub fn app_names(&mut self) -> Vec<(u32, String)> {
        let mut out = Vec::new();
        for app in self.apps().unwrap_or_default() {
            if let (Some(pid), Some(name)) = (
                self.pid(&app.bus),
                self.prop::<String>(&app.bus, &app.path, ACCESSIBLE, "Name").ok(),
            ) {
                out.push((pid, name));
            }
        }
        out
    }
}

impl Source for DbusSource {
    fn apps(&mut self) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(REGISTRY, ROOT, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn pid(&mut self, bus: &str) -> Option<u32> {
        self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            &(bus,),
        )
        .ok()
    }

    fn info(&mut self, o: &ObjRef) -> Result<NodeInfo, String> {
        let (b, p) = (o.bus.as_str(), o.path.as_str());
        let interfaces: Vec<String> = self.call(b, p, ACCESSIBLE, "GetInterfaces", &())?;
        let role_name: String = self.call(b, p, ACCESSIBLE, "GetRoleName", &())?;
        let name: String = self.prop(b, p, ACCESSIBLE, "Name").unwrap_or_default();
        let extents = if interfaces.iter().any(|i| i == COMPONENT) {
            self.extents(o, &role_name, &name)
        } else {
            None
        };
        Ok(NodeInfo {
            role: self.call(b, p, ACCESSIBLE, "GetRole", &())?,
            role_name,
            name,
            description: self.prop(b, p, ACCESSIBLE, "Description").unwrap_or_default(),
            states: self.call(b, p, ACCESSIBLE, "GetState", &())?,
            interfaces,
            extents,
        })
    }

    fn children(&mut self, o: &ObjRef) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(&o.bus, &o.path, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn text(&mut self, o: &ObjRef, max: i32) -> Option<String> {
        self.call(&o.bus, &o.path, TEXT, "GetText", &(0i32, max)).ok()
    }

    fn do_action(&mut self, o: &ObjRef, preferred: &[&str]) -> Result<(), String> {
        let actions: Vec<(String, String, String)> = self.call(&o.bus, &o.path, ACTION, "GetActions", &())?;
        if actions.is_empty() {
            return Err("bad_command: the element has no action".into());
        }
        // GetActions lists the names in the desktop's language; GetName(i)
        // is the untranslated one that `preferred` holds (#1142).
        let localized: Vec<String> = actions.iter().map(|a| a.0.clone()).collect();
        let untranslated = |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetName", &(i,)).ok() };
        // Only a known press-like action: the first action of an unknown
        // element could do anything (delete, expand, open a menu).
        let index = press_action_index(actions.len(), &localized, untranslated, preferred)
            .ok_or("bad_command: the element has no press action (click, press, activate, toggle, jump or open)")?;
        let ok: bool = self.call(&o.bus, &o.path, ACTION, "DoAction", &(index,))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the action was refused".into())
        }
    }

    fn select(&mut self, o: &ObjRef) -> Result<(), String> {
        let (parent_bus, parent_path): (String, OwnedObjectPath) = self.prop(&o.bus, &o.path, ACCESSIBLE, "Parent")?;
        let index: i32 = self.call(&o.bus, &o.path, ACCESSIBLE, "GetIndexInParent", &())?;
        if index < 0 {
            return Err("bad_command: the element has no place in its parent".into());
        }
        let ok: bool = self.call(&parent_bus, parent_path.as_str(), SELECTION, "SelectChild", &(index,))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the selection was refused".into())
        }
    }

    fn grab_focus(&mut self, o: &ObjRef) -> Result<(), String> {
        let ok: bool = self.call(&o.bus, &o.path, COMPONENT, "GrabFocus", &())?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: focus was refused".into())
        }
    }

    fn insert_text(&mut self, o: &ObjRef, text: &str) -> Result<(), String> {
        let caret: i32 = self.prop(&o.bus, &o.path, TEXT, "CaretOffset").unwrap_or(-1);
        let position = if caret >= 0 {
            caret
        } else {
            self.prop(&o.bus, &o.path, TEXT, "CharacterCount").unwrap_or(0)
        };
        let length = insert_length(text);
        let ok: bool = self.call(&o.bus, &o.path, EDITABLE, "InsertText", &(position, text, length))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the field refused the text".into())
        }
    }
}

fn session_at(address: &str) -> Result<Connection, String> {
    zbus::blocking::connection::Builder::address(address)
        .map_err(e)?
        .method_timeout(CALL_TIMEOUT)
        .build()
        .map_err(e)
}

/// An address a connection can be opened on: not empty and not the
/// `disabled:` some launchers put in `DBUS_SESSION_BUS_ADDRESS`.
pub fn usable_address(address: &str) -> bool {
    let a = address.trim();
    !a.is_empty() && !a.to_ascii_lowercase().starts_with("disabled")
}

/// Where the session bus may be, best first: the environment's address when
/// it is usable, then the user's standard socket (`$XDG_RUNTIME_DIR/bus`,
/// `/run/user/UID/bus`). No duplicates.
pub fn session_bus_candidates(env: &dyn Fn(&str) -> Option<String>, uid: u32) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut add = |a: String| {
        if !out.contains(&a) {
            out.push(a);
        }
    };
    if let Some(a) = env("DBUS_SESSION_BUS_ADDRESS").filter(|a| usable_address(a)) {
        add(a.trim().to_string());
    }
    if let Some(dir) = env("XDG_RUNTIME_DIR").filter(|d| !d.trim().is_empty()) {
        add(format!("unix:path={}/bus", dir.trim_end_matches('/')));
    }
    if uid != u32::MAX {
        add(format!("unix:path=/run/user/{uid}/bus"));
    }
    out
}

/// The `length` EditableText.InsertText gets: bytes of UTF-8. at-spi2-atk
/// hands it to GTK's `gtk_editable_insert_text`, which counts bytes, so a
/// count of characters cut accented text short ("Acentuação: ç ã é." lost
/// its last four characters, seen on Xvfb 19/12/2026); Qt inserts the whole
/// string whatever the length says.
pub fn insert_length(text: &str) -> i32 {
    i32::try_from(text.len()).unwrap_or(i32::MAX)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_disabled_session_bus_falls_back_to_the_users_socket() {
        // What Claude Desktop on Linux gives its extensions.
        let env = |k: &str| match k {
            "DBUS_SESSION_BUS_ADDRESS" => Some("disabled:".to_string()),
            "XDG_RUNTIME_DIR" => Some("/run/user/1000/".to_string()),
            _ => None,
        };
        assert_eq!(session_bus_candidates(&env, 1000), vec!["unix:path=/run/user/1000/bus"]);
        let good = |k: &str| match k {
            "DBUS_SESSION_BUS_ADDRESS" => Some("unix:path=/tmp/dbus-x,guid=1".to_string()),
            _ => None,
        };
        assert_eq!(
            session_bus_candidates(&good, 1000),
            vec!["unix:path=/tmp/dbus-x,guid=1", "unix:path=/run/user/1000/bus"]
        );
        assert!(session_bus_candidates(&|_| None, u32::MAX).is_empty());
        assert!(!usable_address("disabled:") && !usable_address(" ") && !usable_address("Disabled"));
        assert!(usable_address("unix:path=/run/user/1000/at-spi/bus_0"));
    }

    #[test]
    fn insert_length_counts_utf8_bytes() {
        assert_eq!(insert_length("abc"), 3);
        assert_eq!(insert_length("ç ã é."), 9);
        assert_eq!(insert_length(""), 0);
    }
}
