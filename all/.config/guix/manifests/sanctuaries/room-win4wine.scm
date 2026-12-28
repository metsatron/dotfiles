;; room-win4wine

;; The packages of the Redstone EXP sanctuary, in a profile of their own (R-0498). They must not go into =room-windows-compat=: that room holds the Wine that Redstone 9x runs on, and both bring a program called =wine=. A launcher for Redstone EXP sources =core=, =desktop-common= and this room, never =room-windows-compat= after it.

;; Besides the two win4wine packages the room carries what the headless test of 2026-12-12 needed: Python with Xlib, GObject and cairo for the session scripts, the image and text libraries they load, D-Bus for the session's own bus, and =xrandr= and =xsetroot=. Four more that win4wine calls and the test did not need: =setxkbmap= for the keyboard layout, =xinput= and =xset= for the mouse and keyboard settings it applies at logon, and =xterm= for its recovery window. Every program its session scripts start was checked at the pinned commit: the rest is optional and skipped when missing (=fcitx5=, =udisksctl=, =wlr-randr=), or belongs to the host system and is called from a settings window or at power off (=nmcli=, =udevadm=, =busctl=, =localectl=, =loginctl=, =systemctl=, =pkexec=, Samba). The test's =xvfb-run=, =xorg-server=, =xauth= and =imagemagick= are left out: a launcher brings its own display. =glib= is not listed either, because =python-pygobject= brings its own and Guix refuses a second one.


;; [[file:../../../../../package-guix-habitat-win4wine.org::*room-win4wine][room-win4wine:1]]
;; Virtual Habitat — room-win4wine Guix profile: Redstone EXP (Windows XP Explorer over win4wine)
;; Apply: make guix-room-win4wine   (uses -L for local package defs)
(use-modules (local packages win4wine))   ; local: patched Wine 11.0 and win4wine's session side

(concatenate-manifests
 (list (packages->manifest (list win4wine-wine win4wine-session))
       (specifications->manifest
        '("python" "python-xlib" "python-pygobject" "python-pycairo"
          "gobject-introspection" "gdk-pixbuf" "librsvg" "pango"
          "dbus" "xrandr" "xsetroot" "setxkbmap" "xinput" "xset" "xterm"))))
;; room-win4wine:1 ends here
