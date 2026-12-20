"""The test app of freefall_selftest on Linux (GTK 3, the system's Python).

One small window with a "Name" field, a password field holding a known
secret and a "Press me" button: the same app, and the same lines on stdout,
as the Windows one (clients/windows/src/bin/fixture.rs):

    ready pid=N           once the window is shown
    pressed name=TEXT     on every press of the button

The self-test checks that the client lists the field and the button, that
the secret never shows in the element list, and that text typed by element
arrives. The window closes by itself after two minutes.
"""

import os
import sys

import gi
from gi.repository import GLib

NAME = "freefall-fixture"
SECRET = "fixture-secret-7f3a"
LIFETIME_S = 120


def main() -> int:
    # Before GTK starts: WM_CLASS and the AT-SPI application name come from it.
    GLib.set_prgname(NAME)
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    win = Gtk.Window(title="Freefall: teste")
    win.set_default_size(360, 220)
    win.set_focus_on_map(False)  # never takes the keyboard from the user
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_border_width(16)
    win.add(box)
    note = Gtk.Label(label="Janela de teste do Freefall para Claude.\nEla fecha sozinha.")
    name = Gtk.Entry()
    name.get_accessible().set_name("Name")
    password = Gtk.Entry()
    password.set_visibility(False)
    password.set_text(SECRET)
    password.get_accessible().set_name("Password")
    button = Gtk.Button(label="Press me")
    button.connect("clicked", lambda _b: print(f"pressed name={name.get_text()}", flush=True))
    for w in (note, name, password, button):
        box.pack_start(w, False, False, 0)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    GLib.timeout_add_seconds(LIFETIME_S, Gtk.main_quit)
    GLib.idle_add(lambda: print(f"ready pid={os.getpid()}", flush=True) or False)
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
