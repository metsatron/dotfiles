;; rust-dos (native x86 DOS emulator, from source)

;; rust-dos (dividebysandwich/rust-dos) is an x86 PC emulator written in Rust
;; with a DOS of its own — 386 to Pentium MMX, CGA to SVGA plus a 3dfx Voodoo,
;; Sound Blaster / Gravis Ultrasound / AdLib / General MIDI — running DOS
;; programs and games from folders, zip archives, disk and CD images, and
;; booting systems such as Windows 95.  Not in the Guix main channel or nonguix
;; — built from the pinned source here, like =dosbox-x= and =dosemu2=.

;; Build shape (read from the pinned checkout): Cargo workspace, edition 2024;
;; the =[[bin]] rust-dos= at =src/main.rs= has =required-features = ["sdl"]= and
;; links SDL3 (the =sdl3= crate, found via pkg-config); the default =hostmidi=
;; feature builds =midir=/=alsa-sys= against ALSA.  The crate closure lives in
;; =rust-dos-crates.scm= (section above).

;; SHA256 (nar, git-fetch, VCS dirs excluded): =1ircihc782c7ymkv8lz9f1hxd7kmlk3p3hy00sqkqn4q5alz98r9=
;; Upstream: =https://github.com/dividebysandwich/rust-dos=

;; Verification (2026-11-26, kikin-kushi, Guix 1.5.0): the module loads and
;; evaluates (=guix repl -L all/.config/guix/local-packages= shows
;; =rust-dos@1.9.3= with 388 inputs), =guix lint= is clean, and
;; =guix build -L all/.config/guix/local-packages --dry-run rust-dos= resolves
;; the whole graph (62 derivations, including the git checkout); the pinned
;; source itself was fetched from GitHub and hash-verified (=guix build
;; <checkout.drv>= succeeded).  The full compile was NOT run here — 8 GB free
;; on =/= is too little for a 386-crate release build — so no successful binary
;; build is claimed.  The cargo closure is NOT the blocker: the lockfile import
;; below produced all 386 crate sources with crates.io-verified hashes.


;; [[file:../../../../../../package-guix-habitat-rust-dos.org::*rust-dos (native x86 DOS emulator, from source)][rust-dos (native x86 DOS emulator, from source):1]]
;;; Local Guix package — rust-dos (native x86 DOS emulator)
;;; Pinned: v1.9.3 @ 07a47546233db3f2ec86c679b6494e1953c9cb03 (tag v1.9.3, 2026-11-25)
;;; License: GPL-2.0-or-later (upstream LICENSE is the GPL v2 text)
;;; Provenance: https://github.com/dividebysandwich/rust-dos
;;; Hash verified: 2026-11-26 on kikin-kushi — `guix hash -x -S nar` on the
;;;   read-only NEXUS mirror (HEAD = the pin), then confirmed against a real
;;;   git-fetch: the first build reported the nar hash as "actual", so this
;;;   is the value git-fetch's sha256 expects in Guix 1.5.0.  (Note:
;;;   `guix hash -x -S git` gives a DIFFERENT value, 15r089bc... — the
;;;   git serializer is not what git-fetch hashes with here.)
;;; Build: cargo-build-system.  The [[bin]] rust-dos (src/main.rs) requires the
;;;   "sdl" feature; default features include it, so a plain release build of
;;;   --bin rust-dos produces the window binary.  "sdl" links SDL3 (sdl3 in
;;;   inputs, found via pkg-config); the default "hostmidi" feature builds
;;;   midir/alsa-sys against ALSA (alsa-lib + pkg-config).  Crate closure comes
;;;   from rust-dos-crates.scm (crates.io lockfile import).

(define-module (local packages rust-dos)
  #:use-module (guix packages)
  #:use-module (guix gexp)
  #:use-module (guix git-download)
  #:use-module (guix build-system cargo)
  #:use-module ((guix licenses) #:prefix license:)
  #:use-module (gnu packages linux)      ; alsa-lib
  #:use-module (gnu packages pkg-config) ; pkg-config
  #:use-module (gnu packages sdl)        ; sdl3
  #:use-module (local packages rust-dos-crates))

(define-public rust-dos
  (package
    (name "rust-dos")
    (version "1.9.3")
    (source
     (origin
       (method git-fetch)
       (uri (git-reference
             (url "https://github.com/dividebysandwich/rust-dos")
             (commit "07a47546233db3f2ec86c679b6494e1953c9cb03")))
       (file-name (git-file-name name version))
       (sha256
        (base32 "1ircihc782c7ymkv8lz9f1hxd7kmlk3p3hy00sqkqn4q5alz98r9"))))
    (build-system cargo-build-system)
    (arguments
     (list
      #:tests? #f
      #:install-source? #f
      ;; Default features carry "sdl" (the SDL3 window the bin requires), so
      ;; no --features/--no-default-features juggling is needed here.
      #:cargo-build-flags #~'("--release" "--bin" "rust-dos")
      #:phases
      ;; delete+add-after, not (replace 'install ...): in Guix 1.5.0
      ;; (guix packages) exports a `replace' macro that errors outside
      ;; modify-inputs, and with modify-phases unbound in a package module
      ;; that macro expands eagerly inside #~ — delete/add-after stay inert.
      #~(modify-phases %standard-phases
          (delete 'package)
          (delete 'install)
          (add-after 'build 'install-rust-dos
            (lambda* (#:key outputs #:allow-other-keys)
              (let ((bin (string-append (assoc-ref outputs "out") "/bin")))
                (mkdir-p bin)
                (install-file "target/release/rust-dos" bin)))))))
    (inputs
     (cons* sdl3
            alsa-lib
            (cargo-inputs 'rust-dos #:module '(local packages rust-dos-crates))))
    (native-inputs (list pkg-config))
    (supported-systems '("x86_64-linux"))
    (synopsis "Rust-written x86 DOS emulator (SDL3 window)")
    (description
     "rust-dos is an x86 PC emulator written in Rust with a DOS of its own:
386 to Pentium MMX, CGA to SVGA, the Tseng ET4000 and S3 Trio64, a 3dfx
Voodoo, Sound Blaster, Gravis Ultrasound, AdLib and General MIDI.  It runs
DOS programs and games from folders, zip archives, disk and CD images, and
boots systems such as Windows 95.  This package builds the native SDL3
window binary (the `rust-dos` program, feature `sdl`).")
    (home-page "https://github.com/dividebysandwich/rust-dos")
    (license license:gpl2+)))
;; rust-dos (native x86 DOS emulator, from source):1 ends here
