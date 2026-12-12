;; win4wine-wine

;; win4wine (mikuta0407/win4wine, LGPL-2.1) runs the genuine Windows XP Explorer shell over a patched Wine 11.0 with its own window manager. Its patched Wine is the heavy part: 293 patches against Wine 11.0 (upstream commit db11d0fe6a169c457e23d007e20404643d067aa8), built in Wine's new WoW64 layout (=--enable-archs=i386,x86_64=), which none of Guix's own Wine packages uses. This module defines three packages:

;; - =wine-wow64= — plain upstream Wine 11.0 configured exactly as win4wine configures it, inheriting Guix's =wine64= source and inputs, with the i686 and x86_64 MinGW cross toolchains for the Windows (PE) side. It runs 32-bit Windows programs without any 32-bit Linux libraries.
;; - =win4wine-wine= — =wine-wow64= with every patch in win4wine's =wine/patches/series= applied in order through =git apply=, plus win4wine's post-install step that ships =comctl32_v6.dll= as =win4wine-controls.dll= for both PE architectures.
;; - =win4wine-session= — win4wine's session side at the same commit: bridge-wm (the X11 window manager), the tray bridge, the native session helpers and the Windows-side helper programs, built by win4wine's own =bridge-wm/build.sh= with Guix's gcc and MinGW toolchains (its two =/usr/include= header checks switched to =pkg-config=). The source tree is installed with them under =share/win4wine=, because win4wine's scripts expect it; a run copies it somewhere writable.

;; Provenance: rulings R-0155 (Redstone EXP stays on the shared Guix sanctuary base) and R-0156 (the patched Wine becomes a Guix package, built on the T480s); recipe written by Claudeificus on 2026-12-10, moved here from a scratch folder on Mètsàtron's word (R-0198, D3). First built on the T480s on 2026-12-10 and smoke-tested headless: =wineboot --init= succeeded, 64-bit and 32-bit =cmd.exe= ran, and =win4wine-controls.dll= landed in both =system32= and =syswow64=. First visual test, 2026-12-12 (R-0218), headless on the T480s: an XP prefix built from Mètsàtron's own XP disc with these packages brought up the XP Explorer desktop at 1920x1080 under Xvfb, with Luna theme, taskbar, tray and Start menu. Not yet installed into any profile; the sanctuary profile wiring comes with Redstone EXP's install step.

;; Updating: bump =win4wine-commit= and recompute the hash with =guix hash -x --serializer=nar= on a clean checkout of that commit; both live in the single marked block. When a test prefix is made with this Wine, set =WINEDLLOVERRIDES= to include =winemenubuilder.exe=d=, or Wine writes file-type launchers into the user's desktop menu.


;; [[file:../../../../../../package-guix-habitat-win4wine.org::*win4wine-wine][win4wine-wine:1]]
;; win4wine-wine

;; win4wine (mikuta0407/win4wine, LGPL-2.1) runs the genuine Windows XP Explorer shell over a patched Wine 11.0 with its own window manager. Its patched Wine is the heavy part: 293 patches against Wine 11.0 (upstream commit db11d0fe6a169c457e23d007e20404643d067aa8), built in Wine's new WoW64 layout (=--enable-archs=i386,x86_64=), which none of Guix's own Wine packages uses. This module defines two packages:

;; - =wine-wow64= — plain upstream Wine 11.0 configured exactly as win4wine configures it, inheriting Guix's =wine64= source and inputs, with the i686 and x86_64 MinGW cross toolchains for the Windows (PE) side. It runs 32-bit Windows programs without any 32-bit Linux libraries.
;; - =win4wine-wine= — =wine-wow64= with every patch in win4wine's =wine/patches/series= applied in order through =git apply=, plus win4wine's post-install step that ships =comctl32_v6.dll= as =win4wine-controls.dll= for both PE architectures.

;; Provenance: rulings R-0155 (Redstone EXP stays on the shared Guix sanctuary base) and R-0156 (the patched Wine becomes a Guix package, built on the T480s); recipe written by Claudeificus on 2026-12-10, moved here from a scratch folder on Mètsàtron's word (R-0198, D3). First built on the T480s on 2026-12-10 and smoke-tested headless: =wineboot --init= succeeded, 64-bit and 32-bit =cmd.exe= ran, and =win4wine-controls.dll= landed in both =system32= and =syswow64=. Not yet installed into any profile; the sanctuary profile wiring comes with Redstone EXP's install step.

;; Updating: bump =win4wine-commit= and recompute the hash with =guix hash -x --serializer=nar= on a clean checkout of that commit; both live in the single marked block. When a test prefix is made with this Wine, set =WINEDLLOVERRIDES= to include =winemenubuilder.exe=d=, or Wine writes file-type launchers into the user's desktop menu.


;; [[file:../../../../../../package-guix-habitat-win4wine.org::*win4wine-wine][win4wine-wine:1]]
;;; Local Guix package — win4wine (mikuta0407/win4wine) patched Wine 11.0
;;; Rulings: R-0155 (EXP stays on the shared Guix sanctuary base, no
;;;   separate container), R-0156 (win4wine's patched Wine becomes a Guix
;;;   package; the build runs on the T480s, not on the recipe host).
;;; win4wine pins Wine 11.0 at upstream commit
;;;   db11d0fe6a169c457e23d007e20404643d067aa8 (wine/upstream.env); its
;;;   293 patches in wine/patches/ are generated against that commit.
;;;
;;; UPDATING: bump win4wine-commit below and recompute the hash with
;;;   guix hash -x --serializer=nar <clean checkout of that commit>
;;; Both live in the single marked block; nothing else should change.

(define-module (local packages win4wine)
  #:use-module (guix packages)
  #:use-module (guix gexp)
  #:use-module (guix git-download)
  #:use-module (guix utils)
  #:use-module (guix build-system gnu)
  #:use-module (gnu packages cross-toolchain)
  #:use-module (gnu packages version-control)
  #:use-module (gnu packages wine)
  #:use-module (gnu packages xorg)
  #:use-module (gnu packages glib)
  #:use-module (gnu packages gtk)
  #:use-module (gnu packages pkg-config)
  #:use-module ((guix licenses) #:prefix license:))

;;; ---------------------------------------------------------------------
;;; SINGLE PLACE TO UPDATE: the win4wine pin (commit + nar hash).
;;; Hash computed by the coordinator with
;;;   guix hash -x --serializer=nar
;;; on a clean checkout of the commit below.
(define wine-version "11.0")
(define win4wine-commit "ce8cfd6e83bd3d91afe85a736997bd049de4432f")

(define win4wine-source
  (origin
    (method git-fetch)
    (uri (git-reference
          (url "https://github.com/mikuta0407/win4wine.git")
          (commit win4wine-commit)))
    (file-name (git-file-name "win4wine" (string-take win4wine-commit 7)))
    (sha256 (base32 "1v3x8zib235c7753181yrfisb3ic2nms87hcqncvav21742phqw0"))))
;;; ---------------------------------------------------------------------

(define wine-wow64-configure-flags
  ;; win4wine's configure line (wine/build.sh:51) with the d3dx and
  ;; d3dcompiler disables it generates (wine/build.sh:45-47).
  (append
   (list "--enable-archs=i386,x86_64" "--without-wayland" "--disable-tests")
   (map (lambda (n) (string-append "--disable-d3dx9_" (number->string n)))
        (iota 20 24))                   ; 24..43
   (map (lambda (n) (string-append "--disable-d3dx10_" (number->string n)))
        (iota 11 33))                   ; 33..43
   (map (lambda (n) (string-append "--disable-d3dcompiler_" (number->string n)))
        (append (iota 10 33) '(46 47))))) ; 33..42, 46, 47

(define-public wine-wow64
  (package
    (inherit wine64)  ; same source tarball as Guix's wine -> substitutable
    (name "wine-wow64")
    (version wine-version)
    (synopsis "Wine 11.0 in the new WoW64 layout (i386 + x86_64 in one build)")
    (description
     "Plain upstream Wine 11.0 configured the way win4wine configures it: a
single WoW64 build (--enable-archs=i386,x86_64) that runs 32-bit and 64-bit
Windows programs without any 32-bit Linux libraries, with Wayland and the
test suite disabled and the legacy d3dx9/d3dx10/d3dcompiler DLLs turned off.
This package carries no win4wine patches.")
    ;; wine64 adds the 32-bit wine as an input to copy its libraries into
    ;; the old split layout; the new layout builds both PE sides itself.
    (inputs (modify-inputs (package-inputs wine64)
              (delete "wine")))
    ;; The PE side of each architecture is cross-compiled with MinGW.
    (native-inputs (modify-inputs (package-native-inputs wine64)
                     (prepend gcc-cross-i686-w64-mingw32-toolchain
                              gcc-cross-x86_64-w64-mingw32-toolchain)))
    (arguments
     (substitute-keyword-arguments (package-arguments wine64)
       ;; Replaces wine64's flags wholesale, dropping --enable-win64 (the
       ;; old 64-bit-only layout).
       ((#:configure-flags _ ''()) #~'#$wine-wow64-configure-flags)
       ((#:phases phases)
        ;; Drop wine64's steps that copy the 32-bit wine into the old layout.
        #~(modify-phases #$phases
            (delete 'copy-wine32-libraries)
            (delete 'copy-wine32-manpage)
            (add-before 'configure 'keep-mingw-off-native-paths
              ;; The cross toolchains are native inputs, so their lib/ and
              ;; include/ (the MinGW C library) land on the NATIVE search
              ;; paths too, and the host gcc then links MinGW's crt1.o
              ;; ("C compiler cannot create executables").  The cross
              ;; compilers use their own CROSS_* paths, so strip the MinGW
              ;; directories from the native ones only.
              (lambda _
                (for-each
                 (lambda (var)
                   (let ((value (getenv var)))
                     (when value
                       (setenv var
                               (string-join
                                (filter (lambda (dir)
                                          (not (string-contains dir "w64-mingw32")))
                                        (string-split value #\:))
                                ":")))))
                 '("LIBRARY_PATH" "C_INCLUDE_PATH" "CPLUS_INCLUDE_PATH"))))))))))

(define-public win4wine-wine
  (package
    (inherit wine-wow64)
    (name "win4wine-wine")
    (version wine-version)
    (synopsis "Wine with win4wine's patches for the Windows XP shell")
    (description
     "Wine 11.0 in the WoW64 layout with every patch from win4wine's
wine/patches/ applied in the order of its series file (293 at the pinned
commit), plus win4wine's post-install step that installs comctl32_v6.dll as
win4wine-controls.dll for both the i386-windows and x86_64-windows PE
directories (wine/build.sh:79-84).")
    (native-inputs (modify-inputs (package-native-inputs wine-wow64)
                     (prepend git-minimal)))
    (arguments
     (substitute-keyword-arguments (package-arguments wine-wow64)
       ;; read-line for the series file lives in (ice-9 rdelim).
       ((#:modules _ %default-gnu-modules)
        `((ice-9 rdelim) ,@%default-gnu-modules))
       ((#:phases phases)
        #~(modify-phases #$phases
            (add-after 'unpack 'apply-win4wine-patches
              (lambda _
                ;; Same order and tool as wine/patch-state.py: the series
                ;; file, skipping blank and # lines, each patch through
                ;; strict git apply, with GIT_CEILING_DIRECTORIES so git
                ;; never mistakes the unpacked tarball for part of an
                ;; enclosing repository.
                (let* ((dir (string-append #$win4wine-source "/wine/patches"))
                       (series (call-with-input-file
                                   (string-append dir "/series")
                                 (lambda (port)
                                   (let loop ((acc '()))
                                     (let ((line (read-line port)))
                                       (if (eof-object? line)
                                           (reverse acc)
                                           (let ((l (string-trim-both line)))
                                             (loop (if (or (string-null? l)
                                                           (string-prefix? "#" l))
                                                       acc
                                                       (cons l acc)))))))))))
                  (setenv "GIT_CEILING_DIRECTORIES" (dirname (getcwd)))
                  (for-each (lambda (patch)
                              (invoke "git" "apply"
                                      (string-append dir "/" patch)))
                            series))))
            (add-after 'install 'install-win4wine-controls
              (lambda _
                ;; wine/build.sh:79-84: ship the v6 common controls under
                ;; win4wine's own name for both PE architectures.
                (for-each
                 (lambda (arch)
                   (let ((d (string-append #$output "/lib/wine/" arch "-windows")))
                     (copy-file (string-append d "/comctl32_v6.dll")
                                (string-append d "/win4wine-controls.dll"))))
                 '("i386" "x86_64"))))))))))
;; win4wine-wine:1 ends here

;;; ---------------------------------------------------------------------
;;; win4wine's session pieces: bridge-wm (the X11 window manager), the
;;; tray bridge, the native session helpers and the small Windows-side
;;; programs, built by win4wine's own bridge-wm/build.sh with Guix's
;;; toolchains.  Two host checks in that script look for headers under
;;; /usr/include; they are switched to pkg-config, which finds the same
;;; headers in the store.

(define-public win4wine-session
  (package
    (name "win4wine-session")
    (version (string-append "0-" (string-take win4wine-commit 7)))
    (source win4wine-source)
    (build-system gnu-build-system)
    (arguments
     (list
      #:tests? #f
      #:phases
      #~(modify-phases %standard-phases
          (delete 'configure)
          (add-after 'unpack 'use-pkg-config-for-header-checks
            (lambda _
              (substitute* "bridge-wm/build.sh"
                (("\\[ ! -f /usr/include/xcb/xcb\\.h \\]")
                 "! pkg-config --exists xcb")
                (("\\[ -f /usr/include/X11/extensions/sync\\.h \\]")
                 "pkg-config --exists xext"))))
          (add-before 'build 'keep-mingw-off-native-paths
            ;; As in wine-wow64: the MinGW toolchain is a native input, so
            ;; its C library would land on the native search paths too.
            (lambda _
              (for-each
               (lambda (var)
                 (let ((value (getenv var)))
                   (when value
                     (setenv var
                             (string-join
                              (filter (lambda (dir)
                                        (not (string-contains dir "w64-mingw32")))
                                      (string-split value #\:))
                              ":")))))
               '("LIBRARY_PATH" "C_INCLUDE_PATH" "CPLUS_INCLUDE_PATH"))))
          (replace 'build
            (lambda _
              (setenv "MINGW_CC" "i686-w64-mingw32-gcc")
              (invoke "bash" "bridge-wm/build.sh")))
          (replace 'install
            ;; The session's scripts find their programs at <root>/.local/bridge
            ;; and the rest of the tree beside them, so the whole tree is
            ;; installed as one directory; a run copies it to a writable place.
            (lambda _
              (let ((share (string-append #$output "/share/win4wine")))
                (mkdir-p share)
                (copy-recursively "." share)))))))
    (native-inputs (list pkg-config gcc-cross-i686-w64-mingw32-toolchain))
    (inputs (list libxcb libx11 libxcursor libxext glib gdk-pixbuf pango cairo))
    (home-page "https://github.com/mikuta0407/win4wine")
    (synopsis "win4wine's XP shell session: window manager, tray and helpers")
    (description
     "The session side of win4wine at the pinned commit: bridge-wm (an X11
window manager for the XP Explorer shell), the tray bridge, the native
session helpers and the Windows-side helper programs, built with win4wine's
own bridge-wm/build.sh.  The source tree is installed alongside them, since
win4wine's scripts expect it.")
    (license license:lgpl2.1)))
;; win4wine-wine:1 ends here
